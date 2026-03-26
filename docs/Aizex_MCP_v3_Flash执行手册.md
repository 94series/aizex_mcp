# Aizex MCP v3 — Flash 逐行执行手册

> **本文档面向 Kilo Code Flash 等免费模型**。每个修复都给出了：
> 1. 需要读取的原文件及行号范围
> 2. 需要搜索的原代码字符串（用于定位）
> 3. 需要替换/新增/删除的完整代码
> 4. 改完后的自检命令
>
> ⚠️ **执行规则**：
> - **严格按编号顺序执行**，不要跳步。
> - 每个修复完成后运行「自检」，通过后再做下一个。
> - 如果不确定某段原代码长什么样，先用 `grep -n "关键字" 文件路径` 定位，**不要猜**。
> - 对 service.py 的修改（修复 4、5、6、6.5b）有**前后依赖**，必须按顺序做，做完一个 grep 确认一个。

---

## 执行总表（按天排序）

```
第一天上午（止血 P0）：
  修复 3  → recovery.py finally（最先做，无依赖）
  修复 1  → 新建 error_classifier.py
  修复 1b → 替换 runner.py 中 7 处旧引用（修复 1 的延伸）
  修复 1c → 替换 service.py 中 _is_kicked_response（修复 1 的延伸）
  修复 1d → 替换 page_sentinel.py 中 kicked_keywords（修复 1 的延伸）
  修复 2  → 新建 recipe_helpers.py
  修复 2b → 改造 runner.py 中的三个 recipe 函数（修复 2 的延伸，最难的部分）
  → 自检：跑一次 batch

第一天下午（可靠性 P1）：
  修复 4  → service.py 分离冷却计时器
  修复 4.5：recipe_helpers.py 网络中断恢复 
  修复 5  → service.py 轻量 _short_lock_check
  修复 6  → service.py _apply_recovery_result + startup 简化
  修复 6.1：service.py startup 简化（MCP 路径）
  修复 6.5b → service.py check_and_recover_response 迁移（1 行改动）
  修复 6.5a → server.py error_fields_from_exception 改造
  修复 6.5c → server.py aizex_wait_and_get 超时恢复
  → 自检：跑 batch + MCP 单实例验证

第二天（运维自动化 + 整洁 P2）：
  修复 7  → runner.py worker 重试 + __main__.py auto-resume
  修复 8  → __main__.py 日志落盘
  修复 9  → page_sentinel.py 合并查询
  修复 10 → service.py debug bundle 限频
  修复 11 → session_store.py 运行时文件整理
  修复 12 → runner.py 孤儿进程清理
  → 自检：完整 batch 测试（含 --auto-resume）
```

---

---

# 第一天上午：止血（P0）

---

## 修复 3：recovery.py finally 块修复

**目标**：recovery 失败时关闭 Chromium 进程，防止泄漏。

**文件**：`src/browser/recovery.py`

### 步骤 3.1：定位 recover 方法

```bash
grep -n "async def recover" src/browser/recovery.py
```

找到 `async def recover(self, ...)` 的行号，记为 LINE_A。

### 步骤 3.2：定位 finally 块

```bash
grep -n "finally:" src/browser/recovery.py
```

找到 recover 方法内的 `finally:` 行号，记为 LINE_B。

### 步骤 3.3：查看 finally 块当前内容

```bash
sed -n 'LINE_B,+10p' src/browser/recovery.py
```

你应该看到类似：

```python
    finally:
        pass
```

或者 finally 块里只有 pass 或为空。

### 步骤 3.4：定位 try 块开头，添加变量

在 recover 方法的 `try:` 之前（`pw = None` 那一行之前，或者 `try:` 之前），确认已经有 `pw = None` 和 `ctx = None`。如果没有，加上。然后在 `try:` 之前加一行：

```python
        recovery_succeeded = False
```

### 步骤 3.5：在 return 成功结果之前，设置标记

在 recover 方法中找到 `return RecoveryResult(success=True, ...` 这一行。在它**前面**加一行：

```python
            recovery_succeeded = True
```

### 步骤 3.6：替换 finally 块

把整个 finally 块（从 `finally:` 到它结束）替换为：

```python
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
```

### 自检 3

```bash
grep -A 12 "finally:" src/browser/recovery.py | head -15
# 应该看到 if not recovery_succeeded 和 ctx.close() 和 pw.stop()
# 不应该看到孤零零的 pass
```

---

## 修复 1：新建 error_classifier.py

**目标**：创建统一的错误分类模块，所有层引用同一个分类器。

**文件**：新建 `src/core/error_classifier.py`

### 步骤 1.1：确认目录存在

```bash
ls src/core/
# 如果没有 src/core/ 目录，创建它：
mkdir -p src/core
# 确认 __init__.py 存在：
touch src/core/__init__.py
```

### 步骤 1.2：创建文件

把以下完整内容写入 `src/core/error_classifier.py`（**原样复制，不要修改任何内容**）：

```python
# src/core/error_classifier.py
"""统一的错误分类模块。所有层引用同一个分类器。"""

from enum import Enum
from typing import Tuple, Optional


class ResponseCategory(Enum):
    CONTENT = "content"
    SESSION_KICKED = "session_kicked"
    RATE_LIMITED = "rate_limited"
    NETWORK_ERROR = "network_error"
    QUOTA_EXCEEDED = "quota_exceeded"
    UNKNOWN_ERROR = "unknown_error"


# ── 单一来源关键词列表 ──

KICKED_KEYWORDS = [
    "其他地方登录", "号池重进", "登录态异常",
    "重新登录", "session expired",
]

RETRYABLE_KEYWORDS = [
    "请求过于频繁", "请求数量已达上限",
    "稍后刷新页面重试", "稍后重试",
]
# 注意：不包含"重试"——太宽泛，正常内容会误命中

NETWORK_KEYWORDS = [
    "网络异常", "网络连接", "network error",
]

ALL_ERROR_KEYWORDS = KICKED_KEYWORDS + RETRYABLE_KEYWORDS + NETWORK_KEYWORDS


def classify_response(text: str) -> Tuple[ResponseCategory, Optional[str], float]:
    """统一分类入口。返回 (类别, 命中关键词, 置信度 0~1)。

    置信度逻辑：
    - 短文本（<500 字）命中 → 0.9
    - 中等文本（500~2000 字）命中 → 0.6
    - 长文本（>2000 字）单关键词 → 0.3，2+ 关键词 → 0.7
    """
    if not text:
        return ResponseCategory.UNKNOWN_ERROR, None, 1.0

    text_lower = text.lower()

    # 按类型收集命中
    kicked_hits = []
    retryable_hits = []
    network_hits = []

    for kw in KICKED_KEYWORDS:
        if kw in text or kw.lower() in text_lower:
            kicked_hits.append(kw)
    for kw in RETRYABLE_KEYWORDS:
        if kw in text or kw.lower() in text_lower:
            retryable_hits.append(kw)
    for kw in NETWORK_KEYWORDS:
        if kw in text or kw.lower() in text_lower:
            network_hits.append(kw)

    total_hits = len(kicked_hits) + len(retryable_hits) + len(network_hits)
    if total_hits == 0:
        return ResponseCategory.CONTENT, None, 1.0

    # 置信度
    text_len = len(text)
    if text_len < 500:
        confidence = 0.9
    elif text_len < 2000:
        confidence = 0.6
    else:
        confidence = 0.7 if total_hits >= 2 else 0.3

    # 按类型分组判断，优先级：kicked > retryable > network
    if kicked_hits:
        return ResponseCategory.SESSION_KICKED, kicked_hits[0], confidence
    if retryable_hits:
        return ResponseCategory.RATE_LIMITED, retryable_hits[0], confidence
    if network_hits:
        return ResponseCategory.NETWORK_ERROR, network_hits[0], confidence

    return ResponseCategory.UNKNOWN_ERROR, None, confidence


# ── 快捷方法 ──

def is_error_response(text: str, confidence_threshold: float = 0.5) -> bool:
    """是否是错误响应（置信度高于阈值）。"""
    cat, _, conf = classify_response(text)
    return cat != ResponseCategory.CONTENT and conf >= confidence_threshold


def is_kicked(text: str) -> bool:
    """是否被踢。"""
    cat, _, _ = classify_response(text)
    return cat == ResponseCategory.SESSION_KICKED


def is_retryable(text: str) -> bool:
    """是否可等待重试。"""
    cat, _, _ = classify_response(text)
    return cat == ResponseCategory.RATE_LIMITED
```

### 自检 1

```bash
cd /项目根目录
python3 -c "
from src.core.error_classifier import classify_response, ResponseCategory, is_kicked, is_error_response

# 测试 1：短错误文本
cat, kw, conf = classify_response('网络异常，请稍后重试')
assert cat == ResponseCategory.NETWORK_ERROR and conf > 0.5, f'FAIL: {cat} {conf}'

# 测试 2：空文本
cat, kw, conf = classify_response('')
assert cat == ResponseCategory.UNKNOWN_ERROR, f'FAIL: {cat}'

# 测试 3：kicked 优先于 retryable
cat, kw, conf = classify_response('登录态异常，请求过于频繁')
assert cat == ResponseCategory.SESSION_KICKED, f'FAIL: should be kicked, got {cat}'

# 测试 4：长正常文本
long_text = '这段教材内容很长' * 200 + '如果遇到网络异常请检查连接'
cat, kw, conf = classify_response(long_text)
assert conf < 0.5, f'FAIL: long text confidence should be low, got {conf}'

# 测试 5：is_kicked
assert is_kicked('其他地方登录')
assert is_kicked('session expired')
assert not is_kicked('这是正常内容')

print('✅ error_classifier 全部通过')
"
```

---

## 修复 1b：替换 runner.py 中的旧引用（共 7 处）

**文件**：`src/batch/runner.py`

> ⚠️ **这是修复 1 中最容易出错的部分。runner.py 文件很长（2000+ 行），有 7 处需要改动。请严格按以下步骤逐个定位、逐个替换，不要试图一次性改完。**

### 步骤 1b.1：在文件顶部添加 import

在 `runner.py` 文件的 import 区域（通常在文件前 50 行内），添加：

```python
from src.core.error_classifier import is_error_response, is_retryable, is_kicked
```

先 grep 确认没有重复：

```bash
grep -n "from src.core.error_classifier" src/batch/runner.py
# 应该为空（还没加）
```

然后在其他 import 语句附近添加这一行。

### 步骤 1b.2：删除 recipe_upload_and_process 中的 error_keywords（第 1 处）

```bash
grep -n "error_keywords" src/batch/runner.py
```

找到 `recipe_upload_and_process` 函数内的 `error_keywords = [...]` 行（约 line 1955 附近）。它看起来类似：

```python
        error_keywords = ["请求过于频繁", "重试", "登录态异常", "其他地方登录", "号池重进"]
```

**删除这一行**。

然后在同一函数内找到使用 `error_keywords` 的地方。通常是类似：

```python
        if response.text and len(response.text) < 200:
            for kw in error_keywords:
                if kw in response.text:
                    ...
```

把这整段检查逻辑（`if response.text and len(response.text) < 200:` + 内部的 for 循环）替换为：

```python
        if response.text and is_error_response(response.text):
            # 错误内容，标记为失败
            record = TaskRecord(
                file_path=str(file_path),
                status="failed",
                error=f"Error response detected: {response.text[:100]}",
                response_text=response.text,
            )
            return record
```

> ⚠️ **关键**：原代码用 `len(response.text) < 200` 做门槛来决定是否检查关键词。新代码不需要这个门槛——`is_error_response()` 内部已经有置信度机制处理长文本中的误报。所以 `len(response.text) < 200` 这个条件要**一起删掉**。

### 步骤 1b.3：删除 recipe_prompt_only 中的 error_keywords（第 2 处）

```bash
grep -n "error_keywords" src/batch/runner.py
```

找到 `recipe_prompt_only` 函数内的 `error_keywords = [...]` 行（约 line 2051 附近）。处理方式和步骤 1b.2 **完全相同**——删除 error_keywords 定义，替换检查逻辑为 `is_error_response()`。

### 步骤 1b.4：删除模块级常量（第 3、4 处）

```bash
grep -n "_ERROR_RESPONSE_KEYWORDS\|_RETRYABLE_KEYWORDS" src/batch/runner.py
```

找到这两个常量的定义（约 line 2084-2098 附近）：

```python
_RETRYABLE_KEYWORDS = [
    "请求过于频繁", "请求数量已达上限",
    "稍后刷新页面重试", "稍后重试",
]

_ERROR_RESPONSE_KEYWORDS = [
    "网络异常", "网络连接", "network error",
    ...
]
```

**删除这两个常量的完整定义**（从 `_RETRYABLE_KEYWORDS = [` 到 `]`，从 `_ERROR_RESPONSE_KEYWORDS = [` 到 `]`）。

