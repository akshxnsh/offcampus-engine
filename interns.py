"""Discovery sources for paid remote internships at small startups.

Each source returns candidate leads, best first, in the same shape as sources.py. Listings that state a
stipend below the minimum, or a team over the size limit, are dropped here; unknown values pass and are
checked later (team size via Apollo, fit via the LLM).
"""
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

from bs4 import BeautifulSoup

import careers
from sources import DEV_RE, NOT_DEV_RE, domain_of, http, keyword_hits, resolve_domain, search, text_of

INTERN_RE = re.compile(r"\bintern(ship)?s?\b|\btrainee\b", re.I)
USD_INR = 85


def min_stipend():
    import db
    return int((db.get_setting("prefs") or {}).get("min_stipend", 10000))


def max_team():
    import db
    return int((db.get_setting("prefs") or {}).get("max_team", 200))


def monthly_inr(text):
    """'₹ 20,000 - 27,000 /month' -> 27000, '$500/month' -> 42500, 'Unpaid' -> 0, nothing stated -> None."""
    t = (text or "").lower().replace(",", "")
    if not t.strip():
        return None
    if "unpaid" in t:
        return 0
    nums = [float(n) * (1000 if k else 1) for n, k in re.findall(r"(\d+(?:\.\d+)?)\s*(k\b)?", t)]
    nums = [n for n in nums if n >= 100]  # skip stray small numbers like '6 months'
    if not nums:
        return None
    top = max(nums)
    if "$" in t or "usd" in t:
        top *= USD_INR
    if re.search(r"/\s*(year|yr|annum)|per annum|\blpa\b|/\s*y\b", t):
        top /= 12
    elif re.search(r"/\s*week|per week", t):
        top *= 4
    elif re.search(r"/\s*h(ou)?r|per hour", t):
        top *= 160
    return int(top)


def paid_enough(text):
    amount = monthly_inr(text)
    return amount is None or amount >= min_stipend()


def _lead(name, title, source, board, url, context, stipend="", domain="", website="", team_size=None,
          location="Remote", description=None):
    domain = domain or domain_of(website)
    return {
        "name": name.strip()[:80], "domain": domain, "website": website or (f"https://{domain}" if domain else None),
        "description": description or f"Hiring: {title}", "location": location, "team_size": team_size,
        "source": source, "signal": f"Remote internship on {board}: {title}" + (f" ({stipend})" if stipend else ""),
        "signal_url": url, "context": context[:1500], "stipend": stipend,
    }


def _dedupe(ranked, cap):
    ranked.sort(key=lambda t: t[0], reverse=True)
    out, seen = [], set()
    for _, lead in ranked:
        k = lead["name"].lower()
        if k not in seen and len(out) < cap:
            seen.add(k)
            out.append(lead)
    return out


def _resolve(leads):
    with ThreadPoolExecutor(6) as pool:
        domains = list(pool.map(lambda l: l["domain"] or resolve_domain(l["name"]), leads))
    for lead, d in zip(leads, domains):
        lead["domain"], lead["website"] = d, lead["website"] or (f"https://{d}" if d else None)
    return leads


# --- Internshala: work-from-home internships, stipend on every listing ----------------------

INTERNSHALA_CATEGORIES = ["backend-development", "web-development", "full-stack-development", "software-development",
                          "java", "computer-science", "node-js-development", "python-django"]


def _internshala_detail(lead):
    """Company website, description and hiring activity from the internship page."""
    try:
        d = BeautifulSoup(http.get(lead["signal_url"], timeout=15).text, "html.parser")
    except Exception:
        return lead
    link = d.select_one(".website_link a[href]")
    if link and link["href"].startswith("http"):
        lead["website"], lead["domain"] = link["href"], domain_of(link["href"])
    about = d.select_one(".about_company_text_container")
    activity = d.select_one(".activity_section")
    details = d.select_one(".internship_details")
    parts = [f'About the company: {about.get_text(" ", strip=True)}' if about else "",
             activity.get_text(" ", strip=True) if activity else "",
             details.get_text(" ", strip=True)[:700] if details else ""]
    lead["context"] = f'{lead["context"]}\n' + "\n".join(p for p in parts if p)
    if about:
        lead["description"] = about.get_text(" ", strip=True)[:300]
    posted = re.search(r"(\d+)\s+opportunities posted", lead["context"])
    lead["posted_count"] = int(posted.group(1)) if posted else 0
    return lead


