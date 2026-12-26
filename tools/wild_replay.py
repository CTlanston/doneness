#!/usr/bin/env python3
"""Tier W selection and replay. Only select reads GitHub metadata. See docs/benchmark.md."""

import argparse
import csv
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections import Counter
from collections.abc import Iterator
from itertools import accumulate
from pathlib import Path
from typing import Any

Record = dict[str, Any]
ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "tools/wild/manifest.json"
FROZEN = "66973ff8e4fac6f8ac6a131947b3f5997bce392d"
CUTOFF = "2026-12-26T00:00:00Z"
EXCLUDED = {"flask", "httpx", "attrs", "llm", "sqlite-utils", "pipx"}
CANDIDATES = {
    "pallets/jinja": ("jinja2", "BSD-3-Clause", ["pytest"]),
    "hynek/structlog": ("structlog", "MIT OR Apache-2.0", ["pytest", "pytest-asyncio", "freezegun", "pretend"]),
    "jd/tenacity": ("tenacity", "Apache-2.0", ["pytest", "tornado"]),
    "more-itertools/more-itertools": ("more_itertools", "MIT", ["pytest"]),
    "pytest-dev/pluggy": ("pluggy", "MIT", ["pytest"]),
}
STRATEGY = "uv.lock or test requirements lock, otherwise uv pip install --exclude-newer <commit_utc>"
CODES = {"DONE": 0, "NOT_DONE": 1, "UNPROVEN": 3}
QUERY = """
query($owner:String!, $name:String!, $cursor:String) {
 repository(owner:$owner,name:$name) {
  pullRequests(states:MERGED, first:50, after:$cursor, orderBy:{field:UPDATED_AT,direction:DESC}) {
   pageInfo {endCursor hasNextPage}
   nodes {
    number mergedAt updatedAt baseRefOid headRefOid
    mergeCommit {oid committedDate parents(first:2){nodes{oid}}}
    commits(first:1) {totalCount}
    files(first:100){nodes{path} pageInfo{hasNextPage}}
   }
  }
 }
}
"""


def write(path: Path, data: Record) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True, timeout=600).strip()


def checkout(repo: Path, dest: Path, sha: str) -> None:
    git(repo, "clone", "-q", "--no-local", "--no-checkout", str(repo), str(dest))
    git(dest, "checkout", "-q", "--detach", sha)


def qualifies(paths: list[str]) -> bool:
    roles = set()
    for name in paths:
        path = Path(name)
        if path.suffix == ".py":
            roles.add(
                bool({"test", "tests"} & set(path.parts) or re.fullmatch(r"test(_.*)?|.*_test|conftest", path.stem))
            )
    return roles == {True, False}


def candidates(repo: str) -> list[Record]:
    owner, name = repo.split("/")
    if name.lower() in EXCLUDED:
        raise ValueError(repo)
    args = ["gh", "api", "graphql", "-f", "query=" + QUERY, "-f", "owner=" + owner, "-f", "name=" + name]
    found: dict[int, Record] = {}
    cursor: list[str] = []
    while True:
        page = json.loads(subprocess.check_output(args + cursor))["data"]["repository"]["pullRequests"]
        for node in page["nodes"]:
            if node["mergedAt"] >= CUTOFF:
                continue
            files = node["files"]
            number = node["number"]
            paths = [f["path"] for f in files["nodes"]]
            if files["pageInfo"]["hasNextPage"]:
                raw = subprocess.check_output(
                    ["gh", "api", "--paginate", "--slurp", f"repos/{repo}/pulls/{number}/files"]
                )
                paths = [f["filename"] for batch in json.loads(raw) for f in batch]
                if len(paths) >= 3000:
                    raise ValueError("incomplete file list")
            if qualifies(paths):
                found[number] = node
        ordered = sorted(found.values(), key=lambda n: (n["mergedAt"], n["number"]), reverse=True)
        # No unseen PR can be merged later than its last update.
        if len(ordered) >= 80 and page["nodes"][-1]["updatedAt"] < ordered[79]["mergedAt"]:
            return ordered[:80]
        if not page["pageInfo"]["hasNextPage"]:
            if len(ordered) < 80:
                raise ValueError(f"{repo}: only {len(ordered)} qualifying merges")
            return ordered[:80]
        cursor = ["-f", "cursor=" + page["pageInfo"]["endCursor"]]


