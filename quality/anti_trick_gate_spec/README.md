# S6 engineering checks (`anti_trick_gate_spec` v2.0.0)

`anti_trick_gate_spec` v2.0.0 is the zero-dependency Python standard-library reference gate package maintained in `company-wiki/tools/anti_trick_gate_spec/` and synced to each adopting repository with cryptographic drift protection (`spec_manifest.json`). Python 3.11+ is sufficient; `pytest` is needed only when using the optional `pytest_probe` plugin or running the test suite.

## 1. Verify spec manifest (`s6-spec-manifest/1`)

All production `.py` files in `tools/anti_trick_gate_spec/` (excluding `tests/` and `__pycache__/`) are hashed using LF-normalized bytes (`\r\n` -> `\n`) for Windows/Linux parity.

```text
python -m tools.anti_trick_gate_spec generate-manifest --spec-dir tools/anti_trick_gate_spec
python -m tools.anti_trick_gate_spec verify-manifest --spec-dir tools/anti_trick_gate_spec --expected-version 2.0.0
```

Any single-byte drift, missing file, extra `.py` file, or version mismatch exits with code `1`.

## 2. Scan real source (`AT-00` .. `AT-14`, `s6-static-baseline/2`)

The CLI (`scan` / `baseline`) runs ruleset `2` by default, auto-reads `<root>/pyproject.toml` (or explicit `--pyproject`) to resolve `[tool.setuptools.package-dir]` (including `"" = "scripts"` even when `scripts/__init__.py` exists) and `[tool.setuptools.packages.find].where`, and emits `s6-static-baseline/2` with `internal_import_edges` and monotonic `cycle_metrics` (`scc_count`, `cycle_node_count`, `cycle_edge_count`).

```text
python -m tools.anti_trick_gate_spec baseline --root . --pyproject pyproject.toml --source src/company_wiki --storage src/company_wiki/catalog_storage
python -m tools.anti_trick_gate_spec scan --root . --pyproject pyproject.toml --source src/company_wiki --storage src/company_wiki/catalog_storage --baseline ratchet_baseline.json --strict --no-slack --zero-rule AT-11 --zero-rule AT-13 --zero-rule AT-14
python -m tools.anti_trick_gate_spec baseline-diff --old prev_baseline.json --new ratchet_baseline.json --root .
```

Key v2 rules and controls:
- **`AT-00`**: Emits `scanner-blind-zero-internal-edges` whenever `len(files) >= 3` and `internal_import_edges == 0` unless `--allow-zero-internal-edges` is explicitly passed.
- **`AT-01` & `baseline-diff`**: Monotonic `cycle_node_count` and `cycle_edge_count` (plus no newly introduced cycle nodes), allowing large SCC splits (e.g. 22 -> 13 + 6) without inflating the baseline while forbidding silent count inflation, renamed waivers, or vanishing on-disk `source_files`.
- **`--no-slack` & `--zero-rule`**: Fails if any `saved_count > actual_count` (`slack_findings`), if `set(files) != set(baseline["source_files"])` (`unregistered_sources` / `stale_baseline_sources`), or if any `--zero-rule` rule has current findings regardless of baseline.
- **`AT-11` v2**: CFG/multi-line broad `except Exception`/`BaseException`/bare `except:` without `raise` or recognized diagnostic sink (`logger.*`, `logging.*`, `sys.stderr.write`, `--log-sink`) -> `silent-except-broad`; logging/storage `except OSError/PermissionError: pass` -> `silent-except-io`; `# intentional-fallback: <reason>` exempts `AT-11` but records `AT-10:intentional-fallback`; `asyncio.gather(..., return_exceptions=True)` without exception check or log sink -> `unhandled-gather-exceptions`; any `print(...)` on `--machine-entry` without `file=sys.stderr` or `# protocol-stdout:` -> `machine-entry-stdout-print`.
- **`AT-13`**: `logger-propagate-false` (outside restoring `try...finally`), `unrooted-logger`, `stdout-log-handler`, `discarded-subprocess-stderr`, `silenced-log-failure` (`warn_on_stderr=False`, `warn_on_failure=False`, or discarded `--log-writer-bool` return).
- **`AT-14`**: Parses `[project.scripts]`, `[project.gui-scripts]`, and all `if __name__ == "__main__":` blocks; asserts 100% call `--bootstrap-fn` unless listed in ratcheted `--legacy-entry-allowlist`.
- **Backward compatibility**: Reading `s6-static-baseline/1`, `s6-pytest-evidence/2`, and `s6-test-policy/1` remains supported; legacy Python callers invoking `static_scan.scan(root, sources, storage)` without v2 keyword parameters stay compatible with v1 baselines while `scan_v2(...)`, `scan(..., ruleset="2")`, and all CLI commands run full v2.

