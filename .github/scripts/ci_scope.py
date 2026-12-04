"""Select owner tests and identify equivalent CI inputs. Run from the repository root."""

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys


def git(*args):
    return subprocess.check_output(["git", *args])


def planning(path):
    # Markdown under skills/, references/, and implementation docs may be runtime inputs.
    return (
        path in {"progress.md", "findings.md", "task_plan.md"}
        or path.endswith(".md")
        and path.startswith((".planning/", "docs/plans/"))
    )


def description(path):
    p = PurePosixPath(path)
    return (
        planning(path)
        or p.suffix.lower() in {".md", ".rst"}
        and (
            len(p.parts) == 1
            and p.stem.upper() in {"README", "CHANGELOG", "CONTRIBUTING"}
            or p.parts[0] == "docs"
            and not {"fixtures", "references", "examples"} & set(p.parts)
        )
    )


def inputs_key():
    digest = hashlib.sha256()
    for record in git("ls-tree", "-rz", "HEAD").split(b"\0"):
        if record and not planning(os.fsdecode(record.split(b"\t", 1)[1])):
            digest.update(record + b"\0")
    return digest.hexdigest()


def diff(base):
    return [
        os.fsdecode(p)
        for p in git(
            "diff", "--name-only", "--no-renames", "-z", base + "...HEAD"
        ).split(b"\0")
        if p
    ]


def test_file(path):
    p = PurePosixPath(path)
    if path == ".github/scripts/test_policy.py":
        return True
    return (
        p.suffix == ".py"
        and (p.name.startswith("test_") or p.name.endswith("_test.py"))
        and any(
            x in {"tests", "owner_tests", "interop", "end2end_test"} for x in p.parts
        )
        and not any(x.startswith(".") or x == "fixtures" for x in p.parts)
    )


def select(changed, tracked, declared):
    tests = sorted(p for p in tracked if test_file(p))
    selected = set()
    for node in declared:
        if node.split("::", 1)[0] not in tests:
            raise ValueError(f"Expected a tracked pytest target, got {node!r}")
        selected.add(node)
    for name in changed:
        if name in tests:
            selected.add(name)
    # Match the module actually imported or the fixture filename consumed by existing tests.
    names = set()
    for path in changed:
        if planning(path) or test_file(path):
            continue
        p = PurePosixPath(path)
        if p.name in {"__init__.py", "conftest.py"} and len(p.parts) > 1:
            names.add(p.parent.name)
        else:
            names.add(p.name if p.suffix != ".py" else p.stem)
    if names:
        # Common module names occur in several packages. Require a qualified name there.
        common = {
            "main",
            "cli",
            "app",
            "config",
            "models",
            "utils",
            "service",
            "schema",
            "store",
            "core",
            "types",
            "base",
            "api",
            "tests",
            "src",
            "conftest",
        }
        terms = names - common
        for path in changed:
            p = PurePosixPath(path)
            if p.suffix == ".py" and p.stem in common:
                terms.update([".".join(p.with_suffix("").parts[-2:]), p.as_posix()])
        if terms:
            pattern = re.compile(
                r"(?<!\w)(?:" + "|".join(map(re.escape, sorted(terms))) + r")(?!\w)"
            )
            for test in tests:
                p = Path(test)
                if p.exists() and (
                    any(p.stem == "test_" + n for n in names)
                    or pattern.search(
                        p.read_text(encoding="utf-8-sig", errors="replace")
                    )
                ):
                    selected.add(test)
    # Do not run the same test twice if its whole file is already selected.
    return sorted(
        node
        for node in selected
        if "::" not in node or node.split("::")[0] not in selected
    )


def output(name, value):
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            print(f"{name}={value}", file=f)
    print(f"{name}={value}")


def workflow_file(path):
    return (
        path.startswith((".github/", ".githooks/")) or path == ".pre-commit-config.yaml"
    )


def changed_test_nodes(base, path):
    """For a mixed test file, keep only edited test functions when every hunk is inside one."""
    if not Path(path).is_file():
        return []
    patch = git("diff", "-U0", "--no-renames", base + "...HEAD", "--", path).decode(
        errors="replace"
    )
    hunks = [
        (int(a), int(b or 1))
        for a, b in re.findall(r"^@@ -[\d,]+ \+(\d+)(?:,(\d+))? @@", patch, re.M)
    ]
    tree = ast.parse(Path(path).read_text(encoding="utf-8-sig"))
    funcs = [
        f
        for f in tree.body
        if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))
        and f.name.startswith("test_")
    ]
    nodes = set()
    for line, size in hunks:
        enclosing = next(
            (
                f
                for f in funcs
                if min([f.lineno, *[d.lineno for d in f.decorator_list]]) <= line
                and line + max(size - 1, 0) <= f.end_lineno
            ),
            None,
        )
        if not enclosing:
            return [path]
        nodes.add(path + "::" + enclosing.name)
    return sorted(nodes)


