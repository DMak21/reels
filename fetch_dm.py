"""Stage 2b — Fetch reels shared in one Instagram DM chat, over a date window.

The saved-posts sibling of this stage is `fetch.py`. This stage could never use
Instaloader, because **Instaloader has no direct-message support at all** — its
whole target surface is profiles, hashtags, locations, :feed, :stories and
:saved. Chat messages come from Instagram's private web API instead, reached
with the *same* session cookie `auth.py` already imports from Chrome. No extra
dependency, no password, no separate login.

`fetch.py` has since joined it on that private API (Instagram retired the
GraphQL endpoint Instaloader needed), so both stages now share `ig_api.py`.

Given a chat URL, this walks the thread newest-message-first, pulls every shared
reel in the requested window, and (unless --urls-only) downloads each video into
the same data/videos/<shortcode>.mp4 the rest of the pipeline reads. Rows land in
the shared manifest with `source` = "dm:<chat title>", so chat reels flow through
transcribe -> categorize -> review exactly like saved ones.

Three message types can carry media, and they are NOT equivalent:

    clip         a real Reels video          -> always collected
    media_share  a shared feed post         -> collected only when it's a video
    reel_share   a shared *story*           -> skipped (see DM_INCLUDE_STORY_SHARES)

`reel_share` is the trap: despite the name, IG calls the story tray "reels", so
these are ephemeral stories whose `code` is not a /reel/ permalink.

The window is what keeps this bounded. Messages arrive newest-first, so --since
is an early stop (stop paging once the thread predates it), not just a filter —
that's the difference between reading one month and reading a whole chat history.
"""
from __future__ import annotations

import csv
import datetime as dt
import re
import time

import requests

import config
import ig_api
import manifest
from progress import Ticker, fmt_size

# DM chat URLs look like https://www.instagram.com/direct/t/<thread_id>/ and
# sometimes https://www.instagram.com/direct/inbox/t/<thread_id>/.
_THREAD_URL_RE = re.compile(r"/direct/(?:inbox/)?t/(\d+)")

# Message item_type -> where the media object hangs off the item.
_MEDIA_PATHS = {
    "clip": lambda item: (item.get("clip") or {}).get("clip"),
    "media_share": lambda item: item.get("media_share"),
    "reel_share": lambda item: (item.get("reel_share") or {}).get("media"),
}


def source_label(value) -> str:
    """Human source for a manifest row's `source` cell.

    Blank means the row predates the column, which can only have been a saved
    reel — that was the pipeline's only source at the time.
    """
    return config.SOURCE_SAVED if manifest.is_empty(value) else str(value)


def thread_id_from_url(value: str) -> str:
    """Extract the numeric thread id from a chat URL, or pass a bare id through.

    Accepts the URL straight from your browser's address bar while you have the
    chat open, which is the only place Instagram exposes a thread id.
    """
    text = (value or "").strip().rstrip("/")
    if text.isdigit():
        return text
    found = _THREAD_URL_RE.search(text)
    if not found:
        raise ValueError(
            f"Could not find a thread id in {value!r}.\n"
            "  Open the chat on instagram.com and copy the address bar, e.g.\n"
            "    https://www.instagram.com/direct/t/<thread-id>/\n"
            "  or pass the numeric id directly. Run with --list-threads to see your chats."
        )
    return found.group(1)


def parse_day(value: str, *, end_of_day: bool = False) -> dt.datetime:
    """Parse a YYYY-MM-DD --since/--until bound into an aware UTC datetime.

    --until is inclusive, so it resolves to the last microsecond of that day
    rather than midnight (which would silently drop the whole final day).
    """
    try:
        day = dt.datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"Expected a date as YYYY-MM-DD, got {value!r}.") from exc
    moment = dt.time.max if end_of_day else dt.time.min
    return dt.datetime.combine(day, moment, tzinfo=dt.timezone.utc)


