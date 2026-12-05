"""Fetchers for each applicant-tracking system (ATS).

Each fetch_* function returns a list of Job objects for one company board.
Workday and Oracle boards are large, so those fetchers only pull India jobs
(via the board's own location facet) and search with a few role keywords.
Full descriptions for Workday/Oracle are fetched later, only for jobs that
pass the title/location filter (see fetch_details).
"""
from __future__ import annotations

import html
import re
import threading
import time
from urllib.parse import quote, urlparse

from . import http
from .filters import posted_age_days
from .models import Job

# per-company diagnostics filled by the fetchers (used by the audit, harmless otherwise)
META: dict[str, dict] = {}

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def clean_html(text: str | None) -> str:
    if not text:
        return ""
    text = html.unescape(html.unescape(text))  # Greenhouse double-escapes
    text = TAG_RE.sub(" ", text)
    return WS_RE.sub(" ", text).strip()


# --------------------------------------------------------------------------- #
# Greenhouse
# --------------------------------------------------------------------------- #
def fetch_greenhouse(company: str, slug: str) -> list[Job]:
    r = http.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", params={"content": "true"})
    r.raise_for_status()
    jobs = []
    for j in r.json().get("jobs", []):
        locs = [(j.get("location") or {}).get("name", "")]
        locs += [o.get("name", "") for o in j.get("offices", []) or []]
        jobs.append(Job(
            key=f"greenhouse:{slug}:{j['id']}",
            company=company,
            title=j.get("title", "").strip(),
            location=" | ".join(dict.fromkeys(l for l in locs if l)),
            url=j.get("absolute_url", ""),
            source="greenhouse",
            posted=j.get("first_published") or j.get("updated_at", ""),
            description=clean_html(j.get("content")),
        ))
    return jobs


# --------------------------------------------------------------------------- #
# Lever
# --------------------------------------------------------------------------- #
def fetch_lever(company: str, slug: str) -> list[Job]:
    jobs = []
    for host in ("api.lever.co", "api.eu.lever.co"):
        r = http.get(f"https://{host}/v0/postings/{slug}", params={"mode": "json"})
        if r.status_code == 404:
            continue
        r.raise_for_status()
        for j in r.json():
            cats = j.get("categories") or {}
            locs = [cats.get("location", "")] + list(cats.get("allLocations") or [])
            if j.get("workplaceType") == "remote":
                locs.append("Remote")
            jobs.append(Job(
                key=f"lever:{slug}:{j['id']}",
                company=company,
                title=(j.get("text") or "").strip(),
                location=" | ".join(dict.fromkeys(l for l in locs if l)),
                url=j.get("hostedUrl", ""),
                source="lever",
                posted=str(j.get("createdAt", "")),
                description=(j.get("descriptionPlain") or "") + " " + " ".join(
                    clean_html(l.get("content")) for l in j.get("lists", []) or []
                ),
            ))
        break
    return jobs


# --------------------------------------------------------------------------- #
# Ashby
# --------------------------------------------------------------------------- #
def fetch_ashby(company: str, slug: str) -> list[Job]:
    r = http.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", params={"includeCompensation": "true"})
    r.raise_for_status()
    jobs = []
    for j in r.json().get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location", "")]
        locs += [s.get("location", "") for s in j.get("secondaryLocations", []) or []]
        country = (((j.get("address") or {}).get("postalAddress") or {}).get("addressCountry")) or ""
        if country:
            locs.append(country)
        if j.get("isRemote"):
            locs.append("Remote")
        comp = (j.get("compensation") or {}).get("compensationTierSummary") or ""
        jobs.append(Job(
            key=f"ashby:{slug}:{j['id']}",
            company=company,
            title=(j.get("title") or "").strip(),
            location=" | ".join(dict.fromkeys(l for l in locs if l)),
            url=j.get("jobUrl", ""),
            source="ashby",
            posted=j.get("publishedAt", ""),
            description=((f"Compensation: {comp}. " if comp else "") + (j.get("descriptionPlain") or "")),
        ))
    return jobs


