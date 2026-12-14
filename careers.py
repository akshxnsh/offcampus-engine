"""Read a company's public job board (Greenhouse, Lever, Ashby) to see its open developer roles.

Used during discovery to (1) prove that a company hires remotely when the source cannot say so, and
(2) put the actual open roles into the lead so scoring and the email can mention them.
"""
import re
from concurrent.futures import ThreadPoolExecutor

from sources import DEV_RE, JUNIOR_RE, NOT_DEV_RE, NOT_REMOTE_RE, OPEN_TO_INDIA_RE, SENIOR_RE, http, text_of
INDIA_CITY_RE = re.compile(r"\b(bengaluru|bangalore|mumbai|delhi|gurgaon|gurugram|hyderabad|pune|chennai|noida|"
                           r"kolkata|ahmedabad|jaipur|kochi)\b", re.I)


def _remote_for_india(location):
    """Job-board locations are short ('Remote, Poland', 'Remote - Global'): any named place except India rules it out."""
    t = location.lower()
    if "remote" not in t or NOT_REMOTE_RE.search(t):
        return False
    rest = re.sub(r"remote|anywhere|worldwide|[^a-z]+", " ", t).strip()
    return not rest or bool(OPEN_TO_INDIA_RE.search(t) or INDIA_CITY_RE.search(t))


def _greenhouse(slug):
    r = http.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", timeout=10)
    if r.status_code != 200:
        return None
    return [(j["title"], (j.get("location") or {}).get("name", ""), j["absolute_url"]) for j in r.json().get("jobs", [])]


def _lever(slug):
    r = http.get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"}, timeout=15)
    if r.status_code != 200 or not isinstance(r.json(), list):
        return None
    return [(j["text"], f'{(j.get("categories") or {}).get("location", "")} '
                        f'{"remote" if j.get("workplaceType") == "remote" else j.get("workplaceType") or ""}',
             j["hostedUrl"]) for j in r.json()]


def _ashby(slug):
    r = http.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}", timeout=10)
    if r.status_code != 200:
        return None
    out = []
    for j in r.json().get("jobs", []):
        if not j.get("isListed", True):
            continue
        where = " ".join([j.get("location") or ""] + [s.get("location", "") for s in j.get("secondaryLocations") or []])
        out.append((j["title"], f'{"remote " if j.get("isRemote") else ""}{where}', j["jobUrl"]))
    return out


PROVIDERS = {"Greenhouse": _greenhouse, "Lever": _lever, "Ashby": _ashby}


def _slugs(lead):
    name = lead.get("name") or ""
    domain = lead.get("domain") or ""
    candidates = [domain.split(".")[0] if domain else "", re.sub(r"[^a-z0-9]", "", name.lower()),
                  re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")]
    return [s for s in dict.fromkeys(candidates) if len(s) >= 3]


def open_roles(lead):
    """Returns (board name or "", [ {title, location, url, remote_ok, junior} ]) for developer roles."""
    attempts = [(p, s) for s in _slugs(lead) for p in PROVIDERS]

    def fetch(attempt):
        provider, slug = attempt
        try:
            return PROVIDERS[provider](slug)
        except Exception:
            return None

    with ThreadPoolExecutor(len(attempts) or 1) as pool:
        results = list(pool.map(fetch, attempts))
    for (provider, _), jobs in zip(attempts, results):
        if jobs is None:
            continue
        roles = [{"title": t, "location": " ".join(text_of(loc).split()), "url": u,
                  "remote_ok": _remote_for_india(text_of(loc)), "junior": bool(JUNIOR_RE.search(t))}
                 for t, loc, u in jobs if DEV_RE.search(t) and not NOT_DEV_RE.search(t)]
        roles.sort(key=lambda r: (r["remote_ok"], r["junior"], not SENIOR_RE.search(r["title"])), reverse=True)
        return provider, roles
    return "", []


def describe(board, roles, limit=6):
    """One line for the lead's context, e.g. 'Open roles on Ashby: Backend Engineer (Remote, India); ...'."""
    if not roles:
        return f"Job board on {board}: no open developer roles right now." if board else ""
    shown = "; ".join(f'{r["title"]} ({r["location"] or "location not given"})' for r in roles[:limit])
    return f"Open developer roles on {board}: {shown}"
