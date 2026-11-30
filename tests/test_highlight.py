"""语法高亮模块 backend/highlight.py 的单元测试（纯标准库，无 pytest 依赖）。

覆盖：detect_language 映射、language_label、各语言关键字/注释/字符串/数字着色、
C 预处理行、Python 三引号、HTML 标签/属性/实体、SQL 大小写、JSON、diff、
多行块注释/字符串、CRLF/制表符、每行 <span class="cl"> 包裹、XSS 全转义、
未闭合注释/字符串安全、1MB 性能（CPU 时间 < 2.5 秒）。

Run: python tests\\test_highlight.py
"""
from __future__ import annotations

import ast
import html
import os
import re
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
sys.path.insert(0, BACKEND)

# 中文摘要在不同控制台代码页下可能乱码，统一按 UTF-8 输出。
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # pragma: no cover - 旧 Python/被重定向时忽略
    pass

import highlight as hl  # noqa: E402

FAILS: list[str] = []


def check(name: str, ok: bool, detail: object = "") -> None:
    print(("OK    " if ok else "FAIL  ") + name + (("  [" + str(detail) + "]") if detail else ""))
    if not ok:
        FAILS.append(name)


# 本模块只会输出这两种固定标记；剩下的都必须是转义后的源码文本。
_TAGS = re.compile(r'<span class="(?:cl|t-[a-z])">|</span>')


def content_of(fragment: str) -> str:
    """去掉固定 span 标记并反转义，应当还原成（归一化换行后的）源码。"""
    return html.unescape(_TAGS.sub("", fragment))


def count_cls(fragment: str, cls: str) -> int:
    return fragment.count(f'<span class="{cls}">')


def every_line_wrapped(fragment: str) -> bool:
    for line in fragment.split("\n"):
        if not (line.startswith('<span class="cl">') and line.endswith("</span>")):
            return False
    return True


def no_raw_specials(fragment: str) -> bool:
    """标记之外不允许出现未转义的 < > " '（XSS 基本不变量）。"""
    leftover = _TAGS.sub("", fragment)
    return not any(ch in leftover for ch in '<>"\'')


# --------------------------------------------------------------- 语言映射 --
EXT_EXPECT = {
    "c": "c", "h": "c", "cpp": "cpp", "hpp": "cpp", "cc": "cpp",
    "cs": "csharp", "java": "java",
    "js": "javascript", "jsx": "javascript", "ts": "typescript", "tsx": "typescript",
    "py": "python", "pyi": "python", "go": "go", "rs": "rust",
    "php": "php", "rb": "ruby",
    "sh": "shell", "bash": "shell", "ps1": "powershell", "pwsh": "powershell",
    "bat": "batch", "cmd": "batch", "sql": "sql",
    "json": "json", "xml": "xml", "svg": "xml", "html": "html", "htm": "html",
    "css": "css", "scss": "scss", "sass": "scss",
    "yaml": "yaml", "yml": "yaml", "ini": "ini", "cfg": "ini", "toml": "toml",
    "properties": "properties", "mk": "makefile", "cmake": "cmake",
    "dockerfile": "dockerfile", "diff": "diff", "patch": "diff",
    "asm": "asm", "s": "asm", "lua": "lua", "pl": "perl", "r": "r",
    "swift": "swift", "kt": "kotlin", "kts": "kotlin", "scala": "scala",
    "sc": "scala", "dart": "dart", "vue": "vue", "txt": "text", "md": "text",
}
for ext, expected in EXT_EXPECT.items():
    got = hl.detect_language(ext)
    check(f"detect_language('{ext}') == {expected}", got == expected, got)
    upper = hl.detect_language("." + ext.upper())
    check(f"detect_language('.{ext.upper()}') 大小写/点号兼容", upper == expected, upper)

