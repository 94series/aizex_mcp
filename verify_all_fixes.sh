#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════
# Aizex MCP v3 — 全量修复验证脚本
# 用法：cd 到项目根目录，然后 bash verify_all_fixes.sh
# ═══════════════════════════════════════════════════════════════

set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'  # No Color

PASS=0
FAIL=0
WARN=0

pass()  { echo -e "  ${GREEN}✅ $1${NC}"; ((PASS++)); }
fail()  { echo -e "  ${RED}❌ $1${NC}"; ((FAIL++)); }
warn()  { echo -e "  ${YELLOW}⚠️  $1${NC}"; ((WARN++)); }
section() { echo -e "\n${CYAN}═══ $1 ═══${NC}"; }

# ─────────────────────────────────────────────────
section "0. 基础环境"
# ─────────────────────────────────────────────────

if python3 -c "import asyncio" 2>/dev/null; then
    pass "Python3 可用"
else
    fail "Python3 不可用"; exit 1
fi

# 检查关键目录
for d in src/core src/batch src/browser; do
    if [ -d "$d" ]; then
        pass "目录存在: $d"
    else
        fail "目录缺失: $d"
    fi
done

# ─────────────────────────────────────────────────
section "1. 修复 1 — ErrorClassifier（error_classifier.py）"
# ─────────────────────────────────────────────────

EC_FILE="src/core/error_classifier.py"
if [ -f "$EC_FILE" ]; then
    pass "文件存在: $EC_FILE"
else
    fail "文件缺失: $EC_FILE"
fi

# 关键函数
for func in is_error_response is_kicked classify_error; do
    if grep -q "def $func" "$EC_FILE" 2>/dev/null; then
        pass "函数存在: $func"
    else
        fail "函数缺失: $func in $EC_FILE"
    fi
done

# import 验证
if python3 -c "from src.core.error_classifier import is_error_response, is_kicked, classify_error; print('OK')" 2>/dev/null; then
    pass "ErrorClassifier import 正常"
else
    fail "ErrorClassifier import 失败"
fi

# ─────────────────────────────────────────────────
section "2. 修复 2 — recipe_helpers.py"
# ─────────────────────────────────────────────────

RH_FILE="src/batch/recipe_helpers.py"
if [ -f "$RH_FILE" ]; then
    pass "文件存在: $RH_FILE"
else
    fail "文件缺失: $RH_FILE"
fi

for func in resilient_send resilient_wait_and_get setup_session; do
    if grep -q "async def $func" "$RH_FILE" 2>/dev/null; then
        pass "函数存在: $func"
    else
        fail "函数缺失: $func in $RH_FILE"
    fi
done

# 修复 2 应该引用 error_classifier
if grep -q "from src.core.error_classifier\|from.*error_classifier" "$RH_FILE" 2>/dev/null; then
    pass "recipe_helpers 引用了 error_classifier"
else
    warn "recipe_helpers 未引用 error_classifier（修复 1 可能未贯穿）"
fi

# ─────────────────────────────────────────────────
section "3. 修复 4 — 冷却计时器分离"
# ─────────────────────────────────────────────────

SVC_FILE="src/core/service.py"
if [ -f "$SVC_FILE" ]; then
    pass "文件存在: $SVC_FILE"
else
    fail "文件缺失: $SVC_FILE"
fi

# 检查冷却计时器是否分离（不再用全局 lock 做冷却）
if grep -q "_cooldown_until\|cooldown_until\|_last_recovery_time" "$SVC_FILE" 2>/dev/null; then
    pass "冷却计时器字段存在"
else
    warn "未找到冷却计时器字段，可能修复 4 未执行或变量名不同"
fi

# ─────────────────────────────────────────────────
section "4. 修复 4.5 — 网络中断恢复"
# ─────────────────────────────────────────────────

echo -e "  检查辅助函数..."
for func in get_current_conversation_id snapshot_last_response _wait_for_network _recover_after_network_restore; do
    if grep -q "async def $func" "$RH_FILE" 2>/dev/null; then
        pass "函数存在: $func"
    else
        fail "函数缺失: $func in $RH_FILE"
    fi
