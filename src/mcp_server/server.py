"""FastMCP server for Aizex MCP.

This module exposes AizexService as a FastMCP Streamable HTTP service
with lifespan management for browser resources.
"""

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Optional, Dict, Any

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
    UploadFileResult,
    CheckDownloadsResult,
    DownloadFileResult,
    SendMessageInput,
    SelectModelInput,
    IsGeneratingInput,
    WaitAndGetInput,
    SelectConversationInput,
)

from starlette.applications import Starlette
from starlette.routing import Mount
from contextlib import asynccontextmanager as async_cm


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
            _service = AizexService(settings, selectors, engine, auth, actions, state_machine)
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


def tool_base_from_state(service: AizexService) -> Dict[str, Any]:
    """Create base tool response from service state."""
    snapshot = service.state.snapshot
    return {
        "ok": service.state.status == AizexStatus.READY,
        "state": service.state.status.value,
        "error": snapshot.last_error if snapshot else None,
        # 新增的三个字段，正常情况（无错误）时为 None
        "error_code": None,
        "recoverable": None,
        "suggested_action": None,
    }


def error_fields_from_exception(e: Exception) -> Dict[str, Any]:
    """从异常提取 error_code, recoverable, suggested_action 三个字段。
    
    根据异常类型和 details 映射到标准化的错误代码和恢复建议。
    """
    from src.core.errors import AizexError, ErrorCode
    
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
            suggested_action = "manual intervention required to solve Cloudflare challenge"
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
    elif ("timeout" in error_msg or "超时" in error_msg) and ("goto" in error_msg or "page" in error_msg):
        error_code = "TIMEOUT"
        recoverable = True
        suggested_action = "retry the operation"
    elif "其他地方登录" in error_msg or "session kicked" in error_msg or "登录态异常" in error_msg or "重新登录" in error_msg or "号池重进" in error_msg or "session expired" in error_msg:
        error_code = "SESSION_KICKED"
        recoverable = False
        suggested_action = "call aizex_recover_session"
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
    """Create a new chat session."""
    service = get_service_from_context()
    
    try:
        result = await service.new_chat()
        return ActionResult(
            **tool_base_from_state(service),
            message=result.message,
            details=result.details,
        )
    except Exception as e:
        error_fields = error_fields_from_exception(e)
        return ActionResult(
            ok=False,
            state=service.state.status.value,
            error=str(e),
            message=f"Failed to create new chat: {e}",
            **error_fields,
        )


@mcp.tool()
async def aizex_list_models() -> ModelListResult:
    """List available models."""
    service = get_service_from_context()
    
    try:
        result = await service.list_models()
        
        # Convert ModelInfo objects to dicts
        model_dicts = []
        for model in result.models:
            model_dicts.append({
                "name": model.name,
                "display_name": model.display_name,
                "is_current": model.is_current,
            })
        
        return ModelListResult(
            **tool_base_from_state(service),
            models=model_dicts,
            current_model=result.current_model,
            message=result.message,
        )
    except Exception as e:
        error_fields = error_fields_from_exception(e)
        return ModelListResult(
            ok=False,
            state=service.state.status.value,
            error=str(e),
            models=[],
            current_model=None,
            message=f"Failed to list models: {e}",
            **error_fields,
        )


