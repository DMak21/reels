# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A local CLI pipeline that pulls a user's saved Instagram reels, transcribes their audio on-device, and auto-categorizes them with AWS Bedrock (Claude), producing `output/reels_categorized.csv`.

## Commands

```bash
# Routine refresh: fetch new reels -> process -> R2 -> deploy -> prove the
# Access gate is still on. This is the everyday command; stages below are for
# debugging one piece. Reads R2 creds from ~/.config/reels-pipeline/r2.env.
./sync.sh

# Setup
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Run stages (all resumable/idempotent off data/reels.csv)
python pipeline.py auth                       # import IG session from Chrome cookie
python pipeline.py fetch --limit 5            # pull saved reels (captions/metadata/videos)
python pipeline.py fetch-dm --list-threads     # find a chat URL
python pipeline.py fetch-dm --chat <url> --since 2026-08-01   # reels shared in ONE chat
python pipeline.py transcribe                 # on-device transcription (MLX by default)
python pipeline.py categorize                 # Bedrock taxonomy discovery + classify
python pipeline.py export                      # write output/reels_categorized.csv
python pipeline.py insights                    # per-category report -> output/insights.md
python pipeline.py gallery                     # desktop HTML browser -> output/reels.html
python pipeline.py relabel                     # import output/reel_labels.csv from the gallery
python pipeline.py all                         # fetch -> transcribe -> categorize -> export -> insights -> gallery

# iPad review loop (see "Reviewing on your iPad" below) — NOT part of `all`
python pipeline.py review                      # import iPad edits, rebuild output/ReelsReview/
python pipeline.py review --serve 8000         # ...and serve it to your iPad over Wi-Fi
python pipeline.py review --pull               # also merge the online D1 edit store
python pipeline.py review --pull --no-import --no-build   # pull only, no bundle rebuild

# Online review (see "Reviewing from anywhere" below) — NOT part of `all`
python pipeline.py web                         # generate output/ReelsWeb/ (Cloudflare Worker + R2)

# Common flags
--limit N               # process at most N reels (testing)
--force                 # ignore caches / redo completed work (re-download, re-transcribe, rediscover taxonomy)
--whisper-model base    # override model size (tiny|base|small|medium|large-v3)
--chat URL              # fetch-dm: chat URL (…/direct/t/<id>/) or bare thread id
--since / --until DATE  # fetch-dm: inclusive YYYY-MM-DD UTC window on when a reel was SHARED
--urls-only             # fetch-dm: write the URL list only; no downloads, no manifest writes
--include-stories       # fetch-dm: also keep shared stories (reel_share)
--list-threads          # fetch-dm: print recent chats + their URLs, then exit
--bundle DIR            # review: bundle location (default output/ReelsReview)
--serve [PORT]          # review: serve the bundle on the LAN (default 8000)
--no-import             # review: only rebuild; don't drain data/review-inbox/
--pending               # review: bundle ONLY reels awaiting review (~1GB, not 12GB)
--pull                  # review: merge the online D1 edit store (needs CF_ACCESS_* token)
--url URL               # review --pull: Worker base URL (default REELS_WEB_URL / data/d1.json)
--no-build              # review: import/pull only; skip the bundle rebuild
--web-dir DIR           # web: Worker project directory (default output/ReelsWeb)
--public                # web: enable the workers.dev URL — ONLY after Access is applied
--upload                # web: push the video farm to R2 (needs the R2_* env vars)
--delete                # web --upload: also drop R2 objects whose reel was soft-deleted

# Stages can also be run directly for debugging:
python fetch.py
```

There are no tests, linter config, or build step — it's a plain-Python CLI.

## Architecture

The whole pipeline is a set of **stages that share one CSV manifest** (`data/reels.csv`) as the single source of truth — there is no database. This is the key design idea: each stage loads the manifest, fills only the columns it owns, and writes it back, which is what makes every stage resumable after an interruption.

