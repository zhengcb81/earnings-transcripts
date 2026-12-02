# ET-G05 · 短电话会与归档期次 — Handoff

## 事实登记

| 项 | 值 |
|---|---|
| 门禁 ID | `ET-G05`（RELAX；台账：company-wiki `docs/plans/ecosystem-quality-audit-2026-11-27/p3-runtime-gate-relaxation.md` §M03） |
| 旧版（冻结源码）SHA | `f4edcb854e8fddba15ece1eeb6cf050a1a0d7dd7`（branch `codex/s6-p3-r08-et-remediation` 基线，工作树 `C:/Temp/s6a/et-r08`） |
| 候选提交 | `e3fcb0b3c984f84f8da064d335737ea1cabd4855`（作者产品 `7b68f0dbce22d409cc2d2321a6aa8fb8d19d7bc8` 与交接头 `96039d7d2e7532e12b72c187a2b3231cf6ae351b` 已纳入） |
| 所属整卡 | `p3-r08-et-remediation.md`（P3-R08），本 harness 独占 ET-G05 |
| 独审 | 总控独立审查、同版公开入口和正式双平台验收通过。见 [接收复验](independent-owner-acceptance.json)。 |
| 分支 / PR | 作者分支保持原样；独立接收方 `codex/s6-et-g05-owner-repair`，[正式 PR #7](https://github.com/zhengcb81/earnings-transcripts/pull/7)。 |
| 是否已入主线 | 已合入 `main` 的 `fa245a0cfdd72d044e3413f20f69d83e8682e418`。 |


## 正式接收复验

作者候选的公开工具可将只剩标题、登录表单附近的提示当作电话会正文；第一个隐藏或导航内的文章还会挡掉真实文章，引入误拒和误取。接收方从同一份 DOM 区分标题、可见范围以及有密码表单或 aria 所属证据的局部界面内容。保留真实发言、原始字节、归档期次、旧金样和原作业复用。短文本阈值只提供诊断。

最终候选 `e3fcb0b3c984f84f8da064d335737ea1cabd4855` 从安装的实体 wheel 和独立根运行公开工具，验证七个正反例；定向测试 425 项通过。有效大小依旧由既有预算负责。局部 UI 判断不对普通公司的正文进行词表筛选。[正式 Windows/Linux CI](https://github.com/zhengcb81/earnings-transcripts/actions/runs/46989898835) · [独立接收复验](independent-owner-acceptance.json)

## 台账要求 → 实际实现

台账 ET-G05 治本方案："非空即成功（`<200` 字记 `short_transcript_warning`）；回退 `<main>`→`<article>`→最大正文块；年份扩至 `(?:19|20)\d{2}` 并支持 `2025Q3`。回归：`<article>` 包裹 150 字 `"1999Q4"` 抽取成功。"

| 要求 | 实现 | 位置 |
|---|---|---|
| 非空即成功，`<200` 字记诊断 | `extract()` 删除 `len(body) < MIN_CONTENT_CHARS` 硬拒；改为 `if not body: empty_body` + `state[DIAG_SHORT_BODY]` | `providers/transcript_extraction.py`（`MIN_CONTENT_CHARS` 常量保留 200：仍作冻结 v1 投影阈值与短文警告阈值，`test_frozen_compatibility_surface_unchanged` 断言 `== 200` 继续成立） |
| 回退 main→article→最大正文块 | `main is None` → `soup.find("article")`；否则 `_largest_readable_region()`（可读容器 + body 按文本量取最大，平局取文档序）。回退区内的 `h1` 先摘除（标题侧已单独承载，登录壳/导航壳只剩标题时落到 `empty_body`，不会变成电话会） | 同上；诊断名 `extraction_fallback_article` / `extraction_fallback_largest_block` |
| 年份 `(?:19|20)\d{2}` | `_LABEL_RE` 年份扩 19xx；`_receipt_binding_conflict` 的 `fiscal_period` fullmatch 同步扩（台账点名的 `:365`） | `storage/transcript_artifact.py:51-54,365` |
| 支持 `2025Q3` 紧凑期次 | 新增 `_COMPACT_LABEL_RE`，`parse_quarter_label` 双形式解析（`"Q4 1999"`/`"1999Q4"`；`"1999-Q4"`、`"Q3/2026"`、Q5、五位年份仍 None） | 同上 |
| 公开入口回归：article 150 字 1999Q4 | 见下"RED/GREEN"第 3、9、11 条 + 安装包公开入口驱动 | `tests/test_s6_short_archival_transcripts.py` |

### 台账点名位置之外、为使公开入口端到端成立所必需的改动（如实标注）

1. `runtime/transcript_batch_policy.py:42-48` — `_PERIOD_TOKEN_RE`/`_FISCAL_LABEL_RE` 年份扩 `(?:19|20)\d{2}`。不改则 `--periods 1999Q4` 在 CLI 参数解析即 ValueError 退出码 2，公开入口 E2E 无从谈起。属同一"期次年份写死 20xx"漂移族。
2. `providers/transcript_fool.py:29-34` — `_PERIOD_PATTERNS` 年份扩 `(?:19|20)\d{2}`。不改则 `acme-q4-1999` slug 的期次为 None，批量发现永远 not_found。同上漂移族。
3. `providers/transcript_candidate.py` / `transcript_api.py` — fetched 结果新增可选字段 `extraction_diagnostics`（**仅诊断非空时添加**）。卡片验收要求"从公开入口读回……短文诊断"。已验证金样（`tests/golden`）页面的提取诊断为空（v1 兼容路径），金样字节不受影响；`build_result` 本就透传扩展字段。
4. 回退区内摘除 `h1`（extraction.py）— 防止登录/导航壳仅凭页面标题通过"无可靠正文"反例。台账要求"导航、登录页、损坏 HTML 和无可靠正文不能变成电话会"。

## RED / GREEN 记录

RED（基线 `f4edcb854`，12 failed / 1 passed；唯一通过的是反例守卫 `test_extraction_failure_maps_to_old_provider_error_contract`）：

```
python -B -m pytest -q tests/test_s6_short_archival_transcripts.py --basetemp=C:/Temp/s6a/et-g05/red2 -p no:cacheprovider
→ 12 failed, 1 passed in 3.51s   （原始输出：red_run.txt）
```

三个旧版误拒**分别**冻结（未串成一个失败）：
1. 缺 main：`test_readable_region_fallback_preserves_sibling_blocks` / `test_article_wrapped_1999q4_page_extracts`（旧 `missing_main`）；
2. 短正文：`test_short_nonempty_main_body_extracts_with_warning`（旧 `empty_body`，非空 138 字）；
3. 期次不识别：`test_parse_periods_accepts_archival_years` / `test_parse_quarter_label_accepts_archival_and_compact_forms` / `test_archival_original_with_receipt_verifies_and_stays_readonly`（旧 `ValueError`/`None`）+ 两个批量入口 RED。

GREEN（实现后，17 passed）：

```
python -B -m pytest -q tests/test_s6_short_archival_transcripts.py tests/test_du7_extraction_e2e.py --basetemp=C:/Temp/s6a/et-g05/green5 -p no:cacheprovider
→ 17 passed in 50.29s   （原始输出：green_run.txt）
```

## 广谱回归（既有接口未破坏）

| 命令（均在 `C:/Temp/s6a/et-r08`，各自独立 basetemp，`python = C:/Miniconda/python.exe`，`-B -m pytest -q -p no:cacheprovider`） | 结果 |
|---|---|
| `tests/test_du7_extraction_edges.py test_du7_extraction_wiring.py test_du7_extraction_behavior.py test_du9_legacy_comparison.py test_du10_transcript_fidelity.py test_root_du7_extraction_robustness.py` | 290 passed in 65.90s |
| `tests/test_transcript_api.py test_transcript_artifact.py test_optional_local_receipt.py test_common.py`（含金样字节对比） | 153 passed in 41.90s |
| `tests/test_batch_runtime.py` | 43 passed in 64.35s |
| `tests/test_lock.py test_request_response_budget.py test_explicit_response_budget.py test_retrieval_runtime.py test_runtime_contract_isolation.py` | 80 passed, 6 failed in 351.86s（regress8.log）→ 6 个失败用例单独复跑 **6 passed in 63.96s**（regress11.log） |

> 环境备注：regress8 的 6 个失败全部是 worker 子进程 `subprocess.TimeoutExpired after 120 seconds`（`test_single_operation_without_batch_limits_still_reports_usage`、`test_worker_crash_is_failure_with_unknown_usage`、`test_worker_exit_zero_without_result_is_failure`、`test_worker_result_corrupted_at_exit_is_not_accepted`、`test_supervisor_has_no_fixed_result_representation_cap`、`test_fetch_preflight_is_provider_import_free`）。**纯基线对照**（`C:/Temp/s6a/et-g05/baseline-tree` = 冻结 `f4edcb854`）：同两套件出现同一签名失败（`1 failed, 28 passed`，同为 120s 子进程超时）；同一 6 用例在本树复跑全过。判定为宿主环境的子进程调度 flake，非本卡改动引入。台账规定的 `p3-win-private-tree-v2.ps1` 依赖 pwsh.exe（PowerShell 7），本机仅 Windows PowerShell 5.1（`Test-Path $PSHOME\pwsh.exe` = False，`Get-Command pwsh` 无结果），脚本无法启动——独审员如遇同样挂死/超时，请对失败用例单独复跑并以纯基线树作对照。

## 安装包公开入口（源码目录以外，本地替身，0 网络）

```
venv: C:/Temp/s6a/et-g05/venv（--system-site-packages）
安装：src/earnings_transcripts 复制为 venv site-packages/earnings_transcripts（非编辑安装；
      pip wheel 构建被宿主环境的批量删除安全钩子拦截 [SAFE_DELETE_BULK_CONFIRM_REQUIRED]，见下）
运行：cd C:/Temp/s6a/et-g05 && venv/Scripts/python.exe -B public_entry_driver.py
输出：public_entry_run.txt
installed package: C:\Temp\s6a\et-g05\venv\Lib\site-packages\earnings_transcripts\__init__.py
{"exit_code":0,"status":"fetched","ticker":"ACME","fiscal_period":"1999-Q4",
 "body_matches":true,
 "diagnostics":["extraction_fallback_article","short_transcript_warning","suppressed_nested_duplicate"],
 "version":"motley-fool-main-text/2"}
ACCEPTANCE: PASS
```

驱动 `public_entry_driver.py`（随附于本目录）：导入**安装副本**（非 `src.`），经 `tool_cli.TranscriptTool` + `run_tool` 真实公开派发，HTTP 用本地替身 `FakeSession`（0 外部网络）。

> pip 构建失败原因：宿主沙箱对 ≥50 文件批量删除的强制确认钩子在 setuptools 清理 `build/lib` 时触发。改用字节复制安装（`cp -r src/earnings_transcripts → site-packages`），包内容与 wheel 产物一致（纯 py 包）。

## 旧回归反转映射表（断言旧误拒 → 断言新正确行为）

| 测试 | 旧行为断言 | 新断言 |
|---|---|---|
| `tests/test_du7_extraction_edges.py::test_missing_main_is_provider_failure` | `missing_main.html` 必抛 `_ProviderFailure` | 更名 `test_missing_main_falls_back_to_readable_region`：同一夹具成功提取、两个兄弟段落都在（ET-G05 回退链） |
| `tests/test_du7_extraction_wiring.py::test_error_paths_do_not_write_partial_files` | `missing_main.html` 与 `empty_body.html` 均须抛错 | 错误路径仅保留 `empty_body.html`；`missing_main.html` 改为正向断言成功提取；"无部分文件写入"守卫不变 |

其余冻结面未动：`test_frozen_compatibility_surface_unchanged`（`MIN_CONTENT_CHARS == 200`、`_BLOCK_TAGS`、SKIP_TEXT、版本串）原样通过；`test_parse_quarter_label_accepts_only_render_format` 与 `test_unparseable_expected_quarter_is_caller_error` 的"2026-Q3 不可解析"语义保留。

## 验收观察量核对（卡片第 4 条）

- 从公开入口读回公司（ACME）、期次（1999-Q4）、完整原语言正文（138 字节逐字一致）、短文诊断（`short_transcript_warning`）✅（tool 入口测试 + 安装包驱动）
- 反例：导航/登录壳（body 回退 + 节点过滤后为空 → `empty_body`/`provider_error`）、损坏 HTML（`truncated_markup`）、无正文（`empty_body`）均不变成电话会 ✅
- 既有免费/付费恢复接口：免费复用（du7 e2e reuse、1999Q4 重跑不重采）、付费恢复接口（预算套件、错误契约测试）原作业 ✅
- 日期/期次冲突原始证据：头部 `Quarter: Q3 2026` vs 期望 `Q4 1999` → `output_conflict/period_mismatch`，原件字节级原样、无收据附着；收据侧 2026 vs 1999 同样 `period_mismatch` 且 `verify_stored_original` 只读 ✅
- 复用旧正常文本并检查字节：重跑 `--periods 1999Q4` → 仅 listing 一次，正文 URL 不重采，原件与收据字节不变 ✅
- 复验处理完自己的临时根：全部 pytest basetemp 位于本卡专用隔离根 `C:/Temp/s6a/et-g05/`。≤50 文件的根（red1/red2、green1-3、regress2c、regress5a）已删除；其余根（green4/5、regress1、regress2a/b/d/e、regress4c、regress5b、regress6-11、regress9-base）因宿主安全钩子对 ≥50 文件批量删除的强制确认（`[safe-delete][SAFE_DELETE_BULK_CONFIRM_REQUIRED]`）无法由本 harness 删除，**保留待 ROOT 以带确认方式整体清理**（同根下保留 `venv/`、`public_entry_driver.py`、回归日志与 `baseline-tree/`（冻结基线对照树，git worktree 挂在主仓名下，独审可直接复用））。et-r08 工作树内无残留（`git status` 仅含本卡已提交内容）。

## 边界与移交注意

- `cli/audit_cli.py:74` 文件名正则仍限 `20\d{2}` 年份：1999 原件在审计 CLI 的文件名反解会失配。属审计线，不在本卡两文件范围与台账点名位置内，留待审计 owner 处理（如需一并放宽请开新卡）。
- `save_summary` 的 `newest_first` 用 `Q(\d)\s+(\d{4})`，对 1999 期次排序兼容（未改动）。
- `ET-G05` 与本卡其他条目（ET-G01/G02 拆除、ET-G03/G04/G06 放松）由其他 owner 负责；本卡未触碰 `download_authorized`、`motley_fool_enabled`、FMP、预算与翻译路径。
- 全仓计数、`ratchet_baseline.json`、静态链与统一工具验收由整卡 owner（P3-R08）汇总。

## 独审清单（给另一位 agent）

1. `git fetch && git worktree` 冻结候选提交，冷复跑上文 RED/GREEN 与广谱回归命令（串行）。
2. 重点反例：`NAV_SHELL_PAGE`（登录壳）、`TRUNCATED_PAGE`、`empty_body.html` 在纯提取层与 tool 入口层均不得产出电话会。
3. 核对 `legacy_projection_matches` 与短正文路径：短正文 v1 必失败 → 版本必须报 `motley-fool-main-text/2`（诚实标记改变）。
4. 核对金样：`python -B -m pytest -q tests/test_transcript_api.py`（内含 `--check` 金样字节对比）。
5. 核对"诊断字段仅在非空时添加"（`transcript_candidate.py`/`transcript_api.py`），及 `parse_quarter_label` 对 `1999-Q4`/`Q3/2026`/`Q5 2026`/五位年份仍返回 None。
6. 对 `_receipt_binding_conflict`：19xx `fiscal_period` 现在参与 fullmatch（原 1999 收据的期次矛盾此前的确无法经该路径报 period_mismatch，由 `fiscal_year` int 检查兜底）。
7. 审查实现位置差异（上文"点名之外"4 项）是否接受，或在整卡层重新切分。
