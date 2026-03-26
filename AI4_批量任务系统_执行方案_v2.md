# kilocode 执行方案：批量任务系统升级（v2 完整版）

> **角色**：你是执行者，负责实现以下功能。方案由架构师设计，你按方案执行。
>
> **模型约束**：你使用的是便宜模型，不需要做架构决策。方案已经做好了所有设计，你只需要读代码、改代码、跑验证。
>
> **工作方式**：先 Plan 模式给用户看你打算做什么，确认后再 Act。每个步骤做完跑自检命令。

---

## 一、需求概述

当前 batch 系统的限制：所有任务共用一个 prompt、一个 model、一个 output_dir。需要升级为：

1. **每个任务可以有自己的 prompt、model、output_dir、output_name**
2. **支持单文件和多文件上传**（多文件一起上传到同一个会话对比处理）
3. **自定义输出文件名**（`output_name`）
4. **智能保存**：优先 check_downloads 检测生成文件并下载，没有则保存回复文本为 .md
5. **向后兼容**：旧的 config 格式（全局 files + prompt）完全不受影响

---

## 二、目标 YAML 格式

### 新格式（tasks 模式）

```yaml
name: "膜材料文献数据提取"
slots: 2
pools: [0, 1]
timeout_sec: 300
recipe: upload_and_process

# 全局默认值
defaults:
  model: "Claude Opus 4.6 Thinking"
  prompt: |
    请从这篇论文中提取以下信息，以markdown表格输出：
    - 膜材料名称和类型
    - 制备方法
    - 性能参数
  output_dir: ~/文献提取结果/

# 任务列表
tasks:
  # 最简形式：只指定文件，其他用 defaults
  - file: ~/papers/paper1.pdf
  - file: ~/papers/paper2.pdf

  # 覆盖 prompt
  - file: ~/papers/review.pdf
    prompt: "总结这篇综述的核心观点"

  # 覆盖 model
  - file: ~/papers/chinese.pdf
    model: "GPT-4o"

  # 自定义输出文件名
  - file: ~/papers/paper3.pdf
    output_name: "纳滤膜_性能数据"

  # 覆盖 output_dir（保存到不同文件夹）
  - file: ~/papers/special.pdf
    output_dir: ~/文献提取结果/特殊/

  # 多文件上传（同一会话上传多文件一起处理）
  - files:
      - ~/papers/method_a.pdf
      - ~/papers/method_b.pdf
    prompt: "对比这两篇论文的实验方法，列出异同"
    output_name: "方法对比_AB"

  # 纯文本任务（无文件上传）
  - prompt: "列出常见的纳滤膜材料及其典型性能参数"
    output_name: "纳滤膜材料总表"
```

### 旧格式（完全向后兼容，无需改动配置文件）

```yaml
name: "smoke_test"
model: "Claude Opus 4.6 Thinking"
prompt: "请只回复：测试成功"
files: ["", ""]
slots: 2
pools: [0, 1]
output_dir: batch_output/smoke_test
timeout_sec: 60
recipe: prompt_only
```

---

## 三、改动范围

| 文件 | 改动 | 风险 |
|------|------|------|
| `src/batch/runner.py` | `TaskItem` 数据类 + `JobConfig.from_file` + `_worker` + 三个 recipe | 中 |
| `src/batch/recipe_helpers.py` | `setup_session` 增加 `model` 参数 | 低 |
| `src/batch/history.py` | `History` 增加 `save_response_to` 方法 | 低 |
| `src/batch/__main__.py` | **无改动** | 无 |
| `src/browser/service.py` | **无改动** | 无 |
| `src/mcp_server/server.py` | **无改动** | 无 |

**核心原则：只改 runner.py、recipe_helpers.py、history.py，不碰 service 层和 MCP 层。**

---

## 四、详细实现步骤

---

### 步骤 1：在 runner.py 中新增 TaskItem 数据类

**文件**：`src/batch/runner.py`

**位置**：在文件顶部 import 区域之后、`class JobConfig` 定义之前。

#### 1.1 修改 import 区域

找到当前的 import 块：

```python
import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
```

替换为：

```python
import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import List, Optional
```

> **变化**：增加了 `import os`、`field` 从 dataclasses 导入、`List, Optional` 从 typing 导入。

#### 1.2 新增 TaskItem 类

在 `logger = logging.getLogger(__name__)` 这行之后、`@dataclass` `class JobConfig:` 之前，插入以下完整代码：

```python
@dataclass
class TaskItem:
    """单个批处理任务。每个任务可以有独立的 files/prompt/model/output_dir。"""

    files: List[str] = field(default_factory=list)
    prompt: str = ""
    model: str = ""
    output_dir: str = ""
    output_name: str = ""

    @property
    def display_name(self) -> str:
        """用于日志显示和 history 记录的任务标识名。"""
        if self.output_name:
            return self.output_name
        if self.files:
            return Path(self.files[0]).stem
        # 纯文本任务：用 prompt 哈希
        return f"prompt_{hash(self.prompt) % 10000}"

    @property
    def primary_file(self) -> str:
        """第一个文件路径（兼容旧逻辑）。"""
        return self.files[0] if self.files else ""

    @property
    def file_count(self) -> int:
        """文件数量。"""
        return len(self.files)
```

#### 自检 1

```bash
cd /path/to/project  # 你的项目根目录
python3 -c "
from src.batch.runner import TaskItem
t1 = TaskItem(files=['a.pdf', 'b.pdf'], prompt='test', output_name='对比')
assert t1.display_name == '对比', f'Expected 对比, got {t1.display_name}'
assert t1.primary_file == 'a.pdf'
assert t1.file_count == 2

t2 = TaskItem(files=['~/papers/paper1.pdf'], prompt='hello')
assert t2.display_name == 'paper1'
assert t2.primary_file == '~/papers/paper1.pdf'

t3 = TaskItem(prompt='纯文本任务')
assert t3.primary_file == ''
assert t3.file_count == 0
assert t3.display_name.startswith('prompt_')

print('✅ TaskItem OK')
"
```

