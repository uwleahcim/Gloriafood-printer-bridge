"""
Phone scanner for GloriaFood orders.

Replaces the USB barcode scanner: run this on any computer on the restaurant
network, open the link it prints on a phone or tablet, and point the camera
at the QR code on an order ticket. The order is marked ready exactly as if it
had been scanned with the USB scanner (row in the scanned table, plus Shipday
for delivery orders). The copy of redo_improved.py that is running, on this
computer or another one, then sends the customer's "ready" message.

This script never polls GloriaFood and never prints, so it is safe to run
alongside the order printer on any computer.

Usage:
    python scan_server.py              # https on port 8443
    python scan_server.py --port 9443
    python scan_server.py --dry-run    # test the page without touching the database

Phone browsers only allow the camera on https pages, so the server makes its
own self-signed certificate (kept in ~/.gloriafood-scanner). The first time a
phone opens the link it shows a "not private" warning: tap Show Details /
Advanced and continue. Typing an order number by hand works without the camera.

Anyone on the Wi-Fi could reach the page, so the link carries a secret key
(also kept in ~/.gloriafood-scanner). Phones remember it after the first visit.
Delete ~/.gloriafood-scanner/key to issue a new one and lock out old phones.
"""

import argparse
import datetime
import hmac
import ipaddress
import json
import os
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import order_codes

STATE_DIR = os.path.expanduser("~/.gloriafood-scanner")
CERT_FILE = os.path.join(STATE_DIR, "cert.pem")
KEY_FILE = os.path.join(STATE_DIR, "key.pem")
NAMES_FILE = os.path.join(STATE_DIR, "cert_names.txt")
CA_CERT_FILE = os.path.join(STATE_DIR, "ca.pem")
CA_KEY_FILE = os.path.join(STATE_DIR, "ca-key.pem")
CA_DER_FILE = os.path.join(STATE_DIR, "ca.crt")
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scanner_static")
STATIC_TYPES = {".png": "image/png", ".js": "text/javascript; charset=utf-8"}
SECRET_FILE = os.path.join(STATE_DIR, "key")
PAGE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scan_page.html")

MAX_LOCATION_LEN = 40


# ---------------------------------------------------------------------------
# Network names and certificate
# ---------------------------------------------------------------------------

