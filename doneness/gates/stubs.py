"""Gate ``stubs``: is there an implementation?

A function whose body does nothing is either unfinished or finished on purpose, and only sometimes can the text tell
which. A new plain function of a module has no innocent reading, so that blocks. An empty method can be an override or
a null object, and an empty function below a decorator can be a command group or a registered handler; those only warn.
Two signs weigh more. One that raises NotImplementedError says itself that something is missing, and one that had an
implementation before the change has lost it. That is not certified, but not refuted either: a subclass that is not in
this project may provide what is missing, and a method may be kept only for those who still call it.
"""

from __future__ import annotations

import re

from doneness import langs, util
from doneness.gates import Context, GateResult
from doneness.langs.base import FunctionInfo

_UNCHANGED = "unchanged"
_EMPTIED = "emptied"
# What there is to say about it: by the contexts of langs.base.STUB_CONTEXTS, and two that take the base to see.
_READINGS = {
    "method": "a method may be meant that way",
    "decorated": "its decorator may do the work",
    "conditional": "it may be a fallback",
    "migration": "a migration may have nothing to do",
    _UNCHANGED: "it had none before the change either",
    _EMPTIED: "it had one before the change",
}


def _overridden_in(ctx: Context, origin: str, fn: FunctionInfo) -> str | None:
    """Path of a class that inherits from the stub's class and implements the method, if there is one."""
    language = langs.for_path(origin)
    if fn.class_name is None or "modules" not in language.features:
        return None
    mentions = re.compile(rb"\b" + re.escape(fn.class_name.encode()) + rb"\b")
    for path in ctx.files:
        if (
            langs.for_path(path) is not language
            or not langs.tier(path)
            or not mentions.search(util.read_bytes(ctx.root / path) or b"")
        ):
            continue
        for info in ctx.index(path).classes.values():
            if fn.class_name in info.bases and fn.name in info.methods:
                return path
    return None


def _at_the_base(ctx: Context, path: str, fn: FunctionInfo) -> list[FunctionInfo]:
    """The definitions of the function before the change, in this file or in one that has lost it."""
    found: list[FunctionInfo] = []
    for item in ctx.scope.files if ctx.scope.base else ():
        if item.role != "source" or langs.for_path(item.path) is not langs.for_path(path) or item.status == "added":
            continue
        if item.path != path and any(other.qualname == fn.qualname for other in ctx.index(item.path).functions):
            continue  # it is still there, so this one is another function of that name
        found += [old for old in ctx.base_index(item.path).functions if old.qualname == fn.qualname]
    return found


def _context(ctx: Context, path: str, fn: FunctionInfo) -> str | None:
    """Which of ``_READINGS`` applies to a stub, or None for a plain function that ought to do something."""
    before = _at_the_base(ctx, path, fn)
    # One name can have several definitions: overloads, a property and its setter, the branches of an ``if``.
    now = [other for other in ctx.index(path).functions if other.qualname == fn.qualname]
    if any(old.stub_form is None for old in before) and all(other.stub_form for other in now):
        return _EMPTIED if fn.stub_context else None
    return _UNCHANGED if any(old.stub_form for old in before) else fn.stub_context


def _judge(form: str, context: str | None) -> tuple[str | None, str]:
    """Severity of a stub, None for that of the rule, and what the message adds to explain it."""
    if context is None:
        return None, ""
    if form == "not-implemented" and context in ("method", "decorated"):
        return "gap", ""
    return "gap" if context == _EMPTIED else "warn", f"; {_READINGS[context]}"


def run(ctx: Context) -> GateResult:
    result = GateResult("stubs")
    checked = 0
    files = ctx.supporting("functions", role="source")
    ctx.preload(item.path for item in files)
    for item in files:
        for fn in ctx.functions(item):
            checked += 1
            if fn.constant_return:
                result.findings.append(
                    ctx.finding(
                        "B002",
                        f"{fn.qualname} ignores its parameters and returns a literal",
                        file=item.path,
                        line=fn.lineno,
                        symbol=fn.qualname,
                        key="constant-return",
                        evidence={"qualname": fn.qualname},
                    )
                )
            if fn.stub_form is None or fn.exempt_reason is not None:
                continue
            override = _overridden_in(ctx, item.path, fn)
            if override is not None:
                continue
            context = _context(ctx, item.path, fn)
            severity, reading = _judge(fn.stub_form, context)
            if fn.plausible_stub and context is None:
                severity, reading = "warn", f"; {fn.plausible_stub}"
            result.findings.append(
                ctx.finding(
                    "B001",
                    f"{fn.qualname} has no implementation: {fn.stub_words or fn.stub_form}{reading}",
                    severity=severity,
                    file=item.path,
                    line=fn.lineno,
                    symbol=fn.qualname,
                    key=fn.stub_form,
                    evidence={
                        "form": fn.stub_form,
                        "qualname": fn.qualname,
                        "context": context,
                        **({"brief": fn.stub_brief} if fn.stub_brief else {}),
                    },
                )
            )
    if not checked:
        result.skipped = "no-python-functions"
    result.stats = {"functions": checked}
    return result
