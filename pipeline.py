"""The workflow: discover -> score -> find contacts -> write emails -> push to Gmail drafts.

Runs in a background thread; the UI polls `state` for progress.
"""
import json
import re
import threading
import time

import careers
import contacts
import db
import gmail
import llm
from interns import SOURCES, max_team, paid_enough
from sources import site_mentions_remote

STAGES = ["discover", "score", "sheet", "contacts", "draft", "push", "sheetdraft"]
RESUME_PATH = db.DATA / "resume.pdf"
DEFAULT_PREFS = {"threshold": 55, "per_source": 10, "notes": "", "min_stipend": 10000, "max_team": 200}

state = {"running": False, "stage": "", "log": []}


def log(msg):
    state["log"] = (state["log"] + [time.strftime("%H:%M:%S  ") + msg])[-400:]


def prefs():
    return {**DEFAULT_PREFS, **(db.get_setting("prefs") or {})}


# --- profile -----------------------------------------------------------------------------

PROFILE_PROMPT = """Turn this resume into a compact profile used to match the candidate with startups and to write
outreach emails. Use only facts in the resume. Return JSON:
{"name": "", "email": "", "phone": "", "linkedin": "", "github": "", "portfolio": "",
 "education": "<degree, college, graduation year>",
 "headline": "<one line: what kind of developer they are>",
 "target_roles": ["<3-4 job titles they fit, e.g. backend developer, SDE intern>"],
 "skills": ["<top 12 skills>"],
 "keywords": ["<15-20 lowercase single words or short terms for matching companies: tech, domains, e.g. python, llm, fintech>"],
 "highlights": [{"title": "<project or job>", "what": "<one sentence: what was built and the result, keep any numbers>",
                 "tech": ["..."]}]}
Include at most 5 highlights, strongest first."""


def build_profile(resume_text):
    profile = llm.chat_json(PROFILE_PROMPT, resume_text[:9000], model=llm.SMART, max_tokens=3000, temperature=0.1)
    db.set_setting("profile", profile)
    return profile


# --- stages ------------------------------------------------------------------------------

def check_careers(lead):
    """Add the company's open developer roles to the lead. Returns False if it must prove it hires
    remotely (funding / launch news) and neither its job board nor its website shows that."""
    board, roles = careers.open_roles(lead)
    remote_roles = [r for r in roles if r["remote_ok"]]
    note = careers.describe(board, remote_roles or roles)
    if note:
        lead["context"] = f'{lead.get("context") or ""}\n\n{note}'
    junior = next((r for r in remote_roles if r["junior"]), None)
    if junior:
        lead["signal"] = f'{lead["signal"]} · open remote role: {junior["title"]}'
    if lead.get("needs_remote_proof"):
        return bool(remote_roles) or (bool(lead.get("domain")) and site_mentions_remote(lead["domain"]))
    return True


def discover(profile, sources):
    cap = prefs()["per_source"]
    for name in sources:
        log(f"Discover: {name}")
        try:
            candidates = SOURCES[name](profile, log)
        except llm.BudgetExceeded:
            raise
        except Exception as e:
            log(f"  {name} failed: {e}")
            continue
        added, dropped = 0, {"too big": 0, "stipend too low": 0, "no sign of remote hiring": 0}
        for lead in candidates:
            if added >= cap:
                break
            if db.lead_exists(lead):
                continue
            if (lead.get("team_size") or 0) > max_team():
                dropped["too big"] += 1
                continue
            if lead.get("stipend") and not paid_enough(lead["stipend"]):
                dropped["stipend too low"] += 1
                continue
            if not check_careers(lead):
                dropped["no sign of remote hiring"] += 1
                continue
            added += db.add_lead(lead)
        note = "".join(f", {n} dropped: {why}" for why, n in dropped.items() if n)
        log(f"  {added} new leads (from {len(candidates)} candidates{note})")


SCORE_PROMPT = """You screen companies for a student developer in India looking for a PAID REMOTE INTERNSHIP
(typical stipend 15-25k INR a month) at a small or mid-size startup (up to about {max_team} people), in any country.

Candidate: {profile}

For each company give "fit" 0-100: how worthwhile a cold email asking for a remote internship is. High for real
product startups (seed to Series B, small teams) whose work overlaps the candidate's skills, especially when they post
a remote developer internship, are a young startup that would plausibly take a remote intern, or are actively hiring. A small software
company that just raised a pre-seed / seed round or just launched a product is a GOOD cold-email target even with no
job post: score it on product and skill overlap, not on hiring signals.
Low for: companies over {max_team} people, unpaid roles, on-site or hybrid only, remote limited to other countries,
"internships" run by training or edtech firms that sell courses or mass-hire interns, staffing agencies, job seekers'
own posts, non-software businesses, or senior-only hiring.
Also give "role": the internship to ask for. Use the intern role named in the company text if there is one,
otherwise "<area> Intern" built from the candidate's target_roles (e.g. "Backend Engineering Intern"). Never
invent a role the company does not do. And "reason": one short sentence.
Return JSON: {{"items":[{{"id":<id>,"fit":<0-100>,"role":"","reason":""}}]}}"""


