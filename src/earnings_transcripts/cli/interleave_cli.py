#!/usr/bin/env python3
"""
从中英对照JSON生成夹排TXT：一段英文、一段中文交替显示
Usage:
  python3 make_interleaved.py              # 处理所有已有的bilingual JSON
  python3 make_interleaved.py --ticker MSFT # 只处理指定公司
"""

from ..storage.config import get_path, load_config
from ..storage.naming import FileNaming
from ..runtime.transcript_interleaving import make_interleaved as make_interleaved
from ..observability.runtime_logging import DiagnosticArgumentParser, EntryDiagnostics
from ..observability.transcript_feedback import observed_entry


@observed_entry("make_interleaved")
def main(argv=None, *, runtime: EntryDiagnostics):
    parser = DiagnosticArgumentParser(description="生成中英夹排TXT")
    parser.add_argument("--ticker", help="只处理指定股票")
    args = parser.parse_args(argv)

    runtime.begin("config-load")
    cfg = load_config()
    fn = FileNaming(cfg)
    transcripts_dir = get_path(cfg, "transcripts_dir")

    runtime.stage = "input-selection"
    if args.ticker:
        bilingual_files = fn.find_bilingual_files(args.ticker.upper())
        dirs = sorted(set(f.parent for f in bilingual_files))
    else:
        dirs = sorted(d for d in transcripts_dir.iterdir() if d.is_dir())

    total = 0
    for d in dirs:
        jsons = sorted(d.glob(f"*{fn.bilingual_suffix}{fn.bilingual_ext}"))
        if not jsons:
            continue
        print(f"{d.name}: {len(jsons)} file(s)")
        for jf in jsons:
            out = make_interleaved(cfg, jf, runtime=runtime)
            if out:
                print(f"  \u2713 {out.name} ({out.stat().st_size:,} bytes)")
                total += 1

    print(f"\n生成完成: {total} 个中英夹排TXT")


if __name__ == "__main__":
    raise SystemExit(main())
