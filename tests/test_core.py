import csv
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from scheduler import core

HEADER = core.POST_COLUMNS


def jpeg_bytes(w, h):
    from PIL import Image
    b = io.BytesIO()
    Image.new("RGB", (w, h), (200, 200, 200)).save(b, "JPEG")
    return b.getvalue()


class FakeApi(core.InstagramApi):
    def __init__(self, fail_publish=None, recent=None, bad_metric=None):
        super().__init__("tok", "v26.0", sleep=lambda s: None)
        self.calls = []
        self.fail_publish = fail_publish
        self.recent = recent or []
        self.bad_metric = bad_metric
        self.n = 0

    def _call(self, method, path, params=None):
        params = params or {}
        self.calls.append((method, path, dict(params)))
        if path == "me":
            return {"user_id": "999", "username": "diotest"}
        if path.endswith("/media") and method == "GET":
            return {"data": self.recent}
        if path.endswith("/media") and method == "POST":
            if self.fail_publish:
                raise core.ApiError(self.fail_publish)
            self.n += 1
            return {"id": f"c{self.n}"}
        if path.endswith("/media_publish"):
            return {"id": "m" + params["creation_id"]}
        if path.endswith("/insights"):
            metrics = params["metric"].split(",")
            if self.bad_metric and self.bad_metric in metrics:
                raise core.ApiError(f"Instagram said: (#100) The Media Insights API does not support the {self.bad_metric} metric for this media product type. (code 100)")
            return {"data": [{"name": m, "values": [{"value": 100 if m == "reach" else 5}]} for m in metrics]}
        if method == "GET" and "fields" in params and "status_code" in params["fields"]:
            return {"status_code": "FINISHED"}
        if method == "GET" and "permalink" in params.get("fields", ""):
            return {"permalink": f"https://instagram.com/p/{path}"}
        raise AssertionError(f"unexpected call {method} {path}")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "media").mkdir()
        (self.tmp / "media" / "a.jpg").write_bytes(jpeg_bytes(1080, 1350))
        (self.tmp / "media" / "b.jpg").write_bytes(jpeg_bytes(1080, 1080))
        self._orig = {k: getattr(core, k) for k in
                      ("ROOT", "POSTS_CSV", "DATA_DIR", "PUBLISHED_CSV", "RESULTS_CSV", "SUMMARY_MD", "MEDIA_DIR")}
        core.ROOT = self.tmp
        core.POSTS_CSV = self.tmp / "posts.csv"
        core.DATA_DIR = self.tmp / "data"
        core.PUBLISHED_CSV = self.tmp / "data/published.csv"
        core.RESULTS_CSV = self.tmp / "data/results.csv"
        core.SUMMARY_MD = self.tmp / "data/summary.md"
        core.MEDIA_DIR = self.tmp / "media"
        self.cfg = dict(core.DEFAULT_CONFIG, timezone="UTC")
        os.environ.update(GITHUB_REPOSITORY="kate/ig", GITHUB_SHA="abc123")
        os.environ.pop("MEDIA_BASE_URL", None)
        os.environ.pop("REPO_PRIVATE", None)
        self.set_now("2026-12-15T09:10:00+00:00")
        self.out = io.StringIO()

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(core, k, v)
        os.environ.pop("IG_NOW", None)
        shutil.rmtree(self.tmp)

    def set_now(self, iso):
        os.environ["IG_NOW"] = iso

    def posts(self, *rows, bom=False):
        with open(core.POSTS_CSV, "w", newline="", encoding="utf-8-sig" if bom else "utf-8") as f:
            w = csv.DictWriter(f, fieldnames=HEADER)
            w.writeheader()
            for r in rows:
                base = {"ready": "yes", "publish_at": "2026-12-15 09:00", "type": "image",
                        "media": "a.jpg", "message_group": "privacy", "variant": "A"}
                base.update(r)
                base.setdefault("caption", "caption for " + base["post_id"])
                w.writerow(base)

    def state(self):
        return {r["post_id"]: r for r in core.read_csv(core.PUBLISHED_CSV)}