def score(profile):
    _score(profile)
    if db.leads("status='new'"):  # the model occasionally skips an id; give those one more pass
        _score(profile)


def _score(profile):
    todo = db.leads("status='new'")
    threshold = prefs()["threshold"]
    brief = json.dumps({k: profile.get(k) for k in ("headline", "education", "target_roles", "skills")})
    for i in range(0, len(todo), 8):
        batch = todo[i:i + 8]
        log(f"Score: {i + len(batch)}/{len(todo)}")
        listing = "\n".join(
            f'id {l["id"]}: {l["name"]} | {(l["description"] or "")[:200]} | location: {l["location"] or "?"} | '
            f'team: {l["team_size"] or "?"} | stipend: {l["stipend"] or "?"} | signal: {l["signal"]} | '
            f'{(l["context"] or "")[:300]}' for l in batch)
        out = llm.chat_json(SCORE_PROMPT.format(profile=brief, max_team=max_team()), listing, max_tokens=2000, log=log)
        by_id = {l["id"]: l for l in batch}
        for it in out.get("items", []):
            try:
                lead_id, fit = int(it["id"]), int(it["fit"])
            except (KeyError, ValueError, TypeError):
                continue
            if lead_id in by_id:
                db.update_lead(lead_id, fit_score=fit, fit_reason=it.get("reason"), role=it.get("role"),
                               status="scored" if fit >= threshold else "lowfit")


def find_contacts(profile):
    todo = db.leads("status='scored'")
    for i, lead in enumerate(todo, 1):
        log(f"Contacts {i}/{len(todo)}: {lead['name']}")
        found, extra = contacts.find(lead, log, max_team())
        too_big = (lead["team_size"] or extra["team_size"] or 0) > max_team()
        fields = {"contacts": found, "status": "ready" if found else "nocontact", "to_reason": extra["reason"]}
        if too_big:
            fields.update(status="lowfit", fit_reason=f'{lead["team_size"] or extra["team_size"]} people: above the '
                                                      f'{max_team()}-person limit')
            log(f"  dropped: {lead['team_size'] or extra['team_size']} people")
        if extra["context"]:
            fields["context"] = f'{lead["context"] or ""}\n\n{extra["context"]}'
        if extra["team_size"]:
            fields["team_size"] = extra["team_size"]
        if found:
            best = found[0]
            fields.update(to_name=best["name"], to_title=best["title"], to_email=best["email"], to_conf=best["conf"])
            log(f"  -> {best['name'] or best['title']} <{best['email']}> ({best['conf']}): {extra['reason']}")
        db.update_lead(lead["id"], **fields)


DRAFT_PROMPT = """You write cold emails for a student developer asking a startup for a paid remote internship. Each
email must read as if one person wrote it for this one company, not a template.

Rules:
- Body is 70-110 words. Plain text, short paragraphs. No bullet points, no bold, no emojis, no em dashes.
- First line: one specific, concrete fact about THIS company's product, customers or technology, taken from the
  company facts (what they build, for whom, how). It must be about the company, not about their job post: never open
  with "I saw your posting", "I saw the ... role" or "I came across". The internship post can be mentioned in the
  ask instead. Restate the fact plainly. Never call anything "recent",
  "new", "just announced" or "latest" unless the facts give a date for it. Never open with "I hope this email finds
  you well", "My name is", or flattery like "I am impressed by".
- Then one or two sentences of proof built from proof_to_use (the resume item picked for this company), with its
  concrete numbers. Do not swap in a different project, list skills or summarise the resume.
- Then one sentence on what the candidate could help with there, tied to the company's actual work.
- The ask: low pressure and specific. Ask for a remote internship, naming the role exactly as role_to_ask_for gives
  it. Do not mention stipend or money. Happy to do a small trial task or a 15-minute call. Say the resume is attached.
- End the body with the ask. Do NOT write a sign-off, the candidate's name, or any contact details or links: they are
  added automatically.
- Use ONLY facts from the candidate profile and the company facts. Never invent metrics, products, features,
  mutual connections, having used their product, news, URLs or profile links. Never claim to know the company's
  tech stack, architecture or plans (e.g. "the stack you use", "your recommendation engine") unless the company
  facts state them. If the company facts are thin, keep the first line to what they say (e.g. "Bites is building
  an AI-native food-ordering platform") and the help sentence general; do not fill gaps with guesses.
- Do NOT write a greeting line; it is added automatically. Separate paragraphs with a blank line.
- Match the recipient: to a founder or CTO write as a builder to a builder; to an engineer, talk about the work and
  ask if they could point you to the right person or loop in their team; to HR, talent or a careers inbox be a little
  more formal and name the role clearly.
- Use the company name exactly as given (no "Private Limited", "Pvt Ltd" or "Inc").
- Subject: under 8 words, specific to this company, natural case, not clickbait, not "Application for ...".
- Banned words: passionate, synergy, leverage, esteemed, delve, thrilled, excited.
Return JSON: {"subject": "", "body": ""}"""


