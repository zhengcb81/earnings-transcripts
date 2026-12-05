# Independent execution review — ET repo @ 5176ae5 (base 569528fa), items ET-G01 / ET-G02

Reviewer: independent session (fresh execution evidence; prior session's probe scripts were
read for orientation only, all checks below were re-run by this session; its scratch scripts
carry no conclusions used here).

Checkout: `C:/Temp/s6a/g8-review2` (git worktree, clean at review end — `git status --porcelain`
empty). All scratch work in `C:/Temp/s6a/g8-review-scratch/` (`rp1_gate_and_settings.py`,
`rp2_tool_cli.py`, `rp3_batch_cli.py`, plus the dead scripts from the crashed session).

## Verdict

**No blocker, no major, no minor findings.** Both audit items are correctly implemented and
verified by execution. A handful of notes (non-defect observations) are listed at the end.
Every check below was executed on this host; commands and actual outputs are given.

## ET-G01 (REMOVE the per-request download gate) — PASS

### No remaining producer of `not_authorized`

- `grep -rn "not_authorized" src/ --include="*.py"` → only two kinds of hits:
  - `src/earnings_transcripts/observability/transcript_feedback_contract.py` lines 31, 134, 156,
    203 — the historical status/reason/batch-outcome **vocabularies** used to interpret
    pre-change records. Explicitly allowed by the card. No code path constructs a result with
    this status.
  - `src/earnings_transcripts/runtime/transcript_batch_policy.py` line 52 — a comment.
- Execution: probe `rp1_gate_and_settings.py` drove fetch / discover / fetch-candidate /
  disabled-provider paths through `transcript_api` with a counting fake session; statuses seen
  were only `fetched`, `unavailable`, `discovered` — no `not_authorized`
  (`no not_authorized status produced: statuses seen=['fetched','unavailable']`).
- The batch scope/error status sets no longer contain it:
  `src/earnings_transcripts/runtime/transcript_batch_policy.py` lines 52–64
  (`PROVIDER_SCOPE_STATUSES = {"unavailable","rate_limited","unsupported"}`, same for
  `ERROR_STATUSES`).

### No request field can switch network work off

- `grep -rn "download_authorized" src/` → exactly three non-test hits, all inert:
  `transcript_preflight.py:74` (accepted-and-ignored set), `transcript_fool.py:276`
  (candidate schema tolerated-extra-field set), `transcript_preflight.py:12` (docstring).
  No code reads the value (`grep 'download_authorized"' ` finds no consumer).
- The producers' gates were removed at every layer (all verified by execution, probe rp1):
  - `preflight_transcript_fetch` (`transcript_preflight.py:154–177`): with the field omitted,
    `True`, `False`, or junk, the request proceeds to the provider gate (`returned None`).
  - `fetch_transcript` (`transcript_api.py:93–125`): legacy request with
    `download_authorized=False` performs both HTTP GETs (quote + body, `calls=2`,
    `status=fetched`) — the command is the intent.
  - FMP fetch with `download_authorized=False` and a matching payload: `fetched`, 1 GET.
  - `discover_transcripts` / `list_transcript_candidates`
    (`transcript_discovery.py:64–100`): the `download_authorized` parameter is gone from the
    signature (`params=['ticker','exchange','as_of_date','request_id','timeout_seconds',
    'session_factory','provider_settings']`); discovery with the legacy field `True`/`False`
    (and even junk) returns `discovered` with the listing GET.
  - `fetch_transcript_candidate` (`transcript_candidate.py`): legacy field accepted
    (`transcript_fool.py:269–276` tolerated-extra set), `fetched`, 1 GET.
  - Batch request builders no longer add the field:
    `transcript_batch_policy.base_request` (:124–145), `transcript_batch_providers.process_fool_company`
    (:67), `transcript_batch_execution.run_list` (:95–104).
  - Observations never project it: `observability/runtime_scope.public_request` drops the name;
    rp2 T1u confirms the worker envelope `payload` carries the caller's request but the gate is
    never consulted.

### Legacy callers keep working through the public entries

- Probe rp2 (real `run_tool` + real worker subprocess with the repo offline transport double,
  HTTP counted in `calls.jsonl`):
  - T2: fetch request with `download_authorized: false` → `status=fetched`,
    `get_urls == [QUOTE_URL, Q2_URL]` (2 real GETs).
  - T7: legacy candidate-fetch request (`download_authorized: false`) via
    `--operation fetch-candidate` → `fetched`, exactly 1 GET (body only).
  - `--allow-download` still accepted as a no-op (rp2 T9: `fetched`, 2 GETs, in-process
    session double; argparse accepts the flag, help text says "accepted and ignored").
