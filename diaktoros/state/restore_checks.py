"""Whether a ``hermes dk restore`` archive is safe to restore on this install (#496, #587, #783,
#917, #920): ``unsafe`` and the route and state-directory checks it is built from, and
``refusal``, what the install itself says against a restore now.

An archive is input from outside. ``backup`` reads and writes it; this module only judges what
it would write, and never writes anything. Split out of ``backup`` (#1049's PR took that file
over the size ratchet).
"""
from __future__ import annotations

import os
import pathlib
import shlex
import tarfile

from .. import config, route_intent, routes, run_supervisor
from .. import hostdirs
from ..gate import shims as gate_shims


def outside_state_dirs(manifest: dict) -> list[str]:
    """The archive's declared loop state directories that lie outside the Hermes home and the
    loop files' directory (a loop's ``state_dir`` is configurable)."""
    roots = [pathlib.Path(os.path.realpath(r)) for r in (config.home(), config.config_dir())]
    out = []
    for raw in manifest.get("state_dirs") or []:
        path = pathlib.Path(os.path.abspath(str(raw)))
        if not any(path == root or root in path.parents for root in roots):
            out.append(str(path))
    return sorted(set(out))


def archived_loops(archive: pathlib.Path, manifest: dict, problems: list[str]) -> list[dict]:
    """The loop configs that will be in place once this archive is restored: the archive's own
    loop files, plus every live loop it does not replace. An archived loop file that does not
    load is left out, so the routes it would have claimed are judged as unclaimed (stricter) —
    and it still replaces the live loop file of that name, so that loop's claims do not count
    either (review on #917: a broken archived file borrowed the live loop's routes). It is named
    in ``problems``: the restore would stop over it half way (#3884)."""
    from . import backup
    loops: dict = {}
    replaced: set[str] = set()
    place = os.path.realpath(config.config_dir())
    writes = {backup._path_key(entry["path"]) for entry in manifest["files"]}
    new, old = (config.home() / name for name in config.HOST_FILES["runtime"])
    isolated = (backup._path_key(new) in writes          # as ``host_path`` will choose (#3890)
                or backup._path_key(old) in writes and not os.path.lexists(new))
    with tarfile.open(archive, "r:gz") as tar:
        for entry in manifest["files"]:
            target = pathlib.Path(entry["path"])
            if not target.name.endswith(".json") or os.path.dirname(backup._path_key(target)) != place:
                continue
            replaced.add(target.stem)        # a live loop's id is its file's stem
            try:
                loop = config.load_file(target, tar.extractfile(tar.getmember(entry["member"])).read(),
                                        isolated=isolated)
            except (KeyError, OSError, AttributeError, tarfile.TarError, config.ConfigError) as exc:
                problems.append(f"{target}: the archive's loop file does not load ({exc})")
                continue
            if loop["id"] == config.config_file_id(target.name):
                loops[loop["id"]] = loop
            else:
                problems.append(f"{target}: the archive's loop file has the id {loop['id']!r}, and "
                                "does not load as that from a file of this name")
    live, _ = config.readable_loops()
    return list(loops.values()) + [loop for loop in live if loop["id"] not in replaced]


def secret_problems(entry: dict, live, claims: list) -> list[str]:
    """An archived HMAC secret that is not the one this install holds for the route (#920).

    The live route's secret is the reference; with no live route, the claiming loops' intent
    record (``route_intent.load``) is. A restore onto a machine with neither has nothing to
    compare against, so the archive's secret is taken as given there. Returns [] when it matches
    or there is no reference.
    """
    known = []
    if isinstance(live, dict) and live.get("secret"):
        known.append(live["secret"])
    else:
        for loop, role in claims:
            name = route_intent.routes_of(loop).get(role) if loop else None
            try:
                recorded = (route_intent.load(loop) or {}).get(name) if loop else None
            except route_intent.IntentError:
                continue
            if isinstance(recorded, dict) and recorded.get("secret"):
                known.append(recorded["secret"])
    if known and entry.get("secret") not in known:
        return ["secret differs from the one this install holds for the route"]
    return []


