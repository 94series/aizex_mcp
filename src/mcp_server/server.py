"""FastMCP server for Aizex MCP.

This module exposes AizexService as a FastMCP Streamable HTTP service
with lifespan management for browser resources.
"""

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Optional, Dict, Any

logger = logging.getLogger(__name__)

from mcp.server import FastMCP

from src.core.settings import Settings
from src.browser.state import StateMachine, AizexStatus
from src.browser.selectors import SelectorManager
from src.browser.engine import BrowserEngine
from src.browser.auth import LoginManager
from src.browser.actions import BrowserActions
from src.browser.service import AizexService

from .schemas import (
    HealthResult,
    ActionResult,
    ModelListResult,
    GeneratingResult,
    ResponseResult,
    WaitAndGetResult,
    ConversationListResult,
    RecoverSessionResult,
    CreditResult,
    UploadFileResult,
    CheckDownloadsResult,
    DownloadFileResult,
    SendMessageInput,
    SelectModelInput,
    IsGeneratingInput,
    WaitAndGetInput,
    SelectConversationInput,
)


@dataclass
class AppContext:
    """Application context passed through lifespan."""

    service: AizexService


_service: Optional[AizexService] = None
_service_lock = asyncio.Lock()
_service_ref_count = 0

# ── Server-side guards ───────────────────────────────────────────────
_last_send_time: float = 0.0
_SEND_COOLDOWN_SEC: float = 3.0  # min gap between two send_message calls


@asynccontextmanager
async def app_lifespan(server: FastMCP):
    """Lifespan: starts browser and service on first session, shares across all."""
    global _service, _service_ref_count

    async with _service_lock:
        if _service is None:
            settings = Settings()
            selectors = SelectorManager(settings.selector_file)
            state_machine = StateMachine()
            engine = BrowserEngine(settings, state_machine)
            auth = LoginManager(settings, state_machine, selectors)
            actions = BrowserActions(engine, selectors, state_machine)
            _service = AizexService(
                settings, selectors, engine, auth, actions, state_machine
            )
            await _service.startup()
        _service_ref_count += 1

    try:
        yield AppContext(service=_service)
    finally:
        async with _service_lock:
            _service_ref_count -= 1
            if _service_ref_count <= 0 and _service is not None:
                await _service.shutdown()
                _service = None
                _service_ref_count = 0


# Create FastMCP server with lifespan
mcp = FastMCP(
    "aizex-mcp",
    json_response=True,
    lifespan=app_lifespan,
)


def get_service_from_context() -> AizexService:
    """Get the service instance from the module-level global."""
    if _service is None:
        raise RuntimeError("Service not initialized — lifespan has not run yet")
    return _service


def tool_base_from_state(
    service: AizexService, action_success: bool = True
) -> Dict[str, Any]:
    """Create base tool response from service state."""
    snapshot = service.state.snapshot

    # 提取当前会话信息（从页面 URL 中获取 conversation_id）
    current_conversation_title = None
    current_conversation_id = None
    current_model = None

    try:
        if snapshot:
            current_model = snapshot.current_model
    except Exception:
        pass

    # 尝试从 service 的缓存中获取当前对话信息
    try:
        page_url = ""
        if snapshot and hasattr(snapshot, "page_url"):
            page_url = snapshot.page_url or ""

        # 从 URL 提取 conversation_id：https://xxx.memofun.net/c/{conv_id}
        if "/c/" in page_url:
            current_conversation_id = (
                page_url.split("/c/")[-1].split("?")[0].split("/")[0]
            )
    except Exception:
        pass

    return {
        "ok": action_success
        and service.state.status == AizexStatus.READY
        and service._session_valid,
        "state": service.state.status.value,
        "error": snapshot.last_error if snapshot else None,
        # 新增的三个字段，正常情况（无错误）时为 None
        "error_code": None,
        "recoverable": None,
        "suggested_action": None,
        "session_model": current_model,
        "session_conversation_id": current_conversation_id,
    }


