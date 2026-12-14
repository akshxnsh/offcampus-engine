"""Discovery sources. Each returns candidate leads ranked best-first; the pipeline keeps the new ones.

A lead is a dict: name, domain, website, description, location, team_size, source,
signal (why now), signal_url, context (text for the LLM), contacts (optional).
"""
import html
import os
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import feedparser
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

def yc(profile, log):
    data = http.get("https://yc-oss.github.io/api/companies/hiring.json").json()
    ranked = []
    for c in data:
        where = " ".join(c.get("regions") or []) + " " + (c.get("all_locations") or "")
        # any team size; only companies YC lists as fully remote ("Partly Remote" is hybrid)
        if c.get("status") != "Active" or "Fully Remote" not in (c.get("regions") or []):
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


# --- Funding news (Google News RSS) -> LLM extraction --------------------------------------

FUND_RE = re.compile(r"\b(raises?|raised|secures?|bags|lands|closes|nets)\b.*(\$|₹|€|rs\.?|crore|cr\b|mn\b|million|"
                     r"seed|series [abc]|funding|round)", re.I)
NEWS_QUERIES = [
    "startup raises seed OR pre-seed OR \"Series A\" funding india when:7d",
    "startup raises \"pre-seed\" OR \"seed\" OR \"Series A\" when:7d",
]


def funding(profile, log):
    entries = {}
    for query in NEWS_QUERIES:
        r = http.get("https://news.google.com/rss/search",
                     params={"q": query, "hl": "en-IN", "gl": "IN", "ceid": "IN:en"})
        for e in feedparser.parse(r.content).entries:
            if FUND_RE.search(e.title):
                entries.setdefault(e.title, e)
    items = list(entries.values())[:40]
    if not items:
        return []
    out = llm.chat_json(
        "From these news headlines, extract startups that just raised an early-stage round (pre-seed to Series B). "
        "Skip VC funds raising money, acquisitions, IPOs, market reports and late-stage companies. "
        "List each company once. Use only what the headline says. "
        'Return JSON: {"items":[{"i":<headline number>,"company":"<name>","what":"<what they do, from the headline>",'
        '"raised":"<amount and round>"}]}',
        "\n".join(f"{i}. {e.title}" for i, e in enumerate(items)),
        max_tokens=2500, log=log,
    )
    leads = []
    for it in out.get("items", []):
        try:
            e = items[int(it["i"])]
        except (KeyError, ValueError, IndexError, TypeError):
            continue
        name = str(it.get("company", "")).strip()
        if not name:
            continue
        domain = resolve_domain(name, hint=str(it.get("what") or ""))
        if not domain:
            continue
        leads.append({
            "name": name, "domain": domain, "website": f"https://{domain}",
            "description": it.get("what"), "location": None, "team_size": None,
            "source": "funding", "signal": f'Raised {it.get("raised", "funding")} ({e.get("published", "")[5:16]})',
            "signal_url": e.link, "context": e.title,
            "needs_remote_proof": True,  # news does not say whether they hire remotely
        })
    return leads


# --- Remote job boards ---------------------------------------------------------------------
# Every post on these boards is remote. Each helper returns posts as dicts:
#   company, title, open_to_india (bool), url, desc, junior (bool, optional)

def _board_leads(posts, profile, source, board, cap=30):
    """Filter board posts to junior-friendly developer roles open to India, rank, resolve websites."""
    ranked = []
    for p in posts:
        title = p["title"]
        if not p["open_to_india"] or not DEV_RE.search(title) or SENIOR_RE.search(title) \
                or NOT_DEV_RE.search(title) or TITLE_ELSEWHERE_RE.search(title):
            continue
        junior = p.get("junior") or bool(JUNIOR_RE.search(p["title"]))
        score = junior * 3 + keyword_hits(f'{p["title"]} {p["desc"]}', profile)
        ranked.append((score, {
            "name": p["company"].strip(), "description": f'Hiring: {p["title"]}', "location": "Remote",
            "team_size": None, "source": source, "signal": f'Open remote role on {board}: {p["title"]}',
            "signal_url": p["url"], "context": f'{p["title"]}. {p["desc"][:1300]}',
        }))
    ranked.sort(key=lambda t: t[0], reverse=True)
    leads, seen = [], set()
    for _, lead in ranked:
        if lead["name"].lower() not in seen and len(leads) < cap:
            seen.add(lead["name"].lower())
            leads.append(lead)
    for lead in leads:
        lead["domain"] = resolve_domain(lead["name"])
        lead["website"] = f'https://{lead["domain"]}' if lead["domain"] else None
    return leads


