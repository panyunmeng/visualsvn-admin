"""Walk every view as a given user, capture errors and screenshots."""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from cdp import Browser  # noqa: E402

SHOTS = os.environ.get("VSVSN_TEST_SHOTS", r"C:\vsadmin\docs\walk")
ROUTES = [
    ("overview", "#/overview"),
    ("repos", "#/repos"),
    ("recycle", "#/recycle"),
    ("audit", "#/audit"),
    ("admins", "#/admins"),
    ("users", "#/users"),
    ("system", "#/system"),
    ("me", "#/me"),
    ("search", "#/search?q=demo"),
]


def main() -> None:
    base = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8899"
    label = sys.argv[2] if len(sys.argv) > 2 else "admin"
    port = int(sys.argv[3]) if len(sys.argv) > 3 else 9222
    os.makedirs(SHOTS, exist_ok=True)

    browser = Browser(port=port, profile=rf"C:\ProgramData\VisualSVN Server\dsh\cdp-{label}")
    browser.start()
    report = {"label": label, "views": [], "errors": []}
    try:
        for name, route in ROUTES:
            browser.clear_errors()
            browser.goto(f"{base}/admin/{route}", 2.6)
            try:
                browser.wait_for("#view *", 8)
            except Exception:
                pass
            browser.pump(0.6)
            path = os.path.join(SHOTS, f"{label}-{name}.png")
            browser.screenshot(path)
            info = {
                "view": name,
                "hash": browser.hash(),
                "title": browser.eval("document.title"),
                "cards": browser.eval("document.querySelectorAll('.metric-card').length"),
                "rows": browser.eval("document.querySelectorAll('table tbody tr').length"),
                "text": (browser.text("#view")[:160] or "").replace("\n", " "),
                "errors": browser.errors(),
            }
            report["views"].append(info)
            print(f"[{label}] {name:9} cards={info['cards']} rows={info['rows']} hash={info['hash']} "
                  f"errors={len(info['errors'])}")
            for err in info["errors"]:
                print("    !", err["kind"], err["text"][:180])
    finally:
        browser.close()

    out = os.path.join(SHOTS, f"{label}-report.json")
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    print("report:", out)


if __name__ == "__main__":
    main()