def error_fields_from_exception(e: Exception) -> Dict[str, Any]:
    """从异常提取 error_code, recoverable, suggested_action 三个字段。

    根据异常类型和 details 映射到标准化的错误代码和恢复建议。
    """
    from src.core.errors import AizexError, ErrorCode
    from src.core.error_classifier import classify_response, ResponseCategory

    # 默认值
    error_code = "UNKNOWN"
    recoverable = False
    suggested_action = "Report this error to the system administrator"

    if isinstance(e, AizexError):
        # 从 AizexError 的 details 中提取错误代码
        if e.details:
            # 检查 details 是否是已知的错误代码
            for code in ErrorCode:
                if code.value == e.details:
                    error_code = code.value
                    break

        # 根据错误代码设置 recoverable 和 suggested_action
        if error_code == "SESSION_KICKED":
            recoverable = False
            suggested_action = "call aizex_recover_session or wait for manual recovery"
        elif error_code == "CLOUDFLARE_BLOCKED":
            recoverable = False
            suggested_action = (
                "manual intervention required to solve Cloudflare challenge"
            )
        elif error_code == "LOGIN_REQUIRED":
            recoverable = False
            suggested_action = "call aizex_recover_session to re-authenticate"
        elif error_code == "ATTACHMENT_LIMIT":
            recoverable = True
            suggested_action = "call aizex_new_chat then retry upload"
        elif error_code == "SEND_COOLDOWN":
            recoverable = True
            suggested_action = "wait 3 seconds and retry"
        elif error_code == "PAGE_NAVIGATION_LOST":
            recoverable = True
            suggested_action = "service will attempt automatic navigation recovery"
        elif error_code == "SELECTOR_NOT_FOUND":
            recoverable = False
            suggested_action = "check page structure or update selectors"
        elif error_code == "FILE_NOT_FOUND":
            recoverable = False
            suggested_action = "check file path and permissions"
        elif error_code == "GENERATION_ERROR":
            recoverable = False
            suggested_action = "AI generation failed, try a different prompt"
        elif error_code == "TIMEOUT":
            recoverable = True
            suggested_action = "increase timeout or retry with shorter content"

    # ── 阶段 2（新增）：ErrorClassifier 对异常消息做文本分类 ──
    if error_code == "UNKNOWN":
        error_msg_raw = str(e)
        cat, kw, conf = classify_response(error_msg_raw)

        if cat == ResponseCategory.SESSION_KICKED and conf >= 0.5:
            return {
                "error_code": "SESSION_KICKED",
                "recoverable": False,
                "suggested_action": "call aizex_recover_session or wait for manual recovery",
            }
        elif cat == ResponseCategory.RATE_LIMITED and conf >= 0.5:
            return {
                "error_code": "SEND_COOLDOWN",
                "recoverable": True,
                "suggested_action": "wait 15 seconds and retry",
            }
        elif cat == ResponseCategory.NETWORK_ERROR and conf >= 0.5:
            return {
                "error_code": "PAGE_NAVIGATION_LOST",
                "recoverable": True,
                "suggested_action": "service will attempt automatic navigation recovery",
            }

    # 根据异常类型进一步细化（即使没有 error_code）
    # 注意：匹配顺序要从具体到通用，不要让通用规则吃掉具体情况
    error_msg = str(e).lower()

    # 1. 首先检查最具体的错误类型
    if "browser has been closed" in error_msg:
        error_code = "PAGE_NAVIGATION_LOST"
        recoverable = False  # 浏览器已关闭，无法自动恢复
        suggested_action = "restart the service"
    elif "closed" in error_msg:
        error_code = "PAGE_NAVIGATION_LOST"
        recoverable = True
        suggested_action = "service will attempt automatic navigation recovery"
    # 2. 检查导航超时（Page.goto: Timeout）
    elif ("timeout" in error_msg or "超时" in error_msg) and (
        "goto" in error_msg or "page" in error_msg
    ):
        error_code = "TIMEOUT"
        recoverable = True
        suggested_action = "retry the operation"
    elif "cloudflare" in error_msg or "challenge" in error_msg:
        error_code = "CLOUDFLARE_BLOCKED"
        recoverable = False
        suggested_action = "manual intervention required"
    elif "cooldown" in error_msg or "wait" in error_msg or "过快" in error_msg:
        error_code = "SEND_COOLDOWN"
        recoverable = True
        suggested_action = "wait 3 seconds and retry"
    elif "login" in error_msg or "authenticate" in error_msg:
        error_code = "LOGIN_REQUIRED"
        recoverable = False
        suggested_action = "call aizex_recover_session"
    elif "timeout" in error_msg or "超时" in error_msg:
        error_code = "TIMEOUT"
        recoverable = True
        suggested_action = "increase timeout or retry"

    return {
        "error_code": error_code,
        "recoverable": recoverable,
        "suggested_action": suggested_action,
    }


