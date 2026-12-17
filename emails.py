"""Find and check a person's real address at a company, cheapest source first.

Free: commit emails in the company's public GitHub repos, Google results that mention "@domain", the company's
email format worked out from any real address, and asking the company's mail server whether an address exists
(SMTP RCPT, nothing is sent). Free-tier services, only when their key is in .env and only for the person we pick:
Hunter.io, Prospeo and Snov.io. Each service has a monthly credit cap kept in the settings table.
"""
import os
import random
import re
import smtplib
import string
import time
import unicodedata

import dns.resolver

import db
from sources import EMAIL_RE, http, search

GENERIC = {"hello", "hi", "hey", "contact", "info", "team", "support", "sales", "press", "privacy", "legal", "security",
           "noreply", "no-reply", "abuse", "billing", "help", "media", "partners", "admin", "webmaster", "example",
           "name", "email", "you", "office", "marketing", "careers", "career", "jobs", "job", "hr", "hiring", "talent",
           "recruiting", "people", "join", "work", "founders", "founder", "humans", "connect", "feedback", "dev", "git",
           "ops", "devops", "bot", "ci", "github", "root", "mail", "accounts", "account"}

PATTERNS = ["{first}", "{first}.{last}", "{first}{last}", "{f}{last}", "{first}_{last}", "{first}{l}", "{f}.{last}",
            "{last}", "{last}.{first}", "{first}-{last}", "{last}{f}"]


def ascii_name(name):
    """'Joaquín Mikołaj' -> 'Joaquin Mikolaj'."""
    name = (name or "").translate(str.maketrans("łŁøØđĐßæ", "lLoOdDsa"))
    return unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()


def name_parts(full_name):
    """'Prithvi Raj Singh' -> ('prithvi', 'singh'); last is '' for a single name."""
    tokens = [re.sub(r"[^a-z]", "", t.lower()) for t in ascii_name(full_name).split()]
    tokens = [t for t in tokens if len(t) >= 2]
    if not tokens:
        return "", ""
    return tokens[0], tokens[-1] if len(tokens) > 1 else ""


def apply(pattern, full_name, domain):
    first, last = name_parts(full_name)
    if not first or ("{last}" in pattern or "{l}" in pattern) and not last:
        return ""
    local = pattern.format(first=first, last=last, f=first[:1], l=last[:1])
    return f"{local}@{domain}"


def infer_pattern(known):
    """known: [(full name, email)] at one domain. Returns the format most of them follow, or ''."""
    votes = {}
    for full_name, email in known:
        first, last = name_parts(full_name)
        local = email.split("@")[0].lower()
        if not first:
            continue
        for p in PATTERNS:
            if ("{last}" in p or "{l}" in p) and not last:
                continue
            if p.format(first=first, last=last, f=first[:1], l=last[:1]) == local:
                votes[p] = votes.get(p, 0) + 1
                break  # first (simplest) matching format wins for this person
    return max(votes, key=votes.get) if votes else ""


def same_person(a, b):
    fa, la = name_parts(a)
    fb, lb = name_parts(b)
    return bool(fa) and fa == fb and (not la or not lb or la == lb)


def personal(email, domain):
    local, _, host = email.lower().partition("@")
    return host == domain and local not in GENERIC and not local.isdigit() and len(local) >= 2


# --- monthly credit caps for the paid-tier services -------------------------------------------------------------

def spend(service, default_cap):
    """True if one more credit of `service` fits this month's cap (and records it)."""
    month = time.strftime("%Y-%m")
    used = db.get_setting(f"credits_{service}") or {}
    used = used if used.get("month") == month else {"month": month, "used": 0}
    if used["used"] >= int(os.getenv(f"{service.upper()}_MONTHLY_CREDITS", str(default_cap))):
        return False
    used["used"] += 1
    db.set_setting(f"credits_{service}", used)
    return True


# --- GitHub commit emails ---------------------------------------------------------------------------------------

_github_off = False


def _gh(path, params=None):
    global _github_off
    if _github_off:
        return None
    headers = {"Accept": "application/vnd.github+json"}
    if os.getenv("GITHUB_TOKEN"):
        headers["Authorization"] = f'Bearer {os.getenv("GITHUB_TOKEN")}'
    try:
        r = http.get(f"https://api.github.com{path}", params=params, headers=headers, timeout=10)
    except Exception:
        return None
    if r.status_code in (403, 429) and r.headers.get("x-ratelimit-remaining") == "0":
        _github_off = True  # hourly limit hit (60/h without a token); skip GitHub for the rest of the run
        return None
    return r.json() if r.status_code == 200 else None


def github_people(domain, company, log=print):
    """People who commit to the company's public repos with an @domain address: [{name, email, commits}]."""
    label = domain.split(".")[0]
    slugs = [label, re.sub(r"[^a-z0-9-]", "", company.lower().replace(" ", "-")), re.sub(r"[^a-z0-9]", "", company.lower())]
    hits = (_gh("/search/users", {"q": f"{company} type:org", "per_page": 3}) or {}).get("items") or []
    slugs += [h["login"] for h in hits]
    org = None
    for slug in dict.fromkeys(s for s in slugs if s):
        info = _gh(f"/orgs/{slug}")
        if info and domain in f'{info.get("blog") or ""} {info.get("email") or ""}'.lower():
            org = slug
            break
    if not org:
        return []
    repos = [r for r in _gh(f"/orgs/{org}/repos", {"sort": "pushed", "per_page": 6}) or [] if not r.get("fork")][:4]
    found = {}
    for repo in repos:
        for c in _gh(f'/repos/{repo["full_name"]}/commits', {"per_page": 50}) or []:
            author = (c.get("commit") or {}).get("author") or {}
            email = (author.get("email") or "").lower()
            if personal(email, domain) and "bot" not in (author.get("name") or "").lower():
                p = found.setdefault(email, {"name": author.get("name") or "", "email": email, "commits": 0})
                p["commits"] += 1
    if found:
        log(f"  GitHub ({org}): {len(found)} commit address(es)")
    return sorted(found.values(), key=lambda p: -p["commits"])


