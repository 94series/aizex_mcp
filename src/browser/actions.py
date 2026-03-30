"""Browser actions for Aizex MCP.

This module implements the 6 atomic actions that interact with the Aizex web interface.
All actions are asynchronous and follow the selector-based approach defined in the design.
"""

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Optional, List, Tuple, Dict, Any

logger = logging.getLogger(__name__)

from playwright.async_api import Page, Locator

from src.core.errors import (
    AizexError,
    SelectorNotFoundError,
    ModelNotFoundError,
)
from src.browser.state import StateMachine, AizexStatus, RuntimeSnapshot
from src.browser.selectors import SelectorManager
from src.browser.engine import BrowserEngine


@dataclass
class ActionResult:
    """Result of an action that doesn't return specific data."""

    success: bool
    message: str
    details: Optional[Dict[str, Any]] = None


@dataclass
class ModelInfo:
    """Information about a model."""

    name: str
    display_name: str
    is_current: bool = False
    cost_multiplier: float = 1.0  # 从菜单文本 [4.0x] 提取，默认 1.0
    credit_type: str = "standard"  # "standard" | "premium"，从 [高级积分] 提取


@dataclass
class ModelListResult:
    """Result of list_models action."""

    success: bool
    models: List[ModelInfo]
    current_model: Optional[str] = None
    message: str = ""


@dataclass
class GeneratingResult:
    """Result of is_generating action."""

    is_generating: bool
    signal_type: str  # "stop_button", "streaming_indicator", "text_fallback", "none"
    partial_text: Optional[str] = None
    message: str = ""


@dataclass
class ResponseResult:
    """Result of get_last_response action."""

    success: bool
    text: str
    is_partial: bool = False
    message: str = ""


@dataclass
class ConversationInfo:
    """Information about a conversation."""

    title: str
    conversation_id: str
    href: str
    is_current: bool = False


@dataclass
class ConversationListResult:
    """Result of list_conversations action."""

    success: bool
    conversations: List[ConversationInfo]
    current_conversation_id: Optional[str] = None
    message: str = ""


@dataclass
class UploadResult:
    """Result of file upload action."""

    success: bool
    message: str
    file_name: str = ""
    details: Optional[Dict[str, Any]] = None


@dataclass
class DownloadLinkInfo:
    """一个可下载文件的信息。"""

    index: int
    text: str
    href: str
    file_path: str
    file_name: str  # 从 file_path 或 href 中提取的文件名，如 "hello.py"
    source: str  # "reply" | "sniff_panel"
    message_index: int = (
        -1
    )  # 该下载链接所在的 assistant 消息序号（0=第一条，-1=嗅探面板）


@dataclass
class CheckDownloadsResult:
    success: bool
    downloads: List[DownloadLinkInfo]
    message: str


@dataclass
class DownloadActionResult:
    success: bool
    message: str
    downloaded_count: int = 0
    details: Optional[Dict[str, Any]] = None


