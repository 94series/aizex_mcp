# AI-4 执行方案：Web 面板 + 积分监控 + 质检重跑 + Prompt 模板

> **角色**：你是执行者，负责实现以下功能。方案由架构师设计，你按方案执行。
>
> **模型约束**：你使用的是便宜模型，不需要做架构决策。方案已经做好了所有设计，你只需要读代码、改代码、跑验证。
>
> **工作方式**：先 Plan 模式给用户看你打算做什么，确认后再 Act。每个步骤做完跑自检命令。
>
> **分阶段执行**：本方案分四个阶段。每个阶段做完必须全量自检通过、commit 存档后再开始下一阶段。不要跨阶段同时改。
>
> **前置条件**：v3 融合版（阶段一 per-task + 阶段二会话复用 + 下载修复补丁）已全部完成并 commit。

---

## 〇、全局概览

| 阶段 | 内容 | 步骤 | 风险 | 工作量 |
|------|------|------|------|--------|
| 阶段一 | 积分监控 + 自动暂停/恢复 | 步骤 1–5 | 低 | 小 |
| 阶段二 | Prompt 模板库 | 步骤 6–8 | 低 | 小 |
| 阶段三 | Web 面板后端（API 层） | 步骤 9–14 | 中 | 中 |
| 阶段四 | Web 面板前端（React UI） | 步骤 15–19 | 中 | 大 |

**为什么这个顺序**：

1. 积分监控是纯后端改动，和面板无关，独立性最高，改动最小（只改 `_worker` + 新增一个小模块），先做。
2. Prompt 模板库也是纯后端（`from_file` 解析 + 模板目录），阶段三/四的面板会用到它，先做好。
3. Web 面板后端（API）依赖阶段一/二已经存在的数据结构（积分状态、模板列表），所以排第三。
4. Web 面板前端纯粹消费 API，最后做。

**改动范围总表**：

| 文件/目录 | 阶段一 | 阶段二 | 阶段三 | 阶段四 |
|-----------|--------|--------|--------|--------|
| `src/batch/credits.py` | **新建** | — | — | — |
| `src/batch/runner.py` | _worker 加积分检查 | from_file 加模板解析 | — | — |
| `src/batch/templates/` | — | **新建目录** | — | — |
| `src/batch/api.py` | — | — | **新建** | — |
| `src/batch/dashboard/` | — | — | — | **新建目录** |
| `src/batch/__main__.py` | — | — | 加 `dashboard` 子命令 | — |
| `src/browser/service.py` | **不改** | **不改** | 只读调用 | **不改** |

---

# ═══════════════════════════════════════════
# 阶段一：积分监控 + 自动暂停/恢复
# ═══════════════════════════════════════════

> **目标**：每个任务完成后检查积分，不够时暂停所有 worker，每 30 分钟检测一次，恢复后自动继续。
>
> **关键信息**：
> - `list_models()` 返回每个模型的积分消耗（标准积分 / 高级积分）
> - `recovery.py` 的 `scrape_credits()` 能获取当前余额：`{standard_used, standard_total, premium_used, premium_total}`
> - 同模型每轮消耗固定，直接计算即可，不需要"预估"

---

## 步骤 1：新建 `src/batch/credits.py` — 积分监控模块

**新建文件**：`src/batch/credits.py`

```python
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
    standard_cost: float = 0.0   # 每轮消耗的标准积分
    premium_cost: float = 0.0    # 每轮消耗的高级积分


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

        只需要在 runner 启动时调用一次。
        service 是任意一个 slot 的 AizexService 实例。
        """
        try:
            result = await service.list_models()
            if not result.success:
                logger.warning(f"list_models failed: {result.message}，积分监控将不可用")
                return

            for model_info in result.models:
                # model_info 的结构取决于 list_models 的返回格式
                # 适配实际返回的数据结构
                name = model_info.get("name", "") if isinstance(model_info, dict) else getattr(model_info, "name", "")
                standard = model_info.get("standard_cost", 0) if isinstance(model_info, dict) else getattr(model_info, "standard_cost", 0)
                premium = model_info.get("premium_cost", 0) if isinstance(model_info, dict) else getattr(model_info, "premium_cost", 0)

                if name:
                    self._model_costs[name] = ModelCost(
                        name=name,
                        standard_cost=float(standard),
                        premium_cost=float(premium),
                    )

            logger.info(f"已加载 {len(self._model_costs)} 个模型的积分消耗信息")
            for name, cost in self._model_costs.items():
                logger.debug(f"  {name}: 标准={cost.standard_cost}, 高级={cost.premium_cost}")

        except Exception as e:
            logger.warning(f"加载模型积分信息失败: {e}，积分监控将不可用")

    def get_model_cost(self, model_name: str) -> Optional[ModelCost]:
        """获取指定模型的单轮积分消耗。"""
        return self._model_costs.get(model_name)

    async def refresh_credits(self, service) -> CreditStatus:
        """刷新当前积分余额。

        调用 service 的方法获取最新积分数据。
        多个 worker 可能同时调用，用 lock 防止并发刷新。
        """
        async with self._lock:
            try:
                # 方式1：通过 recovery 的 scrape_credits
                # 方式2：通过 session_store 缓存的积分数据
                # 优先用 session_store，因为 scrape_credits 需要导航到积分页面
                store = getattr(service, "_session_store", None)
                if store and hasattr(store, "credits"):
                    credits = store.credits
                    if credits:
                        self._status.standard_used = credits.get("standard_used", 0)
                        self._status.standard_total = credits.get("standard_total", 0)
                        self._status.premium_used = credits.get("premium_used", 0)
                        self._status.premium_total = credits.get("premium_total", 0)
                        self._status.last_check_time = time.time()
                        return self._status

                # 备用方案：直接导航到积分页面刷新
                # 注意：这会中断当前页面，只在暂停状态下使用
                from src.browser.recovery import scrape_credits
                credits = await scrape_credits(service._page)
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
```

### 自检 1

```bash
python3 -c "
from src.batch.credits import CreditMonitor, CreditStatus, ModelCost

# 测试 CreditStatus
s = CreditStatus(standard_used=50, standard_total=200, premium_used=10, premium_total=100)
assert s.standard_remaining == 150
assert s.premium_remaining == 90

c = ModelCost(name='test', standard_cost=5, premium_cost=0)
assert s.can_afford(c) == True

c2 = ModelCost(name='test', standard_cost=200, premium_cost=0)
assert s.can_afford(c2) == False

# 测试 update_after_task
m = CreditMonitor()
m._model_costs['M'] = ModelCost(name='M', standard_cost=5, premium_cost=1)
m._status = CreditStatus(standard_used=50, standard_total=200, premium_used=10, premium_total=100)
m.update_after_task('M')
assert m._status.standard_used == 55
assert m._status.premium_used == 11

# 测试 to_dict
d = m.to_dict()
assert 'status' in d
assert 'model_costs' in d
assert d['is_paused'] == False
print('✅ 步骤1 credits.py OK')
"
```

---

## 步骤 2：在 JobRunner 中初始化 CreditMonitor

**文件**：`src/batch/runner.py`

### 2.1 新增 import

在 import 区域追加：

```python
from src.batch.credits import CreditMonitor
```

### 2.2 在 JobRunner.__init__ 中初始化

找到 `JobRunner.__init__` 方法中的：

```python
        self.history = History(config.output_dir)
```

在它之后追加：

```python
        self.credit_monitor = CreditMonitor()
```

### 2.3 在 run() 方法中加载模型积分信息

在 `run()` 方法中，找到 `SlotPool` 启动后、worker 启动前的位置。具体找到：

```python
        print(f"Tasks: {len(pending_tasks)} pending, {len(completed)} completed")
```

在这行**之后**追加：

```python
        # ── 加载模型积分消耗信息 ──
        try:
            first_service = pool.get_service(0)  # 用第一个 slot 的 service
            if first_service:
                await self.credit_monitor.load_model_costs(first_service)
                credits = await self.credit_monitor.refresh_credits(first_service)
                print(f"Credits: {credits}")
        except Exception as e:
            logger.warning(f"积分信息加载失败（将跳过积分监控）: {e}")
```

> **注意**：`pool.get_service(0)` 的具体写法取决于 `SlotPool` 的接口。如果 SlotPool 没有 `get_service` 方法，需要从 slot 初始化后的 service 列表中取。查看 `src/batch/engine.py` 中 SlotPool 的接口来确定具体调用方式。可能是 `pool.slots[0].service` 或类似的方式。如果实在找不到，可以跳过这里的预加载，在 _worker 的第一次 setup_session 后加载。

### 自检 2

```bash
python3 -c "
import inspect
from src.batch.runner import JobRunner
source = inspect.getsource(JobRunner.__init__)
assert 'credit_monitor' in source
print('✅ 步骤2 CreditMonitor 初始化 OK')
"
```

---

## 步骤 3：在 _worker 中集成积分检查

**文件**：`src/batch/runner.py`

在 `_worker` 的 while 循环内，找到会话管理逻辑之后、构造 prompt 之前的位置。具体找到步骤 11（阶段二）插入的会话管理代码块末尾的：

```python
                logger.info(f"[Slot {slot_id}] 新会话已建立, model={session_model}")
```

在这行**之后**（但仍在 `if need_new_session:` 块之外），插入积分检查：

```python
            # ── 积分检查 ──
            task_model = task.model or self.config.model
            if task_model:
                await self.credit_monitor.ensure_credits(
                    service, task_model, slot_id=slot_id
                )
```

然后在 recipe 执行成功后的会话计数器更新代码附近（找到 `session_turns += 1`），在它之后追加：

```python
                    # 更新积分缓存
                    self.credit_monitor.update_after_task(
                        task.model or self.config.model
                    )
```

### 自检 3

```bash
python3 -c "
import inspect
from src.batch.runner import JobRunner
source = inspect.getsource(JobRunner._worker)
assert 'ensure_credits' in source
assert 'update_after_task' in source
print('✅ 步骤3 积分检查集成 OK')
"
```

---

## 步骤 4：适配 list_models 和 scrape_credits 的实际返回格式

**重要**：步骤 1 的 `load_model_costs` 和 `refresh_credits` 方法中，对 `list_models()` 返回值和 `session_store.credits` 的数据结构做了假设。你需要实际查看这两个接口的返回格式，做适配。

**方法**：

```bash
# 查看 list_models 的返回格式
grep -n "list_models" src/browser/service.py
# 查看返回的 result 对象结构

# 查看 session_store 的 credits 格式
grep -n "credits" src/core/session_store.py
# 查看存储的字典 key

# 查看 scrape_credits 的返回格式
grep -n "scrape_credits" src/browser/recovery.py
```

根据实际格式修改 `credits.py` 中的字段名映射。例如 `list_models()` 返回的可能是 `result.models` 列表，每个元素可能有 `model_name` 而不是 `name`，有 `cost` 而不是 `standard_cost`。

