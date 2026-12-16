"""Discovery sources. Each returns candidate leads ranked best-first; the pipeline keeps the new ones.

A lead is a dict: name, domain, website, description, location, team_size, source,
signal (why now), signal_url, context (text for the LLM), contacts (optional).
"""
import html
import os
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

import llm

http = httpx.Client(
    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126 Safari/537.36"},
    timeout=15, follow_redirects=True,
)

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.[a-zA-Z]{2,}")
FREEMAIL = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "proton.me", "protonmail.com", "icloud.com"}
JUNIOR_RE = re.compile(r"\b(intern(ship)?s?|junior|new[- ]grads?|entry[- ]level|graduates?|early[- ]career|"
                       r"freshers?|trainee|sde[- ]?1|0-[12] years?)\b", re.I)
DEV_RE = re.compile(r"\b(engineer|developer|software|sde|backend|front-?end|full-?stack|programmer|devops|"
                    r"machine learning)\b", re.I)
SENIOR_RE = re.compile(r"\b(senior|sr|staff|principal|lead|head|director|manager|vp|architect)\b", re.I)
# hosts that are job boards / link tools / app hosting, never the company's own site
NOT_COMPANY_RE = re.compile(
    r"(^|\.)(lever\.co|greenhouse\.io|ashbyhq\.com|workable\.com|linkedin\.com|notion\.site|notion\.so|google\.com|"
    r"forms\.gle|bit\.ly|github\.com|github\.io|vercel\.app|wellfound\.com|angel\.co|ycombinator\.com|"
    r"workatastartup\.com|gem\.com|rippling\.com|breezy\.hr|bamboohr\.com|smartrecruiters\.com|teamtailor\.com|"
    r"recruitee\.com|myworkdayjobs\.com|x\.com|twitter\.com)$")
# --- remote-only filtering: the candidate works remotely from India --------------------------
REMOTE_RE = re.compile(r"\bremote\b", re.I)
NOT_REMOTE_RE = re.compile(r"\b(no|not|non)[- ]remote\b|\bremote\s+not\s+(possible|available)", re.I)
# "Remote (US)", "Remote - Europe", "remote, US only": remote but closed to someone in India
_ELSEWHERE = (r"us|usa|u\.s\.?|united states|uk|u\.k\.|united kingdom|eu|europe|european|canada|north america|"
              r"americas|amer|latam|emea|germany|france|spain|brazil|mexico|australia|est|pst|cet")
RESTRICTED_RE = re.compile(rf"remote\W{{0,4}}({_ELSEWHERE})\b|\b({_ELSEWHERE})\W{{0,3}}(only\W{{0,3}})?remote", re.I)
# titles like "Software Engineer (USA)", "Frontend Dev - Canada only"
TITLE_ELSEWHERE_RE = re.compile(rf"\(\s*(remote\W+)?({_ELSEWHERE})\b[^)]*\)|\b({_ELSEWHERE})\W+only\b", re.I)
NOT_DEV_RE = re.compile(r"\b(sales|solutions?|customer|success|account|pre-?sales|partner|recruit)", re.I)
OPEN_TO_INDIA_RE = re.compile(r"\b(india|worldwide|anywhere|global(ly)?|apac|asia|international|any (country|location))\b",
                              re.I)


def remote_from_india(text):
    """True when `text` describes a remote role someone in India can take."""
    if not REMOTE_RE.search(text or "") or NOT_REMOTE_RE.search(text):
        return False
    return not RESTRICTED_RE.search(text) or bool(OPEN_TO_INDIA_RE.search(text))


def text_of(markup):
    return BeautifulSoup(markup or "", "html.parser").get_text(" ", strip=True)


def domain_of(url):
    if not url:
        return ""
    host = urlparse(url if "//" in url else "//" + url).netloc.lower().split(":")[0]
    return host.removeprefix("www.")


def keyword_hits(text, profile):
    t = text.lower()
    return sum(1 for k in profile.get("keywords", [])
               if re.search(rf"(?<![a-z0-9]){re.escape(k.lower())}(?![a-z0-9])", t))


NAME_SUFFIX_RE = re.compile(r"\b(labs?|ai|technologies|technology|tech|inc|ltd|llc|pvt|limited)\b\.?", re.I)
HINT_STOP = {"startup", "company", "platform", "based", "powered", "for", "and", "the", "of", "to", "in", "an",
             "with", "firm", "brand", "new", "that", "its", "their", "from"}