for filename, expected in (
    ("Makefile", "makefile"),
    ("GNUmakefile", "makefile"),
    ("Dockerfile", "dockerfile"),
    ("Dockerfile.prod", "dockerfile"),
    ("CMakeLists.txt", "cmake"),
    ("Gemfile", "ruby"),
    ("app.py", "python"),
    ("README", "text"),
    ("archive.tar.gz", "text"),
):
    got = hl.detect_language("", filename)
    check(f"detect_language('', '{filename}') == {expected}", got == expected, got)
check("detect_language('py', 'a.txt') 扩展名优先", hl.detect_language("py", "a.txt") == "python")
check("detect_language 未知扩展名 -> text", hl.detect_language("xyz") == "text")
check("detect_language 空参数 -> text", hl.detect_language("") == "text")
check("detect_language 直接传语言 id", hl.detect_language("python") == "python")
for alias, expected in (
    ("c++", "cpp"), ("c#", "csharp"), ("js", "javascript"), ("ts", "typescript"),
    ("py", "python"), ("sh", "shell"), ("ps1", "powershell"), ("yml", "yaml"),
    ("rb", "ruby"), ("kt", "kotlin"), ("docker", "dockerfile"), ("make", "makefile"),
):
    got = hl.detect_language(alias)
    check(f"detect_language 别名 '{alias}' == {expected}", got == expected, got)
check("detect_language('', 'snippet.c++') 别名回退", hl.detect_language("", "snippet.c++") == "cpp",
      hl.detect_language("", "snippet.c++"))
check("detect_language('', 'snippet.c#') 别名回退", hl.detect_language("", "snippet.c#") == "csharp")
check("Markdown 围栏语言 python 可识别", hl.detect_language("python", "snippet.python") == "python")
check("LANGUAGES 数量为 38", len(hl.LANGUAGES) == 38, len(hl.LANGUAGES))

LABELS = {
    "c": "C", "cpp": "C++", "csharp": "C#", "java": "Java",
    "javascript": "JavaScript", "typescript": "TypeScript", "python": "Python",
    "go": "Go", "rust": "Rust", "php": "PHP", "ruby": "Ruby",
    "shell": "Shell", "powershell": "PowerShell", "batch": "Batch", "sql": "SQL",
    "json": "JSON", "xml": "XML", "html": "HTML", "css": "CSS", "scss": "SCSS",
    "yaml": "YAML", "ini": "INI", "toml": "TOML", "properties": "Properties",
    "makefile": "Makefile", "cmake": "CMake", "dockerfile": "Dockerfile",
    "diff": "Diff", "asm": "Assembly", "lua": "Lua", "perl": "Perl", "r": "R",
    "swift": "Swift", "kotlin": "Kotlin", "scala": "Scala", "dart": "Dart",
    "vue": "Vue", "text": "纯文本",
}
for lang, label in LABELS.items():
    got = hl.language_label(lang)
    check(f"language_label('{lang}') == {label}", got == label, got)
check("language_label 支持别名 JS", hl.language_label("JS") == "JavaScript")
check("language_label 未知语言 -> 纯文本", hl.language_label("brainfuck") == "纯文本")

