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
from sources import EMAIL_RE, domain_of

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


def draft_filled(log=print):
    """For each row with an Email the engine has not drafted for that company yet: write the email and save it to
    Gmail Drafts. Problems go to the log (data/nightly.log or the Run page), never into the sheet."""
    rows = _ws().get_all_values()[1:]
    col = {h: i for i, h in enumerate(HEADERS)}
    profile = db.get_setting("profile")
    used, done = {}, 0
    for row in rows:
        row += [""] * (len(HEADERS) - len(row))
        email, company = row[col["Email"]].strip(), row[col["Company"]].strip()
        if not email:
            continue
        lead = _lead_for(row, col)
        if not lead:
            log(f"  {company}: not drafted, no matching company in the engine")
            continue
        if lead["status"] == "pushed" and (lead["to_email"] or "").lower() == email.lower():
            continue  # already drafted for this address
        if not EMAIL_RE.fullmatch(email):
            log(f"  {company}: not drafted, '{email}' does not look like an email address")
            continue
        db.update_lead(lead["id"], to_email=email, to_name=row[col["Name (optional)"]].strip(), to_title="",
                       to_conf="found", role=row[col["Role"]].strip() or lead["role"])
        try:
            pipeline.write_draft(db.leads("id=?", (lead["id"],))[0], profile, used)
            pipeline.push_one(db.leads("id=?", (lead["id"],))[0])
            done += 1
            log(f"  Drafted {company} -> {email}")
        except Exception as e:
            log(f"  {company}: not drafted, {e}")
    log(f"  Sheet: {done} new Gmail drafts")