**这一步没有固定代码，需要看实际接口适配。**

### 自检 4

```bash
# 在项目目录中运行，确认接口可调用
python3 -c "
# 只检查 import 不报错
from src.batch.credits import CreditMonitor
from src.batch.runner import JobRunner
print('✅ 步骤4 import OK，接口适配需要看实际代码')
"
```

---

## 步骤 5：阶段一自检 + 存档

### 语法检查

```bash
python3 -c "import src.batch.credits; print('✅ credits.py OK')"
python3 -c "import src.batch.runner; print('✅ runner.py OK')"
```

### 集成测试

用一个消耗少量积分的测试跑一次，观察日志中是否有积分信息输出：

```bash
cat > /tmp/credit_test.yaml << 'EOF'
name: "credit-monitor-test"
slots: 1
pools: [0]
timeout_sec: 60
recipe: prompt_only

defaults:
  model: "GPT-5.3 Instant"
  output_dir: /tmp/credit_test_output/

tasks:
  - prompt: "只回复：OK"
    output_name: "t1"
  - prompt: "只回复：OK"
    output_name: "t2"
EOF

python3 -m src.batch run /tmp/credit_test.yaml
```

**观察日志**：应该看到 `已加载 N 个模型的积分消耗信息` 和 `Credits: 标准积分: xxx/200, 高级积分: xxx/100`。

### Git 存档

```bash
git add -A && git commit -m "feat(batch): 阶段一完成 - 积分监控 + 自动暂停/恢复

- 新增 credits.py 积分监控模块
- CreditMonitor 缓存模型积分消耗、检查余额、等待恢复
- _worker 每个任务前检查积分，不足时暂停所有 worker
- 每 30 分钟自动检测积分恢复，恢复后自动继续
- 任务完成后本地计算更新积分缓存"
```

---

# ═══════════════════════════════════════════
# 阶段二：Prompt 模板库
# ═══════════════════════════════════════════

> **目标**：支持预定义 prompt 模板，YAML 中通过 `prompt_template` 引用，面板中可以选择和管理模板。

---

## 步骤 6：创建模板目录和默认模板

**新建目录**：`src/batch/templates/`

**新建文件**：`src/batch/templates/__init__.py`

```python
"""Prompt 模板管理。"""
```

**新建文件**：`src/batch/templates/literature_extraction.yaml`

```yaml
title: "文献数据提取"
description: "从学术论文中提取材料性能参数，输出 markdown 表格"
recipe: upload_and_process
prompt: |
  请从这篇论文中提取以下信息，以 markdown 表格输出：
  - 材料名称和类型
  - 制备方法
  - 性能参数（通量、截留率、接触角等）
  - 测试条件（温度、压力、进料浓度等）
  - 主要结论

  如果某项信息论文中未提及，在表格中标注"未提及"。
  表格使用中文表头。
variables:
  material_type:
    description: "目标材料类型"
    default: ""
  output_format:
    description: "输出格式"
    default: "markdown_table"
```

**新建文件**：`src/batch/templates/paper_summary.yaml`

```yaml
title: "论文摘要总结"
description: "总结论文核心观点、方法和结论"
recipe: upload_and_process
prompt: |
  请阅读这篇论文，用中文给出以下内容：

  ## 基本信息
  - 标题、作者、期刊、年份

  ## 核心内容
  - 研究目的（1-2 句话）
  - 主要方法
  - 关键发现和数据
  - 创新点
  - 局限性

  ## 一句话总结
  用一句话概括这篇论文的核心贡献。
```

**新建文件**：`src/batch/templates/comparison.yaml`

```yaml
title: "论文对比分析"
description: "对比多篇论文的方法和结果"
recipe: upload_and_process
prompt: |
  请对比分析上传的论文，从以下维度列出异同：
  1. 研究对象和目标
  2. 实验方法
  3. 关键性能指标
  4. 主要结论

  以对比表格形式输出，每篇论文一列。
```

**新建文件**：`src/batch/templates/translation.yaml`

```yaml
title: "论文翻译总结"
description: "翻译并总结外文论文"
recipe: upload_and_process
prompt: |
  请完成以下任务：
  1. 将论文标题翻译为中文
  2. 用中文总结论文核心内容（500字以内）
  3. 列出论文中的关键术语及其中英对照
  4. 提取论文中的关键数据和图表描述
```

---

## 步骤 7：实现模板加载和解析

**新建文件**：`src/batch/templates/loader.py`

```python
"""Prompt 模板加载器。"""

import os
import logging
from pathlib import Path
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

# 模板搜索路径（按优先级）
TEMPLATE_DIRS = [
    Path.home() / ".aizex" / "templates",      # 用户自定义（最高优先）
    Path(__file__).parent,                       # 内置模板
]


def _load_yaml(path: str) -> dict:
    """加载单个 YAML 文件。"""
    try:
        import yaml
    except ImportError:
        raise ImportError("模板功能需要 pyyaml：pip install pyyaml")
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def list_templates() -> List[dict]:
    """列出所有可用模板。返回 [{name, title, description, recipe, prompt, variables}, ...]"""
    templates = {}  # name → dict，后加载的覆盖先加载的

    for template_dir in reversed(TEMPLATE_DIRS):  # 倒序加载，用户自定义覆盖内置
        if not template_dir.exists():
            continue
        for f in sorted(template_dir.glob("*.yaml")):
            if f.name.startswith("_") or f.name == "__init__.py":
                continue
            try:
                data = _load_yaml(str(f))
                name = f.stem
                templates[name] = {
                    "name": name,
                    "title": data.get("title", name),
                    "description": data.get("description", ""),
                    "recipe": data.get("recipe", "upload_and_process"),
                    "prompt": data.get("prompt", ""),
                    "variables": data.get("variables", {}),
                    "path": str(f),
                }
            except Exception as e:
                logger.warning(f"加载模板 {f} 失败: {e}")

    return list(templates.values())


def get_template(name: str) -> Optional[dict]:
    """按名称获取模板。"""
    for t in list_templates():
        if t["name"] == name:
            return t
    return None


def resolve_template_prompt(template_name: str, variables: dict = None) -> str:
    """解析模板并填充变量，返回最终 prompt。"""
    tmpl = get_template(template_name)
    if not tmpl:
        raise ValueError(f"模板不存在: {template_name}")

    prompt = tmpl["prompt"]

    # 填充变量：用 defaults 覆盖后再用用户传入的 variables 覆盖
    all_vars = {}
    for var_name, var_def in tmpl.get("variables", {}).items():
        if isinstance(var_def, dict):
            all_vars[var_name] = var_def.get("default", "")
        else:
            all_vars[var_name] = var_def

    if variables:
        all_vars.update(variables)

    # 简单的 {variable_name} 替换
    for key, value in all_vars.items():
        prompt = prompt.replace(f"{{{key}}}", str(value))

    return prompt
```

### 自检 7

```bash
python3 -c "
from src.batch.templates.loader import list_templates, get_template, resolve_template_prompt

templates = list_templates()
assert len(templates) >= 4, f'至少应有 4 个内置模板，实际 {len(templates)}'
print(f'  找到 {len(templates)} 个模板:')
for t in templates:
    print(f'    - {t[\"name\"]}: {t[\"title\"]}')

# 测试获取
t = get_template('literature_extraction')
assert t is not None
assert '材料' in t['prompt']

# 测试变量替换
prompt = resolve_template_prompt('literature_extraction', {'material_type': '纳滤膜'})
assert '纳滤膜' in prompt

print('✅ 步骤7 模板加载器 OK')
"
```

---

## 步骤 8：在 JobConfig.from_file 中支持 prompt_template

**文件**：`src/batch/runner.py`

### 8.1 新增 import

```python
from src.batch.templates.loader import resolve_template_prompt
```

### 8.2 修改 from_file

在 `from_file` 的 `defaults` 解析之后，`raw_tasks` 解析之前，插入模板解析逻辑。

找到：

```python
        # ── 解析 tasks 模式（新格式） ──
        raw_tasks = data.get("tasks")
```

在它**之前**插入：

```python
        # ── 解析 prompt 模板 ──
        template_name = defaults.get("prompt_template", data.get("prompt_template", ""))
        template_vars = defaults.get("prompt_vars", data.get("prompt_vars", {}))
        if template_name and not defaults.get("prompt") and not config.prompt:
            try:
                config.prompt = resolve_template_prompt(template_name, template_vars)
                logger.info(f"使用模板 '{template_name}' 生成 prompt")
            except Exception as e:
                logger.warning(f"模板 '{template_name}' 解析失败: {e}，请手动指定 prompt")
```

这样 YAML 中可以这样用：

```yaml
defaults:
  prompt_template: literature_extraction
  prompt_vars:
    material_type: "纳滤膜"
```

等价于手写了完整的 prompt。如果同时指定了 `prompt` 和 `prompt_template`，以 `prompt` 为准（模板不会覆盖显式 prompt）。

### 自检 8 + Git 存档

```bash
python3 -c "
from src.batch.runner import JobConfig
import tempfile, os, yaml

cfg = {
    'name': 'template_test', 'slots': 1, 'pools': [0], 'timeout_sec': 60,
    'recipe': 'upload_and_process',
    'defaults': {
        'model': 'Claude Opus 4.6',
        'prompt_template': 'literature_extraction',
        'prompt_vars': {'material_type': '纳滤膜'},
        'output_dir': '/tmp/out',
    },
    'tasks': [{'file': '/tmp/a.pdf'}]
}
p = os.path.join(tempfile.gettempdir(), 'template_test.yaml')
with open(p, 'w') as f: yaml.dump(cfg, f, allow_unicode=True)
c = JobConfig.from_file(p)
assert '材料' in c.prompt, f'模板 prompt 未生效: {c.prompt[:50]}'
assert '纳滤膜' in c.tasks[0].prompt
os.remove(p)
print('✅ 步骤8 模板集成 OK')
"
```

```bash
git add -A && git commit -m "feat(batch): 阶段二完成 - Prompt 模板库

- 新增 src/batch/templates/ 目录，内置 4 个模板
- 模板支持 title/description/variables/prompt
- from_file 支持 prompt_template + prompt_vars 引用模板
- list_templates / get_template / resolve_template_prompt API
- 支持用户自定义模板目录 ~/.aizex/templates/"
```

---

# ═══════════════════════════════════════════
# 阶段三：Web 面板后端（API 层）
# ═══════════════════════════════════════════

> **目标**：用 FastAPI 提供 REST API，支持任务管理、实时日志、状态监控。
>
> **设计原则**：
> - 面板是 JobRunner 的控制器和观察者，不替代 YAML
> - API 可以创建/启动/停止 job，也可以查看进度和日志
> - 前端通过 WebSocket 接收实时日志流

---

## 步骤 9：安装依赖

```bash
pip install fastapi uvicorn python-multipart websockets aiofiles pyyaml
```

