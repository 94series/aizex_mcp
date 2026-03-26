#!/bin/bash
# ============================================
# Aizex MCP 一键控制脚本
# 用法：
#   ./aizex.sh start    启动服务 + SSH 隧道
#   ./aizex.sh stop     停止服务 + SSH 隧道
#   ./aizex.sh restart  重启全部
#   ./aizex.sh status   查看状态
#   ./aizex.sh test     快速测试
#   ./aizex.sh log      查看日志
#   ./aizex.sh tunnel   单独管理隧道
# ============================================

AIZEX_DIR="$HOME/aizex_mcp"
LOG_FILE="$AIZEX_DIR/runtime/aizex.log"
PID_FILE="$AIZEX_DIR/runtime/aizex.pid"
TUNNEL_PID_FILE="$AIZEX_DIR/tunnel.pid"
TUNNEL_LOG_FILE="$AIZEX_DIR/tunnel.log"

# ⚠️ 修改为你的 VPS 信息
VPS_USER="root"
VPS_HOST="119.28.202.71"
VPS_PORT="22"
TUNNEL_REMOTE_PORT="8000"
TUNNEL_LOCAL_PORT="8000"

# 颜色
GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
NC='\033[0m'

ok()   { echo -e "${GREEN}✅ $1${NC}"; }
fail() { echo -e "${RED}❌ $1${NC}"; }
warn() { echo -e "${YELLOW}⚠️  $1${NC}"; }
info() { echo -e "   $1"; }

# ---- 清理残留 ----
cleanup() {
    pkill -f "user-data-dir=/tmp/aizex-profile" 2>/dev/null
    pkill -f "user-data-dir=/tmp/aizex-recovery-profile" 2>/dev/null
    pkill -f "user-data-dir=/tmp/aizex-credits-profile" 2>/dev/null
    sleep 1
    rm -f /tmp/aizex-profile/SingletonLock 2>/dev/null
    rm -f /tmp/aizex-recovery-profile/SingletonLock 2>/dev/null
    rm -f /tmp/aizex-recovery-profile-*/SingletonLock 2>/dev/null
    rm -f /tmp/aizex-credits-profile-*/SingletonLock 2>/dev/null
}

# ---- 获取 MCP server PID ----
get_pid() {
    if [ -f "$PID_FILE" ]; then
        local pid=$(cat "$PID_FILE")
        if kill -0 "$pid" 2>/dev/null; then
            echo "$pid"
            return 0
        fi
    fi
    local pid=$(pgrep -f "src.mcp_server.server" | head -1)
    if [ -n "$pid" ]; then
        echo "$pid"
        return 0
    fi
    return 1
}

# ---- 获取隧道 PID ----
get_tunnel_pid() {
    if [ -f "$TUNNEL_PID_FILE" ]; then
        local pid=$(cat "$TUNNEL_PID_FILE")
        if kill -0 "$pid" 2>/dev/null; then
            echo "$pid"
            return 0
        fi
    fi
    local pid=$(pgrep -f "ssh.*-R.*${TUNNEL_REMOTE_PORT}:127.0.0.1:${TUNNEL_LOCAL_PORT}.*${VPS_HOST}" | head -1)
    if [ -n "$pid" ]; then
        echo "$pid"
        return 0
    fi
    return 1
}

# ---- 启动隧道 ----
start_tunnel() {
    local tunnel_pid=$(get_tunnel_pid)
    if [ -n "$tunnel_pid" ]; then
        ok "隧道已在运行 (PID: $tunnel_pid)"
        return 0
    fi

    info "启动 SSH 隧道到 VPS ($VPS_HOST)..."
    nohup ssh \
        -R ${TUNNEL_REMOTE_PORT}:127.0.0.1:${TUNNEL_LOCAL_PORT} \
        -N \
        -o ServerAliveInterval=30 \
        -o ServerAliveCountMax=3 \
        -o ExitOnForwardFailure=yes \
        -o StrictHostKeyChecking=accept-new \
        -p ${VPS_PORT} \
        ${VPS_USER}@${VPS_HOST} \
        > "$TUNNEL_LOG_FILE" 2>&1 &
    local new_pid=$!
    echo "$new_pid" > "$TUNNEL_PID_FILE"

    sleep 3
    if kill -0 "$new_pid" 2>/dev/null; then
        ok "隧道已建立 (PID: $new_pid)"
        return 0
    else
        fail "隧道启动失败！查看日志:"
        tail -5 "$TUNNEL_LOG_FILE" 2>/dev/null | sed 's/^/  /'
        return 1
    fi
}

# ---- 停止隧道 ----
stop_tunnel() {
    local tunnel_pid=$(get_tunnel_pid)
    if [ -z "$tunnel_pid" ]; then
        info "隧道未在运行"
        rm -f "$TUNNEL_PID_FILE"
        return 0
    fi

    kill "$tunnel_pid" 2>/dev/null
    sleep 1
    if kill -0 "$tunnel_pid" 2>/dev/null; then
        kill -9 "$tunnel_pid" 2>/dev/null
    fi
    rm -f "$TUNNEL_PID_FILE"
    ok "隧道已停止"
}

