"""Find who to email at a company, and pick the best recipient for its size.

Candidates: the person who posted the internship, named people on the company website, GitHub committers and
addresses found on the web (see emails.py), Hunter's people, YC founders, and founders / engineers / recruiters
found on LinkedIn. People without an address get the company's email format when it is known ("pattern"), else a
first-name@domain guess. General inboxes (hello@, info@) are never used; careers@ only when no person is found.
The post author wins; otherwise the LLM picks the most relevant person and says why, and the chosen address is then
checked with the mail server and, if still uncertain, the free-tier finder services. Apollo (if APOLLO_API_KEY is set)
supplies the headcount (companies over the size limit are dropped) and open roles.
"""
import html
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor

import dns.resolver

import db
import emails
import llm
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
                continue  # hello@ / info@ are support inboxes nobody reads for this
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


RELEVANT_RE = re.compile(r"founder|ceo|cto|chief|head|engineer|developer|sde|tech lead|architect|recruit|talent|"
                         r"\bhr\b|human resources|people|hiring", re.I)


def works_at(role, core):
    """'CTO at Acme Labs' / 'Engineer @Acme' / 'Founder, Acme | ...' -> True for core 'acme'. A segment of the role must
    start with the company name, so 'Recruiter at Priority Dispatch' does not count as working at Dispatch."""
    if not core:
        return False
    for seg in re.split(r"\s+at\s+|@|,|\||\s[-–]\s|\band\b", role, flags=re.I):
        if re.sub(r"[^a-z0-9]", "", seg.lower()).startswith(core):
            return True
    return False


def linkedin_people(company):
    """People at the company from LinkedIn result titles like 'Jane Doe - Senior Engineer - Acme | LinkedIn':
    founders, engineers and leads, recruiters / HR. The company must appear in the role part of the title."""
    people, seen = [], set()
    core = re.sub(r"[^a-z0-9]", "", company.lower())
    queries = [f'site:linkedin.com/in "{company}" (founder OR CTO OR "head of engineering" OR "engineering manager")',
               f'site:linkedin.com/in "{company}" ("software engineer" OR "backend engineer" OR "tech lead" OR SDE)',
               f'site:linkedin.com/in "{company}" (recruiter OR "talent acquisition" OR HR OR "people operations")']
    for q in queries:
        for r in search(q, 6):
            title = INVISIBLE_RE.sub("", r["title"])
            m = re.match(r"^([^-–|]{3,40}?)\s*[-–]\s*(.+?)(\s*\|\s*LinkedIn)?$", title)
            if not m or "linkedin.com/in" not in r["url"]:
                continue
            name, role = m.group(1).strip(), m.group(2).strip()
            if name.lower() in seen or not works_at(role, core) \
                    or FORMER_RE.search(role) or not RELEVANT_RE.search(f"{role} {r['snippet'][:120]}"):
                continue
            seen.add(name.lower())
            people.append({"name": name, "title": role[:70]})
    return people[:8]


def first_name(full_name):
    """'T. Patrick Walsh' -> 'patrick'; returns '' when no usable first name."""
    for token in emails.ascii_name(INVISIBLE_RE.sub("", full_name)).split():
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
    """Fallback order when the LLM pick fails: post author, then by company size, then confidence."""
    title = contact.get("title") or ""
    founder, eng, hr = FOUNDER_RE.search(title), ENG_RE.search(title), HR_RE.search(title)
    role = (3 if founder else 2 if eng else 1 if hr else 0) if size <= 30 else (3 if hr or eng else 2 if founder else 0)
    conf = {"verified": 3, "found": 2, "pattern": 1.5, "guess": 1}.get(contact["conf"], 1)
    return role * 2 + conf + (10 if contact.get("src") == "post" else 0)


PICK_PROMPT = """A student is cold-emailing a startup to ask for a remote developer internship. Pick the ONE person
(or inbox) most likely to read the email and act on it. There is no fixed rule: at a tiny team a founder or CTO
usually decides; at a larger startup a recruiter, talent or HR person, or an engineering lead / senior engineer in
the relevant team often handles interns; a careers inbox is only a last resort when no suitable person is listed.
Address quality, best first: verified (mail server or finder confirmed it), found (seen in public: GitHub commits, the
web, a job post), pattern (company's known email format), guess. Prefer the better address when people are equally relevant.
Return JSON: {"pick": <number>, "reason": "<one short sentence>"}"""


def pick(lead, contacts, size, log):
    """Returns (index of the best contact, reason)."""
    if any(c.get("src") == "post" for c in contacts):
        return next(i for i, c in enumerate(contacts) if c.get("src") == "post"), "Posted the internship"
    if len(contacts) == 1:
        return 0, "Only contact found"
    listing = "\n".join(f'{i}. {c["name"] or "-"} | {c["title"]} | {c["email"]} ({c["conf"]})'
                        for i, c in enumerate(contacts))
    facts = f'Company: {lead["name"]}, about {size or "unknown"} people. Internship: {lead.get("role") or "developer intern"}.'
    try:
        out = llm.chat_json(PICK_PROMPT, f"{facts}\n{listing}", max_tokens=600, log=log)
        i = int(out["pick"])
        if 0 <= i < len(contacts):
            return i, str(out.get("reason") or "")[:160]
    except llm.BudgetExceeded:
        raise
    except Exception:
        pass
    best = max(range(len(contacts)), key=lambda i: rank(contacts[i], size or 15))
    return best, "Best match by title"


