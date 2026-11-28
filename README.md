# Claude Code → 钉钉通知

[![tests](https://github.com/piaomiaoguying/claude-dingtalk-notify/actions/workflows/test.yml/badge.svg)](https://github.com/piaomiaoguying/claude-dingtalk-notify/actions/workflows/test.yml)

把 Claude Code 运行中所有需要人介入的节点推送到钉钉群。

## 覆盖的节点

| 场景 | 事件 | 消息标题 |
|---|---|---|
| Claude 用 AskUserQuestion 提问，等你做选择 | `PermissionRequest` | 🙋 等你回答 |
| Claude 要执行操作，等你批准 | `PermissionRequest` | 🙋 等你批准 |
| 一轮任务正常结束 | `Stop` | ✅ 任务完成 |
| 一轮任务因错误结束 | `StopFailure` | ❌ 任务完成失败 |

`PermissionRequest` 覆盖了前两行：`AskUserQuestion` 在 Claude Code 的权限系统里固定返回 `{behavior:"ask"}`，因此它必然经过这个事件，与你当前的权限模式无关。脚本按 `tool_name` 分流渲染。

## 安装

```bash
git clone https://github.com/piaomiaoguying/claude-dingtalk-notify.git
cd claude-dingtalk-notify
# 先写入钉钉自定义机器人的 webhook（含 access_token，等同密钥）
echo 'https://oapi.dingtalk.com/robot/send?access_token=替换成你的token' > .dingtalk-webhook
chmod 600 .dingtalk-webhook
./install.sh install
```

脚本会做三件事：把发送脚本软链接到 `~/.claude/scripts/`、复制 token 到同目录（权限 `600`）、把三个 hook 事件合并进 `~/.claude/settings.json`。

**只增删本项目的 hook，不碰 settings.json 里的任何其他配置。** 每次写入前备份到 `~/.claude/backups/dingtalk-notify/`，写入后校验 JSON 与 hook 是否就位，任一步失败即回滚。

| 命令 | 作用 |
|---|---|
| `./install.sh install` | 完整安装（幂等，可重复执行） |
| `./install.sh hooks` | 只重装 hook 配置 |
| `./install.sh status` | 查看软链、token、hook 与其他项目的共存情况 |
| `./install.sh test` | 发一条测试消息到群里 |
| `./install.sh uninstall` | 移除脚本、软链接、hook 与 token 安装位（项目内 token 保留） |

装完需**新开会话**才生效——hook 在会话启动时加载。

## 停用与恢复

只想让 hook 不再调钉钉、但保留脚本和 token，用 `uninstall.sh`：

```bash
./uninstall.sh --dry-run   # 先看会移除哪些条目
./uninstall.sh             # 摘除 hook，脚本与 token 全部留下
./install.sh hooks         # 需要时重新接回
```

`uninstall.sh` 只删 `settings.json` 中命令含 `dingtalk-notify.py` 的条目，其他项目 hook、各自的分组 `matcher` 与 `env`/`permissions` 等顶层配置一律不动。同一分组里若同时挂着其他项目的 hook，只摘本项目那条，分组保留。写入前备份、写入后校验没残留，校验失败从备份回滚；重复执行是空操作。

## 安装位置

| 文件 | 说明 |
|---|---|
| `dingtalk-notify.py` | 发送脚本（本项目内为唯一副本） |
| `.dingtalk-webhook` | webhook 地址，`600`，已在 `.gitignore` 中排除 |
| `~/.claude/scripts/dingtalk-notify.py` | 指向本项目脚本的软链接，供 hook 调用 |
| `~/.claude/scripts/.dingtalk-webhook` | 安装时复制的 token 副本 |
| `~/.claude/state/dingtalk-notify.log` | 发送日志，超 200KB 自动截半 |
| `~/.claude/state/dingtalk-notify/sent.json` | 去重指纹表，保留最近 500 条 |

脚本按 `环境变量 → 项目内 token → 已安装位置的 token` 顺序取地址，两处 token 存在任一即可工作。

## 接入方式

`~/.claude/settings.json` 的 `hooks` 字段：

```json
"Stop": [
  { "hooks": [ { "type": "command", "async": true,
      "command": "python3 ~/.claude/scripts/dingtalk-notify.py Stop" } ] }
],
"StopFailure": [
  { "hooks": [ { "type": "command", "async": true,
      "command": "python3 ~/.claude/scripts/dingtalk-notify.py StopFailure" } ] }
],
"PermissionRequest": [
  { "hooks": [ { "type": "command", "async": true,
      "command": "python3 ~/.claude/scripts/dingtalk-notify.py PermissionRequest" } ] }
]
```

`async: true` 让 hook 不阻塞会话。`PermissionRequest` 不设 matcher，全量通知——要收窄成只通知提问，把脚本里的 `EVENT_TOOLS` 改成 `{"PermissionRequest": {"AskUserQuestion"}}`。

## 去重

`PermissionRequest` 的 payload **没有 `tool_use_id`**（那是 `PreToolUse` 才有的），无法用它去重。脚本改用 `session_id + prompt_id + tool_name + tool_input` 的 SHA1 做指纹：

- hook 重试时这四个字段完全一致 → 只发一次
- 用户下一轮又触发同样调用时 `prompt_id` 已变 → 正常发送
- 窗口 300 秒，状态存 `~/.claude/state/dingtalk-notify/sent.json`，超 500 条按时间裁剪

## 消息内容

任务结束（`Stop` / `StopFailure`）：

```
### ✅ Claude Code · 任务完成 · 项目名

- **项目**：`/完整/路径`
- **时间**：2026-10-25 16:27:47
- **耗时**：2 分 36 秒
- **会话**：`e2d8bfac`

**你的问题**

本轮最近一条真实用户输入（跳过 Skill 注入与系统噪音）

**输出结果**

最后一段助手回复
```

**输出结果**取 payload 自带的 `last_assistant_message`——即本轮最终回复。

正文长度不设固定字数，见下方「长度预算」——按钉钉的字节上限动态算，能吃多少吃多少。

Claude 提问（`PermissionRequest` + `AskUserQuestion`）：

```
### 🙋 Claude Code · 等你回答 · 项目名

- **项目**：`/完整/路径`
- **时间**：2026-10-25 19:41:34
- **会话**：`demo-session`

**1. 环境**

部署到哪个环境？
- `1` 测试 — 先跑测试环境
- `2` 生产 — 直接上生产
```

待批准操作（`PermissionRequest` + 其他工具）：

```
### 🙋 Claude Code · 等你批准 · 项目名

- **操作**：`Bash`

**command**

```
rm -rf build && npm run build
```

**说明**

```
清理后重新构建
```
```

## 长度预算

钉钉对请求体有 20000 字节上限，超出返回：

```json
{"errcode":460101,"errmsg":"错误描述: body 大小不合法;请保持大小在 20000bytes 以内;"}
```

这个上限的实际口径不好用单一字符数卡准——实测纯 ASCII 约 19800 字符通过、19950 失败（与字节数吻合），但中文 8000 字（约 2.4 万 UTF-8 字节）能过、9000 字被拒，两者不成比例。

所以脚本不预设字数，而是**按请求体实际字节数二分搜索最大可用预算**：

```python
BYTE_CAP = 19000        # 留 1000 字节余量给 JSON 外壳与固定字段
BUDGET_MIN = 300
BUDGET_MAX = 20000
```

`send_with_fallback()` 每次都从 `[300, 20000]` 二分，挑出渲染后请求体仍 ≤ 19000 字节的最大 `budget`，只发一次请求。本地估算全免费，15~16 次渲染耗时约 0.02s。

实测吃满程度：

| 内容 | 选中的 budget | 请求体 | 正文字数 |
|---|---|---|---|
| 短文本 | 20000（无截断） | 308 B | 137 |
| 中文长文 | 7336 | 18998 B | 6367 |
| 英文长文 | 20000（无截断） | 17300 B | 17133 |

如果本地估算通过、服务端仍返回 460101（中文边界比字节数更严的情况），会砍半预算再发一次。正常路径不会触发，只发一次请求。

## 关键词白名单

钉钉自定义机器人需要配置关键词，消息未命中会返回 `errcode: 310000` 拒收。

每条消息的正文都同时含 **`Claude Code`** 和 **`完成`** 两个串，机器人侧配其中任一个即可。

兜底逻辑在 `ensure_keywords()`：检测到两个串不齐就补一行脚注 `> 需要你处理，完成后我会继续`，保证任何分支都不会因关键词不匹配被拒收。改词时改 `FOOTER` 常量。

## 环境变量

| 变量 | 作用 |
|---|---|
| `DINGTALK_WEBHOOK` | 覆盖 webhook 地址，优先于 token 文件 |
| `DINGTALK_NOTIFY_DISABLED=1` | 完全跳过发送 |

## 设计约束

**hook 绝不能拖慢或中断会话。** 据此：

- 所有异常在脚本内吞掉，任何情况下 `exit 0`
- curl 硬超时 `-m 6`，subprocess 超时 10s
- transcript 从文件末尾往前扫，按 `promptId` 限定在本轮内；上限回看 4MB
- 只读 `message.content` 中的 `text` 块，跳过 `thinking` / `tool_use` / `tool_result`
- 跳过 `isSidechain` 记录，避免把子代理内容当成主对话
- 只认 `type=user` 且非 `isMeta` 的条目；Skill 定义、请求快照、系统附件都带 `user` 角色，但不是用户发言
- 耗时取本轮最早一条真实输入，问题取最近一条
- 回复优先取 payload 的 `last_assistant_message`；只有该字段缺失（旧版 CLI）才回落到扫 transcript，且此时不扫回复，避免拿到上一轮的文本

实测：1.8MB 会话文件 0.25s；域名不可达 0.1s；黑洞地址 6.1s 硬超时。

## 消息清洗

Claude Code 会把以下内容也写成 `user` 角色，发送前按特征剥掉或还原：

- `Base directory for this skill: ...` Skill 定义全文（`isMeta=true`）
- `The user sent a new message while you were working: ...` 旁白块
- `<system-reminder>...</system-reminder>`
- `<command-name>` / `<command-args>` 斜杠命令包装，还原成 `/命令 参数`
- `<local-command-stdout>` / `<local-command-stderr>` / `<local-command-caveat>` 命令输出
- `This session is being continued from a previous conversation` 压缩摘要
- `Caveat:`、`[Request interrupted by user]`、`API Error:` 等系统提示

如果本轮只有 Skill 注入、没有真实用户文本，问题段回退显示 `/技能名 参数`。

## 已知限制

- **关键词无法枚举**。只能通过试发反推已配置的词，测不出完整白名单。钉钉最多支持 10 个关键词。
- **测试会真的发到群里**。探测白名单时每条命中的消息都会进群，事后无法撤回。
- **hook 在会话启动时加载**。修改 `settings.json` 后，已运行的会话不生效，需新开。
- **`idle_prompt` 未接入**。它与 `Stop` 语义重复（都是"干完了"），且对话框在屏时会被 Claude Code 主动抑制。需要时给 `Notification` 加 `matcher: "idle_prompt"` 即可。
- **`PermissionRequest` 全量通知**。切回默认权限模式后，每个待批准的工具调用都会发一条。嫌吵就收窄 `EVENT_TOOLS`。

## 与其他 hook 共存

`settings.json` 的 `hooks` 由多个项目共用。`install.sh` 通过命令串里的 `dingtalk-notify.py` 识别本项目条目：

- 安装：先摘掉所有含该标记的旧条目，再追加新条目，其余 hook 原样保留
- 卸载：只删含该标记的条目，其他 hook 与其他顶层配置（`env`、`permissions` 等）不动
- 幂等：重复 install 不会产生重复条目

沙箱实测（`HOME` 指向临时目录，构造两个其他项目 hook + 自定义 `matcher` 的场景）：

```
安装前  Stop: [another-project, window-hook]
安装后  Stop: [another-project, window-hook, dingtalk-notify]
        StopFailure: [dingtalk-notify]              ← 该事件原本为空
        PermissionRequest: [window-hook, dingtalk-notify]
再装一次 三个事件均恰好 1 条（旧条目先摘除再追加）
卸载后  Stop: [another-project, window-hook]          ← 其他 hook 与 matcher 均保留
```

失败路径：

| 情形 | 行为 |
|---|---|
| settings.json 不是合法 JSON | 中止，退出码 1，不写入 |
| 写入过程异常 | 从备份回滚，退出码 1 |
| 项目的 token 缺失 | 警告并跳过，沿用已有安装位置的 token |

## 排查

```bash
# 看最近发送结果
tail -20 ~/.claude/state/dingtalk-notify.log

# 手动触发一条「任务完成」（可带上 last_assistant_message）
echo '{"cwd":"/tmp/demo-project","session_id":"manual","last_assistant_message":"测试回复"}' \
  | python3 ~/.claude/scripts/dingtalk-notify.py Stop

# 手动触发一条「等你回答」
echo '{"session_id":"manual","prompt_id":"m1","cwd":"/tmp/demo-project","tool_name":"AskUserQuestion",
  "tool_input":{"questions":[{"question":"测试问题？","header":"测试",
  "options":[{"label":"A"},{"label":"B"}]}]}}' \
  | python3 ~/.claude/scripts/dingtalk-notify.py PermissionRequest

# 检查 webhook 是否有效（会真的发群消息）
curl -sS --noproxy '*' -m 6 \
  -H 'Content-Type: application/json' \
  -d '{"msgtype":"text","text":{"content":"Claude Code 连通性测试"}}' \
  "$(cat ~/.claude/scripts/.dingtalk-webhook)"

# 清空去重表（调试用，清完同样的调用可以再发一次）
rm -f ~/.claude/state/dingtalk-notify/sent.json
```

## 测试

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT。见 [LICENSE](LICENSE)。
