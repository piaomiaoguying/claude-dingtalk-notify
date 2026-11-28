#!/bin/bash
# claude-dingtalk-notify 安装/管理脚本
# 用法: ./install.sh [install|hooks|status|uninstall|test]
#
# 设计原则：只增删本项目的 hook，绝不覆盖 settings.json 里的其他配置。
# 每次写入前先备份，写入后校验 JSON 合法性，校验不过就回滚。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_SCRIPT="$SCRIPT_DIR/dingtalk-notify.py"
SRC_TOKEN="$SCRIPT_DIR/.dingtalk-webhook"

CLAUDE_DIR="$HOME/.claude"
SCRIPTS_DIR="$CLAUDE_DIR/scripts"
INSTALL_SCRIPT="$SCRIPTS_DIR/dingtalk-notify.py"
INSTALL_TOKEN="$SCRIPTS_DIR/.dingtalk-webhook"
SETTINGS="$CLAUDE_DIR/settings.json"
BACKUP_DIR="$CLAUDE_DIR/backups/dingtalk-notify"

# 用于识别「属于本项目」的 hook：命令里出现这个串即视为我们的
MARKER="dingtalk-notify.py"
EVENTS=(Stop StopFailure PermissionRequest)

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; NC='\033[0m'
info() { echo -e "${GREEN}✓${NC} $1"; }
warn() { echo -e "${YELLOW}⚠${NC} $1"; }
err()  { echo -e "${RED}✗${NC} $1"; }

usage() {
    cat <<EOF
用法: $0 <命令>

  install     安装脚本、token 与 hook 配置（幂等，可重复执行）
  hooks       只重装 hook 配置
  status      查看安装状态
  uninstall   移除脚本、token 与 hook 配置（保留 token 备份）
  test        发一条测试消息到群里
EOF
}