class PublishTests(Base):
    def test_publishes_due_post_once(self):
        self.posts({"post_id": "p1"})
        api = FakeApi()
        self.assertEqual(core.run_publish(api, self.cfg, out=self.out), 0)
        st = self.state()["p1"]
        self.assertEqual(st["status"], "published")
        self.assertEqual(st["ig_media_id"], "mc1")
        create = [c for c in api.calls if c[1] == "999/media" and c[0] == "POST"][0]
        self.assertEqual(create[2]["image_url"], "https://raw.githubusercontent.com/kate/ig/abc123/media/a.jpg")
        api2 = FakeApi()
        core.run_publish(api2, self.cfg, out=self.out)
        self.assertFalse(any(c[1].endswith("media_publish") for c in api2.calls))

    def test_skips_not_ready_and_future(self):
        self.posts({"post_id": "p1", "ready": "no"}, {"post_id": "p2", "publish_at": "2026-12-16 09:00"})
        api = FakeApi()
        core.run_publish(api, self.cfg, out=self.out)
        self.assertEqual(self.state(), {})
        self.assertEqual(api.calls, [])

    def test_late_post_marked_missed(self):
        self.posts({"post_id": "p1", "publish_at": "2026-12-14 09:00"})
        api = FakeApi()
        core.run_publish(api, self.cfg, out=self.out)
        self.assertEqual(self.state()["p1"]["status"], "missed")
        self.assertEqual(api.calls, [])

    def test_failure_retries_then_gives_up(self):
        self.posts({"post_id": "p1"})
        for i in range(1, 4):
            rc = core.run_publish(FakeApi(fail_publish="boom"), self.cfg, out=self.out)
            self.assertEqual(rc, 1)
            self.assertEqual(self.state()["p1"]["attempts"], str(i))
        self.assertEqual(self.state()["p1"]["status"], "gave_up")
        api = FakeApi()
        self.assertEqual(core.run_publish(api, self.cfg, out=self.out), 0)
        self.assertEqual(api.calls, [])

    def test_duplicate_caption_not_reposted(self):
        self.posts({"post_id": "p1", "caption": "Hello  world"})
        api = FakeApi(recent=[{"id": "old1", "caption": "Hello world", "permalink": "https://x",
                               "timestamp": "2026-12-15T09:02:00+0000"}])
        core.run_publish(api, self.cfg, out=self.out)
        st = self.state()["p1"]
        self.assertEqual((st["status"], st["ig_media_id"]), ("published", "old1"))
        self.assertFalse(any(c[1].endswith("media_publish") for c in api.calls))

    def test_invalid_due_post_not_published(self):
        (self.tmp / "media" / "x.png").write_bytes(b"\x89PNG....")
        self.posts({"post_id": "p1", "media": "x.png"})
        api = FakeApi()
        self.assertEqual(core.run_publish(api, self.cfg, out=self.out), 1)
        self.assertEqual(self.state()["p1"]["status"], "failed")
        self.assertIn("not a JPEG", self.state()["p1"]["detail"])
        self.assertFalse(any(c[0] == "POST" for c in api.calls))

    def test_invalid_future_post_only_warns(self):
        self.posts({"post_id": "p1", "media": "missing.jpg", "publish_at": "2026-12-20 09:00"})
        self.assertEqual(core.run_publish(FakeApi(), self.cfg, out=self.out), 0)
        self.assertIn("FIX BEFORE", self.out.getvalue())

    def test_per_run_cap(self):
        self.posts(*[{"post_id": f"p{i}", "caption": f"c{i}"} for i in range(5)])
        core.run_publish(FakeApi(), self.cfg, out=self.out)
        self.assertEqual(sum(1 for s in self.state().values() if s["status"] == "published"), 3)
        core.run_publish(FakeApi(), self.cfg, out=self.out)
        self.assertEqual(sum(1 for s in self.state().values() if s["status"] == "published"), 5)

    def test_dry_run_writes_nothing(self):
        self.posts({"post_id": "p1"}, {"post_id": "old", "publish_at": "2026-12-01 09:00"})
        core.run_publish(None, self.cfg, dry_run=True, out=self.out)
        self.assertFalse(core.PUBLISHED_CSV.exists())
        self.assertIn("DRY RUN would publish p1", self.out.getvalue())

    def test_carousel_and_trial_reel(self):
        (self.tmp / "media" / "v.mp4").write_bytes(b"\x00" * 100)
        self.posts({"post_id": "c", "type": "carousel", "media": "a.jpg|b.jpg"},
                   {"post_id": "r", "type": "trial_reel", "media": "v.mp4"})
        api = FakeApi()
        self.assertEqual(core.run_publish(api, self.cfg, out=self.out), 0)
        posts = [c[2] for c in api.calls if c[0] == "POST" and c[1] == "999/media"]
        self.assertEqual(posts[0]["is_carousel_item"], "true")
        self.assertEqual(posts[2]["media_type"], "CAROUSEL")
        self.assertEqual(posts[2]["children"], "c1,c2")
        self.assertEqual(posts[3]["media_type"], "REELS")
        self.assertEqual(json.loads(posts[3]["trial_params"]), {"graduation_strategy": "MANUAL"})

    def test_bom_csv_and_us_date(self):
        self.posts({"post_id": "p1", "publish_at": "12/15/2026 9:00 AM"}, bom=True)
        core.run_publish(FakeApi(), self.cfg, out=self.out)
        self.assertEqual(self.state()["p1"]["status"], "published")

    def test_private_repo_needs_media_host(self):
        os.environ["REPO_PRIVATE"] = "true"
        self.posts({"post_id": "p1"})
        try:
            self.assertEqual(core.run_publish(FakeApi(), self.cfg, out=self.out), 1)
            self.assertIn("private", self.state()["p1"]["detail"])
        finally:
            os.environ.pop("REPO_PRIVATE")

    def test_timezone_respected(self):
        cfg = dict(self.cfg, timezone="America/Los_Angeles")
        self.posts({"post_id": "p1", "publish_at": "2026-12-15 09:00"})  # 17:00 UTC
        core.run_publish(FakeApi(), cfg, out=self.out)
        self.assertEqual(self.state(), {})
        self.set_now("2026-12-15T17:05:00+00:00")
        core.run_publish(FakeApi(), cfg, out=self.out)
        self.assertEqual(self.state()["p1"]["status"], "published")