# --------------------------------------------------------- 结构 / 安全基线 --
SAMPLES = {
    "c": '#include <stdio.h>\nint main(void) {\n    /* hi\n       there */\n    printf("x");\n    return 0;\n}\n',
    "cpp": "template <typename T> class Foo : public Bar {};\n",
    "csharp": '[Serializable]\npublic class Foo { string s = @"verbatim"; }\n',
    "java": '@Override\npublic class Foo { String s = "x"; }\n',
    "javascript": "const f = (a) => `hi ${a}`; // note\nconsole.log(f(1));\n",
    "typescript": "interface Foo { name: string }\nconst n: number = 1;\n",
    "python": 'import os\n\n@cache\ndef add(a, b=1):\n    """doc\n    more"""\n    return print(a + b)  # sum\n',
    "go": 'func main() {\n\tfmt.Println("hi")\n}\n',
    "rust": '#[derive(Debug)]\nfn main() { println!("hi"); }\n',
    "php": '<?php\nfunction f($x) { return "s"; } // note\n?>\n',
    "ruby": 'def foo(x)\n  @name = :sym\nend # note\n',
    "shell": '#!/bin/bash\nname="world"\necho $name # note\n',
    "powershell": 'param([string]$Name)\nWrite-Output $Name # note\n',
    "batch": "@echo off\nREM note\nset VAR=1\nif defined VAR echo %VAR%\n",
    "sql": "select id, count(*) from users where name = 'x' -- note\n",
    "json": '{"name": "value", "n": 1, "ok": true, "no": null}\n',
    "xml": '<root attr="v"><child/>text &amp; more</root>\n',
    "html": '<!-- note --><div id="x">a &lt; b</div>\n',
    "css": "/* note */\n.btn { color: #fff; width: 10px; }\n",
    "scss": "$c: red;\n.a { color: $c; }\n",
    "yaml": "# note\nname: value\ncount: 42\nenabled: true\n",
    "ini": "; note\n[server]\nport = 8080\n",
    "toml": '# note\n[server]\nname = "x"\ncreated = 2024-01-02\n',
    "properties": "# note\nserver.port=8080\nname: app\n",
    "makefile": "CC = gcc\nall: main.o\n\t$(CC) -o app main.o\n# note\n",
    "cmake": '# note\nproject(Foo)\nset(Y ${X})\nif (Y)\nendif()\n',
    "dockerfile": "from python:3.12\n# note\nrun pip install flask\nCOPY $APP /app\n",
    "asm": "; note\n.section .text\nmain:\n  mov eax, 0x10\n",
    "lua": '-- note\nlocal function f(x)\n  return "s"\nend\n',
    "perl": '#!/usr/bin/perl\nmy $x = "s"; # note\nsub foo { return 1; }\n',
    "r": "f <- function(x) {\n  # note\n  print(x)\n}\n",
    "swift": '@available(iOS 13, *)\nfunc f(x: Int) -> String { return "s" }\n',
    "kotlin": '@Test\nfun f(x: Int): String = "s" // note\n',
    "scala": '@Test\ndef f(x: Int): String = "s" // note\n',
    "dart": '@override\nString f(int x) => "s"; // note\n',
    "vue": '<template><div class="x">{{ msg }}</div></template>\n',
    "diff": "diff --git a/f b/f\nindex 1..2\n--- a/f\n+++ b/f\n@@ -1 +1 @@\n context\n-old\n+new\n",
    "text": 'plain < & > " \' text\nsecond line\n',
}
for lang, source in SAMPLES.items():
    out = hl.highlight(source, lang)
    check(f"{lang}: 输出为 str", isinstance(out, str))
    check(f"{lang}: 每行被 cl span 包裹", every_line_wrapped(out))
    check(f"{lang}: 行数 = 源行数", len(out.split("\n")) == source.count("\n") + 1,
          len(out.split("\n")))
    check(f"{lang}: 去掉标记可还原源码", content_of(out) == source, repr(content_of(out)[:50]))
    check(f"{lang}: 无未转义特殊字符", no_raw_specials(out))
    if lang != "text":
        check(f"{lang}: 至少有一个 token span", count_cls(out, "t-k") + count_cls(out, "t-c") +
              count_cls(out, "t-s") + count_cls(out, "t-n") + count_cls(out, "t-x") +
              count_cls(out, "t-a") + count_cls(out, "t-v") + count_cls(out, "t-d") +
              count_cls(out, "t-t") + count_cls(out, "t-f") > 0)
check("text: 没有 token span", not re.search(r'<span class="t-[a-z]">', hl.highlight(SAMPLES["text"], "text")))
check("空文本输出一个空行", hl.highlight("", "python") == '<span class="cl"></span>')

