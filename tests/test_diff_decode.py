"""SVN diff output mixes console-code-page paths with arbitrary file bytes.

A single invalid byte used to fail strict decoding of the whole 500 KB buffer,
turning every Chinese path into U+FFFD (and the grouped diff had no readable
file names). `_decode` now falls back line by line.

Run: python tests\\test_diff_decode.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import vs  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + (("  [" + str(detail) + "]") if detail else ""))
    if not ok:
        FAILS.append(name)


# GBK path (what svn.exe prints on a Chinese console), UTF-8 content, one bad byte.
raw = (
    b"Index: " + "中文目录/文件.txt".encode("gbk") + b"\n"
    b"===================================================================\n"
    b"--- " + "中文目录/文件.txt".encode("gbk") + b"\t(nonexistent)\n"
    b"+++ " + "中文目录/文件.txt".encode("gbk") + b"\t(revision 7)\n"
    b"@@ -0,0 +1 @@\n"
    + "+中文内容\n".encode("utf-8")
    + b"binary \xff tail\n"
)
text = vs._decode(raw)
check("GBK 路径按行解码", "中文目录/文件.txt" in text, text[:40])
check("UTF-8 内容按行解码", "中文内容" in text)
check("坏字节只影响本行", "binary" in text and "tail" in text)
check("没有整段替换", text.count("\ufffd") < 5, text.count("\ufffd"))

print(f"\n{'FAILED: ' + ', '.join(FAILS) if FAILS else 'ALL PASSED'}")
sys.exit(1 if FAILS else 0)