def _build_success_response(
    result_class,
    service: AizexService,
    action_success: bool,
    **fields,
):
    """构建成功路径的工具返回值。

    统一处理 tool_base_from_state + action_success + 业务字段的拼装。

    Args:
        result_class: 返回值的 Pydantic model 类（如 ActionResult, ModelListResult）
        service: AizexService 实例
        action_success: action 层返回的 success 字段
        **fields: 业务字段（message, text, models 等）
    """
    base = tool_base_from_state(service, action_success=action_success)
    return result_class(**base, **fields)


def _build_error_response(
    result_class,
    service: AizexService,
    error: Exception,
    **default_fields,
):
    """构建异常路径的工具返回值。

    统一处理 ok=False + error_fields_from_exception + 默认业务字段的拼装。

    Args:
        result_class: 返回值的 Pydantic model 类
        service: AizexService 实例
        error: 捕获到的异常
        **default_fields: 异常时的默认业务字段值
    """
    error_fields = error_fields_from_exception(error)
    return result_class(
        ok=False,
        state=service.state.status.value,
        error=str(error),
        **error_fields,
        **default_fields,
    )


@mcp.tool()
async def aizex_health() -> HealthResult:
    """检查 Aizex 服务状态。必须在任何操作前先调用。
    state=READY 表示可用，SESSION_KICKED 表示需要用户手动恢复。
    如果 state 不是 READY，不要调用其他工具。"""
    service = get_service_from_context()
    health = await service.health()

    # Convert to schema
    snapshot_dict = None
    if health.snapshot:
        # health.snapshot is a dict from snapshot.to_dict()
        snapshot_dict = {
            "last_response_text": health.snapshot.get("last_response_text"),
            "current_model": health.snapshot.get("current_model"),
            "available_models": health.snapshot.get("available_models"),
            "last_error": health.snapshot.get("last_error"),
        }

    return HealthResult(
        **tool_base_from_state(service),
        page_url=health.page_url,
        uptime_sec=health.uptime_sec,
        snapshot=snapshot_dict,
    )


@mcp.tool()
async def aizex_new_chat() -> ActionResult:
    """创建新的聊天对话。

    【使用顺序】
    正确流程：aizex_new_chat → aizex_select_model → aizex_send_message

    新建对话后会重置模型选择，如果需要指定模型，
    必须在 new_chat 之后、send_message 之前调用 select_model。
    """
    service = get_service_from_context()
    try:
        result = await service.new_chat()
        return _build_success_response(
            ActionResult,
            service,
            result.success,
            message=result.message,
            details=result.details,
        )
    except Exception as e:
        return _build_error_response(
            ActionResult,
            service,
            e,
            message=f"Failed to create new chat: {e}",
        )