class MoreTests(Base):
    def test_old_post_with_same_caption_does_not_block(self):
        self.posts({"post_id": "p1", "caption": "Winner"})
        api = FakeApi(recent=[{"id": "old", "caption": "Winner", "timestamp": "2026-12-01T09:00:00+0000"}])
        core.run_publish(api, self.cfg, out=self.out)
        self.assertEqual(self.state()["p1"]["ig_media_id"], "mc1")

    def test_cp1252_and_semicolons(self):
        text = "post_id;ready;publish_at;type;media;caption;message_group;variant;alt_text\r\n" \
               "p1;yes;12/15/26 9:00;image;a.jpg;Caf\u00e9 \u2014 music;privacy;A;\r\n"
        core.POSTS_CSV.write_bytes(text.encode("cp1252"))
        core.run_publish(FakeApi(), self.cfg, out=self.out)
        self.assertEqual(self.state()["p1"]["status"], "published")

    def test_timeout_is_counted_not_crash(self):
        self.posts({"post_id": "p1"})
        api = FakeApi()
        orig = api._call
        def flaky(method, path, params=None):
            if path.endswith("media_publish"):
                raise core.ApiError("network error: timed out")
            return orig(method, path, params)
        api._call = flaky
        self.assertEqual(core.run_publish(api, self.cfg, out=self.out), 1)
        self.assertEqual(self.state()["p1"]["status"], "failed")

    def test_group_kept_after_row_deleted(self):
        self.posts({"post_id": "p1", "message_group": "privacy"})
        core.run_publish(FakeApi(), self.cfg, out=self.out)
        self.posts({"post_id": "other", "publish_at": "2027-01-01 09:00"})
        self.set_now("2026-12-19T09:10:00+00:00")
        core.run_results(FakeApi(), self.cfg, out=self.out)
        self.assertIn("| privacy | A | 1 |", core.SUMMARY_MD.read_text())

    def test_unknown_insights_error_raises(self):
        api = FakeApi()
        def bad(method, path, params=None):
            raise core.ApiError("Instagram said: metric must be one of: reach, likes (code 100)")
        api._call = bad
        with self.assertRaises(core.ApiError):
            api.insights("m1", "image")