def classify(repo: Path, node: Record) -> Record:
    merge = node["mergeCommit"]
    sha = merge["oid"]
    parents = merge["parents"]["nodes"]
    first = parents[0]["oid"]
    count = node["commits"]["totalCount"]
    base = node["baseRefOid"]
    if git(repo, "rev-parse", sha + "^1") != first:
        raise ValueError("first parent mismatch")
    if len(parents) > 1:
        style = "merge_commit"
    elif sha == node["headRefOid"]:
        style = "rebase_ff"
    elif count == 1 or first == base:
        style = "squash"
    else:
        # Compare the last original patch with the integrated tip when the base advanced.
        head = node["headRefOid"]
        git(repo, "fetch", "-q", "origin", f"refs/pull/{node['number']}/head")

        def patch(commit: str) -> bytes:
            diff = subprocess.check_output(["git", "-C", str(repo), "diff", commit + "^", commit])
            return subprocess.check_output(["git", "patch-id", "--stable"], input=diff).split()[0]

        style = "rebase_ff" if patch(head) == patch(sha) else "squash"
    if style == "rebase_ff" and count > 1:
        base = git(repo, "rev-parse", f"{sha}~{count}")
    return {
        "pr_number": node["number"],
        "head_or_merge_sha": sha,
        "first_parent_sha": first,
        "pr_base_sha": base,
        "commit_count": count,
        "merge_strategy": style,
        "commit_utc": merge["committedDate"],
        "merged_utc": node["mergedAt"],
    }


def paired(pr: Record) -> bool:
    return bool(
        pr["merge_strategy"] == "rebase_ff" and pr["commit_count"] > 1 and pr["first_parent_sha"] != pr["pr_base_sha"]
    )


def isolation(online: bool = False) -> list[str]:
    args = ["bwrap", "--die-with-parent", "--new-session", "--unshare-all"]
    args += ["--share-net"] if online else ["--unshare-net"]
    for path in ("/usr/bin", "/usr/lib", "/usr/lib64", "/usr/share", "/usr/local/bin/uv", "/etc/passwd", "/etc/group"):
        args += ["--ro-bind", path, path]
    for name in ("bin", "lib", "lib64"):
        args += ["--symlink", "usr/" + name, "/" + name]
    if online:
        for path in ("/etc/resolv.conf", "/etc/hosts", "/etc/ssl/certs"):
            args += ["--ro-bind", path, path]
    return [*args, "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--dir", "/tmp/user", "--dir", "/tmp/state"]


ENV = {
    "PATH": "/env/venv/bin:/usr/local/bin:/usr/bin",
    "HOME": "/tmp/user",
    "DONENESS_HOME": "/tmp/state",
    "LANG": "C.UTF-8",
    "PYTHONDONTWRITEBYTECODE": "1",
    "UV_NO_CONFIG": "1",
    "UV_PYTHON_DOWNLOADS": "never",
    "UV_LINK_MODE": "copy",
    "UV_NATIVE_TLS": "true",
}


def preflight() -> str:
    try:
        return subprocess.check_output([*isolation(), "/usr/bin/python3", "-V"], env=ENV, text=True).strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SystemExit("Bubblewrap isolation unavailable, refusing to proceed") from exc


IMPORT = """import importlib,json,sys
module=importlib.import_module(sys.argv[1])
from pathlib import Path
print(json.dumps(dict(interpreter=sys.executable,sys_path=sys.path,module_file=str(Path(module.__file__).resolve()))))
"""


def verify_import(info: Record) -> None:
    path = Path(info["module_file"])
    if (
        info["interpreter"] != "/env/venv/bin/python"
        or not path.is_relative_to("/src")
        or {"..", "site-packages", ".git", ".venv"} & set(path.parts)
    ):
        raise ValueError("interpreter or import outside checkout")


LOCKS = (
    "uv.lock",
    "requirements/test.lock",
    "requirements/tests.lock",
    "requirements-test.lock",
    "requirements-dev.lock",
    "requirements.lock",
    "requirements/tests.txt",
    "requirements/test.txt",
)


