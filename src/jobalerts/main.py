"""Entry point: python -m jobalerts"""
from __future__ import annotations

import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from . import ats, detect, telegram
from .filters import Filters, posted_age_days
from .models import Job
from .scorer import Scorer

ROOT = Path(os.environ.get("JOBALERTS_ROOT", Path(__file__).resolve().parents[2]))
STATE = ROOT / "state"
IST = timezone(timedelta(hours=5, minutes=30))
NOW = datetime.now(timezone.utc)

EXPLICIT_KEYS = ("greenhouse", "lever", "ashby", "smartrecruiters", "workday", "oracle", "successfactors")


# --------------------------------------------------------------------------- #
# state helpers
# --------------------------------------------------------------------------- #
def load_json(name: str, default):
    p = STATE / name
    if p.exists():
        try:
            return json.loads(p.read_text())
        except json.JSONDecodeError:
            pass
    return default


def save_json(name: str, data) -> None:
    STATE.mkdir(exist_ok=True)
    (STATE / name).write_text(json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False))


def company_id(name: str) -> str:
    return "".join(ch for ch in name.lower() if ch.isalnum())


# --------------------------------------------------------------------------- #
# board resolution
# --------------------------------------------------------------------------- #
def resolve_boards(entry: dict, cache: dict) -> list[tuple[str, str]]:
    """Return [(ats, slug_or_url), ...] for a company entry."""
    boards = [(k, str(entry[k])) for k in EXPLICIT_KEYS if entry.get(k)]
    if boards or entry.get("skip_autodetect"):
        return boards
    cid = company_id(entry["name"])
    hit = cache.get(cid)
    if hit and hit.get("ats"):
        return [(hit["ats"], hit["slug"])]
    # retry "not found" companies once a week
    if hit and "trace" in hit and (NOW - datetime.fromisoformat(hit["checked"])).days < 7:
        return []
    found, trace = detect.detect(entry["name"])
    cache[cid] = ({"ats": found[0], "slug": found[1]} if found else {"trace": trace}) | {"checked": NOW.isoformat()}
    return [found] if found else []


def fetch_board(company: str, kind: str, ref: str, terms: list[str], cache: dict | None = None) -> list[Job]:
    if kind == "greenhouse":
        return ats.fetch_greenhouse(company, ref)
    if kind == "lever":
        return ats.fetch_lever(company, ref)
    if kind == "ashby":
        return ats.fetch_ashby(company, ref)
    if kind == "smartrecruiters":
        return ats.fetch_smartrecruiters(company, ref)
    if kind == "workday":
        return ats.fetch_workday(company, ref, terms, cache=cache)
    if kind == "oracle":
        return ats.fetch_oracle(company, ref, terms)
    if kind == "successfactors":
        return ats.fetch_successfactors(company, ref, terms)
    raise ValueError(f"unknown board type {kind}")


def process_company(entry: dict, cache: dict, terms: list[str]) -> dict:
    name = entry["name"]
    out = {"name": name, "boards": [], "jobs": [], "error": None}
    try:
        boards = resolve_boards(entry, cache)
        out["boards"] = boards
        for kind, ref in boards:
            out["jobs"].extend(fetch_board(name, kind, ref, terms, cache))
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {str(e)[:160]}"
    return out


