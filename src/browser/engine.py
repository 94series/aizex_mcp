"""Browser engine using Playwright persistent context."""

import asyncio
import logging
from pathlib import Path
from typing import Optional

from playwright.async_api import (
    BrowserContext,
    Page,
    Playwright,
    async_playwright,
)

from src.core.settings import Settings
from src.browser.state import StateMachine

logger = logging.getLogger(__name__)


class BrowserEngine:
    """Manages a persistent browser context for Aizex automation."""

    def __init__(self, settings: Settings, state: StateMachine) -> None:
        """Initialize the browser engine.
        
        Args:
            settings: Application settings
            state: State machine for tracking browser status
        """
        self.settings = settings
        self.state = state
        self._playwright: Optional[Playwright] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self._started = False
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        """Start the browser engine."""
        async with self._lock:
            if self._started:
                logger.debug("Browser engine already started")
                return

            logger.info("Starting browser engine")
            try:
                self._playwright = await async_playwright().start()
                
                # Ensure directories exist
                self.settings.browser_user_data_dir.mkdir(parents=True, exist_ok=True)
                self.settings.browser_downloads_dir.mkdir(parents=True, exist_ok=True)
                
                # Launch persistent context
                self._context = await self._playwright.chromium.launch_persistent_context(
                    user_data_dir=str(self.settings.browser_user_data_dir),
                    channel=self.settings.browser_channel,
                    headless=self.settings.browser_headless,
                    accept_downloads=True,
                    downloads_path=str(self.settings.browser_downloads_dir),
                    timeout=self.settings.browser_launch_timeout_ms,
                    viewport={"width": 1280, "height": 720},
                    ignore_https_errors=True,
                    args=[
                        "--disable-blink-features=AutomationControlled",
                        "--disable-dev-shm-usage",
                        "--no-sandbox",
                    ],
                )
                
                # Get or create page
                if self._context.pages:
                    self._page = self._context.pages[0]
                    logger.debug(f"Reusing existing page: {self._page.url}")
                else:
                    self._page = await self._context.new_page()
                    logger.debug("Created new page")
                
                # Set default timeout
                self._page.set_default_timeout(self.settings.page_timeout_ms)
                
                self._started = True
                logger.info("Browser engine started successfully")
                
            except Exception as e:
                logger.error(f"Failed to start browser engine: {e}")
                await self._cleanup()
                raise

    async def stop(self) -> None:
        """Stop the browser engine."""
        async with self._lock:
            if not self._started:
                logger.debug("Browser engine not started")
                return
            
            logger.info("Stopping browser engine")
            await self._cleanup()
            self._started = False
            logger.info("Browser engine stopped")

    async def _cleanup(self) -> None:
        """Clean up resources."""
        try:
            if self._context:
                await self._context.close()
                self._context = None
        except Exception as e:
            logger.warning(f"Error closing browser context: {e}")
        
        try:
            if self._playwright:
                await self._playwright.stop()
                self._playwright = None
        except Exception as e:
            logger.warning(f"Error stopping playwright: {e}")
        
        self._page = None

    async def ensure_started(self) -> None:
        """Ensure the browser engine is started."""
        if not self._started:
            await self.start()

    async def get_context(self) -> BrowserContext:
        """Get the browser context.
        
        Returns:
            The browser context
        """
        await self.ensure_started()
        if not self._context:
            raise RuntimeError("Browser context not available")
        return self._context

    async def get_page(self) -> Page:
        """Get the current page.
        
        Returns:
            The current page
        """
        await self.ensure_started()
        if not self._page:
            raise RuntimeError("Browser page not available")
        return self._page

    async def goto_chat(self) -> Page:
        """Navigate to the Aizex chat page.
        
        Returns:
            The page after navigation
        """
        page = await self.get_page()
        
        # Check if we're already on the chat page
        current_url = page.url
        chat_url = self.settings.aizex_chat_url
        
        if current_url == chat_url or current_url == chat_url + "/":
            logger.debug("Already on chat page")
            return page
        
        # If page is blank or not on Aizex, navigate to chat URL
        if not current_url or current_url == "about:blank" or self.settings.aizex_base_url not in current_url:
            logger.info(f"Navigating to chat page: {chat_url}")
            await page.goto(chat_url, wait_until="networkidle")
        else:
            # We're on Aizex but not the chat page, navigate to chat
            logger.info(f"Redirecting to chat page from {current_url}")
            await page.goto(chat_url, wait_until="networkidle")
        
        return page

    async def refresh_page_ref(self) -> Page:
        """Refresh the page reference (e.g., after page crash).
        
        Returns:
            The refreshed page
        """
        await self.ensure_started()
        if not self._context:
            raise RuntimeError("Browser context not available")
        
        # Try to get existing page
        if self._context.pages:
            self._page = self._context.pages[0]
        else:
            self._page = await self._context.new_page()
        
        return self._page

    def is_started(self) -> bool:
        """Check if the browser engine is started.
        
        Returns:
            True if started, False otherwise
        """
        return self._started

    async def adopt_context(
        self,
        new_context: BrowserContext,
        new_page: Page,
        new_playwright: Playwright
    ) -> None:
        """Adopt a recovered browser context, replacing the current one.
        
        This is used during session recovery to replace the main browser
        with a recovered browser that has passed Cloudflare verification.
        
        Args:
            new_context: The recovered browser context
            new_page: The recovered page (should be on chat page)
            new_playwright: The playwright instance that owns the context
        """
        async with self._lock:
            logger.info("Adopting recovered browser context")
            
            # Clean up old resources if they exist
            try:
                if self._context and self._context != new_context:
                    await self._context.close()
            except Exception as e:
                logger.warning(f"Error closing old context: {e}")
            
            try:
                if self._playwright and self._playwright != new_playwright:
                    await self._playwright.stop()
            except Exception as e:
                logger.warning(f"Error stopping old playwright: {e}")
            
            # Adopt the new resources
            self._playwright = new_playwright
            self._context = new_context
            self._page = new_page
            
            # Set default timeout on the new page
            self._page.set_default_timeout(self.settings.page_timeout_ms)
            
            self._started = True
            logger.info("Successfully adopted recovered browser context")