---

### 步骤 2：改造 JobConfig

**文件**：`src/batch/runner.py`

#### 2.1 在 JobConfig 中新增字段

找到当前的 `JobConfig` 类定义：

```python
@dataclass
class JobConfig:
    """Job 配置。"""

    name: str = "untitled"
    model: str = ""  # 模型名（留空则用号池默认模型）
    prompt: str = ""  # 提示词（{file} 会被替换为文件名）
    files: list[str] = None  # 文件路径列表
    slots: int = 1  # 并发 slot 数
    pools: list[int] = None  # 号池编号列表
    output_dir: str = ""  # 输出目录
    timeout_sec: int = 300  # 单任务超时（秒）
    recipe: str = "upload_and_process"  # recipe 名称
```

替换为：

```python
@dataclass
class JobConfig:
    """Job 配置。"""

    name: str = "untitled"
    model: str = ""  # 模型名（留空则用号池默认模型）
    prompt: str = ""  # 提示词（{file} 会被替换为文件名）
    files: list[str] = None  # 文件路径列表
    slots: int = 1  # 并发 slot 数
    pools: list[int] = None  # 号池编号列表
    output_dir: str = ""  # 输出目录
    timeout_sec: int = 300  # 单任务超时（秒）
    recipe: str = "upload_and_process"  # recipe 名称
    # ── 新增字段 ──
    tasks: List[TaskItem] = field(default_factory=list)  # 任务列表
    defaults: dict = field(default_factory=dict)          # 全局默认值
```

#### 2.2 完全替换 from_file 方法

找到现有的 `from_file` 方法（从 `@classmethod` 到 `return config`），**整体替换**为以下代码：

```python
    @classmethod
    def from_file(cls, path: str) -> "JobConfig":
        """从 JSON 或 YAML 文件加载配置。支持新格式（tasks）和旧格式（files）。"""
        with open(path, encoding="utf-8") as f:
            content = f.read()

        # 根据文件扩展名或内容判断格式
        if path.endswith((".yaml", ".yml")):
            try:
                import yaml
            except ImportError:
                raise ImportError(
                    "YAML 配置需要 pyyaml：pip install pyyaml"
                )
            data = yaml.safe_load(content)
        else:
            data = json.loads(content)

        config = cls()

        # ── 解析基础字段（两种格式通用） ──
        for key in ("name", "model", "prompt", "files", "slots",
                     "pools", "output_dir", "timeout_sec", "recipe"):
            if key in data:
                setattr(config, key, data[key])

        # ── 默认值处理（与旧逻辑一致） ──
        if config.files is None:
            config.files = []
        if config.pools is None:
            config.pools = list(range(config.slots))
        if not config.output_dir:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            config.output_dir = f"batch_output/{config.name}_{timestamp}"

        # ── 展开 output_dir 中的 ~ ──
        config.output_dir = os.path.expanduser(config.output_dir)

        # ── 解析 tasks 模式（新格式） ──
        raw_tasks = data.get("tasks")
        defaults = data.get("defaults", {})
        config.defaults = defaults

        if raw_tasks:
            # ── 新格式：tasks 列表 ──
            # 确定各字段的默认值来源（defaults > config 顶层）
            default_prompt = defaults.get("prompt", config.prompt)
            default_model = defaults.get("model", config.model)
            default_output_dir = os.path.expanduser(
                defaults.get("output_dir", config.output_dir)
            )

            # 用 defaults 回填 config 顶层（供 recipe_textbook 等旧逻辑使用）
            if not config.model and defaults.get("model"):
                config.model = defaults["model"]
            if not config.prompt and defaults.get("prompt"):
                config.prompt = defaults["prompt"]
            if defaults.get("output_dir"):
                config.output_dir = os.path.expanduser(defaults["output_dir"])

            tasks = []
            for t in raw_tasks:
                if isinstance(t, str):
                    # 简写：直接写文件路径字符串
                    tasks.append(TaskItem(
                        files=[os.path.expanduser(t)] if t else [],
                        prompt=default_prompt,
                        model=default_model,
                        output_dir=default_output_dir,
                    ))
                elif isinstance(t, dict):
                    # 完整字典格式
                    files = []
                    if "file" in t:
                        files = [t["file"]]
                    elif "files" in t:
                        files = list(t["files"])
                    # 展开 ~ 并过滤空字符串
                    files = [os.path.expanduser(f) for f in files if f]

                    tasks.append(TaskItem(
                        files=files,
                        prompt=t.get("prompt", default_prompt),
                        model=t.get("model", default_model),
                        output_dir=os.path.expanduser(
                            t.get("output_dir", default_output_dir)
                        ),
                        output_name=t.get("output_name", ""),
                    ))
            config.tasks = tasks

        else:
            # ── 旧格式：全局 files + prompt → 统一转换为 tasks ──
            config.tasks = [
                TaskItem(
                    files=[f] if f else [],
                    prompt=config.prompt,
                    model=config.model,
                    output_dir=config.output_dir,
                )
                for f in config.files
            ]

        return config
```

> **关键设计**：旧格式也被转换为 `tasks` 列表，_worker 只需处理一种数据结构。

#### 自检 2