- `pipeline.py` — argparse CLI orchestrator; dispatches to each stage module. Stages are imported lazily so an unrelated stage's heavy deps (whisper, boto3) don't load. `--whisper-model` mutates `config.WHISPER_MODEL` at runtime before dispatch.
- `config.py` — all paths (resolved relative to the file, not CWD), the canonical `CSV_COLUMNS` order, and every tunable (transcription backend + whisper model, AWS profile/region/model IDs, batch sizes, `TAXONOMY_SAMPLE_SIZE`, truncation limits). Change behavior here first.
- `progress.py` — dependency-free progress helpers shared by the long stages. `Progress` is for loops with a **known total** (transcribe, categorize): per-item `[n/total]` lines with elapsed time, % complete, and an ETA (averaged over items so far). `Ticker` is for a **stream of unknown total** (fetch iterates a paged feed): running count + elapsed, no %/ETA. Both share a `.start()/.done()/.fail()/.summary()` shape and print a final summary with a failure count. `fmt_duration`/`fmt_size` format the human-readable pieces. Use these for any new per-item loop rather than ad-hoc prints.
- `manifest.py` — load/save/upsert helpers for `reels.csv`. `save()` is **merge-safe and cross-process safe**: under a `fcntl` file lock (`data/reels.csv.lock`) it reloads the on-disk manifest and overlays the in-memory frame's *non-empty* cells (keyed by `shortcode`), preserving rows/cells this process never saw, then writes atomically (temp file + replace). This is what lets independent stages run **concurrently** without clobbering each other's columns — a stale in-memory frame saved by one stage can't erase rows another stage added. `upsert()` is keyed by `shortcode` and only overwrites with non-empty values. `load()` tolerates schema growth. `is_empty()` is the shared "is this cell blank" check used to find pending work. Note: `fcntl` is POSIX-only (macOS/Linux).
- `auth.py` (stage 1) — never handles passwords. Reads the `sessionid` cookie from logged-in Chrome via `browser_cookie3` (may trigger a macOS Keychain prompt), loads it into Instaloader, and persists a `data/session-<username>` file. Later runs prefer the saved session and skip Chrome entirely.
- `ig_api.py` — the **single access path to Instagram's private web API**, shared by both fetch stages. **Read cookies with `cookie_value()`, never `jar.get()`.** `jar.get()` raises `CookieConflictError` when a name exists under two domains, and that is the *normal* state here: a fresh `Instaloader()` seeds placeholder cookies (`csrftoken`, `sessionid`, ...) with an empty domain, and the Chrome import adds the real ones under `.instagram.com`, so the merged jar holds two `csrftoken`s. The raise read as an auth failure rather than a data problem — `auth.py`'s saved-session branch swallowed it and the Chrome-import branch died on it, so `fetch` failed outright with a cookie error while the session was perfectly valid. `cookie_value()` prefers the domain-scoped cookie over the placeholder; `auth.py` additionally **clears the jar before the Chrome import** (`update()` merges, it does not replace) so the ambiguity is never baked into the saved session file. Exists because Instagram **retired the legacy `graphql/query?query_hash=...` endpoint Instaloader depends on**: it now 302s to the homepage and answers with the HTML app shell, so every Instaloader call needing it fails with `400 "feedback_required"` or `Expecting value: line 1 column 1` *even when the session cookie is perfectly valid*. That symptom is a liar — it reads as an auth problem and isn't one. `session_status()` therefore replaces `Instaloader.test_login()` by reading `"is_logged_out_user"` out of the app shell. **`Sec-Fetch-Site: same-origin` is load-bearing**: without it `/api/v1/` returns the HTML shell under a misleading **HTTP 200** rather than JSON (established by bisecting the browser-XHR header set one header at a time; it alone flips the response). `get_json()` treats an HTML body as an error for exactly that reason, so a refused request can't surface as an opaque parse failure downstream. Instaloader is still the project's cookie *store* — `auth.py` keeps the Chrome import and the session file, so there stays exactly one auth path — only its network layer is unused.
- `fetch.py` (stage 2) — iterates saved posts via `ig_api` (`feed/saved/posts/`, paged by the opaque `next_max_id` cursor), keeps video reels, downloads each to `data/videos/<shortcode>.mp4`, and **checkpoints the manifest after every reel**. Like `fetch_dm.py`, the saved-feed payload already embeds the full media object — shortcode, owner, caption, `taken_at` *and* signed CDN `video_versions` URLs — so there is **no per-reel metadata call** (one request per ~50 reels, then plain downloads), which also means it works for reels whose author has since gone private. Sleeps `FETCH_SLEEP_SECONDS` between requests to be polite to Instagram. **Fast-resume**: a re-run skips any reel whose video is already on disk *without* a per-post network call or sleep (so an interrupted fetch flies past what's done rather than re-crawling it for minutes) — presence of the video file is the resume key; there is no numeric index to seek to (the saved feed reorders). A failed download still checkpoints the reel's metadata with a blank `video_path`, so a later re-run retries only the misses. `_short_error` collapses instaloader's multi-line connection tracebacks (`HTTPSConnectionPool`/`NameResolutionError`) into a one-line cause; note instaloader's own internal `Warning:`/retry lines come from inside the library and can't be suppressed.
- `fetch_dm.py` (stage 2b) — reels shared in **one DM chat**, bounded by a date window. **Instaloader cannot do this at all** — it has no direct-message support of any kind (its targets are profiles/hashtags/locations/`:feed`/`:stories`/`:saved`), so this stage was the first to talk to Instagram's private web API; `fetch.py` has since joined it there and both now go through `ig_api.py`. **Host and headers are load-bearing**: `i.instagram.com` rejects a web session cookie with HTTP 400 while `www.instagram.com` accepts it, and the endpoint 400s without both `X-IG-App-ID` and a browser-shaped UA. **Known broken as of 2026-11-15**: `direct_v2/inbox/` now returns HTTP 404, so `--list-threads` fails; the per-thread endpoint is untested since. Diagnosing this is its own task — the saved-reels path above is unaffected. The DM payload already embeds the full media object — shortcode, owner, caption, `taken_at` *and* signed CDN `video_versions` URLs — so unlike `fetch.py` there is **no per-reel metadata call**: one request per ~40 messages, then plain downloads (which also means it works for reels whose author has since gone private). Three message types carry media and they are **not** equivalent: `clip` is a real Reel (always kept), `media_share` is a shared feed post (kept only when `media_type == 2`, i.e. video), and `reel_share` is a shared **story** — IG calls the story tray "reels", so its `code` is a 39-char story id that is *not* a `/reel/` permalink and whose media expires, hence skipped unless `--include-stories`. `placeholder` items are shares whose media is gone (deleted post, or the account went private/blocked you) and are counted, not retried. **`--since` is an early stop, not just a filter**: messages page newest-first, so once a page ends older than the window we stop paging entirely rather than walking the whole chat history — that plus `DM_MAX_PAGES` is what bounds an enormous thread. Writes `source` = `dm:<chat title>` and always emits `output/dm_reels_<slug>.csv`; `--urls-only` stops there, otherwise it downloads and checkpoints per reel exactly like `fetch.py` (same `data/videos/<shortcode>.mp4`, same `video_path.exists()` fast-resume). Deliberately outside `all` — it needs you to name a chat.
- `transcribe.py` (stage 3) — on-device transcription (no upload), with two swappable backends behind a common `transcribe(path) -> text` wrapper, selected by `config.TRANSCRIBE_BACKEND`: **`mlx`** (default) runs on the Apple Neural Engine/GPU — 5-10× faster on M-series and the right choice for large libraries; **`faster-whisper`** is the CPU-only fallback (portable but the bottleneck at scale, now 8-threaded). Both decode the mp4 directly (bundled ffmpeg, no separate audio extraction). Writes the `NO_SPEECH` sentinel for music-only/silent clips so they aren't re-transcribed. Checkpoints per reel.

  **Two different kinds of silence, and only one used to be handled.** A music-only reel *has* an audio track, so whisper returns empty text and gets the sentinel. A reel with **no audio stream at all** (silent screen-recordings, text-over-image clips — ~11 of 1758 at time of writing) makes ffmpeg fail outright with `Output file does not contain any stream`, which raised, left the cell blank, and so re-failed that same file on every future run. `_has_no_audio_stream()` now probes with **ffprobe** on the failure path and returns the sentinel instead. It probes rather than matching the ffmpeg error text so a transient decode failure is never silently recorded as "no speech"; any other exception still propagates to the per-item fail-soft handler.
- `categorize.py` (stage 4) — Bedrock via the Converse API. **Pass A** (once) sends a digest of each reel's caption+transcript to a strong model to *discover* a taxonomy, cached to `data/categories.json`. The whole sample goes in ONE prompt, so it's capped at `TAXONOMY_SAMPLE_SIZE` (deterministic evenly-spaced sample) to stay within the context window on large libraries. **Pass B** classifies **all** reels in batches with a cheap model (`_classify_indices` is the shared batch loop), writing `category`+`confidence`. **Refinement** (`TAXONOMY_REFINE`) then closes the coverage gap the sampled taxonomy leaves: if `>= TAXONOMY_REFINE_MIN` reels are still `Uncategorized`, it sends *those* reels back to the strong model for *additional* categories, merges them into `categories.json`, and reclassifies **only** the uncategorized reels — looping up to `TAXONOMY_REFINE_MAX_ROUNDS` until no reels are left, the model proposes nothing new, or the cap is hit. `--force` rediscovers the taxonomy and reclassifies all reels.

  Two fallback labels are kept distinct on purpose (both in `config.py`): `UNCATEGORIZED_LABEL` = reel understood but no category fits; `INSUFFICIENT_LABEL` = too little signal to decide (no caption + no speech). Refinement only sweeps `Uncategorized` — `Insufficient Context` reels genuinely lack signal, so new categories can't help them. A reel the model *omits* from a batch response is left **blank** (not defaulted to a label) so it's retried next run; only a returned-but-unknown category name is coerced to `Uncategorized`. The final summary reports the unmatched split (uncategorized % and insufficient-context %) — a large uncategorized % signals the taxonomy under-covers the library.

- `insights.py` (stage 5) / `gallery.py` (stage 6) / `relabel.py` (stage 7) — local, no-API views over the manifest: a markdown per-category report, a desktop HTML grid + per-category player, and an importer for the labels CSV that player exports. The iPad `review` stage below supersedes the gallery→relabel loop but they coexist safely (both mark a human label with `confidence = 1.0`).
- `review.py` (stage 8) — the **offline iPad reviewer**, and the only stage that writes `deleted`/`reviewed_at`. Builds a self-contained bundle (`output/ReelsReview/{index.html, serve.py, README.txt, videos/}`) you copy to your iPad. `videos/` is a **hardlink farm**, so the bundle costs ~0 extra disk (verify with a single `du -shc data/videos output/ReelsReview/videos`); it falls back to a real copy across volumes or into iCloud, where hardlinks don't work. Symlinks are deliberately unused — Finder won't transfer them to a device.

  **The UI is built to the "Reel Library Review Studio" Figma design and is iPad-landscape only** — it replaced an earlier phone-style vertical swipe feed, and there is deliberately **no narrow/phone breakpoint**. One screen, three columns: a sidebar that selects the *queue* (`Review inbox` / `All reels` / `Categories` / `Trash`) plus the export controls and backlog counter; a player card with real transport controls (scrub, mute, speed, fullscreen) over a transcript card; and a review inspector that shows the **classifier's** category and confidence *next to* the category you assign. You work one reel at a time, moving by **swipe**, Previous/Next, or `←`/`→`.

  **The player behaves like a reel feed, but the layout is still the studio.** The video carries `loop` and autoplays on arrival, a swipe up/left moves to the next reel and down/right to the previous, and a tap pauses. This is deliberately a *gesture layer over the one-reel-at-a-time model*, not a return to the scroll-snap feed this UI replaced: there is still at most one `<video>` in the DOM, so it needs no windowing or virtualisation and the three-column inspector keeps working. Four details are load-bearing. **`muted` is not a preference** — iOS grants autoplay only to a muted video, so `autoplay()` starts muted and, if an unmuted attempt is refused, falls back to muted *and* flips the mute button so the UI isn't claiming sound that isn't playing. **Gestures start on the video or on the centre play button**: that button sits dead centre over the video, which is exactly where a thumb lands, so excluding it left a 72px dead patch (found by testing, not inspection). Every other overlay (`#scrim`, `#vcap`, `#vsubcap`, `#pchip`) is `pointer-events:none` so the video is the hit target everywhere else. **`touch-action:none` on `#viewport`** is what stops iOS claiming the vertical gesture for a pan. And **tap-to-pause is travel-gated** (`gTravel <= SWIPE_SLOP`), because a swipe also ends in a `click` — without the gate every reel change would toggle playback. Thresholds are in *screen* pixels, not design-canvas pixels, so the same finger movement works at any `--s` scale.

  Two design decisions worth keeping: the page renders a **fixed 1366×1024 canvas scaled uniformly** (`--s`) to fit the screen rather than reflowing — 1366×1024 is exactly iPad Pro 12.9" landscape, so that device is 1:1 and every smaller iPad gets the same layout slightly scaled, which is what stops the design drifting per device. Two refinements, both from real iPad whitespace: Safari's bars make a landscape iPad wider than 4:3, so `fit()` hands the surplus width to the canvas as `--x` (player/transcript cards widen, inspector and Previous/Next shift right) instead of letterboxing the sides; and the canvas is **placed explicitly** (`--tx`/`--ty`, `transform-origin:0 0`), not grid-centred — its unscaled box is larger than the screen, so a grid track overflowed from 0 and scaling about the centre left bands at top/left and clipped the bottom/right. And the video uses `object-fit: contain`, not `cover`: reels are 9:16 inside a landscape viewport, so `cover` would crop the frame you are trying to judge — the dark letterbox bars are intentional and match the design's viewport colour.

  The inspector's AI panel reads the **baked manifest** `category`/`confidence` while the selector below reads the *effective* value (manifest + local edits), which is what lets you see the classifier's call and your correction at once. Once a reel has a `reviewed_at` (or `confidence == 1.0`) the panel relabels itself `CONFIRMED CATEGORY`. The design's "CREATOR BIO" slot has **no manifest column behind it**, so it shows the reel's caption under a `CAPTION` label instead — don't go looking for an `owner_bio` field. The design also has no export affordance; the sidebar's `Export edits` / `Discard local edits` buttons are additions, because without them the round-trip below can't happen.

  **`--pending` bundles only the review inbox**, data *and* videos (212 reels / ~1GB vs 1688 / 12.4GB at time of writing). Transferring the bundle to a device is the slow step, and the rest of the library is reels you have nothing left to do with. It restricts the **data** too, not just the videos, so `All reels` means the inbox rather than listing hundreds of reels whose mp4s aren't there. Pair it with `--bundle output/ReelsInbox` to keep the full bundle intact. `_needs_review()` mirrors the app's `needsReview()` — **change one, change the other**.

  **Offline on a device, when no server app is available:** the page detects `location.protocol === 'file:'` and offers *Load videos from Files*, a plain `<input type="file" multiple>`. A user-picked file arrives as a `File` with explicit consent, so `URL.createObjectURL()` gives a `blob:` URL that plays **even from a `file://` page** — it isn't a blocked subresource. Files are matched to reels **by filename**, which is the shortcode. This is a genuine fallback, not the main path: the picks last only for the session, and it depends on iOS allowing a file picker inside its HTML preview, which is **untested on-device**. Prefer an HTTP origin whenever one exists.

  **iOS cannot open the bundle as a file — it needs an HTTP origin.** Tapping `index.html` in the Files app gives a page with no video: Safari's Quick Look preview refuses to load relative subresources (`videos/*.mp4`) from a `file://` page, and third-party file managers with built-in browsers (Documents by Readdle) block it too. This was tested, not assumed. So the bundle **ships its own server**, `serve.py`, which runs on-device under a-Shell (iOS) or Termux (Android): `cd ReelsReview && python3 serve.py`, then open `http://localhost:8000/`. `_SERVE_SCRIPT` in `review.py` is the single source of that server — `--serve` loads the bundle's copy via `importlib` rather than duplicating the handler, so the Range logic can't drift between the two. Caveat to expect: iOS may suspend a-Shell in the background, which stalls video until you foreground it again.

- `web.py` (stage 9) — the **online** reviewer: generates a deployable Cloudflare Worker project at `output/ReelsWeb/` so the iPad can review over the internet instead of from a 12GB folder on the device. It does **not** fork the UI: `review.build_html()` renders the identical page, which asks for `videos/<shortcode>.mp4` relative to itself, and `src/worker.js` answers that path out of an R2 bucket. One template, one place to change it. The only behavioural difference is that `FILEPROTO` is false over https, so the file-picker fallback stays hidden.

  `videos/` in the project is the **same hardlink farm** as the bundle's — `review.sync_video_farm()` is shared by both stages precisely so the two can't drift on which files exist under which names — and it doubles as the upload manifest: syncing it to R2 uploads exactly the reels the page can request and nothing else, so soft-deleted reels cost no remote storage. It lives *outside* `public/`, so `wrangler deploy` uploads one 1.8MB asset, not 12GB (and stays clear of the 20k static-asset limit); `run_worker_first = ["/videos/*"]` is what stops the asset router answering a miss before the Worker runs.

  **The video handler exists because Safari will not play an mp4 it cannot byte-range** — the same reason the offline bundle hand-rolls Range in `serve.py`. R2's `get()` takes a range natively and returns a *stream*, so the handler is a non-buffering pass-through: a 40MB reel never lands in Worker memory and CPU time is independent of file size, which is what keeps 12GB of media inside the free plan. Two traps, both found by testing against a real object under `wrangler dev`, not assumed: **R2 throws** on an unsatisfiable range (`code 10039`) instead of returning null, so an offset past EOF is a 500 unless caught — `isRangeError()` converts it to a 416, and pays for the `head()` it needs only in that failure branch rather than on every ranged request; and `obj.size` is always the *full* object length, never the slice length, so `Content-Range` must be resolved against it (Safari's first request is an open-ended `bytes=0-`, and a suffix range has no start byte at all). Verified: 206 + correct `Content-Range` and byte-identical bodies for `0-1`, `1000-1999`, `100-`, `-500`; 416 past EOF and for multi-range/garbage/reversed; 404 for any key that isn't exactly `<shortcode>.mp4` (which is the bucket's access control — R2 keys are flat, so the risk is an arbitrary key, not `../`); 405 for non-GET/HEAD.

  **Auth is deliberately NOT in the Worker.** Cloudflare Access is applied at the edge and protects *every* path on the Worker, `/videos/*` included, so there's no URL that reaches a video without logging in; a second, weaker check in code would only add a bypass to get wrong. Access at the Worker level works on the `workers.dev` hostname, so no custom domain is needed. **But Access can only be applied to a Worker that already exists**, which makes deploy-then-gate an exposure window rather than a sequence — hence `--public` and the `workers_dev = false` default described above. Treat a deploy without Access as a live disclosure, not a staging step.

  Deliberately outside `all`, and it **neither deploys nor uploads**: `wrangler deploy`, creating the bucket, and the 12GB upload all need an interactive login or are one-time account actions, so the README drives them in order and a rebuild can never silently publish. The boto3 client sets `request_checksum_calculation="when_required"` because newer botocore adds a streaming CRC32 trailer that R2 rejects on multipart parts (R2 implements composite CRC32 only).

  **Not Google Drive, and this isn't a preference.** Drive has no URL that serves raw bytes to a `<video>`: `uc?export=download` returns an HTML virus-scan interstitial above 100MB and is CORS-blocked, and `/preview` only works inside an `<iframe>` — which would cost the whole custom player (scrub/speed/mute/fullscreen) that the Figma design is built around. The Drive API does serve proper Range bytes, but only with an OAuth token in the request, which can't live in a public page.