### 步骤 1b.5：删除 _is_error_response 和 _is_retryable_error 函数（第 5、6 处）

```bash
grep -n "def _is_error_response\|def _is_retryable_error" src/batch/runner.py
```

找到这两个函数的定义（约 line 2105-2119 附近）。它们看起来类似：

```python
def _is_error_response(text: str) -> bool:
    if not text or len(text) > 500:
        return False
    ...

def _is_retryable_error(text: str) -> bool:
    ...
```

**删除这两个完整函数**。

### 步骤 1b.6：替换 recipe_textbook 中对旧函数的调用（第 7 处）

```bash
grep -n "_is_error_response\|_is_retryable_error" src/batch/runner.py
```

找到 `recipe_textbook` 函数中调用 `_is_error_response(...)` 和 `_is_retryable_error(...)` 的地方。逐个替换为：

- `_is_error_response(text)` → `is_error_response(text)`
- `_is_retryable_error(text)` → `is_retryable(text)`

> 注意是 `is_error_response`（不带下划线前缀）和 `is_retryable`（不是 `is_retryable_error`）。

### 步骤 1b.7：替换 _textbook_meta_cache 的 key

```bash
grep -n "_textbook_meta_cache" src/batch/runner.py
```

找到用 `id(service)` 做 key 的地方（约 line 2081），改为用 `slot_id` 做 key。比如：

```python
# 旧：
cache_key = id(service)
# 新：
cache_key = slot_id
```

### 自检 1b

```bash
# 确认旧代码已删除
grep -c "error_keywords = \[" src/batch/runner.py
# 应该输出 0

grep -c "_ERROR_RESPONSE_KEYWORDS\|_RETRYABLE_KEYWORDS" src/batch/runner.py
# 应该输出 0

grep -c "def _is_error_response\|def _is_retryable_error" src/batch/runner.py
# 应该输出 0

# 确认新 import 已添加
grep "from src.core.error_classifier" src/batch/runner.py
# 应该输出 from src.core.error_classifier import is_error_response, is_retryable, is_kicked

# 确认无语法错误
python3 -c "import src.batch.runner"
```

---

## 修复 1c：替换 service.py 中的 _is_kicked_response

**文件**：`src/core/service.py`（或 `src/service.py`，取决于项目结构）

### 步骤 1c.1：定位 _is_kicked_response 方法

```bash
grep -n "_is_kicked_response" src/core/service.py
```

你会看到两类结果：
1. 方法定义：`def _is_kicked_response(self, text):` 或 `async def _is_kicked_response(...)`
2. 方法调用：`self._is_kicked_response(...)` 在其他方法内

### 步骤 1c.2：替换所有调用方

把每一处 `self._is_kicked_response(text)` 替换为 `is_kicked(text)`。

> ⚠️ **注意**：`check_and_recover_response` 中的调用会在修复 6.5b 中处理。但如果你现在看到了，也可以一起改——效果一样。

### 步骤 1c.3：在文件顶部添加 import

```python
from src.core.error_classifier import is_kicked
```

### 步骤 1c.4：删除 _is_kicked_response 方法定义

找到 `_is_kicked_response` 的完整方法定义（约 line 9446-9464），**整个方法删除**。

### 自检 1c

```bash
grep -n "_is_kicked_response" src/core/service.py
# 应该输出 0 行（完全删干净了）

grep "from src.core.error_classifier" src/core/service.py
# 应该看到 import 行
```

---

## 修复 1d：替换 page_sentinel.py 中的 kicked_keywords

**文件**：`src/browser/page_sentinel.py`（或类似路径）

### 步骤 1d.1：定位旧的 kicked_keywords

```bash
grep -n "kicked_keywords" src/browser/page_sentinel.py
```

找到类似：

```python
        kicked_keywords = ["其他地方登录", "号池重进", "登录态异常", "重新登录", "session expired"]
```

### 步骤 1d.2：添加 import 并替换

在文件顶部添加：

```python
from src.core.error_classifier import KICKED_KEYWORDS
```

然后**删除** `kicked_keywords = [...]` 这一行。

把后续代码中所有 `kicked_keywords` 替换为 `KICKED_KEYWORDS`（注意大写）。

### 自检 1d

```bash
grep -n "kicked_keywords = \[" src/browser/page_sentinel.py
# 应该输出 0 行

grep "KICKED_KEYWORDS" src/browser/page_sentinel.py
# 应该看到 import 和使用
```

---

## 修复 2：新建 recipe_helpers.py

**文件**：新建 `src/batch/recipe_helpers.py`

### 步骤 2.1：创建文件

把以下完整内容写入 `src/batch/recipe_helpers.py`（**原样复制**）：

```python
# src/batch/recipe_helpers.py
"""公共 recipe 骨架：统一 send/wait/error-recovery 逻辑。"""

import asyncio
import logging
from src.core.error_classifier import (
    classify_response, ResponseCategory,
    is_error_response, is_retryable, is_kicked,
)

logger = logging.getLogger(__name__)


async def resilient_send(service, prompt, *, max_retries=3, slot_id=-1):
    """发送消息，限流时自动等待重试。

    Returns: ActionResult（success/failure）
    """
    for attempt in range(max_retries):
        result = await service.send_message(prompt)
        if result.success:
            return result
        err = result.message or ""
        if is_retryable(err):
            wait = 15 * (attempt + 1)
            logger.warning(f"[Slot {slot_id}] 限流，等 {wait}s ({attempt+1}/{max_retries})")
            await asyncio.sleep(wait)
            continue
        return result  # 不可重试的错误，直接返回
    from src.browser.actions import ActionResult
    return ActionResult(success=False, message=f"{max_retries}次重试均失败")


async def resilient_wait_and_get(service, timeout_sec, *, slot_id=-1):
    """等待回复，超时/网络波动/错误内容均有恢复路径。

    恢复策略：
    - 超时 → refresh → 再 wait(60s) → get_last_response
    - 错误内容 → refresh → 再 wait(60s) → get_last_response
    - kicked → 直接返回失败（不 refresh）
    """
    from src.browser.actions import ResponseResult

    # ── 阶段 0：捕获 TimeoutError ──
    try:
        response = await service.wait_and_get(timeout_sec=timeout_sec)
    except (TimeoutError, asyncio.TimeoutError) as e:
        logger.warning(f"[Slot {slot_id}] wait_and_get 超时: {e}")
        response = ResponseResult(
            success=False, text="", is_partial=False,
            message=f"Timeout: {e}"
        )

    response_text = response.text or "" if response.success else ""

    # ── 阶段 1：wait_and_get 失败 → 恢复 ──
    if not response.success:
        if is_kicked(response.message or ""):
            return response  # kicked 不做 refresh

        logger.warning(f"[Slot {slot_id}] wait 失败，尝试 refresh 恢复...")
        try:
            await service.refresh_page()
        except Exception:
            pass
        await asyncio.sleep(5)

        try:
            r2 = await service.wait_and_get(timeout_sec=60)
        except (TimeoutError, asyncio.TimeoutError):
            r2 = ResponseResult(success=False, text="", is_partial=False, message="二次超时")
        if r2.success and r2.text and not r2.is_partial and not is_error_response(r2.text):
            logger.info(f"[Slot {slot_id}] refresh 后恢复成功")
            return r2

        try:
            last = await service.get_last_response()
            if (last.success and last.text
                    and not getattr(last, 'is_partial', False)
                    and not is_error_response(last.text)):
                logger.info(f"[Slot {slot_id}] get_last_response 恢复成功 ({len(last.text)} 字符)")
                return last
        except Exception:
            pass
        return response  # 恢复失败

    # ── 阶段 2：拿到回复但是错误内容 ──
    if is_error_response(response_text):
        logger.warning(f"[Slot {slot_id}] 错误内容: {response_text[:80]}")
        try:
            await service.refresh_page()
        except Exception:
            pass
        await asyncio.sleep(10)

        try:
            r3 = await service.wait_and_get(timeout_sec=60)
        except (TimeoutError, asyncio.TimeoutError):
            r3 = ResponseResult(success=False, text="", is_partial=False, message="")
        if r3.success and r3.text and not getattr(r3, 'is_partial', False) and not is_error_response(r3.text):
            return r3

        try:
            last = await service.get_last_response()
            if (last.success and last.text
                    and not getattr(last, 'is_partial', False)
                    and not is_error_response(last.text)):
                return last
        except Exception:
            pass
        return ResponseResult(
            success=False, text=response_text, is_partial=False,
            message=f"Error response: {response_text[:100]}"
        )

    # ── 阶段 3：成功，检查 partial ──
    if getattr(response, 'is_partial', False):
        logger.warning(f"[Slot {slot_id}] 回复标记为 partial，可能不完整")

    return response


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

### 自检 2

```bash
python3 -c "from src.batch.recipe_helpers import resilient_send, resilient_wait_and_get, setup_session; print('✅ recipe_helpers import OK')"
```

---

## 修复 2b：改造三个 recipe 函数（⚠️ 需要人工审核）

> ⚠️ **这是整个方案中最难的部分**。方案只给了简化示意，没有给出三个 recipe 的完整改造代码。你需要理解原来的 recipe 代码然后做判断。以下是逐 recipe 的改造指南。

**文件**：`src/batch/runner.py`

### 通用原则

三个 recipe 的改造遵循同一模式：

1. **开头**：把 `new_chat()` + `select_model()` 替换为 `await setup_session(service, config, slot_id=slot_id)`
2. **发送**：把 `await service.send_message(prompt)` 替换为 `await resilient_send(service, prompt, slot_id=slot_id)`
3. **等待**：把 `await service.wait_and_get(timeout_sec=...)` 替换为 `await resilient_wait_and_get(service, config.timeout_sec, slot_id=slot_id)`
4. **错误检查**：删除所有内联的 `error_keywords` 检查和 `len(text) < 200` 门槛——`resilient_wait_and_get` 内部已经处理了
5. **其他逻辑保持不变**：文件上传、下载附件、history.save_response 等都不改

### 步骤 2b.1：在 runner.py 顶部添加 import

```python
from src.batch.recipe_helpers import resilient_send, resilient_wait_and_get, setup_session
```

### 步骤 2b.2：改造 recipe_upload_and_process

```bash
grep -n "async def recipe_upload_and_process" src/batch/runner.py
```

找到函数定义，然后通读整个函数。按以下模板改造：

```python
async def recipe_upload_and_process(service, file_path, prompt, config, history, slot_id=-1):
    """上传文件并处理。"""
    # ── 1. 建立会话 ──
    ok, err = await setup_session(service, config, slot_id=slot_id)
    if not ok:
        return TaskRecord(file_path=str(file_path), status="failed", error=err)

    # ── 2. 上传文件（保持原有重试逻辑不变） ──
    if file_path:
        # >>> 这里保留原代码的 upload_file 逻辑 <<<
        # >>> 包括重试循环、等待等 <<<
        # >>> 不要修改 upload 相关的代码 <<<
        pass  # 占位符——用原代码替换

    # ── 3. 发送消息 ──
    result = await resilient_send(service, prompt, slot_id=slot_id)
    if not result.success:
        return TaskRecord(file_path=str(file_path), status="failed",
                          error=f"send_message failed: {result.message}")

    # ── 4. 等待回复（含超时恢复、错误内容恢复） ──
    response = await resilient_wait_and_get(service, config.timeout_sec, slot_id=slot_id)
    if not response.success:
        return TaskRecord(file_path=str(file_path), status="failed",
                          error=f"wait_and_get failed: {response.message}",
                          response_text=response.text or "")

    # ── 5. 保存结果（保持原代码不变） ──
    # >>> 这里保留原代码的 history.save_response / 下载附件 逻辑 <<<
    # >>> 不要修改保存和下载相关的代码 <<<

    return TaskRecord(file_path=str(file_path), status="success",
                      response_text=response.text)
```

> ⚠️ **关键**：上面标注 `>>> 这里保留原代码 <<<` 的地方，必须把原函数中对应的代码搬过来，不能删。改造的核心是**替换** new_chat/select_model/send_message/wait_and_get/error_keywords 这些部分，**保留**上传文件和保存结果的部分。

### 步骤 2b.3：改造 recipe_prompt_only

模式和 recipe_upload_and_process 完全一样，但没有上传文件和下载附件的步骤，所以更简单：

```python
async def recipe_prompt_only(service, file_path, prompt, config, history, slot_id=-1):
    """纯文本问答。"""
    ok, err = await setup_session(service, config, slot_id=slot_id)
    if not ok:
        return TaskRecord(file_path=str(file_path), status="failed", error=err)

    result = await resilient_send(service, prompt, slot_id=slot_id)
    if not result.success:
        return TaskRecord(file_path=str(file_path), status="failed",
                          error=f"send_message failed: {result.message}")

    response = await resilient_wait_and_get(service, config.timeout_sec, slot_id=slot_id)
    if not response.success:
        return TaskRecord(file_path=str(file_path), status="failed",
                          error=f"wait_and_get failed: {response.message}",
                          response_text=response.text or "")

    # >>> 保留原代码的 history.save_response 逻辑 <<<
    return TaskRecord(file_path=str(file_path), status="success",
                      response_text=response.text)
