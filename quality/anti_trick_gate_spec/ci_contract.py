"""CI and local-release contract checker for S6 Phase 3 (spec v2.0.0)."""
from __future__ import annotations

import ast
import configparser
from pathlib import Path
import re
import tomllib

SCHEMA = "s6-ci-contract/1"
_SYNTAX_ONLY_RUFF_RULES = frozenset({"E9", "F63", "F7", "F82"})
_DEFAULT_STALE_SHAS = (
    "82c74946",
    "1a62edf1d0",
)
_RUFF_SHELL_SELECT_RE = re.compile(
    r"\bruff\s+check\b[^\n]*?(?:--select(?:=|\s+))[\"']?([A-Za-z0-9_,]+)",
    re.I,
)
_RUFF_LIST_SELECT_RE = re.compile(
    r"(?:[\"']--select[\"']\s*,\s*[\"']([A-Za-z0-9_,]+)[\"']|[\"']--select=([A-Za-z0-9_,]+)[\"'])",
    re.I,
)
_MYPY_SHELL_BAD_FOLLOW_RE = re.compile(
    r"--follow-imports(?:=|\s+)[\"']?(skip|silent)\b",
    re.I,
)
_MYPY_LIST_BAD_FOLLOW_RE = re.compile(
    r"(?:[\"']--follow-imports[\"']\s*,\s*[\"'](skip|silent)[\"']|[\"']--follow-imports=(skip|silent)[\"'])",
    re.I,
)
_YAML_RUN_BLOCK_RE = re.compile(r"^(\s*(?:-\s+)?)run\s*:\s*([|>][-+]?)\s*$")


def _normalize_command_text(text: str) -> str:
    """Flatten shell line-continuations for single-command matching."""
    return re.sub(r"\\\r?\n\s*", " ", text)


