"""告警 Webhook 回归（v0.1.1-rc12 / 迭代 #53）。

覆盖：创建/列表/删除、URL 与事件类型校验、按级别推送、发送状态记录、
停止后不再发送、权限边界。

Run:  python tests\\test_webhooks.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-hook-"))
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT)
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
(ROOT / "_data").mkdir(parents=True, exist_ok=True)
(ROOT / "_templates").mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"], "admins": [], "viewers": []}), encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import app as app_module  # noqa: E402
import store  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []
RECEIVED: list[dict] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:300]))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b"{}"
        try:
            RECEIVED.append(json.loads(body.decode("utf-8")))
        except ValueError:
            RECEIVED.append({"bad": True})
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")


def main() -> int:
    store.init()
    (ROOT / "htpasswd").write_text("admin:$apr1$a\nviewer1:$apr1$v\n", encoding="utf-8")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/hook"
    try:
        client = app_module.app.test_client()
        admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
        viewer = {"X-Remote-User": "viewer1", "X-VSVN-Console": "1"}

        created = client.post("/admin/api/webhooks",
                              json={"name": "运维群", "url": url, "event_type": "danger"},
                              headers=admin)
        payload = created.get_json() or {}
        webhook_id = payload.get("id") or ""
        check("创建 Webhook 成功", created.status_code == 200 and bool(webhook_id), payload)
        listing = client.get("/admin/api/webhooks", headers=admin).get_json() or {}
        check("列表包含 Webhook", any(item.get("id") == webhook_id
              for item in listing.get("items") or []), listing)
        bad_url = client.post("/admin/api/webhooks", json={"name": "x", "url": "ftp://x"},
                              headers=admin)
        check("非 http(s) URL 400", bad_url.status_code == 400, bad_url.status_code)
        bad_event = client.post("/admin/api/webhooks",
                                json={"name": "x", "url": url, "event_type": "info"},
                                headers=admin)
        check("非法事件类型 400", bad_event.status_code == 400, bad_event.status_code)
        denied = client.post("/admin/api/webhooks", json={"name": "x", "url": url},
                             headers=viewer)
        check("普通账号 403", denied.status_code == 403, denied.status_code)

        sent = app_module._fire_webhooks([{"level": "danger", "message": "磁盘满"}])
        check("danger 告警已推送", sent == 1 and len(RECEIVED) == 1,
              f"sent={sent} received={len(RECEIVED)}")
        check("推送内容含告警摘要", RECEIVED and RECEIVED[0].get("warnings")
              and RECEIVED[0]["warnings"][0].get("message") == "磁盘满", RECEIVED[:1])
        sent_warning = app_module._fire_webhooks([{"level": "warning", "message": "仅提醒"}])
        check("事件类型不匹配不推送", sent_warning == 0 and len(RECEIVED) == 1,
              f"sent={sent_warning} received={len(RECEIVED)}")
        hooks = store.list_alert_webhooks()
        check("记录发送状态", hooks and "HTTP 200" in (hooks[0].get("last_status") or ""),
              hooks[:1])

        removed = client.delete("/admin/api/webhooks/" + webhook_id, headers=admin)
        check("删除 Webhook", removed.status_code == 200, removed.status_code)
        sent_after = app_module._fire_webhooks([{"level": "danger", "message": "again"}])
        check("删除后不再推送", sent_after == 0, sent_after)
        _items, audit_total = store.query_audit(action="webhook", limit=10)
        check("创建/删除写审计", audit_total >= 2, audit_total)
    finally:
        server.shutdown()
        server.server_close()

    failed = [(n, d) for n, ok, d in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS " if ok else "FAIL ") + name + (("  [" + str(detail) + "]") if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)
    sys.exit(code)
