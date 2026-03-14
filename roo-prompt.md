# Roo 实现提示词：Aizex MCP 新增三大功能

## 概述

在现有 Aizex MCP 项目基础上，实现三个功能：
1. **文件上传** (`aizex_upload_file`)
2. **下载检测与自动保存** (`aizex_check_downloads` / `aizex_download_file`)
3. **系统级错误感知框架**（通用错误检测 + 自动/手动恢复策略）

---

## 一、文件上传功能

### 1.1 设计决策

- **方法：Playwright `set_input_files()`**，不用油猴脚本的 DataTransfer 拖放方式。原因：Playwright 的 `set_input_files()` 可以直接操作隐藏的 `<input type="file">`，更稳定。
- **提供两个 MCP 工具**：
  - `aizex_upload_file(file_path)` — 仅上传文件，附加到输入框
  - `aizex_send_message` 保持不变 — 上传后再调用发送
- **不做组合工具** `upload_and_send`。原因：保持原子性，让 AI agent 自行编排顺序（先上传，确认成功，再发消息）。

### 1.2 实现步骤

#### A. `config/selectors/aizex.yaml` — 新增选择器

```yaml
# 文件上传相关
file_input:
  primary: 'input[type="file"]'
  fallback: 'input[accept]'

# 上传成功后的文件预览/标签（用于检测上传是否完成）
file_attachment_indicator:
  primary: '[class*="attachment"], [class*="file-pill"], [class*="uploaded"]'
  fallback: '[data-testid*="attachment"], [data-testid*="file"]'

# 附件数量上限提示（Aizex 弹窗或 toast）
attachment_limit_warning:
  primary: ':has-text("附件"), :has-text("上限"), :has-text("limit")'
  fallback: '[class*="toast"]:has-text("附件"), [class*="warning"]:has-text("file")'
```

> **注意：** 这些选择器需要在实际页面上验证。第一次实现时，先用 `page.locator('input[type="file"]')` 做最简单验证，之后再精细化。

#### B. `src/browser/actions.py` — 新增 `upload_file` 方法

```python
@dataclass
class UploadResult:
    success: bool
    message: str
    file_name: str = ""
    details: Optional[Dict[str, Any]] = None

class BrowserActions:
    # ... 现有方法 ...

    async def upload_file(self, file_path: str) -> UploadResult:
        """上传文件到当前对话的输入框。
        
        策略：
        1. 找到页面上的 <input type="file"> 元素（可能是隐藏的）
        2. 用 Playwright 的 set_input_files() 直接设置文件
        3. 等待上传完成的指示器出现
        4. 检查是否有附件上限提示
        
        Args:
            file_path: 本地文件的绝对路径
            
        Returns:
            UploadResult
        """
        import os
        
        # 1. 验证文件存在
        if not os.path.isfile(file_path):
            return UploadResult(
                success=False,
                message=f"File not found: {file_path}",
                file_name=os.path.basename(file_path),
            )
        
        page = await self._get_page()
        file_name = os.path.basename(file_path)
        
        try:
            # 2. 找到 file input 元素
            #    ChatGPT/Claude 页面通常有一个隐藏的 <input type="file">
            #    Playwright 的 set_input_files 可以操作隐藏元素
            file_input = page.locator('input[type="file"]').first
            
            # 检查是否存在
            count = await file_input.count()
            if count == 0:
                # 尝试 fallback：点击附件按钮来触发 file input 出现
                # ChatGPT 有一个回形针/附件按钮
                attach_btn = page.locator(
                    'button[aria-label*="附件"], '
                    'button[aria-label*="Attach"], '
                    'button[data-testid*="attach"], '
                    'button:has(svg[class*="paperclip"])'
                ).first
                if await attach_btn.count() > 0:
                    await attach_btn.click()
                    await asyncio.sleep(1)
                    # 重新找 file input
                    file_input = page.locator('input[type="file"]').first
                    count = await file_input.count()
                
                if count == 0:
                    return UploadResult(
                        success=False,
                        message="File input element not found on page",
                        file_name=file_name,
                    )
            
            # 3. 上传文件
            await file_input.set_input_files(file_path)
            
            # 4. 等待上传处理（给平台时间处理文件）
            await asyncio.sleep(3)
            
            # 5. 检查是否出现附件上限警告
            warning_result = await self._check_page_warnings(page)
            if warning_result:
                return UploadResult(
                    success=False,
                    message=f"Upload blocked: {warning_result}",
                    file_name=file_name,
                    details={"warning": warning_result, "needs_new_chat": True},
                )
            
            # 6. 可选：检查上传指示器是否出现
            #    这一步可以不做硬性要求，因为不同页面的指示器不同
            #    先简单等待 3 秒后认为成功
            
            return UploadResult(
                success=True,
                message=f"File '{file_name}' uploaded successfully",
                file_name=file_name,
            )
            
        except Exception as e:
            logger.error(f"upload_file failed: {e}")
            return UploadResult(
                success=False,
                message=f"Failed to upload file: {e}",
                file_name=file_name,
                details={"error": str(e)},
            )
    
    async def _check_page_warnings(self, page: Page) -> Optional[str]:
        """扫描页面上是否有系统级警告/错误提示。
        
        检测内容（按优先级）：
        - 附件数量已达上限
        - session 被踢
        - 其他 Aizex 系统弹窗
        
        Returns:
            警告文本，如果没有警告则返回 None
        """
        # 检查多种可能的警告/toast/弹窗
        warning_patterns = [
            # 附件上限
            ('[class*="toast"], [class*="notification"], [class*="alert"], '
             '[class*="warning"], [class*="error-message"], [role="alert"]'),
        ]
        
        for selector in warning_patterns:
            elements = page.locator(selector)
            count = await elements.count()
            for i in range(count):
                text = (await elements.nth(i).text_content() or "").strip()
                if not text:
                    continue
                # 附件上限关键词
                if any(kw in text for kw in ["附件", "上限", "limit", "maximum", "too many"]):
                    return text
                # session 被踢
                if "其他地方登录" in text or "号池重进" in text:
                    return text
        
        return None
```

