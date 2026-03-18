"""JobRunner：读取 job 配置，分发任务到多个 slot 并行执行。

扩展方式：新增 recipe 函数，注册到 RECIPES 字典。
"""

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from src.batch.engine import SlotPool
from src.batch.history import History, TaskRecord

logger = logging.getLogger(__name__)


@dataclass
class JobConfig:
    """Job 配置。"""
    name: str = "untitled"
    model: str = ""                    # 模型名（留空则用号池默认模型）
    prompt: str = ""                   # 提示词（{file} 会被替换为文件名）
    files: List[str] = None            # 文件路径列表
    slots: int = 1                     # 并发 slot 数
    pools: List[int] = None            # 号池编号列表
    output_dir: str = ""               # 输出目录
    timeout_sec: int = 300             # 单任务超时（秒）
    recipe: str = "upload_and_process" # recipe 名称

    @classmethod
    def from_file(cls, path: str) -> "JobConfig":
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        config = cls()
        for key, value in data.items():
            if hasattr(config, key):
                setattr(config, key, value)
        # 默认值处理
        if config.files is None:
            config.files = []
        if config.pools is None:
            config.pools = list(range(config.slots))
        if not config.output_dir:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            config.output_dir = f"batch_output/{config.name}_{timestamp}"
        return config


# ═══════════════════════════════════════════════════════════
# Recipe 函数：每个工作流是一个独立函数
# 签名：async def xxx(service, file_path, prompt, config, history) -> TaskRecord
# 加新功能只需要在这里加函数，然后注册到 RECIPES 字典
# ═══════════════════════════════════════════════════════════

async def recipe_upload_and_process(service, file_path, prompt, config, history):
    """Recipe：上传文件 + 发送提示词 + 等待回复 + 下载附件。"""
    record = TaskRecord(
        file=file_path,
        prompt=prompt[:200],
        model=config.model,
        started_at=datetime.now().isoformat(),
    )
    task_start = time.time()

    try:
        # 1. 新建对话
        result = await service.new_chat()
        if not result.success:
            record.status = "failed"
            record.error = f"new_chat: {result.message}"
            return record

        # 2. 选模型
        if config.model:
            await asyncio.sleep(1)
            result = await service.select_model(config.model)
            if not result.success:
                record.status = "failed"
                record.error = f"select_model: {result.message}"
                return record
            await asyncio.sleep(1)

        # 3. 上传文件（如果有）
        if file_path:
            result = await service.upload_file(file_path)
            if not result.success:
                record.status = "failed"
                record.error = f"upload_file: {result.message}"
                return record
            await asyncio.sleep(2)

        # 4. 发送提示词
        result = await service.send_message(prompt)
        if not result.success:
            record.status = "failed"
            record.error = f"send_message: {result.message}"
            return record

        # 5. 等待回复
        response = await service.wait_and_get(timeout_sec=config.timeout_sec)

        if not response.success:
            record.status = "failed"
            record.error = f"wait_and_get: {response.message}"
            return record

        # 检测回复是否是错误提示（如"请求过于频繁"、session 被踢等）
        error_keywords = ["请求过于频繁", "重试", "登录态异常", "其他地方登录", "号池重进"]
        response_text = response.text or ""
        for keyword in error_keywords:
            if keyword in response_text and len(response_text) < 200:
                record.status = "failed"
                record.error = f"Error response detected: {response_text[:100]}"
                return record

        record.response_length = len(response_text)
        record.response_preview = response_text[:300]

        # 保存完整回复
        file_stem = Path(file_path).stem if file_path else "no_file"
        history.save_response(file_stem, response.text)

        # 6. 检查并下载文件
        try:
            downloads = await service.check_downloads()
            if downloads.success and downloads.downloads:
                dl_result = await service.download_all()
                if dl_result.success:
                    record.downloaded_files = [
                        d.file_name for d in downloads.downloads
                    ]
        except Exception as e:
            logger.warning(f"Download check failed: {e}")

        record.status = "success"

    except Exception as e:
        record.status = "failed"
        record.error = str(e)
        logger.error(f"Task exception: {e}")

    record.duration_sec = round(time.time() - task_start, 1)
    record.finished_at = datetime.now().isoformat()
    return record


async def recipe_prompt_only(service, file_path, prompt, config, history):
    """Recipe：只发送提示词（不上传文件）。用于批量提问。"""
    record = TaskRecord(
        file=file_path or "(no file)",
        prompt=prompt[:200],
        model=config.model,
        started_at=datetime.now().isoformat(),
    )
    task_start = time.time()

    try:
        result = await service.new_chat()
        if not result.success:
            record.status = "failed"
            record.error = f"new_chat: {result.message}"
            return record

        if config.model:
            await asyncio.sleep(1)
            await service.select_model(config.model)
            await asyncio.sleep(1)

        result = await service.send_message(prompt)
        if not result.success:
            record.status = "failed"
            record.error = f"send_message: {result.message}"
            return record

        response = await service.wait_and_get(timeout_sec=config.timeout_sec)
        if response.success:
            # 检测回复是否是错误提示（如"请求过于频繁"、session 被踢等）
            error_keywords = ["请求过于频繁", "重试", "登录态异常", "其他地方登录", "号池重进"]
            response_text = response.text or ""
            for keyword in error_keywords:
                if keyword in response_text and len(response_text) < 200:
                    record.status = "failed"
                    record.error = f"Error response detected: {response_text[:100]}"
                    return record
            
            # 没有检测到错误关键词
            record.status = "success"
            record.response_length = len(response_text)
            record.response_preview = response_text[:300]
            history.save_response(
                f"prompt_{hash(prompt) % 10000}", response_text
            )
        else:
            record.status = "failed"
            record.error = f"wait_and_get: {response.message}"

    except Exception as e:
        record.status = "failed"
        record.error = str(e)

    record.duration_sec = round(time.time() - task_start, 1)
    record.finished_at = datetime.now().isoformat()
    return record


