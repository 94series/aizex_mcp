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
                    success=False, models=[], message="Model selector not found",
                )

            items_loc = self.selectors.locator(page, "model_option_items")
            group_texts: List[str] = []  # 保存分组入口的原始文本

            for i in range(base_count):
                raw = (await items_loc.nth(i).text_content() or "").strip()
                if not raw:
                    continue
                if self._is_group_entry(raw):
                    group_texts.append(raw)
                else:
                    all_models.append(ModelInfo(
                        name=raw, display_name=raw, is_current=False,
                    ))

            await self._close_model_menu(page)
            logger.info(f"一级扫描完成: {len(all_models)} 个顶级模型, {len(group_texts)} 个分组入口")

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
                    logger.warning(f"分组 '{g_text[:20]}' 在重新打开的菜单中未找到，跳过")
                    await self._close_model_menu(page)
                    continue

                await asyncio.sleep(1)

                # 读取展开后的子项（index >= count_before 的都是新增的）
                items_loc = self.selectors.locator(page, "model_option_items")
                count_after = await items_loc.count()
                new_count = count_after - count_before

                if new_count > 0:
                    for i in range(count_before, count_after):
                        sub = (await items_loc.nth(i).text_content() or "").strip()
                        if sub:
                            all_models.append(ModelInfo(
                                name=sub, display_name=sub[:80], is_current=False,
                            ))
                    logger.info(f"分组 '{g_text[:20]}': 新增 {new_count} 个子模型")
                else:
                    logger.warning(f"分组 '{g_text[:20]}': 点击后无新增项 (before={count_before}, after={count_after})")

                await self._close_model_menu(page)

            # ========== 阶段 3：更新状态 ==========
            model_names = [m.name for m in all_models]
            self.state.set_available_models(model_names)

            top_n = len([m for m in all_models if not any(kw in m.name for kw in ["系列"])])
            return ModelListResult(
                success=True,
                models=all_models,
                current_model=self.state.snapshot.current_model,
                message=f"Found {len(all_models)} models from {len(group_texts)} groups",
            )

        except Exception as e:
            logger.error(f"list_models failed: {e}")
            return ModelListResult(
                success=False, models=[], message=f"Failed to list models: {e}",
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
        
        Splits text by newlines and types each segment with Shift+Enter
        between segments for line breaks.
        
        Args:
            page: Playwright page.
            text: Text to type.
        """
        # Split by newlines
        segments = text.split('\n')
        
        for i, segment in enumerate(segments):
            if segment:
                await page.keyboard.type(segment)
            
            # Add Shift+Enter between segments (but not after the last one)
            if i < len(segments) - 1:
                await page.keyboard.press("Shift+Enter")
    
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
            is_generating, signal_type = await self._has_immediate_generation_signal(page)
            if is_generating:
                return ActionResult(
                    success=False,
                    message="Cannot send: AI is still generating. Wait for generation to complete or call aizex_wait_and_get first.",
                    details={"error_type": "GENERATION_IN_PROGRESS", "signal_type": signal_type},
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
    
    async def is_generating(self, *, use_text_fallback: bool = False) -> GeneratingResult:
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
            is_generating, signal_type = await self._has_immediate_generation_signal(page)
            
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

                is_current = (conv_id == current_id) if current_id and conv_id else False

                conversations.append(ConversationInfo(
                    title=title,
                    conversation_id=conv_id,
                    href=href,
                    is_current=is_current,
                ))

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

    async def select_conversation(self, conversation_id: str = "", title: str = "") -> ActionResult:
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
                        details={"conversation_id": conversation_id, "title": item_title},
                    )

                # Match by title substring
                if title and not conversation_id and title in item_title:
                    conv_id = href.split("/c/")[-1].split("?")[0] if "/c/" in href else ""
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