- Repo tests agree: `test_et_intent_and_provider_selection.py::test_legacy_values_are_accepted_and_ignored`,
  `::test_candidate_request_keeps_working_with_the_legacy_field`, all passed.

## ET-G02 (free source available; ONE resolution place; precedence) — PASS

### Exactly one resolution site

- All construction sites of `ProviderSettings` in `src/`:
  1. `contracts/transcript_provider_settings.py:122` — inside `provider_settings_from_sources`
     (the one decision place).
  2. `runtime/worker.py:58` — rebuilds the pair **from the parent's envelope** (a projection,
     not a second decision; verified below).
  Everything else only accepts a `ProviderSettings` parameter. No ad-hoc construction, no
  silent override. Both public entries resolve once and pass the same object to capabilities,
  preflight, and dispatch:
  - `cli/tool_cli.py:276–280` (resolve) → `:284–296` (`--capabilities`) → `:350–354` (preflight)
    → `:387–392` (`RetrievalRequest`).
  - `cli/scraper_cli.py:279–282` (resolve) → `:310–317` (`run_list` / `run_batch`).

### Precedence verified by execution

Unit matrix (rp1, `provider_settings_from_sources`): default on; config overrides default only
when unpinned; env beats config; pinned instance beats config; env beats pinned; switch beats
env; garbage env/config words fall through cleanly; `providers.<name>` accepts `true`/`false`
shorthand and `{enabled: word}`. All PASS (36/36 real checks; the 6 initial "FAIL" lines were
probe artifacts, re-verified corrected — see the transcript in the scratch dir).

Through the real entries (rp2/rp3, real worker subprocesses, `calls.jsonl` as the request
counter):

- Composed app pins `ProviderSettings(motley_fool_enabled=False)` while the repo `config.yaml`
  says `providers.motley_fool.enabled: true` (rp3 B3): `--list` refused per item, **0 HTTP
  GETs**, stderr names `provider_disabled`. The pin owns availability.
- Unpinned public entry + config `providers.motley_fool.enabled: false` (rp3 B2c): refused,
  0 GETs. Unpinned + repo config `enabled: true` (rp3 B3b): listing goes online, exactly 1 GET.
