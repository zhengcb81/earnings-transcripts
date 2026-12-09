"""D7 — clean installed state: an offline wheel in a fresh isolated venv.

Sequence:

1. Build a wheel from a *copy* of the packaging inputs only (``pyproject.toml``,
   ``README.md``, ``src/``), with no build isolation and no dependencies, so the
   build needs no network and leaves the checkout untouched.
2. Create a fresh virtual environment and install that wheel with ``--no-index
   --no-deps`` (fully offline).
3. In an empty working directory with ``PYTHONPATH=""``, launch every
   ``[project.scripts]`` console script the wheel installed, and walk an isolated
   main chain: dry-run planning, local audit, capability enumeration and a real
   reader HTTP server.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests.e2e import support

TICKER = "ACME"
YEAR, QUARTER = 2026, 1

#: Every console script declared by ``[project.scripts]``.
CONSOLE_SCRIPTS = (
    "et-tool",
    "et-scraper",
    "et-audit",
    "et-translate",
    "et-reader",
    "et-interleave",
    "et-feedback",
)


def _capture(argv: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
    """Run a child process with deterministic UTF-8 decoding of its streams."""
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        creationflags=support.NO_WINDOW,
        **kwargs,
    )


def _venv_python(venv: Path) -> Path:
    candidate = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    assert candidate.is_file(), f"no interpreter in the fresh venv: {candidate}"
    return candidate


def _scripts_dir(venv: Path) -> Path:
    return venv / ("Scripts" if os.name == "nt" else "bin")


def _script_path(venv: Path, name: str) -> Path:
    directory = _scripts_dir(venv)
    for candidate in (directory / name, directory / f"{name}.exe", directory / f"{name}.cmd"):
        if candidate.is_file():
            return candidate
    installed = sorted(path.name for path in directory.iterdir())
    raise AssertionError(f"the wheel did not install {name}: {installed}")


def _declared_console_scripts(python: Path) -> list[str]:
    """Read the console scripts the installed wheel declares, from inside its venv."""
    probe = (
        "import json, importlib.metadata as m;"
        "d = m.distribution('earnings-transcripts');"
        "print(json.dumps(sorted(e.name for e in d.entry_points "
        "if e.group == 'console_scripts')))"
    )
    result = _capture([str(python), "-c", probe], stdin=subprocess.DEVNULL, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    return [str(name) for name in json.loads(result.stdout.strip().splitlines()[-1])]


@pytest.fixture(scope="module")
def installed(tmp_path_factory: pytest.TempPathFactory) -> dict:
    """Build the wheel offline and install it into a fresh venv (module scope)."""
    base = tmp_path_factory.mktemp("d7-install")
    build_root = base / "build"
    build_root.mkdir()
    shutil.copytree(support.REPO_ROOT / "src", build_root / "src")
    shutil.copyfile(support.REPO_ROOT / "pyproject.toml", build_root / "pyproject.toml")
    shutil.copyfile(support.REPO_ROOT / "README.md", build_root / "README.md")

    dist = base / "dist"
    dist.mkdir()
    build = _capture(
        [
            sys.executable, "-m", "pip", "wheel",
            "--no-deps", "--no-build-isolation", "--wheel-dir", str(dist), str(build_root),
        ],
        timeout=600,
    )
    assert build.returncode == 0, build.stdout + build.stderr
    wheels = sorted(dist.glob("*.whl"))
    assert len(wheels) == 1, wheels

    venv = base / "venv"
    made = _capture(
        [sys.executable, "-m", "venv", "--system-site-packages", str(venv)], timeout=600
    )
    assert made.returncode == 0, made.stdout + made.stderr

    python = _venv_python(venv)
    install = _capture(
        [
            str(python), "-m", "pip", "install",
            # The venv inherits site-packages for offline dependencies, which also
            # exposes any ambient copy of this project (CI installs ".[test]").
            # Force the wheel in so the venv resolves the sealed artifact.
            "--no-index", "--no-deps", "--ignore-installed", str(wheels[0]),
        ],
        timeout=600,
    )
    assert install.returncode == 0, install.stdout + install.stderr

    # The interpreter must resolve the package from this venv, not the source
    # tree. The check runs inside the child so no path text is re-decoded here.
    probe = _capture(
        [
            str(python), "-c",
            "import sys, earnings_transcripts as m; "
            "ok = m.__file__.startswith(sys.prefix); "
            "print(m.__file__); print(sys.prefix); "
            "sys.exit(0 if ok else 3)",
        ],
        cwd=str(base),
        env={**os.environ, "PYTHONPATH": ""},
        timeout=120,
    )
    assert probe.returncode == 0, (
        "the venv did not resolve the installed wheel: "
        f"rc={probe.returncode} {probe.stdout} {probe.stderr}"
    )
    return {"venv": venv, "python": python, "wheel": wheels[0], "base": base}


def test_d7_installed_venv_launches_every_console_script(
    installed: dict, tmp_path: Path
) -> None:
    empty = tmp_path / "empty-cwd"
    empty.mkdir()
    env = support.base_env(tmp_path / "state")
    env["PYTHONPATH"] = ""

    # The matrix below must cover exactly what the wheel declares, so a script
    # added to or renamed in [project.scripts] cannot silently escape testing.
    declared = _declared_console_scripts(installed["python"])
    assert set(declared) == set(CONSOLE_SCRIPTS), (
        "the sealed wheel declares different console scripts than this matrix covers: "
        f"declared={sorted(declared)} covered={sorted(CONSOLE_SCRIPTS)}"
    )

    for name in CONSOLE_SCRIPTS:
        script = _script_path(installed["venv"], name)
        result = _capture(
            [str(script), "--help"],
            cwd=str(empty),
            env=env,
            stdin=subprocess.DEVNULL,
            timeout=180,
        )
        assert result.returncode == 0, f"{name} --help failed: {result.stdout}\n{result.stderr}"
        assert result.stdout.strip(), f"{name} --help printed no usage"
        assert "usage" in result.stdout.lower(), f"{name} --help printed no usage: {result.stdout[:200]}"


def test_d7_installed_chain_runs_offline_in_an_empty_directory(
    installed: dict, tmp_path: Path
) -> None:
    empty = tmp_path / "empty-cwd"
    empty.mkdir()
    catalog_root = tmp_path / "catalog"
    company = catalog_root / TICKER
    company.mkdir(parents=True)
    original = company / f"{TICKER}_Q{QUARTER}_{YEAR}_earnings_call.txt"
    original.write_text(
        "=" * 70 + "\nEarnings Call Transcript\n"
        f"Ticker: {TICKER}\nQuarter: Q{QUARTER} {YEAR}\nSource: motley_fool\n"
        f"URL: https://www.fool.com/earnings/call-transcripts/{YEAR}/01/15/"
        f"{TICKER.lower()}-q{QUARTER}-{YEAR}-earnings-transcript/\n"
        + "=" * 70 + "\n\nOperator: Welcome to the call.\n"
        + "Chief Executive Officer: Revenue grew 18% year over year.\n",
        encoding="utf-8",
    )

    config = yaml.safe_load((support.REPO_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["paths"].update(
        base_dir=str(tmp_path),
        companies_file="companies.txt",
        transcripts_dir=str(catalog_root),
    )
    (tmp_path / "companies.txt").write_text(
        f"{TICKER}|测试{TICKER}|{TICKER} Corp|nyse\n", encoding="utf-8"
    )
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )

    env = support.base_env(tmp_path / "state")
    env["PYTHONPATH"] = ""
    env["ET_CONFIG_PATH"] = str(config_path)
    scripts = {name: str(_script_path(installed["venv"], name)) for name in CONSOLE_SCRIPTS}

    def _run(argv: list[str], *, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
        return _capture(
            argv,
            cwd=str(empty),
            env=env,
            input=stdin_text,
            stdin=subprocess.DEVNULL if stdin_text is None else None,
            timeout=300,
        )

    # 1. capability enumeration: local metadata, one JSON document, no network.
    capabilities = _run([scripts["et-tool"], "--capabilities"])
    assert capabilities.returncode == 0, capabilities.stdout + capabilities.stderr
    assert json.loads(capabilities.stdout)["schema_version"] == "earnings-provider-capabilities/1"

    # 2. exact-period machine refusal: still one clean JSON document.
    refusal = _run([scripts["et-tool"], "--request-stdin"], stdin_text="{ not a request }")
    assert refusal.returncode == 0, refusal.stdout + refusal.stderr
    assert json.loads(refusal.stdout)["error_code"] == "invalid_json"

    # 3. dry-run planning through the installed batch command: zero HTTP, zero writes.
    plan = _run(
        [scripts["et-scraper"], "--dry-run", "--ticker", TICKER, "--periods", f"{YEAR}Q{QUARTER}"]
    )
    assert plan.returncode == 0, plan.stdout + plan.stderr
    assert "DRY RUN" in plan.stdout
    assert not (catalog_root / "run_manifest.json").exists()

    # 4. local audit of the prepared catalog: read-only JSON report.
    audit = _run([scripts["et-audit"], "--root", str(catalog_root)])
    assert audit.returncode == 0, audit.stdout + audit.stderr
    assert TICKER in audit.stdout
    json.loads(audit.stdout)
    assert original.read_text(encoding="utf-8").startswith("=" * 70)

    # 5. a real installed reader HTTP server serves the catalog.
    with support.reader_process(
        env,
        command=[scripts["et-reader"], "--port", "0", "--no-browser"],
        cwd=empty,
    ) as reader:
        status, body, content_type = support.http_get(reader.base_url + "/")
        assert status == 200, (status, body[:300])
        assert "text/html" in content_type and body
        status, payload, _ctype = support.http_get(reader.base_url + "/api/data")
        assert status == 200, status
        assert TICKER in json.dumps(json.loads(payload.decode("utf-8")), ensure_ascii=False)

    # 6. the isolated chain never wrote into the empty working directory.
    assert not (empty / "transcripts").exists()