def dependencies(repo: Path, sha: str, stamp: str) -> Record:
    files = set(git(repo, "ls-tree", "-r", "--name-only", sha).splitlines())
    for lock in LOCKS:
        if lock in files:
            data = subprocess.check_output(["git", "-C", str(repo), "show", sha + ":" + lock])
            if lock.endswith(".txt") and b"==" not in data:
                continue
            return {"lock": lock, "sha256": hashlib.sha256(data).hexdigest()}
    if files & {"poetry.lock", "Pipfile.lock", "pdm.lock", "pylock.toml"}:
        raise ValueError("unsupported lock format")
    return {"exclude_newer": stamp}


# These pinned pytest releases predate 3.13 and use deprecated AST APIs.
UV_PYTHONS = Path.home() / ".local/share/uv/python"


def historical_environment(repo: Path, sha: str, project: Record, snapshot: Record) -> tuple[str | None, list[str]]:
    if project.get("repo") != "pallets/jinja" or snapshot.get("lock") != "requirements/tests.txt":
        return None, []
    pins = git(repo, "show", sha + ":" + snapshot["lock"])
    pytest = re.search(r"(?im)^\s*pytest\s*==\s*([67])\.", pins)
    if not pytest:
        return None, []
    # py 1.10's vendored apipkg omits the parent __spec__ read by importlib on 3.11.
    version = "3.10" if re.search(r"(?im)^\s*py\s*==\s*1\.10\.0(?:\s|$)", pins) else "3.11"
    # pytest 6's syspath_prepend imports pkg_resources. Use a pre-deprecation release.
    return version, ["setuptools==65.5.1"] if pytest[1] == "6" else []


# An editable build can generate this ignored module. Transfer only that file
# inside the offline sandbox, never following build-tree links on the host.
RESTORE_VERSION = """from pathlib import Path
source = Path('/build/src/pluggy/_version.py')
target = Path('/src/src/pluggy/_version.py')
if source.is_file() and not target.exists():
    with target.open('xb') as output:
        output.write(source.read_bytes())
    print('restored', target)
"""


