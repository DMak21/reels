"""Stage 8 — Offline iPad review studio: watch, classify, delete.

Builds a self-contained bundle you copy to your iPad and use with no server and
no network:

    output/ReelsReview/
        index.html          the app (all reel text inlined — see below)
        videos/<sc>.mp4     hardlinks to data/videos, so the bundle is ~free

**The UI is built to the "Reel Library Review Studio" Figma design and targets
iPad landscape only** — it replaced an earlier phone-style vertical swipe feed.
One screen, three columns: a sidebar that picks the *queue* (Review inbox / All
reels / Categories / Trash), a player card with real transport controls plus a
transcript card, and a review inspector showing the classifier's category and
confidence next to the category you assign. You review one reel at a time and
move with Previous/Next or the arrow keys.

Because the design is a fixed 1366x1024 canvas (exactly iPad Pro 12.9"
landscape), the page scales that canvas uniformly to fit the screen rather than
reflowing: every iPad gets the same layout, just smaller. There is deliberately
no phone/narrow breakpoint. A happy consequence of the one-reel-at-a-time model
is that at most ONE <video> is ever in the DOM, which is what the old feed
needed explicit windowing to achieve.

Round-tripping edits — the iPad can't write to reels.csv, so:

    1. review          builds the bundle; you copy it to the iPad once
    2. (on the iPad)   review reels; tap Export edits to save a review-*.json
    3.                 drop that file into data/review-inbox/
    4. review          imports the inbox into reels.csv, then rebuilds

Import is **per-reel last-write-wins** on the `updated_at` timestamp vs. the
manifest's `reviewed_at`, which makes it idempotent and order-independent: you
can import the phone's file and the desktop's in either order, twice, and they
converge. That's what makes the JSON a shared source of truth rather than a
one-way patch — the same reason manifest.save() merges instead of overwriting.

Everything here is local; nothing is uploaded.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import config
import manifest
# These three are genuinely shared page-building helpers; reuse rather than fork.
from gallery import _clip, _embed_json
from progress import Progress, fmt_size
from transcribe import NO_SPEECH

# Written into `confidence` when a human assigns the category, matching the
# convention relabel.py already established.
HUMAN_CONFIDENCE = "1.0"

REVIEW_JSON_VERSION = 1


# --- Timestamps -----------------------------------------------------------
def _parse_ts(value):
    """Parse an ISO-8601 timestamp to an aware UTC datetime, or None.

    Tolerates the trailing 'Z' that JavaScript's toISOString() emits and
    naive strings (assumed UTC), so hand-edited files still compare correctly.
    """
    if manifest.is_empty(value):
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# --- Import: merge exported review JSON back into the manifest ------------
def _apply_review(df, by_shortcode, reels: dict, stats: Counter) -> bool:
    """Apply one file's reel entries to df. Returns True if anything changed.

    Last-write-wins per reel: an entry is applied only if its `updated_at` is
    newer than the manifest's `reviewed_at`. Re-importing the same file is
    therefore a no-op, and importing two devices' files converges regardless of
    order.
    """
    changed = False
    for shortcode, entry in reels.items():
        idx = by_shortcode.get(str(shortcode))
        if idx is None:
            stats["unknown"] += 1
            continue
        if not isinstance(entry, dict):
            stats["malformed"] += 1
            continue

        incoming = _parse_ts(entry.get("updated_at"))
        if incoming is None:
            stats["malformed"] += 1
            continue
        existing = _parse_ts(df.at[idx, "reviewed_at"])
        if existing is not None and incoming <= existing:
            stats["older"] += 1
            continue

        category = entry.get("category")
        if not manifest.is_empty(category):
            df.at[idx, "category"] = str(category)
            df.at[idx, "confidence"] = HUMAN_CONFIDENCE
        # Always written as an explicit "1"/"0": manifest.save() only overlays
        # NON-empty cells, so a blank could never clear a previous "1" and an
        # undelete would silently do nothing.
        df.at[idx, "deleted"] = "1" if entry.get("deleted") else "0"
        df.at[idx, "reviewed_at"] = incoming.isoformat(timespec="seconds").replace("+00:00", "Z")
        stats["applied"] += 1
        changed = True
    return changed


def import_inbox(df) -> bool:
    """Merge every data/review-inbox/*.json into df. Returns True if changed.

    Consumed files move to review-inbox/applied/ so a later run doesn't rescan
    them — but because the merge is idempotent, re-importing one by hand is
    harmless if you want to.
    """
    inbox = config.REVIEW_INBOX
    files = sorted(inbox.glob("*.json")) if inbox.exists() else []
    if not files:
        return False

    by_shortcode = {str(sc): idx for idx, sc in df["shortcode"].items()}
    stats: Counter[str] = Counter()
    changed = False

    for path in files:
        try:
            payload = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:  # noqa: PERF203 — report and skip
            print(f"  ! {path.name}: unreadable ({exc}); leaving it in the inbox.")
            continue

        version = payload.get("version")
        if version != REVIEW_JSON_VERSION:
            print(f"  ! {path.name}: unsupported version {version!r}; leaving it in the inbox.")
            continue

        reels = payload.get("reels") or {}
        before = stats["applied"]
        if _apply_review(df, by_shortcode, reels, stats):
            changed = True
        device = payload.get("device", "?")
        print(f"  {path.name}: {stats['applied'] - before} applied (from {device})")

        applied_dir = inbox / "applied"
        applied_dir.mkdir(parents=True, exist_ok=True)
        path.replace(applied_dir / path.name)

    if changed:
        manifest.save(df)

    print(
        f"Imported {stats['applied']} review edit(s) from {len(files)} file(s): "
        f"{stats['older']} older-than-manifest skipped, "
        f"{stats['unknown']} unknown shortcode(s), {stats['malformed']} malformed."
    )
    if not changed:
        print("  Nothing new — manifest already up to date.")
    return changed


def pull_remote(df, url: str | None = None) -> bool:
    """Merge the Worker's D1 edit store into df. Returns True if changed.

    The online counterpart of `import_inbox`: same payload shape, same
    `_apply_review` merge, so there is exactly ONE last-write-wins rule in the
    project rather than a second one that drifts. D1 is the transport; the
    manifest stays the source of truth.

    Auth is the interesting part. The Worker sits behind Cloudflare Access,
    which is a browser login flow — a CLI cannot complete it. The supported
    non-browser path is an Access **service token**, sent as two headers, so
    that is what this reads from the environment. Without it Access answers
    302 to its login page and we would otherwise "succeed" at parsing HTML as
    JSON, so a redirect is reported as the configuration error it is.
    """
    import urllib.error
    import urllib.request

    base = (url or config.web_base_url() or "").rstrip("/")
    if not base:
        print(
            "No Worker URL. Pass --url https://<worker>.workers.dev, export "
            "REELS_WEB_URL, or add \"web_url\" to data/d1.json."
        )
        return False

    client_id = os.environ.get("CF_ACCESS_CLIENT_ID", "").strip()
    client_secret = os.environ.get("CF_ACCESS_CLIENT_SECRET", "").strip()
    if not (client_id and client_secret):
        print(
            "No Cloudflare Access service token in the environment.\n"
            "  The Worker is gated by Access, which a CLI cannot log into "
            "interactively.\n"
            "  Create one: dashboard > Zero Trust > Access > Service Auth > "
            "Create service token,\n"
            "  add it to the Worker's Access policy (Include > Service Auth), "
            "then export:\n"
            "    export CF_ACCESS_CLIENT_ID=... CF_ACCESS_CLIENT_SECRET=..."
        )
        return False

    req = urllib.request.Request(  # noqa: S310 — https URL from our own config
        f"{base}/api/edits",
        headers={
            "CF-Access-Client-Id": client_id,
            "CF-Access-Client-Secret": client_secret,
            "Accept": "application/json",
            "User-Agent": "reels-pipeline/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310
            # A 302 here means Access did not accept the token and is trying to
            # send us to a login page. urllib follows redirects, so check where
            # we ended up rather than trusting the status.
            if "cloudflareaccess.com" in resp.geturl():
                print(
                    "Cloudflare Access rejected the service token (redirected to "
                    "its login page).\n  Add the token to the Worker's Access "
                    "policy under Include > Service Auth."
                )
                return False
            ctype = resp.headers.get("content-type", "")
            body = resp.read()
            if "json" not in ctype:
                print(f"Expected JSON from {base}/api/edits, got {ctype or 'nothing'}.")
                return False
            payload = json.loads(body)
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:200].decode("utf-8", "replace").strip()
        print(f"HTTP {exc.code} from {base}/api/edits: {detail}")
        return False
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        print(f"Could not read {base}/api/edits: {exc}")
        return False

    version = payload.get("version")
    if version != REVIEW_JSON_VERSION:
        print(f"Server payload version {version!r} != {REVIEW_JSON_VERSION}; not importing.")
        return False

    reels = payload.get("reels") or {}
    if not reels:
        print("Server has no review edits yet.")
        return False

    by_shortcode = {str(sc): idx for idx, sc in df["shortcode"].items()}
    stats: Counter[str] = Counter()
    changed = _apply_review(df, by_shortcode, reels, stats)
    if changed:
        manifest.save(df)

    print(
        f"Pulled {len(reels)} edit(s) from the server: {stats['applied']} applied, "
        f"{stats['older']} older-than-manifest skipped, "
        f"{stats['unknown']} unknown shortcode(s), {stats['malformed']} malformed."
    )
    if not changed:
        print("  Nothing new — manifest already up to date.")
    return changed


# --- Build: page data ----------------------------------------------------
def _category_names(df) -> list[str]:
    """Assignable categories: the discovered taxonomy, then any extras in use.

    Taxonomy order first (it's the order you think about the library in), then
    any category present in the manifest but not in categories.json — which is
    how a category you invented on the phone survives a rebuild.
    """
    names: list[str] = []
    if config.CATEGORIES_PATH.exists():
        try:
            taxonomy = json.loads(config.CATEGORIES_PATH.read_text())
            names = [c["name"] for c in taxonomy if c.get("name")]
        except (OSError, json.JSONDecodeError, TypeError):
            names = []

    seen = set(names)
    extras = sorted(
        {
            str(c)
            for c in df["category"]
            if not manifest.is_empty(c)
            and str(c) not in seen
            and str(c) not in (config.UNCATEGORIZED_LABEL, config.INSUFFICIENT_LABEL)
        }
    )
    return names + extras


def _reel_data(df) -> list[dict]:
    """Compact per-reel records for the app.

    Keys are short and the video path is derived from the shortcode in JS —
    at 1500 reels those two choices save a few hundred KB of inlined JSON.
    Soft-deleted reels ARE included so the Deleted view can undo them.
    """
    out = []
    for _, row in df.iterrows():
        transcript = row.get("transcript", "")
        if not manifest.is_empty(transcript) and str(transcript).strip() == NO_SPEECH:
            transcript = ""
        category = row.get("category")
        date = row.get("date_utc")
        confidence = row.get("confidence")
        out.append({
            "sc": str(row["shortcode"]),
            "o": "" if manifest.is_empty(row.get("owner_username")) else str(row["owner_username"]),
            "c": _clip(row.get("caption", ""), config.REVIEW_CAP_CAPTION),
            "t": _clip(transcript, config.REVIEW_CAP_TRANSCRIPT),
            "cat": None if manifest.is_empty(category) else str(category),
            # The classifier's own score, shown in the inspector's confidence
            # chip. Kept as the raw string so "1.0" (a human label, per
            # HUMAN_CONFIDENCE) stays distinguishable from a real model score.
            "conf": None if manifest.is_empty(confidence) else str(confidence),
            "v": not manifest.is_empty(row.get("video_path")),
            "del": manifest.is_deleted(row.get("deleted")),
            "rev": None if manifest.is_empty(row.get("reviewed_at")) else str(row["reviewed_at"]),
            # Full timestamp, not just the day: the inbox sorts newest-first on
            # it, and same-day reels need a real order. The UI shows [:10].
            "d": "" if manifest.is_empty(date) else str(date)[:19],
        })
    return out


def _needs_review(row) -> bool:
    """True for rows the app's "Review inbox" queue would show.

    Mirrors `needsReview()` in the app template: live, no human decision yet,
    and either no category or one of the two fallback labels. Kept in sync by
    hand — if you change one, change the other.
    """
    if manifest.is_deleted(row.get("deleted")):
        return False
    if not manifest.is_empty(row.get("reviewed_at")):
        return False
    category = row.get("category")
    return manifest.is_empty(category) or str(category) in (
        config.UNCATEGORIZED_LABEL,
        config.INSUFFICIENT_LABEL,
    )


def _assert_unique_ids(html: str) -> None:
    """Fail the build on a duplicate id= in the page.

    Not pedantry: the app reads its data with getElementById, which returns the
    FIRST match in document order. A data block sharing an id with an element
    above it hands JSON.parse an empty string, which throws at the top of the
    script and leaves a page that renders but does nothing — silent and
    genuinely confusing to diagnose. Cheap to assert, so assert it.
    """
    ids = re.findall(r'\bid="([^"]+)"', html)
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise ValueError(
            f"duplicate id(s) in the review template: {dupes}. "
            "getElementById returns only the first — rename one."
        )


def build_html(df, remote_delete: bool = False, remote_edits: bool = False) -> str:
    """Render the review app. All reel text is inlined (see _TEMPLATE notes).

    Args:
        remote_delete: bake in "moving a reel to trash should also DELETE its
            video from the origin". Only `web.py` passes True — the origin that
            understands DELETE is the Cloudflare Worker. The offline bundle's
            `serve.py` has no DELETE handler and would answer 501, so the
            feature is a baked flag rather than something the page tries and
            discovers: a bundle on a plane must not fire doomed requests, and
            the same page HTML is used in both places.
        remote_edits: bake in "push each label to the origin's D1 store and
            pull others' labels on load". Same reasoning as above and the same
            single-template rule: only `web.py` passes True, and only once the
            D1 database actually exists. localStorage stays the app's own
            source of state either way — D1 is a sync channel layered over it,
            never a prerequisite for the UI working.
    """
    html = (
        _TEMPLATE
        .replace("/*__REELS__*/null", _embed_json(_reel_data(df)))
        .replace("/*__CATS__*/null", _embed_json(_category_names(df)))
        .replace("/*__FALLBACKS__*/null", _embed_json(
            [config.UNCATEGORIZED_LABEL, config.INSUFFICIENT_LABEL]))
        .replace("/*__REMOTEDEL__*/false", "true" if remote_delete else "false")
        .replace("/*__REMOTEEDITS__*/false", "true" if remote_edits else "false")
        .replace("__VERSION__", str(REVIEW_JSON_VERSION))
        .replace("__GENERATED__", _now_iso())
    )
    _assert_unique_ids(html)
    return html