def write_draft(lead, profile, used=None):
    facts = {
        "candidate": profile,
        "company": {"name": short_name(lead["name"]), "what_they_do": lead["description"], "why_now": lead["signal"],
                    "location": lead["location"], "team_size": lead["team_size"],
                    "more": (lead["context"] or "")[:2000]},
        "recipient": {"name": lead["to_name"], "title": lead["to_title"]},
        "role_to_ask_for": lead["role"],
        "proof_to_use": pick_proof(lead, profile, used),
        "extra_instructions_from_candidate": prefs()["notes"],
    }
    out = llm.chat_json(DRAFT_PROMPT, json.dumps(facts), model=llm.SMART, max_tokens=1500, temperature=0.7, log=log)
    subject, body = plain(out["subject"]), finish_body(out["body"], profile)
    body = f"{greeting(lead)}\n\n{body}"
    db.update_lead(lead["id"], subject=subject, body=body, status="drafted")
    return {"subject": subject, "body": body}


def plain(text):
    """Swap typographic characters that render badly in plain-text email for ASCII ones."""
    for a, b in {"‑": "-", "‐": "-", "–": "-", "—": ", ", "‘": "'", "’": "'",
                 "“": '"', "”": '"', "résumé": "resume", "Résumé": "Resume", " ": " ", " ": " ", "‏": "", "‎": ""}.items():
        text = text.replace(a, b)
    return text.strip()


LEGAL_RE = re.compile(r"[\s,]+(private limited|pvt\.?\s*ltd\.?|pvt\.?|limited|ltd\.?|inc\.?|llc|llp|corp\.?|"
                      r"corporation|gmbh|co\.)$", re.I)


def short_name(name):
    """'Mariox Software Private Limited' -> 'Mariox Software'; 'HERDSMAN DEVELOPMENT' -> 'Herdsman Development'."""
    name = (name or "").strip()
    while LEGAL_RE.search(name):
        name = LEGAL_RE.sub("", name).strip()
    return name.title() if name.isupper() and len(name) > 4 else name


INBOX_WORDS = contacts.HIRING_INBOX | contacts.GENERAL_INBOX | {"admin", "office", "support", "sales", "humans",
                                                                 "connect", "talk", "mail", "apply", "interns"}


def greeting(lead):
    """First name of the recipient. When the 'name' is really the company (or empty), try the email's local part."""
    company = short_name(lead["name"])
    to_name = lead.get("to_name") or ""
    core = re.sub(r"[^a-z]", "", company.lower())
    if to_name.strip().lower() in INBOX_WORDS or (to_name and core and core[:6] in re.sub(r"[^a-z]", "", to_name.lower())):
        to_name = ""  # the post was signed by the company, not a person
    first = contacts.first_name(to_name)
    if not first:
        local = re.split(r"[._\-+]", (lead.get("to_email") or "@").split("@")[0].lower())[0]
        if re.fullmatch(r"[a-z]{3,9}", local) and local not in INBOX_WORDS and local not in core:  # longer = a handle
            first = local
    return f"Hi {first.title()}," if first else f"Hi {company} team,"


PROOF_HINTS = {  # extra words that make a highlight relevant beyond its own tech list
    0: "scale traffic concurrency orders commerce payments marketplace events kafka microservices distributed java",
    1: "ai llm agent agents ml data analytics supply chain logistics python fastapi model inference rag search",
    2: "dashboard internal tools enterprise saas react node express mongodb web portal admin auth",
    3: "dashboard node express mongodb roles saas web backend modular",
}