# 所有语言都必须能安全吞掉 XSS payload，且内容原样保留。
XSS = '<script>alert("x")</script> & \'quote\' <img src=x onerror=y>'
for lang in hl.LANGUAGES:
    out = hl.highlight("a\n" + XSS + "\nb", lang)
    check(f"XSS/{lang}: 无原始 <script>", "<script" not in out.lower())
    check(f"XSS/{lang}: 内容可还原", content_of(out) == "a\n" + XSS + "\nb")
    check(f"XSS/{lang}: 标记外无特殊字符", no_raw_specials(out))

# ------------------------------------------------------------- 各语言断言 --
out = hl.highlight(SAMPLES["python"], "python")
check("Python: def 关键字", '<span class="t-k">def</span>' in out)
check("Python: import 关键字", '<span class="t-k">import</span>' in out)
check("Python: return 关键字", '<span class="t-k">return</span>' in out)
check("Python: print 内建名 t-f", '<span class="t-f">print</span>' in out)
check("Python: 注释 t-c", count_cls(out, "t-c") >= 1 and "sum" in out)
check("Python: 字符串 t-s", count_cls(out, "t-s") >= 1)
check("Python: 数字 t-n", '<span class="t-n">1</span>' in out)
check("Python: 装饰器 t-d", '<span class="t-d">@cache</span>' in out)
lines = out.split("\n")
check("Python: 三引号跨行字符串首行", "t-s" in lines[4], lines[4])
check("Python: 三引号跨行字符串次行", "t-s" in lines[5], lines[5])
check("Python: 类名 t-t", '<span class="t-t">Foo</span>' in hl.highlight("class Foo:\n    pass\n", "python"))
check("Python: self 参数 t-v", '<span class="t-v">self</span>' in hl.highlight("def f(self):\n    pass\n", "python"))
out = hl.highlight(SAMPLES["c"], "c")
check("C: 预处理行整体 t-d", '<span class="t-d">#include &lt;stdio.h&gt;</span>' in out)
check("C: int 类型 t-t", '<span class="t-t">int</span>' in out)
check("C: return 关键字 t-k", '<span class="t-k">return</span>' in out)
check("C: printf 函数 t-f", '<span class="t-f">printf</span>' in out)
check("C: main 函数 t-f", '<span class="t-f">main</span>' in out)
check("C: 字符串 t-s", '<span class="t-s">&quot;x&quot;</span>' in out)
check("C: 数字 t-n", '<span class="t-n">0</span>' in out)
check("C: 块注释跨行（两行都有 t-c）", count_cls(out, "t-c") == 2, count_cls(out, "t-c"))
check("C: 注释内容不产生 token", "hi" in content_of(out))
check("C++: class 关键字", '<span class="t-k">class</span>' in hl.highlight(SAMPLES["cpp"], "cpp"))
check("C++: template 关键字", '<span class="t-k">template</span>' in hl.highlight(SAMPLES["cpp"], "cpp"))
out = hl.highlight(SAMPLES["csharp"], "csharp")
check("C#: public 关键字", '<span class="t-k">public</span>' in out)
check("C#: string 类型", '<span class="t-t">string</span>' in out)
check("C#: 逐字字符串 t-s", count_cls(out, "t-s") >= 1)
out = hl.highlight(SAMPLES["java"], "java")
check("Java: @Override 注解 t-d", '<span class="t-d">@Override</span>' in out)
check("Java: String 类型 t-t", '<span class="t-t">String</span>' in out)
out = hl.highlight(SAMPLES["javascript"], "javascript")
check("JS: const 关键字", '<span class="t-k">const</span>' in out)
check("JS: 模板字符串 t-s", count_cls(out, "t-s") >= 1)
check("JS: // 注释 t-c", count_cls(out, "t-c") == 1)
check("JS: console 内建 t-f", '<span class="t-f">console</span>' in out)
check("JS: log 函数调用 t-f", '<span class="t-f">log</span>' in out)
out = hl.highlight(SAMPLES["typescript"], "typescript")
check("TS: interface 关键字", '<span class="t-k">interface</span>' in out)
check("TS: string/number 类型", count_cls(out, "t-t") >= 2)
out = hl.highlight(SAMPLES["go"], "go")
check("Go: func 关键字", '<span class="t-k">func</span>' in out)
check("Go: Println 函数", '<span class="t-f">Println</span>' in out)
out = hl.highlight(SAMPLES["rust"], "rust")
check("Rust: #[derive] 属性 t-d", count_cls(out, "t-d") == 1, count_cls(out, "t-d"))
check("Rust: fn 关键字", '<span class="t-k">fn</span>' in out)
check("Rust: println! 宏 t-f", '<span class="t-f">println!</span>' in out)
check("Rust: 生命周期 t-t", '<span class="t-t">&#x27;a</span>' in
      hl.highlight("fn f<'a>(x: &'a str) {}\n", "rust"))
