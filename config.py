"""Central configuration for the saved-reels pipeline.

All paths are resolved relative to this file so the pipeline works no matter
what directory you invoke it from.
"""
from pathlib import Path

# --- Paths ---------------------------------------------------------------
ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
VIDEO_DIR = DATA_DIR / "videos"
OUTPUT_DIR = ROOT / "output"

CSV_PATH = DATA_DIR / "reels.csv"            # master manifest, accumulated across stages
CATEGORIES_PATH = DATA_DIR / "categories.json"  # discovered taxonomy
FINAL_CSV_PATH = OUTPUT_DIR / "reels_categorized.csv"
INSIGHTS_PATH = OUTPUT_DIR / "insights.md"   # per-category insights report
GALLERY_PATH = OUTPUT_DIR / "reels.html"     # clickable per-category browser
LABELS_PATH = OUTPUT_DIR / "reel_labels.csv" # manual (shortcode,category) labels from the gallery

# Column order for the master CSV. Each stage fills the columns it owns.
# NOTE: append new columns at the END — manifest.load() backfills any column
# missing from an older on-disk CSV, so growth is backwards-compatible.
CSV_COLUMNS = [
    "shortcode",
    "url",
    "owner_username",
    "date_utc",
    "caption",
    "video_path",
    "transcript",
    "category",
    "confidence",
    "deleted",      # "1" = soft-deleted (hidden everywhere, files kept); "0" = live
    "reviewed_at",  # ISO-8601 UTC of a human decision; also the merge clock (see review.py)
    "source",       # where the reel came from: "saved" or "dm:<chat title>" (see fetch_dm.py)
]

# Value written to `source` by the saved-posts fetch. fetch_dm.py writes
# "dm:<chat title>". Rows predating the column are blank, which reads as "saved"
# (that was the only source then) — see fetch_dm.source_label().
SOURCE_SAVED = "saved"

# --- Mobile review app (stage: review) -----------------------------------
# The review app's artifact is a self-contained BUNDLE (index.html + videos/),
# not a loose html file: the page references videos/<shortcode>.mp4 relatively so
# the whole folder can be copied to a phone and used with no server. videos/ is
# a hardlink farm, so the bundle costs ~0 extra bytes on the same volume.
BUNDLE_DIR = OUTPUT_DIR / "ReelsReview"         # default bundle target; override with --bundle
REVIEW_INBOX = DATA_DIR / "review-inbox"        # drop exported review-*.json here

# Text caps for the review app. The transcript cap is generous because the
# iPad reviewer has a dedicated transcript card AND a "View full transcript"
# modal — at 300 chars that button had nothing more to show. Both caps are
# inlined per reel, so raising them grows index.html roughly
# (cap delta x reel count) bytes.
REVIEW_CAP_CAPTION = 400
REVIEW_CAP_TRANSCRIPT = 1200

# --- Online review app (stage: web) --------------------------------------
# The SAME app as the offline bundle, served from a Cloudflare Worker instead
# of a folder on the iPad. The page is unchanged: it asks for
# `videos/<shortcode>.mp4` relative to itself, and the Worker answers that path
# out of an R2 bucket — so there is one UI, not two.
#
# Why R2 and not Google Drive: Drive has no URL that serves raw bytes to a
# <video> element. `uc?export=download` returns an HTML virus-scan interstitial
# above 100MB and is CORS-blocked; `/preview` only works inside an <iframe>,
# which would cost the entire custom player (scrub/speed/mute/fullscreen). The
# Drive API does serve proper Range bytes, but only with an OAuth token in the
# request, which cannot live in a page. R2 is S3-compatible, answers Range
# natively, and has zero egress cost.
WEB_DIR = OUTPUT_DIR / "ReelsWeb"   # generated Worker project; --web-dir overrides
R2_BUCKET = "reels-videos"          # R2 bucket holding <shortcode>.mp4
WORKER_NAME = "reel-library"        # becomes <name>.<subdomain>.workers.dev

