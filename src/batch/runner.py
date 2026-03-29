"""JobRunner：读取 job 配置，分发任务到多个 slot 并行执行。

扩展方式：新增 recipe 函数，注册到 RECIPES 字典。
"""

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from src.batch.credits import CreditMonitor
from src.batch.engine import SlotPool
from src.batch.history import History, TaskRecord
from src.batch.recipe_helpers import (
    get_current_conversation_id,
    resilient_send,
    resilient_wait_and_get,
    setup_session,
    snapshot_last_response,
)
from src.batch.templates.loader import resolve_template_prompt

logger = logging.getLogger(__name__)


@dataclass
class TaskItem:
    """单个批处理任务。每个任务可以有独立的 files/prompt/model/output_dir。"""

    files: List[str] = field(default_factory=list)
    prompt: str = ""
    model: str = ""
    output_dir: str = ""
    output_name: str = ""
    # ── 任务块：同文件多轮提问 ──
    sub_prompts: List[dict] = field(default_factory=list)
    # 每个 dict: {"prompt": str, "output_name": str}
    # 为空时表示普通单任务，非空时表示任务块

    @property
    def display_name(self) -> str:
        """用于日志显示和 history 记录的任务标识名。"""
        if self.output_name:
            return self.output_name
        if self.files:
            return Path(self.files[0]).stem
        return f"prompt_{hash(self.prompt) % 10000}"

    @property
    def primary_file(self) -> str:
        """第一个文件路径（兼容旧逻辑）。"""
        return self.files[0] if self.files else ""

    @property
    def file_count(self) -> int:
        """文件数量。"""
        return len(self.files)

    @property
    def is_block(self) -> bool:
        """是否是任务块（同文件多轮提问）。"""
        return len(self.sub_prompts) > 0

    @property
    def block_size(self) -> int:
        if self.sub_prompts:
            return 1 + len(self.sub_prompts)  # 主任务 + 子任务
        return 1