def pick_proof(lead, profile, used=None):
    """Choose the resume highlight that best matches this company. `used` counts picks in this run, so ties
    are spread across highlights instead of every email leading with the same project."""
    highlights = [h for h in profile.get("highlights", []) if h.get("tech")][:4]
    if not highlights:
        return None
    text = f'{lead["description"] or ""} {lead["context"] or ""} {lead["role"] or ""}'.lower()
    used = {} if used is None else used

    def score(i):
        words = {w.lower() for t in highlights[i]["tech"] for w in re.findall(r"[A-Za-z.]+", t)}
        words |= set(PROOF_HINTS.get(i, "").split())
        hits = sum(1 for w in words if len(w) > 2 and re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", text))
        return hits - 0.5 * used.get(i, 0)

    best = max(range(len(highlights)), key=score)
    used[best] = used.get(best, 0) + 1
    return highlights[best]


GREETING_RE = re.compile(r"^(hi|hello|hey|dear)\b[^\n]*,\s*$", re.I)
SIGNOFF_RE = re.compile(r"^(best|regards|thanks|thank you|cheers|sincerely|warm regards|kind regards)\b.*$", re.I)


def finish_body(body, profile):
    """Drop any sign-off or contact lines the model wrote, then add a signature built only from the profile."""
    name = (profile.get("name") or "").strip()
    lines = plain(body).splitlines()
    while lines and (not lines[0].strip() or GREETING_RE.match(lines[0].strip())):
        lines.pop(0)  # the greeting is added separately
    while lines and (not lines[-1].strip() or SIGNOFF_RE.match(lines[-1].strip())
                     or (name and name.lower() in lines[-1].lower()) or re.search(r"https?://|\.com/|\+\d", lines[-1])):
        lines.pop()
    contact = " | ".join(v for v in (profile.get(k) for k in ("phone", "linkedin", "github", "portfolio")) if v)
    text = paragraphs("\n".join(lines).strip())
    return text + "\n\n" + "\n".join(x for x in (name, contact) if x)


def paragraphs(text):
    """If the model wrote one block, split it: opening line / middle / the ask."""
    if "\n\n" in text:
        return text
    sentences = re.split(r"(?<=[.!?])\s+(?=[A-Z])", " ".join(text.split()))
    if len(sentences) < 3:
        return text
    ask = next((i for i, x in enumerate(sentences) if i > 0 and re.match(r"(would|could|can|are|is|if)\b", x, re.I)),
               len(sentences) - 1)
    parts = [sentences[:1], sentences[1:ask], sentences[ask:]]
    return "\n\n".join(" ".join(p) for p in parts if p)


def draft(profile):
    todo = db.leads("status='ready'")
    used = {}
    for i, lead in enumerate(todo, 1):
        log(f"Write {i}/{len(todo)}: {lead['name']}")
        write_draft(lead, profile, used)


def push_one(lead):
    gmail.push_draft(lead["to_email"], lead["subject"], lead["body"], RESUME_PATH,
                     db.get_setting("resume_name") or "Resume.pdf")
    db.update_lead(lead["id"], status="pushed")


def push(profile):
    todo = db.leads("status='drafted'")
    for i, lead in enumerate(todo, 1):
        log(f"Gmail draft {i}/{len(todo)}: {lead['name']} -> {lead['to_email']}")
        push_one(lead)


def to_sheet(profile):
    import sheet
    sheet.add_leads(log)


def draft_from_sheet(profile):
    import sheet
    sheet.draft_filled(log)


# --- runner ------------------------------------------------------------------------------

def start(stages, sources):
    if state["running"]:
        return False
    profile = db.get_setting("profile")
    if not profile:
        raise RuntimeError("Upload your resume first")

    def work():
        try:
            for stage in STAGES:
                if stage in stages:
                    state["stage"] = stage
                    if stage == "discover":
                        discover(profile, sources)
                    else:
                        {"score": score, "sheet": to_sheet, "contacts": find_contacts, "draft": draft, "push": push,
                         "sheetdraft": draft_from_sheet}[stage](profile)
            log("Done.")
        except llm.BudgetExceeded as e:
            log(f"Stopped: {e}. Remaining leads will continue on the next run.")
        except Exception as e:
            log(f"Stopped on error: {e}")
        finally:
            state.update(running=False, stage="")

    state.update(running=True, log=[])
    threading.Thread(target=work, daemon=True).start()
    return True