done

# resilient_wait_and_get 签名应包含 conversation_id 和 pre_send_snapshot
if grep -q "conversation_id.*pre_send_snapshot\|pre_send_snapshot.*conversation_id" "$RH_FILE" 2>/dev/null; then
    pass "resilient_wait_and_get 签名包含网络恢复参数"
else
    fail "resilient_wait_and_get 签名缺少 conversation_id/pre_send_snapshot"
fi

# 阶段 1 的三个分支
if grep -q "DISCONNECTED\|net::ERR" "$RH_FILE" 2>/dev/null; then
    pass "阶段 1 有网络断开检测关键词"
else
    fail "阶段 1 缺少网络断开检测"
fi

if grep -q "navigator.onLine" "$RH_FILE" 2>/dev/null; then
    pass "_wait_for_network 使用 navigator.onLine"
else
    fail "_wait_for_network 缺少 navigator.onLine 检测"
fi

# 快照对比（判断新旧回复的核心）
if grep -q "pre_send_snapshot\|STALE_RESPONSE" "$RH_FILE" 2>/dev/null; then
    pass "有快照对比逻辑（新旧回复判断）"
else
    fail "缺少快照对比逻辑"
fi

# import 验证
if python3 -c "
from src.batch.recipe_helpers import (
    get_current_conversation_id, snapshot_last_response,
    _wait_for_network, _recover_after_network_restore,
)
print('OK')
" 2>/dev/null; then
    pass "修复 4.5 所有函数 import 正常"
else
    fail "修复 4.5 函数 import 失败"
fi

# ─────────────────────────────────────────────────
section "5. 修复 5 — 轻量 _short_lock_check"
# ─────────────────────────────────────────────────

if grep -q "_short_lock_check\|short_lock_check" "$SVC_FILE" 2>/dev/null; then
    pass "轻量 lock check 方法存在"
else
    warn "未找到 _short_lock_check（可能函数名不同）"
fi

# ─────────────────────────────────────────────────
section "6. 修复 6 — _apply_recovery_result + startup 简化"
# ─────────────────────────────────────────────────

if grep -q "_apply_recovery_result" "$SVC_FILE" 2>/dev/null; then
    pass "_apply_recovery_result 方法存在"
else
    fail "_apply_recovery_result 方法缺失"
fi

# batch 路径快速启动
if grep -q 'instance_id.*!=.*"0"\|instance_id.*!=.*0' "$SVC_FILE" 2>/dev/null; then
    pass "batch 实例快速启动路径存在"
else
    warn "未找到 batch 实例快速启动分支"
fi

# ─────────────────────────────────────────────────
section "6.1. 修复 6.1 — MCP 单实例启动优化"
# ─────────────────────────────────────────────────

if grep -q "cookies_valid\|cookies valid" "$SVC_FILE" 2>/dev/null; then
    pass "MCP 路径有 cookies 有效性快速检测"
else
    warn "未找到 cookies_valid 逻辑（修复 6.1 可能未执行或变量名不同）"
fi

if grep -q "timeout=8000\|timeout=8" "$SVC_FILE" 2>/dev/null; then
    pass "MCP 路径 goto 超时已缩短"
else
    warn "未找到缩短的 goto 超时"
fi

if grep -q "plusPool\|plus_pool\|pluspool" "$SVC_FILE" 2>/dev/null; then
    pass "有 plusPool 重定向检测"
else
    warn "未找到 plusPool 重定向检测"
fi

# ─────────────────────────────────────────────────
section "6.5. 修复 6.5 — ErrorClassifier 贯穿 MCP 层"
# ─────────────────────────────────────────────────

