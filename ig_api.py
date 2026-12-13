"""Shared access to Instagram's private web API.

**Why this module exists.** Instaloader reaches Instagram through the legacy
`graphql/query?query_hash=...` endpoint. Instagram has since retired it: the
request is now 302'd to the homepage and answered with the HTML app shell, so
every Instaloader call that needs it fails with either
`400 ... "feedback_required"` or `JSON Query to graphql/query: Expecting value:
line 1 column 1` — *regardless of whether the session is valid*. That broke both
`auth.test_login()` and `Profile.get_saved_posts()`, i.e. the whole `fetch`
stage, while the session cookie itself remained perfectly good.

`fetch_dm.py` already bypassed GraphQL (Instaloader has no DM support at all),
so the private `/api/v1/` API was already the project's second access path. This
module promotes it to *the* access path and is shared by `fetch` and `fetch-dm`
so the headers and error handling can't drift between them.

**`Sec-Fetch-Site: same-origin` is load-bearing and non-obvious.** Without it
`/api/v1/feed/saved/posts/` returns the HTML app shell with `HTTP 200` instead
of JSON — a silent failure, not an error. `X-IG-App-ID` and a browser-shaped UA
are required too (established by `fetch_dm.py`). Verified by bisecting the
header set one at a time: of the full browser-XHR set, `Sec-Fetch-Site` alone
flips the response from HTML to JSON.

Instaloader is still the project's cookie *store* — `auth.get_instaloader()`
remains the single auth path, handling the Chrome import and the session file.
We only stop using its network layer.
"""
from __future__ import annotations

import re

import requests

import config

_SHELL_URL = f"https://{config.IG_API_HOST}/"


def cookie_value(jar, name: str, default: str = "") -> str:
    """Read one cookie by name, tolerating duplicates across domains.

    NOT `jar.get(name)`. That raises `CookieConflictError` when the same name
    exists under two domains, and it routinely does here: a fresh
    `Instaloader()` seeds placeholder cookies (`csrftoken`, `sessionid`, ...)
    with an empty domain, and the Chrome import adds the real ones under
    `.instagram.com`. The merged jar then has two `csrftoken`s, and the raise
    read as an auth failure rather than the data problem it is — the
    saved-session branch swallowed it and the Chrome-import branch crashed.

    A domain-scoped cookie wins over an unscoped placeholder, since the
    placeholder is the stale or empty one.
    """
    matches = [c for c in jar if c.name == name]
    if not matches:
        return default
    matches.sort(key=lambda c: (c.domain or "").lstrip(".") == "")
    return matches[0].value or default


def session_from_cookies(jar) -> requests.Session:
    """Wrap an Instagram cookie jar in a session carrying the private-API headers.

    We copy the cookies into our own session rather than borrowing Instaloader's,
    so our extra headers can't perturb Instaloader's own requests.
    """
    sess = requests.Session()
    sess.cookies.update(jar)
    sess.headers.update({
        "User-Agent": config.IG_WEB_UA,
        "X-IG-App-ID": config.IG_APP_ID,
        "X-CSRFToken": cookie_value(jar, "csrftoken"),
        "Referer": _SHELL_URL,
        "Accept": "*/*",
        # See module docstring: without this the API returns HTML, not JSON.
        "Sec-Fetch-Site": "same-origin",
    })
    return sess


def api_session() -> requests.Session:
    """An authenticated private-API session, via the project's one auth path."""
    from auth import get_instaloader

    loader = get_instaloader()
    return session_from_cookies(loader.context._session.cookies)  # noqa: SLF001 — same pattern as auth.py


def get_json(sess: requests.Session, path: str, params: dict) -> dict:
    """GET an `/api/v1/` endpoint and return parsed JSON, or raise with the cause.

    Treats an HTML response as an error even when it arrives with HTTP 200 —
    that is how Instagram signals a rejected/retired API request, and letting it
    reach `.json()` would surface as an opaque parse error instead.
    """
    url = f"https://{config.IG_API_HOST}/api/v1/{path}"
    resp = sess.get(url, params=params, timeout=30, allow_redirects=False)

    if resp.status_code in (301, 302, 401) or "/accounts/login" in resp.url:
        raise RuntimeError(
            "Instagram rejected the session (expired or logged out).\n"
            "  Log into Instagram in Chrome, delete data/session-*, then re-run "
            "`python pipeline.py auth`."
        )
    if resp.status_code == 429:
        raise RuntimeError(
            "Instagram is rate-limiting this session (HTTP 429). Wait a while "
            "before retrying; progress so far is already checkpointed."
        )
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code} from {path}: {resp.text[:200]}")

    if "json" not in resp.headers.get("content-type", ""):
        raise RuntimeError(
            f"{path} returned HTML instead of JSON — Instagram refused the "
            "request (endpoint retired, or a required header is missing)."
        )
    return resp.json()


def session_status(sess: requests.Session) -> tuple[bool, str | None]:
    """Return `(logged_in, username)` by reading Instagram's app shell.

    Replaces Instaloader's `test_login()`, which probes the retired GraphQL
    endpoint and so reports a valid session as logged out. The shell embeds
    `"is_logged_out_user"` for the *current* cookie, which is a direct answer,
    and it is not one of the rate-limit-prone `/api/v1/` paths.
    """
    try:
        resp = sess.get(_SHELL_URL, timeout=30)
    except Exception:  # noqa: BLE001 — network trouble is not "logged out"
        return False, None

    text = resp.text
    if re.search(r'"is_logged_out_user":\s*true', text):
        return False, None
    if not re.search(r'"is_logged_out_user":\s*false', text):
        return False, None

    return True, _own_username(text, cookie_value(sess.cookies, "ds_user_id") or None)


def _own_username(text: str, user_id: str | None) -> str | None:
    """Pull our own username out of the app shell.

    The shell mentions many usernames, so prefer one that sits beside our own
    `ds_user_id` rather than trusting the first match in the document.
    """
    if user_id:
        for match in re.finditer(re.escape(f'"{user_id}"'), text):
            window = text[max(0, match.start() - 300):match.start() + 300]
            found = re.search(r'"username":"([A-Za-z0-9._]{1,30})"', window)
            if found:
                return found.group(1)
    found = re.search(r'"username":"([A-Za-z0-9._]{1,30})"', text)
    return found.group(1) if found else None
