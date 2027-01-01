#!/usr/bin/env python3
"""Check that every Hermes name this plugin uses exists in the Hermes in hand (#3990).

Usage: hermes_names.py HERMES_ROOT PLUGIN_DIR

HERMES_ROOT is a hermes-agent checkout, run with a Python that has its dependencies. On 2026-12-31
Hermes moved two functions, every seat on a Claude model stopped, and CI was green: nothing in it
asked. Run on the Hermes main leg, this goes red on the first change after such a move.

A name is read from the plugin's source, not run: ``from hermes_cli import auth``, ``auth.X`` on
what was imported, and a ``("hermes_cli.auth", "X")`` pair in a table that is looked up later. The
programs the plugin keeps as strings and runs in Hermes's own Python (``seat_resolver.RESOLVER``)
are read the same way. A name put together at run time is not seen.

A green check says nothing if it could not have gone red. So the same reading is first tried on a
made-up plugin that uses names no Hermes has, and the run fails unless each one is reported.
"""
from __future__ import annotations

import ast
import importlib
import os
import sys
import tempfile
from pathlib import Path

ROOTS = {"agent", "gateway", "hermes_agent", "hermes_cli", "hermes_constants", "hermes_sdk", "providers"}
# What the plugin installs; its tests and CI scripts may name what only one Hermes has.
SOURCES = ("__init__.py", "diaktoros/**/*.py", "dashboard/**/*.py", "scripts/**/*.py")
CANARY = '''from agent.anthropic_adapter import no_such_import
from hermes_cli import auth as known
known.no_such_attribute
TABLE = (("hermes_cli.auth", "no_such_entry"),)
PROGRAM = """
def run():
    # long enough to be read as a program, as the resolver is
    from hermes_cli import runtime_provider as rp
    return rp.no_such_embedded_name()
"""
'''
CANARY_NAMES = {"no_such_import", "no_such_attribute", "no_such_entry", "no_such_embedded_name"}


def _ours(module: object) -> bool:
    return isinstance(module, str) and module.split(".")[0] in ROOTS


def _program(text: str) -> ast.Module | None:
    """A string that is Python source importing something, or None: prose is not."""
    if "import " not in text or "\n" not in text:
        return None
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError):
        return None


def names(tree: ast.AST, where: str, line: int = 0) -> dict[tuple[str, str], str]:
    """``{(module, name): "file:line"}`` for the Hermes names ``tree`` uses; ``""`` for a name
    is the module itself. ``line`` is where an embedded program starts in its file."""
    found: dict[tuple[str, str], str] = {}
    imported: dict[str, str] = {}            # the name here -> what it is in Hermes
    nodes = list(ast.walk(tree))
    for node in nodes:
        at = f"{where}:{line + getattr(node, 'lineno', 0)}"
        if isinstance(node, ast.ImportFrom) and not node.level and _ours(node.module):
            for alias in node.names:
                found.setdefault((node.module, alias.name), at)
                imported[alias.asname or alias.name] = f"{node.module}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if _ours(alias.name):
                    found.setdefault((alias.name, ""), at)
                    imported[alias.asname or alias.name.split(".")[0]] = (
                        alias.name if alias.asname else alias.name.split(".")[0])
        elif isinstance(node, (ast.Tuple, ast.List)) and len(node.elts) == 2:
            module, name = (getattr(item, "value", None) for item in node.elts)
            # Dotted only: ("gateway", "webhook") is a path in a settings file.
            if _ours(module) and "." in module and isinstance(name, str) and name.isidentifier():
                found.setdefault((module, name), at)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            program = _program(node.value)
            if program is not None:
                for key, inner in names(program, where, line + node.lineno - 1).items():
                    found.setdefault(key, inner)
    for node in nodes:
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in imported:
            found.setdefault((imported[node.value.id], node.attr), f"{where}:{line + node.lineno}")
    return found


def used(plugin: Path) -> dict[tuple[str, str], str]:
    found: dict[tuple[str, str], str] = {}
    for path in sorted({p for pattern in SOURCES for p in plugin.glob(pattern)}):
        rel = path.relative_to(plugin).as_posix()
        for key, at in names(ast.parse(path.read_text(encoding="utf-8")), rel).items():
            found.setdefault(key, at)
    return found


def _get(dotted: str) -> object:
    """The module ``dotted``, or the attribute of one."""
    try:
        return importlib.import_module(dotted)
    except ImportError:
        parent, _, name = dotted.rpartition(".")
        if not parent:
            raise
        try:
            return getattr(_get(parent), name)
        except AttributeError:
            raise ImportError(f"{parent} has no {name}") from None


def problem(module: str, name: str) -> str:
    """Why this Hermes does not have ``module.name``, or ""."""
    try:
        _get(f"{module}.{name}" if name else module)
    except Exception as exc:            # a module of Hermes that is there and does not load
        return f"{type(exc).__name__}: {exc}"
    return ""


def missing(plugin: Path) -> tuple[int, dict[tuple[str, str], str]]:
    """How many names were looked up, and ``{(module, name): "file:line (why)"}`` of the lost."""
    found = used(plugin)
    lost = {key: f"{at} ({why})" for key, at in found.items() if (why := problem(*key))}
    return len(found), lost


def main() -> int:
    hermes, plugin = (Path(arg).resolve() for arg in sys.argv[1:3])
    sys.path.insert(0, str(hermes))
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["HERMES_HOME"] = tmp            # importing Hermes reads and may write its home
        (Path(tmp) / "__init__.py").write_text(CANARY)
        _count, lost = missing(Path(tmp))
        unseen = CANARY_NAMES - {name for _module, name in lost}
        if unseen:
            print(f"CANARY FAILED: made-up names passed as present: {sorted(unseen)}")
            return 1
        count, lost = missing(plugin)
    for (module, name), why in sorted(lost.items()):
        print(f"MISSING {module}{'.' + name if name else ''}: used at {why}")
    print(f"{count} Hermes name(s) used, {len(lost)} missing from {hermes}")
    if not count:
        print("NOTHING READ: the plugin uses Hermes, so its source was not found")
    return 1 if lost or not count else 0


if __name__ == "__main__":
    sys.exit(main())
