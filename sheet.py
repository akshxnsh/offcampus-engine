"""The outreach Google Sheet.

The engine adds every good-fit company as a row. You fill in Email (and Name if you know it). Each night
(nightly.py, 9:30 PM) the engine writes the email for every filled row it has not drafted yet and saves it to Gmail
Drafts with the resume. Rows are matched to the engine's companies by Website (else Company), and the engine remembers
which address it drafted for, so the sheet needs no bookkeeping columns. You send from Gmail. The Status column is
never touched by the engine: it is for you (or your mail assistant) to track replies.
"""
import os
import time

import db
import pipeline
from sources import EMAIL_RE, domain_of, search

HEADERS = ["Company", "Website", "Role", "Stipend", "Why now", "Fit", "Why it fits", "Name (optional)", "Email",
           "Status", "Added"]


def _ws():
    import gspread
    gc = gspread.service_account(filename=os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "data/google-service-account.json"))
    ws = gc.open_by_key(os.environ["SHEET_ID"]).sheet1
    if ws.row_values(1) != HEADERS:
        ws.update([HEADERS], "A1")
        ws.format("A1:K1", {"textFormat": {"bold": True}})
        ws.freeze(rows=1)
    return ws


def add_leads(log=print):
    """Append scored (good-fit) leads that are not in the sheet yet; they move to status 'insheet'."""
    todo = db.leads("status='scored'")
    if not todo:
        log("  Sheet: no new good-fit companies to add")
        return
    ws = _ws()
    have = {domain_of(w) for w in ws.col_values(HEADERS.index("Website") + 1)[1:]}
    today = time.strftime("%d %b %Y")
    rows, added = [], []
    for l in todo:
        if l["domain"] and l["domain"] in have:
            added.append(l["id"])
            continue
        rows.append([pipeline.short_name(l["name"]), l["website"] or "", l["role"] or "", l["stipend"] or "",
                     l["signal"] or "", l["fit_score"] or "", l["fit_reason"] or "", "", "", "", today])
        added.append(l["id"])
    if rows:
        ws.append_rows(rows, value_input_option="RAW")
    for lead_id in added:
        db.update_lead(lead_id, status="insheet")
    log(f"  Sheet: added {len(rows)} companies")


def _lead_for(row, col):
    """The engine's company for a sheet row: by website domain, else by company name."""
    domain = domain_of(row[col["Website"]])
    found = db.leads("domain=? AND status IN ('insheet','drafted','pushed')", (domain,)) if domain else []
    if not found:
        name = row[col["Company"]].strip().lower()
        found = [l for l in db.leads("status IN ('insheet','drafted','pushed')")
                 if pipeline.short_name(l["name"]).lower() == name]
    return found[0] if found else None


def _with_web_facts(lead):
    """News and post leads carry only a headline, and a model fills thin facts with guesses. Add a few search
    snippets about the company (once; they are saved on the lead) so the email can name real details."""
    ctx = lead["context"] or ""
    if len(ctx) > 600 or "From the web:" in ctx:
        return lead
    results = search(f'"{pipeline.short_name(lead["name"])}" {lead["description"] or ""}', 6)
    lines = [f'- {r["title"]}: {r["snippet"]}' for r in results if r["snippet"]]
    if lines:
        db.update_lead(lead["id"], context=ctx + "\n\nFrom the web:\n" + "\n".join(lines))
    return db.leads("id=?", (lead["id"],))[0]


def draft_filled(log=print):
    """For each address in a row's Email cell (one or several, separated by commas) that the engine has not drafted
    for yet: write an email to that person and save it to Gmail Drafts, one draft per person. Names in the Name cell,
    comma-separated in the same order, are used for the greetings. Problems go to the log, never into the sheet."""
    rows = _ws().get_all_values()[1:]
    col = {h: i for i, h in enumerate(HEADERS)}
    profile = db.get_setting("profile")
    drafted = db.get_setting("sheet_drafted") or {}  # lead id -> addresses already drafted for
    used, done = {}, 0
    for row in rows:
        row += [""] * (len(HEADERS) - len(row))
        cell, company = row[col["Email"]].strip(), row[col["Company"]].strip()
        if not cell:
            continue
        emails = list(dict.fromkeys(e.strip(".").lower() for e in EMAIL_RE.findall(cell)))
        if not emails:
            log(f"  {company}: not drafted, '{cell}' has no valid email address")
            continue
        lead = _lead_for(row, col)
        if not lead:
            log(f"  {company}: not drafted, no matching company in the engine")
            continue
        lead = _with_web_facts(lead)
        names = [n.strip() for n in row[col["Name (optional)"]].split(",")]
        have = set(drafted.get(str(lead["id"]), []))
        if lead["status"] == "pushed" and lead["to_email"]:
            have.add(lead["to_email"].lower())
        for i, email in enumerate(emails):
            if email in have:
                continue
            db.update_lead(lead["id"], to_email=email, to_name=names[i] if i < len(names) else "", to_title="",
                           to_conf="found", role=row[col["Role"]].strip() or lead["role"])
            try:
                pipeline.write_draft(db.leads("id=?", (lead["id"],))[0], profile, used)
                pipeline.push_one(db.leads("id=?", (lead["id"],))[0])
            except Exception as e:
                log(f"  {company}: not drafted for {email}, {e}")
                continue
            have.add(email)
            drafted[str(lead["id"])] = sorted(have)
            db.set_setting("sheet_drafted", drafted)
            done += 1
            log(f"  Drafted {company} -> {email}")
    log(f"  Sheet: {done} new Gmail drafts")
