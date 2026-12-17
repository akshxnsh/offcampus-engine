"""Discovery sources. Each returns candidate leads ranked best-first; the pipeline keeps the new ones.

A lead is a dict: name, domain, website, description, location, team_size, source,
signal (why now), signal_url, context (text for the LLM), contacts (optional).
"""
import html
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

import db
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


GENERIC_HINT = {"ai", "native", "software", "app", "apps", "tool", "tools", "solution", "solutions", "enterprise",
                "data", "digital", "technology", "tech", "service", "services", "online", "business", "management",
                "system", "systems", "smart", "cloud", "teams", "users", "customers", "automation", "intelligence",
                "agent", "agents", "agentic", "product", "products", "security", "secure", "modern", "global",
                "provider", "helps", "using", "built", "developer", "developers", "api", "infrastructure"}


def resolve_domain(name, hint=""):
    """Company name -> website domain.

    Without a hint: Clearbit's free autocomplete, exact name matches only.
    With a hint (what the company does): candidates come from a Google search for the name plus the hint, Clearbit
    and name.ai/.com/... guesses. Each candidate's homepage must name the company and talk about the hinted things;
    the one that matches the hint best wins (for a distinctive name, a site at exactly name.tld is the fallback). Words every tech homepage uses ("AI", "data", "platform") count for
    little, so a same-named company in another business (hardshell.com, a body-armour maker, for Hardshell the AI
    security startup) loses to the right one, and nothing is returned rather than a wrong guess.
    """
    norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())
    clearbit = []
    try:
        suggestions = http.get("https://autocomplete.clearbit.com/v1/companies/suggest", params={"query": name}).json()
        clearbit = [s["domain"] for s in suggestions if norm(s["name"]) == norm(name)]
    except Exception:
        pass
    words = [w for w in dict.fromkeys(re.findall(r"[a-z]{2,}", hint.lower())) if w not in HINT_STOP]
    if not words:
        return clearbit[0] if clearbit else ""
    special = [w for w in words if w not in GENERIC_HINT]
    generic = [w for w in words if w in GENERIC_HINT]

    core = norm(NAME_SUFFIX_RE.sub("", name)) or norm(name)
    candidates = []
    def exact(d):
        """dealercopilot.ai for DealerCopilot; not easybites.in for Bites, not meetings.embo.org for Embo."""
        labels = d.split(".")
        if labels[-2] in ("co", "com", "org", "net", "ac") and len(labels) >= 3:
            labels = labels[:-1]  # name.co.in, name.com.au
        return len(labels) == 2 and norm(labels[0]) in (norm(name), core)
    if os.getenv("SERPER_API_KEY") and len(core) >= 3:
        for query in (f'"{name}" {hint}', f'"{name}" {" ".join(special[:3])} official website'):
            candidates += [d for d in (domain_of(r["url"]) for r in search(query, 8)) if exact(d)]
            if candidates:
                break  # Google results vary between runs; a second query only when the first found no site
    candidates += clearbit
    for slug in dict.fromkeys([norm(name), core]):
        if len(slug) >= 4:
            candidates += [slug + tld for tld in (".ai", ".com", ".io", ".co", ".in")]
    candidates = [d for d in dict.fromkeys(candidates) if d]
    # weak fallback, only for distinctive names (many companies share "Foil" or "Bites"): a site at exactly
    # name.tld whose homepage names the company, used when no candidate matches the description
    fallback = {d for d in candidates if exact(d)} if len(core) >= 7 else set()

    def has(page, w):
        return bool(re.search(rf"\b{re.escape(w)}s?\b", page))

    def score(domain):
        try:
            r = http.get(f"https://{domain}", timeout=8)
            html = r.text if r.status_code == 200 else ""
            # pages built by JavaScript have little text; their title and meta descriptions still say what they do
            meta = " ".join(re.findall(r'<meta[^>]+content="([^"]{20,})"', html))
            page = f"{text_of(html)} {meta}".lower()
        except Exception:
            return -1
        if core not in norm(page):
            return -1  # the homepage does not even name the company
        s_hits = sum(has(page, w) for w in special)
        g_hits = sum(has(page, w) for w in generic)
        if len(special) >= 2:
            enough = s_hits >= 2
        elif special:  # one specific word ("trust") is easy to hit by chance: also need a generic one
            enough = s_hits == 1 and (g_hits >= 1 or not generic)
        else:
            enough = g_hits >= min(2, len(generic))
        if enough:
            return 3 * s_hits + g_hits
        return 0 if domain in fallback else -1

    with ThreadPoolExecutor(8) as pool:
        scores = list(pool.map(score, candidates))
    best = max(range(len(candidates)), key=lambda i: (scores[i], -i), default=None)
    return candidates[best] if best is not None and scores[best] >= 0 else ""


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

