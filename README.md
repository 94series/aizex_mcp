# Aizex MCP

通过 Playwright 浏览器自动化控制 Aizex 号池（ChatGPT/Claude 共享账号平台），
以 MCP (Model Context Protocol) 协议暴露为工具，让 AI 助手（如 nanobot）能调用高级模型。

## 架构概览

```
Mac (本机)                          VPS (远程)
┌─────────────────────┐            ┌──────────────┐
│  Chrome (非headless) │            │   nanobot    │
│         ↑            │            │      ↑       │
│   Playwright 控制    │            │  MCP Client  │
│         ↑            │            │      ↑       │
│   BrowserEngine      │  SSH隧道   │  127.0.0.1   │
│         ↑            │ ◄────────► │    :8000     │
│   AizexService       │            └──────────────┘
│         ↑            │
│   FastMCP Server     │
│   (port 8000)        │
└─────────────────────┘
```

## 核心组件

### 浏览器层 (`src/browser/`)

- **engine.py** — BrowserEngine：管理 Playwright persistent context 的生命周期。
  非 headless 模式启动（headless 被 Cloudflare 拦截）。支持 `adopt_context()` 用于 session 恢复后接管新浏览器。

- **auth.py** — LoginManager：处理 Authing 登录流程。
  检测是否已登录、处理登录表单、等待跳转完成。支持 session 未过期时直接跳过登录。

- **actions.py** — BrowserActions：所有浏览器原子操作。
  包括发送消息、获取回复、检测生成状态、切换模型、管理对话列表、文件上传下载等。
  所有操作通过 CSS 选择器（配置在 aizex.yaml）定位页面元素。

- **recovery.py** — SessionRecovery：号池 session 恢复。
  当 session 被踢（其他用户登录同一账号）时，打开新浏览器重新走 Authing → 选号池 → 进入聊天的完整流程。恢复后通过 `engine.adopt_context()` 替换主浏览器。

- **selectors.py** — SelectorManager：从 YAML 加载 CSS 选择器，支持 primary/fallback。

- **state.py** — StateMachine：服务状态管理（READY/BUSY/ERROR/SESSION_KICKED/LOGIN_REQUIRED）。

- **service.py** — AizexService：编排层。
  协调 engine、auth、actions，提供锁机制（`run_locked`）保证操作串行化。
  实现 `wait_and_get` 的短锁轮询模式：短暂获取锁检查状态 → 释放锁等待 → 再次获取锁确认稳定。

- **page_sentinel.py** — PageSentinel：页面健康监控。
  在每次操作前后检查页面状态，检测异常（如被踢、登录过期、网络错误）。

### MCP 服务层 (`src/mcp_server/`)

- **server.py** — FastMCP 服务端，注册 13 个工具。
  包含服务端防护：send_message 3 秒冷却期、浏览器单例（多 session 共享）。
  使用统一的结果工厂模式（`_build_success_response` 和 `_build_error_response`）处理所有工具响应。
  工具 docstring 使用中文，通过 tools/list 传递给 AI 客户端作为使用规则。

- **schemas.py** — Pydantic 数据模型，定义每个工具的输入输出结构。

### 核心层 (`src/core/`)

- **settings.py** — Pydantic Settings，从 `.env` 加载配置。
  关键配置：browser_headless（默认 False）、poll_interval_ms、text_stability_window_ms。
  遵循单一职责原则，只管理静态配置。

- **session_store.py** — SessionStore：运行时会话状态管理。
  管理聊天URL和cookies的持久化，与Settings类分离，遵守单一职责原则。

- **errors.py** — 自定义异常类，包含标准化的错误字段提取（`error_fields_from_exception`）。

## MCP 工具列表

| 工具 | 用途 |
|------|------|
| `aizex_health` | 检查服务状态（READY/SESSION_KICKED） |
| `aizex_new_chat` | 新建对话 |
| `aizex_send_message` | 发送消息（3秒冷却） |
| `aizex_wait_and_get` | 等待回复完成并获取（默认超时900秒） |
| `aizex_get_last_response` | 获取最后一条回复 |
| `aizex_is_generating` | 检查是否正在生成 |
| `aizex_list_models` | 列出可用模型（支持SVG检测当前选中模型） |
| `aizex_select_model` | 切换模型 |
| `aizex_list_conversations` | 列出对话列表 |
| `aizex_select_conversation` | 切换对话 |
| `aizex_upload_file` | 上传文件到当前对话 |
| `aizex_check_downloads` | 检查当前页面可下载的文件 |
| `aizex_download_file` | 下载文件（index=-1下载全部） |
| `aizex_refresh_page` | 刷新当前页面（处理生成卡住或页面异常） |
| `aizex_recover_session` | 恢复被踢的 session（弹窗操作） |

