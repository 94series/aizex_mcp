#!/bin/bash
# ═══════════════════════════════════════════════════════════
# Aizex MCP Phase 1 + Phase 2 验证脚本
# 用法：cd ~/aizex_mcp && bash test_phase1_phase2.sh
# ═══════════════════════════════════════════════════════════

set -e
PASS=0
FAIL=0
WARN=0

green()  { echo -e "\033[32m✅ $1\033[0m"; PASS=$((PASS+1)); }
red()    { echo -e "\033[31m❌ $1\033[0m"; FAIL=$((FAIL+1)); }
yellow() { echo -e "\033[33m⚠️  $1\033[0m"; WARN=$((WARN+1)); }
header() { echo -e "\n\033[1;36m══ $1 ══\033[0m"; }

# ═══════════════════════════════════════════════════════════
header "Phase 1 — 修复 3：recovery.py finally 块"
# ═══════════════════════════════════════════════════════════

# 检查 finally 块不再是空的 pass
if grep -A 15 'finally:' src/browser/recovery.py | grep -q 'recovery_succeeded'; then
    green "recovery.py finally 块包含 recovery_succeeded 检查"
else
    red "recovery.py finally 块可能仍是空的 pass"
fi

# 检查 recovery_succeeded 变量在 try 之前初始化
if grep -q 'recovery_succeeded = False' src/browser/recovery.py; then
    green "recovery_succeeded 变量已初始化"
else
    red "缺少 recovery_succeeded = False 初始化"
fi

# 检查成功时设置标记
if grep -q 'recovery_succeeded = True' src/browser/recovery.py; then
    green "成功路径设置了 recovery_succeeded = True"
else
    red "缺少 recovery_succeeded = True"
fi

# 检查 finally 中有 ctx.close 和 pw.stop
if grep -A 20 'finally:' src/browser/recovery.py | grep -q 'ctx'; then
    green "finally 块有 ctx 清理逻辑"
else
    red "finally 块缺少 ctx 清理"
fi

if grep -A 20 'finally:' src/browser/recovery.py | grep -q 'pw'; then
    green "finally 块有 pw 清理逻辑"
else
    red "finally 块缺少 pw 清理"
fi

# ═══════════════════════════════════════════════════════════
header "Phase 1 — 修复 1：error_classifier.py"
# ═══════════════════════════════════════════════════════════

# 文件存在
if [ -f "src/core/error_classifier.py" ]; then
    green "error_classifier.py 文件存在"
else
    red "error_classifier.py 文件不存在"
fi

# import 测试
python3 -c "
from src.core.error_classifier import (
    classify_response, ResponseCategory,
    is_error_response, is_kicked, is_retryable,
    KICKED_KEYWORDS, RETRYABLE_KEYWORDS, NETWORK_KEYWORDS
)
print('IMPORT_OK')
" 2>&1 | grep -q 'IMPORT_OK' && green "error_classifier 所有导出可用" || red "error_classifier import 失败"

# 功能测试
python3 -c "
from src.core.error_classifier import classify_response, ResponseCategory, is_error_response, is_kicked

results = []

# 测试 1：短错误文本 → 高置信度识别
cat, kw, conf = classify_response('网络异常，请稍后重试')
results.append(('短文本网络错误', cat == ResponseCategory.NETWORK_ERROR and conf > 0.5))

# 测试 2：被踢关键词
cat, kw, conf = classify_response('其他地方登录')
results.append(('被踢识别', cat == ResponseCategory.SESSION_KICKED))

# 测试 3：限流关键词
cat, kw, conf = classify_response('请求过于频繁')
results.append(('限流识别', cat == ResponseCategory.RATE_LIMITED))

# 测试 4：正常长文本 → 低置信度（不误判）
long_text = '这是一段关于微积分的教材内容。' * 200 + '如果遇到网络异常请检查连接'
cat, kw, conf = classify_response(long_text)
results.append(('长文本低置信度', conf < 0.5))

# 测试 5：空文本 → UNKNOWN_ERROR
cat, kw, conf = classify_response('')
results.append(('空文本', cat == ResponseCategory.UNKNOWN_ERROR and conf == 1.0))

# 测试 6：同时命中 kicked 和 retryable → kicked 优先
cat, kw, conf = classify_response('登录态异常，请求过于频繁')
results.append(('优先级kicked>retryable', cat == ResponseCategory.SESSION_KICKED))