**伪代码流程：**
```
upload_file(file_path):
  1. 验证 file_path 是否存在
  2. 在页面上找 input[type="file"]
     - 如果找不到，尝试点击"附件"按钮后再找
     - 如果还找不到，返回失败
  3. 调用 file_input.set_input_files(file_path)
  4. sleep(3) 等待平台处理
  5. 检查页面是否出现警告（附件上限等）
     - 如果有警告，返回 {success: false, needs_new_chat: true}
  6. 返回成功
```

#### C. `src/browser/service.py` — 新增 service 层方法

```python
class AizexService:
    # ... 现有方法 ...
    
    async def upload_file(self, file_path: str) -> UploadResult:
        """上传文件，带锁和错误处理。"""
        async with self.run_locked("upload_file") as page:
            result = await self.actions.upload_file(file_path)
            
            # 如果上传触发了附件上限，标记需要新建对话
            if not result.success and result.details and result.details.get("needs_new_chat"):
                logger.warning(f"Attachment limit reached: {result.message}")
            
            return result
```

#### D. `src/mcp_server/schemas.py` — 新增 schema

```python
class UploadFileResult(ToolBase):
    """Result of file upload."""
    message: str = Field(description="Human-readable result message")
    file_name: str = Field(default="", description="Name of uploaded file")
    details: Optional[Dict[str, Any]] = Field(default=None)
```

#### E. `src/mcp_server/server.py` — 注册 MCP 工具

```python
@mcp.tool()
async def aizex_upload_file(file_path: str) -> UploadFileResult:
    """上传文件到当前对话。

    【规则】
    - file_path 必须是 Mac 本地的绝对路径。
    - 上传成功后，可以调用 aizex_send_message 发送附带的提示词。
    - 如果返回 needs_new_chat=true，说明附件已达上限，
      必须先调用 aizex_new_chat 新建对话，再重新上传。
    - 不要在上传失败后自动重试，告诉用户具体错误信息。
    """
    service = get_service_from_context()
    
    try:
        result = await service.upload_file(file_path)
        return UploadFileResult(
            **tool_base_from_state(service),
            message=result.message,
            file_name=result.file_name,
            details=result.details,
        )
    except Exception as e:
        return UploadFileResult(
            ok=False,
            state=service.state.status.value,
            error=str(e),
            message=f"Failed to upload file: {e}",
        )
```

### 1.3 AI Agent 使用流程

```
1. aizex_upload_file("/Users/xxx/document.pdf")
   → 如果返回 needs_new_chat: true
     → aizex_new_chat()
     → aizex_upload_file("/Users/xxx/document.pdf")  # 重试
2. aizex_send_message("请分析这个文档的内容")
3. aizex_wait_and_get()
```

---

## 二、下载检测与保存功能

### 2.1 设计决策

- **两个 MCP 工具**：
  - `aizex_check_downloads()` — 扫描当前页面，返回可下载文件列表
  - `aizex_download_file(index)` — 点击指定的下载按钮
- **也可以提供** `aizex_download_all()` — 一键下载所有检测到的文件
- **下载保存位置**：使用 `settings.browser_downloads_dir`（即 `/srv/aizex/downloads/`），Chromium 会自动保存到这里
- **Aizex 嗅探面板**：Aizex 油猴脚本或平台本身会嗅探 Claude 返回的文件，显示一个下载面板。我们需要同时检测这个面板和回复内的下载链接。

### 2.2 实现步骤

#### A. `config/selectors/aizex.yaml` — 新增选择器

```yaml
# 下载相关
download_link:
  primary: 'a[download], a[href*="/download"], a[href*="/mnt/user-data/outputs/"]'
  fallback: 'button:has-text("下载"), button:has-text("Download")'

# Aizex 嗅探面板（全局浮层）
sniff_panel:
  primary: '[class*="sniff"], [class*="download-panel"], [class*="file-list"]'
  fallback: '[class*="file-download"], [class*="detected-files"]'

sniff_panel_buttons:
  primary: '[class*="sniff"] a[href], [class*="download-panel"] a, [class*="file-list"] button'
  fallback: '[class*="sniff"] button, [class*="download-panel"] button'
```