```

### 步骤 2b.4：改造 recipe_textbook

这是最复杂的 recipe。它有额外逻辑：`turns_per_session`（多轮对话边界）、多层恢复、`_textbook_meta_cache` 等。

**改造策略**：只替换 send/wait/error-check 部分，**不改**会话边界逻辑。

具体来说：
1. 把函数开头的 `new_chat()` + `select_model()` 替换为 `setup_session()`
2. 把循环内的 `service.send_message(prompt)` 替换为 `resilient_send(service, prompt, slot_id=slot_id)`
3. 把循环内的 `service.wait_and_get(...)` 替换为 `resilient_wait_and_get(service, config.timeout_sec, slot_id=slot_id)`
4. **删除**循环内的 `_is_error_response()` / `_is_retryable_error()` 调用和关联的 if/elif 链——因为 `resilient_wait_and_get` 已经处理了错误和恢复
5. **保留** `turns_per_session` 的计数和 new_chat 边界逻辑
6. **保留** `_textbook_meta_cache`（但 key 改为 slot_id，已在修复 1b.7 中完成）

> ⚠️ **recipe_textbook 原来的恢复逻辑**（refresh → 再 wait → get_last_response）现在由 `resilient_wait_and_get` 内部处理。所以原代码中类似下面的段落需要**删除**：
>
> ```python
> # 原代码中类似这样的段落需要删除：
> if not response.success:
>     logger.warning("...")
>     await service.refresh_page()
>     await asyncio.sleep(5)
>     response = await service.wait_and_get(timeout_sec=60)
>     if not response.success:
>         last = await service.get_last_response()
>         ...
> ```
>
> 因为 `resilient_wait_and_get` 返回的结果已经是"尝试恢复后的最终结果"。

### 自检 2b

```bash
# 确认无语法错误
python3 -c "import src.batch.runner; print('✅ runner.py import OK')"

# 确认旧函数/常量已删除
grep -c "def _is_error_response\|def _is_retryable_error\|_ERROR_RESPONSE_KEYWORDS\|_RETRYABLE_KEYWORDS" src/batch/runner.py
# 应该输出 0

# 确认新 import 存在
grep "from src.batch.recipe_helpers" src/batch/runner.py
# 应该看到 import 行
```

---

---

# 第一天下午：可靠性（P1）

> ⚠️ **修复 4、5、6 都改 service.py，有前后依赖**。请严格按顺序执行，每改完一个就 grep 确认。

---

## 修复 4：分离冷却计时器

**文件**：`src/core/service.py`

### 步骤 4.1：修改 __init__

```bash
grep -n "_last_recovery_time" src/core/service.py | head -5
```

找到 `self._last_recovery_time` 的初始化位置（通常在 `__init__` 中）。

**替换**：

```python
# 旧（找到这一行）：
self._last_recovery_time: Optional[float] = None

# 替换为这三行：
self._last_auto_recovery_time: Optional[float] = None
self._last_manual_recovery_time: Optional[float] = None
self._consecutive_recovery_failures: int = 0
```

### 步骤 4.2：修改 _auto_recover_in_place 的冷却逻辑

```bash
grep -n "_auto_recover_in_place" src/core/service.py | head -5
```

找到方法定义，然后找到冷却检查代码（通常在方法开头附近）。它看起来类似：

```python
        now = time.time()
        if self._last_recovery_time and (now - self._last_recovery_time) < 300:
            return False
```

**替换为**：

```python
        now = time.time()
        # 连续失败 3 次升级为长冷却，防止流量冲击
        if self._consecutive_recovery_failures >= 3:
            cooldown = 300
        elif self.settings.instance_id != "0":
            cooldown = 30   # batch 场景 30s
        else:
            cooldown = 300  # MCP 单实例保持 5 分钟
        if self._last_auto_recovery_time and (now - self._last_auto_recovery_time) < cooldown:
            logger.warning(f"Auto-recovery skipped: cooldown ({cooldown}s)")
            return False
```

然后在同一方法中找到 recovery **成功**后设置时间戳的地方：

```python
# 旧：
self._last_recovery_time = time.time()
# 替换为：
self._last_auto_recovery_time = time.time()
self._consecutive_recovery_failures = 0
```

然后找到 recovery **失败**的分支（通常是 `return False` 之前），添加：

```python
self._consecutive_recovery_failures += 1
```

### 步骤 4.3：修改 recover_session 的冷却逻辑

```bash
grep -n "async def recover_session" src/core/service.py
```

找到方法，找到冷却检查：

```python
# 旧：
if self._last_recovery_time and (now - self._last_recovery_time) < 300:
    return RecoveryResult(success=False, ...)

# 替换为：
if self._last_manual_recovery_time and (now - self._last_manual_recovery_time) < 60:
    return RecoveryResult(success=False, message="Manual recovery too soon")
```

成功后：

```python
# 旧：
self._last_recovery_time = time.time()
# 替换为：
self._last_manual_recovery_time = time.time()
```

### 步骤 4.4：添加 SESSION_KICKED 重置

```bash
grep -n "needs_recovery" src/core/service.py | head -10
```

找到 `run_locked` 方法中的 `elif diagnosis.needs_recovery:` 分支。在 `if await self._auto_recover_in_place():` **之前**添加：

```python
            # 被踢是外部事件，允许立即恢复
            if diagnosis.error_code == "SESSION_KICKED":
                self._last_auto_recovery_time = None
                self._consecutive_recovery_failures = 0
```
 修复 4.5：网络中断恢复策略 — Flash 逐行执行手册

> **定位**：插入第二轮（P1 可靠性），在修复 4（冷却计时器）之后、修复 5 之前执行。
> **依赖**：修复 1（error_classifier.py 必须已创建）、修复 2（recipe_helpers.py 必须已创建）
> **改动范围**：`recipe_helpers.py`（主要）、`runner.py`（recipe 调用处 + worker 暂停）
> **改动量**：recipe_helpers.py 新增约 80 行 + 修改约 20 行，runner.py 改约 15 行

---

## 核心设计思路（给执行者的背景）

**问题**：网络断开时，原来的恢复逻辑会 `refresh_page()`，但 refresh 在断网时会把 Playwright 页面导航到 `chrome-error://chromewebdata/`。这个状态下 `ensure_ready_page` 会认为 URL 不在 aizex 域名上 → 触发 `auto_recover` → recovery 也需要网络 → 死循环。

**正确策略**：
1. 检测到网络断开 → **不 refresh**
2. 等网络恢复（每 10 秒检查，最多等 5 分钟）
3. 网络恢复后用 `select_conversation(conversation_id)` 回到之前的会话
4. 用 `get_last_response()` 检查回复——AI 在后端生成不依赖客户端网络，断网期间大概率已生成完毕

**关键难点：如何判断 get_last_response 拿到的是当前请求的回复，还是上一轮的旧回复？**

解决方案：在发送消息**之前**，先快照当前页面上的最后一条回复（记录其文本前 200 字符 + 长度作为指纹）。网络恢复后 get_last_response 拿到的内容如果和快照一致 → 说明 AI 没有生成新回复（可能消息压根没发出去） → 标记失败。如果不一致 → 说明有新回复 → 可以使用。

---

## 执行步骤

---

### 步骤 4.5.1：在 recipe_helpers.py 中添加三个辅助函数

**文件**：`src/batch/recipe_helpers.py`

在文件中 `setup_session` 函数**之后**（文件末尾附近），添加以下三个新函数。**原样复制，不要修改**：

```python
# ═══════════════════════════════════════════════════════════════
# 修复 4.5 新增：网络中断恢复相关辅助函数
# ═══════════════════════════════════════════════════════════════

async def get_current_conversation_id(service) -> str:
    """从当前页面 URL 中提取 conversation_id。

    URL 格式示例：https://xxx.aizex.net/c/abc123-def456-...
    提取的 conversation_id：abc123-def456-...

    Returns: conversation_id 字符串，提取失败返回空字符串。
    """
    try:
        page = await service.engine.get_page()
        url = page.url or ""
        if '/c/' in url:
            # 从 /c/ 后面取到下一个 ? 或 / 或字符串结尾
            conv_id = url.split('/c/')[-1].split('?')[0].split('/')[0]
            if conv_id and len(conv_id) > 8:  # 基本合法性检查
                return conv_id
    except Exception:
        pass
    return ""


async def snapshot_last_response(service) -> str:
    """快照当前页面上的最后一条回复，用于后续判断是否有新回复。

    返回一个 "指纹" 字符串：前 200 字符 + "|" + 长度。
    如果拿不到，返回空字符串。
    """
    try:
        last = await service.get_last_response()
        if last.success and last.text:
            text = last.text
            return f"{text[:200]}|{len(text)}"
    except Exception:
        pass
    return ""


async def _wait_for_network(service, slot_id=-1, max_wait=300, interval=10):
    """等待网络恢复。

    使用 navigator.onLine 检测操作系统网络接口状态。
    注意：navigator.onLine 返回 True 不代表 Aizex 服务器一定可达，
    所以调用方在网络恢复后应该对 select_conversation 做重试。

    Args:
        service: AizexService 实例
        slot_id: 用于日志标识
        max_wait: 最大等待秒数（默认 300 = 5 分钟）
        interval: 检查间隔秒数（默认 10）

    Returns: True 表示网络恢复，False 表示超时仍未恢复。
    """
    waited = 0
    while waited < max_wait:
        await asyncio.sleep(interval)
        waited += interval
        try:
            page = await service.engine.get_page()
            # navigator.onLine 是浏览器原生 API，不触发页面导航
            is_online = await page.evaluate("navigator.onLine")
            if is_online:
                logger.info(f"[Slot {slot_id}] 网络恢复，等了 {waited}s")
                return True
        except Exception:
            # page 可能也不可用了，继续等
            pass
        logger.info(f"[Slot {slot_id}] 网络仍未恢复... ({waited}/{max_wait}s)")
    logger.warning(f"[Slot {slot_id}] 等待网络恢复超时 ({max_wait}s)")
    return False


async def _recover_after_network_restore(
    service, conversation_id, slot_id=-1, pre_send_snapshot=""
):
    """网络恢复后，回到原会话并尝试获取回复。

    流程：
    1. select_conversation 回到之前的会话（带重试）
    2. get_last_response 检查是否有新回复
    3. 对比 pre_send_snapshot 判断是否是新回复

    Args:
        service: AizexService 实例
        conversation_id: 之前的会话 ID
        slot_id: 日志标识
        pre_send_snapshot: 发送消息前的回复快照（来自 snapshot_last_response）

    Returns: ResponseResult（成功或失败）
    """
    from src.browser.actions import ResponseResult

    if not conversation_id:
        logger.warning(f"[Slot {slot_id}] 无 conversation_id，无法回到原会话")
        return ResponseResult(
            success=False, text="", is_partial=False,
            message="NETWORK_RECOVERED_NO_CONV_ID"
        )

    # ── select_conversation，带重试（navigator.onLine=true 不代表服务器可达） ──
    select_ok = False
    for attempt in range(3):
        try:
            result = await service.select_conversation(conversation_id, "")
            if result.success:
                select_ok = True
                break
            logger.warning(f"[Slot {slot_id}] select_conversation 失败 ({attempt+1}/3): "
                           f"{result.message}")
        except Exception as e:
            logger.warning(f"[Slot {slot_id}] select_conversation 异常 ({attempt+1}/3): {e}")
        await asyncio.sleep(5)

    if not select_ok:
        logger.warning(f"[Slot {slot_id}] 3 次 select_conversation 均失败")
        return ResponseResult(
            success=False, text="", is_partial=False,
            message="NETWORK_RECOVERED_SELECT_FAILED"
        )

    # 等页面加载稳定
    await asyncio.sleep(3)

    # ── get_last_response 并对比快照 ──
    try:
        last = await service.get_last_response()
    except Exception as e:
        logger.warning(f"[Slot {slot_id}] get_last_response 异常: {e}")
        return ResponseResult(
            success=False, text="", is_partial=False,
            message=f"NETWORK_RECOVERED_GET_FAILED: {e}"
        )

    if not last.success or not last.text:
        logger.warning(f"[Slot {slot_id}] 网络恢复后 get_last_response 无内容")
        return ResponseResult(
            success=False, text="", is_partial=False,
            message="NETWORK_RECOVERED_NO_CONTENT"
        )

    # 检查是否是错误内容
    if is_error_response(last.text):
        logger.warning(f"[Slot {slot_id}] 网络恢复后拿到的是错误内容: {last.text[:80]}")
        return ResponseResult(
            success=False, text=last.text, is_partial=False,
            message=f"NETWORK_RECOVERED_ERROR_CONTENT: {last.text[:100]}"
        )

    # ── 关键：对比快照判断是否是新回复 ──
    if pre_send_snapshot:
        current_snapshot = f"{last.text[:200]}|{len(last.text)}"
        if current_snapshot == pre_send_snapshot:
            # 指纹完全一致 → 这是发送前就已经存在的旧回复
            # 说明消息可能没有成功发出，或者 AI 还没来得及回复
            logger.warning(f"[Slot {slot_id}] 回复指纹与发送前一致，判断为旧回复，"
                           f"消息可能未成功发送")
            return ResponseResult(
                success=False, text="", is_partial=False,
                message="NETWORK_RECOVERED_STALE_RESPONSE"
            )
        else:
            logger.info(f"[Slot {slot_id}] 回复指纹变化，确认为新回复 "
                        f"({len(last.text)} 字符)")

    # 检查 is_partial
    if getattr(last, 'is_partial', False):
        logger.warning(f"[Slot {slot_id}] 网络恢复后回复标记为 partial")
        # partial 也返回，让调用方决定是否接受
        # 但标记 message 让调用方知道

    logger.info(f"[Slot {slot_id}] 网络中断恢复成功，获取到 {len(last.text)} 字符回复")
    return last
```

