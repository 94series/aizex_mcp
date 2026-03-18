#!/bin/bash
# ============================================
# Aizex MCP 多实例启动/停止脚本
#
# 用法：
#   ./aizex-multi.sh start 2 0,3     启动 2 个实例，分别进 0 号和 3 号池
#   ./aizex-multi.sh stop             停止所有实例
#   ./aizex-multi.sh status           查看所有实例状态
#
# 实例 0 → 端口 8000，号池 #0
# 实例 1 → 端口 8001，号池 #3
# 实例 N → 端口 800N，号池 #指定
# ============================================

AIZEX_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASE_PORT=8000

GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
NC='\033[0m'

ok()   { echo -e "${GREEN}✅ $1${NC}"; }
fail() { echo -e "${RED}❌ $1${NC}"; }
warn() { echo -e "${YELLOW}⚠️  $1${NC}"; }
info() { echo -e "   $1"; }

# ---- 清理某个实例的残留 ----
cleanup_instance() {
    local id=$1
    pkill -f "AIZEX_INSTANCE_ID=${id}.*src.mcp_server.server" 2>/dev/null
    pkill -f "user-data-dir=/tmp/aizex-recovery-profile-${id}" 2>/dev/null
    pkill -f "user-data-dir=/tmp/aizex-credits-profile-${id}" 2>/dev/null
    rm -f "/tmp/aizex-recovery-profile-${id}/SingletonLock" 2>/dev/null
    rm -f "/tmp/aizex-credits-profile-${id}/SingletonLock" 2>/dev/null
    # 清理该实例的浏览器 profile 锁
    # profile 目录可能在 /srv/aizex/profile-N 或 .env 配置的其他路径
    for dir in /srv/aizex/profile-${id} /tmp/aizex-profile-${id}; do
        rm -f "$dir/SingletonLock" 2>/dev/null
    done
}

# ---- 清理全部 ----
cleanup_all() {
    for i in $(seq 0 9); do
        cleanup_instance $i
    done
    # 也清理默认的（无 instance_id 后缀的）
    pkill -f "src.mcp_server.server" 2>/dev/null
    pkill -f "user-data-dir=/tmp/aizex-recovery-profile" 2>/dev/null
    # 清理多实例的浏览器 profile 锁
    for dir in /srv/aizex/profile-*; do
        rm -f "$dir/SingletonLock" 2>/dev/null
    done
    sleep 1
    rm -f /tmp/aizex-recovery-profile/SingletonLock 2>/dev/null
    rm -f /tmp/aizex-recovery-profile-*/SingletonLock 2>/dev/null
    rm -f /tmp/aizex-credits-profile-*/SingletonLock 2>/dev/null
}

# ---- 启动 ----
do_start() {
    local num_instances=$1
    local pools_str=$2

    if [ -z "$num_instances" ] || [ -z "$pools_str" ]; then
        echo ""
        echo "用法: ./aizex-multi.sh start <实例数> <号池列表>"
        echo "示例: ./aizex-multi.sh start 2 0,3"
        echo ""
        return 1
    fi

    # 解析号池列表
    IFS=',' read -ra POOLS <<< "$pools_str"

    if [ ${#POOLS[@]} -ne "$num_instances" ]; then
        fail "号池数量 (${#POOLS[@]}) 不等于实例数 ($num_instances)"
        return 1
    fi

    echo ""
    echo "🚀 启动 $num_instances 个 Aizex MCP 实例..."
    echo ""

    # 先停掉单实例服务（如果在跑）
    local single_pid=$(pgrep -f "src.mcp_server.server" | head -1)
    if [ -n "$single_pid" ]; then
        warn "检测到单实例服务在运行 (PID: $single_pid)，先停止..."
        kill "$single_pid" 2>/dev/null
        sleep 2
    fi

    cleanup_all

    cd "$AIZEX_DIR" || { fail "找不到项目目录: $AIZEX_DIR"; return 1; }

    for i in $(seq 0 $((num_instances - 1))); do
        local port=$((BASE_PORT + i))
        local pool=${POOLS[$i]}
        local log_file="${AIZEX_DIR}/aizex_instance_${i}.log"
        local pid_file="${AIZEX_DIR}/aizex_instance_${i}.pid"

        info "启动实例 $i → 端口 $port，号池 #$pool ..."

        AIZEX_PORT=$port \
        AIZEX_INSTANCE_ID=$i \
        AIZEX_POOL_INDEX=$pool \
        nohup python3 -m src.mcp_server.server > "$log_file" 2>&1 &

        local new_pid=$!
        echo "$new_pid" > "$pid_file"

        # 等待服务就绪
        local ready=false
        for attempt in $(seq 1 20); do
            sleep 2
            if ! kill -0 "$new_pid" 2>/dev/null; then
                fail "实例 $i 启动失败！查看日志: $log_file"
                tail -10 "$log_file" 2>/dev/null | sed 's/^/  /'
                break
            fi
            local http_code=$(curl -s -o /dev/null -w "%{http_code}" \
                -X POST "http://127.0.0.1:${port}/mcp" \
                -H "Content-Type: application/json" \
                -H "Accept: application/json, text/event-stream" \
                -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"test","version":"0.1"}}}' \
                2>/dev/null)
            if [ "$http_code" = "200" ]; then
                ok "实例 $i 就绪 (PID: $new_pid, 端口: $port, 号池: #$pool)"
                ready=true
                break
            fi
        done

        if [ "$ready" = false ]; then
            warn "实例 $i 未在 40 秒内就绪，可能仍在启动中"
        fi

        # 实例之间等一下，避免同时弹浏览器
        if [ $i -lt $((num_instances - 1)) ]; then
            sleep 3
        fi
    done

    echo ""
    info "所有实例已启动。Agent 配置："
    for i in $(seq 0 $((num_instances - 1))); do
        local port=$((BASE_PORT + i))
        info "  aizex-$i → http://127.0.0.1:${port}/mcp"
    done
    echo ""
}

