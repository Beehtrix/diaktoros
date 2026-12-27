"""The file Hermes loads for the Desktop page's host API: ``routes.py``, on the package it goes with.

After an update Hermes imports this file again in the running dashboard. It drops the modules it
loaded itself, not the ``diaktoros`` package they import, so new code met old modules: an error
at best, and otherwise an API made of two versions (#3505). So the package is loaded again when
its files changed, and ``routes.py`` is run here, once and whole. Hermes keeps the previous
routes serving when that fails, and they need their own modules: they are put back. Nothing in
this file comes after that, so nothing else of it can fail with the new modules in place.

A request still running imports some modules only when it gets to them, and would get the new
ones. So the old package's requests finish first, and no more of them start (#3509).
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:          # Hermes imports this file by path, not as a package
    sys.path.insert(0, str(_ROOT))

# How long an update waits for the requests still running, in seconds. One that takes longer can
# meet the new modules; the update is not held up for it.
_WAIT = 10.0
_REQUESTS = "diaktoros.page_requests"


def _package() -> list:
    return [name for name in list(sys.modules)     # a copy: other threads import meanwhile
            if name == "diaktoros" or name.startswith("diaktoros.")]


def _drop_old_bytecode(path: pathlib.Path) -> None:
    """Remove ``path``'s compiled file when it was made before ``path`` was put there. Python
    takes one for current by the source's mtime and size, and an update may keep both."""
    compiled = pathlib.Path(importlib.util.cache_from_source(str(path)))
    if compiled.exists() and compiled.stat().st_mtime <= path.stat().st_ctime:
        compiled.unlink(missing_ok=True)


def _take_outdated() -> dict:
    """The ``diaktoros`` modules this process loaded before the plugin's files last changed, taken
    out of ``sys.modules`` once their requests are done; empty when what is loaded is what is on
    disk. A file's ctime is when it was put there, whatever its mtime says. A package with no
    ``LOADED_AT`` is from before it: outdated. So is one with a module whose file is gone."""
    package = sys.modules.get("diaktoros")
    folder = _ROOT / "diaktoros"
    origin = getattr(package, "__file__", None)
    if not origin or pathlib.Path(origin).resolve().parent != folder:
        return {}                       # not loaded, or another copy's: not this file's to drop
    files = list(folder.rglob("*.py"))
    gone = {origin for name in _package() if (origin := getattr(sys.modules[name], "__file__", None))
            and not pathlib.Path(origin).exists()}
    newest = max(path.stat().st_ctime for path in files)
    if newest <= getattr(package, "LOADED_AT", 0.0) and not gone:
        return {}
    for path in files:
        _drop_old_bytecode(path)
    importlib.invalidate_caches()
    requests = sys.modules.get(_REQUESTS)
    if requests is not None:            # None: a version from before it
        requests.close(_WAIT)
    return {name: sys.modules.pop(name) for name in _package()}


def _load():
    """``routes.py``'s router. When it does not load, every module is as it was before."""
    path = pathlib.Path(__file__).resolve().with_name("routes.py")
    name = f"{__name__}_routes"         # Hermes knows a plugin's own modules by this prefix
    before, outdated = sys.modules.get(name), _take_outdated()
    try:
        _drop_old_bytecode(path)
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module      # while it runs: FastAPI resolves annotations by module
        spec.loader.exec_module(module)
        return module.router
    except BaseException:
        sys.modules.pop(name, None)
        if before is not None:
            sys.modules[name] = before
        if outdated:
            for loaded in _package():
                del sys.modules[loaded]
            sys.modules.update(outdated)
            if _REQUESTS in outdated:
                outdated[_REQUESTS].reopen()
        raise


router = _load()
