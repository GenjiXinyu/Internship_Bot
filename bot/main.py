"""Entry point: python -m bot.main [--dry-run]

Each run:
  1. reads every company's job boards (plus the SimplifyJobs list as a backup),
  2. keeps US engineering internships,
  3. adds postings it hasn't seen before to the Google Sheet,
  4. fills in "Date Posted" for rows you logged yourself,
  5. emails you the new postings.
"""
from __future__ import annotations

import argparse
import json
import re
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Dict, List, Tuple

import yaml

from . import filters, sources
from .filters import is_california, names_season, pick_location, same_role_key, wanted
from .models import Job

ROOT = Path(__file__).resolve().parent.parent


def load_yaml(name: str) -> dict:
    with open(ROOT / name) as f:
        return yaml.safe_load(f)


def fetch_all(companies: List[dict], simplify_url: str) -> Tuple[List[Job], List[str], List[str]]:
    """Returns (jobs, report lines, problems)."""
    tasks = []
    for c in companies:
        for spec in c.get("sources") or []:
            tasks.append((c["name"], spec))

    def run(task):
        name, spec = task
        try:
            return name, spec, sources.run_source(name, spec), None
        except Exception as e:  # one broken board must not stop the others
            return name, spec, [], f"{type(e).__name__}: {e}"

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(run, tasks))

    jobs: List[Job] = []
    report, problems = [], []
    direct_ok: Dict[str, bool] = {}
    for name, spec, got, err in results:
        label = sources.describe(spec)
        if err:
            if spec.get("optional"):
                report.append(f"  [skip] {name:24s} {label}: {err}")
            else:
                report.append(f"  [FAIL] {name:24s} {label}: {err}")
                problems.append(f"{name} ({label}): {err}")
        else:
            direct_ok[name] = True
            kept = sum(1 for j in got if wanted(j.title, j.location, j.terms, j.dept))
            report.append(f"  [ok]   {name:24s} {label}: {len(got)} jobs, {kept} engineering internships")
        jobs.extend(got)

    try:
        listings = sources.load_simplify(simplify_url)
        report.append(f"  [ok]   SimplifyJobs list: {len(listings)} listings")
    except Exception as e:
        listings = []
        report.append(f"  [FAIL] SimplifyJobs list: {e}")
        problems.append(f"SimplifyJobs list: {e}")
    for c in companies:
        got = sources.simplify_jobs(listings, c["name"], c.get("simplify") or [c["name"]])
        if got:
            kept = sum(1 for j in got if wanted(j.title, j.location, j.terms, j.dept))
            report.append(f"         {c['name']:24s} simplify: {len(got)} active, {kept} engineering internships")
        jobs.extend(got)

    # Some companies are only watched for one part of their business (Tesla: Optimus)
    only = {c["name"]: re.compile(c["title_only"], re.I) for c in companies if c.get("title_only")}
    jobs = [j for j in jobs if j.company not in only or only[j.company].search(j.title)]

    # Companies with no working direct source rely on the SimplifyJobs list only
    for c in companies:
        if not direct_ok.get(c["name"]):
            report.append(f"  [note] {c['name']}: no direct feed, using SimplifyJobs list only")

    return jobs, report, problems


def dedupe(jobs: List[Job]) -> List[Job]:
    """Same posting from two sources -> keep one, preferring a direct source and a known date."""
    best: Dict[str, Job] = {}
    for j in jobs:
        if not j.key:
            continue
        cur = best.get(j.key)
        if cur is None:
            best[j.key] = j
            continue
        if cur.source == "simplify" and j.source != "simplify":
            j.posted = j.posted or cur.posted   # keep the date, but not the backup list's title
            if not names_season(j.title) and not j.terms:
                j.terms = cur.terms             # its term, when the company's own title names none
            best[j.key] = j
        else:
            if not cur.posted and j.posted:
                cur.posted = j.posted
            if j.source == "simplify" and not names_season(cur.title) and not cur.terms:
                cur.terms = j.terms
    return list(best.values())


class Role:
    """One role, possibly posted separately for several locations."""

    def __init__(self, members: List[Job]):
        self.members = members
        self.group_key = same_role_key(members[0].company, members[0].title)
        # Show the California posting if there is one, otherwise the first one
        ca = [j for j in members if is_california(j.location)]
        self.job = (ca or members)[0]
        dates = [j.posted for j in members if j.posted]
        self.job.posted = min(dates) if dates else None
        self.job.location = pick_location(self.job.location)

    @property
    def keys(self) -> List[str]:
        return [j.key for j in self.members]


