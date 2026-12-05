"""Score jobs against the candidate profile with Groq (OpenAI-compatible API).

Jobs are scored in small batches to stay inside Groq's free-tier token limits.
If the key is missing or quota runs out, score_batch returns None and the jobs
stay in the pending queue for the next run.
"""
from __future__ import annotations

import json
import os
import re
import time
from collections import deque

from .models import Job

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

SYSTEM = """You screen job postings in India for ONE candidate and decide if it is worth her time to apply.

Candidate: Software Test Engineer with about 5 years of experience (manual + Playwright automation, API testing with
Postman, SQL validation), based in Bengaluru, looking for QA roles at GCCs and product companies in Bengaluru.
Postings asking 2-7 years are realistic: do NOT lower the score for those. Lower the score by about 10 when 8+ years
is clearly required. Senior QA / SDET / QA Lead (individual contributor) titles are fine.

What counts as a fit:
- Core fit: QA engineer, software test engineer, SDET, QA/test automation engineer, quality engineer (software),
  API test engineer, test analyst, performance tester, QA lead without people management.
- Weak fit (score 40-55): roles where testing is a small part, pure manual roles at very low-paying vendors,
  QA manager roles with people management.
- Poor fit (below 40): manufacturing / pharma / GMP quality, call-centre or process "quality analyst",
  hardware / silicon validation, development-only roles, sales, anything not in Bengaluru.

Scoring (0-100), judged as "should she apply?":
- 80-100: yes, strong fit
- 65-79: yes, worth applying
- 50-64: stretch; apply only if interested
- 0-49: skip

Also estimate pay for a candidate with ~5 years of QA experience in this role at this company:
- pay_tier "high": likely >= 18 LPA (top product companies, top bank GCCs, well-funded startups)
- pay_tier "medium": ~10-18 LPA
- pay_tier "low": < 10 LPA (IT services / vendor roles)
If the posting states a salary, use it.

Reply with JSON only:
{"results":[{"id":"<id>","score":<int>,"pay_tier":"high|medium|low","est_ctc_lpa":"<e.g. 14-20>","reason":"<max 18 words>"}]}"""


def _job_block(i: int, job: Job, max_chars: int) -> str:
    desc = (job.description or "").strip()[:max_chars]
    exp = f"Experience asked: {job.exp} years\n" if job.exp else ""
    return (f"### id: {i}\nCompany: {job.company}\nTitle: {job.title}\n"
            f"Location: {job.location}\n{exp}Description: {desc or '(not available)'}")


class Scorer:
    def __init__(self, settings: dict, profile: str):
        cfg = settings.get("llm", {})
        self.api_key = os.environ.get("GROQ_API_KEY", "").strip()
        self.models = [cfg.get("model", "openai/gpt-oss-120b")] + list(cfg.get("fallback_models", []))
        self.desc_chars = int(cfg.get("description_chars", 1500))
        self.profile = profile
        self.exhausted: set[str] = set()
        self.calls = 0
        self.tokens = 0
        self.waited = 0.0
        # Groq free tier limits tokens per MINUTE (8K for gpt-oss-120b). Keep a rolling 60 s window of
        # what we have used and wait before a call that would go over the budget.
        self.tpm = int(cfg.get("tokens_per_minute", 7000))
        self.window: deque[tuple[float, int]] = deque()
        self.reset_at = 0.0  # earliest time Groq says token capacity is back (from response headers)

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def score_batch(self, jobs: list[Job]) -> dict[int, dict] | None:
        if not self.enabled:
            return None
        user = (f"CANDIDATE PROFILE\n{self.profile}\n\nJOBS\n"
                + "\n\n".join(_job_block(i, j, self.desc_chars) for i, j in enumerate(jobs)))
        for model in self.models:
            if model in self.exhausted:
                continue
            result = self._call(model, user)
            if result is not None:
                out = {}
                for item in result.get("results", []):
                    try:
                        idx = int(item.get("id"))
                    except (TypeError, ValueError):
                        continue
                    if 0 <= idx < len(jobs) and jobs[idx].exp:
                        item["reason"] = f"🧭 {jobs[idx].exp} yrs asked · " + str(item.get("reason", ""))
                    out[idx] = item
                return out
        return None

    @staticmethod
    def _duration(v: str | None) -> float:
        """Parse Groq reset headers like '7.66s', '2m59.56s', '120ms'."""
        if not v:
            return 0.0
        total = 0.0
        for num, unit in re.findall(r"([\d.]+)(ms|h|m|s)", v):
            total += float(num) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[unit]
        return total

    def _wait_for_budget(self, est: int) -> None:
        while True:
            now = time.time()
            while self.window and now - self.window[0][0] >= 60:
                self.window.popleft()
            used = sum(t for _, t in self.window)
            wait = 0.0
            if used + est > self.tpm and self.window:
                wait = 60 - (now - self.window[0][0]) + 0.5   # until the oldest call leaves the window
            wait = max(wait, self.reset_at - now)
            if wait <= 0:
                return
            print(f"  groq: pacing {wait:.0f}s to stay under {self.tpm} tokens/min")
            self.waited += wait
            time.sleep(wait)

    def _record(self, tokens: int, r) -> None:
        self.window.append((time.time(), tokens))
        try:
            remaining = int(r.headers.get("x-ratelimit-remaining-tokens", "-1"))
        except ValueError:
            remaining = -1
        if 0 <= remaining < 3500:  # less than one batch left this minute: wait for Groq's reset
            self.reset_at = time.time() + self._duration(r.headers.get("x-ratelimit-reset-tokens"))

    def _call(self, model: str, user: str) -> dict | None:
        body = {
            "model": model,
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}],
            "temperature": 0.2,
            "max_completion_tokens": 1500,
            "response_format": {"type": "json_object"},
        }
        if "gpt-oss" in model:
            body["reasoning_effort"] = "low"
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        import requests  # local import keeps http module simple

        est = (len(SYSTEM) + len(user)) // 4 + 900  # prompt estimate + room for the answer
        for attempt in range(4):
            self._wait_for_budget(est)
            try:
                r = requests.post(GROQ_URL, json=body, headers=headers, timeout=90)
            except requests.RequestException as e:
                print(f"  groq network error: {e}")
                time.sleep(5)
                continue
            if r.status_code == 429:
                wait = float(r.headers.get("retry-after", "20") or 20)
                if wait > 90:  # daily quota gone for this model
                    print(f"  groq: {model} quota exhausted (retry-after {wait:.0f}s)")
                    self.exhausted.add(model)
                    return None
                self.reset_at = time.time() + wait + 1  # per-minute limit hit: wait as Groq asks
                continue
            if r.status_code == 400 and "response_format" in body:
                body.pop("response_format")  # model may not support JSON mode
                continue
            if not r.ok:
                print(f"  groq error {r.status_code}: {r.text[:200]}")
                if r.status_code in (401, 403, 404):
                    self.exhausted.add(model)
                    return None
                time.sleep(5)
                continue
            data = r.json()
            used = (data.get("usage") or {}).get("total_tokens", 0) or est
            self.calls += 1
            self.tokens += used
            self._record(used, r)
            text = (data["choices"][0]["message"].get("content") or "").strip()
            m = re.search(r"\{.*\}", text, re.S)
            if not m:
                continue
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                continue
        return None