def module_plan(base, explicit):
    tracked = {os.fsdecode(p) for p in git("ls-files", "-z").split(b"\0") if p}
    changes = [p for p in diff(base) if not description(p)]
    if not changes:
        return []
    if any(workflow_file(p) for p in changes):
        explicit = [*explicit, ".github/scripts/test_policy.py"]
        changes = [p for p in changes if not workflow_file(p) and p != "AGENTS.md"]
        if all(test_file(p) for p in changes):
            nodes = [
                node for path in changes for node in changed_test_nodes(base, path)
            ]
            return select([], tracked, [*explicit, *nodes])
    policy = json.loads(
        Path(".github/scripts/module-tests.json").read_text(encoding="utf-8")
    )
    roots = tuple(r.rstrip("/") + "/" for r in policy["roots"])
    auto = {p for p in tracked if p.startswith(roots)}
    # Explicit consumer tests (and tests changed by the PR) may have their own root.
    auto.update(p for p in changes if p in tracked and test_file(p))
    auto.update(n.split("::")[0] for n in explicit if n.split("::")[0] in tracked)
    picked = select(changes, auto, explicit)
    if not picked:
        picked = policy["smoke"]
        if not all(p in tracked for p in picked):
            raise ValueError("Configured module smoke target missing from checkout")
        print(
            "No direct test reference found. Running owner smoke. For dynamic dependencies, "
            "add affected public test paths on an S6-Tests: line in the PR."
        )
    return picked


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["version", "plan", "test", "run-plan"])
    parser.add_argument("--base")
    parser.add_argument("--target", action="append", default=[])
    args = parser.parse_args()
    if args.mode == "version":
        output("key", inputs_key())
        return
    if args.mode == "run-plan":
        nodes = json.loads(os.environ["S6_TARGETS"])
        sys.exit(run_selected(nodes))
    if not args.base:
        parser.error("--base is required for module tests")
    event = {}
    if os.environ.get("GITHUB_EVENT_PATH"):
        event = json.loads(
            Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8")
        )
    declared = list(args.target)
    for line in (event.get("pull_request", {}).get("body") or "").splitlines():
        if line.startswith("S6-Tests:"):
            declared.extend(line.partition(":")[2].split())
    nodes = module_plan(args.base, declared)
    if args.mode == "plan":
        output("tests", json.dumps(nodes, ensure_ascii=True))
        output("needed", str(bool(nodes)).lower())
        platforms = ["ubuntu-latest"]
        if any(
            re.search(
                r"windows_only|win32|Windows|os\.name\s*[!=]=\s*['\"]nt",
                Path(n.split("::")[0]).read_text(
                    encoding="utf-8-sig", errors="replace"
                ),
            )
            for n in nodes
        ):
            platforms.append("windows-latest")
        output("platforms", json.dumps(platforms))
        browser = any(
            re.search(
                r"playwright|chromium|browser",
                n
                + Path(n.split("::")[0]).read_text(
                    encoding="utf-8-sig", errors="replace"
                ),
                re.I,
            )
            for n in nodes
        )
        output("browser", str(browser).lower())
        output(
            "key",
            hashlib.sha256((inputs_key() + json.dumps(nodes)).encode()).hexdigest(),
        )
    elif nodes:
        sys.exit(run_selected(nodes))


def run_selected(nodes):
    # Match the import root used by the owner's normal python -m pytest entry.
    sys.path.insert(0, str(Path.cwd()))
    import pytest

    class Execution:
        deselected = 0
        executed = 0

        def pytest_deselected(self, items):
            self.deselected += len(items)

        def pytest_runtest_logreport(self, report):
            if report.when == "call" and report.passed:
                self.executed += 1

    policy = json.loads(
        Path(".github/scripts/module-tests.json").read_text(encoding="utf-8")
    )
    platform = "windows" if sys.platform == "win32" else "linux"
    run = Execution()
    result = pytest.main(
        ["-q", "-m", policy["marks"][platform], "--", *nodes], plugins=[run]
    )
    output("executed", str(run.executed > 0 and result == 0).lower())
    if result == pytest.ExitCode.NO_TESTS_COLLECTED and run.deselected:
        print("Selected cases were excluded by the owner's offline platform markers.")
        return 0
    return int(result)


if __name__ == "__main__":
    main()
