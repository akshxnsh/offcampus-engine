"""Run by Windows Task Scheduler every night at 9:30 PM: draft Gmail emails for sheet rows where an email was filled.
Log: data/nightly.log."""
import os
import sys
import time

os.chdir(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.getcwd())

from dotenv import load_dotenv  # noqa: E402

load_dotenv(".env")

import sheet  # noqa: E402

with open("data/nightly.log", "a", encoding="utf-8") as f:
    def log(msg):
        f.write(f'{time.strftime("%Y-%m-%d %H:%M")} {msg}\n')
        f.flush()

    try:
        sheet.draft_filled(log)
    except Exception as e:
        log(f"failed: {e}")
