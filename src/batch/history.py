"""任务历史记录。JSON Lines 格式，支持增量追加。

文件格式：每行一个 JSON 对象：
    {"file": "a.pdf", "status": "success", "model": "Claude Sonnet 4.5", ...}
    {"file": "b.pdf", "status": "failed", "error": "timeout", ...}
"""

import json
import os
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import List, Optional


@dataclass
class TaskRecord:
    """一条任务执行记录。"""

    file: str = ""
    prompt: str = ""
    model: str = ""
    status: str = "pending"  # pending | running | success | failed | skipped
    error: str = ""
    slot_id: int = -1
    response_length: int = 0
    response_preview: str = ""  # 前 300 字
    downloaded_files: List[str] = field(default_factory=list)
    duration_sec: float = 0.0
    started_at: str = ""
    finished_at: str = ""


class History:
    """管理一个 job 的历史记录。"""

    def __init__(self, output_dir: str):
        self._dir = Path(output_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._file = self._dir / "history.jsonl"

    def load(self) -> List[TaskRecord]:
        """加载所有历史记录。"""
        records = []
        if not self._file.exists():
            return records
        with open(self._file, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    data = json.loads(line)
                    records.append(TaskRecord(**data))
        return records

    def append(self, record: TaskRecord) -> None:
        """追加一条记录。"""
        with open(self._file, "a", encoding="utf-8") as f:
            f.write(json.dumps(asdict(record), ensure_ascii=False) + "\n")

    def completed_files(self) -> set:
        """返回已成功完成的文件集合。"""
        return {r.file for r in self.load() if r.status == "success"}

    def failed_files(self) -> set:
        """返回失败的文件集合（最新一次状态为 failed）。"""
        # 同一文件可能有多条记录（重试），取最后一条
        latest = {}
        for r in self.load():
            latest[r.file] = r
        return {f for f, r in latest.items() if r.status == "failed"}

    def summary(self) -> dict:
        """汇总统计。"""
        records = self.load()
        # 按文件去重，取最新状态
        latest = {}
        for r in records:
            latest[r.file] = r

        statuses = [r.status for r in latest.values()]
        return {
            "total": len(latest),
            "success": statuses.count("success"),
            "failed": statuses.count("failed"),
            "pending": statuses.count("pending"),
            "skipped": statuses.count("skipped"),
            "total_records": len(records),  # 含重试
        }

    def save_response(self, file_stem: str, text: str) -> str:
        """保存完整回复文本到文件，返回保存路径。"""
        responses_dir = self._dir / "responses"
        responses_dir.mkdir(exist_ok=True)
        # 用原文件名（去掉路径和扩展名）作为回复文件名
        safe_name = file_stem.replace("/", "_").replace("\\", "_")
        path = responses_dir / f"{safe_name}.md"
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return str(path)

    def save_response_to(self, output_dir: str, file_stem: str, text: str) -> str:
        """保存完整回复文本到指定目录，返回保存路径。

        与 save_response 的区别：save_response 始终存到 self._dir/responses/，
        本方法存到任意指定的 output_dir/responses/。
        """
        responses_dir = Path(output_dir) / "responses"
        responses_dir.mkdir(parents=True, exist_ok=True)
        safe_name = file_stem.replace("/", "_").replace("\\", "_")
        path = responses_dir / f"{safe_name}.md"
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return str(path)
