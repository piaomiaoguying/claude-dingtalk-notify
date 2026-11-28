#!/usr/bin/env python3
"""dingtalk-notify.py — Claude Code hook：把需要人知道的节点推送到钉钉群

用法（由 Claude Code hook 调用）:
    python3 dingtalk-notify.py Stop
    python3 dingtalk-notify.py StopFailure
    python3 dingtalk-notify.py PermissionRequest

hook payload 从 stdin 读入（JSON）。webhook 地址从以下位置按序取：
    1. 环境变量 DINGTALK_WEBHOOK
    2. 项目内 .dingtalk-webhook
    3. ~/.claude/scripts/.dingtalk-webhook

任何异常都在本脚本内吞掉，绝不返回非零退出码、绝不阻塞会话。
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
# 本项目目录（软链接安装时 __file__ 已被 resolve，指向真实文件）
PROJECT_DIR = Path(__file__).resolve().parent
WEBHOOK_FILE = HOME / ".claude/scripts/.dingtalk-webhook"
PROJECT_WEBHOOK_FILE = PROJECT_DIR / ".dingtalk-webhook"
LOG_FILE = HOME / ".claude/state/dingtalk-notify.log"
STATE_DIR = HOME / ".claude/state/dingtalk-notify"
DEDUP_FILE = STATE_DIR / "sent.json"
LOG_MAX_BYTES = 200 * 1024

# ── 长度预算 ────────────────────────────────────────────────
# 钉钉请求体超限返回 460101「请保持大小在 20000bytes 以内」。
# 实测纯 ASCII 约 19800 字符通过、19950 失败，与 20000 字节吻合；
# 中文的边界则对不上（8000 字 2.4 万字节通过），没法用单一字符数卡准。
# 因此改为本地按请求体实际字节数二分搜索最大可用预算：把额度吃满，
# 万一本地估算过了而服务端仍拒，再砍半重试一次。
BYTE_CAP = 19000          # 留 1000 字节余量给 JSON 外壳与固定字段
BUDGET_MIN = 300
BUDGET_MAX = 20000
ERR_BODY_TOO_LARGE = 460101

TITLE_MAX = 40
SCAN_BYTES = 4 * 1024 * 1024

# 去重窗口：同一指纹在这段时间内只发一次，防止 hook 重试造成重复消息
DEDUP_WINDOW = 300
DEDUP_KEEP = 500

# 关键词白名单：钉钉自定义机器人要求消息命中关键词，否则返回 310000 拒收。
# 机器人侧配 "Claude Code" 或 "完成" 任一即可，脚本保证每条消息同时含这两个词。
FOOTER = "Claude Code 需要你处理，完成后我会继续"

EMOJI = {"Stop": "✅", "StopFailure": "❌", "PermissionRequest": "🙋"}

# 每个事件允许的工具集合。None 表示不限制。
# PermissionRequest 目前全量通知（提问与待批准操作都要人介入）；
# 需要收窄时改成 {"PermissionRequest": {"AskUserQuestion"}} 即可。
EVENT_TOOLS = {"PermissionRequest": None}



def log(line: str) -> None:
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
        if LOG_FILE.stat().st_size > LOG_MAX_BYTES:
            keep = LOG_FILE.read_text(encoding="utf-8", errors="ignore")[-LOG_MAX_BYTES // 2:]
            LOG_FILE.write_text(keep, encoding="utf-8")
    except Exception:
        pass


def read_stdin_json() -> dict:
    try:
        raw = sys.stdin.read()
    except Exception:
        return {}
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def make_limits(budget: int) -> dict:
    """把总字符预算分摊到各字段。

    正文里还夹着标题、项目路径、时间等固定开销，留 10~20% 余量。
    Stop 会同时出现「你的问题」和「输出结果」，两者相加不超过 0.85 倍预算。
    """
    budget = max(300, int(budget))
    return {
        "question": max(120, int(budget * 0.30)),
        "answer": max(120, int(budget * 0.55)),
        "detail": max(200, int(budget * 0.80)),
    }


def parse_ts(value) -> float:
    """transcript 里的 timestamp 是 ISO8601 UTC 字符串，转成本地 epoch 秒。"""
    if not isinstance(value, str) or not value:
        return 0.0
    try:
        dt = datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S")
        return dt.replace(tzinfo=timezone.utc).timestamp()
    except Exception:
        return 0.0


def normalize(text: str) -> str:
    """压掉多余空行，避免钉钉 markdown 里出现大片空白。"""
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def message_text(content) -> str:
    """从 message.content 提取纯文本，跳过 thinking / tool_use。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            parts.append(block.get("text", ""))
    return "\n".join(p for p in parts if p)