def route_problems(entry: dict, live, claims: list) -> list[str]:
    """``secret_problems`` plus ``field_problems``: everything wrong with an archived route."""
    return secret_problems(entry, live, claims) + field_problems(entry, live, claims)


def field_problems(entry: dict, live, claims: list) -> list[str]:
    """The fields of an archived route entry that are not what this plugin writes (#783).

    Naming one of the plugin's scripts is not enough to be trusted: ``prompt`` is the observer's
    message, ``deliver``/``deliver_extra`` its destination, and ``profile``, ``host`` and
    ``events`` decide who is woken. ``claims`` is ``[(loop, role)]``, the restored loops that own
    the route's name; the entry must honour one of them (``gate_shims.contract_drift`` plus the
    seat's profile and delivery). A route no loop claims is held to what needs no config: its
    script's prompt, no delivery-only mode, not switched off, no extra destination — and its
    ``profile``, ``host`` and ``events`` must be the live route's of that name (a restore onto the
    install it came from), since no config says what they should be (review on #917). An
    unclaimed route with no live route to match, and an unclaimed observer route (its destination
    cannot be checked), are refused. A seat's
    ``deliver``/``deliver_extra`` may also equal the live route's own (a restore onto the install
    the backup came from keeps an operator's choice). Returns [] when the entry is fine.
    """
    live = live if isinstance(live, dict) else {}
    script = entry.get("script")
    if not claims:
        if script == route_intent.GATE_SCRIPT["observer"]:
            return ["no restored loop owns this observer route, so its destination cannot be checked"]
        if not live:
            return ["no restored loop owns this route and none is live under its name, so its "
                    "profile, host and events cannot be checked"]
        differ = [key for key in ("profile", "host", "events") if key == "profile"
                  and routes.route_profile(entry) != routes.route_profile(live)
                  or key != "profile" and entry.get(key) != live.get(key)]
        if differ:
            return [f"no restored loop owns this route, and its {', '.join(differ)} differ from "
                    "the live route's"]
        claims = [({}, role) for role in route_intent.GATE_SCRIPT
                  if script == route_intent.GATE_SCRIPT[role]
                  or script in config.LEGACY_GATE_SCRIPTS.get(role, ())]
    best: list[str] | None = None
    for loop, role in claims:
        if script != route_intent.GATE_SCRIPT[role] \
                and script not in config.LEGACY_GATE_SCRIPTS.get(role, ()):
            wrong = ["script"]
        elif loop:
            wrong = gate_shims.contract_drift(loop, role, entry)
            profile = config.seat_profile(loop, role)
            if profile and routes.route_profile(entry) != profile:
                wrong.append("profile")
        else:
            wrong = [key for key, bad in (
                ("prompt", entry.get("prompt") != route_intent.ROUTE_PROMPT[role]),
                ("deliver_only", bool(entry.get("deliver_only"))),
                ("enabled", entry.get("enabled", True) is False)) if bad]
        if role not in ("observer", "observer_urgent"):
            adjudicator = (loop.get("adjudicator") or {}) if loop else {}
            written = (adjudicator.get("deliver", "telegram") if role == "adjudicator"
                       else "discord")
            # "discord" is what every seat route is written with (and what older adjudicator
            # routes carry); "telegram" is the adjudicator's config default.
            allowed = {"discord", written, live.get("deliver")} | (
                set() if loop else {"telegram"})
            if entry.get("deliver") not in allowed:
                wrong.append("deliver")
            if entry.get("deliver_extra") and entry["deliver_extra"] != live.get("deliver_extra"):
                wrong.append("deliver_extra")
        if not wrong:
            return []                    # one claim it honours is enough
        best = sorted(set(wrong)) if best is None else best
    return [f"{', '.join(best or [])} not what this plugin writes for this route"]