def _resolve(c, domain, company, log):
    """Make the chosen contact's address as certain as possible: mail-server check, then finder services."""
    if c["conf"] == "verified":
        return
    tries = [c["email"]] if c["conf"] == "found" else list(dict.fromkeys(filter(None, [c["email"]] + [
        emails.apply(p, c["name"], domain) for p in ("{first}", "{first}.{last}", "{f}{last}", "{first}{last}")])))
    if tries:
        checked = emails.smtp_check(domain, tries)
        ok = [e for e in tries if checked[e]]
        if ok:
            c.update(email=ok[0], conf="verified", how=f'{c.get("how") or "format guess"}, mail server confirmed')
            return
        if c["conf"] == "found" or (c["conf"] == "pattern" and checked[c["email"]] is None):
            return  # public addresses and a known company format are good enough when the server will not say
    if not c.get("name") or c.get("src") == "website":
        return
    for service, find in (("Prospeo", lambda: emails.prospeo_find(domain, c["name"], company)),
                          ("Hunter", lambda: emails.hunter_find(domain, c["name"])),
                          ("Snov.io", lambda: emails.snov_find(domain, c["name"]))):
        hit = find()
        if hit:
            c.update(email=hit[0], conf="verified" if hit[1] else "found", how=service)
            log(f"  {service} found {hit[0]}")
            return


def find(lead, log, max_team=200):
    """Returns (contacts with the chosen one first, extra) where extra has 'context', 'team_size' and 'reason'."""
    domain = lead.get("domain")
    contacts = []
    for c in lead.get("contacts") or []:  # posts sometimes give "a@x.com / b@gmail.com"; keep the first real address
        if c.get("src", "post") != "post":
            continue  # left over from an earlier contact search; rebuild those
        found = EMAIL_RE.findall(c.get("email") or "")
        contacts.append({**c, "email": found[0] if found else "", "how": "in the post" if found else ""})
    extra = {"context": "", "team_size": None, "reason": ""}
    if not domain:
        contacts = [c for c in contacts if c.get("email")]
        return contacts, extra
    notes = []
    if not lead.get("team_size"):
        # the job-board check may already have listed the roles; then save the second credit
        have_roles = "Open developer roles" in (lead.get("context") or "")
        extra["team_size"], note = apollo_company(domain, log, want_jobs=not have_roles)
        notes.append(note)
    size = lead.get("team_size") or extra["team_size"]
    if size and size > max_team:
        extra["context"] = "\n\n".join(n for n in notes if n)
        return [], extra  # the caller marks it as too big

    site_contacts, homepage = from_website(domain)
    if homepage:
        notes.insert(0, f"From their website: {homepage}")
    extra["context"] = "\n\n".join(n for n in notes if n)
    inboxes = [{**c, "how": "company website"} for c in site_contacts if not c["name"]]
    contacts += [{**c, "how": "company website"} for c in site_contacts if c["name"]]

    # people with a real address: GitHub committers and addresses mentioned on the web
    for p in emails.github_people(domain, lead["name"], log):
        contacts.append({"name": p["name"], "title": f'Commits to their GitHub ({p["commits"]} recent commits)',
                         "email": p["email"], "conf": "found", "src": "github", "how": "GitHub commit"})
    for e in emails.web_emails(domain):
        contacts.append({"name": e.split("@")[0].split(".")[0].title(), "title": "Address found on the web",
                         "email": e, "conf": "found", "src": "web", "how": "Google result"})
    known = [(c["name"], c["email"]) for c in contacts if c.get("email") and c.get("name") and c["conf"] != "guess"]
    fmt = emails.infer_pattern(known)
    if not fmt:  # nothing public yet: one Hunter credit gives the format and named people
        fmt, hpeople = emails.hunter_domain(domain, log)
        for p in hpeople:
            contacts.append({"name": p["name"], "title": p["title"] or "Listed by Hunter", "email": p["email"],
                             "conf": "verified" if p["verified"] else "found", "src": "hunter", "how": "Hunter"})

    people = [{**p, "src": "yc"} for p in (yc_founders(lead["signal_url"]) if lead.get("source") == "yc" else [])]
    people += [{**p, "src": "linkedin"} for p in linkedin_people(lead["name"])]
    mx = has_mx(domain)
    for p in people:
        name = INVISIBLE_RE.sub("", p["name"]).strip()
        same = next((c for c in contacts if c.get("email") and same_name(c.get("name"), name)), None)
        if same:  # LinkedIn gives the better title for someone we already have an address for
            same.update(name=name, title=p["title"], src=p["src"])
            continue
        contacts.append({**p, "name": name, "email": "", "conf": "guess"})
    for c in contacts:  # people without an address: the company format if known, else first@domain
        if not c.get("email") and c.get("name") and mx:
            if fmt and emails.apply(fmt, c["name"], domain):
                c.update(email=emails.apply(fmt, c["name"], domain), conf="pattern", how=f"company format {fmt}")
            elif first_name(c["name"]):
                c.update(email=f'{first_name(c["name"])}@{domain}', how="first-name guess")
    unique = {}
    for c in contacts:
        if c.get("email"):
            unique.setdefault(c["email"].lower(), c)
    contacts = list(unique.values())[:12] or inboxes  # careers@ only when no person was found
    if not contacts:
        return [], extra
    best, extra["reason"] = pick(lead, contacts, size, log)
    contacts.insert(0, contacts.pop(best))
    _resolve(contacts[0], domain, lead["name"], log)
    extra["reason"] = f'{extra["reason"]} Address: {contacts[0].get("how") or "?"}.'.strip()
    return contacts, extra


def same_name(a, b):
    return emails.same_person(a or "", b or "")