def stage(
    repo: Path,
    project: Record,
    pr: Record,
    log: Path,
    result: Record,
    base: str | None = None,
    *,
    cache: Path | None = None,
) -> None:
    sha = pr["head_or_merge_sha"]
    snapshot = dependencies(repo, sha, pr["commit_utc"])
    result["dependencies"] = snapshot
    version, extras = historical_environment(repo, sha, project, snapshot)
    interpreter = f"/historical/bin/python{version}" if version else "/usr/bin/python3"
    with tempfile.TemporaryDirectory() as temp, log.open("w") as stream:
        root = Path(temp)
        env = root / "env"
        env.mkdir()
        wheel_cache = cache if cache is not None else root / "cache"
        wheel_cache.mkdir(parents=True, exist_ok=True)
        tree = root / "build"
        checkout(repo, tree, sha)

        def invoke(
            *cmd: str, readonly: bool = False, timeout: int = 600, allowed: tuple[int, ...] = (0,)
        ) -> subprocess.CompletedProcess[str]:
            online = cmd[:3] == ("uv", "pip", "install")
            args = [
                *isolation(online),
                "--bind" if online or cmd[0] == "uv" else "--ro-bind",
                str(env),
                "/env",
                "--ro-bind" if readonly else "--bind",
                str(tree),
                "/src",
            ]
            if version:
                runtime = UV_PYTHONS / f"cpython-{version}-linux-x86_64-gnu"
                args += ["--ro-bind", str(runtime.resolve(strict=True)), "/historical"]
            if RESTORE_VERSION in cmd:
                args += ["--ro-bind", str(root / "build"), "/build"]
            if online:
                args += ["--bind", str(wheel_cache), "/env/cache", "--setenv", "UV_CACHE_DIR", "/env/cache"]
            args += ["--chdir", "/src"]
            if cmd[0] == "/usr/bin/python3":
                args += ["--ro-bind", str(root / "tool"), "/tool"]
            print(cmd, file=stream, flush=True)
            proc = subprocess.run(
                [*args, *cmd],
                check=False,
                env=ENV,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=stream,
                text=True,
                errors="replace",
                timeout=timeout,
            )
            print(proc.stdout, file=stream, flush=True)
            if proc.returncode not in allowed:
                raise RuntimeError(f"{cmd[0]} exited {proc.returncode}")
            return proc

        invoke("uv", "venv", "--python", interpreter, "/env/venv")
        snapshot["python"] = invoke("/env/venv/bin/python", "-V").stdout.strip()
        # Historical releases may have different test dependencies from the latest release.
        groups = {}
        if git(repo, "ls-tree", sha, "--", "pyproject.toml"):
            groups = tomllib.loads(git(repo, "show", sha + ":pyproject.toml")).get("dependency-groups", {})
        group = next((key for key in ("tests", "test") if key in groups), None)
        specs = ["--group", group] if group else project["requires"].copy()
        specs.extend(extras)
        snapshot["test_requirements"] = specs.copy()
        if "lock" in snapshot:
            lock = snapshot["lock"]
            if lock == "uv.lock":
                invoke(
                    "uv",
                    "export",
                    "--offline",
                    "--frozen",
                    "--no-emit-project",
                    "--no-default-groups",
                    *(["--group", group] if group else []),
                    "--output-file",
                    "/env/pins.txt",
                )
                if group:
                    specs = []
                lock = "/env/pins.txt"
            specs += ["-r", lock]
        else:
            specs += ["--exclude-newer", snapshot["exclude_newer"]]
        # Tenacity declares typeguard in the test extra only on revisions that need it.
        editable = ".[test]" if project.get("repo") == "jd/tenacity" else "."
        snapshot["editable"] = editable
        invoke("uv", "pip", "install", "--python", "/env/venv/bin/python", "-e", editable, *specs)
        snapshot["installed"] = json.loads(
            invoke("uv", "pip", "list", "--python", "/env/venv/bin/python", "--format", "json").stdout
        )
        tree = root / "fresh"
        checkout(repo, tree, sha)
        if project.get("repo") == "pytest-dev/pluggy":
            invoke("python", "-I", "-S", "-c", RESTORE_VERSION)
        if "distribution" in project:
            # Check the installed wheel metadata, even for a setuptools backend.
            invoke(
                "python",
                "-I",
                "-c",
                "from importlib.metadata import distribution; import sys; "
                "wheel=distribution(sys.argv[1]).read_text('WHEEL'); "
                "sys.exit('root-is-purelib: true' not in wheel.lower())",
                project["distribution"],
                readonly=True,
            )
        if base is None:
            start = time.monotonic()
            test = invoke(*project["test_command"], allowed=(0, 1, 2, 3, 4, 5))
            result.update(seconds=time.monotonic() - start, green=test.returncode == 0, exit=test.returncode)
            return
        result["base"] = base
        info = json.loads(invoke("python", "-c", IMPORT, project["module"], readonly=True).stdout)
        result.update(info)
        verify_import(info)
        shutil.copytree(ROOT / "doneness", root / "tool/doneness", ignore=shutil.ignore_patterns("__pycache__"))
        probe = invoke(
            "/usr/bin/python3",
            "-I",
            "-c",
            "import sys;sys.path.insert(0,'/tool');from doneness.cli import main;sys.exit(main(sys.argv[1:]))",
            "check",
            "--base",
            base,
            "--format",
            "json",
            allowed=(0, 1, 3),
            timeout=1800,
        )
        doc = json.loads(probe.stdout)
        if CODES[doc["summary"]["verdict"]] != probe.returncode or doc["scope"]["base"] != base:
            raise ValueError("invalid receipt")
        fingerprints(doc)
        gaps(doc)
        result.update(receipt=doc, detected_command=doc["config"]["test_cmd"])


def clone(url: str, dest: Path) -> None:
    subprocess.run(["git", "clone", "-q", "--bare", url, str(dest)], check=True, timeout=900)