class BrowserActions:
    """Implements the 6 atomic actions for interacting with Aizex.

    This class provides the low-level operations that directly interact with
    the browser page using CSS selectors. It does not handle locking, retries,
    or state management beyond what's needed for the immediate action.
    """

    # 分组入口关键词 — 文本包含这些关键词的 menuitem 是分组入口，不是真正的模型
    GROUP_ENTRY_KEYWORDS = ["系列", "更多模型", "香蕉模型", "ChatGPT API"]

    def __init__(
        self,
        engine: BrowserEngine,
        selectors: SelectorManager,
        state: StateMachine,
    ) -> None:
        """Initialize the browser actions.

        Args:
            engine: Browser engine for page access
            selectors: Selector manager for CSS selectors
            state: State machine for status tracking
        """
        self.engine = engine
        self.selectors = selectors
        self.state = state

    async def _get_page(self) -> Page:
        """Get the current page from the engine.

        Returns:
            The current Playwright page.

        Raises:
            AizexError: If the browser is not started.
        """
        if not self.engine.is_started():
            raise AizexError("Browser engine not started")
        return await self.engine.get_page()

    def _is_group_entry(self, text: str) -> bool:
        """判断一个 menuitem 文本是否是分组入口。"""
        for keyword in self.GROUP_ENTRY_KEYWORDS:
            if keyword in text:
                return True
        return False

    @staticmethod
    def _parse_model_meta(raw: str) -> tuple:
        """从模型菜单文本中提取倍率和积分类型。

        例如：
        - "GPT-5.4 Pro ...［高级积分］［4.0x" → (4.0, "premium")
        - "Claude Sonnet 4.5 ... [4.5x" → (4.5, "standard")
        - "GPT-4o 快速通用模型" → (1.0, "standard")

        Returns:
            (cost_multiplier, credit_type) 元组
        """
        import re

        # 提取倍率：匹配 [4.0x] 或 ［4.5x 等格式
        m = re.search(r"(\d+\.?\d*)\s*x", raw, re.IGNORECASE)
        cost_multiplier = float(m.group(1)) if m else 1.0

        # 提取积分类型：包含"高级积分"则为 premium
        credit_type = "premium" if "高级积分" in raw else "standard"

        return cost_multiplier, credit_type

    async def _open_model_menu(self, page: Page) -> int:
        """打开模型下拉菜单并返回 menuitem 总数。

        Returns:
            当前 menuitem 总数（正常应为 base_count，约 13）。
            如果菜单打不开返回 0。
        """
        try:
            await self.selectors.click(page, "model_selector")
        except SelectorNotFoundError:
            return 0
        await asyncio.sleep(1)
        items_loc = self.selectors.locator(page, "model_option_items")
        return await items_loc.count()

    async def _close_model_menu(self, page: Page) -> None:
        """关闭模型下拉菜单。只在菜单确实开着时才按 Escape。"""
        try:
            items_loc = self.selectors.locator(page, "model_option_items")
            count = await items_loc.count()
            if count > 3:
                await page.keyboard.press("Escape")
                await asyncio.sleep(0.5)
                # 二次确认
                count2 = await items_loc.count()
                if count2 > 3:
                    await page.keyboard.press("Escape")
                    await asyncio.sleep(0.5)
        except Exception:
            pass

    async def new_chat(self) -> ActionResult:
        """Create a new chat session.

        Clicks the new chat button to start a fresh conversation.

        Returns:
            ActionResult indicating success or failure.
        """
        try:
            page = await self._get_page()

            # Click the new chat button
            await self.selectors.click(page, "new_chat_button")

            # Update state to reflect new chat
            self.state.update_last_response("")
            self.state.set_current_model(None)
            return ActionResult(
                success=True,
                message="New chat created successfully",
            )

        except SelectorNotFoundError as e:
            return ActionResult(
                success=False,
                message="Failed to create new chat: new chat button not found",
                details={"error": str(e)},
            )
        except Exception as e:
            return ActionResult(
                success=False,
                message=f"Failed to create new chat: {str(e)}",
                details={"error": str(e)},
            )

    async def list_models(self) -> ModelListResult:
        """List all available models, including those inside accordion submenus.

        Strategy: scan top-level items first, then for EACH group entry,
        do a completely independent open → click → scan → close cycle.
        This avoids state leaking between groups.
        """
        page = await self._get_page()
        all_models: List[ModelInfo] = []

        try:
            # ========== 阶段 1：扫描一级菜单，分类顶级模型和分组入口 ==========
            base_count = await self._open_model_menu(page)
            if base_count == 0:
                return ModelListResult(
                    success=False,
                    models=[],
                    message="Model selector not found",
                )

            items_loc = self.selectors.locator(page, "model_option_items")
            group_texts: List[str] = []  # 保存分组入口的原始文本

            for i in range(base_count):
                item = items_loc.nth(i)
                raw = (await item.text_content() or "").strip()
                if not raw:
                    continue
                if self._is_group_entry(raw):
                    group_texts.append(raw)
                else:
                    # 检测是否有SVG子元素（checkmark图标）
                    has_svg = await item.locator("svg").count() > 0
                    cost_multiplier, credit_type = self._parse_model_meta(raw)
                    all_models.append(
                        ModelInfo(
                            name=raw,
                            display_name=raw,
                            is_current=has_svg,
                            cost_multiplier=cost_multiplier,
                            credit_type=credit_type,
                        )
                    )

            await self._close_model_menu(page)
            logger.info(
                f"一级扫描完成: {len(all_models)} 个顶级模型, {len(group_texts)} 个分组入口"
            )

            # ========== 阶段 2：逐个分组独立扫描 ==========
            for g_text in group_texts:
                # 每个分组都完全独立：打开 → 找到分组 → 点击 → 扫描新增项 → 关闭
                count_before = await self._open_model_menu(page)
                if count_before == 0:
                    logger.warning(f"扫描分组 '{g_text[:20]}' 时菜单打不开，跳过")
                    continue

                items_loc = self.selectors.locator(page, "model_option_items")

                # 用文本匹配找到这个分组入口并点击（不依赖上次保存的 index）
                clicked = False
                for i in range(count_before):
                    item_text = (await items_loc.nth(i).text_content() or "").strip()
                    # 用分组原始文本的前 15 个字符做匹配（避免因展开导致文本变化）
                    if g_text[:15] in item_text:
                        await items_loc.nth(i).scroll_into_view_if_needed()
                        await asyncio.sleep(0.2)
                        await items_loc.nth(i).click()
                        clicked = True
                        break

                if not clicked:
                    logger.warning(
                        f"分组 '{g_text[:20]}' 在重新打开的菜单中未找到，跳过"
                    )
                    await self._close_model_menu(page)
                    continue

                await asyncio.sleep(1)

                # 读取展开后的子项（index >= count_before 的都是新增的）
                items_loc = self.selectors.locator(page, "model_option_items")
                count_after = await items_loc.count()
                new_count = count_after - count_before

                if new_count > 0:
                    for i in range(count_before, count_after):
                        item = items_loc.nth(i)
                        sub = (await item.text_content() or "").strip()
                        if sub:
                            # 检测是否有SVG子元素（checkmark图标）
                            has_svg = await item.locator("svg").count() > 0
                            cost_multiplier, credit_type = self._parse_model_meta(sub)
                            all_models.append(
                                ModelInfo(
                                    name=sub,
                                    display_name=sub[:80],
                                    is_current=has_svg,
                                    cost_multiplier=cost_multiplier,
                                    credit_type=credit_type,
                                )
                            )
                    logger.info(f"分组 '{g_text[:20]}': 新增 {new_count} 个子模型")
                else:
                    logger.warning(
                        f"分组 '{g_text[:20]}': 点击后无新增项 (before={count_before}, after={count_after})"
                    )

                await self._close_model_menu(page)

            # ========== 阶段 3：更新状态 ==========
            model_names = [m.name for m in all_models]
            self.state.set_available_models(model_names)

            # 更新当前模型状态（基于SVG检测）
            matched = [m.name for m in all_models if m.is_current]
            if matched:
                self.state.set_current_model(matched[0])

            top_n = len(
                [m for m in all_models if not any(kw in m.name for kw in ["系列"])]
            )
            return ModelListResult(
                success=True,
                models=all_models,
                current_model=self.state.snapshot.current_model,
                message=f"Found {len(all_models)} models from {len(group_texts)} groups",
            )

        except Exception as e:
            logger.error(f"list_models failed: {e}")
            return ModelListResult(
                success=False,
                models=[],
                message=f"Failed to list models: {e}",
            )
        finally:
            try:
                await self._close_model_menu(page)
            except Exception:
                pass

    async def select_model(self, model_name: str) -> ActionResult:
        """Select a specific model, searching both top-level items and submenus.

        Strategy:
        1. Open menu, try to find and click matching top-level item.
        2. If not found, close menu, then for each group entry:
           open menu → click group → search children → click if found → close.
        Uses substring matching: model_name in item_text.
        """
        page = await self._get_page()

        try:
            # ========== 第一步：在顶级菜单找 ==========
            base_count = await self._open_model_menu(page)
            if base_count == 0:
                return ActionResult(success=False, message="Model selector not found")

            items_loc = self.selectors.locator(page, "model_option_items")
            group_texts: List[str] = []

            for i in range(base_count):
                text = (await items_loc.nth(i).text_content() or "").strip()
                if not text:
                    continue
                if self._is_group_entry(text):
                    group_texts.append(text)
                    continue
                # 尝试匹配
                if model_name in text:
                    await items_loc.nth(i).scroll_into_view_if_needed()
                    await asyncio.sleep(0.2)
                    await items_loc.nth(i).click()
                    await asyncio.sleep(0.5)
                    self.state.set_current_model(model_name)
                    return ActionResult(
                        success=True,
                        message=f"Model '{model_name}' selected (top-level)",
                    )

            await self._close_model_menu(page)

            # ========== 第二步：遍历分组找 ==========
            for g_text in group_texts:
                count_before = await self._open_model_menu(page)
                if count_before == 0:
                    continue

                items_loc = self.selectors.locator(page, "model_option_items")

                # 找到分组入口并点击
                clicked = False
                for i in range(count_before):
                    item_text = (await items_loc.nth(i).text_content() or "").strip()
                    if g_text[:15] in item_text:
                        await items_loc.nth(i).scroll_into_view_if_needed()
                        await asyncio.sleep(0.2)
                        await items_loc.nth(i).click()
                        clicked = True
                        break

                if not clicked:
                    await self._close_model_menu(page)
                    continue

                await asyncio.sleep(1)

                # 在新增子项里找目标模型
                items_loc = self.selectors.locator(page, "model_option_items")
                count_after = await items_loc.count()

                for i in range(count_before, count_after):
                    sub = (await items_loc.nth(i).text_content() or "").strip()
                    if sub and model_name in sub:
                        await items_loc.nth(i).scroll_into_view_if_needed()
                        await asyncio.sleep(0.2)
                        await items_loc.nth(i).click()
                        await asyncio.sleep(0.5)
                        self.state.set_current_model(model_name)
                        return ActionResult(
                            success=True,
                            message=f"Model '{model_name}' selected (from '{g_text[:25]}')",
                        )

                await self._close_model_menu(page)

            # ========== 全都没找到 ==========
            return ActionResult(
                success=False,
                message=f"Model '{model_name}' not found in any menu or submenu",
                details={"searched_groups": [g[:25] for g in group_texts]},
            )

        except Exception as e:
            logger.error(f"select_model failed: {e}")
            return ActionResult(
                success=False,
                message=f"Failed to select model '{model_name}': {e}",
                details={"error": str(e)},
            )
        finally:
            try:
                await self._close_model_menu(page)
            except Exception:
                pass

    async def _clear_editor(self, page: Page) -> None:
        """Clear the ProseMirror editor content.

        Uses Control+A and Backspace to clear the editor.

        Args:
            page: Playwright page.
        """
        # Focus the input box
        try:
            await self.selectors.click(page, "input_box")
            # Select all text (Control+A)
            await page.keyboard.press("Control+A")
            # Delete selected text
            await page.keyboard.press("Backspace")
        except SelectorNotFoundError:
            # If input box not found, just log and continue
            logger.debug("Input box not found, skipping clear")

    async def _type_into_editor(self, page: Page, text: str) -> None:
        """Type text into the ProseMirror editor.

        Uses insert_text for fast, reliable input instead of
        character-by-character typing which can be interrupted.

        Args:
            page: Playwright page.
            text: Text to type.
        """
        await page.keyboard.insert_text(text)

    async def send_message(self, text: str) -> ActionResult:
        """Send a message to the chat.

        Handles ProseMirror editor by:
        1. Checking if AI is still generating
        2. Clicking the input box
        3. Clearing with Control+A + Backspace
        4. Typing text with proper line breaks
        5. Clicking the send button

        Args:
            text: Message text to send.

        Returns:
            ActionResult indicating success or failure.
        """
        try:
            page = await self._get_page()

            # 前置检查：检查是否正在生成
            is_generating, signal_type = await self._has_immediate_generation_signal(
                page
            )
            if is_generating:
                return ActionResult(
                    success=False,
                    message="Cannot send: AI is still generating. Wait for generation to complete or call aizex_wait_and_get first.",
                    details={
                        "error_type": "GENERATION_IN_PROGRESS",
                        "signal_type": signal_type,
                    },
                )

            # Click input box to focus
            try:
                await self.selectors.click(page, "input_box")
            except SelectorNotFoundError:
                return ActionResult(
                    success=False,
                    message="Input box not found",
                )

            # Clear editor
            await self._clear_editor(page)

            # Type text
            await self._type_into_editor(page, text)

            # 等待浏览器渲染完输入内容
            await asyncio.sleep(2)

            # Click send button
            try:
                await self.selectors.click(page, "send_button")
                # Update state to reflect message sent
                self.state.transition_to(AizexStatus.BUSY)
                return ActionResult(
                    success=True,
                    message="Message sent successfully",
                    details={"text_length": len(text)},
                )
            except SelectorNotFoundError:
                return ActionResult(
                    success=False,
                    message="Send button not found",
                )

        except Exception as e:
            return ActionResult(
                success=False,
                message=f"Failed to send message: {str(e)}",
                details={"text": text, "error": str(e)},
            )

    async def _has_immediate_generation_signal(self, page: Page) -> Tuple[bool, str]:
        """Check for immediate generation signals.

        Checks for stop_button and streaming_indicator.

        Args:
            page: Playwright page.

        Returns:
            Tuple of (is_generating, signal_type) where signal_type is
            "stop_button", "streaming_indicator", or "none".
        """
        # Check for stop button (most reliable signal)
        if await self.selectors.exists(page, "stop_button"):
            return True, "stop_button"

        # Check for streaming indicator
        if await self.selectors.exists(page, "streaming_indicator"):
            return True, "streaming_indicator"

        return False, "none"

    async def _peek_last_response_text(self, page: Page) -> str:
        """Peek at the last response text without updating state.

        Reads the last assistant message and returns the text.

        Args:
            page: Playwright page.

        Returns:
            The text of the last assistant message, or empty string.
        """
        try:
            texts = await self.selectors.all_texts(page, "last_response")
            # Filter empty strings and get the last non-empty text
            non_empty = [t.strip() for t in texts if t and t.strip()]
            return non_empty[-1] if non_empty else ""
        except Exception:
            return ""

    async def is_generating(
        self, *, use_text_fallback: bool = False
    ) -> GeneratingResult:
        """Check if the model is currently generating a response.

        Detection order:
        1. stop_button (most reliable)
        2. streaming_indicator
        3. Text change detection (only if use_text_fallback=True)

        Args:
            use_text_fallback: Whether to use text change detection as fallback.

        Returns:
            GeneratingResult with generation status and signal type.
        """
        try:
            page = await self._get_page()

            # Check immediate signals
            is_generating, signal_type = await self._has_immediate_generation_signal(
                page
            )

            if is_generating:
                # Get partial text if available
                partial_text = await self._peek_last_response_text(page)
                return GeneratingResult(
                    is_generating=True,
                    signal_type=signal_type,
                    partial_text=partial_text if partial_text else None,
                    message=f"Generation in progress (detected by {signal_type})",
                )

            # If no immediate signals and text fallback is requested
            if use_text_fallback:
                # This would involve comparing text over time, but for atomic
                # action we just return False since we don't have previous state
                return GeneratingResult(
                    is_generating=False,
                    signal_type="text_fallback",
                    message="No generation detected (text fallback check)",
                )

            # No generation detected
            return GeneratingResult(
                is_generating=False,
                signal_type="none",
                message="No generation detected",
            )

        except Exception as e:
            return GeneratingResult(
                is_generating=False,
                signal_type="error",
                message=f"Error checking generation status: {str(e)}",
            )

    async def get_last_response(self) -> ResponseResult:
        """Get the last response from the assistant.

        Reads only assistant messages, filters empty strings, and returns
        the last non-empty text.

        Returns:
            ResponseResult with the response text.
        """
        try:
            page = await self._get_page()

            # Get all assistant message texts
            texts = await self.selectors.all_texts(page, "last_response")

            # Filter empty strings and whitespace-only texts
            non_empty = [t.strip() for t in texts if t and t.strip()]

            if not non_empty:
                return ResponseResult(
                    success=False,
                    text="",
                    message="No assistant messages found",
                )

            # Get the last non-empty text
            last_text = non_empty[-1]

            # Update state
            self.state.update_last_response(last_text)

            return ResponseResult(
                success=True,
                text=last_text,
                message="Last response retrieved successfully",
            )

        except Exception as e:
            return ResponseResult(
                success=False,
                text="",
                message=f"Failed to get last response: {str(e)}",
            )

    async def list_conversations(self) -> ConversationListResult:
        """List all conversations visible in the sidebar.

        Reads the sidebar nav links with href containing '/c/'.
        Each link's text is the conversation title, and the UUID
        is extracted from the href.

        Returns:
            ConversationListResult with a list of conversations.
        """
        page = await self._get_page()

        try:
            items_loc = page.locator('nav a[href*="/c/"]')
            count = await items_loc.count()

            if count == 0:
                return ConversationListResult(
                    success=True,
                    conversations=[],
                    message="No conversations found in sidebar",
                )

            # Determine current conversation from page URL
            current_url = page.url
            current_id = None
            if "/c/" in current_url:
                # Extract UUID from URL like https://xxx/c/uuid-here
                parts = current_url.split("/c/")
                if len(parts) > 1:
                    current_id = parts[-1].split("?")[0].split("#")[0]

            conversations: List[ConversationInfo] = []

            for i in range(count):
                item = items_loc.nth(i)
                title = (await item.text_content() or "").strip()
                href = await item.get_attribute("href") or ""

                if not title or not href:
                    continue

                # Extract conversation ID from href like /c/uuid-here
                conv_id = ""
                if "/c/" in href:
                    conv_id = href.split("/c/")[-1].split("?")[0].split("#")[0]

                is_current = (
                    (conv_id == current_id) if current_id and conv_id else False
                )

                conversations.append(
                    ConversationInfo(
                        title=title,
                        conversation_id=conv_id,
                        href=href,
                        is_current=is_current,
                    )
                )

            return ConversationListResult(
                success=True,
                conversations=conversations,
                current_conversation_id=current_id,
                message=f"Found {len(conversations)} conversations",
            )

        except Exception as e:
            logger.error(f"list_conversations failed: {e}")
            return ConversationListResult(
                success=False,
                conversations=[],
                message=f"Failed to list conversations: {e}",
            )

    async def select_conversation(
        self, conversation_id: str = "", title: str = ""
    ) -> ActionResult:
        """Select (switch to) a conversation by ID or title substring.

        At least one of conversation_id or title must be provided.
        If conversation_id is provided, it takes priority.
        If only title is provided, finds the first conversation whose
        title contains the given substring.

        Args:
            conversation_id: UUID of the conversation (from href).
            title: Title substring to search for.

        Returns:
            ActionResult indicating success or failure.
        """
        page = await self._get_page()

        if not conversation_id and not title:
            return ActionResult(
                success=False,
                message="Must provide either conversation_id or title",
            )

        try:
            items_loc = page.locator('nav a[href*="/c/"]')
            count = await items_loc.count()

            if count == 0:
                return ActionResult(
                    success=False,
                    message="No conversations found in sidebar",
                )

            for i in range(count):
                item = items_loc.nth(i)
                href = await item.get_attribute("href") or ""
                item_title = (await item.text_content() or "").strip()

                # Match by ID
                if conversation_id and conversation_id in href:
                    await item.scroll_into_view_if_needed()
                    await asyncio.sleep(0.3)
                    await item.click()
                    await asyncio.sleep(2)
                    return ActionResult(
                        success=True,
                        message=f"Switched to conversation: {item_title[:50]}",
                        details={
                            "conversation_id": conversation_id,
                            "title": item_title,
                        },
                    )

                # Match by title substring
                if title and not conversation_id and title in item_title:
                    conv_id = (
                        href.split("/c/")[-1].split("?")[0] if "/c/" in href else ""
                    )
                    await item.scroll_into_view_if_needed()
                    await asyncio.sleep(0.3)
                    await item.click()
                    await asyncio.sleep(2)
                    return ActionResult(
                        success=True,
                        message=f"Switched to conversation: {item_title[:50]}",
                        details={"conversation_id": conv_id, "title": item_title},
                    )

            # Not found
            search_term = conversation_id if conversation_id else title
            return ActionResult(
                success=False,
                message=f"Conversation not found: '{search_term}'",
            )

        except Exception as e:
            logger.error(f"select_conversation failed: {e}")
            return ActionResult(
                success=False,
                message=f"Failed to select conversation: {e}",
                details={"error": str(e)},
            )

    async def upload_file(self, file_path: str) -> UploadResult:
        """上传文件到当前对话的输入框。"""
        import os

        # 1. 验证文件存在
        if not os.path.isfile(file_path):
            return UploadResult(
                success=False,
                message=f"File not found: {file_path}",
                file_name=os.path.basename(file_path),
            )

        page = await self._get_page()
        file_name = os.path.basename(file_path)

        try:
            # 2. 检查是否正在生成（不要在生成中上传）
            is_gen, signal = await self._has_immediate_generation_signal(page)
            if is_gen:
                return UploadResult(
                    success=False,
                    message="Cannot upload: AI is still generating.",
                    file_name=file_name,
                    details={"error_type": "GENERATION_IN_PROGRESS"},
                )

            # 3. 找 file input 元素
            file_input = page.locator('input[type="file"]').first
            if await file_input.count() == 0:
                # 尝试点击附件按钮触发 file input 出现
                try:
                    await self.selectors.click(page, "attach_button")
                    await asyncio.sleep(1)
                    file_input = page.locator('input[type="file"]').first
                except Exception:
                    pass

                if await file_input.count() == 0:
                    return UploadResult(
                        success=False,
                        message="File input element not found on page",
                        file_name=file_name,
                    )

            # 4. 上传文件
            await file_input.set_input_files(file_path)

            # 5. 等待平台处理
            await asyncio.sleep(3)

            # 5.5 检查重复文件弹窗
            duplicate_modal = page.locator('[data-testid="modal-duplicate-file"]')
            if await duplicate_modal.count() > 0 and await duplicate_modal.is_visible():
                # 点击"确定"关闭弹窗
                ok_btn = duplicate_modal.locator(
                    'button:has-text("确定"), button:has-text("OK"), '
                    'button:has-text("确认"), button:has-text("Got it")'
                ).first
                if await ok_btn.count() > 0:
                    await ok_btn.click()
                else:
                    await page.keyboard.press("Escape")
                await asyncio.sleep(1)

                return UploadResult(
                    success=False,
                    message=f"Duplicate file rejected: '{file_name}'. This file was already uploaded in this conversation.",
                    file_name=file_name,
                    details={"error_type": "DUPLICATE_FILE"},
                )

            # 6. 检查页面是否出现警告（附件上限等）
            warning = await self._check_page_warnings(page)
            if warning:
                return UploadResult(
                    success=False,
                    message=f"Upload blocked: {warning}",
                    file_name=file_name,
                    details={"warning": warning, "needs_new_chat": True},
                )

            return UploadResult(
                success=True,
                message=f"File '{file_name}' uploaded successfully",
                file_name=file_name,
            )

        except Exception as e:
            logger.error(f"upload_file failed: {e}")
            return UploadResult(
                success=False,
                message=f"Failed to upload file: {e}",
                file_name=file_name,
                details={"error": str(e)},
            )

    async def _check_page_warnings(self, page: Page) -> Optional[str]:
        """扫描页面上的系统级警告（附件上限、session 被踢等）。"""
        warning_selectors = (
            '[class*="toast"], [class*="notification"], [class*="alert"], '
            '[class*="warning"], [role="alert"]'
        )
        elements = page.locator(warning_selectors)
        count = await elements.count()
        for i in range(count):
            try:
                el = elements.nth(i)
                if not await el.is_visible():
                    continue
                text = (await el.text_content() or "").strip()
                if not text:
                    continue
                keywords = [
                    "附件",
                    "上限",
                    "limit",
                    "maximum",
                    "too many",
                    "其他地方登录",
                    "号池重进",
                    "登录态异常",
                ]
                if any(kw in text.lower() for kw in [k.lower() for k in keywords]):
                    return text
            except Exception:
                continue
        # 通用模态框检测（兜底）
        modal = page.locator('[data-state="open"][class*="fixed"][class*="inset-0"]')
        if await modal.count() > 0:
            # 有未处理的模态框挡住页面
            modal_text = (await modal.first.text_content() or "").strip()[:200]
            return f"Modal dialog blocking page: {modal_text}"

        return None

    async def check_downloads(self, scan_all: bool = True) -> CheckDownloadsResult:
        """扫描当前页面，查找所有可下载的文件。

        Args:
            scan_all: 如果为 True（默认），扫描所有 assistant 消息。
                      如果为 False，只扫描最后一条。

        两重检测策略：
        1. assistant 回复中的下载链接/按钮
        2. Aizex 嗅探面板中的下载链接
        """
        page = await self._get_page()
        downloads: List[DownloadLinkInfo] = []
        seen_hrefs: set = set()
        idx = 0

        try:
            # === 策略 1：assistant 回复中查找 ===
            last_responses = page.locator('[data-message-author-role="assistant"]')
            resp_count = await last_responses.count()

            if resp_count > 0:
                # 确定扫描范围
                if scan_all:
                    start_msg = 0
                else:
                    start_msg = resp_count - 1  # 只扫描最后一条

                for msg_idx in range(start_msg, resp_count):
                    msg_el = last_responses.nth(msg_idx)
                    candidates = msg_el.locator("a, button")
                    cand_count = await candidates.count()

                    for i in range(cand_count):
                        el = candidates.nth(i)
                        try:
                            if not await el.is_visible():
                                continue
                            text = (await el.text_content() or "").strip()
                            href = await el.get_attribute("href") or ""
                            has_download = await el.get_attribute("download")
                            el_class = await el.get_attribute("class") or ""

                            is_download = (
                                text in ("下载", "Download", "download")
                                or "/download" in href
                                or "/mnt/user-data/outputs/" in href
                                or "/home/claude/" in href
                                or has_download is not None
                                or "download" in el_class.lower()
                            )

                            if (
                                is_download
                                and (href or text)
                                and href not in seen_hrefs
                            ):
                                file_path, file_name = self._extract_file_info(
                                    text, href
                                )
                                downloads.append(
                                    DownloadLinkInfo(
                                        index=idx,
                                        text=text,
                                        href=href,
                                        file_path=file_path,
                                        file_name=file_name,
                                        source="reply",
                                        message_index=msg_idx,
                                    )
                                )
                                if href:
                                    seen_hrefs.add(href)
                                idx += 1
                        except Exception:
                            continue

            # === 策略 2：Aizex 嗅探面板（保持不变） ===
            sniff_selectors = [
                '[class*="sniff"]',
                '[class*="download-panel"]',
                '[class*="file-list"]',
                '[class*="file-download"]',
            ]
            for sel in sniff_selectors:
                panel = page.locator(sel)
                panel_count = await panel.count()
                if panel_count == 0:
                    continue
                for p in range(panel_count):
                    btns = panel.nth(p).locator("a[href], button")
                    btn_count = await btns.count()
                    for i in range(btn_count):
                        el = btns.nth(i)
                        try:
                            if not await el.is_visible():
                                continue
                            text = (await el.text_content() or "").strip()
                            href = await el.get_attribute("href") or ""
                            if (href or text) and href not in seen_hrefs:
                                file_path, file_name = self._extract_file_info(
                                    text, href
                                )
                                downloads.append(
                                    DownloadLinkInfo(
                                        index=idx,
                                        text=text,
                                        href=href,
                                        file_path=file_path,
                                        file_name=file_name,
                                        source="sniff_panel",
                                        message_index=-1,
                                    )
                                )
                                if href:
                                    seen_hrefs.add(href)
                                idx += 1
                        except Exception:
                            continue

            # === 策略 3（独立）：非 Claude 模型的文件超链接检测 ===
            # 完全独立于策略 1 和策略 2，自行获取 locator，用 try-except 包裹
            try:
                all_responses = page.locator('[data-message-author-role="assistant"]')
                total_count = await all_responses.count()
                if total_count > 0:
                    scan_start = 0 if scan_all else (total_count - 1)
                    for msg_idx in range(scan_start, total_count):
                        msg_el = all_responses.nth(msg_idx)
                        all_links = msg_el.locator("a[href]")
                        link_count = await all_links.count()

                        file_extensions = (
                            ".py",
                            ".md",
                            ".pdf",
                            ".txt",
                            ".csv",
                            ".json",
                            ".zip",
                            ".tar",
                            ".gz",
                            ".docx",
                            ".xlsx",
                            ".pptx",
                            ".sh",
                            ".sql",
                            ".ipynb",
                            ".r",
                        )

                        for i in range(link_count):
                            el = all_links.nth(i)
                            try:
                                href = await el.get_attribute("href") or ""
                                if not href or href in seen_hrefs:
                                    continue

                                # 去掉查询参数和锚点后检查扩展名
                                href_clean = href.lower().split("?")[0].split("#")[0]
                                if not any(
                                    href_clean.endswith(ext) for ext in file_extensions
                                ):
                                    continue

                                if not await el.is_visible():
                                    continue

                                text = (await el.text_content() or "").strip()
                                file_path, file_name = self._extract_file_info(
                                    text, href
                                )
                                downloads.append(
                                    DownloadLinkInfo(
                                        index=idx,
                                        text=text,
                                        href=href,
                                        file_path=file_path,
                                        file_name=file_name,
                                        source="reply",
                                        message_index=msg_idx,
                                    )
                                )
                                seen_hrefs.add(href)
                                idx += 1
                            except Exception:
                                continue
            except Exception as e:
                logger.debug(f"Strategy 3 (file extension scan) failed: {e}")

            return CheckDownloadsResult(
                success=True,
                downloads=downloads,
                message=f"Found {len(downloads)} downloadable files"
                + (f" (scanned all {resp_count} messages)" if scan_all else ""),
            )

        except Exception as e:
            logger.error(f"check_downloads failed: {e}")
            return CheckDownloadsResult(
                success=False,
                downloads=[],
                message=f"Failed to check downloads: {e}",
            )

    def _extract_file_info(self, text: str, href: str) -> tuple:
        """从文本或 href 中提取文件路径和文件名。

        Returns:
            (file_path, file_name) 元组
        """
        import re
        import os
        from urllib.parse import unquote, urlparse, parse_qs

        file_path = ""
        file_name = ""

        # URL 解码 href，处理 %2F 等编码
        href_decoded = unquote(href)

        # 如果文件路径在查询参数 path= 中（Aizex 嗅探面板格式），提取出来
        # 例如 https://fi2-cla.memofun.net/claude/download-file?path=%2Fhome%2Fclaude%2Fworkflow_guide.md&id=...
        try:
            parsed = urlparse(href)
            qs = parse_qs(parsed.query)
            if "path" in qs:
                href_decoded = qs["path"][0]  # 用 path 参数的值替代整个 href 来提取
        except Exception:
            pass

        # 从 href 中提取路径
        if "/mnt/user-data/outputs/" in href_decoded:
            file_path = href_decoded.split("/mnt/user-data/outputs/")[-1].split("?")[0]
        elif "/home/claude/" in href_decoded:
            file_path = href_decoded.split("/home/claude/")[-1].split("?")[0]

        # 从 file_path 提取文件名
        if file_path:
            file_name = os.path.basename(file_path)

        # 如果还没有文件名，尝试从 href 的最后一段路径提取
        if not file_name and href_decoded:
            href_clean = href_decoded.split("?")[0].split("#")[0]
            basename = os.path.basename(href_clean)
            if "." in basename and len(basename) < 100:
                file_name = basename

        # 如果还没有，从 text 中用正则匹配
        if not file_name:
            match = re.search(r"[\w\-]+\.\w{1,10}", text)
            if match:
                file_name = match.group()
                if not file_path:
                    file_path = file_name

        return file_path, file_name

    async def click_download(self, index: int) -> DownloadActionResult:
        """点击指定索引的下载按钮。"""
        check_result = await self.check_downloads()
        if not check_result.success:
            return DownloadActionResult(
                success=False,
                message=check_result.message,
            )

        target = None
        for dl in check_result.downloads:
            if dl.index == index:
                target = dl
                break

        if target is None:
            return DownloadActionResult(
                success=False,
                message=f"Download index {index} not found. Available: {[d.index for d in check_result.downloads]}",
            )

        page = await self._get_page()

        try:
            # 根据 href 或 text 重新定位元素
            if target.href:
                el = page.locator(f'a[href="{target.href}"]').first
                if await el.count() == 0:
                    el = page.locator(f'button[href="{target.href}"]').first
            else:
                el = page.locator(f'button:has-text("{target.text}")').first

            if await el.count() == 0:
                return DownloadActionResult(
                    success=False,
                    message=f"Download element not found for index {index}",
                )

            # 尝试用 expect_download 捕获下载
            try:
                async with page.expect_download(timeout=30000) as download_info:
                    await el.click()
                download = await download_info.value
                save_dir = str(self.engine.settings.browser_downloads_dir)
                # 优先用已提取的 file_name（从 URL path 参数解码），
                # 其次用 Playwright 的 suggested_filename（可能是 UUID）
                from urllib.parse import unquote

                if target.file_name:
                    final_name = target.file_name
                else:
                    final_name = unquote(download.suggested_filename)
                save_path = f"{save_dir}/{final_name}"
                await download.save_as(save_path)
                return DownloadActionResult(
                    success=True,
                    message=f"Downloaded: {final_name}",
                    downloaded_count=1,
                    details={"save_path": save_path, "filename": final_name},
                )
            except Exception as e:
                # expect_download 失败，可能是新标签页打开或直接下载
                logger.warning(f"expect_download failed, trying direct click: {e}")
                await el.click()
                await asyncio.sleep(3)
                return DownloadActionResult(
                    success=True,
                    message=f"Clicked download for: {target.file_name or target.file_path or target.text}",
                    downloaded_count=1,
                    details={"method": "direct_click", "filename": target.file_name},
                )
        except Exception as e:
            return DownloadActionResult(
                success=False,
                message=f"Failed to download: {e}",
                details={"error": str(e)},
            )

    async def download_all(self) -> DownloadActionResult:
        """下载所有检测到的文件。"""
        check_result = await self.check_downloads()
        if not check_result.success or not check_result.downloads:
            return DownloadActionResult(
                success=True,
                message="No files to download",
                downloaded_count=0,
            )

        downloaded = 0
        errors = []
        for dl in check_result.downloads:
            result = await self.click_download(dl.index)
            if result.success:
                downloaded += 1
            else:
                errors.append(f"#{dl.index}: {result.message}")
            await asyncio.sleep(1)

        return DownloadActionResult(
            success=downloaded > 0,
            message=f"Downloaded {downloaded}/{len(check_result.downloads)} files",
            downloaded_count=downloaded,
            details={"errors": errors} if errors else None,
        )

    async def download_multiple(self, indices: list) -> DownloadActionResult:
        """下载指定索引列表中的文件。

        TODO（已知优化项，本次不修）：click_download 内部每次都会调用 check_downloads
        重新扫描全页面，导致循环中有 N 次冗余扫描。download_all 也有同样问题。
        后续可以改为先扫描一次缓存结果，再逐个点击。
        """
        check_result = await self.check_downloads()
        if not check_result.success or not check_result.downloads:
            return DownloadActionResult(
                success=False,
                message="No files available to download",
                downloaded_count=0,
            )

        available_indices = {d.index for d in check_result.downloads}
        invalid = [i for i in indices if i not in available_indices]
        valid = [i for i in indices if i in available_indices]

        if not valid:
            return DownloadActionResult(
                success=False,
                message=f"None of the requested indices exist. Available: {sorted(available_indices)}. Requested: {indices}",
                downloaded_count=0,
            )

        downloaded = 0
        errors = []
        for idx in valid:
            result = await self.click_download(idx)
            if result.success:
                downloaded += 1
            else:
                errors.append(f"#{idx}: {result.message}")
            await asyncio.sleep(1)

        msg = f"Downloaded {downloaded}/{len(valid)} files"
        if invalid:
            msg += f" (indices not found: {invalid})"

        return DownloadActionResult(
            success=downloaded > 0,
            message=msg,
            downloaded_count=downloaded,
            details={"errors": errors, "skipped_invalid": invalid}
            if (errors or invalid)
            else None,
        )

    async def refresh_page(self) -> ActionResult:
        """刷新当前页面。用于生成卡住或页面状态异常时。"""
        try:
            page = await self._get_page()
            await page.reload(wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(3)
            return ActionResult(
                success=True,
                message="Page refreshed successfully",
            )
        except Exception as e:
            return ActionResult(
                success=False,
                message=f"Failed to refresh page: {e}",
                details={"error": str(e)},
            )
