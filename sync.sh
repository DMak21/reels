#!/usr/bin/env bash
#
# One command to pull the latest saved reels and push them online.
#
#   ./sync.sh
#
# Runs: fetch -> transcribe -> categorize -> export -> web rebuild -> R2 upload
# -> wrangler deploy. Every stage is resumable and idempotent (see CLAUDE.md),
# so re-running after an interruption picks up where it stopped, and running it
# with nothing new to do is cheap.
#
# R2 credentials are optional. With them (preferred) the upload reconciles the
# whole bucket; without them it falls back to pushing just the reels this run
# fetched, via wrangler's OAuth login. See the UPLOAD section below.

set -euo pipefail
cd "$(dirname "$0")"

PY=.venv/bin/python
LOG_DIR="${TMPDIR:-/tmp}/reels-sync"
mkdir -p "$LOG_DIR"
R2_ENV="$HOME/.config/reels-pipeline/r2.env"

# Credentials live outside the repo so they are never committed and never
# pasted into a terminal twice. Absent is fine — see UPLOAD.
# NB: `[ -f x ] && . x` would abort the whole script under `set -e` when the
# file is absent, which is the normal case here. Use a real if.
if [ -f "$R2_ENV" ]; then
    # shellcheck source=/dev/null
    . "$R2_ENV"
fi

step() { printf '\n\033[1m=== %s ===\033[0m\n' "$1"; }

# --- 0. Pull review edits made online ----------------------------------------
# Before anything writes category columns: a human label outranks the
# classifier, and `categorize` skips rows with a reviewed_at. Pulling first
# means a label you made on the iPad this morning is already protected.
# Skipped silently without an Access service token — the export-JSON path
# still works, and this must not become a hard dependency of the daily run.
if [ -n "${CF_ACCESS_CLIENT_ID:-}" ] && [ -n "${CF_ACCESS_CLIENT_SECRET:-}" ]; then
    step "pull online review edits"
    $PY pipeline.py review --pull --no-import --no-build \
        || echo "(pull failed; continuing — edits stay on the server)"
fi

# --- 1. Fetch -----------------------------------------------------------------
# Tee'd because the shortcodes it prints are the fallback upload list.
step "fetch"
$PY pipeline.py fetch 2>&1 | tee "$LOG_DIR/fetch.log"

NEW_CODES=$(grep -oE '^\[[0-9]+\] [A-Za-z0-9_-]+' "$LOG_DIR/fetch.log" \
            | awk '{print $2}' || true)
NEW_COUNT=$(printf '%s' "$NEW_CODES" | grep -c . || true)

# --- 2-4. Local processing ----------------------------------------------------
# Unconditional: these skip completed rows themselves, and running them also
# sweeps anything an earlier interrupted run left pending.
step "transcribe"
$PY pipeline.py transcribe

step "categorize"
$PY pipeline.py categorize

step "export"
$PY pipeline.py export

# --- 5. Rebuild the Worker project -------------------------------------------
# --public is mandatory on every rebuild: without it the generated
# wrangler.toml carries workers_dev = false and the next deploy takes the site
# offline. Only correct because Access is already applied (verified at the end).
step "web rebuild"
$PY pipeline.py web --public

# --- 6. UPLOAD ----------------------------------------------------------------
step "R2 upload"
if [ -n "${R2_ACCOUNT_ID:-}" ] && [ -n "${R2_ACCESS_KEY_ID:-}" ] \
   && [ -n "${R2_SECRET_ACCESS_KEY:-}" ]; then
    # Preferred path: reconciles the whole bucket against the video farm with
    # one LIST, so it also repairs anything a past run missed.
    $PY pipeline.py web --upload
elif [ "$NEW_COUNT" -gt 0 ]; then
    # Fallback: wrangler's own OAuth login can write objects, so no S3 token is
    # needed — but it cannot LIST, so it can only push what THIS run fetched.
    # That is correct incrementally and wrong as a repair tool; create the R2
    # token (README in output/ReelsWeb) to get reconciliation back.
    echo "No R2_* credentials; uploading the $NEW_COUNT new reel(s) via wrangler."
    echo "(Cannot reconcile the rest of the bucket this way — see $R2_ENV.)"
    failed=""
    for code in $NEW_CODES; do
        if (cd output/ReelsWeb && npx wrangler r2 object put \
                "reels-videos/$code.mp4" --file="videos/$code.mp4" \
                --content-type=video/mp4 --remote >/dev/null 2>&1); then
            printf '.'
        else
            failed="$failed $code"; printf 'X'
        fi
    done
    echo ""
    if [ -n "$failed" ]; then
        echo "FAILED to upload:$failed"
        exit 1
    fi
    echo "Uploaded $NEW_COUNT reel(s)."
else
    echo "No new reels and no R2_* credentials — nothing to upload."
fi

# --- 7. Deploy ----------------------------------------------------------------
step "deploy"
(cd output/ReelsWeb && npx wrangler deploy 2>&1 | tee "$LOG_DIR/deploy.log")

# --- 8. Prove the gate is still on -------------------------------------------
# A deploy with workers_dev = true publishes the library, so this is not
# cosmetic: 302 to cloudflareaccess.com means Cloudflare Access is in front,
# 200 means 1700+ reels with captions and transcripts are open to anyone.
step "verify Access gate"
URL=$(grep -oE 'https://[a-z0-9.-]+\.workers\.dev' "$LOG_DIR/deploy.log" | head -1 || true)
if [ -z "$URL" ]; then
    echo "WARNING: could not find the deployed URL in the wrangler output."
    echo "Verify by hand that the site still redirects to Cloudflare Access."
    exit 1
fi
CODE=$(curl -sS -o /dev/null -w '%{http_code}' -A 'reels-pipeline/1.0' "$URL/" || echo "000")
case "$CODE" in
    30*) echo "OK — $URL is gated behind Cloudflare Access (HTTP $CODE)." ;;
    200) echo ""
         echo "*** DANGER: $URL answered HTTP 200 — the library is PUBLIC. ***"
         echo "*** Apply Access now: dashboard > Workers & Pages >         ***"
         echo "*** reel-library > Access > Protect behind Access.          ***"
         exit 1 ;;
    *)   echo "Unexpected HTTP $CODE from $URL — check the gate by hand."; exit 1 ;;
esac

printf '\n\033[1mDone.\033[0m %s new reel(s) this run. Open %s on the iPad (landscape).\n' \
       "$NEW_COUNT" "$URL"