INJECT_START = "The user sent a new message while you were working:"
INJECT_END = "This is how Claude Code surfaces messages the user sends mid-turn"
SYSTEM_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)

# Claude Code 会把 Skill 定义、斜杠命令、压缩摘要也写成 user 角色，
# 这些都不是用户输入。下面按内容特征兜底识别。
SKILL_PREFIX = "Base directory for this skill:"
SKILL_ARGUMENTS = re.compile(r"(?:^|\n)ARGUMENTS:\s*(.*)\Z", re.S)
COMPACT_PREFIX = "This session is being continued from a previous conversation"
COMMAND_NAME = re.compile(r"<command-name>(.*?)</command-name>", re.S)
COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
LOCAL_COMMAND_TAGS = re.compile(
    r"<local-command-(?:stdout|stderr|caveat)>.*?</local-command-(?:stdout|stderr|caveat)>",
    re.S,
)
NOISE_PREFIXES = (
    SKILL_PREFIX,
    COMPACT_PREFIX,
    "Caveat:",
    "[Request interrupted by user]",
    "API Error:",
)


def strip_injected(text: str) -> str:
    """剥掉 Claude Code 注入的旁白与命令包装，只留用户真正说的话。"""
    if INJECT_START in text:
        after = text.split(INJECT_START, 1)[1]
        if INJECT_END in after:
            after = after.split(INJECT_END, 1)[0]
        text = after
    text = SYSTEM_REMINDER.sub("", text)

    # 斜杠命令会被包装成 <command-name> + <command-args>，
    # 还原成用户实际敲的命令行，而不是展开后的 skill 正文。
    name = COMMAND_NAME.search(text)
    if name:
        args = COMMAND_ARGS.search(text)
        cmd = name.group(1).strip()
        arg_text = args.group(1).strip() if args else ""
        return f"{cmd} {arg_text}".strip()

    text = LOCAL_COMMAND_TAGS.sub("", text)
    return text.strip()


def is_noise(text: str) -> bool:
    """判断清洗后的文本是否仍是系统注入而非用户发言。"""
    t = text.lstrip()
    return any(t.startswith(prefix) for prefix in NOISE_PREFIXES)


def skill_command(text: str) -> str:
    """skill 注入条目没有真实用户文本时，用 ARGUMENTS 还原成命令行。"""
    if not text.lstrip().startswith(SKILL_PREFIX):
        return ""
    first = text.split("\n", 1)[0]
    path = first.split(":", 1)[1].strip() if ":" in first else ""
    name = Path(path).name if path else ""
    args = SKILL_ARGUMENTS.search(text)
    arg_text = args.group(1).strip() if args else ""
    if name and arg_text:
        return f"/{name} {arg_text}"
    return f"/{name}" if name else ""


def resolve_transcript(payload: dict) -> str:
    """优先用 payload 里的 transcript_path；缺失时按 session_id 反查。"""
    path = (payload.get("transcript_path") or "").strip()
    if path and Path(path).is_file():
        return path
    sid = (payload.get("session_id") or "").strip()
    if sid:
        roots = HOME / ".claude/projects"
        try:
            for cand in roots.glob(f"*/{sid}.jsonl"):
                return str(cand)
        except Exception:
            pass
    return path


def _iter_lines_reverse(f, size: int, limit: int, chunk: int = 65536):
    """从文件末尾往前逐行产出 bytes，最多回看到 limit 字节。"""
    pos = size
    tail = b""
    while pos > limit:
        start = max(limit, pos - chunk)
        f.seek(start)
        block = f.read(pos - start)
        pos = start
        parts = (block + tail).split(b"\n")
        tail = parts[0]  # 可能被截断的半行，留给下一轮拼接
        for raw in reversed(parts[1:]):
            yield raw
    if tail:
        yield tail


