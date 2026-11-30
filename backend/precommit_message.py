"""提交消息前置检查 CLI（rc23）：复用 backend/commit_quality.py 的规则，不重写。

用法：python backend/precommit_message.py <message_file>
输出（stdout，UTF-8 JSON）：{"verdict": "low|ok", "rules": [...], "reasons": [...]}
异常时非零退出（调用方 fail-open 放行）。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import commit_quality  # noqa: E402


def main(argv: list[str]) -> int:
    if len(argv) >= 2:
        text = Path(argv[1]).read_text(encoding="utf-8", errors="replace")
    else:
        text = sys.stdin.read()
    result = commit_quality.evaluate_rules(text)
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(json.dumps({"verdict": result.get("verdict"),
                      "rules": result.get("rules") or [],
                      "reasons": result.get("reasons") or []},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