POST_PROMPT = (
    "These are social posts about hiring. Extract only posts where a specific startup or small company is hiring "
    "developer INTERNS for REMOTE work. Skip full-time-only roles, unpaid roles, on-site or hybrid roles, remote roles "
    "limited to countries other than India, job aggregators, staffing agencies, courses and posts by job seekers. "
    "Use only what the text says; leave a field empty if absent. The company is the one hiring, not the poster's "
    "previous employer. "
    "Skip posts that do not name the hiring company. "
    'Return JSON: {"items":[{"i":<post number>,"company":"<name>","role":"<role>",'
    '"poster":"<person who posted>","poster_title":"<their title if stated>","email":"<email to apply to, copied '
    'exactly>","stipend":"<stipend if stated>"}]}')


def _post_leads(results, source, log, batch=10):
    """Turn hiring posts into leads, keeping only remote intern roles open to India. A result may carry 'author'
    and the full post text in 'snippet'; long posts go a few at a time to stay inside Groq's per-minute limit."""
    leads = []
    for start in range(0, len(results), batch):
        chunk = results[start:start + batch]
        out = llm.chat_json(POST_PROMPT, "\n\n".join(
            f'{i}. {"Posted by " + r["author"] + ": " if r.get("author") else ""}{r["title"]} :: {r["snippet"]}'
            for i, r in enumerate(chunk)), max_tokens=2500, log=log)
        for it in out.get("items", []):
            try:
                r = chunk[int(it["i"])]
            except (KeyError, ValueError, IndexError, TypeError):
                continue
            lead = _post_lead(it, r, source)
            if lead:
                leads.append(lead)
    return leads


GENERIC_COMPANY_RE = re.compile(r"^(unknown|confidential|stealth|n/?a|none|undisclosed)( (company|startup|client))?$|^(a|an|leading|our|top|"
                                r"reputed|well[- ]known)\b.*\b(company|startup|firm|client|organi[sz]ation)\b", re.I)


ORG_WORDS = {"jobs", "job", "internship", "internships", "intern", "interns", "hiring", "careers", "career", "remote",
             "solutions", "technologies", "technology", "tech", "pvt", "ltd", "limited", "llc", "inc", "labs", "hub",
             "network", "community", "global", "official", "team", "services", "software", "group", "india", "usa",
             "updates", "alerts", "opportunities", "freshers", "academy", "consulting", "systems", "digital", "ai"}


def is_person(poster, company):
    """'Abinash Panda' -> True; 'RemoteWoo', 'USA Tech Jobs & Internships', or the company's own page -> False."""
    words = re.findall(r"[^\W\d_]+\.?", poster)
    core, who = re.sub(r"[^a-z0-9]", "", company.lower()), re.sub(r"[^a-z0-9]", "", poster.lower())
    return 2 <= len(words) <= 4 and not any(w.lower().strip(".") in ORG_WORDS for w in words) \
        and not (core and (core in who or who in core))


def _post_lead(it, r, source):
    name = str(it.get("company", "")).strip()
    if not name:
        return None
    poster = str(it.get("poster") or "").strip()
    if poster.lower() in {"unknown", "n/a", "none", "-"}:
        poster = ""
    poster = poster or r.get("author") or ""
    if GENERIC_COMPANY_RE.search(name):
        return None
    if not is_person(poster, name):
        poster = ""  # a jobs page or the company's own page: there is no person to write to
    text = f'{r["title"]} {r["snippet"]}'
    in_text = [e.strip(".") for e in EMAIL_RE.findall(text)]
    email = next(iter(EMAIL_RE.findall(str(it.get("email") or ""))), "")
    if email.lower() not in text.lower():
        email = ""  # never trust an email the model did not copy from the text
    email = email or next(iter(in_text), "")  # the model missed it: take the first address in the post
    edomain = email.split("@")[1].lower() if email else ""
    domain = edomain if edomain and edomain not in FREEMAIL else resolve_domain(name)
    return {
        "name": name, "domain": domain, "website": f"https://{domain}" if domain else None,
        "description": None, "location": "Remote", "team_size": None,
        "source": source, "signal": f'Remote internship post: {it.get("role") or "developer intern"}',
        "signal_url": r["url"], "stipend": it.get("stipend") or "",
        "context": text[:1500],
        # the poster is the best person to write to; without an email in the post, contacts.find finds one
        "contacts": [{"name": poster, "title": it.get("poster_title") or "Posted the internship",
                      "email": email, "conf": "found" if email else "guess", "src": "post"}]
        if email or poster else [],
    }


