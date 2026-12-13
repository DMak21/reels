#!/usr/bin/env python3
"""Orchestrator CLI for the saved-reels categorization pipeline.

Stages (each idempotent and resumable off data/reels.csv):
    auth        verify/import the Instagram session from Chrome
    fetch       pull saved reels: captions, metadata, videos
    fetch-dm    pull reels shared in ONE DM chat, over a date window
    transcribe  transcribe reel audio locally (faster-whisper)
    categorize  discover a taxonomy + classify each reel (Bedrock)
    export      write the final output/reels_categorized.csv
    insights    write a per-category insights report (local, no API)
    gallery     write a clickable HTML browser of reels by category (local, no API)
    relabel     import manual category labels exported from the gallery
    review      build the offline iPad review app + import edits made on it
    web         generate a Cloudflare Worker project serving that same app online
    all         run fetch -> transcribe -> categorize -> export -> insights -> gallery

`review` is interactive and deliberately NOT part of `all`: it round-trips edits
you make on your phone (recategorize / soft-delete) back into the manifest, and
with --serve it blocks on a web server.

`web` is outside `all` too: it publishes a personal library, so deploying it is
a deliberate act. It only *generates* the project — the deploy, the 12GB upload
and applying Cloudflare Access are steps you run, in the order its README gives.

`fetch-dm` is also outside `all`: it needs you to name a chat, so it can't run
unattended. It feeds the same manifest as `fetch`, so everything downstream
(transcribe / categorize / review) then works unchanged.

Examples:
    python pipeline.py auth
    python pipeline.py fetch --limit 5
    python pipeline.py all
    python pipeline.py transcribe --whisper-model base
    python pipeline.py review                  # import iPad edits, rebuild the bundle
    python pipeline.py review --serve 8000     # ...and serve it to your iPad over Wi-Fi
    python pipeline.py review --pending        # bundle only the reels still awaiting review
    python pipeline.py web                     # generate output/ReelsWeb/ for Cloudflare
    python pipeline.py fetch-dm --list-threads # find a chat URL
    python pipeline.py fetch-dm --chat https://www.instagram.com/direct/t/123/ \
        --since 2026-01-01 --urls-only         # just list the reel URLs
"""
from __future__ import annotations

import argparse

import config