## 3. Pytest execution & repo-wide test asset audit (`AT-12` v2)

`pytest_probe.py` emits `s6-pytest-evidence/3` including `runtime_skips`. `coverage --repo-root .` supports `s6-test-policy/2` (and v1) to detect evacuated test directories (`AT-12:evacuated-test-dir:<dir>`), enforce `excluded_test_dirs` `max_files`, enforce `allowed_exclude_markers` (`live`, `manual_paid`) + AST-counted `legacy_marker_caps`, and enforce per-platform `max_runtime_skips`.

```text
python -m pytest -p tools.anti_trick_gate_spec.pytest_probe --s6-revision FULL_SHA --s6-evidence collected.json --collect-only -m "not live" tests/
python -m pytest -p tools.anti_trick_gate_spec.pytest_probe --s6-revision FULL_SHA --s6-evidence executed.json -m "not live" tests/
python -m tools.anti_trick_gate_spec coverage --revision FULL_SHA --repo-root . --policy test_policy.json --platform linux --platform windows linux-collected.json linux-executed.json windows-collected.json windows-executed.json
```

## 4. CI / local-release contract check (`ci-contract`)

```text
python -m tools.anti_trick_gate_spec ci-contract --root . --config ci_contract.json
```

Verifies full `ruff check` (rejects `--select E9`), `compileall -q`, `mypy` (rejects `follow_imports = "skip"` / `silent`), independent `scan --strict --no-slack --zero-rule AT-11 --zero-rule AT-13 --zero-rule AT-14`, compliance suites, dual-platform `pytest_probe` + `coverage --repo-root .`, and zero stale pinned neighbor SHAs.

## 5. Compliance suites & B-01..B-04 physical fixtures

- **`compliance_redaction.py`**: `REDACTION_VECTORS` (`V01`–`V32`), `BENIGN_CASES` (`B01`–`B04`), `evaluate_redaction_compliance(redact_fn)`, `assert_redaction_compliance(redact_fn)`.
- **`compliance_rollover.py`**: `check_r01_windows_shared_read_lock`, `check_r02_transient_vs_permanent_error`, `check_r03_fsync_and_partial_jsonl_recovery`, `check_r04_multiprocess_rotation_race`, `check_r05_dual_readonly_fault`, and `assert_rollover_durability(...)`.
- **`fixtures.py`**: `block_imports`, `protocol_double`, `check_recovery`, `assert_no_new_console_windows` (Win32 `EnumWindows` + descendant PID tree), `run_multiprocess_rotation_race`, `run_dual_readonly_fault`, and `LocalLoopbackStub`.

## 6. Check review receipt provenance

```text
python -m tools.anti_trick_gate_spec review --revision FULL_SHA --root . review_receipt.json
python -m tools.anti_trick_gate_spec review --revision FULL_SHA --root . --gate-evidence runtime_gate_evidence.json --gate-ledger docs/plans/ecosystem-quality-audit-2026-11-27/p3-runtime-gate-relaxation.md review_receipt.json
```