# The private-API session and GET helper now live in `ig_api.py`, shared with
# `fetch.py` (which had to move off Instaloader when Instagram retired its
# GraphQL endpoint). Keeping one copy means the load-bearing headers — app id,
# browser UA, and `Sec-Fetch-Site` — can't drift between the two fetch stages.
api_session = ig_api.api_session
_get_json = ig_api.get_json


def list_threads(sess: requests.Session, limit: int = 25) -> None:
    """Print your chats with their id and copy-pasteable chat URL."""
    data = _get_json(sess, "direct_v2/inbox/", {"limit": limit, "thread_message_limit": 1})
    threads = (data.get("inbox") or {}).get("threads") or []
    print(f"{len(threads)} most-recent chat(s):\n")
    for thread in threads:
        users = ", ".join(u.get("username", "?") for u in thread.get("users") or [])
        title = (thread.get("thread_title") or "").strip() or users
        kind = "group" if thread.get("is_group") else "1:1 "
        print(f"  {title[:40]:<40} {kind}  {users[:44]}")
        print(f"    https://www.instagram.com/direct/t/{thread.get('thread_id')}/")


def _media_of(item: dict) -> tuple[dict | None, str]:
    """Return (media object, item_type) for a message, or (None, type) if it carries none."""
    kind = item.get("item_type") or ""
    getter = _MEDIA_PATHS.get(kind)
    return (getter(item) if getter else None), kind


def _is_wanted(media: dict, kind: str, include_stories: bool) -> bool:
    """True if this media should be collected as a reel."""
    if not media or not media.get("code"):
        return False
    if kind == "reel_share":
        return include_stories
    if kind == "media_share":
        # A shared feed post may be an image or a carousel; only videos are reels.
        return media.get("media_type") == config.DM_VIDEO_MEDIA_TYPE
    return True  # `clip` is a Reels video by definition


def iter_shared_reels(
    sess: requests.Session,
    thread_id: str,
    *,
    since: dt.datetime | None = None,
    until: dt.datetime | None = None,
    include_stories: bool = False,
    limit: int | None = None,
):
    """Yield reels shared in a chat, newest first, bounded by [since, until].

    Pages the thread from the newest message backwards. Because the order is
    strictly newest-first, `since` lets us stop paging the moment a page ends
    older than the window instead of reading the entire chat history. `until`
    can only filter (newer messages sit on pages we must pass through anyway).

    Yields dicts with the reel's shortcode/url/author/caption plus who shared it
    and when. De-duplicates by shortcode: the same reel sent twice in a chat is
    one reel.
    """
    cursor: str | None = None
    seen: set[str] = set()
    yielded = 0
    stats = {"messages": 0, "pages": 0, "unavailable": 0, "stories": 0, "non_video": 0}

    for page in range(config.DM_MAX_PAGES):
        params: dict = {"limit": config.DM_PAGE_SIZE}
        if cursor:
            params.update({"cursor": cursor, "direction": "older"})

        thread = _get_json(sess, f"direct_v2/threads/{thread_id}/", params).get("thread") or {}
        items = thread.get("items") or []
        if not items:
            break
        stats["pages"] = page + 1
        stats["messages"] += len(items)

        users = {str(u.get("pk")): u.get("username") for u in thread.get("users") or []}
        users[str(thread.get("viewer_id"))] = "you"
        title = (thread.get("thread_title") or "").strip() or ", ".join(
            u for u in users.values() if u and u != "you"
        )

        page_oldest: dt.datetime | None = None
        for item in items:
            # Message timestamps are microseconds since the epoch.
            shared_at = dt.datetime.fromtimestamp(
                (item.get("timestamp") or 0) / 1_000_000, dt.timezone.utc
            )
            if page_oldest is None or shared_at < page_oldest:
                page_oldest = shared_at

            if until and shared_at > until:
                continue
            if since and shared_at < since:
                continue

            media, kind = _media_of(item)
            if not media:
                # `placeholder` items are shares whose media is gone: deleted
                # post, or an account that went private or blocked you.
                if kind == "placeholder":
                    stats["unavailable"] += 1
                continue
            if not _is_wanted(media, kind, include_stories):
                if kind == "reel_share":
                    stats["stories"] += 1
                elif kind == "media_share":
                    stats["non_video"] += 1
                continue

            code = media["code"]
            if code in seen:
                continue
            seen.add(code)

            taken_at = media.get("taken_at")
            yield {
                "shortcode": code,
                "url": f"https://www.instagram.com/reel/{code}/",
                "owner_username": (media.get("user") or {}).get("username", ""),
                "caption": ((media.get("caption") or {}).get("text") or ""),
                "date_utc": (
                    dt.datetime.fromtimestamp(taken_at, dt.timezone.utc).isoformat()
                    if taken_at else ""
                ),
                "video_url": (media.get("video_versions") or [{}])[0].get("url", ""),
                "shared_by": users.get(str(item.get("user_id")), "?"),
                "shared_at": shared_at.isoformat(),
                "item_type": kind,
                "thread_title": title,
            }
            yielded += 1
            if limit is not None and yielded >= limit:
                stats["stopped"] = "hit --limit"
                yield stats
                return

        # Newest-first ordering means everything beyond this page is older still.
        if since and page_oldest and page_oldest < since:
            stats["stopped"] = f"reached {since.date()} (window start)"
            break
        cursor = thread.get("oldest_cursor")
        if not thread.get("has_older") or not cursor:
            stats["stopped"] = "start of chat"
            break
        time.sleep(config.DM_SLEEP_SECONDS)
    else:
        stats["stopped"] = f"page cap ({config.DM_MAX_PAGES}) — narrow the window with --since"

    yield stats


