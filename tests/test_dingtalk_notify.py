import importlib.machinery
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOADER = importlib.machinery.SourceFileLoader("dingtalk_notify", str(ROOT / "dingtalk-notify.py"))
SPEC = importlib.util.spec_from_loader("dingtalk_notify", LOADER)
notify = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(notify)


class CleanupTest(unittest.TestCase):
    def test_strips_system_reminder(self):
        self.assertEqual(
            notify.strip_injected("<system-reminder>x</system-reminder>hello"),
            "hello",
        )

    def test_extracts_mid_turn_user_message(self):
        text = (
            "The user sent a new message while you were working: 先别部署\n"
            "This is how Claude Code surfaces messages the user sends mid-turn"
        )
        self.assertEqual(notify.strip_injected(text), "先别部署")

    def test_restores_slash_command(self):
        text = (
            "<command-name>/compact</command-name>"
            "<command-args>focus</command-args>"
        )
        self.assertEqual(notify.strip_injected(text), "/compact focus")

    def test_noise_prefixes(self):
        self.assertTrue(notify.is_noise("Base directory for this skill: /tmp/x"))
        self.assertFalse(notify.is_noise("真正的问题"))

    def test_skill_fallback_command(self):
        text = "Base directory for this skill: /tmp/skills/demo\nARGUMENTS: 参数"
        self.assertEqual(notify.skill_command(text), "/demo 参数")

    def test_message_text_skips_thinking_and_tools(self):
        content = [
            {"type": "thinking", "thinking": "hidden"},
            {"type": "tool_use", "name": "Bash"},
            {"type": "text", "text": "hello"},
        ]
        self.assertEqual(notify.message_text(content), "hello")


class FormatTest(unittest.TestCase):
    def test_duration(self):
        self.assertEqual(notify.format_duration(156), "2 分 36 秒")
        self.assertEqual(notify.format_duration(3661), "1 小时 1 分")

    def test_keywords_are_always_present(self):
        text = notify.ensure_keywords("普通消息")
        self.assertIn("Claude Code", text)
        self.assertIn("完成", text)
        already = "Claude Code 完成"
        self.assertEqual(notify.ensure_keywords(already), already)

    def test_question_render(self):
        payload = {
            "cwd": "/tmp/demo-project",
            "session_id": "session-12345678",
            "tool_name": "AskUserQuestion",
            "tool_input": {"questions": [{
                "header": "环境",
                "question": "部署到哪个环境？",
                "options": [
                    {"label": "测试", "description": "先跑测试环境"},
                    {"label": "生产", "description": "直接上生产"},
                ],
            }]},
        }
        title, text = notify.build_permission_markdown(payload, 20000)
        self.assertIn("等你回答", title)
        self.assertIn("部署到哪个环境", text)
        self.assertIn("测试", text)

    def test_completion_render(self):
        payload = {"cwd": "/tmp/demo-project", "session_id": "session-12345678"}
        title, text = notify.build_markdown("Stop", payload, "问题", "回答", 0, 20000)
        self.assertIn("任务完成", title)
        self.assertIn("问题", text)
        self.assertIn("回答", text)


class DedupTest(unittest.TestCase):
    def test_fingerprint_is_stable_and_prompt_sensitive(self):
        payload = {"session_id": "s", "prompt_id": "p1", "tool_name": "Bash", "tool_input": {"command": "ls"}}
        first = notify.fingerprint("PermissionRequest", payload)
        self.assertEqual(first, notify.fingerprint("PermissionRequest", payload))
        changed = dict(payload, prompt_id="p2")
        self.assertNotEqual(first, notify.fingerprint("PermissionRequest", changed))


if __name__ == "__main__":
    unittest.main()
