"""A release "By the numbers", and how its agents challenged each other (#3488).

``add`` puts the figures in the facts ``release_notes.collect`` gathered; ``lines`` prints them.
Only counts, logins and dates: no title, review, finding or prompt text, no tokens and no cost.

One window for everything. The pull requests are the commit range's. Reviews, shadow reviews,
rulings and issues have only a time, so they are counted from the time of the commit the range
starts at to the time of the target's own commit. GitHub closes an issue a moment after the merge
that closes it, so the window for issues is ``CLOSE_LAG_S`` later at both ends: the last pull
request's own issue is this release's, and no issue is two releases'.

What cannot be read is None here, is not printed, and is in the gaps: never a 0. A seat with
nothing to count (no shadow, no adjudicator) is left out with no gap.

- **reviews**: the reviewer's posted reviews with a verdict, from the ledger's receipts. One that
  was being posted and has no verdict on record may or may not be on GitHub: it is a gap.
- **shadow**: shadow reviews, and those that *disagreed*: the reviewer's latest review at the same
  head has the other verdict. With no such review there is nothing to disagree with.
- **rulings**: the adjudicator's, and of them those made over a shadow review.
- **code**: lines of the files the loop's ``release_code`` names (``release_notes_code``).
- **issues**: closed as completed in the window and still closed, and how many of those GitHub
  links to a merged pull request of this range.
"""
from __future__ import annotations

import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from . import release_notes_code, stats_public
from .release_notes_who import WHO
from .state.ledger import read_only
from .util import iso_epoch

CLOSE_LAG_S = 60.0
ISSUE_PAGES_MAX = 30        # 100 closed issues a page
_ISSUES = """query($owner: String!, $name: String!, $since: DateTime!, $after: String) {
 repository(owner: $owner, name: $name) { issues(first: 100, after: $after, states: CLOSED,
  filterBy: {since: $since}, orderBy: {field: CREATED_AT, direction: ASC}) {
  pageInfo { hasNextPage endCursor }
  nodes { number closedAt stateReason closedByPullRequestsReferences(first: 50) {
   nodes { number merged repository { nameWithOwner } } } } } } }"""


def add(db, data: dict, query, code=None) -> None:
    """``data["numbers"]``, and its gaps in ``data["gaps"]``. ``query(document, variables)`` is
    one GraphQL read as ``(payload, error)``, its error already redacted. ``code(old, new)`` is
    ``release_notes_code.changed`` for the loop's ``release_code``; None when it lists none."""
    start, end, gaps = data["since"].get("at"), data["to"].get("at"), []
    # ``whole``: every commit of the range was read, and whether each is a pull request's. Only then
    # is what it lists a total, and only then is a range that lists nothing an empty one.
    whole = data["whole"]
    if not whole:
        gaps.append("not every commit of the range could be read, or asked about: its pull requests are "
                    "not counted, nor which issues they closed")
    out = {"window": None, "pulls": _pulls(data["pulls"]) if whole else None, "code": None,
           "issues": None, "reviews": None, "shadow": None, "rulings": None}
    if start is None or end is None or end < start:
        gaps.append("when the range starts or ends could not be read: issues, reviews and "
                    "rulings are not counted")
    else:
        out["window"] = {"from": _stamp(start), "to": _stamp(end)}
        out["issues"] = _issues(data["repo"], start, end, {e["number"] for e in data["pulls"]} if whole else None,
                                query, gaps)
        out.update(_challenges(db, data["repo"], start, end, gaps))
    if code and not (whole and not data["pulls"] + data["direct"]):
        try:
            out["code"] = code(data["since"]["start"], data["to"]["sha"])
        except release_notes_code.Unread as exc:
            gaps.append(f"the lines of production code were not counted: {exc}")
    data["numbers"] = out
    data["gaps"] += [gap for gap in gaps if gap not in data["gaps"]]


def _n(count: int, one: str) -> str:
    return f"{count:,} {one}{'s' * (count != 1)}"


def _ranked(counts: dict) -> list:
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))


def _by(pulls: dict) -> str:
    """"Maintainers' accounts 312 (@boss)": each group, with a login's own count when it has more
    than one, and an account agents share with theirs, "@boss: Robin 80, Wren 2, unsigned 3"."""
    def named(login: str, count: int, alone: bool) -> str:
        shared = pulls["signed"].get(login)
        said = f"@{login}" + ("" if alone else f" {count:,}")
        if not shared:
            return said
        rows = _ranked(shared["names"]) + [("unsigned", shared["unsigned"])] * bool(shared["unsigned"])
        return said + ": " + ", ".join(f"{name} {n:,}" for name, n in rows)
    said = []
    for who, (heading, _phrase) in WHO.items():
        logins = pulls["by"].get(who) or {}
        apart = "; " if set(logins) & set(pulls["signed"]) else ", "
        names = apart.join(named(login, n, len(logins) == 1) for login, n in _ranked(logins))
        if logins:
            said.append(f"{heading} {sum(logins.values()):,}"
                        + (f" ({names})" if who != "unattributed" else ""))
    return "; ".join(said)


