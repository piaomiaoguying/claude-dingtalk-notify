#!/bin/bash
# claude-dingtalk-notify 停用脚本
# 用法: ./uninstall.sh [--dry-run]
#
# 只把本项目的 hook 从 ~/.claude/settings.json 摘掉，让 hook 不再调用钉钉。
# dingtalk-notify.py、软链接、token 全部保留，随时可用 ./install.sh hooks 恢复。
# 识别方式：命令串含 "dingtalk-notify.py"；其他 hook、matcher 与顶层配置一律不动。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

CLAUDE_DIR="$HOME/.claude"
INSTALL_SCRIPT="$CLAUDE_DIR/scripts/dingtalk-notify.py"
SETTINGS="$CLAUDE_DIR/settings.json"
BACKUP_DIR="$CLAUDE_DIR/backups/dingtalk-notify"

MARKER="dingtalk-notify.py"
DRY_RUN=0

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; NC='\033[0m'
info() { echo -e "${GREEN}✓${NC} $1"; }
warn() { echo -e "${YELLOW}⚠${NC} $1"; }
err()  { echo -e "${RED}✗${NC} $1"; }

usage() {
    cat <<EOF
用法: $0 [--dry-run]

把本项目的 hook 从 $SETTINGS 中移除，hook 不再调用钉钉。
只摘除命令中含 $MARKER 的条目，其他 hook 与其他配置一律不动。
脚本、软链接、token 全部保留；要恢复执行: $SCRIPT_DIR/install.sh hooks

  -n, --dry-run   只展示将移除哪些条目，不写入文件
EOF
}

# ── 前置检查 ────────────────────────────────────────────────
preflight() {
    if ! command -v python3 >/dev/null 2>&1; then
        err "需要 python3"
        exit 1
    fi
    if [ ! -f "$SETTINGS" ]; then
        err "找不到 $SETTINGS"
        exit 1
    fi
    if ! python3 -c "import json;json.load(open('$SETTINGS'))" 2>/dev/null; then
        err "$SETTINGS 不是合法 JSON，中止以免损坏配置"
        exit 1
    fi
}

# ── 主流程 ──────────────────────────────────────────────────
main() {
    mkdir -p "$BACKUP_DIR"
    local backup="$BACKUP_DIR/settings.json.$(date +%Y%m%d%H%M%S)"
    cp "$SETTINGS" "$backup"

    local rc=0 out=""
    out=$(python3 - "$SETTINGS" "$MARKER" "$DRY_RUN" <<'PY'
import json
import sys

settings, marker, dry = sys.argv[1], sys.argv[2], sys.argv[3] == "1"

with open(settings, encoding="utf-8") as f:
    cfg = json.load(f)

hooks = cfg.get("hooks")
removed = 0
report = []


def command_of(hook):
    if not isinstance(hook, dict):
        return ""
    cmd = hook.get("command")
    return cmd if isinstance(cmd, str) else ""


if isinstance(hooks, dict):
    for ev in list(hooks):
        groups = hooks[ev]
        if not isinstance(groups, list):
            continue

        kept_groups = []
        ev_removed = 0
        for group in groups:
            if not isinstance(group, dict):
                kept_groups.append(group)
                continue
            inner = group.get("hooks", [])
            if not isinstance(inner, list):
                kept_groups.append(group)
                continue

            kept = []
            for hook in inner:
                if marker in command_of(hook):
                    ev_removed += 1
                else:
                    kept.append(hook)

            if kept:
                # 组内还有其他项目的 hook：保留整组（含 matcher 等属性）
                if len(kept) != len(inner):
                    group = dict(group)
                    group["hooks"] = kept
                kept_groups.append(group)
            elif not inner:
                # 原本就是空组，保持原样
                kept_groups.append(group)
            # inner 非空但全被移除：整组丢弃

        if not ev_removed:
            continue

        removed += ev_removed
        others = sum(len(g.get("hooks", [])) for g in kept_groups if isinstance(g, dict))
        report.append((ev, ev_removed, others, len(kept_groups)))
        if kept_groups:
            hooks[ev] = kept_groups
        else:
            del hooks[ev]

if removed and not dry:
    with open(settings, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
        f.write("\n")

    # 写后校验：JSON 合法，且不再残留本项目 hook
    with open(settings, encoding="utf-8") as f:
        check = json.load(f)
    for groups in (check.get("hooks") or {}).values():
        if not isinstance(groups, list):
            continue
        for group in groups:
            for hook in group.get("hooks", []) if isinstance(group, dict) else []:
                if marker in command_of(hook):
                    raise SystemExit("校验失败：写入后仍残留本项目 hook")

print(f"REMOVED={removed}")
for ev, n, others, groups_left in report:
    detail = f"，保留其他 hook {others} 条" if others else "，该事件已无其他 hook"
    print(f"  {ev}: 移除 {n} 条{detail}")
PY
) || rc=$?

    if [ "$rc" -ne 0 ]; then
        err "执行失败，已从备份恢复 settings.json"
        cp "$backup" "$SETTINGS"
        exit 1
    fi

    local removed
    removed=$(printf '%s\n' "$out" | sed -n 's/^REMOVED=//p')
    printf '%s\n' "$out" | grep -v '^REMOVED=' | grep -v '^$' || true

    if [ "${removed:-0}" -eq 0 ]; then
        rm -f "$backup"
        info "settings.json 中没有本项目的 hook，未做任何改动"
        exit 0
    fi

    if [ "$DRY_RUN" -eq 1 ]; then
        rm -f "$backup"
        warn "预演结束，未写入 settings.json（共 $removed 条）"
        exit 0
    fi

    info "已移除 $removed 条钉钉 hook，其他 hook 与配置未改动"
    echo "     备份: $backup"
    if [ -L "$INSTALL_SCRIPT" ]; then
        info "脚本软链接保留: $INSTALL_SCRIPT"
    fi
    echo "     恢复接入: $SCRIPT_DIR/install.sh hooks"
}

for arg in "$@"; do
    case "$arg" in
        -n|--dry-run) DRY_RUN=1 ;;
        -h|--help|help) usage; exit 0 ;;
        *) usage; exit 1 ;;
    esac
done

preflight
main