@mcp.tool()
async def aizex_list_models() -> ModelListResult:
    """List available models."""
    service = get_service_from_context()
    try:
        result = await service.list_models()
        model_dicts = [
            {
                "name": m.name,
                "display_name": m.display_name,
                "is_current": m.is_current,
                "cost_multiplier": m.cost_multiplier,
                "credit_type": m.credit_type,
            }
            for m in result.models
        ]
        return _build_success_response(
            ModelListResult,
            service,
            result.success,
            models=model_dicts,
            current_model=result.current_model,
            message=result.message,
        )
    except Exception as e:
        return _build_error_response(
            ModelListResult,
            service,
            e,
            models=[],
            current_model=None,
            message=f"Failed to list models: {e}",
        )


@mcp.tool()
async def aizex_select_model(model_name: str) -> ActionResult:
    """切换模型。

    【重要规则】
    - 必须在 aizex_new_chat 创建新对话之后再切换模型。
    - 正确顺序：aizex_new_chat → aizex_select_model → aizex_send_message
    - 错误顺序：aizex_select_model → aizex_new_chat（模型选择会丢失）
    - 禁止在已有消息的对话中切换模型，尤其是 Claude 对话（Claude 使用原生会话，切换会失败）。
    - 如果需要换模型，必须先 aizex_new_chat 新建空白对话，再选模型。
    - 同一个对话全程只用一个模型。
    """
    service = get_service_from_context()
    try:
        result = await service.select_model(model_name)
        return _build_success_response(
            ActionResult,
            service,
            result.success,
            message=result.message,
            details=result.details,
        )
    except Exception as e:
        return _build_error_response(
            ActionResult,
            service,
            e,
            message=f"Failed to select model '{model_name}': {e}",
        )


@mcp.tool()
async def aizex_send_message(text: str) -> ActionResult:
    """发送消息到当前对话。

    【规则】
    - 发送后必须紧接调用 aizex_wait_and_get 获取回复。
    - 如果 wait_and_get 返回空或超时，不要重新发送，直接告诉用户。
    - 不要连续调用 send_message，服务端有 3 秒冷却期。
    """
    global _last_send_time
    service = get_service_from_context()

    # Server-side cooldown（特殊逻辑，不走通用模板）
    now = time.time()
    elapsed = now - _last_send_time
    if elapsed < _SEND_COOLDOWN_SEC:
        wait_time = _SEND_COOLDOWN_SEC - elapsed
        return ActionResult(
            ok=False,
            state=service.state.status.value,
            error=f"Cooldown: wait {wait_time:.1f}s",
            message="发送过快，请稍后再试。不要连续重试。",
            error_code="SEND_COOLDOWN",
            recoverable=True,
            suggested_action=f"wait {wait_time:.1f} seconds and retry",
        )

    try:
        result = await service.send_message(text)
        _last_send_time = time.time()
        return _build_success_response(
            ActionResult,
            service,
            result.success,
            message=result.message,
            details=result.details,
        )
    except Exception as e:
        return _build_error_response(
            ActionResult,
            service,
            e,
            message=f"Failed to send message: {e}",
        )


@mcp.tool()
async def aizex_is_generating(use_text_fallback: bool = False) -> GeneratingResult:
    """Check if generation is in progress."""
    service = get_service_from_context()
    try:
        result = await service.is_generating(use_text_fallback=use_text_fallback)
        return _build_success_response(
            GeneratingResult,
            service,
            True,  # is_generating 没有 success 字段
            is_generating=result.is_generating,
            signal_type=result.signal_type,
            partial_text=result.partial_text,
            message=result.message,
        )
    except Exception as e:
        return _build_error_response(
            GeneratingResult,
            service,
            e,
            is_generating=False,
            signal_type="error",
            message=f"Failed to check generation status: {e}",
        )