# ---- 启动 ----
do_start() {
    echo ""
    echo "🚀 启动 Aizex MCP 服务..."
    echo ""

    local pid=$(get_pid)
    if [ -n "$pid" ]; then
        fail "服务已在运行 (PID: $pid)"
        info "如需重启请用: ./aizex.sh restart"
        return 1
    fi

    info "清理残留进程和锁文件..."
    cleanup
    ok "清理完成"

    cd "$AIZEX_DIR" || { fail "找不到项目目录: $AIZEX_DIR"; return 1; }

    if [ ! -f ".env" ]; then
        fail "找不到 .env 配置文件"
        return 1
    fi

    # 启动 MCP Server
    info "启动 MCP Server..."
    nohup python3 -m src.mcp_server.server > "$LOG_FILE" 2>&1 &
    local new_pid=$!
    echo "$new_pid" > "$PID_FILE"

    info "等待服务就绪..."
    for i in $(seq 1 15); do
        sleep 2
        if ! kill -0 "$new_pid" 2>/dev/null; then
            fail "服务启动失败！查看日志:"
            tail -20 "$LOG_FILE"
            return 1
        fi
        local result=$(curl -s -o /dev/null -w "%{http_code}" \
            -X POST http://127.0.0.1:8000/mcp \
            -H "Content-Type: application/json" \
            -H "Accept: application/json, text/event-stream" \
            -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"test","version":"0.1"}}}' \
            2>/dev/null)
        if [ "$result" = "200" ]; then
            ok "MCP 服务启动成功 (PID: $new_pid)"
            break
        fi
    done

    # 启动隧道
    echo ""
    start_tunnel

    echo ""
    info "地址: http://127.0.0.1:8000/mcp"
    info "日志: $LOG_FILE"
    echo ""
}

# ---- 停止 ----
do_stop() {
    echo ""
    echo "🛑 停止 Aizex MCP 服务..."
    echo ""

    stop_tunnel

    local pid=$(get_pid)
    if [ -z "$pid" ]; then
        warn "MCP 服务未在运行"
        # 仍然做一次完整清理，防止有漏网的
        pkill -f "src.mcp_server.server" 2>/dev/null
        sleep 1
        pkill -9 -f "src.mcp_server.server" 2>/dev/null
        cleanup
        rm -f "$PID_FILE"
        echo ""
        return 0
    fi

    info "停止 MCP 服务 (PID: $pid)..."
    
    # 先杀主进程
    kill "$pid" 2>/dev/null
    sleep 1
    
    # 再杀所有相关进程（子进程可能还活着）
    pkill -f "src.mcp_server.server" 2>/dev/null
    
    # 等所有相关进程死掉，最多等 10 秒
    for i in $(seq 1 10); do
        if ! pgrep -f "src.mcp_server.server" >/dev/null 2>&1; then
            break
        fi
        sleep 1
    done

    # 还有残留就强杀
    if pgrep -f "src.mcp_server.server" >/dev/null 2>&1; then
        warn "进程未响应，强制终止..."
        pkill -9 -f "src.mcp_server.server" 2>/dev/null
        sleep 1
    fi

    cleanup
    rm -f "$PID_FILE"
    ok "服务已停止"
    echo ""
}

# ---- 重启 ----
do_restart() {
    do_stop
    sleep 2
    do_start
}

# ---- 状态 ----
do_status() {
    echo ""
    echo "📊 Aizex MCP 服务状态"
    echo ""

    local pid=$(get_pid)
    if [ -n "$pid" ]; then
        ok "MCP 服务运行中 (PID: $pid)"
    else
        fail "MCP 服务未运行"
    fi

    local tunnel_pid=$(get_tunnel_pid)
    if [ -n "$tunnel_pid" ]; then
        ok "SSH 隧道运行中 (PID: $tunnel_pid) → $VPS_HOST"
    else
        fail "SSH 隧道未运行"
    fi

    if [ -n "$pid" ]; then
        local response=$(curl -s --max-time 3 -X POST http://127.0.0.1:8000/mcp \
            -H "Content-Type: application/json" \
            -H "Accept: application/json, text/event-stream" \
            -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"test","version":"0.1"}}}' \
            2>/dev/null)
        if echo "$response" | python3 -c "import sys,json; json.load(sys.stdin)" 2>/dev/null; then
            ok "MCP 协议正常"
        else
            fail "MCP 协议无响应"
        fi
    fi

    echo ""
    info "日志末尾:"
    echo "  ─────────────────────────────"
    tail -5 "$LOG_FILE" 2>/dev/null | sed 's/^/  /'
    echo "  ─────────────────────────────"
    echo ""
}

