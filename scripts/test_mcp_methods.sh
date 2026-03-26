#!/bin/bash
# ═══════════════════════════════════════
# Aizex MCP 全方法测试脚本
# 用法：./aizex.sh start 之后运行
# ═══════════════════════════════════════

GREEN='\033[0;32m'; RED='\033[0;31m'; YELLOW='\033[1;33m'; CYAN='\033[1;36m'; NC='\033[0m'
ok()   { echo -e "${GREEN}✅ $1${NC}"; }
fail() { echo -e "${RED}❌ $1${NC}"; }
warn() { echo -e "${YELLOW}⚠️  $1${NC}"; }
header(){ echo -e "\n${CYAN}══ $1 ══${NC}"; }

BASE="http://127.0.0.1:8000/mcp"
ID=0
SESSION=""

call_mcp() {
    local method="$1"
    local params="$2"
    ID=$((ID+1))
    local headers=(-H "Content-Type: application/json" -H "Accept: application/json, text/event-stream")
    if [ -n "$SESSION" ]; then
        headers+=(-H "mcp-session-id: $SESSION")
    fi
    curl -s -D /tmp/mcp_headers.txt "${headers[@]}" \
        -X POST "$BASE" \
        -d "{\"jsonrpc\":\"2.0\",\"id\":$ID,\"method\":\"$method\",\"params\":$params}" \
        2>/dev/null
}

call_tool() {
    local tool="$1"
    local args="$2"
    call_mcp "tools/call" "{\"name\":\"$tool\",\"arguments\":$args}"
}

extract() {
    local json="$1"
    local field="$2"
    echo "$json" | python3 -c "
import sys, json
try:
    d = json.load(sys.stdin)
    if 'error' in d:
        print('ERROR:' + d['error'].get('message','unknown'))
    else:
        sc = d.get('result',{}).get('structuredContent',{})
        val = sc.get('$field', '')
        if val == '':
            # 试试 content 里找
            content = d.get('result',{}).get('content',[])
            for c in content:
                if c.get('type') == 'text':
                    val = c.get('text','')
                    break
        print(val)
except Exception as e:
    print('PARSE_ERROR:' + str(e))
" 2>/dev/null
}

extract_json() {
    local json="$1"
    echo "$json" | python3 -c "
import sys, json
try:
    d = json.load(sys.stdin)
    if 'error' in d:
        print(json.dumps(d['error'], ensure_ascii=False, indent=2))
    else:
        sc = d.get('result',{}).get('structuredContent', d.get('result',{}))
        print(json.dumps(sc, ensure_ascii=False, indent=2))
except:
    print(sys.stdin.read()[:200])
" 2>/dev/null
}

# ═══════════════════════════════════════
header "0. 初始化 MCP Session"
# ═══════════════════════════════════════

resp=$(call_mcp "initialize" '{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"test","version":"0.1"}}')
SESSION=$(grep -i "mcp-session-id" /tmp/mcp_headers.txt | tr -d '\r' | awk '{print $2}')

if [ -n "$SESSION" ]; then
    ok "Session: ${SESSION:0:16}..."
else
    fail "无法获取 session，后续测试将失败"
    echo "响应: $(echo "$resp" | head -c 200)"
    exit 1
fi

# ═══════════════════════════════════════
header "1. aizex_health — 健康检查"
# ═══════════════════════════════════════

resp=$(call_tool "aizex_health" '{}')
state=$(extract "$resp" "state")
page_url=$(extract "$resp" "page_url")

if [ "$state" = "READY" ]; then
    ok "状态: $state"
    echo "   页面: $page_url"
elif echo "$state" | grep -q "ERROR:"; then
    fail "$state"
    echo "   完整响应:"
    extract_json "$resp"
else
    warn "状态: $state（可能需要 recover）"
fi

# ═══════════════════════════════════════
header "2. aizex_list_tools — 列出所有可用方法"
# ═══════════════════════════════════════

