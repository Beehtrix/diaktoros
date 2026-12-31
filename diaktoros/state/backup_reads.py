"""What a backup reads beside the files it archives, read strictly: the loops, the route registry
and the scheduler's watchdog job.

The everyday readers of these are best effort. ``config.all_loops`` lists with a glob,
``routes.all_routes`` answers ``{}`` for any error and ``_cron_jobs``'s callers may drop its
error: right for a listing or a sweep, which must keep going. A backup that takes "could not
read" for "nothing there" writes an archive with no loops, no routes or no job, which verifies,
and a default backup then prunes the good ones (#3985, #3986). Here only "not there" is absent;
anything else raises ``error`` (the caller's ``BackupError``).
"""
from __future__ import annotations

import json
import pathlib
import stat

from .. import config, routes
from ..config import install_marker
from . import backup_walk


def loop_files(error) -> list[pathlib.Path]:
    """The loop files' directory, listed once: every ``*.json`` entry, sorted. The loops, the
    archived loop files and their markers all come from this one list (``loops``, and
    ``backup._loop_files``), so no second listing can disagree with it (#3986)."""
    return backup_walk.named(config.config_dir(), ".json", error)


def loops(listed: list[pathlib.Path]) -> list[dict]:
    """Every loop of ``listed``, loaded as ``config.all_loops`` loads them: a broken file raises,
    and a loop whose install has not finished is listed with the rest."""
    with install_marker.listing():
        return [config.load_id(path.stem) for path in listed]


def _text(path: pathlib.Path, what: str, error) -> str | None:
    """The text of file ``path`` (a symlink to one is followed), or None when it is not there."""
    mode = backup_walk.kind(path, error, follow=True)
    if mode is None:
        return None
    try:
        if not stat.S_ISREG(mode):
            raise OSError("not a regular file")
        return path.read_text()
    except (OSError, UnicodeDecodeError) as exc:
        raise error(f"cannot read {what} {path}: {getattr(exc, 'strerror', None) or exc}") from exc


def _json(path: pathlib.Path, what: str, error):
    """``path`` parsed as JSON, or None when the file is not there."""
    text = _text(path, what, error)
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError as exc:
        raise error(f"cannot read {what} {path}: it is not JSON ({exc})") from exc


def all_routes(error) -> dict:
    """The route registry as stored; ``{}`` when there is no registry file."""
    path = routes.subs_path()
    stored = _json(path, "the route registry", error)
    if stored is not None and not isinstance(stored, dict):
        raise error(f"cannot read the route registry {path}: it holds no table of routes")
    return stored or {}


def watchdog_job(error) -> dict | None:
    """The shared watchdog job's schedule and delivery target, as the scheduler stores them;
    None when there is no job store or no such job in it."""
    from .. import doctor
    from ..cli import common as cli_common  # noqa: PLC0415 - heavy modules
    backup_walk.kind(doctor.cron_store(), error, follow=True)    # ``_cron_jobs`` asks ``exists()``
    jobs, problem = cli_common._cron_jobs({"id": ""})
    if jobs is None:
        raise error(f"cannot read the scheduler's job store: {problem}")
    for job in jobs:
        if str(job.get("name") or "").strip() in cli_common.SHARED_JOB_NAMES:
            return {"name": str(job["name"]).strip(), "schedule": doctor._job_schedule(job),
                    "deliver": doctor._job_deliver(job)}
    return None