def _export() -> None:
    """Copy the completed manifest to the final deliverable CSV."""
    import manifest

    df = manifest.load()
    if df.empty:
        print("Manifest is empty — nothing to export.")
        return
    total = len(df)
    df = manifest.active(df)  # soft-deleted reels never reach the deliverable
    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    df[config.CSV_COLUMNS].to_csv(config.FINAL_CSV_PATH, index=False)
    dropped = total - len(df)
    note = f" ({dropped} soft-deleted excluded)" if dropped else ""
    print(f"Exported {len(df)} reel(s){note} -> {config.FINAL_CSV_PATH}")
    if "category" in df.columns:
        counts = df["category"].value_counts(dropna=True)
        if not counts.empty:
            print("Category breakdown:")
            for name, count in counts.items():
                print(f"  {count:>4}  {name}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "stage",
        choices=[
            "auth", "fetch", "fetch-dm", "transcribe", "categorize", "export",
            "insights", "gallery", "relabel", "review", "web", "all",
        ],
        help="pipeline stage to run",
    )
    parser.add_argument("--limit", type=int, default=None, help="process at most N reels (for testing)")
    parser.add_argument("--force", action="store_true", help="ignore caches / redo completed work")
    parser.add_argument("--whisper-model", default=None, help="override whisper model size (e.g. base, small, medium)")
    # --- fetch-dm flags ---
    parser.add_argument("--chat", default=None, metavar="URL",
                        help="fetch-dm: chat URL (…/direct/t/<id>/) or bare thread id")
    parser.add_argument("--since", default=None, metavar="YYYY-MM-DD",
                        help="fetch-dm: only reels shared on/after this UTC date (also stops paging)")
    parser.add_argument("--until", default=None, metavar="YYYY-MM-DD",
                        help="fetch-dm: only reels shared on/before this UTC date (inclusive)")
    parser.add_argument("--urls-only", action="store_true",
                        help="fetch-dm: write the URL list only; no downloads, no manifest writes")
    parser.add_argument("--include-stories", action="store_true",
                        help="fetch-dm: also keep shared stories (reel_share); not permalinkable")
    parser.add_argument("--list-threads", action="store_true",
                        help="fetch-dm: print your recent chats with their URLs, then exit")
    # --- review-stage flags ---
    parser.add_argument("--bundle", default=None, metavar="DIR",
                        help="review: bundle directory (default output/ReelsReview)")
    parser.add_argument("--serve", type=int, nargs="?", const=8000, default=None, metavar="PORT",
                        help="review: serve the bundle on PORT (default 8000) for phone access over Wi-Fi")
    parser.add_argument("--no-import", action="store_true",
                        help="review: only rebuild; skip importing data/review-inbox/*.json")
    parser.add_argument("--pending", action="store_true",
                        help="review: bundle ONLY reels awaiting review (far smaller to copy to a device)")
    parser.add_argument("--pull", action="store_true",
                        help="review: also merge the online D1 edit store (needs "
                             "CF_ACCESS_CLIENT_ID / CF_ACCESS_CLIENT_SECRET)")
    parser.add_argument("--url", default=None, metavar="URL",
                        help="review --pull: Worker base URL (default REELS_WEB_URL "
                             "or data/d1.json)")
    parser.add_argument("--no-build", action="store_true",
                        help="review: import/pull edits only; skip rebuilding the bundle")

    # --- web-stage flags ---
    parser.add_argument("--web-dir", default=None, metavar="DIR",
                        help="web: Worker project directory (default output/ReelsWeb)")
    parser.add_argument("--public", action="store_true",
                        help="web: enable the public workers.dev URL. ONLY once Cloudflare "
                             "Access is applied — without it a deploy publishes the library")
    parser.add_argument("--upload", action="store_true",
                        help="web: upload the video farm to R2 (needs R2_ACCOUNT_ID, "
                             "R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY)")
    parser.add_argument("--delete", action="store_true",
                        help="web --upload: also remove R2 objects with no local reel")
    args = parser.parse_args()

    if args.whisper_model:
        config.WHISPER_MODEL = args.whisper_model

    if args.stage == "auth":
        import auth
        auth.run()
    elif args.stage == "fetch":
        import fetch
        fetch.run(limit=args.limit, force=args.force)
    elif args.stage == "fetch-dm":
        import fetch_dm

        if args.list_threads:
            fetch_dm.list_threads(fetch_dm.api_session())
            return
        if not args.chat:
            parser.error("fetch-dm needs --chat <url> (or --list-threads to find one)")
        try:
            fetch_dm.run(
                args.chat, since=args.since, until=args.until, limit=args.limit,
                force=args.force, urls_only=args.urls_only,
                include_stories=args.include_stories,
            )
        except (ValueError, RuntimeError) as exc:
            raise SystemExit(str(exc)) from exc
    elif args.stage == "transcribe":
        import transcribe
        transcribe.run(limit=args.limit, force=args.force)
    elif args.stage == "categorize":
        import categorize
        categorize.run(limit=args.limit, force=args.force)
    elif args.stage == "export":
        _export()
    elif args.stage == "insights":
        import insights
        insights.run()
    elif args.stage == "gallery":
        import gallery
        gallery.run()
    elif args.stage == "relabel":
        import relabel
        relabel.run()
    elif args.stage == "review":
        import review
        review.run(bundle=args.bundle, serve=args.serve, no_import=args.no_import,
                   pending=args.pending, pull=args.pull, url=args.url,
                   no_build=args.no_build)
    elif args.stage == "web":
        import web
        if args.upload:
            web.upload(web_dir=args.web_dir, delete=args.delete)
        else:
            web.run(web_dir=args.web_dir, public=args.public)
    elif args.stage == "all":
        import fetch
        import transcribe
        import categorize
        import insights
        import gallery

        fetch.run(limit=args.limit, force=args.force)
        transcribe.run(limit=args.limit, force=args.force)
        categorize.run(limit=args.limit, force=args.force)
        _export()
        insights.run()
        gallery.run()


if __name__ == "__main__":
    main()