# 测试 7：纯正常内容 → CONTENT
cat, kw, conf = classify_response('导数的定义是函数在某一点处的变化率')
results.append(('正常内容', cat == ResponseCategory.CONTENT))

# 测试 8：is_error_response 快捷方法
results.append(('is_error_response短错误', is_error_response('网络异常') == True))
results.append(('is_error_response正常内容', is_error_response('这是正常的教材') == False))

# 测试 9：is_kicked 快捷方法
results.append(('is_kicked命中', is_kicked('其他地方登录') == True))
results.append(('is_kicked不命中', is_kicked('正常内容') == False))

# 输出结果
for name, passed in results:
    print(f'{'PASS' if passed else 'FAIL'}:{name}')
" 2>&1 | while IFS= read -r line; do
    if echo "$line" | grep -q '^PASS:'; then
        green "$(echo "$line" | cut -d: -f2)"
    elif echo "$line" | grep -q '^FAIL:'; then
        red "$(echo "$line" | cut -d: -f2)"
    fi
done

# ═══════════════════════════════════════════════════════════
header "Phase 1 — 修复 1b/1c/1d：旧代码已删除"
# ═══════════════════════════════════════════════════════════

# runner.py 中旧的内联关键词和函数应该删掉了
count=$(grep -c "def _is_error_response\|def _is_retryable_error\|_ERROR_RESPONSE_KEYWORDS\|_RETRYABLE_KEYWORDS" src/batch/runner.py 2>/dev/null || echo "0")
if [ "$count" = "0" ]; then
    green "runner.py 旧的错误检测函数/常量已删除"
else
    red "runner.py 仍有 $count 处旧的错误检测代码"
fi

# service.py 中 _is_kicked_response 应该删掉了
count=$(grep -c "_is_kicked_response" src/browser/service.py 2>/dev/null || echo "0")
if [ "$count" = "0" ]; then
    green "service.py _is_kicked_response 已删除"
else
    red "service.py 仍有 $count 处 _is_kicked_response 引用"
fi

# page_sentinel.py 应该引用 error_classifier 的 KICKED_KEYWORDS
if grep -q "from src.core.error_classifier import" src/browser/page_sentinel.py 2>/dev/null; then
    green "page_sentinel.py 已引用 error_classifier"
else
    # 也可能路径不同
    if grep -q "error_classifier" src/browser/page_sentinel.py 2>/dev/null; then
        green "page_sentinel.py 已引用 error_classifier"
    else
        red "page_sentinel.py 未引用 error_classifier"
    fi
fi

# runner.py 应该引用 recipe_helpers
if grep -q "from src.batch.recipe_helpers import\|from .recipe_helpers import" src/batch/runner.py 2>/dev/null; then
    green "runner.py 已引用 recipe_helpers"
else
    red "runner.py 未引用 recipe_helpers"
fi

# ═══════════════════════════════════════════════════════════
header "Phase 1 — 修复 2：recipe_helpers.py"
# ═══════════════════════════════════════════════════════════

if [ -f "src/batch/recipe_helpers.py" ]; then
    green "recipe_helpers.py 文件存在"
else
    red "recipe_helpers.py 文件不存在"
fi

python3 -c "
from src.batch.recipe_helpers import resilient_send, resilient_wait_and_get, setup_session
print('IMPORT_OK')
" 2>&1 | grep -q 'IMPORT_OK' && green "recipe_helpers 三个函数可导入" || red "recipe_helpers import 失败"

# TimeoutError 捕获测试
python3 -c "
import asyncio
from unittest.mock import MagicMock

from src.batch.recipe_helpers import resilient_wait_and_get

class MockService:
    class engine:
        @staticmethod
        async def get_page():
            m = MagicMock()
            m.url = 'https://example.com'
            return m
    async def wait_and_get(self, timeout_sec):
        raise TimeoutError('timeout after 900s')
    async def refresh_page(self): pass
    async def get_last_response(self):
        return MagicMock(success=False, text='', message='', is_partial=False)

result = asyncio.run(resilient_wait_and_get(MockService(), 10))
if not result.success and 'Timeout' in (result.message or ''):
    print('PASS')
else:
    print('FAIL')
" 2>&1 | grep -q 'PASS' && green "TimeoutError 被捕获，不再崩溃" || red "TimeoutError 捕获失败"