def select(path: Path) -> None:
    version = preflight()
    if path.exists():
        raise SystemExit("Choose a new manifest path to preserve the frozen sample")
    projects = []
    for slug, (module, license_id, requires) in CANDIDATES.items():
        url = "https://github.com/" + slug
        meta = json.loads(subprocess.check_output(["gh", "api", "repos/" + slug]))
        if meta["private"] or meta["archived"]:
            raise ValueError(slug)
        nodes = candidates(slug)
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "mirror"
            clone(url, repo)
            prs = [classify(repo, node) for node in nodes]
            sha = prs[0]["head_or_merge_sha"]
            config = tomllib.loads(git(repo, "show", sha + ":pyproject.toml"))
            license_value = config["project"]["license"]
            if isinstance(license_value, dict):
                license_value = license_value.get("text")
            if license_value != license_id:
                raise ValueError("review license for " + slug)
            backend = config["build-system"]["build-backend"]
            if backend not in {"flit_core.buildapi", "hatchling.build", "setuptools.build_meta"}:
                raise ValueError("review build backend")
            project: Record = {
                "repo": slug,
                "url": url,
                "module": module,
                "license": license_id,
                "python": version,
                "requires": requires,
                "test_command": ["python", "-m", "pytest", "-q"],
                "build_backend": backend,
                "distribution": config["project"]["name"],
                "primary": prs[:40],
                "holdout": prs[40:],
            }
            sample: Record = {}
            log = Path(temp) / "selection.log"
            try:
                stage(repo, project, prs[0], log, sample)
                if not sample["green"] or sample["seconds"] >= 60:
                    raise ValueError("suite ineligible: " + slug)
            except Exception:
                if log.exists():
                    print(log.read_text(errors="replace")[-4000:], flush=True)
                raise
            project["standalone_seconds"] = sample["seconds"]
            projects.append(project)
    write(
        path,
        {
            "cutoff_utc": CUTOFF,
            "query": QUERY,
            "eligibility": "merged before cutoff, descending mergedAt then number; "
            "Python source and Python test (test or tests directory, test, test_*, *_test or conftest); "
            "first 40 primary, next 40 frozen",
            "dependency_strategy": STRATEGY,
            "doneness_sha": FROZEN,
            "projects": projects,
        },
    )


def validate(data: Record) -> list[Record]:
    projects: list[Record] = data["projects"]
    if data["cutoff_utc"] != CUTOFF:
        raise ValueError("unexpected cutoff")
    if data["doneness_sha"] != FROZEN or len(projects) != 5 or {p["repo"] for p in projects} != set(CANDIDATES):
        raise ValueError("expected frozen five-project selection")
    for p in projects:
        all_prs = p["primary"] + p["holdout"]
        if (
            p["url"] != "https://github.com/" + p["repo"]
            or len(p["primary"]) != 40
            or len(p["holdout"]) != 40
            or len({pr["pr_number"] for pr in all_prs}) != 80
        ):
            raise ValueError("invalid project or incomplete sample")
        for pr in all_prs:
            if (
                type(pr["pr_number"]) is not int
                or pr["pr_number"] <= 0
                or pr["merged_utc"] >= CUTOFF
                or pr["merge_strategy"] not in {"merge_commit", "squash", "rebase_ff"}
            ):
                raise ValueError("invalid PR metadata")
            for key in ("head_or_merge_sha", "first_parent_sha", "pr_base_sha"):
                if not re.fullmatch("[a-f0-9]{40}", pr[key]):
                    raise ValueError(key)
    return projects


def location(out: Path, p: Record, pr: Record) -> Path:
    return out / p["repo"] / str(pr["pr_number"]) / pr["head_or_merge_sha"]


def read(path: Path) -> Record:
    return json.loads(path.read_text()) if path.exists() else {}


def archive(folder: Path, reason: str, names: tuple[str, ...]) -> None:
    dest = Path(tempfile.mkdtemp(prefix=reason + "-", dir=folder))
    print(f"{reason}: archiving prior evidence in {dest}", file=sys.stderr, flush=True)
    # Move baseline.json last so an interrupted archive cannot leave stale
    # downstream receipts attached to a new baseline.
    for name in names:
        for suffix in (".log", ".json"):
            path = folder / (name + suffix)
            if path.exists():
                path.rename(dest / path.name)


