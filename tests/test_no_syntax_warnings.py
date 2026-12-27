"""No file of the plugin's warns when Python compiles it: the warning is printed on the first run
after an install, on the wizard's first screen, by a Python nobody running it chose."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import unittest
import warnings

ROOT = pathlib.Path(__file__).resolve().parents[1]


class Compiles(unittest.TestCase):
    def test_every_file_compiles_without_a_warning(self):
        files = [ROOT / "__init__.py", *(path for folder in ("diaktoros", "scripts", "dashboard", "tests", "tools")
                                         for path in sorted((ROOT / folder).rglob("*.py")))]
        self.assertGreater(len(files), 300)
        said = []
        for path in files:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                compile(path.read_text(encoding="utf-8"), str(path), "exec", dont_inherit=True)
            said += [f"{path.relative_to(ROOT)}:{one.lineno}: {one.message}" for one in caught]
        self.assertEqual(said, [])


if __name__ == "__main__":
    unittest.main()
