# AI-4 执行方案：批量任务系统升级（v3 融合版）

> **角色**：你是执行者（AI-4），负责实现以下功能。方案由架构师设计，你按方案执行。
>
> **模型约束**：你使用的是便宜模型，不需要做架构决策。方案已经做好了所有设计，你只需要读代码、改代码、跑验证。
>
> **工作方式**：先 Plan 模式给用户看你打算做什么，确认后再 Act。每个步骤做完跑自检命令。
>
> **分阶段执行**：本方案分三个阶段。每个阶段做完必须全量自检通过、commit 存档后再开始下一阶段。不要跨阶段同时改。

---

## 〇、全局概览

| 阶段 | 内容 | 步骤 | 风险 |
|------|------|------|------|
| 阶段一 | per-task 配置（TaskItem + 新格式解析 + recipe 改造） | 步骤 1–9 | 中 |
| 阶段二 | 会话复用（session 生命周期管理 + skip_setup） | 步骤 10–14 | 中 |
| 阶段三 | 轮内多任务（tasks_per_turn，在 from_file 阶段预合并） | 步骤 15–17 | 低 |

**改动范围总表**：

| 文件 | 阶段一 | 阶段二 | 阶段三 |
|------|--------|--------|--------|
| `src/batch/runner.py` | TaskItem + JobConfig + recipe × 3 + _worker + run() | _worker 会话管理 + recipe skip_setup | from_file 预合并 |
| `src/batch/recipe_helpers.py` | setup_session 加 model 参数 | 无 | 无 |
| `src/batch/history.py` | 新增 save_response_to | 无 | 无 |
| `src/batch/__main__.py` | help 文案一行 | 无 | 无 |
| `src/browser/service.py` | **不改** | **不改** | **不改** |
| `src/mcp_server/server.py` | **不改** | **不改** | **不改** |

---

## 一、目标 YAML 格式（最终版，三阶段全部完成后支持）

```yaml
name: "膜材料文献数据提取"
slots: 2
pools: [0, 1]
timeout_sec: 300
recipe: upload_and_process

defaults:
  model: "Claude Opus 4.6 Thinking"
  prompt: |
    请从这篇论文中提取以下信息，以markdown表格输出：
    - 膜材料名称和类型
    - 制备方法
    - 性能参数
  output_dir: ~/文献提取结果/

  # ── 阶段二新增：会话控制 ──
  turns_per_session: 10        # 每个会话最多几轮（默认10）
  max_uploads_per_session: 20  # 每个会话最多上传几个附件（默认20）

  # ── 阶段三新增：轮内多任务 ──
  tasks_per_turn: 1            # 每轮合并几个任务（默认1=不合并）

tasks:
  # 最简形式
  - file: ~/papers/paper1.pdf
  - file: ~/papers/paper2.pdf

  # 覆盖 prompt
  - file: ~/papers/review.pdf
    prompt: "总结这篇综述的核心观点"

  # 覆盖 model（阶段二：会自动触发新建会话）
  - file: ~/papers/chinese.pdf
    model: "GPT-4o"

  # 自定义输出文件名
  - file: ~/papers/paper3.pdf
    output_name: "纳滤膜_性能数据"

  # 覆盖 output_dir
  - file: ~/papers/special.pdf
    output_dir: ~/文献提取结果/特殊/

  # 多文件上传（手动合并：一个 task 包含多个文件）
  - files:
      - ~/papers/method_a.pdf
      - ~/papers/method_b.pdf
    prompt: "对比这两篇论文的实验方法，列出异同"
    output_name: "方法对比_AB"

  # 纯文本任务
  - prompt: "列出常见的纳滤膜材料及其典型性能参数"
    output_name: "纳滤膜材料总表"
```

### 旧格式（完全向后兼容）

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

# ═══════════════════════════════════════════
# 阶段一：per-task 配置
# ═══════════════════════════════════════════

> **前置条件**：无。从当前代码直接开始。
> **完成标志**：步骤 9 自检全过 → `git commit`。

---

## 步骤 1：在 runner.py 中新增 TaskItem 数据类

**文件**：`src/batch/runner.py`

### 1.1 修改 import 区域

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

### 1.2 新增 TaskItem 类

在 `logger = logging.getLogger(__name__)` 这行之后、`@dataclass` `class JobConfig:` 之前，插入：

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

### 自检 1

```bash
python3 -c "
from src.batch.runner import TaskItem
t1 = TaskItem(files=['a.pdf', 'b.pdf'], prompt='test', output_name='对比')
assert t1.display_name == '对比'
assert t1.primary_file == 'a.pdf'
assert t1.file_count == 2

t2 = TaskItem(files=['~/papers/paper1.pdf'], prompt='hello')
assert t2.display_name == 'paper1'

t3 = TaskItem(prompt='纯文本任务')
assert t3.primary_file == ''
assert t3.file_count == 0
assert t3.display_name.startswith('prompt_')
print('✅ 步骤1 TaskItem OK')
"
```

---

## 步骤 2：改造 JobConfig

**文件**：`src/batch/runner.py`

### 2.1 在 JobConfig 中新增字段

找到当前 `JobConfig` 类的字段定义部分（从 `name: str = "untitled"` 到 `recipe: str = "upload_and_process"`），将整个类定义替换为：

```python
@dataclass
class JobConfig:
    """Job 配置。"""

    name: str = "untitled"
    model: str = ""
    prompt: str = ""
    files: list[str] = None
    slots: int = 1
    pools: list[int] = None
    output_dir: str = ""
    timeout_sec: int = 300
    recipe: str = "upload_and_process"
    # ── 阶段一新增 ──
    tasks: List[TaskItem] = field(default_factory=list)
    defaults: dict = field(default_factory=dict)
    # ── 阶段二新增（先占位，使用默认值，阶段二再实际使用） ──
    turns_per_session: int = 10
    max_uploads_per_session: int = 20
    # ── 阶段三新增（先占位） ──
    tasks_per_turn: int = 1
```

> **为什么现在就加阶段二/三的字段？** 因为 `from_file` 和 `_save_job_config` 都用 `dataclasses.asdict`，如果阶段二再加字段会改动 `from_file` 的解析逻辑两次。现在一次性加好字段并赋默认值，阶段一不使用它们，阶段二/三再启用解析和使用逻辑。

### 2.2 完全替换 from_file 方法

找到现有的 `from_file` 方法（从 `@classmethod` 到 `return config`），**整体替换**为：

