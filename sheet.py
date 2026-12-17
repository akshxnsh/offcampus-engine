"""The outreach Google Sheet.

The engine adds every good-fit company as a row. You fill in Email (and Name if you know it). Each night
(nightly.py, 9:30 PM) the engine writes the email for every filled row, saves it to Gmail Drafts with the resume,
and stamps the Draft column. You send from Gmail. The Status column is never touched by the engine: it is for you
(or your mail assistant) to track replies.
"""
import os
import time

import db
import pipeline
from sources import EMAIL_RE

HEADERS = ["Company", "Website", "Role", "Stipend", "Why now", "Fit", "Why it fits", "Link", "Name (optional)",
           "Email", "Draft", "Status", "Added", "Lead ID"]


def _ws():
    import gspread
    gc = gspread.service_account(filename=os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "data/google-service-account.json"))
    ws = gc.open_by_key(os.environ["SHEET_ID"]).sheet1
    if ws.row_values(1) != HEADERS:
        ws.update([HEADERS], "A1")
        ws.format("A1:N1", {"textFormat": {"bold": True}})
        ws.freeze(rows=1)
    return ws


def add_leads(log=print):
    """Append scored (good-fit) leads that are not in the sheet yet; they move to status 'insheet'."""
    todo = db.leads("status='scored'")
    if not todo:
        log("  Sheet: no new good-fit companies to add")
        return
    ws = _ws()
    have = set(ws.col_values(HEADERS.index("Lead ID") + 1)[1:])
    today = time.strftime("%d %b %Y")
    rows, added = [], []
    for l in todo:
        if str(l["id"]) in have:
            continue
        rows.append([pipeline.short_name(l["name"]), l["website"] or "", l["role"] or "", l["stipend"] or "",
                     l["signal"] or "", l["fit_score"] or "", l["fit_reason"] or "", l["signal_url"] or "",
                     "", "", "", "", today, str(l["id"])])
        added.append(l["id"])
    if rows:
        ws.append_rows(rows, value_input_option="RAW")
    for lead_id in added:
        db.update_lead(lead_id, status="insheet")
    log(f"  Sheet: added {len(rows)} companies")


def draft_filled(log=print):
    """For each row with an Email and an empty Draft cell: write the email, save it to Gmail Drafts, stamp Draft."""
    ws = _ws()
    rows = ws.get_all_values()[1:]
    col = {h: i for i, h in enumerate(HEADERS)}
    profile = db.get_setting("profile")
    used, done = {}, 0
    for n, row in enumerate(rows, start=2):
        row += [""] * (len(HEADERS) - len(row))
        email, stamped = row[col["Email"]].strip(), row[col["Draft"]].strip()
        if not email or stamped:
            continue
        cell = f"{chr(ord('A') + col['Draft'])}{n}"
        if not EMAIL_RE.fullmatch(email):
            ws.update([["Not drafted: email looks wrong"]], cell)
            continue
        match = db.leads("id=?", (row[col["Lead ID"]],)) if row[col["Lead ID"]].isdigit() else []
        if not match:
            ws.update([["Not drafted: no matching company in the engine"]], cell)
            continue
        lead = match[0]
        db.update_lead(lead["id"], to_email=email, to_name=row[col["Name (optional)"]].strip(), to_title="",
                       to_conf="found", role=row[col["Role"]].strip() or lead["role"])
        lead = db.leads("id=?", (lead["id"],))[0]
        try:
            pipeline.write_draft(lead, profile, used)
            pipeline.push_one(db.leads("id=?", (lead["id"],))[0])
            ws.update([[f'Drafted {time.strftime("%d %b %Y")}']], cell)
            done += 1
            log(f"  Drafted {lead['name']} -> {email}")
        except Exception as e:
            ws.update([[f"Not drafted: {str(e)[:80]}"]], cell)
            log(f"  {lead['name']}: {e}")
    log(f"  Sheet: {done} new Gmail drafts")
