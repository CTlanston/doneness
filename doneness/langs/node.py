"""Bounded, parse-only bridge to the host's optional Node installation."""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from doneness import proc, util
from doneness.langs.base import Analysis, Availability, State

HELPER = Path(__file__).resolve().with_name("js_helper") / "parse.cjs"
FILE_LIMIT = 512 * 1024
REQUEST_LIMIT = 16 * 1024 * 1024
RESPONSE_LIMIT = 64 * 1024 * 1024
WALL_SECONDS = 20.0


@dataclass(slots=True)
class Node:
    type: str
    start: int
    end: int
    value: str = ""
    flags: int = 0
    kind: str = ""
    children: list[tuple[str, Node]] = field(default_factory=list)

    def get(self, role: str) -> Node | None:
        return next((child for key, child in self.children if key == role), None)

    def many(self, role: str) -> list[Node]:
        return [child for key, child in self.children if key == role]


@dataclass
class Parsed:
    state: State
    availability: Availability
    tree: Node | None = None
    comments: list[tuple[int, int]] = field(default_factory=list)


def failure(reason: str) -> Parsed:
    state: State = "failed"
    if reason in ("ts-not-erasable", "jsx", "tsx", "decorator"):
        state = "unsupported"
    elif reason in ("node-missing", "node-incompatible"):
        state = "unavailable"
    elif reason == "invalid-syntax":
        state = "invalid"
    return Parsed(
        state,
        Availability(False, reason, "JS/TS analysis unavailable" if state != "unsupported" else "Unsupported syntax"),
    )


def executable(root: Path) -> Path | None:
    workspace = root.resolve()
    for entry in util.base_env()["PATH"].split(os.pathsep):
        candidate = Path(entry) / "node"
        if not candidate.is_absolute() or candidate.is_relative_to(workspace):
            continue
        try:
            real = candidate.resolve(strict=True)
            if not real.is_relative_to(workspace) and real.is_file() and os.access(real, os.X_OK):
                return real
        except (OSError, RuntimeError):
            continue
    return None


def _require(valid: bool) -> None:
    if not valid:
        raise ValueError("invalid parser response")


def _decode(item: dict[str, Any], text: str, runtime: Availability) -> Parsed:
    if "reason" in item:
        _require(
            item["reason"]
            in (
                "ts-not-erasable",
                "jsx",
                "decorator",
                "invalid-syntax",
                "tree-limit",
                "offsets-shifted",
                "parser-failed",
            )
        )
        return failure(item["reason"])
    # Map UTF-16 boundaries to original UTF-8 bytes, rejecting split surrogate pairs.
    offsets = [0]
    pos = 0
    for char in text:
        if ord(char) > 0xFFFF:
            offsets.append(-1)
        pos += len(char.encode())
        offsets.append(pos)

    def offset(i: int) -> int:
        _require(type(i) is int and 0 <= i < len(offsets) and offsets[i] >= 0)
        return offsets[i]

    rows = item["rows"]
    _require(isinstance(rows, list) and 0 < len(rows) <= 100000)
    nodes: list[Node] = []
    depths: list[int] = []
    for row in rows:
        _require(isinstance(row, list) and len(row) == 8)
        parent, role, tag, a, b, value, flags, kind = row
        _require(type(parent) is int and type(flags) is int and 0 <= flags <= 7)
        _require(all(isinstance(x, str) for x in (role, tag, value, kind)) and bool(tag))
        value.encode()
        node = Node(tag, offset(a), offset(b), value, flags, kind)
        _require(node.start <= node.end)
        if nodes:
            _require(0 <= parent < len(nodes) and depths[parent] < 160 and bool(role))
            owner = nodes[parent]
            _require(owner.start <= node.start and node.end <= owner.end)
            owner.children.append((role, node))
            depths.append(depths[parent] + 1)
        else:
            _require(parent == -1 and tag == "Program" and node.start == 0 and node.end == pos)
            depths.append(0)
        nodes.append(node)
    _require(isinstance(item["comments"], list))
    comments = []
    previous = 0
    for a, b in item["comments"]:
        start, end = offset(a), offset(b)
        _require(previous <= start < end)
        comments.append((start, end))
        previous = end
    return Parsed("ok", runtime, nodes[0], comments)