# ---- 快速测试 ----
do_test() {
    echo ""
    echo "🧪 快速测试 Aizex MCP..."
    echo ""

    local pid=$(get_pid)
    if [ -z "$pid" ]; then
        fail "服务未运行，请先 ./aizex.sh start"
        return 1
    fi

    info "[1/4] 初始化 MCP session..."
    local init_response=$(curl -s -D /tmp/aizex_headers.txt \
        -X POST http://127.0.0.1:8000/mcp \
        -H "Content-Type: application/json" \
        -H "Accept: application/json, text/event-stream" \
        -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"test","version":"0.1"}}}' \
        2>/dev/null)

    local session_id=$(grep -i "mcp-session-id" /tmp/aizex_headers.txt | tr -d '\r' | awk '{print $2}')
    if [ -z "$session_id" ]; then
        fail "无法获取 session id"
        return 1
    fi
    ok "Session: ${session_id:0:12}..."

    info "[2/4] 检查 health..."
    local health=$(curl -s -X POST http://127.0.0.1:8000/mcp \
        -H "Content-Type: application/json" \
        -H "Accept: application/json, text/event-stream" \
        -H "mcp-session-id: $session_id" \
        -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"aizex_health","arguments":{}}}' \
        2>/dev/null)

    local state=$(echo "$health" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d['result']['structuredContent']['state'])" 2>/dev/null)
    local url=$(echo "$health" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d['result']['structuredContent']['page_url'])" 2>/dev/null)

    if [ "$state" = "READY" ]; then
        ok "状态: $state | 页面: $url"
    else
        fail "状态: $state"
        info "可能需要 recover_session"
        return 1
    fi

    info "[3/4] 发送测试消息..."
    curl -s -X POST http://127.0.0.1:8000/mcp \
        -H "Content-Type: application/json" \
        -H "Accept: application/json, text/event-stream" \
        -H "mcp-session-id: $session_id" \
        -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"aizex_new_chat","arguments":{}}}' >/dev/null 2>&1

    curl -s -X POST http://127.0.0.1:8000/mcp \
        -H "Content-Type: application/json" \
        -H "Accept: application/json, text/event-stream" \
        -H "mcp-session-id: $session_id" \
        -d '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"aizex_send_message","arguments":{"text":"回复OK两个字母即可"}}}' >/dev/null 2>&1
    ok "消息已发送"

    info "[4/4] 等待回复..."
    local reply=$(curl -s -X POST http://127.0.0.1:8000/mcp \
        -H "Content-Type: application/json" \
        -H "Accept: application/json, text/event-stream" \
        -H "mcp-session-id: $session_id" \
        -d '{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"aizex_wait_and_get","arguments":{"timeout_sec":30}}}' \
        2>/dev/null)

    local text=$(echo "$reply" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d['result']['structuredContent']['text'])" 2>/dev/null)

    if [ -n "$text" ] && [ "$text" != "" ]; then
        ok "收到回复: $text"
    else
        local msg=$(echo "$reply" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d['result']['structuredContent']['message'])" 2>/dev/null)
        fail "未收到回复: $msg"
    fi

    echo ""
    rm -f /tmp/aizex_headers.txt
}

# ---- 隧道管理 ----
do_tunnel() {
    case "${2:-status}" in
        start)   echo ""; start_tunnel; echo "" ;;
        stop)    echo ""; stop_tunnel; echo "" ;;
        restart) echo ""; stop_tunnel; sleep 1; start_tunnel; echo "" ;;
        status|*)
            echo ""
            local tunnel_pid=$(get_tunnel_pid)
            if [ -n "$tunnel_pid" ]; then
                ok "SSH 隧道运行中 (PID: $tunnel_pid) → $VPS_HOST"
            else
                fail "SSH 隧道未运行"
                info "启动: ./aizex.sh tunnel start"
            fi
            echo ""
            ;;
    esac
}

# ---- 查看日志 ----
do_log() {
    if [ ! -f "$LOG_FILE" ]; then
        fail "日志文件不存在"
        return 1
    fi
    echo ""
    echo "📋 实时日志 (Ctrl+C 退出)"
    echo "─────────────────────────────"
    tail -f "$LOG_FILE"
}

# ---- 主入口 ----
case "${1:-help}" in
    start)   do_start ;;
    stop)    do_stop ;;
    restart) do_restart ;;
    status)  do_status ;;
    test)    do_test ;;
    tunnel)  do_tunnel "$@" ;;
    log)     do_log ;;
    *)
        echo ""
        echo "🐈 Aizex MCP 控制面板"
        echo ""
        echo "  用法: ./aizex.sh <命令>"
        echo ""
        echo "  start    启动服务 + SSH 隧道（一键全开）"
        echo "  stop     停止服务 + SSH 隧道（一键全关）"
        echo "  restart  重启全部"
        echo "  status   查看状态（服务 + 隧道）"
        echo "  test     快速测试（发消息+收回复）"
        echo "  log      查看实时日志"
        echo ""
        echo "  tunnel start    单独启动隧道"
        echo "  tunnel stop     单独停止隧道"
        echo "  tunnel restart  单独重启隧道"
        echo ""
        ;;
esac
