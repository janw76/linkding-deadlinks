#!/usr/bin/env python3
"""Tag dead links in a Linkding bookmark collection.

One run walks every bookmark (active and archived) of the user behind the API
token, checks each link once, and adds or removes three tags: "dead" (the link
is gone), "login-wall" (the site answers 401) and "bot-blocked" (the site
otherwise refuses automated visitors).
See README.md for the rules. Standard library only.
"""

import argparse
import http.client
import json
import math
import os
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

# The outcome names DEAD, BLOCKED and LOGIN double as the keys of the
# per-bookmark counts and of the tag tables.
ALIVE, DEAD, BLOCKED, LOGIN, INCONCLUSIVE = (
    "alive", "dead", "blocked", "login", "inconclusive")
LOGIN_STATUSES = (401,)
BLOCKED_STATUSES = (403, 429)

DEFAULT_STATE_FILE = "~/.local/state/linkding-deadlinks/state.json"
DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; linkding-deadlinks)"


class ConfigError(Exception):
    pass


class ApiError(Exception):
    pass


class _HttpOnlyRedirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but only to http(s) URLs."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme.lower() not in ("http", "https"):
            return None  # surfaces as an HTTPError with the 3xx code
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Never follow redirects (keeps the API token on the Linkding host)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


LINK_OPENER = urllib.request.build_opener(_HttpOnlyRedirects)
API_OPENER = urllib.request.build_opener(_NoRedirects)


# --- link checking -----------------------------------------------------------


def _ascii_url(url):
    """Percent-encode non-ASCII characters in path and query."""
    parts = urllib.parse.urlsplit(url)
    safe = "%/:=&?~#+!$,;'@()*[]"
    return urllib.parse.urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            urllib.parse.quote(parts.path, safe=safe),
            urllib.parse.quote(parts.query, safe=safe),
            "",
        )
    )


def check_link(url, timeout, user_agent):
    """Return (ALIVE | DEAD | BLOCKED | LOGIN | INCONCLUSIVE, reason)."""
    try:
        request = urllib.request.Request(
            _ascii_url(url), headers={"User-Agent": user_agent}
        )
        with LINK_OPENER.open(request, timeout=timeout) as response:
            status = response.status  # body is not read
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code in (404, 410):
            return DEAD, str(exc.code)
        if exc.code in LOGIN_STATUSES:
            return LOGIN, str(exc.code)
        if exc.code in BLOCKED_STATUSES:
            return BLOCKED, str(exc.code)
        return INCONCLUSIVE, str(exc.code)
    except Exception as exc:  # anything else is inconclusive unless listed below
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        if isinstance(reason, socket.gaierror) and reason.errno == socket.EAI_NONAME:
            return DEAD, "dns"
        if isinstance(reason, ConnectionRefusedError):
            return DEAD, "refused"
        return INCONCLUSIVE, type(reason).__name__
    if 200 <= status < 300:
        return ALIVE, str(status)
    return INCONCLUSIVE, str(status)


def checkable(url):
    """True for a parseable http(s) URL with a host."""
    try:
        parts = urllib.parse.urlsplit(url)
        parts.port  # raises ValueError for an unparseable or out-of-range port
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        return False


# --- Linkding API ------------------------------------------------------------