def scan_transcript(path: str, need_answer: bool = True, prompt_id: str = ""):
    """返回 (最后一条用户提问, 最后一条助手回复, 提问时间戳 epoch 秒)。

    从文件末尾往前扫，只认 type=user 且非 isMeta 的条目。Claude Code 会把
    Skill 定义、system-reminder、命令输出也写成 user 角色，这些不是用户输入。

    同一 promptId 视为同一轮：问题取最近一条真实输入，耗时取本轮最早的一条。
    遇到上一轮的 promptId 就停，避免抓到旧问题。

    Stop / StopFailure 的 payload 自带 last_assistant_message，那条才是本轮的
    最终回复。transcript 的最后一条助手文本什么时候落盘不确定（实测 hook 启动
    时可能还没写进去），扫出来的会是上一轮的内容，所以这种情况下传
    need_answer=False，只取提问和时间戳。
    """
    last_question = ""
    last_answer = ""
    asked_at = 0.0
    skill_fallback = ""
    skill_fallback_at = 0.0
    round_pid = (prompt_id or "").strip()
    pid_locked = bool(round_pid)
    p = Path(path)
    if not p.is_file():
        return last_question, last_answer, asked_at
    try:
        size = p.stat().st_size
        limit = max(0, size - SCAN_BYTES)
        with p.open("rb") as f:
            for raw in _iter_lines_reverse(f, size, limit):
                line = raw.strip()
                if not line or b'"message"' not in line:
                    continue
                try:
                    entry = json.loads(line.decode("utf-8", errors="ignore"))
                except Exception:
                    continue
                if not isinstance(entry, dict) or entry.get("isSidechain"):
                    continue
                msg = entry.get("message")
                if not isinstance(msg, dict):
                    continue
                role = msg.get("role")
                if role not in ("user", "assistant"):
                    continue
                text = message_text(msg.get("content"))
                if not text.strip():
                    continue

                if role == "assistant":
                    if need_answer and not last_answer:
                        last_answer = text
                    continue

                # role == "user"
                pid = entry.get("promptId") or ""
                if not pid_locked:
                    round_pid = pid
                    pid_locked = True
                elif round_pid and pid and pid != round_pid:
                    # 已进入上一轮，本轮能拿到的内容到此为止
                    break
                if entry.get("type") != "user":
                    # api-request-blob 等请求快照也带 role=user，不是用户发言
                    continue
                if entry.get("isMeta"):
                    if not skill_fallback:
                        skill_fallback = skill_command(text)
                        skill_fallback_at = parse_ts(entry.get("timestamp"))
                    continue
                cleaned = strip_injected(text)
                if not cleaned or is_noise(cleaned) or "<tool_use_error>" in text:
                    continue
                if not last_question:
                    last_question = cleaned
                    asked_at = parse_ts(entry.get("timestamp"))
                elif round_pid:
                    # 同一轮里更早的真实输入，用于把耗时算准
                    t = parse_ts(entry.get("timestamp"))
                    if t and (not asked_at or t < asked_at):
                        asked_at = t
                if last_question and not round_pid and (last_answer or not need_answer):
                    # 没有 promptId 可界定本轮，找到即停
                    break
        if not last_question and skill_fallback:
            last_question = skill_fallback
            asked_at = skill_fallback_at
    except Exception as e:
        log(f"scan_transcript error: {e}")
    return last_question, last_answer, asked_at


def load_webhook() -> str:
    """按优先级取 webhook 地址：环境变量 → 项目内 token → 已安装位置的 token。"""
    url = os.environ.get("DINGTALK_WEBHOOK", "").strip()
    if url:
        return url
    for path in (PROJECT_WEBHOOK_FILE, WEBHOOK_FILE):
        try:
            url = path.read_text(encoding="utf-8").strip()
            if url:
                return url
        except Exception:
            continue
    return ""


def project_label(cwd: str) -> str:
    if not cwd:
        return "claude"
    return Path(cwd).name or cwd


def ensure_keywords(text: str) -> str:
    """钉钉自定义机器人按关键词白名单过滤，未命中直接 310000 拒收。

    机器人侧可能配了 "Claude Code"、也可能配了 "完成"，脚注同时含两串，
    无论白名单配的是哪个都能送达。
    """
    if "Claude Code" in text and "完成" in text:
        return text
    return f"{text}\n\n> {FOOTER}"


def format_duration(seconds: float) -> str:
    if seconds <= 0:
        return ""
    total = int(seconds)
    if total < 60:
        return f"{total} 秒"
    minutes, sec = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} 分 {sec} 秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分"


