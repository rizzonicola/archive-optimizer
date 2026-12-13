"""Tests for the local browser front end's command builder and event server."""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gui
from optimizer.tuning import recommended_jobs


class CommandTests(unittest.TestCase):
    def test_balanced_defaults(self):
        cmd = gui.build_command({
            "input": "/tmp/in", "output": "/tmp/out", "profile": "balanced",
        })
        self.assertIn("--photo-quality", cmd)
        self.assertEqual(cmd[cmd.index("--photo-quality") + 1], "88")
        self.assertEqual(cmd[cmd.index("--crf") + 1], "28")
        self.assertIn("--no-keep-metadata", cmd)
        self.assertIn("--json-events", cmd)

    def test_archive_keeps_metadata(self):
        cmd = gui.build_command({
            "input": "/tmp/in", "output": "/tmp/out", "profile": "archive",
        })
        self.assertEqual(cmd[cmd.index("--photo-quality") + 1], "100")
        self.assertIn("--keep-metadata", cmd)

    def test_lossless_requires_metadata(self):
        with self.assertRaises(gui.BadConfig):
            gui.build_command({
                "input": "/tmp/in", "output": "/tmp/out",
                "profile": "balanced", "photo_quality": 100,
                "keep_metadata": False,
            })

    def test_jobs_default_is_recommended(self):
        cmd = gui.build_command({"input": "/tmp/in", "output": "/tmp/out"})
        self.assertEqual(
            cmd[cmd.index("--jobs") + 1], str(recommended_jobs()),
        )

    def test_bad_values_are_rejected(self):
        base = {"input": "/tmp/in", "output": "/tmp/out"}
        for extra in (
            {"crf": 64}, {"photo_quality": 101}, {"preset": 14},
            {"audio_mode": "flac"}, {"opus_bitrate": "fast"},
            {"input": "/tmp/out"},
        ):
            with self.subTest(extra=extra), self.assertRaises(gui.BadConfig):
                gui.build_command({**base, **extra})


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.token = "test-token"
        self.server = gui.make_server(0, self.token)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _request(self, method: str, path: str, payload: dict | None = None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"X-GUI-Token": self.token}
        body = None
        if payload is not None:
            body = json.dumps(payload)
            headers["Content-Type"] = "application/json"
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, json.loads(data)

    def test_status_requires_token(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        connection.request("GET", "/api/status")
        response = connection.getresponse()
        response.read()
        connection.close()
        self.assertEqual(response.status, 403)

    def test_config_exposes_recommended_jobs(self):
        status, body = self._request("GET", "/api/config")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["defaults"]["jobs"], recommended_jobs())
        self.assertEqual(body["recommended"]["jobs"], recommended_jobs())
        self.assertGreaterEqual(body["cpu_count"], 1)

    def test_dry_run_streams_plan_and_exit(self):
        with tempfile.TemporaryDirectory(prefix="opt-gui-") as td:
            root = Path(td)
            source = root / "in"
            source.mkdir()
            (source / "a.json").write_text("{}")
            output = root / "out"
            status, body = self._request("POST", "/api/start", {
                "input": str(source), "output": str(output),
                "profile": "balanced", "dry_run": True,
            })
            self.assertEqual(status, 200, body)
            events = []
            for _ in range(120):
                status, body = self._request("GET", "/api/status?since=0")
                self.assertEqual(status, 200, body)
                events = body["events"]
                if any(event.get("event") == "exit" for event in events):
                    break
                time.sleep(0.1)
            self.assertTrue(any(event.get("event") == "plan" for event in events), events)
            plan = next(event for event in events if event.get("event") == "plan")
            self.assertEqual(plan["selected"], 1)
            exit_event = next(event for event in events if event.get("event") == "exit")
            self.assertEqual(exit_event["code"], 0)
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