### 自检 4.5.1

```bash
python3 -c "
from src.batch.recipe_helpers import (
    get_current_conversation_id,
    snapshot_last_response,
    _wait_for_network,
    _recover_after_network_restore
)
print('✅ 四个辅助函数 import 正常')
"
```

---

### 步骤 4.5.2：修改 resilient_wait_and_get 的函数签名

**文件**：`src/batch/recipe_helpers.py`

找到 `resilient_wait_and_get` 的函数定义（应该在文件中部）：

```bash
grep -n "async def resilient_wait_and_get" src/batch/recipe_helpers.py
```

**原签名**：

```python
async def resilient_wait_and_get(service, timeout_sec, *, slot_id=-1):
```

**替换为**：

```python
async def resilient_wait_and_get(service, timeout_sec, *, slot_id=-1,
                                  conversation_id="", pre_send_snapshot=""):
```

同时更新 docstring（在函数签名下方）：

```python
    """等待回复，超时/网络断开/错误内容均有恢复路径。

    恢复策略（按优先级）：
    - 网络断开 → 不 refresh，等网络恢复，回到原会话取回复（修复 4.5）
    - 被踢 → 直接返回失败（不 refresh）
    - 超时/其他失败 → refresh → 再 wait(60s) → get_last_response
    - 错误内容 → refresh → 再 wait(60s) → get_last_response

    Args:
        service: AizexService 实例
        timeout_sec: 等待超时秒数
        slot_id: 用于日志标识
        conversation_id: 当前会话 ID（用于网络断开后回到原会话）
        pre_send_snapshot: 发送前的回复快照（用于判断回复是否是新的）
    """
```

### 自检 4.5.2

```bash
grep "conversation_id\|pre_send_snapshot" src/batch/recipe_helpers.py | head -5
# 应该看到函数签名中的新参数
```

---

### 步骤 4.5.3：修改 resilient_wait_and_get 的阶段 1（核心改动）

**文件**：`src/batch/recipe_helpers.py`

> ⚠️ **这是修复 4.5 的核心。原来的阶段 1 有三个分支（kicked → 直接返回 / 其他 → refresh 恢复）。现在变成四个分支（网络断开 → 等恢复 / kicked → 直接返回 / 其他 → refresh 恢复）。**

找到阶段 1 的代码。它目前长这样：

```python
    # ── 阶段 1：wait_and_get 失败 → 恢复 ──
    if not response.success:
        if is_kicked(response.message or ""):
            return response  # kicked 不做 refresh

        logger.warning(f"[Slot {slot_id}] wait 失败，尝试 refresh 恢复...")
        try:
            await service.refresh_page()
        except Exception:
            pass
        await asyncio.sleep(5)

        try:
            r2 = await service.wait_and_get(timeout_sec=60)
        except (TimeoutError, asyncio.TimeoutError):
            r2 = ResponseResult(success=False, text="", is_partial=False, message="二次超时")
        if r2.success and r2.text and not r2.is_partial and not is_error_response(r2.text):
            logger.info(f"[Slot {slot_id}] refresh 后恢复成功")
            return r2

        try:
            last = await service.get_last_response()
            if (last.success and last.text
                    and not getattr(last, 'is_partial', False)
                    and not is_error_response(last.text)):
                logger.info(f"[Slot {slot_id}] get_last_response 恢复成功 ({len(last.text)} 字符)")
                return last
        except Exception:
            pass
        return response  # 恢复失败
```

**把整个阶段 1**（从 `# ── 阶段 1` 注释到 `return response  # 恢复失败`）替换为：

```python
    # ── 阶段 1：wait_and_get 失败 → 按失败类型分流恢复 ──
    if not response.success:
        error_msg = response.message or ""

        # ── 1A（修复 4.5）：网络断开 → 不 refresh，等恢复后回到原会话 ──
        if ("DISCONNECTED" in error_msg
                or "net::ERR" in error_msg
                or "ERR_INTERNET" in error_msg
                or "ERR_NETWORK" in error_msg
                or "ERR_NAME_NOT_RESOLVED" in error_msg):
            logger.warning(f"[Slot {slot_id}] 检测到网络断开: {error_msg[:80]}")
            network_ok = await _wait_for_network(service, slot_id=slot_id)
            if network_ok and conversation_id:
                recovered = await _recover_after_network_restore(
                    service, conversation_id,
                    slot_id=slot_id,
                    pre_send_snapshot=pre_send_snapshot,
                )
                if recovered.success and recovered.text and not is_error_response(recovered.text):
                    return recovered
                # 恢复拿到了但内容有问题，记录原因
                logger.warning(f"[Slot {slot_id}] 网络恢复但取回复失败: "
                               f"{recovered.message}")
            elif network_ok and not conversation_id:
                logger.warning(f"[Slot {slot_id}] 网络恢复但无 conversation_id，"
                               f"尝试 refresh 恢复...")
                # 没有 conversation_id 时 fallthrough 到 1C 的 refresh 路径
            else:
                # 网络未恢复
                return ResponseResult(
                    success=False, text="", is_partial=False,
                    message=f"NETWORK_TIMEOUT: 等待网络恢复超时"
                )

            # 如果走到这里：网络恢复了但 conversation_id 恢复失败
            # 继续 fallthrough 到 1C 尝试 refresh

        # ── 1B：被踢 → 不 refresh，直接返回 ──
        elif is_kicked(error_msg):
            return response

        # ── 1C：其他失败 → refresh 恢复（原有逻辑） ──
        if not is_kicked(error_msg):
            # 注意：1A fallthrough 也会走到这里
            logger.warning(f"[Slot {slot_id}] wait 失败，尝试 refresh 恢复...")
            try:
                await service.refresh_page()
            except Exception:
                pass
            await asyncio.sleep(5)

            try:
                r2 = await service.wait_and_get(timeout_sec=60)
            except (TimeoutError, asyncio.TimeoutError):
                r2 = ResponseResult(success=False, text="", is_partial=False,
                                    message="二次超时")
            if r2.success and r2.text and not r2.is_partial and not is_error_response(r2.text):
                logger.info(f"[Slot {slot_id}] refresh 后恢复成功")
                return r2

            try:
                last = await service.get_last_response()
                if (last.success and last.text
                        and not getattr(last, 'is_partial', False)
                        and not is_error_response(last.text)):
                    logger.info(f"[Slot {slot_id}] get_last_response 恢复成功 "
                                f"({len(last.text)} 字符)")
                    return last
            except Exception:
                pass

        return response  # 所有恢复路径都失败
```

> ⚠️ **关键理解**：
>
> 1. **1A（网络断开）**：不 refresh。等网络恢复 → select_conversation 回到原会话 → get_last_response。如果 select_conversation 失败或 get_last_response 是旧回复，fallthrough 到 1C 做 refresh 尝试。
>
> 2. **1B（被踢）**：直接返回，不做任何恢复。和原来一样。
>
> 3. **1C（其他失败 + 1A fallthrough）**：refresh → wait(60s) → get_last_response。和原来一样。注意 1A 失败时会 fallthrough 到这里做最后尝试。
>
> 4. **网络断开的检测关键词**：`DISCONNECTED`、`net::ERR`、`ERR_INTERNET`、`ERR_NETWORK`、`ERR_NAME_NOT_RESOLVED`。这些是 Playwright/Chromium 在网络不可用时抛出的错误消息中的关键字。如果你的代码中 wait_and_get 抛的错误消息格式不同，需要调整。先 grep 一下：
>    ```bash
>    grep -rn "DISCONNECTED\|net::ERR\|ERR_INTERNET" src/
>    ```
>    看看项目中是否已有对这些关键词的处理，确认格式一致。

### 自检 4.5.3

```bash
# 确认阶段 1 有三个分支
grep -n "1A.*网络断开\|1B.*被踢\|1C.*其他失败" src/batch/recipe_helpers.py
# 应该看到三行注释

# 确认 _wait_for_network 被调用
grep "_wait_for_network" src/batch/recipe_helpers.py
# 应该看到定义和调用

# 确认 _recover_after_network_restore 被调用
grep "_recover_after_network_restore" src/batch/recipe_helpers.py
# 应该看到定义和调用

# 语法检查
python3 -c "from src.batch.recipe_helpers import resilient_wait_and_get; print('✅ OK')"
```

---

### 步骤 4.5.4：修改三个 recipe 的调用方式

**文件**：`src/batch/runner.py`

> 每个 recipe 在调用 `resilient_wait_and_get` 之前，需要：
> 1. 获取当前 conversation_id
> 2. 快照当前最后一条回复
> 3. 把这两个值传给 resilient_wait_and_get

#### 4.5.4a：更新 runner.py 的 import

```bash
grep -n "from src.batch.recipe_helpers" src/batch/runner.py
```

在已有的 import 行中添加新导入：

```python
# 旧：
from src.batch.recipe_helpers import resilient_send, resilient_wait_and_get, setup_session

# 替换为：
from src.batch.recipe_helpers import (
    resilient_send, resilient_wait_and_get, setup_session,
    get_current_conversation_id, snapshot_last_response,
)
```

#### 4.5.4b：在每个 recipe 中，`resilient_send` 成功后、`resilient_wait_and_get` 之前，插入 5 行

在三个 recipe（`recipe_upload_and_process`、`recipe_prompt_only`、`recipe_textbook`）中，找到调用 `resilient_wait_and_get` 的地方。在它**之前**插入：

```python
    # ── 获取会话信息（供网络断开恢复用） ──
    conversation_id = await get_current_conversation_id(service)
    pre_send_snapshot = await snapshot_last_response(service)
```

然后把 `resilient_wait_and_get` 的调用改为传入这两个参数：

```python
    # 旧：
    response = await resilient_wait_and_get(service, config.timeout_sec, slot_id=slot_id)

    # 替换为：
    response = await resilient_wait_and_get(
        service, config.timeout_sec, slot_id=slot_id,
        conversation_id=conversation_id,
        pre_send_snapshot=pre_send_snapshot,
    )
```

> ⚠️ **注意 recipe_textbook 的特殊情况**：它有多轮对话循环。conversation_id 和 snapshot 应该在**每一轮 send 之后、wait 之前**都更新一次，不是只在函数开头获取一次。具体来说：
>
> ```python
> # recipe_textbook 的循环内部，每次 send 后：
> for i, prompt in enumerate(prompts):
>     result = await resilient_send(service, prompt, slot_id=slot_id)
>     if not result.success:
>         ...
>
>     # ★ 每轮都更新会话信息
>     conversation_id = await get_current_conversation_id(service)
>     pre_send_snapshot = await snapshot_last_response(service)
>
>     response = await resilient_wait_and_get(
>         service, config.timeout_sec, slot_id=slot_id,
>         conversation_id=conversation_id,
>         pre_send_snapshot=pre_send_snapshot,
>     )
>     ...
> ```
>
> 但对于 `recipe_upload_and_process` 和 `recipe_prompt_only`，它们只有一次 send + wait，所以在 send 后获取一次就行。

#### 4.5.4c：关于 snapshot 的时机

