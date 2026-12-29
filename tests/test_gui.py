"""Tests for the local browser front end's command builder and event server."""

from __future__ import annotations

import http.client
import io
import json
import os
import re
import signal
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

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

    def test_hostile_types_are_rejected(self):
        base = {"input": "/tmp/in", "output": "/tmp/out"}
        for extra in (
            {"profile": ["balanced"]}, {"profile": None},
            {"audio_mode": ["copy"]}, {"opus_bitrate": 160},
            {"input": "/tmp/in\x00evil"}, {"output": "/tmp/out\n"},
            {"crf": True}, {"verify": "yes"}, {"unknown": 1},
        ):
            with self.subTest(extra=extra), self.assertRaises(gui.BadConfig):
                gui.build_command({**base, **extra})
        with self.assertRaises(gui.BadConfig):
            gui.build_command(["not", "a", "dict"])

    def test_relative_paths_resolve_against_launch_dir(self):
        with tempfile.TemporaryDirectory(prefix="opt-gui-") as td:
            base = Path(td)
            cmd = gui.build_command(
                {"input": "in", "output": "out"}, base_dir=base,
            )
            self.assertEqual(cmd[cmd.index("--input") + 1], str(base / "in"))
            self.assertEqual(cmd[cmd.index("--output") + 1], str(base / "out"))

    def test_edge_spaces_preserved_when_path_exists(self):
        with tempfile.TemporaryDirectory(prefix="opt-gui-") as td:
            base = Path(td)
            (base / " in ").mkdir()
            cmd = gui.build_command(
                {"input": " in ", "output": " out "}, base_dir=base,
            )
            self.assertEqual(cmd[cmd.index("--input") + 1], str(base / " in "))
            # Non-existent output: edge spaces are a typing accident.
            self.assertEqual(cmd[cmd.index("--output") + 1], str(base / "out"))

    def test_port_validation(self):
        for bad in (-1, 65536, 99999, "8765", True, None):
            with self.subTest(bad=bad), self.assertRaises(gui.BadConfig):
                gui.validate_port(bad)
        self.assertEqual(gui.validate_port(0), 0)
        self.assertEqual(gui.validate_port(8765), 8765)

    def test_bad_values_are_rejected(self):
        base = {"input": "/tmp/in", "output": "/tmp/out"}
        for extra in (
            {"crf": 64}, {"photo_quality": 101}, {"preset": 14},
            {"audio_mode": "flac"}, {"opus_bitrate": "fast"},
            {"input": "/tmp/out"},
        ):
            with self.subTest(extra=extra), self.assertRaises(gui.BadConfig):
                gui.build_command({**base, **extra})

    def test_cli_rejected_combinations_are_rejected_by_gui(self):
        # R-G1: these used to reach the CLI, die in argparse (exit 2)
        # and be shown as "completed with warnings".
        base = {"input": "/tmp/in", "output": "/tmp/out"}
        for extra in (
            {"jobs": 1, "video_jobs": 16},
            {"jobs": 2, "video_jobs": 3},
            {"dry_run": True, "resume": True},
        ):
            with self.subTest(extra=extra), self.assertRaises(gui.BadConfig):
                gui.build_command({**base, **extra})
        cmd = gui.build_command({**base, "jobs": 4, "video_jobs": 4})
        self.assertIn("--video-jobs", cmd)

    def test_report_path_is_unique_per_run(self):
        # R-S4: a second GUI run must not need --overwrite for the CSV.
        base = {"input": "/tmp/in", "output": "/tmp/out"}
        first = gui.build_command(base)
        second = gui.build_command(base)
        report1 = first[first.index("--report") + 1]
        report2 = second[second.index("--report") + 1]
        self.assertNotEqual(report1, report2)
        for report in (report1, report2):
            self.assertTrue(report.startswith("/tmp/out_report-"), report)
            self.assertTrue(report.endswith(".csv"), report)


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

    def _raw(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        result = (response.status, dict(response.getheaders()), data)
        connection.close()
        return result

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

    def test_relative_paths_use_gui_launch_dir(self):
        with tempfile.TemporaryDirectory(prefix="opt-gui-") as td:
            root = Path(td)
            (root / "in").mkdir()
            (root / "in" / "a.json").write_text("{}")
            server = gui.make_server(0, self.token, base_dir=root)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                connection = http.client.HTTPConnection(
                    "127.0.0.1", server.server_port, timeout=10,
                )
                connection.request(
                    "POST", "/api/start",
                    body=json.dumps({
                        "input": "in", "output": "out", "dry_run": True,
                    }),
                    headers={
                        "X-GUI-Token": self.token,
                        "Content-Type": "application/json",
                    },
                )
                response = connection.getresponse()
                self.assertEqual(response.status, 200, response.read())
                connection.close()
                deadline = time.monotonic() + 10
                events = []
                while time.monotonic() < deadline:
                    connection = http.client.HTTPConnection(
                        "127.0.0.1", server.server_port, timeout=10,
                    )
                    connection.request(
                        "GET", "/api/status?since=0",
                        headers={"X-GUI-Token": self.token},
                    )
                    response = connection.getresponse()
                    events = json.loads(response.read())["events"]
                    connection.close()
                    if any(e.get("event") == "exit" for e in events):
                        break
                    time.sleep(0.1)
                self.assertTrue(
                    any(e.get("event") == "plan" for e in events), events,
                )
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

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


class SecurityServerTests(unittest.TestCase):
    setUp = ServerTests.setUp
    tearDown = ServerTests.tearDown
    _request = ServerTests._request
    _raw = ServerTests._raw

    def test_api_rejects_query_token_and_cookie(self):
        status, _, _ = self._raw("GET", f"/api/status?token={self.token}")
        self.assertEqual(status, 403)
        status, _, _ = self._raw(
            "POST", f"/api/stop?token={self.token}", body="{}",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 403)
        status, _, _ = self._raw(
            "GET", "/api/status",
            headers={"Cookie": f"gui_token={self.token}"},
        )
        self.assertEqual(status, 403)

    def test_bootstrap_cookie_unlocks_page_and_statics_only(self):
        status, headers, _ = self._raw("GET", f"/?token={self.token}")
        self.assertEqual(status, 200)
        cookie = headers.get("Set-Cookie", "")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        pair = cookie.split(";")[0]
        status, _, _ = self._raw("GET", "/static/app.js")
        self.assertEqual(status, 403)
        status, headers, data = self._raw(
            "GET", "/static/app.js", headers={"Cookie": pair},
        )
        self.assertEqual(status, 200)
        self.assertTrue(data)
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn("Content-Security-Policy", headers)
        status, _, _ = self._raw("GET", "/", headers={"Cookie": pair})
        self.assertEqual(status, 200)

    def test_host_and_origin_are_validated(self):
        auth = {"X-GUI-Token": self.token}
        status, _, _ = self._raw(
            "GET", "/api/status", headers={**auth, "Host": "evil.example"},
        )
        self.assertEqual(status, 403)
        status, _, _ = self._raw(
            "GET", "/api/status",
            headers={**auth, "Origin": "https://evil.example"},
        )
        self.assertEqual(status, 403)
        status, _, _ = self._raw(
            "GET", "/api/status",
            headers={**auth, "Origin": f"http://127.0.0.1:{self.port}"},
        )
        self.assertEqual(status, 200)

    def test_start_requires_json_content_type(self):
        status, _, data = self._raw(
            "POST", "/api/start", body="{}",
            headers={"X-GUI-Token": self.token, "Content-Type": "text/plain"},
        )
        self.assertEqual(status, 415)
        self.assertIn("error", json.loads(data))

    def test_malformed_payload_is_json_error_without_traceback(self):
        status, body = self._request("POST", "/api/start", {
            "input": "/tmp/in", "output": "/tmp/out",
            "profile": ["balanced"],
        })
        self.assertEqual(status, 400)
        self.assertNotIn("Traceback", json.dumps(body))
        # The server is not stuck in running=True afterwards.
        status, body = self._request("GET", "/api/status?since=0")
        self.assertEqual(status, 200)
        self.assertFalse(body["running"])

    def test_since_is_validated(self):
        for query in ("since=-1", "since=abc", "since=1&since=2"):
            status, _, _ = self._raw(
                "GET", f"/api/status?{query}",
                headers={"X-GUI-Token": self.token},
            )
            self.assertEqual(status, 400, query)

    def test_unknown_method_is_json_405_with_generic_server(self):
        status, headers, data = self._raw(
            "PUT", "/api/start", headers={"X-GUI-Token": self.token},
        )
        self.assertEqual(status, 405)
        self.assertIn("error", json.loads(data))
        self.assertEqual(headers.get("Server"), "ArchiveOptimizerGUI")


class RunStateTests(unittest.TestCase):
    def test_ring_buffer_reports_omitted_events(self):
        state = gui.RunState(max_events=3)
        for index in range(5):
            state.add({"event": "log", "message": str(index)})
        snap = state.snapshot(0)
        self.assertEqual(snap["next"], 5)
        self.assertEqual(snap["total"], 5)
        self.assertEqual(snap["events"][0], {"event": "omitted", "count": 2})
        self.assertEqual(
            [e["message"] for e in snap["events"][1:]], ["2", "3", "4"],
        )
        snap = state.snapshot(4)
        self.assertEqual([e["message"] for e in snap["events"]], ["4"])
        for bad in (-1, "1", 1.5, True, None):
            with self.subTest(bad=bad), self.assertRaises(gui.BadConfig):
                state.snapshot(bad)

    def test_pump_caps_long_lines(self):
        state = gui.RunState(max_events=10)
        state._pump(io.StringIO("x" * 200000 + "\nshort\n"), "err")
        snap = state.snapshot(0)
        self.assertEqual(len(snap["events"]), 2)
        self.assertLessEqual(
            len(snap["events"][0]["message"]), gui.MAX_EVENT_STRING + 32,
        )
        self.assertIn("troncato", snap["events"][0]["message"])
        self.assertEqual(snap["events"][1]["message"], "short")

    def test_failed_start_resets_running(self):
        state = gui.RunState()
        with mock.patch.object(
            gui.subprocess, "Popen", side_effect=ValueError("null byte"),
        ):
            with self.assertRaises(gui.BadConfig):
                state.start({"input": "/tmp/in", "output": "/tmp/out"})
        self.assertFalse(state.running)
        self.assertIsNone(state.process)

    def test_stop_escalates_and_is_idempotent(self):
        signals = []

        class FakeProcess:
            pid = 424242

            def poll(self):
                return -9 if signal.SIGKILL in signals else None

            def send_signal(self, sig):
                signals.append(sig)

        state = gui.RunState(stop_timeouts=(0.01, 0.01, 0.01))
        state.running = True
        state.process = FakeProcess()
        state.process_pgid = FakeProcess.pid
        with mock.patch.object(
            gui.os, "killpg", side_effect=lambda pgid, sig: signals.append(sig),
        ):
            state.stop()
            state.stop()  # idempotent while stopping
            state._stop_thread.join(timeout=5)
            state.stop()  # still stopping until supervise resets
        self.assertEqual(
            signals, [signal.SIGINT, signal.SIGTERM, signal.SIGKILL],
        )

    def test_stop_force_skips_grace_period(self):
        signals = []

        class FakeProcess:
            pid = 424243

            def poll(self):
                return -15 if signal.SIGTERM in signals else None

            def send_signal(self, sig):
                signals.append(sig)

        state = gui.RunState(stop_timeouts=(30.0, 0.01, 0.01))
        state.running = True
        state.process = FakeProcess()
        state.process_pgid = FakeProcess.pid
        with mock.patch.object(
            gui.os, "killpg", side_effect=lambda pgid, sig: signals.append(sig),
        ):
            state.stop()
            deadline = time.monotonic() + 5
            while not signals and time.monotonic() < deadline:
                time.sleep(0.005)
            state.stop(force=True)
            state._stop_thread.join(timeout=5)
        self.assertFalse(state._stop_thread.is_alive())
        self.assertEqual(signals, [signal.SIGINT, signal.SIGTERM])

    def test_stop_without_run_is_conflict(self):
        state = gui.RunState()
        with self.assertRaises(gui.BadConfig) as caught:
            state.stop()
        self.assertEqual(caught.exception.status, 409)


class StaticGuiTests(unittest.TestCase):
    """Theme/language/custom-preset contract of the static GUI files."""

    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[1]
        cls.html = (root / "gui" / "index.html").read_text(encoding="utf-8")
        cls.css = (root / "gui" / "style.css").read_text(encoding="utf-8")
        cls.js = (root / "gui" / "app.js").read_text(encoding="utf-8")

    def test_graphite_teal_palette_no_orange(self):
        self.assertIn("#181b1f", self.css)
        self.assertIn("#2dd4bf", self.css)
        self.assertNotIn("#e4572e", self.css)
        self.assertNotIn("#b93a17", self.css)

    def test_theme_and_language_settings(self):
        for marker in ('id="settingsBox"', 'id="langSelect"', 'id="themeSelect"',
                       'name="langPref"', 'name="themePref"',
                       'value="it"', 'value="en"', 'value="fr"',
                       'value="light"', 'value="dark"', 'value="system"'):
            self.assertIn(marker, self.html)
        # Custom segmented pills, not native selects.
        self.assertNotIn("<select id=\"langSelect\"", self.html)
        self.assertNotIn("<select id=\"themeSelect\"", self.html)
        self.assertIn("seg-pill", self.html)
        self.assertIn(".seg-option input:checked+.seg-pill", self.css)
        self.assertIn(".seg-option input:focus-visible+.seg-pill", self.css)
        self.assertIn("archivio-lang", self.js)
        self.assertIn("archivio-theme", self.js)
        # Theme mechanism: explicit light and dark rules plus system media.
        self.assertIn(':root[data-theme="light"]', self.css)
        self.assertIn(':root[data-theme="dark"]', self.css)
        self.assertIn(':root[data-theme="system"]', self.css)
        self.assertIn("prefers-color-scheme:light", self.css)
        self.assertIn("document.documentElement.dataset.theme", self.js)
        self.assertIn("dataset.resolvedTheme", self.js)
        # Language system option resolves from navigator, English fallback.
        self.assertIn("resolveLanguage", self.js)
        self.assertIn("nav.languages", self.js)
        self.assertIn('return "en"', self.js)
        self.assertIn('"languagechange"', self.js)
        self.assertIn('currentLangPref = "system"', self.js)

    def test_every_i18n_key_exists_in_all_languages(self):
        keys = set(re.findall(r'data-i18n(?:-html)?="([^"]+)"', self.html))
        keys |= {pair.split(":")[1] for value in
                 re.findall(r'data-i18n-attr="([^"]+)"', self.html)
                 for pair in value.split(";")}
        self.assertGreater(len(keys), 50)
        for lang in ("it", "en", "fr"):
            block = re.search(rf"^  {lang}: \{{(.*?)^  \}},", self.js,
                              re.M | re.S)
            self.assertIsNotNone(block, lang)
            defined = set(re.findall(r"(?:^|,)\s*(\w+):", block.group(1), re.M))
            self.assertEqual(keys - defined, set(), f"{lang} missing keys")
            # Dictionaries stay in lockstep with each other too.
            if lang == "it":
                italian = defined
            else:
                self.assertEqual(defined, italian, f"{lang} keys differ")

    def test_settings_is_gear_icon_only(self):
        summary = re.search(
            r'<summary class="settings-gear".*?</summary>', self.html, re.S)
        self.assertIsNotNone(summary)
        self.assertIn("<svg", summary.group(0))
        self.assertNotIn("Impostazioni</span>", summary.group(0))
        self.assertIn('aria-label="Impostazioni"', summary.group(0))
        self.assertIn(".settings>summary.settings-gear", self.css)
        self.assertIn('event.key === "Escape"', self.js)

    def test_github_buttons_follow_theme(self):
        for selector in (".github-link:hover", ".info-link:hover",
                         ".info-link:focus-visible"):
            self.assertIn(selector, self.css)
        self.assertNotIn("background:var(--ink);color:var(--panel-text)",
                         self.css)

    def test_custom_preset_unchecks_every_card(self):
        self.assertIn('presetsGroup.dataset.state = matched ? "preset" : "custom"',
                      self.js)
        self.assertIn("radio.checked = radio.value === matched", self.js)
        self.assertIn('.presets[data-state="custom"]', self.css)
        # Moving either slider syncs immediately, on the input event.
        self.assertIn('photoQuality.addEventListener("input"', self.js)
        self.assertIn('videoCrf.addEventListener("input"', self.js)
        self.assertIn("syncPresetState(); });", self.js)

    def test_settings_stability_and_hot_path_caching(self):
        # Gear icon is exactly centred; no backdrop-filter repaint cost.
        self.assertIn("place-items:center", self.css)
        self.assertIn(".settings>summary.settings-gear svg{display:block",
                      self.css)
        self.assertNotIn("backdrop-filter", self.css)
        # Progress animates on the compositor, not via width layout.
        self.assertIn("transform:scaleX(0)", self.css)
        self.assertIn("barFill.style.transform", self.js)
        self.assertNotIn("barFill.style.width", self.js)
        # Static DOM cached once; hot paths do not rescan the document.
        for token in ("i18nTextNodes", "langRadios", "themeRadios",
                      "profileRadios", "formControls", "darkSchemeQuery"):
            self.assertIn(token, self.js)
        self.assertEqual(self.js.count("querySelectorAll"), 7)
        # Missing matchMedia / settings failure cannot block the form.
        self.assertIn('typeof window.matchMedia === "function"', self.js)
        self.assertIn("try { applyTheme(currentTheme); }", self.js)
        self.assertIn("try { applyLanguage(currentLangPref); }", self.js)
        # Slider input writes preset DOM only on state change.
        self.assertIn("if (matched === lastMatchedPreset) return;", self.js)


if __name__ == "__main__":
    unittest.main()