def primary_ipv4_address():
    """The address this computer uses on its main network (Wi-Fi/Ethernet)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))  # no packet is sent for UDP connect
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return None


def local_ipv4_addresses():
    """LAN IPv4 addresses of this computer (no loopback), main network first."""
    ips = set()
    try:
        out = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "inet":
                ip = parts[1]
                if not ipaddress.ip_address(ip).is_loopback:
                    ips.add(ip)
    except Exception:
        pass
    primary = primary_ipv4_address()
    if primary:
        ips.add(primary)
    return sorted(ips, key=lambda ip: (ip != primary, ip))


def local_hostname():
    try:
        name = subprocess.run(["scutil", "--get", "LocalHostName"],
                              capture_output=True, text=True, timeout=5).stdout.strip()
        if name:
            return name + ".local"
    except Exception:
        pass
    name = socket.gethostname()
    return name if name.endswith(".local") else name + ".local"


def _openssl(args, config):
    with tempfile.NamedTemporaryFile("w", suffix=".cnf", delete=False) as f:
        f.write(config)
        cnf = f.name
    try:
        subprocess.run(["openssl"] + args + ["-config" if args[0] == "req" else "-extfile", cnf],
                       check=True, capture_output=True)
    finally:
        os.unlink(cnf)


def ensure_ca():
    """
    A small certificate authority for this computer only. A phone that installs
    and trusts ca.crt (link on the scanner page) trusts the scanner with no
    warning, which the installed app needs on iPhone and Android.
    """
    if os.path.exists(CA_CERT_FILE) and os.path.exists(CA_KEY_FILE):
        return False
    print("[ScanServer] Creating the China Sky Scanner certificate authority")
    _openssl(["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256", "-days", "3650",
              "-keyout", CA_KEY_FILE, "-out", CA_CERT_FILE],
             "[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n"
             "[dn]\nCN=China Sky Scanner CA (" + socket.gethostname() + ")\nO=China Sky\n"
             "[ext]\nbasicConstraints=critical,CA:TRUE,pathlen:0\n"
             "keyUsage=critical,keyCertSign,cRLSign\n"
             "subjectKeyIdentifier=hash\n")
    os.chmod(CA_KEY_FILE, 0o600)
    subprocess.run(["openssl", "x509", "-in", CA_CERT_FILE, "-outform", "der", "-out", CA_DER_FILE],
                   check=True, capture_output=True)
    return True


def ensure_certificate(ips, hostname):
    """Server certificate for this computer's current names, signed by our CA."""
    new_ca = ensure_ca()
    names = ["DNS:" + hostname, "DNS:localhost", "IP:127.0.0.1"] + ["IP:" + ip for ip in ips]
    wanted = ",".join(names)
    marker = "ca-signed:" + wanted
    if (not new_ca and os.path.exists(CERT_FILE) and os.path.exists(KEY_FILE)
            and os.path.exists(NAMES_FILE)
            and open(NAMES_FILE).read().strip().startswith("ca-signed:")
            and set(open(NAMES_FILE).read().strip()[10:].split(",")) == set(names)):
        return
    print("[ScanServer] Creating a certificate for: " + ", ".join(n.split(":", 1)[1] for n in names))
    csr = os.path.join(STATE_DIR, "server.csr")
    _openssl(["req", "-new", "-newkey", "rsa:2048", "-nodes", "-sha256",
              "-keyout", KEY_FILE, "-out", csr],
             "[req]\ndistinguished_name=dn\nprompt=no\n[dn]\nCN=China Sky Scanner\nO=China Sky\n")
    # Apple requires 825 days or less, serverAuth and the names in subjectAltName
    _openssl(["x509", "-req", "-in", csr, "-CA", CA_CERT_FILE, "-CAkey", CA_KEY_FILE,
              "-CAcreateserial", "-sha256", "-days", "825", "-out", CERT_FILE],
             "subjectAltName=" + wanted + "\n"
             "basicConstraints=critical,CA:FALSE\n"
             "keyUsage=critical,digitalSignature,keyEncipherment\n"
             "extendedKeyUsage=serverAuth\n")
    os.unlink(csr)
    os.chmod(KEY_FILE, 0o600)
    # Send the CA along with the server certificate
    with open(CERT_FILE, "a") as f:
        f.write(open(CA_CERT_FILE).read())
    with open(NAMES_FILE, "w") as f:
        f.write(marker + "\n")


def load_secret():
    if os.path.exists(SECRET_FILE):
        key = open(SECRET_FILE).read().strip()
        if key:
            return key
    key = secrets.token_urlsafe(12)
    with open(SECRET_FILE, "w") as f:
        f.write(key + "\n")
    os.chmod(SECRET_FILE, 0o600)
    return key


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # A phone refusing the self-signed certificate, or dropping off the
        # Wi-Fi, is normal: don't fill the terminal with tracebacks.
        err = sys.exc_info()[1]
        if isinstance(err, (ssl.SSLError, ConnectionError, socket.timeout)):
            return
        super().handle_error(request, client_address)