def resolve_domain(name, hint=""):
    """Company name -> website domain.

    Without a hint: Clearbit's free autocomplete, exact name matches only.
    With a hint (what the company does): also tries name.ai/.com/... and keeps the first candidate whose
    homepage actually talks about the hinted things, so a same-named company is not picked by mistake.
    """
    norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())
    candidates = []
    try:
        suggestions = http.get("https://autocomplete.clearbit.com/v1/companies/suggest", params={"query": name}).json()
        candidates = [s["domain"] for s in suggestions if norm(s["name"]) == norm(name)]
    except Exception:
        pass
    words = [w for w in dict.fromkeys(re.findall(r"[a-z]{2,}", hint.lower())) if w not in HINT_STOP]
    if not words:
        return candidates[0] if candidates else ""

    core = norm(NAME_SUFFIX_RE.sub("", name))
    for slug in dict.fromkeys([norm(name), core]):
        if len(slug) >= 4:
            candidates += [slug + tld for tld in (".ai", ".com", ".io", ".in", ".co")]
    if os.getenv("SERPER_API_KEY"):
        candidates += [d for d in (domain_of(r["url"]) for r in search(f"{name} {hint} official website", 5))
                       if core and core in norm(d)]
    candidates = list(dict.fromkeys(candidates))

    def talks_about_it(domain):
        try:
            r = http.get(f"https://{domain}", timeout=6)
            page = text_of(r.text).lower() if r.status_code == 200 else ""
        except Exception:
            return False
        return sum(bool(re.search(rf"\b{re.escape(w)}\b", page)) for w in words) >= min(2, len(words))

    with ThreadPoolExecutor(8) as pool:
        for domain, good in zip(candidates, pool.map(talks_about_it, candidates)):
            if good:
                return domain
    return ""


def search(query, n=10, recent=False):
    """Web search. Serper (Google) when SERPER_API_KEY is set, else best-effort free search."""
    try:
        key = os.getenv("SERPER_API_KEY")
        if key:
            body = {"q": query, "num": n, **({"tbs": "qdr:m"} if recent else {})}
            r = http.post("https://google.serper.dev/search", json=body, headers={"X-API-KEY": key})
            r.raise_for_status()
            return [{"title": o.get("title", ""), "url": o.get("link", ""), "snippet": o.get("snippet", "")}
                    for o in r.json().get("organic", [])]
        from ddgs import DDGS
        res = DDGS().text(query, max_results=n, **({"timelimit": "m"} if recent else {}))
        return [{"title": x["title"], "url": x["href"], "snippet": x["body"]} for x in res]
    except Exception:
        return []


def site_mentions_remote(domain):
    """Does the company's homepage, careers or jobs page say it works remotely?"""
    for path in ("", "/careers", "/jobs"):
        try:
            r = http.get(f"https://{domain}{path}", timeout=8)
            if r.status_code == 200 and remote_from_india(text_of(r.text)):
                return True
        except Exception:
            pass
    return False


# --- YC directory: companies flagged as hiring ---------------------------------------------

def yc(profile, log, max_team=200):
    data = http.get("https://yc-oss.github.io/api/companies/hiring.json").json()
    ranked = []
    for c in data:
        where = " ".join(c.get("regions") or []) + " " + (c.get("all_locations") or "")
        # only companies YC lists as fully remote ("Partly Remote" is hybrid), up to the team-size limit
        if c.get("status") != "Active" or "Fully Remote" not in (c.get("regions") or []) \
                or (c.get("team_size") or 0) > max_team:
            continue
        text = f'{c["one_liner"]} {c["long_description"]} {" ".join(c.get("tags") or [])}'
        score = keyword_hits(text, profile) + (3 if "india" in where.lower() else 0)
        ranked.append((score, c.get("launched_at") or 0, c, text))
    ranked.sort(key=lambda t: t[:2], reverse=True)
    return [{
        "name": c["name"], "domain": domain_of(c["website"]), "website": c["website"],
        "description": c["one_liner"], "location": c.get("all_locations"), "team_size": c.get("team_size"),
        "source": "yc", "signal": f'YC {c["batch"]}, marked as hiring', "signal_url": c["url"],
        "context": text[:1500],
    } for _, _, c, text in ranked]


# --- Hacker News "Who is hiring?" ----------------------------------------------------------

