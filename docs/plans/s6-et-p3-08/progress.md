# S6 P3-08 实施与证据

两条红例来自无窗真实进程，走同一 `reader.py --port 0 --no-browser`。默认和自定义分隔符两例均返回 HTTP 200，正文却只剩最后一段。自定义例同时回落到文件名和 ticker。实际样本为隔离构造，原件字节复验一致。

两种分隔格式的无头旧文另外各复现一次误切。两条嵌入式分隔线之间有发言者与冒号，旧解析将其当文件头。按实际文件开头的结构识别后，两例原文本原样读取。原有解析和原件核验接口一起复验。

定向通过 87 项。两种格式的 JSON 和首页读回完整内容及原披露元数据。真正损坏的 UTF-8 原件保留 HTTP 500 和实际异常，新进程通过公开 `runtime-history` 按原 run/attempt 读回因果链，状态文件字节不变。补有无 provider 或翻译依赖的干净解释器测试。

本机证据在 `C:/Temp/s6a/et-p308-proof/`。定向 XML 为 `reader-original-red.xml`、`reader-unheaded-red.xml` 和 `reader-owner-final.xml`。项目已有静态棘轮零新增问题，Ruff 和新增 owner 的 Python 3.10 类型检查通过。全局技能副本和正式部署仍由原发布路径处理。