# --------------------------------------------------------------------------- #
# SmartRecruiters (India postings only)
# --------------------------------------------------------------------------- #
def fetch_smartrecruiters(company: str, slug: str) -> list[Job]:
    def pages(params: dict):
        offset = 0
        while offset < 1000:
            r = http.get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                         params={"limit": 100, "offset": offset, **params})
            r.raise_for_status()
            data = r.json()
            yield from data.get("content", [])
            offset += 100
            if offset >= data.get("totalFound", 0):
                break

    # India postings via the country filter; some companies leave the country field empty, so if that
    # returns nothing, read all postings and keep the ones whose location looks Indian.
    content = list(pages({"country": "in"}))
    filtered = bool(content)
    if not content:
        content = list(pages({}))
    jobs = []
    for j in content:
        loc = j.get("location") or {}
        country = (loc.get("country") or "").lower()
        locs = [loc.get("city", ""), loc.get("region", "")]
        if filtered or country == "in":
            locs.append("India")
        if loc.get("remote"):
            locs.append("Remote")
        jobs.append(Job(
            key=f"smartrecruiters:{slug}:{j['id']}",
            company=company,
            title=(j.get("name") or "").strip(),
            location=", ".join(l for l in locs if l),
            url=f"https://jobs.smartrecruiters.com/{slug}/{j['id']}",
            source="smartrecruiters",
            posted=j.get("releasedDate", ""),
            detail_ref={"url": j.get("ref", "")},
        ))
    return jobs


# --------------------------------------------------------------------------- #
# Workday
# --------------------------------------------------------------------------- #
def _workday_parts(base_url: str) -> tuple[str, str, str]:
    """https://walmart.wd5.myworkdayjobs.com/en-US/WalmartExternal -> (host, tenant, site)"""
    u = urlparse(base_url.strip())
    host = u.netloc
    tenant = host.split(".")[0]
    parts = [p for p in u.path.split("/") if p]
    parts = [p for p in parts if not re.fullmatch(r"[a-z]{2}-[A-Z]{2}", p)]  # drop "en-US"
    if not parts:
        raise ValueError(f"Workday URL has no site name: {base_url}")
    return host, tenant, parts[0]


# Workday uses the same internal id for the country "India" on every company's site
WORKDAY_INDIA_ID = "c4f78be1a8f14da0ab49ce1162348a5e"
INDIA_LOC_RX = re.compile(
    r"(?i)\b(india|bengaluru|bangalore|hyderabad|chennai|pune|mumbai|gurgaon|gurugram|noida|delhi|"
    r"kolkata|ahmedabad|kochi|coimbatore|mysore|mysuru|karnataka|telangana|maharashtra|tamil nadu|haryana)\b"
    r"|^\s*IN\b|\bIND\b"
)


def _india_candidates(facets: list) -> list[tuple[str, list[str], str]]:
    """Possible Workday facets that limit results to India, best first.

    A country facet with the value "India" comes first, then every location facet whose values
    include Indian cities/states (largest first). Returns [(facetParameter, [ids], kind), ...].
    """
    country: list[tuple[str, list[str], str]] = []
    cities: list[tuple[str, list[str], str]] = []

    def walk(fs: list) -> None:
        for f in fs or []:
            param = f.get("facetParameter", "") or ""
            vals = f.get("values", []) or []
            walk([v for v in vals if "facetParameter" in v])  # nested groups
            leaf = [v for v in vals if "facetParameter" not in v and v.get("id")]
            exact = [v["id"] for v in leaf if (v.get("descriptor") or "").strip().lower() == "india"]
            if exact:
                country.append((param, exact, "country"))
            if "location" in param.lower() or "country" in param.lower():
                ids = [v["id"] for v in leaf if INDIA_LOC_RX.search(v.get("descriptor") or "")]
                if ids:
                    cities.append((param, ids, "cities"))

    walk(facets)
    cities.sort(key=lambda c: -len(c[1]))
    return country + cities


def _india_filter(facets: list) -> tuple[str, list[str]] | None:
    """Best guess without testing (kept for callers that cannot query)."""
    c = _india_candidates(facets)
    return (c[0][0], c[0][1]) if c else None


WD_SLOTS = threading.Semaphore(4)  # at most 4 Workday requests in flight across all boards (avoid 429s)
RECENT_DAYS = 4                    # listings are newest-first: stop paging once a page is all older than this


def _all_old(dates: list[str]) -> bool:
    ages = [posted_age_days(d) for d in dates]
    return bool(ages) and all(a is not None and a > RECENT_DAYS for a in ages)