# --------------------------------------------------------------------------- #
# message formatting
# --------------------------------------------------------------------------- #
def format_job(job: dict) -> str:
    e = telegram.esc
    score = job.get("score")
    head = f"<b>{e(job['title'])}</b> — {e(job['company'])}"
    line2 = f"📍 {e(job['location'][:80])}"
    if score is not None:
        line2 += f"  ·  ⭐ {score}"
        if job.get("est_ctc_lpa"):
            line2 += f"  ·  💰 ~{e(str(job['est_ctc_lpa']))} LPA ({e(job.get('pay_tier', ''))})"
    parts = [head, line2]
    if job.get("match") == "description":
        parts.append("<i>[matched on job description]</i>")
    if job.get("reason"):
        parts.append(f"<i>{e(job['reason'])}</i>")
    parts.append(f'👉 <a href="{e(job["url"])}"><b>Apply here</b></a>')
    return "\n".join(parts)


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def run() -> int:
    t0 = time.time()
    settings = yaml.safe_load((ROOT / "config" / "settings.yaml").read_text())
    companies = (yaml.safe_load((ROOT / "config" / "companies.yaml").read_text()) or {}).get("companies", [])
    companies = [c if isinstance(c, dict) else {"name": str(c)} for c in companies if c]
    profile = (ROOT / "profile" / "candidate.md").read_text()

    filters = Filters(settings)
    chat = str((settings.get("telegram") or {}).get("chat_id", ""))
    scorer = Scorer(settings, profile)
    terms = settings.get("search_terms", ["analyst"])
    threshold = int(settings.get("match_threshold", 70))
    other_min_pay = settings.get("other_cities_min_pay_tier", "high")
    pay_rank = {"low": 0, "medium": 1, "high": 2}
    max_score = int(settings.get("llm", {}).get("max_jobs_per_run", 40))
    batch_size = int(settings.get("llm", {}).get("batch_size", 5))

    seen: dict = load_json("seen.json", {})
    seeded: list = load_json("seeded.json", [])
    pending: list = load_json("pending.json", [])
    cache: dict = load_json("boards.json", {})

    report_rows, new_candidates, examples = [], [], []
    totals = {"jobs": 0, "new": 0, "candidates": 0, "working": 0}

    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = [pool.submit(process_company, c, cache, terms) for c in companies]
        results = [f.result() for f in as_completed(futures)]

    for res in sorted(results, key=lambda r: r["name"].lower()):
        cid = company_id(res["name"])
        jobs = res["jobs"]
        totals["jobs"] += len(jobs)
        status = "ok"
        if res["error"]:
            status = "error"
        elif not res["boards"]:
            status = "not found"
            res["error"] = "tried " + (cache.get(cid, {}).get("trace") or "")[:150]

        new = [j for j in jobs if j.key not in seen]
        for j in new:
            seen[j.key] = NOW.date().isoformat()

        if status == "ok" and cid not in seeded:
            # first time: record existing jobs silently, except ones posted in the last few days
            # (so a newly added company's fresh roles are not missed). Undated jobs stay silent.
            seeded.append(cid)
            status = "seeded"
            fresh = [j for j in new if posted_age_days(j.posted) is not None and filters.apply(j)]
            totals["candidates"] += len(fresh)
            new_candidates.extend(fresh)
        elif status == "ok":
            totals["new"] += len(new)
            matches = [j for j in new if filters.apply(j)]
            totals["candidates"] += len(matches)
            new_candidates.extend(matches)

        live_matches = [j for j in jobs if filters.apply(Job.from_dict(j.to_dict()))]
        examples.extend(f"{j.company}: {j.title} ({j.location[:50]})" for j in live_matches[:3])
        totals["working"] += status in ("ok", "seeded")
        boards = ", ".join(f"{k}:{v}" for k, v in res["boards"]) or "-"
        report_rows.append(f"| {res['name']} | {status} | {boards[:70]} | {len(jobs)} | {len(live_matches)} | "
                           f"{(res['error'] or '').replace('|', '/')} |")

    # full descriptions for Workday / Oracle / SmartRecruiters candidates
    need_detail = [j for j in new_candidates if j.detail_ref]
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(ats.fetch_details, need_detail))
    for j in need_detail:  # detail may reveal the real location
        tier = filters.location_tier(j.location)
        if tier:
            j.tier = tier
    new_candidates = [j for j in new_candidates if j.tier and filters.finalize(j)]

    pending.extend(j.to_dict() for j in new_candidates)
    # drop stale pending items (> 4 days)
    cutoff = (NOW - timedelta(days=4)).date().isoformat()
    pending = [p for p in pending if seen.get(p["key"], "9999") >= cutoff]

    # ---- scoring ----
    alerts, still_pending, unscored_alerts = [], [], []
    to_score = pending[:max_score]
    leftover = pending[max_score:]
    if scorer.enabled:
        for i in range(0, len(to_score), batch_size):
            batch = to_score[i:i + batch_size]
            result = scorer.score_batch([Job.from_dict(p) for p in batch])
            if result is None:
                still_pending.extend(batch)
                continue
            for idx, p in enumerate(batch):
                r = result.get(idx)
                if not r:
                    still_pending.append(p)
                    continue
                try:
                    score = int(float(str(r.get("score", "")).split("/")[0].strip()))
                except ValueError:
                    still_pending.append(p)  # unreadable answer: try again next run
                    continue
                p = dict(p, score=score, pay_tier=str(r.get("pay_tier", "")).lower(),
                         est_ctc_lpa=r.get("est_ctc_lpa", ""), reason=r.get("reason", ""))
                ok = p["score"] >= threshold
                if p["tier"] != "preferred":
                    ok = ok and pay_rank.get(p["pay_tier"], 0) >= pay_rank.get(other_min_pay, 2)
                if ok:
                    alerts.append(p)
            time.sleep(float(settings.get("llm", {}).get("pause_seconds", 0)))
        still_pending.extend(leftover)
    else:
        unscored_alerts = pending  # no Groq key yet: send keyword matches as-is
    pending = still_pending

    # ---- notify ----
    outbox: list = load_json("outbox.json", [])  # alerts a previous run could not deliver
    alerts = outbox + alerts
    alerts.sort(key=lambda p: (p["tier"] != "preferred", -p.get("score", 0)))
    blocks = [format_job(p) for p in alerts]
    if unscored_alerts:
        unscored_alerts.sort(key=lambda p: p["tier"] != "preferred")
        blocks += [format_job(p) for p in unscored_alerts[:30]]
    when = datetime.now(IST).strftime("%d %b, %I:%M %p")
    checked = (f"Checked <b>{totals['working']}/{len(companies)}</b> companies · {totals['jobs']:,} jobs · "
               f"{totals['new']} new postings · {totals['candidates']} matched your filters")
    if blocks:
        n = len(alerts) + min(len(unscored_alerts), 30)
        header = f"🔔 <b>{n} new job{'s' if n != 1 else ''}</b> · {when}\n<i>{checked}</i>"
        if unscored_alerts and not alerts:
            header += "\n<i>(keyword matches — add GROQ_API_KEY for scoring)</i>"
        delivered = telegram.send(blocks, header, chat)
        outbox = [] if delivered or not os.environ.get("TELEGRAM_BOT_TOKEN") else alerts
    elif (settings.get("telegram") or {}).get("hourly_status", True):
        # no alerts this hour: still say the run happened, without a notification sound
        telegram.send([], f"🟢 <b>Hourly check done</b> · {when}\n{checked}\nNo new jobs worth applying to this hour.",
                      chat, silent=bool((settings.get("telegram") or {}).get("silent_status", True)))

    tg_ok = bool(os.environ.get("TELEGRAM_BOT_TOKEN"))
    welcomed = (STATE / "welcomed").exists()
    if tg_ok and not welcomed:
        sent = telegram.send(
            [f"I'm watching {len(companies)} company career pages for QA, test automation and SDET roles "
             f"in Bengaluru. New matches will arrive here hourly from 7 AM to 12 midnight.\n\n"
             f"Groq scoring: {'on ✅' if scorer.enabled else 'OFF: add the GROQ_API_KEY secret'}"],
            "🤖 <b>Job alerts are set up ✅</b>", chat)
        if sent:
            STATE.mkdir(exist_ok=True)
            (STATE / "welcomed").write_text(NOW.isoformat())

    if os.environ.get("SEND_TEST_MESSAGE") == "1":
        telegram.send([f"Watching {len(companies)} companies. Pipeline is running ✅"], "🤖 <b>Job alerts test</b>", chat)

    # ---- prune + save ----
    keep_days = max(int(settings.get("forget_after_days", 4)), int(settings.get("max_job_age_days") or 3) + 1)
    old = (NOW - timedelta(days=keep_days)).date().isoformat()
    seen = {k: v for k, v in seen.items() if v >= old}
    save_json("seen.json", seen)
    save_json("seeded.json", sorted(set(seeded)))
    save_json("pending.json", pending)
    save_json("boards.json", cache)
    save_json("outbox.json", outbox if blocks else [])

    summary = (
        f"# Last run\n\n"
        f"- Time: {datetime.now(IST).strftime('%Y-%m-%d %H:%M IST')} ({time.time() - t0:.0f}s)\n"
        f"- Companies: {len(companies)} · jobs on boards: {totals['jobs']} · new since last run: {totals['new']}\n"
        f"- Passed keyword+location filter: {totals['candidates']} · alerted: {len(alerts) + len(unscored_alerts)}"
        f" · waiting to be scored: {len(pending)}\n"
        f"- Groq: {'on' if scorer.enabled else 'OFF (no GROQ_API_KEY)'} · calls: {scorer.calls} · tokens: {scorer.tokens} · paced: {scorer.waited:.0f}s\n"
        f"- Telegram: {'token set' if tg_ok else 'OFF (no TELEGRAM_BOT_TOKEN)'} · chat id: {'set' if (chat or os.environ.get('TELEGRAM_CHAT_ID')) else 'missing'}"
        f" · setup message: {'sent' if (STATE / 'welcomed').exists() else 'not sent'}\n\n"
        f"Status: **seeded** = first look, existing jobs recorded silently · **ok** = watching · "
        f"**not found** = board not detected, add a workday/oracle URL in companies.yaml · **error** = see message\n\n"
        f"| Company | Status | Board | Jobs fetched | Match filters now | Error |\n|---|---|---|---|---|---|\n"
        + "\n".join(report_rows) + "\n\n## Sample of open jobs that match your filters\n\n"
        + "\n".join(f"- {e}" for e in examples[:40]) + "\n"
    )
    (STATE / "last_run.md").write_text(summary)
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(run())