class ValidationTests(Base):
    def test_rules(self):
        (self.tmp / "media" / "wide.jpg").write_bytes(jpeg_bytes(2000, 500))
        rows = [
            {"post_id": "a", "publish_at": "bad", "type": "image", "media": "a.jpg", "caption": "x"},
            {"post_id": "a", "publish_at": "2026-12-15 09:00", "type": "image", "media": "wide.jpg", "caption": "x"},
            {"post_id": "c", "publish_at": "2026-12-15 09:00", "type": "carousel", "media": "a.jpg", "caption": "#a " * 31},
            {"post_id": "d", "publish_at": "2026-12-15 09:00", "type": "story", "media": "a.jpg", "caption": "y"},
        ]
        rep = core.validate(rows, self.cfg)
        text = "\n".join(rep.errors)
        for needle in ["can't read time", "used twice", "4:5", "carousel needs", "30 hashtags", "type must be"]:
            self.assertIn(needle, text)
        self.assertIn("same caption", text)
        self.assertEqual(set(rep.bad), {"a", "c", "d"})

    def test_reel_url_with_query(self):
        rows = [{"post_id": "r", "publish_at": "2026-12-15 09:00", "type": "reel",
                 "media": "https://cdn.shopify.com/v.mp4?v=123", "caption": "x"}]
        self.assertEqual(core.validate(rows, self.cfg).errors, [])

    def test_jpeg_size(self):
        self.assertEqual(core.jpeg_size(jpeg_bytes(640, 800)), (640, 800))
        self.assertIsNone(core.jpeg_size(b"\x89PNG"))


class ResultsTests(Base):
    def test_results_and_summary(self):
        self.posts({"post_id": "p1"}, {"post_id": "p2", "variant": "B"})
        core.run_publish(FakeApi(), self.cfg, out=self.out)
        self.set_now("2026-12-19T09:10:00+00:00")
        self.assertEqual(core.run_results(FakeApi(bad_metric="profile_visits"), self.cfg, out=self.out), 0)
        res = {r["post_id"]: r for r in core.read_csv(core.RESULTS_CSV)}
        self.assertEqual(res["p1"]["reach"], "100")
        self.assertEqual(res["p1"]["profile_visits"], "")
        self.assertEqual(res["p1"]["engagement_rate"], "0.05")
        self.assertEqual(res["p1"]["saves_shares_per_100_reach"], "10.0")
        summary = core.SUMMARY_MD.read_text()
        self.assertIn("| privacy | A | 1 |", summary)
        self.assertIn("fewer than 3 posts", summary)

    def test_new_posts_not_compared(self):
        self.posts({"post_id": "p1"})
        core.run_publish(FakeApi(), self.cfg, out=self.out)
        core.run_results(FakeApi(), self.cfg, out=self.out)
        self.assertIn("no settled posts yet", core.SUMMARY_MD.read_text())


if __name__ == "__main__":
    unittest.main()
