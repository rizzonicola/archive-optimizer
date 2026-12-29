#!/usr/bin/env python3
"""Local browser interface for the archive optimizer.

Serves a small web app on 127.0.0.1 and streams optimizer events from a child
process. No files leave the machine and no third-party package is required.

Security model: the URL token is only a bootstrap secret for ``GET /`` (and,
for robustness, the two static assets). Loading the page exchanges it for an
HttpOnly SameSite=Strict cookie used solely for the page/static assets; the
JSON API always requires the token in the ``X-GUI-Token`` header, never in
the query string or a cookie, so a leaked URL cannot drive POST requests
from another origin.
"""

from __future__ import annotations

import argparse
import hmac
import json
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from collections import deque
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
    "img-src 'self'; connect-src 'self'; font-src 'self'; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
    "form-action 'self'"
)

MAX_EVENTS = 2000
MAX_LINE_CHARS = 65536
MAX_EVENT_STRING = 4096
MAX_BODY_BYTES = 65536
MAX_PATH_CHARS = 4096
SOCKET_TIMEOUT = 15
COOKIE_NAME = "gui_token"
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_KNOWN_KEYS = {
    "input", "output", "profile", "crf", "photo_quality", "keep_metadata",
    "preset", "jxl_effort", "jobs", "video_jobs", "audio_mode",
    "opus_bitrate", "verify", "overwrite", "resume", "dry_run",
}


