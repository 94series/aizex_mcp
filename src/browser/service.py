"""Service orchestration layer for Aizex MCP.

This module implements the AizexService class that coordinates browser engine,
authentication, actions, and state management with proper locking and error handling.
"""

import asyncio
import logging
import time
import traceback
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any, Callable, Awaitable

logger = logging.getLogger(__name__)

from playwright.async_api import Page

from src.core.settings import Settings
from src.core.errors import (
    AizexError,
    LoginRequiredError,
    LoginFailedError,
    SelectorNotFoundError,
)
from src.browser.state import StateMachine, AizexStatus, RuntimeSnapshot
from src.browser.selectors import SelectorManager
from src.browser.engine import BrowserEngine
from src.browser.auth import LoginManager
from src.browser.actions import (
    BrowserActions,
    ActionResult,
    ModelListResult,
    GeneratingResult,
    ResponseResult,
    ConversationListResult,
    UploadResult,
    CheckDownloadsResult,
    DownloadActionResult,
    DownloadLinkInfo,
)
from src.mcp_server.schemas import HealthResult
from src.browser.recovery import SessionRecovery, RecoveryResult
from src.browser.page_sentinel import PageSentinel, PageDiagnosis


class AizexService:
    """Orchestrates browser operations with locking and error recovery.
    
    This service layer coordinates the lower-level components (engine, auth, actions)
    and provides serialized access, state management, and the wait_and_get pattern
    with short-lock cycles.
    """
    
    def __init__(
        self,
        settings: Settings,
        selectors: SelectorManager,
        engine: BrowserEngine,
        auth: LoginManager,
        actions: BrowserActions,
        state: StateMachine,
    ) -> None:
        """Initialize the service.
        
        Args:
            settings: Application settings
            selectors: Selector manager
            engine: Browser engine
            auth: Login manager
            actions: Browser actions
            state: State machine
        """
        self.settings = settings
        self.selectors = selectors
        self.engine = engine
        self.auth = auth
        self.actions = actions
        self.state = state
        
        # Lock for serializing access to browser operations
        self._lock = asyncio.Lock()
        
        # Track service startup time
        self._startup_time: Optional[float] = None
        
        # Ensure directories exist
        self.settings.ensure_directories()
        
        # Session recovery
        self._recovery = SessionRecovery(settings)
        self._last_recovery_time: Optional[float] = None
        self._recovery_lock = asyncio.Lock()
        self._session_valid: bool = True
        
        # Page sentinel for error detection
        self._sentinel = PageSentinel(settings)
    
    async def startup(self) -> None:
        """Start the service.
        
        Starts the browser engine and ensures we have a logged-in page.
        """
        if self._startup_time is not None:
            return  # Already started
        
        self._startup_time = time.time()
        
        try:
            # Start browser engine
            await self.engine.start()
            page = await self.engine.get_page()
            
            # 先导航到对话页面，persistent context 的 cookie 会自动生效
            current_url = page.url
            if not current_url or current_url == 'about:blank' or 'memofun' not in current_url:
                try:
                    await page.goto(self.settings.chat_url, wait_until='domcontentloaded', timeout=60000)
                except Exception:
                    pass
                import asyncio
                await asyncio.sleep(3)
            
            # 现在检查是否已登录
            try:
                if await self.auth.is_logged_in(page):
                    self.state.transition_to(AizexStatus.READY)
                else:
                    # cookie 失效，尝试登录
                    await self.auth.ensure_logged_in(page)
                    self.state.transition_to(AizexStatus.READY)
            except Exception as auth_error:
                logger.warning(f"Startup auth/navigation failed (session may need recovery): {auth_error}")
                # Start in READY state anyway so recovery tool can be called
                self._session_valid = False
                self.state.transition_to(AizexStatus.READY)
            
        except Exception as e:
            self.state.transition_to(AizexStatus.ERROR, str(e))
            await self.capture_debug_bundle("startup")
            raise
    
    async def shutdown(self) -> None:
        """Shutdown the service.
        
        Stops the browser engine and cleans up resources.
        """
        try:
            await self.engine.stop()
        except Exception as e:
            # Log but don't raise during shutdown
            print(f"Error during engine shutdown: {e}")
        
        self._startup_time = None
        self.state.transition_to(AizexStatus.ERROR, "Service shutdown")
    
    async def ensure_ready_page(self) -> Page:
        """Ensure we have a ready page for operations.
        
        Returns a page that is logged in and ready for interaction.
        Automatically handles login requirements.
        
        Returns:
            A ready Playwright page.
            
        Raises:
            LoginRequiredError: If login is required but cannot be completed.
            AizexError: If the browser is not in a usable state.
        """
        # Ensure browser is started
        if not self.engine.is_started():
            await self.engine.start()
        
        # Get the page
        page = await self.engine.get_page()
        
        # If session is known to be invalid, skip auth check
        # (recovery tool will handle re-authentication)
        if not self._session_valid:
            return page
        
        # 先导航到对话页面，persistent context 的 cookie 会自动生效
        current_url = page.url
        if not current_url or current_url == 'about:blank' or 'memofun' not in current_url:
            try:
                await page.goto(self.settings.chat_url, wait_until='domcontentloaded', timeout=60000)
            except Exception:
                pass
            import asyncio
            await asyncio.sleep(3)
        
        # 现在检查是否已登录
        if await self.auth.is_logged_in(page):
            # 已登录，确保状态正确
            if self.state.status != AizexStatus.READY:
                self.state.transition_to(AizexStatus.READY)
        else:
            # 未登录，需要登录
            await self.auth.ensure_logged_in(page)
            self.state.transition_to(AizexStatus.READY)
        
        return page
    
    async def health(self) -> HealthResult:
        """Get service health status.
        
        This is a non-blocking health check that returns current state
        and basic page information without acquiring long locks.
        
        Returns:
            HealthResult with current status.
        """
        # Get current state snapshot
        snapshot = self.state.snapshot
        
        # Try to get page URL without blocking
        page_url = None
        try:
            # Use a short timeout to avoid blocking
            if self.engine.is_started():
                # We don't acquire lock here to avoid blocking
                # Just try to get URL with a short timeout
                page = await asyncio.wait_for(
                    self.engine.get_page(),
                    timeout=0.5
                )
                page_url = page.url
        except (asyncio.TimeoutError, Exception):
            # If we can't get the URL quickly, just skip it
            pass
        
        # Calculate uptime
        uptime_sec = None
        if self._startup_time is not None:
            uptime_sec = time.time() - self._startup_time
        
        return HealthResult(
            ok=self.state.status == AizexStatus.READY,
            state=self.state.status.value,
            error=snapshot.last_error,
            snapshot=snapshot.to_dict() if snapshot else None,
            page_url=page_url,
            uptime_sec=uptime_sec,
        )
    
    @asynccontextmanager
    async def run_locked(self, action_name: str):
        """Context manager for running actions with locking.
        
        Acquires the service lock, ensures a ready page, and handles
        error recovery. Should be used for all atomic actions.
        
        Args:
            action_name: Name of the action for debugging.
            
        Yields:
            A ready page for the action to use.
        """
        # Acquire lock
        async with self._lock:
            try:
                # Ensure we have a ready page
                page = await self.ensure_ready_page()
                
                # ★ 新增：操作前检查
                try:
                    diagnosis = await self._sentinel.pre_check(page)
                    if not diagnosis.healthy:
                        if diagnosis.needs_navigation:
                            # 尝试自动恢复：重新导航到聊天页
                            logger.warning(f"Pre-check failed, attempting navigation recovery: {diagnosis.issues}")
                            try:
                                await page.goto(self.settings.chat_url, wait_until='domcontentloaded', timeout=30000)
                                await asyncio.sleep(3)
                                # 重新检查
                                diagnosis2 = await self._sentinel.pre_check(page)
                                if not diagnosis2.healthy:
                                    raise AizexError(
                                        f"Page unhealthy after navigation: {diagnosis2.issues}",
                                        details=diagnosis2.error_code,
                                    )
                            except Exception as nav_error:
                                raise AizexError(
                                    f"Navigation recovery failed: {nav_error}",
                                    details=diagnosis.error_code,
                                )
                        elif diagnosis.needs_recovery:
                            # 不可自动恢复，直接抛出
                            raise AizexError(
                                f"Page requires manual recovery: {diagnosis.issues}",
                                details=diagnosis.error_code,
                            )
                except Exception as sentinel_error:
                    # sentinel 的任何异常都不能阻塞主流程
                    logger.warning(f"PageSentinel pre_check failed, continuing anyway: {sentinel_error}")
                    # 出错时当作 healthy 继续
                
                # Transition to BUSY state for the action
                self.state.transition_to(AizexStatus.BUSY, f"Running {action_name}")
                
                yield page
                
                # ★ 新增：操作后检查
                try:
                    post_diag = await self._sentinel.post_check(page, action_name)
                    if not post_diag.healthy:
                        logger.warning(f"Post-check warning after {action_name}: {post_diag.issues}")
                        # 不抛异常，只记录。具体处理由各 action 的返回值负责。
                except Exception as sentinel_error:
                    # sentinel 的任何异常都不能阻塞主流程
                    logger.warning(f"PageSentinel post_check failed: {sentinel_error}")
                    # 出错时忽略，继续正常流程
                
                # If we get here without exception, transition back to READY
                self.state.transition_to(AizexStatus.READY)
                
            except LoginRequiredError as e:
                self.state.transition_to(AizexStatus.LOGIN_REQUIRED, str(e))
                await self.capture_debug_bundle(action_name)
                raise
                
            except Exception as e:
                self.state.transition_to(AizexStatus.ERROR, str(e))
                await self.capture_debug_bundle(action_name)
                raise
    
    async def _short_lock_check(self) -> tuple[bool, Optional[str]]:
        """Perform a short-lock check for generation status.
        
        Acquires lock briefly to check if generation is in progress
        and get current text snapshot.
        
        Returns:
            Tuple of (is_generating, snapshot_text)
        """
        async with self._lock:
            try:
                page = await self.ensure_ready_page()
                
                # Check immediate signals
                is_generating, signal_type = await self.actions._has_immediate_generation_signal(page)
                
                if is_generating:
                    # Get partial text
                    partial_text = await self.actions._peek_last_response_text(page)
                    return True, partial_text
                else:
                    # Get current text snapshot
                    snapshot_text = await self.actions._peek_last_response_text(page)
                    return False, snapshot_text
                    
            except Exception:
                # If we can't check, assume not generating
                return False, None
    
    async def wait_and_get(self, timeout_sec: int = 900) -> ResponseResult:
        """Wait for generation to complete and get the response.
        
        Implements the short-lock pattern:
        1. Brief lock to check status and get text snapshot
        2. Release lock and sleep if generating
        3. Brief lock again to confirm stability
        4. Compare text snapshots to detect changes
        
        Args:
            timeout_sec: Maximum time to wait in seconds.
            
        Returns:
            ResponseResult with the final response text.
        """
        start_time = time.time()
        poll_interval = self.settings.poll_interval_ms / 1000.0
        stability_window = self.settings.text_stability_window_ms / 1000.0
        
        last_partial_text = None
        
        while time.time() - start_time < timeout_sec:
            # Step A: Short lock check
            is_generating, snapshot_text = await self._short_lock_check()
            
            if is_generating:
                # Step B: Generation in progress, release lock and sleep
                last_partial_text = snapshot_text
                await asyncio.sleep(poll_interval)
                continue
            
            # Step C: Not generating, release lock and wait for stability
            snapshot_text_1 = snapshot_text
            await asyncio.sleep(stability_window)
            
            # Step D: Second short lock check
            is_generating_2, snapshot_text_2 = await self._short_lock_check()
            
            if is_generating_2:
                # Generation resumed, continue waiting
                await asyncio.sleep(poll_interval)
                continue
            
            # Step E: Compare text snapshots
            if snapshot_text_1 == snapshot_text_2:
                # Text is stable, get the final response
                async with self._lock:
                    page = await self.ensure_ready_page()
                    result = await self.actions.get_last_response()
                    
                    # Check if session was kicked
                    if await self.check_and_recover_response(result.text):
                        from src.browser.actions import ResponseResult
                        return ResponseResult(
                            success=False,
                            text="",
                            is_partial=False,
                            message=(
                                "SESSION_KICKED: 号池 session 已失效。"
                                "请调用 aizex_recover_session 工具恢复。"
                            ),
                        )
                    
                    return result
            else:
                # Text changed, still updating
                await asyncio.sleep(poll_interval)
                continue
        
        # Timeout
        raise TimeoutError(
            f"wait_and_get timed out after {timeout_sec} seconds. "
            f"Last partial text: {last_partial_text}"
        )
    
    async def capture_debug_bundle(self, action_name: str) -> None:
        """Capture debug information when an error occurs.
        
        Saves screenshot and HTML to the artifacts directory.
        
        Args:
            action_name: Name of the action that failed.
        """
        try:
            if not self.engine.is_started():
                return
            
            page = await self.engine.get_page()
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename_base = f"{action_name}_{timestamp}"
            
            # Take screenshot
            screenshot_path = self.settings.browser_artifacts_dir / f"{filename_base}.png"
            await page.screenshot(path=str(screenshot_path), full_page=True)
            
            # Save HTML
            html_path = self.settings.browser_artifacts_dir / f"{filename_base}.html"
            html_content = await page.content()
            with open(html_path, "w", encoding="utf-8") as f:
                f.write(html_content)
                
        except Exception as e:
            # Don't let debug capture failures affect the main error
            print(f"Failed to capture debug bundle: {e}")
    
    # Convenience methods that wrap atomic actions with run_locked
    
    async def new_chat(self) -> ActionResult:
        """Create a new chat session."""
        async with self.run_locked("new_chat") as page:
            return await self.actions.new_chat()
    
    async def list_models(self) -> ModelListResult:
        """List available models."""
        async with self.run_locked("list_models") as page:
            return await self.actions.list_models()
    
    async def select_model(self, model_name: str) -> ActionResult:
        """Select a specific model."""
        async with self.run_locked("select_model") as page:
            return await self.actions.select_model(model_name)
    
    async def send_message(self, text: str) -> ActionResult:
        """Send a message to the chat."""
        async with self.run_locked("send_message") as page:
            return await self.actions.send_message(text)
    
    async def is_generating(self, *, use_text_fallback: bool = False) -> GeneratingResult:
        """Check if generation is in progress."""
        async with self.run_locked("is_generating") as page:
            return await self.actions.is_generating(use_text_fallback=use_text_fallback)
    
    async def get_last_response(self) -> ResponseResult:
        """Get the last response."""
        async with self.run_locked("get_last_response") as page:
            return await self.actions.get_last_response()
    
    async def list_conversations(self) -> ConversationListResult:
        """List conversations in sidebar."""
        async with self.run_locked("list_conversations") as page:
            return await self.actions.list_conversations()

    async def select_conversation(self, conversation_id: str = "", title: str = "") -> ActionResult:
        """Select a conversation by ID or title."""
        async with self.run_locked("select_conversation") as page:
            return await self.actions.select_conversation(
                conversation_id=conversation_id, title=title
            )
    
    async def upload_file(self, file_path: str) -> UploadResult:
        """上传文件，带锁。"""
        from src.browser.actions import UploadResult
        async with self.run_locked("upload_file") as page:
            return await self.actions.upload_file(file_path)
    
    # Session recovery methods
    
    def _is_kicked_response(self, text: str) -> bool:
        """Check if response text indicates a kicked session.
        
        Aizex pool sessions can be kicked when someone else logs in.
        The response will contain a specific message.
        """
        if not text:
            return False
        
        # 检查多个登录态异常关键词
        kicked_keywords = [
            "其他地方登录",
            "号池重进",
            "登录态异常",
            "重新登录",
            "session expired"
        ]
        
        return any(keyword in text for keyword in kicked_keywords)
    
    async def recover_session(self, timeout_sec: int = 120) -> RecoveryResult:
        """Perform session recovery via pool re-entry.
        
        This opens a non-headless browser, goes through Cloudflare,
        logs in via Authing, selects a pool, and returns new URL + cookies.
        """
        async with self._recovery_lock:
            # Rate limit: don't recover more than once per 5 minutes
            now = time.time()
            if self._last_recovery_time and (now - self._last_recovery_time) < 300:
                return RecoveryResult(
                    success=False,
                    message="Recovery attempted too soon after previous recovery",
                )
            
            try:
                result = await self._recovery.recover(timeout_sec=timeout_sec)
                if result.success:
                    # Update settings with new URL
                    self.settings.update_base_url(result.new_base_url)
                    self._last_recovery_time = now
                    
                    # Adopt the recovered browser context directly
                    try:
                        if result.browser_context and result.browser_page and result.playwright_instance:
                            await self.engine.adopt_context(
                                new_context=result.browser_context,
                                new_page=result.browser_page,
                                new_playwright=result.playwright_instance
                            )
                            self._session_valid = True
                            result.message += f" | Browser context adopted, chat ready at {result.new_base_url}"
                        else:
                            result.message += f" | Recovery succeeded but no browser context returned"
                            logger.warning("Recovery succeeded but no browser context returned")
                    except Exception as e:
                        result.message += f" | Browser adoption error: {e}"
                        logger.error(f"Recovery browser adoption failed: {e}")
                    
                return result
            except Exception as e:
                return RecoveryResult(
                    success=False,
                    message=f"Recovery failed: {e}",
                )
    
    async def check_and_recover_response(self, text: str) -> bool:
        """Check if response indicates kicked session.
        
        Returns True if kicked. Does NOT auto-recover.
        The caller should return SESSION_KICKED error to the user,
        who can then call aizex_recover_session explicitly.
        """
        if self._is_kicked_response(text):
            self._session_valid = False
            logger.warning("Session kicked detected in response text")
            return True
        return False

    async def check_downloads(self) -> CheckDownloadsResult:
        """检查当前页面是否有可下载的文件。"""
        async with self.run_locked("check_downloads") as page:
            return await self.actions.check_downloads()

    async def download_file(self, index: int) -> DownloadActionResult:
        """下载指定索引的文件。"""
        async with self.run_locked("download_file") as page:
            return await self.actions.click_download(index)

    async def download_all(self) -> DownloadActionResult:
        """下载所有检测到的文件。"""
        async with self.run_locked("download_all") as page:
            return await self.actions.download_all()