resp=$(call_mcp "tools/list" '{}')
tools=$(echo "$resp" | python3 -c "
import sys, json
d = json.load(sys.stdin)
tools = d.get('result',{}).get('tools',[])
for t in tools:
    print(t['name'])
" 2>/dev/null)

if [ -n "$tools" ]; then
    tool_count=$(echo "$tools" | wc -l | tr -d ' ')
    ok "发现 $tool_count 个工具:"
    echo "$tools" | while read t; do echo "   - $t"; done
else
    fail "无法列出工具"
fi

# ═══════════════════════════════════════
header "3. aizex_new_chat — 新建会话"
# ═══════════════════════════════════════

resp=$(call_tool "aizex_new_chat" '{}')
conv_id=$(extract "$resp" "conversation_id")
title=$(extract "$resp" "title")

if [ -n "$conv_id" ] && ! echo "$conv_id" | grep -q "ERROR\|PARSE"; then
    ok "新会话: id=${conv_id:0:20}..."
    echo "   标题: $title"
    CONV_ID="$conv_id"
    CONV_TITLE="$title"
else
    warn "new_chat 返回: $conv_id"
    echo "   完整响应:"
    extract_json "$resp"
    CONV_ID=""
fi

# ═══════════════════════════════════════
header "4. aizex_select_model — 选择模型"
# ═══════════════════════════════════════

resp=$(call_tool "aizex_select_model" '{"model_name":"Claude Opus 4.6 Thinking"}')
result=$(extract "$resp" "success")

if [ "$result" = "True" ] || [ "$result" = "true" ]; then
    ok "模型选择成功"
else
    warn "模型选择返回: $result"
    extract_json "$resp"
fi

# ═══════════════════════════════════════
header "5. aizex_send_message — 发送消息"
# ═══════════════════════════════════════

resp=$(call_tool "aizex_send_message" '{"text":"请只回复两个字：收到"}')
send_ok=$(extract "$resp" "success")

if [ "$send_ok" = "True" ] || [ "$send_ok" = "true" ]; then
    ok "消息发送成功"
else
    fail "消息发送失败"
    extract_json "$resp"
fi

# ═══════════════════════════════════════
header "6. aizex_wait_and_get — 等待回复"
# ═══════════════════════════════════════

echo "   等待中（最多60秒）..."
resp=$(call_tool "aizex_wait_and_get" '{"timeout_sec":60}')
text=$(extract "$resp" "text")
resp_conv_id=$(extract "$resp" "conversation_id")

if [ -n "$text" ] && ! echo "$text" | grep -q "ERROR\|PARSE"; then
    ok "收到回复: $text"
    if [ -n "$resp_conv_id" ]; then
        echo "   会话ID: ${resp_conv_id:0:20}..."
    fi
else
    fail "等待回复失败"
    extract_json "$resp"
fi

# ═══════════════════════════════════════
header "7. aizex_get_last_response — 获取上次回复"
# ═══════════════════════════════════════

resp=$(call_tool "aizex_get_last_response" '{}')
text2=$(extract "$resp" "text")

if [ -n "$text2" ] && ! echo "$text2" | grep -q "ERROR\|PARSE"; then
    ok "获取成功: ${text2:0:50}..."
else
    warn "获取回复: $text2"
    extract_json "$resp"
fi

# ═══════════════════════════════════════
header "8. aizex_list_conversations — 列出会话"
# ═══════════════════════════════════════

resp=$(call_tool "aizex_list_conversations" '{}')
conv_count=$(echo "$resp" | python3 -c "
import sys, json
d = json.load(sys.stdin)
sc = d.get('result',{}).get('structuredContent',{})
convs = sc.get('conversations', [])
print(len(convs))
for c in convs[:3]:
    print(f\"  {c.get('id','?')[:15]}... | {c.get('title','无标题')}\")
" 2>/dev/null)

if [ -n "$conv_count" ]; then
    ok "会话列表（前3个）:"
    echo "$conv_count"
else
    warn "无法获取会话列表"
    extract_json "$resp"
fi

# ═══════════════════════════════════════
header "9. aizex_select_conversation — 选择已有会话"
# ═══════════════════════════════════════

if [ -n "$CONV_ID" ]; then
    resp=$(call_tool "aizex_select_conversation" "{\"conversation_id\":\"$CONV_ID\",\"title\":\"$CONV_TITLE\"}")
    sel_ok=$(extract "$resp" "success")
    if [ "$sel_ok" = "True" ] || [ "$sel_ok" = "true" ]; then
        ok "成功选择回之前的会话"
    else
        warn "选择会话返回: $sel_ok"
        extract_json "$resp"
    fi
else
    warn "跳过（没有可用的 conversation_id）"
fi

# ═══════════════════════════════════════
header "10. aizex_get_credits — 查询额度"
# ═══════════════════════════════════════

resp=$(call_tool "aizex_get_credits" '{}')
extract_json "$resp" | head -10
credits=$(echo "$resp" | python3 -c "
import sys, json
d = json.load(sys.stdin)
sc = d.get('result',{}).get('structuredContent',{})
if 'premium_remaining' in sc:
    print(f\"premium={sc['premium_remaining']}/{sc['premium_total']}\")
elif 'error' in d:
    print('ERROR')
else:
    print('OK')
" 2>/dev/null)

if echo "$credits" | grep -q "premium="; then
    ok "额度: $credits"
elif [ "$credits" = "OK" ]; then
    ok "查询成功（格式可能不同）"
else
    warn "额度查询: $credits"
fi

# ═══════════════════════════════════════
header "汇总"
# ═══════════════════════════════════════

echo ""
echo "所有方法测试完毕。"
echo "如果有失败项，把上面的输出截图发给 Claude 窗口分析。"
echo ""

rm -f /tmp/mcp_headers.txt