def _extract_python_list_units(text: str) -> list[str]:
    """Extract flattened string representations of Python list/tuple command literals."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    units: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
            # Skip outer container lists whose items are themselves command lists
            if any(isinstance(elt, (ast.List, ast.Tuple)) for elt in node.elts):
                continue
            parts: list[str] = []
            for elt in node.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    parts.append(repr(elt.value))
                else:
                    try:
                        parts.append(ast.unparse(elt))
                    except (AttributeError, TypeError, ValueError):
                        parts.append("?")
            if parts:
                units.append("[" + ", ".join(parts) + "]")
    return units


def _extract_yaml_run_units(text: str) -> list[str]:
    """Extract complete YAML multiline `run: |` / `run: >` blocks without truncating at 8 lines."""
    lines = text.splitlines()
    units: list[str] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        match = _YAML_RUN_BLOCK_RE.match(line)
        if match:
            prefix = match.group(1)
            key_indent = len(prefix.replace("-", " "))
            block_lines: list[str] = []
            idx += 1
            while idx < len(lines):
                cur = lines[idx]
                if cur.strip() == "":
                    block_lines.append("")
                    idx += 1
                    continue
                cur_indent = len(cur) - len(cur.lstrip(" "))
                if cur_indent <= key_indent:
                    break
                block_lines.append(cur.strip())
                idx += 1
            raw_block = "\n".join(block_lines)
            joined = _normalize_command_text(raw_block)
            if joined.strip():
                units.append(" ".join(piece.strip() for piece in joined.splitlines() if piece.strip()))
                for stmt in joined.splitlines():
                    if stmt.strip():
                        units.append(stmt.strip())
            continue
        idx += 1
    return units


def _extract_command_units(file_texts: dict[str, str]) -> list[str]:
    """Build complete, untruncated command units from workflows and local release scripts."""
    units: list[str] = []
    for rel, text in sorted(file_texts.items()):
        normalized = _normalize_command_text(text)
        if rel.endswith(".py"):
            units.extend(_extract_python_list_units(text))
        if rel.endswith((".yml", ".yaml")):
            units.extend(_extract_yaml_run_units(text))
        # Always also include individual continued lines for inline `run: ...` or shell scripts
        for line in normalized.splitlines():
            stripped = line.strip()
            if stripped:
                units.append(stripped)
    return units


def _covers_target(command_text: str, target: str) -> bool:
    """Check whether a command line or script covers target or a parent directory of target."""
    normalized = target.strip().strip("/")
    if not normalized:
        return True
    parts = normalized.split("/")
    prefixes = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
    prefixes.append(".")
    for prefix in prefixes:
        escaped = re.escape(prefix)
        if re.search(rf"(?:^|[\s\"'\[,(=]){escaped}(?:$|[\s\"'\]),/])", command_text):
            return True
    return False


def _matching_units(units: list[str], pattern: str) -> list[str]:
    regex = re.compile(pattern, re.I)
    return [unit for unit in units if regex.search(unit)]


def _check_ruff(units: list[str], root: Path, pyproject_rel: str) -> list[str]:
    errors: list[str] = []
    ruff_units = _matching_units(
        units,
        r"(?:\bruff\s+check\b|[\"']ruff[\"']\s*,\s*[\"']check[\"'])",
    )
    if not ruff_units:
        errors.append("CI-01:missing-full-ruff")
    else:
        for unit in ruff_units:
            for match in _RUFF_SHELL_SELECT_RE.finditer(unit):
                selected = {tok.strip().upper() for tok in match.group(1).split(",") if tok.strip()}
                if selected and selected.issubset(_SYNTAX_ONLY_RUFF_RULES):
                    errors.append(f"CI-01:syntax-only-ruff-select:{match.group(1)}")
            for match in _RUFF_LIST_SELECT_RE.finditer(unit):
                raw_codes = match.group(1) or match.group(2) or ""
                selected = {tok.strip().upper() for tok in raw_codes.split(",") if tok.strip()}
                if selected and selected.issubset(_SYNTAX_ONLY_RUFF_RULES):
                    errors.append(f"CI-01:syntax-only-ruff-select:{raw_codes}")

    # Check pyproject.toml / ruff.toml for syntax-only select
    for cfg_name in (pyproject_rel, "ruff.toml", ".ruff.toml"):
        if not cfg_name:
            continue
        cfg_path = (root / cfg_name).resolve()
        if not cfg_path.is_file() or not cfg_path.is_relative_to(root):
            continue
        try:
            with cfg_path.open("rb") as stream:
                data = tomllib.load(stream)
        except (OSError, tomllib.TOMLDecodeError):
            continue
        ruff_cfg = data.get("tool", {}).get("ruff", {}) if cfg_name.endswith("pyproject.toml") else data
        if not isinstance(ruff_cfg, dict):
            continue
        for section in (ruff_cfg, ruff_cfg.get("lint", {})):
            if not isinstance(section, dict):
                continue
            select = section.get("select")
            if isinstance(select, list) and select:
                codes = {str(code).upper() for code in select}
                if codes.issubset(_SYNTAX_ONLY_RUFF_RULES):
                    errors.append(f"CI-01:syntax-only-ruff-config:{cfg_name}")
    return errors


def _check_compileall(units: list[str], source_roots: list[str]) -> list[str]:
    errors: list[str] = []
    compile_units = _matching_units(units, r"\bcompileall\b")
    if not compile_units:
        return ["CI-02:missing-compileall"]
    blocks = "\n".join(compile_units)
    if not re.search(r"(?:^|[\s\"'\[,(])(?:-q|--quiet)(?:$|[\s\"'\],)])", blocks):
        errors.append("CI-02:compileall-missing-quiet-flag")
    for src_root in source_roots:
        if not _covers_target(blocks, src_root):
            errors.append(f"CI-02:compileall-missing-root:{src_root}")
    return errors


def _check_mypy(units: list[str], root: Path, mypy_targets: list[str], pyproject_rel: str) -> list[str]:
    errors: list[str] = []
    mypy_units = _matching_units(units, r"\bmypy\b")
    if not mypy_units:
        errors.append("CI-03:missing-mypy")
    else:
        blocks = "\n".join(mypy_units)
        for target in mypy_targets:
            if not _covers_target(blocks, target):
                errors.append(f"CI-03:mypy-missing-target:{target}")
        if _MYPY_SHELL_BAD_FOLLOW_RE.search(blocks) or _MYPY_LIST_BAD_FOLLOW_RE.search(blocks):
            errors.append("CI-03:mypy-follow-imports-disabled:cli")

    if pyproject_rel:
        pyproj = (root / pyproject_rel).resolve()
        if pyproj.is_file() and pyproj.is_relative_to(root):
            try:
                with pyproj.open("rb") as stream:
                    data = tomllib.load(stream)
                mypy_cfg = data.get("tool", {}).get("mypy", {})
                if isinstance(mypy_cfg, dict):
                    fi = str(mypy_cfg.get("follow_imports", "")).strip().lower()
                    if fi in {"skip", "silent"}:
                        errors.append(f"CI-03:mypy-follow-imports-disabled:{pyproject_rel}:{fi}")
            except (OSError, tomllib.TOMLDecodeError):
                pass

    for ini_name in ("mypy.ini", ".mypy.ini", "setup.cfg"):
        ini_path = (root / ini_name).resolve()
        if not ini_path.is_file() or not ini_path.is_relative_to(root):
            continue
        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read(ini_path, encoding="utf-8-sig")
        except (OSError, configparser.Error):
            continue
        if parser.has_section("mypy"):
            fi = parser.get("mypy", "follow_imports", fallback="").strip().lower()
            if fi in {"skip", "silent"}:
                errors.append(f"CI-03:mypy-follow-imports-disabled:{ini_name}:{fi}")

    return errors


def _check_gate_scan(units: list[str], required_zero_rules: list[str]) -> list[str]:
    errors: list[str] = []
    scan_units = _matching_units(units, r"anti_trick_gate_spec.*\bscan\b")
    if not scan_units:
        return ["CI-04:missing-gate-scan"]
    blocks = "\n".join(scan_units)
    if "--strict" not in blocks:
        errors.append("CI-04:missing-flag:--strict")
    if "--no-slack" not in blocks:
        errors.append("CI-04:missing-flag:--no-slack")
    for rule in required_zero_rules:
        pattern = (
            rf"(?:--zero-rule(?:=|\s+)[\"']?{re.escape(rule)}\b"
            rf"|[\"']--zero-rule[\"']\s*,\s*[\"']{re.escape(rule)}[\"'])"
        )
        if not re.search(pattern, blocks):
            errors.append(f"CI-04:missing-zero-rule:{rule}")
    return errors


def _check_compliance_suites(
    root: Path,
    combined_text: str,
    *,
    require_redaction: bool,
    require_rollover: bool,
    redaction_suite_path: str | None,
    rollover_suite_path: str | None,
) -> list[str]:
    errors: list[str] = []

    def _verify_suite(
        *,
        explicit_rel: str | None,
        glob_pattern: str,
        required_symbol: str,
        missing_code: str,
        stub_code: str,
        excluded_code: str,
    ) -> None:
        if explicit_rel:
            candidate = (root / explicit_rel).resolve()
            matches = [candidate] if candidate.is_file() and candidate.is_relative_to(root) else []
        else:
            matches = [
                p for p in sorted(root.rglob(glob_pattern))
                if not any(part in {".git", ".venv", "__pycache__", "node_modules"} for part in p.parts)
            ]
        if not matches:
            errors.append(missing_code)
            return
        valid_binding = False
        for path in matches:
            try:
                content = path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeError):
                continue
            if required_symbol in content:
                valid_binding = True
                rel = path.relative_to(root).as_posix()
                if re.search(rf"--ignore(?:=|\s+)[\"']?{re.escape(rel)}", combined_text):
                    errors.append(f"{excluded_code}:{rel}")
        if not valid_binding:
            errors.append(stub_code)

    if require_redaction:
        _verify_suite(
            explicit_rel=redaction_suite_path,
            glob_pattern="test_*redaction*compliance*.py",
            required_symbol="assert_redaction_compliance",
            missing_code="CI-05:missing-redaction-suite",
            stub_code="CI-05:redaction-suite-missing-binding",
            excluded_code="CI-05:redaction-suite-ignored",
        )
    if require_rollover:
        _verify_suite(
            explicit_rel=rollover_suite_path,
            glob_pattern="test_*rollover*durability*.py",
            required_symbol="assert_rollover_durability",
            missing_code="CI-05:missing-rollover-suite",
            stub_code="CI-05:rollover-suite-missing-binding",
            excluded_code="CI-05:rollover-suite-ignored",
        )
    return errors


def _check_pytest_coverage(
    combined_text: str,
    units: list[str],
    *,
    has_workflows: bool,
    require_dual_platform: bool,
    required_platforms: list[str],
) -> list[str]:
    errors: list[str] = []
    normalized = _normalize_command_text(combined_text)
    if "pytest_probe" not in normalized:
        errors.append("CI-06:missing-pytest-probe")

    cov_units = _matching_units(units, r"anti_trick_gate_spec.*\bcoverage\b")
    cov_blocks = "\n".join(cov_units)
    if not cov_blocks:
        errors.append("CI-06:missing-coverage-command")
    elif "--repo-root" not in cov_blocks:
        errors.append("CI-06:missing-coverage-repo-root")

    if require_dual_platform:
        if has_workflows:
            platform_runners = {
                "linux": ("ubuntu-latest", "ubuntu-"),
                "windows": ("windows-latest", "windows-"),
            }
            for plat in required_platforms:
                runners = platform_runners.get(plat, (plat,))
                if not any(runner in normalized for runner in runners):
                    errors.append(f"CI-06:missing-runner-platform:{plat}")
                if cov_blocks and not re.search(
                    rf"(?:--platform(?:=|\s+)[\"']?{re.escape(plat)}\b|[\"']--platform[\"']\s*,\s*[\"']{re.escape(plat)}[\"'])",
                    cov_blocks,
                ):
                    errors.append(f"CI-06:missing-coverage-platform:{plat}")
        else:
            if "--verify-both" not in normalized and not (
                "linux" in normalized and "windows" in normalized
            ):
                errors.append("CI-06:missing-local-dual-platform-verification")
    return errors


def _check_stale_shas(file_texts: dict[str, str], stale_shas: set[str]) -> list[str]:
    errors: list[str] = []
    for rel, text in sorted(file_texts.items()):
        lower = text.lower()
        for sha in sorted(stale_shas):
            needle = sha.strip().lower()
            if needle and needle in lower:
                errors.append(f"CI-07:stale-pinned-sha:{rel}:{needle}")
    return errors


def check_ci_contract(root: Path, config: dict) -> dict:
    """Validate a repository's CI workflows or local release entry against S6 P3 contract."""
    if not isinstance(config, dict) or config.get("schema") != SCHEMA:
        raise ValueError(f"ci-contract config requires schema {SCHEMA!r}")

    repo_root = Path(root).resolve(strict=True)
    workflow_files_cfg = config.get("workflow_files")
    local_entries_cfg = config.get("local_release_entries", [])
    if not isinstance(local_entries_cfg, list) or not all(isinstance(p, str) for p in local_entries_cfg):
        raise ValueError("local_release_entries must be an array of repository-relative paths")

    workflow_paths: list[Path] = []
    if workflow_files_cfg is None:
        wf_dir = repo_root / ".github" / "workflows"
        if wf_dir.is_dir():
            workflow_paths = sorted([*wf_dir.glob("*.yml"), *wf_dir.glob("*.yaml")])
    else:
        if not isinstance(workflow_files_cfg, list) or not all(isinstance(p, str) for p in workflow_files_cfg):
            raise ValueError("workflow_files must be an array of repository-relative paths")
        for rel in workflow_files_cfg:
            candidate = (repo_root / rel).resolve()
            if not candidate.is_relative_to(repo_root) or not candidate.is_file():
                raise ValueError(f"configured workflow file missing: {rel}")
            workflow_paths.append(candidate)

    local_paths: list[Path] = []
    for rel in local_entries_cfg:
        candidate = (repo_root / rel).resolve()
        if not candidate.is_relative_to(repo_root) or not candidate.is_file():
            raise ValueError(f"configured local release entry missing: {rel}")
        local_paths.append(candidate)

    inspected_paths = [*workflow_paths, *local_paths]
    if not inspected_paths:
        return {
            "schema": SCHEMA,
            "valid": False,
            "checked_files": [],
            "errors": ["CI-00:no-ci-workflow-or-local-release-entry"],
        }

    file_texts: dict[str, str] = {}
    for path in inspected_paths:
        rel = path.relative_to(repo_root).as_posix()
        file_texts[rel] = path.read_text(encoding="utf-8-sig")

    combined_text = "\n\n".join(file_texts.values())
    units = _extract_command_units(file_texts)

    source_roots = config.get("source_roots", [])
    if not isinstance(source_roots, list) or not all(isinstance(item, str) for item in source_roots):
        raise ValueError("source_roots must be an array of paths")
    mypy_targets = config.get("mypy_targets", source_roots)
    if not isinstance(mypy_targets, list) or not all(isinstance(item, str) for item in mypy_targets):
        raise ValueError("mypy_targets must be an array of paths")

    pyproject_rel = str(config.get("pyproject", "pyproject.toml"))
    required_zero_rules = config.get("required_zero_rules", ["AT-11", "AT-13", "AT-14"])
    if not isinstance(required_zero_rules, list) or not all(isinstance(r, str) for r in required_zero_rules):
        raise ValueError("required_zero_rules must be an array of rule names")

    require_dual = bool(config.get("require_dual_platform", True))
    required_platforms = config.get("required_platforms", ["linux", "windows"])
    if not isinstance(required_platforms, list) or not all(isinstance(p, str) for p in required_platforms):
        raise ValueError("required_platforms must be an array of platform names")

    require_redaction = bool(config.get("require_redaction_suite", True))
    require_rollover = bool(config.get("require_rollover_suite", True))
    redaction_suite_path = config.get("redaction_suite_path")
    rollover_suite_path = config.get("rollover_suite_path")

    extra_stale = config.get("stale_pinned_shas", [])
    if not isinstance(extra_stale, list) or not all(isinstance(s, str) for s in extra_stale):
        raise ValueError("stale_pinned_shas must be an array of SHA prefixes")
    stale_shas = set(_DEFAULT_STALE_SHAS) | {s.strip() for s in extra_stale if s.strip()}

    errors: list[str] = []
    errors.extend(_check_ruff(units, repo_root, pyproject_rel))
    errors.extend(_check_compileall(units, source_roots))
    errors.extend(_check_mypy(units, repo_root, mypy_targets, pyproject_rel))
    errors.extend(_check_gate_scan(units, required_zero_rules))
    errors.extend(
        _check_compliance_suites(
            repo_root,
            combined_text,
            require_redaction=require_redaction,
            require_rollover=require_rollover,
            redaction_suite_path=redaction_suite_path,
            rollover_suite_path=rollover_suite_path,
        )
    )
    errors.extend(
        _check_pytest_coverage(
            combined_text,
            units,
            has_workflows=bool(workflow_paths),
            require_dual_platform=require_dual,
            required_platforms=required_platforms,
        )
    )
    errors.extend(_check_stale_shas(file_texts, stale_shas))

    return {
        "schema": SCHEMA,
        "valid": not errors,
        "checked_files": sorted(file_texts.keys()),
        "errors": errors,
    }