def _download_video(sess: requests.Session, video_url: str, dest) -> int:
    """Download a reel video to `dest`, returning bytes written."""
    if not video_url:
        raise RuntimeError("Instagram returned no video URL for this share")
    try:
        resp = sess.get(video_url, timeout=60)
        resp.raise_for_status()
        dest.write_bytes(resp.content)
        return len(resp.content)
    except requests.RequestException as exc:
        text = str(exc)
        if "Failed to resolve" in text or "NameResolutionError" in text:
            raise RuntimeError("network/DNS unreachable (check your connection)") from exc
        if "Max retries exceeded" in text or "timed out" in text:
            raise RuntimeError("network timeout / max retries exceeded") from exc
        raise RuntimeError(text.splitlines()[0][:160]) from exc


def _write_url_csv(rows: list[dict], slug: str):
    """Write the collected reels to output/dm_reels_<slug>.csv and return the path."""
    config.OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    path = config.OUTPUT_DIR / f"dm_reels_{slug}.csv"
    fields = ["shortcode", "url", "owner_username", "shared_by", "shared_at",
              "date_utc", "item_type", "caption"]
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return path


def _slugify(text: str) -> str:
    """Filename-safe slug for a chat title."""
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "chat").lower()).strip("-")
    return slug[:48] or "chat"


