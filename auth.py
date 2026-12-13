"""Stage 1 — Authenticate to Instagram by importing the Chrome session cookie.

We never handle your password. Instead we read the `sessionid` cookie that your
logged-in Chrome browser already holds for instagram.com, and load it into an
Instaloader session. The session is then saved to disk so later runs don't need
to touch Chrome (or the macOS Keychain) again.
"""
from __future__ import annotations

import sys

import instaloader

import config


def _load_chrome_cookies():
    """Return Chrome's instagram.com cookies as a jar, decrypting via Keychain.

    browser_cookie3 handles Chrome's macOS "Safe Storage" encryption for us.
    This may trigger a one-time Keychain password prompt.
    """
    try:
        import browser_cookie3
    except ImportError:
        sys.exit("browser_cookie3 not installed. Run: pip install -r requirements.txt")

    try:
        return browser_cookie3.chrome(domain_name="instagram.com")
    except Exception as exc:  # noqa: BLE001 — surface a clear, actionable message
        sys.exit(
            "Could not read Chrome cookies for instagram.com.\n"
            f"  Reason: {exc}\n"
            "  Fixes: (1) make sure you are logged into Instagram in Chrome,\n"
            "         (2) fully quit Chrome and retry (it may lock the cookie DB),\n"
            "         (3) approve the macOS Keychain prompt if one appears."
        )


def _check_session(L: instaloader.Instaloader) -> tuple[bool, str | None]:
    """Return `(logged_in, username)` for the cookies currently on `L`.

    Deliberately NOT `L.test_login()`. That probes the legacy
    `graphql/query?query_hash=...` endpoint, which Instagram has retired — it
    now answers with the HTML app shell, so `test_login()` reports every
    session as logged out no matter how fresh the cookie is. We ask Instagram's
    app shell directly instead; see `ig_api.py`.
    """
    import ig_api

    return ig_api.session_status(ig_api.session_from_cookies(L.context._session.cookies))  # noqa: SLF001


def get_instaloader() -> instaloader.Instaloader:
    """Return an authenticated Instaloader instance.

    Prefers a previously-saved session file; falls back to importing the
    Chrome cookie and then persists a fresh session file.

    Instaloader is the project's cookie *store* — the Chrome import and the
    session file both live here, so there stays exactly one auth path. Its
    network layer is no longer used for fetching; see `ig_api.py`.
    """
    L = instaloader.Instaloader(
        quiet=True,
        download_videos=False,
        download_video_thumbnails=False,
        download_geotags=False,
        download_comments=False,
        save_metadata=False,
        compress_json=False,
    )

    # 1) Try any existing saved session file first (no Chrome/Keychain needed).
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    for session_file in config.DATA_DIR.glob("session-*"):
        username = session_file.name.replace("session-", "")
        try:
            L.load_session_from_file(username, str(session_file))
            logged_in, who = _check_session(L)
            if logged_in:
                L.context.username = who or username
                print(f"Loaded saved session for @{L.context.username}.")
                return L
        except Exception:  # noqa: BLE001 — stale session file; fall through to Chrome
            continue

    # 2) Import cookies from Chrome.
    print("No valid saved session; importing Instagram cookies from Chrome...")
    cookiejar = _load_chrome_cookies()
    # Clear first: the jar currently holds either Instaloader's empty
    # placeholder cookies or the stale session the loop above just rejected,
    # and `update()` MERGES rather than replaces. Keeping them would duplicate
    # `csrftoken`/`sessionid` under two domains and bake that ambiguity into
    # the session file we save below. We want exactly the browser's session.
    L.context._session.cookies.clear()  # noqa: SLF001
    L.context._session.cookies.update(cookiejar)  # noqa: SLF001 — documented instaloader pattern

    logged_in, username = _check_session(L)
    if not logged_in:
        sys.exit(
            "Imported Chrome cookies but Instagram did not recognize the session.\n"
            "  Log into Instagram in Chrome (in the Default profile), then retry."
        )
    if not username:
        # Logged in, but the shell didn't expose the handle. Fall back to the
        # numeric id so we can still name the session file and keep going.
        import ig_api
        username = f"user_{ig_api.cookie_value(L.context._session.cookies, 'ds_user_id')}"  # noqa: SLF001

    # Instaloader needs the username set to save the session and to fetch own profile.
    L.context.username = username
    session_file = config.SESSION_FILE_TEMPLATE.format(username=username)
    L.save_session_to_file(session_file)
    print(f"Logged in as @{username}. Session saved to {session_file}.")
    return L


def run() -> None:
    """CLI entrypoint for the `auth` stage."""
    L = get_instaloader()
    print(f"Authenticated as @{L.context.username}.")


if __name__ == "__main__":
    run()