#### B. `src/browser/actions.py` — 新增下载相关方法

```python
@dataclass
class DownloadLinkInfo:
    """一个可下载文件的信息。"""
    index: int
    text: str           # 按钮/链接的文本
    href: str           # URL（如果有）
    file_path: str      # 文件路径（从文本中提取）
    source: str         # "reply" | "sniff_panel" | "page"

@dataclass
class CheckDownloadsResult:
    success: bool
    downloads: List[DownloadLinkInfo]
    message: str

@dataclass 
class DownloadActionResult:
    success: bool
    message: str
    downloaded_count: int = 0
    details: Optional[Dict[str, Any]] = None


class BrowserActions:
    # ... 现有方法 ...
    
    async def check_downloads(self) -> CheckDownloadsResult:
        """扫描当前页面，查找所有可下载的文件。
        
        三重检测策略：
        1. 最后一条 AI 回复中的下载链接/按钮
        2. Aizex 嗅探面板中的下载链接
        3. 页面全局的下载按钮（兜底）
        
        Returns:
            CheckDownloadsResult，包含所有检测到的下载链接
        """
        page = await self._get_page()
        downloads: List[DownloadLinkInfo] = []
        seen_hrefs: set = set()  # 去重
        idx = 0
        
        try:
            # === 策略 1：在最后一条 assistant 回复中查找 ===
            last_responses = page.locator('[data-message-author-role="assistant"]')
            resp_count = await last_responses.count()
            
            if resp_count > 0:
                last_msg = last_responses.nth(resp_count - 1)
                # 查找回复内的 a 和 button
                candidates = last_msg.locator('a, button')
                cand_count = await candidates.count()
                
                for i in range(cand_count):
                    el = candidates.nth(i)
                    # 检查可见性
                    if not await el.is_visible():
                        continue
                    
                    text = (await el.text_content() or "").strip()
                    href = await el.get_attribute("href") or ""
                    has_download_attr = await el.get_attribute("download") is not None
                    el_class = await el.get_attribute("class") or ""
                    
                    is_download = (
                        text in ("下载", "Download", "download")
                        or "/download" in href
                        or "/mnt/user-data/outputs/" in href
                        or has_download_attr
                        or "download" in el_class.lower()
                    )
                    
                    if is_download and href not in seen_hrefs:
                        # 尝试从上下文提取文件路径
                        file_path = self._extract_file_path(text, href)
                        downloads.append(DownloadLinkInfo(
                            index=idx, text=text, href=href,
                            file_path=file_path, source="reply",
                        ))
                        seen_hrefs.add(href)
                        idx += 1
            
            # === 策略 2：检查 Aizex 嗅探面板 ===
            sniff_selectors = [
                '[class*="sniff"]', '[class*="download-panel"]',
                '[class*="file-list"]', '[class*="file-download"]',
            ]
            for sel in sniff_selectors:
                panel = page.locator(sel)
                if await panel.count() > 0:
                    btns = panel.locator('a[href], button')
                    btn_count = await btns.count()
                    for i in range(btn_count):
                        el = btns.nth(i)
                        if not await el.is_visible():
                            continue
                        text = (await el.text_content() or "").strip()
                        href = await el.get_attribute("href") or ""
                        if href not in seen_hrefs:
                            file_path = self._extract_file_path(text, href)
                            downloads.append(DownloadLinkInfo(
                                index=idx, text=text, href=href,
                                file_path=file_path, source="sniff_panel",
                            ))
                            seen_hrefs.add(href)
                            idx += 1
            
            return CheckDownloadsResult(
                success=True,
                downloads=downloads,
                message=f"Found {len(downloads)} downloadable files",
            )
            
        except Exception as e:
            logger.error(f"check_downloads failed: {e}")
            return CheckDownloadsResult(
                success=False, downloads=[],
                message=f"Failed to check downloads: {e}",
            )
    
    def _extract_file_path(self, text: str, href: str) -> str:
        """从文本或 href 中提取文件路径。"""
        import re
        # 从 href 中提取
        if "/mnt/user-data/outputs/" in href:
            return href.split("/mnt/user-data/outputs/")[-1]
        if "/home/claude/" in href:
            return href.split("/home/claude/")[-1]
        # 从 text 中提取文件名模式
        match = re.search(r'[\w\-]+\.\w{1,10}', text)
        if match:
            return match.group()
        return ""
    
    async def click_download(self, index: int) -> DownloadActionResult:
        """点击指定索引的下载按钮。
        
        先调用 check_downloads 获取列表，再根据 index 点击。
        
        Args:
            index: 下载链接的索引（从 check_downloads 返回的 index）
        """
        # 先重新扫描获取最新列表
        check_result = await self.check_downloads()
        if not check_result.success:
            return DownloadActionResult(
                success=False, message=check_result.message,
            )
        
        target = None
        for dl in check_result.downloads:
            if dl.index == index:
                target = dl
                break
        
        if target is None:
            return DownloadActionResult(
                success=False,
                message=f"Download index {index} not found. "
                        f"Available: {[d.index for d in check_result.downloads]}",
            )
        
        page = await self._get_page()
        
        try:
            # 根据 source 和 href/text 重新定位元素并点击
            if target.href:
                el = page.locator(f'a[href="{target.href}"]').first
            else:
                el = page.locator(f'button:has-text("{target.text}")').first
            
            if await el.count() == 0:
                return DownloadActionResult(
                    success=False,
                    message=f"Download button not found for index {index}",
                )
            
            # 使用 Playwright 的 download 事件来监听下载
            async with page.expect_download(timeout=30000) as download_info:
                await el.click()
            
            download = await download_info.value
            # 保存到配置的下载目录
            save_path = str(Path(self.engine.settings.browser_downloads_dir) / download.suggested_filename)
            await download.save_as(save_path)
            
            return DownloadActionResult(
                success=True,
                message=f"Downloaded: {download.suggested_filename}",
                downloaded_count=1,
                details={"save_path": save_path, "filename": download.suggested_filename},
            )
            
        except Exception as e:
            # 如果 expect_download 超时，可能文件是通过新标签页打开的
            # 这种情况下直接 click 就行，浏览器会自动下载
            logger.warning(f"expect_download failed, trying direct click: {e}")
            try:
                if target.href:
                    el = page.locator(f'a[href="{target.href}"]').first
                else:
                    el = page.locator(f'button:has-text("{target.text}")').first
                await el.click()
                await asyncio.sleep(3)  # 等待下载
                return DownloadActionResult(
                    success=True,
                    message=f"Clicked download for: {target.file_path or target.text}",
                    downloaded_count=1,
                )
            except Exception as e2:
                return DownloadActionResult(
                    success=False,
                    message=f"Failed to download: {e2}",
                    details={"error": str(e2)},
                )
    
    async def download_all(self) -> DownloadActionResult:
        """下载所有检测到的文件。"""
        check_result = await self.check_downloads()
        if not check_result.success or not check_result.downloads:
            return DownloadActionResult(
                success=True,
                message="No files to download",
                downloaded_count=0,
            )
        
        downloaded = 0
        errors = []
        for dl in check_result.downloads:
            result = await self.click_download(dl.index)
            if result.success:
                downloaded += 1
            else:
                errors.append(f"#{dl.index}: {result.message}")
            await asyncio.sleep(1)  # 间隔避免过快
        
        return DownloadActionResult(
            success=downloaded > 0,
            message=f"Downloaded {downloaded}/{len(check_result.downloads)} files",
            downloaded_count=downloaded,
            details={"errors": errors} if errors else None,
        )
```

