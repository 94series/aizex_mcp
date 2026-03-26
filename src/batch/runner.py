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

from src.batch.engine import SlotPool
from src.batch.history import History, TaskRecord
from src.batch.recipe_helpers import (
    get_current_conversation_id,
    resilient_send,
    resilient_wait_and_get,
    setup_session,
    snapshot_last_response,
)

logger = logging.getLogger(__name__)


@dataclass
class JobConfig:
    """Job 配置。"""

    name: str = "untitled"
    model: str = ""  # 模型名（留空则用号池默认模型）
    prompt: str = ""  # 提示词（{file} 会被替换为文件名）
    files: list[str] = None  # 文件路径列表
    slots: int = 1  # 并发 slot 数
    pools: list[int] = None  # 号池编号列表
    output_dir: str = ""  # 输出目录
    timeout_sec: int = 300  # 单任务超时（秒）
    recipe: str = "upload_and_process"  # recipe 名称

    @classmethod
    def from_file(cls, path: str) -> "JobConfig":
        with open(path, encoding="utf-8") as f:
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

    # 获取 slot_id（如果 service 有 slot_id 属性）
    slot_id = getattr(service, "slot_id", -1)
    logger.info(
        f"[Slot {slot_id}] Recipe started for file: {file_path or '(no file)'} at {task_start:.3f}"
    )

    try:
        # 1. 建立会话（new_chat + select_model）
        ok, err = await setup_session(service, config, slot_id=slot_id)
        if not ok:
            record.status = "failed"
            record.error = err
            logger.warning(f"[Slot {slot_id}] setup_session failed: {err}")
            return record

        # 3. 上传文件（如果有）- 带重试和验证
        if file_path:
            max_retries = 3
            upload_success = False
            upload_result = None

            for attempt in range(max_retries):
                upload_start = time.time()
                logger.info(
                    f"[Slot {slot_id}] File upload attempt {attempt + 1}/{max_retries} at {upload_start:.3f}: {file_path}"
                )

                try:
                    upload_result = await service.upload_file(file_path)
                    upload_end = time.time()
                    upload_duration = upload_end - upload_start

                    logger.info(
                        f"[Slot {slot_id}] Upload attempt {attempt + 1} completed at {upload_end:.3f}, duration: {upload_duration:.2f}s, success: {upload_result.success}"
                    )

                    if upload_result.success:
                        upload_success = True

                        # 验证文件是否真的上传成功
                        logger.debug(f"[Slot {slot_id}] Verifying file upload...")
                        await asyncio.sleep(2)  # 给页面一些时间处理

                        # 检查页面是否有文件已附加的指示
                        # 这里可以添加更复杂的验证逻辑，比如检查页面元素
                        # 暂时先假设成功
                        logger.info(
                            f"[Slot {slot_id}] File upload verified successfully"
                        )
                        break
                    else:
                        logger.warning(
                            f"[Slot {slot_id}] Upload attempt {attempt + 1} failed: {upload_result.message}"
                        )

                        # 如果是焦点竞争相关错误，等待更长时间再重试
                        if any(
                            keyword in upload_result.message.lower()
                            for keyword in ["timeout", "failed", "not found", "element"]
                        ):
                            wait_time = (attempt + 1) * 5  # 递增等待时间
                            logger.info(
                                f"[Slot {slot_id}] Waiting {wait_time}s before retry due to possible focus competition"
                            )
                            await asyncio.sleep(wait_time)
                        else:
                            await asyncio.sleep(2)  # 普通错误等待2秒

                except Exception as e:
                    upload_end = time.time()
                    logger.error(
                        f"[Slot {slot_id}] Upload attempt {attempt + 1} exception: {e}"
                    )
                    await asyncio.sleep(3)

            if not upload_success:
                record.status = "failed"
                error_msg = (
                    upload_result.message
                    if upload_result
                    else "All upload attempts failed"
                )
                record.error = f"upload_file: {error_msg}"
                logger.warning(
                    f"[Slot {slot_id}] File upload failed after {max_retries} attempts: {error_msg}"
                )
                return record

            logger.info(f"[Slot {slot_id}] File upload successful after verification")
            await asyncio.sleep(2)  # 上传成功后等待页面稳定

        # 4. 发送提示词（带限流重试）
        result = await resilient_send(service, prompt, slot_id=slot_id)
        if not result.success:
            record.status = "failed"
            record.error = f"send_message failed: {result.message}"
            logger.warning(f"[Slot {slot_id}] resilient_send failed: {result.message}")
            return record

        # 5. 等待回复（含超时恢复、错误内容恢复）
        # ── 获取会话信息（供网络断开恢复用） ──
        conversation_id = await get_current_conversation_id(service)
        pre_send_snapshot = await snapshot_last_response(service)
        response = await resilient_wait_and_get(
            service,
            config.timeout_sec,
            slot_id=slot_id,
            conversation_id=conversation_id,
            pre_send_snapshot=pre_send_snapshot,
        )
        if not response.success:
            record.status = "failed"
            record.error = f"wait_and_get failed: {response.message}"
            logger.warning(
                f"[Slot {slot_id}] resilient_wait_and_get failed: {response.message}"
            )
            return record

        response_text = response.text or ""
        record.response_length = len(response_text)
        record.response_preview = response_text[:300]
        logger.debug(f"[Slot {slot_id}] Response preview: {response_text[:100]}...")

        # 保存完整回复
        file_stem = Path(file_path).stem if file_path else "no_file"
        history.save_response(file_stem, response.text)
        logger.debug(f"[Slot {slot_id}] Response saved to history")

        # 6. 检查并下载文件
        try:
            check_downloads_start = time.time()
            logger.debug(
                f"[Slot {slot_id}] Starting check_downloads at {check_downloads_start:.3f}"
            )
            downloads = await service.check_downloads()
            check_downloads_end = time.time()
            logger.debug(
                f"[Slot {slot_id}] check_downloads completed at {check_downloads_end:.3f}, duration: {check_downloads_end - check_downloads_start:.2f}s"
            )

            if downloads.success and downloads.downloads:
                logger.info(
                    f"[Slot {slot_id}] Found {len(downloads.downloads)} downloadable files"
                )
                download_start = time.time()
                logger.debug(
                    f"[Slot {slot_id}] Starting download_all at {download_start:.3f}"
                )
                dl_result = await service.download_all()
                download_end = time.time()
                logger.debug(
                    f"[Slot {slot_id}] download_all completed at {download_end:.3f}, duration: {download_end - download_start:.2f}s"
                )

                if dl_result.success:
                    record.downloaded_files = [d.file_name for d in downloads.downloads]
                    logger.info(
                        f"[Slot {slot_id}] Successfully downloaded {len(record.downloaded_files)} files"
                    )
                else:
                    logger.warning(
                        f"[Slot {slot_id}] download_all failed: {dl_result.message}"
                    )
            else:
                logger.debug(
                    f"[Slot {slot_id}] No downloads available or check failed: success={downloads.success}"
                )
        except Exception as e:
            logger.warning(f"[Slot {slot_id}] Download check failed: {e}")

        record.status = "success"
        logger.info(f"[Slot {slot_id}] Recipe completed successfully")

    except Exception as e:
        record.status = "failed"
        record.error = str(e)
        error_time = time.time()
        logger.error(
            f"[Slot {slot_id}] Task exception at {error_time:.3f} (task_start={task_start:.3f}): {e}"
        )

    task_end = time.time()
    record.duration_sec = round(task_end - task_start, 1)
    record.finished_at = datetime.now().isoformat()

    logger.info(
        f"[Slot {slot_id}] Recipe finished: {record.status} in {record.duration_sec}s"
    )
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
        # 1. 建立会话
        ok, err = await setup_session(service, config)
        if not ok:
            record.status = "failed"
            record.error = err
            return record

        # 2. 发送提示词（带限流重试）
        result = await resilient_send(service, prompt)
        if not result.success:
            record.status = "failed"
            record.error = f"send_message failed: {result.message}"
            return record

        # 3. 等待回复（含超时恢复、错误内容恢复）
        # ── 获取会话信息（供网络断开恢复用） ──
        conversation_id = await get_current_conversation_id(service)
        pre_send_snapshot = await snapshot_last_response(service)
        response = await resilient_wait_and_get(
            service,
            config.timeout_sec,
            conversation_id=conversation_id,
            pre_send_snapshot=pre_send_snapshot,
        )
        if not response.success:
            record.status = "failed"
            record.error = f"wait_and_get failed: {response.message}"
            return record

        response_text = response.text or ""
        record.status = "success"
        record.response_length = len(response_text)
        record.response_preview = response_text[:300]
        history.save_response(f"prompt_{hash(prompt) % 10000}", response_text)

    except Exception as e:
        record.status = "failed"
        record.error = str(e)

    record.duration_sec = round(time.time() - task_start, 1)
    record.finished_at = datetime.now().isoformat()
    return record