def internshala(profile, log):
    ranked = []
    for cat in INTERNSHALA_CATEGORIES:
        try:
            page = http.get(f"https://internshala.com/internships/work-from-home-{cat}-internships/", timeout=20).text
        except Exception:
            continue
        for c in BeautifulSoup(page, "html.parser").select(".individual_internship[data-href]"):
            get = lambda sel: c.select_one(sel).get_text(" ", strip=True) if c.select_one(sel) else ""
            title, company, stipend = get(".job-internship-name"), get(".company-name"), get(".stipend")
            if not company or not paid_enough(stipend) or monthly_inr(stipend) is None:
                continue
            about, skills = get(".about_job"), ", ".join(s.get_text(strip=True) for s in c.select(".job_skill"))
            text = f"{title}. {about}. Skills: {skills}"
            score = keyword_hits(text, profile) + (2 if (monthly_inr(stipend) or 0) >= 15000 else 0)
            ranked.append((score, _lead(company, title, "internshala", "Internshala",
                                        "https://internshala.com" + c["data-href"], f"{text}. Stipend: {stipend}",
                                        stipend=stipend)))
    leads = _dedupe(ranked, 25)
    with ThreadPoolExecutor(6) as pool:
        leads = list(pool.map(_internshala_detail, leads))
    # companies that post dozens of internships are usually training programmes, not startups
    kept = [l for l in leads if l.get("posted_count", 0) <= 40]
    if len(kept) < len(leads):
        log(f"  dropped {len(leads) - len(kept)} companies posting 40+ internships (training programmes)")
    return _resolve(kept)


# --- Unstop: public internship API with stipend range ---------------------------------------

def unstop(profile, log):
    terms = ["backend", "software developer", "full stack", "java", "web development", "node"]
    ranked = []
    for term in terms:
        try:
            r = http.get("https://unstop.com/api/public/opportunity/search-result",
                         params={"opportunity": "internships", "per_page": 30, "searchTerm": term, "oppstatus": "open"})
            items = r.json()["data"]["data"]
        except Exception:
            continue
        for o in items:
            job = o.get("jobDetail") or {}
            if o.get("region") != "online" and job.get("type") != "wfh":
                continue
            low, high = job.get("min_salary"), job.get("max_salary")
            stipend = f"₹ {low or ''}-{high or ''} /month" if (low or high) and job.get("pay_in", "monthly") == "monthly" \
                else ""
            if not stipend or not paid_enough(stipend):
                continue
            title = o.get("title") or ""
            if not DEV_RE.search(title) or NOT_DEV_RE.search(title):
                continue
            org = (o.get("organisation") or {}).get("name") or ""
            skills = ", ".join(s.get("skill", "") for s in o.get("required_skills") or [] if isinstance(s, dict))
            text = f"{title}. {text_of(o.get('details') or '')[:900]} Skills: {skills}"
            ranked.append((keyword_hits(text, profile), _lead(org, title, "unstop", "Unstop", o.get("seo_url"),
                                                              f"{text}. Stipend: {stipend}", stipend=stipend)))
    return _resolve(_dedupe(ranked, 25))


# --- Wellfound: startup jobs; listings are found through Google, details from the page -----

