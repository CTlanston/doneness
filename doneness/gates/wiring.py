"""Gate ``wiring``: does anything reach the changed modules?

Reachability is traced between modules, along imports, from the project's entry points. It says nothing about
functions: a function that nobody calls inside a module that somebody imports is invisible here.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable

from doneness import langs, util
from doneness.gates import Context, GateResult
from doneness.scope import role

_ROOT_NAMES = frozenset(
    (
        "manage.py", "wsgi.py", "asgi.py", "app.py", "main.py", "setup.py", "conftest.py", "noxfile.py", "fabfile.py",
        "tasks.py", "settings.py", "urls.py", "__main__.py", "__init__.py",
    )
)  # fmt: skip
_CONFIG_FILES = (
    "pyproject.toml", "setup.cfg", "setup.py", "*.cfg", "*.ini", "*.toml", "*.yaml", "*.yml", "*.json", "Procfile",
    "Dockerfile*", "Makefile", "*.sh",
)  # fmt: skip
_CONFIG_LIMIT = 1_000_000
_TOKEN = re.compile(r"[\w./-]+")


class _Modules:
    """The import graph between the Python files of the workspace."""

    def __init__(self, ctx: Context, files: list[str]):
        self._ctx = ctx
        self.files = files
        self._roots = [root.strip("/") for root in ctx.cfg.check.import_roots]
        self._by_name: dict[str, list[str]] = defaultdict(list)
        for path in files:
            for name in self.names(path):
                self._by_name[name].append(path)

    def names(self, path: str) -> list[str]:
        """Dotted names of a file, one for each import root that contains it."""
        found = []
        for root in self._roots:
            prefix = root + "/" if root else ""
            if path.startswith(prefix):
                stem = path[len(prefix) :].removesuffix(".py")
                stem = stem.removesuffix("/__init__") if "/" in stem else stem
                found.append(stem.replace("/", "."))
        return found

    def imported_by(self, path: str) -> set[str]:
        """Files that ``path`` imports. A script also finds its neighbours, as Python does when it runs one."""
        folder = path.rpartition("/")[0].replace("/", ".")
        found: set[str] = set()
        for name in self._ctx.index(path).imports:
            targets = self._by_name.get(name) or (self._by_name.get(f"{folder}.{name}") if folder else None)
            found.update(targets or ())
        found.discard(path)
        return found

    def reach(self, start: Iterable[str], through: set[str]) -> set[str]:
        """Everything reachable from ``start`` along imports between files in ``through``."""
        seen: set[str] = set()
        queue = [path for path in start if path in through]
        while queue:
            path = queue.pop()
            if path not in seen:
                seen.add(path)
                queue.extend(self.imported_by(path) & through - seen)
        return seen


def _config_mentions(ctx: Context) -> set[str]:
    """Every dotted name and path that occurs in a project config file, with the parents of dotted names.

    ``billing.cli:main`` mentions ``billing.cli``, and so does ``billing.cli.main``.
    """
    mentions: set[str] = set()
    for path in ctx.files:
        if not util.matches_any(_CONFIG_FILES, path) or (ctx.root / path).stat().st_size > _CONFIG_LIMIT:
            continue
        for token in _TOKEN.findall(ctx.text(path)):
            token = token.strip(".").removeprefix("/")
            mentions.add(token)
            while "." in token and "/" not in token:
                token = token.rpartition(".")[0]
                mentions.add(token)
    return mentions


def run(ctx: Context) -> GateResult:
    result = GateResult("wiring")
    options = ctx.cfg.check.wiring
    if not options.enabled:
        result.skipped = "disabled"
        return result
    candidates = [
        item
        for item in ctx.supporting("modules", role="source")
        if not util.matches_any(options.exempt, item.path) and not ctx.index(item.path).parse_error
    ]
    if not candidates:
        result.skipped = "no-python-modules"
        return result
    files = [path for path in ctx.files if langs.tier(path) and "modules" in langs.for_path(path).features]
    if len(files) > options.max_files:
        result.skipped = "too-many-files"
        return result

    tests = {path for path in files if role(path, ctx.cfg.check.test_globs) == "test"}
    sources = set(files) - tests
    modules = _Modules(ctx, files)
    mentions = _config_mentions(ctx)
    entrypoints = set(ctx.cfg.check.entrypoints)
    roots = {
        path
        for path in sources
        if path.rsplit("/", 1)[-1] in _ROOT_NAMES
        or path in entrypoints
        or path in mentions
        or any(name in mentions for name in modules.names(path))
        or ctx.index(path).has_main_guard
    }
    if not roots:
        result.skipped = "no-entrypoints"
        return result

    wired = modules.reach(roots, sources)
    from_tests = modules.reach(tests, tests | (sources - wired)) if len(wired) < len(sources) else set()
    for item in candidates:
        if item.path in wired:
            continue
        name = modules.names(item.path)[0] if modules.names(item.path) else item.path
        if item.path in from_tests:
            importers = sorted(path for path in tests if item.path in modules.imported_by(path))
            rule, message = "W002", "only tests import it"
        else:
            importers, rule, message = [], "W001", "nothing imports it"
        result.findings.append(
            ctx.finding(
                rule,
                message,
                file=item.path,
                key=name,
                evidence={"module": name, "importers": importers, "roots_checked": len(roots)},
            )
        )
    result.stats = {"modules": len(candidates), "roots": len(roots)}
    return result
