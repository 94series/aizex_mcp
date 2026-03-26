"""Session recovery: re-enter pool via non-headless browser to bypass Cloudflare."""

import asyncio
import logging
import os
import shutil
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
    browser_context: Optional[object] = None
    browser_page: Optional[object] = None
    playwright_instance: Optional[object] = None
    credits: Optional[Dict] = None  # 积分信息（从 pool 页面提取）


class SessionRecovery:
    """Handles pool re-entry when session is kicked.

    Opens a temporary non-headless browser to:
    1. Pass Cloudflare verification on aizex.net
    2. Login via Authing if needed
    3. Navigate to pool page and select a pool
    4. Capture the new base URL and session cookies
    """

    AUTHING_LOGIN_URL = (
        "https://aizex.authing.cn/login?app_id=659febaf2862cf366331a600&protocol=oidc"
    )
    POOL_URL = "https://aizex.net/plusPool"

    def __init__(self, settings):
        self.settings = settings
        self.email = settings.username
        self.password = settings.password

    async def recover(
        self, timeout_sec: int = 120, pool_index: int = -1
    ) -> RecoveryResult:
        """Run the full recovery flow."""
        # -1 表示使用 settings 默认值
        if pool_index < 0:
            pool_index = getattr(self.settings, "pool_index", 0)
        pw = None
        ctx = None
        recovery_succeeded = False
        try:
            pw = await async_playwright().start()

            # 清理上次 recovery 可能残留的 SingletonLock，防止 "profile already in use"
            recovery_profile = (
                f"/tmp/aizex-recovery-profile-{self.settings.instance_id}"
            )
            singleton_lock = os.path.join(recovery_profile, "SingletonLock")
            try:
                if os.path.exists(singleton_lock):
                    os.remove(singleton_lock)
                    logger.info(f"Cleaned up stale SingletonLock at {singleton_lock}")
            except Exception as e:
                logger.warning(f"Failed to clean SingletonLock: {e}")
                # 如果删不掉，尝试删除整个 profile 目录重建
                try:
                    shutil.rmtree(recovery_profile, ignore_errors=True)
                    logger.info(
                        f"Removed entire recovery profile directory: {recovery_profile}"
                    )
                except Exception:
                    pass

            ctx = await pw.chromium.launch_persistent_context(
                user_data_dir=recovery_profile,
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
            # 等待页面内容出现，而不是固定 5 秒
            try:
                await page.wait_for_selector(
                    'button, a, [class*="card"]', timeout=10000
                )
            except Exception:
                pass
            await asyncio.sleep(1)  # 最小缓冲

            # Step 2: Check if login is needed
            login_link = page.locator('text="登录/注册"')
            needs_login = await login_link.count() > 0 and await login_link.is_visible()

            if needs_login:
                logger.info(
                    "Recovery: login required, clicking login button on pool page"
                )
                result = await self._login_from_pool_page(page, ctx)
                if not result:
                    return RecoveryResult(
                        success=False,
                        message="Failed to login from pool page",
                    )
                # _login_from_pool_page 内部已经验证了 pool 页面可访问，
                # 并且最后一次导航停留在 pool 页面上，不需要重复导航。
                logger.info("Recovery: login verified, continuing to select pool")

            # Step 3: Try advanced pool first
            logger.info("Recovery: selecting pool")
            advanced_btn = page.locator('button:has-text("高级号池")').first
            if await advanced_btn.count() > 0 and await advanced_btn.is_visible():
                await advanced_btn.click()
                # 等待卡片出现，而不是固定 5 秒
                try:
                    await page.wait_for_selector(
                        '[class*="card-container"]:visible', timeout=10000
                    )
                except Exception:
                    pass
                await asyncio.sleep(1)
                logger.info("Recovery: switched to advanced pool")

            # Step 3.5: 读取积分信息（顺路采集，不额外开销）
            scraped_credits = await self._scrape_credits(page)

            # Step 4: Click specified pool card
            cards = page.locator('[class*="card-container"]:visible')
            card_count = await cards.count()
            if card_count == 0:
                return RecoveryResult(
                    success=False,
                    message=f"No pool cards found (count={card_count})",
                )

            # 检查 pool_index 是否越界
            if pool_index >= card_count:
                logger.warning(
                    f"Recovery: pool_index={pool_index} out of range (total {card_count}), "
                    f"falling back to first card"
                )
                pool_index = 0

            logger.info(
                f"Recovery: found {card_count} pool cards, clicking #{pool_index}"
            )
            pages_before = len(ctx.pages)
            await cards.nth(pool_index).click()

            # Wait for new tab - 用更短的间隔轮询
            new_url = ""
            for i in range(20):
                await asyncio.sleep(1)  # 1秒间隔而不是2秒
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

            # 等待聊天页面加载 - 用条件等待而不是固定 sleep
            try:
                await target_page.wait_for_selector("#prompt-textarea", timeout=15000)
            except Exception:
                # 如果 15 秒内没出现输入框，再等一下
                await asyncio.sleep(3)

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

            recovery_succeeded = True
            return RecoveryResult(
                success=True,
                new_base_url=base_url,
                cookies=relevant_cookies,
                message=f"Pool re-entered successfully. New URL: {base_url}, chat_ready={has_input}, pool_index={pool_index}",
                browser_context=ctx,
                browser_page=target_page,
                playwright_instance=pw,
                credits=scraped_credits,
            )

        except Exception as e:
            logger.error(f"Recovery failed: {e}")
            return RecoveryResult(
                success=False,
                message=f"Recovery error: {e}",
            )
        finally:
            # 失败时关闭资源；成功时由 adopt_context 接管
            if not recovery_succeeded:
                try:
                    if ctx:
                        await ctx.close()
                except Exception:
                    pass
                try:
                    if pw:
                        await pw.stop()
                except Exception:
                    pass

    async def _scrape_credits(self, page) -> Optional[Dict]:
        """从 pool 页面提取积分信息。

        页面上的文本格式类似：通用 66.8/200  高级 36/100
        在已登录的 pool 页面左侧显示。
        """
        import re

        try:
            # 获取页面全文
            text = await page.inner_text("body")
            result = {}

            # 匹配通用积分：通用 66.8/200
            m_std = re.search(r"通用\s*(\d+\.?\d*)\s*/\s*(\d+\.?\d*)", text)
            if m_std:
                result["standard_used"] = float(m_std.group(1))
                result["standard_total"] = float(m_std.group(2))

            # 匹配高级积分：高级 36/100
            m_pre = re.search(r"高级\s*(\d+\.?\d*)\s*/\s*(\d+\.?\d*)", text)
            if m_pre:
                result["premium_used"] = float(m_pre.group(1))
                result["premium_total"] = float(m_pre.group(2))

            if result:
                logger.info(f"Recovery: scraped credits: {result}")
                return result
            else:
                logger.debug("Recovery: no credits info found on pool page")
                return None
        except Exception as e:
            logger.debug(f"Recovery: failed to scrape credits: {e}")
            return None

    async def fetch_credits_standalone(self, timeout_sec: int = 30) -> Optional[Dict]:
        """独立浏览器访问 pool 页面获取积分，不影响主 session。

        开一个轻量级浏览器 → 导航到 pool 页面 → 读积分 → 关掉浏览器。
        使用独立的 profile 目录，不碰主浏览器也不碰 recovery profile。
        """
        pw = None
        ctx = None
        credits_profile = f"/tmp/aizex-credits-profile-{self.settings.instance_id}"
        try:
            pw = await async_playwright().start()

            # 清理可能残留的 SingletonLock
            singleton_lock = os.path.join(credits_profile, "SingletonLock")
            try:
                if os.path.exists(singleton_lock):
                    os.remove(singleton_lock)
            except Exception:
                try:
                    shutil.rmtree(credits_profile, ignore_errors=True)
                except Exception:
                    pass

            ctx = await pw.chromium.launch_persistent_context(
                user_data_dir=credits_profile,
                headless=False,
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                ],
                viewport={"width": 800, "height": 600},
            )
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()

            # 导航到 pool 页面
            logger.info("fetch_credits: navigating to pool page")
            await page.goto(self.POOL_URL, wait_until="domcontentloaded", timeout=15000)
            try:
                await page.wait_for_selector(
                    'button, a, [class*="card"]', timeout=10000
                )
            except Exception:
                pass
            await asyncio.sleep(2)

            # 如果需要登录
            login_link = page.locator('text="登录/注册"')
            if await login_link.count() > 0 and await login_link.is_visible():
                logger.info("fetch_credits: login required")
                login_ok = await self._login_from_pool_page(page, ctx)
                if not login_ok:
                    logger.warning("fetch_credits: login failed")
                    return None
                await page.goto(
                    self.POOL_URL, wait_until="domcontentloaded", timeout=15000
                )
                try:
                    await page.wait_for_selector(
                        'button, a, [class*="card"]', timeout=10000
                    )
                except Exception:
                    pass
                await asyncio.sleep(2)

            # 读取积分
            credits = await self._scrape_credits(page)
            logger.info(f"fetch_credits: result = {credits}")
            return credits

        except Exception as e:
            logger.error(f"fetch_credits failed: {e}")
            return None
        finally:
            try:
                if ctx:
                    await ctx.close()
            except Exception:
                pass
            try:
                if pw:
                    await pw.stop()
            except Exception:
                pass

    async def _login_from_pool_page(self, page: Page, ctx: BrowserContext) -> bool:
        """Login by clicking the login button on the pool page.

        流程：点击登录 → Authing 认证 → 等待跳转回 aizex → 导航到 pool 页面验证。
        """
        try:
            login_link = page.locator('text="登录/注册"').first
            if await login_link.count() == 0 or not await login_link.is_visible():
                logger.error("Recovery: login button not found")
                return False

            await login_link.click()

            # Wait for Authing page - usersDocument 是中间跳转，不是登录成功
            logger.info("Recovery: clicked login, waiting for redirect...")
            reached_authing = False
            for i in range(30):  # 等待最多 30 秒
                await asyncio.sleep(1)
                url = page.url
                if "authing" in url:
                    logger.info("Recovery: reached Authing")
                    reached_authing = True
                    break
                # usersDocument 是中间页，继续等待它跳转到 Authing
                if "usersDocument" in url:
                    if i == 0:
                        logger.info(
                            f"Recovery: at intermediate page {url}, waiting for Authing redirect..."
                        )
                    continue
                # 到了 aizex.net 的其他页面（非 plusPool、非 usersDocument），
                # 说明 Authing SSO 确实有效
                if "aizex.net" in url and "plusPool" not in url:
                    logger.info(
                        f"Recovery: redirected to {url}, verifying pool access..."
                    )
                    await asyncio.sleep(3)
                    return await self._verify_pool_accessible(page)

            if not reached_authing:
                if "aizex.net" in page.url:
                    logger.info(
                        "Recovery: seems already logged in, verifying pool access..."
                    )
                    await asyncio.sleep(3)
                    return await self._verify_pool_accessible(page)
                logger.error(f"Recovery: unexpected URL {page.url}")
                return False

            # On Authing page - wait for visible input fields
            logger.info("Recovery: waiting for login form...")
            try:
                await page.wait_for_selector("input:visible", timeout=30000)
                await asyncio.sleep(1)
            except Exception:
                # 可能已经自动登录了（Authing 有 session）
                if "aizex.net" in page.url and "authing" not in page.url:
                    logger.info("Recovery: auto-logged in via Authing session")
                    await asyncio.sleep(3)
                    return await self._verify_pool_accessible(page)

            # Check again - might have auto-logged in while waiting
            if "aizex.net" in page.url and "authing" not in page.url:
                logger.info("Recovery: auto-logged in")
                await asyncio.sleep(3)
                return await self._verify_pool_accessible(page)

            # Need to fill credentials
            await asyncio.sleep(0.5)
            email_input = page.locator("input:visible").first
            pwd_input = page.locator("input[type='password']:visible").first

            if await email_input.count() == 0 or await pwd_input.count() == 0:
                logger.error("Recovery: no input fields found")
                return False

            await email_input.fill(self.email)
            await asyncio.sleep(0.3)
            await pwd_input.fill(self.password)
            await asyncio.sleep(0.3)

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

            # Wait for redirect back to aizex
            try:
                await page.wait_for_url("**/aizex.net/**", timeout=30000)
                logger.info(f"Recovery: logged in, at {page.url}")
                await asyncio.sleep(3)  # 等 Cloudflare cookie 传播
                return await self._verify_pool_accessible(page)
            except Exception:
                pass

            # fallback: 轮询检查
            for i in range(10):
                await asyncio.sleep(1)
                if "aizex.net" in page.url and "authing" not in page.url:
                    logger.info(f"Recovery: logged in, at {page.url}")
                    await asyncio.sleep(3)
                    return await self._verify_pool_accessible(page)

            logger.error(f"Recovery: stuck at {page.url}")
            return False

        except Exception as e:
            logger.error(f"Recovery login failed: {e}")
            return False

    async def _verify_pool_accessible(self, page: Page) -> bool:
        """导航到 pool 页面，验证登录是否真正生效。

        带重试：最多尝试 3 次，每次之间等 5 秒让 Cloudflare 完成验证。
        """
        for attempt in range(3):
            try:
                logger.info(
                    f"Recovery: verifying pool access (attempt {attempt + 1}/3)..."
                )
                await page.goto(
                    self.POOL_URL, wait_until="domcontentloaded", timeout=30000
                )
                try:
                    await page.wait_for_selector(
                        'button, a, [class*="card"]', timeout=10000
                    )
                except Exception:
                    pass
                await asyncio.sleep(2)

                # 检查是否还需要登录
                login_link = page.locator('text="登录/注册"')
                needs_login = (
                    await login_link.count() > 0 and await login_link.is_visible()
                )

                if not needs_login:
                    logger.info("Recovery: pool page accessible, login verified")
                    return True

                logger.warning(
                    f"Recovery: pool page still shows login required "
                    f"(attempt {attempt + 1}/3), waiting..."
                )
                await asyncio.sleep(5)  # 等 Cloudflare 验证完成

            except Exception as e:
                logger.warning(f"Recovery: pool access check failed: {e}")
                await asyncio.sleep(5)

        logger.error("Recovery: pool page still requires login after 3 attempts")
        return False
