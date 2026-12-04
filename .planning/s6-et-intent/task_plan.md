# ET · 采集意图与来源选择（ET-G01 / ET-G02）

PLAN_ID=s6-et-intent；独占工区 `C:/Temp/s6a/g8-et-intent`，分支 `codex/s6-g8-et-intent`，
基线 ET 正式 `main@569528fa0b34bcfd5bb82e07a4b58b4873533b3d`。
来源卡：`company-wiki/docs/plans/ecosystem-quality-audit-2026-11-27/harness_lanes/g8-et-intent.md`。
负责门禁：ET-G01（逐请求 `download_authorized` 门禁）、ET-G02（`motley_fool_enabled=False` 写死锁）。
写集：本仓 `src/earnings_transcripts/`、`config.yaml`、本仓 `tests/`、本仓公开文档、本 PWF 与交接。
FF 的请求构造、CWP 入库由总控做组合验收；ET-G05（历史正文提取）由另一卡交付，两者独立。

## 合同决定

**ET-G01（删逐请求下载门禁）**：请求不再携带 `download_authorized`；旧字段仍被接受但**忽略**
（true / false 一视同仁），旧 `--allow-download` 仍被接受但为空操作。采集意图由**公开命令**表达：
`transcript_tool.py --request-stdin [--operation discover|fetch-candidate]` 与 `scraper.py`。
被删的 `not_authorized` 状态不再是任何入口的产出。

**ET-G02（免费源默认可用 + 一处解析）**：`ProviderSettings.motley_fool_enabled` 默认 `True`；
`provider_settings_from_sources()` 是**唯一**解析处，优先级为
命令行 `--no-motley-fool` > 环境 `ET_MOTLEY_FOOL_ENABLED` / `ET_FMP_ENABLED` >
应用实例固定值 > 配置 `providers.<name>.enabled` > 内置默认。
同一份解析结果同时服务 `--capabilities` 描述、preflight 门与 worker 信封，
因此「描述的源」与「执行的源」不可能不一致。

**沿用**：配置密钥归属（FMP 密钥只由进程环境 `FMP_API_KEY` / `FMP_API_KEY_FILE` 持有）、
真实请求（`requests` 真实路径、真实重定向与来源校验）、费用预算（`max_cost_usd`）、
响应/时间/请求额度、原文语言（不翻译）、现有返回字段与 schema。

**只读本地操作不联网**：`--capabilities`、`--flush-observations`、批次 `--dry-run` 零 HTTP；
本地原件复用路径不重复下载正文。

## 三个大节点

- **A · 旧行为冻结**：记录旧版在同一输入下的失败（请求缺字段 → `invalid_request/request_schema`；
  带字段 true → `unavailable/provider_disabled`；带字段 false → `not_authorized`；
  `--max-requests 0` → 用法错误 exit 2），与新版结果放在同一张对照表。
- **B · 实现与用例**：改请求规范化、provider 设置、两个 CLI、worker 信封校验；
  反转旧门禁用例并补新用例；`tests/et_intent` 离线请求样例可供 FF 复放。
- **C · 验收与交接**：真实 CLI × 本地可计数传输替身的五场景矩阵；
  本仓目标用例与全量用例；独立 agent 从 CLI 复核；PWF 记账；普通 PR 到 `main`。

## 资源与恢复

真实 HTTP 0 次（本地可计数传输替身 + socket 审计钩子）；真实 FMP 账户与费用 0；
不读生产配置/密钥/原文；临时目录只在 pytest `tmp_path` 与 `C:/Temp/s6a/g8-matrix` 内。

## 当前状态

A、B、C 已完成，ET-G01/G02 已合入 `main@138c394`。作者的本地过程收据保留在本目录，接收独审、修复与正式发布以 [S6 本仓 PWF](../../docs/plans/s6-et-p3-08/progress.md#2026-12-04-et-g01--et-g02-独立接收) 为准。