def _wellfound_job(url):
    try:
        page = http.get(url, timeout=15).text
        data = json.loads(re.search(r'application/ld\+json">(.*?)</script>', page, re.S).group(1))
    except Exception:
        return None
    org = data.get("hiringOrganization") or {}
    salary = (data.get("baseSalary") or {}).get("value") or {}
    stipend = ""
    if salary.get("minValue") or salary.get("maxValue"):
        unit = (salary.get("unitText") or "MONTH").lower()
        cur = "$" if (data.get("baseSalary") or {}).get("currency") == "USD" else "₹"
        stipend = f'{cur}{salary.get("minValue") or ""}-{salary.get("maxValue") or ""} /{unit}'
    return {"title": data.get("title") or "", "company": org.get("name") or "", "website": org.get("sameAs") or "",
            "description": text_of(data.get("description") or ""), "remote": data.get("jobLocationType") == "TELECOMMUTE",
            "stipend": stipend}


def wellfound(profile, log):
    roles = (profile.get("target_roles") or ["software engineer"])[:2]
    queries = ['site:wellfound.com/jobs intern "Remote"', 'site:wellfound.com/jobs internship remote india'] + \
              [f'site:wellfound.com/jobs "{r}" intern remote' for r in roles]
    hits = {}
    for q in queries:
        for r in search(q, 10, recent=True):
            if "/jobs/" in r["url"] and INTERN_RE.search(r["title"]):
                hits.setdefault(r["url"].split("?")[0], r)
    with ThreadPoolExecutor(6) as pool:
        jobs = list(pool.map(_wellfound_job, hits))
    ranked = []
    for (url, hit), job in zip(hits.items(), jobs):
        if not job or not job["company"]:
            continue
        remote = job["remote"] or "remote" in hit["title"].lower()
        if not remote or not paid_enough(job["stipend"]) or "unpaid" in f'{job["title"]} {hit["title"]}'.lower() \
                or not DEV_RE.search(job["title"]) or NOT_DEV_RE.search(job["title"]):
            continue
        text = f'{job["title"]}. {job["description"][:1100]}'
        ranked.append((keyword_hits(text, profile), _lead(job["company"], job["title"], "wellfound", "Wellfound", url,
                                                          text, stipend=job["stipend"], website=job["website"])))
    return _resolve(_dedupe(ranked, 25))


# --- Cutshort: remote-only startup roles, found through Google ------------------------------

CUTSHORT_TITLE_RE = re.compile(r"^(.+?) is hiring (.+?) job", re.I)


def cutshort(profile, log):
    roles = (profile.get("target_roles") or ["software engineer"])[:2]
    queries = ['site:cutshort.io/job intern "Remote only"', 'site:cutshort.io/job internship remote backend'] + \
              [f'site:cutshort.io/job "{r}" intern remote' for r in roles]
    ranked, seen = [], set()
    for q in queries:
        for r in search(q, 10, recent=True):
            m = CUTSHORT_TITLE_RE.match(r["title"])
            if not m or r["url"] in seen or not INTERN_RE.search(r["title"]) or "remote" not in r["title"].lower():
                continue
            seen.add(r["url"])
            company, title = m.group(1), m.group(2)
            text = f'{title}. {r["snippet"]}'
            if not paid_enough(r["snippet"] if re.search(r"₹|\$|stipend|lpa", r["snippet"], re.I) else ""):
                continue
            ranked.append((keyword_hits(text, profile), _lead(company, title, "cutshort", "Cutshort", r["url"], text)))
    return _resolve(_dedupe(ranked, 25))


# --- Startup careers pages (Ashby, Lever, Greenhouse) with remote intern roles -------------

ATS_SITES = {"jobs.ashbyhq.com": "Ashby", "jobs.lever.co": "Lever", "boards.greenhouse.io": "Greenhouse",
             "job-boards.greenhouse.io": "Greenhouse"}


