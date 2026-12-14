"""Find who to email at a company, and pick the best recipient for its size.

Sources, in order: emails already in the hiring post, the company website, YC founder
listings or a LinkedIn search for founders, and finally a first-name@domain guess (labelled
"guess") when the domain accepts mail. Apollo (if APOLLO_API_KEY is set) supplies the headcount
that decides who to email, plus open roles.
"""
import html
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor

import dns.resolver

import db
from sources import DEV_RE, EMAIL_RE, http, search, text_of

HIRING_INBOX = {"careers", "career", "jobs", "job", "hr", "hiring", "talent", "recruiting", "recruitment",
                "people", "join", "work", "founders", "founder"}
GENERAL_INBOX = {"hello", "hi", "hey", "contact", "info", "team"}
FOUNDER_RE = re.compile(r"founder|ceo|chief exec|cto|chief tech|owner", re.I)
ENG_RE = re.compile(r"cto|engineering|chief tech|technology", re.I)
HR_RE = re.compile(r"\bhr\b|human|talent|recruit|people|careers|hiring", re.I)

_apollo_off = False  # set once Apollo rejects the key/plan, so we stop calling it


def has_mx(domain):
    try:
        return bool(dns.resolver.resolve(domain, "MX", lifetime=5))
    except Exception:
        return False


def from_website(domain):
    """Scrape a few standard pages for same-domain emails. Returns (contacts, homepage text)."""
    def fetch(path):
        try:
            r = http.get(f"https://{domain}{path}", timeout=8)
            return r.text if r.status_code == 200 else ""
        except Exception:
            return ""

    with ThreadPoolExecutor(6) as pool:
        pages = list(pool.map(fetch, ["", "/about", "/team", "/careers", "/contact", "/jobs"]))
    found = {}
    for page in pages:
        for email in EMAIL_RE.findall(html.unescape(page)):
            email = email.lower().strip(".")
            local, _, host = email.partition("@")
            if host != domain or email in found:
                continue
            if local in HIRING_INBOX:
                found[email] = {"name": "", "title": "Careers / hiring inbox", "email": email, "conf": "found", "src": "website"}
            elif local in GENERAL_INBOX:
                found[email] = {"name": "", "title": "General inbox", "email": email, "conf": "found", "src": "website"}
            elif re.fullmatch(r"[a-z]+(\.[a-z]+)?", local) and local not in {
                    "support", "sales", "press", "privacy", "legal", "security", "noreply", "abuse", "billing",
                    "help", "media", "partners", "admin", "webmaster", "example", "name", "email", "you"}:
                found[email] = {"name": local.split(".")[0].title(), "title": "Listed on website", "email": email,
                                "conf": "found", "src": "website"}
    return list(found.values()), text_of(pages[0])[:1200]


def yc_founders(yc_url):
    """Founder names and titles from a YC company page."""
    try:
        m = re.search(r'data-page="([^"]+)"', http.get(yc_url).text)
        founders = json.loads(html.unescape(m.group(1)))["props"]["company"]["founders"]
        return [{"name": f["full_name"], "title": f.get("title") or "Founder"} for f in founders if f.get("is_active", True)]
    except Exception:
        return []


INVISIBLE_RE = re.compile(r"[​-‏‪-‮⁠﻿]")
FORMER_RE = re.compile(r"\b(former|ex-|previously|past)\b", re.I)


def linkedin_founders(company):
    """Founder names from LinkedIn result titles like 'Jane Doe - Co-Founder - Acme | LinkedIn'.
    The company must appear in the role part of the title, so people at other companies are not picked."""
    people = []
    core = re.sub(r"[^a-z0-9]", "", company.lower())
    for r in search(f'"{company}" founder OR CEO OR CTO site:linkedin.com/in', 6):
        title = INVISIBLE_RE.sub("", r["title"])
        m = re.match(r"^([^-–|]{3,40}?)\s*[-–]\s*(.+?)(\s*\|\s*LinkedIn)?$", title)
        if not m or "linkedin.com/in" not in r["url"]:
            continue
        role = m.group(2)
        if core and core in re.sub(r"[^a-z0-9]", "", role.lower()) and FOUNDER_RE.search(role) \
                and not FORMER_RE.search(role):
            people.append({"name": m.group(1).strip(), "title": role.strip()[:60]})
    return people[:3]


def first_name(full_name):
    """'T. Patrick Walsh' -> 'patrick'; returns '' when no usable first name."""
    for token in INVISIBLE_RE.sub("", full_name).split():
        token = re.sub(r"[^a-z]", "", token.lower())
        if len(token) >= 2:
            return token
    return ""