> ⚠️ **重要时序**：`snapshot_last_response` 必须在 `resilient_send` **成功之后**调用，不是之前。原因：
>
> - 如果在 send 之前调用，快照的是上一轮的最后回复。
> - 如果在 send 之后调用（但在 wait 之前），send 已经成功发出了消息，但 AI 还没回复，此时页面上的最后回复仍然是上一轮的。这正好是我们要的——send 之前的"基线"。
> - 如果 AI 回复极快（send 后几百毫秒就回了），snapshot 可能拿到新回复。但这不影响——snapshot 拿到新回复说明 AI 已经回了，后续 wait_and_get 也会正常拿到，不会走到网络恢复流程。
>
> 所以时序是：`send → snapshot → wait_and_get`，这是对的。

### 自检 4.5.4

```bash
# 确认三个 recipe 都传了 conversation_id
grep -c "conversation_id=conversation_id" src/batch/runner.py
# 应该输出 >= 3（三个 recipe 各一处，recipe_textbook 循环内可能多次）

# 确认 import 更新了
grep "get_current_conversation_id\|snapshot_last_response" src/batch/runner.py
# 应该看到 import 和调用

# 语法检查
python3 -c "import src.batch.runner; print('✅ runner.py OK')"
```

---

### 步骤 4.5.5：Worker 层面网络暂停

**文件**：`src/batch/runner.py`

> 检测到网络断开后，worker 不应该继续从队列取新任务（取了也会白白失败）。

找到 `_worker` 方法中 recipe 执行后的重试逻辑（修复 7 添加的代码）。在 `if record.status == "failed"` 分支中，**在现有重试逻辑之前**，添加网络暂停：

```bash
grep -n "record.status.*failed.*attempt.*MAX_TASK_RETRIES" src/batch/runner.py
```

找到这段代码（修复 7 添加的）：

```python
        if record.status == "failed" and attempt < MAX_TASK_RETRIES:
            if "SESSION_KICKED" in (record.error or ""):
                retry_delay = 60
            else:
                retry_delay = 30
            ...
```

**替换为**（加了网络暂停分支）：

```python
        if record.status == "failed" and attempt < MAX_TASK_RETRIES:
            error_str = record.error or ""

            # ── 网络断开：等网络恢复再重试 ──
            if ("NETWORK_TIMEOUT" in error_str
                    or "DISCONNECTED" in error_str
                    or "net::ERR" in error_str
                    or "NETWORK_RECOVERED" in error_str):
                logger.warning(f"[Slot {slot_id}] 网络问题导致失败，"
                               f"等待网络恢复后再重试...")
                from src.batch.recipe_helpers import _wait_for_network
                network_ok = await _wait_for_network(service, slot_id=slot_id)
                if not network_ok:
                    logger.error(f"[Slot {slot_id}] 网络未恢复，停止重试")
                    self.history.append(record)
                    last_task_end = time.time()
                    continue  # 不重试了，记录失败
                retry_delay = 10  # 网络恢复后短暂等待即可
            elif "SESSION_KICKED" in error_str:
                retry_delay = 60
            else:
                retry_delay = 30

            logger.info(f"[Slot {slot_id}] 失败，{retry_delay}s 后重试 "
                        f"({attempt+1}/{MAX_TASK_RETRIES})")
            await asyncio.sleep(retry_delay)
            await self._queue.put((file_path, attempt + 1))
            last_task_end = time.time()
            continue
```

### 自检 4.5.5

```bash
# 确认 worker 中有网络暂停逻辑
grep "NETWORK_TIMEOUT\|_wait_for_network" src/batch/runner.py
# 应该看到检测和调用

# 语法检查
python3 -c "import src.batch.runner; print('✅ runner.py OK')"
```

---

### 步骤 4.5.6：同步更新 MCP 路径（可选，推荐）

**文件**：`src/mcp_server/server.py`

> 修复 6.5c 中 `aizex_wait_and_get` 的超时恢复用的是 refresh。如果超时的原因是网络断开，refresh 同样会导致 chrome-error://。可以在 6.5c 的 except 分支中也加网络断开检测。

在 `aizex_wait_and_get` 的 `except (TimeoutError, asyncio.TimeoutError)` 分支中，在 `await service.refresh_page()` **之前**，添加网络检测：

```python
        # 先检查是否是网络问题
        is_network_issue = False
        try:
            page = await service.engine.get_page()
            is_online = await page.evaluate("navigator.onLine")
            if not is_online:
                is_network_issue = True
                logger.warning("aizex_wait_and_get: 网络离线，等待恢复...")
                # 简单等待，MCP 路径不做复杂恢复（让 agent 自行决策）
                for _ in range(30):  # 最多等 5 分钟
                    await asyncio.sleep(10)
                    is_online = await page.evaluate("navigator.onLine")
                    if is_online:
                        logger.info("aizex_wait_and_get: 网络恢复")
                        break
        except Exception:
            pass

        if is_network_issue:
            # 网络问题：不 refresh，直接 get_last_response
            try:
                last = await service.get_last_response()
                if last.success and last.text and len(last.text) > 100:
                    from src.core.error_classifier import is_error_response
                    if not is_error_response(last.text):
                        recovered_text = last.text
                        recovered = True
            except Exception:
                pass
        else:
            # 非网络问题：走原来的 refresh 恢复（修复 6.5c 的代码）
            try:
                await service.refresh_page()
                await asyncio.sleep(3)
                last = await service.get_last_response()
                if last.success and last.text and len(last.text) > 100:
                    from src.core.error_classifier import is_error_response
                    if not is_error_response(last.text):
                        recovered_text = last.text
                        recovered = True
            except Exception as recovery_err:
                logger.warning(f"aizex_wait_and_get: refresh recovery failed: {recovery_err}")
```

> ⚠️ 这会让修复 6.5c 的恢复逻辑变长。如果你觉得 MCP 路径的改动太多了，**可以跳过这一步**——MCP 场景下 agent 可以自己重试，不像 batch 那么关键。

---

---

## 完整自检

```bash
# ═══════════════════════════════════
# 1. 语法检查
# ═══════════════════════════════════
python3 -c "
from src.batch.recipe_helpers import (
    resilient_send, resilient_wait_and_get, setup_session,
    get_current_conversation_id, snapshot_last_response,
    _wait_for_network, _recover_after_network_restore,
)
print('✅ recipe_helpers 所有函数 import 正常')
"

python3 -c "import src.batch.runner; print('✅ runner.py OK')"

# ═══════════════════════════════════
# 2. 确认关键函数存在
# ═══════════════════════════════════
echo "--- recipe_helpers.py ---"
grep -c "async def get_current_conversation_id" src/batch/recipe_helpers.py
grep -c "async def snapshot_last_response" src/batch/recipe_helpers.py
grep -c "async def _wait_for_network" src/batch/recipe_helpers.py
grep -c "async def _recover_after_network_restore" src/batch/recipe_helpers.py
# 每个应该输出 1

echo "--- resilient_wait_and_get 签名 ---"
grep "conversation_id.*pre_send_snapshot" src/batch/recipe_helpers.py
# 应该看到函数签名

echo "--- runner.py recipe 调用 ---"
grep -c "conversation_id=conversation_id" src/batch/runner.py
# 应该 >= 3

echo "--- runner.py worker 网络暂停 ---"
grep -c "NETWORK_TIMEOUT" src/batch/runner.py
# 应该 >= 1

# ═══════════════════════════════════
# 3. 逻辑验证（mock 测试）
# ═══════════════════════════════════
python3 -c "
from src.batch.recipe_helpers import snapshot_last_response, _recover_after_network_restore

# 测试快照指纹格式
text = 'Hello world! This is a test response.'
fingerprint = f'{text[:200]}|{len(text)}'
assert '|' in fingerprint
assert fingerprint.endswith(str(len(text)))
print(f'指纹格式正确: {fingerprint}')

print('✅ 逻辑验证通过')
"
```

---


## 修复 5：轻量 _short_lock_check

**文件**：`src/core/service.py`

### 步骤 5.1：定位方法

```bash
grep -n "_short_lock_check" src/core/service.py
```

### 步骤 5.2：替换整个方法体

找到 `async def _short_lock_check(self)` 的完整方法。把整个方法体替换为：

```python
    async def _short_lock_check(self) -> tuple:
        """轻量级检查，不触发导航或 recovery。"""
        async with self._lock:
            try:
                # 只获取 page，不做 ensure_ready_page
                if not self.engine.is_started():
                    return False, None
                page = await self.engine.get_page()

                # 快速 URL 检查（不导航）
                url = page.url or ""
                if not url or url == "about:blank":
                    return False, None

                is_gen, _ = await self.actions._has_immediate_generation_signal(page)
                text = await self.actions._peek_last_response_text(page)
                return is_gen, text
            except Exception:
                return False, None
```

> ⚠️ **关键变化**：原代码中有 `await self.ensure_ready_page()` 或类似调用。新代码**移除了这个调用**，只做最轻量的页面状态检查。这是为了防止在 AI 生成过程中触发 recovery。

### 自检 5

```bash
grep -A 3 "_short_lock_check" src/core/service.py | head -10
# 确认方法内没有 ensure_ready_page
grep "ensure_ready_page" src/core/service.py | grep "_short_lock_check"
# 应该输出 0 行
```

---

## 修复 6：_apply_recovery_result + startup 简化

**文件**：`src/core/service.py`

> ⚠️ **这个修复分三步**：(a) 新建 _apply_recovery_result 方法，(b) 在 _auto_recover_in_place 和 recover_session 中替换重复的善后代码，(c) 简化 startup。

### 步骤 6.1：新建 _apply_recovery_result 方法

在 service.py 中找一个合适的位置（建议放在 `_auto_recover_in_place` 方法之前），添加整个新方法：

```python
    async def _apply_recovery_result(self, result) -> bool:
        """统一处理 recovery 成功后的善后。返回 True 表示 session 已就绪。"""
        self.settings.update_base_url(result.new_base_url)
        self.session_store.set_active_base_url(result.new_base_url)
        if result.cookies:
            self.session_store.save_cookies(result.cookies)
        if result.credits:
            from src.core.session_store import CreditInfo
            import datetime as dt
            credit_info = CreditInfo(
                standard_used=result.credits.get("standard_used", 0.0),
                standard_total=result.credits.get("standard_total", 0.0),
                premium_used=result.credits.get("premium_used", 0.0),
                premium_total=result.credits.get("premium_total", 0.0),
                fetched_at=dt.datetime.now().isoformat()
            )
            self.session_store.update_credits(credit_info)

        if result.browser_context and result.browser_page and result.playwright_instance:
            await self.engine.adopt_context(
                new_context=result.browser_context,
                new_page=result.browser_page,
                new_playwright=result.playwright_instance,
            )
            self._session_valid = True
            try:
                ctx = await self.engine.get_context()
                all_cookies = await ctx.cookies()
                if all_cookies:
                    self.session_store.save_cookies(all_cookies)
            except Exception as e:
                logger.warning(f"Failed to save cookies from new context: {e}")
            return True
        return False
```

### 步骤 6.2：替换 _auto_recover_in_place 中的善后代码

在 `_auto_recover_in_place` 方法中，找到 recovery 成功后的善后代码块（约 30 行，包含 `settings.update_base_url`、`session_store.set_active_base_url`、`engine.adopt_context` 等）。

**把这整块**（从 `self.settings.update_base_url(...)` 到善后结束）替换为：

```python
            if await self._apply_recovery_result(result):
                self._last_auto_recovery_time = time.time()
                self._consecutive_recovery_failures = 0
                return True
            return False
```

### 步骤 6.3：替换 recover_session 中的善后代码

同样，在 `recover_session` 方法中找到类似的 30 行善后代码，替换为：

```python
            if await self._apply_recovery_result(result):
                self._last_manual_recovery_time = time.time()
                return RecoveryResult(success=True, ...)
            return RecoveryResult(success=False, message="apply_recovery_result failed")
```

> ⚠️ **注意**：`RecoveryResult` 的构造参数可能和你项目里的不完全一样。保留原代码中 `RecoveryResult` 构造函数使用的参数，只把善后逻辑替换为 `_apply_recovery_result` 调用。

### 步骤 6.4：简化 startup

```bash
grep -n "async def startup" src/core/service.py
```

找到 startup 方法。在 `await self.engine.start()` 之后，找到处理 `self.settings.instance_id != "0"` 的分支。

**替换**这个分支：

```python
        # 非默认实例：跳过 cookies/导航，直接 recovery 进 pool
        if self.settings.instance_id != "0":
            logger.info(f"Startup: instance {self.settings.instance_id}, "
                        f"direct recovery to pool #{self.settings.pool_index}")
            result = await self._recovery.recover(timeout_sec=120)
            if result.success and await self._apply_recovery_result(result):
                self.state.transition_to(AizexStatus.READY)
                return
            self._session_valid = False
            self.state.transition_to(AizexStatus.READY)
            logger.warning(f"Startup: instance {self.settings.instance_id} recovery failed")
            return
```