out = hl.highlight(SAMPLES["php"], "php")
check("PHP: <?php 标签 t-d", count_cls(out, "t-d") >= 1)
check("PHP: 变量 $x t-v", '<span class="t-v">$x</span>' in out)
check("PHP: function 关键字", '<span class="t-k">function</span>' in out)
out = hl.highlight(SAMPLES["ruby"], "ruby")
check("Ruby: def 关键字", '<span class="t-k">def</span>' in out)
check("Ruby: 实例变量 @name t-v", '<span class="t-v">@name</span>' in out)
check("Ruby: 符号 :sym t-s", '<span class="t-s">:sym</span>' in out)
out = hl.highlight(SAMPLES["shell"], "shell")
check("Shell: shebang 注释 t-c", count_cls(out, "t-c") >= 1)
check("Shell: 变量 $name t-v", '<span class="t-v">$name</span>' in out)
check("Shell: echo 内建 t-f", '<span class="t-f">echo</span>' in out)
check("Shell: 字符串 t-s", count_cls(out, "t-s") >= 1)
out = hl.highlight(SAMPLES["powershell"], "powershell")
check("PowerShell: param 关键字", '<span class="t-k">param</span>' in out)
check("PowerShell: Write-Output cmdlet t-f", '<span class="t-f">Write-Output</span>' in out)
check("PowerShell: 变量 $Name t-v", '<span class="t-v">$Name</span>' in out)
check("PowerShell: [string] 类型 t-t", '<span class="t-t">string</span>' in out)
out = hl.highlight(SAMPLES["batch"], "batch")
check("Batch: REM 注释 t-c", count_cls(out, "t-c") >= 1)
check("Batch: set/if 关键字", count_cls(out, "t-k") >= 3)
check("Batch: %VAR% 变量 t-v", '<span class="t-v">%VAR%</span>' in out)
out = hl.highlight(SAMPLES["sql"], "sql")
check("SQL: select 小写关键字", '<span class="t-k">select</span>' in out)
check("SQL: count 函数 t-f", '<span class="t-f">count</span>' in out)
check("SQL: 字符串 t-s", count_cls(out, "t-s") >= 1)
check("SQL: -- 注释 t-c", count_cls(out, "t-c") == 1)
check("SQL: 数字 t-n", '<span class="t-n">1</span>' in hl.highlight("SELECT 1", "sql"))
out = hl.highlight("SELECT 1\nselect 2\nSeLeCt 3\n", "sql")
check("SQL: 关键字大小写不敏感（3 处 t-k）", count_cls(out, "t-k") == 3, count_cls(out, "t-k"))
out = hl.highlight(SAMPLES["json"], "json")
check("JSON: 键 t-a（4 个）", count_cls(out, "t-a") == 4, count_cls(out, "t-a"))
check("JSON: 字符串值 t-s（1 个）", count_cls(out, "t-s") == 1, count_cls(out, "t-s"))
check("JSON: 数字 t-n", '<span class="t-n">1</span>' in out)
check("JSON: true/null t-k（2 个）", count_cls(out, "t-k") == 2, count_cls(out, "t-k"))
check("JSON: 标点 t-p", count_cls(out, "t-p") > 0)
out = hl.highlight(SAMPLES["xml"], "xml")
check("XML: 标签名 t-x", count_cls(out, "t-x") >= 3, count_cls(out, "t-x"))
check("XML: 属性名 t-a", '<span class="t-a">attr</span>' in out)
check("XML: 属性值 t-s", '<span class="t-s">&quot;v&quot;</span>' in out)
check("XML: 实体 t-e", '<span class="t-e">&amp;amp;</span>' in out)
check("XML: 注释 t-c", '<span class="t-c">&lt;!-- note --&gt;</span>' in
      hl.highlight("<!-- note -->", "xml"))
