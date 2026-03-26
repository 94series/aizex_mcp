# src/batch/recipe_helpers.py
"""公共 recipe 骨架：统一 send/wait/error-recovery 逻辑。"""

import asyncio
import logging
from src.core.error_classifier import (
    classify_response,
    ResponseCategory,
    is_error_response,
    is_retryable,
    is_kicked,
)

logger = logging.getLogger(__name__)


async def resilient_send(service, prompt, *, max_retries=3, slot_id=-1):
    """发送消息，限流时自动等待重试。

    Returns: ActionResult（success/failure）
    """
    for attempt in range(max_retries):
        result = await service.send_message(prompt)
        if result.success:
            return result
        err = result.message or ""
        if is_retryable(err):
            wait = 15 * (attempt + 1)
            logger.warning(
                f"[Slot {slot_id}] 限流，等 {wait}s ({attempt + 1}/{max_retries})"
            )
            await asyncio.sleep(wait)
            continue
        return result  # 不可重试的错误，直接返回
    from src.browser.actions import ActionResult

    return ActionResult(success=False, message=f"{max_retries}次重试均失败")


async def resilient_wait_and_get(
    service, timeout_sec, *, slot_id=-1, conversation_id="", pre_send_snapshot=""
):
    """等待回复，超时/网络断开/错误内容均有恢复路径。

    恢复策略（按优先级）：
    - 网络断开 → 不 refresh，等网络恢复，回到原会话取回复（修复 4.5）
    - 被踢 → 直接返回失败（不 refresh）
    - 超时/其他失败 → refresh → 再 wait(60s) → get_last_response
    - 错误内容 → refresh → 再 wait(60s) → get_last_response

    Args:
        service: AizexService 实例
        timeout_sec: 等待超时秒数
        slot_id: 用于日志标识
        conversation_id: 当前会话 ID（用于网络断开后回到原会话）
        pre_send_snapshot: 发送前的回复快照（用于判断回复是否是新的）
    """
    from src.browser.actions import ResponseResult

    # ── 阶段 0：捕获 TimeoutError ──
    try:
        response = await service.wait_and_get(timeout_sec=timeout_sec)
    except (TimeoutError, asyncio.TimeoutError) as e:
        logger.warning(f"[Slot {slot_id}] wait_and_get 超时: {e}")
        response = ResponseResult(
            success=False, text="", is_partial=False, message=f"Timeout: {e}"
        )

    response_text = response.text or "" if response.success else ""

    # ── 阶段 1：wait_and_get 失败 → 按失败类型分流恢复 ──
    if not response.success:
        error_msg = response.message or ""

        # ── 1A（修复 4.5）：网络断开 → 不 refresh，等恢复后回到原会话 ──
        if (
            "DISCONNECTED" in error_msg
            or "net::ERR" in error_msg
            or "ERR_INTERNET" in error_msg
            or "ERR_NETWORK" in error_msg
            or "ERR_NAME_NOT_RESOLVED" in error_msg
        ):
            logger.warning(f"[Slot {slot_id}] 检测到网络断开: {error_msg[:80]}")
            network_ok = await _wait_for_network(service, slot_id=slot_id)
            if network_ok and conversation_id:
                recovered = await _recover_after_network_restore(
                    service,
                    conversation_id,
                    slot_id=slot_id,
                    pre_send_snapshot=pre_send_snapshot,
                )
                if (
                    recovered.success
                    and recovered.text
                    and not is_error_response(recovered.text)
                ):
                    return recovered
                # 恢复拿到了但内容有问题，记录原因
                logger.warning(
                    f"[Slot {slot_id}] 网络恢复但取回复失败: {recovered.message}"
                )
            elif network_ok and not conversation_id:
                logger.warning(
                    f"[Slot {slot_id}] 网络恢复但无 conversation_id，"
                    f"尝试 refresh 恢复..."
                )
                # 没有 conversation_id 时 fallthrough 到 1C 的 refresh 路径
            else:
                # 网络未恢复
                return ResponseResult(
                    success=False,
                    text="",
                    is_partial=False,
                    message=f"NETWORK_TIMEOUT: 等待网络恢复超时",
                )

            # 如果走到这里：网络恢复了但 conversation_id 恢复失败
            # 继续 fallthrough 到 1C 尝试 refresh

        # ── 1B：被踢 → 不 refresh，直接返回 ──
        elif is_kicked(error_msg):
            return response

        # ── 1C：其他失败 → refresh 恢复（原有逻辑） ──
        if not is_kicked(error_msg):
            # 注意：1A fallthrough 也会走到这里
            logger.warning(f"[Slot {slot_id}] wait 失败，尝试 refresh 恢复...")
            try:
                await service.refresh_page()
            except Exception:
                pass
            await asyncio.sleep(5)

            try:
                r2 = await service.wait_and_get(timeout_sec=60)
            except (TimeoutError, asyncio.TimeoutError):
                r2 = ResponseResult(
                    success=False, text="", is_partial=False, message="二次超时"
                )
            if (
                r2.success
                and r2.text
                and not r2.is_partial
                and not is_error_response(r2.text)
            ):
                logger.info(f"[Slot {slot_id}] refresh 后恢复成功")
                return r2

            try:
                last = await service.get_last_response()
                if (
                    last.success
                    and last.text
                    and not getattr(last, "is_partial", False)
                    and not is_error_response(last.text)
                ):
                    logger.info(
                        f"[Slot {slot_id}] get_last_response 恢复成功 "
                        f"({len(last.text)} 字符)"
                    )
                    return last
            except Exception:
                pass

        return response  # 所有恢复路径都失败

    # ── 阶段 2：拿到回复但是错误内容 ──
    if is_error_response(response_text):
        logger.warning(f"[Slot {slot_id}] 错误内容: {response_text[:80]}")
        try:
            await service.refresh_page()
        except Exception:
            pass
        await asyncio.sleep(10)

        try:
            r3 = await service.wait_and_get(timeout_sec=60)
        except (TimeoutError, asyncio.TimeoutError):
            r3 = ResponseResult(success=False, text="", is_partial=False, message="")
        if (
            r3.success
            and r3.text
            and not getattr(r3, "is_partial", False)
            and not is_error_response(r3.text)
        ):
            return r3

        try:
            last = await service.get_last_response()
            if (
                last.success
                and last.text
                and not getattr(last, "is_partial", False)
                and not is_error_response(last.text)
            ):
                return last
        except Exception:
            pass
        return ResponseResult(
            success=False,
            text=response_text,
            is_partial=False,
            message=f"Error response: {response_text[:100]}",
        )

    # ── 阶段 3：成功，检查 partial ──
    if getattr(response, "is_partial", False):
        logger.warning(f"[Slot {slot_id}] 回复标记为 partial，可能不完整")

    return response