# --- Build: bundle -------------------------------------------------------
def _link_or_copy(src: Path, dest: Path) -> tuple[bool, int]:
    """Hardlink src -> dest, falling back to a copy. Returns (copied?, bytes).

    Hardlinks make the bundle free on the same APFS volume. They fail across
    volumes and in iCloud Drive, where a real copy is the only option.
    Symlinks are deliberately NOT used: Finder won't transfer them to a device.
    """
    try:
        os.link(src, dest)
        return False, src.stat().st_size
    except OSError:
        shutil.copy2(src, dest)
        return True, src.stat().st_size


def sync_video_farm(df, videos: Path) -> dict:
    """Mirror every live reel's mp4 into `videos` as <shortcode>.mp4.

    Shared by the offline bundle (stage `review`) and the online origin (stage
    `web`), which need the *same* set of files under the *same* names — the page
    asks for `videos/<shortcode>.mp4` either way, so one builder keeps the two
    from drifting. Hardlinks make it ~free; see `_link_or_copy`.

    The farm is also the upload manifest for `web`: syncing this directory to
    R2 uploads exactly the reels the page can ask for, and nothing else, so
    soft-deleted reels cost no remote storage.

    Returns a summary dict for the caller to report.
    """
    videos.mkdir(parents=True, exist_ok=True)

    live = manifest.active(df)
    wanted = {}
    for _, row in live.iterrows():
        src = manifest.video_file(row)
        if src is not None:
            wanted[f"{row['shortcode']}.mp4"] = src

    # Refuse to prune when NOTHING resolved but the manifest says videos exist:
    # that is a path problem (e.g. the project folder moved), not 1700 deletions,
    # and pruning on it would empty the farm — the upload manifest for R2.
    has_paths = sum(not manifest.is_empty(r.get("video_path")) for _, r in live.iterrows())
    if has_paths and not wanted:
        raise RuntimeError(
            f"{has_paths} live reel(s) have a video_path but none resolved to a "
            f"file (looked in the stored path and {config.VIDEO_DIR}). Refusing "
            "to prune the video farm."
        )

    # Drop stale links (reels deleted since the last build) so the farm
    # doesn't grow forever and the device copy stays in step.
    stale = [p for p in videos.iterdir() if p.is_file() and p.name not in wanted]
    for p in stale:
        p.unlink()

    todo = [(name, src) for name, src in wanted.items() if not (videos / name).exists()]
    copied_files, linked_files, total_bytes, failed = 0, 0, 0, 0

    # Hardlinking 1500 files is instant, so per-item progress would just be
    # noise; a real copy moves gigabytes and needs it. Probe the first file to
    # find out which we're doing, then pick the reporting to match.
    prog = None
    for i, (name, src) in enumerate(todo):
        if prog:
            prog.start(name)
        try:
            copied, size = _link_or_copy(src, videos / name)
        except OSError as exc:  # noqa: BLE001 — one bad file shouldn't kill the build
            failed += 1
            if prog:
                prog.fail(str(exc))
            else:
                print(f"  ! {name}: {exc}")
            continue
        total_bytes += size
        if copied:
            copied_files += 1
        else:
            linked_files += 1
        if prog:
            prog.done(fmt_size(size))
        elif i == 0 and copied:
            # Cross-volume or iCloud target: this is a real byte-for-byte copy.
            print(
                f"Hardlinks unavailable here — copying {len(todo)} video(s) "
                f"({fmt_size(sum(s.stat().st_size for _, s in todo))}). This will take a while."
            )
            prog = Progress(len(todo), unit="video")
            prog.n = 1  # the probe file above already counts

    if prog:
        prog.summary()

    detail = f"{linked_files} hardlinked" if linked_files else ""
    if copied_files:
        detail = (detail + ", " if detail else "") + f"{copied_files} copied ({fmt_size(total_bytes)})"
    return {
        "wanted": len(wanted),
        "stale": len(stale),
        "failed": failed,
        "detail": detail,
        "names": sorted(wanted),
    }


def build_bundle(df, bundle_dir: Path) -> Path:
    """Write index.html + videos/ into bundle_dir. Skips soft-deleted reels."""
    videos = bundle_dir / "videos"
    videos.mkdir(parents=True, exist_ok=True)

    (bundle_dir / "index.html").write_text(build_html(df))
    # iOS won't load videos/ from a file:// page, so the bundle carries its own
    # server — that's what makes offline review possible at all.
    (bundle_dir / "serve.py").write_text(_SERVE_SCRIPT)
    (bundle_dir / "README.txt").write_text(_BUNDLE_README)

    # diag.html plays one real reel and reports readyState / codec support /
    # play() rejection, so a phone that shows text but no video can be diagnosed
    # on the phone instead of guessed at from here.
    live_with_video = [
        str(r["shortcode"]) for _, r in manifest.active(df).iterrows()
        if manifest.video_file(r) is not None
    ]
    if live_with_video:
        (bundle_dir / "diag.html").write_text(
            _DIAG_TEMPLATE.replace("__SAMPLE__", f"{live_with_video[0]}.mp4")
        )

    farm = sync_video_farm(df, videos)
    print(
        f"Bundle at {bundle_dir}: {farm['wanted']} video(s)"
        + (f" — {farm['detail']}" if farm["detail"] else " — all already present")
        + (f", {farm['stale']} stale removed" if farm["stale"] else "")
        + (f", {farm['failed']} failed" if farm["failed"] else "")
        + "."
    )
    return bundle_dir


