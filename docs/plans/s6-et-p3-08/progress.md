# S6 P3-08 实施与证据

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