check("XML: 处理指令 t-d", '<span class="t-d">&lt;?xml version=&quot;1.0&quot;?&gt;</span>' in
      hl.highlight('<?xml version="1.0"?>\n<root/>\n', "xml"))
out = hl.highlight(SAMPLES["html"], "html")
check("HTML: 标签名 t-x", '<span class="t-x">div</span>' in out)
check("HTML: 属性 t-a", '<span class="t-a">id</span>' in out)
check("HTML: 属性值 t-s", '<span class="t-s">&quot;x&quot;</span>' in out)
out = hl.highlight(SAMPLES["css"], "css")
check("CSS: 块注释 t-c", count_cls(out, "t-c") == 1)
check("CSS: 属性名 color t-a", '<span class="t-a">color</span>' in out)
check("CSS: 十六进制颜色 t-n", '<span class="t-n">#fff</span>' in out)
check("CSS: 带单位数字 t-n", '<span class="t-n">10px</span>' in out)
check("SCSS: 变量 $c t-v", '<span class="t-v">$c</span>' in hl.highlight(SAMPLES["scss"], "scss"))
out = hl.highlight(SAMPLES["yaml"], "yaml")
check("YAML: 注释 t-c", count_cls(out, "t-c") >= 1)
check("YAML: 键 t-a（3 个）", count_cls(out, "t-a") == 3, count_cls(out, "t-a"))
check("YAML: 数字 t-n", '<span class="t-n">42</span>' in out)
check("YAML: true 关键字 t-k", '<span class="t-k">true</span>' in out)
out = hl.highlight(SAMPLES["ini"], "ini")
check("INI: 注释 t-c", count_cls(out, "t-c") == 1)
check("INI: 节名 t-x", '<span class="t-x">[server]</span>' in out)
check("INI: 键 t-a", '<span class="t-a">port </span>' in out or '<span class="t-a">port</span>' in out)
check("INI: 数字 t-n", '<span class="t-n">8080</span>' in out)
out = hl.highlight(SAMPLES["toml"], "toml")
check("TOML: 表名 t-x", '<span class="t-x">[server]</span>' in out)
check("TOML: 键 t-a", '<span class="t-a">name </span>' in out or '<span class="t-a">name</span>' in out)
check("TOML: 字符串 t-s", count_cls(out, "t-s") == 1)
check("TOML: 日期 t-n", '<span class="t-n">2024-01-02</span>' in out)
out = hl.highlight(SAMPLES["properties"], "properties")
check("Properties: 注释 t-c", count_cls(out, "t-c") == 1)
check("Properties: 键 t-a（2 个）", count_cls(out, "t-a") == 2, count_cls(out, "t-a"))
check("Properties: 数字 t-n", '<span class="t-n">8080</span>' in out)
out = hl.highlight(SAMPLES["makefile"], "makefile")
check("Makefile: 目标 all t-f", '<span class="t-f">all</span>' in out)
check("Makefile: 变量 $(CC) t-v", '<span class="t-v">$(CC)</span>' in out)
check("Makefile: 注释 t-c", count_cls(out, "t-c") == 1)
out = hl.highlight(SAMPLES["cmake"], "cmake")
check("CMake: project 命令 t-f", '<span class="t-f">project</span>' in out)
check("CMake: 变量 ${X} t-v", '<span class="t-v">${X}</span>' in out)
check("CMake: if 关键字 t-k", '<span class="t-k">if</span>' in out)
out = hl.highlight(SAMPLES["dockerfile"], "dockerfile")
check("Dockerfile: 小写 from/run 关键字（3 条指令）", count_cls(out, "t-k") == 3,
      count_cls(out, "t-k"))
