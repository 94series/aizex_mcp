#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════
# Aizex MCP 项目根目录清理脚本
# 用法：先 DRY RUN 看哪些会被清理，确认后再执行
#
#   DRY RUN（只看不动）：bash cleanup_root.sh --dry-run
#   实际执行：          bash cleanup_root.sh --execute
# ═══════════════════════════════════════════════════════════════

set -euo pipefail

MODE="${1:---dry-run}"
BACKUP_DIR=".cleanup_backup_$(date +%Y%m%d_%H%M%S)"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

section() { echo -e "\n${CYAN}═══ $1 ═══${NC}"; }

if [ "$MODE" == "--dry-run" ]; then
    echo -e "${YELLOW}🔍 DRY RUN 模式 — 只展示要清理的内容，不做任何修改${NC}"
    echo -e "${YELLOW}   确认后运行: bash cleanup_root.sh --execute${NC}"
elif [ "$MODE" == "--execute" ]; then
    echo -e "${RED}⚡ 执行模式 — 文件将被移动到 ${BACKUP_DIR}/${NC}"
    read -p "确认执行？(y/N) " confirm
    if [ "$confirm" != "y" ] && [ "$confirm" != "Y" ]; then
        echo "取消。"
        exit 0
    fi
    mkdir -p "$BACKUP_DIR"
else
    echo "用法: bash cleanup_root.sh [--dry-run|--execute]"
    exit 1
fi

action() {
    local file="$1"
    local reason="$2"
    if [ "$MODE" == "--dry-run" ]; then
        echo -e "  ${YELLOW}→ 移除${NC} $file  ${CYAN}($reason)${NC}"
    else
        if [ -e "$file" ]; then
            mv "$file" "$BACKUP_DIR/"
            echo -e "  ${GREEN}✅ 已移至备份${NC} $file"
        fi
    fi
}

keep() {
    local file="$1"
    local reason="$2"
    echo -e "  ${GREEN}✓ 保留${NC} $file  ${CYAN}($reason)${NC}"
}

# ─────────────────────────────────────────────────
section "1. Flash 执行手册（已执行完毕，归档）"
# ─────────────────────────────────────────────────
# 这些手册已经被 mimo 执行完了，代码已经落地到 src/ 中
# 归档而非删除——万一需要回查

ARCHIVE_DIR="docs/fix_playbooks"
if [ "$MODE" == "--execute" ]; then
    mkdir -p "$ARCHIVE_DIR"
fi

for f in *修复*.md *Flash*.md *执行手册*.md; do
    [ -e "$f" ] || continue
    if [ "$MODE" == "--dry-run" ]; then
        echo -e "  ${YELLOW}→ 归档到 ${ARCHIVE_DIR}/${NC} $f"
    else
        mv "$f" "$ARCHIVE_DIR/"
        echo -e "  ${GREEN}✅ 归档${NC} $f → $ARCHIVE_DIR/"
    fi
done

# ─────────────────────────────────────────────────
section "2. 临时/测试文件"
# ─────────────────────────────────────────────────

for pattern in \
    "test_*.py" \
    "tmp_*" \
    "temp_*" \
    "*.bak" \
    "*.orig" \
    "*.swp" \
    "*.swo" \
    "*~" \
    ".DS_Store" \
    "Thumbs.db" \
    "__pycache__"
do
    for f in $pattern; do
        [ -e "$f" ] || continue
        action "$f" "临时文件"
    done
done

# 递归清理 __pycache__
if [ "$MODE" == "--execute" ]; then
    find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
    echo -e "  ${GREEN}✅ 清理了所有 __pycache__${NC}"
else
    PYCACHE_COUNT=$(find . -type d -name "__pycache__" 2>/dev/null | wc -l)
    echo -e "  ${YELLOW}→ 发现 ${PYCACHE_COUNT} 个 __pycache__ 目录${NC}"
fi

# ─────────────────────────────────────────────────
section "3. 重复/旧版本文件"
# ─────────────────────────────────────────────────

# 旧版的独立 error_classifier 如果有复制品
for f in error_classifier_*.py error_classifier.py.bak; do
    [ -e "$f" ] || continue
    action "$f" "旧版本副本"
done

# 旧版的 recipe_helpers 如果在根目录
for f in recipe_helpers*.py; do
    [ -e "$f" ] || continue
    # 如果在根目录（不是 src/batch/ 下的正式文件）
    if [ "$(dirname "$f")" == "." ]; then
        action "$f" "根目录的副本（正式版在 src/batch/）"
    fi