def run(
    chat: str,
    *,
    since: str | None = None,
    until: str | None = None,
    limit: int | None = None,
    force: bool = False,
    urls_only: bool = False,
    include_stories: bool = False,
) -> None:
    """Fetch every reel shared in one chat within a date window.

    Args:
        chat: chat URL (or bare thread id) — see thread_id_from_url().
        since / until: inclusive YYYY-MM-DD UTC bounds; `since` also stops paging.
        limit: stop after this many reels.
        force: re-download videos that are already on disk.
        urls_only: collect and write the URL list; skip downloads and the manifest.
        include_stories: also keep `reel_share` story shares (not permalinkable).
    """
    thread_id = thread_id_from_url(chat)
    since_dt = parse_day(since) if since else None
    until_dt = parse_day(until, end_of_day=True) if until else None
    if since_dt and until_dt and since_dt > until_dt:
        raise ValueError(f"--since {since} is after --until {until}.")

    sess = api_session()
    window = " ".join(filter(None, [
        f"from {since}" if since else None,
        f"through {until}" if until else None,
    ])) or "entire chat history"
    print(f"Reading chat {thread_id} ({window})...")

    rows: list[dict] = []
    stats: dict = {}
    for entry in iter_shared_reels(
        sess, thread_id,
        since=since_dt, until=until_dt,
        include_stories=include_stories, limit=limit,
    ):
        if "shortcode" not in entry:  # final element is the stats dict
            stats = entry
            break
        rows.append(entry)
        print(f"  {entry['url']}  <- @{entry['shared_by']}  "
              f"{entry['shared_at'][:10]}  ({entry['item_type']})")

    title = rows[0]["thread_title"] if rows else str(thread_id)
    print(
        f"\nFound {len(rows)} reel(s) in {stats.get('messages', 0)} message(s) "
        f"across {stats.get('pages', 0)} page(s). Stopped: {stats.get('stopped', 'n/a')}."
    )
    for key, label in (("unavailable", "share(s) whose media is gone (deleted/private)"),
                       ("stories", "story share(s) skipped (--include-stories to keep)"),
                       ("non_video", "shared post(s) skipped (image/carousel, not a reel)")):
        if stats.get(key):
            print(f"  {stats[key]} {label}")

    if not rows:
        return

    csv_path = _write_url_csv(rows, _slugify(title))
    print(f"Wrote {len(rows)} URL(s) -> {csv_path}")

    if urls_only:
        print("--urls-only: skipped downloads and the manifest.")
        return

    # --- Download + checkpoint into the shared manifest ------------------
    config.VIDEO_DIR.mkdir(parents=True, exist_ok=True)
    df = manifest.load()
    tick = Ticker(unit="reel")
    total_bytes = 0
    skipped = 0

    for entry in rows:
        shortcode = entry["shortcode"]
        video_path = config.VIDEO_DIR / f"{shortcode}.mp4"
        record = {
            "shortcode": shortcode,
            "url": entry["url"],
            "owner_username": entry["owner_username"],
            "date_utc": entry["date_utc"],
            "caption": entry["caption"],
            "video_path": str(video_path),
            "source": f"dm:{entry['thread_title']}",
        }

        # Fast-resume, same rule as fetch.py: the video file on disk is the
        # resume key. This is also what keeps a soft-deleted reel deleted.
        if not force and video_path.exists():
            df = manifest.upsert(df, record)
            skipped += 1
            continue

        tick.start(f"{shortcode} — @{entry['owner_username']} — downloading...")
        try:
            size = _download_video(sess, entry["video_url"], video_path)
        except RuntimeError as exc:  # noqa: BLE001 — one bad video can't kill the run
            record["video_path"] = ""
            df = manifest.upsert(df, record)
            manifest.save(df)
            tick.fail(str(exc))
            time.sleep(config.FETCH_SLEEP_SECONDS)
            continue

        df = manifest.upsert(df, record)
        manifest.save(df)  # checkpoint after every reel
        total_bytes += size
        tick.done(f"{fmt_size(size)}  (total {fmt_size(total_bytes)})")
        time.sleep(config.FETCH_SLEEP_SECONDS)

    if skipped:
        manifest.save(df)
        print(f"Skipped {skipped} reel(s) already downloaded.")
    tick.summary()
    if total_bytes:
        print(f"Downloaded {fmt_size(total_bytes)} to {config.VIDEO_DIR}.")
    print("Next: python pipeline.py transcribe && python pipeline.py categorize")


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        sys.exit("usage: python fetch_dm.py <chat-url|thread-id> [YYYY-MM-DD since] [YYYY-MM-DD until]")
    run(sys.argv[1], since=sys.argv[2] if len(sys.argv) > 2 else None,
        until=sys.argv[3] if len(sys.argv) > 3 else None)
