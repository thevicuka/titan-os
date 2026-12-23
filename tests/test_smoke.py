"""Smoke tests: the server starts on a scratch data folder and every page and console route answers.
Run: python3 -m unittest discover -s tests -v"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class ServerSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        t = Path(cls.tmp.name)
        cls.port = free_port()
        cls.env = dict(
            os.environ,
            TITAN_DATA_DIR=str(t / "data"),
            TITAN_BRIEFS_DIR=str(t / "briefs"),
            TITAN_LOG_DIR=str(t / "logs"),
            TITAN_PORT=str(cls.port),
            TITAN_OWNER_NAME="Sam",
            TITAN_BRAIN="local",
            TITAN_VOICE="Samantha",
        )
        cls.log = open(t / "server.log", "w")
        cls.proc = subprocess.Popen(
            [sys.executable, "server.py"], cwd=ROOT, env=cls.env, stdout=cls.log, stderr=subprocess.STDOUT
        )
        for _ in range(60):
            try:
                cls.get("/api/mode")
                break
            except Exception:
                time.sleep(0.25)
        else:
            cls.proc.kill()
            raise RuntimeError("server did not start: " + (t / "server.log").read_text())

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait(timeout=10)
        cls.log.close()
        cls.tmp.cleanup()

    @classmethod
    def get(cls, path, headers=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{cls.port}{path}", headers={"Host": "127.0.0.1", **(headers or {})}
        )
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read()

    @classmethod
    def post(cls, path, body, headers=None):
        req = urllib.request.Request(
            f"http://127.0.0.1:{cls.port}{path}",
            data=json.dumps(body).encode(),
            method="POST",
            headers={"Host": "127.0.0.1", "Content-Type": "application/json", **(headers or {})},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def test_pages(self):
        for path in ("/", "/app", "/m", "/brain-graph.js"):
            code, body = self.get(path)
            self.assertEqual(code, 200, path)
            self.assertGreater(len(body), 500, path)

    def test_console_routes(self):
        for route in (
            "overview",
            "agents",
            "workflows",
            "tasks",
            "approvals",
            "settings",
            "intel",
            "opportunities",
            "knowledge",
            "projects",
            "ideas",
            "next",
            "notifications",
            "system",
            "economics",
            "models",
            "integrations",
        ):
            code, body = self.get(f"/api/v2/{route}")
            self.assertEqual(code, 200, route)
            json.loads(body)

    def test_data_goes_to_data_dir(self):
        self.assertTrue((Path(self.env["TITAN_DATA_DIR"]) / "titan.db").exists())
        self.assertTrue((Path(self.env["TITAN_DATA_DIR"]) / "tool.key").exists())

    def test_cross_site_post_refused(self):
        code, _ = self.post("/api/v2/daily", {"title": "x"}, {"Origin": "https://evil.example"})
        self.assertEqual(code, 403)
        code, _ = self.post("/api/v2/daily", {"title": "x"})  # no X-Titan header
        self.assertEqual(code, 403)
        code, body = self.post("/api/v2/daily", {"title": "buy milk"}, {"X-Titan": "1"})
        self.assertEqual(code, 200, body)

    def test_cross_site_post_refused_on_every_route(self):
        # a web page you visit must not be able to drive the brain, the mic or the console
        for path in ("/api/ask", "/api/mute", "/api/standby", "/api/wake", "/api/v2/daily"):
            for hdrs in (
                {"Origin": "https://evil.example"},
                {"Origin": "null"},
                {"Origin": "http://localhost:3000"},
                {"Sec-Fetch-Site": "cross-site"},
            ):
                code, _ = self.post(path, {"text": "hi", "title": "x"}, {"X-Titan": "1", **hdrs})
                self.assertEqual(code, 403, (path, hdrs))

    def test_own_origin_allowed(self):
        code, body = self.post(
            "/api/v2/daily",
            {"title": "same origin"},
            {"X-Titan": "1", "Origin": f"http://127.0.0.1:{self.port}", "Sec-Fetch-Site": "same-origin"},
        )
        self.assertEqual(code, 200, body)

    def test_bad_body_is_400(self):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/v2/daily",
            data=b"not json",
            method="POST",
            headers={"Host": "127.0.0.1", "X-Titan": "1"},
        )
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(cm.exception.code, 400)

    def test_security_headers(self):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/app", headers={"Host": "127.0.0.1"})
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(r.headers["X-Frame-Options"], "DENY")
            self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
            self.assertIn("frame-ancestors 'none'", r.headers["Content-Security-Policy"])

    def test_private_file_modes(self):
        data = Path(self.env["TITAN_DATA_DIR"])
        self.assertEqual(data.stat().st_mode & 0o777, 0o700)
        self.assertEqual((data / "tool.key").stat().st_mode & 0o777, 0o600)
        self.assertEqual((data / "titan.db").stat().st_mode & 0o077, 0)

    def test_foreign_host_refused(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self.get("/api/state", {"Host": "attacker.example"})
        self.assertEqual(cm.exception.code, 403)

    def test_tool_bridge_needs_key(self):
        code, _ = self.post("/api/tool/call", {"name": "titan_overview", "args": {}})
        self.assertEqual(code, 403)
        key = (Path(self.env["TITAN_DATA_DIR"]) / "tool.key").read_text().strip()
        code, body = self.post("/api/tool/call", {"name": "titan_overview", "args": {}}, {"X-Titan-Key": key})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"], body)

    def test_tools_are_depersonalized_and_optional_ones_hidden(self):
        key = (Path(self.env["TITAN_DATA_DIR"]) / "tool.key").read_text().strip()
        _, body = self.get("/api/tool/list", {"X-Titan-Key": key})
        tools = json.loads(body)["tools"]
        names = {t["name"] for t in tools}
        self.assertIn("create_task", names)
        self.assertFalse(any(n.startswith(("board_", "brain_")) for n in names))  # not configured
        text = json.dumps(tools)
        self.assertNotIn("{OWNER}", text)
        self.assertIn("Sam", text)


class ApprovalGate(unittest.TestCase):
    """Approvals can only be decided by the owner principal, and never by whoever asked for them."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["TITAN_DATA_DIR"] = self.tmp.name
        sys.path.insert(0, str(ROOT))
        for m in [m for m in sys.modules if m == "titan" or m.startswith("titan.")]:
            del sys.modules[m]
        from titan import core, tasks

        core.set_setting("notify", {"os": False})  # no desktop notifications from tests
        self.tasks = tasks

    def tearDown(self):
        from titan import core

        core.close_db()
        self.tmp.cleanup()
        os.environ.pop("TITAN_DATA_DIR", None)

    def _request(self, requester="titan"):
        return self.tasks.request_approval(
            None,
            requester,
            "Post to #general",
            "external_communication",
            "test",
            "context",
            "outcome",
            "consequences",
            {"op": "noop"},
        )

    def test_agent_cannot_approve(self):
        aid = self._request()
        r = self.tasks.decide(aid, True, "titan")
        self.assertFalse(r.get("ok"), r)

    def test_owner_can_reject(self):
        aid = self._request()
        r = self.tasks.decide(aid, False, "owner")
        self.assertTrue(r.get("ok"), r)


class Config(unittest.TestCase):
    def test_dotenv_parser(self):
        sys.path.insert(0, str(ROOT))
        from titan import config

        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".env"
            p.write_text(
                '# comment\nTITAN_T1=plain\nTITAN_T2="quoted value"\nexport TITAN_T3=x # trailing\nTITAN_T4=\n'
            )
            os.environ.pop("TITAN_T1", None)
            os.environ["TITAN_T2"] = "from-env"  # the real environment wins
            config._load_dotenv(p)
            self.assertEqual(os.environ["TITAN_T1"], "plain")
            self.assertEqual(os.environ["TITAN_T2"], "from-env")
            self.assertEqual(os.environ["TITAN_T3"], "x")
            self.assertEqual(os.environ["TITAN_T4"], "")


if __name__ == "__main__":
    unittest.main()