def fetch_workday(company: str, base_url: str, search_terms: list[str], max_pages: int = 5,
                  cache: dict | None = None, _retry: bool = True) -> list[Job]:
    host, tenant, site = _workday_parts(base_url)
    cache = cache if cache is not None else {}
    ckey = "workday:" + base_url.strip().rstrip("/")
    hdrs = {"Origin": f"https://{host}", "Referer": f"https://{host}/en-US/{site}", "Content-Type": "application/json"}
    st = {"tenant": tenant, "sess": http.new_session()}  # own cookie jar per board

    def api() -> str:
        return f"https://{host}/wday/cxs/{st['tenant']}/{site}/jobs"

    def post(body: dict):
        with WD_SLOTS:
            r = http.post(api(), json=body, headers=hdrs, retries=2, sess=st["sess"])
            if r.status_code == 429:  # flagged connection: start over with a clean one
                time.sleep(3)
                st["sess"] = http.new_session()
                r = http.post(api(), json=body, headers=hdrs, retries=1, sess=st["sess"])
            return r

    def fail(r):
        try:
            info = {k: v for k, v in r.json().items() if k not in ("errorCode", "errorCaseId", "httpStatus", "locale")}
        except ValueError:
            info = (r.text or "").strip()[:200]
        raise RuntimeError(f"Workday {r.status_code}: {str(info)[:200]}")

    hit = cache.get(ckey) or {}
    fresh = False
    if hit.get("checked"):
        try:
            from datetime import datetime, timezone
            fresh = (datetime.now(timezone.utc) - datetime.fromisoformat(hit["checked"])).days < 7
        except ValueError:
            fresh = False

    applied: dict = {}
    how, world_total, facets = "none", None, []
    if fresh:
        # India filter remembered from an earlier run: no discovery requests needed
        st["tenant"] = hit.get("tenant") or tenant
        applied = {hit["param"]: hit["ids"]} if hit.get("param") else {}
        how = (hit.get("how") or "none") + " (remembered)"
    else:
        first = {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": ""}
        r = post(first)
        if not r.ok and r.status_code != 429:
            # Open the careers page once like a browser: sets session cookies (incl. a CSRF token some
            # boards require) and tells us the real tenant name if it differs from the hostname.
            page = http.get(base_url, timeout=30, sess=st["sess"])
            m = re.search(r'tenant\s*[:=]\s*["\']([\w-]+)["\']', page.text or "")
            if m:
                st["tenant"] = m.group(1)
            for c in st["sess"].cookies:
                if c.name.upper() == "CALYPSO_CSRF_TOKEN" and host.endswith(c.domain.lstrip(".")):
                    hdrs["X-CALYPSO-CSRF-TOKEN"] = c.value
            r = post(first)
        if not r.ok:
            fail(r)
        world_total = r.json().get("total") or 0
        facets = r.json().get("facets", []) or []
        # Try each possible India filter; keep the first that really returns Indian jobs
        options = list(_india_candidates(facets)) + [("locationCountry", [WORKDAY_INDIA_ID], "standard-id")]
        for p, ids, kind in options:
            t = post({"appliedFacets": {p: ids}, "limit": 1, "offset": 0, "searchText": ""})
            n = (t.json().get("total") or 0) if t.ok else 0
            if n > 0 and (n < world_total or kind != "standard-id"):
                applied, how = {p: ids}, kind
                break
        from datetime import datetime, timezone
        p0 = next(iter(applied), "")
        cache[ckey] = {"param": p0, "ids": applied.get(p0, []), "how": how, "tenant": st["tenant"],
                       "checked": datetime.now(timezone.utc).isoformat()}

    META[company] = {"ats": "workday", "india_filter": how, "world_total": world_total, "debug": (
        f"applied={applied}\nfacets=" + "\n".join(
            f"  {f.get('facetParameter')}: " + ", ".join(
                f"{v.get('descriptor')}[{v.get('count')}]" for v in (f.get('values') or [])[:40])
            for f in facets))}

    # With an India filter: one newest-first listing of India jobs (covers every new posting).
    # Without one: keyword searches worldwide, India picked out later from the location text.
    terms = [""] if applied else [t for t in search_terms if t]
    india = bool(applied)
    seen, jobs = set(), []
    for term in terms:
        for page in range(max_pages):
            r = post({"appliedFacets": applied, "limit": 20, "offset": page * 20, "searchText": term})
            if not r.ok and fresh and _retry and r.status_code in (400, 404, 422):
                cache.pop(ckey, None)  # remembered filter went stale: rediscover once
                return fetch_workday(company, base_url, search_terms, max_pages, cache, _retry=False)
            if not r.ok:
                fail(r)
            data = r.json()
            postings = data.get("jobPostings", []) or []
            if page == 0:
                META[company].setdefault("totals", {})[term or "(all India)"] = data.get("total")
                if term == "":
                    META[company]["first_page_posted"] = [p.get("postedOn", "") for p in postings]
            for p in postings:
                path = p.get("externalPath", "")
                if not path or path in seen:
                    continue
                seen.add(path)
                req_id = (p.get("bulletFields") or [path])[0]
                jobs.append(Job(
                    key=f"workday:{st['tenant']}/{site}:{req_id}",
                    company=company,
                    title=(p.get("title") or "").strip(),
                    location=(p.get("locationsText") or "") + (" | India" if india else ""),
                    url=f"https://{host}/en-US/{site}{path}",
                    source="workday",
                    posted=p.get("postedOn", ""),
                    detail_ref={"api": f"https://{host}/wday/cxs/{st['tenant']}/{site}{path}"},
                ))
            if len(postings) < 20 or (page + 1) * 20 >= (data.get("total") or 0):
                break
            if term == "" and _all_old([p.get("postedOn", "") for p in postings]):
                break  # newest-first listing: the rest is older than we care about
    return jobs


# --------------------------------------------------------------------------- #
# Oracle Cloud HCM (Candidate Experience)
# --------------------------------------------------------------------------- #
def _oracle_parts(base_url: str) -> tuple[str, str]:
    """https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001 -> (host, site)"""
    u = urlparse(base_url.strip())
    m = re.search(r"/sites/([^/?#]+)", u.path)
    if not m:
        raise ValueError(f"Oracle URL has no /sites/<id>: {base_url}")
    return u.netloc, m.group(1)


def _oracle_query(host: str, site: str, extra: str, offset: int = 0, limit: int = 25) -> dict:
    finder = (
        f"findReqs;siteNumber={site},facetsList=LOCATIONS,limit={limit},offset={offset},"
        f"sortBy=POSTING_DATES_DESC{extra}"
    )
    url = (
        f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
        f"?onlyData=true&expand=requisitionList.secondaryLocations&finder={quote(finder, safe='=;,')}"
    )
    r = http.get(url)
    r.raise_for_status()
    items = r.json().get("items") or [{}]
    return items[0]


def fetch_oracle(company: str, base_url: str, search_terms: list[str], max_pages: int = 6) -> list[Job]:
    host, site = _oracle_parts(base_url)

    first = _oracle_query(host, site, "", limit=1)
    india_id = None
    for f in first.get("locationsFacet", []) or []:
        if (f.get("Name") or "").strip().lower() == "india":
            india_id = f.get("Id")
            break
    loc_filter = f",locationId={india_id}" if india_id else ""
    META[company] = {"ats": "oracle", "india_filter": "country" if india_id else "none",
                     "world_total": first.get("TotalJobsCount")}

    terms = [""] if india_id else [t for t in search_terms if t]  # newest-first India listing
    seen, jobs = set(), []
    for term in terms:
        kw = f',keyword="{term}"' if term else ""
        for page in range(max_pages):
            data = _oracle_query(host, site, loc_filter + kw, offset=page * 25)
            reqs = data.get("requisitionList", []) or []
            if page == 0:
                META[company].setdefault("totals", {})[term or "(all India)"] = data.get("TotalJobsCount")
            for q in reqs:
                rid = str(q.get("Id", ""))
                if not rid or rid in seen:
                    continue
                seen.add(rid)
                locs = [q.get("PrimaryLocation", ""), q.get("PrimaryLocationCountry", "")]
                locs += [s.get("Name", "") for s in q.get("secondaryLocations", []) or []]
                jobs.append(Job(
                    key=f"oracle:{host.split('.')[0]}/{site}:{rid}",
                    company=company,
                    title=(q.get("Title") or "").strip(),
                    location=" | ".join(dict.fromkeys(l for l in locs if l)),
                    url=f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{rid}",
                    source="oracle",
                    posted=q.get("PostedDate", ""),
                    description=clean_html(q.get("ShortDescriptionStr")),
                    detail_ref={"host": host, "site": site, "id": rid},
                ))
            if len(reqs) < 25:
                break
            if term == "" and _all_old([q.get("PostedDate", "") for q in reqs]):
                break
    return jobs


# --------------------------------------------------------------------------- #
# SAP SuccessFactors career sites (the standard "/search/" job search, e.g. jobs.exxonmobil.com)
# --------------------------------------------------------------------------- #
HTML_HDRS = {"Accept": "text/html,application/xhtml+xml"}
_SF_ROW = re.compile(r'<tr[^>]*class="[^"]*data-row[^"]*"[^>]*>(.*?)</tr>', re.S | re.I)
_SF_LINK = re.compile(r'<a[^>]*href="([^"]*/job/[^"]+)"[^>]*>(.*?)</a>', re.S | re.I)
_SF_LOC = re.compile(r'class="[^"]*jobLocation[^"]*"[^>]*>(.*?)</span>', re.S | re.I)
_SF_DATE = re.compile(r'class="[^"]*jobDate[^"]*"[^>]*>(.*?)</span>', re.S | re.I)
_SF_TOTAL = re.compile(r'of\s*<b>\s*([\d,]+)\s*</b>', re.I)


def _sf_date(text: str) -> str:
    from datetime import datetime
    t = clean_html(text)
    for fmt in ("%b %d, %Y", "%d %b %Y", "%d-%b-%Y", "%m/%d/%Y", "%d/%m/%Y", "%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(t, fmt).date().isoformat()
        except ValueError:
            continue
    return ""


def fetch_successfactors(company: str, base_url: str, search_terms: list[str], max_pages: int = 4) -> list[Job]:
    u = urlparse(base_url.strip())
    base = f"{u.scheme or 'https'}://{u.netloc}"
    seen, jobs = set(), []
    META[company] = {"ats": "successfactors", "india_filter": "locationsearch=India", "totals": {}}
    for term in [""]:  # sorted by date, filtered to India: one listing covers every new posting
        for page in range(max_pages):
            r = http.get(f"{base}/search/", headers=HTML_HDRS, params={
                "q": term, "locationsearch": "India", "sortColumn": "referencedate",
                "sortDirection": "desc", "startrow": page * 25})
            r.raise_for_status()
            text = r.text or ""
            if page == 0:
                m = _SF_TOTAL.search(text)
                META[company]["totals"][term or "(all India)"] = int(m.group(1).replace(",", "")) if m else None
            rows = _SF_ROW.findall(text)
            for row in rows:
                link = _SF_LINK.search(row)
                if not link:
                    continue
                href = html.unescape(link.group(1))
                url = href if href.startswith("http") else base + href
                jid = (re.findall(r"(\d{5,})", href) or [href])[-1]
                if jid in seen:
                    continue
                seen.add(jid)
                loc = _SF_LOC.search(row)
                date = _SF_DATE.search(row)
                jobs.append(Job(
                    key=f"successfactors:{u.netloc}:{jid}",
                    company=company,
                    title=clean_html(link.group(2)),
                    location=(clean_html(loc.group(1)) if loc else "") + " | India",
                    url=url,
                    source="successfactors",
                    posted=_sf_date(date.group(1)) if date else "",
                    detail_ref={"html": url},
                ))
            if len(rows) < 25:
                break
            if _all_old([j.posted for j in jobs[-len(rows):]]):
                break
    if not jobs and not any(META[company]["totals"].values()):
        META[company]["debug"] = re.sub(r"<script.*?</script>|<style.*?</style>", "", text, flags=re.S)[:3000]
        raise RuntimeError("SuccessFactors search page returned no job rows (layout not recognised)")
    return jobs


# --------------------------------------------------------------------------- #
# Full descriptions (only for jobs that passed the cheap filter)
# --------------------------------------------------------------------------- #
def fetch_details(job: Job) -> None:
    try:
        if job.source == "workday" and job.detail_ref.get("api"):
            with WD_SLOTS:
                r = http.get(job.detail_ref["api"], sess=http.new_session())
            if r.ok:
                info = r.json().get("jobPostingInfo", {})
                job.description = clean_html(info.get("jobDescription"))
                locs = [info.get("location", "")] + list(info.get("additionalLocations") or [])
                if any(locs):
                    marked = job.location.endswith("| India")
                    job.location = " | ".join(dict.fromkeys(l for l in locs if l)) + (" | India" if marked else "")
        elif job.source == "oracle" and job.detail_ref.get("id"):
            d = job.detail_ref
            finder = f'ById;Id="{d["id"]}",siteNumber={d["site"]}'
            url = (
                f"https://{d['host']}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
                f"?expand=all&onlyData=true&finder={quote(finder, safe='=;,')}"
            )
            r = http.get(url)
            if r.ok:
                items = r.json().get("items") or [{}]
                desc = " ".join(clean_html(items[0].get(k)) for k in
                                ("ExternalDescriptionStr", "ExternalQualificationsStr", "ExternalResponsibilitiesStr"))
                if desc.strip():
                    job.description = desc
        elif job.source == "successfactors" and job.detail_ref.get("html"):
            r = http.get(job.detail_ref["html"], headers=HTML_HDRS)
            if r.ok:
                m = re.search(r'class="[^"]*jobdescription[^"]*"[^>]*>(.*?)</span>\s*</div>', r.text or "", re.S | re.I)
                job.description = clean_html(m.group(1) if m else r.text)[:6000]
        elif job.source == "smartrecruiters" and job.detail_ref.get("url"):
            r = http.get(job.detail_ref["url"])
            if r.ok:
                secs = (r.json().get("jobAd") or {}).get("sections") or {}
                job.description = " ".join(clean_html((s or {}).get("text")) for s in secs.values())
    except Exception:  # description is nice-to-have; never fail the run over it
        pass
