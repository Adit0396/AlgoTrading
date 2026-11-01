# ORB forward test: setup on your Mac

Simulation only. Nothing here places an order.

## What's in this folder

- `forward_test.py`: runs the day-trader skills for one US session (scanner, then exit plan,
  then Time Machine), checks what really happened, and writes `forward-test-data/results.csv`
  plus `forward-test-data/last_run.json` (rows ready for the Google Sheet).
- Google Sheet: **Day Trader Forward Test**
  https://docs.google.com/spreadsheets/d/1pmIskfCzu1s0D4_YLtVFqU6fIKy_-DvoGFPxdQGz8Zc/edit
- Dashboard: the "ORB Forward Test" artifact in claude.ai, which reads the sheet.

Settings used: $5,000 account, $50 max loss per trade, top 3 breakouts a day by dollar volume,
15-minute opening range, stop at the range midpoint, 1R target, flat by 3:55 PM New York time.

## Step 1: unzip

Unzip this folder somewhere permanent, for example `~/Documents/orb-forward-test`.

## Step 2: paste this into a Claude Code session in the Desktop app

Open the Claude desktop app, go to the Code tab, start a session in the folder from Step 1,
and paste everything between the lines:

---
Set up my ORB forward test in this folder. Simulation only: never place, stage or draft any order.

1. Clone https://github.com/Jakeschincariol/day-trader-skill.git into ./day-trader-skill (skip if it exists).
2. Check python3 is 3.8 or newer.
3. Backfill the last 5 completed US sessions:
   `python3 forward_test.py --repo day-trader-skill --backfill 5`
   This takes a while the first time (it downloads the ~5,900-symbol universe and scans each day).
   If Yahoo refuses or rate-limits, wait a minute and run it again; do not change the script.
4. Read forward-test-data/last_run.json. Read column A of the "Picks" tab in Google Sheet
   1pmIskfCzu1s0D4_YLtVFqU6fIKy_-DvoGFPxdQGz8Zc. For every day in last_run.json whose date is NOT
   already in column A, append that day's `sheet_rows` to Picks!A1 with the Google Sheets connector,
   exactly as given (keep the leading apostrophes).
5. Create a local scheduled task (Only on this computer, this folder) named "orb-forward-test",
   schedule Custom cron `37 7 * * 2-6` (7:37 AM Brisbane, Tuesday to Saturday, after the US close),
   with these instructions:

   "Run the ORB forward test. Simulation only: never place, stage or draft any order.
   In this folder run `python3 forward_test.py --repo day-trader-skill --catch-up` (it runs every recent session not logged yet).
   Then read forward-test-data/last_run.json and column A of the Picks tab in Google Sheet
   1pmIskfCzu1s0D4_YLtVFqU6fIKy_-DvoGFPxdQGz8Zc. For every day in it whose date is not already in column A,
   append that day's sheet_rows to Picks!A1 exactly as given. If the script failed, append nothing and
   say why in one line. Finish with one line per day: the date, the picks and their outcomes, and the day's P&L."

6. Click Run now once on the new task and allow `python3 forward_test.py` and the Google Sheets
   append when asked, so later runs don't stop for approval.
7. Tell me the backfill result in one line per day.
---

## Running it by hand

```
python3 forward_test.py --repo day-trader-skill --catch-up        # any of the last 5 sessions not logged yet
python3 forward_test.py --repo day-trader-skill --last            # most recent session
python3 forward_test.py --repo day-trader-skill --date 2026-10-30 # one session
python3 forward_test.py --repo day-trader-skill --backfill 5      # last 5 sessions
```

Options: `--account 5000 --max-loss 50 --top 3 --min-price 5 --min-volume 200000`.
If you change account or max loss, change the inputs on the sheet's Summary tab too.

## Limits

- Yahoo keeps only about 6 days of 5-minute scan data, so the backfill can't reach further back.
- The Mac must be awake with the Claude app open at 7:37 AM for the scheduled run. A missed run
  gets one catch-up when it wakes; `--catch-up` then fills every session from the last 5 that is missing.
- Fills are modeled at the stop and target prices. Real fills can be worse, especially across a gap.
