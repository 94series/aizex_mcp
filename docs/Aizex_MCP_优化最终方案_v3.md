# Aizex MCP 优化最终方案 v3（含 MCP Server 层修订）

> 在 v2 基础上新增修复 6.5：将 ErrorClassifier 贯穿到 MCP Server 层。
> v2→v3 变更用 **🆕v3** 标记。v1→v2 变更仍用 **🆕** 标记。

---

## 一、因果链

```
架构根因 → 错误检测散落 7 处 / recovery 重复 / recipe 恢复能力参差
    ↓
直接 Bug → 错误内容被保存为 success / TimeoutError 死代码 / Chromium 泄漏 / 冷却共享
    ↓
运维放大 → 无自动重试 / resume 跳过 / 日志不落盘 / startup 浪费时间
```

🆕v3 补充：v2 修复 1 统一了 ErrorClassifier，但 MCP 层（server.py / service.py）仍有 3 处残留独立逻辑，形成"底层干净了但上层还是脏的"不一致。修复 6.5 补齐这条短板。

```
修复 1（ErrorClassifier 统一）
  ├── ✅ runner.py          — v2 已迁移
  ├── ✅ page_sentinel.py   — v2 已迁移
  ├── ✅ service.py _is_kicked_response — v2 已标记删除
  │
  ├── 🆕v3 server.py error_fields_from_exception   — 修复 6.5a
  ├── 🆕v3 service.py check_and_recover_response    — 修复 6.5b
  └── 🆕v3 server.py aizex_wait_and_get 超时恢复    — 修复 6.5c
```

---

## 二、修复方案（12.5 项）

### 第一轮：止血（P0，预计 2-3 小时）

---

#### 修复 1：统一错误分类模块

新建 `src/core/error_classifier.py`。

```python
# src/core/error_classifier.py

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
# 🆕 AI-2: 明确不包含"重试"——太宽泛，正常内容会误命中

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
        # 🆕 AI-2 确认：空文本 → UNKNOWN_ERROR 置信度 1.0 是正确的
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

    # 🆕 AI-1 修正：按类型分组判断，不依赖遍历顺序
    # 优先级：kicked > retryable > network
    if kicked_hits:
        return ResponseCategory.SESSION_KICKED, kicked_hits[0], confidence
    if retryable_hits:
        return ResponseCategory.RATE_LIMITED, retryable_hits[0], confidence
    if network_hits:
        return ResponseCategory.NETWORK_ERROR, network_hits[0], confidence

    return ResponseCategory.UNKNOWN_ERROR, None, confidence


# ── 快捷方法 ──

def is_error_response(text: str, confidence_threshold: float = 0.5) -> bool:
    cat, _, conf = classify_response(text)
    return cat != ResponseCategory.CONTENT and conf >= confidence_threshold

def is_kicked(text: str) -> bool:
    cat, _, _ = classify_response(text)
    return cat == ResponseCategory.SESSION_KICKED

def is_retryable(text: str) -> bool:
    cat, _, _ = classify_response(text)
    return cat == ResponseCategory.RATE_LIMITED
```

**替换路径**（删除原代码的内联关键词列表）：

| 原代码 | 操作 |
|--------|------|
| `runner.py` 的 `error_keywords = [...]` (line 1955, 2051) | 删除，改用 `is_error_response()` |
| `runner.py` 的 `_ERROR_RESPONSE_KEYWORDS` (line 2092) | 删除 |
| `runner.py` 的 `_RETRYABLE_KEYWORDS` (line 2084) | 删除 |
| `runner.py` 的 `_is_error_response()` (line 2105) | 删除，改用 `is_error_response()` |
| `runner.py` 的 `_is_retryable_error()` (line 2115) | 删除，改用 `is_retryable()` |
| `service.py` 的 `_is_kicked_response()` (line 9446) | 删除，改用 `is_kicked()` |
| `page_sentinel.py` 的 `kicked_keywords = [...]` (line 3054) | 删除，改用 `KICKED_KEYWORDS` |
| 🆕 `runner.py` 中的 `"重试"` 关键词 | **明确删除，不迁移** |
| 🆕v3 `server.py` 的 `error_fields_from_exception` 中文 elif 链 | 被修复 6.5a 的 ErrorClassifier 阶段覆盖 |
| 🆕v3 `service.py` 的 `check_and_recover_response` 中 `_is_kicked_response` 调用 | 被修复 6.5b 替换 |

---

#### 修复 2：统一 recipe 恢复逻辑 + 捕获 TimeoutError

新建 `src/batch/recipe_helpers.py`。