def _misplaced(target: pathlib.Path, linked: bool) -> str:
    """Why ``target`` is not written. ``target`` comes from the archive, which is not trusted, so
    what it says to do is decided by this install alone: a way out is offered only for the one
    case it fits, a directory of the plugin's that was moved and linked back (#3961)."""
    plain = (f"{target}: outside this plugin's places (the Hermes home, the loop files' "
             "directory and the archive's state directories) or behind a symlink")
    links = [step for step in [*reversed(target.parents), target] if os.path.islink(step)]
    if not linked or not links:
        return plain
    link = links[0]
    home = pathlib.Path(os.path.abspath(config.home()))
    ours = home in link.parents or link in {pathlib.Path(os.path.abspath(config.state_dir(loop)))
                                            for loop in config.readable_loops()[0]}
    if not ours or not os.path.isdir(link):     # the outermost link: moving it clears the path
        return f"{plain} ({link} is a symlink)"
    return (f"{link} is a symlink (to {os.path.realpath(link)}): a restore never writes to a "
            f"path behind a symlink, so nothing under it can be put back. Move the link aside "
            f"(`mv {shlex.quote(str(link))} {shlex.quote(f'{link}.link')}`) and restore again: "
            "the files this archive holds for that directory are written to an ordinary "
            "directory at that path. To keep them where the link pointed, move that directory "
            "there afterwards and link it back")


def unsafe(manifest: dict, *, allowed_state_dirs=(), archive=None) -> list[str]:
    """Why this archive must not be restored here, or [] (#496 hardening).

    An archive is input from outside: a tampered one must not write outside what this plugin
    owns, install a route that runs anything but this plugin's gates, or replace a route that is
    someone else's. Every file must land inside the Hermes home or the loop files' directory,
    with no symlink in its path; every route must be one of this plugin's gates *and* carry the fields this
    plugin writes for it (prompt, events, profile, host, delivery: ``route_problems``, which also refuses a secret differing from this install's, #920); a live route of
    the same name that is not this plugin's is never overwritten, even with --force.

    A loop's ``state_dir`` may lie elsewhere. The archive declares it, and the archive is not
    trusted (#587): such a directory is written only when the operator named that exact directory
    (``--allow-state-dir DIR``, after the dry run listed it). Naming a parent does not cover it,
    and a named directory the archive does not declare allows nothing.
    """
    roots = [pathlib.Path(os.path.realpath(r)) for r in (config.home(), config.config_dir())]
    outside = [pathlib.Path(d) for d in outside_state_dirs(manifest)]
    named = {pathlib.Path(os.path.abspath(os.path.expanduser(str(d)))) for d in allowed_state_dirs}
    problems = []
    asked = set()

    def judge(target, parent, linked, what):
        inside = any(parent == root or root in parent.parents for root in roots)
        home_dir = next((d for d in outside if parent == d or d in parent.parents), None)
        if linked or not (inside or home_dir):
            note = _misplaced(target, linked)
            problems.extend([] if note in problems else [note])    # one per link, not per file
        elif not inside and home_dir not in named and home_dir not in asked:
            asked.add(home_dir)  # one notice per state directory, not one per path in it
            problems.append(f"{target}: {what} in a loop state directory outside the Hermes home, "
                            f"named by the archive — check it, then re-run with "
                            f"--allow-state-dir {shlex.quote(str(home_dir))} to write it")

    for entry in manifest["files"]:
        target = pathlib.Path(entry["path"])
        parent = pathlib.Path(os.path.realpath(target.parent))
        linked = os.path.islink(target) or parent != pathlib.Path(os.path.abspath(target.parent))
        judge(target, parent, linked, "a file")
    # backup.put_files() also creates every absolute state directory, with or without member files
    # (#768): the directory itself gets the same rules.
    for raw in manifest.get("state_dirs") or []:
        if not pathlib.PurePath(raw).is_absolute():
            continue
        target = pathlib.Path(os.path.abspath(str(raw)))
        real = pathlib.Path(os.path.realpath(target))
        judge(target, real, real != target, "a directory")
    live = routes.all_routes()
    loops = (archived_loops(pathlib.Path(archive), manifest, problems) if archive
             else config.readable_loops()[0])
    claims: dict = {}
    for loop in loops:
        for role, route_name in route_intent.routes_of(loop).items():
            claims.setdefault(route_name, []).append((loop, role))
    for name, entry in (manifest.get("routes") or {}).items():
        if not isinstance(entry, dict) or not route_intent.owned(entry):
            problems.append(f"route {name}: not one of this plugin's gates")
        elif name in live and isinstance(live[name], dict) and not route_intent.owned(live[name]):
            problems.append(f"route {name}: a live route of that name belongs to something else")
        else:
            problems += [f"route {name}: {why}"
                         for why in route_problems(entry, live.get(name), claims.get(name, []))]
    return problems


