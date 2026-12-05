# S6 P3-08 ET 阅读器与本地读边界

## 2026-12-04 · ET-G01 / ET-G02 接收

[PR #9](https://github.com/zhengcb81/earnings-transcripts/pull/9) 负责取消逐请求下载许可并统一供应商选择。单文档工具和批量入口使用同一配置解析规则，旧请求字段继续兼容。显式关闭、无凭据、真实限额和本地复用由各自责任层处理。FF 请求构造和 CWP 入库的组合验收由总控负责。[本仓复核](progress.md#2026-12-04-et-g01--et-g02-独立接收)

本卡已并入 [ET 主线 `138c394`](https://github.com/zhengcb81/earnings-transcripts/commit/138c394d576fc2c52576fcd0a79a752aad2ea4ea)，与正式受测树完全相同。此卡的发布与验收记录以该本仓复核为准。

## 2026-12-05 · 本仓验证与发布入口（SSOT 精简版）

> **全局规则单一事实源（SSOT）**：整仓一卡（1 仓 1 PR）、分级独审（纯 `REMOVE` 免独审 / 单仓 `RELAX` 最多 1 轮 P0/P1 独审）、免切旧版录 RED、废弃审批一刀切（死守落盘历史数据）、PR 即回执（免四件套与事后文档 PR）、开发快检 + 合并前 1 次双平台全量及 4 条底线，统一遵循 [S6 总控执行规则（SSOT）](https://github.com/zhengcb81/company-wiki/blob/master/docs/plans/ecosystem-quality-audit-2026-11-27/priority-and-dispatch-20261202.md#模块提交与批次发布)。本仓只维护下方特有入口，不再复制粘贴总规。

- **开发快检与定向**：`python .github/scripts/ci_scope.py test --base <最近已验基线>`（默认 smoke：`tests/test_launch_capability_contract.py`；供应商配置跑 `tests/test_et_intent_cli_matrix.py`，诊断冷读跑 `tests/test_s6_entry_logging.py`；PR 补测用 `S6-Tests:`）。
- **核心公开入口与接缝**：已安装 `transcript-tool`、reader HTTP 与 worker（期次、记录键、原语言字节、原件复用与零重复派发）；公开协议变动测 FF 与 CWP。
- **合并前双平台全量（1 次）**：[`ci.yml`](../../../.github/workflows/ci.yml) `workflow_dispatch`（Python 3.12 Windows + Ubuntu 离线分片与安装入口；同输入成功回执跨事件复用）。

## CWP-G08 配套的 ET 多记录已发布

已并入 `main@3d0a4997`。ET 通过单次捕获提供准确的记录键和原始数组指针，公开日继续未知。CWP 冷读仍在对应来源工作中。[接口与状态](../s6-et-fmp-multirecord/task_plan.md)

## ET-G05 已发布

ET-G05 已审查并入 `main@fa245a0cf`。完整收据已归入 [ET-G05 交接](../s6-p3-08-et/review/p3-r08/et-g05/handoff.md)。其余门禁和统一测试资产依 P3-R08。

起点为已发布的 `f971087324849bb1b6bf7c178f970866f01ba05f`。本次先处理读已有原文的公开 HTTP 流程。

| 节点 | 情形与验收 | 状态 |
|---|---|---|
| 复现 | 默认及自定义分隔符的原文经实际 HTTP 请求完整读出 | 已定位两条红例 |
| 实施 | 一个本地资料投影所有者调用既有原件解析。公开 HTTP 路由及原日志作用域继续使用 | 隔离候选已实现 |
| 验证 | 对照首页和 JSON、原件字节、无下载或翻译栈、UTF-8 错误按原相关号恢复 | Windows 定向 87 项通过 |
| 交付 | 独审及总控集成 | 待总控接收 |

后续按 M03 处理 CLI 装配、worker 的发布绑定和软件包闭包。


## Phase 3 后续施工

第一批读界面修复已并入 `main@9d16cf5c`。当前施工分支 `codex/s6-et-p3-close` 从同一 SHA 出发，原工作目录保留其它修改。Phase 3 候选完成本机双平台及同版远端 CI，交总控并线。

| 剩余节点 | 验收 |
|---|---|
| 正式安装与实际入口 | 已完成实际六层 PEP 621 wheel，Windows 空目录七命令、reader HTTP、原件、工作者零派发与原身份冷读通过。 |
| 工作者与命令组合 | 已完成。进程所有者绑定程序，报文只表达业务任务，测试替身在 tests。 |
| 供应商、日志及批次职责 | 已完成。传输、反馈、原件与批次分层，生产扫描覆盖实际源码。 |
| 最终复验 | ff0c3b23f29c0fe85eea1e543e9fdc84a2feddf3 双平台各 873 通过，远端六分片和 coverage 同版通过。总控并线待完成。 |