# ---- 停止 ----
do_stop() {
    echo ""
    echo "🛑 停止所有 Aizex MCP 实例..."
    echo ""

    for pid_file in "${AIZEX_DIR}"/aizex_instance_*.pid; do
        if [ -f "$pid_file" ]; then
            local pid=$(cat "$pid_file")
            local instance=$(basename "$pid_file" | sed 's/aizex_instance_//;s/\.pid//')
            if kill -0 "$pid" 2>/dev/null; then
                kill "$pid" 2>/dev/null
                ok "实例 $instance 已停止 (PID: $pid)"
            fi
            rm -f "$pid_file"
        fi
    done

    cleanup_all
    ok "全部清理完成"
    echo ""
}

# ---- 状态 ----
do_status() {
    echo ""
    echo "📊 Aizex MCP 实例状态"
    echo ""

    local found=false
    for pid_file in "${AIZEX_DIR}"/aizex_instance_*.pid; do
        if [ -f "$pid_file" ]; then
            found=true
            local pid=$(cat "$pid_file")
            local instance=$(basename "$pid_file" | sed 's/aizex_instance_//;s/\.pid//')
            local port=$((BASE_PORT + instance))
            if kill -0 "$pid" 2>/dev/null; then
                # 检查 HTTP 响应
                local http_code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 3 \
                    -X POST "http://127.0.0.1:${port}/mcp" \
                    -H "Content-Type: application/json" \
                    -H "Accept: application/json, text/event-stream" \
                    -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"test","version":"0.1"}}}' \
                    2>/dev/null)
                if [ "$http_code" = "200" ]; then
                    ok "实例 $instance: 运行中 (PID: $pid, 端口: $port, HTTP: OK)"
                else
                    warn "实例 $instance: 进程在但 HTTP 异常 (PID: $pid, 端口: $port, HTTP: $http_code)"
                fi
            else
                fail "实例 $instance: 进程已退出 (PID: $pid)"
                rm -f "$pid_file"
            fi
        fi
    done

    if [ "$found" = false ]; then
        info "没有多实例在运行"
        # 检查单实例
        local single_pid=$(pgrep -f "src.mcp_server.server" | head -1)
        if [ -n "$single_pid" ]; then
            ok "单实例模式运行中 (PID: $single_pid, 端口: 8000)"
        fi
    fi
    echo ""
}

# ---- 查看日志 ----
do_log() {
    local instance=${1:-0}
    local log_file="${AIZEX_DIR}/aizex_instance_${instance}.log"
    if [ -f "$log_file" ]; then
        tail -50f "$log_file"
    else
        fail "日志文件不存在: $log_file"
    fi
}

# ---- 主入口 ----
case "${1:-}" in
    start)   shift; do_start "$@" ;;
    stop)    do_stop ;;
    status)  do_status ;;
    log)     shift; do_log "$@" ;;
    *)
        echo ""
        echo "🐈 Aizex MCP 多实例控制"
        echo ""
        echo "  用法: ./aizex-multi.sh <命令>"
        echo ""
        echo "  start <数量> <号池>   启动多个实例"
        echo "    示例: ./aizex-multi.sh start 2 0,3"
        echo "    示例: ./aizex-multi.sh start 3 0,3,5"
        echo ""
        echo "  stop                  停止所有实例"
        echo "  status                查看实例状态"
        echo "  log [实例号]          查看日志（默认实例 0）"
        echo ""
        echo "  实例 N 使用端口 800N"
        echo "  单实例仍用 ./aizex.sh（互不影响）"
        echo ""
        ;;
esac