在项目根目录的 `requirements.txt`（如果有）追加：

```
fastapi>=0.100.0
uvicorn>=0.23.0
python-multipart>=0.0.6
websockets>=11.0
aiofiles>=23.0
```

---

## 步骤 10：新建 `src/batch/api.py` — 核心 API

这是面板后端的核心，代码量最大。完整给出。

**新建文件**：`src/batch/api.py`

```python
"""批量任务系统 Web API。

启动：python -m src.batch dashboard [--port 8080]
或者：uvicorn src.batch.api:app --port 8080

API 设计原则：
- /api/jobs: Job 生命周期管理（CRUD + 启动/停止）
- /api/templates: Prompt 模板管理
- /api/credits: 积分状态
- /api/models: 可用模型列表
- /ws/logs: WebSocket 实时日志流
- / : 静态前端文件
"""

import asyncio
import json
import logging
import os
import shutil
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import FastAPI, HTTPException, UploadFile, File, Form, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

logger = logging.getLogger(__name__)

app = FastAPI(title="Aizex 批量任务面板", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ═══════════════════════════════════════════
# 全局状态
# ═══════════════════════════════════════════

# Job 存储目录
JOBS_DIR = Path.home() / ".aizex" / "jobs"
JOBS_DIR.mkdir(parents=True, exist_ok=True)

# 上传文件暂存目录
UPLOADS_DIR = Path.home() / ".aizex" / "uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

# 运行中的 job（job_id → RunningJob）
_running_jobs: Dict[str, "RunningJob"] = {}

# WebSocket 日志订阅者
_ws_clients: List[WebSocket] = []

# 日志广播 handler
class WebSocketLogHandler(logging.Handler):
    """把日志广播到所有 WebSocket 客户端。"""

    def emit(self, record):
        try:
            msg = self.format(record)
            # 异步广播，不阻塞日志线程
            for ws in list(_ws_clients):
                asyncio.ensure_future(_safe_ws_send(ws, json.dumps({
                    "type": "log",
                    "level": record.levelname,
                    "module": record.module,
                    "message": msg,
                    "timestamp": datetime.now().isoformat(),
                })))
        except Exception:
            pass


async def _safe_ws_send(ws: WebSocket, text: str):
    try:
        await ws.send_text(text)
    except Exception:
        if ws in _ws_clients:
            _ws_clients.remove(ws)


def setup_log_broadcast():
    """安装日志广播 handler。在 dashboard 启动时调用。"""
    handler = WebSocketLogHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s [%(name)s] %(levelname)s: %(message)s",
                                           datefmt="%H:%M:%S"))
    # 给 src.batch 和 src.browser 的 logger 都加上
    for logger_name in ["src.batch", "src.browser"]:
        lg = logging.getLogger(logger_name)
        lg.addHandler(handler)


# ═══════════════════════════════════════════
# 数据模型
# ═══════════════════════════════════════════

class RunningJob:
    """运行中的 Job 包装。"""

    def __init__(self, job_id: str, config_path: str, runner=None):
        self.job_id = job_id
        self.config_path = config_path
        self.runner = runner
        self.task: Optional[asyncio.Task] = None
        self.status = "created"  # created / running / paused / completed / failed / stopped
        self.started_at: Optional[str] = None
        self.finished_at: Optional[str] = None
        self.error: Optional[str] = None

    def to_dict(self) -> dict:
        result = {
            "job_id": self.job_id,
            "config_path": self.config_path,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
        }
        if self.runner:
            config = self.runner.config
            result.update({
                "name": config.name,
                "model": config.model,
                "recipe": config.recipe,
                "slots": config.slots,
                "total_tasks": len(config.tasks),
                "completed_tasks": len([
                    r for r in self.runner.history.records
                    if r.status == "success"
                ]),
                "failed_tasks": len([
                    r for r in self.runner.history.records
                    if r.status == "failed"
                ]),
                "credits": self.runner.credit_monitor.to_dict()
                    if hasattr(self.runner, "credit_monitor") else None,
            })
        return result


# ═══════════════════════════════════════════
# API 路由：Job 管理
# ═══════════════════════════════════════════

@app.get("/api/jobs")
async def list_jobs():
    """列出所有 Job（运行中 + 历史）。"""
    jobs = []

    # 运行中的 job
    for rj in _running_jobs.values():
        jobs.append(rj.to_dict())

    # 历史 job（从 JOBS_DIR 扫描）
    for job_dir in sorted(JOBS_DIR.iterdir()):
        if not job_dir.is_dir():
            continue
        config_file = job_dir / "job_config.json"
        if not config_file.exists():
            continue
        job_id = job_dir.name
        if job_id in _running_jobs:
            continue  # 已经在运行列表中
        try:
            with open(config_file, encoding="utf-8") as f:
                config_data = json.load(f)
            # 读取 history
            history_file = job_dir / "history.jsonl"
            records = []
            if history_file.exists():
                with open(history_file, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            records.append(json.loads(line))
            jobs.append({
                "job_id": job_id,
                "name": config_data.get("name", "untitled"),
                "status": "completed",
                "model": config_data.get("model", ""),
                "recipe": config_data.get("recipe", ""),
                "total_tasks": len(config_data.get("tasks", config_data.get("files", []))),
                "completed_tasks": sum(1 for r in records if r.get("status") == "success"),
                "failed_tasks": sum(1 for r in records if r.get("status") == "failed"),
                "config_path": str(config_file),
                "output_dir": str(job_dir),
            })
        except Exception as e:
            logger.warning(f"读取 job {job_id} 失败: {e}")

    return {"jobs": jobs}


@app.post("/api/jobs")
async def create_job(
    name: str = Form(...),
    model: str = Form(...),
    recipe: str = Form("upload_and_process"),
    prompt: str = Form(""),
    prompt_template: str = Form(""),
    prompt_vars: str = Form("{}"),
    slots: int = Form(1),
    pools: str = Form(""),         # 逗号分隔的池编号，如 "0,1,2"
    timeout_sec: int = Form(300),
    turns_per_session: int = Form(10),
    max_uploads_per_session: int = Form(20),
    output_dir: str = Form(""),
    files: List[UploadFile] = File(default=[]),
):
    """创建新 Job。

    接受表单数据 + 文件上传。返回 job_id 和生成的 YAML 配置路径。
    """
    job_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]

    # 处理输出目录
    if not output_dir:
        output_dir = str(JOBS_DIR / job_id)
    output_dir = os.path.expanduser(output_dir)
    os.makedirs(output_dir, exist_ok=True)

    # 保存上传的文件
    saved_files = []
    upload_dir = Path(output_dir) / "uploaded_files"
    if files:
        upload_dir.mkdir(parents=True, exist_ok=True)
        for f in files:
            if f.filename:
                save_path = upload_dir / f.filename
                with open(save_path, "wb") as out:
                    content = await f.read()
                    out.write(content)
                saved_files.append(str(save_path))

    # 解析 pools
    if pools:
        pool_list = [int(p.strip()) for p in pools.split(",") if p.strip()]
    else:
        pool_list = list(range(slots))

    # 解析 prompt_vars
    try:
        vars_dict = json.loads(prompt_vars) if prompt_vars else {}
    except json.JSONDecodeError:
        vars_dict = {}

    # 构造 YAML 配置
    config = {
        "name": name,
        "slots": slots,
        "pools": pool_list,
        "timeout_sec": timeout_sec,
        "recipe": recipe,
        "defaults": {
            "model": model,
            "output_dir": output_dir,
            "turns_per_session": turns_per_session,
            "max_uploads_per_session": max_uploads_per_session,
        },
    }

    if prompt:
        config["defaults"]["prompt"] = prompt
    elif prompt_template:
        config["defaults"]["prompt_template"] = prompt_template
        if vars_dict:
            config["defaults"]["prompt_vars"] = vars_dict

    # 构造 tasks
    if saved_files:
        config["tasks"] = [{"file": f} for f in saved_files]
    else:
        # 纯文本任务
        config["tasks"] = [{"prompt": prompt or "(待填写)"}]

    # 保存 YAML
    try:
        import yaml
    except ImportError:
        raise HTTPException(500, "需要安装 pyyaml")

    config_path = os.path.join(output_dir, "job_config.yaml")
    with open(config_path, "w", encoding="utf-8") as f:
        yaml.dump(config, f, allow_unicode=True, default_flow_style=False)

    return {
        "job_id": job_id,
        "config_path": config_path,
        "output_dir": output_dir,
        "files_count": len(saved_files),
        "status": "created",
    }


@app.post("/api/jobs/{job_id}/start")
async def start_job(job_id: str, config_path: str = ""):
    """启动 Job。

    如果 job_id 已存在且有 config_path，直接用。
    否则需要传入 config_path。
    """
    if job_id in _running_jobs and _running_jobs[job_id].status == "running":
        raise HTTPException(400, "Job 已在运行中")

    # 查找配置文件
    if not config_path:
        # 尝试从 JOBS_DIR 找
        possible = JOBS_DIR / job_id / "job_config.yaml"
        if possible.exists():
            config_path = str(possible)
        else:
            possible = JOBS_DIR / job_id / "job_config.json"
            if possible.exists():
                config_path = str(possible)

    if not config_path or not os.path.exists(config_path):
        raise HTTPException(404, f"配置文件不存在: {config_path}")

    # 创建 runner 并启动
    from src.batch.runner import JobConfig, JobRunner

    try:
        config = JobConfig.from_file(config_path)
    except Exception as e:
        raise HTTPException(400, f"配置解析失败: {e}")

    runner = JobRunner(config)
    rj = RunningJob(job_id, config_path, runner)
    rj.status = "running"
    rj.started_at = datetime.now().isoformat()
    _running_jobs[job_id] = rj

    # 后台启动
    async def _run_wrapper():
        try:
            await runner.run()
            rj.status = "completed"
        except asyncio.CancelledError:
            rj.status = "stopped"
        except Exception as e:
            rj.status = "failed"
            rj.error = str(e)
            logger.error(f"Job {job_id} failed: {e}")
        finally:
            rj.finished_at = datetime.now().isoformat()
            # 广播状态变更
            for ws in list(_ws_clients):
                await _safe_ws_send(ws, json.dumps({
                    "type": "job_status",
                    "job_id": job_id,
                    "status": rj.status,
                }))

    rj.task = asyncio.create_task(_run_wrapper())

    return {"job_id": job_id, "status": "running"}


@app.post("/api/jobs/{job_id}/stop")
async def stop_job(job_id: str):
    """停止运行中的 Job。"""
    rj = _running_jobs.get(job_id)
    if not rj:
        raise HTTPException(404, "Job 不存在")
    if rj.status != "running":
        raise HTTPException(400, f"Job 状态为 {rj.status}，无法停止")

    if rj.task:
        rj.task.cancel()
    rj.status = "stopped"
    rj.finished_at = datetime.now().isoformat()

    return {"job_id": job_id, "status": "stopped"}


@app.get("/api/jobs/{job_id}")
async def get_job_detail(job_id: str):
    """获取 Job 详情（含任务列表和历史记录）。"""
    rj = _running_jobs.get(job_id)
    if rj:
        result = rj.to_dict()
        # 加上任务历史
        if rj.runner:
            result["history"] = [
                {
                    "file": r.file,
                    "status": r.status,
                    "error": r.error,
                    "duration_sec": r.duration_sec,
                    "started_at": r.started_at,
                    "finished_at": r.finished_at,
                    "slot_id": r.slot_id,
                    "response_length": r.response_length,
                    "response_preview": r.response_preview,
                    "downloaded_files": getattr(r, "downloaded_files", []),
                }
                for r in rj.runner.history.records
            ]
        return result

    # 从文件系统读取历史 job
    job_dir = JOBS_DIR / job_id
    if not job_dir.exists():
        raise HTTPException(404, "Job 不存在")

    config_file = job_dir / "job_config.json"
    if not config_file.exists():
        config_file = job_dir / "job_config.yaml"
    if not config_file.exists():
        raise HTTPException(404, "配置文件不存在")

    with open(config_file, encoding="utf-8") as f:
        if str(config_file).endswith(".yaml"):
            import yaml
            config_data = yaml.safe_load(f)
        else:
            config_data = json.load(f)

    history = []
    history_file = job_dir / "history.jsonl"
    if history_file.exists():
        with open(history_file, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    history.append(json.loads(line))

    return {
        "job_id": job_id,
        "config": config_data,
        "history": history,
        "output_dir": str(job_dir),
        "status": "completed",
    }


@app.get("/api/jobs/{job_id}/responses/{filename}")
async def get_response_file(job_id: str, filename: str):
    """获取任务回复文件内容。"""
    # 先在运行中的 job 里找
    rj = _running_jobs.get(job_id)
    if rj and rj.runner:
        responses_dir = Path(rj.runner.config.output_dir) / "responses"
    else:
        responses_dir = JOBS_DIR / job_id / "responses"

    file_path = responses_dir / filename
    if not file_path.exists():
        raise HTTPException(404, "文件不存在")

    with open(file_path, encoding="utf-8") as f:
        content = f.read()

    return {"filename": filename, "content": content}


@app.post("/api/jobs/{job_id}/retry/{task_name}")
async def retry_task(job_id: str, task_name: str):
    """重跑指定任务（失败或需要重新执行的）。

    实现方式：创建一个只包含该任务的新 mini-job 并启动。
    """
    # 找到原 job 的配置
    rj = _running_jobs.get(job_id)
    if rj and rj.runner:
        original_config = rj.runner.config
    else:
        # 从文件读取
        job_dir = JOBS_DIR / job_id
        config_file = job_dir / "job_config.yaml"
        if not config_file.exists():
            config_file = job_dir / "job_config.json"
        if not config_file.exists():
            raise HTTPException(404, "原始配置不存在")

        from src.batch.runner import JobConfig
        original_config = JobConfig.from_file(str(config_file))

    # 找到目标任务
    target_task = None
    for task in original_config.tasks:
        if task.display_name == task_name:
            target_task = task
            break

    if not target_task:
        raise HTTPException(404, f"任务 '{task_name}' 不存在")

    # 构造 mini-job 配置
    import yaml
    retry_id = f"retry_{job_id}_{uuid.uuid4().hex[:4]}"
    retry_config = {
        "name": f"retry-{task_name}",
        "slots": 1,
        "pools": original_config.pools[:1],
        "timeout_sec": original_config.timeout_sec,
        "recipe": original_config.recipe,
        "defaults": {
            "model": target_task.model or original_config.model,
            "prompt": target_task.prompt,
            "output_dir": target_task.output_dir or original_config.output_dir,
        },
        "tasks": [{
            "file": target_task.primary_file if target_task.primary_file else None,
            "files": target_task.files if target_task.file_count > 1 else None,
            "prompt": target_task.prompt,
            "output_name": target_task.output_name or task_name,
        }],
    }
    # 清理 None
    retry_config["tasks"][0] = {k: v for k, v in retry_config["tasks"][0].items() if v is not None}

    retry_dir = JOBS_DIR / retry_id
    retry_dir.mkdir(parents=True, exist_ok=True)
    config_path = retry_dir / "job_config.yaml"
    with open(config_path, "w", encoding="utf-8") as f:
        yaml.dump(retry_config, f, allow_unicode=True)

    # 启动
    return await start_job(retry_id, config_path=str(config_path))


# ═══════════════════════════════════════════
# API 路由：Prompt 模板
# ═══════════════════════════════════════════

@app.get("/api/templates")
async def api_list_templates():
    """列出所有可用的 Prompt 模板。"""
    from src.batch.templates.loader import list_templates
    return {"templates": list_templates()}


@app.get("/api/templates/{name}")
async def api_get_template(name: str):
    """获取单个模板详情。"""
    from src.batch.templates.loader import get_template
    t = get_template(name)
    if not t:
        raise HTTPException(404, f"模板 '{name}' 不存在")
    return t


@app.post("/api/templates")
async def api_save_template(
    name: str = Form(...),
    title: str = Form(""),
    description: str = Form(""),
    prompt: str = Form(...),
    recipe: str = Form("upload_and_process"),
):
    """保存用户自定义模板。"""
    import yaml

    user_dir = Path.home() / ".aizex" / "templates"
    user_dir.mkdir(parents=True, exist_ok=True)

    template_data = {
        "title": title or name,
        "description": description,
        "recipe": recipe,
        "prompt": prompt,
    }

    path = user_dir / f"{name}.yaml"
    with open(path, "w", encoding="utf-8") as f:
        yaml.dump(template_data, f, allow_unicode=True, default_flow_style=False)

    return {"name": name, "path": str(path), "status": "saved"}


@app.delete("/api/templates/{name}")
async def api_delete_template(name: str):
    """删除用户自定义模板（不能删除内置模板）。"""
    user_path = Path.home() / ".aizex" / "templates" / f"{name}.yaml"
    if user_path.exists():
        os.remove(user_path)
        return {"status": "deleted"}

    raise HTTPException(400, "只能删除用户自定义模板")


# ═══════════════════════════════════════════
# API 路由：积分和模型
# ═══════════════════════════════════════════

@app.get("/api/credits")
async def api_get_credits():
    """获取当前积分状态。"""
    # 从任何运行中的 job 获取积分信息
    for rj in _running_jobs.values():
        if rj.runner and hasattr(rj.runner, "credit_monitor"):
            return rj.runner.credit_monitor.to_dict()
    return {"status": "无运行中的 job，积分信息不可用", "is_paused": False}


@app.get("/api/models")
async def api_list_models():
    """获取可用模型列表及积分消耗。"""
    for rj in _running_jobs.values():
        if rj.runner and hasattr(rj.runner, "credit_monitor"):
            costs = rj.runner.credit_monitor._model_costs
            return {
                "models": [
                    {"name": c.name, "standard_cost": c.standard_cost, "premium_cost": c.premium_cost}
                    for c in costs.values()
                ]
            }
    return {"models": [], "message": "需要至少运行一个 job 才能获取模型列表"}


# ═══════════════════════════════════════════
# API 路由：文件上传
# ═══════════════════════════════════════════

@app.post("/api/upload")
async def upload_files(files: List[UploadFile] = File(...)):
    """上传文件到暂存目录，返回文件路径列表。"""
    saved = []
    for f in files:
        if f.filename:
            # 加时间戳防重名
            name = f"{int(time.time())}_{f.filename}"
            path = UPLOADS_DIR / name
            with open(path, "wb") as out:
                content = await f.read()
                out.write(content)
            saved.append({"filename": f.filename, "path": str(path), "size": len(content)})

    return {"files": saved}


# ═══════════════════════════════════════════
# WebSocket：实时日志
# ═══════════════════════════════════════════

@app.websocket("/ws/logs")
async def ws_logs(websocket: WebSocket):
    """WebSocket 实时日志流。"""
    await websocket.accept()
    _ws_clients.append(websocket)
    logger.info(f"WebSocket 客户端连接，当前 {len(_ws_clients)} 个")

    try:
        while True:
            # 保持连接，接收客户端消息（如 ping）
            data = await websocket.receive_text()
            # 可以处理客户端发来的命令，比如过滤某个 job_id 的日志
            if data == "ping":
                await websocket.send_text(json.dumps({"type": "pong"}))
    except WebSocketDisconnect:
        pass
    finally:
        if websocket in _ws_clients:
            _ws_clients.remove(websocket)
        logger.info(f"WebSocket 客户端断开，剩余 {len(_ws_clients)} 个")


# ═══════════════════════════════════════════
# 静态文件服务（前端）
# ═══════════════════════════════════════════

# 前端构建产物目录
DASHBOARD_DIR = Path(__file__).parent / "dashboard"

if DASHBOARD_DIR.exists():
    app.mount("/", StaticFiles(directory=str(DASHBOARD_DIR), html=True), name="dashboard")


# ═══════════════════════════════════════════
# 启动入口
# ═══════════════════════════════════════════

def start_dashboard(host: str = "0.0.0.0", port: int = 8080):
    """启动面板服务。"""
    import uvicorn

    setup_log_broadcast()
    logger.info(f"面板启动: http://{host}:{port}")
    print(f"\n  🌐 面板地址: http://localhost:{port}\n")

    uvicorn.run(app, host=host, port=port, log_level="info")
```