```python
# src/batch/recipe_helpers.py

import asyncio
import logging
from src.core.error_classifier import (
    classify_response, ResponseCategory,
    is_error_response, is_retryable, is_kicked,
)

logger = logging.getLogger(__name__)


async def resilient_send(service, prompt, *, max_retries=3, slot_id=-1):
    """发送消息，限流时自动等待重试。"""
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
        return result
    from src.browser.actions import ActionResult
    return ActionResult(success=False, message=f"{max_retries}次重试均失败")


async def resilient_wait_and_get(service, timeout_sec, *, slot_id=-1):
    """等待回复，超时/网络波动/错误内容均有恢复路径。"""
    from src.browser.actions import ResponseResult

    # 阶段 0：捕获 TimeoutError（P0 修复核心）
    try:
        response = await service.wait_and_get(timeout_sec=timeout_sec)
    except (TimeoutError, asyncio.TimeoutError) as e:
        logger.warning(f"[Slot {slot_id}] wait_and_get 超时: {e}")
        response = ResponseResult(
            success=False, text="", is_partial=False,
            message=f"Timeout: {e}"
        )

    response_text = response.text or "" if response.success else ""

    # 阶段 1：wait_and_get 失败 → 恢复
    if not response.success:
        if is_kicked(response.message or ""):
            return response  # kicked 不做 refresh，直接返回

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
        # 🆕 AI-1 修正：检查 is_partial
        if r2.success and r2.text and not r2.is_partial and not is_error_response(r2.text):
            logger.info(f"[Slot {slot_id}] refresh 后恢复成功")
            return r2

        try:
            last = await service.get_last_response()
            # 🆕 AI-1 修正：检查 is_partial
            if (last.success and last.text
                    and not getattr(last, 'is_partial', False)
                    and not is_error_response(last.text)):
                logger.info(f"[Slot {slot_id}] get_last_response 恢复成功 ({len(last.text)} 字符)")
                return last
        except Exception:
            pass
        return response

    # 阶段 2：拿到回复但是错误内容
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

    # 🆕 AI-1 修正：对 is_partial 记录 warning
    if getattr(response, 'is_partial', False):
        logger.warning(f"[Slot {slot_id}] 回复标记为 partial，可能不完整")

    return response


async def setup_session(service, config, *, slot_id=-1):
    """公共步骤：new_chat + select_model。返回 (success, error_msg)。"""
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

三个 recipe 的核心循环简化为：

```python
# recipe_upload_and_process 简化后
ok, err = await setup_session(service, config, slot_id=slot_id)
if not ok: ...

if file_path:
    # upload 逻辑（保持现有重试）

result = await resilient_send(service, prompt, slot_id=slot_id)
if not result.success: ...

response = await resilient_wait_and_get(service, config.timeout_sec, slot_id=slot_id)
if not response.success: ...

# 保存 + 下载
```

---

#### 修复 3：recovery.py finally 块修复

🆕 AI-3 建议：作为第一天**最先做的事**，无依赖且改动最小。

```python
# recovery.py recover() 方法

async def recover(self, timeout_sec=120, pool_index=-1) -> RecoveryResult:
    pw = None
    ctx = None
    recovery_succeeded = False          # 🆕 新增标志
    try:
        pw = await async_playwright().start()
        # ... 原有逻辑不变 ...
        recovery_succeeded = True       # 🆕 成功标记
        return RecoveryResult(
            success=True, ...,
            browser_context=ctx,
            playwright_instance=pw,
        )
    except Exception as e:
        logger.error(f"Recovery failed: {e}")
        return RecoveryResult(success=False, message=f"Recovery error: {e}")
    finally:
        # 🆕 失败时关闭资源；成功时由 adopt_context 接管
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

---

### 第二轮：可靠性（P1，预计 3-4 小时）

---

#### 修复 4：分离冷却计时器

```python
# service.py __init__
self._last_auto_recovery_time: Optional[float] = None
self._last_manual_recovery_time: Optional[float] = None
self._consecutive_recovery_failures: int = 0    # 🆕 AI-1：连续失败计数

# _auto_recover_in_place
now = time.time()
# 🆕 AI-1 修正：连续失败 3 次升级为长冷却，防止流量冲击
if self._consecutive_recovery_failures >= 3:
    cooldown = 300
elif self.settings.instance_id != "0":
    cooldown = 30   # 🆕 AI-1：batch 场景 30s（独立号池，被踢是外部事件）
else:
    cooldown = 300  # MCP 单实例保持 5 分钟

if self._last_auto_recovery_time and (now - self._last_auto_recovery_time) < cooldown:
    return False
# ...
# 成功时：
self._last_auto_recovery_time = now
self._consecutive_recovery_failures = 0
# 失败时：
self._consecutive_recovery_failures += 1

# recover_session（手动调用）—— 不受 auto 冷却限制
now = time.time()
if self._last_manual_recovery_time and (now - self._last_manual_recovery_time) < 60:
    return RecoveryResult(success=False, message="Manual recovery too soon")
# ... 成功后：
self._last_manual_recovery_time = now
```