```bash
# 测试旧格式兼容性（JSON）
python3 -c "
from src.batch.runner import JobConfig
import json, tempfile, os

old = {'name':'test','prompt':'hello {file}','files':['a.md','b.md'],'slots':1,'pools':[0],
       'output_dir':'/tmp/test','timeout_sec':60,'recipe':'prompt_only'}
p = os.path.join(tempfile.gettempdir(), 'old_test.json')
with open(p,'w') as f: json.dump(old, f)
c = JobConfig.from_file(p)
assert len(c.tasks) == 2, f'Expected 2 tasks, got {len(c.tasks)}'
assert c.tasks[0].prompt == 'hello {file}'
assert c.tasks[0].primary_file == 'a.md'
assert c.tasks[0].model == ''
assert c.tasks[0].output_dir == '/tmp/test'
assert c.tasks[1].primary_file == 'b.md'
print('✅ 旧格式兼容 OK')
os.remove(p)
"

# 测试新格式（YAML）
python3 -c "
from src.batch.runner import JobConfig
import tempfile, os
try:
    import yaml
except ImportError:
    import subprocess; subprocess.run(['pip', 'install', 'pyyaml', '-q'])
    import yaml

new = {
    'name': 'test',
    'slots': 1,
    'pools': [0],
    'timeout_sec': 60,
    'recipe': 'upload_and_process',
    'defaults': {
        'model': 'Claude Opus 4.6',
        'prompt': '默认提示词',
        'output_dir': '/tmp/default_out'
    },
    'tasks': [
        {'file': '/tmp/paper1.pdf'},
        {'file': '/tmp/paper2.pdf', 'prompt': '自定义', 'output_name': '论文2结果'},
        {'files': ['/tmp/a.pdf', '/tmp/b.pdf'], 'prompt': '对比分析'},
        {'prompt': '纯文本任务', 'output_name': '总表'},
    ]
}
p = os.path.join(tempfile.gettempdir(), 'new_test.yaml')
with open(p, 'w') as f: yaml.dump(new, f, allow_unicode=True)
c = JobConfig.from_file(p)
assert len(c.tasks) == 4, f'Expected 4 tasks, got {len(c.tasks)}'
assert c.tasks[0].prompt == '默认提示词'
assert c.tasks[0].model == 'Claude Opus 4.6'
assert c.tasks[0].output_dir == '/tmp/default_out'
assert c.tasks[1].prompt == '自定义'
assert c.tasks[1].output_name == '论文2结果'
assert len(c.tasks[2].files) == 2
assert c.tasks[3].files == []
assert c.tasks[3].output_name == '总表'
assert c.tasks[3].prompt == '纯文本任务'
print('✅ 新格式解析 OK')
os.remove(p)
"
```

---

### 步骤 3：在 history.py 中新增 save_response_to 方法

**文件**：`src/batch/history.py`

在 `History` 类中现有的 `save_response` 方法之后，新增一个方法：

```python
    def save_response_to(self, output_dir: str, file_stem: str, text: str) -> str:
        """保存完整回复文本到指定目录，返回保存路径。
        
        与 save_response 的区别：save_response 始终存到 self._dir/responses/，
        本方法存到任意指定的 output_dir/responses/。
        """
        responses_dir = Path(output_dir) / "responses"
        responses_dir.mkdir(parents=True, exist_ok=True)
        safe_name = file_stem.replace("/", "_").replace("\\", "_")
        path = responses_dir / f"{safe_name}.md"
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return str(path)
```

> **为什么不直接改 save_response**：原方法被 `recipe_textbook` 大量使用，且它依赖 `self._dir`。新增方法兼顾旧逻辑安全性。

#### 自检 3

```bash
python3 -c "
from src.batch.history import History
h = History('/tmp/_test_history')
path = h.save_response_to('/tmp/_test_custom_dir', '测试文件', '这是回复内容')
import os
assert os.path.exists(path), f'文件不存在: {path}'
assert '/tmp/_test_custom_dir/responses/测试文件.md' == path
with open(path) as f:
    assert f.read() == '这是回复内容'
# 清理
import shutil
shutil.rmtree('/tmp/_test_history', ignore_errors=True)
shutil.rmtree('/tmp/_test_custom_dir', ignore_errors=True)
print('✅ save_response_to OK')
"
```

---

### 步骤 4：改造 recipe_helpers.py 的 setup_session

**文件**：`src/batch/recipe_helpers.py`

找到现有的 `setup_session` 函数：

```python
async def setup_session(service, config, *, slot_id=-1):
    """公共步骤：new_chat + select_model。

    Returns: (success: bool, error_msg: str)
    """
    result = await service.new_chat()
    if not result.success:
        return False, f"new_chat: {result.message}"
    if config.model:
        await asyncio.sleep(1)
        result = await service.select_model(config.model)
        if not result.success:
            return False, f"select_model: {result.message}"
        await asyncio.sleep(1)
    return True, ""
```

**整体替换**为：

```python
async def setup_session(service, config, *, slot_id=-1, model=None):
    """公共步骤：new_chat + select_model。

    Args:
        service: AizexService 实例
        config: JobConfig
        slot_id: 用于日志标识
        model: 任务级别的模型名。若传入则优先于 config.model。

    Returns: (success: bool, error_msg: str)
    """
    result = await service.new_chat()
    if not result.success:
        return False, f"new_chat: {result.message}"
    effective_model = model or config.model
    if effective_model:
        await asyncio.sleep(1)
        result = await service.select_model(effective_model)
        if not result.success:
            return False, f"select_model: {result.message}"
        await asyncio.sleep(1)
    return True, ""
```

> **变化极小**：只增加了 `model=None` 参数和 `effective_model` 逻辑。旧调用 `setup_session(service, config, slot_id=slot_id)` 完全兼容（model 默认 None，走 config.model）。

#### 自检 4

```bash
python3 -c "
from src.batch.recipe_helpers import setup_session
import inspect
sig = inspect.signature(setup_session)
assert 'model' in sig.parameters, 'model 参数不存在'
print('✅ setup_session 签名更新 OK')
"
```

