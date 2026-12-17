# OffCampus Engine

Finds small and mid-size startups (up to 200 people, any country) that offer paid remote
internships, works out the right person to email there, writes a short personalised email for
each one, and saves it to your Gmail Drafts with your resume attached. You review and press Send in Gmail. Nothing is ever sent automatically.

## Setup (once)

1. Copy `.env.example` to `.env` and fill in:
   - `GROQ_API_KEY` from https://console.groq.com/keys
   - `GMAIL_ADDRESS` and `GMAIL_APP_PASSWORD` for the account you send outreach from
     (create the app password at https://myaccount.google.com/apppasswords; 2-Step Verification must be on)
   - optional `APOLLO_API_KEY` (free plan: company headcount and open roles, capped at 70 credits a month;
     Apollo's email reveal is paid-only), `SERPER_API_KEY` (LinkedIn / X / Reddit post search) and
     `PRODUCT_HUNT_TOKEN` (this week's launches)
2. Double-click `run.bat` (or run `.venv\Scripts\python -m uvicorn app:app --port 8765`) and open http://localhost:8765
3. In **Profile & setup**, upload your resume PDF. Review the generated profile; emails only use facts from it.

## Each run

Open **Run**, pick sources and steps, press **Start run**. Then open **Leads**, click a lead to
read or edit its email, switch recipient if needed, and press **Save to Gmail drafts**.

| Step | What happens | Groq use |
|---|---|---|
| Find new startups | Pulls candidates from the sources below (companies in any country, as long as the remote role is open to India), keeps ones not seen before | a few calls for LinkedIn, X and Reddit posts |
| Score fit | Rates each company 0-100 against your profile, 8 companies per call | fast model |
| Find who to email | Post author, website emails, YC founders, LinkedIn people; the AI picks the most relevant one | fast model, 1 small call each |
| Write the emails | One 70-110 word email per company | smart model, about 2K tokens each |
| Save drafts to Gmail | IMAP append to Drafts with the resume attached | none |

## Sources

Paid remote internships at startups of up to 200 people (both limits are in **Profile & setup**). A listing is
dropped when its stated stipend is below the minimum (default 10,000 INR a month; unstated stipends are kept),
its team is over the size limit, or it is on-site, hybrid, or remote only for other countries.

Internship listings (each is a real open role):
- **internshala**: Internshala work-from-home internships in development categories. Companies that post 40+
  internships are skipped as likely training programmes.
- **unstop**: Unstop online internships with a stipend range
- **wellfound**: Wellfound startup intern roles marked remote (found through Google, details from the page)
- **cutshort**: Cutshort "Remote only" startup internships (through Google)
- **careers**: intern roles on startups' own Ashby / Lever / Greenhouse boards that are remote and open to India
- **linkedin**: LinkedIn posts hiring remote developer interns, found through Google (about 20 searches, last month only)
  and read in full from the public post page: the stipend, role and any email to apply to come from the whole post.
  The person who posted becomes the recipient; job-board reposts and company pages have no person, so the usual
  contact search runs. Posts already seen are skipped.
- **social**: X / Twitter posts hiring remote developer interns
- **reddit**: r/developersIndia, r/forhire, r/startups and r/internships posts
- **hn**: Hacker News "Who is hiring?" posts that are remote and mention interns

Startups to cold-email (may have no posted internship):
- **yc**: Y Combinator companies flagged as hiring, fully remote, within the size limit
- **news**: small software companies that just raised a pre-seed / seed / angel round or just launched a product
  (Google News, last month, plus press-release sites). No job post needed: these are cold-outreach targets.
- **antler**: Antler-backed pre-seed and seed startups from 2023 on, any country, best skill match first
- **producthunt**: tech products launched in the last 7 days (needs `PRODUCT_HUNT_TOKEN`)

Google-based sources need `SERPER_API_KEY`.

### Careers-page check
Every new lead's public job board (Greenhouse, Lever or Ashby) is read during discovery, and its open developer
roles go into the lead so scoring and the email can mention a real role.

## Who gets the email

There is no fixed rule. Candidates come from the internship post, named people on the company website, GitHub
committers, the web, Hunter, YC founder pages and a LinkedIn search for founders, engineering leads and engineers,
and recruiters / HR. The person who posted the internship always wins; otherwise the AI picks whoever most likely
handles interns there and the app shows why. General inboxes (hello@, info@) are never used; careers@ only when no
person is found. Apollo supplies the headcount; companies above the size limit are dropped.

## How addresses are found

Cheapest first (`emails.py`):

1. **GitHub commits**: addresses people at the company use in commits to its public repos.
2. **The web**: Google results that mention `@company.com` (talks, blogs, press, old job posts).
3. **Company format**: any real address shows the format (`first@`, `first.last@`, `flast@`, ...), which is then
   applied to the people found on LinkedIn. If none is public, one Hunter credit gives the format.
4. **Mail-server check**: the app asks the company's mail server whether the chosen address exists (nothing is
   sent). Works on many servers; catch-all servers and Outlook-hosted ones won't say.
5. **Finder services**, only for the chosen person and only if still uncertain: Prospeo, Hunter, Snov.io (keys in
   `.env`, each with a monthly credit cap).

Each recipient shows its label: `verified` (server or finder confirmed), `found` (seen in public), `format` (company
format applied), `guess` (first-name guess, may bounce), and the drawer says where the address came from.

## Sheet flow (default)

1. **Run** (Find new startups, Score fit, Add good fits to the Google Sheet) appends each good fit to the sheet:
   Company, Website, Role, Stipend, Why now, Fit, Why it fits.
2. You fill **Email** (and **Name** if you know it) for the companies you want to write to. Several people at one
   company: separate the addresses (and names, in the same order) with commas; each person gets their own draft.
3. Every night at 9:30 PM a Windows scheduled task (`nightly.py`, task "OffCampus Engine - nightly drafts") writes the
   email for each filled row it has not drafted yet and saves it to Gmail Drafts with the resume attached. Log:
   `data/nightly.log`. The same step is on the Run page if you want it now.
4. You send from Gmail. The **Status** column is never written by the engine; it's for tracking replies.

Setup: a Google Cloud service account with the Sheets API enabled, its JSON key in `data/`, the sheet shared with the
service account's address as Editor, and `SHEET_ID` + `GOOGLE_SERVICE_ACCOUNT_FILE` in `.env`.

The older flow (find the recipient, write and save the draft automatically) is still on the Run page, unticked.

## Groq limits

Defaults assume the free tier: 30 requests/min, 8K tokens/min, 200K tokens/day per model. The app
waits out per-minute limits and stops a run when a model reaches `GROQ_DAILY_TOKENS` (default 180K);
unfinished leads continue on the next run. The header shows tokens used in the last 24 hours.

## Files

`app.py` web API · `pipeline.py` the workflow and prompts · `interns.py` internship sources · `sources.py` shared search helpers and other sources · `sheet.py` the outreach sheet · `nightly.py` nightly drafting · `contacts.py` who to email · `emails.py` address finding ·
`llm.py` Groq client · `gmail.py` draft upload · `db.py` SQLite · `static/index.html` UI · `data/` your local database and resume (not committed)
