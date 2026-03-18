"""Pydantic schemas for MCP server responses.

This module defines the unified response structures for all MCP tools.
"""

from typing import Optional, List, Dict, Any, Literal
from pydantic import BaseModel, Field

from src.browser.state import AizexStatus


class ToolBase(BaseModel):
    """Base class for all tool responses."""
    ok: bool = Field(description="Whether the operation succeeded")
    state: Literal["READY", "BUSY", "LOGIN_REQUIRED", "ERROR"] = Field(
        description="Current service state"
    )
    error: Optional[str] = Field(
        default=None,
        description="Error message if operation failed"
    )
    
    # 新增：结构化错误信息
    error_code: Optional[str] = Field(
        default=None,
        description="机器可读的错误代码，如 ATTACHMENT_LIMIT, SESSION_KICKED"
    )
    recoverable: Optional[bool] = Field(
        default=None,
        description="此错误是否可以自动恢复。true=可重试，false=需人工干预，null=无错误"
    )
    suggested_action: Optional[str] = Field(
        default=None,
        description="建议的恢复操作，如 'call aizex_new_chat then retry'"
    )
    session_model: Optional[str] = Field(
        default=None,
        description="Currently selected model name in this session, null if unknown"
    )
    session_conversation_id: Optional[str] = Field(
        default=None,
        description="Current conversation ID from page URL in this session, null if unknown"
    )


class HealthResult(ToolBase):
    """Health check result."""
    page_url: Optional[str] = Field(
        default=None,
        description="Current page URL if available"
    )
    uptime_sec: Optional[float] = Field(
        default=None,
        description="Service uptime in seconds"
    )
    snapshot: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Current runtime snapshot"
    )


class ActionResult(ToolBase):
    """Result of an action that doesn't return specific data."""
    message: str = Field(description="Human-readable result message")
    details: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Additional details about the action"
    )


class ModelInfo(BaseModel):
    """Information about a model."""
    name: str = Field(description="Model identifier")
    display_name: str = Field(description="Human-readable model name")
    is_current: bool = Field(
        default=False,
        description="Whether this model is currently selected"
    )
    cost_multiplier: float = Field(
        default=1.0,
        description="积分倍率，如 4.0 表示一次消耗 4.0 积分。默认 1.0"
    )
    credit_type: str = Field(
        default="standard",
        description="积分类型: standard（通用积分）或 premium（高级积分）"
    )


class ModelListResult(ToolBase):
    """Result of list_models action."""
    models: List[ModelInfo] = Field(
        default_factory=list,
        description="List of available models"
    )
    current_model: Optional[str] = Field(
        default=None,
        description="Name of currently selected model"
    )
    message: str = Field(
        default="",
        description="Human-readable result message"
    )


class GeneratingResult(ToolBase):
    """Result of is_generating action."""
    is_generating: bool = Field(
        description="Whether generation is in progress"
    )
    signal_type: str = Field(
        description="Type of signal detected: 'stop_button', 'streaming_indicator', 'text_fallback', 'none'"
    )
    partial_text: Optional[str] = Field(
        default=None,
        description="Partial response text if generation is in progress"
    )
    message: str = Field(
        default="",
        description="Human-readable result message"
    )


class ResponseResult(ToolBase):
    """Result of get_last_response action."""
    text: str = Field(
        default="",
        description="The response text"
    )
    is_partial: bool = Field(
        default=False,
        description="Whether this is a partial response"
    )
    message: str = Field(
        default="",
        description="Human-readable result message"
    )
    available_downloads: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description="List of downloadable files detected in the response, if any"
    )


class WaitAndGetResult(ResponseResult):
    """Result of wait_and_get action."""
    wait_time_sec: Optional[float] = Field(
        default=None,
        description="Time spent waiting for generation"
    )
    timeout_reached: bool = Field(
        default=False,
        description="Whether the wait timed out"
    )
    available_downloads: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description="List of downloadable files detected in the response, if any"
    )


class ConversationInfo(BaseModel):
    """Information about a conversation."""
    title: str = Field(description="Conversation title")
    conversation_id: str = Field(description="Conversation UUID")
    href: str = Field(description="Conversation URL path")
    is_current: bool = Field(
        default=False,
        description="Whether this is the currently active conversation"
    )


class ConversationListResult(ToolBase):
    """Result of list_conversations action."""
    conversations: List[ConversationInfo] = Field(
        default_factory=list,
        description="List of conversations"
    )
    current_conversation_id: Optional[str] = Field(
        default=None,
        description="ID of current conversation"
    )
    message: str = Field(
        default="",
        description="Human-readable result message"
    )


# Input schemas for tool parameters
class SendMessageInput(BaseModel):
    """Input for send_message tool."""
    text: str = Field(description="Message text to send")


class SelectModelInput(BaseModel):
    """Input for select_model tool."""
    model_name: str = Field(description="Name of model to select")


class IsGeneratingInput(BaseModel):
    """Input for is_generating tool."""
    use_text_fallback: bool = Field(
        default=False,
        description="Whether to use text change detection as fallback"
    )


class WaitAndGetInput(BaseModel):
    """Input for wait_and_get tool."""
    timeout_sec: int = Field(
        default=900,
        ge=1,
        le=3600,
        description="Maximum time to wait in seconds (1-3600)"
    )


class SelectConversationInput(BaseModel):
    """Input for select_conversation tool."""
    conversation_id: str = Field(
        default="",
        description="UUID of the conversation to switch to"
    )
    title: str = Field(
        default="",
        description="Title substring to search for (used if conversation_id is empty)"
    )


class UploadFileResult(ToolBase):
    """Result of file upload."""
    message: str = Field(default="", description="Human-readable result message")
    file_name: str = Field(default="", description="Name of uploaded file")
    details: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Additional details, e.g. needs_new_chat=true if attachment limit reached"
    )


class DownloadLinkInfoSchema(BaseModel):
    index: int = Field(description="Download link index, use in aizex_download_file")
    text: str = Field(description="Button/link text")
    href: str = Field(default="", description="URL if available")
    file_path: str = Field(default="", description="Extracted file path")
    file_name: str = Field(default="", description="Extracted file name, e.g. hello.py")
    source: str = Field(description="Where found: reply or sniff_panel")
    message_index: int = Field(default=-1, description="Assistant message index (0=first message, -1=sniff panel)")


class CheckDownloadsResult(ToolBase):
    downloads: List[DownloadLinkInfoSchema] = Field(default_factory=list)
    message: str = Field(default="")


class DownloadFileResult(ToolBase):
    message: str = Field(default="")
    downloaded_count: int = Field(default=0)
    details: Optional[Dict[str, Any]] = Field(default=None)


class RecoverSessionResult(ToolBase):
    """Result of session recovery via pool re-entry."""
    new_url: Optional[str] = Field(
        default=None,
        description="New chat URL after pool recovery"
    )
    cookies: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description="Cookies obtained from the new session"
    )


class CreditResult(ToolBase):
    """积分查询结果。"""
    credits: Optional[Dict[str, Any]] = Field(
        default=None,
        description="积分信息: standard_used, standard_total, standard_remaining, premium_used, premium_total, premium_remaining, fetched_at"
    )
    message: str = Field(default="", description="Human-readable result message")