# --- D1: the online review-edit store ------------------------------------
# D1 replaces the TRANSPORT for review edits (the export-JSON shuttle), not the
# source of truth: reels.csv stays authoritative and `review --pull` merges D1
# into it with the same per-reel last-write-wins rule the inbox importer uses.
#
# The database id is NOT hardcoded because it is created once, interactively,
# against a Cloudflare account this repo knows nothing about:
#     npx wrangler d1 create reel-reviews
# which prints the id. Put it in data/d1.json (gitignored, like every other
# credential here) or export REELS_D1_DATABASE_ID. Until then `web` still
# builds and deploys — it just omits the D1 binding and bakes the page with
# remote edits OFF, exactly as it does for a missing R2 credential. A stage
# that half-configures itself and fails at runtime on the iPad would be worse.
D1_DATABASE_NAME = "reel-reviews"
D1_CONFIG_PATH = DATA_DIR / "d1.json"


def d1_database_id() -> str | None:
    """The D1 database id, or None if it has not been created yet."""
    import json
    import os

    env = os.environ.get("REELS_D1_DATABASE_ID", "").strip()
    if env:
        return env
    if D1_CONFIG_PATH.exists():
        try:
            return (json.loads(D1_CONFIG_PATH.read_text()).get("database_id") or "").strip() or None
        except (OSError, json.JSONDecodeError, AttributeError):
            return None
    return None


def web_base_url() -> str | None:
    """Deployed Worker URL for `review --pull`, if we have been told it.

    `wrangler deploy` prints it but nothing persists it, so it comes from
    REELS_WEB_URL or data/d1.json's "web_url". `--url` overrides both.
    """
    import json
    import os

    env = os.environ.get("REELS_WEB_URL", "").strip()
    if env:
        return env.rstrip("/")
    if D1_CONFIG_PATH.exists():
        try:
            url = (json.loads(D1_CONFIG_PATH.read_text()).get("web_url") or "").strip()
            return url.rstrip("/") or None
        except (OSError, json.JSONDecodeError, AttributeError):
            return None
    return None

# --- Instagram auth ------------------------------------------------------
BROWSER = "chrome"                 # source browser for the IG session cookie
# Session file is named per-user once we know the username (see auth.py).
SESSION_FILE_TEMPLATE = str(DATA_DIR / "session-{username}")

# Politeness delay (seconds) between per-reel network requests during fetch.
FETCH_SLEEP_SECONDS = 1.5

# --- Instagram private web API (stages: fetch, fetch-dm) -----------------
# Both fetch stages talk to Instagram's private web API through `ig_api.py`,
# authenticated by the SAME session cookie the rest of the pipeline uses.
#
# `fetch` used to go through Instaloader instead, but Instagram retired the
# legacy `graphql/query?query_hash=...` endpoint Instaloader depends on — it now
# 302s to the homepage and answers with HTML, so Instaloader reports a perfectly
# valid session as logged out. See the `ig_api.py` docstring.
#
# Host matters: i.instagram.com rejects a web session cookie (HTTP 400), while
# www.instagram.com accepts it. Both the app id and the browser-shaped UA are
# required — the endpoint 400s without them — and `Sec-Fetch-Site: same-origin`
# (set in ig_api.py) is what makes it answer with JSON rather than the HTML app
# shell under a misleading HTTP 200.
IG_API_HOST = "www.instagram.com"
IG_APP_ID = "936619743392459"          # public web-client app id
IG_WEB_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

IG_VIDEO_MEDIA_TYPE = 2     # IG media_type: 1=image, 2=video, 8=carousel

# --- Saved feed paging (stage: fetch) ------------------------------------
# The saved feed is paged with an opaque `next_max_id` cursor (there is no
# numeric index to seek to — the feed reorders), so resume is by video presence
# on disk, exactly as before. 50 is what the web client asks for.
SAVED_PAGE_SIZE = 50
# Hard cap on pages walked per run so the feed can't loop unbounded:
# 200 pages x 50 = ~10,000 saved posts.
SAVED_MAX_PAGES = 200

DM_PAGE_SIZE = 40           # messages per thread page; 40 is what the web client asks for
DM_SLEEP_SECONDS = 1.5      # politeness delay between page requests

# Hard cap on pages walked per run, so an enormous thread can't loop unbounded.
# 200 pages x 40 messages = ~8000 messages; use --since to bound it properly.
DM_MAX_PAGES = 200

# Instagram's item_type for a shared *story* is `reel_share` — "reel" is IG's
# internal name for the story tray, NOT a Reels video. Its `code` is a 39-char
# story id that is not a /reel/ permalink, and the media expires, so story
# shares are excluded by default. Real Reels arrive as `clip`; shared feed posts
# arrive as `media_share` (video ones only — see DM_VIDEO_MEDIA_TYPE).
DM_INCLUDE_STORY_SHARES = False
DM_VIDEO_MEDIA_TYPE = IG_VIDEO_MEDIA_TYPE

