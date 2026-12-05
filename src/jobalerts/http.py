from __future__ import annotations

import time

import requests

# Complete, current browser-style headers. Since 16 Nov 2026 Cloudflare in front of Workday answers
# 429 to requests with partial/outdated browser headers (diagnosed with jobalerts.probe).
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Accept-Language": "en-US",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
}

_session = requests.Session()
_session.headers.update(HEADERS)


def get(url: str, params: dict | None = None, timeout: int = 30, retries: int = 2,
        headers: dict | None = None, sess: requests.Session | None = None) -> requests.Response:
    return _request("GET", url, params=params, timeout=timeout, retries=retries, headers=headers, sess=sess)


def post(url: str, json: dict, timeout: int = 30, retries: int = 2, headers: dict | None = None,
         sess: requests.Session | None = None) -> requests.Response:
    return _request("POST", url, json=json, timeout=timeout, retries=retries, headers=headers, sess=sess)


def new_session() -> requests.Session:
    """A fresh connection with no cookies (Cloudflare flags are stored in cookies)."""
    s = requests.Session()
    s.headers.update(HEADERS)
    return s


def _request(method: str, url: str, retries: int, sess: requests.Session | None = None, **kw) -> requests.Response:
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            r = (sess or _session).request(method, url, **kw)
            if r.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                try:
                    wait = float(r.headers.get("Retry-After") or 0)
                except ValueError:
                    wait = 0
                time.sleep(min(max(wait, 3 * (attempt + 1)), 20))  # slow down as the server asks
                continue
            return r
        except requests.RequestException as e:  # network hiccup
            last_exc = e
            time.sleep(2 * (attempt + 1))
    raise last_exc or RuntimeError(f"request failed: {url}")


def session() -> requests.Session:
    return _session
