"""Read and write the Google Sheet tracker."""
from __future__ import annotations

import json
from datetime import date
from typing import Dict, List, Optional, Set

import gspread
from google.oauth2.service_account import Credentials

from .filters import clean_location
from .filters import matched_terms
from .models import Job, job_key

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
REQUIRED = ["Company", "Title", "Location", "Application Status", "Link",
            "Date Posted", "Date Found", "Date Applied"]
AUTO_ADD = {"Date Found"}  # bot-only columns it may add to your header itself
SEEN_HEADER = ["Key", "Company", "Title", "Link", "First Seen", "Last Seen"]


def col_letter(index: int) -> str:
    """0-based column index -> A1 letter(s)."""
    s, n = "", index + 1
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def untouched_bot_rows(rows: List[List[str]], col: Dict[str, int], status: str) -> List[int]:
    """Sheet row numbers (header is row 1) of rows the bot added that you haven't touched:
    Date Found filled in, status still the bot's default, and no Date Applied."""
    def cell(row, name):
        i = col[name]
        return row[i].strip() if len(row) > i else ""
    return [i for i, row in enumerate(rows, start=2)
            if cell(row, "Date Found") and cell(row, "Application Status") == status
            and not cell(row, "Date Applied")]


class Tracker:
    def __init__(self, service_account_json: str, sheet_id: str, tab: str, seen_tab: str):
        creds = Credentials.from_service_account_info(json.loads(service_account_json), scopes=SCOPES)
        self.book = gspread.authorize(creds).open_by_key(sheet_id)
        self.ws = self.book.worksheet(tab)
        self.seen_ws = self._seen_tab(seen_tab)
        self._ensure_seen_header()
        self._load()

    # -- setup
    def _seen_tab(self, title: str):
        try:
            return self.book.worksheet(title)
        except gspread.WorksheetNotFound:
            ws = self.book.add_worksheet(title=title, rows=2000, cols=len(SEEN_HEADER))
            ws.update(range_name="A1", values=[SEEN_HEADER])
            return ws

    def _ensure_seen_header(self) -> None:
        """Tabs made before repost detection have no "Last Seen" column; add it."""
        header = (self.seen_ws.get_all_values() or [[]])[0]
        if header[:len(SEEN_HEADER)] == SEEN_HEADER:
            return
        if getattr(self.seen_ws, "col_count", len(SEEN_HEADER)) < len(SEEN_HEADER):
            self.seen_ws.add_cols(len(SEEN_HEADER) - self.seen_ws.col_count)
        self.seen_ws.update(range_name="A1", values=[SEEN_HEADER])

    def _load(self) -> None:
        rows = self.ws.get_all_values()
        header = rows[0] if rows else []
        missing = [h for h in REQUIRED if h not in header]
        if missing and set(missing) <= AUTO_ADD:
            # Columns only the bot fills in: add them after the last header instead of failing
            start = len(header)
            need = start + len(missing)
            if getattr(self.ws, "col_count", need) < need:
                self.ws.add_cols(need - self.ws.col_count)
            self.ws.update(range_name=f"{col_letter(start)}1", values=[missing])
            return self._load()
        if missing:
            raise RuntimeError(f"Tracker is missing columns: {missing}. Header row is: {header}")
        self.col = {h: header.index(h) for h in REQUIRED}
        if "Term" in header:  # optional; filled with e.g. "Spring 2027" when present
            self.col["Term"] = header.index("Term")
        self.rows = rows[1:]
        # key -> sheet row number (1-based, header is row 1)
        self.row_by_key: Dict[str, int] = {}
        for i, row in enumerate(self.rows, start=2):
            link = row[self.col["Link"]] if len(row) > self.col["Link"] else ""
            k = job_key(link)
            if k:
                self.row_by_key.setdefault(k, i)
        seen_rows = self.seen_ws.get_all_values()[1:]
        self.seen: Set[str] = set()
        self.seen_row: Dict[str, int] = {}      # key -> row number in the seen tab
        self.last_seen: Dict[str, str] = {}     # key -> last date the role was open
        for i, r in enumerate(seen_rows, start=2):
            if not r or not r[0]:
                continue
            self.seen.add(r[0])
            self.seen_row.setdefault(r[0], i)
            if len(r) > 5 and r[5].strip():
                self.last_seen[r[0]] = r[5].strip()

    @property
    def first_run(self) -> bool:
        return not self.seen

    def known(self, job: Job) -> bool:
        return job.key in self.seen or job.key in self.row_by_key

    def known_role(self, keys: List[str], group_key: str) -> bool:
        return group_key in self.seen or any(k in self.seen or k in self.row_by_key for k in keys)

    def repost_keys(self, keys: List[str], group_key: str, today: date, after_days: int) -> List[str]:
        """Postings that make a known role count as reposted: the role had been gone from
        the board for at least `after_days`, and now there's a posting with a new ID."""
        if group_key not in self.seen:
            return []
        fresh = [k for k in keys if k not in self.seen and k not in self.row_by_key]
        last: Optional[str] = self.last_seen.get(group_key)
        if not fresh or not last:
            return []
        return fresh if (today - date.fromisoformat(last)).days >= after_days else []

    # -- writes
    def touch_roles(self, roles, found_date: str) -> None:
        """Record that these roles are open today (for repost detection)."""
        updates = []
        for r in roles:
            row = self.seen_row.get(r.group_key)
            if row and self.last_seen.get(r.group_key) != found_date:
                updates.append({"range": f"F{row}", "values": [[found_date]]})
                self.last_seen[r.group_key] = found_date
        if updates:
            self.seen_ws.batch_update(updates, value_input_option="RAW")

    def _delete_rows(self, nums: List[int]) -> None:
        if nums:
            sid = self.ws.id
            reqs = [{"deleteDimension": {"range": {"sheetId": sid, "dimension": "ROWS",
                                                   "startIndex": n - 1, "endIndex": n}}}
                    for n in sorted(nums, reverse=True)]
            self.book.batch_update({"requests": reqs})

    def off_target_rows(self, status: str, targets: Set[str], companies: Optional[Set[str]] = None) -> List[int]:
        """Untouched bot rows you're no longer looking for: their Term is none of the target
        terms (e.g. "Winter 2027" after you drop winter), or their company was taken off
        companies.yaml."""
        out = []
        for n in untouched_bot_rows(self.rows, self.col, status):
            row = self.rows[n - 2]
            if "Term" in self.col:
                term = row[self.col["Term"]].strip() if len(row) > self.col["Term"] else ""
                if term and not {t.strip() for t in term.split(",")} & targets:
                    out.append(n)
                    continue
            if companies is not None:
                company = row[self.col["Company"]].strip() if len(row) > self.col["Company"] else ""
                if company and company not in companies:
                    out.append(n)
        return out

    def prune_off_target(self, status: str, targets: Set[str], companies: Optional[Set[str]] = None) -> int:
        nums = self.off_target_rows(status, targets, companies)
        self._delete_rows(nums)
        if nums:
            self._load()
        return len(nums)

    def term_only_rows(self, term: str, keep_companies: Set[str]) -> List[int]:
        """Every row (yours or the bot's, edited or not) whose Term is only `term`,
        except rows for the companies in keep_companies."""
        if "Term" not in self.col:
            return []
        keep = {c.strip().lower() for c in keep_companies}
        out = []
        for n, row in enumerate(self.rows, start=2):
            cell = lambda name: row[self.col[name]].strip() if len(row) > self.col[name] else ""
            terms = {t.strip().lower() for t in cell("Term").split(",") if t.strip()}
            if terms and terms == {term.strip().lower()} and cell("Company").lower() not in keep:
                out.append(n)
        return out

    def delete_term_rows(self, term: str, keep_companies: Set[str]) -> List[str]:
        nums = self.term_only_rows(term, keep_companies)
        companies = [self.rows[n - 2][self.col["Company"]] for n in nums]
        self._delete_rows(nums)
        if nums:
            self._load()
        return companies

    def reset(self, status: str) -> int:
        """Start over: delete the bot's untouched rows and forget every posting seen so far.
        Rows you edited (status changed or Date Applied filled in) and your own rows stay."""
        nums = untouched_bot_rows(self.rows, self.col, status)
        self._delete_rows(nums)
        self.seen_ws.clear()
        self.seen_ws.update(range_name="A1", values=[SEEN_HEADER])
        self._load()
        return len(nums)


    def fill_posted_dates(self, jobs: List[Job]) -> int:
        """For rows you already logged, fill in an empty Date Posted."""
        c = self.col["Date Posted"]
        updates = []
        for job in jobs:
            r = self.row_by_key.get(job.key)
            if not r or not job.posted:
                continue
            row = self.rows[r - 2]
            if len(row) <= c or not row[c].strip():
                updates.append({"range": f"{col_letter(c)}{r}", "values": [[job.posted]]})
                row += [""] * (c + 1 - len(row))
                row[c] = job.posted
        if updates:
            self.ws.batch_update(updates, value_input_option="USER_ENTERED")
        return len(updates)

    def add_jobs(self, jobs: List[Job], found_date: str, status: str) -> None:
        if not jobs:
            return
        width = max(self.col.values()) + 1
        out = []
        for job in jobs:
            row = [""] * width
            row[self.col["Company"]] = job.company
            row[self.col["Title"]] = job.title
            row[self.col["Location"]] = clean_location(job.location)
            row[self.col["Application Status"]] = status
            row[self.col["Link"]] = job.url
            row[self.col["Date Posted"]] = job.posted or ""
            row[self.col["Date Found"]] = found_date
            if "Term" in self.col:
                row[self.col["Term"]] = ", ".join(matched_terms(job.title, job.terms))
            out.append(row)
        # Write right below the last row that has any data in the Company..Link columns
        start = len(self.rows) + 2
        last = start + len(out) - 1
        capacity = getattr(self.ws, "row_count", last)
        if last > capacity:  # the tab has a fixed number of rows; grow it before writing past the end
            self.ws.add_rows(last - capacity + 200)
        self.ws.update(range_name=f"A{start}", values=out, value_input_option="USER_ENTERED")
        self.rows.extend(out)

    def mark_seen_role_keys(self, roles, found_date: str) -> None:
        """Remember every posting of every role, plus the role itself, so a role reposted
        for another location later doesn't come back as new."""
        rows = []
        for r in roles:
            for k in [r.group_key] + r.keys:
                if k and k not in self.seen:
                    rows.append([k, r.job.company, r.job.title, r.job.url, found_date, found_date])
                    self.seen.add(k)
                    self.last_seen[k] = found_date
        if rows:
            self.seen_ws.append_rows(rows, value_input_option="RAW")

    def mark_seen(self, jobs: List[Job], found_date: str) -> None:
        new = [j for j in jobs if j.key and j.key not in self.seen]
        if not new:
            return
        self.seen_ws.append_rows(
            [[j.key, j.company, j.title, j.url, found_date] for j in new],
            value_input_option="RAW",
        )
        self.seen.update(j.key for j in new)
