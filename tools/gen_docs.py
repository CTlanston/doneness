#!/usr/bin/env python3
"""Write the generated parts of the documentation: ``docs/rules.md``, and the results in ``docs/benchmark.md``.

Run ``python3 tools/gen_docs.py`` after a change to a rule, to a gate or to the corpus. The tests compare both files
with what the tool prints, so forgetting it does not go unnoticed.
"""

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from doneness import bench, rules, util  # noqa: E402

START, END = "<!-- results: start -->\n", "<!-- results: end -->\n"


def main() -> int:
    report = bench.run(ablate=True)
    if report.deviations:
        print("Nothing was written, because these cases did not end as expected:", *report.deviations, sep="\n  ")
        return 1
    page = REPO / "docs" / "benchmark.md"
    before, _, rest = page.read_text(encoding="utf-8").partition(START)
    _, _, after = rest.partition(END)
    if not after:
        print(f"Nothing was written: {page} has lost its markers.")
        return 1
    util.atomic_write(page, f"{before}{START}\n{bench.as_markdown(report)}\n{END}{after}")
    util.atomic_write(REPO / "docs" / "rules.md", rules.as_markdown())
    print(bench.sentence(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