---

### 步骤 5：改造三个 recipe 函数

**文件**：`src/batch/runner.py`

三个 recipe 函数的签名从 `(service, file_path, prompt, config, history)` 改为 `(service, task, prompt, config, history)`。其中 `task` 是 `TaskItem` 对象。

#### 5.1 recipe_upload_and_process — 完全替换

找到现有的 `async def recipe_upload_and_process(service, file_path, prompt, config, history):` 函数（从函数定义到 `return record` 结束），**整体替换**为：

```python
async def recipe_upload_and_process(service, task, prompt, config, history):
    """Recipe：上传文件 + 发送提示词 + 等待回复 + 检测下载/保存回复。

    Args:
        task: TaskItem 对象（包含 files/model/output_dir/output_name）
        prompt: 已经过占位符替换的最终提示词
    """
    task_model = task.model or config.model
    task_output_dir = task.output_dir or config.output_dir
    save_name = task.output_name or task.display_name

    record = TaskRecord(
        file=task.display_name,
        prompt=prompt[:200],
        model=task_model,
        started_at=datetime.now().isoformat(),
    )
    task_start = time.time()

    slot_id = getattr(service, "slot_id", -1)
    logger.info(
        f"[Slot {slot_id}] Recipe started for task: {task.display_name} "
        f"(files={task.file_count}) at {task_start:.3f}"
    )

    try:
        # 1. 建立会话（new_chat + select_model）— 使用 task 级别 model
        ok, err = await setup_session(service, config, slot_id=slot_id, model=task_model)
        if not ok:
            record.status = "failed"
            record.error = err
            logger.warning(f"[Slot {slot_id}] setup_session failed: {err}")
            return record

        # 2. 上传所有文件（如果有）— 支持多文件，带重试和验证
        for file_path in task.files:
            if not file_path or not os.path.exists(file_path):
                if file_path:
                    logger.warning(f"[Slot {slot_id}] 文件不存在: {file_path}")
                continue

            max_retries = 3
            upload_success = False
            upload_result = None

            for attempt in range(max_retries):
                upload_start = time.time()
                logger.info(
                    f"[Slot {slot_id}] File upload attempt {attempt + 1}/{max_retries} "
                    f"at {upload_start:.3f}: {file_path}"
                )

                try:
                    upload_result = await service.upload_file(file_path)
                    upload_end = time.time()
                    upload_duration = upload_end - upload_start

                    logger.info(
                        f"[Slot {slot_id}] Upload attempt {attempt + 1} completed "
                        f"at {upload_end:.3f}, duration: {upload_duration:.2f}s, "
                        f"success: {upload_result.success}"
                    )

                    if upload_result.success:
                        upload_success = True
                        logger.debug(f"[Slot {slot_id}] Verifying file upload...")
                        await asyncio.sleep(2)
                        logger.info(
                            f"[Slot {slot_id}] File upload verified successfully"
                        )
                        break
                    else:
                        logger.warning(
                            f"[Slot {slot_id}] Upload attempt {attempt + 1} failed: "
                            f"{upload_result.message}"
                        )
                        if any(
                            keyword in upload_result.message.lower()
                            for keyword in ["timeout", "failed", "not found", "element"]
                        ):
                            wait_time = (attempt + 1) * 5
                            logger.info(
                                f"[Slot {slot_id}] Waiting {wait_time}s before retry "
                                f"due to possible focus competition"
                            )
                            await asyncio.sleep(wait_time)
                        else:
                            await asyncio.sleep(2)

                except Exception as e:
                    logger.error(
                        f"[Slot {slot_id}] Upload attempt {attempt + 1} exception: {e}"
                    )
                    await asyncio.sleep(3)

            if not upload_success:
                record.status = "failed"
                error_msg = (
                    upload_result.message
                    if upload_result
                    else "All upload attempts failed"
                )
                record.error = f"upload_file: {error_msg} ({file_path})"
                logger.warning(
                    f"[Slot {slot_id}] File upload failed after {max_retries} "
                    f"attempts: {error_msg}"
                )
                return record

            logger.info(f"[Slot {slot_id}] File upload successful after verification")
            await asyncio.sleep(2)  # 上传成功后等待页面稳定

        # 3. 发送提示词（带限流重试）
        result = await resilient_send(service, prompt, slot_id=slot_id)
        if not result.success:
            record.status = "failed"
            record.error = f"send_message failed: {result.message}"
            logger.warning(f"[Slot {slot_id}] resilient_send failed: {result.message}")
            return record

        # 4. 等待回复（含超时恢复、错误内容恢复）
        conversation_id = await get_current_conversation_id(service)
        pre_send_snapshot = await snapshot_last_response(service)
        response = await resilient_wait_and_get(
            service,
            config.timeout_sec,
            slot_id=slot_id,
            conversation_id=conversation_id,
            pre_send_snapshot=pre_send_snapshot,
        )
        if not response.success:
            record.status = "failed"
            record.error = f"wait_and_get failed: {response.message}"
            logger.warning(
                f"[Slot {slot_id}] resilient_wait_and_get failed: {response.message}"
            )
            return record

        response_text = response.text or ""
        record.response_length = len(response_text)
        record.response_preview = response_text[:300]
        logger.debug(f"[Slot {slot_id}] Response preview: {response_text[:100]}...")

        # 5. 保存回复文本到 task 级别的 output_dir
        history.save_response_to(task_output_dir, save_name, response_text)
        logger.debug(f"[Slot {slot_id}] Response saved to {task_output_dir}")

        # 6. 检查并下载生成的文件（优先用下载文件，没有就依赖上面保存的 .md）
        try:
            check_downloads_start = time.time()
            logger.debug(
                f"[Slot {slot_id}] Starting check_downloads at "
                f"{check_downloads_start:.3f}"
            )
            downloads = await service.check_downloads()
            check_downloads_end = time.time()
            logger.debug(
                f"[Slot {slot_id}] check_downloads completed at "
                f"{check_downloads_end:.3f}, duration: "
                f"{check_downloads_end - check_downloads_start:.2f}s"
            )

            if downloads.success and downloads.downloads:
                logger.info(
                    f"[Slot {slot_id}] Found {len(downloads.downloads)} "
                    f"downloadable files"
                )
                download_start = time.time()
                logger.debug(
                    f"[Slot {slot_id}] Starting download_all at {download_start:.3f}"
                )
                dl_result = await service.download_all()
                download_end = time.time()
                logger.debug(
                    f"[Slot {slot_id}] download_all completed at {download_end:.3f}, "
                    f"duration: {download_end - download_start:.2f}s"
                )

                if dl_result.success:
                    record.downloaded_files = [
                        d.file_name for d in downloads.downloads
                    ]
                    logger.info(
                        f"[Slot {slot_id}] Successfully downloaded "
                        f"{len(record.downloaded_files)} files"
                    )
                else:
                    logger.warning(
                        f"[Slot {slot_id}] download_all failed: {dl_result.message}"
                    )
            else:
                logger.debug(
                    f"[Slot {slot_id}] No downloads available or check failed: "
                    f"success={downloads.success}"
                )
        except Exception as e:
            logger.warning(f"[Slot {slot_id}] Download check failed: {e}")

        record.status = "success"
        logger.info(f"[Slot {slot_id}] Recipe completed successfully")

    except Exception as e:
        record.status = "failed"
        record.error = str(e)
        error_time = time.time()
        logger.error(
            f"[Slot {slot_id}] Task exception at {error_time:.3f} "
            f"(task_start={task_start:.3f}): {e}"
        )

    task_end = time.time()
    record.duration_sec = round(task_end - task_start, 1)
    record.finished_at = datetime.now().isoformat()

    logger.info(
        f"[Slot {slot_id}] Recipe finished: {record.status} in {record.duration_sec}s"
    )
    return record
```