class ScanHandler(BaseHTTPRequestHandler):
    timeout = 20
    server_version = "GloriaFoodScanner/1.0"
    secret = ""
    dry_run = False
    lock = threading.Lock()

    def log_message(self, fmt, *args):
        # Keep the terminal readable: scans are logged by scan_core
        pass

    def _send(self, status, body, content_type="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, filename, content_type, extra_headers=None):
        try:
            with open(filename, "rb") as f:
                body = f.read()
        except OSError:
            return self._send(404, {"ok": False, "error": "Not found"})
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _manifest(self):
        """
        App manifest. The installed app keeps its own storage on iPhone, so the
        start link carries the key when the page asks with the right one.
        """
        query = self.path.split("?", 1)[1] if "?" in self.path else ""
        k = dict(p.split("=", 1) for p in query.split("&") if "=" in p).get("k", "")
        start = "/"
        if k and hmac.compare_digest(k, self.secret):
            start = "/?k=" + k
        return {
            "name": "China Sky Order Scanner",
            "short_name": "Scanner",
            "description": "Scan order tickets to mark them ready",
            "id": "/",
            "start_url": start,
            "scope": "/",
            "display": "standalone",
            "orientation": "portrait",
            "background_color": "#8b1b34",
            "theme_color": "#8b1b34",
            "icons": [
                {"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
                {"src": "/static/icon-maskable-512.png", "sizes": "512x512", "type": "image/png",
                 "purpose": "maskable"},
            ],
        }

    def _authorized(self):
        key = self.headers.get("X-Scan-Key", "")
        return bool(key) and hmac.compare_digest(key, self.secret)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            try:
                with open(PAGE_FILE, "rb") as f:
                    page = f.read()
            except OSError:
                return self._send(500, "scan_page.html is missing", "text/plain")
            return self._send(200, page, "text/html; charset=utf-8")
        if path == "/manifest.webmanifest":
            return self._send(200, self._manifest(), "application/manifest+json")
        if path == "/sw.js":
            return self._send_file(os.path.join(STATIC_DIR, "sw.js"), "text/javascript; charset=utf-8")
        if path in ("/ca.crt", "/china-sky-scanner-ca.crt"):
            return self._send_file(CA_DER_FILE, "application/x-x509-ca-cert",
                                   {"Content-Disposition": 'attachment; filename="china-sky-scanner.crt"'})
        if path.startswith("/static/"):
            name = os.path.basename(path)
            ext = os.path.splitext(name)[1]
            if name and ext in STATIC_TYPES:
                return self._send_file(os.path.join(STATIC_DIR, name), STATIC_TYPES[ext])
        if path == "/api/ping":
            if not self._authorized():
                return self._send(401, {"ok": False, "error": "Wrong or missing key"})
            return self._send(200, {"ok": True, "dry_run": self.dry_run})
        return self._send(404, {"ok": False, "error": "Not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path != "/api/scan":
            return self._send(404, {"ok": False, "error": "Not found"})
        if not self._authorized():
            return self._send(401, {"ok": False, "error": "Wrong or missing key"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 4096:
                raise ValueError("too large")
            data = json.loads(self.rfile.read(length) or b"{}")
            code = str(data.get("code", "")).strip()
            location = str(data.get("location", "")).strip()[:MAX_LOCATION_LEN]
        except Exception:
            return self._send(400, {"ok": False, "error": "Bad request"})

        order_id = order_codes.parse_scan_code(code)
        if order_id is None:
            return self._send(400, {"ok": False, "error": f"'{code[:30]}' is not an order number"})

        if self.dry_run:
            now_str = datetime.datetime.now().strftime("%-I:%M:%S %p")
            loc = f" at '{location}'" if location else ""
            print(f"[PhoneScanner] DRY RUN: would mark order #{order_id} READY{loc} ({now_str})")
            return self._send(200, {"ok": True, "order_id": order_id, "type": None,
                                    "found": True, "error": None, "shipday": None,
                                    "dry_run": True})

        import scan_core  # imported here so --dry-run works without secrets
        with self.lock:
            result = scan_core.mark_order_scanned(order_id, location, log_prefix="[PhoneScanner]")
        return self._send(200 if result["ok"] else 500, result)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def print_qr(url):
    try:
        import qrcode
        qr = qrcode.QRCode(border=1)
        qr.add_data(url)
        qr.make(fit=True)
        qr.print_ascii(invert=True)
    except Exception:
        pass


def main():
    parser = argparse.ArgumentParser(description="Phone camera scanner for GloriaFood orders")
    parser.add_argument("--port", type=int, default=8443, help="https port (default 8443)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Accept scans but do not write to the database (for testing)")
    args = parser.parse_args()

    os.makedirs(STATE_DIR, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    ips = local_ipv4_addresses()
    hostname = local_hostname()
    ensure_certificate(ips, hostname)
    secret = load_secret()

    ScanHandler.secret = secret
    ScanHandler.dry_run = args.dry_run

    httpd = QuietServer(("0.0.0.0", args.port), ScanHandler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(CERT_FILE, KEY_FILE)
    # Handshake in the request thread, so one slow phone can't block the others
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True,
                                   do_handshake_on_connect=False)

    host_for_link = ips[0] if ips else hostname
    url = f"https://{host_for_link}:{args.port}/#k={secret}"

    print("=" * 60)
    print("  GLORIAFOOD PHONE SCANNER" + ("  (DRY RUN - nothing is saved)" if args.dry_run else ""))
    print("=" * 60)
    print("  On a phone or tablet on the restaurant Wi-Fi, open:")
    print()
    print("    " + url)
    print()
    print(f"    (or https://{hostname}:{args.port}/#k={secret})")
    print("  or scan this QR code with the phone's camera app:")
    print_qr(url)
    print("  The phone will warn the connection is not private the")
    print("  first time: tap Show Details / Advanced and continue.")
    print("=" * 60)
    sys.stdout.flush()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[ScanServer] Stopped")


if __name__ == "__main__":
    main()
