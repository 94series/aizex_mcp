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
        service = AizexService(settings, selectors, engine, auth, actions, state)
        
        # 添加 slot_id 属性用于日志诊断
        service.slot_id = slot_id
        return service

    async def start(self) -> None:
        """依次启动所有 slot。单个 slot 失败时用现有恢复工具重试，仍失败则跳过。"""
        for slot_id, pool_idx in enumerate(self.pool_indices):
            logger.info(f"SlotPool: starting slot {slot_id} → pool #{pool_idx}")
            
            service = self._make_service(slot_id, pool_idx)
            success = False

            # 第 1 次：正常 startup（内部已包含一次 auto_recover）
            try:
                await service.startup()
                if service._session_valid:
                    success = True
            except Exception as e:
                logger.warning(f"SlotPool: slot {slot_id} startup exception: {e}")

            # 第 2 次：用 recover_session 重新进入号池
            if not success:
                logger.info(f"SlotPool: slot {slot_id} retrying via recover_session...")
                await asyncio.sleep(5)
                try:
                    result = await service.recover_session(timeout_sec=120)
                    if result.success and service._session_valid:
                        success = True
                        logger.info(f"SlotPool: slot {slot_id} recovered via recover_session")
                except Exception as e:
                    logger.warning(f"SlotPool: slot {slot_id} recover_session failed: {e}")

            # 第 3 次：关掉浏览器，重建 service，重新 startup
            if not success:
                logger.info(f"SlotPool: slot {slot_id} retrying with fresh browser...")
                try:
                    await service.shutdown()
                except Exception:
                    pass
                await asyncio.sleep(5)

                service = self._make_service(slot_id, pool_idx)
                try:
                    await service.startup()
                    if service._session_valid:
                        success = True
                        logger.info(f"SlotPool: slot {slot_id} recovered via fresh startup")
                except Exception as e:
                    logger.warning(f"SlotPool: slot {slot_id} fresh startup failed: {e}")

            if success:
                self._services[slot_id] = service
                logger.info(f"SlotPool: slot {slot_id} ready")
            else:
                logger.warning(f"SlotPool: slot {slot_id} (pool #{pool_idx}) 全部重试失败，跳过")
                try:
                    await service.shutdown()
                except Exception:
                    pass

            # 两个 slot 之间等一下
            if slot_id < self.num_slots - 1:
                await asyncio.sleep(5)

        if not self._services:
            raise RuntimeError("所有 Slot 都启动失败")

        actual = len(self._services)
        if actual < self.num_slots:
            logger.warning(
                f"SlotPool: {actual}/{self.num_slots} slots ready "
                f"(跳过了 {self.num_slots - actual} 个)"
            )
        else:
            logger.info(f"SlotPool: all {actual} slots ready")

    def get(self, slot_id: int) -> AizexService:
        """获取指定 slot 的 service。"""
        return self._services[slot_id]

    def active_slot_ids(self) -> List[int]:
        """返回已成功启动的 slot ID 列表。"""
        return sorted(self._services.keys())

    async def stop(self) -> None:
        """停止所有 slot。"""
        for slot_id, service in self._services.items():
            try:
                await service.shutdown()
            except Exception as e:
                logger.warning(f"SlotPool: error stopping slot {slot_id}: {e}")
        self._services.clear()
        logger.info("SlotPool: all slots stopped")