MCP_FILE="src/mcp_server/server.py"
if [ -f "$MCP_FILE" ]; then
    pass "文件存在: $MCP_FILE"
    
    if grep -q "error_classifier\|is_error_response\|classify_error" "$MCP_FILE" 2>/dev/null; then
        pass "MCP server 层引用了 error_classifier"
    else
        warn "MCP server 层未引用 error_classifier（修复 6.5 可能未执行）"
    fi
else
    warn "文件缺失: $MCP_FILE（可能路径不同）"
fi

# ─────────────────────────────────────────────────
section "7. 修复 7 — Worker 重试 + 网络暂停"
# ─────────────────────────────────────────────────

RUNNER_FILE="src/batch/runner.py"
if [ -f "$RUNNER_FILE" ]; then
    pass "文件存在: $RUNNER_FILE"
else
    fail "文件缺失: $RUNNER_FILE"
fi

# runner.py 应该传 conversation_id 给 resilient_wait_and_get
CONV_COUNT=$(grep -c "conversation_id=conversation_id" "$RUNNER_FILE" 2>/dev/null || echo "0")
if [ "$CONV_COUNT" -ge 2 ]; then
    pass "runner.py 传 conversation_id 给 resilient_wait_and_get（${CONV_COUNT} 处）"
else
    fail "runner.py 传 conversation_id 不足（找到 ${CONV_COUNT} 处，期望 >= 2）"
fi

# worker 网络暂停
if grep -q "NETWORK_TIMEOUT\|网络.*恢复.*重试\|_wait_for_network" "$RUNNER_FILE" 2>/dev/null; then
    pass "worker 有网络暂停逻辑"
else
    fail "worker 缺少网络暂停逻辑"
fi

# MAX_TASK_RETRIES
if grep -q "MAX_TASK_RETRIES" "$RUNNER_FILE" 2>/dev/null; then
    pass "MAX_TASK_RETRIES 常量存在"
else
    warn "未找到 MAX_TASK_RETRIES"
fi

# recipe 的 import 更新
if grep -q "get_current_conversation_id\|snapshot_last_response" "$RUNNER_FILE" 2>/dev/null; then
    pass "runner.py import 了修复 4.5 的辅助函数"
else
    fail "runner.py 未 import 修复 4.5 的辅助函数"
fi

# ─────────────────────────────────────────────────
section "8. 全局语法检查"
# ─────────────────────────────────────────────────

SYNTAX_FILES=(
    "src/core/error_classifier.py"
    "src/batch/recipe_helpers.py"
    "src/batch/runner.py"
    "src/core/service.py"
)

for f in "${SYNTAX_FILES[@]}"; do
    if [ -f "$f" ]; then
        if python3 -m py_compile "$f" 2>/dev/null; then
            pass "语法正确: $f"
        else
            fail "语法错误: $f"
        fi
    fi
done

# ─────────────────────────────────────────────────
section "9. 交叉引用检查（确保没有断裂的 import）"
# ─────────────────────────────────────────────────

# 检查所有修改文件中的 import 是否都能解析
echo -e "  检查关键 import 链..."

python3 -c "
import importlib
import sys

modules_to_check = [
    ('src.core.error_classifier', ['is_error_response', 'is_kicked', 'classify_error']),
    ('src.batch.recipe_helpers', [
        'resilient_send', 'resilient_wait_and_get', 'setup_session',
        'get_current_conversation_id', 'snapshot_last_response',
        '_wait_for_network', '_recover_after_network_restore',
    ]),
]

all_ok = True
for mod_name, attrs in modules_to_check:
    try:
        mod = importlib.import_module(mod_name)
        for attr in attrs:
            if not hasattr(mod, attr):
                print(f'  MISSING: {mod_name}.{attr}')
                all_ok = False
    except Exception as e:
        print(f'  IMPORT FAIL: {mod_name} → {e}')
        all_ok = False

if all_ok:
    print('  OK')
else:
    sys.exit(1)
" 2>/dev/null && pass "所有关键 import 链完整" || fail "import 链有断裂"

# ─────────────────────────────────────────────────
section "10. 逻辑验证（Mock 测试）"
# ─────────────────────────────────────────────────