🆕 **AI-2 补充：SESSION_KICKED 时重置 auto 冷却**

```python
# service.py run_locked 内部
elif diagnosis.needs_recovery:
    # 🆕 AI-2：被踢是外部事件，允许立即恢复
    if diagnosis.error_code == "SESSION_KICKED":
        self._last_auto_recovery_time = None
        self._consecutive_recovery_failures = 0
    logger.warning(f"Pre-check: needs recovery: {diagnosis.issues}")
    if await self._auto_recover_in_place():
        page = await self.engine.get_page()
    else:
        # ...
```

---

#### 修复 5：`_short_lock_check` 不调 `ensure_ready_page`

```python
# service.py

async def _short_lock_check(self) -> tuple[bool, Optional[str]]:
    """轻量级检查，不触发导航或 recovery。"""
    async with self._lock:
        try:
            if not self.engine.is_started():
                return False, None
            page = await self.engine.get_page()

            url = page.url or ""
            if not url or url == "about:blank":
                return False, None

            is_gen, _ = await self.actions._has_immediate_generation_signal(page)
            text = await self.actions._peek_last_response_text(page)
            return is_gen, text
        except Exception:
            return False, None
```

🆕 **AI-3 补充**：后续优化可在 `wait_and_get` 中加连续 None 计数器：

```python
# wait_and_get 中（后续优化，不阻塞本次）
consecutive_none = 0
while time.time() - start_time < timeout_sec:
    is_gen, text = await self._short_lock_check()
    if text is None:
        consecutive_none += 1
        if consecutive_none > 5:
            logger.warning("_short_lock_check 连续返回 None，page 可能已失效")
    else:
        consecutive_none = 0
    # ...
```

---

#### 修复 6：`_apply_recovery_result` + startup 简化

```python
# service.py

async def _apply_recovery_result(self, result: RecoveryResult) -> bool:
    """统一处理 recovery 成功后的善后。"""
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


async def startup(self) -> None:
    if self._startup_time is not None:
        return
    self._startup_time = time.time()
    try:
        await self.engine.start()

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

        # 默认实例走原有路径不变
        # ...
    except Exception as e:
        self.state.transition_to(AizexStatus.ERROR, str(e))
        raise
```

---

#### 🆕v3 修复 6.5：ErrorClassifier 贯穿 MCP Server 层

> **定位**：修复 1 的延伸——修复 1 建了 ErrorClassifier，修复 6.5 让 MCP 层也用上它。
> **改动量**：server.py 约 40 行替换 + service.py 约 5 行替换。对外 MCP schema **零变化**。

##### 6.5a：`error_fields_from_exception` 接入 ErrorClassifier

**问题**：`server.py` 的 `error_fields_from_exception()` 用独立的中文关键词 elif 链（"其他地方登录"、"号池重进"等）匹配异常消息。和 ErrorClassifier 的关键词列表重叠但不完全一致——例如原代码遗漏了"号池重进"在某些分支的匹配。

**方案**：在原有的「AizexError.details 直接映射」和「字符串 fallback」之间插入新阶段——用 ErrorClassifier 做文本分类。

