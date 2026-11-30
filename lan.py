#!/usr/bin/env python3
"""ai-visualizer LAN gateway: use the face and the voice from a phone or
another computer on your PRIVATE home network.

The face server (server.py) stays bound to 127.0.0.1 with its locks
untouched. This gateway is a second, separate door:

  * HTTPS only, on its own port (default 8793), with a local certificate
    authority you install once on each device (a phone only allows the
    microphone on a secure page).
  * A password you set, a signed cookie, and a login rate limit.
  * Only private (RFC1918) client addresses are accepted.
  * It proxies a short whitelist of paths to the local server and adds the
    local server's own locks itself, so the browser never holds the chat key.
  * /remote/ is the phone voice page: tap to talk, replies play on the phone.

Commands (run with the backtalk venv python, which has `cryptography`):
  python lan.py setup          make the CA + certificate, create lan.json
  python lan.py set-password   choose the login password (prompts)
  python lan.py serve          run the gateway
"""
import base64
import getpass
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import secrets
import socket
import ssl
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
LAN_CFG = HERE / "lan.json"
CERT_DIR = HERE / "lan-certs"
UPSTREAM_HOST = "127.0.0.1"
COOKIE = "av_lan"
COOKIE_TTL_S = 30 * 24 * 3600
AUDIO_MAX_BYTES = 12 * 1024 * 1024
UPLOAD_MAX_BYTES = 25 * 1024 * 1024
SAY_MAX_BYTES = 16384

# What the proxy will forward. Everything else is a 404, which keeps the
# config, the scripts and the dot-files of the bus out of reach.
GET_PREFIXES = ("/faces/", "/assets/")
GET_EXACT = {"/", "/index.html", "/core.js", "/state", "/config", "/feed",
             "/present", "/prefs", "/missions"}
GET_PRESENT_MEDIA = "/present/media/"
POST_EXACT = {"/say", "/upload", "/prefs"}
BLOCKED_SUFFIXES = {".py", ".json", ".md", ".bat", ".sh", ".enc", ".example"}


def load_site_config():
    try:
        return json.loads((HERE / "ai-visualizer.json").read_text())
    except (OSError, ValueError):
        return {}


def load_lan():
    try:
        return json.loads(LAN_CFG.read_text())
    except (OSError, ValueError):
        return {}


def save_lan(cfg):
    LAN_CFG.write_text(json.dumps(cfg, indent=2))


SITE = load_site_config()
BUS = Path(SITE.get("bus_dir") or HERE).expanduser()
REMOTE = BUS / ".voice_remote"
REMOTE_IN = REMOTE / "in"
REMOTE_OUT = REMOTE / "out"
UP_PORT = int(SITE.get("port", 8790))


# ---------- password and cookie ----------

def hash_password(pw, salt=None):
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + \
        base64.b64encode(dk).decode()


def check_password(pw, stored):
    try:
        _, salt, _ = stored.split("$")
        return hmac.compare_digest(
            hash_password(pw, base64.b64decode(salt)), stored)
    except (ValueError, TypeError):
        return False


def sign(secret, exp):
    return hmac.new(bytes.fromhex(secret), str(exp).encode(),
                    hashlib.sha256).hexdigest()


def make_cookie(secret):
    exp = int(time.time()) + COOKIE_TTL_S
    return f"{exp}.{sign(secret, exp)}"


def cookie_ok(secret, value):
    try:
        exp, mac = value.split(".")
        return int(exp) > time.time() and hmac.compare_digest(
            mac, sign(secret, int(exp)))
    except (ValueError, TypeError, AttributeError):
        return False


# ---------- certificates ----------

def lan_addresses():
    ips = {"127.0.0.1"}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(ips)


def _cert_names():
    names = {"localhost", socket.gethostname()}
    return sorted(names), lan_addresses()