```python
    @classmethod
    def from_file(cls, path: str) -> "JobConfig":
        """从 JSON 或 YAML 文件加载配置。支持新格式（tasks）和旧格式（files）。"""
        with open(path, encoding="utf-8") as f:
            content = f.read()

        # 根据扩展名判断格式
        if path.endswith((".yaml", ".yml")):
            try:
                import yaml
            except ImportError:
                raise ImportError("YAML 配置需要 pyyaml：pip install pyyaml")
            data = yaml.safe_load(content)
        else:
            data = json.loads(content)

        config = cls()

        # ── 解析基础字段（两种格式通用） ──
        for key in ("name", "model", "prompt", "files", "slots",
                     "pools", "output_dir", "timeout_sec", "recipe"):
            if key in data:
                setattr(config, key, data[key])

        # ── 默认值处理 ──
        if config.files is None:
            config.files = []
        if config.pools is None:
            config.pools = list(range(config.slots))
        if not config.output_dir:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            config.output_dir = f"batch_output/{config.name}_{timestamp}"
        config.output_dir = os.path.expanduser(config.output_dir)

        # ── 解析 defaults ──
        defaults = data.get("defaults", {})
        config.defaults = defaults

        # ── 解析会话/轮次控制参数（阶段二/三使用，先解析好） ──
        config.turns_per_session = int(
            defaults.get("turns_per_session",
                         data.get("turns_per_session", 10))
        )
        config.max_uploads_per_session = int(
            defaults.get("max_uploads_per_session",
                         data.get("max_uploads_per_session", 20))
        )
        config.tasks_per_turn = int(
            defaults.get("tasks_per_turn",
                         data.get("tasks_per_turn", 1))
        )

        # ── 解析 tasks 模式（新格式） ──
        raw_tasks = data.get("tasks")

        if raw_tasks:
            # 确定各字段的默认值来源（defaults > config 顶层）
            default_prompt = defaults.get("prompt", config.prompt)
            default_model = defaults.get("model", config.model)
            default_output_dir = os.path.expanduser(
                defaults.get("output_dir", config.output_dir)
            )

            # 用 defaults 回填 config 顶层
            if not config.model and defaults.get("model"):
                config.model = defaults["model"]
            if not config.prompt and defaults.get("prompt"):
                config.prompt = defaults["prompt"]
            if defaults.get("output_dir"):
                config.output_dir = os.path.expanduser(defaults["output_dir"])

            tasks = []
            for t in raw_tasks:
                if isinstance(t, str):
                    tasks.append(TaskItem(
                        files=[os.path.expanduser(t)] if t else [],
                        prompt=default_prompt,
                        model=default_model,
                        output_dir=default_output_dir,
                    ))
                elif isinstance(t, dict):
                    files = []
                    if "file" in t:
                        files = [t["file"]]
                    elif "files" in t:
                        files = list(t["files"])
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
            # 旧格式：全局 files + prompt → 统一转换为 tasks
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

### 自检 2

```bash
# 测试旧格式兼容性
python3 -c "
from src.batch.runner import JobConfig
import json, tempfile, os

old = {'name':'test','prompt':'hello {file}','files':['a.md','b.md'],'slots':1,'pools':[0],
       'output_dir':'/tmp/test','timeout_sec':60,'recipe':'prompt_only'}
p = os.path.join(tempfile.gettempdir(), 'old_test.json')
with open(p,'w') as f: json.dump(old, f)
c = JobConfig.from_file(p)
assert len(c.tasks) == 2
assert c.tasks[0].prompt == 'hello {file}'
assert c.tasks[0].primary_file == 'a.md'
assert c.turns_per_session == 10  # 默认值
assert c.max_uploads_per_session == 20  # 默认值
assert c.tasks_per_turn == 1  # 默认值
os.remove(p)
print('✅ 旧格式兼容 OK')
"

# 测试新格式
python3 -c "
from src.batch.runner import JobConfig
import tempfile, os
try:
    import yaml
except ImportError:
    import subprocess; subprocess.run(['pip', 'install', 'pyyaml', '-q'])
    import yaml