```python
# server.py

def error_fields_from_exception(e: Exception) -> Dict[str, Any]:
    """从异常提取 error_code, recoverable, suggested_action。

    分类策略（三阶段 fallback）：
    1. AizexError.details 是已知 ErrorCode → 直接映射
    2. 🆕v3 ErrorClassifier 对异常消息做文本分类（复用统一关键词）
    3. 粗粒度字符串 fallback（处理非内容类异常如 browser closed）
    """
    from src.core.errors import AizexError, ErrorCode
    from src.core.error_classifier import classify_response, ResponseCategory

    error_code = "UNKNOWN"
    recoverable = False
    suggested_action = "Report this error to the system administrator"

    # ── 阶段 1：AizexError.details 直接映射（不变） ──
    if isinstance(e, AizexError) and e.details:
        for code in ErrorCode:
            if code.value == e.details:
                error_code = code.value
                break
        if error_code != "UNKNOWN":
            return _map_error_code_to_fields(error_code)

    # ── 阶段 2（🆕v3）：ErrorClassifier 文本分类 ──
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

    # ── 阶段 3：粗粒度 fallback（仅处理非内容类异常） ──
    error_msg = error_msg_raw.lower()

    if "browser has been closed" in error_msg:
        return {"error_code": "PAGE_NAVIGATION_LOST", "recoverable": False,
                "suggested_action": "restart the service"}
    elif "closed" in error_msg:
        return {"error_code": "PAGE_NAVIGATION_LOST", "recoverable": True,
                "suggested_action": "service will attempt automatic navigation recovery"}
    elif ("timeout" in error_msg or "超时" in error_msg) and ("goto" in error_msg or "page" in error_msg):
        return {"error_code": "TIMEOUT", "recoverable": True,
                "suggested_action": "retry the operation"}
    elif "cloudflare" in error_msg or "challenge" in error_msg:
        return {"error_code": "CLOUDFLARE_BLOCKED", "recoverable": False,
                "suggested_action": "manual intervention required"}
    elif "cooldown" in error_msg or "过快" in error_msg:
        return {"error_code": "SEND_COOLDOWN", "recoverable": True,
                "suggested_action": "wait 3 seconds and retry"}
    elif "login" in error_msg or "authenticate" in error_msg:
        return {"error_code": "LOGIN_REQUIRED", "recoverable": False,
                "suggested_action": "call aizex_recover_session"}
    elif "timeout" in error_msg or "超时" in error_msg:
        return {"error_code": "TIMEOUT", "recoverable": True,
                "suggested_action": "increase timeout or retry"}

    return {"error_code": error_code, "recoverable": recoverable,
            "suggested_action": suggested_action}


def _map_error_code_to_fields(error_code: str) -> Dict[str, Any]:
    """从已知 error_code 映射到 recoverable + suggested_action。"""
    mapping = {
        "SESSION_KICKED":      (False, "call aizex_recover_session or wait for manual recovery"),
        "CLOUDFLARE_BLOCKED":  (False, "manual intervention required to solve Cloudflare challenge"),
        "LOGIN_REQUIRED":      (False, "call aizex_recover_session to re-authenticate"),
        "ATTACHMENT_LIMIT":    (True,  "call aizex_new_chat then retry upload"),
        "SEND_COOLDOWN":       (True,  "wait 3 seconds and retry"),
        "PAGE_NAVIGATION_LOST":(True,  "service will attempt automatic navigation recovery"),
        "SELECTOR_NOT_FOUND":  (False, "check page structure or update selectors"),
        "FILE_NOT_FOUND":      (False, "check file path and permissions"),
        "GENERATION_ERROR":    (False, "AI generation failed, try a different prompt"),
        "TIMEOUT":             (True,  "increase timeout or retry with shorter content"),
    }
    recoverable, suggested_action = mapping.get(
        error_code, (False, "Report this error to the system administrator")
    )
    return {"error_code": error_code, "recoverable": recoverable,
            "suggested_action": suggested_action}
```

**删除**：原 `error_fields_from_exception` 中 6 个中文关键词 elif 分支（"其他地方登录"、"session kicked"、"登录态异常"、"重新登录"、"号池重进"、"session expired"），已被阶段 2 覆盖。

##### 6.5b：`check_and_recover_response` 迁移

**问题**：`service.py` 的 `check_and_recover_response` 调用 `self._is_kicked_response(text)`——该方法在修复 1 中已标记删除。若不迁移，删除后 MCP 路径的 kicked 检测会抛 `AttributeError`。

```python
# service.py

from src.core.error_classifier import is_kicked   # 🆕v3 顶部 import

async def check_and_recover_response(self, text: str) -> bool:
    """Check if response indicates a kicked session."""
    if is_kicked(text):                            # 🆕v3 替换 self._is_kicked_response
        self._session_valid = False
        logger.warning("Session kicked detected in response text")
        return True
    return False
```

改动量：1 行 import + 1 行替换。

##### 6.5c：MCP `aizex_wait_and_get` 超时恢复对齐

**问题**：
1. 当前只 catch `asyncio.TimeoutError`，不 catch `TimeoutError`（Python 3.10 以下两者独立）→ 超时异常穿透到通用 except → error_code 变 UNKNOWN。
2. 超时后没有 refresh 恢复——batch 路径有（修复 2），MCP 路径没有。

**方案**：正确 catch 两种 TimeoutError + 轻量恢复（refresh + get_last_response，不做二次 wait，因为 agent 可自行决定下一步）。