def ensure_certs():
    """CA once; the server certificate is reissued whenever this computer's
    address is missing from it (a DHCP change)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    import datetime as dt

    CERT_DIR.mkdir(exist_ok=True)
    ca_key_p, ca_crt_p = CERT_DIR / "ca.key", CERT_DIR / "ca.crt"
    key_p, crt_p = CERT_DIR / "server.key", CERT_DIR / "server.crt"
    now = dt.datetime.now(dt.timezone.utc)

    def pem_key(k):
        return k.private_bytes(serialization.Encoding.PEM,
                               serialization.PrivateFormat.PKCS8,
                               serialization.NoEncryption())

    if not (ca_key_p.exists() and ca_crt_p.exists()):
        ca_key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, "ai-visualizer local CA"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "ai-visualizer")])
        ca = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
              .public_key(ca_key.public_key())
              .serial_number(x509.random_serial_number())
              .not_valid_before(now - dt.timedelta(days=1))
              .not_valid_after(now + dt.timedelta(days=3650))
              .add_extension(x509.BasicConstraints(ca=True, path_length=0),
                             critical=True)
              .add_extension(x509.KeyUsage(
                  digital_signature=True, key_cert_sign=True, crl_sign=True,
                  content_commitment=False, key_encipherment=False,
                  data_encipherment=False, key_agreement=False,
                  encipher_only=False, decipher_only=False), critical=True)
              .sign(ca_key, hashes.SHA256()))
        ca_key_p.write_bytes(pem_key(ca_key))
        ca_crt_p.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    ca_key = serialization.load_pem_private_key(ca_key_p.read_bytes(), None)
    ca = x509.load_pem_x509_certificate(ca_crt_p.read_bytes())

    dns, ips = _cert_names()
    need = True
    if crt_p.exists() and key_p.exists():
        cur = x509.load_pem_x509_certificate(crt_p.read_bytes())
        try:
            san = cur.extensions.get_extension_for_class(
                x509.SubjectAlternativeName).value
            have = {str(i) for i in san.get_values_for_type(x509.IPAddress)}
            need = not set(ips) <= have or cur.not_valid_after_utc < \
                now + dt.timedelta(days=30)
        except x509.ExtensionNotFound:
            need = True
    if need:
        key = ec.generate_private_key(ec.SECP256R1())
        sans = [x509.DNSName(d) for d in dns] + \
               [x509.IPAddress(ipaddress.ip_address(i)) for i in ips]
        crt = (x509.CertificateBuilder()
               .subject_name(x509.Name([x509.NameAttribute(
                   NameOID.COMMON_NAME, "ai-visualizer")]))
               .issuer_name(ca.subject).public_key(key.public_key())
               .serial_number(x509.random_serial_number())
               .not_valid_before(now - dt.timedelta(days=1))
               .not_valid_after(now + dt.timedelta(days=397))  # Apple caps leaf validity
               .add_extension(x509.SubjectAlternativeName(sans), critical=False)
               .add_extension(x509.BasicConstraints(ca=False, path_length=None),
                              critical=True)
               .add_extension(x509.ExtendedKeyUsage(
                   [ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
               .sign(ca_key, hashes.SHA256()))
        key_p.write_bytes(pem_key(key))
        crt_p.write_bytes(crt.public_bytes(serialization.Encoding.PEM) +
                          ca.public_bytes(serialization.Encoding.PEM))
        print(f"[lan] issued certificate for {', '.join(dns + ips)}",
              flush=True)
    return key_p, crt_p, ca_crt_p


# ---------- the gateway ----------

class Gateway(BaseHTTPRequestHandler):
    server_version = "ai-visualizer-lan"

    # -- plumbing
    def log_message(self, *a):
        pass

    def _send(self, body, ctype, code=200, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, where, headers=None):
        self._send(b"", "text/plain", 303, {"Location": where, **(headers or {})})

    def _json(self, obj, code=200):
        self._send(json.dumps(obj).encode(), "application/json", code)

    def _private_client(self):
        try:
            ip = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        return ip.is_private or ip.is_loopback

    def _authed(self):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE:
                return cookie_ok(self.server.lan["secret"], v)
        return False

    def _same_origin(self):
        host = self.headers.get("Host") or ""
        return self.headers.get("Origin") in (f"https://{host}",)

    def _body(self, limit):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n <= 0 or n > limit:
            self._json({"error": "bad length"}, 413)
            return None
        return self.rfile.read(n)

    # -- routes
    def do_GET(self):
        try:
            self._get()
        except ConnectionError:
            pass
        except Exception as e:
            try:
                self._json({"error": str(e)}, 500)
            except ConnectionError:
                pass

    def do_POST(self):
        try:
            self._post()
        except ConnectionError:
            pass
        except Exception as e:
            try:
                self._json({"error": str(e)}, 500)
            except ConnectionError:
                pass

    def _get(self):
        if not self._private_client():
            return self._send(b"forbidden", "text/plain", 403)
        path, _, query = self.path.partition("?")
        if path == "/ca.crt":
            return self._send((CERT_DIR / "ca.crt").read_bytes(),
                              "application/x-x509-ca-cert",
                              headers={"Content-Disposition":
                                       'attachment; filename="ai-visualizer-ca.crt"'})
        if path == "/login":
            return self._send(LOGIN_HTML.replace(b"__ERR__", b""),
                              "text/html; charset=utf-8")
        if path == "/logout":
            return self._redirect("/login", {"Set-Cookie":
                f"{COOKIE}=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Strict"})
        if not self._authed():
            if path.startswith("/remote/") or path in GET_EXACT:
                api = path in ("/state", "/config", "/feed", "/present", "/prefs", "/missions") \
                    or path.startswith("/remote/out")
                if api:
                    return self._json({"error": "login"}, 401)
            return self._redirect("/login")
        if path in ("/remote", "/remote/"):
            return self._send((HERE / "remote" / "index.html").read_bytes(),
                              "text/html; charset=utf-8")
        if path == "/remote/out":
            return self._remote_out(query)
        if path.startswith("/remote/out/"):
            return self._remote_wav(path[len("/remote/out/"):])
        if (path in GET_EXACT or path.startswith(GET_PREFIXES)
                or path.startswith(GET_PRESENT_MEDIA)):
            return self._proxy("GET", path + ("?" + query if query else ""))
        self._send(b"not found", "text/plain", 404)

    def _post(self):
        if not self._private_client():
            return self._send(b"forbidden", "text/plain", 403)
        path = self.path.split("?")[0]
        if path == "/login":
            return self._login()
        if not self._authed():
            return self._json({"error": "login"}, 401)
        if not self._same_origin():
            return self._json({"error": "forbidden"}, 403)
        if path == "/remote/audio":
            return self._remote_audio()
        if path in POST_EXACT:
            if path == "/say":
                # lets backtalk answer on the device the line came from
                try:
                    REMOTE.mkdir(parents=True, exist_ok=True)
                    (REMOTE / "last_phone").write_text(str(time.time()))
                except OSError:
                    pass
            return self._proxy("POST", path)
        self._send(b"not found", "text/plain", 404)

    def _login(self):
        ip = self.client_address[0]
        now = time.time()
        fails = [t for t in self.server.fails.get(ip, []) if now - t < 60]
        if len(fails) >= 5:
            return self._send(LOGIN_HTML.replace(
                b"__ERR__", b"Too many tries. Wait a minute."),
                "text/html; charset=utf-8", 429)
        body = self._body(4096)
        if body is None:
            return
        form = urllib.parse.parse_qs(body.decode("utf-8", "replace"))
        pw = (form.get("password") or [""])[0]
        if check_password(pw, self.server.lan.get("password_hash", "")):
            self.server.fails.pop(ip, None)
            return self._redirect("/remote/", {"Set-Cookie":
                f"{COOKIE}={make_cookie(self.server.lan['secret'])}; "
                f"Max-Age={COOKIE_TTL_S}; Path=/; Secure; HttpOnly; "
                "SameSite=Strict"})
        fails.append(now)
        self.server.fails[ip] = fails
        time.sleep(1)
        self._send(LOGIN_HTML.replace(b"__ERR__", b"Wrong password."),
                   "text/html; charset=utf-8", 401)

    # -- voice page endpoints
    def _remote_audio(self):
        body = self._body(AUDIO_MAX_BYTES)
        if body is None:
            return
        if body[:4] != b"RIFF" or body[8:12] != b"WAVE":
            return self._json({"error": "wav only"}, 415)
        REMOTE_IN.mkdir(parents=True, exist_ok=True)
        # a spoken line from the phone counts like a typed one: answer there, keep the PC quiet
        (REMOTE / "last_phone").write_text(str(time.time()))
        name = f"{int(time.time() * 1000):015d}-{secrets.token_hex(3)}.wav"
        tmp = REMOTE_IN / (name + ".part")
        tmp.write_bytes(body)
        os.replace(tmp, REMOTE_IN / name)
        self._json({"ok": True})

    def _remote_out(self, query):
        q = urllib.parse.parse_qs(query)
        try:
            since = int((q.get("since") or ["0"])[0])
        except ValueError:
            since = 0
        if (q.get("hb") or [""])[0] == "1":
            REMOTE.mkdir(parents=True, exist_ok=True)
            (REMOTE / "active").write_text(str(time.time()))
        items = []
        try:
            for p in sorted(REMOTE_OUT.glob("*.wav")):
                n = int(p.stem)
                if n > since:
                    items.append({"n": n, "url": f"/remote/out/{p.name}"})
        except (OSError, ValueError):
            pass
        self._json({"items": items[:50]})

    def _remote_wav(self, name):
        if (not name.endswith(".wav") or not name[:-4].isdigit()):
            return self._send(b"not found", "text/plain", 404)
        p = REMOTE_OUT / name
        if not p.is_file():
            return self._send(b"not found", "text/plain", 404)
        self._send(p.read_bytes(), "audio/wav")

    # -- proxy to the local face server
    def _proxy(self, method, path):
        bare = path.split("?")[0]
        parts = [urllib.parse.unquote(s) for s in bare.split("/")]
        if any(s.startswith(".") or s == ".." for s in parts if s) or \
                Path(bare).suffix.lower() in BLOCKED_SUFFIXES:
            return self._send(b"not found", "text/plain", 404)
        body = None
        if method == "POST":
            limit = UPLOAD_MAX_BYTES if bare == "/upload" else SAY_MAX_BYTES
            body = self._body(limit)
            if body is None:
                return
        hdrs = {"Host": f"127.0.0.1:{UP_PORT}",
                "Origin": f"http://127.0.0.1:{UP_PORT}",
                "X-Chat-Key": self.server.chat_key()}
        for h in ("Content-Type", "X-File-Name", "Range"):
            if self.headers.get(h):
                hdrs[h] = self.headers[h]
        conn = http.client.HTTPConnection(UPSTREAM_HOST, UP_PORT, timeout=30)
        try:
            conn.request(method, path, body=body, headers=hdrs)
            r = conn.getresponse()
            data = r.read()
            if r.status == 403 and method == "POST":
                self.server.chat_key(refresh=True)
            if bare == "/config" and r.status == 200:
                try:
                    obj = json.loads(data)
                    obj["chat_key"] = "via-gateway"
                    data = json.dumps(obj).encode()
                except ValueError:
                    pass
            out = {}
            for h in ("Content-Range", "Accept-Ranges"):
                if r.getheader(h):
                    out[h] = r.getheader(h)
            self._send(data, r.getheader("Content-Type") or
                       "application/octet-stream", r.status, out)
        except OSError:
            self._json({"error": "face server is not running"}, 502)
        finally:
            conn.close()


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, lan):
        super().__init__(addr, Gateway)
        self.lan = lan
        self.fails = {}
        self._key = ""
        self._key_lock = threading.Lock()

    def chat_key(self, refresh=False):
        with self._key_lock:
            if refresh or not self._key:
                conn = http.client.HTTPConnection(UPSTREAM_HOST, UP_PORT,
                                                  timeout=5)
                try:
                    conn.request("GET", "/config", headers={
                        "Host": f"127.0.0.1:{UP_PORT}"})
                    self._key = json.loads(
                        conn.getresponse().read()).get("chat_key", "")
                except (OSError, ValueError):
                    pass
                finally:
                    conn.close()
            return self._key


LOGIN_HTML = b"""<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Jarvis login</title>
<body style="margin:0;background:#02100a;color:#d8ffe8;font-family:system-ui;
display:flex;min-height:100vh;align-items:center;justify-content:center">
<form method=post action=/login style="width:min(340px,86vw)">
<h2 style="color:#3ddc84;letter-spacing:3px">JARVIS</h2>
<p style="color:#e05a47;min-height:1.2em">__ERR__</p>
<input type=password name=password placeholder="Password" autofocus
style="width:100%;box-sizing:border-box;padding:14px;font-size:18px;
border-radius:10px;border:1px solid #3ddc84;background:#06150d;color:#d8ffe8">
<button style="margin-top:14px;width:100%;padding:14px;font-size:18px;
border-radius:10px;border:0;background:#3ddc84;color:#02100a">Enter</button>
</form>"""


def serve():
    lan = load_lan()
    if not lan.get("password_hash") or not lan.get("secret"):
        sys.exit("No password yet. Run:  python lan.py setup")
    key_p, crt_p, _ = ensure_certs()
    port = int(lan.get("port", 8791))
    srv = GatewayServer(("0.0.0.0", port), lan)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(str(crt_p), str(key_p))
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    ips = [i for i in lan_addresses() if not i.startswith("127.")]
    print(f"[lan] gateway on https://{ips[0] if ips else 'this-computer'}:{port}/"
          f"  (private networks only, password required)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "setup":
        ensure_certs()
        lan = load_lan()
        lan.setdefault("port", 8793)
        lan.setdefault("secret", secrets.token_hex(32))
        if not lan.get("password_hash"):
            pw = "-".join(secrets.choice(WORDS) for _ in range(4))
            lan["password_hash"] = hash_password(pw)
            print("PASSWORD=" + pw)
        save_lan(lan)
        print("setup done")
    elif cmd == "set-password":
        pw = getpass.getpass("New password: ")
        if len(pw) < 8:
            sys.exit("Use at least 8 characters.")
        lan = load_lan()
        lan["password_hash"] = hash_password(pw)
        lan["secret"] = secrets.token_hex(32)   # logs everyone out
        save_lan(lan)
        print("password changed")
    elif cmd == "serve":
        serve()
    else:
        sys.exit(__doc__)


WORDS = ("amber basil cedar delta ember fjord gravel harbor indigo juniper "
         "kestrel lantern maple nectar orchid pebble quartz raven saffron "
         "tundra umber violet willow yarrow zephyr copper falcon glacier "
         "meadow thunder walnut").split()

if __name__ == "__main__":
    main()
