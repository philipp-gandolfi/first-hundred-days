#!/usr/bin/env python3
"""Open the issue for today's entry in plan/calendar.csv.

Runs in GitHub Actions with the built-in GITHUB_TOKEN (permission: issues: write).
The issue is opened by github-actions[bot] and assigned to the repository owner,
so the owner gets a notification on GitHub Mobile.

On a scheduled run the script also opens a missing issue for the two previous
days, because GitHub does not repeat a scheduled run that was dropped. Requests
that fail for a passing reason (HTTP 429, 5xx, or a rate limit) are retried.

Standard library only.

    python3 daily_issue.py --calendar plan/calendar.csv   # open today's issue
    python3 daily_issue.py --self-test                    # run the built-in tests

Environment:
    GITHUB_TOKEN   token with issues: write (not needed for a dry run)
    REPOSITORY     owner/name, for example philipp-gandolfi/first-hundred-days
    ASSIGNEE       login that gets the issue (usually the repository owner)
    INPUT_DATE     optional date as YYYY-MM-DD; only this day, no catch-up
    DRY_RUN        "true" shows the issues without opening them
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

API = os.environ.get("GITHUB_API_URL", "https://api.github.com")  # set by GitHub Actions
TZ = ZoneInfo("Europe/Zurich")
TOTAL_DAYS = 100
CATCH_UP_DAYS = 2
ATTEMPTS = 3
MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
STATUS_TEXT = {
    "planned": "Planned",
    "candidate": "Candidate, to be confirmed at the next gate",
    "gate": "Gate day: review the evidence and decide what comes next",
}
LABELS = {
    "day": ("0e8a16", "Daily contribution of the first hundred days"),
    "phase": ("5319e7", "Phase of the first hundred days"),
    "type": ("1d76db", "Contribution type"),
}
TITLE_PATTERN = re.compile(rf"^Day (\d+) of {TOTAL_DAYS} ·")


@dataclass(frozen=True)
class Entry:
    day: int
    when: date
    weekday: str
    phase: int
    kind: str
    title: str
    status: str


class TransientError(RuntimeError):
    """GitHub answered with a status that usually passes (429, 5xx, rate limit)."""


# --- Calendar ---------------------------------------------------------------


def load_calendar(path: str) -> list[Entry]:
    with open(path, encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    entries = [
        Entry(
            day=int(row["day"]),
            when=date.fromisoformat(row["date"]),
            weekday=row["weekday"],
            phase=int(row["phase"]),
            kind=row["type"],
            title=row["title"],
            status=row["status"],
        )
        for row in rows
    ]
    days = [entry.day for entry in entries]
    if len(days) != len(set(days)):
        raise ValueError("calendar has duplicate day numbers")
    return entries


def targets(entries: Sequence[Entry], today: date, catch_up: int) -> list[Entry]:
    """Calendar entries from `catch_up` days before `today` up to `today`, oldest first."""
    wanted = {today - timedelta(days=offset) for offset in range(catch_up + 1)}
    return sorted((e for e in entries if e.when in wanted), key=lambda e: e.when)


# --- Issue content ------------------------------------------------------------


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def issue_title(entry: Entry) -> str:
    return f"Day {entry.day} of {TOTAL_DAYS} · {entry.title}"


def issue_labels(entry: Entry) -> list[str]:
    return ["day", f"phase:{entry.phase}", f"type:{slug(entry.kind)}"]


def long_date(when: date) -> str:
    return f"{MONTHS[when.month - 1]} {when.day}, {when.year}"


def issue_body(entry: Entry) -> str:
    status = STATUS_TEXT.get(entry.status, entry.status)
    return "\n".join(
        [
            f"**Day {entry.day} of {TOTAL_DAYS}** · {entry.weekday}, {long_date(entry.when)}"
            f" · Phase {entry.phase} · {entry.kind}",
            "",
            f"**Planned:** {entry.title}",
            f"**Status:** {status}",
            "",
            "This issue is the to-do, not the proof. The proof is a public URL that GitHub dated today:"
            " a push, pull request, release or comment. List it under Log.",
            "",
            "### Definition of done",
            "- [ ] The contribution has a public URL that GitHub dated today",
            "- [ ] It is verified at its level: tests pass, or every number links to its source",
            "- [ ] The result level is stated (1 to 4)",
            "- [ ] One sentence says who benefits and which condition improves",
            "- [ ] No invented numbers and no personal data; synthetic data is labeled",
            "- [ ] It is logged in the hub",
            "",
            "### Log",
            "- What shipped:",
            "- Proof:",
            "- Level:",
            "",
            "<sub>Opened automatically from plan/calendar.csv. Levels: 1 the tool does its job"
            " · 2 a step gets easier for a real user · 3 a service is delivered"
            " · 4 something improves in people's lives.</sub>",
        ]
    )


# --- GitHub API ---------------------------------------------------------------

Response = tuple[int, Any, dict[str, str]]
RawRequest = Callable[[str, str, dict[str, Any] | None], Response]
Sleep = Callable[[float], None]


def http_request(token: str) -> RawRequest:
    def request(method: str, path: str, payload: dict[str, Any] | None = None) -> Response:
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(API + path, data=data, method=method)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", "first-hundred-days-daily-issue")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                raw = response.read()
                headers = {k.lower(): v for k, v in response.headers.items()}
                return response.status, json.loads(raw) if raw else None, headers
        except urllib.error.HTTPError as error:
            raw = error.read()
            headers = {k.lower(): v for k, v in error.headers.items()}
            try:
                body: Any = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                body = raw.decode(errors="replace")
            return error.code, body, headers

    return request


def is_transient(status: int, headers: dict[str, str]) -> bool:
    if status in (429, 500, 502, 503, 504):
        return True
    return status == 403 and ("retry-after" in headers or headers.get("x-ratelimit-remaining") == "0")


def wait_seconds(headers: dict[str, str], attempt: int) -> float:
    retry_after = headers.get("retry-after", "")
    if retry_after.isdigit():
        return min(float(retry_after), 60.0)
    return min(2.0**attempt * 2, 30.0)


class GitHub:
    """Small client: GET requests are retried, POST requests raise TransientError instead."""

    def __init__(self, raw: RawRequest, repo: str, sleep: Sleep = time.sleep) -> None:
        self.raw, self.repo, self.sleep = raw, repo, sleep

    def get(self, path: str) -> tuple[int, Any]:
        for attempt in range(1, ATTEMPTS + 1):
            status, body, headers = self.raw("GET", path, None)
            if not is_transient(status, headers):
                return status, body
            if attempt < ATTEMPTS:
                self.sleep(wait_seconds(headers, attempt))
        raise TransientError(f"GET {path} still failing: HTTP {status}")

    def post(self, path: str, payload: dict[str, Any]) -> tuple[int, Any]:
        status, body, headers = self.raw("POST", path, payload)
        if is_transient(status, headers):
            raise TransientError(f"POST {path}: HTTP {status}")
        return status, body

    def existing_days(self) -> dict[int, str]:
        """Day numbers that already have an issue (open or closed), with their URLs."""
        found: dict[int, str] = {}
        page = 1
        while True:
            status, items = self.get(
                f"/repos/{self.repo}/issues?labels=day&state=all&per_page=100&page={page}"
            )
            if status != 200:
                raise RuntimeError(f"listing issues failed: HTTP {status}: {items}")
            if not items:
                return found
            for item in items:
                match = TITLE_PATTERN.match(str(item.get("title", "")))
                if match and "pull_request" not in item:
                    found.setdefault(int(match.group(1)), str(item.get("html_url", "")))
            page += 1

    def ensure_labels(self, labels: Sequence[str]) -> None:
        for name in labels:
            status, _ = self.get(f"/repos/{self.repo}/labels/{urllib.parse.quote(name, safe='')}")
            if status == 200:
                continue
            if status != 404:
                raise RuntimeError(f"reading label {name!r} failed: HTTP {status}")
            color, description = LABELS[name.split(":", 1)[0]]
            payload = {"name": name, "color": color, "description": description}
            status, body = self.post(f"/repos/{self.repo}/labels", payload)
            if status not in (201, 422):  # 422: created meanwhile by another run
                raise RuntimeError(f"creating label {name!r} failed: HTTP {status}: {body}")

    def open_issue(self, entry: Entry, assignee: str) -> str:
        payload: dict[str, Any] = {
            "title": issue_title(entry),
            "body": issue_body(entry),
            "labels": issue_labels(entry),
        }
        if assignee:
            payload["assignees"] = [assignee]
        status, body = self.post(f"/repos/{self.repo}/issues", payload)
        if status != 201:
            raise RuntimeError(f"opening the issue failed: HTTP {status}: {body}")
        return str(body["html_url"])


def open_missing(github: GitHub, wanted: Sequence[Entry], assignee: str) -> list[str]:
    """Open an issue for every wanted day that has none. A failed POST is checked and retried."""
    lines: list[str] = []
    pending = list(wanted)
    for attempt in range(1, ATTEMPTS + 1):
        try:
            existing = github.existing_days()
            for entry in list(pending):
                if entry.day in existing:
                    lines.append(f"Day {entry.day} already has an issue: {existing[entry.day]}")
                else:
                    github.ensure_labels(issue_labels(entry))
                    lines.append(f"Opened {github.open_issue(entry, assignee)}")
                pending.remove(entry)
            return lines
        except TransientError as error:
            if attempt == ATTEMPTS:
                raise RuntimeError(f"gave up after {ATTEMPTS} attempts: {error}") from error
            github.sleep(10.0 * attempt)  # let GitHub settle, then check again before posting
    return lines


# --- Main -------------------------------------------------------------------


def today_in_zurich(now: datetime | None = None) -> date:
    return (now or datetime.now(TZ)).astimezone(TZ).date()


def summary(text: str) -> None:
    print(text)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")


def run(
    calendar: str,
    env: dict[str, str],
    raw: RawRequest | None = None,
    sleep: Sleep = time.sleep,
    now: datetime | None = None,
) -> int:
    entries = load_calendar(calendar)
    requested = env.get("INPUT_DATE", "").strip()
    if requested:
        wanted = targets(entries, date.fromisoformat(requested), 0)
    else:
        wanted = targets(entries, today_in_zurich(now), CATCH_UP_DAYS)
    if not wanted:
        summary(f"No calendar entry for {requested or today_in_zurich(now).isoformat()}; nothing to do.")
        return 0

    if env.get("DRY_RUN", "").strip().lower() in ("true", "1", "yes"):
        for entry in wanted:
            summary(
                f"Dry run. Would open (unless it exists): **{issue_title(entry)}**\n\n"
                f"Labels: {', '.join(issue_labels(entry))}\n\n{issue_body(entry)}\n"
            )
        return 0

    repo = env.get("REPOSITORY", "")
    if raw is None:
        token = env.get("GITHUB_TOKEN", "")
        if not token or not repo:
            print("GITHUB_TOKEN and REPOSITORY are required.", file=sys.stderr)
            return 1
        raw = http_request(token)

    for line in open_missing(GitHub(raw, repo, sleep), wanted, env.get("ASSIGNEE", "")):
        summary(line)
    return 0


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description="Open the issue for today's calendar entry.")
    parser.add_argument("--calendar", default="plan/calendar.csv")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    if args.self_test:
        return self_test()
    try:
        return run(args.calendar, dict(os.environ))
    except (RuntimeError, ValueError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


# --- Self-test -----------------------------------------------------------------


def self_test() -> int:
    import contextlib
    import io
    import tempfile
    import unittest

    sample = (
        "day,date,weekday,phase,type,title,status\n"
        '1,2026-12-14,Monday,1,Kickoff,"Open the hub: purpose, rules and log",planned\n'
        "2,2026-12-15,Tuesday,1,Offer,The 25-invoice check,planned\n"
        "3,2026-12-16,Wednesday,1,Inventory,Inventory,planned\n"
        "10,2026-12-23,Wednesday,1,Proof,Second-model review,planned\n"
        "30,2027-01-12,Tuesday,1,Gate 1,Gate 1: 30-day review,gate\n"
    )
    zurich_morning = datetime(2026, 12, 16, 7, 7, tzinfo=TZ)

    class FakeGitHub:
        """Answers like the GitHub REST API; `fail` queues statuses for the next calls."""

        def __init__(self, titles: Sequence[str] = ()) -> None:
            self.issues = [{"title": t, "html_url": f"u{i}"} for i, t in enumerate(titles)]
            self.labels: set[str] = set()
            self.fail: list[int] = []
            self.calls: list[tuple[str, str]] = []
            self.ghost_post = False  # POST fails with 502 although the issue was created

        def __call__(self, method: str, path: str, payload: dict[str, Any] | None) -> Response:
            self.calls.append((method, path))
            if self.fail:
                return self.fail.pop(0), {"message": "busy"}, {}
            if method == "GET" and "/issues?" in path:
                return 200, (self.issues if path.endswith("page=1") else []), {}
            if method == "GET" and "/labels/" in path:
                name = urllib.parse.unquote(path.rsplit("/", 1)[1])
                return (200, {}, {}) if name in self.labels else (404, {}, {})
            if method == "POST" and path.endswith("/labels") and payload is not None:
                self.labels.add(payload["name"])
                return 201, payload, {}
            if method == "POST" and path.endswith("/issues") and payload is not None:
                url = f"https://x/issues/{len(self.issues) + 1}"
                self.issues.append({"title": payload["title"], "html_url": url})
                if self.ghost_post:
                    self.ghost_post = False
                    return 502, {"message": "bad gateway"}, {}
                return 201, {"html_url": url}, {}
            return 500, {}, {}

        def titles(self) -> list[str]:
            return [str(i["title"]) for i in self.issues]

    class Tests(unittest.TestCase):
        def setUp(self) -> None:
            self.calendar = os.path.join(tempfile.mkdtemp(), "calendar.csv")
            with open(self.calendar, "w", encoding="utf-8") as handle:
                handle.write(sample)
            self.env = {"REPOSITORY": "o/r", "ASSIGNEE": "o"}

        def go(self, fake: FakeGitHub, **env: str) -> int:
            return run(self.calendar, {**self.env, **env}, fake, lambda _: None, zurich_morning)

        def test_title_labels_and_body(self) -> None:
            entry = next(e for e in load_calendar(self.calendar) if e.day == 30)
            self.assertEqual(issue_title(entry), "Day 30 of 100 · Gate 1: 30-day review")
            self.assertEqual(issue_labels(entry), ["day", "phase:1", "type:gate-1"])
            self.assertIn("Tuesday, January 12, 2027", issue_body(entry))

        def test_scheduled_run_catches_up_missing_days_oldest_first(self) -> None:
            fake = FakeGitHub(["Day 2 of 100 · The 25-invoice check"])
            self.assertEqual(self.go(fake), 0)
            self.assertEqual(
                fake.titles()[1:],
                ["Day 1 of 100 · Open the hub: purpose, rules and log", "Day 3 of 100 · Inventory"],
            )

        def test_second_run_opens_nothing(self) -> None:
            fake = FakeGitHub()
            self.go(fake)
            self.go(fake)
            self.assertEqual(len(fake.issues), 3)

        def test_day_1_is_not_mistaken_for_day_10(self) -> None:
            fake = FakeGitHub(["Day 10 of 100 · Second-model review"])
            self.go(fake, INPUT_DATE="2026-12-14")
            self.assertIn("Day 1 of 100 · Open the hub: purpose, rules and log", fake.titles())

        def test_transient_errors_are_retried(self) -> None:
            fake = FakeGitHub()
            fake.fail = [503, 502]
            self.assertEqual(self.go(fake, INPUT_DATE="2026-12-15"), 0)
            self.assertEqual(fake.titles(), ["Day 2 of 100 · The 25-invoice check"])

        def test_failed_post_that_still_created_the_issue_is_not_repeated(self) -> None:
            fake = FakeGitHub()
            fake.ghost_post = True
            self.assertEqual(self.go(fake, INPUT_DATE="2026-12-15"), 0)
            self.assertEqual(len(fake.issues), 1)

        def test_permission_error_fails(self) -> None:
            fake = FakeGitHub()
            fake.fail = [403]
            with self.assertRaises(RuntimeError):
                self.go(fake, INPUT_DATE="2026-12-15")

        def test_no_entry_and_dry_run_make_no_calls(self) -> None:
            fake = FakeGitHub()
            self.assertEqual(self.go(fake, INPUT_DATE="2026-12-13"), 0)
            self.assertEqual(self.go(fake, DRY_RUN="true"), 0)
            self.assertEqual(fake.calls, [])

        def test_today_uses_zurich_time(self) -> None:
            late_utc = datetime(2026, 12, 13, 23, 30, tzinfo=ZoneInfo("UTC"))
            self.assertEqual(today_in_zurich(late_utc), date(2026, 12, 14))

    with contextlib.redirect_stdout(io.StringIO()):  # keep the test log free of summaries
        result = unittest.TextTestRunner(verbosity=1).run(
            unittest.defaultTestLoader.loadTestsFromTestCase(Tests)
        )
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
