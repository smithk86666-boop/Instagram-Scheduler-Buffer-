"""Batch Instagram publisher and results logger.

Uses only the official Instagram API with Instagram Login (graph.instagram.com).
No scraping, no unofficial clients. Python standard library only.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import statistics
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(os.environ.get("IG_SCHEDULER_ROOT", Path(__file__).resolve().parent.parent))
POSTS_CSV = ROOT / "posts.csv"
CONFIG_JSON = ROOT / "config.json"
DATA_DIR = ROOT / "data"
PUBLISHED_CSV = DATA_DIR / "published.csv"
RESULTS_CSV = DATA_DIR / "results.csv"
SUMMARY_MD = DATA_DIR / "summary.md"
MEDIA_DIR = ROOT / "media"

POST_COLUMNS = ["post_id", "ready", "publish_at", "type", "media", "caption",
                "message_group", "variant", "alt_text"]
PUBLISHED_COLUMNS = ["post_id", "status", "attempts", "ig_media_id", "permalink",
                     "published_at_utc", "message_group", "variant", "type", "detail"]
RESULT_METRICS = ["reach", "views", "likes", "comments", "saved", "shares",
                  "total_interactions", "follows", "profile_visits"]
RESULTS_COLUMNS = (["post_id", "message_group", "variant", "type", "published_at_utc",
                    "age_hours", "fetched_at_utc"] + RESULT_METRICS +
                   ["engagement_rate", "saves_shares_per_100_reach", "permalink"])
TYPES = {"image", "carousel", "reel", "trial_reel"}
DEFAULT_CONFIG = {
    "timezone": "America/Los_Angeles",
    "late_grace_hours": 6,
    "max_posts_per_run": 3,
    "max_attempts": 3,
    "settled_after_hours": 72,
    "graph_version": "v26.0",
}


class ApiError(Exception):
    pass


# ---------------------------------------------------------------- config / io

def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_JSON.exists():
        cfg.update(json.loads(CONFIG_JSON.read_text(encoding="utf-8")))
    return cfg


def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    raw = path.read_bytes()
    try:
        # utf-8-sig strips the BOM Excel adds when saving "CSV UTF-8".
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")  # Excel's plain "CSV" on Windows
    first = text.split("\n", 1)[0]
    delim = ";" if first.count(";") > first.count(",") else ("\t" if "\t" in first and "," not in first else ",")
    rows = list(csv.DictReader(io.StringIO(text, newline=""), delimiter=delim))
    return [{(k or "").strip(): (v or "").strip() if k != "caption" else (v or "")
             for k, v in r.items() if k is not None} for r in rows]


def write_csv(path: Path, columns: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in columns})
    tmp.replace(path)


def is_ready(row: dict) -> bool:
    return row.get("ready", "").strip().lower() in {"yes", "y", "true", "1", "x"}


def parse_time(value: str, tz: str) -> datetime:
    value = value.strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S",
                "%m/%d/%Y %H:%M", "%m/%d/%Y %I:%M %p", "%Y-%m-%d %I:%M %p",
                "%m/%d/%y %H:%M", "%m/%d/%y %I:%M %p", "%m/%d/%Y %H:%M:%S"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=ZoneInfo(tz))
        except ValueError:
            pass
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"can't read time '{value}'. Use e.g. 2026-12-10 09:00")
    return dt if dt.tzinfo else dt.replace(tzinfo=ZoneInfo(tz))


def media_items(row: dict) -> list[str]:
    return [m.strip() for m in re.split(r"[|\n]", row.get("media", "")) if m.strip()]


def now_utc() -> datetime:
    override = os.environ.get("IG_NOW")  # for tests
    return datetime.fromisoformat(override) if override else datetime.now(timezone.utc)


# ------------------------------------------------------------------ validation

def jpeg_size(data: bytes) -> tuple[int, int] | None:
    if data[:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7 or marker == 0xFF:
            i += 1 if marker == 0xFF else 2
            continue
        seg_len = struct.unpack(">H", data[i + 2:i + 4])[0]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return w, h
        i += 2 + seg_len
    return None


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    bad: dict = field(default_factory=dict)  # post_id -> first error


def validate(rows: list[dict], cfg: dict, only_ready: bool = False) -> Report:
    rep = Report()
    seen_ids, seen_captions = set(), {}
    for n, row in enumerate(rows, start=2):  # row 1 is the header
        if not any(row.values()):
            continue
        pid = row.get("post_id", "")
        where = f"row {n} ({pid or 'no post_id'})"
        if only_ready and not is_ready(row):
            continue
        errors_before = len(rep.errors)
        if not pid:
            rep.errors.append(f"{where}: post_id is empty")
        elif pid in seen_ids:
            rep.errors.append(f"{where}: post_id is used twice")
        seen_ids.add(pid)
        try:
            parse_time(row.get("publish_at", ""), cfg["timezone"])
        except ValueError as e:
            rep.errors.append(f"{where}: {e}")
        ptype = row.get("type", "").lower()
        if ptype not in TYPES:
            rep.errors.append(f"{where}: type must be one of {sorted(TYPES)}")
        cap = row.get("caption", "")
        if not cap.strip():
            rep.errors.append(f"{where}: caption is empty")
        if len(cap) > 2200:
            rep.errors.append(f"{where}: caption is {len(cap)} characters (max 2200)")
        if len(re.findall(r"#\w", cap)) > 30:
            rep.errors.append(f"{where}: more than 30 hashtags")
        if len(re.findall(r"@\w", cap)) > 20:
            rep.errors.append(f"{where}: more than 20 @mentions")
        key = cap.strip()
        if key and key in seen_captions:
            rep.errors.append(f"{where}: same caption as {seen_captions[key]}; "
                              "each caption must be unique (that is how double posts are prevented)")
        seen_captions.setdefault(key, pid)
        if not row.get("message_group"):
            rep.warnings.append(f"{where}: message_group is empty, so it won't count in the comparison")
        items = media_items(row)
        if ptype in ("image", "reel", "trial_reel") and len(items) != 1:
            rep.errors.append(f"{where}: {ptype} needs exactly 1 media file")
        if ptype == "carousel" and not 2 <= len(items) <= 10:
            rep.errors.append(f"{where}: carousel needs 2 to 10 media files")
        for m in items:
            _check_media(m, ptype, where, rep)
        if len(rep.errors) > errors_before and pid:
            rep.bad.setdefault(pid, rep.errors[errors_before])
    return rep


def _check_media(m: str, ptype: str, where: str, rep: Report) -> None:
    is_video = m.lower().split("?")[0].endswith((".mp4", ".mov"))
    if ptype in ("reel", "trial_reel") and not is_video:
        rep.errors.append(f"{where}: {m} should be an .mp4 or .mov video")
    if ptype in ("image",) and is_video:
        rep.errors.append(f"{where}: {m} is a video; use type reel")
    if m.lower().startswith(("http://", "https://")):
        return
    path = MEDIA_DIR / m
    if not path.exists():
        rep.errors.append(f"{where}: media/{m} not found")
        return
    if is_video:
        if path.stat().st_size > 300 * 1024 * 1024:
            rep.errors.append(f"{where}: {m} is over 300 MB")
        return
    data = path.read_bytes()
    size = jpeg_size(data)
    if size is None:
        rep.errors.append(f"{where}: {m} is not a JPEG. Instagram's API only accepts JPEG images")
        return
    if len(data) > 8 * 1024 * 1024:
        rep.errors.append(f"{where}: {m} is over 8 MB")
    w, h = size
    ratio = w / h
    if not 0.79 <= ratio <= 1.92:
        rep.errors.append(f"{where}: {m} is {w}x{h}; feed images must be between 4:5 tall and 1.91:1 wide")
    if w < 320:
        rep.warnings.append(f"{where}: {m} is only {w}px wide; 1080px looks best")


# ------------------------------------------------------------------------ API

class InstagramApi:
    def __init__(self, token: str, version: str, sleep=time.sleep):
        self.token = token
        self.base = f"https://graph.instagram.com/{version}"
        self.sleep = sleep
        self._ig_id: str | None = None

    def _call(self, method: str, path: str, params: dict | None = None) -> dict:
        params = dict(params or {})
        params["access_token"] = self.token
        url = path if path.startswith("https://") else f"{self.base}/{path.lstrip('/')}"
        body = None
        if method == "GET":
            url += "?" + urllib.parse.urlencode(params)
        else:
            body = urllib.parse.urlencode(params).encode()
        req = urllib.request.Request(url, data=body, method=method)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read().decode()).get("error", {})
                msg = err.get("error_user_msg") or err.get("message") or str(e)
                code = err.get("code", e.code)
            except Exception:
                msg, code = str(e), e.code
            raise ApiError(f"Instagram said: {msg} (code {code})") from None
        except urllib.error.URLError as e:
            raise ApiError(f"network error: {e.reason}") from None
        except (TimeoutError, OSError, ValueError) as e:
            raise ApiError(f"network error: {e}") from None

    @property
    def ig_id(self) -> str:
        if not self._ig_id:
            me = self._call("GET", "me", {"fields": "user_id,username"})
            self._ig_id = str(me.get("user_id") or me.get("id"))
        return self._ig_id

    def recent_media(self, limit: int = 30) -> list[dict]:
        return self._call("GET", f"{self.ig_id}/media",
                          {"fields": "id,caption,timestamp,permalink", "limit": limit}).get("data", [])

    def _container(self, params: dict) -> str:
        res = self._call("POST", f"{self.ig_id}/media", params)
        if "id" not in res:
            raise ApiError(f"unexpected reply from Instagram: {res}")
        return res["id"]

    def wait_ready(self, container_id: str, video: bool) -> None:
        tries = 30 if video else 10
        for _ in range(tries):
            st = self._call("GET", container_id, {"fields": "status_code,status"})
            code = st.get("status_code")
            if code in ("FINISHED", None):
                return
            if code in ("ERROR", "EXPIRED"):
                raise ApiError(f"Instagram couldn't process the media: {st.get('status', code)}")
            self.sleep(20 if video else 3)
        raise ApiError("media was still processing after waiting; will retry next run")

    def publish(self, row: dict, urls: list[str]) -> dict:
        ptype = row["type"].lower()
        caption = row.get("caption", "")
        alt = row.get("alt_text", "")
        if ptype == "image":
            p = {"image_url": urls[0], "caption": caption}
            if alt:
                p["alt_text"] = alt
            cid = self._container(p)
            self.wait_ready(cid, video=False)
        elif ptype == "carousel":
            children = []
            for u in urls:
                is_video = u.lower().split("?")[0].endswith((".mp4", ".mov"))
                p = {"is_carousel_item": "true"}
                if is_video:
                    p.update(media_type="VIDEO", video_url=u)
                else:
                    p["image_url"] = u
                child = self._container(p)
                self.wait_ready(child, video=is_video)
                children.append(child)
            cid = self._container({"media_type": "CAROUSEL", "children": ",".join(children),
                                   "caption": caption})
            self.wait_ready(cid, video=False)
        else:  # reel / trial_reel
            p = {"media_type": "REELS", "video_url": urls[0], "caption": caption,
                 "share_to_feed": "true"}
            if ptype == "trial_reel":
                p["trial_params"] = json.dumps({"graduation_strategy": "MANUAL"})
                p.pop("share_to_feed")
            cid = self._container(p)
            self.wait_ready(cid, video=True)
        res = self._call("POST", f"{self.ig_id}/media_publish", {"creation_id": cid})
        if "id" not in res:
            raise ApiError(f"unexpected reply from Instagram: {res}")
        media_id = res["id"]
        info = {}
        try:
            info = self._call("GET", media_id, {"fields": "permalink,timestamp"})
        except ApiError:
            pass
        return {"ig_media_id": media_id, "permalink": info.get("permalink", "")}

    def insights(self, media_id: str, ptype: str) -> dict:
        metrics = list(RESULT_METRICS)
        if ptype in ("reel", "trial_reel"):
            metrics = [m for m in metrics if m not in ("follows", "profile_visits")]
        while metrics:
            try:
                res = self._call("GET", f"{media_id}/insights", {"metric": ",".join(metrics)})
                break
            except ApiError as e:
                msg = str(e)
                bad = next((m for m in metrics if re.search(rf"\b{m} metric\b", msg)), None)
                if not bad:
                    raise
                metrics.remove(bad)
        else:
            return {}
        out = {}
        for item in res.get("data", []):
            val = None
            if item.get("values"):
                val = item["values"][0].get("value")
            elif item.get("total_value"):
                val = item["total_value"].get("value")
            out[item["name"]] = val
        return out

    def refresh_token(self) -> tuple[str, int]:
        res = self._call("GET", "https://graph.instagram.com/refresh_access_token",
                         {"grant_type": "ig_refresh_token"})
        return res["access_token"], int(res.get("expires_in", 0))


# ------------------------------------------------------------------- publish

def media_url(item: str) -> str:
    if item.lower().startswith(("http://", "https://")):
        return item
    base = os.environ.get("MEDIA_BASE_URL")
    if not base:
        if os.environ.get("REPO_PRIVATE") == "true":
            raise ApiError("this repo is private, so Instagram can't download files from media/. "
                           "Make the repo public, set MEDIA_BASE_URL, or put full image links in posts.csv")
        repo, sha = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_SHA")
        if not (repo and sha):
            raise ApiError("can't build a public link for media files: set MEDIA_BASE_URL")
        base = f"https://raw.githubusercontent.com/{repo}/{sha}/media/"
    return base.rstrip("/") + "/" + urllib.parse.quote(item)


def _ig_time(m: dict) -> datetime:
    try:
        return datetime.strptime(m.get("timestamp", ""), "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip()


def run_publish(api: InstagramApi | None, cfg: dict, dry_run: bool = False,
                out=sys.stdout) -> int:
    posts = read_csv(POSTS_CSV)
    state = {r["post_id"]: r for r in read_csv(PUBLISHED_CSV)}
    now = now_utc()
    grace = timedelta(hours=float(cfg["late_grace_hours"]))
    failures = 0
    published_now = 0
    recent = None

    ready = [p for p in posts if p.get("post_id") and is_ready(p)
             and state.get(p["post_id"], {}).get("status") not in ("published", "missed", "gave_up")]
    rep = validate(ready, cfg)

    due = []
    for p in ready:
        pid = p["post_id"]
        prev = state.get(pid, {})
        try:
            when = parse_time(p["publish_at"], cfg["timezone"])
        except ValueError as e:
            print(f"NOT SCHEDULED {pid}: {e}", file=out)
            continue
        if when > now:
            if pid in rep.bad:
                print(f"FIX BEFORE {when.isoformat()}: {rep.bad[pid]}", file=out)
            continue
        if now - when > grace:
            state[pid] = {**prev, "post_id": pid, "status": "missed",
                          "detail": f"was due {when.isoformat()} and is more than "
                                    f"{cfg['late_grace_hours']}h late; not posted"}
            print(f"MISSED {pid}: more than {cfg['late_grace_hours']}h late, skipped", file=out)
            continue
        due.append((when, p))
    due.sort(key=lambda t: t[0])

    for when, p in due:
        pid = p["post_id"]
        if published_now >= int(cfg["max_posts_per_run"]):
            print(f"WAITING {pid}: per-run limit reached, will post next run", file=out)
            continue
        prev = state.get(pid, {})
        attempts = int(prev.get("attempts") or 0) + 1
        if dry_run:
            print(f"DRY RUN would publish {pid} ({p['type']}) due {when.isoformat()}"
                  + (f" but it has a problem: {rep.bad[pid]}" if pid in rep.bad else ""), file=out)
            continue
        try:
            if pid in rep.bad:
                raise ApiError(f"not posted, fix posts.csv: {rep.bad[pid]}")
            if recent is None:
                recent = api.recent_media()
            dup = next((m for m in recent if _norm(m.get("caption")) == _norm(p["caption"])
                        and _norm(p["caption"]) and _ig_time(m) >= when - timedelta(hours=1)), None)
            if dup:
                res = {"ig_media_id": dup["id"], "permalink": dup.get("permalink", "")}
                detail = "already on Instagram (matched caption); not posted again"
            else:
                urls = [media_url(m) for m in media_items(p)]
                res = api.publish(p, urls)
                detail = ""
            state[pid] = {"post_id": pid, "status": "published", "attempts": attempts,
                          "message_group": p.get("message_group", ""),
                          "variant": p.get("variant", ""), "type": p.get("type", "").lower(),
                          "published_at_utc": now.isoformat(timespec="seconds"),
                          "detail": detail, **res}
            published_now += 1
            print(f"PUBLISHED {pid}: {res.get('permalink') or res['ig_media_id']}", file=out)
        except ApiError as e:
            failures += 1
            status = "gave_up" if attempts >= int(cfg["max_attempts"]) else "failed"
            state[pid] = {**prev, "post_id": pid, "status": status,
                          "attempts": attempts, "detail": str(e)}
            print(f"FAILED {pid} (attempt {attempts}): {e}", file=out)
        # save after every post so a crash can't cause a double post
        write_csv(PUBLISHED_CSV, PUBLISHED_COLUMNS, list(state.values()))
    if not dry_run:
        write_csv(PUBLISHED_CSV, PUBLISHED_COLUMNS, list(state.values()))
    if not due:
        print("Nothing due right now.", file=out)
    return 1 if failures else 0


# ------------------------------------------------------------------- results

def _num(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def run_results(api: InstagramApi, cfg: dict, out=sys.stdout) -> int:
    posts = {p["post_id"]: p for p in read_csv(POSTS_CSV) if p.get("post_id")}
    old = {r["post_id"]: r for r in read_csv(RESULTS_CSV)}
    now = now_utc()
    rows, failures = [], 0
    for s in read_csv(PUBLISHED_CSV):
        if s.get("status") != "published" or not s.get("ig_media_id"):
            continue
        p = posts.get(s["post_id"], {})
        row = {"post_id": s["post_id"],
               "message_group": s.get("message_group") or p.get("message_group", ""),
               "variant": s.get("variant") or p.get("variant", ""),
               "type": (s.get("type") or p.get("type", "")).lower(),
               "published_at_utc": s.get("published_at_utc", ""), "permalink": s.get("permalink", "")}
        try:
            pub = datetime.fromisoformat(s["published_at_utc"])
            row["age_hours"] = round((now - pub).total_seconds() / 3600, 1)
        except (KeyError, ValueError):
            row["age_hours"] = ""
        try:
            m = api.insights(s["ig_media_id"], row["type"])
            row.update({k: ("" if m.get(k) is None else m.get(k)) for k in RESULT_METRICS})
            row["fetched_at_utc"] = now.isoformat(timespec="seconds")
        except ApiError as e:
            failures += 1
            print(f"Couldn't fetch results for {s['post_id']}: {e}", file=out)
            prev = old.get(s["post_id"], {})
            row.update({k: prev.get(k, "") for k in RESULT_METRICS + ["fetched_at_utc"]})
        reach = _num(row.get("reach"))
        inter = _num(row.get("total_interactions"))
        if inter is None:
            parts = [_num(row.get(k)) for k in ("likes", "comments", "saved", "shares")]
            inter = sum(x for x in parts if x is not None) if any(x is not None for x in parts) else None
        if reach:
            if inter is not None:
                row["engagement_rate"] = round(inter / reach, 4)
            ss = (_num(row.get("saved")) or 0) + (_num(row.get("shares")) or 0)
            row["saves_shares_per_100_reach"] = round(100 * ss / reach, 2)
        rows.append(row)
    write_csv(RESULTS_CSV, RESULTS_COLUMNS, rows)
    SUMMARY_MD.write_text(build_summary(rows, cfg, now), encoding="utf-8")
    print(f"Updated results for {len(rows)} posts.", file=out)
    return 1 if failures else 0


def build_summary(rows: list[dict], cfg: dict, now: datetime) -> str:
    settle = float(cfg["settled_after_hours"])
    groups: dict[tuple, list[dict]] = {}
    pending = 0
    for r in rows:
        age = _num(r.get("age_hours"))
        if age is None or age < settle:
            pending += 1
            continue
        groups.setdefault((r.get("message_group") or "(none)", r.get("variant") or ""), []).append(r)

    def med(rs, key):
        vals = [_num(r.get(key)) for r in rs if _num(r.get(key)) is not None]
        return statistics.median(vals) if vals else None

    def fmt(v, pct=False):
        if v is None:
            return "–"
        return f"{v * 100:.1f}%" if pct else (f"{v:,.0f}" if v >= 10 else f"{v:.2f}")

    lines = [
        "# Message test results",
        "",
        f"Updated {now.strftime('%Y-%m-%d %H:%M')} UTC. Only posts at least "
        f"{settle:.0f} hours old are compared, so newer posts don't look worse just for being new. "
        f"{pending} newer post(s) are not counted yet.",
        "",
        "Medians are used so one lucky post doesn't skew a group. "
        "**Engagement rate** = interactions ÷ reach. **Saves+shares** per 100 people reached "
        "is the strongest sign a message landed.",
        "",
        "| Message group | Variant | Posts | Median reach | Median engagement rate | "
        "Median saves+shares /100 reach | Follows |",
        "|---|---|---|---|---|---|---|",
    ]
    ranked = sorted(groups.items(), key=lambda kv: -(med(kv[1], "engagement_rate") or 0))
    for (g, v), rs in ranked:
        follows = sum(_num(r.get("follows")) or 0 for r in rs)
        lines.append(f"| {g} | {v or '–'} | {len(rs)} | {fmt(med(rs, 'reach'))} | "
                     f"{fmt(med(rs, 'engagement_rate'), pct=True)} | "
                     f"{fmt(med(rs, 'saves_shares_per_100_reach'))} | {follows:.0f} |")
    if not groups:
        lines.append("| no settled posts yet | | | | | | |")
    small = [k for k, rs in groups.items() if len(rs) < 3]
    lines += ["", "## How much to trust this", ""]
    if small:
        lines.append(f"- {len(small)} group(s) have fewer than 3 posts. Treat their numbers as a hint, not a result.")
    lines += [
        "- Differences under about 20% between groups are usually noise on a small account.",
        "- Keep the picture, posting time and weekday the same across variants, so the caption is the only thing that changes.",
        "- Trial reels are shown to non-followers only, which makes them the fairest head-to-head test.",
    ]
    return "\n".join(lines) + "\n"