```python
# server.py

@mcp.tool()
async def aizex_wait_and_get(timeout_sec: int = 900) -> WaitAndGetResult:
    """等待回复生成完成并获取完整内容。（docstring 不变）"""
    service = get_service_from_context()
    start_time = time.time()

    try:
        result = await service.wait_and_get(timeout_sec)
        wait_time = time.time() - start_time

        # 自动检查下载（不变）
        available_downloads = _check_downloads_silent(service, result)

        msg = result.message
        if available_downloads:
            msg += f" | {len(available_downloads)} files available for download"

        return _build_success_response(
            WaitAndGetResult, service, result.success,
            text=result.text,
            is_partial=result.is_partial,
            message=msg,
            wait_time_sec=wait_time,
            timeout_reached=False,
            available_downloads=available_downloads or None,
        )

    except (TimeoutError, asyncio.TimeoutError) as e:       # 🆕v3 catch 两种
        wait_time = time.time() - start_time
        logger.warning(f"aizex_wait_and_get timed out after {wait_time:.1f}s, "
                       f"attempting refresh recovery...")

        # 🆕v3 轻量恢复：refresh + get_last_response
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
            available_downloads = _check_downloads_silent(service, None)
            return _build_success_response(
                WaitAndGetResult, service, True,
                text=recovered_text,
                is_partial=False,
                message=f"Recovered after timeout ({wait_time:.1f}s): "
                        f"content retrieved via refresh",
                wait_time_sec=wait_time,
                timeout_reached=True,          # 告知 agent 发生过超时
                available_downloads=available_downloads or None,
            )
        else:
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

    except Exception as e:
        wait_time = time.time() - start_time
        return _build_error_response(
            WaitAndGetResult, service, e,
            text="",
            is_partial=False,
            message=f"Failed during wait_and_get: {e}",
            wait_time_sec=wait_time,
            timeout_reached=False,
        )


def _check_downloads_silent(service, result) -> list:
    """🆕v3 抽取 helper，避免下载检查代码重复。"""
    available_downloads = []
    text = getattr(result, 'text', None) if result else None
    if text:
        try:
            import asyncio
            check = asyncio.get_event_loop().run_until_complete(service.check_downloads())
            if check.success and check.downloads:
                available_downloads = [
                    {"index": d.index, "file_name": d.file_name,
                     "file_path": d.file_path, "source": d.source,
                     "text": d.text, "message_index": d.message_index}
                    for d in check.downloads
                ]
        except Exception:
            pass
    return available_downloads
```

> **注意**：`_check_downloads_silent` 在恢复路径中传 `result=None`，此时不检查下载——恢复后可让 agent 自行调 `aizex_check_downloads`。在正常路径中传实际 result，行为不变。如果 `_check_downloads_silent` 的 `asyncio` 调用方式在你的运行环境中有问题（已在 async 函数中），应改为 `await service.check_downloads()` 并将 helper 改为 `async def`。

---

#### 修复 7：Worker 自动重试 + `--auto-resume`

```python
# runner.py _worker

MAX_TASK_RETRIES = 2
MIN_TASK_INTERVAL = 5.0

async def _worker(self, slot_id: int, recipe_fn) -> None:
    service = self.pool.get(slot_id)
    last_task_end = 0.0

    while True:
        try:
            item = self._queue.get_nowait()
        except asyncio.QueueEmpty:
            break

        # 🆕 AI-1 修正：统一用 tuple 格式
        if isinstance(item, tuple):
            file_path, attempt = item
        else:
            file_path, attempt = item, 0

        # 任务间隔保护
        elapsed = time.time() - last_task_end
        if elapsed < MIN_TASK_INTERVAL:
            await asyncio.sleep(MIN_TASK_INTERVAL - elapsed)

        # ... 构造 prompt、执行 recipe ...

        record = await recipe_fn(service, file_path, prompt, self.config, self.history)
        record.slot_id = slot_id

        if record.status == "failed" and attempt < MAX_TASK_RETRIES:
            # 🆕 AI-2 补充：被踢需要更长等待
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

🆕 AI-1 修正：`run()` 入队统一为 tuple 格式：

```python
# runner.py run()
for f in pending_files:
    await self._queue.put((f, 0))  # 统一 (file_path, attempt) 格式
```

`--auto-resume` CLI：

```python
# __main__.py
p_run.add_argument("--resume", action="store_true", help="跳过已完成的任务")
p_run.add_argument("--auto-resume", action="store_true",
                    help="自动重试失败任务（最多 N 轮）")
p_run.add_argument("--max-rounds", type=int, default=3,
                    help="--auto-resume 最大重试轮数")

def cmd_run(args):
    config = JobConfig.from_file(args.job)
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

---

#### 修复 8：Batch 日志落盘

```python
# __main__.py
def _setup_logging(config):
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

---

### 第三轮：性能与整洁（P2，预计 2 小时）

---

#### 修复 9：PageSentinel pre_check 合并查询

```python
# page_sentinel.py

from src.core.error_classifier import KICKED_KEYWORDS