done

# ─────────────────────────────────────────────────
section "4. 日志文件"
# ─────────────────────────────────────────────────

for pattern in "*.log" "logs/*.log.*" "*.log.*"; do
    for f in $pattern; do
        [ -e "$f" ] || continue
        SIZE=$(du -sh "$f" 2>/dev/null | cut -f1)
        action "$f" "日志文件 ${SIZE}"
    done
done

# ─────────────────────────────────────────────────
section "5. 建议的目录结构"
# ─────────────────────────────────────────────────

echo -e "
  ${CYAN}推荐的根目录结构：${NC}

  project_root/
  ├── src/                      # 所有源码
  │   ├── core/                 # service.py, error_classifier.py
  │   ├── batch/                # runner.py, recipe_helpers.py
  │   ├── browser/              # actions.py, engine.py
  │   └── mcp_server/           # server.py
  ├── docs/                     # 文档
  │   └── fix_playbooks/        # 已执行的修复手册（归档）
  ├── scripts/                  # 运维脚本
  │   ├── verify_all_fixes.sh   # 验证脚本
  │   └── cleanup_root.sh       # 清理脚本
  ├── config/                   # 配置文件
  ├── tests/                    # 测试
  ├── README.md
  ├── requirements.txt
  ├── pyproject.toml / setup.py
  └── .gitignore
"

# ─────────────────────────────────────────────────
section "6. 根目录杂项扫描"
# ─────────────────────────────────────────────────

echo -e "  以下文件在根目录，需要你手动判断保留还是移走：\n"

# 列出根目录所有非目录文件，排除已知应该保留的
for f in *; do
    [ -d "$f" ] && continue  # 跳过目录
    
    case "$f" in
        # 这些是应该保留的
        README.md|readme.md|README.rst) keep "$f" "项目说明" ;;
        requirements.txt|requirements*.txt) keep "$f" "依赖清单" ;;
        pyproject.toml|setup.py|setup.cfg) keep "$f" "项目配置" ;;
        Makefile|Dockerfile|docker-compose.yml|docker-compose.yaml) keep "$f" "构建/部署" ;;
        .gitignore|.dockerignore|.env|.env.example) keep "$f" "环境配置" ;;
        LICENSE|LICENSE.txt|LICENSE.md) keep "$f" "许可证" ;;
        *.toml|*.cfg|*.ini|*.yaml|*.yml) keep "$f" "配置文件" ;;
        verify_all_fixes.sh|cleanup_root.sh) keep "$f" "运维脚本" ;;
        
        # 这些大概率可以清理
        *.md)
            if echo "$f" | grep -qi "修复\|fix\|patch\|执行\|手册\|playbook"; then
                echo -e "  ${YELLOW}→ 建议归档${NC} $f  ${CYAN}(已执行的修复手册)${NC}"
            else
                echo -e "  ${YELLOW}❓ 手动判断${NC} $f"
            fi
            ;;
        *.py)
            echo -e "  ${YELLOW}❓ 手动判断${NC} $f  ${CYAN}(是否应该在 src/ 下？)${NC}"
            ;;
        *)
            echo -e "  ${YELLOW}❓ 手动判断${NC} $f"
            ;;
    esac
done

# ─────────────────────────────────────────────────
section "7. .gitignore 建议"
# ─────────────────────────────────────────────────

GITIGNORE_ADDITIONS="
# Python
__pycache__/
*.py[cod]
*.so
*.egg-info/
dist/
build/

# IDE
.vscode/
.idea/
*.swp
*.swo
*~

# Logs
*.log
logs/

# Temp
tmp_*
temp_*
*.bak
*.orig

# OS
.DS_Store
Thumbs.db

# Backup
.cleanup_backup_*/
"

if [ -f .gitignore ]; then
    echo -e "  .gitignore 已存在，建议检查是否包含以下内容："
else
    echo -e "  .gitignore 不存在，建议创建并包含："
fi
echo "$GITIGNORE_ADDITIONS"

# ─────────────────────────────────────────────────
section "汇总"
# ─────────────────────────────────────────────────

if [ "$MODE" == "--dry-run" ]; then
    echo -e "\n${YELLOW}以上为 DRY RUN 结果。确认后运行:${NC}"
    echo -e "${YELLOW}  bash cleanup_root.sh --execute${NC}"
else
    echo -e "\n${GREEN}清理完成。备份在: $BACKUP_DIR/${NC}"
    echo -e "${GREEN}如需恢复: mv $BACKUP_DIR/* ./${NC}"
fi