- Environment beats the pin through a real dispatch (rp2 T5/T6):
  - `ET_MOTLEY_FOOL_ENABLED=false` with a pinned-enabled app → `unavailable/provider_disabled`,
    0 GETs (the worker honored the env-resolved pair — proof the parent's resolution reached it).
  - `ET_MOTLEY_FOOL_ENABLED=true` with a pinned-disabled app → `discovered`, exactly 1 GET.
- Switch beats everything (rp2 T3/T4, rp3 B2): `--no-motley-fool` → fetch refused in the parent
  preflight with **no worker launched at all** (`calls3.jsonl` absent); discover/list refused in
  the worker with 0 GETs.

### Capability description, preflight gate, execution cannot disagree

- rp2 T8: `--capabilities` mirrors the resolved pair for all three input levels
  (default both on; `--no-motley-fool` → fool off / fmp on; env false → both off).
- rp2 T1u: `build_request_envelope` carries the parent-resolved pair verbatim
  (`{"motley_fool_enabled": False, "fmp_enabled": True}` round-trips through
  `worker._provider_settings`); an envelope with an extra unknown key still parses; a missing
  known key is refused. Behavioral proof: T5/T6 (worker executes exactly the parent-resolved
  pair). The same resolved object also feeds the parent-side fetch preflight, so fetch is
  refused before a worker is ever launched (T3).
- An explicitly named free source selects the same source end-to-end: rp2 T1 (fetch),
  T6 (discover), T7 (fetch-candidate) all hit `fool.com` URLs only; repo test
  `test_matrix_an_explicitly_named_free_source_is_the_same_source_everywhere` passes.

## Routing matrix (all executed)

| Entry | Settings | Result | HTTP | Evidence |
|---|---|---|---|---|
| tool `--operation fetch` (fool) | default | `fetched` | 2 GETs | rp2 T1 |
| tool fetch (fool) legacy field False | default | `fetched` | 2 GETs | rp2 T2 |
| tool fetch + `--no-motley-fool` | switch off | `unavailable/provider_disabled` in parent | none, no worker | rp2 T3 |
| tool `--operation discover` + `--no-motley-fool` | switch off | `unavailable/provider_disabled` in worker | 0 GETs | rp2 T4 |
| tool discover, env false vs pin | env wins | refused / `discovered` respectively | 0 / 1 GETs | rp2 T5/T6 |
| tool `--operation fetch-candidate` (legacy) | default | `fetched` | 1 GET | rp2 T7 |
| tool `--capabilities` | any | mirrors resolved pair | none (offline, audit-hook proven) | rp2 T8, rp3 B8 |
| tool `--flush-observations` | — | rc 0, no output | none (audit-hook proven) | rp2 T12, rp3 B8 |
| tool fetch `--source` n/a; provider fmp | no `FMP_API_KEY` | `unavailable/provider_credentials_missing`, 0 GETs | none | rp2 T10 |
| tool fetch fmp, key file missing | — | `unavailable/provider_credentials_file_unavailable` in parent | none | rp2 T10 |
| tool fetch fmp with env key | — | `fetched` | 1 GET | rp2 T10 |
| tool discover provider fmp | default | `unsupported/candidate_discovery_unavailable`, 0 GETs | none | rp2 T11 |
| scraper `--list` (fool) | default | rc 0, listing printed | 1 GET (quote only) | rp3 B1 |
| scraper `--list --no-motley-fool` | switch off | rc 1, `provider_disabled` | 0 GETs | rp3 B2 |
| scraper batch (fool, `--periods 2026Q2`) | default | manifest `fetched` | 2 GETs | rp3 B4 |
| scraper batch with pinned-disabled app | pin beats config true | manifest `unavailable/provider_disabled` | 0 GETs | rp3 B3 |
| scraper batch, `ET_MOTLEY_FOOL_ENABLED=false` | env beats pin | manifest `unavailable/provider_disabled` | 0 GETs | rp3 B5b |
| scraper `--max-requests 0` | — | rc 3, report `requests=0/0`, no worker | 0 GETs | rp3 B5 |
| scraper `--source fmp --periods 2026Q2` no key | — | manifest `unavailable/provider_credentials_missing` | 0 GETs | rp3 B6 |
| scraper `--source fmp` no `--periods` | — | rc 1 `period_unresolved`, no worker | none | rp3 B7 |
| scraper `--dry-run` | — | plan printed | none (socket audit hook saw no event) | rp3 B8 |

## Must-NOT-change invariants — PASS (executed)

- **Credential ownership**: FMP key only via `FMP_API_KEY` / `FMP_API_KEY_FILE` env
  (`tool_cli._configured_fmp_key`, `worker.py:78` reads the env; the envelope carries no key —
  rp2 T10 trio). The free source needs no key.
- **Cost ceiling**: `max_cost_usd` still validated (`validate_request` fee regex) and gated in
  `check_provider_request` (`provider_cost_budget_exceeded`); `tests/test_provider_cost_capability.py`
  25/25 passed (together with the CLI e2e file).
- **Budgets**: byte/response/time/request budget tests passed
  (`test_request_response_budget.py`, `test_worker_result_budget_contract.py`,
  `test_explicit_response_budget.py`; envelope budget recorded by the double in rp3 B1).
- **Host/provenance checks**: unchanged and active — a mismatched FMP payload is
  `provenance_rejected` (observed in rp1 while calibrating the fake), fool slug/exchange
  matching still enforced (tests `test_transcript_api.py` 194-file batch passed).
- **Stored-original reuse**: rp3 B4 — second identical batch run: status `reused`, only the
  listing GET (no second body download), original file bytes and mtime identical
  (`mtime_changed=False bytes_equal=True`). Repo test
  `test_matrix_local_original_is_reused_without_a_second_download` passes.
- **Hard worker deadline**: `tests/test_retrieval_cli_e2e.py` (real-entry hard-deadline suite)
  passed 25/25. `tests/test_batch_runtime.py` result: see "Test suites" below.
- **Read-only local operations stay offline**: `--dry-run`, `--capabilities`,
  `--flush-observations` executed under a `sys.addaudithook` guard blocking
  `socket.connect`/`socket.getaddrinfo`/`urllib.Request`/`socket.bind` — zero events (rp3 B8).
- **Untranslated original**: the stored original in rp3 B4 is the untranslated English body
  (default no-translate unchanged; translator never loaded in the worker — the transport double
  records `translator_loaded: False`).

## Repo test suites — actual results

| Command | Result |
|---|---|
| `python -m pytest -q tests/test_retrieval_cli_e2e.py tests/test_provider_cost_capability.py` | **25 passed** (31.6s) |
| `python -m pytest -q tests/test_et_intent_and_provider_selection.py tests/test_et_intent_cli_matrix.py` | **48 passed** (11.5s) |
| `python -m pytest -q tests/test_transcript_api.py tests/test_runtime_contract_isolation.py tests/test_feedback_observation.py tests/test_s1_provider_error_logging.py tests/test_s2_worker_bootstrap.py tests/test_worker_result_budget_contract.py tests/test_request_response_budget.py` | **194 passed** (92.3s) |
| `python -m pytest -q tests/test_scraper.py tests/test_launch_capability_contract.py tests/test_explicit_response_budget.py tests/test_f4_ordinary_failures.py` | **83 passed** (93.5s) |
| `python -m pytest -q tests/test_batch_runtime.py tests/test_f4_batch_replay.py tests/test_du7_extraction_e2e.py` (standalone) | see below |
| `python quality/source_checks.py` (repo ratchet gate, strict baseline) | rc 0, passes |

- Batch-suite result: **80 passed** (400.0s, run standalone in the background, includes the full hard-deadline batch family). The two tests named by the task card were additionally run by name standalone: `test_slow_stream_hits_batch_deadline_and_stops_the_batch` and `test_f4_batch_replay.py::test_started_item_interrupted_by_batch_deadline_keeps_unknown_usage` → **2 passed** (16.3s). No failures anywhere.
- The known environment issue family (worker-subprocess import cost vs short `--max-seconds`)
  was not observed in this review — every run here passed, including standalone runs of the
  named deadline tests, so there was no failure to attribute to load.

## Coverage of entries the change touched (review item 3)

Repo-test coverage is broad (both new test files plus the touched suites). Paths that repo
tests cover only through a mock or indirectly, and which this review covered with real
execution instead:

- `discover` / `fetch-candidate` with a **disabled** free source through a **real worker
  subprocess** (repo covers fetch via the parent preflight, and scraper switch via mocked
  `run_list`/`run_batch` in `test_the_scraper_command_switch_turns_the_free_source_off`) —
  covered here by rp2 T4 (real worker, 0 GETs) and rp3 B2 (real worker, 0 GETs).
- **env beats pinned instance** through a real dispatch (repo covers precedence at unit level
  and via `--capabilities`) — covered here by rp2 T5/T6 with real worker subprocesses.
- **pin beats config.yaml** through the real batch entry (repo covers via the unit-level
  `test_a_pinned_instance_owns_its_availability_over_the_configuration`) — covered here by
  rp3 B3 with the real `config.yaml` (`providers.motley_fool.enabled: true`) and a real worker.
- `--max-requests 0`, reuse, read-only entries: repo matrix tests cover these with the real
  transport double as well; re-confirmed independently (rp3 B5, B4, B8).

No touched entry was found without any coverage.

## Notes (observations, not defects)

1. `validate_request` keeps the legacy `download_authorized` key in the normalized dict
   (`dict(value)` pass-through), so the raw field travels inside the worker envelope payload.
   Nothing reads it, observations never project it (`public_request`), and the result schema is
   unaffected — inert data. Smallest hardening if ever desired: drop the key in `validate_request`.
2. Non-bool junk values of the legacy field (e.g. `"banana"`, `1`, `None`) are accepted rather
   than `invalid_request` as pre-change. This is the deliberate consequence of "the value is
   ignored and never a decision"; the card only requires true/false to keep working, which they
   do.
3. The `providers.<name>.enabled` config level applies only to the batch entry; the
   `transcript_tool` entry never loads `config.yaml`. That is the documented, pre-existing
   contract ("it never loads config.yaml or companies.txt", README machine-interface section),
   so the precedence chain for the tool is switch > env > pin > default. Not a regression.
4. `list_transcript_candidates` now raises `TypeError` if an in-repo caller passes the removed
   keyword. All internal call sites (worker `list` dispatch) build kwargs from the payload,
   which cannot contain it; external direct-library callers would see a loud error, not silent
   behavior change.
5. Transparency: early in probe development one rp2 check accidentally invoked the tool with
   the default (real) worker launcher instead of the offline double. It returned
   `provider_error` (this host has no provider egress) and no content was fetched; the check
   was replaced with the offline session double and the final rp2 run is fully offline.
6. `quality/ratchet_baseline.json` pins a symbol hash for `DEFAULT_PROVIDER_SETTINGS` although
   its default flipped; the strict ratchet gate still passes (`python quality/source_checks.py`
   rc 0), so the baseline tracks a stable property, not the flipped default.

## Checks that could not be run

- No check was skipped. Live-provider behavior is out of scope by instruction (never contact a
  real provider); all network behavior was observed through the repo's offline transport seam
  and an audit-hook guard. The known slow-import batch-deadline family was run standalone and passed; it was not
  observed failing here, so no independent confirmation of the load-induced failure was
  needed and none is reported.
