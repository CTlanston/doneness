"""Gate ``syntax``: can the changed Python files be parsed at all?

Only a warning, because a project may use syntax newer than the interpreter that runs this tool. A real syntax
error also fails the test run.
"""

from __future__ import annotations

from doneness.gates import Context, GateResult
from doneness.scope import PYTHON


def run(ctx: Context) -> GateResult:
    result = GateResult("syntax")
    files = ctx.scope.existing(lang=PYTHON)
    if not files:
        result.skipped = "no-python-files"
        return result
    for item in files:
        error = ctx.index(item.path).parse_error
        if error is not None:
            line, message = error
            result.findings.append(
                ctx.finding(
                    "S001",
                    f"cannot be parsed: {message}",
                    file=item.path,
                    line=line,
                    evidence={"error": message},
                )
            )
    result.stats = {"files": len(files), "unparsed": len(result.findings)}
    return result
