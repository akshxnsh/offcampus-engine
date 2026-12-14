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
from sources import SOURCES, site_mentions_remote

STAGES = ["discover", "score", "contacts", "draft", "push"]
RESUME_PATH = db.DATA / "resume.pdf"
DEFAULT_PREFS = {"threshold": 55, "per_source": 10, "notes": ""}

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
        added = dropped = 0
        for lead in candidates:
            if added >= cap:
                break
            if db.lead_exists(lead):
                continue
            if not check_careers(lead):
                dropped += 1
                continue
            added += db.add_lead(lead)
        note = f", {dropped} dropped for no sign of remote hiring" if dropped else ""
        log(f"  {added} new leads (from {len(candidates)} candidates{note})")


SCORE_PROMPT = """You screen companies for a job seeker who is a fresher (new graduate) developer looking for
internships or entry-level roles. They live in India and want REMOTE work only.

Candidate: {profile}

For each company give "fit" 0-100: how worthwhile a cold email is. Company size does not matter: a 2-person startup
and a large company can both score high. High when the company works remotely and could hire someone in India, its
work overlaps the candidate's skills, and it is recently funded or actively hiring. Low for on-site or hybrid roles,
remote roles restricted to other countries or time zones far from India, staffing agencies, job seekers' own posts,
non-software businesses, or senior-only hiring with no overlap.
Also give "role": the role to ask for. Use an open developer role named in the company text if one suits a
fresher, otherwise one of the candidate's target_roles. Never invent a role title. And "reason": one short sentence.
Return JSON: {{"items":[{{"id":<id>,"fit":<0-100>,"role":"","reason":""}}]}}"""


def score(profile):
    todo = db.leads("status='new'")
    threshold = prefs()["threshold"]
    brief = json.dumps({k: profile.get(k) for k in ("headline", "education", "target_roles", "skills")})
    for i in range(0, len(todo), 8):
        batch = todo[i:i + 8]
        log(f"Score: {i + len(batch)}/{len(todo)}")
        listing = "\n".join(
            f'id {l["id"]}: {l["name"]} | {(l["description"] or "")[:200]} | location: {l["location"] or "?"} | '
            f'team: {l["team_size"] or "?"} | signal: {l["signal"]} | {(l["context"] or "")[:250]}' for l in batch)
        out = llm.chat_json(SCORE_PROMPT.format(profile=brief), listing, max_tokens=2000, log=log)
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
        found, extra = contacts.find(lead, log)
        big = (lead["team_size"] or extra["team_size"] or 0) > 200
        # large companies with no published inbox: apply through the role link rather than cold email
        fields = {"contacts": found, "status": "ready" if found else "apply" if big else "nocontact"}
        if extra["context"]:
            fields["context"] = f'{lead["context"] or ""}\n\n{extra["context"]}'
        if extra["team_size"]:
            fields["team_size"] = extra["team_size"]
        if found:
            best = found[0]
            fields.update(to_name=best["name"], to_title=best["title"], to_email=best["email"], to_conf=best["conf"])
            log(f"  -> {best['email']} ({best['conf']})")
        db.update_lead(lead["id"], **fields)


DRAFT_PROMPT = """You write cold emails for a fresher developer asking startups for an off-campus opportunity. Each
email must read as if one person wrote it for this one company, not a template.

Rules:
- Body is 70-110 words. Plain text, short paragraphs. No bullet points, no bold, no emojis, no em dashes.
- First line: a specific, concrete observation about THIS company that is stated in the company facts (what they
  build, who uses it, a raise, an open role, their hiring post). Restate it plainly. Never call anything "recent",
  "new", "just announced" or "latest" unless the facts give a date for it. Never open with "I hope this email finds
  you well", "My name is", or flattery like "I am impressed by".
- Then one or two sentences with the candidate's single most relevant proof: the project or experience that maps
  to what this company does, with a concrete number if the profile has one. Do not list skills or summarise the resume.
- Then one sentence on what the candidate could help with there, tied to the company's actual work.
- The ask: low pressure and specific. Name the role exactly as role_to_ask_for gives it (or an open developer role
  listed in the facts), and say internship or entry-level. Happy to do a small trial task or a 15-minute call. Say the
  resume is attached.
- End the body with the ask. Do NOT write a sign-off, the candidate's name, or any contact details or links: they are
  added automatically.
- Use ONLY facts from the candidate profile and the company facts. Never invent metrics, products, features,
  mutual connections, having used their product, news, URLs or profile links.
- Do NOT write a greeting line; it is added automatically. Separate paragraphs with a blank line.
- To a founder/CEO/CTO write as a builder to a builder. To HR or a careers inbox be a little more formal and name the role clearly.
- Subject: under 8 words, specific to this company, natural case, not clickbait, not "Application for ...".
- Banned words: passionate, synergy, leverage, esteemed, delve, thrilled, excited.
Return JSON: {"subject": "", "body": ""}"""


def write_draft(lead, profile):
    facts = {
        "candidate": profile,
        "company": {"name": lead["name"], "what_they_do": lead["description"], "why_now": lead["signal"],
                    "location": lead["location"], "team_size": lead["team_size"],
                    "more": (lead["context"] or "")[:2000]},
        "recipient": {"name": lead["to_name"], "title": lead["to_title"]},
        "role_to_ask_for": lead["role"],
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
                 "“": '"', "”": '"', " ": " ", " ": " ", "‏": "", "‎": ""}.items():
        text = text.replace(a, b)
    return text.strip()


def greeting(lead):
    first = contacts.first_name(lead.get("to_name") or "")
    return f"Hi {first.title()}," if first else f'Hi {lead["name"]} team,'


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
    return "\n".join(lines).rstrip() + "\n\n" + "\n".join(x for x in (name, contact) if x)


def draft(profile):
    todo = db.leads("status='ready'")
    for i, lead in enumerate(todo, 1):
        log(f"Write {i}/{len(todo)}: {lead['name']}")
        write_draft(lead, profile)


def push_one(lead):
    gmail.push_draft(lead["to_email"], lead["subject"], lead["body"], RESUME_PATH,
                     db.get_setting("resume_name") or "Resume.pdf")
    db.update_lead(lead["id"], status="pushed")


def push(profile):
    todo = db.leads("status='drafted'")
    for i, lead in enumerate(todo, 1):
        log(f"Gmail draft {i}/{len(todo)}: {lead['name']} -> {lead['to_email']}")
        push_one(lead)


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
                        {"score": score, "contacts": find_contacts, "draft": draft, "push": push}[stage](profile)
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