@mcp.tool()
async def aizex_get_last_response() -> ResponseResult:
    """获取最后一条 AI 回复。如果回复中检测到可下载文件，会在 available_downloads 中列出。"""
    service = get_service_from_context()
    try:
        result = await service.get_last_response()

        # 自动检查下载（独立的 run_locked 调用，不嵌套）
        available_downloads = []
        if result.success and result.text:
            try:
                check = await service.check_downloads()
                if check.success and check.downloads:
                    available_downloads = [
                        {
                            "index": d.index,
                            "file_name": d.file_name,
                            "file_path": d.file_path,
                            "source": d.source,
                            "text": d.text,
                            "message_index": d.message_index,
                        }
                        for d in check.downloads
                    ]
            except Exception:
                pass

        msg = result.message
        if available_downloads:
            msg += f" | {len(available_downloads)} files available for download, use aizex_check_downloads to see details"

        return _build_success_response(
            ResponseResult,
            service,
            result.success,
            text=result.text,
            is_partial=result.is_partial,
            message=msg,
            available_downloads=available_downloads if available_downloads else None,
        )
    except Exception as e:
        return _build_error_response(
            ResponseResult,
            service,
            e,
            text="",
            is_partial=False,
            message=f"Failed to get last response: {e}",
        )


@mcp.tool()
async def aizex_wait_and_get(timeout_sec: int = 900) -> WaitAndGetResult:
    """等待回复生成完成并获取完整内容。

    【规则】
    - 只调用一次。拿到结果后展示给用户，不要反复调用。
    - 某些模型（深度思考）可能需要数分钟，耐心等待即可。
    - 如果返回 SESSION_KICKED 或空文本，直接告诉用户，不要重试。
    - 如果回复看起来不完整，也直接展示给用户，由用户决定是否继续。
    - 默认超时 900 秒（15 分钟），可通过 timeout_sec 调整。
    """
    service = get_service_from_context()
    start_time = time.time()

    try:
        result = await service.wait_and_get(timeout_sec)
        wait_time = time.time() - start_time

        # 自动检查下载
        available_downloads = []
        if result.text:
            try:
                check = await service.check_downloads()
                if check.success and check.downloads:
                    available_downloads = [
                        {
                            "index": d.index,
                            "file_name": d.file_name,
                            "file_path": d.file_path,
                            "source": d.source,
                            "text": d.text,
                            "message_index": d.message_index,
                        }
                        for d in check.downloads
                    ]
            except Exception:
                pass  # 下载检测失败不影响主流程

        # 如果有下载文件，在 message 末尾追加提示
        msg = result.message
        if available_downloads:
            msg += f" | {len(available_downloads)} files available for download, use aizex_check_downloads to see details"

        return _build_success_response(
            WaitAndGetResult,
            service,
            result.success,
            text=result.text,
            is_partial=result.is_partial,
            message=msg,
            wait_time_sec=wait_time,
            timeout_reached=False,
            available_downloads=available_downloads if available_downloads else None,
        )
    except (TimeoutError, asyncio.TimeoutError) as e:
        # catch 两种 TimeoutError + refresh 恢复
        wait_time = time.time() - start_time
        logger.warning(
            f"aizex_wait_and_get timed out after {wait_time:.1f}s, "
            f"attempting refresh recovery..."
        )

        # 尝试恢复：refresh 后拿最后一条回复
        recovered_text = ""
        recovered = False
        try:
            await service.refresh_page()
            await asyncio.sleep(3)
            last = await service.get_last_response()
            if last.success and last.text and len(last.text) > 100:
                from src.core.error_classifier import is_error_response

                if not is_error_response(last.text):
                    recovered_text = last.text
                    recovered = True
                    logger.info(
                        f"aizex_wait_and_get: refresh recovery succeeded "
                        f"({len(recovered_text)} chars)"
                    )
        except Exception as recovery_err:
            logger.warning(
                f"aizex_wait_and_get: refresh recovery failed: {recovery_err}"
            )

        if recovered:
            # 恢复成功：返回内容，但标记 timeout_reached=True
            return _build_success_response(
                WaitAndGetResult,
                service,
                True,
                text=recovered_text,
                is_partial=False,
                message=f"Recovered after timeout ({wait_time:.1f}s): "
                f"content retrieved via refresh",
                wait_time_sec=wait_time,
                timeout_reached=True,
                available_downloads=None,
            )
        else:
            # 恢复失败
            return WaitAndGetResult(
                ok=False,
                state=service.state.status.value,
                error=str(e),
                text="",
                is_partial=False,
                message=f"Timed out after {wait_time:.1f}s. "
                f"Try aizex_refresh_page then aizex_get_last_response.",
                wait_time_sec=wait_time,
                timeout_reached=True,
                error_code="TIMEOUT",
                recoverable=True,
                suggested_action="call aizex_refresh_page then aizex_get_last_response",
            )
    except Exception as e:
        wait_time = time.time() - start_time
        return _build_error_response(
            WaitAndGetResult,
            service,
            e,
            text="",
            is_partial=False,
            message=f"Failed during wait_and_get: {e}",
            wait_time_sec=wait_time,
            timeout_reached=False,
        )