def _location_open(location):
    return not location or bool(OPEN_TO_INDIA_RE.search(location)) or location.strip().lower() in {"remote", "anywhere"}


def jobs(profile, log):
    """Remotive and RemoteOK."""
    posts = []
    try:
        for j in http.get("https://remotive.com/api/remote-jobs", params={"category": "software-dev"}).json()["jobs"]:
            posts.append({"company": j["company_name"], "title": j["title"], "url": j["url"],
                          "open_to_india": _location_open(j.get("candidate_required_location", "")),
                          "desc": text_of(j.get("description"))})
    except Exception as e:
        log(f"  Remotive failed: {e}")
    try:
        for j in http.get("https://remoteok.com/api", timeout=40).json()[1:]:
            if set(j.get("tags") or []) & {"dev", "engineer", "backend", "frontend", "full stack", "software"}:
                posts.append({"company": j["company"], "title": j["position"], "url": j["url"],
                              "open_to_india": _location_open(j.get("location", "")),
                              "desc": text_of(j.get("description"))})
    except Exception as e:
        log(f"  RemoteOK failed: {e}")
    return _board_leads(posts, profile, "jobs", "Remotive/RemoteOK")


def himalayas(profile, log):
    """Himalayas search, filtered server-side to jobs open to applicants in India."""
    roles = (profile.get("target_roles") or ["software engineer"])[:3]
    queries = [{"q": r, "country": "India", "seniority": "Entry-level"} for r in roles]
    queries += [{"q": "intern developer", "country": "India"}, {"q": "software engineer", "country": "India"}]
    posts, seen = [], set()
    for params in queries:
        for page in (1, 2):
            try:
                found = http.get("https://himalayas.app/jobs/api/search", params={**params, "page": page}).json()
            except Exception as e:
                log(f"  Himalayas failed: {e}")
                break
            for j in found.get("jobs", []):
                key = (j["companyName"], j["title"])
                if key in seen:
                    continue
                seen.add(key)
                restricted = j.get("locationRestrictions") or []
                posts.append({"company": j["companyName"], "title": j["title"],
                              "url": j.get("applicationLink") or j.get("guid") or "",
                              "open_to_india": not restricted or "India" in restricted,
                              "junior": any(s in ("Entry-level", "Intern") for s in j.get("seniority") or []),
                              "desc": text_of(j.get("excerpt") or j.get("description") or "")})
            if len(found.get("jobs", [])) < 20:
                break
    return _board_leads(posts, profile, "himalayas", "Himalayas")


def jobicy(profile, log):
    """Jobicy engineering jobs in the APAC / worldwide region."""
    found = http.get("https://jobicy.com/api/v2/remote-jobs",
                     params={"count": 100, "geo": "apac", "industry": "engineering"}).json().get("jobs", [])
    posts = [{"company": j["companyName"], "title": j["jobTitle"], "url": j["url"],
              "open_to_india": _location_open(j.get("jobGeo", "")) and j.get("jobLevel") not in ("Senior", "Director", "Manager"),
              "junior": any(w in (j.get("jobLevel") or "") for w in ("Entry", "Junior")),
              "desc": text_of(j.get("jobExcerpt") or "")} for j in found]
    return _board_leads(posts, profile, "jobicy", "Jobicy")


WWR_FEEDS = ["remote-programming-jobs", "remote-full-stack-programming-jobs", "remote-back-end-programming-jobs",
             "remote-front-end-programming-jobs"]


def wwr(profile, log):
    """We Work Remotely programming categories (RSS)."""
    posts = []
    for feed in WWR_FEEDS:
        try:
            entries = feedparser.parse(http.get(f"https://weworkremotely.com/categories/{feed}.rss").content).entries
        except Exception as e:
            log(f"  We Work Remotely {feed} failed: {e}")
            continue
        for e in entries:
            company, _, title = e.title.partition(":")
            if not title:
                continue
            region = f'{e.get("region", "")} {e.get("country", "")}'
            posts.append({"company": company, "title": title.strip(), "url": e.link,
                          "open_to_india": _location_open(region) or "anywhere in the world" in region.lower(),
                          "desc": text_of(e.get("summary", ""))})
    return _board_leads(posts, profile, "wwr", "We Work Remotely")


# --- Remote-first company list (remoteintech/remote-jobs) -----------------------------------

