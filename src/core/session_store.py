"""运行时会话状态管理。

与 Settings 的区别：
- Settings 管静态配置（从 .env 读取，启动后不变）
- SessionStore 管运行时状态（URL、cookies，随 recovery 变化，需要持久化到磁盘）

持久化文件：
- .last_chat_url  — 上次 recovery 成功后的 Aizex 聊天域名（memofun.net 或 aizex.net）
- .last_cookies.json — 上次 recovery 成功后的浏览器 cookies
"""

import json
import logging
import os
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

from dataclasses import dataclass


@dataclass
class CreditInfo:
    """积分信息，从 pool 页面提取。"""

    standard_used: float = 0.0
    standard_total: float = 0.0
    premium_used: float = 0.0
    premium_total: float = 0.0
    fetched_at: str = ""  # ISO timestamp

    def standard_remaining(self) -> float:
        return self.standard_total - self.standard_used

    def premium_remaining(self) -> float:
        return self.premium_total - self.premium_used

    def to_dict(self) -> dict:
        return {
            "standard_used": self.standard_used,
            "standard_total": self.standard_total,
            "standard_remaining": self.standard_remaining(),
            "premium_used": self.premium_used,
            "premium_total": self.premium_total,
            "premium_remaining": self.premium_remaining(),
            "fetched_at": self.fetched_at,
        }


class SessionStore:
    """管理运行时会话状态的读写和持久化。"""

    def __init__(self, project_root: str = None, instance_id: str = "0"):
        """初始化 SessionStore。

        Args:
            project_root: 项目根目录路径。如果不传，从本文件位置推算：
                          src/core/session_store.py -> ../../
            instance_id: 实例编号，用于文件路径隔离。默认 "0"（单实例）。
        """
        if project_root:
            self._root = project_root
        else:
            self._root = os.path.normpath(
                os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
            )

        # 文件路径隔离：instance_id != "0" 时加后缀
        suffix = f".{instance_id}" if instance_id != "0" else ""
        runtime_dir = os.path.join(self._root, "runtime")
        os.makedirs(runtime_dir, exist_ok=True)
        self._url_file = os.path.join(runtime_dir, f"chat_url{suffix}")
        self._cookie_file = os.path.join(runtime_dir, f"cookies{suffix}.json")

        # 内存中的当前活跃 base URL（recovery 后更新）
        self._active_base_url: str = ""
        self._credits: CreditInfo | None = None

    # ── URL 管理 ──────────────────────────────────────────────────

    def _is_supported_chat_host(self, url: str) -> bool:
        """判断 URL 是否是受支持的 Aizex 聊天域名。"""
        try:
            host = urlparse(url).netloc.lower()
        except Exception:
            return False

        return host.endswith(".memofun.net") or host.endswith(".aizex.net")

    def save_chat_url(self, url: str) -> None:
        """把最新的 chat URL 写到磁盘。recovery 成功后调用。"""
        try:
            with open(self._url_file, "w") as f:
                f.write(url.strip())
            logger.info(f"SessionStore: saved chat URL: {url.strip()}")
        except Exception as e:
            logger.warning(f"SessionStore: failed to save chat URL: {e}")

    def load_chat_url(self) -> str:
        """读取上次保存的 chat URL。无效则返回空字符串。"""
        try:
            with open(self._url_file) as f:
                url = f.read().strip()
                if url and self._is_supported_chat_host(url):
                    return url
        except Exception:
            pass
        return ""

    def set_active_base_url(self, url: str) -> None:
        """更新内存中的当前活跃 base URL。

        recovery 成功后调用。同时持久化到磁盘。

        Args:
            url: base URL (如 https://leopard-x.memofun.net 或 https://mana-x.aizex.net)
        """
        self._active_base_url = url
        # 保存完整的 chat URL
        chat_url = url + "/chat" if not url.endswith("/chat") else url
        self.save_chat_url(chat_url)

    def get_active_base_url(self) -> str:
        """获取当前活跃的 base URL。

        优先级：内存 > 磁盘文件 > 空字符串
        """
        if self._active_base_url:
            return self._active_base_url
        return self.load_chat_url()

    def get_nav_url(self, fallback_chat_url: str) -> str:
        """获取导航用的 URL。

        优先使用活跃 URL + /chat，否则 fallback 到 Settings 中的 chat_url。

        Args:
            fallback_chat_url: Settings.chat_url，当没有活跃 URL 时使用
        """
        active = self.get_active_base_url()
        if active:
            # 确保返回完整的 chat URL
            if active.endswith("/chat"):
                return active
            else:
                return active + "/chat"
        return fallback_chat_url

    def is_on_correct_page(self, current_url: str, fallback_chat_url: str) -> bool:
        """检查当前 URL 是否已经在正确的聊天 host 上。"""
        if not current_url or current_url == "about:blank":
            return False

        nav_url = self.get_nav_url(fallback_chat_url)

        if not self._is_supported_chat_host(current_url):
            return False
        if not self._is_supported_chat_host(nav_url):
            return False

        try:
            current_host = urlparse(current_url).netloc.lower()
            nav_host = urlparse(nav_url).netloc.lower()
            return bool(current_host and nav_host and current_host == nav_host)
        except Exception:
            return False

    # ── Cookie 管理 ────────────────────────────────────────────────

    def save_cookies(self, cookies: list) -> None:
        """把 session cookies 保存到磁盘。recovery 成功后调用。"""
        try:
            with open(self._cookie_file, "w") as f:
                json.dump(cookies, f)
            logger.info(f"SessionStore: saved {len(cookies)} cookies")
        except Exception as e:
            logger.warning(f"SessionStore: failed to save cookies: {e}")

    def load_cookies(self) -> list:
        """读取上次保存的 cookies。无效则返回空 list。"""
        try:
            with open(self._cookie_file) as f:
                cookies = json.load(f)
                if isinstance(cookies, list) and len(cookies) > 0:
                    return cookies
        except Exception:
            pass
        return []

    # ── 积分缓存 ────────────────────────────────────────────────

    def update_credits(self, info: "CreditInfo") -> None:
        """更新积分缓存。recover 经过 pool 页面时调用。"""
        self._credits = info
        logger.info(
            f"SessionStore: credits updated - "
            f"standard {info.standard_used}/{info.standard_total}, "
            f"premium {info.premium_used}/{info.premium_total}"
        )

    def get_credits(self) -> "CreditInfo | None":
        """获取缓存的积分信息。可能为 None（从未读取过）。"""
        return getattr(self, "_credits", None)