**伪代码流程：**
```
check_downloads():
  1. 找到最后一条 assistant 消息
  2. 在消息内扫描所有 <a> 和 <button>，过滤出下载相关的
  3. 扫描 Aizex 嗅探面板
  4. 去重后返回列表

click_download(index):
  1. 重新扫描获取最新列表
  2. 根据 index 找到目标
  3. 用 page.expect_download() + click 下载
  4. 保存到 downloads 目录
  5. 如果 expect_download 失败，降级为直接 click

download_all():
  1. check_downloads 获取列表
  2. 逐个 click_download
  3. 返回统计
```

#### C. `src/browser/service.py` — 新增 service 层

```python
async def check_downloads(self) -> CheckDownloadsResult:
    async with self.run_locked("check_downloads") as page:
        return await self.actions.check_downloads()

async def download_file(self, index: int) -> DownloadActionResult:
    async with self.run_locked("download_file") as page:
        return await self.actions.click_download(index)

async def download_all(self) -> DownloadActionResult:
    async with self.run_locked("download_all") as page:
        return await self.actions.download_all()
```

#### D. `src/mcp_server/schemas.py` — 新增 schema

```python
class DownloadLinkInfo(BaseModel):
    index: int
    text: str
    href: str
    file_path: str
    source: str  # "reply" | "sniff_panel"

class CheckDownloadsResult(ToolBase):
    downloads: List[DownloadLinkInfo] = Field(default_factory=list)
    message: str = ""

class DownloadFileResult(ToolBase):
    message: str = ""
    downloaded_count: int = 0
    details: Optional[Dict[str, Any]] = None
```

#### E. `src/mcp_server/server.py` — 注册 MCP 工具