@mcp.tool()
async def aizex_list_conversations() -> ConversationListResult:
    """List all conversations visible in the sidebar."""
    service = get_service_from_context()

    try:
        result = await service.list_conversations()

        conv_dicts = []
        for conv in result.conversations:
            conv_dicts.append(
                {
                    "title": conv.title,
                    "conversation_id": conv.conversation_id,
                    "href": conv.href,
                    "is_current": conv.is_current,
                }
            )

        return _build_success_response(
            ConversationListResult,
            service,
            result.success,
            conversations=conv_dicts,
            current_conversation_id=result.current_conversation_id,
            message=result.message,
        )
    except Exception as e:
        return _build_error_response(
            ConversationListResult,
            service,
            e,
            conversations=[],
            message=f"Failed to list conversations: {e}",
        )


@mcp.tool()
async def aizex_select_conversation(
    conversation_id: str = "", title: str = ""
) -> ActionResult:
    """切换到指定对话。用 conversation_id（精确）或 title（模糊）匹配。
    切换后确认返回值成功再做下一步操作。"""
    service = get_service_from_context()

    try:
        result = await service.select_conversation(
            conversation_id=conversation_id, title=title
        )
        return _build_success_response(
            ActionResult,
            service,
            result.success,
            message=result.message,
            details=result.details,
        )
    except Exception as e:
        return _build_error_response(
            ActionResult,
            service,
            e,
            message=f"Failed to select conversation: {e}",
        )


@mcp.tool()
async def aizex_upload_file(file_path: str) -> UploadFileResult:
    """上传文件到当前对话。

    【规则】
    - file_path 必须是 Mac 本地的绝对路径。
    - 上传成功后，调用 aizex_send_message 发送附带的提示词。
    - 如果返回 details.needs_new_chat=true，说明附件已达上限，
      必须先调用 aizex_new_chat 新建对话，再重新上传。
    - 不要在上传失败后自动重试，告诉用户具体错误。
    - 不要在 AI 正在生成时上传文件。
    """
    service = get_service_from_context()

    try:
        result = await service.upload_file(file_path)

        # 先获取基础字段
        base = tool_base_from_state(service, action_success=result.success)

        # 覆盖错误字段（如果上传失败）
        if not result.success:
            if result.details and result.details.get("needs_new_chat"):
                base["error_code"] = "ATTACHMENT_LIMIT"
                base["recoverable"] = True
                base["suggested_action"] = "call aizex_new_chat then retry upload"
                base["error"] = result.message
            elif (
                result.details
                and result.details.get("error_type") == "GENERATION_IN_PROGRESS"
            ):
                base["error_code"] = "GENERATION_IN_PROGRESS"
                base["recoverable"] = True
                base["suggested_action"] = "wait for generation to complete, then retry"
                base["error"] = result.message
            elif (
                result.details and result.details.get("error_type") == "DUPLICATE_FILE"
            ):
                base["error_code"] = "DUPLICATE_FILE"
                base["recoverable"] = False
                base["suggested_action"] = "use a different file or rename the file"
                base["error"] = result.message
            else:
                base["error_code"] = "UNKNOWN"
                base["recoverable"] = False
                base["suggested_action"] = "check file path and page state"
                base["error"] = result.message

        return UploadFileResult(
            **base,
            message=result.message,
            file_name=result.file_name,
            details=result.details,
        )
    except Exception as e:
        return _build_error_response(
            UploadFileResult,
            service,
            e,
            message=f"Failed to upload file: {e}",
        )