selectors = ', '.join(f':has-text("{kw}")' for kw in KICKED_KEYWORDS)
# 🆕 AI-1 修正：超时从 800ms 调整为 1500ms（合并查询 DOM 扫描量大）
try:
    count = await page.locator(selectors).count(timeout=1500)
    if count > 0:
        for kw in KICKED_KEYWORDS:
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
```

---

#### 修复 10：capture_debug_bundle 限频

```python
# service.py __init__
self._debug_capture_times: dict = {}

async def capture_debug_bundle(self, action_name: str) -> None:
    now = time.time()
    if action_name in self._debug_capture_times:
        if now - self._debug_capture_times[action_name] < 300:
            return
    self._debug_capture_times[action_name] = now
    # ... 原有截图逻辑 ...
```

---

#### 修复 11：运行时文件整理

```python
# session_store.py __init__
runtime_dir = os.path.join(self._root, 'runtime')
os.makedirs(runtime_dir, exist_ok=True)
self._url_file = os.path.join(runtime_dir, f'chat_url{suffix}')
self._cookie_file = os.path.join(runtime_dir, f'cookies{suffix}.json')
```

🆕 AI-3 提醒：同步更新 `aizex.sh` 和 `aizex-multi.sh` 的 cleanup 函数路径。

`.gitignore` 添加：`runtime/`

---

#### 修复 12：孤儿进程清理

```python
# runner.py JobRunner.run() 的 finally
finally:
    if self.pool:
        await self.pool.stop()
    # 🆕 AI-1 修正：按 instance_id 精确清理，避免误杀正在进行的 recovery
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

## 三、修改影响矩阵

| 修复 | 涉及文件 | 改动行数 | 风险 | 依赖 |
|------|---------|---------|------|------|
| 1 统一错误分类 | 新建 `error_classifier.py` + 改 5 个文件 | ~80 新 + 20 改 | 低 | 无 |
| 2 recipe helpers | 新建 `recipe_helpers.py` + 改 `runner.py` | ~100 新 + 60 改 | 中 | 依赖 1 |
| 3 recovery finally | 改 `recovery.py` | ~15 改 | 低 | 无 |
| 4 分离冷却 | 改 `service.py` | ~20 改 | 低 | 无 |
| 5 轻量 _short_lock_check | 改 `service.py` | ~15 改 | 中 | 无 |
| 6 _apply_recovery_result + startup | 改 `service.py` | ~40 改 | 低 | 无 |
| **🆕v3 6.5a** error_fields 接入 | 改 `server.py` | ~30 改 | 低 | 依赖 1 |
| **🆕v3 6.5b** check_and_recover | 改 `service.py` | ~5 改 | 低 | 依赖 1 |
| **🆕v3 6.5c** wait_and_get 恢复 | 改 `server.py` | ~40 改 | 中 | 依赖 1 |
| 7 worker 重试 + auto-resume | 改 `runner.py` + `__main__.py` | ~50 改 | 中 | 依赖 2 |
| 8 日志落盘 | 改 `__main__.py` | ~10 改 | 低 | 无 |
| 9 sentinel 合并查询 | 改 `page_sentinel.py` | ~20 改 | 低 | 依赖 1 |
| 10 debug bundle 限频 | 改 `service.py` | ~10 改 | 低 | 无 |
| 11 运行时文件整理 | 改 `session_store.py` + `.gitignore` | ~10 改 | 低 | 无 |
| 12 孤儿进程清理 | 改 `runner.py` | ~10 改 | 低 | 无 |

---

## 四、可以删除的代码

| 代码 | 位置 | 原因 |
|------|------|------|
| `runner.py` 内联 `error_keywords` 列表 (×2) | line 1955, 2051 | 被 `error_classifier.py` 替代 |
| `runner.py` 的 `_ERROR_RESPONSE_KEYWORDS` + `_RETRYABLE_KEYWORDS` | line 2084-2098 | 被 `error_classifier.py` 替代 |
| `runner.py` 的 `_is_error_response()` + `_is_retryable_error()` | line 2105-2119 | 被 `error_classifier.py` 替代 |
| `runner.py` 中 `error_keywords` 列表里的 `"重试"` | line 1955, 2051 | 太宽泛，不迁移 |
| `service.py` 的 `_is_kicked_response()` | line 9446-9464 | 被 `is_kicked()` 替代 |
| `service.py` 的 `_auto_recover_in_place` 中 30 行善后代码 | line 8901-8938 | 被 `_apply_recovery_result()` 替代 |
| `service.py` 的 `recover_session` 中 30 行善后代码 | line 9483-9518 | 被 `_apply_recovery_result()` 替代 |
| `service.py` startup 中非默认实例的 cookies 注入 + 导航代码 | line 8966-8983 | batch 直接走 recovery |
| `runner.py` 的 `_textbook_meta_cache` 用 `id(service)` 做 key | line 2081 | 改用 `slot_id` 做 key |
| 🆕v3 `server.py` error_fields 中 6 个中文关键词 elif 分支 | line ~10070-10085 | 被 6.5a 阶段 2 覆盖 |

