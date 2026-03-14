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
  包括发送消息、获取回复、检测生成状态、切换模型、管理对话列表等。
  所有操作通过 CSS 选择器（配置在 aizex.yaml）定位页面元素。

- **recovery.py** — SessionRecovery：号池 session 恢复。
  当 session 被踢（其他用户登录同一账号）时，打开新浏览器重新走 Authing → 选号池 → 进入聊天的完整流程。恢复后通过 `engine.adopt_context()` 替换主浏览器。

- **selectors.py** — SelectorManager：从 YAML 加载 CSS 选择器，支持 primary/fallback。

- **state.py** — StateMachine：服务状态管理（READY/BUSY/ERROR/SESSION_KICKED/LOGIN_REQUIRED）。

- **service.py** — AizexService：编排层。
  协调 engine、auth、actions，提供锁机制（`run_locked`）保证操作串行化。
  实现 `wait_and_get` 的短锁轮询模式：短暂获取锁检查状态 → 释放锁等待 → 再次获取锁确认稳定。

### MCP 服务层 (`src/mcp_server/`)

- **server.py** — FastMCP 服务端，注册 11 个工具。
  包含服务端防护：send_message 3 秒冷却期、浏览器单例（多 session 共享）。
  工具 docstring 使用中文，通过 tools/list 传递给 AI 客户端作为使用规则。

- **schemas.py** — Pydantic 数据模型，定义每个工具的输入输出结构。

### 配置层 (`src/core/`)

- **settings.py** — Pydantic Settings，从 `.env` 加载配置。
  关键配置：browser_headless（默认 False）、poll_interval_ms、text_stability_window_ms。

- **errors.py** — 自定义异常类。

## MCP 工具列表

| 工具 | 用途 |
|------|------|
| `aizex_health` | 检查服务状态（READY/SESSION_KICKED） |
| `aizex_new_chat` | 新建对话 |
| `aizex_send_message` | 发送消息（3秒冷却） |
| `aizex_wait_and_get` | 等待回复完成并获取（默认超时900秒） |
| `aizex_get_last_response` | 获取最后一条回复 |
| `aizex_is_generating` | 检查是否正在生成 |
| `aizex_list_models` | 列出可用模型 |
| `aizex_select_model` | 切换模型 |
| `aizex_list_conversations` | 列出对话列表 |
| `aizex_select_conversation` | 切换对话 |
| `aizex_recover_session` | 恢复被踢的 session（弹窗操作） |

## 关键技术决策

1. **非 headless 模式**：headless 浏览器被 Cloudflare 拦截，必须用非 headless。
2. **persistent context**：号池 session 依赖 WebSocket 连接，关闭浏览器即失效。使用 persistent context 保持 cookie 和连接。
3. **恢复时不关旧浏览器**：recovery 完成后通过 `adopt_context()` 直接替换主浏览器引用，避免 WebSocket 断开。
4. **短锁轮询**：`wait_and_get` 不长期持有锁，用"短锁检查 → 释放 → 等待 → 再检查"的模式，避免阻塞其他操作。
5. **send_message 冷却**：服务端强制 3 秒间隔，防止 AI 客户端连续发送导致页面混乱。
6. **动态 URL**：号池域名每次不同（如 a.memofun.net），恢复后通过 `settings.update_base_url()` 更新。

## 部署架构

- **Mac 端**：运行 MCP Server + Chrome 浏览器 + SSH 隧道
- **VPS 端**：运行 nanobot（通过 SSH 隧道连接 Mac 的 MCP Server）
- **控制脚本**：`./aizex.sh start/stop/restart/status/test/log/tunnel`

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

## 项目结构

```
aizex_mcp/
├── src/
│   ├── browser/           # 浏览器自动化层
│   │   ├── engine.py     # 浏览器引擎
│   │   ├── auth.py       # 登录管理
│   │   ├── actions.py    # 页面操作
│   │   ├── recovery.py   # session 恢复
│   │   ├── selectors.py  # CSS 选择器管理
│   │   ├── state.py      # 状态机
│   │   └── service.py    # 服务编排
│   ├── mcp_server/       # MCP 服务层
│   │   ├── server.py     # FastMCP 服务器
│   │   └── schemas.py    # 数据模型
│   └── core/             # 核心配置
│       ├── settings.py   # 配置管理
│       └── errors.py     # 异常定义
├── config/
│   └── selectors/
│       └── aizex.yaml    # CSS 选择器配置
├── tests/                # 测试文件
├── aizex.sh              # 一键控制脚本
├── Makefile              # 构建命令
├── pyproject.toml        # Python 项目配置
└── .env.example          # 环境变量模板
```

## 已知限制

- Mac 合盖/休眠后浏览器断开，需要 `./aizex.sh restart`
- 号池 session 可能被其他用户踢，需要 recover_session
- SSH 隧道可能断开，需要 `./aizex.sh tunnel restart`
- nanobot 连接 MCP 失败会直接崩溃（nanobot 的设计问题），需要确保隧道在 nanobot 启动前就通
- 浏览器自动化依赖页面 DOM 结构，Aizex 前端更新可能导致选择器失效

## 故障排除

### 常见问题

1. **浏览器启动失败**
   - 检查 Playwright 安装：`playwright install chromium`
   - 检查 Chrome 是否已安装
   - 确保 `AIZEX_BROWSER_HEADLESS=false`

2. **登录失败**
   - 检查 `.env` 中的用户名密码是否正确
   - 检查网络连接是否能访问 Aizex 网站
   - 查看日志：`./aizex.sh log`

3. **MCP 连接失败**
   - 检查服务是否运行：`./aizex.sh status`
   - 检查隧道状态：`./aizex.sh tunnel status`
   - 检查端口占用：`lsof -i :8000`

4. **Session 被踢**
   - 调用 `aizex_recover_session` 工具恢复
   - 或手动重启：`./aizex.sh restart`

### 日志查看
```bash
./aizex.sh log          # 查看 MCP 服务日志
tail -f tunnel.log      # 查看隧道日志
```

## 项目状态

技术层面完整可用。已进入价值闭环阶段：
- ✅ 浏览器自动化
- ✅ MCP 工具暴露
- ✅ Session 恢复
- ✅ 一键运维脚本
- ✅ SSH 隧道管理
- 🔲 nanobot SOUL.md 路由规则
- 🔲 Aizex 交互存档（aizex-archive/）
- 🔲 每日定时任务

## 开发指南

### 运行测试
```bash
make test              # 运行所有测试
make test-state_machine # 运行特定测试
make test-all          # 运行测试并生成覆盖率报告
```

### 代码质量
```bash
# 格式化代码
black src/ tests/

# 代码检查
ruff check src/ tests/

# 类型检查
mypy src/
```

### 添加新工具
1. 在 `src/mcp_server/schemas.py` 中定义输入输出模型
2. 在 `src/mcp_server/server.py` 中添加 `@mcp.tool()` 装饰的函数
3. 在 `src/browser/service.py` 中实现对应的服务方法
4. 更新 README.md 中的工具列表

## 许可证

MIT License