@dataclass
class JobConfig:
    """Job 配置。"""

    name: str = "untitled"
    model: str = ""
    prompt: str = ""
    files: list[str] = None
    slots: int = 1
    pools: list[int] = None
    output_dir: str = ""
    timeout_sec: int = 300
    recipe: str = "upload_and_process"
    # ── 阶段一新增 ──
    tasks: List[TaskItem] = field(default_factory=list)
    defaults: dict = field(default_factory=dict)
    # ── 阶段二新增（先占位，使用默认值，阶段二再实际使用） ──
    turns_per_session: int = 10
    max_uploads_per_session: int = 20
    # ── 阶段三新增（先占位） ──
    tasks_per_turn: int = 1

    @classmethod
    def from_file(cls, path: str) -> "JobConfig":
        """从 JSON 或 YAML 文件加载配置。支持新格式（tasks）和旧格式（files）。"""
        with open(path, encoding="utf-8") as f:
            content = f.read()

        # 根据扩展名判断格式
        if path.endswith((".yaml", ".yml")):
            try:
                import yaml
            except ImportError:
                raise ImportError("YAML 配置需要 pyyaml：pip install pyyaml")
            data = yaml.safe_load(content)
        else:
            data = json.loads(content)

        config = cls()

        # ── 解析基础字段（两种格式通用） ──
        for key in (
            "name",
            "model",
            "prompt",
            "files",
            "slots",
            "pools",
            "output_dir",
            "timeout_sec",
            "recipe",
        ):
            if key in data:
                setattr(config, key, data[key])

        # ── 默认值处理 ──
        if config.files is None:
            config.files = []
        if config.pools is None:
            config.pools = list(range(config.slots))
        if not config.output_dir:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            config.output_dir = f"batch_output/{config.name}_{timestamp}"
        config.output_dir = os.path.expanduser(config.output_dir)

        # ── 解析 defaults ──
        defaults = data.get("defaults", {})
        config.defaults = defaults

        # ── 解析会话/轮次控制参数（阶段二/三使用，先解析好） ──
        config.turns_per_session = int(
            defaults.get("turns_per_session", data.get("turns_per_session", 10))
        )
        config.max_uploads_per_session = int(
            defaults.get(
                "max_uploads_per_session", data.get("max_uploads_per_session", 20)
            )
        )
        config.tasks_per_turn = int(
            defaults.get("tasks_per_turn", data.get("tasks_per_turn", 1))
        )

        # ── 解析 prompt 模板 ──
        template_name = defaults.get("prompt_template", data.get("prompt_template", ""))
        template_vars = defaults.get("prompt_vars", data.get("prompt_vars", {}))
        if template_name and not defaults.get("prompt") and not config.prompt:
            try:
                config.prompt = resolve_template_prompt(template_name, template_vars)
                logger.info(f"使用模板 '{template_name}' 生成 prompt")
            except Exception as e:
                logger.warning(
                    f"模板 '{template_name}' 解析失败: {e}，请手动指定 prompt"
                )

        # ── 解析 tasks 模式（新格式） ──
        raw_tasks = data.get("tasks")

        if raw_tasks:
            # 确定各字段的默认值来源（defaults > config 顶层）
            default_prompt = defaults.get("prompt", config.prompt)
            default_model = defaults.get("model", config.model)
            default_output_dir = os.path.expanduser(
                defaults.get("output_dir", config.output_dir)
            )

            # 用 defaults 回填 config 顶层
            if not config.model and defaults.get("model"):
                config.model = defaults["model"]
            if not config.prompt and defaults.get("prompt"):
                config.prompt = defaults["prompt"]
            if defaults.get("output_dir"):
                config.output_dir = os.path.expanduser(defaults["output_dir"])

            tasks = []
            for t in raw_tasks:
                if isinstance(t, str):
                    tasks.append(
                        TaskItem(
                            files=[os.path.expanduser(t)] if t else [],
                            prompt=default_prompt,
                            model=default_model,
                            output_dir=default_output_dir,
                        )
                    )
                elif isinstance(t, dict):
                    files = []
                    if "file" in t:
                        files = [t["file"]]
                    elif "files" in t:
                        files = list(t["files"])
                    files = [os.path.expanduser(f) for f in files if f]

                    # prompt 拼接逻辑：
                    # 1. task 有自定义 prompt → 全局 + \n\n + 自定义
                    # 2. task 没有自定义 prompt → 只用全局
                    task_custom_prompt = t.get("prompt", "")
                    if (
                        task_custom_prompt
                        and default_prompt
                        and task_custom_prompt != default_prompt
                    ):
                        effective_prompt = f"{default_prompt}\n\n{task_custom_prompt}"
                    elif task_custom_prompt:
                        effective_prompt = task_custom_prompt
                    else:
                        effective_prompt = default_prompt

                    # ── 解析任务块（prompts 列表） ──
                    sub_prompts = []
                    if "prompts" in t:
                        for sp in t["prompts"]:
                            if isinstance(sp, str):
                                sp_prompt = sp
                                if (
                                    sp_prompt
                                    and default_prompt
                                    and sp_prompt != default_prompt
                                ):
                                    sp_prompt = f"{default_prompt}\n\n{sp_prompt}"
                                elif not sp_prompt:
                                    sp_prompt = default_prompt
                                sub_prompts.append(
                                    {"prompt": sp_prompt, "output_name": ""}
                                )
                            elif isinstance(sp, dict):
                                sp_prompt = sp.get("prompt", "")
                                # 任务块的 sub_prompt 也和全局 prompt 拼接
                                if (
                                    sp_prompt
                                    and default_prompt
                                    and sp_prompt != default_prompt
                                ):
                                    sp_prompt = f"{default_prompt}\n\n{sp_prompt}"
                                elif not sp_prompt:
                                    sp_prompt = default_prompt
                                sub_prompts.append(
                                    {
                                        "prompt": sp_prompt,
                                        "output_name": sp.get("output_name", ""),
                                    }
                                )

                    # 任务块的主 prompt 取自第一个 sub_prompt
                    if sub_prompts and not t.get("prompt", ""):
                        effective_prompt = sub_prompts[0]["prompt"]

                    tasks.append(
                        TaskItem(
                            files=files,
                            prompt=effective_prompt,
                            model=t.get("model", default_model),
                            output_dir=os.path.expanduser(
                                t.get("output_dir", default_output_dir)
                            ),
                            output_name=t.get("output_name", ""),
                            sub_prompts=sub_prompts,
                        )
                    )
            config.tasks = tasks

            # ── 校验：turns_per_session 必须 >= 最大任务块大小 ──
            max_block = max((t.block_size for t in config.tasks), default=1)
            if max_block > config.turns_per_session:
                logger.warning(
                    f"任务块最大 {max_block} 轮，但 turns_per_session={config.turns_per_session}。"
                    f"自动调整为 {max_block}。"
                )
                config.turns_per_session = max_block

        else:
            # 旧格式：全局 files + prompt → 统一转换为 tasks
            config.tasks = [
                TaskItem(
                    files=[f] if f else [],
                    prompt=config.prompt,
                    model=config.model,
                    output_dir=config.output_dir,
                )
                for f in config.files
            ]

        return config


