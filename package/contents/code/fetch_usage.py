#!/usr/bin/env python3
"""Print remaining usage limits for Claude, OpenAI Codex and Gemini as JSON.

Reads the OAuth credentials that Claude Code, the Codex CLI and Gemini / T3 Code
Antigravity already store on disk and asks each service for the current
rate-limit windows. Stdlib only, so the plasmoid needs nothing beyond python3.

Output: {"fetchedAt": ISO, "providers": [Provider, ...]} where a Provider is
{id, name, plan, ok, stale, errorCode, errorDetail,
windows: [{key, model, usedPercent, resetsAt}], resetCredits, resetCreditsEndAt,
fetchedAt}, where resetCredits is how many manual limit resets the account has left and
resetCreditsEndAt when the earliest of them expires (both null when the service
does not report them). Error codes and window keys
are turned into localised text by the QML side.
The last good result per provider is cached, so a failed fetch still shows the
previous numbers with stale=true. The outer fetchedAt is that of the oldest live
result, or the time of the run when there is none.
"""

import base64
import argparse
import contextlib
import fcntl
import glob
import hashlib
import http.client
import json
import os
import re
import stat
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import urlsplit, urlunsplit
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

HOME = os.path.expanduser("~")
CLAUDE_CREDS = os.path.join(HOME, ".claude", ".credentials.json")
CODEX_HOME = os.environ.get("CODEX_HOME") or os.path.join(HOME, ".codex")
CODEX_AUTH = os.path.join(CODEX_HOME, "auth.json")
GEMINI_CREDS = os.path.join(os.environ.get("GEMINI_CLI_HOME") or os.path.join(HOME, ".gemini"), "oauth_creds.json")
T3_ANTIGRAVITY_GLOB = os.path.join(HOME, ".t3", "userdata", "providers", "antigravity", "*", "antigravity-acp", "acp_token.json")
CACHE_DIR = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.join(HOME, ".cache"), "agents-usage")
CACHE_FILE = os.path.join(CACHE_DIR, "limits-v2.json")

PANEL_PROFILE_FILE = os.path.join(CACHE_DIR, "panel-profile.json")
CREDITS_FILE = os.path.join(CACHE_DIR, "reset-credits.json")
# Reset credits change rarely and each read is one more request on a rate
# limited endpoint, so they are read at most once an hour per account.
CREDITS_MAX_AGE = 3600

CLAUDE_API = "https://api.anthropic.com"
CLAUDE_USAGE_URL = CLAUDE_API + "/api/oauth/usage"
# Banked limit-reset grants, read with a second request exactly like the
# CLI Proxy API management panel does. With a panel configured, this, the
# header sets below and the Codex ones are replaced by the values read from
# the panel itself (see panel_profile), so a panel update carries over; these
# are the fallback.
CLAUDE_GRANTS_URL = CLAUDE_USAGE_URL + "?cedar_ember=1&skip_spend=1"
# Same headers the management panel sends on both requests. The grants are
# only reported to Claude Code; any other User-Agent gets ineligible_reason
# "surface".
CLAUDE_HEADERS = {
    "User-Agent": "claude-cli/2.1.280 (external, cli)",
    "Content-Type": "application/json",
    "anthropic-beta": "oauth-2025-04-20",
}
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
# Reset credits with their expiry dates, read with a second GET like the panel
# does. The panel also has a .../consume endpoint that spends one; this widget
# never calls it.
CODEX_CREDITS_URL = "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits"
# Headers the management panel sends on its Codex requests, the credits one
# adding CODEX_CREDIT_HEADERS. Replaced by the panel's own values like the
# Claude ones above.
CODEX_HEADERS = {
    "Content-Type": "application/json",
    "User-Agent": "codex-tui/0.149.1 (Mac OS 26.5.2; arm64) iTerm.app/3.6.11 (codex-tui; 0.149.1)",
}
CODEX_CREDIT_HEADERS = {"Accept": "application/json", "OpenAI-Beta": "codex-1", "Originator": "Codex Desktop"}
CODEX_TOKEN_URL = "https://auth.openai.com/oauth/token"
# Public OAuth client id of the Codex CLI (the same value the CLI sends).
CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
GEMINI_TOKEN_URL = "https://oauth2.googleapis.com/token"
GEMINI_ANTIGRAVITY_API = "https://daily-cloudcode-pa.googleapis.com"
GEMINI_CLI_API = "https://cloudcode-pa.googleapis.com"
GEMINI_ANTIGRAVITY_UA = "antigravity/3.0.0 linux/amd64"
TIMEOUT = 15


class FetchError(Exception):
    """A known failure, reported to the UI as an error code plus detail."""

    def __init__(self, code, detail=None):
        super().__init__(code)
        self.code = code
        self.detail = detail


class NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib forwards every header, Authorization included, to any redirect
    # target (even plain http), so bearer requests must never follow one.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


OPENER = urllib.request.build_opener(NoRedirect)


