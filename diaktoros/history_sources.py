"""The state-dir and GitHub halves of ``hermes dk history`` (#1657): the broker's write journal,
the finding record, and the PR's reviews, commits and comments. Read-only; an unreadable store or
a failed read is added to ``gaps``, never guessed around."""
from __future__ import annotations

import json

from . import config, gh, stats
from .util import finite_time

EXCERPT = 240                                   # characters of one free text a line shows
CLOCK_END = 253402300800                        # year 10000 UTC: the first instant not shown
# Writes the ledger already shows as its own event (a verdict, answers, a ruling, a filed issue):
# kept for telling a turn that wrote from one that did not, left out of the printed timeline.
_LEDGER_WRITES = {"review", "answers", "ruling_comment", "file_issue", "file_shadow_issue",
                  "ruled_approval", "ruled_dismissal"}


def excerpt(text: object) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= EXCERPT else flat[:EXCERPT - 1] + "…"


def _write_time(value: object) -> float | None:
    """A journaled write's ``at``, or None when no timeline can place or print it (#3220): not a
    finite number, or outside 1970 to 9999 (``CLOCK_END``). Zero is history's "no time"."""
    at = finite_time(value)
    return at if at is not None and 0 < at < CLOCK_END else None


def audit_writes(loop: dict, number: int, gaps: list) -> list:
    """Every write the broker journaled for this PR; a push shows the commit it made. A record
    with no usable time is left out, and one gap counts them all without quoting any (#3220).
    A line that is no record names no PR: one more gap counts those, their PR unknown."""
    path = config.state_dir(loop) / "broker-audit.jsonl"
    try:
        raw = path.read_text()
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as exc:
        gaps.append(f"broker-audit.jsonl is unreadable ({type(exc).__name__}): no write records")
        return []
    out, pushes, untimed, unread = [], {}, 0, 0
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):         # torn, or nested too deep to parse
            entry = None
        if not isinstance(entry, dict):
            unread += 1
            continue
        if entry.get("repo") != loop["repo"] or entry.get("pr") != number:
            continue
        at = _write_time(entry.get("at"))
        if at is None:
            untimed += 1
            continue
        event = {"at": at, "kind": "write", "link": "",
                 "head": str(entry.get("old_head") or entry.get("head") or ""),
                 "who": str(entry.get("role") or "?"), "login": str(entry.get("login") or ""),
                 "operation": str(entry.get("operation") or "?")}
        new = entry.get("new_head")
        if isinstance(new, str) and new:
            # The journal's outcomes (safe_push): published (or published_pr_unverified),
            # unchanged, unknown; an attempt record has none yet (#2135).
            outcome = str(entry.get("outcome") or "")
            event.update(new_head=new, text=f"pushed {new[:7]}" + (
                "" if outcome.startswith("published") else
                " (not confirmed: the branch did not move)" if outcome == "unchanged" else
                " (outcome unknown)"))
            pushes[new] = event                      # the reconciled record replaces the attempt
            continue
        event["text"] = event["operation"].replace("_", " ")
        event["shown"] = event["operation"] not in _LEDGER_WRITES
        out.append(event)
    if untimed:
        gaps.append(f"broker-audit.jsonl: {untimed} write record(s) for this PR have no usable "
                    "time and are left out; a turn that made one may show no write")
    if unread:
        gaps.append(f"broker-audit.jsonl: {unread} line(s) could not be read as a record; which PR "
                    "they are for is unknown, so a write of this PR may be missing")
    return out + list(pushes.values())


def tracked_findings(loop: dict, number: int, gaps: list) -> dict:
    path = config.state_dir(loop) / "findings.json"
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        gaps.append(f"findings.json is unreadable ({type(exc).__name__}): finding lives not shown")
        return {}
    entry = raw.get(str(number)) if isinstance(raw, dict) else None
    found = entry.get("findings") if isinstance(entry, dict) else None
    return found if isinstance(found, dict) else {}


def github_reads(loop: dict, number: int, gaps: list) -> dict:
    """The PR, its reviews, commits and comments, read once each; a failed read is a gap."""
    out = {}
    pr, error = gh.fetch(loop, gh.pr_path(loop, number))
    if isinstance(pr, dict):
        out["pr"] = pr
    else:
        gaps.append(f"GitHub: the PR could not be read ({error or 'no data'})")
    for key, read in (("reviews", gh.reviews_read), ("commits", gh.pr_commits_read),
                      ("comments", gh.issue_comments_read)):
        items, error = read(loop, number)
        if isinstance(items, list):
            out[key] = items
        else:
            gaps.append(f"GitHub: the PR's {key} could not be read ({error or 'no data'})")
    return out


def github_events(loop: dict, number: int, github: dict, events: list) -> list:
    """Review bodies join their receipt; a review, commit or comment without one is its own."""
    receipts = {e["review_id"]: e for e in events if e["kind"] == "review" and e["review_id"]}
    pushed = {e["new_head"]: e for e in events if e.get("new_head")}
    out = []
    for review in github.get("reviews") or []:
        body, link = str(review.get("body") or ""), str(review.get("html_url") or "")
        mine = receipts.get(review.get("id"))
        if mine is not None:
            mine.update(text=f"{mine['text']} — {excerpt(body)}", link=link,
                        login=str((review.get("user") or {}).get("login") or ""))
            continue
        out.append({"at": stats._iso(review.get("submitted_at")) or 0.0, "kind": "github-review",
                    "head": str(review.get("commit_id") or ""), "link": link,
                    "who": str((review.get("user") or {}).get("login") or "?"),
                    "text": f"{gh.review_state(review)} — {excerpt(body)}"})
    for item in github.get("commits") or []:
        sha = str(item.get("sha") or "")
        subject = str((item.get("commit") or {}).get("message") or "").split("\n", 1)[0]
        if sha in pushed:
            pushed[sha]["text"] += f": {excerpt(subject)}"
            continue
        author = item.get("author") if isinstance(item.get("author"), dict) else {}
        when = ((item.get("commit") or {}).get("committer") or {}).get("date")
        out.append({"at": stats._iso(when) or 0.0, "kind": "commit", "head": "",
                    "who": str(author.get("login") or "?"), "link": str(item.get("html_url") or ""),
                    "text": f"commit {sha[:7]}: {excerpt(subject)}"})
    for item in github.get("comments") or []:
        out.append({"at": stats._iso(item.get("created_at")) or 0.0, "kind": "comment",
                    "head": "", "who": str((item.get("user") or {}).get("login") or "?"),
                    "link": str(item.get("html_url") or ""),
                    "text": f"comment: {excerpt(item.get('body'))}"})
    return out


def wait_events(db, repo: str, number: int, runs: list) -> list:
    """Each logged wait (#2080) as an event: why the run waited and until when. The reason is shown
    whole, bounded as the log bounds it (``waits.REASON_MAX``, its end kept), so a claim-time
    failure's closing claimant bracket is not cut off here (#2227). Logs from before #2080 hold none."""
    from .run_supervisor import waits
    heads = {str(run["id"]): run["head"] for run in runs}
    out = []
    for wait in waits.read(db, repo, number):
        until = wait["retry_at"][11:16] if wait["retry_at"] != "-" else "no time set"
        out.append({"at": stats._iso(wait["at"]) or 0.0, "kind": "wait", "who": wait["seat"],
                    "head": heads.get(wait["run"]) or "", "link": "",
                    "text": f"waiting (retry {wait['retries']}) until {until}: "
                            f"{waits._reason(wait['reason'])}"})
    return out