# ── 前置检查 ────────────────────────────────────────────────
preflight() {
    if [ ! -f "$SRC_SCRIPT" ]; then
        err "找不到 $SRC_SCRIPT"
        exit 1
    fi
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

# ── 安装脚本与 token ────────────────────────────────────────
cmd_install_files() {
    mkdir -p "$SCRIPTS_DIR"

    # 脚本用软链接，改项目里的文件即生效，不会出现两份副本不一致
    if [ -e "$INSTALL_SCRIPT" ] && [ ! -L "$INSTALL_SCRIPT" ]; then
        local old_backup="$BACKUP_DIR/dingtalk-notify.py.$(date +%Y%m%d%H%M%S)"
        mkdir -p "$BACKUP_DIR"
        cp "$INSTALL_SCRIPT" "$old_backup"
        warn "已存在的实体脚本备份到 $old_backup"
    fi
    rm -f "$INSTALL_SCRIPT"
    ln -s "$SRC_SCRIPT" "$INSTALL_SCRIPT"
    chmod +x "$SRC_SCRIPT"
    info "脚本软链接: $INSTALL_SCRIPT → $SRC_SCRIPT"

    if [ -f "$SRC_TOKEN" ]; then
        cp "$SRC_TOKEN" "$INSTALL_TOKEN"
        chmod 600 "$INSTALL_TOKEN"
        info "token: $INSTALL_TOKEN (600)"
    else
        warn "项目内无 .dingtalk-webhook，跳过 token 安装"
        if [ -f "$INSTALL_TOKEN" ]; then
            info "沿用已有的 $INSTALL_TOKEN"
        else
            warn "无可用 token，安装后需手动配置，否则脚本不发消息"
        fi
    fi
}

# ── 合并 hook 配置 ──────────────────────────────────────────
cmd_install_hooks() {
    mkdir -p "$BACKUP_DIR"
    local backup="$BACKUP_DIR/settings.json.$(date +%Y%m%d%H%M%S)"
    cp "$SETTINGS" "$backup"

    local rc=0
    python3 - "$SETTINGS" "$INSTALL_SCRIPT" "$MARKER" "${EVENTS[@]}" <<'PY' || rc=$?
import json
import sys

settings_path, install_script, marker = sys.argv[1], sys.argv[2], sys.argv[3]
events = sys.argv[4:]

with open(settings_path, encoding="utf-8") as f:
    cfg = json.load(f)

hooks = cfg.setdefault("hooks", {})
added = removed = 0


def is_ours(hook):
    cmd = hook.get("command", "")
    return marker in cmd


for ev in events:
    groups = hooks.get(ev)
    if groups is None:
        groups = []
    else:
        # 先摘掉本项目的旧条目（含已失效的路径），其余原样保留
        cleaned = []
        for group in groups:
            inner = group.get("hooks", [])
            kept = [h for h in inner if not is_ours(h)]
            if len(kept) != len(inner):
                removed += len(inner) - len(kept)
            # 组里若有别的 hook，保留该组；本项目的组清空后整组丢弃
            if kept:
                new_group = dict(group)
                new_group["hooks"] = kept
                cleaned.append(new_group)
        groups = cleaned

    groups.append({
        "hooks": [{
            "type": "command",
            "command": f"python3 {install_script} {ev}",
            "async": True,
        }]
    })
    hooks[ev] = groups
    added += 1

with open(settings_path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2, ensure_ascii=False)
    f.write("\n")

print(f"ADDED={added} REMOVED={removed}")
PY

    if [ $rc -ne 0 ]; then
        err "写入失败，回滚 settings.json"
        cp "$backup" "$SETTINGS"
        exit 1
    fi

    # 写后校验：JSON 合法 + 我们的 hook 已就位
    local verify=0
    python3 - "$SETTINGS" "$MARKER" "${EVENTS[@]}" >/dev/null 2>&1 <<'PY' || verify=$?
import json, sys
settings, marker = sys.argv[1], sys.argv[2]
events = sys.argv[3:]
hooks = json.load(open(settings, encoding="utf-8")).get("hooks", {})
missing = []
for ev in events:
    cmds = [h.get("command", "") for g in hooks.get(ev, []) for h in g.get("hooks", [])]
    if not any(marker in c for c in cmds):
        missing.append(ev)
if missing:
    print("MISSING:", ",".join(missing))
    sys.exit(1)
PY

    if [ "$verify" -ne 0 ]; then
        err "校验未通过，回滚 settings.json"
        cp "$backup" "$SETTINGS"
        exit 1
    fi

    info "hook 已合并到 $SETTINGS"
    echo "     备份: $backup"
}

# ── 状态 ────────────────────────────────────────────────────
cmd_status() {
    echo "=== claude-dingtalk-notify 状态 ==="

    if [ -L "$INSTALL_SCRIPT" ]; then
        info "脚本软链接 → $(readlink "$INSTALL_SCRIPT")"
    elif [ -f "$INSTALL_SCRIPT" ]; then
        warn "脚本是实体文件，不是软链接（改动项目不会同步）"
    else
        warn "脚本未安装"
    fi

    for p in "$SRC_TOKEN" "$INSTALL_TOKEN"; do
        if [ -f "$p" ]; then
            info "token: $p"
        else
            warn "token 缺失: $p"
        fi
    done

    python3 - "$SETTINGS" "$MARKER" "${EVENTS[@]}" <<'PY'
import json, sys
settings, marker = sys.argv[1], sys.argv[2]
events = sys.argv[3:]
hooks = json.load(open(settings, encoding="utf-8")).get("hooks", {})
for ev in events:
    cmds = [h.get("command", "") for g in hooks.get(ev, []) for h in g.get("hooks", [])]
    ours = [c for c in cmds if marker in c]
    others = [c for c in cmds if marker not in c]
    mark = "✓" if ours else "⚠"
    print(f"  {mark} {ev}: 本项目 {len(ours)} 条 | 其他 hook {len(others)} 条")
    for c in others:
        print(f"      · {c}")
PY

    if [ -f "$HOME/.claude/state/dingtalk-notify.log" ]; then
        info "最近发送:"
        tail -3 "$HOME/.claude/state/dingtalk-notify.log" | sed 's/^/      /'
    fi
}

# ── 卸载 ────────────────────────────────────────────────────
cmd_uninstall() {
    mkdir -p "$BACKUP_DIR"
    cp "$SETTINGS" "$BACKUP_DIR/settings.json.$(date +%Y%m%d%H%M%S)"

    python3 - "$SETTINGS" "$MARKER" "${EVENTS[@]}" <<'PY'
import json, sys
settings, marker = sys.argv[1], sys.argv[2]
events = sys.argv[3:]
cfg = json.load(open(settings, encoding="utf-8"))
hooks = cfg.get("hooks", {})
removed = 0
for ev in events:
    if ev not in hooks:
        continue
    kept_groups = []
    for group in hooks[ev]:
        inner = group.get("hooks", [])
        kept = [h for h in inner if marker not in h.get("command", "")]
        removed += len(inner) - len(kept)
        if kept:
            g = dict(group); g["hooks"] = kept
            kept_groups.append(g)
    if kept_groups:
        hooks[ev] = kept_groups
    else:
        del hooks[ev]
with open(settings, "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2, ensure_ascii=False)
    f.write("\n")
print(f"已移除 {removed} 条本项目 hook，其余配置保持不变")
PY

    rm -f "$INSTALL_SCRIPT"
    info "脚本软链接已移除"
    if [ -f "$INSTALL_TOKEN" ]; then
        warn "token 保留在 ${INSTALL_TOKEN} （如需彻底清除请手动删除）"
    fi
    info "卸载完成"
}

# ── 测试发送 ────────────────────────────────────────────────
cmd_test() {
    if [ ! -e "$INSTALL_SCRIPT" ]; then
        err "脚本未安装，先执行 $0 install"
        exit 1
    fi
    echo '{"cwd":"'"$PWD"'","session_id":"install-test"}' \
        | python3 "$INSTALL_SCRIPT" Stop
    local log="$HOME/.claude/state/dingtalk-notify.log"
    if [ -f "$log" ]; then
        echo "--- 最近日志 ---"
        tail -2 "$log"
    fi
    warn "已发一条消息到群里，内容含真实项目路径"
}

# ── 主入口 ──────────────────────────────────────────────────
case "${1:-install}" in
    install)
        preflight
        echo "=== 安装 claude-dingtalk-notify ==="
        cmd_install_files
        cmd_install_hooks
        echo ""
        info "完成。hook 需新开会话生效。"
        echo "     验证: $0 test"
        ;;
    hooks)
        preflight
        cmd_install_hooks
        ;;
    status)   cmd_status ;;
    uninstall) preflight; cmd_uninstall ;;
    test)     cmd_test ;;
    -h|--help|help) usage ;;
    *) usage; exit 1 ;;
esac
