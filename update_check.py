"""update_check.py — tell admins when a newer ChatPSA release is on GitHub.

Asks GitHub for the latest release of the configured repository (setting
update_repo, default HealthITAU/ChatPSA) and compares its tag with the
running version from changelog.json. The answer is cached per process for
24 hours (1 hour after a failure), so GitHub is asked about once a day per
worker. Only ever reports; it never downloads or installs anything.

Turned off with the update_check setting, since it is the only part of the
app that contacts GitHub.
"""
import logging
import re
import threading
import time

import requests

from settings import get_setting

log = logging.getLogger("chatpsa.update_check")

CHECK_INTERVAL_S = 24 * 3600
RETRY_AFTER_FAILURE_S = 3600
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

_state = {"key": None, "result": None, "expires": float("-inf")}
_lock = threading.Lock()


def parse_version(text):
    """'v1.2', '1.2.3', 'v1.10-beta' -> (1, 2), (1, 2, 3), (1, 10). None if no number."""
    m = re.match(r"^\s*v?(\d+(?:\.\d+)*)", text or "")
    return tuple(int(part) for part in m.group(1).split(".")) if m else None


def is_newer(latest, current):
    """True if version string `latest` is newer than `current` (1.2 == 1.2.0)."""
    a, b = parse_version(latest), parse_version(current)
    if a is None or b is None:
        return False
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) > b + (0,) * (width - len(b))


def enabled():
    return (get_setting("update_check", "true") or "").strip().lower() not in ("false", "0", "no", "off")


def _fetch_latest(repo):
    resp = requests.get(f"https://api.github.com/repos/{repo}/releases/latest",
                        headers={"Accept": "application/vnd.github+json",
                                 "User-Agent": "ChatPSA-update-check"},
                        timeout=5)
    resp.raise_for_status()
    data = resp.json()
    url = data.get("html_url") or ""
    return {"latest": data.get("tag_name") or "",
            # Only ever link to GitHub: the URL is shown to admins as a link.
            "url": url if url.startswith("https://github.com/") else f"https://github.com/{repo}/releases"}


def check_for_update(current_version):
    """Return {enabled, current, latest, url, available[, error]}."""
    if not enabled():
        return {"enabled": False, "current": current_version, "latest": None,
                "url": None, "available": False}
    repo = (get_setting("update_repo", "HealthITAU/ChatPSA") or "").strip()
    if not _REPO_RE.match(repo):
        return {"enabled": True, "current": current_version, "latest": None, "url": None,
                "available": False, "error": f"Update repository {repo!r} is not in owner/name form"}

    key = (repo, current_version)
    now = time.monotonic()
    with _lock:
        if _state["key"] == key and now < _state["expires"]:
            return _state["result"]

    try:
        found = _fetch_latest(repo)
        result = {"enabled": True, "current": current_version, **found,
                  "available": is_newer(found["latest"], current_version)}
        ttl = CHECK_INTERVAL_S
    except Exception as e:
        log.info("Update check against %s failed: %s", repo, e)
        result = {"enabled": True, "current": current_version, "latest": None, "url": None,
                  "available": False, "error": "Could not reach GitHub"}
        ttl = RETRY_AFTER_FAILURE_S

    with _lock:
        _state.update(key=key, result=result, expires=time.monotonic() + ttl)
    return result


def clear_cache():
    with _lock:
        _state.update(key=None, result=None, expires=float("-inf"))