new = {
    'name': 'test', 'slots': 1, 'pools': [0], 'timeout_sec': 60,
    'recipe': 'upload_and_process',
    'defaults': {
        'model': 'Claude Opus 4.6',
        'prompt': '默认提示词',
        'output_dir': '/tmp/default_out',
        'turns_per_session': 5,
        'max_uploads_per_session': 15,
        'tasks_per_turn': 3,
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
assert len(c.tasks) == 4
assert c.tasks[0].prompt == '默认提示词'
assert c.tasks[0].model == 'Claude Opus 4.6'
assert c.tasks[1].output_name == '论文2结果'
assert len(c.tasks[2].files) == 2
assert c.tasks[3].files == []
assert c.turns_per_session == 5
assert c.max_uploads_per_session == 15
assert c.tasks_per_turn == 3
os.remove(p)
print('✅ 新格式解析 OK（含会话参数）')
"
```

---

## 步骤 3：在 history.py 中新增 save_response_to 方法

**文件**：`src/batch/history.py`

在 `History` 类中现有的 `save_response` 方法之后，新增：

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

### 自检 3

```bash
python3 -c "
from src.batch.history import History
import shutil
h = History('/tmp/_test_history')
path = h.save_response_to('/tmp/_test_custom_dir', '测试文件', '这是回复内容')
import os
assert os.path.exists(path)
assert path == '/tmp/_test_custom_dir/responses/测试文件.md'
with open(path) as f: assert f.read() == '这是回复内容'
shutil.rmtree('/tmp/_test_history', ignore_errors=True)
shutil.rmtree('/tmp/_test_custom_dir', ignore_errors=True)
print('✅ 步骤3 save_response_to OK')
"
```

---

## 步骤 4：改造 recipe_helpers.py 的 setup_session

**文件**：`src/batch/recipe_helpers.py`

找到现有的 `setup_session` 函数，**整体替换**为：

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

### 自检 4

```bash
python3 -c "
import inspect
from src.batch.recipe_helpers import setup_session
sig = inspect.signature(setup_session)
assert 'model' in sig.parameters
print('✅ 步骤4 setup_session OK')
"
```

---

## 步骤 5：改造三个 recipe 函数

**文件**：`src/batch/runner.py`

### 5.1 recipe_upload_and_process — 完全替换

找到现有的 `async def recipe_upload_and_process(service, file_path, prompt, config, history):` 函数（从函数定义到最后一个 `return record`），**整体替换**为：

```python
async def recipe_upload_and_process(service, task, prompt, config, history, *, skip_setup=False):
    """Recipe：上传文件 + 发送提示词 + 等待回复 + 检测下载/保存回复。

    Args:
        task: TaskItem 对象
        prompt: 已经过占位符替换的最终提示词
        skip_setup: 若 True 则跳过 new_chat + select_model（由 _worker 管理会话时使用）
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
        # 1. 建立会话 — skip_setup=True 时由 _worker 已建好
        if not skip_setup:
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

            for up_attempt in range(max_retries):
                upload_start = time.time()
                logger.info(
                    f"[Slot {slot_id}] File upload attempt {up_attempt + 1}/{max_retries} "
                    f"at {upload_start:.3f}: {file_path}"
                )

                try:
                    upload_result = await service.upload_file(file_path)
                    upload_end = time.time()

                    logger.info(
                        f"[Slot {slot_id}] Upload attempt {up_attempt + 1} completed "
                        f"at {upload_end:.3f}, duration: {upload_end - upload_start:.2f}s, "
                        f"success: {upload_result.success}"
                    )

                    if upload_result.success:
                        upload_success = True
                        await asyncio.sleep(2)
                        logger.info(f"[Slot {slot_id}] File upload verified successfully")
                        break
                    else:
                        logger.warning(
                            f"[Slot {slot_id}] Upload attempt {up_attempt + 1} failed: "
                            f"{upload_result.message}"
                        )
                        if any(
                            kw in upload_result.message.lower()
                            for kw in ["timeout", "failed", "not found", "element"]
                        ):
                            wait_time = (up_attempt + 1) * 5
                            await asyncio.sleep(wait_time)
                        else:
                            await asyncio.sleep(2)

                except Exception as e:
                    logger.error(
                        f"[Slot {slot_id}] Upload attempt {up_attempt + 1} exception: {e}"
                    )
                    await asyncio.sleep(3)

            if not upload_success:
                record.status = "failed"
                error_msg = (
                    upload_result.message if upload_result
                    else "All upload attempts failed"
                )
                record.error = f"upload_file: {error_msg} ({file_path})"
                logger.warning(
                    f"[Slot {slot_id}] File upload failed after {max_retries} attempts"
                )
                return record

            logger.info(f"[Slot {slot_id}] File upload successful")
            await asyncio.sleep(2)

        # 3. 发送提示词（带限流重试）
        result = await resilient_send(service, prompt, slot_id=slot_id)
        if not result.success:
            record.status = "failed"
            record.error = f"send_message failed: {result.message}"
            return record

        # 4. 等待回复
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
            return record

        response_text = response.text or ""
        record.response_length = len(response_text)
        record.response_preview = response_text[:300]

        # 5. 保存回复文本到 task 级别的 output_dir
        history.save_response_to(task_output_dir, save_name, response_text)

        # 6. 检查并下载生成的文件
        try:
            downloads = await service.check_downloads()
            if downloads.success and downloads.downloads:
                logger.info(
                    f"[Slot {slot_id}] Found {len(downloads.downloads)} downloadable files"
                )
                dl_result = await service.download_all()
                if dl_result.success:
                    record.downloaded_files = [d.file_name for d in downloads.downloads]
                    logger.info(
                        f"[Slot {slot_id}] Downloaded {len(record.downloaded_files)} files"
                    )
                else:
                    logger.warning(f"[Slot {slot_id}] download_all failed: {dl_result.message}")
        except Exception as e:
            logger.warning(f"[Slot {slot_id}] Download check failed: {e}")

        record.status = "success"

    except Exception as e:
        record.status = "failed"
        record.error = str(e)
        logger.error(f"[Slot {slot_id}] Task exception: {e}")

    task_end = time.time()
    record.duration_sec = round(task_end - task_start, 1)
    record.finished_at = datetime.now().isoformat()
    logger.info(f"[Slot {slot_id}] Recipe finished: {record.status} in {record.duration_sec}s")
    return record
```

### 5.2 recipe_prompt_only — 完全替换

找到现有的 `async def recipe_prompt_only(service, file_path, prompt, config, history):` 函数，**整体替换**为：

```python
async def recipe_prompt_only(service, task, prompt, config, history, *, skip_setup=False):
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
        # 1. 建立会话 — skip_setup=True 时由 _worker 已建好
        if not skip_setup:
            ok, err = await setup_session(service, config, model=task_model)
            if not ok:
                record.status = "failed"
                record.error = err
                return record

        # 2. 发送提示词
        result = await resilient_send(service, prompt)
        if not result.success:
            record.status = "failed"
            record.error = f"send_message failed: {result.message}"
            return record

        # 3. 等待回复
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
        history.save_response_to(task_output_dir, save_name, response_text)

    except Exception as e:
        record.status = "failed"
        record.error = str(e)

    record.duration_sec = round(time.time() - task_start, 1)
    record.finished_at = datetime.now().isoformat()
    return record
```

### 5.3 recipe_textbook — 最小改动

**只做两处替换**（函数内部其他代码完全不改）：

**替换 1** — 函数签名：

```python
# 旧的：
async def recipe_textbook(service, file_path, prompt, config, history):
# 替换为：
async def recipe_textbook(service, task, prompt, config, history):
```

**替换 2** — 在 docstring 之后、函数体最开头插入一行：

```python
    file_path = task.primary_file  # 兼容：从 TaskItem 提取，下面旧逻辑不变
```

> **不改其他任何代码。** `recipe_textbook` 不需要 `skip_setup`（它有自己的会话管理）。

### 自检 5

```bash
python3 -c "
import inspect
from src.batch.runner import recipe_upload_and_process, recipe_prompt_only, recipe_textbook

for fn in [recipe_upload_and_process, recipe_prompt_only, recipe_textbook]:
    sig = inspect.signature(fn)
    params = list(sig.parameters.keys())
    assert params[1] == 'task', f'{fn.__name__} 第二个参数应为 task，实际是 {params[1]}'

# 检查 skip_setup
for fn in [recipe_upload_and_process, recipe_prompt_only]:
    sig = inspect.signature(fn)
    assert 'skip_setup' in sig.parameters, f'{fn.__name__} 缺少 skip_setup'

# recipe_textbook 不应有 skip_setup
sig = inspect.signature(recipe_textbook)
assert 'skip_setup' not in sig.parameters, 'recipe_textbook 不应有 skip_setup'

print('✅ 步骤5 全部 recipe 签名 OK')
"
```

---

## 步骤 6：改造 JobRunner.run() 方法

**文件**：`src/batch/runner.py`

做 **4 处定点替换**：

### 6.1 替换待处理任务计算

找到：

```python
        completed = self.history.completed_files() if resume else set()
        pending_files = [f for f in config.files if f not in completed]

        if not pending_files:
            print("没有待处理的任务。")
            return self.history.summary()
```

替换为：

```python
        completed = self.history.completed_files() if resume else set()
        pending_tasks = [
            t for t in config.tasks
            if t.display_name not in completed
        ]

        if not pending_tasks:
            print("没有待处理的任务。")
            return self.history.summary()
```

### 6.2 替换 slot 缩减

找到：

```python
        actual_slots = min(config.slots, len(pending_files))
        if actual_slots < config.slots:
            print(
                f"  ℹ️  剩余 {len(pending_files)} 个任务，自动缩减为 {actual_slots} 个 slot"
            )
```

替换为：

```python
        actual_slots = min(config.slots, len(pending_tasks))
        if actual_slots < config.slots:
            print(
                f"  ℹ️  剩余 {len(pending_tasks)} 个任务，自动缩减为 {actual_slots} 个 slot"
            )
```

### 6.3 替换统计信息

找到：

```python
        print(f"Files: {len(pending_files)} pending, {len(completed)} completed")
```

替换为：

```python
        print(f"Tasks: {len(pending_tasks)} pending, {len(completed)} completed")
```

### 6.4 替换入队

找到：

```python
        for f in pending_files:
            await self._queue.put((f, 0))  # (file_path, attempt) 格式
```

替换为：

```python
        for t in pending_tasks:
            await self._queue.put((t, 0))  # (TaskItem, attempt) 格式
```

### 自检 6

```bash
python3 -c "
import inspect
from src.batch.runner import JobRunner
source = inspect.getsource(JobRunner.run)
assert 'pending_tasks' in source
assert 'pending_files' not in source
print('✅ 步骤6 run() OK')
"
```

---

## 步骤 7：改造 JobRunner._worker() 方法

**文件**：`src/batch/runner.py`

做 **6 处定点替换**：

### 7.1 替换解包逻辑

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

            # 兼容：如果意外收到字符串（防御性编程）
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

### 7.2 替换 prompt 构造

找到：

```python
            # 构造提示词（{file} 替换为文件名）
            file_name = Path(file_path).name if file_path else ""
            prompt = self.config.prompt.replace("{file}", file_name)
```

替换为：

```python
            # 构造提示词：使用 task 级别的 prompt
            file_name = Path(task.primary_file).name if task.primary_file else ""
            prompt = task.prompt.replace("{file}", file_name)
```

### 7.3 替换日志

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

### 7.4 替换 recipe 调用

找到：

```python
                record = await recipe_fn(
                    service, file_path, prompt, self.config, self.history
                )
```

替换为：

```python
                # textbook 有自己的会话管理，不传 skip_setup
                if recipe_fn == recipe_textbook:
                    record = await recipe_fn(
                        service, task, prompt, self.config, self.history
                    )
                else:
                    record = await recipe_fn(
                        service, task, prompt, self.config, self.history,
                        skip_setup=False,  # 阶段一：每个任务都新建会话
                    )
```

> **注意**：阶段一先写 `skip_setup=False`，阶段二会改为由会话管理逻辑控制。

### 7.5 替换异常 record 创建

找到 except 块里的：

```python
                record = TaskRecord(
                    file=file_path,
                    prompt=prompt[:200],
                    model=self.config.model,
```

替换为：

```python
                record = TaskRecord(
                    file=task.display_name,
                    prompt=prompt[:200],
                    model=task.model or self.config.model,
```

### 7.6 替换重试入队和状态输出

找到：

```python
                await self._queue.put((file_path, attempt + 1))
```

替换为：

```python
                await self._queue.put((task, attempt + 1))
```

找到：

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

### 自检 7

```bash
python3 -c "
import inspect
from src.batch.runner import JobRunner
source = inspect.getsource(JobRunner._worker)
assert 'TaskItem' in source
assert 'task.prompt' in source
assert 'task.display_name' in source
assert 'skip_setup' in source
print('✅ 步骤7 _worker OK')
"
```

---

## 步骤 8：修复 _save_job_config 序列化

**文件**：`src/batch/runner.py`

找到 `_save_job_config` 方法中的：

```python
        config_dict = dataclasses.asdict(self.config)
        with open(out_dir / "job_config.json", "w", encoding="utf-8") as f:
            json.dump(config_dict, f, ensure_ascii=False, indent=2)
```

替换为：

```python
        config_dict = dataclasses.asdict(self.config)
        config_dict.setdefault("defaults", {})
        with open(out_dir / "job_config.json", "w", encoding="utf-8") as f:
            json.dump(config_dict, f, ensure_ascii=False, indent=2, default=str)
```

### 自检 8

```bash
python3 -c "
from src.batch.runner import JobConfig, JobRunner
import json, shutil
config = JobConfig(name='test_save', output_dir='/tmp/_test_save_cfg')
runner = JobRunner(config)
runner._save_job_config()
with open('/tmp/_test_save_cfg/job_config.json') as f:
    saved = json.load(f)
assert 'tasks' in saved
assert 'defaults' in saved
assert 'turns_per_session' in saved
shutil.rmtree('/tmp/_test_save_cfg', ignore_errors=True)
print('✅ 步骤8 _save_job_config OK')
"
```

---

## 步骤 9：__main__.py 微调 + 全量自检

**文件**：`src/batch/__main__.py`

找到：

```python
    p_run.add_argument("job", help="Job JSON 文件路径")
```

替换为：

```python
    p_run.add_argument("job", help="Job 配置文件路径（JSON 或 YAML）")
```

### 全量自检

```bash
python3 -c "import src.batch.runner; print('✅ runner.py OK')"
python3 -c "import src.batch.recipe_helpers; print('✅ recipe_helpers.py OK')"
python3 -c "import src.batch.history; print('✅ history.py OK')"
python3 -c "import src.batch.__main__; print('✅ __main__.py OK')"
```

### 阶段一 Git 存档

```bash
git add -A && git commit -m "feat(batch): 阶段一完成 - per-task 配置

- 新增 TaskItem 数据类（files/prompt/model/output_dir/output_name）
- JobConfig.from_file 支持 YAML + tasks 列表，向后兼容旧 JSON
- 三个 recipe 函数接受 TaskItem + skip_setup 参数
- setup_session 支持 per-task model
- History.save_response_to 支持保存到任意目录
- _worker 和 run() 全面适配 TaskItem"
```

---

# ═══════════════════════════════════════════
# 阶段二：会话复用
# ═══════════════════════════════════════════

> **前置条件**：阶段一全部自检通过，已 commit。
> **完成标志**：步骤 14 自检全过 → `git commit`。
>
> **本阶段目标**：同 model 的连续任务复用同一个会话，直到轮次或附件数到达上限才新建。

---

## 步骤 10：在 _worker 的 while 循环前添加会话状态变量

**文件**：`src/batch/runner.py`

在 `_worker` 方法中，找到 `while True:` 循环之前的这一行：

```python
        last_task_end = 0.0
```

在它**之后**追加（不删除原行）：

```python
        # ── 会话生命周期状态 ──
        session_uploads = 0       # 当前会话已上传的附件数
        session_turns = 0         # 当前会话已执行的轮数
        session_model = None      # 当前会话选择的模型
        session_active = False    # 是否有活跃会话
```

### 自检 10

```bash
python3 -c "
import inspect
from src.batch.runner import JobRunner
source = inspect.getsource(JobRunner._worker)
assert 'session_uploads = 0' in source
assert 'session_active = False' in source
print('✅ 步骤10 会话状态变量 OK')
"
```

---

## 步骤 11：在 _worker 中插入会话管理逻辑

**文件**：`src/batch/runner.py`

在 _worker 的 while 循环内，找到步骤 7.2 写的 prompt 构造代码：

```python
            # 构造提示词：使用 task 级别的 prompt
            file_name = Path(task.primary_file).name if task.primary_file else ""
            prompt = task.prompt.replace("{file}", file_name)
```

在这段代码**之前**插入以下会话管理代码：

```python
            # ── 会话生命周期管理 ──
            task_model = task.model or self.config.model
            turn_file_count = task.file_count

            need_new_session = (
                not session_active
                or session_turns >= self.config.turns_per_session
                or (turn_file_count > 0
                    and session_uploads + turn_file_count > self.config.max_uploads_per_session)
                or (task_model and task_model != session_model)
            )

            if need_new_session:
                if session_active:
                    logger.info(
                        f"[Slot {slot_id}] 会话已满 "
                        f"(turns={session_turns}/{self.config.turns_per_session}, "
                        f"uploads={session_uploads}/{self.config.max_uploads_per_session})，"
                        f"创建新会话"
                    )
                ok, err = await setup_session(
                    service, self.config, slot_id=slot_id, model=task_model
                )
                if not ok:
                    logger.warning(f"[Slot {slot_id}] setup_session failed: {err}")
                    if attempt < MAX_TASK_RETRIES:
                        await asyncio.sleep(30)
                        await self._queue.put((task, attempt + 1))
                        last_task_end = time.time()
                        continue
                    else:
                        record = TaskRecord(
                            file=task.display_name, prompt="",
                            model=task_model,
                            started_at=datetime.now().isoformat(),
                            status="failed", error=f"setup_session: {err}",
                            finished_at=datetime.now().isoformat(),
                            slot_id=slot_id,
                        )
                        self.history.append(record)
                        last_task_end = time.time()
                        continue

                session_uploads = 0
                session_turns = 0
                session_model = task_model
                session_active = True
                logger.info(f"[Slot {slot_id}] 新会话已建立, model={session_model}")
```

### 自检 11

```bash
python3 -c "
import inspect
from src.batch.runner import JobRunner
source = inspect.getsource(JobRunner._worker)
assert 'need_new_session' in source
assert 'session_turns >= self.config.turns_per_session' in source
assert 'session_uploads + turn_file_count' in source
assert 'session_active = True' in source
print('✅ 步骤11 会话管理逻辑 OK')
"
```

---

## 步骤 12：修改 recipe 调用为 skip_setup=session_active

**文件**：`src/batch/runner.py`

找到步骤 7.4 写的 recipe 调用代码：

```python
                # textbook 有自己的会话管理，不传 skip_setup
                if recipe_fn == recipe_textbook:
                    record = await recipe_fn(
                        service, task, prompt, self.config, self.history
                    )
                else:
                    record = await recipe_fn(
                        service, task, prompt, self.config, self.history,
                        skip_setup=False,  # 阶段一：每个任务都新建会话
                    )
```

将 `skip_setup=False` 改为 `skip_setup=session_active`：

```python
                # textbook 有自己的会话管理，不传 skip_setup
                if recipe_fn == recipe_textbook:
                    record = await recipe_fn(
                        service, task, prompt, self.config, self.history
                    )
                else:
                    record = await recipe_fn(
                        service, task, prompt, self.config, self.history,
                        skip_setup=session_active,
                    )
```

> **逻辑**：如果 `session_active=True`，说明步骤 11 的代码已经建好了会话（或复用了已有会话），recipe 应跳过 setup。如果 `session_active=False`（理论上不应该走到这里，因为步骤 11 会把它设为 True），recipe 会自己建会话作为兜底。

### 自检 12

```bash
python3 -c "
import inspect
from src.batch.runner import JobRunner
source = inspect.getsource(JobRunner._worker)
assert 'skip_setup=session_active' in source
assert 'skip_setup=False' not in source
print('✅ 步骤12 skip_setup OK')
"
```

---

## 步骤 13：在 recipe 执行后更新会话计数器

**文件**：`src/batch/runner.py`

在 _worker 中，找到 recipe 调用之后、失败重试判断之前的位置。具体找到这行：

```python
                record.slot_id = slot_id
```

在它**之后**追加：

```python
                # ── 更新会话计数器 ──
                if record.status == "success":
                    session_uploads += task.file_count
                    session_turns += 1
                elif record.status == "failed":
                    # 失败后会话可能不可靠，下次任务强制新建
                    session_active = False
```

同样，在失败重试的 `continue` 之前也需要重置。找到重试入队的代码：

```python
                await self._queue.put((task, attempt + 1))
                last_task_end = time.time()
                continue
```

在 `await self._queue.put` 之前追加一行：

```python
                session_active = False  # 失败后下次强制新建会话
                await self._queue.put((task, attempt + 1))
```

### 自检 13

```bash
python3 -c "
import inspect
from src.batch.runner import JobRunner
source = inspect.getsource(JobRunner._worker)
assert 'session_uploads += task.file_count' in source
assert 'session_turns += 1' in source
count = source.count('session_active = False')
assert count >= 2, f'session_active = False 应至少出现 2 次（初始化 + 失败重置），实际 {count} 次'
print('✅ 步骤13 会话计数器 OK')
"
```

---

## 步骤 14：阶段二全量自检 + 存档

### 语法检查

```bash
python3 -c "import src.batch.runner; print('✅ runner.py OK')"
python3 -c "import src.batch.recipe_helpers; print('✅ recipe_helpers.py OK')"
python3 -c "import src.batch.history; print('✅ history.py OK')"
python3 -c "import src.batch.__main__; print('✅ __main__.py OK')"
```

### 会话复用集成测试

```bash
cat > /tmp/session_reuse_test.yaml << 'EOF'
name: "session-reuse-test"
slots: 1
pools: [0]
timeout_sec: 60
recipe: prompt_only

defaults:
  model: "Claude Opus 4.6 Thinking"
  output_dir: /tmp/session_reuse_output/
  turns_per_session: 3

tasks:
  - prompt: "只回复：任务1"
    output_name: "t1"
  - prompt: "只回复：任务2"
    output_name: "t2"
  - prompt: "只回复：任务3"
    output_name: "t3"
  - prompt: "只回复：任务4"
    output_name: "t4"
  - prompt: "只回复：任务5"
    output_name: "t5"
EOF

python3 -m src.batch run /tmp/session_reuse_test.yaml
```

**观察日志**：

- 任务 1：应看到 `新会话已建立, model=Claude Opus 4.6 Thinking`
- 任务 2、3：不应看到 `新会话已建立`（复用了会话）
- 任务 4：应看到 `会话已满 (turns=3/3, uploads=...)，创建新会话` 然后 `新会话已建立`
- 任务 5：不应看到 `新会话已建立`

```bash
ls /tmp/session_reuse_output/responses/
# 应有 t1.md t2.md t3.md t4.md t5.md
```

### Model 切换测试

```bash
cat > /tmp/model_switch_test.yaml << 'EOF'
name: "model-switch-test"
slots: 1
pools: [0]
timeout_sec: 60
recipe: prompt_only

defaults:
  model: "Claude Opus 4.6 Thinking"
  output_dir: /tmp/model_switch_output/
  turns_per_session: 10

tasks:
  - prompt: "只回复：model-A-task1"
    output_name: "a1"
  - prompt: "只回复：model-A-task2"
    output_name: "a2"
  - prompt: "只回复：model-B-task1"
    model: "GPT-4o"
    output_name: "b1"
  - prompt: "只回复：model-A-task3"
    output_name: "a3"
EOF

python3 -m src.batch run /tmp/model_switch_test.yaml
```

**观察日志**：

- a1：新建会话（model=Claude Opus 4.6 Thinking）
- a2：复用会话
- b1：model 切换 → 新建会话（model=GPT-4o）
- a3：model 切换回 → 新建会话（model=Claude Opus 4.6 Thinking）

### 旧格式不受影响

```bash
cat > /tmp/old_format_check.json << 'EOF'
{
  "name": "old_format_check",
  "prompt": "请只回复：成功",
  "files": [""],
  "slots": 1,
  "pools": [0],
  "output_dir": "/tmp/old_format_check_output",
  "timeout_sec": 60,
  "recipe": "prompt_only"
}
EOF

python3 -m src.batch run /tmp/old_format_check.json
```

### 阶段二 Git 存档

```bash
git add -A && git commit -m "feat(batch): 阶段二完成 - 会话复用

- _worker 增加会话生命周期管理（session_uploads/turns/model/active）
- 同 model 连续任务复用会话，轮次或附件数满时自动新建
- model 切换自动触发新会话
- recipe 执行时通过 skip_setup=session_active 跳过重复建会话
- 失败后自动标记 session_active=False 强制下次新建
- 新增 turns_per_session / max_uploads_per_session 配置项"
```

---

# ═══════════════════════════════════════════
# 阶段三：轮内多任务（tasks_per_turn）
# ═══════════════════════════════════════════

> **前置条件**：阶段二全部自检通过，已 commit。
> **完成标志**：步骤 17 自检全过 → `git commit`。
>
> **设计决策**：不在 `_worker` 运行时凑批，而是在 `from_file` 解析阶段就把相邻的兼容任务预合并为多文件 TaskItem。这样 _worker 和 recipe 完全不需要改动，大幅降低复杂度。

### 为什么在 from_file 预合并而不是 _worker 运行时凑批？

| 方面 | _worker 运行时凑批（补丁原方案） | from_file 预合并（本方案） |
|------|------|------|
| _worker 复杂度 | 高：凑批 + 合并 prompt + 拆分结果 | 不变 |
| recipe 改动 | 需要处理"合并 task" 的特殊逻辑 | 不变 |
| 结果保存 | 合并回复无法自动拆分保存到各 output_name | 每个合并后 task 有自己的 output_name |
| 灵活性 | 运行时可根据队列状态动态调整 | 解析时确定，不够灵活 |
| 风险 | 中-高（_worker 大改） | 低（只改 from_file） |

权衡后选预合并：对于论文批量提取的场景，解析时就能确定合并策略。灵活性的损失可以忽略。

---

## 步骤 15：在 JobConfig.from_file 中添加预合并逻辑

**文件**：`src/batch/runner.py`

在 `from_file` 方法的末尾（`return config` 之前），找到这行代码：

```python
        return config
```

在它**之前**插入预合并逻辑：

```python
        # ── 阶段三：tasks_per_turn 预合并 ──
        if config.tasks_per_turn > 1 and config.recipe != "textbook":
            config.tasks = cls._merge_tasks_by_turn(
                config.tasks, config.tasks_per_turn
            )

        return config
```

然后在 `JobConfig` 类中（`from_file` 方法之后），新增一个静态方法：

```python
    @staticmethod
    def _merge_tasks_by_turn(tasks: List["TaskItem"], n: int) -> List["TaskItem"]:
        """将相邻的兼容任务按 n 个一组合并为多文件 TaskItem。

        合并条件：
        - 使用相同的 model
        - 使用相同的 prompt（或用户未自定义 prompt，即使用 defaults）
        - 使用相同的 output_dir
        - 不是已经包含多文件的 task（files > 1 的不参与合并）
        - 不是纯文本任务（没有文件的不参与合并）

        不满足条件的 task 保持独立。
        """
        if n <= 1 or not tasks:
            return tasks

        merged = []
        buffer = []  # 当前正在凑的一组

        def flush_buffer():
            """把 buffer 中的 tasks 合并为一个 TaskItem，放入 merged。"""
            if not buffer:
                return
            if len(buffer) == 1:
                merged.append(buffer[0])
            else:
                # 合并文件列表
                all_files = []
                name_parts = []
                for t in buffer:
                    all_files.extend(t.files)
                    name_parts.append(t.display_name)

                # 合并 prompt：逐个列出文件任务
                if len(buffer) <= 3:
                    combined_name = "+".join(name_parts)
                else:
                    combined_name = f"{name_parts[0]}等{len(buffer)}个"

                # 用第一个 task 的 prompt 作为基础
                # 多文件时 prompt 描述改为"处理以下 N 个文件"
                base_prompt = buffer[0].prompt
                if len(buffer) > 1:
                    file_list_str = "\n".join(
                        f"  {i+1}. {Path(f).name}"
                        for i, f in enumerate(all_files)
                    )
                    combined_prompt = (
                        f"{base_prompt}\n\n"
                        f"请依次处理以下 {len(all_files)} 个文件，"
                        f"每个文件的结果单独输出：\n{file_list_str}"
                    )
                else:
                    combined_prompt = base_prompt

                merged.append(TaskItem(
                    files=all_files,
                    prompt=combined_prompt,
                    model=buffer[0].model,
                    output_dir=buffer[0].output_dir,
                    output_name=combined_name,
                ))
            buffer.clear()

        def can_merge(t: "TaskItem") -> bool:
            """判断一个 task 是否可以参与合并。"""
            return (
                t.file_count == 1       # 只有单文件任务参与合并
                and not t.output_name    # 有自定义 output_name 的不合并
            )

        def compatible(a: "TaskItem", b: "TaskItem") -> bool:
            """判断两个 task 是否兼容合并。"""
            return (
                a.model == b.model
                and a.prompt == b.prompt
                and a.output_dir == b.output_dir
            )

        for t in tasks:
            if not can_merge(t):
                # 不可合并的 task：先刷出 buffer，然后单独放入
                flush_buffer()
                merged.append(t)
                continue

            if buffer and (len(buffer) >= n or not compatible(buffer[0], t)):
                # buffer 满了或不兼容：刷出
                flush_buffer()

            buffer.append(t)

        flush_buffer()  # 处理剩余

        return merged
```

### 自检 15

```bash
python3 -c "
from src.batch.runner import JobConfig, TaskItem

# 测试合并逻辑
tasks = [
    TaskItem(files=['/a.pdf'], prompt='提取数据', model='M1', output_dir='/out'),
    TaskItem(files=['/b.pdf'], prompt='提取数据', model='M1', output_dir='/out'),
    TaskItem(files=['/c.pdf'], prompt='提取数据', model='M1', output_dir='/out'),
    TaskItem(files=['/d.pdf'], prompt='自定义prompt', model='M1', output_dir='/out'),
    TaskItem(files=['/e.pdf'], prompt='提取数据', model='M1', output_dir='/out'),
    TaskItem(files=['/f.pdf'], prompt='提取数据', model='M1', output_dir='/out'),
]

merged = JobConfig._merge_tasks_by_turn(tasks, 3)

# tasks[0:3] 合并为 1 个（3个文件）
# tasks[3] 独立（prompt 不同）
# tasks[4:6] 合并为 1 个（2个文件）
assert len(merged) == 3, f'Expected 3 merged tasks, got {len(merged)}'
assert merged[0].file_count == 3, f'First group should have 3 files, got {merged[0].file_count}'
assert merged[1].file_count == 1, f'Second should be standalone, got {merged[1].file_count}'
assert merged[2].file_count == 2, f'Third group should have 2 files, got {merged[2].file_count}'

# 测试有 output_name 的不合并
tasks2 = [
    TaskItem(files=['/a.pdf'], prompt='p', model='M', output_dir='/o'),
    TaskItem(files=['/b.pdf'], prompt='p', model='M', output_dir='/o', output_name='custom'),
    TaskItem(files=['/c.pdf'], prompt='p', model='M', output_dir='/o'),
]
merged2 = JobConfig._merge_tasks_by_turn(tasks2, 3)
assert len(merged2) == 3, f'output_name task should not merge, got {len(merged2)}'

# 测试纯文本任务不合并
tasks3 = [
    TaskItem(prompt='text only', model='M', output_dir='/o'),
    TaskItem(files=['/a.pdf'], prompt='p', model='M', output_dir='/o'),
]
merged3 = JobConfig._merge_tasks_by_turn(tasks3, 3)
assert len(merged3) == 2, f'text-only should not merge, got {len(merged3)}'

# 测试 n=1 不合并
merged4 = JobConfig._merge_tasks_by_turn(tasks, 1)
assert len(merged4) == 6

print('✅ 步骤15 预合并逻辑 OK')
"
```

---

## 步骤 16：验证预合并和会话管理的协同

预合并后，每个合并后的 TaskItem 有多个文件。阶段二的会话管理会正确计算 `turn_file_count = task.file_count`，当附件数超限时自动新建会话。

**无需修改任何代码**，只需验证：

```bash
python3 -c "
from src.batch.runner import JobConfig
import tempfile, os
try:
    import yaml
except ImportError:
    import subprocess; subprocess.run(['pip', 'install', 'pyyaml', '-q'])
    import yaml

cfg = {
    'name': 'merge_session_test',
    'slots': 1, 'pools': [0], 'timeout_sec': 60,
    'recipe': 'upload_and_process',
    'defaults': {
        'model': 'Claude Opus 4.6',
        'prompt': '提取数据',
        'output_dir': '/tmp/merge_out',
        'tasks_per_turn': 3,
        'turns_per_session': 5,
        'max_uploads_per_session': 8,
    },
    'tasks': [
        {'file': f'/tmp/paper{i}.pdf'} for i in range(10)
    ]
}
p = os.path.join(tempfile.gettempdir(), 'merge_session.yaml')
with open(p, 'w') as f: yaml.dump(cfg, f, allow_unicode=True)
c = JobConfig.from_file(p)

# 10 个单文件任务，tasks_per_turn=3 → 合并为 4 个 task（3+3+3+1）
assert len(c.tasks) == 4, f'Expected 4 merged tasks, got {len(c.tasks)}'
assert c.tasks[0].file_count == 3
assert c.tasks[1].file_count == 3
assert c.tasks[2].file_count == 3
assert c.tasks[3].file_count == 1

# 会话管理：max_uploads=8
# task[0]: 3 files → session_uploads=3 (OK, < 8)
# task[1]: 3 files → session_uploads=6 (OK, < 8)
# task[2]: 3 files → 6+3=9 > 8 → 新建会话！
# task[3]: 1 file → session_uploads=4 (OK)
# 所以应该创建 2 个会话

os.remove(p)
print('✅ 步骤16 预合并+会话管理协同 OK')
print('  合并后 tasks: [3files, 3files, 3files, 1file]')
print('  会话分配: [session1: task0+task1, session2: task2+task3]')
"
```

---

## 步骤 17：阶段三全量自检 + 存档

### 语法检查

```bash
python3 -c "import src.batch.runner; print('✅ runner.py OK')"
python3 -c "import src.batch.recipe_helpers; print('✅ recipe_helpers.py OK')"
python3 -c "import src.batch.history; print('✅ history.py OK')"
python3 -c "import src.batch.__main__; print('✅ __main__.py OK')"
```

### 集成测试

```bash
cat > /tmp/tasks_per_turn_test.yaml << 'EOF'
name: "tasks-per-turn-test"
slots: 1
pools: [0]
timeout_sec: 120
recipe: prompt_only

defaults:
  model: "Claude Opus 4.6 Thinking"
  output_dir: /tmp/tpt_output/
  tasks_per_turn: 2
  turns_per_session: 3

tasks:
  - prompt: "只回复：纳滤膜"
  - prompt: "只回复：纳滤膜"
  - prompt: "只回复：纳滤膜"
  - prompt: "只回复：纳滤膜"
  - prompt: "只回复：纳滤膜"
EOF

python3 -m src.batch run /tmp/tasks_per_turn_test.yaml
```

> **注意**：`prompt_only` 的纯文本任务不参与合并（`file_count == 0`），所以这个测试中 5 个任务保持独立。tasks_per_turn 只对有文件的任务生效。

### 旧格式最终检查

```bash
python3 -m src.batch run /tmp/old_format_check.json
# 应该和阶段一、阶段二行为完全一致
```

### 阶段三 Git 存档

```bash
git add -A && git commit -m "feat(batch): 阶段三完成 - 轮内多任务预合并

- from_file 中按 tasks_per_turn 将相邻兼容单文件任务预合并为多文件 TaskItem
- 合并条件：同 model + 同 prompt + 同 output_dir + 单文件 + 无自定义 output_name
- 合并后的 task 自动生成合并 prompt 和 output_name
- 与阶段二的会话管理完全协同（多文件 task 正确计算附件数）
- _worker 和 recipe 无需任何改动"
```

---

# ═══════════════════════════════════════════
# 附录
# ═══════════════════════════════════════════

## A. 改动总览速查表

| 步骤 | 阶段 | 文件 | 改动类型 | 搜索定位关键词 |
|------|------|------|----------|----------------|
| 1.1 | 一 | runner.py | 修改 import | `from dataclasses import dataclass` |
| 1.2 | 一 | runner.py | 新增类 | `logger = logging.getLogger` 之后 |
| 2.1 | 一 | runner.py | 修改类定义 | `class JobConfig:` |
| 2.2 | 一 | runner.py | 替换方法 | `def from_file(cls, path` |
| 3 | 一 | history.py | 新增方法 | `def save_response(self, file_stem` 之后 |
| 4 | 一 | recipe_helpers.py | 替换函数 | `async def setup_session` |
| 5.1 | 一 | runner.py | 替换函数 | `async def recipe_upload_and_process` |
| 5.2 | 一 | runner.py | 替换函数 | `async def recipe_prompt_only` |
| 5.3 | 一 | runner.py | 修改函数 | `async def recipe_textbook` |
| 6.1-6.4 | 一 | runner.py | 4处替换 | `pending_files` |
| 7.1-7.6 | 一 | runner.py | 6处替换 | `file_path, attempt = item` |
| 8 | 一 | runner.py | 替换方法 | `def _save_job_config` |
| 9 | 一 | __main__.py | 替换一行 | `Job JSON 文件路径` |
| 10 | 二 | runner.py | 追加变量 | `last_task_end = 0.0` 之后 |
| 11 | 二 | runner.py | 插入代码 | `构造提示词` 之前 |
| 12 | 二 | runner.py | 改一行 | `skip_setup=False` → `skip_setup=session_active` |
| 13 | 二 | runner.py | 追加代码 | `record.slot_id = slot_id` 之后 |
| 15 | 三 | runner.py | 插入+新增 | `return config` 之前 + `_merge_tasks_by_turn` |

## B. 不要改的东西

| 文件/模块 | 原因 |
|-----------|------|
| `src/browser/service.py` | 服务层不需要知道 task 概念 |
| `src/browser/recovery.py` | 恢复逻辑和任务无关 |
| `src/browser/actions.py` | 动作层不受影响 |
| `src/mcp_server/server.py` | MCP 协议层不受影响 |
| `src/core/error_classifier.py` | 错误分类和任务无关 |
| `src/browser/page_sentinel.py` | 页面检查和任务无关 |
| `src/batch/engine.py` | SlotPool 和任务无关 |
| `textbook/` 目录下任何东西 | 旧 textbook 配置保持原样 |

## C. 架构决策记录

1. **为什么旧格式也转换为 tasks 列表？** 让 `_worker` 只处理一种数据结构。

2. **为什么 recipe 加 skip_setup 而不是去掉 recipe 里的 setup_session？** 保持 recipe 可以独立运行（比如测试时单独调用），skip_setup 是可选的优化。

3. **为什么 recipe_textbook 不接受 skip_setup？** 教材生成有自己的 `_textbook_meta_cache` 和 `turns_per_session` 管理，由 recipe 内部决定何时新建会话。

4. **为什么 tasks_per_turn 用 from_file 预合并而不是 _worker 运行时凑批？** 运行时凑批需要大改 _worker（凑批+合并prompt+拆分结果），复杂度高、便宜模型容易改错。预合并只改 from_file 一个方法，_worker 和 recipe 完全不变。代价是灵活性略低（解析时确定合并策略），但对论文批处理场景足够。

5. **为什么 download_all 的保存路径没改到 task_output_dir？** `download_all` 内部写到 `browser_downloads_dir`（service 层行为），不改 service 层。回复文本始终保存到 `task_output_dir/responses/`。

6. **为什么 tasks_per_turn 只对单文件任务生效？** 已经包含多文件的 task（用户手动指定 `files: [a.pdf, b.pdf]`）说明用户有意控制文件组合，不应被自动合并。纯文本任务没有文件，合并没有意义。有自定义 output_name 的说明用户想单独保存结果，也不合并。

## D. 完整 YAML 示例

### D.1 最简——每个文件独立，自动复用会话

```yaml
name: "论文提取_简单"
slots: 2
pools: [0, 1]
timeout_sec: 300
recipe: upload_and_process

defaults:
  model: "Claude Opus 4.6 Thinking"
  prompt: "提取膜材料性能参数，以markdown表格输出"
  output_dir: ~/文献提取结果/

tasks:
  - file: ~/papers/paper1.pdf
  - file: ~/papers/paper2.pdf
  - file: ~/papers/paper3.pdf
  - file: ~/papers/paper4.pdf
  - file: ~/papers/paper5.pdf
```

效果：2 slot 并行，每个 slot 默认每 10 轮换会话。5 篇论文都在一个会话内完成。

### D.2 批量高效——每轮处理 3 篇

```yaml
name: "论文提取_批量"
slots: 2
pools: [0, 1]
timeout_sec: 600
recipe: upload_and_process

defaults:
  model: "Claude Opus 4.6 Thinking"
  prompt: "提取膜材料性能参数，以markdown表格输出"
  output_dir: ~/文献提取结果/
  tasks_per_turn: 3
  turns_per_session: 5
  max_uploads_per_session: 15

tasks:
  - file: ~/papers/paper1.pdf
  - file: ~/papers/paper2.pdf
  - file: ~/papers/paper3.pdf
  - file: ~/papers/paper4.pdf
  - file: ~/papers/paper5.pdf
  - file: ~/papers/paper6.pdf
  - file: ~/papers/paper7.pdf
  - file: ~/papers/paper8.pdf
  - file: ~/papers/paper9.pdf
```

效果：9 个单文件 task 被预合并为 3 个多文件 task（3+3+3），每轮上传 3 篇+一次 prompt。

### D.3 混合——不同文件不同 prompt

```yaml
name: "混合处理"
slots: 2
pools: [0, 1]
timeout_sec: 300
recipe: upload_and_process

defaults:
  model: "Claude Opus 4.6 Thinking"
  prompt: "提取膜材料性能参数"
  output_dir: ~/文献提取结果/
  turns_per_session: 8

tasks:
  - file: ~/papers/paper1.pdf
  - file: ~/papers/paper2.pdf
  - file: ~/papers/paper3.pdf
  - file: ~/papers/review.pdf
    prompt: "总结综述核心观点"
    output_name: "综述总结"
  - file: ~/papers/chinese.pdf
    model: "GPT-4o"
    output_name: "中文论文翻译"
  - files:
      - ~/papers/method_a.pdf
      - ~/papers/method_b.pdf
    prompt: "对比两篇论文的实验方法"
    output_name: "方法对比"
  - prompt: "列出常见纳滤膜材料"
    output_name: "纳滤膜总表"
```