def measure(
    repo: Path,
    p: Record,
    pr: Record,
    folder: Path,
    name: str,
    base: str | None,
    *,
    cache: Path | None = None,
    retry_broken: bool = False,
) -> Record:
    path = folder / (name + ".json")
    previous = read(path)
    if previous and "error" not in previous:
        if (
            previous["pr"] != pr
            or previous["doneness_sha"] != FROZEN
            or previous["python"] != p["python"]
            or previous.get("base") != base
            or previous["command"] != p["test_command"]
        ):
            raise ValueError("incompatible prior measurement")
        if not (
            retry_broken
            and name == "baseline"
            and previous.get("green") is False
            and not read(folder / "retry.json").get("green")
        ):
            return previous
        archive(folder, "retry-broken-baselines", ("repeat", "paired", "primary", "retry", "baseline"))
    elif path.exists() or path.with_suffix(".log").exists():
        archive(folder, "resume", (name,))
    folder.mkdir(parents=True, exist_ok=True)
    result: Record = {"doneness_sha": FROZEN, "pr": pr, "python": p["python"], "command": p["test_command"]}
    log = path.with_suffix(".log")
    try:
        stage(repo, p, pr, log, result, base, cache=cache)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        result["error"] = str(exc)
        with log.open("a") as stream:
            print(exc, file=stream)
    write(path, result)
    return result


def run(projects: list[Record], out: Path, repeat: bool, *, retry_broken: bool = False) -> None:
    version = preflight()
    if git(ROOT, "diff", FROZEN, "--", "doneness") or git(
        ROOT, "ls-files", "--others", "--exclude-standard", "doneness"
    ):
        raise SystemExit("production tree differs from frozen SHA")
    cache = out.resolve() / ".uv-cache"
    for p in projects:
        if version != p["python"]:
            raise SystemExit("Python version differs from manifest")
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "mirror"
            clone(p["url"], repo)
            for i, pr in enumerate(p["primary"]):
                folder = location(out, p, pr)
                baseline = measure(repo, p, pr, folder, "baseline", None, cache=cache, retry_broken=retry_broken)
                if not baseline.get("green"):
                    if baseline.get("green") is False:
                        measure(repo, p, pr, folder, "retry", None, cache=cache)
                    continue
                measure(repo, p, pr, folder, "primary", pr["first_parent_sha"], cache=cache)
                if paired(pr):
                    measure(repo, p, pr, folder, "paired", pr["pr_base_sha"], cache=cache)
                if repeat and i in (0, 20):
                    measure(repo, p, pr, folder, "repeat", pr["first_parent_sha"], cache=cache)


def fingerprints(doc: Record) -> list[str]:
    return sorted(f["fingerprint"] for f in doc["findings"])


def gaps(doc: Record) -> list[Record]:
    return [
        dict(entry, severity=f["severity"])
        for f in doc["findings"]
        if f["rule"] == "P003"
        for entry in f["evidence"]["functions"]
    ]


def compare(a: Record, b: Record) -> Record:
    return {
        "verdict": a["summary"]["verdict"] == b["summary"]["verdict"],
        "scope": a["scope"] == b["scope"],
        "fingerprints": fingerprints(a) == fingerprints(b),
        "p003_variance": gaps(a) != gaps(b),
        "budget_variance": [g for g in gaps(a) if g["reason"] == "budget"]
        != [g for g in gaps(b) if g["reason"] == "budget"],
    }


def test_counts(doc: Record, gate: str) -> Record:
    return doc.get("evidence", {}).get(gate, {}).get("tests") or {}


def changed_test_skips(doc: Record) -> tuple[str, str]:
    """Attribute only locations reported by pytest in the primary gate's exec output."""
    changed = {
        f["path"]: f.get("changed_lines", [])
        for f in doc.get("scope", {}).get("files", [])
        if isinstance(f, dict) and f.get("role") == "test"
    }
    tail = doc.get("evidence", {}).get("exec", {}).get("output_tail") or ""
    overlaps, same_file = [], []
    for line in tail.splitlines():
        match = re.fullmatch(r"SKIPPED \[\d+\] (?:/src/|\./)?(.+?):(\d+):.*", line)
        if not match or match[1] not in changed:
            continue
        if any(start <= int(match[2]) <= end for start, end in changed[match[1]]):
            overlaps.append(line)
        else:
            same_file.append(line)
    if overlaps:
        return "changed_line", " | ".join(overlaps)
    if same_file:
        return "same_file_only", " | ".join(same_file)
    skipped = test_counts(doc, "exec").get("skipped")
    if skipped is None:
        return "unknown", ""
    return ("unattributed" if skipped else "none_reported"), ""