def _table(rows: list) -> list:
    return ["| | |", "|---|---|", *(f"| {name} | {text} |" for name, text in rows)]


def lines(data: dict) -> list:
    """The section as Markdown, or nothing when the figures were not asked for."""
    numbers = data.get("numbers")
    if not numbers:
        return []
    pulls, issues, fought = numbers["pulls"], numbers["issues"], _challenge_rows(numbers)
    if not ((pulls or {}).get("merged") or numbers["code"] or fought or (issues or {}).get("completed")):
        return []                                    # an empty range, or one not read
    rows = [("Pull requests merged", f"**{pulls['merged']:,}**" + (
        f", {pulls['reverted']:,} of them reverted in this release" if pulls["reverted"] else ""))
        ] if pulls else []
    if issues:
        rows.append(("Issues resolved", f"**{issues['completed']:,}**" + (
            f", {issues['by_pull']:,} of them by a pull request in this release"
            if issues["completed"] and issues["by_pull"] is not None else "")))
    if numbers["code"]:
        code = numbers["code"]
        rows.append(("Production code", f"**+{code['added']:,} / \u2212{code['removed']:,}** lines in "
                                        + ", ".join(f"`{path}`" for path in code["paths"])))
    out = ["", "## By the numbers", "", *_table(rows)]
    if pulls and pulls["merged"]:
        out += ["", f"**Who opened the pull requests:** {_by(pulls)}."]
    if fought:
        out += ["", "### How the agents challenged each other", "", *_table(fought)]
    if numbers["window"]:
        out += ["", "Counted from {from} to {to}.".format(**{
            end: at[:16].replace("T", " ") + " UTC" for end, at in numbers["window"].items()})]
    return out


def _challenge_rows(numbers: dict) -> list:
    rows, reviews, shadow, rulings = [], *(numbers[k] for k in ("reviews", "shadow", "rulings"))
    if reviews:
        rows.append(("Reviews", f"**{reviews['total']:,}** on {_n(reviews['pulls'], 'pull request')}: "
                     f"{reviews['changes']:,} asked for changes, {reviews['approved']:,} approved"))
    if shadow:
        rows.append(("Shadow reviews", f"**{shadow['total']:,}**, of which {shadow['disagreed']:,} "
                                       "disagreed with the reviewer"))
    if rulings:
        rows.append(("The adjudicator's rulings",
                     f"**{rulings['total']:,}** on {_n(rulings['pulls'], 'pull request')}: "
                     f"{rulings['accepted']:,} accepted, {rulings['rejected']:,} rejected"))
        over = rulings["over_shadow"]
        if over:
            rows.append(("Of those, over a shadow review",
                         f"{over['total']:,}: {over['accepted']:,} accepted, {over['rejected']:,} rejected"))
    return rows


