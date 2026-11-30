"""Tiny reverse proxy used only for headless screenshots.

It forwards to the local VisualSVN Server and injects Basic credentials so a
headless browser does not have to answer the auth dialog. Development tool -
never deployed.
"""
import base64
import os
import http.client
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_upstream = os.environ.get("VSVSN_TEST_UPSTREAM", "127.0.0.1:80").split(":")
UPSTREAM = (_upstream[0], int(_upstream[1]))
USER = sys.argv[2] if len(sys.argv) > 2 else os.environ.get("VSVSN_TEST_ADMIN_USER", "svnadmin")
PASSWORD = sys.argv[3] if len(sys.argv) > 3 else os.environ.get("VSVSN_TEST_ADMIN_PASS", "")
AUTH = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
       "te", "trailers", "transfer-encoding", "upgrade", "host", "authorization"}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _proxy(self):
        if self.path.startswith("/__theme"):
            mode = "dark" if "dark" in self.path else "light"
            body = ("<script>try{localStorage.setItem('slk-console-theme','%s')}catch(e){}"
                    "location.replace('/admin/#/overview')</script>" % mode).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        headers["Authorization"] = AUTH
        headers["Host"] = "localhost"
        conn = http.client.HTTPConnection(*UPSTREAM, timeout=120)
        conn.request(self.command, self.path, body=body, headers=headers)
        resp = conn.getresponse()
        payload = resp.read()
        self.send_response(resp.status)
        for key, value in resp.getheaders():
            if key.lower() in {"connection", "transfer-encoding", "content-length", "keep-alive"}:
                continue
            if key.lower() == "location":
                value = value.replace("http://localhost", "").replace("http://127.0.0.1", "")
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)
        conn.close()

    do_GET = _proxy
    do_POST = _proxy
    do_PUT = _proxy
    do_DELETE = _proxy
    do_HEAD = _proxy
    do_PROPFIND = _proxy

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8899
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