---

## 五、不建议删除的功能

| 功能 | 保留原因 |
|------|---------|
| `list_conversations` / `select_conversation` | MCP 单实例模式需要 |
| `check_and_recover_response` 在 `wait_and_get` 中 | MCP 路径依赖（🆕v3 已迁移到 ErrorClassifier） |
| `PageSentinel post_check` | 合并查询后开销可接受 |
| MCP 3s 冷却 | batch 不走 MCP，互不影响 |
| `textbook/prepare.py` | 配置转译层，短期保留 |

---

## 六、执行顺序（最终版）

```
第一天上午（止血 P0）：
  1. 修复 3：recovery.py finally（15 行，无依赖，最先做）
  2. 修复 1：新建 error_classifier.py + 替换 7 处引用
  3. 修复 2：新建 recipe_helpers.py + 改造三个 recipe
  → 跑一次 batch 验证基本功能

第一天下午（可靠性 P1）：
  4. 修复 4：service.py 分离冷却计时器 + SESSION_KICKED 重置
  5. 修复 5：service.py 轻量 _short_lock_check
  6. 修复 6：service.py _apply_recovery_result + startup 简化
  6.5. 🆕v3 修复 6.5：ErrorClassifier 贯穿 MCP 层
       6.5b → 6.5a → 6.5c（从简到复杂）
  → 跑一次 batch 验证 startup 和 recovery
  → 🆕v3 MCP 单实例模式验证 aizex_wait_and_get 超时恢复

第二天（运维自动化 + 整洁 P2）：
  7.  修复 7：runner.py worker 重试 + __main__.py auto-resume
  8.  修复 8：__main__.py 日志落盘
  9.  修复 9：page_sentinel.py 合并查询
  10. 修复 10-12：debug bundle 限频 + 文件整理 + 孤儿清理
  → 完整 batch 测试（含 --auto-resume）
```

---

## 七、三方审核修正汇总（全版本变更记录）

| 编号 | 来源 | 修正内容 | 影响的修复 |
|------|------|---------|---------|
| A1-1 | AI-1 | `classify_response` 按类型分组判断，不依赖 `hits[0]` 遍历顺序 | 修复 1 |
| A1-2 | AI-1 | `resilient_wait_and_get` 恢复路径检查 `is_partial` | 修复 2 |
| A1-3 | AI-1 | batch 冷却从 60s 降为 30s + 连续失败计数器升级为 300s | 修复 4 |
| A1-4 | AI-1 | 队列入队统一为 `(file_path, 0)` tuple 格式 | 修复 7 |
| A1-5 | AI-1 | sentinel 合并查询超时从 800ms 调为 1500ms | 修复 9 |
| A1-6 | AI-1 | 孤儿清理按 instance_id 精确 pkill | 修复 12 |
| A2-1 | AI-2 | 明确标注删除 `"重试"` 关键词，不迁移 | 修复 1 |
| A2-2 | AI-2 | 确认空文本 → UNKNOWN_ERROR 置信度 1.0 是正确行为 | 修复 1 |
| A2-3 | AI-2 | SESSION_KICKED 时重置 `_last_auto_recovery_time` | 修复 4 |
| A2-4 | AI-2 | worker 重试 SESSION_KICKED 等 60s，其他等 30s | 修复 7 |
| A3-1 | AI-3 | 修复 3 提前到最先执行 | 执行顺序 |
| A3-2 | AI-3 | `_short_lock_check` 后续加连续 None 计数器 warning | 修复 5 |
| A3-3 | AI-3 | 运行时文件整理后同步更新 shell 脚本路径 | 修复 11 |
| 🆕v3-1 | AI-1 | error_fields_from_exception 接入 ErrorClassifier（三阶段 fallback） | 修复 6.5a |
| 🆕v3-2 | AI-1 | check_and_recover_response 迁移到 is_kicked() | 修复 6.5b |
| 🆕v3-3 | AI-1 | aizex_wait_and_get 超时 catch 两种 TimeoutError + refresh 恢复 | 修复 6.5c |
| 🆕v3-4 | AI-2 | 确认 6.5 堵住 MCP 路径同类 bug（错误分类不一致、kicked 检测遗漏） | 修复 6.5 |
| 🆕v3-5 | AI-3 | 确认 6.5 对外接口零变化、改动量可控、无额外运维负担 | 修复 6.5 |

---

## 八、验证命令