def _search_all(queries, log):
    if not os.getenv("SERPER_API_KEY"):
        log("  Note: without SERPER_API_KEY this uses free search, which usually returns nothing.")
    results = {}
    for query in queries:
        for r in search(query, 10, recent=True):
            results.setdefault(r["url"], r)
    return list(results.values())[:30]


def social(profile, log):
    """X / Twitter posts about remote developer internships (LinkedIn has its own source)."""
    queries = ['(site:x.com OR site:twitter.com) "hiring" remote intern (backend OR engineer) startup',
               '(site:x.com OR site:twitter.com) "we are hiring" "intern" remote developer stipend']
    results = _search_all(queries, log)
    return _post_leads(results, "social", log) if results else []


# --- LinkedIn posts: Google finds them, the public post page gives the full text ----------

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0 Safari/537.36"}
POST_INTERN_RE = re.compile(r"\bintern(ship)?s?\b", re.I)
POST_REMOTE_RE = re.compile(r"remote|work from home|\bwfh\b|work-from-home|anywhere", re.I)


def linkedin_post(url):
    """Author, full text and age in days of a public LinkedIn post, from its JSON-LD. None if unreadable."""
    try:
        page = http.get(url, headers=UA, timeout=15).text
    except Exception:
        return None
    for m in re.finditer(r'<script type="application/ld\+json">(.*?)</script>', page, re.S):
        try:
            d = json.loads(m.group(1))
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("@type") == "SocialMediaPosting":
            author = d.get("author") or {}
            published = (d.get("datePublished") or "")[:10]
            age = 0
            if published:
                import datetime
                age = (datetime.date.today() - datetime.date.fromisoformat(published)).days
            return {"author": author.get("name", "") if isinstance(author, dict) else "",
                    "text": html.unescape(d.get("articleBody") or d.get("text") or ""), "age": age}
    return None


def linkedin(profile, log):
    """LinkedIn posts by founders, engineers and recruiters hiring remote developer interns. Every post is read in
    full, so stipend, role and any email to apply to come from the whole post, not Google's two-line snippet."""
    roles = [r for r in (profile.get("target_roles") or []) if r][:3]
    stacks = ["react", "node", "python", "django", "\"spring boot\"", "\"full stack\"", "backend", "AI OR ML"]
    queries = ['site:linkedin.com/posts "hiring" intern remote stipend',
               'site:linkedin.com/posts "hiring" "remote" intern (backend OR "software engineer" OR developer)',
               'site:linkedin.com/posts "looking for" interns remote stipend developer',
               'site:linkedin.com/posts "internship" "work from home" stipend developer',
               'site:linkedin.com/posts "paid internship" remote developer',
               'site:linkedin.com/posts "hiring interns" startup remote',
               'site:linkedin.com/posts intern remote ("send your resume" OR "share your resume" OR "drop your resume")',
               'site:linkedin.com/posts "remote internship" "apply" developer',
               'site:linkedin.com/posts "we are hiring" intern remote "@" email']
    queries += [f'site:linkedin.com/posts "hiring" intern remote {s}' for s in stacks]
    queries += [f'site:linkedin.com/posts "hiring" "{r}" intern remote' for r in roles]
    if not os.getenv("SERPER_API_KEY"):
        log("  Note: without SERPER_API_KEY this uses free search, which usually returns nothing.")
    found = {}
    for q in queries:
        for r in search(q, 10, recent=True):
            if "linkedin.com/posts/" in r["url"]:
                found.setdefault(r["url"].split("?")[0], r)
    seen = {row["signal_url"] for row in db.leads("source='linkedin'")}
    urls = [u for u in found if u not in seen]
    log(f"  {len(found)} LinkedIn posts found, {len(urls)} not seen before; reading them")
    with ThreadPoolExecutor(6) as pool:
        posts = list(pool.map(linkedin_post, urls))
    results, skipped = [], {"unreadable": 0, "older than 45 days": 0, "not a remote internship": 0}
    for url, post in zip(urls, posts):
        if not post or not post["text"]:
            skipped["unreadable"] += 1
            post = {"author": "", "text": found[url]["snippet"], "age": 0}  # fall back to Google's snippet
        if post["age"] > 45:
            skipped["older than 45 days"] += 1
            continue
        if not (POST_INTERN_RE.search(post["text"]) and POST_REMOTE_RE.search(post["text"])):
            skipped["not a remote internship"] += 1
            continue
        results.append({"url": url, "title": found[url]["title"], "author": post["author"],
                        "snippet": re.sub(r"\s+", " ", post["text"])[:1400]})
    log("  " + ", ".join(f"{n} {why}" for why, n in skipped.items() if n) if any(skipped.values()) else "  all readable")
    results = results[:60]
    return _post_leads(results, "linkedin", log, batch=6) if results else []