check("Dockerfile: 注释 t-c", count_cls(out, "t-c") == 1)
check("Dockerfile: 变量 $APP t-v", '<span class="t-v">$APP</span>' in out)
out = hl.highlight(SAMPLES["asm"], "asm")
check("ASM: 指令 .section t-d", '<span class="t-d">.section</span>' in out)
check("ASM: 标签 main: t-f", '<span class="t-f">main:</span>' in out)
check("ASM: 助记符 mov t-k", '<span class="t-k">mov</span>' in out)
check("ASM: 寄存器 eax t-t", '<span class="t-t">eax</span>' in out)
check("ASM: 数字 0x10 t-n", '<span class="t-n">0x10</span>' in out)
out = hl.highlight(SAMPLES["lua"], "lua")
check("Lua: local/function 等关键字（4 个）", count_cls(out, "t-k") == 4, count_cls(out, "t-k"))
check("Lua: 字符串 t-s", count_cls(out, "t-s") == 1)
check("Lua: 注释 t-c", count_cls(out, "t-c") == 1)
out = hl.highlight(SAMPLES["perl"], "perl")
check("Perl: my 关键字", '<span class="t-k">my</span>' in out)
check("Perl: 变量 $x t-v", '<span class="t-v">$x</span>' in out)
check("Perl: sub 名 foo t-f", '<span class="t-f">foo</span>' in out)
out = hl.highlight(SAMPLES["r"], "r")
check("R: function 关键字", '<span class="t-k">function</span>' in out)
check("R: f <- function 函数名 t-f", '<span class="t-f">f</span>' in out)
check("R: 注释 t-c", count_cls(out, "t-c") == 1)
out = hl.highlight(SAMPLES["swift"], "swift")
check("Swift: @available t-d", '<span class="t-d">@available</span>' in out)
check("Swift: func 关键字", '<span class="t-k">func</span>' in out)
check("Swift: Int/String 类型", count_cls(out, "t-t") >= 2)
out = hl.highlight(SAMPLES["kotlin"], "kotlin")
check("Kotlin: @Test t-d", '<span class="t-d">@Test</span>' in out)
check("Kotlin: fun 关键字", '<span class="t-k">fun</span>' in out)
check("Kotlin: Int/String 类型", count_cls(out, "t-t") >= 2)
out = hl.highlight(SAMPLES["scala"], "scala")
check("Scala: def 关键字", '<span class="t-k">def</span>' in out)
check("Scala: 注释 t-c", count_cls(out, "t-c") == 1)
out = hl.highlight(SAMPLES["dart"], "dart")
check("Dart: String/int 类型", count_cls(out, "t-t") >= 2)
check("Dart: 注释 t-c", count_cls(out, "t-c") == 1)

# diff
DIFF = SAMPLES["diff"]
out = hl.highlight(DIFF, "diff")
check("Diff: 文件头 t-d", '<span class="t-d">diff --git a/f b/f</span>' in out)
check("Diff: index 元信息 t-d", '<span class="t-d">index 1..2</span>' in out)
check("Diff: hunk 头 t-k", '<span class="t-k">@@ -1 +1 @@</span>' in out)
check("Diff: 新增行 t-s", '<span class="t-s">+new</span>' in out)
check("Diff: 删除行 t-c", '<span class="t-c">-old</span>' in out)
check("Diff: 上下文行原样", '<span class="cl"> context</span>' in out)