async def setup_session(service, config, *, slot_id=-1, model=None):
    """公共步骤：new_chat + select_model。

    Args:
        service: AizexService 实例
        config: JobConfig
        slot_id: 用于日志标识
        model: 任务级别的模型名。若传入则优先于 config.model。

    Returns: (success: bool, error_msg: str)
    """
    result = await service.new_chat()
    if not result.success:
        return False, f"new_chat: {result.message}"
    effective_model = model or config.model
    if effective_model:
        await asyncio.sleep(1)
        result = await service.select_model(effective_model)
        if not result.success:
            return False, f"select_model: {result.message}"
        await asyncio.sleep(1)
    return True, ""


# ═══════════════════════════════════════════════════════════════
# 修复 4.5 新增：网络中断恢复相关辅助函数
# ═══════════════════════════════════════════════════════════════


async def get_current_conversation_id(service) -> str:
    """从当前页面 URL 中提取 conversation_id。

    URL 格式示例：https://xxx.aizex.net/c/abc123-def456-...
    提取的 conversation_id：abc123-def456-...

    Returns: conversation_id 字符串，提取失败返回空字符串。
    """
    try:
        page = await service.engine.get_page()
        url = page.url or ""
        if "/c/" in url:
            # 从 /c/ 后面取到下一个 ? 或 / 或字符串结尾
            conv_id = url.split("/c/")[-1].split("?")[0].split("/")[0]
            if conv_id and len(conv_id) > 8:  # 基本合法性检查
                return conv_id
    except Exception:
        pass
    return ""


async def snapshot_last_response(service) -> str:
    """快照当前页面上的最后一条回复，用于后续判断是否有新回复。

    返回一个 "指纹" 字符串：前 200 字符 + "|" + 长度。
    如果拿不到，返回空字符串。
    """
    try:
        last = await service.get_last_response()
        if last.success and last.text:
            text = last.text
            return f"{text[:200]}|{len(text)}"
    except Exception:
        pass
    return ""