> 这替换了原来的"注入旧 cookies → goto 旧 URL → sleep 3s → auto_recover"路径，直接走 recovery。

### 自检 6

```bash
# 确认新方法存在
grep -n "_apply_recovery_result" src/core/service.py
# 应该看到方法定义和至少 2 处调用

# 确认旧的善后代码已删除（不应再在 _auto_recover_in_place 和 recover_session 中看到 adopt_context）
# 但 _apply_recovery_result 内部应该有 adopt_context
grep "adopt_context" src/core/service.py
# 应该只在 _apply_recovery_result 内出现（1 处）

# 语法检查
python3 -c "import src.core.service; print('✅ service.py OK')"
```

---
## 修复 6.1：MCP 单实例启动优化 — Flash 逐行执行手册

> **定位**：修复 6 的延伸。修复 6 让 batch 实例跳过了"注入 cookies → 导航旧 URL"直接 recovery。修复 6.1 优化 MCP 单实例（`instance_id == "0"`）走同样策略：先快速验证 cookies 是否有效，无效就立即 recovery，不浪费 10 秒在无用的导航上。
> **依赖**：修复 6 必须已完成（`_apply_recovery_result` 方法必须已存在）
> **在执行序列中的位置**：修复 6 之后、修复 6.5b 之前
> **改动文件**：`src/core/service.py`（仅 startup 方法）
> **改动量**：约 25 行替换
> **风险**：低——只改 startup 流程，不影响运行时行为

---

### 问题分析（给执行者的背景）

当前 MCP 单实例的 startup 流程：

```
1. engine.start()                              ← 必须
2. context.add_cookies(旧 cookies)              ← 可能已过期
3. page.goto(旧聊天 URL)                        ← 带着废 cookies 导航
4. 等待 3-5 秒                                  ← 浪费时间
5. 被重定向到 https://aizex.net/plusPool         ← 服务端不认 cookies
6. ensure_ready_page 判定 URL 不对               ← 标记不健康
7. 触发 _auto_recover_in_place                  ← 开第二个浏览器做 recovery
8. recovery 成功 → 替换掉第一个浏览器            ← 终于能用了
```

步骤 2-6 全是浪费（约 10 秒）。如果 cookies 有效，步骤 3 会直接成功进入聊天页面，不需要 recovery。所以优化策略是：

```
1. engine.start()
2. context.add_cookies(旧 cookies)
3. page.goto(旧聊天 URL) + 快速检测（3 秒超时）
4. 如果 URL 仍在聊天页面 → ✅ cookies 有效，startup 完成
5. 如果被重定向/URL 不对 → cookies 无效，立即 recovery（跳过等待）
```

---

### 执行步骤

### 步骤 6.1.1：定位 startup 方法中的 MCP 路径

**文件**：`src/core/service.py`

```bash
grep -n "async def startup" src/core/service.py
```

找到 startup 方法。修复 6 已经在方法中添加了 batch 路径的快速分支：

```python
        # 非默认实例：跳过 cookies/导航，直接 recovery 进 pool
        if self.settings.instance_id != "0":
            ...  # 修复 6 的代码
            return
```

在这个 if 分支**之后**，就是 MCP 单实例（`instance_id == "0"`）的代码路径。它看起来大致类似：

```python
        # 默认实例走原有路径
        # ... 注入 cookies ...
        # ... page.goto(nav_url) ...
        # ... await asyncio.sleep(3) ...
        # ... 检查登录状态 ...
        # ... 如果不健康，触发 recovery ...
```

### 步骤 6.1.2：查看当前 MCP 路径的完整代码

```bash
grep -n "instance_id" src/core/service.py | head -20
```

找到 startup 中 `instance_id == "0"`（或 `else` 分支）后续的代码。用 sed 看完整内容：

```bash
# 假设 batch 分支的 return 在 LINE_A，用它之后的 50 行来看 MCP 路径
sed -n 'LINE_A,+50p' src/core/service.py
```

你需要找到以下代码段（可能变量名不同，但结构类似）：

```python
        # cookies 注入
        cookies = self.session_store.load_cookies()
        if cookies:
            ctx = await self.engine.get_context()
            await ctx.add_cookies(cookies)

        # 导航到旧 URL
        nav_url = self.session_store.get_active_base_url() or self.settings.base_url
        page = await self.engine.get_page()
        await page.goto(nav_url, ...)
        await asyncio.sleep(3)  # ← 这就是浪费的 3 秒

        # 检查状态
        # ... 各种检查 ...
        # 如果不健康 → _auto_recover_in_place
```

### 步骤 6.1.3：替换 MCP 路径

**把从 cookies 注入到首次 recovery 触发之间的代码替换为**：

```python
        # ── 默认实例（MCP 单实例）启动 ──
        # 策略：先尝试 cookies + 导航（可能 cookies 仍有效），
        #       快速检测（3s）是否成功，失败就立即 recovery，不浪费时间等待。
        logger.info("Startup: MCP instance, trying cookies first...")

        cookies_valid = False
        try:
            # 注入旧 cookies
            cookies = self.session_store.load_cookies()
            if cookies:
                ctx = await self.engine.get_context()
                await ctx.add_cookies(cookies)

            # 导航到旧 URL
            nav_url = self.session_store.get_active_base_url() or self.settings.base_url
            if nav_url:
                page = await self.engine.get_page()
                try:
                    await page.goto(nav_url, timeout=8000, wait_until="domcontentloaded")
                except Exception as nav_err:
                    logger.warning(f"Startup: navigation failed: {nav_err}")

                # 快速检测：URL 是否仍在聊天页面
                await asyncio.sleep(1)
                current_url = page.url or ""
                logger.info(f"Startup: after navigation, URL = {current_url[:80]}")

                # 判断 cookies 是否生效
                # 成功标志：URL 包含 /c/（在聊天页面）或包含 chat 等预期路径
                # 失败标志：被重定向到 plusPool、login、或非预期 URL
                if ('/c/' in current_url
                        or '/chat' in current_url
                        or current_url.rstrip('/') == nav_url.rstrip('/')):
                    cookies_valid = True
                    logger.info("Startup: cookies valid, session restored")
                elif ('plusPool' in current_url
                        or 'login' in current_url
                        or 'auth' in current_url
                        or current_url == 'about:blank'):
                    logger.warning(f"Startup: cookies invalid, redirected to {current_url[:60]}")
                else:
                    # URL 不确定，做一次更仔细的检查
                    logger.info(f"Startup: URL unclear ({current_url[:60]}), "
                                f"checking page health...")
                    try:
                        # 尝试一次轻量的 pre_check 判断
                        if hasattr(self, '_sentinel') and self._sentinel:
                            diag = await self._sentinel.pre_check(page)
                            if diag.healthy:
                                cookies_valid = True
                                logger.info("Startup: pre_check healthy, cookies valid")
                            else:
                                logger.warning(f"Startup: pre_check unhealthy: {diag.issues}")
                        else:
                            # 没有 sentinel，保守认为无效
                            pass
                    except Exception:
                        pass
            else:
                logger.info("Startup: no saved URL, skipping navigation")

        except Exception as e:
            logger.warning(f"Startup: cookies/navigation attempt failed: {e}")

        if cookies_valid:
            # cookies 有效，session 已恢复，直接就绪
            self._session_valid = True
            self.state.transition_to(AizexStatus.READY)
            logger.info("Startup: MCP instance ready (cookies path)")
            return

        # cookies 无效或导航失败 → 立即 recovery（不再等待）
        logger.info("Startup: cookies invalid, going to recovery...")
        try:
            result = await self._recovery.recover(timeout_sec=120)
            if result.success and await self._apply_recovery_result(result):
                self.state.transition_to(AizexStatus.READY)
                logger.info("Startup: MCP instance ready (recovery path)")
                return
        except Exception as e:
            logger.warning(f"Startup: recovery failed: {e}")

        # recovery 也失败了
        self._session_valid = False
        self.state.transition_to(AizexStatus.READY)
        logger.warning("Startup: MCP instance started with invalid session")
```

> ⚠️ **几个需要注意的地方**：
>
> 1. **`page.goto` 的 timeout 设为 8000ms（8秒）**：比原来的默认 30s 短很多。如果 cookies 无效，服务端通常在 2-3 秒内就会重定向，不需要等 30 秒。
>
> 2. **`wait_until="domcontentloaded"`**：比默认的 `"load"` 更快返回。我们只需要知道 URL 是什么，不需要等页面完全加载。
>
> 3. **URL 判断逻辑**：
>    - `/c/` 在 URL 中 → 在聊天页面 → cookies 有效
>    - `plusPool` / `login` / `auth` 在 URL 中 → 被踢回登录 → cookies 无效
>    - 其他 URL → 不确定，用 sentinel.pre_check 做一次检查
>
> 4. **如果你的项目中 URL 格式不同**：先手动检查一下正常聊天页面的 URL 长什么样，被踢回登录页面的 URL 长什么样，调整上面的判断条件。用这个命令：
>    ```bash
>    grep -rn "plusPool\|/c/\|/chat" src/ | head -20
>    ```
>
> 5. **`_apply_recovery_result`**：这是修复 6 新建的方法，必须已存在。如果修复 6 没做完就别做 6.1。
>
> 6. **原来的代码中可能还有其他逻辑**（比如 auth_check、login 流程等）。如果原代码在 cookies 注入后有复杂的 auth 检查逻辑，需要保留作为 `cookies_valid` 判断的一部分。上面的代码用 URL 检查作为快速判断，如果你的项目有更可靠的 auth 检查方法（比如检查页面上的用户名元素），可以替换 URL 判断部分。

### 步骤 6.1.4：删除原来的冗余代码

替换完成后，确认以下代码**已经不存在**（被替换掉了）：

```bash
# 不应该再有无条件的 3-5 秒 sleep（startup 中 cookies 注入后的）
grep -n "asyncio.sleep(3)\|asyncio.sleep(5)" src/core/service.py | grep -i "startup\|cookie\|nav"
# 如果还有，检查是否在 startup 方法内，如果是就确认已被替换
```

### 自检 6.1

```bash
# 确认 startup 中有快速检测逻辑
grep -n "cookies_valid\|cookies invalid.*recovery\|cookies valid.*restored" src/core/service.py
# 应该看到 3-4 行

# 确认 startup 中有 _apply_recovery_result 调用（MCP 路径）
grep -n "_apply_recovery_result" src/core/service.py
# 应该看到至少 3 处：方法定义 + batch 路径调用 + MCP 路径调用

# 确认 goto 超时是 8000ms
grep "timeout=8000" src/core/service.py
# 应该看到 1 处

# 语法检查
python3 -c "import src.core.service; print('✅ service.py OK')"
```

---

### 效果对比

| | 旧路径（cookies 无效时） | 新路径（cookies 无效时） |
|---|---|---|
| cookies 注入 | ✅ 200ms | ✅ 200ms |
| page.goto | 等 30s 超时或重定向 | 等 ≤8s，1s 后检测 URL |
| 等待 | sleep(3) 额外等 3 秒 | 无额外等待 |
| 检测 | ensure_ready_page 全量检查 | 快速 URL 检查 |
| recovery | 终于开始 | 立即开始 |
| **总耗时** | **~15-20 秒 + recovery 时间** | **~3 秒 + recovery 时间** |

| | 旧路径（cookies 有效时） | 新路径（cookies 有效时） |
|---|---|---|
| 总耗时 | ~8 秒（含 sleep(3)） | ~3 秒（URL 检查后直接就绪） |

---

### 修改影响矩阵（追加）

| 修复 | 涉及文件 | 改动行数 | 风险 | 依赖 |
|------|---------|---------|------|------|
| 6.1 MCP 启动优化 | 改 `service.py` startup | ~25 替换 | 低 | 依赖修复 6 |

---



## 修复 6.5b：check_and_recover_response 迁移（1 行改动）

**文件**：`src/core/service.py`

> 这是最简单的修复。如果你在修复 1c 中已经处理了，跳过这一步。

### 步骤 6.5b.1：定位

```bash
grep -n "check_and_recover_response" src/core/service.py
```

### 步骤 6.5b.2：确认 import 已存在

```bash
grep "from src.core.error_classifier import" src/core/service.py
```

如果只有 `is_kicked`，ok。如果没有，添加 `from src.core.error_classifier import is_kicked`。

### 步骤 6.5b.3：替换

在 `check_and_recover_response` 方法内，找到：

```python
        if self._is_kicked_response(text):
```

替换为：

```python
        if is_kicked(text):
```

### 自检 6.5b

```bash
grep "_is_kicked_response" src/core/service.py
# 应该输出 0 行（方法定义和所有调用都已删除/替换）
```

---

## 修复 6.5a：error_fields_from_exception 改造（⚠️ 需要审核）

**文件**：`src/mcp_server/server.py`（或 `server.py`，取决于项目结构）