# ═══════════════════════════════════════════════════════════
# Recipe 函数：每个工作流是一个独立函数
# 签名：async def xxx(service, file_path, prompt, config, history) -> TaskRecord
# 加新功能只需要在这里加函数，然后注册到 RECIPES 字典
# ═══════════════════════════════════════════════════════════


async def recipe_upload_and_process(
    service, task, prompt, config, history, *, skip_setup=False
):
    """Recipe：上传文件 + 发送提示词 + 等待回复 + 检测下载/保存回复。

    Args:
        task: TaskItem 对象
        prompt: 已经过占位符替换的最终提示词
        skip_setup: 若 True 则跳过 new_chat + select_model（由 _worker 管理会话时使用）
    """
    task_model = task.model or config.model
    task_output_dir = task.output_dir or config.output_dir
    save_name = task.output_name or task.display_name

    record = TaskRecord(
        file=task.display_name,
        prompt=prompt[:200],
        model=task_model,
        started_at=datetime.now().isoformat(),
    )
    task_start = time.time()

    slot_id = getattr(service, "slot_id", -1)
    logger.info(
        f"[Slot {slot_id}] Recipe started for task: {task.display_name} "
        f"(files={task.file_count}) at {task_start:.3f}"
    )

    try:
        # 1. 建立会话 — skip_setup=True 时由 _worker 已建好
        if not skip_setup:
            ok, err = await setup_session(
                service, config, slot_id=slot_id, model=task_model
            )
            if not ok:
                record.status = "failed"
                record.error = err
                logger.warning(f"[Slot {slot_id}] setup_session failed: {err}")
                return record

        # 2. 上传所有文件（如果有）— 支持多文件，带重试和验证
        for file_path in task.files:
            if not file_path:
                continue
            if not os.path.exists(file_path):
                record.status = "failed"
                record.error = f"文件不存在: {file_path}"
                logger.warning(f"[Slot {slot_id}] 文件不存在: {file_path}")
                return record

            max_retries = 3
            upload_success = False
            upload_result = None

            for up_attempt in range(max_retries):
                upload_start = time.time()
                logger.info(
                    f"[Slot {slot_id}] File upload attempt {up_attempt + 1}/{max_retries} "
                    f"at {upload_start:.3f}: {file_path}"
                )

                try:
                    upload_result = await service.upload_file(file_path)
                    upload_end = time.time()

                    logger.info(
                        f"[Slot {slot_id}] Upload attempt {up_attempt + 1} completed "
                        f"at {upload_end:.3f}, duration: {upload_end - upload_start:.2f}s, "
                        f"success: {upload_result.success}"
                    )

                    if upload_result.success:
                        upload_success = True
                        await asyncio.sleep(5)
                        logger.info(
                            f"[Slot {slot_id}] File upload verified successfully"
                        )
                        break
                    else:
                        logger.warning(
                            f"[Slot {slot_id}] Upload attempt {up_attempt + 1} failed: "
                            f"{upload_result.message}"
                        )
                        if any(
                            kw in upload_result.message.lower()
                            for kw in ["timeout", "failed", "not found", "element"]
                        ):
                            wait_time = (up_attempt + 1) * 5
                            await asyncio.sleep(wait_time)
                        else:
                            await asyncio.sleep(2)

                except Exception as e:
                    logger.error(
                        f"[Slot {slot_id}] Upload attempt {up_attempt + 1} exception: {e}"
                    )
                    await asyncio.sleep(3)

            if not upload_success:
                record.status = "failed"
                error_msg = (
                    upload_result.message
                    if upload_result
                    else "All upload attempts failed"
                )
                record.error = f"upload_file: {error_msg} ({file_path})"
                logger.warning(
                    f"[Slot {slot_id}] File upload failed after {max_retries} attempts"
                )
                return record

            logger.info(f"[Slot {slot_id}] File upload successful")
            await asyncio.sleep(2)

        # 3-5. 发送提示词 + 等回复 + 保存（支持任务块多轮）
        if task.is_block:
            # ── 任务块模式：主任务 + 多轮追加提问 ──
            all_responses = []

            # 构造完整的轮次列表：[主任务, sub_prompt_0, sub_prompt_1, ...]
            turns = [{"prompt": prompt, "output_name": save_name}]  # 主任务是第一轮
            for sp in task.sub_prompts:
                turns.append(
                    {
                        "prompt": sp["prompt"],
                        "output_name": sp.get(
                            "output_name", f"{save_name}_turn{len(turns)}"
                        ),
                    }
                )

            for turn_idx, turn in enumerate(turns):
                turn_prompt = turn["prompt"]
                turn_output_name = turn["output_name"]

                logger.info(
                    f"[Slot {slot_id}] 任务块 turn {turn_idx + 1}/{len(turns)}: "
                    f"{turn_output_name}"
                )

                # 发送
                result = await resilient_send(service, turn_prompt, slot_id=slot_id)
                if not result.success:
                    record.status = "failed"
                    record.error = (
                        f"send_message failed at turn {turn_idx + 1}: {result.message}"
                    )
                    return record

                # 等回复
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
                    record.error = f"wait_and_get failed at turn {turn_idx + 1}: {response.message}"
                    return record

                response_text = response.text or ""
                all_responses.append(response_text)

                # 保存本轮回复
                history.save_response_to(
                    task_output_dir, turn_output_name, response_text
                )
                logger.info(
                    f"[Slot {slot_id}] 任务块 turn {turn_idx + 1} 完成, "
                    f"回复长度={len(response_text)}"
                )

            # 汇总
            record.response_length = sum(len(r) for r in all_responses)
            record.response_preview = all_responses[0][:300] if all_responses else ""

        else:
            # ── 普通单任务模式（原逻辑） ──
            # 3. 发送提示词（带限流重试）
            result = await resilient_send(service, prompt, slot_id=slot_id)
            if not result.success:
                record.status = "failed"
                record.error = f"send_message failed: {result.message}"
                return record

            # 4. 等待回复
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
                return record

            response_text = response.text or ""
            record.response_length = len(response_text)
            record.response_preview = response_text[:300]

            # 5. 保存回复文本到 task 级别的 output_dir
            history.save_response_to(task_output_dir, save_name, response_text)

        # 6. 检查并下载本轮生成的文件
        #    关键：用 message_index 过滤，只下载最后一条消息的文件，
        #    避免会话复用时重复下载旧消息的文件。
        try:
            downloads = await service.check_downloads()
            if downloads.success and downloads.downloads:
                # 过滤：只处理最后一条消息中的下载链接
                last_msg_idx = max(dl.message_index for dl in downloads.downloads)
                new_downloads = [
                    dl for dl in downloads.downloads if dl.message_index == last_msg_idx
                ]

                if new_downloads:
                    logger.info(
                        f"[Slot {slot_id}] Found {len(new_downloads)} downloadable "
                        f"files in last message (session total: "
                        f"{len(downloads.downloads)})"
                    )
                    import shutil

                    for dl in new_downloads:
                        dl_result = await service.download_file(dl.index)

                        if dl_result.success:
                            fname = (
                                dl.file_name
                                or (dl_result.details or {}).get("filename", "")
                                or "unknown"
                            )
                            fname = fname.split("&")[0].split("?")[0]
                            record.downloaded_files.append(fname)

                            # 复制到 task 输出目录
                            src_path = (dl_result.details or {}).get("save_path", "")
                            if src_path and os.path.exists(src_path):
                                dst_dir = os.path.join(task_output_dir, "downloads")
                                os.makedirs(dst_dir, exist_ok=True)
                                clean_name = (
                                    os.path.basename(src_path)
                                    .split("&")[0]
                                    .split("?")[0]
                                )
                                dst_path = os.path.join(dst_dir, clean_name)
                                shutil.copy2(src_path, dst_path)
                                logger.info(
                                    f"[Slot {slot_id}] Copied {clean_name} → {dst_dir}"
                                )
                        else:
                            logger.warning(
                                f"[Slot {slot_id}] Download #{dl.index} failed: "
                                f"{dl_result.message}"
                            )
                        await asyncio.sleep(1)
                else:
                    logger.debug(f"[Slot {slot_id}] No new downloads in last message")
            else:
                logger.debug(f"[Slot {slot_id}] No downloads available")
        except Exception as e:
            logger.warning(f"[Slot {slot_id}] Download check failed: {e}")

        record.status = "success"

    except Exception as e:
        record.status = "failed"
        record.error = str(e)
        logger.error(f"[Slot {slot_id}] Task exception: {e}")

    task_end = time.time()
    record.duration_sec = round(task_end - task_start, 1)
    record.finished_at = datetime.now().isoformat()
    logger.info(
        f"[Slot {slot_id}] Recipe finished: {record.status} in {record.duration_sec}s"
    )
    return record