def _invoke(analysis: Analysis, request: bytes, texts: list[str]) -> tuple[Availability, list[Parsed]]:
    def rejected(reason: str) -> tuple[Availability, list[Parsed]]:
        return failure(reason).availability, [failure(reason) for _ in texts]

    binary = executable(analysis.root)
    if binary is None:
        return rejected("node-missing")
    if len(request) > REQUEST_LIMIT:
        return rejected("request-limit")
    argv = [
        str(binary),
        "--permission",
        f"--allow-fs-read={HELPER}",
        "--expose-internals",
        "--no-global-search-paths",
        "--no-addons",
        "--disallow-code-generation-from-strings",
        "--no-warnings",
        "--max-old-space-size=512",
        str(HELPER),
    ]
    started = time.monotonic()
    wall = min(WALL_SECONDS, analysis.remaining_s)
    if analysis.deadline is not None:
        wall = min(wall, analysis.deadline - started)
    if wall <= 0:
        return rejected("analysis-budget")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp).resolve()
            if cwd.is_relative_to(analysis.root.resolve()):
                return rejected("unsafe-helper-directory")
            out = cwd / "out"
            result = proc.run_supervised(
                argv,
                cwd=cwd,
                env={},
                stdin_bytes=request,
                limits=proc.Limits(
                    wall_s=wall, max_rss_kb=1024 * 1024, max_output_bytes=RESPONSE_LIMIT, kill_grace_s=0.25, poll_s=0.02
                ),
                stdout_path=out,
                stderr_path=cwd / "err",
            )
            if result.truncated or result.stdout_bytes > RESPONSE_LIMIT:
                return rejected("response-limit")
            if not result.ok:
                return rejected("node-incompatible" if result.exit_code in (3, 9) else "helper-failed")
            response = json.loads(out.read_bytes().decode())
        _require(isinstance(response, dict) and type(response["v"]) is int and response["v"] == 1)
        version = response["node"]
        if not re.fullmatch(r"24\.\d+\.\d+", version):
            return rejected("node-incompatible")
        runtime = Availability(detail=f"Node {version}")
        files = response["files"]
        _require(isinstance(files, list) and len(files) == len(texts))
        for i, file in enumerate(files):
            _require(isinstance(file, dict) and type(file["id"]) is int and file["id"] == i)
        return runtime, [_decode(file, text, runtime) for file, text in zip(files, texts, strict=True)]
    except (OSError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        return rejected("helper-failed")
    finally:
        analysis.remaining_s -= time.monotonic() - started


def availability(root: Path | None = None) -> Availability:
    return _invoke(Analysis(root or Path.cwd()), b'{"v":1,"files":[]}', [])[0]


def parse(files: list[tuple[str, bytes]], analysis: Analysis) -> list[Parsed]:
    """Bound batches by encoded bytes, input size and file count, preserving order."""
    results: list[Parsed] = []
    parts: list[bytes] = []
    texts: list[str] = []

    def flush() -> None:
        if parts:
            payload = b'{"v":1,"files":[' + b",".join(parts) + b"]}"
            results.extend(_invoke(analysis, payload, texts)[1])
            parts.clear()
            texts.clear()

    size = 0
    for lang, data in files:
        if lang in ("jsx", "tsx") or len(data) > FILE_LIMIT:
            flush()
            results.append(failure(lang if lang in ("jsx", "tsx") else "file-limit"))
            continue
        try:
            text = data.decode()
        except UnicodeDecodeError:
            flush()
            results.append(failure("invalid-utf8"))
            continue
        # A small input cap bounds aggregate tree allocation before serialization.
        if len(parts) >= 64 or size + len(data) > FILE_LIMIT:
            flush()
            size = 0
        parts.append(json.dumps({"id": len(parts), "lang": lang, "text": text}, ensure_ascii=False).encode())
        texts.append(text)
        size += len(data)
    flush()
    return results
