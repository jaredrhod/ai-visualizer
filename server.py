#!/usr/bin/env python3
# ai-visualizer: give your AI agent a face.
# Copyright (C) 2026 Jared Rhodenizer
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""ai-visualizer server. Python standard library only, nothing to install.

Serves the face gallery at http://127.0.0.1:8790/ and exposes:

  /state   polled by the faces (~8x/sec):
           {"state":  "idle|listening|thinking|speaking",
            "level":  0.0-1.0,       voice loudness while speaking
            "samples": [64 floats],  raw waveform snapshot (0s when quiet)
            "alert":  bool,          optional attention signal
            "loading": bool}         true while the voice line plays its
                                     own thinking sound (we stay quiet)
  /config  the merged ai-visualizer.json plus the list of installed
           faces, discovered by scanning the faces/ folder. Drop a new
           folder with an index.html into faces/ and it appears in the
           gallery. That is the whole plugin system. Also carries the
           per-launch chat key the chat bar needs for /say.
  /feed    the conversation for the chat bar (core.js):
           {"session", "items": [{id, ts, kind, text}], "ask"}; with
           ?session=S&since=N only items newer than N come back.
  /say     POST {"text"} from the chat bar -> one line in .voice_inbox,
           which the voice line turns into a typed turn.

THE /say LOCK. Anything that can POST to 127.0.0.1 can reach this port,
including any web page open in the same browser, and a line in the inbox
is an instruction to the agent. So /say demands all of: a Host header
naming this server (defeats DNS rebinding), an Origin header naming this
server (defeats other pages), a JSON body (forces a CORS preflight we
never answer), and the random chat key minted at every launch, which
only a page served from here can read out of /config.

ALMOST READ-ONLY on the signal bus: the one file written is .voice_inbox.
The bus is tiny files written by a voice line (backtalk writes them
natively, github.com/jaredrhod/backtalk):

  .voice_state        idle | listening | thinking | speaking
  .voice_waveform     JSON {ts, samples: [64 floats]} while audio plays
  .voice_loading_pid  exists while the voice line plays a thinking sound
  .voice_alert        optional: non-empty file = attention needed
  .voice_feed         the conversation lines (read by /feed)
  .voice_ask          exists while the agent waits on the person
  .voice_inbox        WRITTEN by /say, consumed by the voice line

Where the bus lives comes from "bus_dir" in ai-visualizer.json (default:
this folder). Point it at your backtalk folder, or point backtalk's
"signals_dir" here. Either direction works.

Run:
  python3 server.py             the real bus
  python3 server.py --mock speaking
                                no voice line needed: /state synthesizes
                                the chosen state (idle|listening|thinking
                                |speaking) so you can see a face perform
  python3 server.py --no-open   do not auto-open the browser