# ═══════════════════════════════════════════════════════════
header "Phase 2 — 修复 4：冷却计时器分离"
# ═══════════════════════════════════════════════════════════

# 旧的统一冷却变量应该没了
count=$(grep -c "self\._last_recovery_time[^_]" src/browser/service.py 2>/dev/null || echo "0")
if [ "$count" = "0" ]; then
    green "旧的 _last_recovery_time 已移除"
else
    red "仍有 $count 处旧的 _last_recovery_time"
fi

# 新的分离变量
if grep -q "_last_auto_recovery_time" src/browser/service.py 2>/dev/null; then
    green "_last_auto_recovery_time 存在"
else
    red "_last_auto_recovery_time 不存在"
fi

if grep -q "_last_manual_recovery_time" src/browser/service.py 2>/dev/null; then
    green "_last_manual_recovery_time 存在"
else
    red "_last_manual_recovery_time 不存在"
fi

if grep -q "_consecutive_recovery_failures" src/browser/service.py 2>/dev/null; then
    green "_consecutive_recovery_failures 存在"
else
    red "_consecutive_recovery_failures 不存在"
fi

# batch 30s 冷却
if grep -q "cooldown = 30\|cooldown=30" src/browser/service.py 2>/dev/null; then
    green "batch 30s 冷却已设置"
else
    yellow "未找到 30s 冷却（可能写法不同，手动确认）"
fi

# SESSION_KICKED 重置冷却
if grep -q "SESSION_KICKED" src/browser/service.py 2>/dev/null; then
    green "SESSION_KICKED 重置逻辑存在"
else
    red "缺少 SESSION_KICKED 冷却重置"
fi

# ═══════════════════════════════════════════════════════════
header "Phase 2 — 修复 5：轻量 _short_lock_check"
# ═══════════════════════════════════════════════════════════

# _short_lock_check 中不应该有 ensure_ready_page
if grep -A 20 "_short_lock_check" src/browser/service.py | grep -q "ensure_ready_page"; then
    red "_short_lock_check 仍调用 ensure_ready_page（应移除）"
else
    green "_short_lock_check 不再调用 ensure_ready_page"
fi

# ═══════════════════════════════════════════════════════════
header "Phase 2 — 修复 6：_apply_recovery_result + startup"
# ═══════════════════════════════════════════════════════════

if grep -q "_apply_recovery_result" src/browser/service.py 2>/dev/null; then
    green "_apply_recovery_result 方法存在"
else
    red "_apply_recovery_result 方法不存在"
fi

# adopt_context 应该只在 _apply_recovery_result 内部出现
adopt_count=$(grep -c "adopt_context" src/browser/service.py 2>/dev/null || echo "0")
if [ "$adopt_count" -le 2 ]; then
    green "adopt_context 调用已收敛（${adopt_count}处）"
else
    yellow "adopt_context 有 ${adopt_count} 处调用（预期1-2处，可能还有旧的善后代码未清理）"
fi

# startup 中应该直接走 recovery，不再有无效的 cookies 注入+导航
if grep -A 30 "async def startup" src/browser/service.py | grep -q "direct recovery\|forcing recovery"; then
    green "startup 直接走 recovery（跳过无效导航）"
else
    yellow "startup 可能还有旧的导航逻辑，手动确认"
fi

# ═══════════════════════════════════════════════════════════
header "Phase 2 — 修复 6.5：MCP 层 ErrorClassifier"
# ═══════════════════════════════════════════════════════════

# 6.5b：check_and_recover_response 用 is_kicked
if grep -q "is_kicked" src/browser/service.py 2>/dev/null; then
    green "service.py 使用 is_kicked()（6.5b）"
else
    yellow "service.py 未找到 is_kicked 调用，手动确认 check_and_recover_response"
fi

# 6.5a：server.py 引用 error_classifier
if grep -q "error_classifier" src/mcp_server/server.py 2>/dev/null; then
    green "server.py 引用了 error_classifier（6.5a）"
else
    yellow "server.py 未引用 error_classifier，手动确认"
fi