async def _wait_for_network(service, slot_id=-1, max_wait=300, interval=10):
    """等待网络恢复。

    使用 navigator.onLine 检测操作系统网络接口状态。
    注意：navigator.onLine 返回 True 不代表 Aizex 服务器一定可达，
    所以调用方在网络恢复后应该对 select_conversation 做重试。

    Args:
        service: AizexService 实例
        slot_id: 用于日志标识
        max_wait: 最大等待秒数（默认 300 = 5 分钟）
        interval: 检查间隔秒数（默认 10）

    Returns: True 表示网络恢复，False 表示超时仍未恢复。
    """
    waited = 0
    while waited < max_wait:
        await asyncio.sleep(interval)
        waited += interval
        try:
            page = await service.engine.get_page()
            # navigator.onLine 是浏览器原生 API，不触发页面导航
            is_online = await page.evaluate("navigator.onLine")
            if is_online:
                logger.info(f"[Slot {slot_id}] 网络恢复，等了 {waited}s")
                return True
        except Exception:
            # page 可能也不可用了，继续等
            pass
        logger.info(f"[Slot {slot_id}] 网络仍未恢复... ({waited}/{max_wait}s)")
    logger.warning(f"[Slot {slot_id}] 等待网络恢复超时 ({max_wait}s)")
    return False


async def _recover_after_network_restore(
    service, conversation_id, slot_id=-1, pre_send_snapshot=""
):
    """网络恢复后，回到原会话并尝试获取回复。

    流程：
    1. select_conversation 回到之前的会话（带重试）
    2. get_last_response 检查是否有新回复
    3. 对比 pre_send_snapshot 判断是否是新回复

    Args:
        service: AizexService 实例
        conversation_id: 之前的会话 ID
        slot_id: 日志标识
        pre_send_snapshot: 发送消息前的回复快照（来自 snapshot_last_response）

    Returns: ResponseResult（成功或失败）
    """
    from src.browser.actions import ResponseResult

    if not conversation_id:
        logger.warning(f"[Slot {slot_id}] 无 conversation_id，无法回到原会话")
        return ResponseResult(
            success=False,
            text="",
            is_partial=False,
            message="NETWORK_RECOVERED_NO_CONV_ID",
        )

    # ── select_conversation，带重试（navigator.onLine=true 不代表服务器可达） ──
    select_ok = False
    for attempt in range(3):
        try:
            result = await service.select_conversation(conversation_id, "")
            if result.success:
                select_ok = True
                break
            logger.warning(
                f"[Slot {slot_id}] select_conversation 失败 ({attempt + 1}/3): "
                f"{result.message}"
            )
        except Exception as e:
            logger.warning(
                f"[Slot {slot_id}] select_conversation 异常 ({attempt + 1}/3): {e}"
            )
        await asyncio.sleep(5)

    if not select_ok:
        logger.warning(f"[Slot {slot_id}] 3 次 select_conversation 均失败")
        return ResponseResult(
            success=False,
            text="",
            is_partial=False,
            message="NETWORK_RECOVERED_SELECT_FAILED",
        )

    # 等页面加载稳定
    await asyncio.sleep(3)

    # ── get_last_response 并对比快照 ──
    try:
        last = await service.get_last_response()
    except Exception as e:
        logger.warning(f"[Slot {slot_id}] get_last_response 异常: {e}")
        return ResponseResult(
            success=False,
            text="",
            is_partial=False,
            message=f"NETWORK_RECOVERED_GET_FAILED: {e}",
        )

    if not last.success or not last.text:
        logger.warning(f"[Slot {slot_id}] 网络恢复后 get_last_response 无内容")
        return ResponseResult(
            success=False,
            text="",
            is_partial=False,
            message="NETWORK_RECOVERED_NO_CONTENT",
        )

    # 检查是否是错误内容
    if is_error_response(last.text):
        logger.warning(f"[Slot {slot_id}] 网络恢复后拿到的是错误内容: {last.text[:80]}")
        return ResponseResult(
            success=False,
            text=last.text,
            is_partial=False,
            message=f"NETWORK_RECOVERED_ERROR_CONTENT: {last.text[:100]}",
        )

    # ── 关键：对比快照判断是否是新回复 ──
    if pre_send_snapshot:
        current_snapshot = f"{last.text[:200]}|{len(last.text)}"
        if current_snapshot == pre_send_snapshot:
            # 指纹完全一致 → 这是发送前就已经存在的旧回复
            # 说明消息可能没有成功发出，或者 AI 还没来得及回复
            logger.warning(
                f"[Slot {slot_id}] 回复指纹与发送前一致，判断为旧回复，"
                f"消息可能未成功发送"
            )
            return ResponseResult(
                success=False,
                text="",
                is_partial=False,
                message="NETWORK_RECOVERED_STALE_RESPONSE",
            )
        else:
            logger.info(
                f"[Slot {slot_id}] 回复指纹变化，确认为新回复 ({len(last.text)} 字符)"
            )

    # 检查 is_partial
    if getattr(last, "is_partial", False):
        logger.warning(f"[Slot {slot_id}] 网络恢复后回复标记为 partial")
        # partial 也返回，让调用方决定是否接受
        # 但标记 message 让调用方知道

    logger.info(f"[Slot {slot_id}] 网络中断恢复成功，获取到 {len(last.text)} 字符回复")
    return last