```python
@mcp.tool()
async def aizex_check_downloads() -> CheckDownloadsResult:
    """检查当前页面是否有可下载的文件。
    
    扫描最后一条 AI 回复和 Aizex 嗅探面板中的下载链接。
    返回可下载文件列表，每个文件有 index 编号。
    用 aizex_download_file(index) 下载指定文件。
    """
    service = get_service_from_context()
    try:
        result = await service.check_downloads()
        return CheckDownloadsResult(
            **tool_base_from_state(service),
            downloads=[...],  # 转换 dataclass 为 dict
            message=result.message,
        )
    except Exception as e:
        return CheckDownloadsResult(
            ok=False, state=service.state.status.value,
            error=str(e), downloads=[], message=f"Failed: {e}",
        )

@mcp.tool()
async def aizex_download_file(index: int = -1) -> DownloadFileResult:
    """下载指定索引的文件，或下载全部（index=-1）。
    
    【规则】
    - 先调用 aizex_check_downloads 查看可用文件列表。
    - index=-1 表示下载全部。
    - 文件保存到 Mac 本地的 downloads 目录。
    """
    service = get_service_from_context()
    try:
        if index == -1:
            result = await service.download_all()
        else:
            result = await service.download_file(index)
        return DownloadFileResult(
            **tool_base_from_state(service),
            message=result.message,
            downloaded_count=result.downloaded_count,
            details=result.details,
        )
    except Exception as e:
        return DownloadFileResult(
            ok=False, state=service.state.status.value,
            error=str(e), message=f"Failed: {e}",
        )
```

---

## 三、系统级错误感知框架（核心重点）

### 3.1 问题分析

现有系统只检测一种错误：session 被踢（`_is_kicked_response`）。但实际运行中还有很多错误场景：

| 错误类型 | 触发条件 | 严重程度 | 处理方式 |
|---------|---------|---------|---------|
| 附件数量达到上限 | 上传文件后页面提示 | 中 | 自动新建对话后重试 |
| Session 被踢 | 其他人登录了同一号池账号 | 高 | 返回错误，等用户手动恢复 |
| 消息发送失败 | 输入框/发送按钮不可用 | 中 | 返回错误，不自动重试 |
| 模型回复错误 | AI 返回"出错了"等系统提示 | 中 | 返回错误信息给调用方 |
| 页面崩溃/导航丢失 | 浏览器标签被关闭/跳转 | 高 | 尝试重新导航 |
| Cloudflare 拦截 | 弹出验证页面 | 高 | 返回错误，需人工干预 |
| 号池对话限制 | 平台限制单个 session 对话数 | 中 | 新建对话 |

### 3.2 设计原则

**两种调用场景的不同策略：**

1. **AI Agent 调用**：
   - 所有错误都 **明确返回**，让 Agent 决策
   - 绝不静默重试（Agent 会以为成功了）
   - 错误信息包含 `error_code` + `recoverable` + `suggested_action`

2. **脚本自动运行**：
   - 可恢复的错误 → 自动重试（有上限）
   - 不可恢复的错误 → 停止执行 + 发送通知
   - 所有错误都记录日志

**核心原则：宁可停下来报错，也不要在错误状态下继续工作。**

### 3.3 实现方案

#### A. 统一错误响应结构

在 `src/core/errors.py` 中新增：

```python
from enum import Enum

class ErrorCode(str, Enum):
    """标准化的错误代码。"""
    # 可自动恢复
    ATTACHMENT_LIMIT = "ATTACHMENT_LIMIT"       # 附件达上限，需新建对话
    SEND_COOLDOWN = "SEND_COOLDOWN"             # 发送冷却中
    PAGE_NAVIGATION_LOST = "PAGE_NAVIGATION_LOST"  # 页面跳转了
    
    # 需要人工干预
    SESSION_KICKED = "SESSION_KICKED"           # 号池被踢
    CLOUDFLARE_BLOCKED = "CLOUDFLARE_BLOCKED"   # CF 验证
    LOGIN_REQUIRED = "LOGIN_REQUIRED"           # 需要登录
    
    # 操作失败（不应重试）
    SELECTOR_NOT_FOUND = "SELECTOR_NOT_FOUND"   # 选择器失败
    FILE_NOT_FOUND = "FILE_NOT_FOUND"           # 文件不存在
    GENERATION_ERROR = "GENERATION_ERROR"       # AI 回复出错
    TIMEOUT = "TIMEOUT"                         # 超时
    UNKNOWN = "UNKNOWN"                         # 未知错误

class ErrorSeverity(str, Enum):
    LOW = "low"           # 可忽略，信息性的
    MEDIUM = "medium"     # 操作失败，但系统正常
    HIGH = "high"         # 系统可能不正常
    CRITICAL = "critical" # 系统不可用
```

#### B. 在 `schemas.py` 中扩展 ToolBase

```python
class ToolBase(BaseModel):
    ok: bool
    state: str
    error: Optional[str] = None
    
    # 新增：结构化错误信息
    error_code: Optional[str] = Field(
        default=None,
        description="机器可读的错误代码，如 ATTACHMENT_LIMIT, SESSION_KICKED"
    )
    recoverable: Optional[bool] = Field(
        default=None,
        description="此错误是否可以自动恢复。true=可重试，false=需人工干预，null=无错误"
    )
    suggested_action: Optional[str] = Field(
        default=None,
        description="建议的恢复操作，如 'call aizex_new_chat then retry'"
    )
```

#### C. 页面状态感知器 — `src/browser/page_sentinel.py`（新文件）