def unlisted_state(writes, listed, loops: list[dict]) -> list[pathlib.Path]:
    """The plugin's own state among ``writes`` (the paths a restore overwrites) that a backup of
    this install leaves out, so the undo backup takes it too (#3535): the kept state of a loop no
    config names any more (``uninstall`` keeps it), and an empty lock file where the plugin keeps
    its locks. ``listed`` is what the backup takes already. Only under the plugin's state root, the
    gate-failure ledger and the state directories of ``loops`` (the live ones): a path is not the
    plugin's because an archive names it."""
    from . import backup, backup_walk
    keys = frozenset(backup._path_key(path) for path in writes)
    wanted = {pathlib.Path(key) for key in keys - {backup._path_key(entry[0]) for entry in listed}
              if backup_walk.kind(pathlib.Path(key), backup.BackupError) is not None}
    if not wanted:
        return []
    root = pathlib.Path(backup._path_key(config.host_path("state_root")))
    # Each directory in the state root is one loop's (``config.default_state_dir``); a file that is
    # directly in the root is no loop's, so it stays uncovered and refuses the restore.
    places = {root / path.relative_to(root).parts[0] for path in wanted
              if root in path.parent.parents}
    places |= {pathlib.Path(backup._path_key(config.state_dir(loop))) for loop in loops}
    # The loops' places only. A cache with a path the restore writes below it is walked: the
    # restore and this look must agree on what is state, and ``one_each`` has decided.
    prune = backup_walk.caches(places, backup.BackupError, wanted)
    places |= {pathlib.Path(backup._path_key(config.host_path(name)))
               for name in backup_walk.HOST_DIRS}
    return sorted({path for place in places
                   for path in backup._regular_files(place, keep=keys, prune=prune)
                   if path in wanted})


def require_covered(writes, manifest: dict) -> None:
    """Raise ``BackupError`` when something exists now among ``writes`` (the paths a restore
    overwrites) that the undo backup described by ``manifest`` does not hold, so restoring that
    backup could not bring it back (#3535)."""
    from . import backup, backup_walk
    held = {backup._path_key(entry["path"]) for entry in manifest["files"]}
    left = sorted(path for path in writes if backup._path_key(path) not in held
                  and backup_walk.kind(pathlib.Path(path), backup.BackupError) is not None)
    if left:
        raise backup.BackupError(
            f"it would not hold {len(left)} file(s) the restore overwrites, which are not this "
            "plugin's to back up; move them aside: " + ", ".join(left[:5])
            + (" ..." if len(left) > 5 else ""))


def preview_covered(manifest: dict) -> None:
    """``require_covered`` for a dry run (#3835): raise ``BackupError`` when the undo backup of a
    restore of ``manifest`` made now would refuse it. Lists what that backup would hold and writes
    nothing."""
    from . import backup, backup_reads
    writes = [entry["path"] for entry in manifest["files"]]
    files = backup_reads.loop_files(backup.BackupError)
    loops = backup_reads.loops(files)
    listed = backup._listed_files(loops, lock=False, listed=files)[0]
    held = [entry[0] for entry in listed] + unlisted_state(writes, listed, loops)
    require_covered(writes, {"files": [{"path": path} for path in
                                       [*held, run_supervisor.production_ledger()]]})