@mcp.tool()
async def aizex_select_model(model_name: str) -> ActionResult:
    """Select a specific model."""
    service = get_service_from_context()
    
    try:
        result = await service.select_model(model_name)
        return ActionResult(
            **tool_base_from_state(service),
            message=result.message,
            details=result.details,
        )
    except Exception as e:
        error_fields = error_fields_from_exception(e)
        return ActionResult(
            ok=False,
            state=service.state.status.value,
            error=str(e),
            message=f"Failed to select model '{model_name}': {e}",
            **error_fields,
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

    # Server-side cooldown
    now = time.time()
    elapsed = now - _last_send_time
    if elapsed < _SEND_COOLDOWN_SEC:
        wait_time = _SEND_COOLDOWN_SEC - elapsed
        return ActionResult(
            ok=False,
            state=service.state.status.value,
            error=f"Cooldown: wait {wait_time:.1f}s",
            message="发送过快，请稍后再试。不要连续重试。",
            # ★ 必须加上这三个新字段，否则测试 4 过不了
            error_code="SEND_COOLDOWN",
            recoverable=True,
            suggested_action=f"wait {wait_time:.1f} seconds and retry",
        )
    
    try:
        result = await service.send_message(text)
        _last_send_time = time.time()
        return ActionResult(
            **tool_base_from_state(service),
            message=result.message,
            details=result.details,
        )
    except Exception as e:
        error_fields = error_fields_from_exception(e)
        return ActionResult(
            ok=False,
            state=service.state.status.value,
            error=str(e),
            message=f"Failed to send message: {e}",
            **error_fields,
        )


@mcp.tool()
async def aizex_is_generating(use_text_fallback: bool = False) -> GeneratingResult:
    """Check if generation is in progress."""
    service = get_service_from_context()
    
    try:
        result = await service.is_generating(use_text_fallback=use_text_fallback)
        return GeneratingResult(
            **tool_base_from_state(service),
            is_generating=result.is_generating,
            signal_type=result.signal_type,
            partial_text=result.partial_text,
            message=result.message,
        )
    except Exception as e:
        return GeneratingResult(
            ok=False,
            state=service.state.status.value,
            error=str(e),
            is_generating=False,
            signal_type="error",
            message=f"Failed to check generation status: {e}",
        )


@mcp.tool()
async def aizex_get_last_response() -> ResponseResult:
    """Get the last response from the assistant."""
    service = get_service_from_context()
    
    try:
        result = await service.get_last_response()
        return ResponseResult(
            **tool_base_from_state(service),
            text=result.text,
            is_partial=result.is_partial,
            message=result.message,
        )
    except Exception as e:
        error_fields = error_fields_from_exception(e)
        return ResponseResult(
            ok=False,
            state=service.state.status.value,
            error=str(e),
            text="",
            is_partial=False,
            message=f"Failed to get last response: {e}",
            **error_fields,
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
        
        return WaitAndGetResult(
            **tool_base_from_state(service),
            text=result.text,
            is_partial=result.is_partial,
            message=result.message,
            wait_time_sec=wait_time,
            timeout_reached=False,
        )
    except asyncio.TimeoutError as e:
        wait_time = time.time() - start_time
        return WaitAndGetResult(
            ok=False,
            state=service.state.status.value,
            error=str(e),
            text="",
            is_partial=False,
            message=f"Wait timed out after {wait_time:.1f} seconds",
            wait_time_sec=wait_time,
            timeout_reached=True,
        )
    except Exception as e:
        wait_time = time.time() - start_time
        error_fields = error_fields_from_exception(e)
        return WaitAndGetResult(
            ok=False,
            state=service.state.status.value,
            error=str(e),
            text="",
            is_partial=False,
            message=f"Failed during wait_and_get: {e}",
            wait_time_sec=wait_time,
            timeout_reached=False,
            **error_fields,
        )


@mcp.tool()
async def aizex_list_conversations() -> ConversationListResult:
    """List all conversations visible in the sidebar."""
    service = get_service_from_context()

    try:
        result = await service.list_conversations()

        conv_dicts = []
        for conv in result.conversations:
            conv_dicts.append({
                "title": conv.title,
                "conversation_id": conv.conversation_id,
                "href": conv.href,
                "is_current": conv.is_current,
            })

        return ConversationListResult(
            **tool_base_from_state(service),
            conversations=conv_dicts,
            current_conversation_id=result.current_conversation_id,
            message=result.message,
        )
    except Exception as e:
        error_fields = error_fields_from_exception(e)
        return ConversationListResult(
            ok=False,
            state=service.state.status.value,
            error=str(e),
            conversations=[],
            message=f"Failed to list conversations: {e}",
            **error_fields,
        )


@mcp.tool()
async def aizex_select_conversation(conversation_id: str = "", title: str = "") -> ActionResult:
    """切换到指定对话。用 conversation_id（精确）或 title（模糊）匹配。
    切换后确认返回值成功再做下一步操作。"""
    service = get_service_from_context()

    try:
        result = await service.select_conversation(
            conversation_id=conversation_id, title=title
        )
        return ActionResult(
            **tool_base_from_state(service),
            message=result.message,
            details=result.details,
        )
    except Exception as e:
        error_fields = error_fields_from_exception(e)
        return ActionResult(
            ok=False,
            state=service.state.status.value,
            error=str(e),
            message=f"Failed to select conversation: {e}",
            **error_fields,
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
        
        # 构建 error 相关字段
        error_code = None
        recoverable = None
        suggested_action = None
        if not result.success:
            if result.details and result.details.get("needs_new_chat"):
                error_code = "ATTACHMENT_LIMIT"
                recoverable = True
                suggested_action = "call aizex_new_chat then retry upload"
            elif result.details and result.details.get("error_type") == "GENERATION_IN_PROGRESS":
                error_code = "GENERATION_IN_PROGRESS"
                recoverable = True
                suggested_action = "wait for generation to complete, then retry"
            else:
                error_code = "UNKNOWN"
                recoverable = False
                suggested_action = "check file path and page state"
        
        return UploadFileResult(
            ok=result.success,
            state=service.state.status.value,
            error=None if result.success else result.message,
            error_code=error_code,
            recoverable=recoverable,
            suggested_action=suggested_action,
            message=result.message,
            file_name=result.file_name,
            details=result.details,
        )
    except Exception as e:
        return UploadFileResult(
            ok=False,
            state=service.state.status.value,
            error=str(e),
            **error_fields_from_exception(e),
            message=f"Failed to upload file: {e}",
        )


@mcp.tool()
async def aizex_check_downloads() -> CheckDownloadsResult:
    """检查当前页面是否有可下载的文件。

    扫描最后一条 AI 回复和 Aizex 嗅探面板中的下载链接。
    返回文件列表，每个文件有 index。
    用 aizex_download_file(index) 下载指定文件，index=-1 下载全部。
    """
    service = get_service_from_context()
    try:
        result = await service.check_downloads()
        dl_dicts = [
            {"index": d.index, "text": d.text, "href": d.href,
             "file_path": d.file_path, "source": d.source}
            for d in result.downloads
        ]
        return CheckDownloadsResult(
            **tool_base_from_state(service),
            downloads=dl_dicts,
            message=result.message,
        )
    except Exception as e:
        return CheckDownloadsResult(
            ok=False, state=service.state.status.value,
            error=str(e), **error_fields_from_exception(e),
            downloads=[], message=f"Failed: {e}",
        )


@mcp.tool()
async def aizex_download_file(index: int = -1) -> DownloadFileResult:
    """下载文件。index=-1 下载全部，其他值下载指定文件。

    【规则】
    - 先调用 aizex_check_downloads 查看有哪些文件。
    - 文件保存到 Mac 本地的 downloads 目录。
    - 不要在 AI 还在生成时调用。
    """
    service = get_service_from_context()
    try:
        if index == -1:
            result = await service.download_all()
        else:
            result = await service.download_file(index)
        return DownloadFileResult(
            **tool_base_from_state(service),
            message=result.message,
            downloaded_count=result.downloaded_count,
            details=result.details,
        )
    except Exception as e:
        return DownloadFileResult(
            ok=False, state=service.state.status.value,
            error=str(e), **error_fields_from_exception(e),
            message=f"Failed: {e}",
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
        return RecoverSessionResult(
            **tool_base_from_state(service),
            new_url=getattr(result, 'new_url', getattr(result, 'new_base_url', None)),
            cookies=getattr(result, 'cookies', None),
        )
    except Exception as e:
        error_fields = error_fields_from_exception(e)
        return RecoverSessionResult(
            ok=False,
            state=service.state.status.value,
            error=str(e),
            new_url=None,
            cookies=None,
            **error_fields,
        )


# Use FastMCP's own app directly - no Starlette wrapper needed
app = mcp.streamable_http_app()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)