### 自检 10

```bash
python3 -c "
from src.batch.api import app, JOBS_DIR, start_dashboard
print(f'  JOBS_DIR: {JOBS_DIR}')
assert JOBS_DIR.exists()
print('✅ 步骤10 api.py OK')
"
```

---

## 步骤 11：__main__.py 添加 dashboard 子命令

**文件**：`src/batch/__main__.py`

在已有的 subparser 定义区域（`p_run = sub.add_parser("run", ...)`）之后，追加：

```python
    p_dash = sub.add_parser("dashboard", help="启动 Web 管理面板")
    p_dash.add_argument("--port", type=int, default=8080, help="端口号 (默认 8080)")
    p_dash.add_argument("--host", default="0.0.0.0", help="监听地址 (默认 0.0.0.0)")
```

在 `if args.command == "run":` 的 elif 链中追加：

```python
    elif args.command == "dashboard":
        from src.batch.api import start_dashboard
        start_dashboard(host=args.host, port=args.port)
```

### 自检 11

```bash
python3 -m src.batch --help
# 应该看到 dashboard 子命令
python3 -m src.batch dashboard --help
# 应该看到 --port 和 --host 参数
```

---

## 步骤 12：YAML 导出和导入功能

在 `api.py` 中追加以下路由（在文件上传路由之后）：