# A standalone page that reports why a video won't play on THIS device. Video
# failures on iOS are near-silent — Low Power Mode refuses autoplay, an
# unsupported codec gives an empty element, a zero-height slide hides it — and
# none of that shows up in the app's UI. Rather than guess, open /diag.html on
# the phone and read the numbers. Written into every bundle; costs ~4KB.
_DIAG_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Reel Review — video diagnostics</title>
<style>
  body { font: 14px/1.5 -apple-system, system-ui, sans-serif; margin: 0; padding: 16px;
         background: #000; color: #eee; }
  h1 { font-size: 17px; margin: 0 0 4px; }
  .sub { opacity: .55; font-size: 12px; margin-bottom: 14px; }
  video { width: 100%; max-width: 360px; background: #222; border-radius: 10px; }
  table { width: 100%; border-collapse: collapse; margin-top: 12px; font-size: 13px; }
  td { padding: 5px 4px; border-bottom: 1px solid rgba(255,255,255,.12);
       vertical-align: top; word-break: break-word; }
  td:first-child { opacity: .55; width: 42%; }
  .ok { color: #4ade80; } .bad { color: #f87171; } .warn { color: #fbbf24; }
  #log { margin-top: 12px; font: 11px/1.5 ui-monospace, monospace; opacity: .75;
         white-space: pre-wrap; max-height: 28vh; overflow-y: auto; }
  button { margin-top: 12px; padding: 11px 16px; font-size: 15px; border: none;
           border-radius: 10px; background: #fff; color: #000; font-weight: 600; }
  .verdict { margin-top: 14px; padding: 11px; border-radius: 10px; font-size: 14px;
             background: rgba(255,255,255,.09); }
</style>
</head>
<body>
<h1>Video diagnostics</h1>
<div class="sub">Reports why a reel won't play on this device. Reel: <span id="sc"></span></div>

<video id="v" src="videos/__SAMPLE__" playsinline muted loop preload="auto"></video>
<button id="try">Tap to play (with sound)</button>

<table id="t"></table>
<div class="verdict" id="verdict">Running…</div>
<div id="log"></div>

<script>
var v = document.getElementById('v'), rows = [], log = [], events = {};
document.getElementById('sc').textContent = '__SAMPLE__';

function put(k, val, cls) { rows.push([k, val, cls || '']); render(); }
function render() {
  document.getElementById('t').innerHTML = rows.map(function (r) {
    return '<tr><td>' + r[0] + '</td><td class="' + r[2] + '">' + r[1] + '</td></tr>';
  }).join('');
}
function note(s) {
  log.push(s);
  document.getElementById('log').textContent = log.join('\n');
}

// Record every media event so we can see how far loading actually got.
['loadstart','durationchange','loadedmetadata','loadeddata','progress','canplay',
 'canplaythrough','playing','waiting','stalled','suspend','abort','error','emptied']
  .forEach(function (n) {
    v.addEventListener(n, function () { events[n] = (events[n] || 0) + 1; note('event: ' + n); });
  });

var ERR = {1:'ABORTED', 2:'NETWORK', 3:'DECODE (codec unsupported)', 4:'SRC_NOT_SUPPORTED'};

function report() {
  rows = [];
  put('User agent', navigator.userAgent);
  put('Page origin', location.origin + (location.protocol === 'file:' ? ' — file:// will NOT work' : ''),
      location.protocol === 'file:' ? 'bad' : 'ok');
  put('Viewport', window.innerWidth + ' x ' + window.innerHeight);
  var r = v.getBoundingClientRect();
  put('Video box', Math.round(r.width) + ' x ' + Math.round(r.height),
      (r.width < 2 || r.height < 2) ? 'bad' : 'ok');
  put('Intrinsic size', v.videoWidth + ' x ' + v.videoHeight,
      v.videoWidth ? 'ok' : 'bad');
  put('readyState', v.readyState + ' (' + ['NOTHING','METADATA','CURRENT_DATA','FUTURE_DATA','ENOUGH_DATA'][v.readyState] + ')',
      v.readyState >= 2 ? 'ok' : 'bad');
  put('networkState', v.networkState + ' (' + ['EMPTY','IDLE','LOADING','NO_SOURCE'][v.networkState] + ')',
      v.networkState === 3 ? 'bad' : '');
  put('duration', isNaN(v.duration) ? 'unknown' : v.duration.toFixed(1) + 's');
  put('paused / muted', v.paused + ' / ' + v.muted);
  put('canPlayType mp4/h264', v.canPlayType('video/mp4; codecs="avc1.42E01E, mp4a.40.2"') || 'NO',
      v.canPlayType('video/mp4; codecs="avc1.42E01E, mp4a.40.2"') ? 'ok' : 'bad');
  put('error', v.error ? (ERR[v.error.code] || v.error.code) + ' — ' + (v.error.message || '') : 'none',
      v.error ? 'bad' : 'ok');
  put('events seen', Object.keys(events).join(', ') || 'NONE', Object.keys(events).length ? '' : 'bad');

  var vd = document.getElementById('verdict');
  if (location.protocol === 'file:') {
    vd.innerHTML = '<b class="bad">file:// origin.</b> iOS blocks relative subresources. ' +
      'Serve the folder: <code>python3 serve.py</code>';
  } else if (v.error && v.error.code === 3) {
    vd.innerHTML = '<b class="bad">Codec not supported.</b> The mp4 needs re-encoding to H.264/AAC.';
  } else if (v.error && v.error.code === 4) {
    vd.innerHTML = '<b class="bad">Source not supported.</b> Check the URL returns video/mp4 and a 206.';
  } else if (v.error && v.error.code === 2) {
    vd.innerHTML = '<b class="bad">Network error.</b> The server dropped the request or ranges are wrong.';
  } else if (v.readyState === 0 && v.networkState === 3) {
    vd.innerHTML = '<b class="bad">No source.</b> The URL 404d — check videos/ is present.';
  } else if (v.readyState >= 2 && v.videoWidth > 0) {
    vd.innerHTML = '<b class="ok">The video decodes fine.</b> ' + (v.paused
      ? 'It is PAUSED — autoplay was refused (Low Power Mode does this). ' +
        'Tap the button above: if it plays, autoplay is the problem, not the video.'
      : 'It is playing. Video works on this device.');
  } else {
    vd.innerHTML = '<b class="warn">Still loading.</b> Reload if this persists — ' +
      'it usually means the request is stalling.';
  }
}

// Autoplay attempt, mirroring what the app does.
v.play().then(function () { note('play() resolved (autoplay allowed)'); })
        .catch(function (e) { note('play() REJECTED: ' + e.name + ' — ' + e.message); });

document.getElementById('try').addEventListener('click', function () {
  v.muted = false;
  v.play().then(function () { note('gesture play() resolved — autoplay policy was the blocker'); report(); })
          .catch(function (e) { note('gesture play() REJECTED: ' + e.name + ' — ' + e.message); report(); });
});

// Fetch the file directly to separate "server problem" from "video problem".
fetch('videos/__SAMPLE__', { headers: { Range: 'bytes=0-1023' } })
  .then(function (res) {
    note('range fetch: HTTP ' + res.status + ' ' +
         (res.headers.get('content-range') || '(no Content-Range)') +
         ' type=' + res.headers.get('content-type'));
    if (res.status !== 206) note('  ^ expected 206; iOS needs range support to play video');
  })
  .catch(function (e) { note('range fetch FAILED: ' + e.message); });

setTimeout(report, 1200);
setTimeout(report, 4000);
v.addEventListener('loadeddata', report);
v.addEventListener('error', report);
</script>
</body>
</html>
"""


_BUNDLE_README = """Reel Review — offline bundle
=============================

Do NOT open index.html by tapping it. You will get the full page with an EMPTY
video. This is not a bug to work around: no browser — iOS or desktop — will load
local video files from a file:// page. The reel text is all inlined so it shows
up, which makes the failure look like a video problem rather than a protocol
one. The page needs to come from an http:// address. Pick one of the two
options below.

OPTION 1 — NOTHING TO COPY, NOTHING TO INSTALL (easiest)
--------------------------------------------------------
Leave the bundle on the Mac and let the iPad reach it over Wi-Fi.

  On the Mac:   python pipeline.py review --serve 8000
  On the iPad:  open the http://<mac-ip>:8000/ URL it prints, in Safari

Both devices must be on the same Wi-Fi and the Mac must stay awake. Note this
serves to your whole local network with no password, so don't leave it running
on shared or public Wi-Fi.

OPTION 2 — FULLY OFFLINE ON THE IPAD (flights)
----------------------------------------------
Once this folder is on the iPad, there are two ways to watch with no network at
all. Try BOTH before you need them — see "TEST IT ON THE GROUND" below.

2a. No app, no terminal: tap index.html in Files to open it, then press
    "Load videos from Files" in the empty player. Open this bundle's videos
    folder, Select All, Open. The reels then play for the rest of the session.

    Why this works when tapping index.html alone doesn't: a file you pick
    yourself is handed to the page with your explicit permission, so it is not
    a blocked local subresource. You have to re-pick after closing the page,
    and it depends on iOS allowing a file picker in its HTML preview — which
    is exactly why you should test it first.

2b. A local web-server app (most reliable): install any iOS app that serves a
    folder over http — the GUI ones have a folder picker and a Start button,
    no terminal, unlike a-Shell. Point it at this folder, press Start, open the
    http://localhost:... URL it shows. Everything works normally, including
    seeking.

    Whatever serves it must support HTTP Range requests — Safari asks for byte
    ranges before it will play or seek an mp4. serve.py here does; most server
    apps do too.

TEST IT ON THE GROUND
---------------------
Before the flight, put the iPad in Airplane Mode and confirm a reel actually
plays and that "Export edits" produces a file. Do not find out at 30,000 feet.
Your edits are saved in the browser as you go, so you can export them after
you land — but only if the page loaded in the first place.

ON a Mac / PC / Android (Termux)
--------------------------------
    cd ReelsReview
    python3 serve.py
Then open http://localhost:8000/ — or the network URL it prints, from a phone
on the same Wi-Fi.

REVIEWING
---------
Built for iPad in LANDSCAPE — rotate the iPad before you start.

The left sidebar picks what you're working through:
    Review inbox   reels with no category yet (start here)
    All reels      everything still live
    Categories     jump to one category
    Trash          soft-deleted reels, where you can restore them

The middle column plays the reel. It starts on its own and loops, like a reel
feed: SWIPE UP on the video for the next one, DOWN for the previous (left and
right work too), and TAP to pause. Sound starts off — iPads only allow
autoplay when muted — so tap the volume glyph once to hear it. The bar
underneath scrubs, mutes, changes speed and goes fullscreen. The right column
shows what the classifier guessed and how confident it was, and is where you
decide:
    Confirm category & keep    accept what's in the selector, go to the next reel
    Change category            pick another, or type a new name to create one
    Move to trash              soft-delete (undoable from the toast, or Trash)

Keyboard, if you have one attached:
    <- / ->  previous / next      Space  play / pause
    Enter    confirm             c  change category      m  mute

SAVING YOUR WORK
----------------
Edits live in the browser until you export them. Tap "Export edits" in the
sidebar, save the review-*.json, get it to your Mac, drop it into
    reels-pipeline/data/review-inbox/
and run:
    python pipeline.py review

That merges your edits into reels.csv and rebuilds this bundle. Importing the
same file twice is harmless.
"""


# The bundle's own server. Shipped INSIDE the bundle (as serve.py) because iOS
# refuses to load relative subresources from a file:// page — neither Safari's
# Files preview nor third-party file managers will do it — so the videos have to
# come over a real HTTP origin. Running this script on-device (e.g. in a-Shell)
# is the only way to review offline; `pipeline.py review --serve` loads this exact
# file, so there's one server implementation rather than two.
_SERVE_SCRIPT = r'''#!/usr/bin/env python3
"""Serve this reel-review bundle over HTTP.

    python3 serve.py           # then open http://localhost:8000/
    python3 serve.py 8080      # ...on another port

Self-contained on purpose: this also has to run on a phone (a-Shell on iOS,
Termux on Android), where the reels-pipeline repo isn't available. Stdlib only.

Handles HTTP Range requests, which http.server does NOT: Safari asks for byte
ranges before it will play or seek an mp4, and answering with the whole file and
a 200 breaks scrubbing and often playback outright. Threaded, too — single
threaded, one video stream blocks every other request including the page itself.
"""
import http.server
import os
import re
import socket
import sys


class BoundedFile:
    """Reader capped at `remaining` bytes, so we can emit a partial body.

    SimpleHTTPRequestHandler streams whatever object send_head() returns through
    shutil.copyfileobj, so bounding read() is all a 206 needs.
    """

    def __init__(self, fh, remaining):
        self._fh = fh
        self._remaining = remaining

    def read(self, size=-1):
        if self._remaining <= 0:
            return b""
        if size is None or size < 0:
            size = self._remaining
        chunk = self._fh.read(min(size, self._remaining))
        self._remaining -= len(chunk)
        return chunk

    def close(self):
        self._fh.close()


def make_handler(directory):
    class Handler(http.server.SimpleHTTPRequestHandler):
        protocol_version = "HTTP/1.1"  # keep-alive + sane range behaviour

        def __init__(self, *a, **kw):
            super().__init__(*a, directory=directory, **kw)

        def end_headers(self):
            # Advertise range support on every response so Safari asks for one.
            self.send_header("Accept-Ranges", "bytes")
            super().end_headers()

        def send_head(self):
            rng = self.headers.get("Range")
            path = self.translate_path(self.path)
            if not rng or not os.path.isfile(path):
                return super().send_head()

            m = re.match(r"bytes=(\d*)-(\d*)\s*$", rng.strip())
            if not m:
                return super().send_head()  # unparseable; fall back to a full 200

            try:
                fh = open(path, "rb")
            except OSError:
                self.send_error(404)
                return None

            size = os.fstat(fh.fileno()).st_size
            first, last = m.group(1), m.group(2)
            if first == "":                      # suffix range, e.g. "bytes=-500"
                if last == "":
                    fh.close()
                    return super().send_head()
                start, end = max(0, size - int(last)), size - 1
            else:
                start = int(first)
                end = int(last) if last else size - 1

            if start >= size:
                fh.close()
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None

            end = min(end, size - 1)
            length = end - start + 1
            self.send_response(206)
            self.send_header("Content-Type", self.guess_type(path))
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            self.send_header("Content-Length", str(length))
            self.end_headers()
            fh.seek(start)
            return BoundedFile(fh, length)

        def log_message(self, fmt, *args):  # quieter than the default access log
            pass

    return Handler


class Server(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def handle_error(self, request, client_address):
        """Swallow the client-hangup errors, log anything genuine.

        A reset/broken pipe here is normal, not a fault: the feed drops video
        elements as you scroll (removeAttribute('src')), which aborts that
        request mid-stream, and browsers also open speculative keep-alive
        sockets they never use. socketserver's default prints a full traceback
        for each, which buries any real error under pages of noise.
        """
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError,
                            ConnectionAbortedError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def lan_ip():
    """Best-effort LAN address, so the printed URL is typeable on another device."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        except OSError:
            return "localhost"


def main(port=8000, directory=None):
    directory = directory or os.path.dirname(os.path.abspath(__file__))
    # Binds all interfaces on purpose: reaching this from the iPad over Wi-Fi is
    # the only reason --serve exists, and 127.0.0.1 would make it useless. It is
    # therefore UNAUTHENTICATED ON THE LAN by design, which the banner below
    # states outright rather than leaving for you to infer. If you need it
    # private, run it on 127.0.0.1 and reach it with
    #   ssh -L 8000:127.0.0.1:8000 <this-mac>
    server = Server(("0.0.0.0", port), make_handler(directory))
    print("Serving %s" % directory, flush=True)
    print("  on this device:  http://localhost:%d/" % port, flush=True)
    print("  on the network:  http://%s:%d/" % (lan_ip(), port), flush=True)
    print(
        "  NO PASSWORD: anyone on this network can read every reel, caption\n"
        "  and transcript served here. Stop it (Ctrl-C) when you are done.",
        flush=True,
    )
    print("Ctrl-C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 8000)
'''


def _serve(bundle_dir: Path, port: int) -> None:
    """Serve the bundle by running the bundle's own serve.py.

    Loading the shipped script instead of duplicating it keeps a single
    Range-capable server, whether it runs here or on the phone.
    """
    import importlib.util

    script = bundle_dir / "serve.py"
    spec = importlib.util.spec_from_file_location("_reel_serve", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    print(flush=True)
    module.main(port, directory=str(bundle_dir))


def run(
    limit: int | None = None,
    force: bool = False,
    bundle: str | None = None,
    serve: int | None = None,
    no_import: bool = False,
    pending: bool = False,
    pull: bool = False,
    url: str | None = None,
    no_build: bool = False,
) -> None:
    """Import any pending review edits, then rebuild the bundle.

    Args:
        bundle: bundle directory (default config.BUNDLE_DIR).
        serve: if set, serve the bundle on this port after building.
        no_import: skip the inbox import and only rebuild.
        pending: bundle ONLY the reels in the review inbox (see below).
        pull: also pull the online D1 edit store (needs an Access service
            token; see pull_remote). Additive to the inbox import, not a
            replacement — both merge through `_apply_review`, so running both
            in either order converges.
        url: Worker base URL for --pull, overriding config.web_base_url().
        no_build: import and/or pull, then stop — don't rebuild the bundle.
            Exists for the online flow, where the artifact to regenerate
            afterwards is the Worker project, not a 1758-file hardlink farm
            nobody is going to copy to a device.
        limit/force: accepted for CLI uniformity, unused.
    """
    df = manifest.load()
    if df.empty:
        print("Manifest is empty — run the pipeline first.")
        return

    if not no_import:
        config.REVIEW_INBOX.mkdir(parents=True, exist_ok=True)
        if import_inbox(df):
            df = manifest.load()  # reload so the rebuild sees the merged state

    if pull:
        if pull_remote(df, url=url):
            df = manifest.load()

    if no_build:
        return

    bundle_dir = Path(bundle) if bundle else config.BUNDLE_DIR

    # `--pending` exists because transferring the bundle to a device is the
    # slow part, and the full library is mostly reels you have nothing left to
    # do with. Restricting the DATA (not just the videos) keeps the app
    # coherent: "All reels" then means the inbox, rather than listing hundreds
    # of reels whose videos aren't in the bundle.
    #
    # The summary below still reports the whole library, so the numbers don't
    # silently change meaning with the flag.
    bundle_df = df
    if pending:
        bundle_df = df[df.apply(_needs_review, axis=1)].copy()
        if bundle_df.empty:
            print("Review inbox is empty — nothing to bundle. Drop --pending to rebuild everything.")
            return
        print(f"--pending: bundling only the {len(bundle_df)} reel(s) in the review inbox.")

    build_bundle(bundle_df, bundle_dir)

    live = manifest.active(df)
    reviewed = sum(1 for _, r in live.iterrows() if not manifest.is_empty(r.get("reviewed_at")))
    deleted = len(df) - len(live)
    inbox = int(df.apply(_needs_review, axis=1).sum())
    print(
        f"{len(live)} live reel(s), {reviewed} reviewed, {deleted} soft-deleted, "
        f"{inbox} awaiting review.\n"
        f"\nOn this Mac:  open {bundle_dir / 'index.html'}"
        f"   (text loads; VIDEO will not — browsers block\n"
        f"              local video over file://, so use one of these instead)\n"
        f"\nOn the iPad, either:\n"
        f"  1. no copy    python pipeline.py review --serve 8000\n"
        f"                then open the printed http://<this-mac>:8000/ URL in Safari.\n"
        f"                Needs this Mac awake on the same Wi-Fi; serves to the whole LAN.\n"
        f"  2. offline    copy {bundle_dir.name}/ to the iPad over Wi-Fi (macOS File Sharing +\n"
        f"                Files > Connect to Server), then serve it on-device with any\n"
        f"                local web-server app and open its localhost URL.\n"
        f"                Use --pending to copy ~1GB instead of the whole library.\n"
        f"\nSee {bundle_dir.name}/README.txt for the step-by-step."
    )

    if serve is not None:
        _serve(bundle_dir, serve)


# --- Self-contained app template ----------------------------------------
# Two deliberate choices here:
#   * Reel data is INLINED in a <script type="application/json"> block rather
#     than fetched from a sibling .json — Safari blocks fetch() on file:// URLs,
#     so a separate data file would break the whole point (offline, no server).
#   * Placeholders are /*__TOKEN__*/ comments substituted with str.replace(),
#     not str.format(). gallery.py's .format() approach means doubling every
#     brace in the CSS and JS, which is unmaintainable at this size.
_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>Reel Library · Review Studio</title>
<style>
/* ---------- Design tokens (from Figma: Reel Library Review Studio) ------- */
:root{
  --bg:#f9f7f2; --side:#f2f0e8; --card:#ffffff; --line:#e0ded4;
  --green:#33614d; --navon:#e0ebe0; --ink:#1f2624; --mute:#6e7873;
  --queue:#faf7f2; --ai:#f2f7f0; --chip:#e0ede0;
  --selline:#d1d6cc; --ghostline:#c7d1c7;
  --delbg:#fff2ed; --delline:#e8c9bf; --delink:#a64033;
  --vid:#21302b; --glow:#334a40; --ctl:#faf9f5; --subcap:#ebf0e5;
  --btn:#f7f7f2;
  --font:'Inter',-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;
}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;padding:0;height:100%;overflow:hidden;background:var(--bg)}
body{font-family:var(--font);color:var(--ink);-webkit-font-smoothing:antialiased}
button{font-family:inherit;cursor:pointer;border:0;background:none;color:inherit}

/* The design is a fixed 1366x1024 iPad-landscape canvas. Rather than reflow it
   (and risk drifting from the design on every iPad size), we scale the whole
   canvas uniformly to fit the viewport. 1366x1024 IS iPad Pro 12.9" landscape,
   so that device renders at 1:1; smaller iPads get an exact, slightly smaller
   copy instead of a different layout. A screen wider than 4:3 widens the
   canvas by --x (see fit()) rather than showing blank bands at the sides. */
/* Positioned explicitly from fit(), NOT centred with grid/flex: the canvas's
   layout box is bigger than the screen before scaling, so a grid track
   overflows and starts at 0 — scaling about the centre then left a band at the
   top/left and pushed the right/bottom off screen. */
#stage{position:fixed;inset:0;overflow:hidden;background:var(--bg)}
#canvas{width:calc(1366px + var(--x,0px));height:1024px;position:absolute;left:0;top:0;
        transform:translate(var(--tx,0px),var(--ty,0px)) scale(var(--s,1));transform-origin:0 0}

/* ---------- Sidebar ----------------------------------------------------- */
#side{position:absolute;left:0;top:0;width:224px;height:1024px;background:var(--side)}
.brand{position:absolute;left:28px;top:30px;width:170px;font-size:13px;font-weight:700;
       color:var(--green);letter-spacing:.06em}
#nav{position:absolute;left:0;top:94px;width:224px}
.nav{display:block;position:relative;width:196px;height:42px;margin:0 14px 10px;
     border-radius:9px;text-align:left;padding:0}
.nav .ic{position:absolute;left:14px;top:11px;width:22px;font-size:16px;font-weight:500;color:var(--mute);
         line-height:19px}
.nav .tx{position:absolute;left:44px;top:13px;width:140px;font-size:13px;font-weight:500;color:var(--ink);
         line-height:16px}
.nav.on{background:var(--navon)}
.nav.on .ic,.nav.on .tx{color:var(--green)}
.nav.on .tx{font-weight:600}

#exportwrap{position:absolute;left:16px;top:330px;width:192px}
#export{display:block;width:192px;height:40px;border-radius:10px;background:var(--green);
        color:#fff;font-size:11px;font-weight:600;letter-spacing:.02em}
#export[disabled]{background:#cdd6cf;color:#8a938d;cursor:default}
#reset{display:block;width:192px;height:30px;margin-top:8px;border-radius:8px;
       background:var(--btn);border:1px solid var(--line);font-size:10px;color:var(--mute)}
#pend{margin-top:10px;font-size:10px;color:var(--mute);line-height:1.5;text-align:center}
/* Server-sync status. .warn uses the delete palette's ink, which is the only
   "attention" colour in the design, and still says the count in words so it
   does not rely on colour alone. */
#syncstate{margin-top:8px;text-align:center}
#syncstate.warn{color:var(--delink)}

#queuebox{position:absolute;left:16px;top:824px;width:192px;height:112px;
          background:var(--queue);border-radius:12px}
#qn{position:absolute;left:14px;top:18px;font-size:28px;font-weight:700;color:var(--green);line-height:34px}
#ql{position:absolute;left:14px;top:56px;width:160px;font-size:11px;color:var(--mute);line-height:13px}
#qh{position:absolute;left:14px;top:78px;width:160px;font-size:10px;color:var(--mute);line-height:12px}

/* ---------- Header ------------------------------------------------------ */
#crumb{position:absolute;left:260px;top:30px;width:620px;font-size:12px;font-weight:500;color:var(--mute);
       line-height:15px;white-space:pre-wrap}
#h1{position:absolute;left:260px;top:58px;width:650px;margin:0;font-size:28px;font-weight:700;
    line-height:34px;color:var(--ink)}
#sub{position:absolute;left:260px;top:101px;width:760px;font-size:13px;color:var(--mute);line-height:16px}
#prev{position:absolute;left:calc(1090px + var(--x,0px));top:50px;width:100px;height:38px;border-radius:9px;background:#fff;
      border:1px solid var(--line);font-size:11px;font-weight:500;color:var(--ink)}
#next{position:absolute;left:calc(1200px + var(--x,0px));top:50px;width:120px;height:38px;border-radius:9px;background:var(--green);
      font-size:11px;font-weight:600;color:#fff}
#prev[disabled],#next[disabled]{opacity:.4;cursor:default}

/* ---------- Player card ------------------------------------------------- */
#playercard{position:absolute;left:260px;top:154px;width:calc(700px + var(--x,0px));height:680px;background:#fff;
            border:1px solid var(--line);border-radius:16px}
/* touch-action:none so iOS hands us the whole vertical gesture instead of
   trying to pan/zoom the page with it — the swipe handler needs the full
   travel, and there is nothing to scroll here anyway. */
#viewport{position:absolute;left:18px;top:18px;width:calc(664px + var(--x,0px));height:498px;border-radius:12px;
          overflow:hidden;background:var(--vid);touch-action:none}

/* Reel-change motion. Short and translate-only (no layout, no opacity on the
   video itself) so it stays on the compositor and cannot cost a frame of
   playback on an iPad. */
@keyframes reelup{from{transform:translateY(7%);opacity:.35}to{transform:none;opacity:1}}
@keyframes reeldown{from{transform:translateY(-7%);opacity:.35}to{transform:none;opacity:1}}
#viewport.slideup #vid,#viewport.slideup #novideo{animation:reelup .22s ease-out}
#viewport.slidedown #vid,#viewport.slidedown #novideo{animation:reeldown .22s ease-out}
/* Swiping past either end: a small rubber-band so the gesture reads as
   "there is nothing there", not as a dropped input. */
@keyframes reelnudgeup{0%,100%{transform:none}50%{transform:translateY(-2.2%)}}
@keyframes reelnudgedown{0%,100%{transform:none}50%{transform:translateY(2.2%)}}
#viewport.nudgeup #vid,#viewport.nudgeup #novideo{animation:reelnudgeup .2s ease-in-out}
#viewport.nudgedown #vid,#viewport.nudgedown #novideo{animation:reelnudgedown .2s ease-in-out}
#vid{position:absolute;inset:0;width:100%;height:100%;object-fit:contain;background:var(--vid);display:block}
#novideo{position:absolute;inset:0;display:none;place-content:center;justify-items:center;
         text-align:center;background:var(--glow);color:var(--subcap);font-size:13px;padding:40px}
#viewport.novid #novideo{display:grid}
#viewport.novid #vid{display:none}
#novideomsg{max-width:460px;line-height:19px}
#pickbtn{display:none;margin-top:18px;height:42px;padding:0 20px;border-radius:9px;
         background:#f9f7f2;color:var(--green);font-size:12px;font-weight:600}
#pickhint{display:none;margin-top:12px;max-width:440px;font-size:11px;line-height:16px;opacity:.8}
body.offline #pickbtn,body.offline #pickhint{display:block}
#pick{position:absolute;width:1px;height:1px;opacity:0;pointer-events:none}
#pickbadge{display:none;position:absolute;right:18px;top:18px;height:28px;padding:0 13px;
           border-radius:14px;background:#141c1a;color:#fff;font-size:9px;font-weight:700;
           letter-spacing:.06em;align-items:center}
body.haspicked #pickbadge{display:flex}
/* pointer-events:none like the other overlays — it is a status readout, and
   without this it is a dead patch where a swipe cannot start. */
#pchip{position:absolute;left:20px;top:18px;height:28px;padding:0 13px;border-radius:14px;
       background:#141c1a;color:#fff;font-size:9px;font-weight:700;letter-spacing:.08em;
       display:flex;align-items:center;gap:6px;pointer-events:none}
#bigplay{position:absolute;left:50%;top:50%;width:72px;height:72px;margin:-36px 0 0 -36px;
         border-radius:50%;background:rgba(249,247,242,.92);color:var(--green);
         font-size:25px;font-weight:700;display:grid;place-items:center;
         box-shadow:0 6px 24px rgba(0,0,0,.28);transition:opacity .15s}
#viewport.playing #bigplay{opacity:0;pointer-events:none}
/* No video loaded: the transport would overlap the "Load videos" button and
   do nothing anyway. */
#viewport.novid #bigplay,#viewport.novid #scrim,
#viewport.novid #vcap,#viewport.novid #vsubcap,#viewport.novid #pchip{display:none}
#scrim{position:absolute;left:0;right:0;bottom:0;height:150px;border-radius:0 0 12px 12px;
       background:linear-gradient(180deg,rgba(33,48,43,0) 0%,rgba(43,56,47,.82) 45%,rgba(43,56,47,.96) 100%);
       pointer-events:none}
#vcap{position:absolute;left:22px;bottom:50px;width:420px;font-size:14px;font-weight:700;color:#fff;
      line-height:17px;pointer-events:none;overflow:hidden;
      display:-webkit-box;-webkit-line-clamp:1;-webkit-box-orient:vertical}
#vsubcap{position:absolute;left:22px;bottom:30px;width:420px;font-size:11px;color:var(--subcap);
         line-height:13px;pointer-events:none}

#controls{position:absolute;left:18px;top:528px;width:calc(664px + var(--x,0px));height:134px;background:var(--ctl);
          border-radius:12px}
#trackwrap{position:absolute;left:22px;top:18px;width:calc(620px + var(--x,0px));height:24px;cursor:pointer;
           display:flex;align-items:center}
#track{position:relative;width:100%;height:5px;border-radius:3px;background:var(--line)}
#prog{position:absolute;left:0;top:0;height:5px;width:0;border-radius:3px;background:var(--green)}
#scrub{position:absolute;top:50%;left:0;width:16px;height:16px;margin:-8px 0 0 -8px;border-radius:50%;
       background:#fff;border:3px solid var(--green);box-shadow:0 1px 4px rgba(0,0,0,.2)}
#elapsed{position:absolute;left:22px;top:42px;font-size:11px;font-weight:500;color:var(--ink);line-height:13px}
#dur{position:absolute;left:calc(586px + var(--x,0px));top:42px;width:56px;text-align:right;font-size:11px;font-weight:500;
     color:var(--mute);line-height:13px}
#pp{position:absolute;left:22px;top:72px;width:42px;height:42px;border-radius:21px;background:var(--green);
    color:#fff;font-size:15px;font-weight:700;display:grid;place-items:center}
#mute{position:absolute;left:76px;top:72px;height:42px;padding:0 8px;font-size:13px;font-weight:500;
      color:var(--ink);display:grid;place-items:center}
#mute.off{color:#b4bbb6}
#speed{position:absolute;left:calc(556px + var(--x,0px));top:72px;width:40px;height:42px;font-size:12px;font-weight:500;
       color:var(--ink)}
#fs{position:absolute;left:calc(606px + var(--x,0px));top:72px;width:36px;height:42px;font-size:18px;font-weight:500;color:var(--ink)}

/* ---------- Transcript card -------------------------------------------- */
#tcard{position:absolute;left:260px;top:854px;width:calc(700px + var(--x,0px));height:142px;background:#fff;
       border:1px solid var(--line);border-radius:14px}
#tcard .lbl{position:absolute;left:20px;top:20px;font-size:10px;font-weight:700;color:var(--green);
            letter-spacing:.09em}
#ttext{position:absolute;left:20px;top:48px;width:calc(650px + var(--x,0px));height:74px;font-size:13px;color:var(--ink);
       line-height:19px;overflow:hidden;
       display:-webkit-box;-webkit-line-clamp:4;-webkit-box-orient:vertical}
#ttext.none{color:var(--mute);font-style:italic}

/* ---------- Inspector --------------------------------------------------- */
#insp{position:absolute;left:calc(982px + var(--x,0px));top:154px;width:364px;height:842px;background:#fff;
      border:1px solid var(--line);border-radius:16px;padding:24px;display:flex;flex-direction:column}
#insp h2{margin:0;font-size:19px;font-weight:700;line-height:23px}
#meta{margin-top:12px;font-size:11px;font-weight:500;color:var(--mute);line-height:13px;white-space:pre-wrap}
#aipanel{margin-top:25px;position:relative;min-height:94px;background:var(--ai);border-radius:10px;padding:14px 16px}
#ailbl{font-size:9px;font-weight:700;color:var(--mute);letter-spacing:.09em}
#aicat{margin-top:9px;width:190px;font-size:16px;font-weight:600;color:var(--green);line-height:19px}
#chip{position:absolute;right:16px;top:28px;height:24px;padding:0 11px;border-radius:12px;
      background:var(--chip);color:var(--green);font-size:9px;font-weight:500;
      display:flex;align-items:center;white-space:nowrap}
.lbl{font-size:10px;font-weight:700;color:var(--mute);letter-spacing:.09em}
#assignlbl{margin-top:24px}
#sel{margin-top:11px;position:relative;width:316px;height:48px;background:#fff;border:1px solid var(--selline);
     border-radius:9px;text-align:left;padding:0 40px 0 16px;display:flex;align-items:center}
#selcat{font-size:13px;font-weight:500;color:var(--ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#sel .chev{position:absolute;right:14px;top:11px;font-size:18px;color:var(--mute)}
.help{font-size:10px;color:var(--mute);line-height:14px}
#selhelp{margin-top:7px}
hr{border:0;border-top:1px solid var(--line);margin:20px 0 0}
#caplbl,#tplbl{margin-top:20px}
#capt{margin-top:12px;font-size:12px;color:var(--ink);line-height:16px;overflow:hidden;
      display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical}
#tprev{margin-top:12px;font-size:11px;color:var(--ink);line-height:15px;overflow:hidden;
       display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical}
#capt.none,#tprev.none{color:var(--mute);font-style:italic}
#viewt{margin-top:14px;width:132px;height:32px;background:var(--btn);border:1px solid var(--line);
       border-radius:8px;font-size:9px;font-weight:500;color:var(--ink)}
#actions{margin-top:auto}
#approve{display:block;width:316px;height:46px;border-radius:10px;background:var(--green);color:#fff;
         font-size:12px;font-weight:600;letter-spacing:.01em}
#rowbtns{display:flex;gap:6px;margin-top:12px}
#change{width:152px;height:42px;background:#fff;border:1px solid var(--ghostline);border-radius:9px;
        font-size:10px;font-weight:500;color:var(--ink)}
#trash{width:152px;height:42px;background:var(--delbg);border:1px solid var(--delline);border-radius:9px;
       font-size:10px;font-weight:600;color:var(--delink)}
#delhelp{margin-top:14px}
#kb{margin-top:28px;font-size:9px;color:var(--mute);white-space:pre-wrap}
#empty{position:absolute;left:260px;top:154px;width:calc(1086px + var(--x,0px));height:842px;display:none;
       place-items:center;text-align:center;background:#fff;border:1px solid var(--line);border-radius:16px}
body.isempty #empty{display:grid}
body.isempty #playercard,body.isempty #tcard,body.isempty #insp,
body.isempty #prev,body.isempty #next{display:none}
#empty .big{font-size:19px;font-weight:700}
#empty .small{margin-top:10px;font-size:12px;color:var(--mute)}

/* ---------- Overlays ---------------------------------------------------- */
.ov{position:fixed;inset:0;z-index:40;display:none;background:rgba(26,32,29,.5);
    -webkit-backdrop-filter:blur(3px);backdrop-filter:blur(3px)}
.ov.on{display:grid;place-items:center}
.panel{width:560px;max-width:92vw;max-height:84vh;background:var(--bg);border-radius:16px;
       padding:22px;display:flex;flex-direction:column;box-shadow:0 20px 60px rgba(0,0,0,.3)}
.panel h3{margin:0 0 4px;font-size:17px;font-weight:700}
.panel .sh{font-size:11px;color:var(--mute);margin-bottom:14px}
#catsearch{width:100%;height:42px;border:1px solid var(--selline);border-radius:9px;padding:0 14px;
           font-size:13px;font-family:inherit;background:#fff;color:var(--ink);margin-bottom:10px}
#catlist{overflow-y:auto;-webkit-overflow-scrolling:touch;flex:1;min-height:120px}
.catrow{display:flex;align-items:center;width:100%;min-height:46px;padding:10px 14px;margin-bottom:6px;
        background:#fff;border:1px solid var(--line);border-radius:9px;text-align:left;font-size:13px}
.catrow.sel{border-color:var(--green);background:var(--navon);font-weight:600;color:var(--green)}
.catrow .ct{margin-left:auto;font-size:11px;color:var(--mute)}
.catrow.new{background:var(--ai);border-color:var(--green);color:var(--green);font-weight:600}
.close{margin-top:14px;height:42px;border-radius:9px;background:#fff;border:1px solid var(--line);
       font-size:12px;font-weight:500}
#tfull{white-space:pre-wrap;font-size:14px;line-height:21px;overflow-y:auto;
       -webkit-overflow-scrolling:touch;background:#fff;border:1px solid var(--line);
       border-radius:10px;padding:16px;flex:1}
#dlgtext{width:100%;height:220px;font-family:ui-monospace,Menlo,monospace;font-size:11px;
         border:1px solid var(--line);border-radius:9px;padding:10px;background:#fff;color:var(--ink)}
#dlgcopy{height:42px;margin-top:10px;border-radius:9px;background:var(--green);color:#fff;
         font-size:12px;font-weight:600}

/* Hidden with visibility+opacity, not just a transform: a translate alone left
   the pill peeking above the bottom edge on load (it is 48px tall and only
   moved 120% of its own height). */
#toast{position:fixed;left:50%;bottom:34px;transform:translate(-50%,24px);z-index:50;
       opacity:0;visibility:hidden;
       display:flex;align-items:center;gap:14px;height:48px;padding:0 10px 0 20px;
       border-radius:24px;background:#1f2624;color:#fff;font-size:12px;
       box-shadow:0 10px 30px rgba(0,0,0,.35);max-width:90vw;
       transition:transform .22s ease,opacity .22s ease,visibility .22s}
#toast.on{transform:translate(-50%,0);opacity:1;visibility:visible}
#undo{height:32px;padding:0 14px;border-radius:16px;background:rgba(255,255,255,.16);color:#fff;
      font-size:11px;font-weight:600}
</style>
</head>
<body>
<div id="stage">
<div id="canvas">

  <aside id="side">
    <div class="brand">REEL LIBRARY</div>
    <nav id="nav"></nav>
    <div id="exportwrap">
      <button id="export">Export edits</button>
      <button id="reset">Discard local edits</button>
      <div id="pend"></div>
      <!-- Only shown when the page is served by the Worker with a D1 binding.
           Export edits stays available regardless: the server store is a
           convenience, not a replacement for being able to carry a file. -->
      <div id="syncstate" class="help" style="display:none"></div>
    </div>
    <div id="queuebox">
      <div id="qn">0</div>
      <div id="ql">reels awaiting review</div>
      <div id="qh">0 reviewed today</div>
    </div>
  </aside>

  <div id="crumb"></div>
  <h1 id="h1">Watch &amp; classify</h1>
  <div id="sub">Review the original reel, then confirm or change its category.</div>
  <button id="prev">&#8592; Previous</button>
  <button id="next">Next reel &#8594;</button>

  <section id="playercard">
    <div id="viewport">
      <!-- `loop` + muted autoplay is the reels contract: a clip repeats until
           you swipe off it. `muted` is not a preference, it is what lets
           autoplay start at all on iOS; the mute button unmutes from there. -->
      <video id="vid" playsinline preload="metadata" muted loop></video>
      <div id="novideo">
        <div id="novideomsg"></div>
        <button id="pickbtn">Load videos from Files</button>
        <div id="pickhint"></div>
      </div>
      <input id="pick" type="file" multiple accept="video/*,video/mp4">
      <div id="pickbadge"></div>
      <div id="scrim"></div>
      <div id="pchip"><span id="pdot">&#9679;</span><span id="ptext">PAUSED</span></div>
      <button id="bigplay">&#9654;</button>
      <div id="vcap"></div>
      <div id="vsubcap"></div>
    </div>
    <div id="controls">
      <div id="trackwrap"><div id="track"><div id="prog"></div><div id="scrub"></div></div></div>
      <div id="elapsed">00:00</div>
      <div id="dur">00:00</div>
      <button id="pp">&#9654;</button>
      <button id="mute" class="off" title="Unmute">&#9686;</button>
      <button id="speed">1&#215;</button>
      <button id="fs">&#9974;</button>
    </div>
  </section>

  <section id="tcard">
    <div class="lbl">TRANSCRIPT</div>
    <div id="ttext"></div>
  </section>

  <aside id="insp">
    <h2>Review details</h2>
    <div id="meta"></div>
    <div id="aipanel">
      <div id="ailbl">AI SUGGESTED CATEGORY</div>
      <div id="aicat"></div>
      <div id="chip"></div>
    </div>
    <div class="lbl" id="assignlbl">ASSIGN CATEGORY</div>
    <button id="sel"><span id="selcat"></span><span class="chev">&#8964;</span></button>
    <div class="help" id="selhelp">Choose another category or create one.</div>
    <hr>
    <div class="lbl" id="caplbl">CAPTION</div>
    <div id="capt"></div>
    <hr>
    <div class="lbl" id="tplbl">TRANSCRIPT</div>
    <div id="tprev"></div>
    <button id="viewt">View full transcript</button>
    <div id="actions">
      <button id="approve">&#10003;&nbsp;&nbsp; Confirm category &amp; keep</button>
      <div id="rowbtns">
        <button id="change">Change category</button>
        <button id="trash">Move to trash</button>
      </div>
      <div class="help" id="delhelp">You can restore deleted reels from Trash.</div>
      <div class="help" id="kb">Swipe the video&nbsp; up / down&nbsp;&nbsp;&nbsp;&nbsp; Tap&nbsp; Play / pause<br>&#8592; / &#8594;&nbsp; Previous &amp; next&nbsp;&nbsp;&nbsp;&nbsp; Space&nbsp; Play / pause</div>
    </div>
  </aside>

  <div id="empty">
    <div>
      <div class="big" id="emptybig">Nothing here</div>
      <div class="small" id="emptysmall"></div>
    </div>
  </div>

</div>
</div>

<div class="ov" id="catov"><div class="panel">
  <h3>Assign category</h3>
  <div class="sh" id="catsh"></div>
  <input id="catsearch" type="text" placeholder="Search or type a new category" autocomplete="off"
         autocapitalize="words" spellcheck="false">
  <div id="catlist"></div>
  <button class="close" id="catclose">Cancel</button>
</div></div>

<div class="ov" id="tov"><div class="panel">
  <h3>Transcript</h3>
  <div class="sh" id="tovsub"></div>
  <div id="tfull"></div>
  <button class="close" id="tclose">Close</button>
</div></div>

<div class="ov" id="dlg"><div class="panel">
  <h3>Export edits</h3>
  <div class="sh" id="dlgmsg"></div>
  <textarea id="dlgtext" readonly></textarea>
  <button id="dlgcopy">Copy JSON</button>
  <button class="close" id="dlgclose">Close</button>
</div></div>

<div id="toast"><span id="toasttext"></span><button id="undo">Undo</button></div>

<script id="reeldata" type="application/json">/*__REELS__*/null</script>
<script id="catdata" type="application/json">/*__CATS__*/null</script>
<script id="fbdata" type="application/json">/*__FALLBACKS__*/null</script>
<script>
'use strict';
const REELS     = JSON.parse(document.getElementById('reeldata').textContent);
const CATS      = JSON.parse(document.getElementById('catdata').textContent);
const FALLBACKS = JSON.parse(document.getElementById('fbdata').textContent);
const VERSION   = __VERSION__;
const GENERATED = "__GENERATED__";

const INBOX = 'Review inbox', ALL = 'All reels', CATEGORIES = 'Categories', TRASH = 'Trash';

const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

/* ---------- Edit state ---------------------------------------------------
   UNCHANGED CONTRACT. Baked-in manifest values are the base; localStorage
   holds only the deltas, in exactly the shape review.py's importer reads
   (version / device / reels{sc:{category,deleted,updated_at}}). The UI above
   this line was rebuilt; this layer deliberately was not. */
const KEY = 'reelReview';
let store = { version: VERSION, device: '', exported_at: null, reels: {} };
try {
  const raw = JSON.parse(localStorage.getItem(KEY) || 'null');
  if (raw && raw.version === VERSION && raw.reels) store = raw;
} catch (e) { /* corrupt store: start clean rather than break the app */ }

if (!store.device) {
  const ua = navigator.userAgent;
  const kind = /iPad/.test(ua) ? 'ipad' : /iPhone/.test(ua) ? 'iphone'
             : /Android/.test(ua) ? 'android' : /Mac/.test(ua) ? 'mac' : 'device';
  store.device = kind + '-' + Math.random().toString(36).slice(2, 6);
}

const BY = new Map(REELS.map((r, i) => [r.sc, i]));
function save() { try { localStorage.setItem(KEY, JSON.stringify(store)); } catch (e) {} }
function delta(sc) { return store.reels[sc]; }
function catOf(r)  { const d = delta(r.sc); return d && 'category' in d ? d.category : r.cat; }
function delOf(r)  { const d = delta(r.sc); return d && 'deleted'  in d ? d.deleted  : r.del; }
function humanOf(r){ return !!delta(r.sc) || !!r.rev; }
function stampOf(r){ const d = delta(r.sc); return (d && d.updated_at) || r.rev || ''; }
function pendingCount() { return Object.keys(store.reels).length; }

function edit(sc, patch) {
  const prev = store.reels[sc] ? JSON.parse(JSON.stringify(store.reels[sc])) : null;
  const r = REELS[BY.get(sc)];
  store.reels[sc] = Object.assign(
    { category: catOf(r), deleted: delOf(r) },
    store.reels[sc] || {}, patch,
    { updated_at: new Date().toISOString() }
  );
  save();
  queueSync(sc);
  return () => {                      // undo closure restores the exact prior delta
    if (prev) store.reels[sc] = prev; else delete store.reels[sc];
    save();
    // Undo has to reach the server too, or a label undone one second after it
    // was pushed stays committed in D1. Two cases, and they are NOT the same:
    // restoring an earlier delta is just another edit, but undoing back to NO
    // delta means the row must GO — writing the manifest's own values back
    // would record a human decision the user just took back.
    if (prev) queueSync(sc); else queueRemoval(sc);
  };
}

/* ---------- Remote edit store (D1, via the Worker) -----------------------
   Baked true only when the Worker has a D1 binding (see build_html). The
   offline bundle gets false and behaves exactly as before.

   DESIGN: localStorage stays the app's own state. This layer is a sync
   channel over it, never a prerequisite — so a flaky hotel network, a
   suspended a-Shell or a missing binding degrades to "edits are still safe
   locally, Export edits still works", which is the behaviour that existed
   before D1. That is why nothing here ever blocks the UI or rolls an edit
   back.

   The outbox is persisted under its OWN localStorage key rather than inside
   `store`: `store` is the exact object the exporter writes and review.py's
   importer reads, and sync bookkeeping has no business in that contract. */
const REMOTE_EDITS = /*__REMOTEEDITS__*/false;
const OUTBOX_KEY = 'reelReviewOutbox';
let outbox = new Set(), removals = new Set();
try {
  const raw = JSON.parse(localStorage.getItem(OUTBOX_KEY) || 'null');
  const strs = a => new Set((Array.isArray(a) ? a : []).filter(s => typeof s === 'string'));
  if (raw && (raw.push || raw.remove)) { outbox = strs(raw.push); removals = strs(raw.remove); }
  else if (Array.isArray(raw)) outbox = strs(raw);   // shape written by an earlier build
} catch (e) { /* corrupt outbox: start clean, nothing is lost locally */ }
function saveOutbox() {
  try {
    localStorage.setItem(OUTBOX_KEY,
      JSON.stringify({ push: [...outbox], remove: [...removals] }));
  } catch (e) {}
}
function syncPending() { return outbox.size + removals.size; }

let syncTimer = null, syncing = false, lastSyncError = '';
function scheduleSync() {
  renderSyncState();
  // Debounced: picking a category fires several edits in quick succession
  // (category, then the confirm), and one POST for the burst is plenty.
  clearTimeout(syncTimer);
  syncTimer = setTimeout(flushSync, 600);
}
function queueSync(sc) {
  if (!REMOTE_EDITS) return;
  outbox.add(sc);
  removals.delete(sc);          // re-edited after an undo: push, don't delete
  saveOutbox();
  scheduleSync();
}
function queueRemoval(sc) {
  if (!REMOTE_EDITS) return;
  outbox.delete(sc);
  removals.add(sc);
  saveOutbox();
  scheduleSync();
}

async function flushSync() {
  if (!REMOTE_EDITS || syncing || !syncPending()) return;
  syncing = true;
  renderSyncState();
  // Snapshot what we are sending: an edit made DURING the request must stay
  // queued rather than being dropped by a success that predates it.
  const sendingPush = [...outbox], sendingRemove = [...removals];
  const reels = {};
  for (const sc of sendingPush) if (store.reels[sc]) reels[sc] = store.reels[sc];
  try {
    const resp = await fetch('api/edits', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        version: VERSION, device: store.device, reels, remove: sendingRemove,
      }),
    });
    if (!resp.ok) throw new Error('HTTP ' + resp.status + ' ' + (await resp.text()).slice(0, 120));
    for (const sc of sendingPush) outbox.delete(sc);
    for (const sc of sendingRemove) removals.delete(sc);
    saveOutbox();
    lastSyncError = '';
  } catch (err) {
    // Keep the outbox intact and try again on the next edit or page focus.
    lastSyncError = String(err.message || err);
    console.warn('edit sync failed', err);
  } finally {
    syncing = false;
    renderSyncState();
  }
}

/* Merge the server's edits into ours on load, so a label made on another
   device (or before this browser's cache was cleared) shows up here. Same
   per-reel last-write-wins rule as review.py's importer and the Worker's
   upsert — three places, one rule, compared on the ISO-8601 string. */
async function pullSync() {
  if (!REMOTE_EDITS) return;
  try {
    const resp = await fetch('api/edits', { headers: { accept: 'application/json' } });
    if (!resp.ok) throw new Error('HTTP ' + resp.status);
    const payload = await resp.json();
    if (!payload || payload.version !== VERSION || !payload.reels) return;
    let changed = 0;
    for (const [sc, remote] of Object.entries(payload.reels)) {
      if (!BY.has(sc) || !remote || !remote.updated_at) continue;
      const mine = store.reels[sc];
      if (mine && mine.updated_at && mine.updated_at >= remote.updated_at) continue;
      // Nothing to gain from importing a remote edit the BAKED manifest
      // already reflects — it would just inflate the "unexported" counter.
      const r = REELS[BY.get(sc)];
      if (!mine && r.rev && r.rev >= remote.updated_at) continue;
      store.reels[sc] = {
        category: remote.category,
        deleted: !!remote.deleted,
        updated_at: remote.updated_at,
      };
      changed++;
    }
    if (changed) { save(); setQueue(qname); showToast(changed + ' edit(s) synced from the server'); }
    lastSyncError = '';
  } catch (err) {
    lastSyncError = String(err.message || err);
    console.warn('edit pull failed', err);
  }
  renderSyncState();
}

function renderSyncState() {
  const el = $('syncstate');
  if (!el) return;
  if (!REMOTE_EDITS) { el.style.display = 'none'; return; }
  el.style.display = 'block';
  if (syncing) { el.textContent = 'Saving to server…'; el.className = 'help'; return; }
  if (syncPending()) {
    el.textContent = syncPending() + ' edit(s) not yet on the server'
      + (lastSyncError ? ' — ' + lastSyncError : '');
    el.className = 'help warn';
    return;
  }
  el.textContent = 'All edits saved to the server.';
  el.className = 'help';
}

// Retry on return-to-foreground: the common failure is a backgrounded tab or a
// dropped Wi-Fi link, and both end with the page becoming visible again.
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') flushSync();
});
window.addEventListener('online', flushSync);

/* ---------- Queues -------------------------------------------------------
   The sidebar picks a QUEUE and the studio shows one reel of it at a time.
   That is also why this app can't blow up mobile Safari the way a 1500-slide
   feed would: at most one <video> is ever in the DOM. Any future view that
   shows many reels at once must still prune or virtualise. */
function needsReview(r) {
  if (delOf(r)) return false;
  if (humanOf(r)) return false;       // a confirmed reel leaves the inbox
  const c = catOf(r);
  return !c || FALLBACKS.includes(c);
}
function queueOf(name) {
  if (name === TRASH) return REELS.filter(r => delOf(r));
  const live = REELS.filter(r => !delOf(r));
  // Newest first: the inbox is where fresh saves land, so start with them.
  // `d` is the reel's ISO publish time, so a string compare is chronological;
  // undated reels sort last.
  if (name === INBOX) return live.filter(needsReview)
    .sort((a, b) => (b.d || '').localeCompare(a.d || ''));
  if (name === ALL)   return live;
  return live.filter(r => catOf(r) === name);   // a specific category
}

let qname = INBOX, queue = [], cur = 0;

const NAV = [
  { k: INBOX,      ic: '◫' },
  { k: ALL,        ic: '▦' },
  { k: CATEGORIES, ic: '◈' },
  { k: TRASH,      ic: '▤' },
];
function renderNav() {
  const isCat = ![INBOX, ALL, TRASH].includes(qname);
  $('nav').innerHTML = NAV.map(n => {
    const on = n.k === qname || (n.k === CATEGORIES && isCat);
    return '<button class="nav' + (on ? ' on' : '') + '" data-nav="' + esc(n.k) + '">' +
           '<span class="ic">' + n.ic + '</span><span class="tx">' + esc(n.k) + '</span></button>';
  }).join('');
}

function setQueue(name, keepSc) {
  qname = name;
  queue = queueOf(name);
  cur = 0;
  if (keepSc) {
    const i = queue.findIndex(r => r.sc === keepSc);
    if (i >= 0) cur = i;
  }
  renderNav();
  render();
}

/* ---------- Sidebar counters ------------------------------------------- */
function renderSide() {
  const awaiting = REELS.filter(needsReview).length;
  const today = new Date().toISOString().slice(0, 10);
  const done = REELS.filter(r => stampOf(r).slice(0, 10) === today).length;
  $('qn').textContent = awaiting;
  $('ql').textContent = 'reel' + (awaiting === 1 ? '' : 's') + ' awaiting review';
  $('qh').textContent = done + ' reviewed today';

  const n = pendingCount();
  $('export').disabled = !n;
  $('export').textContent = n ? 'Export ' + n + ' edit' + (n === 1 ? '' : 's') : 'Export edits';
  $('reset').style.display = n ? 'block' : 'none';
  $('pend').textContent = REELS.length + ' reels · built ' + GENERATED.slice(0, 10);
}

/* ---------- Render one reel -------------------------------------------- */
function fmtTime(s) {
  if (!isFinite(s) || s < 0) s = 0;
  const m = Math.floor(s / 60), ss = Math.floor(s % 60);
  return String(m).padStart(2, '0') + ':' + String(ss).padStart(2, '0');
}

function render() {
  renderSide();
  const r = queue[cur];
  document.body.classList.toggle('isempty', !r);

  if (!r) {
    stopVideo();
    $('crumb').textContent = qname;
    $('emptybig').textContent = qname === INBOX ? 'Inbox clear' : 'Nothing here';
    $('emptysmall').textContent = qname === INBOX
      ? 'Every reel has a confirmed category. Export your edits from the sidebar.'
      : 'No reels in ' + qname + '.';
    return;
  }

  $('crumb').textContent = qname + '   /   Reel ' +
    String(cur + 1).padStart(2, '0') + ' of ' + queue.length;
  $('prev').disabled = cur === 0;
  $('next').disabled = cur >= queue.length - 1;

  const cat = catOf(r), isDel = delOf(r), human = humanOf(r);

  // --- player
  const vp = $('viewport'), vid = $('vid');
  stopVideo();
  releaseBlob();
  const picked = PICKED.get(r.sc);
  if (picked) {
    // A file the user handed us explicitly: playable even from a file:// page.
    vp.classList.remove('novid');
    blobUrl = URL.createObjectURL(picked);
    vid.src = blobUrl;
    vid.load();
    autoplay();
  } else if (r.v && !isDel && !FILEPROTO) {
    vp.classList.remove('novid');
    vid.src = 'videos/' + r.sc + '.mp4';
    vid.load();
    autoplay();
  } else {
    vp.classList.add('novid');
    vid.removeAttribute('src');
    $('novideomsg').textContent = isDel
      ? (REMOTE_DELETE
          ? 'Trashed reels have their video removed from R2. Restore it, then run '
            + '`python pipeline.py web --upload` to watch it again.'
          : 'Deleted reels are not copied into the bundle. Restore it, then rebuild to watch.')
      : FILEPROTO
        ? 'This page was opened as a file, and browsers refuse to load local video that way.'
        : 'No video file for this reel.';
  }
  $('vcap').textContent = r.c || '(no caption)';
  $('vsubcap').textContent = (r.o ? '@' + r.o : 'unknown') + (r.d ? '  ·  ' + r.d.slice(0, 10) : '');
  $('dur').textContent = '00:00';
  $('elapsed').textContent = '00:00';
  $('prog').style.width = '0%';
  $('scrub').style.left = '0%';

  // --- transcript card
  $('ttext').textContent = r.t || 'No speech detected in this reel.';
  $('ttext').classList.toggle('none', !r.t);

  // --- inspector
  $('meta').textContent = (r.o ? '@' + r.o : 'unknown creator') + '   ·   ' +
    (r.dur ? Math.round(r.dur) + ' sec reel' : 'reel');
  // The AI panel shows the BAKED manifest value (the classifier's own call),
  // while the selector below shows the effective choice including local edits.
  const aiConfirmed = !!r.rev || r.conf === '1.0';
  $('ailbl').textContent = aiConfirmed ? 'CONFIRMED CATEGORY' : 'AI SUGGESTED CATEGORY';
  $('aicat').textContent = r.cat || 'Unclassified';
  $('chip').textContent = aiConfirmed ? 'confirmed'
    : (r.conf ? Math.round(parseFloat(r.conf) * 100) + '% match' : 'no score');
  $('chip').style.display = (r.cat || r.conf) ? 'flex' : 'none';

  $('selcat').textContent = cat || 'Choose a category';
  $('capt').textContent = r.c || 'No caption.';
  $('capt').classList.toggle('none', !r.c);
  $('tprev').textContent = r.t || 'No speech detected.';
  $('tprev').classList.toggle('none', !r.t);
  $('viewt').style.display = r.t ? 'block' : 'none';

  $('approve').textContent = human && cat ? '✓   Category confirmed' : '✓   Confirm category & keep';
  $('approve').disabled = false;
  $('trash').textContent = isDel ? 'Restore reel' : 'Move to trash';
  $('trash').style.background = isDel ? '#fff' : 'var(--delbg)';
  $('trash').style.borderColor = isDel ? 'var(--ghostline)' : 'var(--delline)';
  $('trash').style.color = isDel ? 'var(--ink)' : 'var(--delink)';
  $('delhelp').textContent = isDel
    ? 'Restoring keeps the reel; rebuild on the Mac to get its video back.'
    : 'You can restore deleted reels from Trash.';
}

/* ---------- Navigation ------------------------------------------------- */
function go(d) {
  const n = cur + d;
  if (n < 0 || n >= queue.length) return;
  cur = n;
  slide(d);
  render();
}
// After an action that removes the reel from this queue, stay at the same index
// (the next reel slides in) and clamp at the end.
function advanceAfterAction(sc) {
  queue = queueOf(qname);
  if (cur >= queue.length) cur = Math.max(0, queue.length - 1);
  render();
}

$('prev').addEventListener('click', () => go(-1));
$('next').addEventListener('click', () => go(1));

$('nav').addEventListener('click', e => {
  const b = e.target.closest('.nav');
  if (!b) return;
  if (b.dataset.nav === CATEGORIES) openCats(true);
  else setQueue(b.dataset.nav);
});

/* ---------- Offline fallback: play videos the user hands us -------------
   The bundle normally comes over http:// (serve.py, or a server app on the
   device). When it is opened straight off the filesystem instead, NO browser
   will load videos/*.mp4 — a relative local subresource from a file:// page is
   blocked, on iOS and desktop alike, and the page looks fine because all the
   reel TEXT is inlined. Verified, not assumed.

   A file the user picks is different: it arrives as a File object with explicit
   user consent, and URL.createObjectURL() gives it a blob: URL that plays from
   a file:// page. So the no-server path is "tap the button, select the videos
   folder's contents once per session". Matching is by filename, which is the
   shortcode — the same key the manifest and the bundle already use. */
const FILEPROTO = location.protocol === 'file:';
const PICKED = new Map();
let blobUrl = null;
function releaseBlob() {
  if (blobUrl) { try { URL.revokeObjectURL(blobUrl); } catch (e) {} blobUrl = null; }
}

if (FILEPROTO) {
  document.body.classList.add('offline');
  $('pickhint').textContent =
    'Tap the button, open this bundle’s videos folder, Select All, then Open. ' +
    'They stay loaded until you close the page.';
}

$('pickbtn').addEventListener('click', () => $('pick').click());
$('pick').addEventListener('change', () => {
  for (const f of $('pick').files) {
    const sc = f.name.replace(/\.[^.]+$/, '');
    if (BY.has(sc)) PICKED.set(sc, f);
  }
  document.body.classList.toggle('haspicked', PICKED.size > 0);
  $('pickbadge').textContent = PICKED.size + ' LOADED';
  $('pickhint').textContent = PICKED.size
    ? PICKED.size + ' video(s) loaded for this session.'
    : 'None of those filenames matched a reel in this bundle.';
  render();
});

/* ---------- Video ------------------------------------------------------ */
const vid = $('vid');
let muted = true, speed = 1;

function stopVideo() { try { vid.pause(); } catch (e) {} $('viewport').classList.remove('playing'); setChip(); }
/* Two different "on"s, on purpose. The play button follows INTENT
   (!paused): after a swipe, play() fires 'play' while readyState is still 0,
   and gating the overlay on readyState left the big play button sitting over
   a reel that was about to start (and over every buffering stall). The chip
   follows REALITY (frames actually flowing), and 'playing'/'waiting' below
   are what re-run this once data arrives — 'play' alone fires too early. */
function setChip() {
  const want = !vid.paused && !vid.ended;
  const on = want && vid.readyState > 2;
  $('ptext').textContent = on ? 'PLAYING' : (want ? 'LOADING' : 'PAUSED');
  $('pdot').textContent = on ? '●' : '❙❙';
  $('pp').innerHTML = want ? '&#10073;&#10073;' : '&#9654;';
  $('bigplay').innerHTML = want ? '&#10073;&#10073;' : '&#9654;';
  $('viewport').classList.toggle('playing', want);
}
function toggle() {
  if (vid.paused) { vid.muted = muted; vid.playbackRate = speed; vid.play().catch(() => {}); }
  else vid.pause();
}
/* Start the current reel without a tap, the way a reel feed does.
   iOS only grants autoplay to a MUTED video, so an unmuted attempt can be
   rejected — when that happens we fall back to muted rather than leaving a
   still frame, and flip the mute button so the UI matches reality instead of
   claiming sound that isn't playing. */
function autoplay() {
  if (!vid.getAttribute('src')) return;
  vid.muted = muted;
  vid.playbackRate = speed;
  vid.play().catch(() => {
    if (vid.muted) return;             // blocked for some other reason
    muted = true;
    vid.muted = true;
    syncMuteBtn();
    vid.play().catch(() => {});
  });
}
/* A reel restored from trash AFTER its R2 object was deleted 404s here. With no
   handler the viewport just stays black, which is the hardest kind of failure
   to diagnose on a tablet — so say what happened and how to fix it. */
vid.addEventListener('error', () => {
  if (!vid.getAttribute('src')) return;   // src cleared on purpose by render()
  $('viewport').classList.add('novid');
  $('novideomsg').textContent = REMOTE_DELETE
    ? 'This reel’s video is not in R2 — it was removed when you trashed it. '
      + 'Run `python pipeline.py web --upload` on the Mac to put it back.'
    : 'The video could not be loaded.';
});

vid.addEventListener('play', setChip);
vid.addEventListener('playing', setChip);
vid.addEventListener('waiting', setChip);
vid.addEventListener('pause', setChip);
vid.addEventListener('ended', setChip);
vid.addEventListener('loadedmetadata', () => {
  $('dur').textContent = fmtTime(vid.duration);
  const r = queue[cur];
  if (r && isFinite(vid.duration)) {      // fills the design's "18 sec reel"
    r.dur = vid.duration;
    $('meta').textContent = (r.o ? '@' + r.o : 'unknown creator') +
      '   ·   ' + Math.round(vid.duration) + ' sec reel';
  }
});
vid.addEventListener('timeupdate', () => {
  if (!isFinite(vid.duration) || !vid.duration) return;
  const p = (vid.currentTime / vid.duration) * 100;
  $('prog').style.width = p + '%';
  $('scrub').style.left = p + '%';
  $('elapsed').textContent = fmtTime(vid.currentTime);
});
// Tap-to-pause, but only a real tap: a swipe ends in a click event too, and
// without the travel check every reel change would also toggle playback.
// bigplay is included because it sits dead centre over the video — the most
// natural place to start a swipe — so it has to accept gestures as well as
// clicks. #pp lives in the control bar, outside the gesture area, so it stays
// a plain button.
function tapToggle() { if (gTravel <= SWIPE_SLOP) toggle(); }
$('bigplay').addEventListener('click', tapToggle);
$('pp').addEventListener('click', toggle);
$('viewport').addEventListener('click', e => {
  if (e.target === vid) tapToggle();
});

/* ---------- Reel-style swipe gestures ---------------------------------------
   Swipe up / left for the next reel, down / right for the previous one —
   vertical is the reel-feed convention, horizontal matches the Previous/Next
   buttons and the arrow keys, and accepting whichever axis dominates means
   neither is wrong.

   Pointer Events, not touch events: one code path covers finger, trackpad and
   Apple Pencil, and `setPointerCapture` keeps a gesture that leaves the
   viewport mid-swipe (easy to do on a 664px-wide card) from being dropped.

   Thresholds are in SCREEN pixels, which is what we want. The canvas is scaled
   by --s, so design-space distances would ask for more finger travel on a
   smaller iPad for the same visual gesture. */
const SWIPE_MIN = 48;    // travel before it counts as a swipe at all
const SWIPE_SLOP = 12;   // travel still forgiven as a tap
let gX = 0, gY = 0, gId = null, gTravel = 0;

function nudge(dir) {
  const vp = $('viewport'), cls = dir > 0 ? 'nudgeup' : 'nudgedown';
  vp.classList.remove(cls);
  void vp.offsetWidth;                  // restart the animation
  vp.classList.add(cls);
  setTimeout(() => vp.classList.remove(cls), 220);
}
// The incoming reel slides in from the direction you pushed. Called by go(),
// so arrow keys and the Previous/Next buttons animate the same as a swipe.
function slide(dir) {
  const vp = $('viewport'), cls = dir > 0 ? 'slideup' : 'slidedown';
  vp.classList.remove('slideup', 'slidedown');
  void vp.offsetWidth;
  vp.classList.add(cls);
  setTimeout(() => vp.classList.remove(cls), 260);
}

$('viewport').addEventListener('pointerdown', e => {
  if (e.pointerType === 'mouse' && e.button !== 0) return;
  // The video surface, plus the centre play button that sits on top of it:
  // that button is exactly where a thumb lands, so refusing gestures there
  // left a 72px dead patch in the middle of the card. Everything else in the
  // viewport (scrim, caption, status chip) is pointer-events:none, so the
  // video is the hit target across the rest of it.
  if (e.target !== vid && e.target !== $('bigplay')) return;
  gId = e.pointerId; gX = e.clientX; gY = e.clientY; gTravel = 0;
  try { $('viewport').setPointerCapture(e.pointerId); } catch (err) {}
});
$('viewport').addEventListener('pointermove', e => {
  if (e.pointerId !== gId) return;
  gTravel = Math.max(gTravel, Math.hypot(e.clientX - gX, e.clientY - gY));
});
$('viewport').addEventListener('pointerup', e => {
  if (e.pointerId !== gId) return;
  gId = null;
  const dx = e.clientX - gX, dy = e.clientY - gY;
  const vertical = Math.abs(dy) >= Math.abs(dx);
  const travel = vertical ? Math.abs(dy) : Math.abs(dx);
  if (travel < SWIPE_MIN) return;       // a tap, or an aborted drag
  // Up or left => forward. Both read as "push the current reel away".
  const dir = (vertical ? dy < 0 : dx < 0) ? 1 : -1;
  if (dir > 0 && cur >= queue.length - 1) { nudge(1); return; }
  if (dir < 0 && cur <= 0) { nudge(-1); return; }
  go(dir);
});
// A cancelled pointer (system gesture, palm rejection) must not leave gTravel
// stale, or the next genuine tap gets eaten by the swipe check above.
$('viewport').addEventListener('pointercancel', () => { gId = null; gTravel = 0; });

// Factored out of the click handler because autoplay() also has to force the
// button back to "muted" when iOS refuses sound.
function syncMuteBtn() {
  // Matches the design's volume glyph; the ")) " waves drop off and the glyph
  // greys out when muted, so state reads without relying on colour alone.
  $('mute').classList.toggle('off', muted);
  $('mute').innerHTML = muted ? '&#9686;' : '&#9686;))';
  $('mute').title = muted ? 'Unmute' : 'Mute';
}
$('mute').addEventListener('click', () => {
  muted = !muted; vid.muted = muted;
  syncMuteBtn();
  // Unmuting mid-reel should also start it if autoplay was declined earlier:
  // this click IS the user gesture iOS was waiting for.
  if (vid.paused) autoplay();
});
$('speed').addEventListener('click', () => {
  const steps = [1, 1.25, 1.5, 2, 0.5];
  speed = steps[(steps.indexOf(speed) + 1) % steps.length];
  vid.playbackRate = speed;
  $('speed').textContent = (speed === 1 ? '1' : String(speed)) + '×';
});
$('fs').addEventListener('click', () => {
  // iOS only allows fullscreen on the video element itself, via its own API.
  if (vid.webkitEnterFullscreen) { try { vid.webkitEnterFullscreen(); return; } catch (e) {} }
  const el = $('viewport');
  if (document.fullscreenElement) document.exitFullscreen();
  else if (el.requestFullscreen) el.requestFullscreen().catch(() => {});
});

function seekFromEvent(e) {
  if (!isFinite(vid.duration) || !vid.duration) return;
  const box = $('track').getBoundingClientRect();
  const x = (e.touches ? e.touches[0].clientX : e.clientX) - box.left;
  vid.currentTime = Math.max(0, Math.min(1, x / box.width)) * vid.duration;
}
$('trackwrap').addEventListener('click', seekFromEvent);
$('trackwrap').addEventListener('touchmove', e => { e.preventDefault(); seekFromEvent(e); }, { passive: false });

/* ---------- Actions ---------------------------------------------------- */
$('approve').addEventListener('click', () => {
  const r = queue[cur];
  if (!r) return;
  const cat = catOf(r);
  if (!cat || FALLBACKS.includes(cat)) { openCats(false); return; }
  edit(r.sc, { category: cat });        // stamps updated_at -> becomes a human label
  showToast('Confirmed “' + cat + '”');
  advanceAfterAction(r.sc);
});

/* ---------- Remote video delete ----------------------------------------
   Baked by the builder (see build_html): true only when this page is served by
   the Cloudflare Worker, which is the one origin with a DELETE handler. The
   offline bundle's serve.py would answer 501, so the page must not attempt it
   there — on a plane that would be a guaranteed failing request per delete.

   This frees R2 storage; it does NOT remove the local mp4. The manifest's soft
   delete stays the source of truth, and `python pipeline.py web --upload`
   re-uploads the object if the reel is later restored. So the UI is honest
   about what Undo can and cannot put back. */
const REMOTE_DELETE = /*__REMOTEDEL__*/false;

function deleteRemoteVideo(sc) {
  if (!REMOTE_DELETE) return;
  // Fire and forget: the manifest delta is already written, so the review
  // decision must not depend on the network. A failure is reported, never
  // rolled back — re-running `web --upload --delete` reconciles the bucket.
  fetch('videos/' + sc + '.mp4', { method: 'DELETE' })
    .then(resp => {
      if (resp.status === 204) return;
      return resp.text().then(body => {
        console.warn('R2 delete failed', resp.status, body);
        showToast('Kept locally — R2 delete failed (' + resp.status + ')');
      });
    })
    .catch(err => {
      console.warn('R2 delete failed', err);
      showToast('Kept locally — R2 delete could not be sent');
    });
}

$('trash').addEventListener('click', () => {
  const r = queue[cur];
  if (!r) return;
  const nowDel = !delOf(r);
  const undo = edit(r.sc, { deleted: nowDel });
  // Undo restores the manifest delta, but it cannot un-delete the R2 object,
  // so say so rather than implying a symmetry that isn't there.
  const label = nowDel
    ? (REMOTE_DELETE ? 'Moved to trash — video removed from R2' : 'Moved to trash')
    : 'Restored';
  showToast(label, () => { undo(); advanceAfterAction(r.sc); });
  if (nowDel) deleteRemoteVideo(r.sc);
  advanceAfterAction(r.sc);
});

$('change').addEventListener('click', () => openCats(false));
$('sel').addEventListener('click', () => openCats(false));

/* ---------- Category picker --------------------------------------------
   `pickQueue` distinguishes the two jobs the same list does: the sidebar's
   "Categories" entry switches the QUEUE, while the inspector assigns a
   CATEGORY to the current reel. */
let pickQueue = false;
function openCats(asQueue) {
  pickQueue = !!asQueue;
  $('catsh').textContent = pickQueue
    ? 'Jump to a category.'
    : 'Assign a category to this reel, or type a new name to create one.';
  $('catsearch').style.display = pickQueue ? 'none' : 'block';
  $('catsearch').value = '';
  $('catov').classList.add('on');
  renderCats();
  if (!pickQueue) setTimeout(() => $('catsearch').focus(), 50);
}
function closeCats() { $('catov').classList.remove('on'); }

function renderCats() {
  const q = $('catsearch').value.trim();
  const live = REELS.filter(r => !delOf(r));
  const counts = new Map();
  for (const r of live) { const c = catOf(r); if (c) counts.set(c, (counts.get(c) || 0) + 1); }

  let names = [...new Set([...CATS, ...FALLBACKS, ...counts.keys()])];
  if (pickQueue) names = names.filter(c => counts.get(c));
  if (q) names = names.filter(c => c.toLowerCase().includes(q.toLowerCase()));
  names.sort((a, b) => {
    const fa = FALLBACKS.includes(a), fb = FALLBACKS.includes(b);
    if (fa !== fb) return fa ? 1 : -1;           // fallbacks sink
    return (counts.get(b) || 0) - (counts.get(a) || 0);
  });

  const r = queue[cur];
  const sel = !pickQueue && r ? catOf(r) : qname;
  let html = names.map(c =>
    '<button class="catrow' + (c === sel ? ' sel' : '') + '" data-cat="' + esc(c) + '">' +
    '<span>' + esc(c) + '</span><span class="ct">' + (counts.get(c) || 0) + '</span></button>'
  ).join('');

  const exact = names.some(c => c.toLowerCase() === q.toLowerCase());
  if (!pickQueue && q && !exact) {
    html = '<button class="catrow new" data-cat="' + esc(q) + '">' +
           '<span>Create “' + esc(q) + '”</span></button>' + html;
  }
  $('catlist').innerHTML = html || '<div class="help">No categories yet — run the categorize stage.</div>';
}
$('catsearch').addEventListener('input', renderCats);
$('catlist').addEventListener('click', e => {
  const b = e.target.closest('.catrow');
  if (!b) return;
  const name = b.dataset.cat;
  closeCats();
  if (pickQueue) { setQueue(name); return; }
  const r = queue[cur];
  if (!r) return;
  edit(r.sc, { category: name });
  showToast('Set to “' + name + '”');
  advanceAfterAction(r.sc);
});
$('catclose').addEventListener('click', closeCats);
$('catov').addEventListener('click', e => { if (e.target === $('catov')) closeCats(); });

/* ---------- Transcript modal ------------------------------------------ */
$('viewt').addEventListener('click', () => {
  const r = queue[cur];
  if (!r) return;
  $('tovsub').textContent = (r.o ? '@' + r.o : '') + (r.d ? '  ·  ' + r.d.slice(0, 10) : '');
  $('tfull').textContent = r.t || 'No speech detected.';
  $('tov').classList.add('on');
});
$('tclose').addEventListener('click', () => $('tov').classList.remove('on'));
$('tov').addEventListener('click', e => { if (e.target === $('tov')) $('tov').classList.remove('on'); });

/* ---------- Toast ------------------------------------------------------ */
let toastT = 0, toastFn = null;
function showToast(text, undoFn) {
  $('toasttext').textContent = text;
  toastFn = undoFn || null;
  $('undo').style.display = toastFn ? 'block' : 'none';
  $('toast').classList.add('on');
  clearTimeout(toastT);
  toastT = setTimeout(hideToast, 4000);
}
function hideToast() { $('toast').classList.remove('on'); toastFn = null; }
$('undo').addEventListener('click', () => { if (toastFn) toastFn(); hideToast(); });

/* ---------- Export -----------------------------------------------------
   UNCHANGED. iOS Safari ignores <a download> in most contexts, so try the Web
   Share sheet first (which can "Save to Files"), then a download, then show
   the JSON for manual copy. At least one of the three always works. */
function exportName() {
  const t = new Date().toISOString().replace(/[-:]/g, '').replace(/\..+/, '');
  return 'review-' + store.device + '-' + t + '.json';
}
async function doExport() {
  const n = pendingCount();
  if (!n) { alert('No edits to export.'); return; }
  store.exported_at = new Date().toISOString();
  save();
  const text = JSON.stringify(store, null, 2);
  const name = exportName();

  try {
    const file = new File([text], name, { type: 'application/json' });
    if (navigator.canShare && navigator.canShare({ files: [file] })) {
      await navigator.share({ files: [file], title: name });
      return;
    }
  } catch (e) { if (e && e.name === 'AbortError') return; }

  try {
    const blob = new Blob([text], { type: 'application/json' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = name;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    return;
  } catch (e) {}

  $('dlgmsg').textContent = 'Copy this into a file named ' + name +
    ' and drop it in data/review-inbox/ on your Mac.';
  $('dlgtext').value = text;
  $('dlg').classList.add('on');
}
$('export').addEventListener('click', doExport);
$('dlgclose').addEventListener('click', () => $('dlg').classList.remove('on'));
$('dlgcopy').addEventListener('click', async () => {
  const t = $('dlgtext');
  try { await navigator.clipboard.writeText(t.value); $('dlgcopy').textContent = 'Copied ✓'; }
  catch (e) { t.select(); document.execCommand('copy'); $('dlgcopy').textContent = 'Copied ✓'; }
});

$('reset').addEventListener('click', () => {
  const n = pendingCount();
  if (!n) { alert('No local edits.'); return; }
  if (!confirm('Discard ' + n + ' unexported edit(s)? Anything already imported on the Mac is unaffected.')) return;
  store.reels = {}; save(); setQueue(qname);
});

/* ---------- Keyboard (matches the hint in the design) ------------------ */
document.addEventListener('keydown', e => {
  const anyOv = document.querySelector('.ov.on');
  if (anyOv) {
    if (e.key === 'Escape') { closeCats(); $('tov').classList.remove('on'); $('dlg').classList.remove('on'); }
    if (e.key === 'Enter' && anyOv === $('catov')) {
      const first = $('catlist').querySelector('.catrow');
      if (first) first.click();
    }
    return;
  }
  if (e.key === 'ArrowRight' || e.key === 'j') { e.preventDefault(); go(1); }
  else if (e.key === 'ArrowLeft' || e.key === 'k') { e.preventDefault(); go(-1); }
  else if (e.key === ' ') { e.preventDefault(); toggle(); }
  else if (e.key === 'c') openCats(false);
  else if (e.key === 'Enter') $('approve').click();
  else if (e.key === 'm') $('mute').click();
});

/* ---------- Fit the fixed design canvas to this screen ----------------- */
/* Scale to fit, then hand any leftover WIDTH to the canvas instead of leaving
   it as blank bands. Safari's address/tab bars eat height, so a landscape iPad
   is always wider than the 4:3 design (12.9": ~1366x930, 11": ~1180x740), and a
   pure uniform scale letterboxed both sides by 60-100px. --x is that surplus in
   design pixels; the player and transcript cards widen by it and the inspector
   and Previous/Next shift right by it, so nothing reflows or changes size
   vertically. Taller-than-4:3 screens keep the original width-fit (--x = 0). */
function fit() {
  const w = window.innerWidth, h = window.innerHeight;
  const s = Math.min(w / 1366, h / 1024);
  const x = Math.max(0, w / s - 1366);
  const st = document.documentElement.style;
  st.setProperty('--s', s);
  st.setProperty('--x', x + 'px');
  st.setProperty('--tx', (w - (1366 + x) * s) / 2 + 'px');
  st.setProperty('--ty', (h - 1024 * s) / 2 + 'px');
}
window.addEventListener('resize', fit);
window.addEventListener('orientationchange', () => setTimeout(fit, 120));
fit();

setQueue(INBOX);
renderSyncState();
// After the first render, so a slow or failing request never delays the page.
pullSync();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    run()
