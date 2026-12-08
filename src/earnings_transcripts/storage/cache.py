"""JSON 文件缓存。"""

from __future__ import annotations

import json
from pathlib import Path

from .atomic_io import atomic_write_text as atomic_write_text


class JsonCache:
    """JSON 文件缓存。"""

    def __init__(self, path: Path):
        self.path = path
        self._data = {}
        if path.exists():
            try:
                self._data = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self._data = {}

    def get(self, key: str, default=None):
        """获取缓存值，不存在返回 default。"""
        return self._data.get(key, default)

    def set(self, key: str, value):
        """设置缓存值（仅内存，需调用 save 持久化）。"""
        self._data[key] = value

    def __contains__(self, key: str):
        return key in self._data

    def __getitem__(self, key: str):
        return self._data[key]

    def merge_disk(self) -> None:
        """并入磁盘上并发写入的条目；本进程已有的键优先。"""
        try:
            on_disk = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return
        if isinstance(on_disk, dict):
            for key, value in on_disk.items():
                self._data.setdefault(key, value)

    def save(self):
        """将缓存数据原子写入 JSON 文件，并先并入磁盘上别人刚写的条目。

        ET-G06: 缓存是多个入口共享的一个目标文件。并入避免用过期快照覆盖
        别人的新翻译；原子替换避免读者读到半截 JSON 后把整份缓存覆盖成空。
        """
        self.merge_disk()
        atomic_write_text(
            self.path, json.dumps(self._data, ensure_ascii=False, indent=1)
        )

    def __len__(self):
        return len(self._data)