```python
"""PageSentinel：持续监控页面状态，检测异常。

不是一个后台线程，而是在每次 run_locked 进入时调用的检查函数。
"""

import logging
from dataclasses import dataclass
from typing import Optional, List
from playwright.async_api import Page

logger = logging.getLogger(__name__)


@dataclass
class PageDiagnosis:
    """页面诊断结果。"""
    healthy: bool
    issues: List[str]
    error_code: Optional[str] = None
    needs_navigation: bool = False
    needs_recovery: bool = False


class PageSentinel:
    """在每次操作前后检查页面状态。"""
    
    def __init__(self, settings):
        self.settings = settings
        # 记录上次成功操作时的 URL，用于检测页面跳转
        self.last_good_url: Optional[str] = None
    
    async def pre_check(self, page: Page) -> PageDiagnosis:
        """操作前的快速健康检查。在 run_locked 内调用。"""
        issues = []
        
        # 1. URL 检查：页面是否还在 Aizex 域名上
        current_url = page.url or ""
        if not current_url or current_url == "about:blank":
            return PageDiagnosis(
                healthy=False,
                issues=["Page is blank"],
                error_code="PAGE_NAVIGATION_LOST",
                needs_navigation=True,
            )
        
        if "memofun" not in current_url and "aizex" not in current_url:
            # 可能是 Cloudflare 验证页
            if "challenge" in current_url or "cloudflare" in current_url.lower():
                return PageDiagnosis(
                    healthy=False,
                    issues=["Cloudflare challenge detected"],
                    error_code="CLOUDFLARE_BLOCKED",
                    needs_recovery=True,
                )
            return PageDiagnosis(
                healthy=False,
                issues=[f"Page navigated away: {current_url}"],
                error_code="PAGE_NAVIGATION_LOST",
                needs_navigation=True,
            )
        
        # 2. 检查是否有系统级弹窗/遮挡
        # （例如"您的账号在其他地方登录"弹窗）
        kicked_text = await page.locator(':has-text("其他地方登录")').count()
        if kicked_text > 0:
            return PageDiagnosis(
                healthy=False,
                issues=["Session kicked detected"],
                error_code="SESSION_KICKED",
                needs_recovery=True,
            )
        
        # 3. 记录当前 URL 为最后正常 URL
        self.last_good_url = current_url
        
        return PageDiagnosis(healthy=True, issues=[])
    
    async def post_check(self, page: Page, action_name: str) -> PageDiagnosis:
        """操作后的检查。检测操作是否导致了异常状态。"""
        # 检查是否出现了错误 toast/弹窗
        error_selectors = [
            '[class*="toast"][class*="error"]',
            '[class*="alert"][class*="error"]',
            '[role="alert"]',
        ]
        
        for sel in error_selectors:
            elements = page.locator(sel)
            count = await elements.count()
            for i in range(count):
                if await elements.nth(i).is_visible():
                    text = (await elements.nth(i).text_content() or "").strip()
                    if text:
                        logger.warning(f"Post-check detected error after {action_name}: {text}")
                        return PageDiagnosis(
                            healthy=False,
                            issues=[text],
                            error_code=self._classify_error(text),
                        )
        
        return PageDiagnosis(healthy=True, issues=[])
    
    def _classify_error(self, text: str) -> str:
        """根据错误文本分类错误代码。"""
        text_lower = text.lower()
        if any(kw in text for kw in ["附件", "上限", "limit"]):
            return "ATTACHMENT_LIMIT"
        if any(kw in text for kw in ["其他地方登录", "号池重进"]):
            return "SESSION_KICKED"
        if "cloudflare" in text_lower:
            return "CLOUDFLARE_BLOCKED"
        return "UNKNOWN"
```

#### D. 改造 `service.py` 的 `run_locked` — 集成 PageSentinel

```python
class AizexService:
    def __init__(self, ...):
        # ... 现有初始化 ...
        self._sentinel = PageSentinel(settings)
    
    @asynccontextmanager
    async def run_locked(self, action_name: str):
        async with self._lock:
            try:
                page = await self.ensure_ready_page()
                
                # ★ 新增：操作前检查
                diagnosis = await self._sentinel.pre_check(page)
                if not diagnosis.healthy:
                    if diagnosis.needs_navigation:
                        # 尝试自动恢复：重新导航到聊天页
                        logger.warning(f"Pre-check failed, attempting navigation recovery: {diagnosis.issues}")
                        try:
                            await page.goto(self.settings.chat_url, wait_until='domcontentloaded', timeout=30000)
                            await asyncio.sleep(3)
                            # 重新检查
                            diagnosis2 = await self._sentinel.pre_check(page)
                            if not diagnosis2.healthy:
                                raise AizexError(
                                    f"Page unhealthy after navigation: {diagnosis2.issues}",
                                    details=diagnosis2.error_code,
                                )
                        except Exception as nav_error:
                            raise AizexError(
                                f"Navigation recovery failed: {nav_error}",
                                details=diagnosis.error_code,
                            )
                    elif diagnosis.needs_recovery:
                        # 不可自动恢复，直接抛出
                        raise AizexError(
                            f"Page requires manual recovery: {diagnosis.issues}",
                            details=diagnosis.error_code,
                        )
                
                self.state.transition_to(AizexStatus.BUSY, f"Running {action_name}")
                
                yield page
                
                # ★ 新增：操作后检查
                post_diag = await self._sentinel.post_check(page, action_name)
                if not post_diag.healthy:
                    logger.warning(f"Post-check warning after {action_name}: {post_diag.issues}")
                    # 不抛异常，只记录。具体处理由各 action 的返回值负责。
                
                self.state.transition_to(AizexStatus.READY)
                
            except LoginRequiredError as e:
                self.state.transition_to(AizexStatus.LOGIN_REQUIRED, str(e))
                await self.capture_debug_bundle(action_name)
                raise
            except Exception as e:
                self.state.transition_to(AizexStatus.ERROR, str(e))
                await self.capture_debug_bundle(action_name)
                raise
```