#### 5.2 recipe_prompt_only — 完全替换

找到现有的 `async def recipe_prompt_only(service, file_path, prompt, config, history):` 函数，**整体替换**为：

```python
async def recipe_prompt_only(service, task, prompt, config, history):
    """Recipe：只发送提示词（不上传文件）。用于批量提问。"""
    task_model = task.model or config.model
    task_output_dir = task.output_dir or config.output_dir
    save_name = task.output_name or task.display_name

    record = TaskRecord(
        file=task.display_name,
        prompt=prompt[:200],
        model=task_model,
        started_at=datetime.now().isoformat(),
    )
    task_start = time.time()

    try:
        # 1. 建立会话 — 使用 task 级别 model
        ok, err = await setup_session(service, config, model=task_model)
        if not ok:
            record.status = "failed"
            record.error = err
            return record

        # 2. 发送提示词（带限流重试）
        result = await resilient_send(service, prompt)
        if not result.success:
            record.status = "failed"
            record.error = f"send_message failed: {result.message}"
            return record

        # 3. 等待回复（含超时恢复、错误内容恢复）
        conversation_id = await get_current_conversation_id(service)
        pre_send_snapshot = await snapshot_last_response(service)
        response = await resilient_wait_and_get(
            service,
            config.timeout_sec,
            conversation_id=conversation_id,
            pre_send_snapshot=pre_send_snapshot,
        )
        if not response.success:
            record.status = "failed"
            record.error = f"wait_and_get failed: {response.message}"
            return record

        response_text = response.text or ""
        record.status = "success"
        record.response_length = len(response_text)
        record.response_preview = response_text[:300]

        # 4. 保存到 task 级别 output_dir
        history.save_response_to(task_output_dir, save_name, response_text)

    except Exception as e:
        record.status = "failed"
        record.error = str(e)

    record.duration_sec = round(time.time() - task_start, 1)
    record.finished_at = datetime.now().isoformat()
    return record
```

#### 5.3 recipe_textbook — 最小改动

找到现有的 `async def recipe_textbook(service, file_path, prompt, config, history):` 函数。

**只做以下两处替换**（不要改其他任何代码）：

**替换 1**：函数签名

```python
# 旧的：
async def recipe_textbook(service, file_path, prompt, config, history):
# 替换为：
async def recipe_textbook(service, task, prompt, config, history):
```

**替换 2**：在函数签名替换后，在函数体的**最开头**（`"""Recipe：教材课程生成...` docstring 之后），插入一行：

```python
    file_path = task.primary_file  # 兼容：从 TaskItem 提取 file_path，下面旧逻辑不变
```

**不要改函数内部其他任何代码。** `recipe_textbook` 内部所有对 `file_path` 的使用保持原样。它使用 `config.model` 而非 per-task model，这是正确的（教材生成所有课用同一个模型）。

#### 自检 5

```bash
python3 -c "
import ast, inspect
from src.batch.runner import recipe_upload_and_process, recipe_prompt_only, recipe_textbook

# 检查三个函数的第二个参数名都是 'task'
for fn in [recipe_upload_and_process, recipe_prompt_only, recipe_textbook]:
    sig = inspect.signature(fn)
    params = list(sig.parameters.keys())
    assert params[1] == 'task', f'{fn.__name__} 的第二个参数应该是 task，实际是 {params[1]}'
    print(f'✅ {fn.__name__} 签名 OK')
print('✅ 全部 recipe 签名 OK')
"
```

---

### 步骤 6：改造 JobRunner.run() 方法

**文件**：`src/batch/runner.py`