async def recipe_prompt_only(
    service, task, prompt, config, history, *, skip_setup=False
):
    """Recipe：只发送提示词（不上传文件）。用于批量提问。"""
    task_model = task.model or config.model
    task_output_dir = task.output_dir or config.output_dir
    save_name = task.output_name or task.display_name

    record = TaskRecord(
        file=task.display_name,
        prompt=prompt[:200],
        model=task_model,
        started_at=datetime.now().isoformat(),
    )
    task_start = time.time()
    slot_id = getattr(service, "slot_id", -1)

    try:
        # 1. 建立会话 — skip_setup=True 时由 _worker 已建好
        if not skip_setup:
            ok, err = await setup_session(service, config, model=task_model)
            if not ok:
                record.status = "failed"
                record.error = err
                return record

        # 2. 发送提示词
        result = await resilient_send(service, prompt)
        if not result.success:
            record.status = "failed"
            record.error = f"send_message failed: {result.message}"
            return record

        # 3. 等待回复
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
        history.save_response_to(task_output_dir, save_name, response_text)

        # 检查并下载本轮生成的文件
        try:
            downloads = await service.check_downloads()
            if downloads.success and downloads.downloads:
                last_msg_idx = max(dl.message_index for dl in downloads.downloads)
                new_downloads = [
                    dl for dl in downloads.downloads if dl.message_index == last_msg_idx
                ]

                if new_downloads:
                    logger.info(
                        f"[Slot {slot_id}] Found {len(new_downloads)} downloadable "
                        f"files in last message"
                    )
                    import shutil

                    for dl in new_downloads:
                        dl_result = await service.download_file(dl.index)

                        if dl_result.success:
                            fname = (
                                dl.file_name
                                or (dl_result.details or {}).get("filename", "")
                                or "unknown"
                            )
                            fname = fname.split("&")[0].split("?")[0]
                            record.downloaded_files.append(fname)

                            src_path = (dl_result.details or {}).get("save_path", "")
                            if src_path and os.path.exists(src_path):
                                dst_dir = os.path.join(task_output_dir, "downloads")
                                os.makedirs(dst_dir, exist_ok=True)
                                clean_name = (
                                    os.path.basename(src_path)
                                    .split("&")[0]
                                    .split("?")[0]
                                )
                                dst_path = os.path.join(dst_dir, clean_name)
                                shutil.copy2(src_path, dst_path)
                                logger.info(
                                    f"[Slot {slot_id}] Copied {clean_name} → {dst_dir}"
                                )
                        else:
                            logger.warning(
                                f"[Slot {slot_id}] Download #{dl.index} failed: "
                                f"{dl_result.message}"
                            )
                        await asyncio.sleep(1)
                else:
                    logger.debug(f"[Slot {slot_id}] No new downloads in last message")
            else:
                logger.debug(f"[Slot {slot_id}] No downloads available")
        except Exception as e:
            logger.warning(f"[Slot {slot_id}] Download check failed: {e}")

    except Exception as e:
        record.status = "failed"
        record.error = str(e)

    record.duration_sec = round(time.time() - task_start, 1)
    record.finished_at = datetime.now().isoformat()
    return record


