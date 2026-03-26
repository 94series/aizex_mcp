"""Configuration settings for Aizex MCP."""

import logging
from pathlib import Path
from typing import Optional

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="AIZEX_",
        case_sensitive=False,
        extra="ignore",
    )

    # Aizex URLs
    base_url: str = Field(
        default="https://your-aizex-domain",
        description="Base URL of the Aizex instance",
    )
    chat_url: str = Field(
        default="https://your-aizex-domain/chat",
        description="URL of the Aizex chat page",
    )
    login_url: str = Field(
        default="https://your-aizex-domain/login",
        description="URL of the Aizex login page",
    )

    # Authentication credentials
    username: str = Field(
        default="your_username",
        description="Username for Aizex login",
    )
    password: str = Field(
        default="your_password",
        description="Password for Aizex login",
    )

    # Browser directories
    browser_user_data_dir: Path = Field(
        default=Path("/srv/aizex/profile"),
        description="Directory for browser user data (persistent context)",
    )
    browser_downloads_dir: Path = Field(
        default=Path("/srv/aizex/downloads"),
        description="Directory for browser downloads",
    )
    browser_artifacts_dir: Path = Field(
        default=Path("/srv/aizex/artifacts"),
        description="Directory for debug artifacts (screenshots, HTML dumps)",
    )

    # Browser launch options
    browser_headless: bool = Field(
        default=False,
        description="Whether to run browser in headless mode (False recommended: headless is blocked by Cloudflare)",
    )
    browser_channel: str = Field(
        default="chromium",
        description="Browser channel to use (chromium, chrome, chrome-beta, etc.)",
    )
    browser_launch_timeout_ms: int = Field(
        default=30000,
        description="Timeout for browser launch in milliseconds",
        ge=1000,
    )
    page_timeout_ms: int = Field(
        default=30000,
        description="Default timeout for page operations in milliseconds",
        ge=1000,
    )

    # Generation waiting settings
    wait_generation_timeout_sec: int = Field(
        default=900,
        description="Maximum time to wait for generation to complete in seconds",
        ge=10,
    )
    poll_interval_ms: int = Field(
        default=1200,
        description="Interval between polling for generation status in milliseconds",
        ge=100,
    )
    text_stability_window_ms: int = Field(
        default=800,
        description="Time window to wait for text stability in milliseconds",
        ge=100,
    )

    # Multi-instance support
    instance_id: str = Field(
        default="0",
        description="实例编号，多并发时区分不同进程。影响浏览器 profile、session 文件等路径隔离",
    )
    pool_index: int = Field(
        default=0,
        description="号池卡片索引（0-15），多并发时每个实例进不同号池",
        ge=0,
    )

    # Selector configuration
    selector_file: Path = Field(
        default=Path("config/selectors/aizex.yaml"),
        description="Path to the YAML file containing CSS selectors",
    )

    def _ensure_instance_suffix(self, path: Path) -> Path:
        """确保路径只追加一次 instance_id 后缀。"""
        if self.instance_id == "0":
            return path

        suffix = f"-{self.instance_id}"
        text = str(path)

        if text.endswith(suffix):
            return path

        return Path(text + suffix)

    def ensure_directories(self) -> None:
        """Create necessary directories if they don't exist.
        
        多实例时按 instance_id 隔离浏览器目录，避免 Chromium SingletonLock 冲突。
        instance_id="0" 时不加后缀，保持单实例行为不变。
        并且该方法必须是幂等的：重复调用不能重复追加后缀。
        """
        self.browser_user_data_dir = self._ensure_instance_suffix(
            self.browser_user_data_dir
        )
        self.browser_downloads_dir = self._ensure_instance_suffix(
            self.browser_downloads_dir
        )
        self.browser_artifacts_dir = self._ensure_instance_suffix(
            self.browser_artifacts_dir
        )

        self.browser_user_data_dir.mkdir(parents=True, exist_ok=True)
        self.browser_downloads_dir.mkdir(parents=True, exist_ok=True)
        self.browser_artifacts_dir.mkdir(parents=True, exist_ok=True)

    def update_base_url(self, new_url: str) -> None:
        """Update the base URL and chat URL after pool recovery."""
        self.base_url = new_url
        self.chat_url = new_url + "/chat"