def skip_comparison(doc: Record, earlier: Record, number: int) -> str:
    # Consecutive sampled merges can have intervening changes. Never use this to attribute a skip.
    current = test_counts(doc, "exec")
    prior = test_counts(earlier, "exec")
    if (
        current.get("runner")
        and current["runner"] == prior.get("runner")
        and current.get("passed") is not None
        and current["passed"] == prior.get("passed")
        and current.get("skipped") is not None
        and prior.get("skipped") is not None
        and current["skipped"] > prior["skipped"]
    ):
        return f"Earlier sampled PR #{number} had {prior['passed']} passed, {prior['skipped']} skipped"
    return ""


def rows(projects: list[Record], out: Path) -> Iterator[tuple[Record, Record, Path, Record, str]]:
    for p in projects:
        primary = p["primary"]  # newest first
        folders = [location(out, p, pr) for pr in primary]
        docs = [read(folder / "primary.json").get("receipt", {}) for folder in folders]
        for i, pr in enumerate(primary):
            comparison = ""
            if i + 1 < len(primary):
                comparison = skip_comparison(docs[i], docs[i + 1], primary[i + 1]["pr_number"])
            yield p, pr, folders[i], docs[i], comparison


def link(p: Record, pr: Record) -> str:
    return f"{p['url']}/commit/{pr['head_or_merge_sha']}"