在 `JobRunner` 类的 `run()` 方法中，需要做 **4 处定点替换**：

#### 6.1 替换待处理任务的计算逻辑

找到：

```python
        # 确定待处理文件
        completed = self.history.completed_files() if resume else set()
        pending_files = [f for f in config.files if f not in completed]

        if not pending_files:
            print("没有待处理的任务。")
            return self.history.summary()
```

替换为：

```python
        # 确定待处理任务
        completed = self.history.completed_files() if resume else set()
        pending_tasks = [
            t for t in config.tasks
            if t.display_name not in completed
        ]

        if not pending_tasks:
            print("没有待处理的任务。")
            return self.history.summary()
```

#### 6.2 替换 slot 缩减逻辑

找到：

```python
        # 如果剩余任务数少于 slot 数，自动缩减避免开多余浏览器
        actual_slots = min(config.slots, len(pending_files))
        if actual_slots < config.slots:
            print(
                f"  ℹ️  剩余 {len(pending_files)} 个任务，自动缩减为 {actual_slots} 个 slot"
            )
```

替换为：

```python
        # 如果剩余任务数少于 slot 数，自动缩减避免开多余浏览器
        actual_slots = min(config.slots, len(pending_tasks))
        if actual_slots < config.slots:
            print(
                f"  ℹ️  剩余 {len(pending_tasks)} 个任务，自动缩减为 {actual_slots} 个 slot"
            )
```

#### 6.3 替换统计信息打印

找到：

```python
        print(f"Files: {len(pending_files)} pending, {len(completed)} completed")
```

替换为：

```python
        print(f"Tasks: {len(pending_tasks)} pending, {len(completed)} completed")
```

#### 6.4 替换入队逻辑

找到：

```python
        # 入队
        for f in pending_files:
            await self._queue.put((f, 0))  # (file_path, attempt) 格式
```

替换为：

```python
        # 入队
        for t in pending_tasks:
            await self._queue.put((t, 0))  # (TaskItem, attempt) 格式
```

#### 自检 6

```bash
python3 -c "
import inspect
from src.batch.runner import JobRunner
source = inspect.getsource(JobRunner.run)
assert 'pending_tasks' in source, 'run() 中应该有 pending_tasks'
assert 'pending_files' not in source, 'run() 中不应该还有 pending_files'
assert 'config.tasks' in source or 'self.config.tasks' in source, 'run() 应该引用 config.tasks'
print('✅ run() 方法改造 OK')
"
```

---

### 步骤 7：改造 JobRunner._worker() 方法

**文件**：`src/batch/runner.py`

`_worker` 是改动最密集的地方。需要做 **6 处定点替换**。

#### 7.1 替换解包逻辑

找到：

```python
            # 统一解包
            if isinstance(item, tuple):
                file_path, attempt = item
            else:
                file_path, attempt = item, 0
```

替换为：

```python
            # 统一解包：item = (TaskItem, attempt)
            if isinstance(item, tuple):
                first, attempt = item
            else:
                first, attempt = item, 0

            # 兼容：如果意外收到字符串（防御性编程，正常不会走到）
            if isinstance(first, TaskItem):
                task = first
            else:
                task = TaskItem(
                    files=[first] if first else [],
                    prompt=self.config.prompt,
                    model=self.config.model,
                    output_dir=self.config.output_dir,
                )
```

#### 7.2 替换 prompt 构造

找到：

```python
            # 构造提示词（{file} 替换为文件名）
            file_name = Path(file_path).name if file_path else ""
            prompt = self.config.prompt.replace("{file}", file_name)
```

替换为：

```python
            # 构造提示词：使用 task 级别的 prompt，{file} 替换为第一个文件名
            file_name = Path(task.primary_file).name if task.primary_file else ""
            prompt = task.prompt.replace("{file}", file_name)
```

#### 7.3 替换日志输出

找到：

```python
            logger.info(
                f"[Slot {slot_id}] Task {task_count}: Processing '{file_name or '(no file)'}' at {task_start:.3f}"
            )
```

替换为：

```python
            logger.info(
                f"[Slot {slot_id}] Task {task_count}: Processing '{task.display_name}' "
                f"(files={task.file_count}) at {task_start:.3f}"
            )
```

#### 7.4 替换 recipe 调用

找到：

```python
                record = await recipe_fn(
                    service, file_path, prompt, self.config, self.history
                )
```

替换为：

```python
                record = await recipe_fn(
                    service, task, prompt, self.config, self.history
                )
```

#### 7.5 替换异常处理中的 record 创建

找到 `_worker` 中 except 块里创建失败 record 的代码：

```python
                # 创建失败记录
                record = TaskRecord(
                    file=file_path,
                    prompt=prompt[:200],
                    model=self.config.model,
                    started_at=datetime.fromtimestamp(task_start).isoformat(),
                    status="failed",
                    error=str(e),
                    duration_sec=round(error_time - task_start, 1),
                    finished_at=datetime.fromtimestamp(error_time).isoformat(),
                    slot_id=slot_id,
                )
```

替换为：

```python
                # 创建失败记录
                record = TaskRecord(
                    file=task.display_name,
                    prompt=prompt[:200],
                    model=task.model or self.config.model,
                    started_at=datetime.fromtimestamp(task_start).isoformat(),
                    status="failed",
                    error=str(e),
                    duration_sec=round(error_time - task_start, 1),
                    finished_at=datetime.fromtimestamp(error_time).isoformat(),
                    slot_id=slot_id,
                )
```

#### 7.6 替换重试入队和状态输出

找到重试放回队列的代码：

```python
                await self._queue.put((file_path, attempt + 1))
```

替换为：

```python
                await self._queue.put((task, attempt + 1))
```

找到打印状态的代码：