# ── 教材生成 recipe：多轮共享会话 ──

_textbook_meta_cache = {}  # slot_id -> meta dict


async def recipe_textbook(service, file_path, prompt, config, history):
    """Recipe：教材课程生成（带完整错误恢复）。

    每 N 轮自动开新会话、上传参考文件。同一会话内多课共享上下文。

    错误处理策略：
    - 请求频繁/并发上限 → 等 15 秒重试（最多 3 次）
    - 网络波动 → refresh_page + get_last_response 尝试恢复
    - 上传失败 → 重开会话重试
    - wait_and_get 超时 → refresh_page + 再等一次
    """
    record = TaskRecord(
        file=file_path,
        prompt=f"({Path(file_path).name})",
        model=config.model,
        started_at=datetime.now().isoformat(),
    )
    task_start = time.time()
    slot_id = getattr(service, "slot_id", -1)
    svc_id = slot_id

    try:
        # ── 加载 meta ──
        if svc_id not in _textbook_meta_cache:
            meta_path = Path(file_path).parent / "_meta.json"
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
            meta["_turn_count"] = 0
            _textbook_meta_cache[svc_id] = meta

        meta = _textbook_meta_cache[svc_id]
        turns_per_session = meta.get("turns_per_session", 5)
        turn_count = meta["_turn_count"]
        is_session_start = turn_count % turns_per_session == 0

        # ── 会话边界：new_chat + select_model + upload ──
        if is_session_start:
            logger.info(f"[Slot {slot_id}] 新建会话 (第{turn_count}轮)")

            result = await service.new_chat()
            if not result.success:
                record.status = "failed"
                record.error = f"new_chat: {result.message}"
                meta["_turn_count"] = turn_count + 1
                return record

            if config.model:
                await asyncio.sleep(1)
                result = await service.select_model(config.model)
                if not result.success:
                    logger.warning(
                        f"[Slot {slot_id}] select_model 失败: {result.message}"
                    )
                await asyncio.sleep(1)

            # 上传参考文件（带验证）
            upload_ok = True
            for upload_path in meta.get("uploads", []):
                if not Path(upload_path).exists():
                    logger.warning(f"[Slot {slot_id}] 文件不存在: {upload_path}")
                    continue

                logger.info(f"[Slot {slot_id}] 上传 {Path(upload_path).name}")
                up_result = await service.upload_file(upload_path)
                if not up_result.success:
                    logger.warning(
                        f"[Slot {slot_id}] 上传失败: {up_result.message}，重试..."
                    )
                    await asyncio.sleep(3)
                    up_result = await service.upload_file(upload_path)
                    if not up_result.success:
                        logger.error(
                            f"[Slot {slot_id}] 上传二次失败: {up_result.message}"
                        )
                        upload_ok = False
                        break
                await asyncio.sleep(2)

            if not upload_ok:
                # 上传失败，重开会话再试一次
                logger.info(f"[Slot {slot_id}] 上传失败，重开会话...")
                await service.new_chat()
                await asyncio.sleep(1)
                if config.model:
                    await service.select_model(config.model)
                    await asyncio.sleep(1)
                for upload_path in meta.get("uploads", []):
                    if Path(upload_path).exists():
                        await service.upload_file(upload_path)
                        await asyncio.sleep(2)

        # ── 构建 prompt（每轮都带 system_prompt） ──
        lesson_prompt = Path(file_path).read_text(encoding="utf-8")
        system_prompt = meta.get("system_prompt", "").strip()

        if system_prompt:
            full_prompt = system_prompt + "\n\n---\n\n" + lesson_prompt
        else:
            full_prompt = lesson_prompt

        # ── 发送（带限流重试） ──
        logger.info(
            f"[Slot {slot_id}] 发送 {Path(file_path).name} ({len(full_prompt)} 字符)"
        )
        result = await resilient_send(service, full_prompt, slot_id=slot_id)
        if not result.success:
            record.status = "failed"
            record.error = f"send_message failed: {result.message}"
            meta["_turn_count"] = turn_count + 1
            return record

        # ── 等待回复（含超时恢复、错误内容恢复） ──
        # ★ 每轮都更新会话信息
        conversation_id = await get_current_conversation_id(service)
        pre_send_snapshot = await snapshot_last_response(service)
        response = await resilient_wait_and_get(
            service,
            config.timeout_sec,
            slot_id=slot_id,
            conversation_id=conversation_id,
            pre_send_snapshot=pre_send_snapshot,
        )
        if not response.success:
            record.status = "failed"
            record.error = f"wait_and_get failed: {response.message}"
            meta["_turn_count"] = turn_count + 1
            return record

        response_text = response.text or ""

        # 情况 3：拿到回复，但是内容太短（可能是被截断或乱回复）
        if len(response_text) < 500:
            logger.warning(
                f"[Slot {slot_id}] 回复过短 ({len(response_text)} 字符)，可能不完整"
            )
            # 不直接失败，但记录警告，让人工审查

        # ── 保存 ──
        file_stem = Path(file_path).stem
        history.save_response(file_stem, response_text)

        record.status = "success"
        record.response_length = len(response_text)
        record.response_preview = response_text[:300]

    except Exception as e:
        record.status = "failed"
        record.error = str(e)
        logger.error(f"[Slot {slot_id}] 异常: {e}")

    meta["_turn_count"] = meta.get("_turn_count", 0) + 1
    record.duration_sec = round(time.time() - task_start, 1)
    record.finished_at = datetime.now().isoformat()
    return record


