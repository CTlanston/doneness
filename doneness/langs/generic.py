"""Support for languages without a parser here: waiver comments, and nothing about functions."""

from __future__ import annotations

import re

from doneness.langs.base import BaseSupport, Comment, FunctionInfo, ModuleIndex, scan_waivers

_COMMENT = re.compile(r"(?://|#|/\*).*")


class GenericSupport(BaseSupport):
    tier = "code"
    source_extensions = tuple("." + ext for ext in "go rs swift java kt rb c h cc cpp cs php m mm scala sh".split())
    name = "generic"
    extensions: tuple[str, ...] = ()

    def index(self, path: str, source: bytes) -> ModuleIndex:
        if b"doneness:" not in source:
            return ModuleIndex()
        comments = []
        for number, line in enumerate(source.decode("utf-8", "replace").split("\n"), start=1):
            match = _COMMENT.search(line)
            if match:
                comments.append(Comment(number, match.group(0), not line[: match.start()].strip()))
        waivers, bad = scan_waivers(comments)
        return ModuleIndex(waivers=waivers, bad_waivers=bad)

    def mutants(self, fn: FunctionInfo) -> dict[str, bytes]:
        return {}

    def same_code(self, before: bytes, after: bytes) -> bool:
        return before == after