```python
            status_icon = "✅" if record.status == "success" else "❌"
            print(
                f"  {status_icon} [Slot {slot_id}] {file_name}: "
                f"{record.status} ({record.duration_sec}s)"
            )
```

替换为：

```python
            status_icon = "✅" if record.status == "success" else "❌"
            print(
                f"  {status_icon} [Slot {slot_id}] {task.display_name}: "
                f"{record.status} ({record.duration_sec}s)"
            )
```

#### 自检 7

```bash
python3 -c "
import inspect
from src.batch.runner import JobRunner
source = inspect.getsource(JobRunner._worker)
# 检查关键替换
assert 'TaskItem' in source, '_worker 中应该引用 TaskItem'
assert 'task.prompt' in source, '_worker 应该使用 task.prompt'
assert 'task.display_name' in source, '_worker 应该使用 task.display_name'
# 确保旧变量不再使用（file_path 可能在日志等地方还有，但不应该作为核心变量）
# 注意：file_name 作为局部变量还会存在（用于 {file} 替换），这是正常的
print('✅ _worker 方法改造 OK')
"
```

---

### 步骤 8：修复 _save_job_config 的序列化问题

**文件**：`src/batch/runner.py`

当 `JobConfig` 包含 `TaskItem` 对象时，`dataclasses.asdict` 会自动递归序列化，但我们需要确保导出干净的 JSON。

找到：

```python
    def _save_job_config(self) -> None:
        """保存 job 配置到输出目录。"""
        import dataclasses

        out_dir = Path(self.config.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        config_dict = dataclasses.asdict(self.config)
        with open(out_dir / "job_config.json", "w", encoding="utf-8") as f:
            json.dump(config_dict, f, ensure_ascii=False, indent=2)
```

替换为：

```python
    def _save_job_config(self) -> None:
        """保存 job 配置到输出目录。"""
        import dataclasses

        out_dir = Path(self.config.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        config_dict = dataclasses.asdict(self.config)
        # defaults 可能含不可序列化的对象，确保安全
        config_dict.setdefault("defaults", {})
        with open(out_dir / "job_config.json", "w", encoding="utf-8") as f:
            json.dump(config_dict, f, ensure_ascii=False, indent=2, default=str)
```

> **变化**：增加 `default=str` 作为 JSON 序列化的兜底，防止意外的非序列化对象导致崩溃。

#### 自检 8

```bash
python3 -c "
from src.batch.runner import JobConfig, JobRunner
import json

config = JobConfig(
    name='test_save',
    output_dir='/tmp/_test_save_config',
)
runner = JobRunner(config)
runner._save_job_config()

with open('/tmp/_test_save_config/job_config.json') as f:
    saved = json.load(f)
assert saved['name'] == 'test_save'
assert 'tasks' in saved
assert 'defaults' in saved

import shutil
shutil.rmtree('/tmp/_test_save_config', ignore_errors=True)
print('✅ _save_job_config 序列化 OK')
"
```

---

### 步骤 9：确保 __main__.py 的 import 兼容

**文件**：`src/batch/__main__.py`

检查现有的 import：

```python
from src.batch.runner import RECIPES, JobConfig, JobRunner
```

这行 **不需要修改**。`TaskItem` 不需要在 `__main__.py` 中被直接引用——它由 `JobConfig.from_file` 内部创建。

但 CLI 的 `cmd_run` 中有一行引用 `args.job`，这里也不需要改——`JobConfig.from_file` 现在已经能同时处理 JSON 和 YAML 文件。

**唯一需要确认的是 `cmd_run` 的 help 文档**。找到：

```python
    p_run.add_argument("job", help="Job JSON 文件路径")
```

替换为：

```python
    p_run.add_argument("job", help="Job 配置文件路径（JSON 或 YAML）")
```

#### 自检 9

```bash
python3 -c "
import src.batch.__main__
print('✅ __main__.py 导入 OK')
"
```

---

## 五、完整语法检查

```bash
python3 -c "import src.batch.runner; print('✅ runner.py OK')"
python3 -c "import src.batch.recipe_helpers; print('✅ recipe_helpers.py OK')"
python3 -c "import src.batch.history; print('✅ history.py OK')"
python3 -c "import src.batch.__main__; print('✅ __main__.py OK')"
```

---

## 六、集成测试

### 6.1 旧格式兼容性测试

```bash
# 用已有的 smoke_test 跑一次（如果有 smoke_test 配置）
# 或创建一个旧格式测试：
cat > /tmp/old_format_test.json << 'EOF'
{
  "name": "old_format_test",
  "prompt": "请只回复两个字：成功",
  "files": ["", ""],
  "slots": 1,
  "pools": [0],
  "output_dir": "/tmp/old_format_test_output",
  "timeout_sec": 60,
  "recipe": "prompt_only"
}
EOF

python3 -m src.batch run /tmp/old_format_test.json
```

### 6.2 新格式 prompt_only 测试

```bash
cat > /tmp/new_prompt_test.yaml << 'EOF'
name: "per-task-prompt-test"
slots: 1
pools: [0]
timeout_sec: 60
recipe: prompt_only

defaults:
  model: "Claude Opus 4.6 Thinking"
  output_dir: /tmp/new_prompt_test_output/

tasks:
  - prompt: "请只回复两个字：任务一"
    output_name: "task1_result"
  - prompt: "请只回复两个字：任务二"
    output_name: "task2_result"
  - prompt: "请只回复两个字：任务三"
    model: "Claude Opus 4.6 Thinking"
    output_name: "task3_result"
EOF

python3 -m src.batch run /tmp/new_prompt_test.yaml
```

跑完后验证：