# --- In the news: recent small funding rounds and product launches (no hiring signal needed) --

def news_search(query, n=20):
    """Google News results from the last month via Serper: [{title, url, snippet, source, date}]."""
    key = os.getenv("SERPER_API_KEY")
    if not key:
        return []
    try:
        r = http.post("https://google.serper.dev/news", json={"q": query, "num": n, "tbs": "qdr:m"},
                      headers={"X-API-KEY": key})
        return [{"title": o.get("title", ""), "url": o.get("link", ""), "snippet": o.get("snippet", ""),
                 "source": o.get("source", ""), "date": o.get("date", "")} for o in r.json().get("news", [])]
    except Exception:
        return []


NEWS_PROMPT = (
    "These are news items. For each one about a specific SMALL company that builds software (any country), extract "
    "it. Small means: raised a pre-seed, seed, angel or Series A round, or launched a product, or is otherwise clearly "
    "a young or small team. Skip Series B or later, public or well-known large companies, investors and funds, "
    "non-software businesses with no software product, and roundups that name no single company. "
    'Return JSON: {"items":[{"i":<item number>,"company":"<name>","event":"<what happened, e.g. raised $2M seed, '
    'launched X>","builds":"<what the company makes, one line>","country":"<country if stated>"}]}')


def news(profile, log):
    """Startups that were just funded or just launched something. They post no internships, which is the point:
    a short cold email lands while they are growing and before they hire through formal channels."""
    funding = ['startup raises "pre-seed"', 'startup raises "seed round"', 'AI startup raises seed funding',
               'startup "angel round" India', 'Indian startup raises seed funding', 'SaaS startup secures seed funding',
               'startup raises pre-seed UK OR Europe', 'developer tools startup raises seed']
    launches = ['startup launches AI platform', 'AI-native platform launch startup', 'startup unveils AI product']
    items = {}
    for q in funding + launches:
        for r in news_search(q):
            items.setdefault(r["url"], r)
    for q in ['site:einpresswire.com AI startup launches platform', 'site:natlawreview.com/press-releases AI launches',
              'site:prnewswire.com AI startup launches seed']:
        for r in search(q, 10, recent=True):  # press-release wires, where small companies announce themselves
            items.setdefault(r["url"], {**r, "source": "press release", "date": ""})
    seen = {row["signal_url"] for row in db.leads("source='news'")}
    results = [r for u, r in items.items() if u not in seen][:90]
    log(f"  {len(items)} news items, {len(results)} new; extracting companies")
    leads = []
    for start in range(0, len(results), 15):
        chunk = results[start:start + 15]
        out = llm.chat_json(NEWS_PROMPT, "\n".join(f'{i}. [{r["source"]}, {r["date"]}] {r["title"]} :: {r["snippet"]}'
                                                   for i, r in enumerate(chunk)), max_tokens=2500, log=log)
        for it in out.get("items", []):
            try:
                r = chunk[int(it["i"])]
            except (KeyError, ValueError, IndexError, TypeError):
                continue
            name = str(it.get("company") or "").strip()
            if not name or GENERIC_COMPANY_RE.search(name):
                continue
            builds, event = str(it.get("builds") or ""), str(it.get("event") or "in the news")
            domain = resolve_domain(name, hint=builds)
            if not domain:
                continue
            leads.append({
                "name": name, "domain": domain, "website": f"https://{domain}", "description": builds,
                "location": it.get("country") or None, "team_size": None, "source": "news",
                "signal": f"In the news: {event[:90]}", "signal_url": r["url"],
                "context": f'{r["title"]}. {r["snippet"]} {builds}'[:1500],
            })
    ranked = sorted(leads, key=lambda l: keyword_hits(f'{l["description"]} {l["context"]}', profile), reverse=True)
    return list({l["domain"]: l for l in ranked}.values())


def reddit(profile, log):
    """Reddit hiring threads (Reddit blocks direct API access, so this goes through web search)."""
    roles = (profile.get("target_roles") or ["software engineer"])[:2]
    queries = ['site:reddit.com/r/developersIndia hiring remote intern stipend',
               'site:reddit.com/r/forhire "[Hiring]" remote intern developer',
               'site:reddit.com/r/startups hiring remote intern developer',
               'site:reddit.com/r/internships remote software intern startup']
    results = _search_all(queries, log)
    return _post_leads(results, "reddit", log) if results else []


