# Findings · ET-G01 / ET-G02

## 旧版真实失败（基线 `569528fa`，socket 审计钩子阻断外联）

同一份请求体分别喂给旧版 `transcript_tool`：

| 输入 | 旧版结果 | 说明 |
|---|---|---|
| 不带 `download_authorized` | `invalid_request` / `request_schema` | 旧 `validate_request` 把该字段列为必需，缺字段直接拒 |
| `download_authorized: true` | `unavailable` / `provider_disabled` | 免费源默认写死关闭，请求在 preflight 就被拒，零请求 |
| `download_authorized: false` | `not_authorized` | 逐请求布尔门禁 |
| `provider=fmp`（不带旧字段） | `invalid_request` / `request_schema` | 同样被必需字段挡住，根本走不到凭证检查 |
| `provider=fmp`（带旧字段，无 key） | `unavailable` / `provider_credentials_missing` | 付费源的凭证归属本身是对的 |
| `--capabilities` | motley_fool `fetch/discover/fetch-candidate` 全 `enabled=false` | 能力描述与默认一致：免费源被写死关闭 |
| `scraper --max-requests 0` | exit 2，`--max-requests 必须是正整数` | 显式零请求额度只能用用法错误表达 |

## 新版真实结果（同一份请求体，同一阻断钩子）

| 输入 | 新版结果 | 说明 |
|---|---|---|
| 不带 `download_authorized` | 走到 provider（钩子阻断外联 → `provider_http_404`） | 请求不再被 schema 拒绝 |
| 带旧字段 true / false | 同上，值被忽略 | 旧调用方继续可用 |
| `provider=fmp`（不带旧字段） | `unavailable` / `provider_credentials_missing`，provider=`fmp` | 付费源仍要自己的凭证 |
| `--capabilities` | motley_fool 三个操作全 `enabled=true` | 描述与执行同源 |
| `--no-motley-fool` | `unavailable` / `provider_disabled` | 显式关闭是命令行的选择 |
| `ET_MOTLEY_FOOL_ENABLED=0` | 能力描述 `enabled=false` | 环境开关同样生效 |
| `scraper --max-requests 0` | exit 3，`limit_exceeded: request_limit`，零请求 | 显式零请求额度成为具名限额 |

## 五场景矩阵（真实 CLI × 本地可计数传输替身）

`tests/test_et_intent_cli_matrix.py`，每个场景记录实际 provider、请求数、重复下载数与失败原因：

| 场景 | provider | 结果 | 请求数 | 正文下载 | 备注 |
|---|---|---|---|---|---|
| 默认免费源成功 | motley_fool | fetched | 2（listing + 正文） | 1 | 请求不带旧字段 |
| 显式关闭免费源 | motley_fool | unavailable / provider_disabled | 0 | 0 | `--no-motley-fool` |
| 付费源缺设置 | fmp | unavailable / provider_credentials_missing | 0 | 0 | 无 `FMP_API_KEY` |
| 显式零请求额度 | motley_fool | limit_exceeded / request_limit | 0 | 0 | `--max-requests 0`，exit 3 |
| 命中本地原件（免费源） | motley_fool | legacy_unverified | 1（listing） | 0 | 原件字节与 mtime 不变 |
| 命中本地原件（付费源） | fmp | legacy_unverified | 0 | 0 | 付费源无 listing，零请求零凭证 |
| 只读能力描述 | motley_fool | described | 0 | 0 | `--capabilities` 零 HTTP |

## 关键判断

1. **免费源默认可用不是新权限，是去掉一层重复许可**：旧版里「请求带 true」与「默认关闭」互相矛盾，
   任何真实调用都只能拿到 `provider_disabled`。新版把决定权收敛到一处解析（命令行 / 环境 / 固定值 / 配置 / 默认）。
2. **旧调用方不受损**：带旧字段的请求走同一条路径，字段值不参与任何判定；
   `transcript_fool.validate_candidate_fetch_request` 也必须放行旧字段，否则旧候选请求会被误拒。
3. **零残留里仍有 `not_authorized`**：`src/earnings_transcripts/observability/transcript_feedback_contract.py`
   的历史观察词表保留该词。删掉它会改变**改动前**写下的记录的解释：
   `cli/feedback_cli.py:185` 用 `STATUS_VOCABULARY` 判断历史记录的任务结论，
   去掉该词后旧的 `not_authorized` 记录会从「failed」变成「unconfirmed」。
   `runtime/transcript_batch_policy.py` 的实时分类已删除该词（ET 运行时不再产出它），
   实时路径与历史路径就此分开。这是有意保留的残余，交总控决定是否按「零残留」口径继续清理。
4. **worker 信封的闭集合键检查已放松**：已知键必须存在且为布尔，未知键忽略；
   否则父进程新增一个键就会让整次检索以 `invalid_provider_settings` 失败。
5. **显式零请求额度**：旧版只有用法错误（exit 2）；新版接受 `--max-requests 0`，
   在预算层具名为 `request_limit`（exit 3），仍然零请求——比旧版更保守，不会放宽任何额度。

## 全量用例抓出的两个真问题（首跑 18 failed / 948 passed）

1. **worker list 通道的 TypeError（真回归）**：`list_transcript_candidates` 删除了
   `download_authorized` 形参，但仓库内三处 list 载荷构造器（`tests/test_retrieval_runtime.py`、
   `tests/test_worker_result_budget_contract.py`、`tests/test_request_response_budget.py`）
   仍带旧字段；worker `_dispatch` 用 `**payload` 展开即 TypeError，一个批次用例随之连锁失败。
   修复：清理三处载荷（list 是内部通道，不设静默兼容；wire 层的 fetch 旧字段容忍不受影响）。
2. **解析优先级错误（真 bug）**：首版把配置文件放在组合应用固定值之上，
   而仓库 `config.yaml` 新增 `providers.motley_fool.enabled: true` 后，
   批次夹具显式固定 `motley_fool_enabled=False` 的「显式关闭」场景全被配置覆盖回开启。
   修复后优先级为 **命令行 > 环境 > 组合应用固定值 > 配置 > 默认**：
   公开命令不传固定值（行为与文档一致），组合应用钉死的可用性不被用户的配置文件翻转。
   新增 `test_a_pinned_instance_owns_its_availability_over_the_configuration`。
3. **`test_usage_validation_exits_2` 未反转**：`--max-requests 0` 按新合同改为具名零额度（exit 3），
   该用例改为负数触发 exit 2。

## 环境注意（非本卡改动）

本机 worker 启动需导入 `requests` / `bs4`，实测 4–5 秒，个别时更久；
批次硬截止用例（`--max-seconds 6` 等）与 20 秒子进程翻译用例因此在此机对负载敏感：
同用例在基线上同样随负载翻转（首次基线跑 `test_two_document_batch…` FAILED、
`test_slow_stream…` 基线连续 3/3 FAILED；空闲时同用例通过）。