@mcp.tool()
async def aizex_check_downloads(scan_all: bool = True) -> CheckDownloadsResult:
    """检查当前页面是否有可下载的文件。

    【参数】
    - scan_all=true（默认）：扫描当前对话中所有 AI 回复，并在返回中标注消息位置
    - scan_all=false：只扫描最后一条 AI 回复

    返回文件列表，每个文件有 index、file_name、file_path、message_index。
    用 aizex_download_file(index) 下载指定文件，index="-1" 下载全部。
    支持逗号和连接号组合下载，如 index="0,2-4,7"。
    """
    service = get_service_from_context()
    try:
        result = await service.check_downloads(scan_all=scan_all)
        dl_dicts = [
            {
                "index": d.index,
                "text": d.text,
                "href": d.href,
                "file_path": d.file_path,
                "file_name": d.file_name,
                "source": d.source,
                "message_index": d.message_index,
            }
            for d in result.downloads
        ]
        return _build_success_response(
            CheckDownloadsResult,
            service,
            result.success,
            downloads=dl_dicts,
            message=result.message,
        )
    except Exception as e:
        return _build_error_response(
            CheckDownloadsResult,
            service,
            e,
            downloads=[],
            message=f"Failed: {e}",
        )


@mcp.tool()
async def aizex_download_file(index: str = "-1") -> DownloadFileResult:
    """下载文件。

    【index 参数格式】
    - "-1" 下载全部检测到的文件
    - "0" 下载第 0 个文件
    - "0,2,5" 用逗号分隔，下载第 0、2、5 个文件
    - "1-3" 用连接号指定范围，下载第 1、2、3 个文件
    - "0,2-4,7" 逗号和连接号可以组合使用

    【规则】
    - 先调用 aizex_check_downloads 查看有哪些文件。
    - 文件保存到 Mac 本地的 downloads 目录。
    - 不要在 AI 还在生成时调用。
    """
    service = get_service_from_context()
    try:
        # 解析 index 参数
        index_str = index.strip()
        if index_str == "-1":
            result = await service.download_all()
        else:
            # 解析逗号和连接号组合
            indices = _parse_index_spec(index_str)
            if len(indices) == 0:
                return _build_error_response(
                    DownloadFileResult,
                    service,
                    ValueError(f"Invalid index format: '{index_str}'"),
                    message=f"Invalid index format: '{index_str}'. Use -1 for all, single number, comma-separated, or range like 1-3",
                )
            elif len(indices) == 1:
                result = await service.download_file(indices[0])
            else:
                result = await service.download_multiple(indices)

        return _build_success_response(
            DownloadFileResult,
            service,
            result.success,
            message=result.message,
            downloaded_count=result.downloaded_count,
            details=result.details,
        )
    except Exception as e:
        return _build_error_response(
            DownloadFileResult,
            service,
            e,
            message=f"Failed: {e}",
        )