## 最新功能更新

### 1. SessionStore 重构
- **问题**：Settings类同时管理静态配置和运行时状态，违反单一职责原则
- **解决方案**：新建`SessionStore`类专门管理运行时状态
- **功能**：
  - 保存/加载聊天URL（`.last_chat_url`）
  - 保存/加载会话cookies（`.last_cookies.json`）
  - 检查当前页面是否正确
  - 获取导航URL

### 2. 统一结果工厂模式
- **问题**：server.py中每个工具函数都有重复的try-except模板
- **解决方案**：提取`_build_success_response`和`_build_error_response`辅助函数
- **优势**：
  - 代码更简洁，减少重复
  - 错误处理标准化
  - 统一的响应格式

### 3. 智能模型检测
- **问题**：`is_current`字段检测不准确，文本匹配容易出错
- **解决方案**：使用SVG检测代替文本匹配
- **实现**：
  - 当前选中的模型有checkmark图标（SVG子元素）
  - 使用`await item.locator('svg').count() > 0`检测
  - 分组入口（有展开箭头SVG）通过`_is_group_entry`过滤

### 4. 文件管理功能
- **上传**：支持上传任意文件到当前对话
- **下载**：自动检测AI生成的可下载文件
- **特性**：
  - 智能文件路径提取
  - 支持批量下载
  - 安全的文件操作

### 5. 页面刷新功能
- **新增工具**：`aizex_refresh_page` 用于处理页面状态异常
- **使用场景**：
  - AI 生成卡住不动时
  - 页面状态异常时
  - `wait_and_get` 超时后需要重置页面状态
- **特性**：刷新后可能需要重新发送消息

### 6. 下载功能增强
- **URL 解码**：自动解码下载链接中的编码文件名
- **智能文件名选择**：优先使用从 URL path 参数提取的文件名，避免使用 Playwright 的 UUID 文件名
- **批量下载支持**：支持逗号和连接号组合的索引表达式（如 "0,2-4,7"）
- **全面消息扫描**：`aizex_check_downloads` 支持扫描所有对话消息，而不仅仅是最后一条

### 7. 会话状态跟踪
- **新增响应字段**：所有工具响应现在包含 `session_model` 和 `session_conversation_id` 字段
- **实时状态反馈**：AI agent 每次操作后都能看到当前会话状态
- **智能提取**：从页面 URL 自动提取对话 ID，从快照中获取当前模型

### 8. 使用规则优化
- **模型选择规则**：明确禁止在已有消息的对话中切换模型，尤其是 Claude 对话
- **正确使用顺序**：`aizex_new_chat` → `aizex_select_model` → `aizex_send_message`
- **文档更新**：更新相关工具的 docstring 以提供更清晰的使用指导

### 9. 多实例隔离支持
- **问题**：多个实例共用同一个 Chromium profile 目录导致 SingletonLock 冲突
- **解决方案**：按 `instance_id` 隔离所有浏览器相关路径
- **核心修改**：
  - **Settings 配置扩展**：新增 `instance_id` 和 `pool_index` 字段，支持环境变量配置
  - **路径隔离**：浏览器 profile、下载目录、artifacts 目录按 instance_id 添加后缀
  - **SessionStore 隔离**：URL 和 cookies 文件按 instance_id 添加后缀
  - **端口隔离**：Server 端口支持 `AIZEX_PORT` 环境变量配置
  - **启动策略**：非默认实例（instance_id != "0"）启动时强制走 recovery 进入指定号池
- **管理脚本**：新增 `aizex-multi.sh` 脚本支持多实例生命周期管理
- **使用示例**：
  ```bash
  # 启动 2 个实例，分别进 0 号和 3 号池
  ./aizex-multi.sh start 2 0,3
  
  # 查看状态
  ./aizex-multi.sh status
  
  # 停止所有实例
  ./aizex-multi.sh stop
  ```

## 关键技术决策

1. **非 headless 模式**：headless 浏览器被 Cloudflare 拦截，必须用非 headless。
2. **persistent context**：号池 session 依赖 WebSocket 连接，关闭浏览器即失效。使用 persistent context 保持 cookie 和连接。
3. **恢复时不关旧浏览器**：recovery 完成后通过 `adopt_context()` 直接替换主浏览器引用，避免 WebSocket 断开。
4. **短锁轮询**：`wait_and_get` 不长期持有锁，用"短锁检查 → 释放 → 等待 → 再检查"的模式，避免阻塞其他操作。
5. **send_message 冷却**：服务端强制 3 秒间隔，防止 AI 客户端连续发送导致页面混乱。
6. **动态 URL**：号池域名每次不同（如 a.memofun.net），恢复后通过 `settings.update_base_url()` 更新。
7. **单一职责原则**：Settings管配置，SessionStore管运行时状态，职责清晰分离。
8. **统一错误处理**：所有工具使用相同的结果工厂，错误响应格式一致。

