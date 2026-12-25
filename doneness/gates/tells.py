"""Gate ``tells``: does the code say, in words, that it is not real?

A plain-text scan of the changed lines of source files in any language. Wording is a hint and never proof, so
nothing here blocks; it is shown to people and handed to the reviewer.
"""

from __future__ import annotations

import re

from doneness import util
from doneness.gates import Context, GateResult

PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\bin a real (implementation|application|app|system|scenario|world)\b",
        r"\bin (production|practice),? (this|you|we) (would|should|will need to)\b",
        r"\bfor now,? (just |simply |we )?(return|returns|returning|use|using|hard-?cod\w*|skip|assume|stub|mock"
        r"|fake)\b",
        r"\b(placeholder|stub|dummy|mock) (implementation|logic)\b",
        r"\bnot yet implemented\b",
        r"\bto be implemented\b",
        r"\bTODO:? ?implement\b",
        r"\bhard-?coded (for now|temporarily|until)\b",
        r"\bthis (would|should) (normally|typically|actually)\b",
    )
)
_MARKER = re.compile(r"\b(TODO|FIXME|XXX|HACK)\b", re.IGNORECASE)
_LINE_LIMIT = 200


def run(ctx: Context) -> GateResult:
    result = GateResult("tells")
    redact = util.Redactor(ctx.root)
    files = ctx.scope.existing(role="source")
    for item in files:
        wanted = item.lines()
        for number, line in enumerate(ctx.text(item.path).split("\n"), start=1):
            if number not in wanted:
                continue
            shown = redact(line.strip())[:_LINE_LIMIT]
            tell = next((i for i, pattern in enumerate(PATTERNS) if pattern.search(line)), None)
            if tell is not None:
                rule, key, message = "B003", str(tell), "a comment says the code is not real"
                evidence = {"line_text": shown, "pattern": tell}
            elif marker := _MARKER.search(line):
                rule, key = "B004", marker.group(1).upper()
                message, evidence = f"{key} marker", {"line_text": shown, "pattern": None}
            else:
                continue
            result.findings.append(ctx.finding(rule, message, file=item.path, line=number, key=key, evidence=evidence))
    if not files:
        result.skipped = "no-source-files"
    result.stats = {"files": len(files)}
    return result