#### E. 改造 `wait_and_get` — 检测 AI 回复中的错误

在 `service.py` 的 `wait_and_get` 最后获取回复后，加入 AI 回复内容检测：

```python
async def wait_and_get(self, timeout_sec: int = 900) -> ResponseResult:
    # ... 现有逻辑 ...
    
    # 在获取最终回复后，检查内容是否是错误信息
    if result.success and result.text:
        error_info = self._check_response_for_errors(result.text)
        if error_info:
            result.message += f" | WARNING: {error_info['description']}"
            # 不修改 success，让调用方看到文本内容并自行判断
            # 但在 details 中附带错误信息
    
    return result

def _check_response_for_errors(self, text: str) -> Optional[Dict]:
    """检查 AI 回复文本是否包含系统错误信息。"""
    # 号池被踢
    if "您的账号在其他地方登录" in text:
        return {"code": "SESSION_KICKED", "description": "Session kicked by another login"}
    
    # ChatGPT 错误
    error_patterns = [
        ("出了点问题", "GENERATION_ERROR"),
        ("Something went wrong", "GENERATION_ERROR"),
        ("network error", "GENERATION_ERROR"),
        ("rate limit", "RATE_LIMITED"),
        ("对话已达到上限", "CONVERSATION_LIMIT"),
    ]
    for pattern, code in error_patterns:
        if pattern.lower() in text.lower():
            return {"code": code, "description": f"Detected error in response: {pattern}"}
    
    return None
```

### 3.4 MCP 工具 docstring 更新（关键！）

所有工具的 docstring 都是 AI Agent 的「操作手册」，必须清楚说明错误处理规则：

```python
@mcp.tool()
async def aizex_send_message(text: str) -> ActionResult:
    """发送消息到当前对话。

    【错误处理规则】
    1. ok=false + error_code=SEND_COOLDOWN → 等几秒后重试（最多 1 次）
    2. ok=false + error_code=SESSION_KICKED → 停止，告诉用户需要恢复
    3. ok=false + error_code=ATTACHMENT_LIMIT → 调用 aizex_new_chat 后重新上传+发送
    4. ok=false + 其他 → 不要重试，直接报告错误给用户
    5. ok=true → 立即调用 aizex_wait_and_get，不要重复发送
    
    【脚本模式】
    如果你是自动脚本的一部分，遇到 recoverable=false 的错误时必须停止，
    不要继续后续步骤。
    """
```

### 3.5 `wait_and_get` 增强版 — 自动检测下载

在 `wait_and_get` 返回后，可以自动附带下载信息：

```python
# 在 server.py 的 aizex_wait_and_get 中：
@mcp.tool()
async def aizex_wait_and_get(timeout_sec: int = 900) -> WaitAndGetResult:
    """等待回复并获取。
    
    如果回复中检测到可下载文件，会在 details.downloads 中列出。
    """
    service = get_service_from_context()
    result = await service.wait_and_get(timeout_sec)
    
    # 自动检查下载
    if result.success and result.text:
        try:
            check = await service.check_downloads()
            if check.downloads:
                # 附带下载信息
                result_details = result.details or {}
                result_details["available_downloads"] = [
                    {"index": d.index, "file_path": d.file_path, "source": d.source}
                    for d in check.downloads
                ]
                # 在 message 中提示
                result.message += f" | {len(check.downloads)} files available for download"
        except Exception:
            pass  # 下载检测失败不影响主流程
    
    return WaitAndGetResult(...)
```

---

## 四、文件清单和修改总结

### 新增文件
| 文件 | 内容 |
|------|------|
| `src/browser/page_sentinel.py` | PageSentinel 页面状态监控器 |

### 修改文件
| 文件 | 修改内容 |
|------|---------|
| `config/selectors/aizex.yaml` | 新增 file_input, file_attachment_indicator, attachment_limit_warning, download_link, sniff_panel, sniff_panel_buttons |
| `src/core/errors.py` | 新增 ErrorCode 枚举, ErrorSeverity 枚举 |
| `src/browser/actions.py` | 新增 UploadResult, DownloadLinkInfo, CheckDownloadsResult, DownloadActionResult 数据类；新增 upload_file, _check_page_warnings, check_downloads, _extract_file_path, click_download, download_all 方法 |
| `src/browser/service.py` | 新增 _sentinel 属性；新增 upload_file, check_downloads, download_file, download_all 方法；改造 run_locked 集成 pre_check/post_check；增强 wait_and_get 的错误检测和下载检测 |
| `src/mcp_server/schemas.py` | ToolBase 新增 error_code, recoverable, suggested_action 字段；新增 UploadFileResult, DownloadLinkInfo, CheckDownloadsResult, DownloadFileResult schema |
| `src/mcp_server/server.py` | 新增 aizex_upload_file, aizex_check_downloads, aizex_download_file 工具；增强 aizex_wait_and_get 的下载检测；所有工具的 docstring 加入错误处理规则 |