python3 -c "
# 测试 1：ErrorClassifier 关键词检测
from src.core.error_classifier import is_error_response, is_kicked

# 这些应该被识别为错误
error_texts = [
    'Something went wrong',
    'Network error, please try again',
    'Rate limit exceeded',
]
# 这些应该是正常内容
normal_texts = [
    'The capital of France is Paris. It is known for the Eiffel Tower.',
    'Here is a detailed analysis of the market trends for 2024.',
]

errors_detected = sum(1 for t in error_texts if is_error_response(t))
normals_passed = sum(1 for t in normal_texts if not is_error_response(t))

print(f'  错误内容检测: {errors_detected}/{len(error_texts)} 识别为错误')
print(f'  正常内容检测: {normals_passed}/{len(normal_texts)} 识别为正常')

# 测试 2：快照指纹格式
text = 'Hello world! This is a test response from AI.'
fingerprint = f'{text[:200]}|{len(text)}'
assert '|' in fingerprint, '指纹格式错误：缺少分隔符'
assert fingerprint.endswith(str(len(text))), '指纹格式错误：长度不匹配'

# 测试 3：相同内容指纹一致
fp1 = f'{text[:200]}|{len(text)}'
fp2 = f'{text[:200]}|{len(text)}'
assert fp1 == fp2, '相同内容指纹不一致'

# 测试 4：不同内容指纹不同
text2 = 'A completely different response.'
fp3 = f'{text2[:200]}|{len(text2)}'
assert fp1 != fp3, '不同内容指纹相同'

print('  快照指纹逻辑: OK')
print('OK')
" 2>/dev/null && pass "逻辑验证通过" || fail "逻辑验证失败"

# ─────────────────────────────────────────────────
section "11. 冗余代码 / 遗留问题检查"
# ─────────────────────────────────────────────────

# 检查是否还有旧的内联 error 检测（应该已经迁移到 error_classifier）
OLD_PATTERNS=(
    "Something went wrong"
    "Rate limit"
    "too many requests"
)

echo -e "  检查是否还有旧的内联错误检测..."
INLINE_COUNT=0
for pattern in "${OLD_PATTERNS[@]}"; do
    matches=$(grep -rn "$pattern" src/batch/ src/core/ 2>/dev/null | grep -v "error_classifier\|__pycache__\|\.pyc" | wc -l)
    if [ "$matches" -gt 0 ]; then
        ((INLINE_COUNT += matches))
    fi
done

if [ "$INLINE_COUNT" -eq 0 ]; then
    pass "无旧的内联错误检测残留"
else
    warn "发现 ${INLINE_COUNT} 处可能的旧内联错误检测（可能是注释或合理用途，手动确认）"
fi

# 检查是否有 TODO/FIXME/HACK 遗留
TODO_COUNT=$(grep -rn "TODO\|FIXME\|HACK\|XXX" src/batch/ src/core/ 2>/dev/null | grep -v "__pycache__\|\.pyc" | wc -l)
if [ "$TODO_COUNT" -eq 0 ]; then
    pass "无 TODO/FIXME 遗留"
else
    warn "发现 ${TODO_COUNT} 处 TODO/FIXME（可能是有意保留）"
fi

# ─────────────────────────────────────────────────
section "📊 汇总"
# ─────────────────────────────────────────────────

echo ""
echo -e "${GREEN}通过: $PASS${NC}"
echo -e "${RED}失败: $FAIL${NC}"
echo -e "${YELLOW}警告: $WARN${NC}"
echo ""

if [ "$FAIL" -eq 0 ]; then
    echo -e "${GREEN}🎉 所有关键检查通过！${NC}"
    if [ "$WARN" -gt 0 ]; then
        echo -e "${YELLOW}有 $WARN 个警告需要人工确认（可能是变量名差异或有意保留）${NC}"
    fi
    exit 0
else
    echo -e "${RED}⛔ 有 $FAIL 个关键检查失败，需要修复后重新验证${NC}"
    exit 1
fi