class _Caches:
    """What in an archive made before #3612 is a loop's cache: a file in a cache directory
    (``hostdirs.CACHE_DIRS``) that sits directly in a loop's state directory. By place, not by
    name alone: the deepest state directory above the file decides, so a directory of such a name
    anywhere else, another loop's state directory inside one included, is state.

    A loop's state directory is one the archive's ``state_dirs`` name, one of a loop here
    (``live``, told by its real path, so through a link above it or at it), or, with none of
    those above the file, a directory in this host's state root: each is one loop's, whether a
    loop file names it or not. ``uninstall`` keeps a loop's state, and the undo archive an older
    version made of a restore over it holds that state, caches included, with no ``state_dirs``.

    Built once for an archive (#4028): each directory is asked about once."""

    def __init__(self, manifest: dict, live=()):
        from . import backup
        self.named = {pathlib.PurePath(name) for name in manifest.get("state_dirs") or []}
        self.live = {os.path.realpath(path) for path in live}
        root = config.host_path("state_root")
        self.roots = {pathlib.PurePath(root), pathlib.PurePath(backup._path_key(root))}
        self.known: dict[pathlib.PurePath, pathlib.PurePath | None] = {}

    def _loop_dir(self, folder: pathlib.PurePath) -> pathlib.PurePath | None:
        """The deepest loop state directory at or above ``folder`` that is named or live."""
        climbed = []
        while folder not in self.known:
            climbed.append(folder)
            if folder in self.named or (self.live and os.path.realpath(folder) in self.live):
                self.known[folder] = folder
            elif folder.parent == folder:
                self.known[folder] = None
            else:
                folder = folder.parent
        for passed in climbed:
            self.known[passed] = self.known[folder]
        return self.known[folder]

    def holds(self, path: str) -> bool:
        target = pathlib.PurePath(path)
        loop_dir = self._loop_dir(target.parent)
        if loop_dir is None:
            loop_dir = next((root / target.relative_to(root).parts[0] for root in self.roots
                             if root in target.parent.parents), None)
            if loop_dir is None:
                return False
        inside = target.relative_to(loop_dir).parts
        return len(inside) > 1 and inside[0] in hostdirs.CACHE_DIRS


def _cache(path: str, manifest: dict, live=()) -> bool:
    """``_Caches`` for one path."""
    return _Caches(manifest, live).holds(path)


def notes(manifest: dict) -> list[str]:
    """Lines for the restore's report, the dry run's and the real one's alike: the state
    directories outside the Hermes home it writes, and the cache files it leaves out."""
    lines = [f"restore: writes a loop state directory outside the Hermes home: {path}"
             for path in outside_state_dirs(manifest)]
    if manifest.get("caches"):
        lines.append(f"restore: left out {manifest['caches']} cache file(s) the archive holds "
                     f"(under {', '.join(f'{name}/' for name in sorted(hostdirs.CACHE_DIRS))} of "
                     "a loop's state directory): the host builds them again, and the caches "
                     "here are left as they are")
    return lines