class BadConfig(ValueError):
    """Invalid GUI input; ``status`` is the HTTP status to report."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def validate_port(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise BadConfig("la porta deve essere un numero intero")
    if not 0 <= value <= 65535:
        raise BadConfig("la porta deve essere tra 0 e 65535")
    return value


def _port_argument(value: str) -> int:
    try:
        return validate_port(int(value, 10))
    except (ValueError, BadConfig) as exc:
        raise argparse.ArgumentTypeError(
            "la porta deve essere un intero tra 0 e 65535"
        ) from exc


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


def _string(cfg: dict, key: str, default: str | None = None) -> str:
    value = cfg.get(key, default)
    if not isinstance(value, str):
        raise BadConfig(f"{key} deve essere una stringa")
    if _CONTROL_RE.search(value):
        raise BadConfig(f"{key} contiene caratteri di controllo non validi")
    return value


def _resolve_path(value: str, base_dir: Path) -> str:
    """Resolve ``value`` against the GUI launch directory.

    Edge spaces are preserved when the exact path exists (a folder really
    named ``" foto "`` stays reachable); otherwise they are treated as a
    typing accident and stripped. Inner spaces are never touched.
    """

    def absolute(candidate: str) -> str:
        expanded = os.path.expanduser(candidate)
        if not os.path.isabs(expanded):
            expanded = os.path.join(str(base_dir), expanded)
        return os.path.abspath(expanded)

    exact = absolute(value)
    if os.path.exists(exact):
        return exact
    stripped = value.strip()
    if stripped != value:
        return absolute(stripped)
    return exact


def build_command(cfg: dict, base_dir: Path | None = None) -> list[str]:
    """Turn the GUI payload into an argv list; raise BadConfig on bad input.

    Relative paths are resolved against ``base_dir`` (the directory the GUI
    was launched from), never against the repository root.
    """
    if not isinstance(cfg, dict):
        raise BadConfig("configurazione non valida")
    unknown = set(cfg) - _KNOWN_KEYS
    if unknown:
        raise BadConfig(
            "campi sconosciuti: " + ", ".join(sorted(str(k) for k in unknown))
        )
    base = Path(base_dir) if base_dir is not None else Path.cwd()

    profile = _string(cfg, "profile", "balanced")
    if profile not in PROFILE_DEFAULTS:
        raise BadConfig("profilo sconosciuto")
    defaults = PROFILE_DEFAULTS[profile]

    raw_source = _string(cfg, "input")
    raw_destination = _string(cfg, "output")
    for key, value in (("input", raw_source), ("output", raw_destination)):
        if not value.strip():
            raise BadConfig(f"indicare la cartella di {key}")
        if len(value) > MAX_PATH_CHARS:
            raise BadConfig(f"percorso di {key} troppo lungo")
    source = _resolve_path(raw_source, base)
    destination = _resolve_path(raw_destination, base)
    if source == destination:
        raise BadConfig("origine e destinazione devono essere diverse")
    try:
        if os.path.exists(source) and os.path.exists(destination) \
                and os.path.samefile(source, destination):
            raise BadConfig("origine e destinazione devono essere diverse")
    except OSError:
        pass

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
    if video_jobs > jobs:
        raise BadConfig(
            "i job video non possono superare i job totali: "
            f"video_jobs={video_jobs}, jobs={jobs}"
        )
    audio_mode = _string(cfg, "audio_mode", "copy")
    if audio_mode not in ("copy", "opus"):
        raise BadConfig("modalità audio sconosciuta")
    opus_bitrate = _string(cfg, "opus_bitrate", "160k")
    if not re.fullmatch(r"\d{2,4}k", opus_bitrate):
        raise BadConfig("bitrate Opus non valido")
    flags = {
        key: _flag(cfg, key, False)
        for key in ("verify", "overwrite", "resume", "dry_run")
    }
    if flags["dry_run"] and flags["resume"]:
        raise BadConfig(
            "analisi (dry-run) e ripresa non possono essere combinate"
        )

    # A fresh report name per run: the CLI refuses to overwrite an
    # existing report without --overwrite/--resume, and the GUI must not
    # push the user towards --overwrite (which also replaces output
    # files) just to get a second CSV.  The path is shown in the log.
    dest_path = Path(destination)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    report = str(
        dest_path.parent
        / f"{dest_path.name or 'output'}_report-{stamp}-{secrets.token_hex(3)}.csv"
    )

    cmd = [
        sys.executable, str(CLI),
        "--input", source,
        "--output", destination,
        "--report", report,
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
        if flags[key]:
            cmd.append(flag)
    return cmd


def _clean_event(value, depth: int = 0):
    """Cap event payload sizes so one hostile line cannot bloat memory."""
    if isinstance(value, str):
        if len(value) > MAX_EVENT_STRING:
            return value[:MAX_EVENT_STRING] + "… [troncato]"
        return value
    if isinstance(value, bool) or value is None or isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if depth >= 4:
        return str(value)[:MAX_EVENT_STRING]
    if isinstance(value, dict):
        return {
            str(key)[:128]: _clean_event(item, depth + 1)
            for key, item in list(value.items())[:64]
        }
    if isinstance(value, (list, tuple)):
        return [_clean_event(item, depth + 1) for item in list(value)[:100]]
    return str(value)[:MAX_EVENT_STRING]


class RunState:
    def __init__(
        self,
        base_dir: Path | None = None,
        max_events: int = MAX_EVENTS,
        stop_timeouts: tuple[float, float, float] = (5.0, 3.0, 2.0),
    ) -> None:
        if isinstance(max_events, bool) or not isinstance(max_events, int) \
                or max_events < 1:
            raise ValueError("max_events deve essere un intero positivo")
        if len(stop_timeouts) != 3 or any(
            isinstance(t, bool) or not isinstance(t, (int, float)) or t < 0
            for t in stop_timeouts
        ):
            raise ValueError("stop_timeouts deve contenere tre durate >= 0")
        self.base_dir = Path(base_dir) if base_dir is not None else Path.cwd()
        self.max_events = max_events
        self.stop_timeouts = tuple(float(t) for t in stop_timeouts)
        self.lock = threading.Lock()
        self.events: deque[dict] = deque(maxlen=max_events)
        self.total_events = 0
        self.process: subprocess.Popen | None = None
        self.process_pgid: int | None = None
        self.running = False
        self.stopping = False
        self.started = 0.0
        self._stop_thread: threading.Thread | None = None
        self._force_stop = threading.Event()

    def add(self, event: dict) -> None:
        if not isinstance(event, dict):
            return
        cleaned = _clean_event(event)
        if not isinstance(cleaned, dict) or not isinstance(
            cleaned.get("event"), str
        ):
            cleaned = {"event": "log", "message": str(event)[:MAX_EVENT_STRING]}
        with self.lock:
            self.events.append(cleaned)
            self.total_events += 1

    def snapshot(self, since: int) -> dict:
        if isinstance(since, bool) or not isinstance(since, int) \
                or since < 0 or since > 10**15:
            raise BadConfig("parametro since non valido")
        with self.lock:
            total = self.total_events
            first = total - len(self.events)
            stored = list(self.events)
            running = self.running
            stopping = self.stopping
        events: list[dict] = []
        if since > total:
            # A new run reset the counter (e.g. another tab): resync.
            events.append({"event": "reset"})
            events.extend(stored)
        elif since < first:
            events.append({"event": "omitted", "count": first - since})
            events.extend(stored)
        else:
            events.extend(stored[since - first:])
        return {
            "running": running,
            "stopping": stopping,
            "events": events,
            "next": total,
            "total": total,
            "first": first,
        }

    def start(self, cfg: dict) -> None:
        cmd = build_command(cfg, base_dir=self.base_dir)
        with self.lock:
            if self.running:
                raise BadConfig("un'elaborazione è già in corso", status=409)
            self.events.clear()
            self.total_events = 0
            self.stopping = False
            self._force_stop.clear()
            self._stop_thread = None
            self.running = True
            self.started = time.monotonic()
            try:
                process = subprocess.Popen(
                    cmd,
                    cwd=str(self.base_dir),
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
            except (OSError, ValueError) as exc:
                self.running = False
                self.process = None
                self.process_pgid = None
                raise BadConfig(
                    f"impossibile avviare l'ottimizzatore: {exc}"
                ) from exc
            except BaseException:
                self.running = False
                self.process = None
                self.process_pgid = None
                raise
            self.process = process
            # start_new_session makes the child a session/group leader.
            self.process_pgid = process.pid
        supervisor = threading.Thread(
            target=self._supervise, args=(process,), daemon=True,
        )
        try:
            supervisor.start()
        except RuntimeError as exc:
            self._signal(process, process.pid, signal.SIGKILL)
            with self.lock:
                self.running = False
                self.process = None
                self.process_pgid = None
            raise BadConfig(
                "impossibile avviare il supervisore dell'elaborazione"
            ) from exc
        if "--dry-run" not in cmd and "--report" in cmd:
            self.add({
                "event": "log",
                "message": f"Report CSV: {cmd[cmd.index('--report') + 1]}",
            })

    def _supervise(self, process: subprocess.Popen) -> None:
        code: int | None = None
        try:
            readers = [
                threading.Thread(
                    target=self._pump, args=(process.stdout, "out"), daemon=True,
                ),
                threading.Thread(
                    target=self._pump, args=(process.stderr, "err"), daemon=True,
                ),
            ]
            for reader in readers:
                reader.start()
            code = process.wait()
            for reader in readers:
                reader.join(timeout=2)
            # Do not close the pipes here: a grandchild may hold them open
            # and closing a buffered reader can block behind its reader.
        finally:
            if code is None:
                code = process.poll()
            self.add({"event": "exit", "code": code if code is not None else 1})
            with self.lock:
                if self.process is process:
                    self.running = False
                    self.process = None
                    self.process_pgid = None
                    self.stopping = False
                    self._stop_thread = None

    def _pump(self, stream, kind: str) -> None:
        if stream is None:
            return
        try:
            while True:
                chunk = stream.readline(MAX_LINE_CHARS + 1)
                if not chunk:
                    break
                truncated = False
                while len(chunk) > MAX_LINE_CHARS and not chunk.endswith("\n"):
                    rest = stream.readline(MAX_LINE_CHARS + 1)
                    if not rest:
                        break
                    truncated = True
                    if rest.endswith("\n"):
                        break
                line = chunk.rstrip("\r\n")
                if truncated or len(line) > MAX_LINE_CHARS:
                    line = line[:MAX_LINE_CHARS] + "… [riga troncata]"
                    truncated = True
                if not line:
                    continue
                if kind == "out" and not truncated:
                    try:
                        event = json.loads(line)
                    except (json.JSONDecodeError, ValueError):
                        event = {"event": "log", "message": line}
                    if isinstance(event, dict):
                        self.add(event)
                    else:
                        self.add({"event": "log", "message": line})
                    continue
                if kind == "err" and line.startswith("[") \
                        and "convertiti=" in line:
                    continue
                self.add({"event": "log", "message": line})
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    @staticmethod
    def _signal(process, pgid: int | None, sig: int) -> bool:
        if process.poll() is not None:
            return False
        try:
            os.killpg(pgid if pgid is not None else process.pid, sig)
            return True
        except ProcessLookupError:
            return False
        except (PermissionError, OSError):
            try:
                process.send_signal(sig)
                return True
            except (ProcessLookupError, OSError, ValueError):
                return False

    def stop(self, force: bool = False) -> None:
        """Begin stopping the child; idempotent while a stop is in flight.

        Escalation runs in a thread: SIGINT, then SIGTERM, then SIGKILL to
        the child's process group, each with its own deadline. Calling
        ``stop(force=True)`` skips the current grace period.
        """
        if not isinstance(force, bool):
            raise BadConfig("force deve essere vero o falso")
        with self.lock:
            process = self.process
            pgid = self.process_pgid
            if not self.running or process is None:
                raise BadConfig("nessuna elaborazione in corso", status=409)
            if self.stopping:
                if force:
                    self._force_stop.set()
                return
            self.stopping = True
            if force:
                self._force_stop.set()
            else:
                self._force_stop.clear()
            thread = threading.Thread(
                target=self._escalate, args=(process, pgid), daemon=True,
            )
            self._stop_thread = thread
        thread.start()

    def _escalate(self, process, pgid: int | None) -> None:
        for sig, timeout in zip(
            (signal.SIGINT, signal.SIGTERM, signal.SIGKILL), self.stop_timeouts,
        ):
            if process.poll() is not None:
                return
            self._signal(process, pgid, sig)
            deadline = time.monotonic() + timeout
            while process.poll() is None:
                if self._force_stop.is_set():
                    self._force_stop.clear()
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.02, remaining))

    def shutdown(self) -> None:
        """Stop the child (if any) and wait until it is really gone."""
        with self.lock:
            process = self.process
            running = self.running
            thread = self._stop_thread
        if not running or process is None:
            return
        try:
            self.stop()
        except BadConfig:
            return
        with self.lock:
            thread = self._stop_thread or thread
        if thread is not None:
            thread.join(timeout=sum(self.stop_timeouts) + 5)
        deadline = time.monotonic() + 5
        while process.poll() is None and time.monotonic() < deadline:
            try:
                self.stop(force=True)
            except BadConfig:
                break
            time.sleep(0.05)
        if process.poll() is None:
            self._signal(process, process.pid, signal.SIGKILL)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    request_queue_size = 32
    allow_reuse_address = True

    def __init__(self, address, token: str, base_dir: Path | None = None):
        super().__init__(address, Handler)
        self.token = token
        self.state = RunState(base_dir=base_dir)
        self._slots = threading.BoundedSemaphore(32)

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            try:
                request.close()
            except OSError:
                pass
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class Handler(BaseHTTPRequestHandler):
    server: Server
    server_version = "ArchiveOptimizerGUI"
    sys_version = ""
    timeout = SOCKET_TIMEOUT
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        super().setup()
        self._response_started = False
        try:
            self.connection.settimeout(SOCKET_TIMEOUT)
        except OSError:
            pass

    def version_string(self) -> str:
        return self.server_version

    def log_message(self, *args) -> None:  # keep the console for the URL only
        pass

    # -- response helpers -------------------------------------------------
    def _send(self, code: int, body: bytes, content_type: str,
              cache: str = "no-store", extra: dict | None = None,
              head: bool = False) -> None:
        self._response_started = True
        # One request per connection: an unread error body can never be
        # reparsed as the next request, and idle sockets do not linger.
        self.close_connection = True
        self.send_response(code)
        self.send_header("Connection", "close")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()",
        )
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if body and not head:
            self.wfile.write(body)

    def _json(self, code: int, payload: dict, head: bool = False,
              extra: dict | None = None) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(code, data, "application/json; charset=utf-8",
                   extra=extra, head=head)

    def _text(self, code: int, message: str, head: bool = False) -> None:
        self._send(code, message.encode("utf-8"),
                   "text/plain; charset=utf-8", head=head)

    def _file(self, path: Path, content_type: str, head: bool = False,
              extra: dict | None = None) -> None:
        try:
            data = path.read_bytes()
        except OSError:
            self._json(404, {"error": "File non trovato"}, head=head)
            return
        self._send(200, data, content_type, cache="no-cache",
                   extra=extra, head=head)

    def send_error(self, code, message=None, explain=None) -> None:
        if getattr(self, "_response_started", False):
            return
        try:
            self._json(code, {"error": "Richiesta non valida"})
        except (OSError, ValueError):
            pass

    # -- request validation ----------------------------------------------
    def _token_matches(self, candidate: str | None) -> bool:
        if not candidate or len(candidate) > 512:
            return False
        return hmac.compare_digest(
            candidate.encode("utf-8", "replace"),
            self.server.token.encode("utf-8"),
        )

    def _header_authorized(self) -> bool:
        return self._token_matches(self.headers.get("X-GUI-Token"))

    def _query_authorized(self) -> bool:
        values = parse_qs(urlparse(self.path).query).get("token", [])
        return len(values) == 1 and self._token_matches(values[0])

    def _cookie_authorized(self) -> bool:
        header = self.headers.get("Cookie", "")
        for part in header.split(";"):
            name, sep, value = part.strip().partition("=")
            if sep and name == COOKIE_NAME:
                return self._token_matches(value)
        return False

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if not host or _CONTROL_RE.search(host) or "/" in host or "@" in host:
            return False
        if host.startswith("["):
            match = re.fullmatch(r"\[([0-9a-f:]+)\](?::(\d{1,5}))?", host)
            if not match:
                return False
            hostname, port = match.group(1), match.group(2)
        else:
            hostname, sep, port = host.partition(":")
            if sep and not port.isdigit():
                return False
            port = port or None
        if hostname not in _LOOPBACK_HOSTS:
            return False
        return port is None or int(port) == self.server.server_port

    def _origin_ok(self) -> bool:
        fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if fetch_site and fetch_site not in ("same-origin", "none"):
            return False
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        parsed = urlparse(origin.strip())
        if parsed.scheme != "http" or parsed.hostname not in _LOOPBACK_HOSTS:
            return False
        if parsed.username or parsed.password or parsed.path not in ("", "/"):
            return False
        try:
            port = parsed.port
        except ValueError:
            return False
        return port is None or port == self.server.server_port

    def _read_json_body(self, *, required: bool) -> dict:
        if self.headers.get("Transfer-Encoding"):
            raise BadConfig("richiesta non valida")
        raw_length = (self.headers.get("Content-Length") or "").strip()
        if not raw_length:
            if required:
                raise BadConfig("richiesta non valida")
            return {}
        if not re.fullmatch(r"\d{1,10}", raw_length):
            raise BadConfig("richiesta non valida")
        length = int(raw_length)
        if length == 0 and not required:
            return {}
        if length <= 0 or length > MAX_BODY_BYTES:
            raise BadConfig("richiesta non valida")
        content_type = (self.headers.get("Content-Type") or "").strip().lower()
        media, _, params = content_type.partition(";")
        if media.strip() != "application/json":
            raise BadConfig(
                "Content-Type deve essere application/json", status=415,
            )
        if params.strip() and params.strip() not in (
            "charset=utf-8", "charset=\"utf-8\"",
        ):
            raise BadConfig("Content-Type non supportato", status=415)
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise BadConfig("richiesta incompleta")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise BadConfig("JSON non valido") from exc
        if not isinstance(payload, dict):
            raise BadConfig("JSON non valido")
        return payload

    # -- routing ----------------------------------------------------------
    def _handle(self, method: str) -> None:
        head = method == "HEAD"
        try:
            if not self._host_ok():
                self._json(403, {"error": "Host non valido"}, head=head)
                return
            if not self._origin_ok():
                self._json(403, {"error": "Origin non valida"}, head=head)
                return
            route = urlparse(self.path).path
            if method in ("GET", "HEAD"):
                self._handle_get(route, head=head)
            elif method == "POST":
                self._handle_post(route)
            else:
                self._json(
                    405, {"error": "Metodo non consentito"}, head=head,
                    extra={"Allow": "GET, HEAD, POST"},
                )
        except BadConfig as exc:
            if not self._response_started:
                self._json(exc.status, {"error": str(exc)}, head=head)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception as exc:  # never leak a traceback to the client
            print(f"GUI: errore interno ({type(exc).__name__})", file=sys.stderr)
            if not self._response_started:
                try:
                    self._json(500, {"error": "Errore interno della GUI"},
                               head=head)
                except (OSError, ValueError):
                    pass

    def _handle_get(self, route: str, head: bool = False) -> None:
        if route == "/":
            query_ok = self._query_authorized()
            if not (query_ok or self._header_authorized()
                    or self._cookie_authorized()):
                self._text(
                    403, "Apri il link con il token fornito dal terminale.",
                    head=head,
                )
                return
            extra = None
            if query_ok:
                extra = {"Set-Cookie": (
                    f"{COOKIE_NAME}={self.server.token}; HttpOnly; "
                    "SameSite=Strict; Path=/"
                )}
            self._file(ROOT / "gui" / "index.html",
                       "text/html; charset=utf-8", head=head, extra=extra)
            return
        if route in STATIC:
            if not (self._header_authorized() or self._query_authorized()
                    or self._cookie_authorized()):
                self._json(403, {"error": "token non valido"}, head=head)
                return
            content_type, path = STATIC[route]
            self._file(path, content_type, head=head)
            return
        if route == "/favicon.ico":
            if not (self._header_authorized() or self._cookie_authorized()):
                self._json(403, {"error": "token non valido"}, head=head)
                return
            self._send(204, b"", "text/plain; charset=utf-8", head=head)
            return
        if route in ("/api/config", "/api/status"):
            if not self._header_authorized():
                self._json(403, {"error": "token non valido"}, head=head)
                return
            if route == "/api/config":
                self._json(200, {
                    "profiles": PROFILE_DEFAULTS,
                    "defaults": {
                        "preset": 6, "jxl_effort": 7,
                        "jobs": recommended_jobs(),
                        "video_jobs": 1, "audio_mode": "copy",
                        "opus_bitrate": "160k",
                    },
                    "recommended": {
                        "jobs": recommended_jobs(),
                        "video_jobs": 1,
                    },
                    "cpu_count": os.cpu_count() or 1,
                }, head=head)
                return
            values = parse_qs(urlparse(self.path).query).get("since", ["0"])
            if len(values) != 1 or not re.fullmatch(r"0|[1-9]\d{0,14}", values[0]):
                raise BadConfig("parametro since non valido")
            self._json(
                200, self.server.state.snapshot(int(values[0])), head=head,
            )
            return
        self._json(404, {"error": "Non trovato"}, head=head)

    def _handle_post(self, route: str) -> None:
        if route not in ("/api/start", "/api/stop"):
            self._json(404, {"error": "Non trovato"})
            return
        # API token only in the header: never query string, never cookie.
        if not self._header_authorized():
            self._json(403, {"error": "token non valido"})
            return
        if route == "/api/stop":
            payload = self._read_json_body(required=False)
            unknown = set(payload) - {"force"}
            if unknown:
                raise BadConfig("campi sconosciuti nella richiesta di stop")
            self.server.state.stop(force=_flag(payload, "force", False))
            self._json(200, {"ok": True, "stopping": True})
            return
        payload = self._read_json_body(required=True)
        self.server.state.start(payload)
        self._json(200, {"ok": True})

    def do_GET(self) -> None:
        self._handle("GET")

    def do_HEAD(self) -> None:
        self._handle("HEAD")

    def do_POST(self) -> None:
        self._handle("POST")

    def do_PUT(self) -> None:
        self._handle("PUT")

    def do_PATCH(self) -> None:
        self._handle("PATCH")

    def do_DELETE(self) -> None:
        self._handle("DELETE")

    def do_OPTIONS(self) -> None:
        self._handle("OPTIONS")


def make_server(
    port: int, token: str, base_dir: Path | None = None,
) -> Server:
    validate_port(port)
    if not isinstance(token, str) or not token or _CONTROL_RE.search(token) \
            or len(token) > 512:
        raise BadConfig("token non valido")
    return Server(("127.0.0.1", port), token, base_dir=base_dir)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Interfaccia locale dell'ottimizzatore")
    parser.add_argument("--port", type=_port_argument, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)
    token = secrets.token_urlsafe(18)
    try:
        server = make_server(args.port, token, base_dir=Path.cwd())
    except (OSError, OverflowError, ValueError) as exc:
        print(f"ERRORE: impossibile aprire la porta {args.port}: {exc}",
              file=sys.stderr)
        return 1
    url = f"http://127.0.0.1:{server.server_port}/?token={token}"
    print(f"Interfaccia pronta: {url}")
    print("Premi Ctrl+C per chiudere (ferma anche l'elaborazione in corso).")

    def _interrupt(_signum, _frame):
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGTERM, _interrupt)
    except (OSError, ValueError):
        pass
    if not args.no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        # Closing the GUI stops the work: wait for the child, escalating
        # SIGINT -> SIGTERM -> SIGKILL, before closing the server.
        try:
            if server.state.running:
                print("Interruzione dell'elaborazione in corso…")
            server.state.shutdown()
        except KeyboardInterrupt:
            try:
                server.state.stop(force=True)
            except BadConfig:
                pass
            server.state.shutdown()
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
