"""Command line: python -m scheduler <check|publish|results|refresh-token|whoami>"""
import argparse
import os
import sys

from . import core


def _api(cfg):
    token = os.environ.get("IG_ACCESS_TOKEN", "").strip()
    if not token:
        sys.exit("IG_ACCESS_TOKEN is not set. Add it as a GitHub Actions secret (see README).")
    return core.InstagramApi(token, cfg["graph_version"])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="scheduler")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="check posts.csv and media files; needs no token")
    pub = sub.add_parser("publish", help="publish posts that are due")
    pub.add_argument("--dry-run", action="store_true", help="show what would post, post nothing")
    sub.add_parser("results", help="pull Instagram results into data/results.csv and data/summary.md")
    rt = sub.add_parser("refresh-token", help="get a fresh 60-day token")
    rt.add_argument("--out", required=True, help="file to write the new token to")
    sub.add_parser("whoami", help="confirm the token works and show the account name")
    args = ap.parse_args(argv)
    cfg = core.load_config()

    if args.cmd == "check":
        rows = core.read_csv(core.POSTS_CSV)
        missing = [c for c in core.POST_COLUMNS if rows and c not in rows[0]]
        if missing:
            print(f"posts.csv is missing columns: {', '.join(missing)}")
            return 1
        rep = core.validate(rows, cfg)
        for w in rep.warnings:
            print(f"warning: {w}")
        for e in rep.errors:
            print(f"ERROR: {e}")
        ready = sum(1 for r in rows if core.is_ready(r))
        print(f"{len(rows)} posts checked, {ready} marked ready, "
              f"{len(rep.errors)} errors, {len(rep.warnings)} warnings.")
        return 1 if rep.errors else 0
    if args.cmd == "publish":
        return core.run_publish(None if args.dry_run else _api(cfg), cfg, dry_run=args.dry_run)
    if args.cmd == "results":
        return core.run_results(_api(cfg), cfg)
    if args.cmd == "whoami":
        api = _api(cfg)
        me = api._call("GET", "me", {"fields": "user_id,username,account_type"})
        print(f"Token works for @{me.get('username')} ({me.get('account_type', 'unknown type')}).")
        return 0
    if args.cmd == "refresh-token":
        new, expires = _api(cfg).refresh_token()
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"::add-mask::{new}")
        with open(args.out, "w") as f:
            f.write(new)
        print(f"New token saved; valid for about {expires // 86400} days.")
        return 0
    return 2


def run() -> int:
    try:
        return main()
    except core.ApiError as e:
        print(f"ERROR: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(run())