def one_each(manifest: dict) -> list[dict]:
    """The entries of ``manifest`` a restore puts back, one for each file. A backup lists a file
    once for every loop whose ``state_dir`` holds it, and the ledger with its sidecars again where
    one holds that. The last entry of a file is the one that counts, as when each was put back in
    turn, and a ledger's snapshot has what its sidecars held. The files of the pause this
    restore holds are not among them: a new lock file would let a second restore in, and the marker
    of the pause a backup was taken under would outlast this one (#3834). A migration that was
    unfinished then is in ``migrating``.

    Nor are a loop's caches, which an archive made before #3612 holds (``_Caches``): the host
    builds them again, and the ones on this host are neither overwritten nor removed. How many
    were left out is kept in ``manifest["caches"]``, for the report (``notes``).

    An archive made since says ``no_caches``: the backup left every loop's caches out, so
    nothing in it is one and all of it is written. What it holds below a cache directory is
    state (another loop's state directory there, or what was state before a loop was set up
    around it), and nothing is decided about it a second time: the undo backup takes whatever
    is where a restore writes (``unlisted_state``)."""
    from . import backup, migrate
    named = manifest.get("state_dirs") or []      # an archive is input from outside (#4026)
    if not isinstance(named, list) or not all(isinstance(name, str) for name in named):
        raise backup.BackupError("its manifest's state_dirs is not a list of paths")
    kept = manifest["files"]
    if manifest.get("no_caches") is not True:
        caches = _Caches(manifest, [config.state_dir(loop) for loop in config.readable_loops()[0]])
        kept = [entry for entry in kept if not caches.holds(entry["path"])]
    manifest["caches"] = len({backup._path_key(entry["path"]) for entry in manifest["files"]}
                             - {backup._path_key(entry["path"]) for entry in kept})
    last = {backup._path_key(entry["path"]): entry for entry in kept}
    for key in [key for key, entry in last.items() if entry.get("kind") == "ledger"]:
        for suffix in ("-wal", "-shm", "-journal"):
            last.pop(key + suffix, None)
    for path in (migrate.marker_path(), migrate.lock_path(), migrate._kept_path()):
        last.pop(backup._path_key(path), None)
    return list(last.values())


def as_found(path, *, wal: bool = False) -> tuple | None:
    """What is at ``path`` now, as an identity that a write or a replacement changes and a rename
    does not; ``None`` when nothing is there, or a ledger's ``wal`` that is empty: reading the
    ledger makes one."""
    try:
        at = os.lstat(path)
    except FileNotFoundError:
        return None
    if wal and not at.st_size:
        return None
    return at.st_dev, at.st_ino, at.st_size, at.st_mtime_ns


def found_now(manifest: dict) -> dict:
    """``as_found`` for each target of ``manifest``, and for a ledger's ``-wal``: a commit goes
    there first and leaves the ledger file as it was."""
    wals = [f["path"] + "-wal" for f in manifest["files"] if f.get("kind") == "ledger"]
    return {**{pathlib.Path(wal): as_found(wal, wal=True) for wal in wals},
            **{pathlib.Path(f["path"]): as_found(f["path"]) for f in manifest["files"]}}


def written_meanwhile(path: pathlib.Path) -> Exception:
    """The ``BackupError`` for a target a program outside the pause wrote since the undo backup:
    what it wrote is not in that backup, so it is not overwritten (#3535)."""
    from . import backup
    return backup.BackupError(f"{path} was written while the restore ran, after the backup of the "
                              "live install; run restore again")


def require_same(path: pathlib.Path, at: pathlib.Path, found: dict | None, *,
                 wal: bool = False) -> None:
    """Raise ``written_meanwhile`` unless what is ``at`` (``path``, or where it was set aside) is
    what was at ``path`` before the undo backup (``found``: each target's ``as_found`` then).
    ``wal``: it is a ledger's."""
    if found is not None and as_found(at, wal=wal) != found[path]:
        raise written_meanwhile(path)


def refusal(manifest: dict, *, force: bool) -> str:
    """Why ``restore`` must not write now, or "": a run in flight or uncertain (a ledger that
    cannot be read counts), or existing state it would overwrite without ``--force``. Asked under
    migrate's marker; a refusal writes nothing, so the restore keeps the pause of an interrupted
    migration it picked up (#2594)."""
    from . import backup, migrate
    try:
        busy = migrate.runs_in_flight()
    except migrate.RunsUnknown as exc:
        return str(exc)
    if busy:
        return (f"{busy} run(s) are in flight or uncertain; wait for them (or reconcile them), "
                "then run restore again")
    clash = backup.existing(manifest)
    if clash and not force:
        return ("existing state would be overwritten (use --force):\n  " + "\n  ".join(clash[:20])
                + (f"\n  … {len(clash) - 20} more" if len(clash) > 20 else ""))
    return ""