def remotelist(profile, log):
    """~900 companies of every size that work remote-first, from the community list on GitHub."""
    import io
    import tarfile
    r = http.get("https://codeload.github.com/remoteintech/remote-jobs/tar.gz/refs/heads/main", timeout=60)
    ranked = []
    with tarfile.open(fileobj=io.BytesIO(r.content), mode="r:gz") as tf:
        for m in tf.getmembers():
            if "/src/companies/" not in m.name or not m.name.endswith(".md"):
                continue
            text = tf.extractfile(m).read().decode("utf-8", "replace")
            parts = text.split("---", 2)
            if len(parts) < 3:
                continue
            meta = dict(re.findall(r'^(\w+):\s*"?([^"\n]*?)"?\s*$', parts[1], re.M))
            tech = " ".join(re.findall(r"^\s+-\s*(.+)$", parts[1], re.M))
            if meta.get("remote_policy") not in ("fully-remote", "remote-first") \
                    or meta.get("region") not in ("worldwide", "asia-pacific") or not meta.get("website"):
                continue
            blurb = text_of(parts[2].split("##")[1] if "##" in parts[2] else parts[2])[:1200]
            blurb = blurb.removeprefix("Company blurb").strip()
            score = keyword_hits(f"{tech} {blurb}", profile)
            ranked.append((score, meta.get("updatedAt", ""), {
                "name": meta.get("title") or meta["slug"], "domain": domain_of(meta["website"]),
                "website": meta["website"], "description": blurb[:200], "location": f'Remote ({meta["region"]})',
                "team_size": None, "source": "remotelist",
                "signal": f'Remote-first company ({meta["region"]}, size: {meta.get("company_size") or "unknown"})',
                "signal_url": meta.get("careers_url") or meta["website"],
                "context": f"Technologies: {tech}. {blurb}",
            }))
    ranked.sort(key=lambda t: t[:2], reverse=True)
    return [lead for _, _, lead in ranked]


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
        "company is hiring developers for REMOTE work (interns, freshers or junior roles preferred). Skip on-site or "
        "hybrid roles, remote roles limited to countries other than India, job aggregators, staffing agencies, "
        "courses and posts by job seekers. Use only what the text says; leave a field empty if absent. "
        'Return JSON: {"items":[{"i":<result number>,"company":"<name>","role":"<role>",'
        '"poster":"<person who posted>","email":"<email in the text>"}]}',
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
        text = f'{r["title"]} {r["snippet"]}'
        email = str(it.get("email") or "").strip()
        if email.lower() not in text.lower():
            email = ""  # never trust an email the model did not copy from the text
        edomain = email.split("@")[1].lower() if email else ""
        domain = edomain if edomain and edomain not in FREEMAIL else resolve_domain(name)
        leads.append({
            "name": name, "domain": domain, "website": f"https://{domain}" if domain else None,
            "description": None, "location": "Remote", "team_size": None,
            "source": source, "signal": f'Remote hiring post: {it.get("role") or "developer"}', "signal_url": r["url"],
            "context": text[:1500],
            "contacts": [{"name": it.get("poster") or "", "title": "Email in hiring post", "email": email,
                          "conf": "found", "src": "post"}] if email else [],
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
    """LinkedIn and X posts."""
    roles = (profile.get("target_roles") or ["software engineer"])[:3]
    queries = [f'site:linkedin.com/posts "hiring" "remote" "{r}" (fresher OR intern OR "0-1 years") (resume OR email)'
               for r in roles]
    queries.append(f'(site:x.com OR site:twitter.com) "hiring" "remote" "{roles[0]}" (intern OR fresher OR "new grad")')
    results = _search_all(queries, log)
    return _post_leads(results, "social", log) if results else []


def reddit(profile, log):
    """Reddit hiring threads (Reddit blocks direct API access, so this goes through web search)."""
    roles = (profile.get("target_roles") or ["software engineer"])[:2]
    queries = [f'site:reddit.com/r/forhire "[Hiring]" remote "{r}"' for r in roles]
    queries += ['site:reddit.com/r/remotejs hiring remote developer',
                'site:reddit.com/r/developersIndia hiring remote (fresher OR intern OR junior)',
                'site:reddit.com/r/startups "we are hiring" remote developer']
    results = _search_all(queries, log)
    return _post_leads(results, "reddit", log) if results else []


# order = order shown in the app
SOURCES = {"hn": hn, "himalayas": himalayas, "jobicy": jobicy, "wwr": wwr, "jobs": jobs, "yc": yc,
           "remotelist": remotelist, "funding": funding, "producthunt": producthunt, "social": social, "reddit": reddit}