## 部署架构

- **Mac 端**：运行 MCP Server + Chrome 浏览器 + SSH 隧道
- **VPS 端**：运行 nanobot（通过 SSH 隧道连接 Mac 的 MCP Server）
- **控制脚本**：
  - 单实例：`./aizex.sh start/stop/restart/status/test/log/tunnel`
  - 多实例：`./aizex-multi.sh start/stop/status/log`

## 快速开始

### 安装
```bash
git clone <repo-url> ~/aizex_mcp
cd ~/aizex_mcp
pip install -e .
playwright install chromium
```

### 配置
```bash
cp .env.example .env
# 编辑 .env，填入 Aizex 账号密码和 URL
```

关键配置项：
```bash
# Aizex URLs
AIZEX_BASE_URL=https://chat.aizex.com
AIZEX_CHAT_URL=/chat
AIZEX_LOGIN_URL=/login

# Authentication (required for login)
AIZEX_USERNAME=your_username_here
AIZEX_PASSWORD=your_password_here

# Browser settings (必须设置为 false)
AIZEX_BROWSER_HEADLESS=false

# 运行时状态存储
AIZEX_SESSION_STORE_DIR=./.session
```

### 运行
```bash
chmod +x aizex.sh
./aizex.sh start    # 启动 MCP 服务 + SSH 隧道
./aizex.sh test     # 端到端测试
./aizex.sh status   # 查看状态
```

### 开发模式运行
```bash
make install        # 安装依赖
make run            # 启动 MCP 服务器（开发模式）
```

### nanobot 连接
在 nanobot 的 config.json 中添加：
```json
{
  "tools": {
    "mcpServers": {
      "aizex": {
        "url": "http://127.0.0.1:8000/mcp"
      }
    }
  }
}
```

## 开发指南

### 项目结构
```
aizex_mcp/
├── src/
│   ├── browser/           # 浏览器自动化层
│   │   ├── actions.py     # 原子操作（发送消息、切换模型等）
│   │   ├── service.py     # 服务编排层
│   │   ├── engine.py      # 浏览器引擎
│   │   ├── recovery.py    # 会话恢复
│   │   ├── page_sentinel.py # 页面监控
│   │   └── ...
│   ├── mcp_server/        # MCP 服务层
│   │   ├── server.py      # FastMCP 服务端
│   │   └── schemas.py     # 数据模型
│   └── core/              # 核心层
│       ├── settings.py    # 配置管理
│       ├── session_store.py # 运行时状态管理
│       └── errors.py      # 错误处理
├── config/
│   └── selectors/
│       └── aizex.yaml     # CSS 选择器配置
├── tests/                 # 测试
├── .env.example          # 环境变量示例
├── aizex.sh              # 单实例控制脚本
├── aizex-multi.sh        # 多实例控制脚本
├── Makefile              # 构建脚本
└── pyproject.toml        # 项目配置
```

### 测试
```bash
# 运行所有测试
make test

# 运行特定测试
pytest tests/test_mcp_tools.py -xvs

# 测试模型列表功能
pytest tests/test_mcp_tools.py::test_aizex_list_models_tool -xvs
```

### 代码质量
```bash
# 代码格式化
make format

# 代码检查
make lint

# 类型检查
make type-check
```

## 故障排除

### 常见问题

1. **浏览器无法启动**
   - 检查 Chrome 是否已安装
   - 确认 `AIZEX_BROWSER_HEADLESS=false`
   - 查看日志：`./aizex.sh log`

2. **登录失败**
   - 检查 `.env` 中的用户名密码
   - 确认网络连接正常
   - 查看浏览器控制台错误

3. **会话被踢**
   - 自动恢复：`aizex_recover_session`
   - 手动恢复：重启服务 `./aizex.sh restart`

4. **文件上传失败**
   - 检查文件路径是否存在
   - 确认文件大小不超过限制
   - 查看页面是否支持文件上传

### 日志查看
```bash
./aizex.sh log      # 查看服务日志
tail -f aizex.log   # 实时查看日志
```

## 贡献指南

1. Fork 项目
2. 创建功能分支 (`git checkout -b feature/amazing-feature`)
3. 提交更改 (`git commit -m 'Add amazing feature'`)
4. 推送到分支 (`git push origin feature/amazing-feature`)
5. 创建 Pull Request

## 许可证

MIT License

## 联系方式

如有问题或建议，请通过项目 Issues 页面反馈。