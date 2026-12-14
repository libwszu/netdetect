"""Credential-free connectivity checks shared by the GUI, daemon and CLI."""

from enum import Enum, auto
import json
import time

import requests


SRUN_BASE_URL = "http://net.szu.edu.cn"
SRUN_STATUS_URL = "https://net.szu.edu.cn/cgi-bin/rad_user_info"
SRUN_CALLBACK = "jQueryCallback"
CONFIRM_SECONDS = 3
# Ordinary HTTPS resources, not OS connectivity endpoints that may be
# accessible before sign-in. A valid TLS certificate is required on every GET.
PUBLIC_URLS = (
    "https://www.baidu.com/robots.txt",
    "https://www.taobao.com/robots.txt",
    "https://www.zhihu.com/robots.txt",
)


class NetworkStatus(Enum):
    ONLINE = auto()
    SIGN_IN_REQUIRED = auto()
    OFFLINE = auto()


def _session_active(body):
    """Parse SRUN JSON/JSONP. Unknown responses are not evidence of logout."""
    body = body.strip().removesuffix(";").strip()
    if body.startswith(SRUN_CALLBACK + "(") and body.endswith(")"):
        body = body[len(SRUN_CALLBACK) + 1:-1].strip()
    offline_codes = ("not_online_error", "not_online", "ip_not_online_error")
    if body in offline_codes:
        return False
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    if any(data.get(key) in offline_codes for key in ("error", "res", "error_msg")):
        return False
    if (data.get("error") == "ok" or data.get("res") == "ok") and data.get("user_name"):
        return True
    return None


def _get(session, url, **params):
    """Read a small response without following a portal or reusing cached data."""
    params["_"] = time.time_ns() // 1_000_000
    try:
        with session.get(url, params=params, timeout=(3, 3),
                         allow_redirects=False, stream=True) as response:
            location = response.headers.get("Location", "").lower()
            if response.status_code == 511 or (response.is_redirect and "/srun_portal" in location):
                return NetworkStatus.SIGN_IN_REQUIRED
            if response.status_code != 200:
                return None
            raw = bytearray()
            for chunk in response.iter_content(4096):
                raw.extend(chunk)
                if len(raw) > 16384:
                    return None
            body = raw.decode("utf-8-sig", errors="replace").strip()
            if "/srun_portal" in body.lower() and "<" in body:
                return NetworkStatus.SIGN_IN_REQUIRED
            return body
    except requests.RequestException:
        return None


def _valid_robots(body):
    if not body or "<" in body:
        return False
    lines = body.lower().splitlines()
    return (any(line.startswith("user-agent:") for line in lines)
            and any(line.startswith(("allow:", "disallow:")) for line in lines))


def probe_network():
    with requests.Session() as session:
        session.trust_env = False
        session.headers.update({"Cache-Control": "no-cache, no-store", "Pragma": "no-cache"})
        info = _get(session, SRUN_STATUS_URL, callback=SRUN_CALLBACK)
        if info is NetworkStatus.SIGN_IN_REQUIRED:
            return info
        active = _session_active(info) if info else None
        if active is False:
            return NetworkStatus.SIGN_IN_REQUIRED

        # If SRUN is unavailable, one allowlisted site cannot establish access.
        needed = 1 if active else 2
        for index, url in enumerate(PUBLIC_URLS):
            body = _get(session, url)
            if body is NetworkStatus.SIGN_IN_REQUIRED:
                return body
            if _valid_robots(body):
                needed -= 1
                if needed == 0:
                    return NetworkStatus.ONLINE
            if len(PUBLIC_URLS) - index - 1 < needed:
                break
        return NetworkStatus.OFFLINE


def check_network():
    """Boolean check for callers verifying connectivity after sign-in."""
    return probe_network() is NetworkStatus.ONLINE


def should_reconnect(status, failures, cfg):
    return (cfg.get("auto_login_enabled", True)
            and (status is NetworkStatus.SIGN_IN_REQUIRED
                 or (status is NetworkStatus.OFFLINE and failures >= 2)))


def next_check_delay(interval, status, failures, cfg):
    if (status is NetworkStatus.OFFLINE and failures == 1
            and cfg.get("auto_login_enabled", True) and cfg.get("username") and cfg.get("password")):
        return min(CONFIRM_SECONDS, interval)
    return interval