def hn(profile, log):
    stories = http.get("https://hn.algolia.com/api/v1/search_by_date",
                       params={"tags": "story,author_whoishiring", "hitsPerPage": 6}).json()["hits"]
    story = next(s for s in stories if s["title"].startswith("Ask HN: Who is hiring"))
    hits = http.get("https://hn.algolia.com/api/v1/search_by_date",
                    params={"tags": f'comment,story_{story["objectID"]}', "hitsPerPage": 1000}).json()["hits"]
    ranked = []
    for h in hits:
        if str(h.get("parent_id")) != str(story["objectID"]):
            continue  # replies, not job posts
        raw = html.unescape(h.get("comment_text") or "")  # hrefs arrive entity-encoded
        text = text_of(raw)
        head = text_of(raw.split("<p>")[0])
        if "|" not in head or not remote_from_india(head):  # the first line carries the location
            continue
        if not re.search(r"\bintern(ship)?s?\b", text, re.I):
            continue
        junior = bool(JUNIOR_RE.search(text))
        emails = list(dict.fromkeys(EMAIL_RE.findall(text)))
        sites = [d for d in map(domain_of, re.findall(r'href="([^"]+)"', raw)) if not NOT_COMPANY_RE.search(d)]
        domain = next((e.split("@")[1].lower() for e in emails if e.split("@")[1].lower() not in FREEMAIL), "") \
            or (sites[0] if sites else "")
        name = re.sub(r"\s*\(.*?\)|https?://\S+", "", head.split("|")[0]).strip(" -:")[:60]
        ranked.append((junior * 3 + keyword_hits(text, profile), {
            "name": name, "domain": domain, "website": f"https://{domain}" if domain else None,
            "description": head[:300], "location": None, "team_size": None,
            "source": "hn", "signal": f'Posted in HN "{story["title"][8:]}"',
            "signal_url": f'https://news.ycombinator.com/item?id={h["objectID"]}',
            "context": text[:1500],
            "contacts": [{"name": "", "title": "Email in hiring post", "email": e, "conf": "found", "src": "post"}
                         for e in emails[:2]],
        }))
    ranked.sort(key=lambda t: t[0], reverse=True)
    leads = [lead for _, lead in ranked[:40]]
    for lead in leads:
        if not lead["domain"]:
            lead["domain"] = resolve_domain(lead["name"])
            lead["website"] = f'https://{lead["domain"]}' if lead["domain"] else None
    return leads


# --- Product Hunt launches (needs PRODUCT_HUNT_TOKEN) ---------------------------------------

PH_QUERY = """query($after: DateTime!) { posts(first: 50, order: VOTES, postedAfter: $after) { edges { node {
  name tagline website url votesCount topics(first: 6) { edges { node { name } } } } } } }"""
PH_TECH_RE = re.compile(r"developer|artificial intelligence|\bai\b|saas|software|open source|api|engineering|"
                        r"productivity|data|no-code|fintech|tech", re.I)


def producthunt(profile, log):
    """Products launched in the last 7 days; the team must be shown to hire remotely (checked later)."""
    import datetime
    token = os.getenv("PRODUCT_HUNT_TOKEN")
    if not token:
        log("  Skipped: set PRODUCT_HUNT_TOKEN in .env (free developer token from producthunt.com/v2/oauth/applications).")
        return []
    after = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=7)).isoformat()
    r = http.post("https://api.producthunt.com/v2/api/graphql", json={"query": PH_QUERY, "variables": {"after": after}},
                  headers={"Authorization": f"Bearer {token}"})
    r.raise_for_status()
    ranked = []
    for edge in r.json()["data"]["posts"]["edges"]:
        p = edge["node"]
        topics = ", ".join(t["node"]["name"] for t in p["topics"]["edges"])
        if not PH_TECH_RE.search(topics):
            continue
        ranked.append((keyword_hits(f'{p["tagline"]} {topics}', profile), p["votesCount"], p, topics))
    ranked.sort(key=lambda t: t[:2], reverse=True)
    leads = []
    for _, votes, p, topics in ranked[:25]:
        try:  # the website field is a Product Hunt redirect; follow it to the real site
            domain = domain_of(str(http.get(p["website"], timeout=10).url))
        except Exception:
            domain = ""
        if not domain or "producthunt.com" in domain:
            domain = resolve_domain(p["name"], hint=p["tagline"])
        if not domain:
            continue
        leads.append({
            "name": p["name"], "domain": domain, "website": f"https://{domain}", "description": p["tagline"],
            "location": None, "team_size": None, "source": "producthunt",
            "signal": f'Launched on Product Hunt this week ({votes} upvotes)', "signal_url": p["url"],
            "context": f'{p["tagline"]}. Topics: {topics}', "needs_remote_proof": True,
        })
    return leads