# --- Apollo, free plan: company facts and job postings (each call costs 1 credit) ----------
# People search and email reveal are paid-only, so Apollo supplies headcount (which decides who to
# email) and the company's open roles from any careers site. A monthly cap protects the free credits.

APOLLO = "https://api.apollo.io/api/v1"


def _apollo_get(path, params, log):
    global _apollo_off
    key = os.getenv("APOLLO_API_KEY")
    if not key or _apollo_off:
        return None
    month = __import__("time").strftime("%Y-%m")
    used = db.get_setting("apollo_credits") or {}
    used = used if used.get("month") == month else {"month": month, "used": 0}
    if used["used"] >= int(os.getenv("APOLLO_MONTHLY_CREDITS", "70")):
        if not _apollo_off:
            log("  Apollo monthly credit cap reached; skipping Apollo until next month.")
        _apollo_off = True
        return None
    try:
        r = http.get(f"{APOLLO}{path}", params=params, headers={"x-api-key": key, "accept": "application/json"})
    except Exception as e:
        log(f"  Apollo error: {e}")
        return None
    used["used"] += 1
    db.set_setting("apollo_credits", used)
    if r.status_code in (401, 403, 429):
        _apollo_off = True
        log(f"  Apollo refused the request ({r.status_code}); skipping Apollo for this run.")
        return None
    return r.json() if r.status_code == 200 else None


def apollo_company(domain, log, want_jobs=True):
    """Returns (headcount or None, note for the lead's context)."""
    data = _apollo_get("/organizations/enrich", {"domain": domain}, log)
    org = (data or {}).get("organization") or {}
    if not org:
        return None, ""
    size = org.get("estimated_num_employees")
    facts = [f"{size} employees" if size else "", f'founded {org["founded_year"]}' if org.get("founded_year") else "",
             ", ".join(x for x in (org.get("city"), org.get("country")) if x)]
    note = "Company facts (Apollo): " + "; ".join(f for f in facts if f)
    jobs = (_apollo_get(f'/organizations/{org["id"]}/job_postings', {"per_page": 25}, log) or {}) \
        .get("organization_job_postings") or [] if want_jobs else []
    titles = [j["title"] for j in jobs if DEV_RE.search(j.get("title") or "")][:6]
    if titles:
        note += f'. Open developer roles: {"; ".join(titles)}'
    return size, note


def rank(contact, size):
    """Higher is better. Small company -> founders; mid -> engineering leads; large -> HR."""
    title = contact.get("title") or ""
    founder, eng, hr = FOUNDER_RE.search(title), ENG_RE.search(title), HR_RE.search(title)
    if size <= 30:
        role = 3 if founder else 2 if eng else 1 if hr else 0
    elif size <= 200:
        role = 3 if eng else 2 if (founder or hr) else 0
    else:
        role = 3 if hr else 1 if eng else 0
    conf = {"verified": 3, "found": 2, "guess": 1}[contact["conf"]]
    invited = 6 if contact.get("src") == "post" else 0  # they asked for emails at this address
    return role * 2 + conf + invited


def find(lead, log):
    """Returns (contacts sorted best-first, extra) where extra has 'context' text and 'team_size' if learned."""
    domain = lead.get("domain")
    contacts = list(lead.get("contacts") or [])
    extra = {"context": "", "team_size": None}
    if not domain:
        return contacts, extra
    site_contacts, homepage = from_website(domain)
    contacts += site_contacts
    notes = [f"From their website: {homepage}"] if homepage else []
    if not lead.get("team_size"):
        # the job-board check may already have listed the roles; then save the second credit
        have_roles = "Open developer roles" in (lead.get("context") or "")
        extra["team_size"], note = apollo_company(domain, log, want_jobs=not have_roles)
        notes.append(note)
    extra["context"] = "\n\n".join(n for n in notes if n)
    size = lead.get("team_size") or extra["team_size"] or 15  # still unknown: assume a small startup

    # Guess founder addresses only at companies of up to 200 people. At larger companies a guessed
    # CEO address is pointless: use a published inbox or apply through the listed role instead.
    if size <= 200:
        people = yc_founders(lead["signal_url"]) if lead.get("source") == "yc" else linkedin_founders(lead["name"])
        if people and has_mx(domain):
            for p in people:
                first = first_name(p["name"])
                if first:
                    contacts.append({**p, "name": INVISIBLE_RE.sub("", p["name"]).strip(),
                                     "email": f"{first}@{domain}", "conf": "guess", "src": "pattern"})
    elif not contacts:
        log(f"  {size} people and no published hiring inbox: apply through the role link instead")

    unique = {}
    for c in sorted(contacts, key=lambda c: rank(c, size), reverse=True):
        unique.setdefault(c["email"].lower(), c)
    return list(unique.values()), extra