def ats_interns(profile, log):
    """Intern postings found by Google on startups' own job boards, confirmed through the board's API."""
    sites = ("jobs.ashbyhq.com", "jobs.lever.co", "job-boards.greenhouse.io")
    queries = [f'site:{site} intern (software OR backend OR engineering) remote (india OR anywhere OR worldwide)'
               for site in sites] + [f'site:{site} intern remote india' for site in sites]
    boards = {}
    for q in queries:
        for r in search(q, 10, recent=True):
            u = urlparse(r["url"])
            parts = [p for p in u.path.split("/") if p]
            if u.netloc in ATS_SITES and parts:
                boards.setdefault((ATS_SITES[u.netloc], parts[0].lower()), r)

    def check(item):
        (provider, slug), hit = item
        try:
            jobs = careers.PROVIDERS[provider](slug) or []
        except Exception:
            return None
        interns = [(t, text_of(loc), url) for t, loc, url in jobs
                   if INTERN_RE.search(t) and DEV_RE.search(t) and careers._remote_for_india(text_of(loc))]
        return (provider, slug, len(jobs), interns) if interns else None

    with ThreadPoolExecutor(6) as pool:
        found = [x for x in pool.map(check, boards.items()) if x]
    ranked = []
    for provider, slug, total, interns in found:
        if total > 60:  # big job boards mean big companies
            continue
        title, loc, url = interns[0]
        name = slug.replace("-", " ").title()
        text = f"{title} ({loc}). Open intern roles: " + "; ".join(t for t, _, _ in interns[:5]) + \
               f". {total} open roles in total on their {provider} board."
        ranked.append((keyword_hits(text, profile), _lead(name, title, "careers", f"{name}'s {provider} board", url,
                                                          text)))
    return _resolve(_dedupe(ranked, 25))


# --- Accelerator portfolios: early-stage startups to cold-email ----------------------------

ANTLER_SOFTWARE_RE = re.compile(r"software|saas|ai|fintech|developer|data|infrastructure|security|marketplace|"
                                r"health|education|commerce|climate|tech", re.I)


def antler(profile, log):
    """Antler's portfolio: pre-seed and seed startups (small teams). India and US first, recent cohorts first."""
    page = BeautifulSoup(http.get("https://www.antler.co/portfolio?location=india", timeout=40).text, "html.parser")
    ranked = []
    for card in page.select("article.company_wrap"):
        link = card.select_one("a.company_visual[href^=http]")
        name, country = card.get("data-ph-capture-attribute-company") or "", card.get("data-filter-country") or ""
        year, stage = int(card.get("data-filter-year") or 0), card.get("data-filter-lastround") or ""
        sectors = (card.get("data-filter-sectors") or "").replace("|", ", ")
        desc = " ".join(card.get_text(" ", strip=True).replace(name, "", 1).split())[:300]
        if not link or not name or year < 2023 or stage not in {"Pre-Seed", "Seed", ""} \
                or not ANTLER_SOFTWARE_RE.search(f"{sectors} {desc}"):
            continue
        score = keyword_hits(f"{desc} {sectors}", profile) + (3 if country == "India" else 2 if country == "US" else 0) \
            + (year - 2023)
        ranked.append((score, {
            "name": name, "domain": domain_of(link["href"]), "website": link["href"], "description": desc,
            "location": country, "team_size": None, "source": "antler",
            "signal": f"Antler-backed {stage or 'early-stage'} startup ({year}, {country})",
            "signal_url": "https://www.antler.co/portfolio", "context": f"{desc}. Sectors: {sectors}. Country: {country}.",
        }))
    return _dedupe(ranked, 40)


# --- registry: order = order shown in the app ----------------------------------------------

def _sources():
    import sources
    return {"internshala": internshala, "unstop": unstop, "wellfound": wellfound, "cutshort": cutshort,
            "careers": ats_interns, "social": sources.social, "reddit": sources.reddit, "hn": sources.hn,
            "yc": lambda profile, log: sources.yc(profile, log, max_team()), "antler": antler,
            "producthunt": sources.producthunt}


SOURCES = _sources()