### Reviewing on your iPad

The iPad can't write to `reels.csv`, so edits round-trip through a JSON file:

1. `python pipeline.py review` — builds the bundle; copy `ReelsReview/` to the iPad once (into a-Shell's storage, see above — not just anywhere in Files).
2. On the iPad (**in landscape**): `python3 serve.py`, open `http://localhost:8000/`, review reels, then tap **Export edits** in the sidebar to save a `review-<device>-<time>.json`.
3. Drop that file into `data/review-inbox/`.
4. `python pipeline.py review` — imports the inbox into the manifest, then rebuilds.

The UI changed but **this contract did not**: the app still keeps only *deltas* in `localStorage` under `reelReview`, in exactly the `{version, device, reels:{<shortcode>:{category, deleted, updated_at}}}` shape the importer reads. Effective state = baked manifest value + delta. Treat that layer as the stable interface between the app and `review.py` and rebuild the UI around it, not through it.

The import is **per-reel last-write-wins** comparing the file's `updated_at` against the manifest's `reviewed_at`, which makes it idempotent and order-independent: importing the same file twice is a no-op and two devices' files converge in either order. That's what makes the JSON a shared source of truth rather than a one-way patch — the same principle as `manifest.save()` merging instead of overwriting. Consumed files move to `data/review-inbox/applied/`; unparseable or wrong-version files are left in place with a warning.

`--serve [PORT]` serves the bundle from the Mac over Wi-Fi instead — no copy, no on-device server, but only works at home with the Mac awake. Either way the server handles **HTTP Range requests and is threaded** on purpose: Safari asks for byte ranges before it will play or seek an mp4, and stdlib's `SimpleHTTPRequestHandler` answers with the whole file and a `200`, which breaks scrubbing — and single-threaded, one video stream blocks the page itself.

### Where a classification lives (and the D1 edit store)

`category`/`confidence` live in **`data/reels.csv`** — the manifest is the source of truth, and `data/categories.json` holds the taxonomy. The page gets them **baked in at build time** by `_reel_data()`; it never queries for them.

**D1 is the transport for review *edits*, not the store of record.** `review_edits` in the `reel-reviews` database holds one row per reel a human has touched — `{shortcode, category, deleted, updated_at, device, author}` — which is deliberately the *same delta shape* as the export JSON's `reels` map. That is the whole design: `pull_remote()` feeds those rows through the identical `_apply_review()` that `import_inbox()` uses, so there is **one** last-write-wins rule in the project rather than a second one to keep in step. Making D1 authoritative would fork that contract and make the pipeline depend on network reachability; it is explicitly not the design.

The rule appears in exactly three places and is the same comparison each time — the ISO-8601 `updated_at` string, lexicographic because that format sorts chronologically: the page's `pullSync()`, the Worker's `ON CONFLICT ... WHERE excluded.updated_at > review_edits.updated_at`, and `_apply_review()` against `reviewed_at`. Resolving it **in SQL** is what lets two devices post at once without a read-modify-write race in the Worker.

Four things worth keeping:

- **localStorage stays the app's own state; D1 is a channel over it.** A failed push leaves the edit queued in `reelReviewOutbox` (its own key — `store` is the exact object the exporter writes and the importer reads, and sync bookkeeping has no business in that contract), retried on the next edit, on `online`, and on return-to-foreground. So a dead network degrades to exactly the pre-D1 behaviour: edits safe locally, `Export edits` still works. **Export edits is never removed** — it's the only way off a device that reviewed the offline bundle.
- **An undo must reach the server, and the two undo cases are not the same.** Restoring an earlier delta is just another edit (newer `updated_at` wins). Undoing back to *no* delta has to **DELETE the row** — writing the manifest's own values back would record a human decision the user just took back, and `--pull` would then stamp `reviewed_at` for it. Hence the `remove: [...]` list in the POST body.
- **`REMOTE_EDITS` is baked, like `REMOTE_DELETE`** — true only when the D1 binding actually exists. `web` still builds and deploys with no database: it omits the binding, bakes the flag off, and says so in `wrangler.toml`. Writing a binding with a placeholder id would make `wrangler deploy` fail outright, taking the site down to add an optional feature.
- **`--pull` needs a Cloudflare Access *service token*** (`CF_ACCESS_CLIENT_ID` / `CF_ACCESS_CLIENT_SECRET`), because Access is a browser login flow a CLI cannot complete. `pull_remote` checks where it landed rather than trusting the status — urllib follows redirects, so an unauthenticated pull would otherwise hand HTML to `json.loads` and read as a parse bug. It also sends a real `User-Agent`, since workers.dev's Browser Integrity Check rejects default library UAs with error 1010 *before* the Worker runs.

Auth on `/api/edits` is the same three layers as `deleteVideo()` with one deliberate asymmetry: **POST additionally requires `Sec-Fetch-Site: same-origin`, GET does not.** The only non-browser client is `--pull`, which cannot forge that header, and a read is idempotent. No CORS headers anywhere means a cross-origin page still cannot read the response. Verified against a real local D1 under `wrangler dev`: ungated GET and POST → 403, gated cross-site POST → 403, `PUT` → 405, wrong version → 409, malformed/empty/bad-shortcode bodies → 400, older write ignored, newer write applied, `remove` deletes the row, and no `access-control-*` headers present.

### Reviewing from anywhere (online)

`python pipeline.py web` generates `output/ReelsWeb/`, a Cloudflare Worker project. First time:

```bash
npx wrangler login
# NOW, IN THE DASHBOARD: R2 > Enable R2 (needs a card). wrangler CANNOT do this,
# and everything below fails until it is done — bucket create gives code 10042,
# and `wrangler deploy` gives code 10085 because the R2 binding can't resolve.
npx wrangler r2 bucket create reels-videos        # leave public access DISABLED

# R2 token: dashboard > R2 > API > Manage API tokens, Object Read & Write,
# scoped to that bucket. NOT an AWS credential — see below.
export R2_ACCOUNT_ID=... R2_ACCESS_KEY_ID=... R2_SECRET_ACCESS_KEY=...
python pipeline.py web --upload                    # ~12GB, resumable

cd output/ReelsWeb && npx wrangler deploy          # creates the Worker, NO public URL
# dashboard > Workers & Pages > reel-library > Access > Protect behind Access
cd ../.. && python pipeline.py web --public && cd output/ReelsWeb && npx wrangler deploy
curl -sI -A 'reels-pipeline/1.0' https://reel-library.<sub>.workers.dev/ | head -1
```

**`--public` is the gate, and the order is load-bearing.** Access can only be
applied to a Worker that already exists, so a first deploy with `workers_dev`
on publishes 1700+ reels with captions and transcripts for as long as it takes
to reach the dashboard — this happened once. The generated `wrangler.toml`
therefore carries `workers_dev = false` unless `--public` is passed, so the
Worker gets created with no reachable route (`error code 1042` on the hostname).
Pass `--public` on every later rebuild, or the next deploy takes the site down.
Verify with the `curl`: **302** to `cloudflareaccess.com` = gated, **200** = open.

**The R2 credentials are Cloudflare's, not AWS's.** R2 speaks the S3 wire
protocol, which is the only reason an S3 client appears here; the token reaches
nothing but that one bucket, and nothing in this stage touches an AWS account.
`web --upload` uses **boto3** — already a dependency for Bedrock — rather than
the `aws` CLI, so there is no `aws configure`, no profile on the side, and no
chance of the reel library being signed with a corporate credential. Resume is
by `(key, size)` against a single bucket LIST (~2 requests, not 1700 HEADs), and
size alone is a sound check because a reel's mp4 never changes — the shortcode
is its version. `--delete` (opt-in) prunes objects whose reel was soft-deleted.
Credential mistakes print a readable message, not a traceback: a set-but-wrong
`R2_ACCOUNT_ID` is the likely error, since pasting a placeholder passes any
mere empty-check, so its 32-hex shape is validated and the bucket is
`head_bucket`ed before a single byte moves.

Then **before opening the URL**: dashboard → Workers & Pages → `reel-library` → **Access** tab → *Protect this Worker behind Access* → **All traffic**. Until that step the site is public. `output/ReelsWeb/README.md` has the full steps and the `curl` that proves the gate is on.

### Deleting a reel from R2

**Online, this is immediate.** Moving a reel to trash in the UI fires `DELETE videos/<shortcode>.mp4` at the Worker, which removes the object from R2 right then. The toast says so (`Moved to trash — video removed from R2`) because **Undo cannot put the object back** — it restores the manifest delta only, and the mp4 returns on the next `web --upload`. A reel restored before that re-upload shows an explicit message instead of a black viewport (there is now an `error` listener on the `<video>`; without it a 404 was silent).

`REMOTE_DELETE` is **baked into the page by the builder**, not feature-detected: `build_html(df, remote_delete=True)` is passed only by `web.py`, because the Worker is the one origin with a DELETE handler — the bundle's `serve.py` would answer 501, and a page on a plane must not fire a doomed request per delete. The offline bundle therefore gets `false` and behaves exactly as before.

The Worker's `deleteVideo()` has three layers, and which one is the authorization matters:

1. **Cloudflare Access is the gate.** Nothing in the handler authenticates anyone, and nothing should — a secret minted in page JS would be invented auth with a bypass to get wrong.
2. **The Worker sends no CORS headers at all, which is load-bearing rather than an omission.** DELETE is not a simple request, so a cross-origin attempt needs a preflight, and a Worker that answers no `OPTIONS` and no `Access-Control-Allow-Origin` fails it (verified: preflight → 405, no `access-control-*` headers). `Sec-Fetch-Site: same-origin` is the belt to that braces — the browser sets it and page script cannot forge it.
3. **It fails closed when the gate is absent.** Cloudflare injects `Cf-Access-Jwt-Assertion` / `Cf-Access-Authenticated-User-Email` on every request it authenticated; if neither is present the Worker is answering un-gated traffic and refuses to destroy anything. That is **not** the authorization — Access already did it at the edge — it is the check that Access is in front of us at all, so an ungated deploy cannot be used to empty the bucket. It needs no flag to remember, which is why it is preferred to a `--allow-delete` toggle.

Verified against a real object under `wrangler dev`: no `Sec-Fetch-Site` → 403; same-origin without the Access header → 403 with a diagnostic body; cross-site *with* a forged Access header → 403; same-origin + gate → 204 and the object is gone; repeat → 204 (R2 delete is idempotent, so a double tap or an already-pruned object is not a spurious failure); a non-shortcode key → 404; `PUT` → 405; GET/Range/HEAD unchanged.

Nothing is ever lost: `data/videos` keeps every mp4 and `web --upload` re-uploads whatever is missing. The cost of a mistake is the transfer, not the library.

**Offline / batch path.** The same reconciliation still exists for deletions made in the bundle, or to sweep anything the immediate call missed — the farm is built from `manifest.active()` and `--upload` re-syncs it before comparing to the bucket:

```bash
python pipeline.py review                      # import the iPad's deletions into the manifest
python pipeline.py web --upload --delete       # farm re-synced, orphaned R2 objects removed
```

`--delete` is opt-in on purpose: it is the only destructive thing the stage does, and the soft delete it follows from is explicitly reversible — undeleting a reel and re-running `--upload` re-uploads the mp4, which is correct but pays the transfer again. Without `--delete` the stage reports what *would* go and changes nothing.

**`--upload` re-syncs the farm itself** rather than trusting whatever `web` last wrote. That isn't tidiness: when the prune depended on remembering to run `web` in between, forgetting it made the prune silently a no-op — safe, but not what was asked for. Re-syncing is hardlinks, so it costs ~0 bytes and no measurable time.

**The local mp4 is never deleted**, only its R2 object and its hardlink in the farm. `fetch` resumes off `video_path.exists()`, so removing the local file would make Instagram's still-saved reel get re-downloaded on the next run — the same reason soft delete is hide-not-remove everywhere else.

Afterwards a rebuild is `python pipeline.py web --public && python pipeline.py web --upload && (cd output/ReelsWeb && npx wrangler deploy)`. Edits round-trip exactly as they do offline (Export edits → `data/review-inbox/` → `python pipeline.py review`); on iPad Safari the export lands in Files and has to come back to the Mac.

### Data flow / manifest columns

`fetch` (or `fetch-dm`) fills `shortcode, url, owner_username, date_utc, caption, video_path, source` → `transcribe` fills `transcript` → `categorize` fills `category, confidence` → `review` fills `deleted, reviewed_at` (and overwrites `category`/`confidence` with human choices, from the inbox JSON *or* `--pull`'s D1 rows — same merge either way) → `export` copies the *live* manifest rows (in `CSV_COLUMNS` order) to `output/reels_categorized.csv`.

`source` records where a reel came from: `saved` or `dm:<chat title>`. Because `upsert()` only overwrites with non-empty values, a reel that is both saved *and* shared in a chat keeps whichever source wrote it first — the column tells you how a reel *entered* the library, not an exhaustive list of places it appears. Blank reads as `saved` (rows predating the column); use `fetch_dm.source_label()` rather than comparing by hand. `date_utc` stays the reel's own publish date in both stages; the `--since`/`--until` window filters on when it was **shared in the chat**, which is a different clock and is recorded in `output/dm_reels_<slug>.csv`.

Two columns exist purely for review, and both have a trap worth knowing:

- **`deleted`** is `"1"`/`"0"` and is **always written explicitly, never left blank.** `manifest.save()` only overlays *non-empty* cells, so a blank could never clear a previous `"1"` — writing `""` for "not deleted" would make undelete silently impossible. Blank still *reads* as live (rows predate the column); use `manifest.is_deleted()` / `manifest.active()` rather than comparing by hand.
- **`reviewed_at`** marks a human decision and is the merge clock. It is what protects your corrections from `categorize --force`.

## Conventions worth preserving

- **Resumability is a feature, not incidental.** Any new per-reel work should checkpoint to the manifest after each item and skip already-done rows (`--force` to override). Use `manifest.is_empty()` to decide what's pending.
- **Stages can run concurrently.** Because `save()` is merge-safe under a file lock, network-bound `fetch` and ANE-bound `transcribe` can run in two terminals at once against the same manifest for real wall-clock overlap. Any new stage stays concurrency-safe for free as long as it goes through `manifest.save()` and only writes the columns it owns — don't bypass it with a direct `to_csv` on `CSV_PATH`.
- **Fail soft per item.** One bad video download / transcription / classify batch prints a warning and continues (`# noqa: BLE001` marks these intentional broad catches) — never let a single reel kill the run.
- **Bedrock model gotchas** (see comments in `config.py` / `categorize.py`): newer Claude models require an inference-profile ID (the `us.` cross-region prefix), `temperature` is rejected so it's omitted, responses may contain reasoning blocks before the text block (scan all content blocks), and a `max_tokens` stop reason is surfaced as an explicit error rather than a confusing downstream parse failure. `_extract_json` defensively pulls the first balanced JSON value out of a possibly-fenced/prose-wrapped response.
- **Mind the scale (libraries run 500-1000+ reels).** The library can be large, so anything that grows with reel count needs a bound: transcription defaults to the MLX backend (CPU faster-whisper is hours at this scale), and taxonomy discovery samples (`TAXONOMY_SAMPLE_SIZE`) because it puts the whole corpus in one prompt. Classification is already safe — it batches. When adding a stage, check whether it's O(N) in a single API call or a single in-memory structure, and cap/batch it if so. The flip side of sampling the taxonomy is coverage gaps, which is why the refinement loop exists — it re-sends only the uncategorized reels (a shrinking subset), so it stays bounded too.
- **`categorize --force` after a big fetch.** A cached `categories.json` is reused as-is; if the library grew substantially since it was discovered, run `categorize --force` so the taxonomy reflects the full collection rather than the reels present at first discovery. `--force` will **not** touch reels with a non-empty `reviewed_at` — a human label always outranks the classifier, and without that guard this very command would wipe every correction made on your iPad.
- **Soft delete is hide-not-remove, and that's load-bearing.** A deleted reel keeps its manifest row *and* its mp4. `fetch` resumes off `video_path.exists()`, so leaving the file on disk is what stops Instagram's still-saved reel from being re-downloaded on the next run. Anything that reclaims disk by deleting videos must keep the row marked `deleted`, or the next `fetch` resurrects it.
- **Human labels beat the classifier, everywhere.** Any new stage that writes `category` should skip rows with a non-empty `reviewed_at`, and any stage that reads reels should go through `manifest.active()` so soft-deleted reels cost no compute, tokens, or output rows.
- **The review app's HTML is a single file with everything inlined.** Inlining is now belt-and-braces (the bundle is served over HTTP, where `fetch()` would work) but it keeps the page a single portable artifact, so leave it that way. **Never put 1500 `<video>` elements on a page** — that will hang mobile Safari. The studio UI gets this for free because it reviews one reel at a time (at most one `<video>` in the DOM), which is why the old feed's explicit windowing could be dropped along with `REVIEW_WINDOW`; any *new* view that shows many reels at once has to prune or virtualise rather than render them all the way `gallery.py` does.

## Data & secrets

`data/` and `output/` are gitignored — they hold personal reels, video files, and the Instagram session cookie. Never commit them. AWS auth uses the `dev-deepmak-static` profile pinned to `us-east-1` (region set explicitly because the profile has no default).