> ⚠️ **这个函数比较长。核心改动是在"阶段 1"和"阶段 3"之间插入"阶段 2"，然后删除阶段 3 中已被阶段 2 覆盖的 elif 分支。**

### 步骤 6.5a.1：定位函数

```bash
grep -n "def error_fields_from_exception" src/mcp_server/server.py
```

记住行号 LINE_START。然后查看函数全貌：

```bash
sed -n 'LINE_START,+80p' src/mcp_server/server.py
```

### 步骤 6.5a.2：理解原函数结构

原函数大致结构是：

```python
def error_fields_from_exception(e: Exception) -> Dict[str, Any]:
    from src.core.errors import AizexError, ErrorCode
    
    error_code = "UNKNOWN"
    recoverable = False
    suggested_action = "..."
    
    # 阶段 1：AizexError.details 直接映射
    if isinstance(e, AizexError) and e.details:
        for code in ErrorCode:
            if code.value == e.details:
                error_code = code.value
                break
        # ... 然后一大串 if/elif 映射 error_code → recoverable + suggested_action
    
    # 阶段 3（目前叫 else 或 elif）：字符串匹配
    error_msg = str(e).lower()
    if "其他地方登录" in error_msg or "session kicked" in error_msg ...:
        error_code = "SESSION_KICKED"
        ...
    elif "browser has been closed" in error_msg:
        ...
    elif "timeout" in error_msg:
        ...
    # ... 更多 elif
    
    return { "error_code": ..., "recoverable": ..., "suggested_action": ... }
```

### 步骤 6.5a.3：添加 import

在函数内部（或文件顶部）添加：

```python
from src.core.error_classifier import classify_response, ResponseCategory
```

### 步骤 6.5a.4：在阶段 1 之后、阶段 3 之前插入阶段 2

在 AizexError.details 映射完成后（如果 error_code 仍是 "UNKNOWN"），在进入字符串匹配之前，插入：

```python
    # ── 阶段 2（新增）：ErrorClassifier 对异常消息做文本分类 ──
    if error_code == "UNKNOWN":
        error_msg_raw = str(e)
        cat, kw, conf = classify_response(error_msg_raw)

        if cat == ResponseCategory.SESSION_KICKED and conf >= 0.5:
            return {
                "error_code": "SESSION_KICKED",
                "recoverable": False,
                "suggested_action": "call aizex_recover_session or wait for manual recovery",
            }
        elif cat == ResponseCategory.RATE_LIMITED and conf >= 0.5:
            return {
                "error_code": "SEND_COOLDOWN",
                "recoverable": True,
                "suggested_action": "wait 15 seconds and retry",
            }
        elif cat == ResponseCategory.NETWORK_ERROR and conf >= 0.5:
            return {
                "error_code": "PAGE_NAVIGATION_LOST",
                "recoverable": True,
                "suggested_action": "service will attempt automatic navigation recovery",
            }
```

### 步骤 6.5a.5：删除阶段 3 中已被覆盖的 elif 分支

在阶段 3 的字符串匹配中，找到以下 elif 分支并**删除**它们（因为阶段 2 已经覆盖了中文关键词）：

需要删除的分支（搜索这些关键字定位）：
- `"其他地方登录"` 相关的 elif
- `"session kicked"` 相关的 elif
- `"登录态异常"` 相关的 elif
- `"重新登录"` 相关的 elif
- `"号池重进"` 相关的 elif
- `"session expired"` 相关的 elif
- `"请求过于频繁"` 相关的 elif（如果有的话）
- `"网络异常"` 相关的 elif（如果有的话）

**保留**的分支（这些是非内容类异常，ErrorClassifier 不处理）：
- `"browser has been closed"` → PAGE_NAVIGATION_LOST
- `"closed"` → PAGE_NAVIGATION_LOST
- `"timeout"` / `"超时"` → TIMEOUT
- `"cloudflare"` / `"challenge"` → CLOUDFLARE_BLOCKED
- `"cooldown"` / `"过快"` → SEND_COOLDOWN
- `"login"` / `"authenticate"` → LOGIN_REQUIRED

### 步骤 6.5a.6：提取 _map_error_code_to_fields（可选，推荐）

如果阶段 1 中有一大串 `if error_code == "SESSION_KICKED": ...` 的映射，可以提取为独立函数：

```python
def _map_error_code_to_fields(error_code: str) -> Dict[str, Any]:
    """从已知 error_code 映射到 recoverable + suggested_action。"""
    mapping = {
        "SESSION_KICKED":       (False, "call aizex_recover_session or wait for manual recovery"),
        "CLOUDFLARE_BLOCKED":   (False, "manual intervention required to solve Cloudflare challenge"),
        "LOGIN_REQUIRED":       (False, "call aizex_recover_session to re-authenticate"),
        "ATTACHMENT_LIMIT":     (True,  "call aizex_new_chat then retry upload"),
        "SEND_COOLDOWN":        (True,  "wait 3 seconds and retry"),
        "PAGE_NAVIGATION_LOST": (True,  "service will attempt automatic navigation recovery"),
        "SELECTOR_NOT_FOUND":   (False, "check page structure or update selectors"),
        "FILE_NOT_FOUND":       (False, "check file path and permissions"),
        "GENERATION_ERROR":     (False, "AI generation failed, try a different prompt"),
        "TIMEOUT":              (True,  "increase timeout or retry with shorter content"),
    }
    recoverable, suggested_action = mapping.get(
        error_code, (False, "Report this error to the system administrator")
    )
    return {"error_code": error_code, "recoverable": recoverable,
            "suggested_action": suggested_action}
```

### 自检 6.5a

```bash
# 确认中文关键词 elif 已删除
grep -n "其他地方登录\|号池重进\|登录态异常" src/mcp_server/server.py | grep -v "KICKED_KEYWORDS\|error_classifier\|#"
# 应该输出 0 行（只在 import 或注释中出现，不在 elif 中）

# 确认 classify_response import 存在
grep "classify_response" src/mcp_server/server.py
# 应该看到 import 和调用

# 确认保留的 fallback 分支还在
grep -n "browser has been closed\|cloudflare\|timeout" src/mcp_server/server.py
# 应该还能看到这些

# 语法检查
python3 -c "from src.mcp_server.server import error_fields_from_exception; print('✅ OK')"
```

---

## 修复 6.5c：aizex_wait_and_get 超时恢复（⚠️ 需要审核）

**文件**：`src/mcp_server/server.py`

> ⚠️ **这个改动约 40 行，涉及 try/except 嵌套。请仔细对照缩进。**

### 步骤 6.5c.1：定位函数

```bash
grep -n "async def aizex_wait_and_get\|def aizex_wait_and_get" src/mcp_server/server.py
```

记住行号。查看整个函数：

```bash
sed -n 'LINE_START,+60p' src/mcp_server/server.py
```

### 步骤 6.5c.2：理解原函数的 except 结构

原函数大致是：

```python
async def aizex_wait_and_get(timeout_sec: int = 900) -> ...:
    service = ...
    try:
        result = await service.wait_and_get(timeout_sec)
        # ... 处理成功结果 ...
        return ...
    except asyncio.TimeoutError as e:          # ← 问题 1：只 catch asyncio.TimeoutError
        # ... 简单返回超时错误，没有恢复 ...   # ← 问题 2：没有 refresh 恢复
        return ...
    except Exception as e:
        # ... 通用错误处理 ...
        return ...
```

### 步骤 6.5c.3：替换 except 分支

把 `except asyncio.TimeoutError as e:` 及其整个 body 替换为：

```python
    except (TimeoutError, asyncio.TimeoutError) as e:
        # catch 两种 TimeoutError + refresh 恢复
        wait_time = time.time() - start_time
        logger.warning(f"aizex_wait_and_get timed out after {wait_time:.1f}s, "
                       f"attempting refresh recovery...")

        # 尝试恢复：refresh 后拿最后一条回复
        recovered_text = ""
        recovered = False
        try:
            await service.refresh_page()
            await asyncio.sleep(3)
            last = await service.get_last_response()
            if last.success and last.text and len(last.text) > 100:
                from src.core.error_classifier import is_error_response
                if not is_error_response(last.text):
                    recovered_text = last.text
                    recovered = True
                    logger.info(f"aizex_wait_and_get: refresh recovery succeeded "
                                f"({len(recovered_text)} chars)")
        except Exception as recovery_err:
            logger.warning(f"aizex_wait_and_get: refresh recovery failed: {recovery_err}")

        if recovered:
            # 恢复成功：返回内容，但标记 timeout_reached=True
            return _build_success_response(
                WaitAndGetResult, service, True,
                text=recovered_text,
                is_partial=False,
                message=f"Recovered after timeout ({wait_time:.1f}s): "
                        f"content retrieved via refresh",
                wait_time_sec=wait_time,
                timeout_reached=True,
                available_downloads=None,
            )
        else:
            # 恢复失败
            return WaitAndGetResult(
                ok=False,
                state=service.state.status.value,
                error=str(e),
                text="",
                is_partial=False,
                message=f"Timed out after {wait_time:.1f}s. "
                        f"Try aizex_refresh_page then aizex_get_last_response.",
                wait_time_sec=wait_time,
                timeout_reached=True,
                error_code="TIMEOUT",
                recoverable=True,
                suggested_action="call aizex_refresh_page then aizex_get_last_response",
            )
```

> ⚠️ **注意事项**：
> 1. `_build_success_response` 和 `WaitAndGetResult` 是原代码中已有的函数/类，不要改名。
> 2. 如果原代码中没有 `start_time` 变量，在 try 之前添加 `start_time = time.time()`。
> 3. `WaitAndGetResult` 的字段名必须和原代码一致。上面列出的字段（ok, state, error, text, is_partial, message, wait_time_sec, timeout_reached, error_code, recoverable, suggested_action）是根据对话历史中的分析。但如果你的代码中字段名不同，以你的代码为准。
> 4. 缩进要和原 except 分支一致（通常是 4 空格或 8 空格，取决于它在函数内的嵌套层级）。

### 步骤 6.5c.4：确认 try 块中有 start_time

在 `try:` 之前（在函数开头），确认存在：

```python
    start_time = time.time()
```

如果没有，添加。

### 自检 6.5c

```bash
# 确认 catch 了两种 TimeoutError
grep "TimeoutError, asyncio.TimeoutError" src/mcp_server/server.py
# 应该看到 except (TimeoutError, asyncio.TimeoutError)

# 确认有 refresh 恢复逻辑
grep "refresh_page\|refresh recovery" src/mcp_server/server.py | grep -i "wait_and_get\|timeout"
# 应该看到相关的恢复代码

# 语法检查
python3 -c "import src.mcp_server.server; print('✅ server.py OK')"
```

---

---

# 第二天：运维自动化 + 整洁（P2）

---

## 修复 7：Worker 自动重试 + --auto-resume（⚠️ 跨文件协调）

> ⚠️ **此修复改两个文件**：`runner.py`（worker 重试）和 `__main__.py`（CLI auto-resume）。两边要配合。

### 步骤 7.1：修改 runner.py 的 run() 方法——入队格式统一

```bash
grep -n "self._queue.put\|_queue.put" src/batch/runner.py
```

找到 `run()` 方法中给队列放任务的代码。原来可能是：

```python
        for f in pending_files:
            await self._queue.put(f)
```

替换为：

```python
        for f in pending_files:
            await self._queue.put((f, 0))  # (file_path, attempt) 格式
```

### 步骤 7.2：修改 runner.py 的 _worker() 方法

```bash
grep -n "async def _worker" src/batch/runner.py
```

找到 `_worker` 方法。在方法开头添加常量：

```python
    MAX_TASK_RETRIES = 2
    MIN_TASK_INTERVAL = 5.0
```

然后在 while 循环中，取队列 item 后，添加 tuple 解包：

```python
        # 取出任务
        try:
            item = self._queue.get_nowait()
        except asyncio.QueueEmpty:
            break

        # 统一解包
        if isinstance(item, tuple):
            file_path, attempt = item
        else:
            file_path, attempt = item, 0
```

在执行 recipe 之前添加任务间隔保护：

```python
        # 任务间隔保护
        elapsed = time.time() - last_task_end
        if elapsed < MIN_TASK_INTERVAL:
            await asyncio.sleep(MIN_TASK_INTERVAL - elapsed)
```

在 recipe 执行后、`self.history.append(record)` 之前，添加重试逻辑：

```python
        record.slot_id = slot_id

        # 失败时放回队列重试
        if record.status == "failed" and attempt < MAX_TASK_RETRIES:
            if "SESSION_KICKED" in (record.error or ""):
                retry_delay = 60
            else:
                retry_delay = 30
            logger.info(f"[Slot {slot_id}] 失败，{retry_delay}s 后重试 ({attempt+1}/{MAX_TASK_RETRIES})")
            await asyncio.sleep(retry_delay)
            await self._queue.put((file_path, attempt + 1))
            last_task_end = time.time()
            continue

        self.history.append(record)
        last_task_end = time.time()
```

