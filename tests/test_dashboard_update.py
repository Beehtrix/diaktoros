"""The desktop page's host API after the plugin is updated under a running dashboard (#3505).

Hermes imports ``dashboard/plugin_api.py`` again in the same process. Each test does that in a
process of its own, on a copy of the plugin whose files change between the two imports."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]

# What Hermes does, with a stand-in for FastAPI: the suite's Python may not have it.
HARNESS = '''
import importlib.util, json, pathlib, sys, time, types
root = pathlib.Path(sys.argv[1])
api, package = root / "dashboard/plugin_api.py", root / "diaktoros"
ROUTES = "hermes_dashboard_plugin_diaktoros_routes"

broken, built = [], []                # what fails: "router", or a route's path; routers made

def failing(what):                    # and which version of the package was loaded by then
    if what in broken:
        mark = getattr(sys.modules.get("diaktoros.wizard_steps"), "MARK", None)
        raise RuntimeError(f"{what} failed on {mark}")

class Router:
    def __init__(self):
        failing("router")
        built.append(self)

    def __getattr__(self, verb):
        return lambda path, *args, **kwargs: failing(path) or (lambda fn: fn)

fastapi = types.ModuleType("fastapi")
fastapi.APIRouter = Router
fastapi.Body = lambda *args, **kwargs: None
fastapi.HTTPException = type("HTTPException", (Exception,), {})
fastapi.Request = fastapi.WebSocket = object
sys.modules["fastapi"] = fastapi

assert not [name for name in sys.modules if name.startswith("diaktoros")]

def mount():
    spec = importlib.util.spec_from_file_location("hermes_dashboard_plugin_diaktoros", api)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

def loaded():                         # the modules, held: an id is used again once one is gone
    return {name: module for name, module in sys.modules.items()
            if name.split(".")[0] in ("diaktoros", ROUTES)}

def replace(path, text):              # an update puts a new file there, later than the load
    time.sleep(0.05)
    path.unlink(missing_ok=True)
    path.write_text(text)
'''


class UpdateUnderARunningDashboard(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.plugin = pathlib.Path(tmp.name).resolve() / "diaktoros"
        skip = shutil.ignore_patterns("__pycache__")
        for folder in ("dashboard", "diaktoros"):
            shutil.copytree(ROOT / folder, self.plugin / folder, ignore=skip)

    def run_in(self, script: str, *flags: str) -> dict:
        done = subprocess.run([sys.executable, *(flags or ("-B",)), "-c", HARNESS + script, str(self.plugin)],
                              capture_output=True, text=True, timeout=120, cwd=self.plugin,
                              env={name: value for name, value in os.environ.items()
                                   if name != "PYTHONDONTWRITEBYTECODE"})
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])
        return json.loads(done.stdout.splitlines()[-1])

    def test_the_updated_api_is_built_from_the_updated_package_alone(self):
        for version in ("with no load time (before #3505)", "with one"):
            with self.subTest(old=version):
                self.setUp()
                got = self.run_in(f'''
new_api, new_steps = api.read_text(), (package / "wizard_steps.py").read_text()
new_init = (package / "__init__.py").read_text()
(package / "wizard_steps.py").write_text("OLD = True\\n")       # an older version's: no FINISH
api.write_text("from diaktoros import util, wizard_steps\\n")
if {version.startswith("with no")}:
    (package / "__init__.py").write_text("")
old = mount()
before = loaded()
replace(package / "wizard_steps.py", new_steps)
replace(package / "__init__.py", new_init)
replace(api, new_api)
new = mount()
kept = sorted(name for name, module in loaded().items() if before.get(name) == module)
print(json.dumps({{"kept": kept, "finish": hasattr(sys.modules["diaktoros.wizard_steps"], "FINISH"),
                  "own": sys.modules[ROUTES].desktop_setup is sys.modules["diaktoros.desktop_setup"]
                         and new.router is sys.modules[ROUTES].router,
                  "old_still_whole": old.wizard_steps.OLD}}))
''')
                self.assertEqual(got, {"kept": [], "finish": True, "own": True,
                                       "old_still_whole": True})

    def test_an_update_that_does_not_load_leaves_the_previous_version_as_it_was(self):
        got = self.run_in('''
mount()
before = loaded()
replace(package / "brand_new.py", "")                          # loads before the broken one does
replace(package / "desktop_api.py", (package / "desktop_api.py").read_text()
        + "\\nfrom . import brand_new\\n")
replace(package / "wizard_steps.py", "raise RuntimeError('broken update')\\n")
try:
    mount()
    said = "loaded"
except RuntimeError as exc:
    said = str(exc)
print(json.dumps({"said": said, "same": loaded() == before, "modules": len(before) > 20}))
''')
        self.assertEqual(got, {"said": "broken update", "same": True, "modules": True})

    def test_an_update_that_fails_after_its_imports_leaves_the_previous_version_too(self):
        # #3507 review F1: only the imports were undone, then only a first try of the file. The
        # error names the version loaded when it was raised, so it is the update that failed (F3).
        last = re.findall(r'(?m)^@router\.\w+\("([^"]+)"', (self.plugin / "dashboard/routes.py").read_text())[-1]
        for what in ("router", last):
            with self.subTest(what):
                self.setUp()
                got = self.run_in(f'''
mount()
before = loaded()
replace(package / "wizard_steps.py", (package / "wizard_steps.py").read_text() + "\\nMARK = 'new'\\n")
broken.append({what!r})
try:
    mount()
    said = "loaded"
except RuntimeError as exc:
    said = str(exc)
print(json.dumps({{"said": said, "same": loaded() == before}}))
''')
                self.assertEqual(got, {"said": f"{what} failed on new", "same": True})

    def test_the_updated_api_is_built_once(self):
        # So there is no second run of it to fail with the new modules already in place (F1).
        got = self.run_in('''
mount()
replace(package / "wizard_steps.py", (package / "wizard_steps.py").read_text())
api = mount()
print(json.dumps({"built": len(built), "served": api.router is built[-1]}))
''')
        self.assertEqual(got, {"built": 2, "served": True})

    def test_an_update_that_keeps_a_files_time_and_size_is_not_taken_from_the_old_compiled_one(self):
        # #3507 review F2: Python judges its compiled files by the source's mtime and size.
        for path, module in (("diaktoros/wizard_steps.py", "diaktoros.wizard_steps"),
                             ("dashboard/routes.py", "hermes_dashboard_plugin_diaktoros_routes")):
            with self.subTest(path):
                self.setUp()
                got = self.run_in(f'''
import importlib.util, os
changed = root / {path!r}
source = changed.read_text()
changed.write_text(source + "\\nMARK = 'old'\\n")
mount()
was = changed.stat()
had = pathlib.Path(importlib.util.cache_from_source(str(changed))).exists()
replace(changed, source + "\\nMARK = 'new'\\n")
os.utime(changed, ns=(was.st_atime_ns, was.st_mtime_ns))
same = (changed.stat().st_mtime_ns, changed.stat().st_size) == (was.st_mtime_ns, was.st_size)
mount()
print(json.dumps({{"compiled": had, "same_time_and_size": same,
                  "mark": sys.modules[{module!r}].MARK}}))
''', "-X", "utf8")
                self.assertEqual(got, {"compiled": True, "same_time_and_size": True, "mark": "new"})

    def test_mounting_again_with_nothing_changed_keeps_what_is_loaded(self):
        got = self.run_in('''
mount()
before = loaded()
routes = before.pop(ROUTES)
mount()
now = loaded()
print(json.dumps({"same": {name: now[name] for name in before} == before and len(now) == len(before) + 1,
                  "routes_again": now[ROUTES] != routes}))
''')
        self.assertEqual(got, {"same": True, "routes_again": True})

    def test_an_update_that_only_removes_a_file_is_an_update(self):
        # #3507 review F4: only the files still there were looked at, so its module stayed.
        got = self.run_in('''
extra = package / "extra.py"
extra.write_text("")
time.sleep(0.05)
mount()
from diaktoros import extra as _loaded
before = loaded()
extra.unlink()
mount()
now = loaded()
print(json.dumps({"had": "diaktoros.extra" in before, "has": "diaktoros.extra" in now,
                  "kept": [name for name in now if name != ROUTES and now[name] == before.get(name)]}))
''')
        self.assertEqual(got, {"had": True, "has": False, "kept": []})

    def test_another_copy_of_the_package_is_not_dropped(self):
        got = self.run_in('''
other = types.ModuleType("diaktoros")
other.__file__ = "/elsewhere/diaktoros/__init__.py"
sys.modules["diaktoros"] = other
try:
    mount()
except ImportError:
    pass
print(json.dumps({"kept": sys.modules.get("diaktoros") is other}))
''')
        self.assertEqual(got, {"kept": True})


if __name__ == "__main__":
    unittest.main()