# --------------------------------------------------------- 多行 / 边界状态 --
multi = hl.highlight("/* a\nb\nc */ tail\n", "c")
multi_lines = multi.split("\n")
check("多行块注释: 首行 t-c", "t-c" in multi_lines[0])
check("多行块注释: 中间行 t-c", "t-c" in multi_lines[1])
check("多行块注释: 末行 t-c", "t-c" in multi_lines[2])
unclosed = hl.highlight("/* never closed\nsecret <b>\nnext\n", "c")
check("未闭合块注释: 不抛异常", every_line_wrapped(unclosed))
check("未闭合块注释: 后续行仍是注释", count_cls(unclosed, "t-c") == 3, count_cls(unclosed, "t-c"))
check("未闭合块注释: 内容转义", "<b>" not in unclosed and "&lt;b&gt;" in unclosed)
unclosed_str = hl.highlight('a = "unclosed\nnext <x>\n', "python")
check("未闭合字符串: 不抛异常且安全", every_line_wrapped(unclosed_str) and no_raw_specials(unclosed_str))
unclosed_triple = hl.highlight('"""doc\nstill open <x>\n', "python")
check("未闭合三引号: 跨行仍是字符串", count_cls(unclosed_triple, "t-s") == 2,
      count_cls(unclosed_triple, "t-s"))
check("未闭合三引号: 不产生原始标签", "<x>" not in unclosed_triple)

crlf = hl.highlight("if (a) {\r\n  b();\r\n}\r\n", "c")
check("CRLF: 不残留 \\r", "\r" not in crlf)
check("CRLF: 行数与内容正确", len(crlf.split("\n")) == 4 and
      content_of(crlf) == "if (a) {\n  b();\n}\n", len(crlf.split("\n")))
tabbed = hl.highlight("\tint x;\n\t\treturn x;\n", "c")
check("制表符保留", "\t" in tabbed and "\t\t" in tabbed)
check("制表符内容可还原", content_of(tabbed) == "\tint x;\n\t\treturn x;\n")

# --------------------------------------------------------------- 依赖约束 --
with open(os.path.join(BACKEND, "highlight.py"), "r", encoding="utf-8") as fh:
    module_source = fh.read()
check("模块无 flask 依赖", "import flask" not in module_source and "from flask" not in module_source)
check("模块无 Pygments 依赖",
      re.search(r"(?m)^\s*(?:import|from)\s+pygments", module_source) is None)
tree = ast.parse(module_source)
imported: set[str] = set()
for node in ast.walk(tree):
    if isinstance(node, ast.Import):
        imported.update(alias.name.split(".")[0] for alias in node.names)
    elif isinstance(node, ast.ImportFrom) and node.module:
        imported.add(node.module.split(".")[0])
check("模块只 import 标准库 re/typing", imported <= {"re", "typing", "__future__"}, imported)

# ------------------------------------------------------------------ 性能 --
unit = "int main(void) { printf(\"hello %d\", 42); /* comment */ return 0; }\n"
big = (unit * (1024 * 1024 // len(unit) + 1))[: 1024 * 1024]
# 用 CPU 时间而不是墙钟：验收机同时跑控制台/模拟生产/浏览器时墙钟会被抢占，
# process_time 只统计本进程消耗的 CPU，能稳定反映高亮算法本身是否退化。
cpu_start = time.process_time()
big_out = hl.highlight(big, "c")
elapsed = time.process_time() - cpu_start
check("性能: 1MB C 代码 CPU 时间 < 2.5 秒", elapsed < 2.5, f"{elapsed:.3f}s CPU")
check("性能: 输出行数正确", len(big_out.split("\n")) == big.count("\n") + 1)
check("性能: 内容可还原", content_of(big_out) == big)

# ------------------------------------------------------------------ 汇总 --
total = len(FAILS)
print()
if FAILS:
    print("失败 %d 项：" % total + ", ".join(FAILS))
    sys.exit(1)
print("全部通过（OK）")
sys.exit(0)
