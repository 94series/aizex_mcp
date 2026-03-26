#!/usr/bin/env bash
# 诊断脚本：列出项目实际结构 + 关键文件位置
echo "═══ 项目目录结构（2 层） ═══"
find . -maxdepth 2 -type d | grep -v '__pycache__\|node_modules\|\.git/' | sort

echo ""
echo "═══ 关键文件搜索 ═══"

echo "--- error_classifier ---"
find . -name "error_classifier.py" -not -path "*__pycache__*" 2>/dev/null

echo "--- recipe_helpers ---"
find . -name "recipe_helpers.py" -not -path "*__pycache__*" 2>/dev/null

echo "--- runner ---"
find . -name "runner.py" -not -path "*__pycache__*" 2>/dev/null

echo "--- service ---"
find . -name "service.py" -not -path "*__pycache__*" 2>/dev/null

echo "--- server (MCP) ---"
find . -name "server.py" -not -path "*__pycache__*" 2>/dev/null

echo "--- actions ---"
find . -name "actions.py" -not -path "*__pycache__*" 2>/dev/null

echo ""
echo "═══ 关键函数搜索 ═══"

echo "--- resilient_wait_and_get ---"
grep -rn "async def resilient_wait_and_get" . --include="*.py" 2>/dev/null

echo "--- _wait_for_network ---"
grep -rn "async def _wait_for_network" . --include="*.py" 2>/dev/null

echo "--- get_current_conversation_id ---"
grep -rn "async def get_current_conversation_id" . --include="*.py" 2>/dev/null

echo "--- snapshot_last_response ---"
grep -rn "async def snapshot_last_response" . --include="*.py" 2>/dev/null

echo "--- _recover_after_network_restore ---"
grep -rn "async def _recover_after_network_restore" . --include="*.py" 2>/dev/null

echo "--- _apply_recovery_result ---"
grep -rn "async def _apply_recovery_result\|def _apply_recovery_result" . --include="*.py" 2>/dev/null

echo "--- is_error_response ---"
grep -rn "def is_error_response" . --include="*.py" 2>/dev/null

echo "--- is_kicked ---"
grep -rn "def is_kicked" . --include="*.py" 2>/dev/null

echo "--- cookies_valid ---"
grep -rn "cookies_valid" . --include="*.py" 2>/dev/null | head -5

echo "--- NETWORK_TIMEOUT ---"
grep -rn "NETWORK_TIMEOUT" . --include="*.py" 2>/dev/null | head -5

echo "--- conversation_id=conversation_id ---"
grep -rn "conversation_id=conversation_id" . --include="*.py" 2>/dev/null

echo "--- navigator.onLine ---"
grep -rn "navigator.onLine" . --include="*.py" 2>/dev/null

echo ""
echo "═══ 根目录 .py 文件 ═══"
ls -la *.py 2>/dev/null || echo "(无)"

echo ""
echo "═══ .gitignore 内容 ═══"
cat .gitignore 2>/dev/null || echo "(不存在)"
