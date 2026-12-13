"""Stage 2 — Fetch saved reels: captions, metadata, and video files.

Iterates your saved posts, keeps the video reels, records caption/metadata into
the manifest, and downloads each video to data/videos/<shortcode>.mp4. Every
reel is checkpointed to the CSV immediately so a partial/interrupted run keeps
its progress and can be resumed.

Reads the saved feed through Instagram's private web API (`ig_api.py`) rather
than Instaloader, because Instagram retired the GraphQL endpoint Instaloader
uses — see that module's docstring. A welcome side effect: the saved-feed
payload already embeds the full media object (shortcode, owner, caption,
`taken_at` *and* signed CDN video URLs), so there is **no per-reel metadata
call** any more — one request per ~50 reels, then plain downloads. That also
makes fetch work for reels whose author has since gone private, exactly as in
`fetch_dm.py`.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone

import requests

import config
import ig_api
import manifest
from progress import Ticker, fmt_size


def _short_error(exc: Exception) -> str:
    """Condense noisy network tracebacks into a one-line, human cause.

    Connection failures surface as long HTTPSConnectionPool /
    NameResolutionError strings; collapse the common ones so the log stays
    readable instead of dumping a multi-line stack per failed reel.
    """
    text = str(exc)
    if "Failed to resolve" in text or "NameResolutionError" in text:
        return "network/DNS unreachable (check your connection)"
    if "Max retries exceeded" in text or "timed out" in text:
        return "network timeout / max retries exceeded"
    if "No scheme supplied" in text or "Invalid URL 'None'" in text:
        return "Instagram returned no video URL for this post"
    # Fall back to the first line only, trimmed, so we never dump a stack.
    return text.splitlines()[0][:160]


def _download_video(sess: requests.Session, video_url: str, dest) -> int:
    """Download a reel video to `dest`. Returns bytes written."""
    try:
        resp = sess.get(video_url, timeout=120)
        resp.raise_for_status()
        dest.write_bytes(resp.content)
        return len(resp.content)
    except Exception as exc:  # noqa: BLE001 — one bad video shouldn't kill the run
        raise RuntimeError(_short_error(exc)) from exc


def _iter_saved_media(sess: requests.Session):
    """Yield each saved post's media object, newest first.

    Pages with the opaque `next_max_id` cursor the API hands back, bounded by
    `config.SAVED_MAX_PAGES` so an enormous saved feed can't loop unbounded.
    """
    max_id: str | None = None
    for _ in range(config.SAVED_MAX_PAGES):
        params: dict = {"count": config.SAVED_PAGE_SIZE}
        if max_id:
            params["max_id"] = max_id

        data = ig_api.get_json(sess, "feed/saved/posts/", params)
        items = data.get("items") or []
        if not items:
            return

        for item in items:
            # Saved entries wrap the post as {"media": {...}}.
            yield item.get("media") or item

        max_id = data.get("next_max_id")
        if not data.get("more_available") or not max_id:
            return
        time.sleep(config.FETCH_SLEEP_SECONDS)  # be polite to Instagram


def _video_url(media: dict) -> str | None:
    """Best available signed CDN URL for a video, or None."""
    versions = media.get("video_versions") or []
    return versions[0].get("url") if versions else None


def _date_utc(media: dict) -> str:
    """`taken_at` epoch -> naive-UTC isoformat, matching rows written previously."""
    taken_at = media.get("taken_at")
    if not taken_at:
        return ""
    return (
        datetime.fromtimestamp(int(taken_at), tz=timezone.utc)
        .replace(tzinfo=None)
        .isoformat()
    )


def run(limit: int | None = None, force: bool = False) -> None:
    """Fetch saved reels into the manifest.

    Args:
        limit: stop after collecting this many reels (None = all).
        force: re-download videos even if the file already exists.
    """
    sess = ig_api.api_session()
    config.VIDEO_DIR.mkdir(parents=True, exist_ok=True)
    df = manifest.load()

    logged_in, username = ig_api.session_status(sess)
    print(f"Fetching saved posts for @{username or 'you'}...")

    tick = Ticker(unit="reel")
    total_bytes = 0
    skipped = 0
    for media in _iter_saved_media(sess):
        if limit is not None and tick.n >= limit:
            break

        # Keep only video reels; skip image posts and image sidecars.
        if media.get("media_type") != config.IG_VIDEO_MEDIA_TYPE:
            continue

        shortcode = media.get("code")
        if not shortcode:
            continue
        video_path = config.VIDEO_DIR / f"{shortcode}.mp4"

        # Fast-resume: if the video is already downloaded, skip it WITHOUT a
        # download or politeness sleep. This lets an interrupted fetch re-run
        # cheaply — it flies past everything already fetched instead of
        # re-downloading it for minutes.
        #
        # This is also what makes a soft-delete (review stage) stick: the reel is
        # still saved on Instagram, but its mp4 is still on disk, so fetch skips
        # it rather than resurrecting it. Anything that deletes video files must
        # therefore also keep the manifest row marked deleted, or the next fetch
        # will download it all over again.
        if not force and video_path.exists():
            skipped += 1
            continue

        if skipped:
            print(f"Resuming — skipped {skipped} already-downloaded reel(s).")
            skipped = 0

        owner = (media.get("user") or {}).get("username") or f"user_{media.get('user_id', '?')}"

        record = {
            "shortcode": shortcode,
            "url": f"https://www.instagram.com/reel/{shortcode}/",
            "owner_username": owner,
            "date_utc": _date_utc(media),
            "caption": (media.get("caption") or {}).get("text") or "",
            "video_path": str(video_path),
            "source": config.SOURCE_SAVED,  # fetch_dm.py writes "dm:<chat title>"
        }

        tick.start(f"{shortcode} — @{owner} — downloading...")
        url = _video_url(media)
        try:
            if not url:
                raise RuntimeError("Instagram returned no video URL for this post")
            size = _download_video(sess, url, video_path)
        except RuntimeError as exc:  # already condensed to a one-line cause
            # Record metadata anyway; transcript stage will skip missing files.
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
        time.sleep(config.FETCH_SLEEP_SECONDS)  # be polite to Instagram

    if skipped and tick.n == 0:
        print(f"Skipped {skipped} already-downloaded reel(s); nothing new to fetch.")
    tick.summary()
    print(f"Downloaded {fmt_size(total_bytes)} to {config.VIDEO_DIR}.")


if __name__ == "__main__":
    run()
