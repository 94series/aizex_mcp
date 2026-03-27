"""积分监控模块。

职责：
1. 缓存模型积分消耗信息（从 list_models 获取）
2. 检查当前积分是否足够执行下一个任务
3. 等待积分恢复（每 30 分钟检测一次）
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Dict, Optional

logger = logging.getLogger(__name__)

# 积分检测间隔（秒）
CREDIT_CHECK_INTERVAL = 1800  # 30 分钟


@dataclass
class ModelCost:
    """单个模型的积分消耗。"""

    name: str
    standard_cost: float = 0.0  # 每轮消耗的标准积分
    premium_cost: float = 0.0  # 每轮消耗的高级积分


@dataclass
class CreditStatus:
    """当前积分状态。"""

    standard_used: float = 0.0
    standard_total: float = 0.0
    premium_used: float = 0.0
    premium_total: float = 0.0
    last_check_time: float = 0.0

    @property
    def standard_remaining(self) -> float:
        return self.standard_total - self.standard_used

    @property
    def premium_remaining(self) -> float:
        return self.premium_total - self.premium_used

    def can_afford(self, cost: ModelCost) -> bool:
        """判断当前积分是否够执行一轮。"""
        if cost.standard_cost > 0 and self.standard_remaining < cost.standard_cost:
            return False
        if cost.premium_cost > 0 and self.premium_remaining < cost.premium_cost:
            return False
        return True

    def __str__(self) -> str:
        return (
            f"标准积分: {self.standard_remaining:.1f}/{self.standard_total:.0f}, "
            f"高级积分: {self.premium_remaining:.1f}/{self.premium_total:.0f}"
        )


class CreditMonitor:
    """积分监控器。由 JobRunner 持有，所有 worker 共享。

    用法：
        monitor = CreditMonitor()
        # 初始化时缓存模型消耗信息
        await monitor.load_model_costs(service)
        # 每个任务执行前检查
        await monitor.ensure_credits(service, model_name)
    """

    def __init__(self):
        self._model_costs: Dict[str, ModelCost] = {}
        self._status = CreditStatus()
        self._pause_event = asyncio.Event()
        self._pause_event.set()  # 初始状态：不暂停
        self._refreshing = False  # 防止多个 worker 同时刷新
        self._lock = asyncio.Lock()

    @property
    def status(self) -> CreditStatus:
        return self._status

    @property
    def is_paused(self) -> bool:
        return not self._pause_event.is_set()

    async def load_model_costs(self, service) -> None:
        """从 list_models 获取所有模型的积分消耗信息并缓存。

        ModelInfo 实际字段：name, display_name, is_current, cost_multiplier, credit_type
        credit_type: "standard" | "premium"
        cost_multiplier: 每轮消耗的积分数

        只需要在 runner 启动时调用一次。
        service 是任意一个 slot 的 AizexService 实例。
        """
        try:
            result = await service.list_models()
            if not result.success:
                logger.warning(
                    f"list_models failed: {result.message}，积分监控将不可用"
                )
                return

            for model_info in result.models:
                name = getattr(model_info, "name", "")
                cost_multiplier = getattr(model_info, "cost_multiplier", 1.0)
                credit_type = getattr(model_info, "credit_type", "standard")

                if name:
                    cost = float(cost_multiplier)
                    if credit_type == "premium":
                        self._model_costs[name] = ModelCost(
                            name=name, standard_cost=0.0, premium_cost=cost
                        )
                    else:
                        self._model_costs[name] = ModelCost(
                            name=name, standard_cost=cost, premium_cost=0.0
                        )

            logger.info(f"已加载 {len(self._model_costs)} 个模型的积分消耗信息")
            for name, cost in self._model_costs.items():
                logger.debug(
                    f"  {name}: 标准={cost.standard_cost}, 高级={cost.premium_cost}"
                )

        except Exception as e:
            logger.warning(f"加载模型积分信息失败: {e}，积分监控将不可用")

    def get_model_cost(self, model_name: str) -> Optional[ModelCost]:
        """获取指定模型的单轮积分消耗。"""
        return self._model_costs.get(model_name)

    async def refresh_credits(self, service) -> CreditStatus:
        """刷新当前积分余额。

        调用 service.check_credits() 获取最新积分数据。
        多个 worker 可能同时调用，用 lock 防止并发刷新。
        """
        async with self._lock:
            try:
                credits = await service.check_credits(force_refresh=False)
                if credits:
                    self._status.standard_used = credits.get("standard_used", 0)
                    self._status.standard_total = credits.get("standard_total", 0)
                    self._status.premium_used = credits.get("premium_used", 0)
                    self._status.premium_total = credits.get("premium_total", 0)
                    self._status.last_check_time = time.time()
                    return self._status

                # 备用方案：强制刷新（会启动独立浏览器读取积分页面）
                credits = await service.check_credits(force_refresh=True)
                if credits:
                    self._status.standard_used = credits.get("standard_used", 0)
                    self._status.standard_total = credits.get("standard_total", 0)
                    self._status.premium_used = credits.get("premium_used", 0)
                    self._status.premium_total = credits.get("premium_total", 0)
                    self._status.last_check_time = time.time()

            except Exception as e:
                logger.warning(f"刷新积分失败: {e}")

            return self._status

    async def ensure_credits(self, service, model_name: str, slot_id: int = -1) -> bool:
        """确保积分足够执行下一个任务。不够则暂停等待恢复。

        返回 True 表示积分足够可以继续。
        返回 False 表示等待超时或出错（调用者应该优雅退出）。

        所有 worker 共享同一个 pause_event：
        - 第一个发现积分不足的 worker 负责刷新和等待
        - 其他 worker 在 pause_event 上阻塞
        - 积分恢复后所有 worker 同时继续
        """
        cost = self.get_model_cost(model_name)
        if not cost:
            # 没有积分信息（list_models 失败或模型名不匹配），跳过检查
            return True

        # 先用缓存的积分数据检查
        if self._status.can_afford(cost):
            return True

        # 缓存不够，刷新一次确认
        await self.refresh_credits(service)
        if self._status.can_afford(cost):
            return True

        # 确认积分不足，进入暂停等待循环
        logger.warning(
            f"[Slot {slot_id}] 积分不足！当前: {self._status}, "
            f"需要: 标准={cost.standard_cost}, 高级={cost.premium_cost}"
        )
        print(f"\n  ⏸️  积分不足，暂停所有任务。当前: {self._status}")
        print(f"     每 {CREDIT_CHECK_INTERVAL // 60} 分钟自动检测积分恢复...\n")

        self._pause_event.clear()  # 暂停所有 worker

        # 只有一个 worker 执行等待循环，其他 worker 在 pause_event.wait() 阻塞
        async with self._lock:
            if self._refreshing:
                # 另一个 worker 已经在等待了，直接等 event
                pass
            else:
                self._refreshing = True
                try:
                    while True:
                        logger.info(
                            f"积分不足，等待 {CREDIT_CHECK_INTERVAL}s 后重新检测..."
                        )
                        await asyncio.sleep(CREDIT_CHECK_INTERVAL)

                        await self.refresh_credits(service)
                        logger.info(f"积分检测: {self._status}")
                        print(f"  🔄 积分检测: {self._status}")

                        if self._status.can_afford(cost):
                            logger.info("积分已恢复，继续执行任务")
                            print(f"  ▶️  积分已恢复！继续执行任务\n")
                            self._pause_event.set()  # 唤醒所有 worker
                            break
                finally:
                    self._refreshing = False

        # 等待 pause_event（对于非刷新 worker，在 lock 外面等）
        await self._pause_event.wait()
        return True

    def update_after_task(self, model_name: str) -> None:
        """任务完成后更新积分缓存（本地计算，不请求网络）。

        同模型每轮消耗固定，直接累加即可。
        """
        cost = self.get_model_cost(model_name)
        if not cost:
            return
        self._status.standard_used += cost.standard_cost
        self._status.premium_used += cost.premium_cost

    def to_dict(self) -> dict:
        """序列化为字典（给 API 用）。"""
        return {
            "status": {
                "standard_remaining": self._status.standard_remaining,
                "standard_total": self._status.standard_total,
                "premium_remaining": self._status.premium_remaining,
                "premium_total": self._status.premium_total,
                "last_check_time": self._status.last_check_time,
            },
            "is_paused": self.is_paused,
            "model_costs": {
                name: {"standard": c.standard_cost, "premium": c.premium_cost}
                for name, c in self._model_costs.items()
            },
        }
