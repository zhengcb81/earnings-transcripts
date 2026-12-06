"""Optional pytest hook using pytest only as the calling test runner (spec v2.0.0)."""
from __future__ import annotations

import json
from pathlib import Path
import sys

from .evidence import _TEST_EVIDENCE

# These settings can change test discovery or the code/plugins that perform it.
_COLLECTION_INI = {
    "addopts", "collect_imported_tests", "consider_namespace_packages",
    "norecursedirs", "python_classes", "python_files", "python_functions",
    "pythonpath", "required_plugins", "testpaths",
}
_COLLECTORS = {"no:python", "no:unittest", "no:doctest"}


def pytest_addoption(parser):
    parser.addoption("--s6-evidence", metavar="FILE")
    parser.addoption("--s6-revision", metavar="SHA")


def pytest_configure(config):
    if config.getoption("--s6-evidence"):
        if not config.getoption("--s6-revision"):
            raise ValueError("--s6-evidence requires --s6-revision")
        config.pluginmanager.register(_Recorder(), "s6-evidence-recorder")


def _selection(config):
    """Describe the actual collection, independently of any declared target."""
    filters = {
        name for name in (
            "keyword", "deselect", "ignore", "ignore_glob", "noconftest",
            "pyargs", "lf", "stepwise", "continue_on_collection_errors",
        )
        if config.getoption(name, default=False)
    }
    overrides = config.getoption("override_ini", default=()) or ()
    for override in overrides:
        name = override.partition("=")[0].strip()
        if name in _COLLECTION_INI:
            filters.add(f"ini-override:{name}")
    if config.getoption("inifilename", default=None):
        filters.add("alternate-config")
    if _COLLECTORS.intersection(config.getoption("plugins", default=()) or ()):
        filters.add("disabled-test-collector")
    repository = config.rootpath.resolve(strict=True)
    invocation = config.invocation_params.dir.resolve(strict=True)
    roots = []
    for selected in config.args:
        name, separator, _ = selected.partition("::")
        if separator:
            filters.add("node-selector")
        target = (invocation / name).resolve()
        if not target.is_relative_to(repository):
            filters.add("outside-root")
        else:
            roots.append(target.relative_to(repository).as_posix())
    confcut = config.getoption("confcutdir", default=None)
    if confcut and (invocation / confcut).resolve() != repository:
        filters.add("confcutdir")
    if repository != invocation:
        filters.add("outside-owner-working-directory")
    return {
        "roots": sorted(roots),
        "markexpr": config.getoption("markexpr").strip(),
        "filters": sorted(filters),
    }


def _skip_reason(report) -> str:
    longrepr = getattr(report, "longrepr", None)
    if isinstance(longrepr, tuple) and len(longrepr) >= 3:
        raw = str(longrepr[2])
    elif longrepr is not None:
        raw = str(longrepr)
    else:
        raw = ""
    cleaned = " ".join(raw.splitlines()).strip()
    if cleaned.lower().startswith("skipped:"):
        cleaned = cleaned[len("skipped:"):].strip()
    return cleaned[:200]


class _Recorder:
    def __init__(self):
        self.executed: set[str] = set()
        self.runtime_skips: dict[tuple[str, str], dict[str, str]] = {}

    def pytest_runtest_logreport(self, report):
        if report.when == "call" and not report.skipped:
            self.executed.add(report.nodeid)
        elif report.skipped and report.when in ("setup", "call"):
            self.runtime_skips[(report.nodeid, report.when)] = {
                "nodeid": report.nodeid,
                "when": report.when,
                "reason": _skip_reason(report),
            }

    def pytest_sessionfinish(self, session, exitstatus):
        if exitstatus in (2, 3, 4, 5):
            return
        config = session.config
        collect_only = config.getoption("collectonly")
        nodes = {item.nodeid for item in session.items} if collect_only else self.executed
        skips = [] if collect_only else [
            entry for _, entry in sorted(self.runtime_skips.items())
        ]
        result = {
            "schema": _TEST_EVIDENCE,
            "revision": config.getoption("--s6-revision"),
            "platform": {"win32": "windows", "darwin": "macos"}.get(sys.platform, sys.platform),
            "role": "inventory" if collect_only else "execution",
            "exit_code": int(exitstatus),
            "node_ids": sorted(nodes),
            "runtime_skips": skips,
            "selection": _selection(config),
        }
        path = Path(config.getoption("--s6-evidence"))
        path.write_text(json.dumps(result, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