Ctrl-C stops.
"""
import json
import math
import mimetypes
import secrets
import sys
import threading
import time
import webbrowser
import urllib.parse
import urllib.request
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATES = {"idle", "listening", "thinking", "speaking"}
WAVEFORM_STALE_S = 0.6

DEFAULTS = {
    "name": "JARVIS",       # shown on the chip / headers, yours to change
    "badge": "",            # optional handle shown in some faces' chrome
    "face": "board",        # the default face the root URL opens
    "port": 8790,
    "bus_dir": "",          # where the .voice_* files live ("" = here)
    "thinking_sound": True, # play assets/thinking.wav while thinking
}


def load_config():
    cfg = dict(DEFAULTS)
    try:
        user = json.loads((HERE / "ai-visualizer.json").read_text())
        for k, v in user.items():
            cfg[k] = v
    except FileNotFoundError:
        pass
    except ValueError as e:
        print(f"[config] ai-visualizer.json is not valid JSON ({e}), "
              f"using defaults")
    return cfg


CFG = load_config()
BUS = Path(CFG["bus_dir"]).expanduser() if CFG.get("bus_dir") else HERE

MOCK = None
NO_OPEN = "--no-open" in sys.argv
if "--mock" in sys.argv:
    i = sys.argv.index("--mock")
    MOCK = sys.argv[i + 1] if len(sys.argv) > i + 1 else "speaking"
    if MOCK not in STATES:
        MOCK = "speaking"
PORT = int(CFG.get("port", 8790))
if "--port" in sys.argv:
    i = sys.argv.index("--port")
    PORT = int(sys.argv[i + 1])

CHAT_KEY = secrets.token_urlsafe(32)
OUR_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
OUR_ORIGINS = {"http://" + h for h in OUR_HOSTS}
SAY_MAX_BYTES = 16384
SAY_MAX_CHARS = 4000
_inbox_lock = threading.Lock()


def read_feed(session, since):
    try:
        feed = json.loads((BUS / ".voice_feed").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        feed = {}
    items = feed.get("items") or []
    sess = str(feed.get("session") or "")
    if sess and sess == session:
        items = [it for it in items if int(it.get("id", 0)) > since]
    try:
        ask = json.loads((BUS / ".voice_ask").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        ask = None
    return {"session": sess, "items": items, "ask": ask}


def append_inbox(text):
    line = json.dumps({"ts": time.time(), "text": text}) + "\n"
    with _inbox_lock:
        # the voice line renames the inbox away to consume it, which can
        # collide with an open handle on Windows; retry briefly
        for attempt in range(5):
            try:
                with open(BUS / ".voice_inbox", "a", encoding="utf-8") as f:
                    f.write(line)
                return
            except PermissionError:
                time.sleep(0.05 * (attempt + 1))
        raise OSError("inbox busy")


def list_faces():
    faces = []
    fdir = HERE / "faces"
    if fdir.is_dir():
        for p in sorted(fdir.iterdir()):
            if p.is_dir() and (p / "index.html").exists():
                meta = {"id": p.name, "title": p.name.title(), "tagline": ""}
                try:
                    meta.update(json.loads((p / "face.json").read_text()))
                except (OSError, ValueError):
                    pass
                meta["id"] = p.name
                faces.append(meta)
    return faces


def mock_bus():
    t = time.time()
    level = 0.0
    samples = [0.0] * 64
    if MOCK == "speaking":
        level = abs(math.sin(t * 6.0)) * 0.85
        samples = [
            (math.sin(i * 0.55 + t * 9.0) * 0.6
             + math.sin(i * 1.7 - t * 13.0) * 0.4)
            * 9000.0 * (0.35 + 0.65 * abs(math.sin(t * 2.6)))
            for i in range(64)
        ]
    return {"state": MOCK, "level": level, "samples": samples,
            "alert": False, "loading": MOCK == "thinking",
            # Faked so the usage readout can be looked at without
            # spending a real session to make it appear.
            "rate_limits": {
                "five_hour": {"utilization": 0.34, "resets_at": t + 9200},
                "seven_day": {"utilization": 0.61, "resets_at": t + 288000},
            }}


def read_bus():
    if MOCK:
        return mock_bus()
    try:
        state = (BUS / ".voice_state").read_text().strip().lower()
        if state not in STATES:
            state = "idle"
    except OSError:
        state = "idle"
    level = 0.0
    samples = [0.0] * 64
    try:
        payload = json.loads((BUS / ".voice_waveform").read_text())
        age = time.time() - float(payload.get("ts", 0))
        raw = payload.get("samples") or []
        if raw and age < WAVEFORM_STALE_S:
            # A fresh waveform IS speech, whatever the state file says.
            state = "speaking"
            samples = [float(s) for s in raw[:64]]
            mean = sum(abs(s) for s in samples) / len(samples)
            level = min(1.0, mean / 3000.0)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        alert = (BUS / ".voice_alert").stat().st_size > 0
    except OSError:
        alert = False
    loading = (BUS / ".voice_loading_pid").exists()
    # Absent unless the voice line was told to publish it, which is the
    # normal case: it is the account holder's own spend and it stays off
    # until asked for. An empty dict simply means no readout.
    rate_limits = {}
    try:
        rate_limits = json.loads((BUS / ".voice_rate_limits").read_text())
    except (OSError, ValueError):
        pass
    return {"state": state, "level": level, "samples": samples,
            "alert": alert, "loading": loading, "rate_limits": rate_limits}


class Handler(BaseHTTPRequestHandler):
    def _host_ok(self):
        return (self.headers.get("Host") or "").lower() in OUR_HOSTS

    def do_GET(self):
        path, _, query = self.path.partition("?")
        try:
            if not self._host_ok():
                self._send(b"forbidden", "text/plain", 403)
            elif path == "/state":
                self._send(json.dumps(read_bus()).encode(),
                           "application/json")
            elif path == "/config":
                out = {"name": CFG["name"], "badge": CFG["badge"],
                       "face": CFG["face"],
                       "thinking_sound": bool(CFG["thinking_sound"]),
                       "faces": list_faces(),
                       "chat": MOCK is None, "chat_key": CHAT_KEY}
                self._send(json.dumps(out).encode(), "application/json")
            elif path == "/feed":
                q = urllib.parse.parse_qs(query)
                try:
                    since = int((q.get("since") or ["0"])[0])
                except ValueError:
                    since = 0
                session = (q.get("session") or [""])[0]
                body = (read_feed(session, since) if MOCK is None
                        else {"session": "", "items": [], "ask": None})
                self._send(json.dumps(body).encode(), "application/json")
            else:
                self._static(path)
        except ConnectionError:
            # THE WHOLE FAMILY, not one member of it. A tab closed or
            # reloaded mid-response raises ConnectionResetError, which is a
            # SIBLING of BrokenPipeError rather than a subclass -- so
            # catching only BrokenPipeError sent it to the generic branch
            # below, which then wrote a 500 back down the socket that had
            # just died and raised a SECOND, uncaught error from inside
            # flush_headers(). One disconnect, two tracebacks. ConnectionError
            # is the common parent of Reset, Broken, Aborted and Refused.
            pass
        except Exception as e:
            body = json.dumps({"error": str(e)}).encode()
            try:
                self._send(body, "application/json", 500)
            except ConnectionError:
                # A real error AND the client already gone. There is nobody
                # left to tell; saying so twice helps no one.
                pass

    def do_POST(self):
        try:
            self._say()
        except ConnectionError:
            pass
        except Exception as e:
            try:
                self._send(json.dumps({"error": str(e)}).encode(),
                           "application/json", 500)
            except ConnectionError:
                pass

    def _say(self):
        if self.path.split("?")[0] != "/say":
            self._send(b"not found", "text/plain", 404)
            return
        # every lock must hold; see THE /say LOCK in the module docstring
        if (not self._host_ok()
                or self.headers.get("Origin") not in OUR_ORIGINS
                or not secrets.compare_digest(
                    self.headers.get("X-Chat-Key") or "", CHAT_KEY)):
            self._send(b'{"error":"forbidden"}', "application/json", 403)
            return
        ctype = (self.headers.get("Content-Type") or "").split(";")[0]
        if ctype.strip().lower() != "application/json":
            self._send(b'{"error":"json only"}', "application/json", 415)
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n <= 0 or n > SAY_MAX_BYTES:
            self._send(b'{"error":"bad length"}', "application/json", 413)
            return
        try:
            text = str(json.loads(self.rfile.read(n)).get("text") or "")
        except (ValueError, AttributeError):
            self._send(b'{"error":"bad json"}', "application/json", 400)
            return
        text = " ".join(text.split())
        if not text or len(text) > SAY_MAX_CHARS:
            self._send(b'{"error":"empty or too long"}',
                       "application/json", 400)
            return
        if MOCK is not None:
            self._send(b'{"error":"mock mode, no voice line"}',
                       "application/json", 409)
            return
        append_inbox(text)
        self._send(b'{"ok":true}', "application/json")

    def _static(self, path):
        if path == "/":
            path = "/index.html"
        target = (HERE / path.lstrip("/")).resolve()
        if target != HERE and HERE not in target.parents:
            self._send(b"not found", "text/plain", 404)
            return
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            self._send(b"not found", "text/plain", 404)
            return
        ctype = mimetypes.guess_type(str(target))[0] or \
            "application/octet-stream"
        self._send(target.read_bytes(), ctype)

    def _send(self, body, ctype, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    mode = f"MOCK={MOCK}" if MOCK else f"bus: {BUS}"
    root = f"http://127.0.0.1:{PORT}/"
    # The browser opens on the configured face; the gallery stays at "/" for switching.
    face = CFG.get("face", "")
    url = f"{root}faces/{face}/" if face and (HERE / "faces" / face / "index.html").exists() else root
    # ALREADY RUNNING IS NOT AN ERROR, and treating it as one was the whole
    # bug. Closing the browser tab does not stop this server; it keeps going
    # headless. Relaunching then failed to bind, died before the line that
    # opens the browser, and took the traceback with it when the launcher
    # window closed. The end-user symptom was "I can hear my agent but the
    # face never shows up", with the face running perfectly the entire time.
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as e:
        if e.errno not in (errno.EADDRINUSE, errno.EACCES):
            raise
        # Something holds the port. Ask it whether it is us before claiming
        # anything: a stranger on this port is a different problem and
        # deserves a different sentence.
        mine = False
        try:
            with urllib.request.urlopen(root + "state", timeout=2) as r:
                mine = r.status == 200
        except Exception:
            mine = False
        if mine:
            print(f"already running at {root}  opening it instead", flush=True)
            if not NO_OPEN:
                webbrowser.open(url)
            sys.exit(0)
        print(f"port {PORT} is taken by something that is not this server.",
              flush=True)
        print("Close whatever is using it, or set a different \"port\" in "
              "ai-visualizer.json.", flush=True)
        sys.exit(1)
    srv.allow_reuse_address = True
    print(f"ai-visualizer on {root}  opening {url}  ({mode})  Ctrl-C stops", flush=True)
    if not NO_OPEN:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
