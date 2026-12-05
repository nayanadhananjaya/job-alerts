"""Find a company's public job board on Greenhouse / Lever / Ashby / SmartRecruiters from its name."""
from __future__ import annotations

import re
import time

from . import http

STOP_WORDS = {"india", "technologies", "technology", "tech", "labs", "inc", "ltd", "limited",
              "pvt", "private", "global", "solutions", "services", "the", "co", "company", "group"}


def slug_candidates(name: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", name.lower())
    core = [w for w in words if w not in STOP_WORDS] or words
    cands = [
        "".join(words), "-".join(words),
        "".join(core), "-".join(core),
        core[0] if core else "",
        "".join(core) + "india", "".join(core) + "-india",
        "".join(core) + "careers", "".join(core) + "jobs",
    ]
    out = []
    for c in cands:
        if c and c not in out:
            out.append(c)
    return out


def _status(method, url, **kw) -> tuple[int, object]:
    """GET with patience for rate limits. Returns (status, json-or-None)."""
    for attempt in range(4):
        r = method(url, retries=0, **kw)
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(3 * (attempt + 1))
            continue
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, None
    return r.status_code, None


def _greenhouse(slug: str) -> tuple[bool, str]:
    code, data = _status(http.get, f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
    return code == 200 and isinstance(data, dict) and "jobs" in data, f"gh:{code}"


def _lever(slug: str) -> tuple[bool, str]:
    codes = []
    for host in ("api.lever.co", "api.eu.lever.co"):
        code, data = _status(http.get, f"https://{host}/v0/postings/{slug}", params={"mode": "json", "limit": 1})
        codes.append(str(code))
        if code == 200 and isinstance(data, list):
            return True, f"lever:{code}"
    return False, "lever:" + "/".join(codes)


def _ashby(slug: str) -> tuple[bool, str]:
    code, data = _status(http.get, f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    return code == 200 and isinstance(data, dict) and "jobs" in data, f"ashby:{code}"


def _smartrecruiters(slug: str) -> tuple[bool, str]:
    code, data = _status(http.get, f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                         params={"limit": 1})
    ok = code == 200 and isinstance(data, dict) and data.get("totalFound", 0) > 0
    return ok, f"sr:{code}"


CHECKS = [("greenhouse", _greenhouse), ("lever", _lever), ("ashby", _ashby), ("smartrecruiters", _smartrecruiters)]


def detect(name: str) -> tuple[tuple[str, str] | None, str]:
    """Returns ((ats, slug) or None, trace of what was tried)."""
    trace = []
    for slug in slug_candidates(name)[:5]:
        codes = []
        for ats, check in CHECKS:
            try:
                ok, info = check(slug)
            except Exception as e:
                ok, info = False, f"{ats}:{type(e).__name__}"
            codes.append(info)
            if ok:
                return (ats, slug), ""
        trace.append(f"{slug}[{' '.join(codes)}]")
    return None, "; ".join(trace)
