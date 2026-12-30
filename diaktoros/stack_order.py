"""The merge order of stacked PRs, for the ready queue (``ready.py``, #3225)."""
from __future__ import annotations


def merge_order(parents: dict[int, int | None]) -> tuple[list[int], dict[int, list[int]]]:
    """``(every PR, parents before children, {member: its cycle})`` for ``{PR: its parent}``.

    PRs go shallowest first, then lowest number. A cycle (each PR based on the next one's branch)
    has no root, so its members count as depth 0 and are named in the second value: they have no
    merge order, and the caller blocks them (#3225). A cycle is listed from its lowest number, so
    every member reads the same one. Each PR is walked once."""
    depth: dict[int, int] = {}
    cycles: dict[int, list[int]] = {}
    for start in parents:
        path: list[int] = []
        number: int | None = start
        while number is not None and number not in depth and number not in path:
            path.append(number)
            number = parents[number]
        if number in path:
            at = path.index(number)
            path, cycle = path[:at], path[at:]
            first = cycle.index(min(cycle))
            cycle = cycle[first:] + cycle[:first]
            for member in cycle:
                depth[member], cycles[member] = 0, cycle
        above = -1 if number is None else depth[number]
        for child in reversed(path):
            above += 1
            depth[child] = above
    return sorted(parents, key=lambda n: (depth[n], n)), cycles
