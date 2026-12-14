# OffCampus Engine

Finds startups that are likely to hire a fresher developer, works out who to email there,
writes a short personalised email for each one, and saves it to your Gmail Drafts with your
resume attached. You review and press Send in Gmail. Nothing is ever sent automatically.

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
| Find new startups | Pulls candidates from the sources below, keeps ones not seen before | 1 small call each for funding news and social posts |
| Score fit | Rates each company 0-100 against your profile, 8 companies per call | fast model |
| Find who to email | Hiring-post emails, company website, YC founder pages or LinkedIn, then `first@domain` guesses; Apollo headcount picks founder vs HR | none |
| Write the emails | One 80-120 word email per company | smart model, about 2K tokens each |
| Save drafts to Gmail | IMAP append to Drafts with the resume attached | none |

## Sources

Remote roles only, any company size. A role is dropped when it is on-site, hybrid, or remote but limited to
other countries (e.g. "Remote (US)").

Remote job boards (each post is a real open role):
- **hn**: remote posts in the current Hacker News "Who is hiring?" thread (often includes a direct email)
- **himalayas**: Himalayas entry-level jobs that accept applicants in India
- **jobicy**: Jobicy engineering jobs for APAC / anywhere
- **wwr**: We Work Remotely programming jobs open "anywhere in the world"
- **jobs**: Remotive and RemoteOK developer roles open to India / worldwide

Companies to cold-email (may have no posted role):
- **yc**: Y Combinator companies flagged as hiring that YC lists as fully remote
- **remotelist**: the community [remoteintech/remote-jobs](https://github.com/remoteintech/remote-jobs) list of
  fully-remote / remote-first companies hiring worldwide or in APAC
- **funding**: startups that raised pre-seed to Series B in the last 7 days (Google News)
- **producthunt**: tech products launched in the last 7 days (needs `PRODUCT_HUNT_TOKEN`)

Hiring posts (need `SERPER_API_KEY`; Reddit blocks direct access):
- **social**: LinkedIn and X remote hiring posts
- **reddit**: r/forhire, r/remotejs, r/developersIndia and r/startups hiring posts

### Careers-page check
Every new lead's public job board (Greenhouse, Lever or Ashby) is read during discovery. Its open developer
roles go into the lead so scoring and the email can mention a real role, and a remote junior role is shown in
the lead's "why now". Funding and Product Hunt leads are kept only if their job board has a remote role open to
India or their website says they work remotely.

## Who gets the email

Up to 30 people: founder / CEO / CTO. 31-200: engineering lead, then founder or HR. Larger: HR / talent.
An address published in a hiring post always wins. Every recipient carries a confidence label:
`found` (published somewhere) or `guess` (name pattern, may bounce).

## Groq limits

Defaults assume the free tier: 30 requests/min, 8K tokens/min, 200K tokens/day per model. The app
waits out per-minute limits and stops a run when a model reaches `GROQ_DAILY_TOKENS` (default 180K);
unfinished leads continue on the next run. The header shows tokens used in the last 24 hours.

## Files

`app.py` web API · `pipeline.py` the workflow and prompts · `sources.py` discovery · `contacts.py` email finding ·
`llm.py` Groq client · `gmail.py` draft upload · `db.py` SQLite · `static/index.html` UI · `data/` your local database and resume (not committed)