确保 `last_task_end` 变量在 while 循环之前初始化：

```python
    last_task_end = 0.0
```

### 步骤 7.3：修改 __main__.py 添加 CLI 参数

```bash
grep -n "add_argument.*resume" src/batch/__main__.py
```

在已有的 `--resume` 参数附近添加：

```python
    p_run.add_argument("--auto-resume", action="store_true",
                        help="自动重试失败任务（最多 N 轮）")
    p_run.add_argument("--max-rounds", type=int, default=3,
                        help="--auto-resume 最大重试轮数")
```

### 步骤 7.4：修改 __main__.py 的 cmd_run 函数

```bash
grep -n "def cmd_run" src/batch/__main__.py
```

在 cmd_run 函数中，在 `config = JobConfig.from_file(args.job)` 之后，替换后续逻辑为：

```python
    if args.auto_resume:
        for round_num in range(1, (args.max_rounds or 3) + 1):
            runner = JobRunner(config)
            summary = asyncio.run(runner.run(resume=(round_num > 1)))
            if summary.get("failed", 0) == 0:
                print(f"✅ 全部完成（{round_num} 轮）")
                return
            if round_num < (args.max_rounds or 3):
                wait = 30 * round_num
                print(f"⚠️  第 {round_num} 轮有 {summary['failed']} 个失败，{wait}s 后重试...")
                _cleanup_orphan_browsers()
                time.sleep(wait)
        print(f"❌ {args.max_rounds} 轮后仍有失败任务")
    else:
        runner = JobRunner(config)
        asyncio.run(runner.run(resume=args.resume))
```

> 如果 `_cleanup_orphan_browsers()` 函数不存在，先定义一个空函数：
>
> ```python
> def _cleanup_orphan_browsers():
>     """清理孤儿浏览器进程。"""
>     import subprocess
>     subprocess.run(["pkill", "-f", "user-data-dir=/tmp/aizex-recovery-profile"],
>                    capture_output=True)
> ```

### 自检 7

```bash
# 确认 runner.py 中有 tuple 入队
grep "self._queue.put" src/batch/runner.py | head -5
# 应该看到 put((f, 0)) 和 put((file_path, attempt + 1))

# 确认 __main__.py 中有 auto-resume
grep "auto.resume\|auto_resume" src/batch/__main__.py
# 应该看到参数定义和使用

# 语法检查
python3 -c "import src.batch.runner; import src.batch.__main__; print('✅ OK')"
```

---

## 修复 8：Batch 日志落盘

**文件**：`src/batch/__main__.py`

### 步骤 8.1：添加 _setup_logging 函数

在 `__main__.py` 中添加（如果没有的话）：

```python
from pathlib import Path

def _setup_logging(config):
    """统一日志：终端 + 文件双输出。"""
    log_dir = Path(config.output_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        datefmt="%H:%M:%S",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(log_dir / "batch.log", encoding="utf-8"),
        ],
    )
```

### 步骤 8.2：在 cmd_run 开头调用

在 `cmd_run` 函数中，`config = JobConfig.from_file(args.job)` 之后加：

```python
    _setup_logging(config)
```

---

## 修复 9：PageSentinel pre_check 合并查询（⚠️ Playwright 语法）

**文件**：`src/browser/page_sentinel.py`

### 步骤 9.1：定位 pre_check 中的 kicked 检查

```bash
grep -n "kicked_keywords\|KICKED_KEYWORDS" src/browser/page_sentinel.py
```

找到 pre_check 方法中逐个检查 kicked_keywords 的 for 循环。它看起来类似：

```python
        for kw in KICKED_KEYWORDS:   # 或 kicked_keywords
            try:
                loc = page.locator(f':has-text("{kw}")')
                if await loc.count(timeout=500) > 0:
                    if await loc.first.is_visible():
                        return PageDiagnosis(
                            healthy=False,
                            issues=[f"Session kicked: {kw}"],
                            error_code="SESSION_KICKED",
                            needs_recovery=True,
                        )
            except Exception:
                pass
```

### 步骤 9.2：替换为合并查询

**把整个 for 循环**替换为：

```python
        # 合并为一次查询（避免 5 次独立查询各 500ms）
        from src.core.error_classifier import KICKED_KEYWORDS
        selectors = ', '.join(f':has-text("{kw}")' for kw in KICKED_KEYWORDS)
        try:
            count = await page.locator(selectors).count(timeout=1500)
            if count > 0:
                # 命中了，定位具体是哪个关键词
                for kw in KICKED_KEYWORDS:
                    try:
                        loc = page.locator(f':has-text("{kw}")')
                        if await loc.count(timeout=200) > 0:
                            if await loc.first.is_visible():
                                return PageDiagnosis(
                                    healthy=False,
                                    issues=[f"Session kicked: {kw}"],
                                    error_code="SESSION_KICKED",
                                    needs_recovery=True,
                                )
                    except Exception:
                        pass
        except Exception:
            pass
```

> ⚠️ **Playwright 语法说明**：
> - `:has-text("xxx")` 是 Playwright 伪选择器，匹配包含指定文本的元素。
> - 多个选择器用逗号 `, ` 拼接表示 OR 语义——任一匹配即可。
> - `timeout=1500` 是毫秒单位（不是秒），1.5 秒对 5 个关键词的合并查询够用。
> - `timeout=200` 是第二轮精确定位时用的，因为 DOM 已经加载完毕所以可以很短。

### 自检 9

```bash
# 确认没有 5 次独立查询的旧代码
grep -c "timeout=500" src/browser/page_sentinel.py
# 应该输出 0

# 确认有合并查询
grep "selectors = " src/browser/page_sentinel.py
# 应该看到 selectors = ', '.join(...)
```

---

## 修复 10：capture_debug_bundle 限频

**文件**：`src/core/service.py`

### 步骤 10.1：在 __init__ 中添加

```bash
grep -n "def __init__" src/core/service.py | head -3
```

在 `__init__` 中添加：

```python
        self._debug_capture_times: dict = {}
```

### 步骤 10.2：修改 capture_debug_bundle

```bash
grep -n "capture_debug_bundle" src/core/service.py
```

在方法开头（`async def capture_debug_bundle(self, action_name: str)` 之后）插入：

```python
        # 同一 action 5 分钟内只截一次
        now = time.time()
        if action_name in self._debug_capture_times:
            if now - self._debug_capture_times[action_name] < 300:
                return
        self._debug_capture_times[action_name] = now
```

---

## 修复 11：运行时文件整理

**文件**：`src/core/session_store.py`

### 步骤 11.1：修改文件路径

```bash
grep -n "chat_url\|cookie" src/core/session_store.py | head -10
```

找到 `self._url_file` 和 `self._cookie_file` 的定义。替换为：

```python
        runtime_dir = os.path.join(self._root, 'runtime')
        os.makedirs(runtime_dir, exist_ok=True)
        self._url_file = os.path.join(runtime_dir, f'chat_url{suffix}')
        self._cookie_file = os.path.join(runtime_dir, f'cookies{suffix}.json')
```

### 步骤 11.2：更新 .gitignore

在项目根目录的 `.gitignore` 中添加：

```
runtime/
```

### 步骤 11.3：更新 shell 脚本（如果有的话）

```bash
grep -rn "chat_url\|cookies.*json" aizex.sh aizex-multi.sh 2>/dev/null
```

如果找到引用旧路径的地方，更新为 `runtime/` 子目录。

---

## 修复 12：孤儿进程清理

**文件**：`src/batch/runner.py`

### 步骤 12.1：定位 run() 的 finally 块

```bash
grep -n "finally:" src/batch/runner.py
```

找到 `JobRunner.run()` 方法的 finally 块。在 `await self.pool.stop()` 之后添加：

```python
            # 防御性清理：按 instance_id 精确清理
            import subprocess
            for slot_id in range(self.config.slots):
                instance_id = str(slot_id) if slot_id != 0 else "batch_0"
                subprocess.run(
                    ["pkill", "-f", f"user-data-dir=/tmp/aizex-recovery-profile-{instance_id}"],
                    capture_output=True
                )
            subprocess.run(
                ["pkill", "-f", "user-data-dir=/tmp/aizex-credits-profile"],
                capture_output=True
            )
```

---

---

# 最终验证

全部修复完成后，运行完整验证：

```bash
# ═══════════════════════════════════
# 1. 语法检查（所有改动过的文件）
# ═══════════════════════════════════
python3 -c "
import src.core.error_classifier
import src.batch.recipe_helpers
import src.batch.runner
import src.core.service
import src.browser.page_sentinel
import src.mcp_server.server
print('✅ 所有文件 import 正常')
"

# ═══════════════════════════════════
# 2. error_classifier 单元测试
# ═══════════════════════════════════
python3 -c "
from src.core.error_classifier import classify_response, ResponseCategory, is_kicked, is_error_response

assert classify_response('网络异常')[0] == ResponseCategory.NETWORK_ERROR
assert classify_response('')[0] == ResponseCategory.UNKNOWN_ERROR
assert classify_response('登录态异常，请求过于频繁')[0] == ResponseCategory.SESSION_KICKED
long = '正常内容' * 500 + '网络异常'
assert classify_response(long)[2] < 0.5  # 长文本低置信度

assert is_kicked('其他地方登录')
assert is_kicked('session expired')
assert not is_kicked('正常内容')

assert is_error_response('请求过于频繁')
assert not is_error_response('这是一段很长的正常教材内容' * 100)

print('✅ error_classifier 全部通过')
"

# ═══════════════════════════════════
# 3. 确认旧代码已清理
# ═══════════════════════════════════
echo "--- runner.py 旧代码检查 ---"
grep -c "error_keywords = \[" src/batch/runner.py && echo "❌ 还有旧 error_keywords" || echo "✅ 已清理"
grep -c "_ERROR_RESPONSE_KEYWORDS\|_RETRYABLE_KEYWORDS" src/batch/runner.py && echo "❌ 还有旧常量" || echo "✅ 已清理"
grep -c "def _is_error_response\|def _is_retryable_error" src/batch/runner.py && echo "❌ 还有旧函数" || echo "✅ 已清理"

echo "--- service.py 旧代码检查 ---"
grep -c "_is_kicked_response" src/core/service.py && echo "❌ 还有旧 _is_kicked_response" || echo "✅ 已清理"
grep -c "self._last_recovery_time[^_]" src/core/service.py && echo "❌ 还有旧冷却变量" || echo "✅ 已清理"

echo "--- page_sentinel.py 旧代码检查 ---"
grep -c 'kicked_keywords = \[' src/browser/page_sentinel.py && echo "❌ 还有旧 kicked_keywords" || echo "✅ 已清理"

echo "--- server.py 旧代码检查 ---"
grep -c '"其他地方登录"' src/mcp_server/server.py && echo "⚠️ 检查：可能在注释中" || echo "✅ 已清理"

# ═══════════════════════════════════
# 4. 跑一次 batch
# ═══════════════════════════════════
python3 -m src.batch run job_config.json --auto-resume --max-rounds 2

# ═══════════════════════════════════
# 5. 检查日志落盘
# ═══════════════════════════════════
ls -la batch.log 2>/dev/null && echo "✅ 日志文件存在" || echo "❌ 日志文件不存在"

# ═══════════════════════════════════
# 6. 孤儿进程检查
# ═══════════════════════════════════
ps aux | grep chromium | grep -v grep | grep "recovery-profile" | wc -l
# 应该输出 0
```

---

# 附录：文件改动清单（供 code review 用）

| 文件 | 操作 | 改动内容 |
|------|------|---------|
| `src/core/error_classifier.py` | **新建** | 完整的错误分类模块 |
| `src/batch/recipe_helpers.py` | **新建** | resilient_send/wait_and_get/setup_session |
| `src/browser/recovery.py` | 改 | finally 块：空 pass → 资源清理 |
| `src/batch/runner.py` | 改 | 删除 7 处旧关键词/函数 + 改造 3 个 recipe + worker 重试 + 孤儿清理 |
| `src/core/service.py` | 改 | 分离冷却 + 轻量 _short_lock_check + _apply_recovery_result + startup + check_and_recover |
| `src/mcp_server/server.py` | 改 | error_fields 接入 ErrorClassifier + wait_and_get 超时恢复 |
| `src/browser/page_sentinel.py` | 改 | kicked_keywords → KICKED_KEYWORDS + 合并查询 |
| `src/core/session_store.py` | 改 | 文件路径 → runtime/ 子目录 |
| `src/batch/__main__.py` | 改 | 日志落盘 + --auto-resume CLI |
| `.gitignore` | 改 | 添加 runtime/ |
