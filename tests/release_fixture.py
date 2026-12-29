"""A repository's history and GitHub's answers about it, for the release-notes tests (#3154).

``History`` holds a first-parent chain of commits and the pull requests behind them, and
answers the GETs ``release_notes.collect`` makes: the tag, its release, the default branch,
the compare range (paged), the closed pull requests (paged), the pull requests of one commit,
and the target's own commit. ``query`` answers the one GraphQL read, the closed issues (paged).
Every path asked is kept in ``asked``.
"""
from __future__ import annotations

import re

REPO = "acme/widgets"
TAG = "v1.0.0"


def sha(n: int) -> str:
    """A commit id whose first seven characters tell it from the others."""
    return f"{n:07x}".ljust(40, "0")


class History:
    def __init__(self):
        self.commits = [{"sha": sha(1), "parents": [], "commit": {"message": "base"}}]
        self.pulls: dict = {}          # number -> PR payload
        self.unlisted: set = set()     # PRs the closed list leaves out
        self.unreadable: set = set()   # PRs whose commit cannot be asked about
        self.belongs: dict = {}        # sha -> a PR the commit is part of, not its merge commit
        self.base_date = "2026-11-24T00:00:00Z"     # the merge base's commit date
        self.newer = (0, "")           # closed PRs listed first: (how many, their updated_at)
        self.order = None              # the compare range's commits, when not the default
        self.release = {"draft": False, "prerelease": False,
                        "published_at": "2026-11-24T01:50:39Z"}
        self.releases: dict = {}       # other tags' releases
        self.tags: dict = {}           # other tags -> their commit (None: the target's own)
        self.default_branch = "main"
        self.fail: dict = {}           # a piece of a path -> the error its read fails with
        self.asked: list = []
        self.listing_order = None      # a fixed order for the closed list, when set
        self.issues: list = []         # closed issues, as GraphQL gives them (``issue``)
        self.tip_date = "2026-12-01T00:00:00Z"      # every commit's date after the base's
        self.tag_object = sha(1)       # an annotated tag's own id is not its commit's
        self.old = 0                   # closed PRs last updated before the tag, after the rest

    # -- building ---------------------------------------------------------------------------
    def commit(self, subject: str, *, login: str = "bob", extra_parent: bool = False) -> str:
        """A commit on the target itself. ``extra_parent``: a merge commit, whose second
        parent (the PR's own commit) is in the range too, off the first-parent chain."""
        number = len(self.commits) + 1
        parents = [{"sha": self.commits[-1]["sha"]}]          # as GitHub gives them
        if extra_parent:
            side = {"sha": sha(1000 + number), "parents": [dict(parents[0])],
                    "commit": {"message": "the pull request's own commit"},
                    "author": {"login": login}}
            self.side = getattr(self, "side", []) + [side]
            parents.append({"sha": side["sha"]})
        self.commits.append({"sha": sha(number), "parents": parents,
                             "commit": {"message": subject + "\n\nbody",
                                        "committer": {"date": self.tip_date}},
                             "author": {"login": login} if login else None})
        return sha(number)

    def pull(self, number: int, title: str, *, author: str = "alice", labels=(), body: str = "",
             merge: bool = False, bot: bool = False, subject: str | None = None,
             at: str = "2026-12-01T00:00:00Z") -> dict:
        """A merged PR and its commit on the target: a squash, or with ``merge`` a merge."""
        subject = subject or (f"Merge pull request #{number} from x/y" if merge
                              else f"{title} (#{number})")
        landed = self.commit(subject, login=author, extra_parent=merge)
        self.pulls[number] = {
            "number": number, "title": title, "body": body, "merge_commit_sha": landed,
            "merged_at": at, "updated_at": at,
            "user": {"login": author, "type": "Bot" if bot else "User"} if author else None,
            "labels": [{"name": name} for name in labels]}
        return self.pulls[number]

    def issue(self, number: int, closed: str, *by, reason: str = "COMPLETED",
              repo: str = REPO, merged: bool = True) -> None:
        """An issue closed at ``closed``, linked to the pull requests ``by``."""
        self.issues.append({"number": number, "closedAt": closed, "stateReason": reason,
                            "closedByPullRequestsReferences": {"nodes": [
                                {"number": n, "merged": merged,
                                 "repository": {"nameWithOwner": repo}} for n in by]}})

    # -- answering --------------------------------------------------------------------------
    def query(self, document: str, variables: dict):
        self.asked.append("/graphql")
        if "/graphql" in self.fail:
            return None, self.fail["/graphql"]
        assert document.startswith("query(") and "mutation" not in document
        assert f"{variables['owner']}/{variables['name']}" == REPO
        start = int(variables["after"] or 0)
        return {"data": {"repository": {"issues": {
            "nodes": self.issues[start:start + 100],
            "pageInfo": {"hasNextPage": len(self.issues) > start + 100,
                         "endCursor": str(start + 100)}}}}}, ""

    def get(self, path: str):
        self.asked.append(path)
        for piece, error in self.fail.items():
            if piece in path:
                return None, error
        rest = path[len(f"/repos/{REPO}"):]
        if rest == "":
            return {"default_branch": self.default_branch}, ""
        if rest == f"/git/ref/tags/{TAG}":
            return {"object": {"sha": self.tag_object}}, ""
        if rest.startswith("/git/ref/tags/"):
            return None, "HTTP 404"
        if rest.startswith("/commits/tags/"):
            tag = rest.removeprefix("/commits/tags/")
            if tag not in self.tags:
                return None, "HTTP 422"                    # GitHub's answer for no such tag
            return {"sha": self.tags[tag] or self.commits[-1]["sha"]}, ""
        if rest.startswith("/releases/tags/"):
            tag = rest.rsplit("/", 1)[1]
            release = self.release if tag == TAG else self.releases.get(tag)
            return (release, "") if release else (None, "HTTP 404")
        match = re.match(r"/compare/.*\?per_page=100&page=(\d+)\Z", rest)
        if match:
            ranged = self.order or getattr(self, "side", []) + self.commits[1:]
            start = (int(match.group(1)) - 1) * 100
            return {"total_commits": getattr(self, "total", len(ranged)),
                    "merge_base_commit": {"sha": sha(1), "commit": {"committer": {
                        "date": self.base_date}}},
                    "commits": ranged[start:start + 100]}, ""
        match = re.match(r"/pulls\?state=closed.*&page=(\d+)\Z", rest)
        if match:
            listed = [pr for n, pr in sorted(self.pulls.items(), reverse=True)
                      if n not in self.unlisted]
            if self.listing_order:
                listed = [self.pulls[n] for n in self.listing_order]
            listed = [{"number": 7000 + n, "merged_at": None, "merge_commit_sha": sha(7000 + n),
                       "updated_at": self.newer[1]} for n in range(self.newer[0])] + listed
            listed += [{"number": 5000 + n, "merged_at": "2026-10-01T00:00:00Z",
                        "merge_commit_sha": sha(5000 + n), "updated_at": "2026-10-01T00:00:00Z"}
                       for n in range(self.old)]
            start = (int(match.group(1)) - 1) * 100
            return listed[start:start + 100], ""
        match = re.match(r"/commits/([0-9a-f]{40})/pulls\Z", rest)
        if match:
            at = match.group(1)
            mine = [pr for pr in self.pulls.values() if pr.get("merge_commit_sha") == at]
            if any(pr["number"] in self.unreadable for pr in mine):
                return None, "HTTP 502"
            return mine + ([self.pulls[self.belongs[at]]] if at in self.belongs else []), ""
        if re.match(r"/commits/[\w.-]+\Z", rest):
            return {"sha": self.commits[-1]["sha"]}, ""
        raise AssertionError(f"unexpected GitHub read: {path}")
