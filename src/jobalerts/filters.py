"""Cheap keyword filters applied before any LLM call."""
from __future__ import annotations

import re
from datetime import datetime, timezone

from .models import Job


_YRS = r"(?:years?|yrs?)(?:\'s)?"
_RANGE = r"(\d{1,2})\s*(?:\+|plus)?\s*(?:(?:-|–|—|to)\s*(\d{1,2})\s*)?\+?\s*"
EXP_RX = [
    # "3-5 years of experience", "5+ yrs relevant exp"
    re.compile(_RANGE + _YRS + r"\b[^.;\n]{0,40}?\b(?:experience|exp)\b", re.I),
    # "Experience: 5-7 yrs", "minimum experience of 4 years"
    re.compile(r"\b(?:experience|exp)\b[^.;\n\d]{0,25}?" + _RANGE + _YRS + r"\b", re.I),
]


def required_years(text: str) -> tuple[int, int | None] | None:
    """Smallest experience requirement mentioned in a posting, as (min, max).

    Takes the LOWEST number found so "1-3 years ... 5+ years preferred" counts as 1:
    we would rather show a borderline job than hide a good one.
    """
    found = []
    for rx in EXP_RX:
        for m in rx.finditer(text or ""):
            lo = int(m.group(1))
            hi = int(m.group(2)) if m.group(2) else None
            if 0 <= lo <= 20 and (hi is None or lo <= hi <= 25):
                found.append((lo, hi))
    if not found:
        return None
    return min(found, key=lambda t: t[0])


def posted_age_days(posted) -> float | None:
    """Age in days from whatever the ATS gives us; None if unknown."""
    if posted in (None, ""):
        return None
    p = str(posted).strip()
    now = datetime.now(timezone.utc)
    if p.isdigit():  # Lever: epoch milliseconds
        return (now.timestamp() - int(p) / 1000) / 86400
    m = re.search(r"(?i)posted\s+(today|yesterday|(\d+)\+?\s+days?\s+ago)", p)  # Workday text
    if m:
        if m.group(1).lower() == "today":
            return 0
        if m.group(1).lower() == "yesterday":
            return 1
        return float(m.group(2))
    try:  # ISO dates (Greenhouse, Ashby, Oracle, SmartRecruiters)
        dt = datetime.fromisoformat(p.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (now - dt).total_seconds() / 86400
    except ValueError:
        return None


def _rx(terms: list[str]) -> re.Pattern | None:
    terms = [t.strip() for t in terms if t and t.strip()]
    if not terms:
        return None
    alts = "|".join(re.escape(t).replace(r"\ ", r"[\s\-/]*") for t in sorted(terms, key=len, reverse=True))
    return re.compile(rf"(?<![a-z0-9])(?:{alts})(?![a-z0-9])", re.I)


class Filters:
    def __init__(self, settings: dict):
        roles = settings.get("roles", {})
        locs = settings.get("locations", {})
        self.include = _rx(roles.get("include", []))
        self.exclude = _rx(roles.get("exclude", []))
        self.allow = _rx(roles.get("allow_despite_exclude", []))
        self.generic = _rx(roles.get("generic_titles", []))
        self.signals = [_rx([t]) for t in roles.get("description_signals", []) if t]
        self.min_signals = int(roles.get("min_description_signals", 2))
        self.preferred = _rx(locs.get("preferred", []))
        self.india = _rx(locs.get("india", []))
        self.allow_remote = bool(locs.get("allow_remote", True))
        self.remote = _rx(["remote", "work from home", "wfh", "anywhere"])
        self.max_age = settings.get("max_job_age_days")
        self.max_years = settings.get("max_required_years")  # hide jobs asking for more than this

    def _strip_allowed(self, title: str) -> str:
        """Remove phrases like 'Assistant Manager' before checking exclusions."""
        return self.allow.sub(" ", title) if self.allow else title

    def title_ok(self, title: str) -> bool:
        if not self.include or not self.include.search(title):
            return False
        return not (self.exclude and self.exclude.search(self._strip_allowed(title)))

    def generic_ok(self, title: str) -> bool:
        """Vague titles (Associate, Specialist, Service Analyst-type) that need a look at the description."""
        if not self.generic or not self.generic.search(title):
            return False
        return not (self.exclude and self.exclude.search(self._strip_allowed(title)))

    def description_ok(self, description: str) -> bool:
        d = description or ""
        return sum(1 for rx in self.signals if rx and rx.search(d)) >= self.min_signals

    def finalize(self, job: Job) -> bool:
        """Final checks once the full description is known."""
        req = required_years(job.title + " . " + (job.description or ""))
        if req:
            lo, hi = req
            job.exp = f"{lo}-{hi}" if hi else f"{lo}+"
            if self.max_years is not None and lo > int(self.max_years):
                return False  # e.g. "5-7 years" for a ~1.5-year profile
        if job.match != "maybe":
            return True
        if job.description and self.description_ok(job.description):
            job.match = "description"
            return True
        return False

    def location_tier(self, location: str) -> str | None:
        """'preferred' (Bengaluru), 'other' (rest of India / remote), or None (outside India)."""
        loc = location or ""
        if self.preferred and self.preferred.search(loc):
            return "preferred"
        if self.india and self.india.search(loc):
            return "other"
        if self.allow_remote and self.remote.search(loc):
            # accept plain "Remote" / "Remote - Worldwide", but not "Remote - US"
            rest = self.remote.sub(" ", loc)
            rest = re.sub(r"(?i)\b(global|worldwide|apac|asia|first|friendly|hybrid|in)\b", " ", rest)
            if not re.sub(r"[^a-zA-Z]", "", rest):
                return "other"
        return None

    def recent(self, job: Job) -> bool:
        if not self.max_age:
            return True
        age = posted_age_days(job.posted)
        return age is None or age <= float(self.max_age)

    def apply(self, job: Job) -> bool:
        """Cheap first pass. Generic titles pass as 'maybe' until the description is checked."""
        if not self.recent(job):
            return False
        if self.title_ok(job.title):
            job.match = "title"
        elif self.generic_ok(job.title):
            job.match = "maybe"
            if job.description:  # Greenhouse / Lever / Ashby give it up front
                if not self.description_ok(job.description):
                    return False
                job.match = "description"
        else:
            return False
        tier = self.location_tier(job.location)
        if tier is None:
            return False
        job.tier = tier
        return True