# ── 去重 ────────────────────────────────────────────────────
def fingerprint(event: str, payload: dict) -> str:
    """PermissionRequest 的 payload 没有 tool_use_id，只能自己构造指纹。

    用 session + prompt + 工具名 + 入参做哈希：hook 重试时这四个字段完全一致，
    而用户之后真的又触发同样一次调用时，prompt_id 已经变了。
    """
    basis = {
        "e": event,
        "s": payload.get("session_id") or "",
        "p": payload.get("prompt_id") or "",
        "t": payload.get("tool_name") or "",
        "i": payload.get("tool_input") or {},
    }
    raw = json.dumps(basis, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def load_sent() -> dict:
    try:
        data = json.loads(DEDUP_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_sent(sent: dict) -> None:
    try:
        if len(sent) > DEDUP_KEEP:
            # 保留最近 DEDUP_KEEP 条（按时间戳裁剪）
            items = sorted(sent.items(), key=lambda kv: kv[1])[-DEDUP_KEEP:]
            sent = dict(items)
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        DEDUP_FILE.write_text(
            json.dumps(sent, ensure_ascii=False), encoding="utf-8"
        )
    except Exception as e:
        log(f"save_sent error: {e}")


def already_sent(fp: str) -> bool:
    now = time.time()
    sent = load_sent()
    # 顺手清理过期项
    fresh = {k: v for k, v in sent.items() if now - v < DEDUP_WINDOW}
    if fp in fresh:
        return True
    fresh[fp] = now
    save_sent(fresh)
    return False


# ── PermissionRequest 渲染 ──────────────────────────────────
def render_questions(tool_input: dict, detail_max: int = 3000) -> list:
    """把 AskUserQuestion 的入参渲染成「问题 + 选项」列表。"""
    out = []
    questions = (tool_input or {}).get("questions")
    if not isinstance(questions, list):
        return out
    for i, q in enumerate(questions, 1):
        if not isinstance(q, dict):
            continue
        header = (q.get("header") or "").strip()
        body = (q.get("question") or "").strip()
        multi = "（可多选）" if q.get("multiSelect") else ""
        title = f"**{i}. {header}**{multi}" if header else f"**{i}.**{multi}"
        out += ["", title, "", clip(body, detail_max)] if body else ["", title]
        opts = q.get("options")
        if isinstance(opts, list):
            for j, opt in enumerate(opts, 1):
                if not isinstance(opt, dict):
                    continue
                label = (opt.get("label") or "").strip()
                desc = (opt.get("description") or "").strip()
                line = f"- `{j}` {label}"
                if desc:
                    line += f" — {clip(desc, detail_max)}"
                out.append(line)
    return out


def render_tool_detail(tool_name: str, tool_input: dict, detail_max: int) -> list:
    """把普通工具的待批准入参渲染成可读摘要。"""
    ti = tool_input or {}
    out = []
    # 一是定位（改哪个文件 / 跑什么命令），二是内容（写什么）
    for key in ("command", "file_path", "path", "url", "pattern"):
        val = ti.get(key)
        if isinstance(val, str) and val.strip():
            out += ["", f"**{key}**", "", f"```\n{clip(val, detail_max)}\n```"]
            break
    for key in ("content", "new_string", "prompt", "description"):
        val = ti.get(key)
        if isinstance(val, str) and val.strip():
            label = {"new_string": "改动内容", "content": "写入内容",
                     "prompt": "任务描述", "description": "说明"}.get(key, key)
            out += ["", f"**{label}**", "", f"```\n{clip(val, detail_max)}\n```"]
            break
    if out:
        return out
    try:
        dumped = json.dumps(ti, ensure_ascii=False, indent=2)
    except Exception:
        dumped = str(ti)
    if dumped.strip() in ("{}", "null"):
        return []
    return ["", f"```\n{clip(dumped, detail_max)}\n```"]


def build_permission_markdown(payload: dict, budget: int = BUDGET_MAX) -> tuple:
    """PermissionRequest：要么是 Claude 提问，要么是等你批准某个操作。"""
    limits = make_limits(budget)
    tool = (payload.get("tool_name") or "unknown").strip()
    tool_input = payload.get("tool_input") or {}
    cwd = payload.get("cwd") or ""
    project = project_label(cwd)
    session = (payload.get("session_id") or "")[:8]
    is_question = tool == "AskUserQuestion"

    head = "等你回答" if is_question else "等你批准"
    title = clip(f"🙋 Claude Code · {head} · {project}", TITLE_MAX)

    lines = [
        f"### {title}",
        "",
        f"- **项目**：`{cwd}`",
        f"- **时间**：{time.strftime('%Y-%m-%d %H:%M:%S')}",
    ]
    if session:
        lines.append(f"- **会话**：`{session}`")
    if not is_question:
        lines.append(f"- **操作**：`{tool}`")

    if is_question:
        detail = render_questions(tool_input, limits["detail"])
    else:
        detail = render_tool_detail(tool, tool_input, limits["detail"])
    lines += detail

    text = "\n".join(lines)
    return title, ensure_keywords(text)


def build_markdown(event: str, payload: dict, question: str, answer: str,
                   asked_at: float = 0.0, budget: int = BUDGET_MAX) -> tuple:
    limits = make_limits(budget)
    emoji = EMOJI.get(event, "🔔")
    cwd = payload.get("cwd") or ""
    project = project_label(cwd)
    session = (payload.get("session_id") or "")[:8]
    now = time.time()
    # 两种事件的文案都同时包含 "Claude Code" 与 "任务完成"，
    # 机器人白名单配其中任一都能命中。
    state_text = "任务完成失败" if event == "StopFailure" else "任务完成"
    title = clip(f"{emoji} Claude Code · {state_text} · {project}", TITLE_MAX)

    lines = [
        f"### {title}",
        "",
        f"- **项目**：`{cwd}`",
        f"- **时间**：{time.strftime('%Y-%m-%d %H:%M:%S')}",
    ]
    elapsed = format_duration(now - asked_at) if asked_at else ""
    if elapsed:
        lines.append(f"- **耗时**：{elapsed}")
    if session:
        lines.append(f"- **会话**：`{session}`")
    if question:
        lines += ["", "**你的问题**", "", clip(normalize(question), limits["question"])]
    if answer:
        lines += ["", "**输出结果**", "", clip(normalize(answer), limits["answer"])]
    if not question and not answer:
        lines += ["", "_本轮没有捕获到文本内容。_"]
    text = "\n".join(lines)
    return title, ensure_keywords(text)


def body_bytes(title: str, text: str) -> int:
    return len(json.dumps(
        {"msgtype": "markdown", "markdown": {"title": title, "text": text}},
        ensure_ascii=False,
    ).encode("utf-8"))


def post(url: str, title: str, text: str) -> dict:
    """发一次请求，返回钉钉的 JSON 响应（失败返回 {}）。"""
    body = json.dumps(
        {"msgtype": "markdown", "markdown": {"title": title, "text": text}},
        ensure_ascii=False,
    )
    cmd = [
        "curl", "-sS", "--noproxy", "*",
        "-m", "6",
        "-H", "Content-Type: application/json; charset=utf-8",
        "--data-binary", "@-",
        url,
    ]
    try:
        res = subprocess.run(
            cmd, input=body.encode("utf-8"), capture_output=True, timeout=10
        )
        out = res.stdout.decode("utf-8", errors="ignore").strip()
        log(f"send rc={res.returncode} resp={out[:300] or '(空)'} bytes={len(body.encode())}")
        try:
            return json.loads(out) if out.startswith("{") else {}
        except Exception:
            return {}
    except Exception as e:
        log(f"send error: {e}")
        return {}


def send_with_fallback(url: str, render) -> None:
    """二分搜索最大的、请求体仍在字节上限内的预算，再发出。

    render(budget) 返回 (title, text)。字节数随预算是单调的，
    所以可以二分；这样中文、ASCII 混合都不用猜系数。
    """
    lo, hi = BUDGET_MIN, BUDGET_MAX
    best = render(lo)
    while lo <= hi:
        mid = (lo + hi) // 2
        title, text = render(mid)
        if body_bytes(title, text) <= BYTE_CAP:
            best = (title, text)
            lo = mid + 1
        else:
            hi = mid - 1

    title, text = best
    resp = post(url, title, text)
    if resp.get("errcode") != ERR_BODY_TOO_LARGE:
        return
    # 本地估算过了但服务端仍拒（中文边界比字节数更严），砍半重试一次
    title, text = render(max(BUDGET_MIN, hi // 2))
    log("body too large, retry with half budget")
    post(url, title, text)


def main() -> None:
    event = sys.argv[1] if len(sys.argv) > 1 else "Stop"
    payload = read_stdin_json()
    if os.environ.get("DINGTALK_NOTIFY_DISABLED") == "1":
        return

    url = load_webhook()
    if not url:
        log("skip: webhook 未配置")
        return

    if event == "PermissionRequest":
        tool = payload.get("tool_name") or ""
        if not tool:
            log("skip: PermissionRequest 缺少 tool_name")
            return
        allowed = EVENT_TOOLS.get(event)
        if allowed and tool not in allowed:
            return
        if already_sent(fingerprint(event, payload)):
            log(f"dedup skip: {tool}")
            return
        send_with_fallback(url, lambda b: build_permission_markdown(payload, b))
        return

    payload_answer = (payload.get("last_assistant_message") or "").strip()
    question, answer, asked_at = scan_transcript(
        resolve_transcript(payload),
        need_answer=not payload_answer,
        prompt_id=(payload.get("prompt_id") or ""),
    )
    if payload_answer:
        answer = payload_answer
    log(f"answer source={'payload' if payload_answer else 'transcript'}")
    send_with_fallback(
        url, lambda b: build_markdown(event, payload, question, answer, asked_at, b)
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"fatal: {e}")
    sys.exit(0)
