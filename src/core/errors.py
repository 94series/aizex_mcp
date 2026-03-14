"""Exception classes for Aizex MCP."""

from enum import Enum
from typing import Optional


class ErrorCode(str, Enum):
    """标准化的错误代码。"""
    # 可自动恢复
    ATTACHMENT_LIMIT = "ATTACHMENT_LIMIT"       # 附件达上限，需新建对话
    SEND_COOLDOWN = "SEND_COOLDOWN"             # 发送冷却中
    PAGE_NAVIGATION_LOST = "PAGE_NAVIGATION_LOST"  # 页面跳转了
    
    # 需要人工干预
    SESSION_KICKED = "SESSION_KICKED"           # 号池被踢
    CLOUDFLARE_BLOCKED = "CLOUDFLARE_BLOCKED"   # CF 验证
    LOGIN_REQUIRED = "LOGIN_REQUIRED"           # 需要登录
    
    # 操作失败（不应重试）
    SELECTOR_NOT_FOUND = "SELECTOR_NOT_FOUND"   # 选择器失败
    FILE_NOT_FOUND = "FILE_NOT_FOUND"           # 文件不存在
    GENERATION_ERROR = "GENERATION_ERROR"       # AI 回复出错
    TIMEOUT = "TIMEOUT"                         # 超时
    UNKNOWN = "UNKNOWN"                         # 未知错误


class ErrorSeverity(str, Enum):
    LOW = "low"           # 可忽略，信息性的
    MEDIUM = "medium"     # 操作失败，但系统正常
    HIGH = "high"         # 系统可能不正常
    CRITICAL = "critical" # 系统不可用


class AizexError(Exception):
    """Base exception for all Aizex-related errors."""

    def __init__(self, message: str, details: Optional[str] = None):
        super().__init__(message)
        self.message = message
        self.details = details

    def __str__(self) -> str:
        if self.details:
            return f"{self.message}: {self.details}"
        return self.message


class LoginRequiredError(AizexError):
    """Raised when authentication is required but not available."""

    def __init__(self, message: str = "Login required", details: Optional[str] = None):
        super().__init__(message, details)


class LoginFailedError(AizexError):
    """Raised when login attempt fails."""

    def __init__(self, message: str = "Login failed", details: Optional[str] = None):
        super().__init__(message, details)


class SelectorNotFoundError(AizexError):
    """Raised when a CSS selector cannot be found on the page."""

    def __init__(self, selector_key: str, details: Optional[str] = None):
        message = f"Selector not found: {selector_key}"
        super().__init__(message, details)
        self.selector_key = selector_key


class ModelNotFoundError(AizexError):
    """Raised when a requested model is not available."""

    def __init__(self, model_name: str, available_models: Optional[list[str]] = None):
        message = f"Model not found: {model_name}"
        details = None
        if available_models:
            details = f"Available models: {', '.join(available_models)}"
        super().__init__(message, details)
        self.model_name = model_name
        self.available_models = available_models


class ResponseTimeoutError(AizexError):
    """Raised when waiting for a response times out."""

    def __init__(self, timeout_sec: int, details: Optional[str] = None):
        message = f"Response timeout after {timeout_sec} seconds"
        super().__init__(message, details)
        self.timeout_sec = timeout_sec


class PageBrokenError(AizexError):
    """Raised when the page is in an unexpected or broken state."""

    def __init__(self, url: Optional[str] = None, details: Optional[str] = None):
        message = "Page is in a broken state"
        if url:
            message = f"Page at {url} is in a broken state"
        super().__init__(message, details)
        self.url = url


class BrowserStartError(AizexError):
    """Raised when browser fails to start."""

    def __init__(self, details: Optional[str] = None):
        message = "Failed to start browser"
        super().__init__(message, details)


class GenerationInterruptedError(AizexError):
    """Raised when generation is interrupted (e.g., by user)."""

    def __init__(self, details: Optional[str] = None):
        message = "Generation was interrupted"
        super().__init__(message, details)


class InvalidStateError(AizexError):
    """Raised when an invalid state transition is attempted."""

    def __init__(self, from_state: str, to_state: str, details: Optional[str] = None):
        message = f"Invalid state transition from {from_state} to {to_state}"
        super().__init__(message, details)
        self.from_state = from_state
        self.to_state = to_state