def http_json(url, headers, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    if data:
        req.add_header("Content-Type", "application/json")
    with OPENER.open(req, timeout=TIMEOUT) as resp:
        return json.load(resp)


def http_form(url, headers, params):
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(url, data=data, headers=dict(headers, **{"Content-Type": "application/x-www-form-urlencoded"}), method="POST")
    with OPENER.open(req, timeout=TIMEOUT) as resp:
        return json.load(resp)


def iso_from_epoch(seconds):
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()


def window(key, used, resets_at, model=None, secondary=False):
    w = {"key": key, "model": model, "usedPercent": max(0.0, min(100.0, float(used))), "resetsAt": resets_at}
    if secondary:
        w["secondary"] = True
    return w


def claude_windows(data):
    windows = []
    for key, model in (("five_hour", None), ("seven_day", None),
                       ("seven_day_opus", "Opus"), ("seven_day_sonnet", "Sonnet"),
                       ("seven_day_oauth_apps", "OAuth apps"), ("seven_day_cowork", "Cowork")):
        w = data.get(key)
        if isinstance(w, dict) and w.get("utilization") is not None:
            windows.append(window("weekly_scoped" if model else "session" if key == "five_hour" else "weekly",
                                  w["utilization"], w.get("resets_at"), model))
    for lim in data.get("limits") or []:
        if lim.get("kind") == "weekly_scoped":
            model = ((lim.get("scope") or {}).get("model") or {}).get("display_name")
            if model and lim.get("percent") is not None:
                windows.append(window("weekly_scoped", lim["percent"], lim.get("resets_at"), model))
    return windows


def codex_windows(data):
    windows = []
    for label, rl in [(None, data.get("rate_limit") or {})] + [
        (r.get("limit_name") or r.get("metered_feature") or "Other", r.get("rate_limit") or {})
        for r in data.get("additional_rate_limits") or []
    ]:
        for slot in ("primary_window", "secondary_window"):
            w = rl.get(slot)
            if not w or w.get("used_percent") is None:
                continue
            seconds = w.get("limit_window_seconds") or 0
            key = "session" if 0 < seconds <= 6 * 3600 else "monthly" if seconds > 8 * 86400 else "weekly"
            reset = w.get("reset_at")
            if reset is None and w.get("reset_after_seconds") is not None:
                reset = time.time() + w["reset_after_seconds"]
            windows.append(window(key, w["used_percent"], iso_from_epoch(reset) if reset else None, label))
    windows.sort(key=lambda w: w["key"] != "session")
    return windows


def is_count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def parse_utc(value):
    """Parse an ISO timestamp, reading one without an offset as UTC."""
    t = datetime.fromisoformat(value)
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def codex_reset_credits(data, credits=None):
    """Reset count and earliest expiry, preferring the credits endpoint.

    Same order as the panel: the credits endpoint's available_count, then the
    number of available credits it lists, then the count in the usage response.
    available_count is what the account holds; applicable_available_count is
    how many would clear something right now, so it is 0 on an unused account.
    """
    credits = credits if isinstance(credits, dict) else {}
    listed, end = [], None
    for c in credits.get("credits") if isinstance(credits.get("credits"), list) else []:
        if not isinstance(c, dict) or c.get("reset_type") != "codex_rate_limits" or c.get("status") != "available":
            continue
        try:
            expires = parse_utc(c["expires_at"])
        except (KeyError, TypeError, ValueError):
            continue
        if expires.timestamp() < time.time():
            continue
        listed.append(c)
        if end is None or expires < end:
            end = expires
    usage = data.get("rate_limit_reset_credits")
    for count in (credits.get("available_count"), len(listed) or None,
                  usage.get("available_count") if isinstance(usage, dict) else None):
        if is_count(count):
            break
    else:
        count = None
    # 0 is kept here so codex_credits_or_usage can tell it from no answer.
    return {"resetCredits": count, "resetCreditsEndAt": end.isoformat() if end and count else None}


# Entries this old are dropped on write; long enough that an account whose
# read keeps failing still has its last good result.
CREDITS_KEEP = 7 * 86400
# Credit reads lock one of this many files, picked by key, so different
# accounts read in parallel while one account is never read twice at once.
CREDITS_LOCK_SLOTS = 16


class credits_lock:
    """flock on a lock file in CACHE_DIR, across threads and widget instances."""

    def __init__(self, name):
        self.name = name

    def __enter__(self):
        os.makedirs(CACHE_DIR, mode=0o700, exist_ok=True)
        # O_NOFOLLOW keeps a stray symlink from creating a file elsewhere; the
        # cache dir itself is still trusted (write_json_atomic follows links).
        self.f = os.fdopen(os.open(os.path.join(CACHE_DIR, self.name),
                                   os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "w")
        fcntl.flock(self.f, fcntl.LOCK_EX)

    def __exit__(self, *exc):
        self.f.close()


def load_credits_cache():
    try:
        with open(CREDITS_FILE) as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    return cache if isinstance(cache, dict) else {}


def codex_credits_or_usage(credits, data):
    """The credits endpoint's answer, else the count in the usage response."""
    result = credits if credits and credits["resetCredits"] is not None else codex_reset_credits(data)
    return result if result["resetCredits"] else {"resetCredits": None, "resetCreditsEndAt": None}


def cached_credits(key, read):
    """See locked_credits; an unusable cache dir only drops the credits."""
    try:
        return locked_credits(key, read)
    except OSError:
        # No lock means no hourly limit, so skip the read rather than risk a 429.
        return None


def locked_credits(key, read):
    """read() at most once per CREDITS_MAX_AGE for key; None when unknown.

    read returns {resetCredits, resetCreditsEndAt}. A failed read is remembered
    for the same hour, so a 429 is not retried on every poll, and the last
    good result stays in use meanwhile.
    """
    def valid(r):
        return r if isinstance(r, dict) and (r.get("resetCredits") is None or is_count(r.get("resetCredits"))) \
            and isinstance(r.get("resetCreditsEndAt"), (str, type(None))) else None

    # Held across the read too, so a second instance waits and then finds the
    # fresh entry instead of sending the same request.
    slot = int(hashlib.sha256(key.encode()).hexdigest(), 16) % CREDITS_LOCK_SLOTS
    with credits_lock("reset-credits-%d.lock" % slot):
        cache = load_credits_cache()
        entry = cache.get(key) if isinstance(cache.get(key), dict) else {}
        last = valid(entry.get("result"))
        checked = entry.get("checkedAt")
        if isinstance(checked, (int, float)) and not isinstance(checked, bool) \
                and 0 <= time.time() - checked < CREDITS_MAX_AGE:
            return expire_reset_credits(last) if last else None
        try:
            result = valid(read())
        except urllib.error.HTTPError as e:
            e.close()
            result = None
        except Exception:  # the result is discarded, so nothing can leak from it
            result = None
        # Other slots write the same file, so load and write under one lock.
        try:
            with credits_lock("reset-credits.lock"):
                # Old keys (rotated tokens, removed accounts) would otherwise pile up.
                cache = {k: v for k, v in load_credits_cache().items() if isinstance(v, dict)
                         and isinstance(v.get("checkedAt"), (int, float)) and time.time() - v["checkedAt"] < CREDITS_KEEP}
                cache[key] = {"checkedAt": time.time(), "result": result or last}
                write_json_atomic(CREDITS_FILE, cache)
        except OSError:
            pass  # the read still counts for this run
    result = result or last
    return expire_reset_credits(result) if result else None


def claude_reset_credits(data):
    grants = data.get("cedar_ember")
    grants = grants.get("grants") if isinstance(grants, dict) else None
    count, end = 0, None
    for g in grants if isinstance(grants, list) else []:
        if not isinstance(g, dict) or g.get("paused") or not is_count(g.get("resets_left")) or not g["resets_left"]:
            continue
        try:
            starts = parse_utc(g["starts_at"]) if g.get("starts_at") else None
            ends = parse_utc(g["ends_at"]) if g.get("ends_at") else None
        except (TypeError, ValueError):
            continue
        if (starts and starts.timestamp() > time.time()) or (ends and ends.timestamp() < time.time()):
            continue
        count += g["resets_left"]
        if ends and (end is None or ends < end):
            end = ends
    if not count:
        return {"resetCredits": None, "resetCreditsEndAt": None}
    return {"resetCredits": count, "resetCreditsEndAt": end.isoformat() if end else None}


# Claude


def fetch_claude():
    try:
        with open(CLAUDE_CREDS) as f:
            oauth = json.load(f)["claudeAiOauth"]
    except (OSError, ValueError, KeyError):
        raise FetchError("claude_no_login")

    # The token is only read, never refreshed: Claude Code rotates the refresh
    # token itself and a second writer could log it out.
    if oauth.get("expiresAt", 0) / 1000 < time.time():
        raise FetchError("claude_expired")

    headers = dict(CLAUDE_HEADERS, Authorization="Bearer " + oauth["accessToken"])
    try:
        data = http_json(CLAUDE_USAGE_URL, dict(headers, Accept="application/json"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise FetchError("claude_invalid")
        raise FetchError("http", str(e.code))
    # Grants are optional: a failed read must not hide the usage numbers.
    # Keyed by the token, so another login never shows this one's credits.
    account = hashlib.sha256(oauth["accessToken"].encode()).hexdigest()
    credits = cached_credits("claude:" + account, lambda: claude_reset_credits(http_json(CLAUDE_GRANTS_URL, headers)))

    windows = claude_windows(data)

    plan = oauth.get("subscriptionType")
    return {"plan": plan.capitalize() if plan else None, "windows": windows,
            **(credits or claude_reset_credits({}))}


# Codex


def jwt_claims(token):
    try:
        payload = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return {}


def write_json_atomic(path, obj):
    # Resolve symlinks so a dotfiles-managed link is updated, not replaced.
    path = os.path.realpath(path)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=2)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def refresh_codex(auth):
    """Refresh the Codex tokens the way the CLI does and write them back.

    The refresh token rotates, so the new one must be persisted or the CLI
    itself would be logged out on its next run. A Codex CLI session that is
    running at that moment still holds the old refresh token in memory, which
    is why this only happens once the access token has actually expired.
    """
    try:
        new = http_json(CODEX_TOKEN_URL, {"User-Agent": "agents-usage-plasmoid"}, {
            "client_id": CODEX_CLIENT_ID,
            "grant_type": "refresh_token",
            "refresh_token": auth["tokens"]["refresh_token"],
            "scope": "openid profile email",
        })
    except urllib.error.HTTPError:
        raise FetchError("codex_refresh_failed")
    sent = auth["tokens"]["refresh_token"]
    # Re-read right before writing: if the CLI or a new `codex login` changed
    # the file during the request, keep its tokens instead of overwriting them.
    current = load_codex_auth()
    if current["tokens"].get("refresh_token") != sent:
        return current
    for k in ("id_token", "access_token", "refresh_token"):
        if new.get(k):
            current["tokens"][k] = new[k]
    current["last_refresh"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    try:
        write_json_atomic(CODEX_AUTH, current)
    except OSError as e:
        raise FetchError("codex_save_failed", e.strerror)
    return current


CODEX_PLAN_NAMES = {"prolite": "Pro Lite", "pro": "Pro", "plus": "Plus", "team": "Team", "business": "Business", "enterprise": "Enterprise", "edu": "Edu", "free": "Free"}


def load_codex_auth():
    try:
        with open(CODEX_AUTH) as f:
            auth = json.load(f)
        auth["tokens"]["access_token"]
        return auth
    except (OSError, ValueError, KeyError, TypeError):
        raise FetchError("codex_no_login")


class codex_lock:
    """Serialises refreshes between widget instances; the CLI does not take it."""

    def __enter__(self):
        os.makedirs(CACHE_DIR, mode=0o700, exist_ok=True)
        self.f = open(os.path.join(CACHE_DIR, "codex-refresh.lock"), "w")
        fcntl.flock(self.f, fcntl.LOCK_EX)

    def __exit__(self, *exc):
        self.f.close()


def fetch_codex():
    with codex_lock():
        auth = load_codex_auth()
        if jwt_claims(auth["tokens"]["access_token"]).get("exp", 0) < time.time() + 30:
            auth = refresh_codex(auth)
    tokens = auth["tokens"]

    def headers_for(tok):
        headers = dict(CODEX_HEADERS, Authorization="Bearer " + tok["access_token"])
        if tok.get("account_id"):
            headers["Chatgpt-Account-Id"] = tok["account_id"]
        return headers

    def call(tok):
        return http_json(CODEX_USAGE_URL, headers_for(tok))

    try:
        data = call(tokens)
    except urllib.error.HTTPError as e:
        # Only 401 means a bad token; a 403 is usually a bot challenge, and
        # refreshing on it would rotate the login on every poll.
        if e.code != 401:
            raise FetchError("http", str(e.code))
        with codex_lock():
            auth = load_codex_auth()
            # The CLI may have refreshed in the meantime; use its token then.
            if auth["tokens"]["access_token"] == tokens["access_token"]:
                auth = refresh_codex(auth)
            tokens = auth["tokens"]
        try:
            data = call(tokens)
        except urllib.error.HTTPError as e2:
            raise FetchError("http", str(e2.code))

    # Credits are optional: a failed read must not hide the usage numbers.
    account = tokens.get("account_id") or hashlib.sha256(tokens["access_token"].encode()).hexdigest()
    credits = cached_credits("codex:" + str(account), lambda: codex_reset_credits(
        {}, http_json(CODEX_CREDITS_URL, dict(headers_for(tokens), **CODEX_CREDIT_HEADERS))))

    windows = codex_windows(data)

    # The API only lists a window once it has started, so an idle 5-hour
    # window is simply absent rather than reported as 0%.
    plan = data.get("plan_type") or (jwt_claims(tokens.get("id_token", "")).get("https://api.openai.com/auth") or {}).get("chatgpt_plan_type")
    return {"plan": CODEX_PLAN_NAMES.get(plan, plan.capitalize()) if plan else None, "windows": windows,
            **codex_credits_or_usage(credits, data)}


# Gemini


def find_t3_antigravity_creds():
    """Return the newest valid T3 Code Antigravity acp_token.json dict, or None."""
    candidates = []
    for path in glob.glob(T3_ANTIGRAVITY_GLOB):
        try:
            st = os.stat(path)
        except OSError:
            continue
        candidates.append((st.st_mtime, path))
    for _, path in sorted(candidates, reverse=True):
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and all(isinstance(data.get(k), str) and data[k]
                                          for k in ("client_id", "client_secret", "refresh_token")):
            return data
    return None


def gemini_plan(data):
    if not isinstance(data, dict):
        return None
    paid = data.get("paidTier") if isinstance(data.get("paidTier"), dict) else {}
    cur = data.get("currentTier") if isinstance(data.get("currentTier"), dict) else {}
    name = paid.get("name") or (None if cur.get("id") == "free-tier" else cur.get("name"))
    if isinstance(name, str) and name.strip():
        name = name.strip()
        return name[7:] if name.startswith("Google ") else name
    if cur.get("id") == "free-tier":
        return "Free"
    return None


def gemini_window_key(reset_at, default_key):
    if reset_at:
        try:
            diff = parse_utc(reset_at).timestamp() - time.time()
            if diff > 30 * 3600:
                return "weekly"
            if diff > 6 * 3600:
                return "daily"
        except ValueError:
            pass
    return default_key


def gemini_windows(buckets, default_key="session"):
    items = []
    for b in buckets if isinstance(buckets, list) else []:
        if not isinstance(b, dict):
            continue
        mid = b.get("modelId")
        frac = b.get("remainingFraction")
        if not isinstance(mid, str) or not mid.lower().startswith("gemini-"):
            continue
        if isinstance(frac, bool) or not isinstance(frac, (int, float)):
            continue
        used = (1.0 - max(0.0, min(1.0, float(frac)))) * 100.0
        items.append((mid.lower(), used, b.get("resetTime") or None))
    non_image = [it for it in items if "-image" not in it[0]]
    if non_image:
        items = non_image
    if not items:
        return []

    def earliest(resets):
        best, best_ts = None, None
        for r in resets:
            if not r:
                continue
            try:
                ts = parse_utc(r).timestamp()
            except ValueError:
                if best is None:
                    best = r
                continue
            if best_ts is None or ts < best_ts:
                best, best_ts = r, ts
        return best

    groups = {}
    for mid, used, reset in items:
        fam = "Flash" if "flash" in mid else "Pro"
        groups.setdefault(fam, []).append((used, reset))

    summarised = []
    for fam in ("Pro", "Flash"):
        if fam in groups:
            used = max(u for u, _ in groups[fam])
            reset = earliest(r for _, r in groups[fam])
            summarised.append((fam, used, reset))

    if len(summarised) == 1 or (
        len(summarised) == 2
        and abs(summarised[0][1] - summarised[1][1]) < 0.5
        and summarised[0][2] == summarised[1][2]
    ):
        used = max(u for _, u, _ in summarised)
        reset = earliest(r for _, _, r in summarised)
        return [window(gemini_window_key(reset, default_key), used, reset)]

    return [window(gemini_window_key(reset, default_key), used, reset, fam)
            for fam, used, reset in summarised]


GEMINI_SUMMARY_WINDOW_KEYS = {
    "5h": "session",
    "session": "session",
    "daily": "daily",
    "24h": "daily",
    "weekly": "weekly",
    "7d": "weekly",
    "monthly": "monthly",
    "30d": "monthly",
}
GEMINI_WINDOW_ORDER = {"session": 0, "daily": 1, "weekly": 2, "monthly": 3}


def gemini_group_label(name):
    if not isinstance(name, str) or not name.strip():
        return None
    clean = name.strip()
    low = clean.lower()
    if low in ("gemini", "gemini models"):
        return None
    if low == "claude and gpt models":
        return "Claude & GPT"
    if low.endswith(" models"):
        clean = clean[:-7].strip()
    return clean


def gemini_summary_windows(data):
    """Parse v1internal:retrieveUserQuotaSummary groups into ordered windows.

    The main Gemini pool is primary (shown by default: 5 hours + Weekly);
    model-specific or shared third-party pools are marked secondary so the UI
    can reveal them behind a 'See more' toggle.
    """
    if not isinstance(data, dict):
        return []
    groups = data.get("groups") if isinstance(data.get("groups"), list) else []
    # The response proto also has a top-level `buckets` list next to `groups`.
    # Use its gemini-* buckets as the main pool only when no group already is
    # the Gemini pool, so the same limit is never shown twice.
    has_gemini_group = any(isinstance(g, dict) and gemini_group_label(g.get("displayName")) is None
                           for g in groups)
    top = data.get("buckets") if isinstance(data.get("buckets"), list) else []
    top = [b for b in top if isinstance(b, dict) and str(b.get("bucketId") or "").lower().startswith("gemini-")]
    if top and not has_gemini_group:
        groups = [{"displayName": "", "buckets": top}] + groups
    parsed_groups = []
    for g in groups:
        if not isinstance(g, dict) or not isinstance(g.get("buckets"), list):
            continue
        display = g.get("displayName") or ""
        label = gemini_group_label(display)
        buckets = []
        is_primary_gemini = label is None
        for b in g["buckets"]:
            if not isinstance(b, dict) or b.get("disabled") is True:
                continue
            frac = b.get("remainingFraction")
            if isinstance(frac, bool) or not isinstance(frac, (int, float)):
                continue
            bid = str(b.get("bucketId") or "").lower()
            if bid in ("gemini-5h", "gemini-weekly") and label is None:
                is_primary_gemini = True
            used = (1.0 - max(0.0, min(1.0, float(frac)))) * 100.0
            reset = b.get("resetTime") or None
            wraw = str(b.get("window") or "").lower()
            key = GEMINI_SUMMARY_WINDOW_KEYS.get(wraw) or gemini_window_key(reset, "session")
            buckets.append((GEMINI_WINDOW_ORDER.get(key, 9), key, used, reset))
        if not buckets:
            continue
        buckets.sort(key=lambda item: item[0])
        # Sort order: primary Gemini first, then other Gemini groups, then 3p groups.
        rank = 0 if is_primary_gemini else (1 if "gemini" in display.lower() else 2)
        parsed_groups.append((rank, is_primary_gemini, label, buckets))

    parsed_groups.sort(key=lambda item: item[0])
    has_primary = any(is_prim for _, is_prim, _, _ in parsed_groups)
    windows = []
    for _, is_primary, label, buckets in parsed_groups:
        secondary = has_primary and not is_primary
        for _, key, used, reset in buckets:
            windows.append(window(key, used, reset, None if is_primary else label, secondary=secondary))
    return windows


def fetch_gemini():
    t3 = find_t3_antigravity_creds()
    if t3 is not None:
        token_uri = t3.get("token_uri") or GEMINI_TOKEN_URL
        parts = urlsplit(token_uri)
        if parts.scheme != "https" or parts.hostname != "oauth2.googleapis.com":
            token_uri = GEMINI_TOKEN_URL
        try:
            tok_resp = http_form(token_uri, {"User-Agent": GEMINI_ANTIGRAVITY_UA}, {
                "client_id": t3["client_id"],
                "client_secret": t3["client_secret"],
                "refresh_token": t3["refresh_token"],
                "grant_type": "refresh_token",
            })
            access_token = tok_resp["access_token"]
        except urllib.error.HTTPError as e:
            e.close()
            raise FetchError("gemini_refresh_failed")
        except (KeyError, ValueError, TypeError):
            raise FetchError("gemini_refresh_failed")
        api_base = GEMINI_ANTIGRAVITY_API
        user_agent = GEMINI_ANTIGRAVITY_UA
        load_body = {"metadata": {"ideType": "ANTIGRAVITY"}}
        project = t3.get("project_id")
        default_key = "session"
        use_summary = True
    else:
        try:
            with open(GEMINI_CREDS) as f:
                oauth = json.load(f)
            access_token = oauth["access_token"]
        except (OSError, ValueError, KeyError, TypeError):
            raise FetchError("gemini_no_login")
        expiry = oauth.get("expiry_date") or 0
        if isinstance(expiry, (int, float)) and not isinstance(expiry, bool) and expiry / 1000 < time.time() + 30:
            raise FetchError("gemini_expired")
        api_base = GEMINI_CLI_API
        user_agent = "gemini-cli"
        load_body = {"metadata": {"ideType": "IDE_UNSPECIFIED", "platform": "PLATFORM_UNSPECIFIED", "pluginType": "GEMINI"}}
        project = None
        default_key = "daily"
        use_summary = False

    headers = {"Authorization": "Bearer " + access_token, "User-Agent": user_agent}
    load_data = None
    try:
        load_data = http_json(api_base + "/v1internal:loadCodeAssist", headers, load_body)
        if isinstance(load_data, dict) and load_data.get("cloudaicompanionProject"):
            project = load_data["cloudaicompanionProject"]
    except urllib.error.HTTPError as e:
        e.close()
        if e.code in (401, 403):
            raise FetchError("gemini_expired")
    except Exception:
        pass

    payload = {"project": project} if project else {}

    def per_model_windows():
        quota_data = http_json(api_base + "/v1internal:retrieveUserQuota", headers, payload)
        return gemini_windows((quota_data or {}).get("buckets") if isinstance(quota_data, dict) else [], default_key)

    windows = []
    if use_summary:
        try:
            summary_data = http_json(api_base + "/v1internal:retrieveUserQuotaSummary", headers, payload)
            windows = gemini_summary_windows(summary_data)
        except urllib.error.HTTPError as e:
            e.close()
            if e.code in (401, 403):
                raise FetchError("gemini_expired")
        except Exception:
            pass

    if windows and not any(w["model"] is None for w in windows):
        # The summary can come back with only the shared third-party pool
        # ("Claude and GPT models") and no Gemini group. Take Gemini's own
        # limits from the per-model quota then and move the summary groups
        # behind the "See more" toggle. A failure here keeps the summary.
        try:
            own = per_model_windows()
        except urllib.error.HTTPError as e:
            e.close()
            own = []
        except Exception:
            own = []
        if own:
            windows = own + [dict(w, secondary=True) for w in windows]

    if not windows:
        try:
            windows = per_model_windows()
        except urllib.error.HTTPError as e:
            e.close()
            if e.code in (401, 403):
                raise FetchError("gemini_expired")
            raise FetchError("http", str(e.code))

    return {"plan": gemini_plan(load_data), "windows": windows, "resetCredits": None, "resetCreditsEndAt": None}


# Main


PROVIDERS = (("claude", "Claude", fetch_claude), ("codex", "Codex", fetch_codex), ("gemini", "Gemini", fetch_gemini))


def proxy_base(url):
    try:
        parts = urlsplit(url.strip())
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            raise ValueError()
        parts.port
    except ValueError:
        raise FetchError("proxy_bad_url")
    path = parts.path.rstrip("/")
    for suffix in ("/management.html", "/v8/management", "/v0/management"):
        if path.endswith(suffix):
            path = path[:-len(suffix)]
            break
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


def proxy_key(path):
    try:
        with open(os.path.expanduser(path)) as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise FetchError("proxy_key_permissions")
            key = f.read(8192).strip()
    except OSError:
        raise FetchError("proxy_no_key")
    if not key or "\n" in key or "\r" in key:
        raise FetchError("proxy_no_key")
    return key


def proxy_request(base, key, path, body=None):
    try:
        return http_json(base + path, {"Authorization": "Bearer " + key,
                                      "Accept": "application/json"}, body)
    except urllib.error.HTTPError as e:
        e.close()
        raise FetchError("proxy_invalid_key" if e.code in (401, 403) else "http", str(e.code))


def proxy_account_id(account):
    for source in (account, account.get("metadata") or {}, account.get("attributes") or {}):
        if not isinstance(source, dict):
            continue
        token = source.get("id_token") or {}
        if isinstance(token, str):
            token = jwt_claims(token).get("https://api.openai.com/auth") or {}
        if not isinstance(token, dict):
            token = {}
        for key in ("account_id", "chatgpt_account_id"):
            value = source.get(key) or token.get(key)
            if value:
                return str(value)
    return None


def fetch_proxy_account(base, key, account, pid):
    kind = (account.get("provider") or account.get("type") or "").lower()
    index = account.get("auth_index", account.get("authIndex"))
    if index is None or str(index) == "":
        raise FetchError("proxy_no_index")
    def call(url, headers):
        response = proxy_request(base, key, "/requests/api-call" if base.endswith("/v8/management") else "/api-call", {
            "authIndex": str(index), "method": "GET", "url": url, "header": headers,
        })
        status = int(response.get("status_code") or 0)
        if not 200 <= status < 300:
            raise FetchError("http", str(status))
        data = response.get("body")
        if isinstance(data, str):
            data = json.loads(data)
        if not isinstance(data, dict):
            raise FetchError("proxy_bad_response")
        return data

    if kind == "claude":
        headers = dict(CLAUDE_HEADERS, Authorization="Bearer $TOKEN$")
        data = call(CLAUDE_USAGE_URL, dict(headers, Accept="application/json"))
        # Grants are optional: a failed read must not hide the usage numbers.
        credits = cached_credits(pid, lambda: claude_reset_credits(call(CLAUDE_GRANTS_URL, headers))) \
            or claude_reset_credits({})
        windows = claude_windows(data)
    else:
        headers = dict(CODEX_HEADERS, Authorization="Bearer $TOKEN$")
        account_id = proxy_account_id(account)
        if account_id:
            headers["Chatgpt-Account-Id"] = account_id
        data = call(CODEX_USAGE_URL, headers)
        credits = codex_credits_or_usage(cached_credits(pid, lambda: codex_reset_credits(
            {}, call(CODEX_CREDITS_URL, dict(headers, **CODEX_CREDIT_HEADERS)))), data)
        windows = codex_windows(data)
    plan = data.get("plan_type") or account.get("plan_type")
    return {"plan": CODEX_PLAN_NAMES.get(plan, str(plan).capitalize()) if plan else None,
            "windows": windows, **credits}


def proxy_entries(url, key_path):
    origin = proxy_base(url)
    key = proxy_key(key_path)
    # Separate servers and management identities must never share cached quotas.
    scope = hashlib.sha256((origin + "\0" + key).encode()).hexdigest()
    base = origin + "/v8/management"
    try:
        data = proxy_request(base, key, "/credentials")
    except FetchError as e:
        if e.code != "http" or e.detail != "404":
            raise
        base = origin + "/v0/management"
        data = proxy_request(base, key, "/auth-files")
    if not isinstance(data, dict) or not isinstance(data.get("files"), list):
        raise FetchError("proxy_bad_response")
    entries = []
    for account in data["files"]:
        kind = str(account.get("provider") or account.get("type") or "").lower()
        if kind not in ("claude", "codex") or account.get("disabled"):
            continue
        identity = str(account.get("auth_index", account.get("authIndex")) or account.get("name") or "")
        # A replacement credential in the same slot must not inherit old quotas.
        account_identity = json.dumps([identity, account.get("name"), account.get("email"),
                                       proxy_account_id(account)], ensure_ascii=False)
        pid = "proxy:" + scope + ":" + kind + ":" + hashlib.sha256(account_identity.encode()).hexdigest()
        name = ("Claude" if kind == "claude" else "Codex") + " · •••• (CLI Proxy API)"
        metadata = {"accountLabel": str(account.get("email") or account.get("name") or identity),
                    "accountProvider": "Claude" if kind == "claude" else "Codex"}
        entries.append((pid, name, lambda a=account, p=pid: fetch_proxy_account(base, key, a, p), metadata))
    if not entries:
        raise FetchError("proxy_no_accounts")
    return scope, entries


PANEL_QUOTE = "[\"'`]"


def panel_key(name, value):
    """Regex for `name: "value"` in the minified bundle, any quote style."""
    return re.compile(PANEL_QUOTE + "?" + name + PANEL_QUOTE + r"?\s*:\s*" + PANEL_QUOTE + "(" + value + ")" + PANEL_QUOTE)


# Value patterns double as validation for what is read back from the cache;
# none of them admits CR, LF or anything that could leave api.anthropic.com.
PANEL_VALUES = {
    "claudeAgent": r"claude-cli/[0-9.]{1,20} \([a-z, -]{1,40}\)",
    "anthropicBeta": r"oauth-[0-9-]{1,20}",
    # Only these two parameters, each once; the order may change. Anything
    # else (a dropped or repeated skip_spend) counts as a changed panel.
    "grantsPath": r"/api/oauth/usage\?(?:cedar_ember=1&skip_spend=1|skip_spend=1&cedar_ember=1)",
    "codexAgent": r"codex-tui/[A-Za-z0-9 .;()/_,-]{1,120}",
    "openaiBeta": r"codex-[0-9a-z]{1,10}",
    "originator": r"[A-Za-z][A-Za-z ]{0,39}",
}
PANEL_ANTHROPIC_BETA = panel_key("anthropic-beta", PANEL_VALUES["anthropicBeta"])
PANEL_CLAUDE_AGENT = panel_key("User-Agent", PANEL_VALUES["claudeAgent"])
PANEL_CODEX_AGENT = panel_key("User-Agent", PANEL_VALUES["codexAgent"])
PANEL_TYPE = panel_key("Content-Type", "application/json")
PANEL_OPENAI_BETA = panel_key("OpenAI-Beta", PANEL_VALUES["openaiBeta"])
PANEL_ORIGINATOR = panel_key("Originator", PANEL_VALUES["originator"])
PANEL_GRANTS = re.compile(PANEL_QUOTE + "(" + PANEL_VALUES["grantsPath"] + ")" + PANEL_QUOTE)
# Endpoints the widget calls itself; if the panel stops using one of them the
# requests no longer match the panel and the change is flagged.
PANEL_URLS = (CLAUDE_USAGE_URL, CODEX_USAGE_URL, CODEX_CREDITS_URL)
PANEL_MAX_AGE = 24 * 3600
# A page that was read but did not match is retried sooner than a good one.
PANEL_RETRY = 3600
PANEL_MAX_BYTES = 32 << 20
# Bounds every search around a match, so a hostile page cannot make parsing slow.
PANEL_WINDOW = 512
PANEL_MAX_MATCHES = 20


def panel_object(text, match):
    """The object literal around a match, looked for only within PANEL_WINDOW."""
    start = text.rfind("{", max(0, match.start() - PANEL_WINDOW), match.start())
    end = text.find("}", match.end(), match.end() + PANEL_WINDOW)
    return text[start:end + 1] if start >= 0 and end >= 0 else ""


def panel_values(text, anchor, inner):
    """Values from the object literals that hold anchor, as a set of tuples."""
    found = set()
    for i, match in enumerate(anchor.finditer(text)):
        if i >= PANEL_MAX_MATCHES:
            return set()
        obj = panel_object(text, match)
        values = [r.search(obj) for r in inner]
        if all(values):
            found.add((match[1],) + tuple(v[1] for v in values))
    return found


def unique(values):
    values = set(values)
    return values.pop() if len(values) == 1 else None


def parse_panel(text):
    """Read the request settings out of the management panel bundle.

    Headers come from the object literal that carries them (anthropic-beta for
    Claude, the codex-tui User-Agent for Codex), so other claude-cli strings in
    the bundle do not match. Returns None unless every value is found exactly
    once and every endpoint the widget calls is still in the bundle.
    """
    if not all(("`%s`" % url) in text or ('"%s"' % url) in text for url in PANEL_URLS):
        return None
    claude = unique(panel_values(text, PANEL_ANTHROPIC_BETA, (PANEL_CLAUDE_AGENT, PANEL_TYPE)))
    codex = unique(panel_values(text, PANEL_CODEX_AGENT, (PANEL_TYPE,)))
    grants = unique(m[1] for m in PANEL_GRANTS.finditer(text))
    openai_beta = unique(m[1] for m in PANEL_OPENAI_BETA.finditer(text))
    originator = unique(m[1] for m in PANEL_ORIGINATOR.finditer(text))
    if not (claude and codex and grants and openai_beta and originator):
        return None
    return valid_profile({
        "claudeGrantsUrl": CLAUDE_API + grants,
        "claudeHeaders": {"User-Agent": claude[1], "Content-Type": claude[2], "anthropic-beta": claude[0]},
        "codexHeaders": {"Content-Type": codex[1], "User-Agent": codex[0]},
        "codexCreditHeaders": {"Accept": "application/json", "OpenAI-Beta": openai_beta, "Originator": originator},
    })


def valid_profile(p):
    """p if every value matches what parse_panel can produce, else None."""
    def ok(value, pattern):
        return isinstance(value, str) and re.fullmatch(pattern, value) is not None
    try:
        return p if (
            ok(p["claudeGrantsUrl"][len(CLAUDE_API):], PANEL_VALUES["grantsPath"])
            and p["claudeGrantsUrl"].startswith(CLAUDE_API + "/")
            and p["claudeHeaders"] == {"User-Agent": p["claudeHeaders"]["User-Agent"], "Content-Type": "application/json",
                                       "anthropic-beta": p["claudeHeaders"]["anthropic-beta"]}
            and ok(p["claudeHeaders"]["User-Agent"], PANEL_VALUES["claudeAgent"])
            and ok(p["claudeHeaders"]["anthropic-beta"], PANEL_VALUES["anthropicBeta"])
            and p["codexHeaders"] == {"Content-Type": "application/json", "User-Agent": p["codexHeaders"]["User-Agent"]}
            and ok(p["codexHeaders"]["User-Agent"], PANEL_VALUES["codexAgent"])
            and p["codexCreditHeaders"] == {"Accept": "application/json", "OpenAI-Beta": p["codexCreditHeaders"]["OpenAI-Beta"],
                                            "Originator": p["codexCreditHeaders"]["Originator"]}
            and ok(p["codexCreditHeaders"]["OpenAI-Beta"], PANEL_VALUES["openaiBeta"])
            and ok(p["codexCreditHeaders"]["Originator"], PANEL_VALUES["originator"])
        ) else None
    except (KeyError, TypeError, AttributeError, IndexError):
        return None


def panel_profile(origin):
    """Request settings from the panel at origin, as (profile, changed).

    The bundle is downloaded at most once a day. changed means the page was
    read in full but the values could not be found, so the panel has moved on
    and the last good (or built-in) values are being used.
    """
    try:
        with open(PANEL_PROFILE_FILE) as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    cache = cache if isinstance(cache, dict) else {}
    entry = cache.get(origin) if isinstance(cache.get(origin), dict) else {}
    last = valid_profile(entry.get("profile"))
    changed = entry.get("changed") is True
    checked = entry.get("checkedAt")
    checked = checked if isinstance(checked, (int, float)) and not isinstance(checked, bool) and checked <= time.time() else 0
    if time.time() - checked < (PANEL_RETRY if changed else PANEL_MAX_AGE):
        return last, changed
    try:
        req = urllib.request.Request(origin + "/management.html", headers={"User-Agent": "agents-usage-plasmoid"})
        with OPENER.open(req, timeout=TIMEOUT) as resp:
            body = resp.read(PANEL_MAX_BYTES + 1)
            length = resp.headers.get("Content-Length")
    except urllib.error.HTTPError as e:
        e.close()
        body = None  # e.g. 404 with the control panel disabled
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError):
        body = None
    if body is None or (length and length.isdigit() and int(length) != len(body) and len(body) <= PANEL_MAX_BYTES):
        # An unreachable or cut short page says nothing about the panel's
        # format: keep the flag as it was and try again after PANEL_RETRY.
        wait = PANEL_RETRY if changed else PANEL_MAX_AGE  # the threshold the next run will use
        cache[origin] = {"checkedAt": time.time() - wait + PANEL_RETRY, "profile": last, "changed": changed}
        profile = None
    else:
        profile = parse_panel(body.decode("utf-8", "replace")) if len(body) <= PANEL_MAX_BYTES else None
        changed = profile is None
        cache[origin] = {"checkedAt": time.time(), "profile": profile or last, "changed": changed}
    try:
        os.makedirs(CACHE_DIR, mode=0o700, exist_ok=True)
        write_json_atomic(PANEL_PROFILE_FILE, cache)
    except OSError:
        pass
    return profile or last, changed


def expire_window(w):
    """A cached window whose reset time has passed is known to be unused again."""
    try:
        passed = w.get("resetsAt") and datetime.fromisoformat(w["resetsAt"]).timestamp() < time.time()
    except ValueError:
        passed = False
    return dict(w, usedPercent=0.0, resetsAt=None) if passed else w


def expire_reset_credits(result):
    """Cached reset grants past their end date can no longer be spent.

    Only the earliest end date is cached, so later grants are dropped with it
    until the next successful fetch reports them again.
    """
    try:
        passed = result.get("resetCreditsEndAt") and datetime.fromisoformat(result["resetCreditsEndAt"]).timestamp() < time.time()
    except (TypeError, ValueError):
        passed = False
    return dict(result, resetCredits=None, resetCreditsEndAt=None) if passed else result


def load_cache():
    try:
        with open(CACHE_FILE) as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    return cache if isinstance(cache, dict) else {}


@contextlib.contextmanager
def cache_lock(name):
    """credits_lock, or no lock at all when the cache dir is unusable."""
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(credits_lock(name))
        except OSError:
            pass
        yield


def login_hash(pid):
    """Tells one login of a local source from the next, whose id stays the same.

    None for a proxy account, whose id already contains it, and without a login.
    """
    creds = find_t3_antigravity_creds() if pid == "gemini" else None
    path = {"claude": CLAUDE_CREDS, "codex": CODEX_AUTH, "gemini": GEMINI_CREDS}.get(pid)
    if creds is None and path:
        try:
            with open(path, "rb") as f:
                creds = f.read()
        except OSError:
            pass
    return hashlib.sha256(repr(creds).encode()).hexdigest() if creds else None


def recent_result(pid, login, max_age):
    """The stored result for pid if it is at most max_age seconds old, else None."""
    entry = load_cache().get(pid)
    try:
        age = time.time() - datetime.fromisoformat(entry["fetchedAt"]).timestamp()
        # A window that has reset since then has new numbers to fetch.
        if entry.get("login") == login and 0 <= age <= max_age and all(expire_window(w) is w for w in entry["windows"]):
            return entry
    except (AttributeError, KeyError, TypeError, ValueError):
        pass
    return None


def recent_failure(path, login, started):
    """The error another instance met after this run started, else None."""
    try:
        with open(path) as f:
            last = json.load(f)
        if last["login"] == login and started <= last["failedAt"] <= time.time():
            code, detail = last["error"]
            return code, detail
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def read_account(pid, fn, login):
    """(result, None) with the result stored, or (None, (error code, detail))."""
    try:
        result = dict(fn(), fetchedAt=iso_from_epoch(time.time()), login=login)
    except FetchError as e:
        return None, (e.code, e.detail)
    except ValueError:
        # http.client quotes an invalid header value, i.e. the token, in its message.
        return None, ("bad_credentials", None)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        reason = getattr(e, "reason", e)
        return None, ("network", str(reason))
    except Exception as e:  # never let one provider break the whole popup
        return None, ("unknown", "%s: %s" % (type(e).__name__, e))
    try:
        # Other accounts and widget instances write the same file.
        with cache_lock("limits.lock"):
            write_json_atomic(CACHE_FILE, dict(load_cache(), **{pid: result}))
    except OSError:
        pass  # the read still counts for this run
    return result, None


def read_shared(pid, fn, max_age, started):
    """read_account, or what another widget instance got from it: a result of the
    last max_age seconds, or a failure since this run started."""
    # Held across the read, so an instance that starts at the same moment
    # waits and then finds the answer instead of sending the same requests.
    # One lock per account, so that different ones are read in parallel.
    name = "limits-" + hashlib.sha256(pid.encode()).hexdigest()[:16]
    failure = os.path.join(CACHE_DIR, name + ".failed.json")
    with cache_lock(name + ".lock"):
        # Taken before the read: a login that changes meanwhile is asked again.
        login = login_hash(pid)
        result = recent_result(pid, login, max_age)
        error = None if result else recent_failure(failure, login, started)
        if not result and not error:
            result, error = read_account(pid, fn, login)
            if error:
                try:
                    write_json_atomic(failure, {"failedAt": time.time(), "login": login, "error": error})
                except OSError:
                    pass
        return result, error


def run(entry, max_age=0, started=0):
    pid, name, fn = entry[:3]
    if max_age > 0:
        return pid, name, *read_shared(pid, fn, max_age, started)
    return pid, name, *read_account(pid, fn, login_hash(pid))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-claude", action="store_true")
    parser.add_argument("--no-codex", action="store_true")
    parser.add_argument("--no-gemini", action="store_true")
    parser.add_argument("--proxy-url")
    parser.add_argument("--proxy-key-file", default="")
    parser.add_argument("--max-age", type=float, default=0, metavar="SECONDS",
                        help="reuse an account's stored result up to this old instead of asking again")
    args = parser.parse_args()
    started = time.time()
    panel_changed = False
    entries = [e for e in PROVIDERS if not getattr(args, "no_" + e[0])]
    proxy_error = None
    if args.proxy_url is not None:
        try:
            _, remote = proxy_entries(args.proxy_url, args.proxy_key_file)
            entries.extend(remote)
        except FetchError as e:
            proxy_error = (e.code, e.detail)
        except (urllib.error.URLError, TimeoutError, OSError):
            proxy_error = ("network", "CLI Proxy API")
        except Exception:
            proxy_error = ("proxy_bad_response", None)
    if args.proxy_url is not None and not proxy_error:
        # Only once the key has been accepted, so a bad config makes no extra
        # request, and never fatal: the built-in values are the fallback.
        try:
            profile, panel_changed = panel_profile(proxy_base(args.proxy_url))
        except Exception:
            profile = None
        if profile:
            global CLAUDE_GRANTS_URL, CLAUDE_HEADERS, CODEX_HEADERS, CODEX_CREDIT_HEADERS
            CLAUDE_GRANTS_URL, CLAUDE_HEADERS = profile["claudeGrantsUrl"], profile["claudeHeaders"]
            CODEX_HEADERS, CODEX_CREDIT_HEADERS = profile["codexHeaders"], profile["codexCreditHeaders"]
    with ThreadPoolExecutor(max(1, min(8, len(entries)))) as pool:
        results = list(pool.map(lambda e: run(e, args.max_age, started), entries))
    cache = load_cache()
    account_metadata = {e[0]: e[3] for e in entries if len(e) > 3}

    providers = []
    for pid, name, result, error in results:
        if result is not None:
            providers.append({"id": pid, "name": name, "ok": True, "stale": False, "errorCode": None, "errorDetail": None, **result})
        elif pid in cache:
            cached = dict(expire_reset_credits(cache[pid]), windows=[expire_window(w) for w in cache[pid].get("windows", [])])
            providers.append({"id": pid, "name": name, "ok": False, "stale": True, "errorCode": error[0], "errorDetail": error[1], **cached})
        else:
            providers.append({"id": pid, "name": name, "ok": False, "stale": False, "errorCode": error[0], "errorDetail": error[1], "plan": None, "windows": []})
        providers[-1].pop("login", None)
        # Identity comes from discovery even when the first quota request fails.
        providers[-1].update(account_metadata.get(pid, {}))
        if panel_changed:
            providers[-1]["panelChanged"] = True

    if proxy_error:
        providers.append({"id": "proxy", "name": "CLI Proxy API", "ok": False, "stale": False,
                          "errorCode": proxy_error[0], "errorDetail": proxy_error[1], "plan": None, "windows": []})

    try:
        # Pre-localisation cache file, superseded by limits-v2.json.
        if os.path.exists(os.path.join(CACHE_DIR, "last.json")):
            os.unlink(os.path.join(CACHE_DIR, "last.json"))
    except OSError:
        pass

    # The popup shows this as the time of its numbers, so the oldest live one counts.
    fetched_at = min((p["fetchedAt"] for p in providers if p["ok"]), default=iso_from_epoch(time.time()))
    print(json.dumps({"fetchedAt": fetched_at, "providers": providers}, ensure_ascii=False))


if __name__ == "__main__":
    main()