def _parse_index_spec(spec: str) -> list:
    """解析下载索引表达式。

    支持格式：
    - "0" → [0]
    - "0,2,5" → [0, 2, 5]
    - "1-3" → [1, 2, 3]
    - "0,2-4,7" → [0, 2, 3, 4, 7]

    注意：不支持负数索引。"-1"（下载全部）在外层已特殊处理，
    不会进入本函数。如果传入 "-2" 等负数，split("-", 1) 会得到
    ["", "2"]，int("") 抛 ValueError，最终返回空列表——这是预期行为。

    返回去重排序后的整数列表。无效输入返回空列表。
    """
    indices = set()
    try:
        parts = spec.split(",")
        for part in parts:
            part = part.strip()
            if not part:
                continue
            if "-" in part:
                # 范围：如 "1-3"
                range_parts = part.split("-", 1)
                start = int(range_parts[0].strip())
                end = int(range_parts[1].strip())
                if start > end:
                    start, end = end, start
                for i in range(start, end + 1):
                    indices.add(i)
            else:
                indices.add(int(part))
        return sorted(indices)
    except (ValueError, IndexError):
        return []


@mcp.tool()
async def aizex_refresh_page() -> ActionResult:
    """刷新当前页面。

    用于以下场景：
    - AI 生成卡住不动时
    - 页面状态异常时
    - wait_and_get 超时后需要重置页面状态

    刷新后可能需要重新发送消息。
    """
    service = get_service_from_context()
    try:
        result = await service.refresh_page()
        return _build_success_response(
            ActionResult,
            service,
            result.success,
            message=result.message,
            details=result.details,
        )
    except Exception as e:
        return _build_error_response(
            ActionResult,
            service,
            e,
            message=f"Failed to refresh page: {e}",
        )


@mcp.tool()
async def aizex_recover_session(timeout_sec: int = 120) -> RecoverSessionResult:
    """恢复被踢的号池 session。

    【警告】会在 Mac 上弹出浏览器窗口进行登录，需要人工在场。
    不要自动调用。检测到 SESSION_KICKED 时告诉用户手动恢复。
    """
    service = get_service_from_context()

    try:
        result = await service.recover_session(timeout_sec=timeout_sec)
        return _build_success_response(
            RecoverSessionResult,
            service,
            result.success,
            new_url=getattr(result, "new_url", getattr(result, "new_base_url", None)),
            cookies=getattr(result, "cookies", None),
        )
    except Exception as e:
        return _build_error_response(
            RecoverSessionResult,
            service,
            e,
            new_url=None,
            cookies=None,
        )


@mcp.tool()
async def aizex_check_credits(force_refresh: bool = False) -> CreditResult:
    """查询当前账户积分余额（通用积分和高级积分）。

    【参数】
    - force_refresh=false（默认）：返回上次缓存的积分，秒级响应
    - force_refresh=true：开独立浏览器实时读取最新积分，耗时约 10-15 秒

    【返回】
    - credits 字段包含 standard_used/total/remaining 和 premium_used/total/remaining
    - 通用积分用于大部分模型（GPT、Claude Sonnet 等）
    - 高级积分仅用于 GPT Pro、Agent、深度研究等标记了 [高级积分] 的模型

    【注意】
    - 首次调用如果没有缓存会自动降级为刷新（会弹出浏览器窗口）
    - recover_session 成功后会自动缓存积分，无需额外调用
    """
    service = get_service_from_context()
    try:
        result = await service.check_credits(force_refresh=force_refresh)
        if result:
            return _build_success_response(
                CreditResult,
                service,
                True,
                credits=result,
                message=f"Credits: standard {result.get('standard_remaining', '?')}/{result.get('standard_total', '?')}, "
                f"premium {result.get('premium_remaining', '?')}/{result.get('premium_total', '?')}",
            )
        else:
            return _build_error_response(
                CreditResult,
                service,
                RuntimeError("Failed to fetch credits"),
                credits=None,
                message="Failed to fetch credits. Try force_refresh=true or run recover_session first.",
            )
    except Exception as e:
        return _build_error_response(
            CreditResult,
            service,
            e,
            credits=None,
            message=f"Failed to check credits: {e}",
        )


# Use FastMCP's own app directly - no Starlette wrapper needed
app = mcp.streamable_http_app()

if __name__ == "__main__":
    import os
    import uvicorn

    port = int(os.environ.get("AIZEX_PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)