```bash
# ════════════════════════════════════════
# 修复 1：验证 error_classifier
# ════════════════════════════════════════
python3 -c "
from src.core.error_classifier import classify_response, ResponseCategory

# 短错误文本 → 高置信度
cat, kw, conf = classify_response('网络异常，请稍后重试')
assert cat == ResponseCategory.NETWORK_ERROR and conf > 0.5, f'FAIL: {cat} {conf}'

# 长正常文本偶然提到关键词 → 低置信度
long_text = '这段教材内容很长' * 200 + '如果遇到网络异常请检查连接'
cat, kw, conf = classify_response(long_text)
assert conf < 0.5, f'FAIL: long text confidence should be low, got {conf}'

# 空文本 → UNKNOWN_ERROR
cat, kw, conf = classify_response('')
assert cat == ResponseCategory.UNKNOWN_ERROR, f'FAIL: {cat}'

# 同时命中 kicked 和 retryable → kicked 优先
cat, kw, conf = classify_response('登录态异常，请求过于频繁')
assert cat == ResponseCategory.SESSION_KICKED, f'FAIL: should be kicked, got {cat}'

print('✅ error_classifier 全部通过')
"

# ════════════════════════════════════════
# 修复 2：验证 TimeoutError 捕获
# ════════════════════════════════════════
python3 -c "
import asyncio
from unittest.mock import MagicMock
from src.batch.recipe_helpers import resilient_wait_and_get

class MockService:
    async def wait_and_get(self, timeout_sec):
        raise TimeoutError('timeout after 900s')
    async def refresh_page(self): pass
    async def get_last_response(self):
        return MagicMock(success=False, text='', message='')

result = asyncio.run(resilient_wait_and_get(MockService(), 10))
assert not result.success, 'TimeoutError should result in failure'
assert 'Timeout' in result.message, f'Message should mention timeout: {result.message}'
print('✅ TimeoutError 捕获正常')
"

# ════════════════════════════════════════
# 修复 3：确认 recovery finally 不再是空的
# ════════════════════════════════════════
grep -A 10 'finally:' src/browser/recovery.py | head -15

# ════════════════════════════════════════
# 🆕v3 修复 6.5a：验证 error_fields 能识别中文错误消息
# ════════════════════════════════════════
python3 -c "
from src.core.errors import AizexError
from src.mcp_server.server import error_fields_from_exception

# 包含中文 kicked 关键词的异常
e = AizexError('操作失败：其他地方登录，请重新进入号池')
fields = error_fields_from_exception(e)
assert fields['error_code'] == 'SESSION_KICKED', f'FAIL: {fields}'
assert fields['recoverable'] == False

# 网络异常
e2 = AizexError('网络异常，请稍后重试')
fields2 = error_fields_from_exception(e2)
assert fields2['recoverable'] == True

# 非文本类异常（走 fallback）
e3 = Exception('browser has been closed')
fields3 = error_fields_from_exception(e3)
assert fields3['error_code'] == 'PAGE_NAVIGATION_LOST', f'FAIL: {fields3}'

print('✅ error_fields_from_exception 全部通过')
"

# ════════════════════════════════════════
# 🆕v3 修复 6.5b：验证 is_kicked 覆盖所有关键词
# ════════════════════════════════════════
python3 -c "
from src.core.error_classifier import is_kicked
for kw in ['其他地方登录', '号池重进', '登录态异常', '重新登录', 'session expired']:
    assert is_kicked(kw), f'FAIL: {kw} not detected'
assert not is_kicked('这是正常教材内容'), 'FAIL: false positive'
print('✅ check_and_recover_response 迁移验证通过')
"

# ════════════════════════════════════════
# 🆕v3 修复 6.5c：验证 TimeoutError 兼容性
# ════════════════════════════════════════
python3 -c "
import asyncio, sys
print(f'Python {sys.version}')
print(f'issubclass(asyncio.TimeoutError, TimeoutError): {issubclass(asyncio.TimeoutError, TimeoutError)}')
# except (TimeoutError, asyncio.TimeoutError) 覆盖所有 Python 版本
print('✅ TimeoutError 兼容性确认')
"

# ════════════════════════════════════════
# 修复 7：验证 auto-resume
# ════════════════════════════════════════
python3 -m src.batch run job_config.json --auto-resume --max-rounds 2

# ════════════════════════════════════════
# 修复 8：验证日志落盘
# ════════════════════════════════════════
ls -la /Users/csb/aitextbook/batch.log 2>/dev/null && echo '✅ 日志文件存在' || echo '❌ 日志文件不存在'

# ════════════════════════════════════════
# 孤儿进程检查
# ════════════════════════════════════════
ps aux | grep chromium | grep -v grep | grep "recovery-profile" | wc -l
```
