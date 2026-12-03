# ET FMP 多记录交接

ET 侧基线为 `c54d5d3`。已验生产版本 `18107d3e44e4a45c689e9cf540d78e480710abdd` 通过 PR #8 并入 `main@3d0a49973bfe2480c0936e8516c02be341dfb33d`。[合并记录](https://github.com/zhengcb81/earnings-transcripts/pull/8)

## 请求与回执

- `earnings-transcript-request/1` 原接口新增可选 `fmp_record_selection` 对象。空对象选择截止日内唯一的有效记录，`{"key":"fmp-record/1:<sha256>"}` 使用已知的记录键。旧请求不传此字段，沿用此前回执结构。
- `earnings-transcript-result/2` 继续通过 `--include-source-payload` 返回原始响应和 SHA。新请求在 `fetched` 时返回 `selected_record`，在真正歧义时返回 `candidate_records` 及同一份原始捕获。消费方可以留存后做本地选择，避免再次请求和付费。
- 描述对象包含 `key`、零起始 `index`、直接成员的 `pointer`（如 `/1/content`）、`call_date`、`observed_time`、`canonical_content_sha256`、`content_bytes`。记录键散列 UTF-8 紧凑 JSON 数组 `[ticker, year, quarter, observed_time, canonical_content_sha256]`。股票代码规范成大写，期次为整数；时间保留是否含偏移。详细见 [README](../../../README.md)。
- 股票、期次和日期检查前后一致。新接口把已明确证明不相关且格式完整的行仅保留为原始数组中的邻行。冲突的期次字段、无效日期、重复 JSON 键、响应中暴露凭据仍导致验真失败。电话会日用于排除之后才举行的电话会；公开日和历史可得性继续未知。

## CWP 接线

整份原件仍以响应字节 SHA 标识和去重。记录键用于独立选中视图，数组索引只在这份 SHA 下定位。冷读取用受信的选择重新验证股票、期次、电话会日期及选中原文摘要，直接从该记录的原文 `content` 字符串定位字节。相同原件下需要保留多条视图时，选择应存到 CWP 自己的来源视图记录，不依赖首次入库的一份本地副文件。旧单记录原文仍可直接读取。

## 定向复验

```text
python -B -m pytest -q tests/test_fmp_record_selection.py tests/test_transcript_api.py tests/test_feedback_observation.py tests/test_retrieval_cli_e2e.py tests/test_retrieval_runtime.py
python -B tests/generate_transcript_goldens.py --check
```

Windows 无窗隔离执行 156 项通过，旧接口的 10 份历史 golden 逐一匹配。CLI 工作者用离线传输，断言两种结果下都只读取一次、原字节及计量一致、无翻译处理，且工作者临时目录清理。总控对回修源码独立复验 16 项。远端 Windows、Linux 测试与覆盖验收全部通过。跨仓冷读仍由 CWP 接线后验收。[远端验收](https://github.com/zhengcb81/earnings-transcripts/actions/runs/47019915865)