def _stamp(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pulls(entries: list) -> dict:
    """Every pull request merged in the range, one later reverted too, by who opened it."""
    by, signed = {}, {}
    for entry in entries:
        login = entry["author"] or "?"
        by.setdefault(entry["who"], Counter())[login] += 1
        signed.setdefault(login, Counter())[entry["signed"]] += 1
    return {"merged": len(entries), "reverted": sum(bool(e["reverted_by"]) for e in entries),
            "by": {who: dict(sorted(logins.items())) for who, logins in sorted(by.items())},
            # An account with a signature on none of them is not one that agents share.
            "signed": {login: {"names": {name: names[name] for name in sorted(set(names) - {None})},
                               "unsigned": names[None]}
                       for login, names in sorted(signed.items())
                       if set(names) - {None}}}


def _issues(repo: str, start: float, end: float, pulls: set | None, query, gaps: list) -> dict | None:
    """``pulls``: the range's, or None when they are not all known: then ``by_pull`` is not either."""
    owner, _, name = repo.partition("/")
    asked = {"owner": owner, "name": name, "since": _stamp(start), "after": None}
    done = linked = 0
    for _page in range(ISSUE_PAGES_MAX):
        payload, error = query(_ISSUES, asked)
        try:
            if payload.get("errors"):
                raise ValueError("GitHub answered with an error")
            listed = payload["data"]["repository"]["issues"]
            for issue in listed["nodes"]:
                closed = iso_epoch(issue["closedAt"])
                if issue["stateReason"] == "COMPLETED" and (
                        start < closed - CLOSE_LAG_S <= end):
                    done += 1
                    linked += any(pr["merged"] and pr["number"] in (pulls or ()) and
                                  pr["repository"]["nameWithOwner"].lower() == repo.lower()
                                  for pr in issue["closedByPullRequestsReferences"]["nodes"])
            if not listed["pageInfo"]["hasNextPage"]:
                return {"completed": done, "by_pull": None if pulls is None else linked}
            asked = {**asked, "after": listed["pageInfo"]["endCursor"]}
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            why = error or (str(exc) if type(exc) is ValueError else "an answer of another shape")
            gaps.append(f"the closed issues could not be read ({why}): issues are not counted")
            return None
    gaps.append(f"more than {ISSUE_PAGES_MAX * 100} issues were closed since the range starts: "
                "issues are not counted")
    return None


def _challenges(db, repo: str, start: float, end: float, gaps: list) -> dict:
    """``reviews``, ``shadow`` and ``rulings`` from the ledger, each None when there are none."""
    missing = "reviews, shadow reviews and rulings are not counted"
    if db is None or not Path(db).is_file():
        gaps.append(f"no run ledger: {missing}")
        return {}
    try:
        first, unsettled = _first_and_unsettled(Path(db), repo, start, end)
        rows = stats_public.read_ledger(Path(db), repo, ("reviews", "shadows", "rulings"), _rows)
    except sqlite3.Error as exc:
        gaps.append(f"the run ledger could not be read ({type(exc).__name__}): {missing}")
        return {}
    if first is None or first > start:
        gaps.append("the run ledger " + (f"starts at {_stamp(first)}, after the range does"
                                         if first is not None else "has no run of this repository")
                    + f": {missing}")
        return {}
    if unsettled:
        gaps.append(f"{unsettled} review{'s' * (unsettled != 1)} {'were' if unsettled != 1 else 'was'} "
                    "being posted and no verdict is on record: not counted")

    def within(kind: str) -> list:
        return [row for row in rows[kind] if start <= row["created"] < end]
    # What the reviewer said by the range's end: a later review is another release's (#3617).
    latest = stats_public.approvals({"reviews": [r for r in rows["reviews"] if r["created"] < end]})
    shadows = [(stats_public.verdict(row), latest.get((row["pr"], row["head"]), ("",))[0])
               for row in within("shadows")]
    over = [ruling for ruling, _shadow in stats_public.over_shadow(rows, start, end)]
    return {"reviews": _tally(within("reviews"), stats_public.verdict, "approved", "changes"),
            "shadow": {"total": len(shadows), "disagreed": sum(
                {mine, theirs} == {"approved", "changes"} for mine, theirs in shadows)}
            if shadows else None,
            "rulings": {**ruled, "over_shadow": _tally(over, _ruling, "accepted", "rejected")}
            if (ruled := _tally(within("rulings"), _ruling, "accepted", "rejected")) else None}


def _rows(con, sql: str, args: tuple) -> list:
    """One table's rows. One this ledger lacks, or has without a column asked for, raises: the
    public export reads that as no rows, and here it would be a 0 that nobody read."""
    return con.execute(sql, args).fetchall()


def _ruling(row) -> str:
    return {"ACCEPT": "accepted", "REJECT": "rejected"}.get(row["verdict"], "other")


def _tally(rows: list, said, *kinds: str) -> dict | None:
    """``{total, pulls, <kind>: n}`` of the rows whose verdict is one of ``kinds``."""
    counts = Counter(said(row) for row in rows)
    pulls = {row["pr"] for row in rows if said(row) in kinds}
    total = sum(counts[kind] for kind in kinds)
    return {"total": total, "pulls": len(pulls), **{k: counts[k] for k in kinds}} if total else None


def _first_and_unsettled(db: Path, repo: str, start: float, end: float) -> tuple:
    """When the ledger's first run of ``repo`` was made, and the reviews of the window that were
    being posted and have no verdict."""
    con = read_only(db)
    try:
        (first,) = con.execute("SELECT MIN(created) FROM runs WHERE repo=?", (repo,)).fetchone()
        (unsettled,) = con.execute(
            "SELECT COUNT(*) FROM review_receipts x JOIN runs r ON r.id=x.run_id WHERE r.repo=? "
            "AND r.seat='reviewer' AND x.created>=? AND x.created<? AND "
            "(x.verdict IS NULL OR x.state NOT IN ('posted','confirmed'))",
            (repo, start, end)).fetchone()
        return first, unsettled
    finally:
        con.close()
