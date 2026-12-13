#!/usr/bin/env python3
"""Local browser interface for the archive optimizer.

Serves a small web app on 127.0.0.1 and streams optimizer events from a child
process. No files leave the machine and no third-party package is required.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from archive_optimizer import PROFILE_DEFAULTS
from optimizer.tuning import recommended_jobs

ROOT = Path(__file__).resolve().parent
CLI = ROOT / "archive_optimizer.py"
STATIC = {
    "/static/style.css": ("text/css; charset=utf-8", ROOT / "gui" / "style.css"),
    "/static/app.js": ("text/javascript; charset=utf-8", ROOT / "gui" / "app.js"),
}
CSP = (
    "default-src 'self'; style-src 'self'; script-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; font-src 'self'; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
)


class BadConfig(ValueError):
    pass


def _number(cfg: dict, key: str, default: int, low: int, high: int) -> int:
    value = cfg.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise BadConfig(f"{key} deve essere un numero intero")
    if not low <= value <= high:
        raise BadConfig(f"{key} deve essere tra {low} e {high}")
    return value


def _flag(cfg: dict, key: str, default: bool) -> bool:
    value = cfg.get(key, default)
    if not isinstance(value, bool):
        raise BadConfig(f"{key} deve essere vero o falso")
    return value


def build_command(cfg: dict) -> list[str]:
    """Turn the GUI payload into an argv list; raise BadConfig on bad input."""
    profile = cfg.get("profile", "balanced")
    if profile not in PROFILE_DEFAULTS:
        raise BadConfig("profilo sconosciuto")
    defaults = PROFILE_DEFAULTS[profile]

    source = cfg.get("input")
    destination = cfg.get("output")
    for key, value in (("input", source), ("output", destination)):
        if not isinstance(value, str) or not value.strip():
            raise BadConfig(f"indicare la cartella di {key}")
    if source.strip() == destination.strip():
        raise BadConfig("origine e destinazione devono essere diverse")

    crf = _number(cfg, "crf", defaults["crf"], 0, 63)
    photo_quality = _number(
        cfg, "photo_quality", defaults["photo_quality"], 0, 100,
    )
    keep_metadata = _flag(cfg, "keep_metadata", defaults["keep_metadata"])
    if photo_quality == 100 and not keep_metadata:
        raise BadConfig(
            "qualità foto 100 richiede la conservazione dei metadati: "
            "la ricostruzione JPEG byte-identica li include."
        )
    preset = _number(cfg, "preset", 6, 0, 13)
    effort = _number(cfg, "jxl_effort", 7, 1, 10)
    jobs = _number(cfg, "jobs", recommended_jobs(), 1, 64)
    video_jobs = _number(cfg, "video_jobs", 1, 1, 16)
    audio_mode = cfg.get("audio_mode", "copy")
    if audio_mode not in ("copy", "opus"):
        raise BadConfig("modalità audio sconosciuta")
    opus_bitrate = cfg.get("opus_bitrate", "160k")
    if not isinstance(opus_bitrate, str) or not re.fullmatch(r"\d{2,4}k", opus_bitrate):
        raise BadConfig("bitrate Opus non valido")

    cmd = [
        sys.executable, str(CLI),
        "--input", source.strip(),
        "--output", destination.strip(),
        "--profile", profile,
        "--crf", str(crf),
        "--photo-quality", str(photo_quality),
        "--keep-metadata" if keep_metadata else "--no-keep-metadata",
        "--preset", str(preset),
        "--jxl-effort", str(effort),
        "--jobs", str(jobs),
        "--video-jobs", str(video_jobs),
        "--audio-mode", audio_mode,
        "--opus-bitrate", opus_bitrate,
        "--json-events",
    ]
    for key, flag in (
        ("verify", "--verify"),
        ("overwrite", "--overwrite"),
        ("resume", "--resume"),
        ("dry_run", "--dry-run"),
    ):
        if _flag(cfg, key, False):
            cmd.append(flag)
    return cmd


class RunState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.events: list[dict] = []
        self.process: subprocess.Popen | None = None
        self.running = False
        self.started = 0.0

    def add(self, event: dict) -> None:
        with self.lock:
            self.events.append(event)

    def snapshot(self, since: int) -> dict:
        with self.lock:
            events = self.events[since:] if since >= 0 else self.events
            return {
                "running": self.running,
                "events": events,
                "next": len(self.events),
            }

    def start(self, cfg: dict) -> None:
        cmd = build_command(cfg)
        with self.lock:
            if self.running:
                raise BadConfig("un'elaborazione è già in corso")
            self.events = []
            self.running = True
            try:
                self.process = subprocess.Popen(
                    cmd,
                    cwd=str(ROOT),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    start_new_session=True,
                    env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                )
            except OSError as exc:
                self.running = False
                raise BadConfig(f"impossibile avviare l'ottimizzatore: {exc}") from exc
            process = self.process
        threading.Thread(
            target=self._supervise, args=(process,), daemon=True,
        ).start()

    def _supervise(self, process: subprocess.Popen) -> None:
        readers = [
            threading.Thread(target=self._pump, args=(process.stdout, "out"), daemon=True),
            threading.Thread(target=self._pump, args=(process.stderr, "err"), daemon=True),
        ]
        for reader in readers:
            reader.start()
        code = process.wait()
        for reader in readers:
            reader.join(timeout=5)
        self.add({"event": "exit", "code": code})
        with self.lock:
            self.running = False
            self.process = None

    def _pump(self, stream, kind: str) -> None:
        if stream is None:
            return
        for line in stream:
            line = line.rstrip("\n")
            if not line:
                continue
            if kind == "out":
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    event = {"event": "log", "message": line}
                if isinstance(event, dict):
                    self.add(event)
                continue
            if line.startswith("[") and "convertiti=" in line:
                continue
            self.add({"event": "log", "message": line})
        stream.close()

    def stop(self) -> None:
        with self.lock:
            process = self.process
            running = self.running
        if not running or process is None:
            raise BadConfig("nessuna elaborazione in corso")
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGINT)
        except ProcessLookupError:
            pass


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, token: str):
        super().__init__(address, Handler)
        self.token = token
        self.state = RunState()


class Handler(BaseHTTPRequestHandler):
    server: Server

    def log_message(self, *args) -> None:  # keep the console for the URL only
        pass

    def _authorized(self) -> bool:
        if self.headers.get("X-GUI-Token") == self.server.token:
            return True
        query = parse_qs(urlparse(self.path).query)
        return query.get("token") == [self.server.token]

    def _json(self, code: int, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _text(self, code: int, message: str) -> None:
        data = message.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _file(self, path: Path, content_type: str) -> None:
        try:
            data = path.read_bytes()
        except OSError:
            self._text(404, "File non trovato")
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        route = urlparse(self.path).path
        if route == "/":
            if not self._authorized():
                self._text(403, "Apri il link con il token fornito dal terminale.")
                return
            self._file(ROOT / "gui" / "index.html", "text/html; charset=utf-8")
            return
        if route in STATIC:
            content_type, path = STATIC[route]
            self._file(path, content_type)
            return
        if route == "/api/config":
            if not self._authorized():
                self._json(403, {"error": "token non valido"})
                return
            self._json(200, {
                "profiles": PROFILE_DEFAULTS,
                "defaults": {
                    "preset": 6, "jxl_effort": 7, "jobs": recommended_jobs(),
                    "video_jobs": 1, "audio_mode": "copy",
                    "opus_bitrate": "160k",
                },
                "recommended": {
                    "jobs": recommended_jobs(),
                    "video_jobs": 1,
                },
                "cpu_count": os.cpu_count() or 1,
            })
            return
        if route == "/api/status":
            if not self._authorized():
                self._json(403, {"error": "token non valido"})
                return
            try:
                since = int(parse_qs(urlparse(self.path).query).get("since", ["0"])[0])
            except ValueError:
                since = 0
            self._json(200, self.server.state.snapshot(since))
            return
        if route == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        self._text(404, "Non trovato")

    def do_POST(self) -> None:
        if not self._authorized():
            self._json(403, {"error": "token non valido"})
            return
        route = urlparse(self.path).path
        if route not in ("/api/start", "/api/stop"):
            self._json(404, {"error": "Non trovato"})
            return
        if route == "/api/stop":
            try:
                self.server.state.stop()
            except BadConfig as exc:
                self._json(409, {"error": str(exc)})
                return
            self._json(200, {"ok": True})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > 65536:
            self._json(400, {"error": "Richiesta non valida"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._json(400, {"error": "JSON non valido"})
            return
        try:
            self.server.state.start(payload)
        except BadConfig as exc:
            self._json(409 if "già in corso" in str(exc) else 400, {"error": str(exc)})
            return
        self._json(200, {"ok": True})


def make_server(port: int, token: str) -> Server:
    return Server(("127.0.0.1", port), token)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Interfaccia locale dell'ottimizzatore")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)
    token = secrets.token_urlsafe(18)
    try:
        server = make_server(args.port, token)
    except OSError as exc:
        print(f"ERRORE: impossibile aprire la porta {args.port}: {exc}", file=sys.stderr)
        return 1
    url = f"http://127.0.0.1:{server.server_port}/?token={token}"
    print(f"Interfaccia pronta: {url}")
    print("Premi Ctrl+C per chiudere.")
    if not args.no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            server.state.stop()
        except BadConfig:
            pass
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
