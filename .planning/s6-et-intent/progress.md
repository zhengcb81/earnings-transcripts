# Progress · ET-G01 / ET-G02

工区 `C:/Temp/s6a/g8-et-intent`，分支 `codex/s6-g8-et-intent`，
基线 `569528fa0b34bcfd5bb82e07a4b58b4873533b3d`（ET 正式 main）。

## 改动文件（源码）

| 文件 | 改动 |
|---|---|
| `contracts/transcript_provider_settings.py` | 免费源默认 `True`；新增唯一的 `provider_settings_from_sources()` 解析处与 `parse_provider_flag()` |
| `contracts/transcript_preflight.py` | 删除逐请求下载门禁；旧字段作为被忽略的额外字段放行 |
| `providers/transcript_api.py` | 删除 `not_authorized` 分支 |
| `providers/transcript_candidate.py` | 删除 `not_authorized` 分支 |
| `providers/transcript_discovery.py` | 删除 `list_transcript_candidates` 的门禁参数与 `not_authorized` 分支 |
| `providers/transcript_fool.py` | 候选请求字段集去掉旧门禁字段，仍放行旧调用方 |
| `runtime/transcript_batch_policy.py` | `base_request` 不再写旧字段；实时状态分类删除 `not_authorized` |
| `runtime/transcript_batch_providers.py` / `transcript_batch_execution.py` | listing 请求不再写旧字段 |
| `runtime/worker.py` | 供应商设置信封的闭集合键检查放松为「已知键必需 + 未知键忽略」 |
| `cli/tool_cli.py` | 新增 `--no-motley-fool`；`--allow-download` 降为已接受的空操作；设置在一处解析 |
| `cli/scraper_cli.py` | 新增 `--no-motley-fool`；设置在一处解析（配置 + 环境 + 命令行）；`--max-requests 0` 成为具名零额度 |
| `config.yaml` | 新增 `providers:` 段（默认都可用，可显式关闭） |
| `README.md` / `task_plan.md` / `tests/golden/README.md` | 公开合同同步：请求无权限字段、免费源默认可用、三处关闭开关 |

## 用例改动

- 反转旧门禁用例并附映射（`tests/test_transcript_api.py`、`tests/test_batch_runtime.py`、
  `tests/test_du7_extraction_e2e.py`、`tests/test_runtime_contract_isolation.py`、
  `tests/test_f4_batch_replay.py`、`tests/test_feedback_observation.py`、`tests/test_s1_provider_error_logging.py`）。
- 新增 `tests/test_et_intent_and_provider_selection.py`（38 例：ET-G01 请求意图 + ET-G02 来源选择）。
- 新增 `tests/test_et_intent_cli_matrix.py`（8 例：真实 CLI × 本地可计数传输替身的五场景矩阵）。
- 新增 `tests/fixtures/et_intent/*.request.json`（FF 可离线复放的请求样例）+ `README.md`。
- `tests/golden/*.request.json` 随新合同重新生成（`manifest.json` 同步）。

## 已跑命令与结果

| 命令 | 结果 |
|---|---|
| `python -m pytest -q tests/test_et_intent_and_provider_selection.py tests/test_et_intent_cli_matrix.py` | 46 passed |
| `python -m pytest -q tests/test_transcript_api.py tests/test_runtime_contract_isolation.py` | passed（goldens 重新生成后） |
| `python -m pytest -q tests/test_provider_cost_capability.py tests/test_retrieval_cli_e2e.py` | 见下「余项」 |
| `python -m ruff check src tests tools` | All checks passed |
| `python -m mypy src` | 87 errors，与基线逐文件计数**完全一致**（无新增） |
| `python -m quality.source_checks` | exit 0 |
| `python -m quality.anti_trick_gate_spec scan --root . --source src --source tools --baseline quality/ratchet_baseline.json --strict` | exit 0 |
| `python -B tests/generate_transcript_goldens.py --write` | 10 goldens written |
| `C:/Temp/s6a/g8-matrix/measure.py` × 旧 `C:/Temp/s6a/etg8` 与新工区 | 旧/新对照表（见 `findings.md`） |

## 余项

1. 全量 `python -m pytest -q tests/` 正在最终提交 `c49c8fb` 上复跑
   （结果将记录在 `C:/Temp/s6a/g8-matrix/suite_final.log`；此前两次全量运行都在改动中途启动，不作证据）。
2. **独立 agent 复核未完成**：2026-12-03 启动的独审 agent 因 Token Plan 用量上限立即失败
   （错误 2056），未产生任何复核结论。作者已在冻结复核工区
   `C:/Temp/s6a/g8-et-intent-review`（`c49c8fb` 的独立 worktree）做了冷复验（见下表），
   但按卡片要求，**另一独立 agent 从 CLI 复核代码、路由与未覆盖入口**仍欠一次，
   待配额恢复后由 ROOT 或下一会话补做。
3. `src/earnings_transcripts/observability/transcript_feedback_contract.py` 仍保留历史词
   `not_authorized`（解释旧记录用），待总控决定是否按零残留口径清理。
4. 推送普通 PR 至 `main`，把 PR、独审记录与 FF 离线请求样例交给 ROOT。

## 冷复验（冻结工区 `C:/Temp/s6a/g8-et-intent-review` @ `c49c8fb`，作者执行）

| 命令 | 结果 |
|---|---|
| `python -m pytest -q tests/test_provider_cost_capability.py tests/test_et_intent_and_provider_selection.py` | 54 passed |
| `python -m pytest -q tests/test_retrieval_cli_e2e.py tests/test_et_intent_cli_matrix.py` | 16 passed, 2 failed —— 两个失败都是短硬截止批次用例 |
| 同两个失败用例在未改动基线 `569528fa`（`C:/Temp/s6a/etg8`）空闲时复跑 | 2 passed（16.44s） |
| 同类用例在基线上的负载失败记录 | 首次基线跑 `test_two_document_batch…` FAILED；`test_slow_stream…` 在基线连续 3/3 FAILED |

结论：两个失败用例是本机 worker 导入耗时（4–6 秒）与短截止预算相冲的既有环境敏感问题，
在基线与分支上都随负载翻转，不是本次改动的回归；其余冷复验全绿。