def group_roles(jobs: List[Job]) -> List[Role]:
    groups: Dict[str, List[Job]] = {}
    for j in sorted(jobs, key=lambda j: (j.source == "simplify", j.url)):
        groups.setdefault(same_role_key(j.company, j.title), []).append(j)
    return [Role(m) for m in groups.values()]


def check_sheet(cfg) -> int:
    """Open the tracker and describe it, without writing anything."""
    import gspread
    from google.oauth2.service_account import Credentials
    from .sheet import AUTO_ADD, REQUIRED, SCOPES
    sid = os.environ.get("SHEET_ID", "")
    try:
        creds = Credentials.from_service_account_info(
            json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]), scopes=SCOPES)
        book = gspread.authorize(creds).open_by_key(sid)
    except gspread.SpreadsheetNotFound:
        print("Can't open the sheet: either SHEET_ID is wrong or the sheet isn't shared with the bot's account.")
        return 1
    except Exception as e:
        print(f"Can't open the sheet: {type(e).__name__}: {e}")
        return 1
    print(f"Opened spreadsheet: '{book.title}'")
    print(f"Tabs: {[w.title for w in book.worksheets()]}")
    tab = cfg["sheet"]["tab"]
    try:
        ws = book.worksheet(tab)
    except gspread.WorksheetNotFound:
        print(f"PROBLEM: no tab named '{tab}' (config.yaml sheet.tab)")
        return 1
    rows = ws.get_all_values()
    header = rows[0] if rows else []
    print(f"Tab '{tab}': header {header}; {max(len(rows) - 1, 0)} data rows")
    missing = [h for h in REQUIRED if h not in header]
    auto = [h for h in missing if h in AUTO_ADD]
    missing = [h for h in missing if h not in AUTO_ADD]
    if auto:
        print(f"The first run will add these columns at the end of the header: {auto}")
    print("PROBLEM: missing columns " + str(missing) if missing else "All required columns present.")
    print("Term column: " + ("yes" if "Term" in header else "no (optional)"))
    try:
        seen = book.worksheet(cfg["sheet"]["seen_tab"]).get_all_values()
        print(f"Seen Postings tab: {max(len(seen) - 1, 0)} entries")
    except gspread.WorksheetNotFound:
        print("Seen Postings tab: not there yet (the first run creates it)")
    return 1 if missing else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="Fetch and print what would be added; don't touch the sheet or send email")
    ap.add_argument("--no-email", action="store_true",
                    help="Update the sheet but don't send the email (for re-seeding the tracker)")
    ap.add_argument("--show", default="",
                    help="With --dry-run: also print every raw posting for companies whose name contains this text")
    ap.add_argument("--check", action="store_true",
                    help="Only check that the bot can open the tracker sheet and print what it sees; change nothing")
    ap.add_argument("--delete-term", default="",
                    help='Delete every row whose Term is only this term (e.g. "Spring 2027"), edited or not')
    ap.add_argument("--keep", default="",
                    help="With --delete-term: comma-separated companies whose rows to keep")
    ap.add_argument("--reset", action="store_true",
                    help="Before scanning, delete the bot's untouched rows and its memory of seen postings, "
                         "so this run is a fresh first run")
    args = ap.parse_args(argv)

    cfg = load_yaml("config.yaml")
    companies = load_yaml("companies.yaml")["companies"]
    sources.TZ = sources.ZoneInfo(cfg.get("timezone", "America/Los_Angeles"))
    found_date = sources.today().isoformat()
    filters.configure(cfg.get("target_terms") or ["Summer 2027"], bool(cfg.get("include_undated", True)))
    if args.check:
        return check_sheet(cfg)

    all_jobs, report, problems = fetch_all(companies, cfg["simplify_url"])
    # Merge copies first so the company's own title (e.g. "... Spring 2027") decides, not a backup copy
    jobs = [j for j in dedupe(all_jobs) if wanted(j.title, j.location, j.terms, j.dept)]
    roles = group_roles(jobs)
    print("Sources:")
    print("\n".join(report))
    print(f"\n{len(jobs)} US {'/'.join(cfg.get('target_terms') or ['summer'])} engineering internship postings open across {len(companies)} companies, "
          f"{len(roles)} after merging the same role offered in several locations.")

    if args.dry_run and args.show:
        needles = [n.strip().lower() for n in args.show.split(",") if n.strip()]
        print(f"\nEvery posting fetched for companies matching '{args.show}':")
        for j in sorted(all_jobs, key=lambda j: (j.company, j.source, j.title)):
            if any(n in j.company.lower() for n in needles):
                print(f"  [{'keep' if wanted(j.title, j.location, j.terms, j.dept) else 'drop'}] {j.company} | {j.source} | "
                      f"{j.title} | {j.location} | {j.url}")
        print()

    if args.dry_run:
        for r in sorted(roles, key=lambda r: (r.job.company, r.job.title)):
            j = r.job
            extra = f" (+{len(r.members) - 1} other locations)" if len(r.members) > 1 else ""
            print(f"  {j.company}: {j.title} | {j.location}{extra} | posted {j.posted or '?'} | {j.url}")
        return 0

    from .emailer import build_message, send
    from .sheet import Tracker

    missing = [k for k in ("SHEET_ID", "EMAIL_TO", "GMAIL_APP_PASSWORD", "GOOGLE_SERVICE_ACCOUNT_JSON")
               if not os.environ.get(k)]
    if missing:
        print(f"Missing repository secrets: {', '.join(missing)}. See README.md, 'One-time setup'.")
        return 1
    email_to = os.environ["EMAIL_TO"]

    tracker = Tracker(
        os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"],
        os.environ["SHEET_ID"], cfg["sheet"]["tab"], cfg["sheet"]["seen_tab"],
    )
    if args.delete_term:
        gone = tracker.delete_term_rows(args.delete_term, {k for k in args.keep.split(",") if k.strip()})
        print(f"Deleted {len(gone)} '{args.delete_term}' rows"
              + (f" (companies: {', '.join(sorted(set(gone)))})" if gone else "")
              + (f"; kept rows for {args.keep}" if args.keep else "") + ".")
    if args.reset and problems:
        # A board that failed this run would have its postings forgotten and then come back
        # as "new" on the next run, so don't start over until every board answers.
        print("Reset skipped: some job boards failed this run (listed below). Doing a normal run instead; "
              "try the reset again later.")
    elif args.reset:
        removed = tracker.reset(cfg["sheet"].get("new_status", "Not yet Applied"))
        print(f"Reset: removed {removed} untouched bot rows and cleared the seen list.")
    status = cfg["sheet"].get("new_status", "Not yet Applied")
    pruned = tracker.prune_off_target(status, {f"{se.title()} {y}" for se, y in filters.TARGETS},
                                      {c["name"] for c in companies})
    if pruned:
        print(f"Removed {pruned} untouched rows for terms or companies you're no longer looking for.")
    catch_up = tracker.first_run
    filled = tracker.fill_posted_dates(jobs)
    # A role is new only if none of its postings (any location) has been seen or logged by you
    new_roles = [r for r in roles if not tracker.known_role(r.keys, r.group_key)]
    new = [r.job for r in new_roles]

    # A known role counts as reposted when it had disappeared from the board for a while and
    # now has a posting with a new ID. It gets its own row, marked "(reposted)".
    after_days = int(cfg.get("repost_after_days", 2))
    new_ids = {id(r) for r in new_roles}
    reposted = []
    for r in roles:
        if id(r) in new_ids:
            continue
        fresh = tracker.repost_keys(r.keys, r.group_key, sources.today(), after_days)
        if fresh:
            j = Role([m for m in r.members if m.key in fresh]).job
            reposted.append(replace(j, title=f"{j.title} (reposted)"))
    new += reposted

    tracker.add_jobs(new, found_date, cfg["sheet"].get("new_status", "Not yet Applied"))
    tracker.touch_roles(roles, found_date)
    tracker.mark_seen_role_keys(roles, found_date)
    print(f"Added {len(new) - len(reposted)} new and {len(reposted)} reposted roles to the sheet; "
          f"filled {filled} Date Posted cells.")

    if new and args.no_email:
        print("Email skipped (--no-email).")
    elif new:
        sender = os.environ.get("GMAIL_ADDRESS") or email_to
        msg = build_message(new, sender, email_to, catch_up=catch_up)
        send(msg, sender, os.environ["GMAIL_APP_PASSWORD"])
        print(f"Emailed {len(new)} postings.")  # no address: run logs are public
    else:
        print("Nothing new; no email sent.")

    if problems:
        print("\nSources that failed this run (the SimplifyJobs list still covers these companies):")
        for p in problems:
            print("  " + p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
