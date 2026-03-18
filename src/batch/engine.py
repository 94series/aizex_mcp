"""SlotPool：管理多个独立的 AizexService 实例。

每个 slot 拥有独立的浏览器进程、persistent context 和号池。
通过 Settings.model_copy 派生配置，复用现有的多实例隔离机制。
"""

import asyncio
import logging
import time
from pathlib import Path
from typing import Dict, List, Optional

from src.core.settings import Settings
from src.browser.state import StateMachine, AizexStatus
from src.browser.selectors import SelectorManager
from src.browser.engine import BrowserEngine
from src.browser.auth import LoginManager
from src.browser.actions import BrowserActions
from src.browser.service import AizexService

logger = logging.getLogger(__name__)


class SlotPool:
    """管理 N 个 AizexService slot。"""

    def __init__(self, num_slots: int, pool_indices: List[int]):
        """
        Args:
            num_slots: 并发数。
            pool_indices: 每个 slot 进入的号池编号，长度必须等于 num_slots。
        """
        if len(pool_indices) != num_slots:
            raise ValueError(
                f"pool_indices 长度 ({len(pool_indices)}) != num_slots ({num_slots})"
            )
        if len(set(pool_indices)) != len(pool_indices):
            raise ValueError(f"pool_indices 不能重复: {pool_indices}")

        self.num_slots = num_slots
        self.pool_indices = pool_indices
        self._base_settings = Settings()
        self._services: Dict[int, AizexService] = {}

    def _make_service(self, slot_id: int, pool_index: int) -> AizexService:
        """为指定 slot 创建独立的 AizexService 实例。"""
        # 批处理场景所有 slot 都用非 "0" 的 instance_id，
        # 强制走 recovery 进入指定号池（避免复用旧 cookies 进错号池）
        instance_id = str(slot_id) if slot_id != 0 else "batch_0"
        settings = self._base_settings.model_copy(update={
            "instance_id": instance_id,
            "pool_index": pool_index,
        })
        settings.ensure_directories()

        state = StateMachine()
        selectors = SelectorManager(settings.selector_file)
        engine = BrowserEngine(settings, state)
        auth = LoginManager(settings, state, selectors)
        actions = BrowserActions(engine, selectors, state)
        return AizexService(settings, selectors, engine, auth, actions, state)

    async def start(self) -> None:
        """依次启动所有 slot（每个会弹出浏览器窗口并进入号池）。"""
        for slot_id, pool_idx in enumerate(self.pool_indices):
            logger.info(f"SlotPool: starting slot {slot_id} → pool #{pool_idx}")
            service = self._make_service(slot_id, pool_idx)
            await service.startup()

            if not service._session_valid:
                raise RuntimeError(
                    f"Slot {slot_id} 启动失败：无法进入号池 #{pool_idx}"
                )

            self._services[slot_id] = service
            logger.info(f"SlotPool: slot {slot_id} ready")

            # 两个 slot 之间等一下，避免同时弹浏览器
            if slot_id < self.num_slots - 1:
                await asyncio.sleep(5)

    def get(self, slot_id: int) -> AizexService:
        """获取指定 slot 的 service。"""
        return self._services[slot_id]

    async def stop(self) -> None:
        """停止所有 slot。"""
        for slot_id, service in self._services.items():
            try:
                await service.shutdown()
            except Exception as e:
                logger.warning(f"SlotPool: error stopping slot {slot_id}: {e}")
        self._services.clear()
        logger.info("SlotPool: all slots stopped")