# --- Transcription -------------------------------------------------------
# Backend: "mlx" runs on the Apple Neural Engine / GPU (5-10x faster on
# M-series, strongly preferred for large libraries); "faster-whisper" is the
# CPU-only fallback (portable, but the bottleneck at scale).
TRANSCRIBE_BACKEND = "mlx"

# Whisper model size (shared by both backends): tiny | base | small | medium | large-v3
# `small` is a good accuracy/speed balance; drop to `base` for a big speedup.
WHISPER_MODEL = "small"

# MLX model repos (Hugging Face, auto-downloaded on first use), keyed by size.
MLX_WHISPER_REPOS = {
    "tiny": "mlx-community/whisper-tiny-mlx",
    "base": "mlx-community/whisper-base-mlx",
    "small": "mlx-community/whisper-small-mlx",
    "medium": "mlx-community/whisper-medium-mlx",
    "large-v3": "mlx-community/whisper-large-v3-mlx",
}

# faster-whisper (CPU fallback) settings.
WHISPER_DEVICE = "cpu"
WHISPER_COMPUTE_TYPE = "int8"      # int8 is fast + low-memory on M-series CPU
WHISPER_CPU_THREADS = 8            # M3 Pro has 5 performance cores; oversubscribe slightly

# --- AWS Bedrock (categorization) ----------------------------------------
AWS_PROFILE = "dev-deepmak-static"
AWS_REGION = "us-east-1"           # profile has no default region; pin explicitly

# Strong model for one-time taxonomy discovery; cheap model for per-reel classify.
# Newer Claude models on Bedrock require an inference-profile ID (the "us." prefix
# is the US cross-region profile), not a bare on-demand model ID.
TAXONOMY_MODEL = "us.anthropic.claude-sonnet-5"
CLASSIFY_MODEL = "us.anthropic.claude-haiku-4-5-20251001-v1:0"

# Number of categories to ask the taxonomy pass to discover.
TAXONOMY_MIN = 8
TAXONOMY_MAX = 15

# Two distinct fallback buckets, kept separate so you can tell WHY a reel
# wasn't placed in a real category:
#   UNCATEGORIZED  — the reel is understood, but none of the categories fit.
#   INSUFFICIENT   — the model couldn't tell what the reel is (too little
#                    signal: e.g. no caption and no speech to go on).
# Both are always allowed classifications; INSUFFICIENT is the model's explicit
# "not enough context to decide" answer rather than a wrong guess.
UNCATEGORIZED_LABEL = "Uncategorized"
INSUFFICIENT_LABEL = "Insufficient Context"

# Taxonomy discovery (Pass A) sends every sampled reel's digest in ONE prompt,
# so the corpus must stay within the model context window. Cap how many reels
# feed discovery; classification (Pass B) still covers ALL reels in batches.
# ~750 tokens/digest means ~150 reels is a safe, representative sample.
TAXONOMY_SAMPLE_SIZE = 150

# --- Two-pass taxonomy refinement ----------------------------------------
# The sampled taxonomy (Pass A) can miss themes that were thin in the sample,
# dumping every such reel into UNCATEGORIZED_LABEL. After the first classify
# pass, if many reels are still uncategorized, send THOSE back to the strong
# model to propose ADDITIONAL categories, merge them, and reclassify only the
# uncategorized reels against the expanded taxonomy. Repeat until it converges.
TAXONOMY_REFINE = True
TAXONOMY_REFINE_MIN = 12       # only refine if >= this many reels are uncategorized
TAXONOMY_REFINE_MAX_ROUNDS = 2  # cap rounds so cost/time stay bounded
TAXONOMY_REFINE_MAX_NEW = 8    # most new categories to add per round

# How many reels to classify per Bedrock call in the classify pass.
CLASSIFY_BATCH_SIZE = 8

# Output token budgets per Bedrock call. Taxonomy calls use the strong model,
# which spends tokens on reasoning blocks BEFORE the JSON, so they need a
# generous ceiling — the discovery/refinement JSON itself is small, but the
# reasoning is not. Classify calls use the cheap model and return compact JSON.
TAXONOMY_MAX_TOKENS = 8000
CLASSIFY_MAX_TOKENS = 4000

# Truncate long transcripts when building prompts to bound token cost.
MAX_TRANSCRIPT_CHARS = 1500