```python
@app.get("/api/jobs/{job_id}/config")
async def get_job_config(job_id: str):
    """获取 Job 的 YAML 配置（可用于编辑和重新提交）。"""
    rj = _running_jobs.get(job_id)
    if rj:
        config_path = rj.config_path
    else:
        config_path = str(JOBS_DIR / job_id / "job_config.yaml")
        if not os.path.exists(config_path):
            config_path = str(JOBS_DIR / job_id / "job_config.json")

    if not os.path.exists(config_path):
        raise HTTPException(404, "配置文件不存在")

    with open(config_path, encoding="utf-8") as f:
        content = f.read()

    return {"config_path": config_path, "content": content, "format": "yaml" if config_path.endswith(".yaml") else "json"}


@app.put("/api/jobs/{job_id}/config")
async def update_job_config(job_id: str, content: str = Form(...)):
    """更新 Job 的 YAML 配置（Job 必须是非运行状态）。"""
    rj = _running_jobs.get(job_id)
    if rj and rj.status == "running":
        raise HTTPException(400, "Job 正在运行，无法修改配置")

    config_path = str(JOBS_DIR / job_id / "job_config.yaml")
    os.makedirs(os.path.dirname(config_path), exist_ok=True)

    # 验证 YAML 合法性
    import yaml
    try:
        yaml.safe_load(content)
    except yaml.YAMLError as e:
        raise HTTPException(400, f"YAML 格式错误: {e}")

    with open(config_path, "w", encoding="utf-8") as f:
        f.write(content)

    return {"status": "updated", "config_path": config_path}
```

---

## 步骤 13：pools 信息 API

面板需要知道有哪些可用的 pool。追加：

```python
@app.get("/api/pools")
async def api_list_pools():
    """获取可用号池信息。

    需要从 session_store 或配置文件读取。
    简化方案：返回 0-15 共 16 个 pool（默认 Aizex 配置）。
    实际应该从 engine 读取。
    """
    # TODO: 从实际配置读取号池数量
    pools = [{"id": i, "label": f"Pool #{i}"} for i in range(16)]
    return {"pools": pools}
```

---

## 步骤 14：阶段三自检 + 存档

```bash
python3 -c "import src.batch.api; print('✅ api.py OK')"
python3 -c "
from fastapi.testclient import TestClient
from src.batch.api import app
client = TestClient(app)

# 测试 API 路由
r = client.get('/api/jobs')
assert r.status_code == 200
assert 'jobs' in r.json()

r = client.get('/api/templates')
assert r.status_code == 200
assert 'templates' in r.json()
assert len(r.json()['templates']) >= 4

r = client.get('/api/pools')
assert r.status_code == 200

print('✅ 步骤14 API 测试 OK')
"
```

```bash
git add -A && git commit -m "feat(batch): 阶段三完成 - Web 面板 API

- 新增 api.py: FastAPI REST API + WebSocket 日志流
- Job CRUD: 创建（表单+文件上传）、启动、停止、查询、重试
- YAML 配置查看和编辑 API
- Prompt 模板 CRUD API
- 积分状态和模型列表 API
- WebSocket 实时日志广播
- __main__.py 新增 dashboard 子命令"
```

---

# ═══════════════════════════════════════════
# 阶段四：Web 面板前端（React SPA）
# ═══════════════════════════════════════════

> **目标**：单页面 React 应用，提供完整的任务管理界面。
>
> **技术栈**：React + Tailwind CSS，构建产物放到 `src/batch/dashboard/`，由 FastAPI 静态文件服务。
>
> **设计要求**：和写 YAML 一样灵活——所有 YAML 能做的事面板都能做。包括文件上传、模板选择、参数配置、日志查看、结果浏览、任务重跑。

---

## 步骤 15：创建前端项目

```bash
cd src/batch
mkdir -p dashboard
cd dashboard
```

面板是一个单文件 React 应用（通过 CDN 加载 React + Tailwind，不需要 npm 构建）。这样最简单，直接放一个 `index.html` 就能用。

**新建文件**：`src/batch/dashboard/index.html`

> **这个文件代码量大，下面给出完整代码。** 便宜模型照抄即可，不需要理解每一行。

