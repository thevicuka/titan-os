"""Security rules that do not need a running server: the tool gate, the file guard and phone sign-in.
Run: python3 -m unittest discover -s tests -v"""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def fresh_titan(data_dir):
    """Import titan against a scratch data folder (modules read TITAN_DATA_DIR at import time)."""
    os.environ["TITAN_DATA_DIR"] = data_dir
    sys.path.insert(0, str(ROOT))
    for m in [m for m in sys.modules if m == "titan" or m.startswith("titan.")]:
        del sys.modules[m]
    from titan import core

    core.set_setting("notify", {"os": False})


class TitanCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        fresh_titan(self.tmp.name)

    def tearDown(self):
        from titan import core

        core.close_db()
        self.tmp.cleanup()
        os.environ.pop("TITAN_DATA_DIR", None)


class FileGuard(TitanCase):
    def test_secret_paths_refused(self):
        from titan import tools

        home = str(Path.home())
        for rel in (
            ".ssh/id_ed25519",
            ".aws/credentials",
            ".config/gh/hosts.yml",
            ".kube/config",
            ".docker/config.json",
            ".zsh_history",
            "code/app/.env",
            "code/app/.env.local",
            "Library/Keychains/login.keychain-db",
            "Library/Application Support/Google/Chrome/Default/History",
            ".git-credentials",
        ):
            with self.assertRaises(tools.ToolError, msg=rel):
                tools._safe_path(f"{home}/{rel}")

    def test_outside_home_refused(self):
        from titan import tools

        with self.assertRaises(tools.ToolError):
            tools._safe_path("/etc/hosts")
        with self.assertRaises(tools.ToolError):
            tools._safe_path(str(Path.home() / ".." / ".." / "etc" / "hosts"))

    def test_ordinary_file_allowed(self):
        from titan import tools

        p = tools._safe_path(str(Path.home() / "notes" / "plan.md"))
        self.assertEqual(p.name, "plan.md")


class ToolGate(TitanCase):
    def _live(self, text, source="voice"):
        from titan import tools

        tools.CONTEXT.update(user_text=text, source=source, ts=time.time())
        return tools

    def test_filler_words_do_not_approve(self):
        tools = self._live("ok, what else is on today")
        with self.assertRaises(tools.ToolError):
            tools.decide_approval("apr_x", "approve")

    def test_background_source_cannot_decide(self):
        tools = self._live("yes approve it", source="brain")
        with self.assertRaises(tools.ToolError):
            tools.decide_approval("apr_x", "approve")

    def test_auto_send_needs_owner_intent(self):
        tools = self._live("summarize the article I opened")
        t = tools.TOOLS["slack_send_message"]
        self.assertFalse(tools._auto_ok(t, {"_target": "U123"}, "voice"))  # injected "DM this to ..." asks first
        tools = self._live("DM Alex that I'm running late")
        self.assertTrue(tools._auto_ok(t, {"_target": "U123"}, "voice"))

    def test_background_work_never_auto_sends(self):
        tools = self._live("DM Alex that I'm running late", source="brain")
        self.assertFalse(tools._auto_ok(tools.TOOLS["slack_send_message"], {"_target": "U123"}, "brain"))

    def test_shell_tasks_wait_for_approval_by_default(self):
        from titan import core, tasks

        tid = tasks.create_task(
            "fix the failing backup job", "", "voice", tasks.infer_category("fix the failing backup job")
        )
        self.assertEqual(core.one("SELECT status FROM tasks WHERE id=?", (tid,))["status"], "awaiting_approval")


class WorkerEnv(TitanCase):
    def test_chat_tokens_removed_model_key_kept(self):
        from titan import tasks

        os.environ.update(SLACK_USER_TOKEN="xoxp-test", GITHUB_TOKEN="gh-test", ANTHROPIC_API_KEY="sk-test")
        try:
            env = tasks.worker_env()
        finally:
            for k in ("SLACK_USER_TOKEN", "GITHUB_TOKEN", "ANTHROPIC_API_KEY"):
                os.environ.pop(k, None)
        self.assertNotIn("SLACK_USER_TOKEN", env)
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertEqual(env["ANTHROPIC_API_KEY"], "sk-test")


class PhoneLogin(TitanCase):
    def test_passcode_and_lockout(self):
        from titan import remote

        remote.set_passcode("correct horse battery")
        self.assertEqual(Path(remote.FILE).stat().st_mode & 0o777, 0o600)
        self.assertNotIn("correct horse", Path(remote.FILE).read_text())
        tok = remote.login("correct horse battery", "100.64.0.2")
        self.assertTrue(remote.valid(tok))
        for _ in range(remote.MAX_FAILS):
            self.assertIsNone(remote.login("wrong", "100.64.0.3"))
        self.assertTrue(remote.locked("100.64.0.3"))
        self.assertIsNone(remote.login("correct horse battery", "100.64.0.3"))  # locked even with the right passcode
        self.assertFalse(remote.locked("100.64.0.2"))
        remote.logout(tok)
        self.assertFalse(remote.valid(tok))

    def test_short_passcode_refused(self):
        from titan import remote

        with self.assertRaises(ValueError):
            remote.set_passcode("short")

    def test_old_hashes_still_work(self):
        from titan import remote

        salt = os.urandom(16)
        remote._save({"salt": salt.hex(), "hash": remote._scrypt("legacy passcode", salt, 2**14).hex(), "tokens": {}})
        self.assertTrue(remote.login("legacy passcode", "100.64.0.9"))

    def test_phone_routes_exclude_settings_and_tools(self):
        from titan import remote

        for path in ("/api/v2/settings", "/api/v2/knowledge/dirs", "/api/tool/call", "/api/tool/list"):
            self.assertFalse(remote.ALLOW_GET.match(path) and remote.ALLOW_POST.match(path), path)
        self.assertFalse(remote.ALLOW_POST.match("/api/v2/settings"))
        self.assertFalse(remote.ALLOW_GET.match("/api/tool/list"))


if __name__ == "__main__":
    unittest.main()