def sheet(projects: list[Record], out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    with (out / "labels.csv").open("x", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(
            [
                "commit_url",
                "merge_style",
                "verdict",
                "rules",
                "finding_fingerprints",
                "evidence_summary",
                "pr_number",
                "receipt_path",
                "reverted_files",
                "exec_passed",
                "exec_skipped",
                "revert_passed",
                "revert_skipped",
                "changed_test_skip_status",
                "skip_details",
                "more_skips_same_passes",
                "human_label",
                "human_reason",
            ]
        )
        for p, pr, folder, doc, comparison in rows(projects, out):
            if not doc or doc["summary"]["verdict"] == "DONE":
                continue
            findings = doc["findings"]
            evidence = " | ".join(f"{f['rule']} {f['severity']} {f.get('file') or ''} {f['message']}" for f in findings)
            execution = test_counts(doc, "exec")
            revert = test_counts(doc, "revert")
            writer.writerow(
                [
                    link(p, pr),
                    pr["merge_strategy"],
                    doc["summary"]["verdict"],
                    " ".join(f["rule"] for f in findings),
                    " ".join(fingerprints(doc)),
                    evidence,
                    pr["pr_number"],
                    (folder / "primary.json").relative_to(out),
                    " | ".join(doc.get("evidence", {}).get("revert", {}).get("reverted", [])),
                    execution.get("passed"),
                    execution.get("skipped"),
                    revert.get("passed"),
                    revert.get("skipped"),
                    *changed_test_skips(doc),
                    comparison,
                    "",
                    "",
                ]
            )


def report(projects: list[Record], out: Path) -> Record:
    verdicts = Counter(dict.fromkeys(CODES, 0))
    rules: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    totals = Counter(
        dict.fromkeys(
            ["green", "infra", "broken", "flaky", "missing", "valid", "partial", "paired_errors", "repeat_errors"], 0
        )
    )
    by_project = {p["repo"]: {"green": 0, "valid": 0} for p in projects}
    green_after_retries: Counter[int] = Counter()
    skip_statuses: Counter[str] = Counter()
    skip_details = []
    pairs = []
    repeats = []
    for p, pr, folder, doc, comparison in rows(projects, out):
        baseline = read(folder / "baseline.json")
        counts = by_project[p["repo"]]
        partial = paired(pr)
        totals["partial"] += int(partial)
        if not baseline:
            totals["missing"] += 1
        elif "error" in baseline:
            totals["infra"] += 1
        elif not baseline["green"]:
            retry = read(folder / "retry.json")
            totals["flaky" if retry.get("green") else "broken"] += 1
        else:
            totals["green"] += 1
            counts["green"] += 1
            # Each explicit environment retry archives one broken baseline. Exclude flake checks and resumes.
            green_after_retries[len(list(folder.glob("retry-broken-baselines-*/baseline.json")))] += 1
            if not doc:
                totals["infra" if (folder / "primary.json").exists() else "missing"] += 1
        if doc and baseline.get("green"):
            totals["valid"] += 1
            counts["valid"] += 1
            verdicts[doc["summary"]["verdict"]] += 1
            rules.update(f["rule"] for f in doc["findings"])
            reasons.update(g["reason"] + ":" + g["severity"] for g in gaps(doc))
            if doc["summary"]["verdict"] != "DONE":
                status, details = changed_test_skips(doc)
                skip_statuses[status] += 1
                if status == "changed_line" or comparison:
                    skip_details.append(
                        {
                            "repo": p["repo"],
                            "pr": pr["pr_number"],
                            "status": status,
                            "skip_details": details,
                            "exec_counts": test_counts(doc, "exec"),
                            "more_skips_same_passes": comparison,
                        }
                    )
        if partial:
            other = read(folder / "paired.json")
            totals["paired_errors"] += int("error" in other)
            pairs.append(
                {
                    "commit": link(p, pr),
                    "primary": doc.get("summary", {}).get("verdict"),
                    "full": other.get("receipt", {}).get("summary", {}).get("verdict"),
                }
            )
        repeat = read(folder / "repeat.json")
        totals["repeat_errors"] += int("error" in repeat)
        if doc and repeat.get("receipt"):
            repeats.append(dict(commit=link(p, pr), **compare(doc, repeat["receipt"])))
    objections = verdicts["NOT_DONE"] + verdicts["UNPROVEN"]
    health = {key: totals[key] >= 180 and all(c[key] >= 35 for c in by_project.values()) for key in ("green", "valid")}
    metrics = {
        k: sum(row[k] for row in repeats)
        for k in ("verdict", "scope", "fingerprints", "p003_variance", "budget_variance")
    }
    return dict(
        total=200,
        **totals,
        cumulative_green_by_attempt=list(
            accumulate(green_after_retries[i] for i in range(max(green_after_retries, default=0) + 1))
        ),
        per_project=by_project,
        health=health,
        verdicts=verdicts,
        objections=objections,
        objections_per_200=objections / 200,
        objection_skips={
            "by_status": skip_statuses,
            "changed_line_or_more_skips_same_passes": skip_details,
            "note": "A green baseline does not establish that changed tests ran. "
            "Without Rich or better-exceptions, structlog can skip tests and still trigger V001. "
            "Only exec reports skip locations. Count changes cannot identify skipped tests. "
            "Keep all objections for human review under docs/benchmark.md.",
        },
        rules=rules,
        p003_functions=reasons,
        partial_share=totals["partial"] / 200,
        paired=pairs,
        repeatability=dict(expected=10, compared=len(repeats), **metrics, details=repeats),
        status="awaiting human labels — Launch Gate 3 remains open",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("select", "run", "sheet", "report"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--manifest", type=Path, default=MANIFEST)
        if name != "select":
            cmd.add_argument("--out-dir", type=Path, required=True)
        if name == "run":
            cmd.add_argument(
                "--retry-broken-baselines",
                action="store_true",
                help="archive and remeasure failed, non-flaky baselines and their dependent stages",
            )
            cmd.add_argument("--repeat-sample", type=int, choices=[10])
    args = parser.parse_args()
    if args.action == "select":
        select(args.manifest)
        return
    if not args.manifest.exists():
        raise SystemExit("Missing preregistration manifest")
    projects = validate(read(args.manifest))
    if args.action == "run":
        relative = args.manifest.resolve().relative_to(ROOT)
        if git(ROOT, "rev-parse", f"HEAD:{relative}") != git(ROOT, "hash-object", str(relative)):
            raise SystemExit("Commit the preregistration before replay")
        run(projects, args.out_dir, bool(args.repeat_sample), retry_broken=args.retry_broken_baselines)
    elif args.action == "sheet":
        sheet(projects, args.out_dir)
    else:
        print(json.dumps(report(projects, args.out_dir), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