```html
<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Aizex 批量任务面板</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <script src="https://unpkg.com/react@18/umd/react.production.min.js"></script>
    <script src="https://unpkg.com/react-dom@18/umd/react-dom.production.min.js"></script>
    <script src="https://unpkg.com/@babel/standalone/babel.min.js"></script>
    <style>
        .log-container { font-family: 'Menlo', 'Monaco', 'Courier New', monospace; font-size: 12px; }
        .log-INFO { color: #22c55e; }
        .log-WARNING { color: #eab308; }
        .log-ERROR { color: #ef4444; }
        .log-DEBUG { color: #6b7280; }
        .fade-in { animation: fadeIn 0.3s ease-in; }
        @keyframes fadeIn { from { opacity: 0; transform: translateY(10px); } to { opacity: 1; transform: translateY(0); } }
        .status-running { color: #3b82f6; }
        .status-completed { color: #22c55e; }
        .status-failed { color: #ef4444; }
        .status-stopped { color: #6b7280; }
        .status-created { color: #8b5cf6; }
        .status-paused { color: #eab308; }
    </style>
</head>
<body class="bg-gray-50">
<div id="root"></div>
<script type="text/babel">
const { useState, useEffect, useRef, useCallback } = React;

// ═══════════════════════════════════════════
// API 工具函数
// ═══════════════════════════════════════════

const API = {
    async get(url) {
        const r = await fetch(url);
        if (!r.ok) throw new Error(await r.text());
        return r.json();
    },
    async post(url, data) {
        const r = await fetch(url, {
            method: 'POST',
            headers: data instanceof FormData ? {} : {'Content-Type': 'application/json'},
            body: data instanceof FormData ? data : JSON.stringify(data),
        });
        if (!r.ok) throw new Error(await r.text());
        return r.json();
    },
    async put(url, data) {
        const r = await fetch(url, {
            method: 'PUT',
            headers: data instanceof FormData ? {} : {'Content-Type': 'application/json'},
            body: data instanceof FormData ? data : JSON.stringify(data),
        });
        if (!r.ok) throw new Error(await r.text());
        return r.json();
    },
    async del(url) {
        const r = await fetch(url, { method: 'DELETE' });
        if (!r.ok) throw new Error(await r.text());
        return r.json();
    },
};

// ═══════════════════════════════════════════
// 组件：导航标签页
// ═══════════════════════════════════════════

function Tabs({ active, onChange }) {
    const tabs = [
        { id: 'jobs', label: '📋 任务管理' },
        { id: 'create', label: '➕ 创建任务' },
        { id: 'templates', label: '📝 模板库' },
        { id: 'logs', label: '📟 实时日志' },
    ];
    return (
        <div className="flex border-b border-gray-200 bg-white">
            {tabs.map(t => (
                <button key={t.id}
                    className={`px-6 py-3 text-sm font-medium border-b-2 transition-colors ${
                        active === t.id
                            ? 'border-blue-500 text-blue-600'
                            : 'border-transparent text-gray-500 hover:text-gray-700'
                    }`}
                    onClick={() => onChange(t.id)}>
                    {t.label}
                </button>
            ))}
        </div>
    );
}

// ═══════════════════════════════════════════
// 组件：积分状态栏
// ═══════════════════════════════════════════

function CreditBar({ credits }) {
    if (!credits || !credits.status) return null;
    const s = credits.status;
    const stdPct = s.standard_total > 0 ? ((s.standard_remaining / s.standard_total) * 100) : 0;
    const prePct = s.premium_total > 0 ? ((s.premium_remaining / s.premium_total) * 100) : 0;
    return (
        <div className="flex items-center gap-6 text-sm">
            <div className="flex items-center gap-2">
                <span className="text-gray-500">标准积分:</span>
                <div className="w-32 h-2 bg-gray-200 rounded-full overflow-hidden">
                    <div className={`h-full rounded-full transition-all ${stdPct < 20 ? 'bg-red-500' : 'bg-blue-500'}`}
                         style={{width: `${stdPct}%`}} />
                </div>
                <span className="font-mono">{s.standard_remaining?.toFixed(1)}/{s.standard_total}</span>
            </div>
            <div className="flex items-center gap-2">
                <span className="text-gray-500">高级积分:</span>
                <div className="w-32 h-2 bg-gray-200 rounded-full overflow-hidden">
                    <div className={`h-full rounded-full transition-all ${prePct < 20 ? 'bg-red-500' : 'bg-purple-500'}`}
                         style={{width: `${prePct}%`}} />
                </div>
                <span className="font-mono">{s.premium_remaining?.toFixed(1)}/{s.premium_total}</span>
            </div>
            {credits.is_paused && <span className="text-yellow-600 font-medium">⏸️ 积分不足已暂停</span>}
        </div>
    );
}

// ═══════════════════════════════════════════
// 页面：任务管理
// ═══════════════════════════════════════════

function JobsPage() {
    const [jobs, setJobs] = useState([]);
    const [selected, setSelected] = useState(null);
    const [detail, setDetail] = useState(null);
    const [responseContent, setResponseContent] = useState(null);

    const refresh = useCallback(async () => {
        try {
            const data = await API.get('/api/jobs');
            setJobs(data.jobs || []);
        } catch (e) { console.error(e); }
    }, []);

    useEffect(() => { refresh(); const t = setInterval(refresh, 5000); return () => clearInterval(t); }, []);

    const loadDetail = async (jobId) => {
        setSelected(jobId);
        setResponseContent(null);
        try {
            const data = await API.get(`/api/jobs/${jobId}`);
            setDetail(data);
        } catch (e) { console.error(e); }
    };

    const startJob = async (jobId, configPath) => {
        try {
            const fd = new FormData();
            if (configPath) fd.append('config_path', configPath);
            await API.post(`/api/jobs/${jobId}/start?config_path=${encodeURIComponent(configPath || '')}`, fd);
            refresh();
        } catch (e) { alert(`启动失败: ${e.message}`); }
    };

    const stopJob = async (jobId) => {
        try {
            await API.post(`/api/jobs/${jobId}/stop`, new FormData());
            refresh();
        } catch (e) { alert(`停止失败: ${e.message}`); }
    };

    const retryTask = async (jobId, taskName) => {
        try {
            await API.post(`/api/jobs/${jobId}/retry/${encodeURIComponent(taskName)}`, new FormData());
            alert('重试任务已启动');
            refresh();
        } catch (e) { alert(`重试失败: ${e.message}`); }
    };

    const viewResponse = async (jobId, filename) => {
        try {
            const data = await API.get(`/api/jobs/${jobId}/responses/${encodeURIComponent(filename)}`);
            setResponseContent(data);
        } catch (e) { alert(`获取失败: ${e.message}`); }
    };

    return (
        <div className="flex h-[calc(100vh-120px)]">
            {/* 左侧：Job 列表 */}
            <div className="w-80 border-r border-gray-200 overflow-y-auto bg-white">
                <div className="p-3 border-b border-gray-100 flex justify-between items-center">
                    <span className="font-medium text-gray-700">任务列表</span>
                    <button onClick={refresh} className="text-blue-500 text-sm hover:underline">刷新</button>
                </div>
                {jobs.map(job => (
                    <div key={job.job_id}
                        className={`p-3 border-b border-gray-50 cursor-pointer hover:bg-gray-50 transition-colors ${
                            selected === job.job_id ? 'bg-blue-50 border-l-4 border-l-blue-500' : ''
                        }`}
                        onClick={() => loadDetail(job.job_id)}>
                        <div className="flex justify-between items-start">
                            <span className="font-medium text-sm truncate">{job.name || job.job_id}</span>
                            <span className={`text-xs font-mono status-${job.status}`}>{job.status}</span>
                        </div>
                        <div className="text-xs text-gray-500 mt-1">
                            {job.model && <span className="mr-2">{job.model}</span>}
                            <span>{job.completed_tasks || 0}/{job.total_tasks || '?'} 完成</span>
                        </div>
                        <div className="flex gap-1 mt-2">
                            {(job.status === 'created' || job.status === 'completed' || job.status === 'failed' || job.status === 'stopped') && (
                                <button onClick={e => { e.stopPropagation(); startJob(job.job_id, job.config_path); }}
                                    className="text-xs px-2 py-0.5 bg-green-100 text-green-700 rounded hover:bg-green-200">
                                    ▶ 启动
                                </button>
                            )}
                            {job.status === 'running' && (
                                <button onClick={e => { e.stopPropagation(); stopJob(job.job_id); }}
                                    className="text-xs px-2 py-0.5 bg-red-100 text-red-700 rounded hover:bg-red-200">
                                    ⏹ 停止
                                </button>
                            )}
                        </div>
                    </div>
                ))}
                {jobs.length === 0 && <div className="p-6 text-center text-gray-400 text-sm">暂无任务</div>}
            </div>

            {/* 右侧：详情 */}
            <div className="flex-1 overflow-y-auto p-4">
                {!detail ? (
                    <div className="flex items-center justify-center h-full text-gray-400">
                        选择一个任务查看详情
                    </div>
                ) : (
                    <div className="fade-in">
                        <h2 className="text-lg font-bold mb-4">{detail.name || detail.job_id}</h2>

                        {/* 进度条 */}
                        {detail.total_tasks > 0 && (
                            <div className="mb-4">
                                <div className="flex justify-between text-sm text-gray-600 mb-1">
                                    <span>进度: {detail.completed_tasks || 0}/{detail.total_tasks}</span>
                                    <span>{((detail.completed_tasks || 0) / detail.total_tasks * 100).toFixed(0)}%</span>
                                </div>
                                <div className="w-full h-3 bg-gray-200 rounded-full overflow-hidden">
                                    <div className="h-full bg-blue-500 rounded-full transition-all"
                                         style={{width: `${(detail.completed_tasks || 0) / detail.total_tasks * 100}%`}} />
                                </div>
                            </div>
                        )}

                        {/* 积分信息 */}
                        {detail.credits && <div className="mb-4"><CreditBar credits={detail.credits} /></div>}

                        {/* 任务历史表格 */}
                        {detail.history && detail.history.length > 0 && (
                            <div className="bg-white rounded-lg shadow overflow-hidden">
                                <table className="w-full text-sm">
                                    <thead className="bg-gray-50">
                                        <tr>
                                            <th className="px-3 py-2 text-left text-gray-600">任务</th>
                                            <th className="px-3 py-2 text-left text-gray-600">状态</th>
                                            <th className="px-3 py-2 text-left text-gray-600">耗时</th>
                                            <th className="px-3 py-2 text-left text-gray-600">回复长度</th>
                                            <th className="px-3 py-2 text-left text-gray-600">操作</th>
                                        </tr>
                                    </thead>
                                    <tbody>
                                        {detail.history.map((h, i) => (
                                            <tr key={i} className="border-t border-gray-100 hover:bg-gray-50">
                                                <td className="px-3 py-2 font-mono text-xs">{h.file}</td>
                                                <td className={`px-3 py-2 status-${h.status}`}>
                                                    {h.status === 'success' ? '✅' : '❌'} {h.status}
                                                    {h.error && <div className="text-xs text-red-400 mt-1">{h.error}</div>}
                                                </td>
                                                <td className="px-3 py-2">{h.duration_sec}s</td>
                                                <td className="px-3 py-2">{h.response_length || '-'}</td>
                                                <td className="px-3 py-2">
                                                    <button onClick={() => viewResponse(selected, `${h.file}.md`)}
                                                        className="text-blue-500 text-xs hover:underline mr-2">查看</button>
                                                    {h.status === 'failed' && (
                                                        <button onClick={() => retryTask(selected, h.file)}
                                                            className="text-orange-500 text-xs hover:underline">重跑</button>
                                                    )}
                                                </td>
                                            </tr>
                                        ))}
                                    </tbody>
                                </table>
                            </div>
                        )}

                        {/* 回复内容查看 */}
                        {responseContent && (
                            <div className="mt-4 bg-white rounded-lg shadow p-4 fade-in">
                                <div className="flex justify-between items-center mb-2">
                                    <h3 className="font-medium text-gray-700">{responseContent.filename}</h3>
                                    <button onClick={() => setResponseContent(null)}
                                        className="text-gray-400 hover:text-gray-600">✕</button>
                                </div>
                                <pre className="text-sm bg-gray-50 p-3 rounded overflow-auto max-h-96 whitespace-pre-wrap">
                                    {responseContent.content}
                                </pre>
                            </div>
                        )}
                    </div>
                )}
            </div>
        </div>
    );
}

// ═══════════════════════════════════════════
// 页面：创建任务
// ═══════════════════════════════════════════

function CreatePage() {
    const [mode, setMode] = useState('form');  // form | yaml
    const [form, setForm] = useState({
        name: '', model: '', recipe: 'upload_and_process', prompt: '',
        prompt_template: '', slots: 1, pools: '0', timeout_sec: 300,
        turns_per_session: 10, max_uploads_per_session: 20,
        output_dir: '',
    });
    const [files, setFiles] = useState([]);
    const [yamlContent, setYamlContent] = useState('');
    const [templates, setTemplates] = useState([]);
    const [models, setModels] = useState([]);
    const [status, setStatus] = useState('');

    useEffect(() => {
        API.get('/api/templates').then(d => setTemplates(d.templates || [])).catch(() => {});
        API.get('/api/models').then(d => setModels(d.models || [])).catch(() => {});
    }, []);

    const updateForm = (key, val) => setForm(prev => ({...prev, [key]: val}));

    const handleTemplateSelect = (tmplName) => {
        const t = templates.find(x => x.name === tmplName);
        if (t) {
            updateForm('prompt_template', tmplName);
            updateForm('prompt', t.prompt);
            updateForm('recipe', t.recipe || 'upload_and_process');
        }
    };

    const generateYaml = () => {
        const cfg = {
            name: form.name || '未命名任务',
            slots: parseInt(form.slots) || 1,
            pools: form.pools.split(',').map(p => parseInt(p.trim())).filter(n => !isNaN(n)),
            timeout_sec: parseInt(form.timeout_sec) || 300,
            recipe: form.recipe,
            defaults: {
                model: form.model,
                prompt: form.prompt,
                output_dir: form.output_dir || `~/batch_output/${form.name || 'job'}/`,
                turns_per_session: parseInt(form.turns_per_session) || 10,
                max_uploads_per_session: parseInt(form.max_uploads_per_session) || 20,
            },
            tasks: files.length > 0
                ? files.map(f => ({ file: f.name }))
                : [{ prompt: form.prompt || '(待填写)' }],
        };
        // 简单的 YAML 生成（不依赖 js-yaml）
        let yaml = `name: "${cfg.name}"\nslots: ${cfg.slots}\npools: [${cfg.pools.join(', ')}]\n`;
        yaml += `timeout_sec: ${cfg.timeout_sec}\nrecipe: ${cfg.recipe}\n\n`;
        yaml += `defaults:\n  model: "${cfg.defaults.model}"\n`;
        yaml += `  output_dir: ${cfg.defaults.output_dir}\n`;
        yaml += `  turns_per_session: ${cfg.defaults.turns_per_session}\n`;
        yaml += `  max_uploads_per_session: ${cfg.defaults.max_uploads_per_session}\n`;
        yaml += `  prompt: |\n    ${cfg.defaults.prompt.split('\n').join('\n    ')}\n\n`;
        yaml += `tasks:\n`;
        cfg.tasks.forEach(t => {
            if (t.file) yaml += `  - file: ${t.file}\n`;
            else yaml += `  - prompt: "${t.prompt}"\n`;
        });
        return yaml;
    };

    const handleSubmit = async () => {
        setStatus('提交中...');
        try {
            const fd = new FormData();
            fd.append('name', form.name || '未命名任务');
            fd.append('model', form.model);
            fd.append('recipe', form.recipe);
            fd.append('prompt', form.prompt);
            fd.append('prompt_template', form.prompt_template);
            fd.append('slots', form.slots);
            fd.append('pools', form.pools);
            fd.append('timeout_sec', form.timeout_sec);
            fd.append('turns_per_session', form.turns_per_session);
            fd.append('max_uploads_per_session', form.max_uploads_per_session);
            fd.append('output_dir', form.output_dir);
            for (const f of files) {
                fd.append('files', f);
            }
            const result = await API.post('/api/jobs', fd);
            setStatus(`✅ 任务已创建: ${result.job_id}`);

            // 自动启动
            if (confirm('任务已创建，是否立即启动？')) {
                await API.post(`/api/jobs/${result.job_id}/start?config_path=${encodeURIComponent(result.config_path)}`, new FormData());
                setStatus(`✅ 任务已启动: ${result.job_id}`);
            }
        } catch (e) {
            setStatus(`❌ 失败: ${e.message}`);
        }
    };

    return (
        <div className="max-w-4xl mx-auto p-6">
            {/* 模式切换 */}
            <div className="flex gap-2 mb-6">
                <button onClick={() => setMode('form')}
                    className={`px-4 py-2 rounded text-sm ${mode === 'form' ? 'bg-blue-500 text-white' : 'bg-gray-200'}`}>
                    📋 表单模式
                </button>
                <button onClick={() => { setMode('yaml'); setYamlContent(generateYaml()); }}
                    className={`px-4 py-2 rounded text-sm ${mode === 'yaml' ? 'bg-blue-500 text-white' : 'bg-gray-200'}`}>
                    📝 YAML 模式
                </button>
            </div>

            {mode === 'form' ? (
                <div className="space-y-4 bg-white rounded-lg shadow p-6">
                    {/* 基本信息 */}
                    <div className="grid grid-cols-2 gap-4">
                        <div>
                            <label className="block text-sm font-medium text-gray-700 mb-1">任务名称</label>
                            <input type="text" value={form.name} onChange={e => updateForm('name', e.target.value)}
                                className="w-full border rounded px-3 py-2 text-sm" placeholder="如：论文数据提取" />
                        </div>
                        <div>
                            <label className="block text-sm font-medium text-gray-700 mb-1">模型</label>
                            <input type="text" value={form.model} onChange={e => updateForm('model', e.target.value)}
                                className="w-full border rounded px-3 py-2 text-sm" placeholder="如：Claude Sonnet 4.6 Thinking"
                                list="model-list" />
                            <datalist id="model-list">
                                {models.map(m => <option key={m.name} value={m.name}>{m.name} (标准:{m.standard_cost} 高级:{m.premium_cost})</option>)}
                            </datalist>
                        </div>
                    </div>

                    <div className="grid grid-cols-3 gap-4">
                        <div>
                            <label className="block text-sm font-medium text-gray-700 mb-1">Recipe</label>
                            <select value={form.recipe} onChange={e => updateForm('recipe', e.target.value)}
                                className="w-full border rounded px-3 py-2 text-sm">
                                <option value="upload_and_process">upload_and_process（上传+处理）</option>
                                <option value="prompt_only">prompt_only（纯文本）</option>
                                <option value="textbook">textbook（教材生成）</option>
                            </select>
                        </div>
                        <div>
                            <label className="block text-sm font-medium text-gray-700 mb-1">Slots 数量</label>
                            <input type="number" min="1" max="10" value={form.slots}
                                onChange={e => updateForm('slots', e.target.value)}
                                className="w-full border rounded px-3 py-2 text-sm" />
                        </div>
                        <div>
                            <label className="block text-sm font-medium text-gray-700 mb-1">Pool 编号（逗号分隔）</label>
                            <input type="text" value={form.pools} onChange={e => updateForm('pools', e.target.value)}
                                className="w-full border rounded px-3 py-2 text-sm" placeholder="0,1,2" />
                        </div>
                    </div>

                    {/* Prompt 模板选择 */}
                    {templates.length > 0 && (
                        <div>
                            <label className="block text-sm font-medium text-gray-700 mb-1">Prompt 模板（可选）</label>
                            <div className="flex flex-wrap gap-2">
                                {templates.map(t => (
                                    <button key={t.name}
                                        onClick={() => handleTemplateSelect(t.name)}
                                        className={`px-3 py-1.5 rounded text-xs border transition-colors ${
                                            form.prompt_template === t.name
                                                ? 'bg-blue-100 border-blue-300 text-blue-700'
                                                : 'bg-white border-gray-200 text-gray-600 hover:border-blue-200'
                                        }`}>
                                        {t.title}
                                    </button>
                                ))}
                            </div>
                        </div>
                    )}

                    {/* Prompt */}
                    <div>
                        <label className="block text-sm font-medium text-gray-700 mb-1">
                            Prompt {form.prompt_template && `(来自模板: ${form.prompt_template})`}
                        </label>
                        <textarea value={form.prompt} onChange={e => updateForm('prompt', e.target.value)}
                            className="w-full border rounded px-3 py-2 text-sm font-mono" rows="8"
                            placeholder="输入提示词..." />
                    </div>

                    {/* 会话控制 */}
                    <div className="grid grid-cols-3 gap-4">
                        <div>
                            <label className="block text-sm font-medium text-gray-700 mb-1">超时时间(秒)</label>
                            <input type="number" value={form.timeout_sec}
                                onChange={e => updateForm('timeout_sec', e.target.value)}
                                className="w-full border rounded px-3 py-2 text-sm" />
                        </div>
                        <div>
                            <label className="block text-sm font-medium text-gray-700 mb-1">每会话轮数</label>
                            <input type="number" value={form.turns_per_session}
                                onChange={e => updateForm('turns_per_session', e.target.value)}
                                className="w-full border rounded px-3 py-2 text-sm" />
                        </div>
                        <div>
                            <label className="block text-sm font-medium text-gray-700 mb-1">每会话最大附件数</label>
                            <input type="number" value={form.max_uploads_per_session}
                                onChange={e => updateForm('max_uploads_per_session', e.target.value)}
                                className="w-full border rounded px-3 py-2 text-sm" />
                        </div>
                    </div>

                    {/* 文件上传 */}
                    <div>
                        <label className="block text-sm font-medium text-gray-700 mb-1">上传文件</label>
                        <input type="file" multiple onChange={e => setFiles([...e.target.files])}
                            className="w-full border rounded px-3 py-2 text-sm" />
                        {files.length > 0 && (
                            <div className="mt-2 text-sm text-gray-500">
                                已选择 {files.length} 个文件: {[...files].map(f => f.name).join(', ')}
                            </div>
                        )}
                    </div>

                    {/* 输出目录 */}
                    <div>
                        <label className="block text-sm font-medium text-gray-700 mb-1">输出目录（可选）</label>
                        <input type="text" value={form.output_dir} onChange={e => updateForm('output_dir', e.target.value)}
                            className="w-full border rounded px-3 py-2 text-sm" placeholder="默认自动生成" />
                    </div>

                    {/* 提交 */}
                    <div className="flex justify-between items-center pt-4 border-t">
                        <span className="text-sm text-gray-500">{status}</span>
                        <div className="flex gap-2">
                            <button onClick={() => { setMode('yaml'); setYamlContent(generateYaml()); }}
                                className="px-4 py-2 bg-gray-200 text-gray-700 rounded text-sm hover:bg-gray-300">
                                预览 YAML
                            </button>
                            <button onClick={handleSubmit}
                                className="px-6 py-2 bg-blue-500 text-white rounded text-sm hover:bg-blue-600 font-medium">
                                创建并启动
                            </button>
                        </div>
                    </div>
                </div>
            ) : (
                <div className="bg-white rounded-lg shadow p-6">
                    <textarea value={yamlContent} onChange={e => setYamlContent(e.target.value)}
                        className="w-full border rounded px-3 py-2 text-sm font-mono" rows="25"
                        placeholder="粘贴或编辑 YAML 配置..." />
                    <div className="flex justify-between items-center mt-4">
                        <span className="text-sm text-gray-500">{status}</span>
                        <button onClick={() => setMode('form')}
                            className="px-4 py-2 bg-gray-200 text-gray-700 rounded text-sm hover:bg-gray-300">
                            返回表单
                        </button>
                    </div>
                </div>
            )}
        </div>
    );
}

// ═══════════════════════════════════════════
// 页面：模板管理
// ═══════════════════════════════════════════

function TemplatesPage() {
    const [templates, setTemplates] = useState([]);
    const [selected, setSelected] = useState(null);
    const [editing, setEditing] = useState(false);
    const [editForm, setEditForm] = useState({ name: '', title: '', description: '', prompt: '', recipe: 'upload_and_process' });

    const refresh = async () => {
        try {
            const data = await API.get('/api/templates');
            setTemplates(data.templates || []);
        } catch (e) { console.error(e); }
    };

    useEffect(() => { refresh(); }, []);

    const startEdit = (t) => {
        setEditForm({
            name: t?.name || '',
            title: t?.title || '',
            description: t?.description || '',
            prompt: t?.prompt || '',
            recipe: t?.recipe || 'upload_and_process',
        });
        setEditing(true);
    };

    const saveTemplate = async () => {
        try {
            const fd = new FormData();
            Object.entries(editForm).forEach(([k, v]) => fd.append(k, v));
            await API.post('/api/templates', fd);
            setEditing(false);
            refresh();
        } catch (e) { alert(`保存失败: ${e.message}`); }
    };

    const deleteTemplate = async (name) => {
        if (!confirm(`确定删除模板 "${name}"？`)) return;
        try {
            await API.del(`/api/templates/${name}`);
            setSelected(null);
            refresh();
        } catch (e) { alert(`删除失败: ${e.message}`); }
    };

    return (
        <div className="max-w-4xl mx-auto p-6">
            <div className="flex justify-between items-center mb-4">
                <h2 className="text-lg font-bold">Prompt 模板库</h2>
                <button onClick={() => startEdit(null)} className="px-4 py-2 bg-blue-500 text-white rounded text-sm">
                    + 新建模板
                </button>
            </div>

            {editing ? (
                <div className="bg-white rounded-lg shadow p-6 space-y-4 fade-in">
                    <div className="grid grid-cols-2 gap-4">
                        <div>
                            <label className="block text-sm font-medium text-gray-700 mb-1">模板 ID（英文）</label>
                            <input type="text" value={editForm.name} onChange={e => setEditForm({...editForm, name: e.target.value})}
                                className="w-full border rounded px-3 py-2 text-sm" placeholder="如 literature_extraction" />
                        </div>
                        <div>
                            <label className="block text-sm font-medium text-gray-700 mb-1">显示标题</label>
                            <input type="text" value={editForm.title} onChange={e => setEditForm({...editForm, title: e.target.value})}
                                className="w-full border rounded px-3 py-2 text-sm" placeholder="如：文献数据提取" />
                        </div>
                    </div>
                    <div>
                        <label className="block text-sm font-medium text-gray-700 mb-1">描述</label>
                        <input type="text" value={editForm.description} onChange={e => setEditForm({...editForm, description: e.target.value})}
                            className="w-full border rounded px-3 py-2 text-sm" />
                    </div>
                    <div>
                        <label className="block text-sm font-medium text-gray-700 mb-1">Prompt 内容</label>
                        <textarea value={editForm.prompt} onChange={e => setEditForm({...editForm, prompt: e.target.value})}
                            className="w-full border rounded px-3 py-2 text-sm font-mono" rows="12" />
                    </div>
                    <div className="flex gap-2">
                        <button onClick={saveTemplate} className="px-4 py-2 bg-blue-500 text-white rounded text-sm">保存</button>
                        <button onClick={() => setEditing(false)} className="px-4 py-2 bg-gray-200 rounded text-sm">取消</button>
                    </div>
                </div>
            ) : (
                <div className="grid grid-cols-2 gap-4">
                    {templates.map(t => (
                        <div key={t.name} className="bg-white rounded-lg shadow p-4 hover:shadow-md transition-shadow cursor-pointer"
                            onClick={() => setSelected(selected === t.name ? null : t.name)}>
                            <div className="flex justify-between items-start">
                                <div>
                                    <h3 className="font-medium">{t.title}</h3>
                                    <p className="text-sm text-gray-500 mt-1">{t.description}</p>
                                </div>
                                <span className="text-xs bg-gray-100 px-2 py-1 rounded font-mono">{t.name}</span>
                            </div>
                            {selected === t.name && (
                                <div className="mt-3 pt-3 border-t fade-in">
                                    <pre className="text-xs bg-gray-50 p-2 rounded overflow-auto max-h-40 whitespace-pre-wrap">
                                        {t.prompt}
                                    </pre>
                                    <div className="flex gap-2 mt-2">
                                        <button onClick={e => { e.stopPropagation(); startEdit(t); }}
                                            className="text-xs px-2 py-1 bg-blue-100 text-blue-700 rounded">编辑</button>
                                        <button onClick={e => { e.stopPropagation(); deleteTemplate(t.name); }}
                                            className="text-xs px-2 py-1 bg-red-100 text-red-700 rounded">删除</button>
                                    </div>
                                </div>
                            )}
                        </div>
                    ))}
                </div>
            )}
        </div>
    );
}

// ═══════════════════════════════════════════
// 页面：实时日志
// ═══════════════════════════════════════════

function LogsPage() {
    const [logs, setLogs] = useState([]);
    const [connected, setConnected] = useState(false);
    const [filter, setFilter] = useState('');
    const logEndRef = useRef(null);
    const wsRef = useRef(null);

    useEffect(() => {
        const ws = new WebSocket(`ws://${window.location.host}/ws/logs`);
        wsRef.current = ws;

        ws.onopen = () => setConnected(true);
        ws.onclose = () => setConnected(false);
        ws.onmessage = (e) => {
            try {
                const data = JSON.parse(e.data);
                if (data.type === 'log') {
                    setLogs(prev => {
                        const newLogs = [...prev, data];
                        return newLogs.length > 1000 ? newLogs.slice(-500) : newLogs;
                    });
                }
            } catch {}
        };

        return () => ws.close();
    }, []);

    useEffect(() => {
        logEndRef.current?.scrollIntoView({ behavior: 'smooth' });
    }, [logs]);

    const filteredLogs = filter
        ? logs.filter(l => l.message.toLowerCase().includes(filter.toLowerCase()))
        : logs;

    return (
        <div className="p-4 h-[calc(100vh-120px)] flex flex-col">
            <div className="flex justify-between items-center mb-2">
                <div className="flex items-center gap-2">
                    <span className={`w-2 h-2 rounded-full ${connected ? 'bg-green-500' : 'bg-red-500'}`} />
                    <span className="text-sm text-gray-500">{connected ? '已连接' : '断开连接'}</span>
                    <span className="text-sm text-gray-400">({logs.length} 条日志)</span>
                </div>
                <div className="flex gap-2">
                    <input type="text" value={filter} onChange={e => setFilter(e.target.value)}
                        className="border rounded px-3 py-1 text-sm" placeholder="搜索日志..." />
                    <button onClick={() => setLogs([])} className="text-sm text-gray-500 hover:text-gray-700">清空</button>
                </div>
            </div>
            <div className="flex-1 bg-gray-900 rounded-lg overflow-y-auto p-3 log-container">
                {filteredLogs.map((l, i) => (
                    <div key={i} className={`log-${l.level} py-0.5`}>
                        <span className="text-gray-500">{l.timestamp?.split('T')[1]?.split('.')[0] || ''}</span>
                        {' '}{l.message}
                    </div>
                ))}
                <div ref={logEndRef} />
            </div>
        </div>
    );
}

