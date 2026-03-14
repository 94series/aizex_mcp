"""PageSentinel：持续监控页面状态，检测异常。

不是一个后台线程，而是在每次 run_locked 进入时调用的检查函数。
"""

import logging
from dataclasses import dataclass
from typing import Optional, List
from playwright.async_api import Page

logger = logging.getLogger(__name__)


@dataclass
class PageDiagnosis:
    """页面诊断结果。"""
    healthy: bool
    issues: List[str]
    error_code: Optional[str] = None
    needs_navigation: bool = False
    needs_recovery: bool = False


class PageSentinel:
    """在每次操作前后检查页面状态。"""
    
    def __init__(self, settings):
        self.settings = settings
        # 记录上次成功操作时的 URL，用于检测页面跳转
        self.last_good_url: Optional[str] = None
    
    async def pre_check(self, page: Page) -> PageDiagnosis:
        """操作前的快速健康检查。在 run_locked 内调用。
        
        检查内容：
        1. URL 是否还在 Aizex 域名上（含 "memofun"）
        2. 是否 about:blank
        3. 是否有 Cloudflare challenge
        4. 是否有"其他地方登录"被踢文本
        
        注意：pre_check 要快（不超过 500ms），不做复杂查询。
        """
        issues = []
        
        try:
            # 1. URL 检查：页面是否还在 Aizex 域名上
            current_url = page.url or ""
            if not current_url or current_url == "about:blank":
                return PageDiagnosis(
                    healthy=False,
                    issues=["Page is blank"],
                    error_code="PAGE_NAVIGATION_LOST",
                    needs_navigation=True,
                )
            
            # 检查是否还在 Aizex 域名上
            if "memofun" not in current_url and "aizex" not in current_url:
                # 可能是 Cloudflare 验证页
                if "challenge" in current_url or "cloudflare" in current_url.lower():
                    return PageDiagnosis(
                        healthy=False,
                        issues=["Cloudflare challenge detected"],
                        error_code="CLOUDFLARE_BLOCKED",
                        needs_recovery=True,
                    )
                return PageDiagnosis(
                    healthy=False,
                    issues=[f"Page navigated away: {current_url}"],
                    error_code="PAGE_NAVIGATION_LOST",
                    needs_navigation=True,
                )
            
            # 2. 检查是否有系统级弹窗/遮挡（例如"您的账号在其他地方登录"弹窗）
            # 使用 timeout=1000 避免长时间卡住
            try:
                # 检查多个登录态异常关键词
                kicked_keywords = [
                    "其他地方登录",
                    "号池重进",
                    "登录态异常",
                    "重新登录",
                    "session expired"
                ]
                
                for keyword in kicked_keywords:
                    kicked_locator = page.locator(f':has-text("{keyword}")')
                    kicked_count = await kicked_locator.count(timeout=500)  # 更短的超时
                    if kicked_count > 0:
                        # 检查是否可见
                        for i in range(kicked_count):
                            if await kicked_locator.nth(i).is_visible():
                                return PageDiagnosis(
                                    healthy=False,
                                    issues=[f"Session kicked detected: {keyword}"],
                                    error_code="SESSION_KICKED",
                                    needs_recovery=True,
                                )
            except Exception as e:
                # locator 查询失败，不视为错误，继续检查
                logger.debug(f"Kicked text check failed: {e}")
            
            # 3. 记录当前 URL 为最后正常 URL
            self.last_good_url = current_url
            
            return PageDiagnosis(healthy=True, issues=[])
            
        except Exception as e:
            # sentinel 的任何异常都不能阻塞主流程
            logger.warning(f"PageSentinel pre_check failed: {e}")
            # 出错时当作 healthy 继续，避免因为 sentinel 自身问题阻塞主流程
            return PageDiagnosis(healthy=True, issues=[f"Sentinel error: {e}"])
    
    async def post_check(self, page: Page, action_name: str) -> PageDiagnosis:
        """操作后的检查。检测操作是否导致了异常状态。
        
        扫描页面上可见的 error toast / alert / warning。
        只记录 warning 日志，不抛异常（post_check 是信息性的）。
        """
        try:
            # 检查是否出现了错误 toast/弹窗
            error_selectors = [
                '[class*="toast"][class*="error"]',
                '[class*="alert"][class*="error"]',
                '[role="alert"]',
                '[class*="warning"]:visible',
                '[class*="error"]:visible',
            ]
            
            for sel in error_selectors:
                try:
                    elements = page.locator(sel)
                    count = await elements.count(timeout=1000)
                    for i in range(count):
                        if await elements.nth(i).is_visible():
                            text = (await elements.nth(i).text_content() or "").strip()
                            if text:
                                logger.warning(f"Post-check detected error after {action_name}: {text}")
                                return PageDiagnosis(
                                    healthy=False,
                                    issues=[text],
                                    error_code=self._classify_error(text),
                                )
                except Exception:
                    # 某个选择器失败，继续检查下一个
                    continue
            
            return PageDiagnosis(healthy=True, issues=[])
            
        except Exception as e:
            # sentinel 的任何异常都不能阻塞主流程
            logger.warning(f"PageSentinel post_check failed: {e}")
            # 出错时当作 healthy 继续
            return PageDiagnosis(healthy=True, issues=[f"Sentinel error: {e}"])
    
    def _classify_error(self, text: str) -> str:
        """根据错误文本分类错误代码。"""
        text_lower = text.lower()
        
        # 附件上限
        if any(kw in text for kw in ["附件", "上限", "limit", "maximum", "too many"]):
            return "ATTACHMENT_LIMIT"
        
        # Session 被踢 - 补充更多关键词
        session_kicked_keywords = [
            "其他地方登录", "号池重进", "登录态异常", "重新登录", "session expired"
        ]
        if any(kw in text for kw in session_kicked_keywords):
            return "SESSION_KICKED"
        
        # Cloudflare
        if "cloudflare" in text_lower or "challenge" in text_lower:
            return "CLOUDFLARE_BLOCKED"
        
        # 登录相关
        if any(kw in text_lower for kw in ["login", "sign in", "authenticate"]):
            return "LOGIN_REQUIRED"
        
        # 发送冷却
        if any(kw in text_lower for kw in ["cooldown", "wait", "稍后", "过快"]):
            return "SEND_COOLDOWN"
        
        # 超时
        if any(kw in text_lower for kw in ["timeout", "超时", "timed out"]):
            return "TIMEOUT"
        
        # 选择器未找到
        if any(kw in text_lower for kw in ["selector", "element", "not found", "找不到"]):
            return "SELECTOR_NOT_FOUND"
        
        # 文件未找到
        if any(kw in text_lower for kw in ["file", "文件", "not found", "不存在"]):
            return "FILE_NOT_FOUND"
        
        # AI 生成错误
        if any(kw in text_lower for kw in ["generation", "生成", "error", "出错"]):
            return "GENERATION_ERROR"
        
        return "UNKNOWN"