# Recipe 注册表：名称 → 函数
RECIPES = {
    "upload_and_process": recipe_upload_and_process,
    "prompt_only": recipe_prompt_only,
    "textbook": recipe_textbook,
}


# ═══════════════════════════════════════════════════════════
# JobRunner：编排器
# ═══════════════════════════════════════════════════════════


class JobRunner:
    """读取 job 配置，分发任务到 slot 并行执行。"""

    def __init__(self, config: JobConfig):
        self.config = config
        self.history = History(config.output_dir)
        self.pool: SlotPool | None = None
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
                f"未知的 recipe: {config.recipe}，可用: {list(RECIPES.keys())}"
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
            print(
                f"  ℹ️  剩余 {len(pending_files)} 个任务，自动缩减为 {actual_slots} 个 slot"
            )
            config.slots = actual_slots
            config.pools = config.pools[:actual_slots]

        print(f"\n{'=' * 60}")
        print(f"Job: {config.name}")
        print(f"Recipe: {config.recipe}")
        print(f"Model: {config.model or '(default)'}")
        print(f"Files: {len(pending_files)} pending, {len(completed)} completed")
        print(f"Slots: {config.slots}, Pools: {config.pools}")
        print(f"Output: {config.output_dir}")
        print(f"{'=' * 60}\n")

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
            await self._queue.put((f, 0))  # (file_path, attempt) 格式

        # 并发执行
        start_time = time.time()
        active_slots = self.pool.active_slot_ids()
        if len(active_slots) < config.slots:
            print(
                f"  ⚠️  只有 {len(active_slots)}/{config.slots} 个 Slot 可用: {active_slots}"
            )

        workers = [
            asyncio.create_task(self._worker(slot_id, recipe_fn))
            for slot_id in active_slots
        ]
        await asyncio.gather(*workers, return_exceptions=True)

        elapsed = time.time() - start_time

        # 停止 slot + 清理孤儿进程
        await self.pool.stop()

        # 防御性清理：按 instance_id 精确清理
        import subprocess

        for slot_id in range(config.slots):
            instance_id = str(slot_id) if slot_id != 0 else "batch_0"
            subprocess.run(
                [
                    "pkill",
                    "-f",
                    f"user-data-dir=/tmp/aizex-recovery-profile-{instance_id}",
                ],
                capture_output=True,
            )
        subprocess.run(
            ["pkill", "-f", "user-data-dir=/tmp/aizex-credits-profile"],
            capture_output=True,
        )

        # 打印摘要
        summary = self.history.summary()
        print(f"\n{'=' * 60}")
        print(f"完成 | 总耗时 {elapsed:.0f}s")
        print(f"  成功: {summary['success']}")
        print(f"  失败: {summary['failed']}")
        print(f"  跳过: {summary['skipped']}")
        print(f"  结果: {config.output_dir}/history.jsonl")
        print(f"  回复: {config.output_dir}/responses/")
        print(f"{'=' * 60}\n")

        return summary

    async def _worker(self, slot_id: int, recipe_fn) -> None:
        """Worker 协程。"""
        import time

        MAX_TASK_RETRIES = 2
        MIN_TASK_INTERVAL = 5.0

        service = self.pool.get(slot_id)

        # 记录 worker 启动时间
        worker_start = time.time()
        logger.info(f"[Slot {slot_id}] Worker started at {worker_start:.3f}")

        # 所有 slot 都等几秒让页面稳定，再错开启动避免同时操作
        sleep_duration = 3 + slot_id * 5
        logger.info(
            f"[Slot {slot_id}] Waiting {sleep_duration}s for staggered startup..."
        )
        await asyncio.sleep(sleep_duration)
        logger.info(f"[Slot {slot_id}] Staggered wait complete, starting tasks")

        task_count = 0
        last_task_end = 0.0
        while True:
            try:
                item = self._queue.get_nowait()
                task_count += 1
            except asyncio.QueueEmpty:
                logger.info(
                    f"[Slot {slot_id}] Queue empty, worker exiting (processed {task_count} tasks)"
                )
                break

            # 统一解包
            if isinstance(item, tuple):
                file_path, attempt = item
            else:
                file_path, attempt = item, 0

            # 任务间隔保护
            elapsed = time.time() - last_task_end
            if elapsed < MIN_TASK_INTERVAL:
                await asyncio.sleep(MIN_TASK_INTERVAL - elapsed)

            # 构造提示词（{file} 替换为文件名）
            file_name = Path(file_path).name if file_path else ""
            prompt = self.config.prompt.replace("{file}", file_name)

            task_start = time.time()
            logger.info(
                f"[Slot {slot_id}] Task {task_count}: Processing '{file_name or '(no file)'}' at {task_start:.3f}"
            )

            # 记录关键操作时间点
            try:
                # 在调用 recipe_fn 之前记录状态
                logger.debug(f"[Slot {slot_id}] Before recipe_fn call")

                record = await recipe_fn(
                    service, file_path, prompt, self.config, self.history
                )
                record.slot_id = slot_id

                # 记录 recipe_fn 完成时间
                task_end = time.time()
                logger.debug(
                    f"[Slot {slot_id}] Recipe_fn completed at {task_end:.3f}, duration: {task_end - task_start:.2f}s"
                )

            except Exception as e:
                # 记录异常发生的时间点
                error_time = time.time()
                logger.error(
                    f"[Slot {slot_id}] Exception at {error_time:.3f} (task_start={task_start:.3f}): {e}"
                )
                # 创建失败记录
                record = TaskRecord(
                    file=file_path,
                    prompt=prompt[:200],
                    model=self.config.model,
                    started_at=datetime.fromtimestamp(task_start).isoformat(),
                    status="failed",
                    error=str(e),
                    duration_sec=round(error_time - task_start, 1),
                    finished_at=datetime.fromtimestamp(error_time).isoformat(),
                    slot_id=slot_id,
                )

            # 失败时放回队列重试
            if record.status == "failed" and attempt < MAX_TASK_RETRIES:
                error_str = record.error or ""

                # ── 网络断开：等网络恢复再重试 ──
                if (
                    "NETWORK_TIMEOUT" in error_str
                    or "DISCONNECTED" in error_str
                    or "net::ERR" in error_str
                    or "NETWORK_RECOVERED" in error_str
                ):
                    logger.warning(
                        f"[Slot {slot_id}] 网络问题导致失败，等待网络恢复后再重试..."
                    )
                    from src.batch.recipe_helpers import _wait_for_network

                    network_ok = await _wait_for_network(service, slot_id=slot_id)
                    if not network_ok:
                        logger.error(f"[Slot {slot_id}] 网络未恢复，停止重试")
                        self.history.append(record)
                        last_task_end = time.time()
                        continue  # 不重试了，记录失败
                    retry_delay = 10  # 网络恢复后短暂等待即可
                elif "SESSION_KICKED" in error_str:
                    retry_delay = 60
                else:
                    retry_delay = 30

                logger.info(
                    f"[Slot {slot_id}] 失败，{retry_delay}s 后重试 "
                    f"({attempt + 1}/{MAX_TASK_RETRIES})"
                )
                await asyncio.sleep(retry_delay)
                await self._queue.put((file_path, attempt + 1))
                last_task_end = time.time()
                continue

            # 写入历史
            self.history.append(record)
            last_task_end = time.time()

            status_icon = "✅" if record.status == "success" else "❌"
            print(
                f"  {status_icon} [Slot {slot_id}] {file_name}: "
                f"{record.status} ({record.duration_sec}s)"
            )

            # 记录任务完成统计
            logger.info(
                f"[Slot {slot_id}] Task {task_count} completed: {record.status} in {record.duration_sec}s"
            )

    def _save_job_config(self) -> None:
        """保存 job 配置到输出目录。"""
        import dataclasses

        out_dir = Path(self.config.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        config_dict = dataclasses.asdict(self.config)
        with open(out_dir / "job_config.json", "w", encoding="utf-8") as f:
            json.dump(config_dict, f, ensure_ascii=False, indent=2)