// ═══════════════════════════════════════════
// 主应用
// ═══════════════════════════════════════════

function App() {
    const [tab, setTab] = useState('jobs');
    const [credits, setCredits] = useState(null);

    useEffect(() => {
        const fetchCredits = async () => {
            try {
                const data = await API.get('/api/credits');
                setCredits(data);
            } catch {}
        };
        fetchCredits();
        const t = setInterval(fetchCredits, 10000);
        return () => clearInterval(t);
    }, []);

    return (
        <div className="min-h-screen">
            {/* 顶栏 */}
            <div className="bg-white shadow-sm border-b">
                <div className="max-w-7xl mx-auto px-4 py-3 flex justify-between items-center">
                    <h1 className="text-lg font-bold text-gray-800">⚡ Aizex 批量任务面板</h1>
                    <CreditBar credits={credits} />
                </div>
            </div>

            {/* 标签页 */}
            <Tabs active={tab} onChange={setTab} />

            {/* 内容 */}
            <div>
                {tab === 'jobs' && <JobsPage />}
                {tab === 'create' && <CreatePage />}
                {tab === 'templates' && <TemplatesPage />}
                {tab === 'logs' && <LogsPage />}
            </div>
        </div>
    );
}

ReactDOM.createRoot(document.getElementById('root')).render(<App />);
</script>
</body>
</html>
```

---

## 步骤 16–18：前端调试和完善

步骤 15 的 `index.html` 是完整可用的单文件前端。便宜模型只需要做以下事情：

### 步骤 16：验证文件放对位置

```bash
ls -la src/batch/dashboard/index.html
# 确认文件存在