# --- Hiring posts found by web search (LinkedIn, X, Reddit) -> LLM extraction ---------------

def _post_leads(results, source, log):
    """Turn search results that are hiring posts into leads, keeping only remote roles open to India."""
    out = llm.chat_json(
        "These are search results for social posts about hiring. Extract only posts where a specific startup or "
        "small company is hiring developer INTERNS for REMOTE work. Skip full-time-only roles, unpaid roles, on-site or "
        "hybrid roles, remote roles limited to countries other than India, job aggregators, staffing agencies, "
        "courses and posts by job seekers. Use only what the text says; leave a field empty if absent. "
        'Return JSON: {"items":[{"i":<result number>,"company":"<name>","role":"<role>",'
        '"poster":"<person who posted>","poster_title":"<their title if stated>","email":"<email in the text>","stipend":"<stipend if stated>"}]}',
        "\n".join(f'{i}. {r["title"]} :: {r["snippet"]}' for i, r in enumerate(results)),
        max_tokens=2500, log=log,
    )
    leads = []
    for it in out.get("items", []):
        try:
            r = results[int(it["i"])]
        except (KeyError, ValueError, IndexError, TypeError):
            continue
        name = str(it.get("company", "")).strip()
        if not name:
            continue
        if str(it.get("poster") or "").strip().lower() in {"unknown", "n/a", "none", "-"}:
            it["poster"] = ""
        text = f'{r["title"]} {r["snippet"]}'
        email = next(iter(EMAIL_RE.findall(str(it.get("email") or ""))), "")
        if email.lower() not in text.lower():
            email = ""  # never trust an email the model did not copy from the text
        edomain = email.split("@")[1].lower() if email else ""
        domain = edomain if edomain and edomain not in FREEMAIL else resolve_domain(name)
        leads.append({
            "name": name, "domain": domain, "website": f"https://{domain}" if domain else None,
            "description": None, "location": "Remote", "team_size": None,
            "source": source, "signal": f'Remote internship post: {it.get("role") or "developer intern"}',
            "signal_url": r["url"], "stipend": it.get("stipend") or "",
            "context": text[:1500],
            # the poster is the best person to write to; without an email in the post, contacts.find guesses one
            "contacts": [{"name": it.get("poster") or "", "title": it.get("poster_title") or "Posted the internship",
                          "email": email, "conf": "found" if email else "guess", "src": "post"}]
            if email or it.get("poster") else [],
        })
    return leads


def _search_all(queries, log):
    if not os.getenv("SERPER_API_KEY"):
        log("  Note: without SERPER_API_KEY this uses free search, which usually returns nothing.")
    results = {}
    for query in queries:
        for r in search(query, 10, recent=True):
            results.setdefault(r["url"], r)
    return list(results.values())[:30]


def social(profile, log):
    """LinkedIn and X posts about remote developer internships."""
    roles = (profile.get("target_roles") or ["software engineer"])[:3]
    queries = ['site:linkedin.com/posts "hiring" "remote" intern (backend OR "software engineer" OR developer) stipend',
               'site:linkedin.com/posts "we are hiring" "remote internship" (developer OR engineering)',
               'site:linkedin.com/posts startup hiring "intern" remote (backend OR "full stack") "DM" OR "email"']
    queries += [f'site:linkedin.com/posts "hiring" "remote" "{r}" intern' for r in roles[:2]]
    queries.append('(site:x.com OR site:twitter.com) "hiring" remote intern (backend OR engineer) startup')
    results = _search_all(queries, log)
    return _post_leads(results, "social", log) if results else []


def reddit(profile, log):
    """Reddit hiring threads (Reddit blocks direct API access, so this goes through web search)."""
    roles = (profile.get("target_roles") or ["software engineer"])[:2]
    queries = ['site:reddit.com/r/developersIndia hiring remote intern stipend',
               'site:reddit.com/r/forhire "[Hiring]" remote intern developer',
               'site:reddit.com/r/startups hiring remote intern developer',
               'site:reddit.com/r/internships remote software intern startup']
    results = _search_all(queries, log)
    return _post_leads(results, "reddit", log) if results else []


