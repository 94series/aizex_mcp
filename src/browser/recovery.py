"""Session recovery: re-enter pool via non-headless browser to bypass Cloudflare."""

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Optional, Dict, List

from playwright.async_api import async_playwright, BrowserContext, Page
from src.core.settings import Settings

logger = logging.getLogger(__name__)


@dataclass
class RecoveryResult:
    """Result of a session recovery attempt."""
    success: bool
    new_base_url: str = ""
    cookies: List[Dict] = field(default_factory=list)
    message: str = ""
    browser_context: Optional[object] = None  # 新增
    browser_page: Optional[object] = None     # 新增
    playwright_instance: Optional[object] = None  # 新增，需要保持引用


class SessionRecovery:
    """Handles pool re-entry when session is kicked.

    Opens a temporary non-headless browser to:
    1. Pass Cloudflare verification on aizex.net
    2. Login via Authing if needed
    3. Navigate to pool page and select a pool
    4. Capture the new base URL and session cookies
    """

    AUTHING_LOGIN_URL = (
        "https://aizex.authing.cn/login?"
        "app_id=659febaf2862cf366331a600&protocol=oidc"
    )
    POOL_URL = "https://aizex.net/plusPool"

    def __init__(self, settings):
        self.settings = settings
        self.email = settings.username
        self.password = settings.password

    async def recover(self, timeout_sec: int = 120) -> RecoveryResult:
        """Run the full recovery flow."""
        pw = None
        ctx = None
        try:
            pw = await async_playwright().start()
            ctx = await pw.chromium.launch_persistent_context(
                user_data_dir="/tmp/aizex-recovery-profile",
                headless=False,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                ],
                viewport={"width": 1280, "height": 720},
            )
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()

            # Step 1: Go to pool page
            logger.info("Recovery: navigating to pool page")
            await page.goto(self.POOL_URL, wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(5)

            # Step 2: Check if login is needed
            login_link = page.locator('text="登录/注册"')
            needs_login = await login_link.count() > 0 and await login_link.is_visible()

            if needs_login:
                logger.info("Recovery: login required, clicking login button on pool page")
                result = await self._login_from_pool_page(page, ctx)
                if not result:
                    return RecoveryResult(
                        success=False,
                        message="Failed to login from pool page",
                    )

                # After login redirect, navigate to pool page
                logger.info("Recovery: login done, navigating to pool page")
                await page.goto(self.POOL_URL, wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(5)

                # Verify login
                login_link2 = page.locator('text="登录/注册"')
                still_needs = await login_link2.count() > 0 and await login_link2.first.is_visible()
                if still_needs:
                    return RecoveryResult(
                        success=False,
                        message="Login succeeded but pool page still shows login required",
                    )

            # Step 3: Try advanced pool first
            logger.info("Recovery: selecting pool")
            advanced_btn = page.locator('button:has-text("高级号池")').first
            if await advanced_btn.count() > 0 and await advanced_btn.is_visible():
                await advanced_btn.click()
                await asyncio.sleep(5)
                logger.info("Recovery: switched to advanced pool")

            # Step 4: Click first available card
            cards = page.locator('[class*="card-container"]:visible')
            card_count = await cards.count()
            if card_count == 0:
                return RecoveryResult(
                    success=False,
                    message=f"No pool cards found (count={card_count})",
                )

            logger.info(f"Recovery: found {card_count} pool cards, clicking first one")
            pages_before = len(ctx.pages)
            await cards.first.click()

            # Wait for new tab
            new_url = ""
            for i in range(15):
                await asyncio.sleep(2)
                if len(ctx.pages) > pages_before:
                    new_page = ctx.pages[-1]
                    new_url = new_page.url
                    logger.info(f"Recovery: new tab opened: {new_url}")
                    break

            if not new_url:
                new_url = page.url
                if "plusPool" in new_url:
                    return RecoveryResult(
                        success=False,
                        message="Card click did not open a new page",
                    )

            from urllib.parse import urlparse
            parsed = urlparse(new_url)
            base_url = f"{parsed.scheme}://{parsed.netloc}"

            target_page = ctx.pages[-1] if len(ctx.pages) > pages_before else page
            await asyncio.sleep(5)

            has_input = await target_page.locator("#prompt-textarea").count() > 0
            if not has_input:
                await asyncio.sleep(5)
                has_input = await target_page.locator("#prompt-textarea").count() > 0

            all_cookies = await ctx.cookies()
            relevant_cookies = []
            for c in all_cookies:
                domain = c.get("domain", "")
                if parsed.netloc in domain or "aizex.net" in domain:
                    relevant_cookies.append(c)

            logger.info(
                f"Recovery: success! base_url={base_url} "
                f"has_input={has_input} cookies={len(relevant_cookies)}"
            )

            return RecoveryResult(
                success=True,
                new_base_url=base_url,
                cookies=relevant_cookies,
                message=f"Pool re-entered successfully. New URL: {base_url}, chat_ready={has_input}",
                browser_context=ctx,
                browser_page=target_page,
                playwright_instance=pw,
            )

        except Exception as e:
            logger.error(f"Recovery failed: {e}")
            return RecoveryResult(
                success=False,
                message=f"Recovery error: {e}",
            )
        finally:
            # Only close resources if recovery failed
            # If recovery succeeded, we keep the context and playwright instance
            # for adoption by the main service
            pass

    async def _login_from_pool_page(self, page: Page, ctx: BrowserContext) -> bool:
        """Login by clicking the login button on the pool page."""
        try:
            login_link = page.locator('text="登录/注册"').first
            if await login_link.count() == 0 or not await login_link.is_visible():
                logger.error("Recovery: login button not found")
                return False

            await login_link.click()

            # Wait for either: Authing page OR redirect back to aizex (already logged in)
            logger.info("Recovery: clicked login, waiting for redirect...")
            for i in range(15):
                await asyncio.sleep(2)
                url = page.url
                if "authing" in url:
                    logger.info(f"Recovery: reached Authing")
                    break
                if "aizex.net" in url and "plusPool" not in url:
                    # Redirected back to aizex without going to Authing = already logged in
                    logger.info(f"Recovery: already logged in, redirected to {url}")
                    await asyncio.sleep(5)
                    return True

            if "authing" not in page.url:
                # Might have redirected back to aizex (already logged in)
                if "aizex.net" in page.url:
                    logger.info("Recovery: seems already logged in")
                    return True
                logger.error(f"Recovery: unexpected URL {page.url}")
                return False

            # On Authing page - wait for visible input fields
            logger.info("Recovery: waiting for login form...")
            for attempt in range(20):
                await asyncio.sleep(2)
                visible_count = await page.locator("input:visible").count()
                if visible_count >= 2:
                    logger.info(f"Recovery: login form ready")
                    break
                # Check if already redirected back (auto-login via Authing session)
                if "aizex.net" in page.url and "authing" not in page.url:
                    logger.info("Recovery: auto-logged in via Authing session")
                    await asyncio.sleep(5)
                    return True

            # Check again - might have auto-logged in during the wait
            if "aizex.net" in page.url and "authing" not in page.url:
                logger.info("Recovery: auto-logged in")
                await asyncio.sleep(5)
                return True

            # Need to fill credentials
            await asyncio.sleep(1)
            email_input = page.locator("input:visible").first
            pwd_input = page.locator("input[type='password']:visible").first

            if await email_input.count() == 0 or await pwd_input.count() == 0:
                logger.error("Recovery: no input fields found")
                return False

            await email_input.fill(self.email)
            await asyncio.sleep(0.5)
            await pwd_input.fill(self.password)
            await asyncio.sleep(0.5)

            buttons = page.locator("button:visible")
            clicked = False
            for i in range(await buttons.count()):
                text = (await buttons.nth(i).text_content() or "").strip()
                if "登" in text and "录" in text:
                    await buttons.nth(i).click()
                    clicked = True
                    break

            if not clicked:
                await pwd_input.press("Enter")

            # Wait for redirect back
            for i in range(20):
                await asyncio.sleep(2)
                if "aizex.net" in page.url and "authing" not in page.url:
                    logger.info(f"Recovery: logged in, at {page.url}")
                    await asyncio.sleep(5)
                    return True

            logger.error(f"Recovery: stuck at {page.url}")
            return False

        except Exception as e:
            logger.error(f"Recovery login failed: {e}")
            return False