python3 -c "
from pathlib import Path
p = Path('src/batch/dashboard/index.html')
assert p.exists()
assert p.stat().st_size > 1000
print(f'✅ 前端文件存在，大小 {p.stat().st_size} bytes')
"
```

### 步骤 17：启动面板并验证

```bash
python3 -m src.batch dashboard --port 8080
```

在浏览器中打开 `http://localhost:8080`，验证：

1. **任务管理页**：能看到历史 job（如果 JOBS_DIR 下有）
2. **创建任务页**：
   - 表单模式：能选模型、选模板、上传文件、设置参数
   - YAML 模式：能生成和编辑 YAML
   - 能创建并启动任务
3. **模板库页**：能看到 4 个内置模板，能新建和编辑自定义模板
4. **实时日志页**：WebSocket 连接成功（绿色指示灯），运行中的 job 日志实时滚动

### 步骤 18：修复可能的问题

由于面板使用 CDN 加载 React 和 Tailwind，需要注意：

- **无网络环境**：如果运行面板的机器无法访问 CDN，需要把 React/Tailwind/Babel 的 JS 文件下载到本地 `dashboard/` 目录，修改 `<script src>` 为本地路径。
- **端口冲突**：8080 被占用时改用 `--port 8081`。
- **CORS 问题**：由于前后端同源（FastAPI 既服务 API 又服务静态文件），不应该有 CORS 问题。

---

## 步骤 19：阶段四全量自检 + 存档

```bash
python3 -c "import src.batch.api; print('✅ api.py OK')"
python3 -c "
from pathlib import Path
assert (Path('src/batch/dashboard/index.html')).exists()
print('✅ 前端文件存在')
"

# 快速 API 测试
python3 -c "
from fastapi.testclient import TestClient
from src.batch.api import app
client = TestClient(app)
assert client.get('/api/jobs').status_code == 200
assert client.get('/api/templates').status_code == 200
assert client.get('/api/pools').status_code == 200
# 静态文件
r = client.get('/')
assert r.status_code == 200
assert 'Aizex' in r.text
print('✅ 步骤19 全量测试 OK')
"
```

```bash
git add -A && git commit -m "feat(batch): 阶段四完成 - Web 管理面板

- 单文件 React SPA 前端（CDN 加载，无需 npm 构建）
- 四个功能页：任务管理、创建任务、模板库、实时日志
- 任务管理：列表/详情/启动/停止/重跑/查看回复
- 创建任务：表单模式+YAML 模式，模板选择，文件上传
- 模板库：浏览/新建/编辑/删除自定义模板
- 实时日志：WebSocket 推送，搜索过滤
- 积分状态栏：实时显示标准/高级积分余额和暂停状态"
```

---

# ═══════════════════════════════════════════
# 附录
# ═══════════════════════════════════════════

## A. 不要改的东西

| 文件/模块 | 原因 |
|-----------|------|
| `src/browser/service.py` | 服务层不变 |
| `src/browser/recovery.py` | 恢复逻辑不变 |
| `src/browser/actions.py` | 动作层不变 |
| `src/mcp_server/server.py` | MCP 协议层不变 |
| `src/batch/engine.py` | SlotPool 不变 |
| `src/batch/history.py` | History 不变 |
| `src/batch/recipe_helpers.py` | 辅助函数不变 |

## B. 架构决策记录

1. **为什么用 FastAPI 而不是 Flask？** FastAPI 原生支持 async，和现有的 asyncio 代码无缝集成。WebSocket 支持也更好。

2. **为什么前端用单文件 HTML 而不是 npm 项目？** 减少部署复杂度。便宜模型不擅长处理 npm 构建问题。单文件通过 CDN 加载 React 和 Tailwind，放到 `dashboard/` 目录即可被 FastAPI 静态文件服务。代价是首次加载需要下载 CDN 资源（约 200KB）。

3. **为什么积分监控用共享 Event 而不是每个 worker 独立检查？** 避免多个 worker 同时发现积分不足时重复刷新，也避免只暂停一个 worker 而其他 worker 继续消耗积分。一个 Event 控制全局暂停。

4. **为什么结果质检不用单独的 validator 模块？** 用户说"不需要新写提示词，可能是网络问题刷新即可，质量有问题的重新来一遍"。所以质检 = 人工在面板里查看回复 + 点"重跑"。不需要自动 validator。

5. **为什么 Prompt 模板不放数据库？** 用 YAML 文件就够了。内置模板在 `src/batch/templates/` 下随代码分发，用户自定义模板在 `~/.aizex/templates/` 下。面板通过 API 读写文件即可。

## C. 面板 API 一览

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | /api/jobs | 列出所有 Job |
| POST | /api/jobs | 创建 Job（表单+文件） |
| GET | /api/jobs/{id} | Job 详情（含任务历史） |
| POST | /api/jobs/{id}/start | 启动 Job |
| POST | /api/jobs/{id}/stop | 停止 Job |
| POST | /api/jobs/{id}/retry/{task} | 重跑单个任务 |
| GET | /api/jobs/{id}/config | 获取 YAML 配置 |
| PUT | /api/jobs/{id}/config | 更新 YAML 配置 |
| GET | /api/jobs/{id}/responses/{file} | 获取回复文件 |
| GET | /api/templates | 列出模板 |
| GET | /api/templates/{name} | 获取模板详情 |
| POST | /api/templates | 新建/更新模板 |
| DELETE | /api/templates/{name} | 删除自定义模板 |
| GET | /api/credits | 积分状态 |
| GET | /api/models | 模型列表+积分消耗 |
| GET | /api/pools | 可用号池 |
| POST | /api/upload | 上传文件到暂存 |
| WS | /ws/logs | 实时日志流 |

## D. 文件目录结构（最终版）

```
src/batch/
├── __init__.py
├── __main__.py          # 新增 dashboard 子命令
├── api.py               # 【新建】FastAPI REST API
├── credits.py           # 【新建】积分监控模块
├── engine.py            # 不变
├── history.py           # 不变
├── recipe_helpers.py    # 不变
├── runner.py            # 改：积分集成 + 模板支持
├── dashboard/
│   └── index.html       # 【新建】前端 SPA
└── templates/
    ├── __init__.py       # 【新建】
    ├── loader.py         # 【新建】模板加载器
    ├── literature_extraction.yaml  # 【新建】内置模板
    ├── paper_summary.yaml          # 【新建】
    ├── comparison.yaml             # 【新建】
    └── translation.yaml            # 【新建】
```