# 6.5a 功能测试
python3 -c "
try:
    from src.mcp_server.server import error_fields_from_exception
    from src.core.errors import AizexError

    # 被踢消息
    e = AizexError('操作失败：其他地方登录')
    fields = error_fields_from_exception(e)
    if fields.get('error_code') == 'SESSION_KICKED':
        print('PASS:error_fields识别kicked')
    else:
        print('FAIL:error_fields未识别kicked,got=' + str(fields.get('error_code')))

    # 网络异常
    e2 = AizexError('网络异常，请稍后重试')
    fields2 = error_fields_from_exception(e2)
    if fields2.get('recoverable') == True:
        print('PASS:网络异常标记为可恢复')
    else:
        print('FAIL:网络异常未标记为可恢复')

except Exception as ex:
    print(f'FAIL:error_fields测试异常:{ex}')
" 2>&1 | while IFS= read -r line; do
    if echo "$line" | grep -q '^PASS:'; then
        green "$(echo "$line" | cut -d: -f2-)"
    elif echo "$line" | grep -q '^FAIL:'; then
        red "$(echo "$line" | cut -d: -f2-)"
    fi
done

# ═══════════════════════════════════════════════════════════
header "整体语法检查"
# ═══════════════════════════════════════════════════════════

python3 -c "import src.core.error_classifier; print('OK')" 2>&1 | grep -q 'OK' \
    && green "error_classifier.py 语法正常" || red "error_classifier.py 语法错误"

python3 -c "import src.batch.recipe_helpers; print('OK')" 2>&1 | grep -q 'OK' \
    && green "recipe_helpers.py 语法正常" || red "recipe_helpers.py 语法错误"

python3 -c "import src.browser.recovery; print('OK')" 2>&1 | grep -q 'OK' \
    && green "recovery.py 语法正常" || red "recovery.py 语法错误"

python3 -c "import src.browser.service; print('OK')" 2>&1 | grep -q 'OK' \
    && green "service.py 语法正常" || red "service.py 语法错误"

python3 -c "import src.batch.runner; print('OK')" 2>&1 | grep -q 'OK' \
    && green "runner.py 语法正常" || red "runner.py 语法错误"

python3 -c "import src.browser.page_sentinel; print('OK')" 2>&1 | grep -q 'OK' \
    && green "page_sentinel.py 语法正常" || red "page_sentinel.py 语法错误"

python3 -c "import src.mcp_server.server; print('OK')" 2>&1 | grep -q 'OK' \
    && green "server.py 语法正常" || red "server.py 语法错误"

# ═══════════════════════════════════════════════════════════
header "孤儿进程检查"
# ═══════════════════════════════════════════════════════════

orphan_count=$(ps aux 2>/dev/null | grep chromium | grep "recovery-profile" | grep -v grep | wc -l | tr -d ' ')
if [ "$orphan_count" = "0" ]; then
    green "无孤儿 chromium 进程"
else
    yellow "发现 $orphan_count 个孤儿 chromium 进程（可能是正常 recovery 中）"
fi

# ═══════════════════════════════════════════════════════════
header "汇总"
# ═══════════════════════════════════════════════════════════

echo ""
echo "  通过: $PASS"
echo "  失败: $FAIL"
echo "  警告: $WARN"
echo ""

if [ "$FAIL" -gt 0 ]; then
    echo -e "\033[31m有 $FAIL 项失败，需要修复后重新测试\033[0m"
    echo ""
    echo "下一步：把失败项截图发给 Claude 窗口分析"
    exit 1
else
    echo -e "\033[32m代码层面验证全部通过！\033[0m"
    echo ""
    echo "═══════════════════════════════════════════════════"
    echo "接下来做手动验证（代码测不了的部分）："
    echo "═══════════════════════════════════════════════════"
    echo ""
    echo "1. MCP 单实例启动测试："
    echo "   ./aizex.sh restart"
    echo "   观察：应该只打开一个浏览器直接选号池"
    echo "   不应该：先开一个未登录的页面再开第二个"
    echo ""
    echo "2. Batch 启动测试（1个slot，1个文件）："
    echo "   python3 -m src.batch run job_config.json"
    echo "   观察日志中的 'direct recovery to pool'"
    echo "   完成后打开 responses/ 目录看 .md 文件是不是真的内容"
    echo ""
    echo "3. Inspector 单方法测试："
    echo "   npx -y @modelcontextprotocol/inspector python3 -m src.mcp_server.server"
    echo "   在浏览器中依次调用："
    echo "   - wait_and_get → 看返回结构是否包含 conversation_id"
    echo "   - send_message → 发一条消息看是否成功"
    echo "   - get_last_response → 看能否拿到回复"
    echo ""
fi