# Recipe 注册表：名称 → 函数
RECIPES = {
    "upload_and_process": recipe_upload_and_process,
    "prompt_only": recipe_prompt_only,
}


# ═══════════════════════════════════════════════════════════
# JobRunner：编排器
# ═══════════════════════════════════════════════════════════

class JobRunner:
    """读取 job 配置，分发任务到 slot 并行执行。"""

    def __init__(self, config: JobConfig):
        self.config = config
        self.history = History(config.output_dir)
        self.pool: Optional[SlotPool] = None
        self._queue: asyncio.Queue = asyncio.Queue()

    async def run(self, resume: bool = False) -> dict:
        """执行 job。

        Args:
            resume: True 则跳过已成功的任务，重试失败的。
        """
        config = self.config
        recipe_fn = RECIPES.get(config.recipe)
        if not recipe_fn:
            raise ValueError(
                f"未知的 recipe: {config.recipe}，"
                f"可用: {list(RECIPES.keys())}"
            )

        # 确定待处理文件
        completed = self.history.completed_files() if resume else set()
        pending_files = [f for f in config.files if f not in completed]

        if not pending_files:
            print("没有待处理的任务。")
            return self.history.summary()

        # 如果剩余任务数少于 slot 数，自动缩减避免开多余浏览器
        actual_slots = min(config.slots, len(pending_files))
        if actual_slots < config.slots:
            print(f"  ℹ️  剩余 {len(pending_files)} 个任务，自动缩减为 {actual_slots} 个 slot")
            config.slots = actual_slots
            config.pools = config.pools[:actual_slots]

        print(f"\n{'='*60}")
        print(f"Job: {config.name}")
        print(f"Recipe: {config.recipe}")
        print(f"Model: {config.model or '(default)'}")
        print(f"Files: {len(pending_files)} pending, {len(completed)} completed")
        print(f"Slots: {config.slots}, Pools: {config.pools}")
        print(f"Output: {config.output_dir}")
        print(f"{'='*60}\n")

        # 保存 job 配置到输出目录（方便回溯）
        self._save_job_config()

        # 启动 slot pool
        self.pool = SlotPool(config.slots, config.pools)
        try:
            await self.pool.start()
        except Exception as e:
            print(f"❌ Slot 启动失败: {e}")
            return {"error": str(e)}

        # 入队
        for f in pending_files:
            await self._queue.put(f)

        # 并发执行
        start_time = time.time()
        workers = [
            asyncio.create_task(self._worker(slot_id, recipe_fn))
            for slot_id in range(config.slots)
        ]
        await asyncio.gather(*workers, return_exceptions=True)

        elapsed = time.time() - start_time

        # 停止 slot
        await self.pool.stop()

        # 打印摘要
        summary = self.history.summary()
        print(f"\n{'='*60}")
        print(f"完成 | 总耗时 {elapsed:.0f}s")
        print(f"  成功: {summary['success']}")
        print(f"  失败: {summary['failed']}")
        print(f"  跳过: {summary['skipped']}")
        print(f"  结果: {config.output_dir}/history.jsonl")
        print(f"  回复: {config.output_dir}/responses/")
        print(f"{'='*60}\n")

        return summary

    async def _worker(self, slot_id: int, recipe_fn) -> None:
        """Worker 协程。"""
        service = self.pool.get(slot_id)

        # 所有 slot 都等几秒让页面稳定，再错开启动避免同时操作
        await asyncio.sleep(3 + slot_id * 5)

        while True:
            try:
                file_path = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break

            # 构造提示词（{file} 替换为文件名）
            file_name = Path(file_path).name if file_path else ""
            prompt = self.config.prompt.replace("{file}", file_name)

            logger.info(
                f"[Slot {slot_id}] Processing: {file_name or '(no file)'}"
            )

            record = await recipe_fn(
                service, file_path, prompt, self.config, self.history
            )
            record.slot_id = slot_id

            # 写入历史
            self.history.append(record)

            status_icon = "✅" if record.status == "success" else "❌"
            print(
                f"  {status_icon} [Slot {slot_id}] {file_name}: "
                f"{record.status} ({record.duration_sec}s)"
            )

    def _save_job_config(self) -> None:
        """保存 job 配置到输出目录。"""
        import dataclasses
        out_dir = Path(self.config.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        config_dict = dataclasses.asdict(self.config)
        with open(out_dir / "job_config.json", "w", encoding="utf-8") as f:
            json.dump(config_dict, f, ensure_ascii=False, indent=2)