# ── 教材生成 recipe：多轮共享会话 ──

_textbook_meta_cache = {}  # slot_id -> meta dict


async def recipe_textbook(service, task, prompt, config, history):
    """Recipe：教材课程生成（带完整错误恢复）。

    每 N 轮自动开新会话、上传参考文件。同一会话内多课共享上下文。

    错误处理策略：
    - 请求频繁/并发上限 → 等 15 秒重试（最多 3 次）
    - 网络波动 → refresh_page + get_last_response 尝试恢复
    - 上传失败 → 重开会话重试
    - wait_and_get 超时 → refresh_page + 再等一次
    """
    file_path = task.primary_file  # 兼容：从 TaskItem 提取，下面旧逻辑不变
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
        self.credit_monitor = CreditMonitor()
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

        # 确定待处理任务
        completed = self.history.completed_files() if resume else set()
        pending_tasks = [t for t in config.tasks if t.display_name not in completed]

        if not pending_tasks:
            print("没有待处理的任务。")
            return self.history.summary()

        # 如果剩余任务数少于 slot 数，自动缩减避免开多余浏览器
        actual_slots = min(config.slots, len(pending_tasks))
        if actual_slots < config.slots:
            print(
                f"  ℹ️  剩余 {len(pending_tasks)} 个任务，自动缩减为 {actual_slots} 个 slot"
            )
            config.slots = actual_slots
            config.pools = config.pools[:actual_slots]

        print(f"\n{'=' * 60}")
        print(f"Job: {config.name}")
        print(f"Recipe: {config.recipe}")
        print(f"Model: {config.model or '(default)'}")
        print(f"Tasks: {len(pending_tasks)} pending, {len(completed)} completed")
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

        # ── 加载模型积分消耗信息 ──
        try:
            first_slot = (
                self.pool.active_slot_ids()[0] if self.pool.active_slot_ids() else 0
            )
            first_service = self.pool.get(first_slot)
            if first_service:
                await self.credit_monitor.load_model_costs(first_service)
                credits = await self.credit_monitor.refresh_credits(first_service)
                print(f"Credits: {credits}")
        except Exception as e:
            logger.warning(f"积分信息加载失败（将跳过积分监控）: {e}")

        # 入队
        for t in pending_tasks:
            await self._queue.put((t, 0))  # (TaskItem, attempt) 格式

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
        # ── 会话生命周期状态 ──
        session_uploads = 0  # 当前会话已上传的附件数
        session_turns = 0  # 当前会话已执行的轮数
        session_model = None  # 当前会话选择的模型
        session_active = False  # 是否有活跃会话
        while True:
            try:
                item = self._queue.get_nowait()
                task_count += 1
            except asyncio.QueueEmpty:
                logger.info(
                    f"[Slot {slot_id}] Queue empty, worker exiting (processed {task_count} tasks)"
                )
                break

            # 统一解包：item = (TaskItem, attempt)
            if isinstance(item, tuple):
                first, attempt = item
            else:
                first, attempt = item, 0

            # 兼容：如果意外收到字符串（防御性编程）
            if isinstance(first, TaskItem):
                task = first
            else:
                task = TaskItem(
                    files=[first] if first else [],
                    prompt=self.config.prompt,
                    model=self.config.model,
                    output_dir=self.config.output_dir,
                )

            # 任务间隔保护
            elapsed = time.time() - last_task_end
            if elapsed < MIN_TASK_INTERVAL:
                await asyncio.sleep(MIN_TASK_INTERVAL - elapsed)

            # ── 会话生命周期管理 ──
            task_model = task.model or self.config.model
            turn_file_count = task.file_count

            need_new_session = (
                not session_active
                or session_turns + task.block_size > self.config.turns_per_session
                or (
                    turn_file_count > 0
                    and session_uploads + turn_file_count
                    > self.config.max_uploads_per_session
                )
                or (task_model and task_model != session_model)
            )

            if need_new_session:
                if session_active:
                    logger.info(
                        f"[Slot {slot_id}] 会话已满 "
                        f"(turns={session_turns}/{self.config.turns_per_session}, "
                        f"uploads={session_uploads}/{self.config.max_uploads_per_session})，"
                        f"创建新会话"
                    )
                ok, err = await setup_session(
                    service, self.config, slot_id=slot_id, model=task_model
                )
                if not ok:
                    logger.warning(f"[Slot {slot_id}] setup_session failed: {err}")
                    if attempt < MAX_TASK_RETRIES:
                        await asyncio.sleep(30)
                        await self._queue.put((task, attempt + 1))
                        last_task_end = time.time()
                        continue
                    else:
                        record = TaskRecord(
                            file=task.display_name,
                            prompt="",
                            model=task_model,
                            started_at=datetime.now().isoformat(),
                            status="failed",
                            error=f"setup_session: {err}",
                            finished_at=datetime.now().isoformat(),
                            slot_id=slot_id,
                        )
                        self.history.append(record)
                        last_task_end = time.time()
                        continue

                session_uploads = 0
                session_turns = 0
                session_model = task_model
                session_active = True
                logger.info(f"[Slot {slot_id}] 新会话已建立, model={session_model}")

            # ── 积分检查 ──
            if task_model:
                await self.credit_monitor.ensure_credits(
                    service, task_model, slot_id=slot_id
                )

            # 构造提示词：使用 task 级别的 prompt
            file_name = Path(task.primary_file).name if task.primary_file else ""
            prompt = task.prompt.replace("{file}", file_name)

            task_start = time.time()
            logger.info(
                f"[Slot {slot_id}] Task {task_count}: Processing '{task.display_name}' "
                f"(files={task.file_count}) at {task_start:.3f}"
            )

            # 记录关键操作时间点
            try:
                # 在调用 recipe_fn 之前记录状态
                logger.debug(f"[Slot {slot_id}] Before recipe_fn call")

                # ── recipe 调用（自动检测） ──
                actual_recipe = recipe_fn
                # upload_and_process 但无文件 → 自动降级为 prompt_only
                if actual_recipe == recipe_upload_and_process and task.file_count == 0:
                    actual_recipe = recipe_prompt_only
                    logger.info(f"[Slot {slot_id}] 任务无文件，自动降级为 prompt_only")

                # textbook 有自己的会话管理，不传 skip_setup
                if actual_recipe == recipe_textbook:
                    record = await actual_recipe(
                        service, task, prompt, self.config, self.history
                    )
                else:
                    record = await actual_recipe(
                        service,
                        task,
                        prompt,
                        self.config,
                        self.history,
                        skip_setup=session_active,
                    )
                record.slot_id = slot_id

                # ── 更新会话计数器 ──
                if record.status == "success":
                    session_uploads += task.file_count
                    session_turns += task.block_size  # 任务块占多轮
                    # 更新积分缓存
                    self.credit_monitor.update_after_task(
                        task.model or self.config.model
                    )
                elif record.status == "failed":
                    # 失败后会话可能不可靠，下次任务强制新建
                    session_active = False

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
                    file=task.display_name,
                    prompt=prompt[:200],
                    model=task.model or self.config.model,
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
                session_active = False  # 失败后下次强制新建会话
                await self._queue.put((task, attempt + 1))
                last_task_end = time.time()
                continue

            # 写入历史
            self.history.append(record)
            last_task_end = time.time()

            status_icon = "✅" if record.status == "success" else "❌"
            print(
                f"  {status_icon} [Slot {slot_id}] {task.display_name}: "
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
        config_dict.setdefault("defaults", {})
        with open(out_dir / "job_config.json", "w", encoding="utf-8") as f:
            json.dump(config_dict, f, ensure_ascii=False, indent=2, default=str)
