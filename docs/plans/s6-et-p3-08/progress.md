# S6 P3-08 实施与证据

## 2026-12-04 ET-G01 / ET-G02 独立接收

- 作者冻结版 `5176ae5bac774cbb8d2116e524d5fbcceb20fffa` 的 [GitHub 旧批次](https://github.com/zhengcb81/earnings-transcripts/actions/runs/47230980178) 在 Ubuntu、Windows 六分片和覆盖汇总均成功。同版保留为原候选证据。正式主线 `39098623303eca930be0137638a928ad9f307039` 的新增内容仅为 CI 调度与 PWF，六分片的执行命令、环境和覆盖汇总保持一致。
- 接收独审核对了旧请求的兼容性、配置优先级、费用和请求计数归属、零下载命令、本地原件复用与原语言合同。复现了一处装配遗漏：`transcript-tool` 的配置关闭未进入能力描述和执行。先在公开命令用原离线矩阵复现红例，再调用 ET 既有配置装载器统一该路径。使用 `ET_CONFIG_PATH` 验证能力和实际 fetch 决定一致且请求计数为零。历史状态词保留供旧回执冷读。
- 接收定向命令 `python -m pytest -q tests/test_et_intent_cli_matrix.py tests/test_launch_capability_contract.py`，Windows 29 项通过。前轮定向检查中，其他 107 个设置、费用、真实进程协议与边界案例通过。保存正式候选后，全量仅由发布工作流执行一轮。合成原文和传输夹具在独立临时目录，未使用凭据、生产原件或外部请求。
- `08100f7` 的[普通 PR 检查](https://github.com/zhengcb81/earnings-transcripts/actions/runs/47442988381)和[正式批次](https://github.com/zhengcb81/earnings-transcripts/actions/runs/47443533535)在两个平台上发现同一根因。为了兼容必需配置的提示，装载器对真实文件失败另造了一个 `FileNotFoundError`。F4 冷读出现两层记录，源码检查同样指出该包装。共同修复是保留真实原异常，把提示格式交给已有 CLI 映射；可选配置缺失继续复用默认值。保留原断言，Windows 缺配置的 audit、scraper 原作业冷读和公开工具矩阵合计 32 项通过，`python -m quality.source_checks` 无新增问题。失败版及其收据不计为正式通过。
- 本轮只改 ET 项目。FF 可复用请求在 `tests/fixtures/et_intent/`。正式发布以 [PR #9](https://github.com/zhengcb81/earnings-transcripts/pull/9) 验收记录为准。
- 冻结候选 `605604a864db23a584015146bcd21f7e21f4f0cb` 的[正式批次](https://github.com/zhengcb81/earnings-transcripts/actions/runs/47444466479)全部通过。Windows 与 Ubuntu 各 968 项，六个分片、覆盖汇总和发布收据成功，覆盖报告 `issues=[]`。输入指纹 `3eb96f4da9d594eba9a8a0c141b489d916cf481497fd2c1113b2b7573738cdad`。总控复核后按已验 head 合并 [PR #9](https://github.com/zhengcb81/earnings-transcripts/pull/9)，主线 `138c394d576fc2c52576fcd0a79a752aad2ea4ea` 与受测树无差异。本轮生成的 pytest 临时目录已清理。发布回执属于 PWF 更新，沿用同一受测输入与成功批次。

## 2026-12-02　ET-G05 验收发布

正式 [PR #7](https://github.com/zhengcb81/earnings-transcripts/pull/7) 已合入 `main@fa245a0cf`。同版 [CI](https://github.com/zhengcb81/earnings-transcripts/actions/runs/46989898835) 七项全绿、定向 425 项，另有实体 wheel 七个公开入口正反例。合成测试临时根恢复。[ET-G05 交接](../s6-p3-08-et/review/p3-r08/et-g05/handoff.md)

两条红例来自无窗真实进程，走同一 `reader.py --port 0 --no-browser`。默认和自定义分隔符两例均返回 HTTP 200，正文却只剩最后一段。自定义例同时回落到文件名和 ticker。实际样本为隔离构造，原件字节复验一致。

两种分隔格式的无头旧文另外各复现一次误切。两条嵌入式分隔线之间有发言者与冒号，旧解析将其当文件头。按实际文件开头的结构识别后，两例原文本原样读取。原有解析和原件核验接口一起复验。

定向通过 87 项。两种格式的 JSON 和首页读回完整内容及原披露元数据。真正损坏的 UTF-8 原件保留 HTTP 500 和实际异常，新进程通过公开 `runtime-history` 按原 run/attempt 读回因果链，状态文件字节不变。补有无 provider 或翻译依赖的干净解释器测试。

本机证据在 `C:/Temp/s6a/et-p308-proof/`。定向 XML 为 `reader-original-red.xml`、`reader-unheaded-red.xml` 和 `reader-owner-final.xml`。项目已有静态棘轮零新增问题，Ruff 和新增 owner 的 Python 3.10 类型检查通过。全局技能副本和正式部署仍由原发布路径处理。


## Phase 3 正式安装首批

- RED：在 `9d16cf5c` 执行 `pip wheel --no-index --no-deps --no-build-isolation` 缺安装清单。
- GREEN：构建真实 wheel。SHA-256 为 `8a61693dd691d9ab72fc5cc5ba2e1bbadee6bff8d3a84def69539ea625c27dc0`。用公开 PyPI 依赖轮预置后在无全局 site-packages 的 venv 中离线安装，无 PYTHONPATH 的空工作目录按发布元数据运行六条 `--help`。真实 reader 两个 HTTP 路由返回原文，验证原字节不变，scraper dry-run 零写。真实安装包工具调用内部 worker，拒绝未授权的发现请求并成功输出零请求和零字节的原始收据。
- 已删除入口与 worker 中的冗余 Python 路径注入。预算开发夹具移到 `tests`，原调用的 F4 故障路径继续从独立目录执行。CI 安装项目的实际发布依赖，源码扫描包括新增包和资源目录。
- 本机 Windows 针对性离线 78 项通过。Ruff、实际生产 AST 原棘轮通过，扫描仍报告现有待清的入口与回放问题。验收证据在 `C:/Temp/s6a/et-p308-proof/installed-wheel-proof.json`、`packaging-native.xml`。


## Phase 3 供应商所有权拆分

- 首轮用独立解释器封锁公开 API、HTML 栈和批次入口。旧版没有可单独加载的 FMP 所有者，实测 RED。新版 FMP 可从同一守卫下加载。
- 原 `transcript_api.py` 1,416 行拆出 FMP 供应商、Motley Fool 的读取和地址核验、发现、候选抓取及共用预算/原字节回执。公开调用和原 schema 保留，原来仅为测试改写的时钟及解析 seam 更新到真正执行语句。分拆后的这些模块分别为 317、299、322、290、215 和 110 行。
- 复验 Windows 无窗定向 215 项。真实工作者预算、安全 URL、付费状态、原始字节和确定性离线回放等原断言继续执行。报告 `C:/Temp/s6a/et-p308-proof/provider-owners-native.xml`，Ruff 及现有全生产 AST 检查通过，零新违规、零环。


## Phase 3 反馈的判断、记录、投递和批次分离

- 用独立解释器封锁原混合模块、日志、SQLite、网络客户端和批次入口。旧版没有独立判断所有者；新版实际判断状态与原因冲突，以及不存在正文的情况，两条判断均在封锁条件下完成。
- 原 `transcript_feedback.py` 2,206 行拆成线词汇和身份、纯判断、脱敏证据、原子文件、记录、投递、事件发布、批次与 CLI 组合。最大文件 490 行，公开观测字段和持久日志内容不变。实际原子写测试直接命中原子文件所有者；固定时间复现改到实际生成时间的模块。
- 原生 Windows 完整离线运行 867 项通过，另两项是旧 S2 测试子进程还引用已经移到 tests 的夹具。修正这一处测试内引用后，原 S2 文件 13 项通过。没有删除用例或削减判断。完整同版仍随最终候选复跑。
- 新 wheel SHA-256 `3b29f83924038c41a3050e41e59185ee1b89a6687cce5df9eba6681c39240c2b`。洁净 venv 的已安装六入口、真实 reader HTTP、实际工作者零派发回执通过。Ruff 与实际生产扫描零新增、零环。证据在 `C:/Temp/s6a/et-p308-proof/feedback-owners-*`。

## Phase 3 批次期次、工作者、原件和运行记录

- 四次关口留证。新增纯期次用例在原包因所有者缺失而失败。总体重构初版的生产式批次测试另抓到日志同名递归，以及期次事件枚举遗漏。分别改为调用真实日志配置所有者和补记原有原因，保留真实退出码及原文处理。
- 将原 1,939 行抓取入口拆为纯期次与结果分类、预算监督、运行记录、原件及其回执、按需翻译、供应商工作流、批次执行和 CLI 参数编排，各文件 60–410 行。共享结果形状位于已有纯协议，纯期次层在封锁监督、CLI、HTTP、反馈及 HTML 后可单独运行。独立夹排实现供翻译与 CLI 共同使用，去掉了应用间相互导入。
- 原生 Windows 定向 73 项、全生产原因扫描回归 1 项通过。Ruff 与实际生产 AST 扫描通过，零新增违规、零环。证据在 C:/Temp/s6a/et-p308-proof/scraper-owners-* 和 scraper-period-reasons.xml。
- Windows 较大一轮达到测试宿主的 320 秒截止，无通过声明。首轮 Linux 发现 5 个测试宿主差异（外置反馈开关、未安装翻译测试依赖），以及上述生产原因词汇红例，完成修正后以隔离快照复验。

## Phase 3 应用入口、固定工作者和隔离包

- 先写测试。工作者旧请求可载入一个无害的测试库名称，旧 CLI 签名暴露私有注入，旧平铺安装缺少可独立加载的分层入口。新实现让请求 JSON 只表达任务、预算和纯数据。不兼容的实现选择在协议处拒绝，旧正常请求的空字段仍可读。应用在进程启动端绑定实际工作者，测试在自有工作区代入离线启动端口，供应商、预算、持久化和进程层继续执行真实代码。
- `TranscriptTool` 和 `BatchApplication` 显式组合调用端口。正式 `main` 都只接受 `argv`，模拟传输与操作回放归 `tests`。公开 `et-feedback` 与旧脚本路径共用一个反馈所有者。Windows 私有控制台复验发现旧路径需要显式传递 stdin、stdout、stderr，保持 F4 JSON 回执和原始错误可被冷读。
- 54 个运行模块落入六个实际职责包。旧源码命令路径接到同一实现，安装包仅包含 `earnings_transcripts` 和命令元数据，生产源码无 `sys.path.insert`、无测试导入。CI 按两平台和原分片运行，静态检查包含实际 src。两平台的单个分片增加一次测试目录外的已安装 `et-tool --capabilities` 冒烟。
- 原 AST 检查覆盖 74 文件、零环、零新增违规。最长运行源码 490 行。Windows 清洁 wheel 验收证据 `C:/Temp/s6a/et-p308-proof/namespaced-wheel-proof.json`，wheel SHA-256 为 `eff35f21b125c2ce383b2f444c4fed0b5b33895c0d32d202f66d52f7bbd58f85`。空目录运行七个真实安装入口，访问 reader 首页和 JSON，还读取实际工作者零请求、零字节收据与同一 run/attempt 冷读详情。测试原件字节一致。
- 之前发布线基础实现 `6594617e5952a6f032fa215d54aaf581df37fea4` 的 Linux 完整复验 870 项通过。当前新增应用与分层包的公开测试、原件、故障日志、精确双平台全量与独审分别绑定当前候选。

### 首轮全量差异与收口

- 生产代码候选为 047b02aaee49d5d70dd0c92b7384e0e312e8a16a。Linux 首轮 866 通过、7 失败，Windows 首轮 865 通过、8 失败。旧绑定指向三个已搬迁资源或模块。四个工作者零翻译断言发现测试装配本身同时导入了批次和翻译包。
- 请求装配和批次装配分开，保留工作者“不加载翻译”断言。真实 reader 模板的检查改为读包资源，原子失败测试命中实际写入层。Linux 原失败 7/7，Windows 原失败 8/8，证据分别为 final-fixture-linux-7.xml 和 final-fixture-windows-8.xml。
- Windows 首轮额外一例本地翻译回环子进程触到原 20 秒测试截止。原日志只有 config-load 启动记录，未见回环服务结果，单独复验通过。测试截止、断言和生产代码均未因这一例变化。
- Linux 以真实 console scripts 从无关空目录复验七入口、reader HTTP、原文不变和工作者同身份冷读。wheel SHA-256 为 12f29547fb1f076834ff64a4badf1cd19d71206448f345f3fb3c7553c88cafb1，收据 namespaced-wheel-linux-proof.json。两平台 wheel 的生产输入沿用同一已验树。

### 本机验收与交接

- 验收源码和测试提交 ff0c3b23f29c0fe85eea1e543e9fdc84a2feddf3。Windows 873/873、395.82 秒，Linux 873/873、214.28 秒，零失败、零错误、零跳过。首次 Windows 回环超时在保留原测试截止的完整复验中通过。
- 保留两份原执行清单。字节预算测试中 NVDA、MSFT 两个相同参数由 pytest 生成的名称不同，其余 ID 一致。
- 两套 JUnit、执行清单、真实本文和工作者的双平台 wheel 验收位于 C:/Temp/s6a/et-p308-proof。phase3-et-final-acceptance.json 绑定源码 SHA、两侧证据和测试临时目录清理。完整套件含真实本机 HTTP、失败冷读、进程硬停、孙进程回收和原件读取。
- 总控核验同版 GitHub Actions 六个测试分片和 coverage 全绿。候选交总控并线。[同版运行](https://github.com/zhengcb81/earnings-transcripts/actions/runs/46255475783)。
