#!/bin/bash
# set -e
PASS=0; FAIL=0; WARN=0
green()  { echo -e "\033[32m✅ $1\033[0m"; PASS=$((PASS+1)); }
red()    { echo -e "\033[31m❌ $1\033[0m"; FAIL=$((FAIL+1)); }
yellow() { echo -e "\033[33m⚠️  $1\033[0m"; WARN=$((WARN+1)); }
header() { echo -e "\n\033[1;36m══ $1 ══\033[0m"; }

cd ~/aizex_mcp

# ══════════════════════════════════
header "语法检查（所有改过的文件）"
# ══════════════════════════════════
for mod in src.core.error_classifier src.batch.recipe_helpers src.browser.recovery \
           src.browser.service src.batch.runner src.browser.page_sentinel \
           src.mcp_server.server src.core.session_store src.batch.__main__; do
    python3 -c "import $mod" 2>/dev/null && green "$mod 语法正常" || red "$mod 语法错误"
done

# ══════════════════════════════════
header "Phase 1 — 修复 1：error_classifier"
# ══════════════════════════════════
python3 -c "
from src.core.error_classifier import classify_response, ResponseCategory, is_error_response, is_kicked
results = []
cat,kw,conf = classify_response('网络异常，请稍后重试')
results.append(('网络错误识别', cat == ResponseCategory.NETWORK_ERROR))
cat,kw,conf = classify_response('其他地方登录')
results.append(('被踢识别', cat == ResponseCategory.SESSION_KICKED))
cat,kw,conf = classify_response('请求过于频繁')
results.append(('限流识别', cat == ResponseCategory.RATE_LIMITED))
cat,kw,conf = classify_response('导数的定义是函数在某一点处的变化率' * 50)
results.append(('正常长文本', cat == ResponseCategory.CONTENT))
cat,kw,conf = classify_response('')
results.append(('空文本', cat == ResponseCategory.UNKNOWN_ERROR))
results.append(('is_error短错误', is_error_response('网络异常') == True))
results.append(('is_error正常', is_error_response('这是教材内容') == False))
results.append(('is_kicked命中', is_kicked('其他地方登录') == True))
for name, ok in results:
    print(f'{'PASS' if ok else 'FAIL'}:{name}')
" 2>&1 | while IFS= read -r line; do
    echo "$line" | grep -q '^PASS:' && green "$(echo "$line" | cut -d: -f2)"
    echo "$line" | grep -q '^FAIL:' && red "$(echo "$line" | cut -d: -f2)"
done

# 旧代码删除确认
! grep -q "def _is_error_response\|_ERROR_RESPONSE_KEYWORDS" src/batch/runner.py 2>/dev/null \
    && green "runner.py 旧错误检测已删除" || red "runner.py 仍有旧错误检测代码"
! grep -q "def _is_kicked_response" src/browser/service.py 2>/dev/null \
    && green "service.py _is_kicked_response 已删除" || red "service.py 仍有 _is_kicked_response"
grep -q "error_classifier" src/browser/page_sentinel.py 2>/dev/null \
    && green "sentinel 引用 error_classifier" || red "sentinel 未引用 error_classifier"

# ══════════════════════════════════
header "Phase 1 — 修复 2：recipe_helpers"
# ══════════════════════════════════
python3 -c "from src.batch.recipe_helpers import resilient_send, resilient_wait_and_get, setup_session; print('OK')" 2>&1 \
    | grep -q OK && green "recipe_helpers 三函数可导入" || red "recipe_helpers import 失败"
grep -q "from.*recipe_helpers import\|from .recipe_helpers import" src/batch/runner.py 2>/dev/null \
    && green "runner.py 引用 recipe_helpers" || red "runner.py 未引用 recipe_helpers"

# ══════════════════════════════════
header "Phase 1 — 修复 3：recovery finally"
# ══════════════════════════════════
grep -q "recovery_succeeded = False" src/browser/recovery.py && green "recovery_succeeded 初始化" || red "缺少初始化"
grep -q "recovery_succeeded = True" src/browser/recovery.py && green "成功路径标记" || red "缺少成功标记"
grep -A 20 'finally:' src/browser/recovery.py | grep -q 'recovery_succeeded' \
    && green "finally 块检查 recovery_succeeded" || red "finally 块未检查"

# ══════════════════════════════════
header "Phase 2 — 修复 4：冷却分离"
# ══════════════════════════════════
grep -q "_last_auto_recovery_time" src/browser/service.py && green "auto 冷却变量" || red "缺少 auto 冷却"
grep -q "_last_manual_recovery_time" src/browser/service.py && green "manual 冷却变量" || red "缺少 manual 冷却"
grep -q "_consecutive_recovery_failures" src/browser/service.py && green "连续失败计数器" || red "缺少失败计数器"