def _api_request(token, url, method="GET", body=None, timeout=60):
    data = None
    headers = {"Authorization": "Token " + token, "Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with API_OPENER.open(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as exc:
        exc.close()
        raise ApiError("%s %s: HTTP %d" % (method, url, exc.code))
    except (urllib.error.URLError, OSError, ValueError,
            http.client.HTTPException) as exc:
        raise ApiError("%s %s: %s" % (method, url, getattr(exc, "reason", exc)))


def _valid_item(item):
    return (isinstance(item, dict)
            and type(item.get("id")) is int
            and isinstance(item.get("url"), str)
            and isinstance(item.get("tag_names"), list)
            and all(isinstance(t, str) for t in item["tag_names"]))


def list_bookmarks(base_url, token):
    """All active and archived bookmarks; raises ApiError on any failure."""
    found = {}
    for path in ("/api/bookmarks/", "/api/bookmarks/archived/"):
        offset = 0
        seen = set()  # ids seen in this listing only
        while True:
            # Every page URL is built on base_url; the "next" URL in a response
            # is never requested (it could name another host or scheme and the
            # token would go along).
            url = "%s%s?limit=100&offset=%d" % (base_url, path, offset)
            page = _api_request(token, url)
            if not isinstance(page, dict) or not isinstance(page.get("results"), list):
                raise ApiError("GET %s: unexpected response" % url)
            for item in page["results"]:
                if not _valid_item(item):
                    raise ApiError("GET %s: unexpected response" % url)
            fresh = [i for i in page["results"] if i["id"] not in seen]
            for item in page["results"]:
                seen.add(item["id"])
                found[item["id"]] = item
            offset += len(page["results"])
            if not page.get("next"):
                break  # the only normal end of a listing
            if not fresh:
                # More pages promised but nothing new (an empty page
                # included): the list is not trustworthy (offset ignored, or
                # the list shifted).
                raise ApiError("GET %s: page brought no new bookmark but "
                               "claims more pages" % url)
    return list(found.values())


def set_tags(base_url, token, bookmark_id, tag_names):
    _api_request(
        token,
        "%s/api/bookmarks/%d/" % (base_url, bookmark_id),
        method="PATCH",
        body={"tag_names": tag_names},
    )


# --- state -------------------------------------------------------------------


def load_state(path):
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
        if not isinstance(raw, dict):
            raise ValueError("not an object")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        print("warning: ignoring unreadable state file %s: %s" % (path, exc),
              file=sys.stderr)
        return {}
    state = {}
    for key, entry in raw.items():
        # Entries in any other shape are treated as absent.
        if (isinstance(entry, dict) and isinstance(entry.get("url"), str)
                and all(type(entry.get(n)) is int and entry[n] >= 0
                        for n in (DEAD, BLOCKED, LOGIN))):
            state[str(key)] = {"url": entry["url"], "dead": entry["dead"],
                               "blocked": entry["blocked"],
                               "login": entry["login"]}
    return state


def save_state(path, state):
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=1, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --- configuration -----------------------------------------------------------


def read_config(env):
    base_url = env.get("LINKDING_URL", "").strip().rstrip("/")
    token = env.get("LINKDING_TOKEN", "").strip()
    if not base_url:
        raise ConfigError("LINKDING_URL is not set")
    if not token:
        raise ConfigError("LINKDING_TOKEN is not set")
    if urllib.parse.urlsplit(base_url).scheme not in ("http", "https"):
        raise ConfigError("LINKDING_URL must start with http:// or https://")

    def number(name, default, cast, minimum):
        text = env.get(name, "").strip()
        try:
            value = cast(text) if text else default
            if not math.isfinite(value):
                raise ValueError(text)
        except (ValueError, OverflowError):
            raise ConfigError("%s must be a finite number, got %r" % (name, text))
        if value < minimum:
            raise ConfigError("%s must be at least %s" % (name, minimum))
        return value

    def tag(name, default):
        value = env.get(name, default)
        if not value or any(c.isspace() for c in value):
            raise ConfigError("%s must not be empty or contain whitespace" % name)
        return value

    dead_tag = tag("DEAD_TAG", "dead")
    blocked_tag = tag("BLOCKED_TAG", "bot-blocked")
    login_tag = tag("LOGIN_TAG", "login-wall")
    if len({dead_tag.lower(), blocked_tag.lower(), login_tag.lower()}) < 3:
        raise ConfigError("DEAD_TAG, BLOCKED_TAG and LOGIN_TAG must differ")

    return {
        "base_url": base_url,
        "token": token,
        "dead_tag": dead_tag,
        "blocked_tag": blocked_tag,
        "login_tag": login_tag,
        "fails": number("FAILS_BEFORE_TAG", 3, int, 1),
        "delay": number("CHECK_DELAY", 0.5, float, 0),
        "timeout": number("CHECK_TIMEOUT", 20, float, 0.001),
        "user_agent": env.get("USER_AGENT", "").strip() or DEFAULT_USER_AGENT,
        "state_file": os.path.expanduser(env.get("STATE_FILE", "").strip()
                                         or DEFAULT_STATE_FILE),
    }


# --- the run -----------------------------------------------------------------


def run(cfg, dry_run):
    """Returns the exit code."""
    base_url, token = cfg["base_url"], cfg["token"]
    tag_names = {DEAD: cfg["dead_tag"], BLOCKED: cfg["blocked_tag"],
                 LOGIN: cfg["login_tag"]}
    try:
        bookmarks = list_bookmarks(base_url, token)
    except ApiError as exc:
        print("error: cannot list bookmarks: %s" % exc, file=sys.stderr)
        return 1

    old_state = load_state(cfg["state_file"])
    new_state = {}
    counts = dict(checked=0, failing=0, inconclusive=0, skipped=0)
    added = {kind: 0 for kind in tag_names}
    removed = {kind: 0 for kind in tag_names}
    patch_failed = False
    prefix = "[dry-run] " if dry_run else ""
    first_check = True

    for bookmark in bookmarks:
        key = str(bookmark["id"])
        url = bookmark.get("url") or ""
        previous = old_state.get(key)
        if not checkable(url):
            counts["skipped"] += 1
            if previous:
                new_state[key] = previous
            continue

        tags = list(bookmark.get("tag_names") or [])
        carried = {kind: any(t.lower() == name.lower() for t in tags)
                   for kind, name in tag_names.items()}
        same_url = bool(previous) and previous["url"] == url
        n = {kind: previous[kind] if same_url else 0 for kind in tag_names}

        if not first_check and cfg["delay"] > 0:
            time.sleep(cfg["delay"])
        first_check = False
        outcome, reason = check_link(url, cfg["timeout"], cfg["user_agent"])
        counts["checked"] += 1

        # Planned tag changes: kinds to add and to remove.
        add, remove = [], []
        if outcome == ALIVE:
            n = dict.fromkeys(n, 0)
            remove = [k for k in tag_names if carried[k]]
        elif outcome == DEAD:
            n[DEAD] += 1
            n[BLOCKED] = n[LOGIN] = 0
            remove = [k for k in (BLOCKED, LOGIN) if carried[k]]
            if n[DEAD] >= cfg["fails"] and not carried[DEAD]:
                add.append(DEAD)
        elif outcome in (BLOCKED, LOGIN):
            other = LOGIN if outcome == BLOCKED else BLOCKED
            n[outcome] += 1
            n[other] = 0
            if n[outcome] >= cfg["fails"]:
                n[DEAD] = 0
                remove = [k for k in tag_names
                          if k != outcome and carried[k]]
                if not carried[outcome]:
                    add.append(outcome)

        if add or remove:
            gone = {tag_names[k].lower() for k in remove}
            new_tags = [t for t in tags if t.lower() not in gone]
            new_tags += [tag_names[k] for k in add]
            if not dry_run:
                try:
                    set_tags(base_url, token, bookmark["id"], new_tags)
                except ApiError as exc:
                    print("error: cannot update bookmark %s: %s" % (key, exc),
                          file=sys.stderr)
                    patch_failed = True
                    if previous:  # keep the old entry so the next run retries
                        new_state[key] = previous
                    continue
        if outcome == INCONCLUSIVE:
            counts["inconclusive"] += 1
        elif outcome in (DEAD, BLOCKED, LOGIN) and not add:
            counts["failing"] += 1
        for kind in remove + add:
            adding = kind in add
            (added if adding else removed)[kind] += 1
            print("%s%s %s: %s %s (%s)" % (
                prefix, "tagged" if adding else "cleared",
                key, url, tag_names[kind], reason))
        new_state[key] = dict(n, url=url)

    if not dry_run:
        try:
            save_state(cfg["state_file"], new_state)
        except OSError as exc:
            print("error: cannot write state file: %s" % exc, file=sys.stderr)
            patch_failed = True

    print("checked=%d dead=+%d/-%d blocked=+%d/-%d login=+%d/-%d "
          "failing=%d inconclusive=%d skipped=%d" % (
              counts["checked"], added[DEAD], removed[DEAD],
              added[BLOCKED], removed[BLOCKED], added[LOGIN], removed[LOGIN],
              counts["failing"], counts["inconclusive"], counts["skipped"]))
    return 1 if patch_failed else 0


def main(argv=None, env=None):
    parser = argparse.ArgumentParser(
        description="Tag dead links among your Linkding bookmarks.")
    parser.add_argument("--dry-run", action="store_true",
                        help="check and print what would change; write nothing")
    args = parser.parse_args(argv)
    try:
        cfg = read_config(os.environ if env is None else env)
    except ConfigError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    # ponytail: no "too many failures at once" guard. A broken network is
    # harmless because unreachable-network errors, timeouts and temporary DNS
    # failures are inconclusive. Two cases still count every link as dead: a
    # resolver that wrongly says "no such name" for all hosts, and a host
    # firewall that rejects outbound connections (all "refused"). The fail
    # count and the self-healing tag soften this. Upgrade path: a "too many
    # dead in one run" guard.
    try:
        return run(cfg, args.dry_run)
    except KeyboardInterrupt:
        print("interrupted; state not written", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