# --- addresses mentioned on the web -----------------------------------------------------------------------------

def web_emails(domain):
    """Personal @domain addresses that appear in Google results (blogs, talks, press, old job posts)."""
    found = []
    for r in search(f'"@{domain}"', 10):
        for email in EMAIL_RE.findall(f'{r["title"]} {r["snippet"]}'):
            email = email.lower().strip(".")
            if personal(email, domain) and email not in found:
                found.append(email)
    return found


# --- mail-server check ------------------------------------------------------------------------------------------

def smtp_check(domain, emails):
    """Ask the domain's mail server whether each address exists; nothing is sent.
    Returns {email: True/False/None}; None when the server accepts everything (catch-all) or refuses to say."""
    result = {e: None for e in emails}
    try:
        mx = sorted(dns.resolver.resolve(domain, "MX", lifetime=5), key=lambda r: r.preference)[0]
        s = smtplib.SMTP(mx.exchange.to_text().rstrip("."), 25, timeout=10)
        s.helo("mail.example.com")
        s.mail("")
        fake = "".join(random.choices(string.ascii_lowercase, k=12)) + f"@{domain}"
        if s.rcpt(fake)[0] == 250:
            s.quit()
            return result  # catch-all: every address looks valid
        for e in emails:
            result[e] = {250: True, 251: True, 550: False, 551: False, 553: False}.get(s.rcpt(e)[0])
        s.quit()
    except Exception:
        return {e: None for e in emails}
    if emails and all(v is False for v in result.values()):
        return {e: None for e in emails}  # some servers (e.g. Outlook) reject every probe
    return result


# --- free-tier finder services (key-gated, credit-capped) -------------------------------------------------------

def hunter_domain(domain, log=print):
    """Hunter domain search (1 credit): (format, [people with their address and position])."""
    key = os.getenv("HUNTER_API_KEY")
    if not key or not spend("hunter", 45):
        return "", []
    try:
        d = http.get("https://api.hunter.io/v2/domain-search", params={"domain": domain, "api_key": key}).json()["data"]
    except Exception:
        return "", []
    people = [{"name": f'{e.get("first_name") or ""} {e.get("last_name") or ""}'.strip(), "email": e["value"].lower(),
               "title": e.get("position") or "", "verified": (e.get("verification") or {}).get("status") == "valid"}
              for e in d.get("emails") or [] if e.get("type") == "personal" and e.get("value")]
    fmt = (d.get("pattern") or "")
    log(f"  Hunter: format {fmt or '?'}, {len(people)} people")
    return fmt, people


def hunter_find(domain, full_name):
    key = os.getenv("HUNTER_API_KEY")
    first, last = name_parts(full_name)
    if not key or not first or not spend("hunter", 45):
        return None
    try:
        d = http.get("https://api.hunter.io/v2/email-finder", params={"domain": domain, "first_name": first,
                                                                      "last_name": last, "api_key": key}).json()["data"]
        return (d["email"].lower(), (d.get("score") or 0) >= 80) if d.get("email") else None
    except Exception:
        return None


def prospeo_find(domain, full_name, company):
    key = os.getenv("PROSPEO_API_KEY")
    first, last = name_parts(full_name)
    if not key or not first or not last or not spend("prospeo", 90):
        return None
    try:
        r = http.post("https://api.prospeo.io/enrich-person", headers={"X-KEY": key},
                      json={"only_verified_email": True, "data": {"first_name": first, "last_name": last,
                                                                    "company_name": company, "company_website": domain}})
        email = ((r.json().get("person") or {}).get("email") or {}).get("email")
        return (email.lower(), True) if email and EMAIL_RE.fullmatch(email) else None
    except Exception:
        return None


def snov_find(domain, full_name):
    cid, secret = os.getenv("SNOV_CLIENT_ID"), os.getenv("SNOV_CLIENT_SECRET")
    first, last = name_parts(full_name)
    if not cid or not secret or not first or not last or not spend("snov", 45):
        return None
    try:
        token = http.post("https://api.snov.io/v1/oauth/access_token", data={
            "grant_type": "client_credentials", "client_id": cid, "client_secret": secret}).json()["access_token"]
        auth = {"Authorization": f"Bearer {token}"}
        start = http.post("https://api.snov.io/v2/emails-by-domain-by-name/start", headers=auth,
                          json={"rows": [{"first_name": first, "last_name": last, "domain": domain}]}).json()
        task = start.get("data", {}).get("task_hash") or start.get("task_hash")
        for _ in range(6):
            time.sleep(2)
            res = http.get("https://api.snov.io/v2/emails-by-domain-by-name/result", headers=auth,
                           params={"task_hash": task}).json()
            if res.get("status") == "completed":
                for row in res.get("data") or []:
                    for e in row.get("result") or []:
                        if e.get("email"):
                            return e["email"].lower(), e.get("smtp_status") == "valid"
                return None
    except Exception:
        return None
    return None