```bash
ls -la /tmp/new_prompt_test_output/responses/
# 应该看到：task1_result.md  task2_result.md  task3_result.md

cat /tmp/new_prompt_test_output/responses/task1_result.md
cat /tmp/new_prompt_test_output/responses/task2_result.md
cat /tmp/new_prompt_test_output/responses/task3_result.md
```

### 6.3 新格式 upload_and_process 测试（需要真实 PDF）

```bash
cat > /tmp/upload_test.yaml << 'EOF'
name: "upload-test"
slots: 1
pools: [0]
timeout_sec: 120
recipe: upload_and_process

defaults:
  model: "Claude Opus 4.6 Thinking"
  output_dir: /tmp/upload_test_output/

tasks:
  - file: ~/你的某个PDF路径.pdf
    prompt: "用一句话总结这个文档"
    output_name: "单文件摘要"
EOF

python3 -m src.batch run /tmp/upload_test.yaml
cat /tmp/upload_test_output/responses/单文件摘要.md
```

### 6.4 Resume 测试

```bash
# 先跑一次（会成功 2 个任务）
python3 -m src.batch run /tmp/new_prompt_test.yaml

# 再跑一次 resume，应该提示"没有待处理的任务"
python3 -m src.batch resume /tmp/new_prompt_test.yaml
```

---

## 七、不要改的东西

| 文件/模块 | 原因 |
|-----------|------|
| `src/browser/service.py` | 服务层不需要知道 task 概念 |
| `src/browser/recovery.py` | 恢复逻辑和任务无关 |
| `src/browser/actions.py` | 动作层不受影响 |
| `src/mcp_server/server.py` | MCP 协议层不受影响 |
| `src/core/error_classifier.py` | 错误分类和任务无关 |
| `src/browser/page_sentinel.py` | 页面检查和任务无关 |
| `src/batch/engine.py` | SlotPool 和任务无关 |
| `textbook/` 目录下的任何东西 | 旧的 textbook 配置保持原样 |

---

## 八、改动总览速查表

以下是所有改动的精确位置，方便快速定位：

| 步骤 | 文件 | 改动类型 | 搜索定位关键词 |
|------|------|----------|----------------|
| 1.1 | runner.py | 修改 import | `from dataclasses import dataclass` |
| 1.2 | runner.py | 新增类 | `logger = logging.getLogger` 之后 |
| 2.1 | runner.py | 修改类定义 | `class JobConfig:` |
| 2.2 | runner.py | 替换方法 | `def from_file(cls, path` |
| 3 | history.py | 新增方法 | `def save_response(self, file_stem` 之后 |
| 4 | recipe_helpers.py | 替换函数 | `async def setup_session(service, config` |
| 5.1 | runner.py | 替换函数 | `async def recipe_upload_and_process` |
| 5.2 | runner.py | 替换函数 | `async def recipe_prompt_only` |
| 5.3 | runner.py | 修改函数 | `async def recipe_textbook` |
| 6.1 | runner.py | 替换代码段 | `completed = self.history.completed_files()` |
| 6.2 | runner.py | 替换代码段 | `actual_slots = min(config.slots, len(pending_files))` |
| 6.3 | runner.py | 替换一行 | `Files: {len(pending_files)} pending` |
| 6.4 | runner.py | 替换代码段 | `for f in pending_files:` |
| 7.1 | runner.py | 替换代码段 | `file_path, attempt = item` |
| 7.2 | runner.py | 替换代码段 | `file_name = Path(file_path).name` |
| 7.3 | runner.py | 替换一行 | `Processing '{file_name or '(no file)'}'` |
| 7.4 | runner.py | 替换代码段 | `recipe_fn(.*service, file_path, prompt` |
| 7.5 | runner.py | 替换代码段 | `file=file_path,` (在 except 块内) |
| 7.6 | runner.py | 替换两处 | `(file_path, attempt + 1)` 和 `{file_name}:` |
| 8 | runner.py | 替换方法 | `def _save_job_config` |
| 9 | __main__.py | 替换一行 | `help="Job JSON 文件路径"` |

---

## 九、Git 存档

每个步骤做完并验证后：

```bash
git add -A && git commit -m "feat(batch): per-task config - 步骤N完成"
```

全部做完后打一个总的 tag：

```bash
git add -A && git commit -m "feat(batch): 批量任务系统支持 per-task 配置

- 新增 TaskItem 数据类，每个任务独立 prompt/model/output_dir/output_name
- JobConfig.from_file 支持 YAML 格式和 tasks 列表
- 三个 recipe 函数接受 TaskItem 参数，支持多文件上传
- setup_session 支持 per-task model 选择
- History.save_response_to 支持保存到任意目录
- 完全向后兼容旧 JSON 格式"
```

---

## 十、架构决策记录（供执行者参考，不需要你做判断）

1. **为什么旧格式也转换为 tasks 列表？** 让 `_worker` 只处理一种数据结构，减少分支逻辑。

2. **为什么新增 `save_response_to` 而不是改 `save_response`？** `save_response` 被 `recipe_textbook` 使用，它依赖 `self._dir`。新增方法不影响旧逻辑。

3. **为什么 `recipe_textbook` 只做最小改动？** 教材生成有自己的 `_meta.json` 管理多轮会话，不需要 per-task 功能。只改签名保持接口统一。

4. **为什么 `download_all` 的保存路径没有改到 `task_output_dir`？** `download_all` 内部写到 `browser_downloads_dir`，这是 service 层的行为。我们不改 service 层。已下载的文件名记录在 `record.downloaded_files` 中，用户可以手动移动或后续版本增加自动移动。回复文本始终保存到 `task_output_dir/responses/`。

5. **为什么 `{file}` 占位符只替换第一个文件名？** 多文件场景下，prompt 通常是完整描述（如"对比这两篇论文"），不需要 `{file}` 占位符。单文件场景下替换第一个文件名和旧行为一致。
