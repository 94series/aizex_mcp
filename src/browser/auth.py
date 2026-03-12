"""Login manager for Aizex authentication."""

import asyncio
import logging
from typing import Optional

from playwright.async_api import Page

from src.core.settings import Settings
from src.browser.state import StateMachine, AizexStatus
from src.browser.selectors import SelectorManager
from src.core.errors import LoginFailedError, LoginRequiredError

logger = logging.getLogger(__name__)


class LoginManager:
    """Manages Aizex login state and automatic authentication."""

    def __init__(
        self,
        settings: Settings,
        state: StateMachine,
        selector_manager: SelectorManager,
    ) -> None:
        """Initialize the login manager.
        
        Args:
            settings: Application settings
            state: State machine for tracking login status
            selector_manager: Manager for CSS selectors
        """
        self.settings = settings
        self.state = state
        self.selector_manager = selector_manager

    async def is_logged_in(self, page: Page) -> bool:
        """Check if the user is logged in.
        
        Args:
            page: The page to check
            
        Returns:
            True if logged in, False otherwise
        """
        # Check for login success markers: input_box, model_selector, or login_success_marker
        try:
            # Check input_box (primary selector is #prompt-textarea)
            if await self.selector_manager.exists(page, "input_box"):
                logger.debug("Logged in: input_box found")
                return True
            
            # Check model_selector
            if await self.selector_manager.exists(page, "model_selector"):
                logger.debug("Logged in: model_selector found")
                return True
            
            # Check login_success_marker (same as input_box primary)
            if await self.selector_manager.exists(page, "login_success_marker"):
                logger.debug("Logged in: login_success_marker found")
                return True
            
            logger.debug("Not logged in: no success markers found")
            return False
            
        except Exception as e:
            logger.debug(f"Error checking login status: {e}")
            return False

    async def is_login_page(self, page: Page) -> bool:
        """Check if the current page is a login page.
        
        Args:
            page: The page to check
            
        Returns:
            True if it's a login page, False otherwise
        """
        # Check for login form elements
        try:
            # Check for username field
            if await self.selector_manager.exists(page, "login_username"):
                logger.debug("Login page: username field found")
                return True
            
            # Check for password field
            if await self.selector_manager.exists(page, "login_password"):
                logger.debug("Login page: password field found")
                return True
            
            return False
            
        except Exception as e:
            logger.debug(f"Error checking login page: {e}")
            return False

    async def ensure_logged_in(self, page: Page) -> None:
        """Ensure the user is logged in.
        
        If not logged in, navigate to login page and perform login.
        
        Args:
            page: The page to use for login
            
        Raises:
            LoginFailedError: If login fails
            LoginRequiredError: If login is required but cannot be performed
        """
        # Check if already logged in
        if await self.is_logged_in(page):
            logger.debug("Already logged in")
            self.state.transition_to(AizexStatus.READY)
            return
        
        # Not logged in, need to login
        logger.info("User not logged in, attempting login")
        self.state.transition_to(AizexStatus.LOGIN_REQUIRED)
        
        # Navigate to login page if not already there
        if not await self.is_login_page(page):
            logger.info(f"Navigating to login page: {self.settings.login_url}")
            await page.goto(
                self.settings.login_url,
                wait_until="networkidle",
                timeout=self.settings.page_timeout_ms,
            )
        
        # Perform login
        try:
            await self.login(page)
            logger.info("Login successful")
            self.state.transition_to(AizexStatus.READY)
        except Exception as e:
            logger.error(f"Login failed: {e}")
            self.state.transition_to(AizexStatus.LOGIN_REQUIRED)
            raise LoginFailedError(f"Login failed: {e}") from e

    async def login(self, page: Page) -> None:
        """Perform login on the current page.
        
        Assumes the page is already on the login page.
        
        Args:
            page: The page to use for login
            
        Raises:
            LoginFailedError: If login fails
        """
        logger.info("Performing login")
        
        # Fill username
        try:
            await self.selector_manager.click(page, "login_username")
            await page.keyboard.press("Control+A")
            await page.keyboard.press("Backspace")
            username_locator = self.selector_manager.locator(page, "login_username")
            await username_locator.fill(self.settings.username)
            logger.debug("Filled username")
        except Exception as e:
            raise LoginFailedError(f"Failed to fill username: {e}") from e
        
        # Fill password
        try:
            await self.selector_manager.click(page, "login_password")
            await page.keyboard.press("Control+A")
            await page.keyboard.press("Backspace")
            password_locator = self.selector_manager.locator(page, "login_password")
            await password_locator.fill(self.settings.password)
            logger.debug("Filled password")
        except Exception as e:
            raise LoginFailedError(f"Failed to fill password: {e}") from e
        
        # Click submit button
        try:
            await self.selector_manager.click(page, "login_submit")
            logger.debug("Clicked submit button")
        except Exception as e:
            raise LoginFailedError(f"Failed to click submit button: {e}") from e
        
        # Wait for login to complete (success or error)
        try:
            # Wait for either success or error
            success = False
            for _ in range(30):  # Wait up to 30 seconds
                # Check for login error
                if await self.selector_manager.exists(page, "login_error"):
                    error_locator = self.selector_manager.locator(page, "login_error")
                    error_text = await error_locator.text_content()
                    raise LoginFailedError(f"Login error: {error_text}")
                
                # Check for success
                if await self.is_logged_in(page):
                    success = True
                    break
                
                await asyncio.sleep(1)
            
            if not success:
                raise LoginFailedError("Login timeout - neither success nor error detected")
                
        except LoginFailedError:
            raise
        except Exception as e:
            raise LoginFailedError(f"Login failed with unexpected error: {e}") from e