### 实现顺序建议

```
Phase 1: 错误框架（先做，因为后续功能都依赖它）
  1. errors.py — 新增 ErrorCode, ErrorSeverity
  2. schemas.py — 扩展 ToolBase
  3. page_sentinel.py — 新建
  4. service.py — 改造 run_locked

Phase 2: 文件上传
  5. aizex.yaml — 新增上传相关选择器
  6. actions.py — 新增 upload_file, _check_page_warnings
  7. service.py — 新增 upload_file
  8. schemas.py — 新增 UploadFileResult
  9. server.py — 注册 aizex_upload_file

Phase 3: 下载检测
  10. aizex.yaml — 新增下载相关选择器
  11. actions.py — 新增 check_downloads, click_download, download_all
  12. service.py — 新增 check_downloads, download_file, download_all
  13. schemas.py — 新增 CheckDownloadsResult, DownloadFileResult
  14. server.py — 注册 aizex_check_downloads, aizex_download_file
  15. server.py — 增强 aizex_wait_and_get 附带下载信息
```

---

## 五、关键注意事项

### 5.1 选择器验证
上面所有的 CSS 选择器都是推测性的，**必须在实际 Aizex 页面上验证**。建议：
1. 先在浏览器 DevTools 中手动验证每个选择器
2. 把验证后的选择器更新到 `aizex.yaml`
3. 如果选择器不对，优先调整 YAML 而不是硬编码到 Python 中

### 5.2 上传方式的选择
Playwright 的 `set_input_files()` 在大多数情况下比模拟拖放更可靠，但 ChatGPT 页面可能没有暴露 `<input type="file">`（而是通过 JS 动态创建）。如果 `set_input_files()` 不行，备选方案：

```python
# 方案 B：通过 page.dispatch_event 模拟拖放
async def _upload_via_drag_drop(self, page, file_path):
    # 读取文件内容
    with open(file_path, 'rb') as f:
        content = f.read()
    
    # 用 JS 创建 File 对象并触发 drop 事件
    await page.evaluate("""
        async (args) => {
            const { content, fileName, mimeType } = args;
            const blob = new Blob([new Uint8Array(content)], { type: mimeType });
            const file = new File([blob], fileName, { type: mimeType });
            const dt = new DataTransfer();
            dt.items.add(file);
            const input = document.querySelector('#prompt-textarea') 
                       || document.querySelector('[contenteditable="true"]');
            if (input) {
                ['dragenter', 'dragover', 'drop'].forEach(type => {
                    const evt = new DragEvent(type, { bubbles: true, cancelable: true });
                    Object.defineProperty(evt, 'dataTransfer', { value: dt });
                    input.dispatchEvent(evt);
                });
            }
        }
    """, {"content": list(content), "fileName": os.path.basename(file_path), "mimeType": "application/octet-stream"})
```

### 5.3 防止"静默失败"
这是你提出的核心担忧。关键措施：

1. **每个 MCP 工具返回都有 `ok` 字段**，调用方（Agent 或脚本）必须检查
2. **`error_code` 是机器可读的**，脚本可以 switch-case 处理
3. **`recoverable` 字段明确告诉调用方能否重试**
4. **`suggested_action` 字段给出具体恢复步骤**
5. **在 `run_locked` 中加入 pre_check**，每次操作前都验证页面状态
6. **日志记录所有异常**，即使不影响返回结果也要记录

### 5.4 脚本模式的推荐用法

```python
# 脚本调用示例
async def batch_process(items):
    for item in items:
        # 1. 每次操作前检查健康
        health = await mcp_call("aizex_health")
        if not health["ok"]:
            logger.error(f"Service unhealthy: {health}")
            send_notification(f"Aizex 服务异常: {health['error']}")
            break  # 停止，不继续
        
        # 2. 发送消息
        result = await mcp_call("aizex_send_message", text=item["prompt"])
        if not result["ok"]:
            if result.get("recoverable"):
                await asyncio.sleep(5)
                result = await mcp_call("aizex_send_message", text=item["prompt"])
            if not result["ok"]:
                logger.error(f"Send failed: {result}")
                send_notification(f"发送失败: {result['error']}")
                break
        
        # 3. 等待回复
        response = await mcp_call("aizex_wait_and_get")
        if not response["ok"]:
            logger.error(f"Wait failed: {response}")
            break
        
        # 4. 检查并下载文件
        if response.get("details", {}).get("available_downloads"):
            await mcp_call("aizex_download_file", index=-1)
```