# ══════════════════════════════════
header "Phase 2 — 修复 5：轻量 _short_lock_check"
# ══════════════════════════════════
# 只检查实际调用，排除注释
python3 -c "
import ast, sys
with open('src/browser/service.py') as f:
    tree = ast.parse(f.read())
for node in ast.walk(tree):
    if isinstance(node, ast.AsyncFunctionDef) and node.name == '_short_lock_check':
        src = ast.dump(node)
        if 'ensure_ready_page' in src:
            print('FAIL')
        else:
            print('PASS')
        break
" 2>&1 | grep -q PASS && green "_short_lock_check 不调用 ensure_ready_page" || red "_short_lock_check 仍调用 ensure_ready_page"

# ══════════════════════════════════
header "Phase 2 — 修复 6：startup + _apply_recovery_result"
# ══════════════════════════════════
grep -q "_apply_recovery_result" src/browser/service.py && green "_apply_recovery_result 存在" || red "缺少方法"
grep -A 30 "async def startup" src/browser/service.py | grep -q "direct recovery\|forcing recovery" \
    && green "startup 直接走 recovery" || yellow "startup 可能还有旧导航"

# ══════════════════════════════════
header "Phase 2 — 修复 6.5：MCP 层"
# ══════════════════════════════════
grep -q "error_classifier" src/mcp_server/server.py && green "server.py 引用 error_classifier" || yellow "server.py 未引用"
grep -q "is_kicked" src/browser/service.py && green "service.py 使用 is_kicked()" || yellow "未找到 is_kicked"

# ══════════════════════════════════
header "Phase 3 — 修复 7：auto-resume"
# ══════════════════════════════════
grep -q "auto.resume\|auto_resume" src/batch/__main__.py 2>/dev/null \
    && green "--auto-resume 参数存在" || red "缺少 --auto-resume"
grep -q "max.rounds\|max_rounds" src/batch/__main__.py 2>/dev/null \
    && green "--max-rounds 参数存在" || red "缺少 --max-rounds"

# ══════════════════════════════════
header "Phase 3 — 修复 8：日志落盘"
# ══════════════════════════════════
grep -q "FileHandler\|file_handler\|batch.log\|batch_log" src/batch/__main__.py 2>/dev/null \
    && green "日志文件输出已配置" || red "缺少日志落盘"

# ══════════════════════════════════
header "Phase 3 — 修复 9：sentinel 合并查询"
# ══════════════════════════════════
! grep -q "timeout=500" src/browser/page_sentinel.py 2>/dev/null \
    && green "旧的 5 次独立查询已删除" || red "仍有 timeout=500 旧查询"

# ══════════════════════════════════
header "Phase 3 — 修复 10：debug bundle 限频"
# ══════════════════════════════════
grep -q "_debug_capture_times\|debug_capture_time" src/browser/service.py 2>/dev/null \
    && green "截图限频逻辑存在" || red "缺少截图限频"

# ══════════════════════════════════
header "Phase 3 — 修复 11：runtime 目录"
# ══════════════════════════════════
grep -q "runtime" src/core/session_store.py 2>/dev/null \
    && green "session_store 使用 runtime/ 目录" || red "session_store 未改路径"
grep -q "runtime" .gitignore 2>/dev/null \
    && green ".gitignore 包含 runtime/" || yellow ".gitignore 缺少 runtime/"

# ══════════════════════════════════
header "Phase 3 — 修复 12：孤儿清理"
# ══════════════════════════════════
grep -q "pkill\|aizex-recovery-profile" src/batch/runner.py 2>/dev/null \
    && green "runner.py finally 有孤儿清理" || red "缺少孤儿清理"

# ══════════════════════════════════
header "孤儿进程"
# ══════════════════════════════════
count=$(ps aux 2>/dev/null | grep chromium | grep "recovery-profile" | grep -v grep | wc -l | tr -d ' ')
[ "$count" = "0" ] && green "无孤儿 chromium" || yellow "$count 个孤儿 chromium"

# ══════════════════════════════════
header "汇总"
# ══════════════════════════════════
echo ""
echo "  通过: $PASS"
echo "  失败: $FAIL"
echo "  警告: $WARN"
echo ""
[ "$FAIL" -gt 0 ] && echo -e "\033[31m有 $FAIL 项需要修复\033[0m" \
    || echo -e "\033[32m全部通过！可以 commit 存档。\033[0m"
