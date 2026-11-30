"""Server-side syntax highlighting for the repository preview page.

The preview page is rendered by Flask with a strict CSP (there is no
``script-src`` at all), so highlighting has to happen on the server.  This
module is pure standard library: it cannot depend on Pygments, because the
production machine only ships the Python standard library plus the vendored
Flask/waitress packages.

Public API::

    detect_language(ext, filename="")  -> language id ("text" when unknown)
    highlight(text, language)          -> HTML fragment
    language_label(language)           -> human readable name

Output format: every source line is wrapped in ``<span class="cl">...</span>``
and lines are joined with a literal newline.  Tokens use these classes::

    t-k keyword                t-t type                 t-f function / builtin
    t-s string                 t-c comment              t-n number
    t-v variable / parameter   t-a attribute            t-x tag
    t-e entity                 t-d decorator / preprocessor
    t-p punctuation

Everything from the source is HTML-escaped (``& < > " '``), so a preview can
never inject markup.  Block comments and multi-line strings keep their state
across lines, and an unclosed block comment/string simply stays escaped until
the end of the file (it never raises and never emits raw markup).
"""
from __future__ import annotations

import re
from typing import Iterable, Iterator

# ---------------------------------------------------------------- token 类 --
# 组名去掉数字后缀后查这张表，得到 span 的 class。
_TOKEN_CLASS: dict[str, str] = {
    "cmt": "t-c",   # 注释
    "str": "t-s",   # 字符串
    "kw": "t-k",    # 关键字
    "ty": "t-t",    # 类型 / 内置类型
    "fn": "t-f",    # 函数 / 内建名
    "num": "t-n",   # 数字
    "var": "t-v",   # 变量 / 参数
    "attr": "t-a",  # 属性 / 特性
    "tag": "t-x",   # 标签
    "ent": "t-e",   # 实体
    "dec": "t-d",   # 装饰器 / 预处理
    "pun": "t-p",   # 标点
}

# 转义表：预览页是服务器端拼 HTML，用户内容一律转义。
_ESCAPE = str.maketrans({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#x27;",
})

_GROUP_DIGITS = re.compile(r"\d+$")


def _esc(text: str) -> str:
    return text.translate(_ESCAPE)


# --------------------------------------------------------------- 语言清单 --
# detect_language 只会返回这些 id；未知一律 "text"。
LANGUAGES: tuple[str, ...] = (
    "c", "cpp", "csharp", "java", "javascript", "typescript", "python", "go",
    "rust", "php", "ruby", "shell", "powershell", "batch", "sql", "json",
    "xml", "html", "css", "scss", "yaml", "ini", "toml", "properties",
    "makefile", "cmake", "dockerfile", "diff", "asm", "lua", "perl", "r",
    "swift", "kotlin", "scala", "dart", "vue", "text",
)
_LANGUAGE_IDS = frozenset(LANGUAGES)

_LABELS: dict[str, str] = {
    "c": "C",
    "cpp": "C++",
    "csharp": "C#",
    "java": "Java",
    "javascript": "JavaScript",
    "typescript": "TypeScript",
    "python": "Python",
    "go": "Go",
    "rust": "Rust",
    "php": "PHP",
    "ruby": "Ruby",
    "shell": "Shell",
    "powershell": "PowerShell",
    "batch": "Batch",
    "sql": "SQL",
    "json": "JSON",
    "xml": "XML",
    "html": "HTML",
    "css": "CSS",
    "scss": "SCSS",
    "yaml": "YAML",
    "ini": "INI",
    "toml": "TOML",
    "properties": "Properties",
    "makefile": "Makefile",
    "cmake": "CMake",
    "dockerfile": "Dockerfile",
    "diff": "Diff",
    "asm": "Assembly",
    "lua": "Lua",
    "perl": "Perl",
    "r": "R",
    "swift": "Swift",
    "kotlin": "Kotlin",
    "scala": "Scala",
    "dart": "Dart",
    "vue": "Vue",
    "text": "纯文本",
}

# 扩展名（小写、不带点）到语言 id。
_EXT_LANGUAGE: dict[str, str] = {
    "c": "c",
    "h": "c",
    "cpp": "cpp", "cxx": "cpp", "cc": "cpp", "hpp": "cpp", "hxx": "cpp",
    "hh": "cpp", "ipp": "cpp", "ino": "cpp",
    "cs": "csharp",
    "java": "java",
    "js": "javascript", "mjs": "javascript", "cjs": "javascript", "jsx": "javascript",
    "ts": "typescript", "tsx": "typescript", "mts": "typescript", "cts": "typescript",
    "py": "python", "pyw": "python", "pyi": "python",
    "go": "go",
    "rs": "rust",
    "php": "php", "phtml": "php", "php5": "php",
    "rb": "ruby", "rake": "ruby", "gemspec": "ruby",
    "sh": "shell", "bash": "shell", "zsh": "shell", "ksh": "shell", "fish": "shell",
    "ps1": "powershell", "psm1": "powershell", "psd1": "powershell", "pwsh": "powershell",
    "bat": "batch", "cmd": "batch",
    "sql": "sql",
    "json": "json", "jsonc": "json", "geojson": "json", "webmanifest": "json",
    "xml": "xml", "xsd": "xml", "xsl": "xml", "xslt": "xml", "svg": "xml",
    "plist": "xml", "wsdl": "xml", "csproj": "xml", "xaml": "xml", "rss": "xml",
    "atom": "xml", "vcxproj": "xml", "props": "xml", "targets": "xml",
    "html": "html", "htm": "html", "xhtml": "html", "shtml": "html",
    "css": "css",
    "scss": "scss", "sass": "scss", "less": "scss",
    "yaml": "yaml", "yml": "yaml",
    "ini": "ini", "cfg": "ini", "conf": "ini", "cnf": "ini", "inf": "ini",
    "toml": "toml",
    "properties": "properties", "env": "properties",
    "mk": "makefile", "mak": "makefile",
    "cmake": "cmake",
    "dockerfile": "dockerfile", "containerfile": "dockerfile",
    "diff": "diff", "patch": "diff",
    "asm": "asm", "s": "asm", "nasm": "asm", "inc": "asm",
    "lua": "lua",
    "pl": "perl", "pm": "perl", "t": "perl",
    "r": "r",
    "swift": "swift",
    "kt": "kotlin", "kts": "kotlin",
    "scala": "scala", "sc": "scala",
    "dart": "dart",
    "vue": "vue",
    "txt": "text", "md": "text", "markdown": "text", "log": "text",
    "csv": "text", "tsv": "text",
}

# 没有扩展名（或扩展名无法判断）时按文件名判断。
_FILE_LANGUAGE: dict[str, str] = {
    "makefile": "makefile", "gnumakefile": "makefile", "bsdmakefile": "makefile",
    "dockerfile": "dockerfile", "containerfile": "dockerfile",
    "cmakelists.txt": "cmake",
    "gemfile": "ruby", "rakefile": "ruby", "vagrantfile": "ruby", "guardfile": "ruby",
    "go.mod": "go", "go.sum": "go",
    "pipfile": "toml",
}
_FILE_PREFIX_LANGUAGE: tuple[tuple[str, str], ...] = (
    ("dockerfile", "dockerfile"),
    ("containerfile", "dockerfile"),
    ("cmakelists", "cmake"),
    ("makefile", "makefile"),
    ("gnumakefile", "makefile"),
)

_ALIASES: dict[str, str] = {
    "c++": "cpp", "cplusplus": "cpp", "cxx": "cpp",
    "c#": "csharp", "cs": "csharp",
    "js": "javascript", "mjs": "javascript", "cjs": "javascript", "jsx": "javascript",
    "ts": "typescript", "tsx": "typescript",
    "py": "python", "python3": "python",
    "golang": "go", "rs": "rust",
    "sh": "shell", "bash": "shell", "zsh": "shell", "console": "shell",
    "ps1": "powershell", "pwsh": "powershell", "ps": "powershell",
    "bat": "batch", "cmd": "batch",
    "yml": "yaml",
    "htm": "html",
    "sass": "scss", "less": "scss",
    "rb": "ruby",
    "pl": "perl",
    "docker": "dockerfile", "container": "dockerfile",
    "make": "makefile", "mk": "makefile",
    "nasm": "asm", "assembly": "asm",
    "kts": "kotlin",
    "sc": "scala",
    "plaintext": "text", "plain": "text", "txt": "text", "none": "text",
}


def _normalize_language(language: str) -> str:
    """把调用方传来的语言名/别名归一化为 LANGUAGES 里的 id。"""
    key = (language or "").strip().lower()
    if key.startswith("."):
        key = key[1:]
    key = _ALIASES.get(key, key)
    return key if key in _LANGUAGE_IDS else "text"


def detect_language(ext: str, filename: str = "") -> str:
    """根据扩展名/文件名返回语言 id；无法识别时返回 "text"。

    ``ext`` 可以带点（".py"）也可以不带（"py"）；``filename`` 用于识别
    ``Makefile``、``Dockerfile``、``CMakeLists.txt`` 这类没有扩展名的文件。
    """
    suffix = (ext or "").strip().lower()
    if suffix.startswith("."):
        suffix = suffix[1:]
    if suffix:
        language = _EXT_LANGUAGE.get(suffix) or _ALIASES.get(suffix)
        if language:
            return language
        # 允许直接传语言 id（例如 detect_language("python")）。
        if suffix in _LANGUAGE_IDS:
            return suffix
    base = (filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip().lower()
    if base:
        language = _FILE_LANGUAGE.get(base)
        if language:
            return language
        for prefix, candidate in _FILE_PREFIX_LANGUAGE:
            if base.startswith(prefix):
                return candidate
        if "." in base:
            inner = base.rsplit(".", 1)[-1]
            language = _EXT_LANGUAGE.get(inner) or _ALIASES.get(inner)
            if language:
                return language
    return "text"


def language_label(language: str) -> str:
    """返回预览页标题用的展示名（未知语言显示「纯文本」）。"""
    return _LABELS.get(_normalize_language(language), _LABELS["text"])


# --------------------------------------------------------- 通用词法构件 --
# 数字：十进制/十六进制/二进制/八进制，允许下划线分隔与常见后缀。
_NUMBER = (
    r"\b(?:0[xX][0-9a-fA-F](?:_?[0-9a-fA-F])*"
    r"|0[bB][01](?:_?[01])*"
    r"|0[oO][0-7](?:_?[0-7])*"
    r"|\d(?:_?\d)*(?:\.\d(?:_?\d)*)?(?:[eE][+-]?\d+)?)"
    r"(?:[uUlLfFdD]+)?\b"
)

_PUNCT = r"[{}()\[\];,.:?+\-*/%=<>!&|^~\\]+"

_DOUBLE = r'"(?:\\.|[^"\\\n])*"?'
_SINGLE = r"'(?:\\.|[^'\\\n])*'?"
_TRIPLE_DOUBLE = r'"""(?:[\s\S]*?)(?:"""|\Z)'
_TRIPLE_SINGLE = r"'''(?:[\s\S]*?)(?:'''|\Z)"
_BACKTICK = r"`(?:\\[\s\S]|[^`\\])*(?:`|\Z)"

_C_BLOCK = r"/\*[\s\S]*?(?:\*/|\Z)"
_CPP_PREPROC = r"^[ \t]*#[^\n]*"
_DECORATOR = r"@[A-Za-z_][\w.]*"


def _word_pattern(words: Iterable[str]) -> str:
    """把关键字/类型列表编译成一个按词边界匹配的分组正则。"""
    joined = "|".join(re.escape(word) for word in sorted(set(words)))
    return r"\b(?:" + joined + r")\b"


def _compile_tokens(
    entries: Iterable[tuple[str, str]], flags: int = 0
) -> re.Pattern[str]:
    """把 ``(类别前缀, 正则)`` 序列编译成一个带命名组的 pattern。

    组名形如 ``kw0``/``str3``，渲染时去掉数字后缀查 ``_TOKEN_CLASS``。
    """
    parts: list[str] = []
    for index, (kind, pattern) in enumerate(entries):
        parts.append(f"(?P<{kind}{index}>{pattern})")
    return re.compile("|".join(parts), re.MULTILINE | flags)


def _code_pattern(
    keywords: Iterable[str] = (),
    types: Iterable[str] = (),
    builtins: Iterable[str] = (),
    *,
    block_comment: str | None = _C_BLOCK,
    line_comments: tuple[str, ...] = ("//",),
    hash_comment: bool = False,
    strings: tuple[str, ...] = (_DOUBLE, _SINGLE),
    before_strings: tuple[tuple[str, str], ...] = (),
    after_strings: tuple[tuple[str, str], ...] = (),
    attributes: bool = True,
    functions: bool = True,
    number: str | None = _NUMBER,
    punctuation: str | None = _PUNCT,
    flags: int = 0,
) -> re.Pattern[str]:
    """按固定优先级拼出 C 系语言通用的 token pattern。

    顺序很重要：注释 → 字符串 → 装饰器/变量等 → 关键字 → 类型 → 函数调用
    → 成员属性 → 数字 → 标点。这样 ``"//"`` 在字符串里不会被当注释，
    ``if`` 不会被当函数，``obj.method`` 也不会被当关键字。
    """
    entries: list[tuple[str, str]] = []
    if block_comment:
        entries.append(("cmt", block_comment))
    for marker in line_comments:
        if marker:
            entries.append(("cmt", re.escape(marker) + r"[^\n]*"))
    if hash_comment:
        entries.append(("cmt", r"#[^\n]*"))
    entries.extend(before_strings)
    for string in strings:
        entries.append(("str", string))
    entries.extend(after_strings)
    if keywords:
        entries.append(("kw", _word_pattern(keywords)))
    if types:
        entries.append(("ty", _word_pattern(types)))
    if builtins:
        entries.append(("fn", _word_pattern(builtins)))
    if functions:
        entries.append(("fn", r"[A-Za-z_]\w*(?=\s*\()"))
    if attributes:
        entries.append(("attr", r"(?<=\.)[A-Za-z_]\w*"))
    if number:
        entries.append(("num", number))
    if punctuation:
        entries.append(("pun", punctuation))
    return _compile_tokens(entries, flags)


# ------------------------------------------------------------- 关键字表 --
_C_KEYWORDS = (
    "auto", "break", "case", "const", "continue", "default", "do", "else",
    "enum", "extern", "for", "goto", "if", "inline", "register", "restrict",
    "return", "sizeof", "static", "struct", "switch", "typedef", "union",
    "volatile", "while", "_Alignas", "_Alignof", "_Atomic", "_Complex",
    "_Generic", "_Imaginary", "_Noreturn", "_Static_assert", "_Thread_local",
)
_C_TYPES = (
    "void", "char", "short", "int", "long", "float", "double", "signed",
    "unsigned", "_Bool", "bool", "size_t", "ssize_t", "ptrdiff_t", "intptr_t",
    "uintptr_t", "int8_t", "int16_t", "int32_t", "int64_t", "uint8_t",
    "uint16_t", "uint32_t", "uint64_t", "wchar_t", "va_list", "FILE", "off_t",
    "time_t", "pid_t",
)
_C_FUNCS = (
    "printf", "fprintf", "sprintf", "snprintf", "vprintf", "scanf", "fscanf",
    "sscanf", "malloc", "calloc", "realloc", "free", "memcpy", "memmove",
    "memset", "memcmp", "strlen", "strcmp", "strncmp", "strcpy", "strncpy",
    "strcat", "strstr", "strchr", "fopen", "fclose", "fread", "fwrite",
    "fseek", "ftell", "fflush", "perror", "exit", "abort", "atoi", "atol",
    "atof", "qsort", "bsearch", "assert",
)

_CPP_KEYWORDS = _C_KEYWORDS + (
    "alignas", "alignof", "and", "and_eq", "asm", "bitand", "bitor", "catch",
    "char8_t", "char16_t", "char32_t", "class", "compl", "concept",
    "consteval", "constexpr", "constinit", "const_cast", "co_await",
    "co_return", "co_yield", "decltype", "delete", "dynamic_cast", "explicit",
    "export", "false", "friend", "mutable", "namespace", "new", "noexcept",
    "not", "not_eq", "nullptr", "operator", "or", "or_eq", "private",
    "protected", "public", "reinterpret_cast", "requires", "static_assert",
    "static_cast", "template", "this", "thread_local", "throw", "true", "try",
    "typeid", "typename", "using", "virtual", "xor", "xor_eq",
)
_CPP_TYPES = _C_TYPES + (
    "string", "wstring", "u16string", "u32string", "string_view", "vector",
    "array", "deque", "list", "forward_list", "map", "multimap",
    "unordered_map", "set", "multiset", "unordered_set", "stack", "queue",
    "priority_queue", "pair", "tuple", "optional", "variant", "any",
    "unique_ptr", "shared_ptr", "weak_ptr", "function", "thread", "mutex",
    "recursive_mutex", "condition_variable", "atomic", "filesystem", "regex",
    "exception", "runtime_error", "logic_error", "istream", "ostream",
    "iostream", "ifstream", "ofstream", "stringstream", "istringstream",
    "ostringstream", "iterator", "const_iterator", "numeric_limits",
    "allocator", "char_traits", "nullptr_t", "byte", "std",
)

_CS_KEYWORDS = (
    "abstract", "as", "base", "break", "case", "catch", "checked", "class",
    "const", "continue", "default", "delegate", "do", "else", "enum", "event",
    "explicit", "extern", "false", "finally", "fixed", "for", "foreach", "goto",
    "if", "implicit", "in", "interface", "internal", "is", "lock", "namespace",
    "new", "null", "operator", "out", "override", "params", "private",
    "protected", "public", "readonly", "ref", "return", "sealed", "sizeof",
    "stackalloc", "static", "struct", "switch", "this", "throw", "true", "try",
    "typeof", "unchecked", "unsafe", "using", "virtual", "volatile", "while",
    "async", "await", "nameof", "record", "init", "required", "when", "yield",
    "partial", "global", "where", "get", "set", "add", "remove",
)
_CS_TYPES = (
    "bool", "byte", "sbyte", "char", "decimal", "double", "float", "int",
    "uint", "long", "ulong", "short", "ushort", "object", "string", "void",
    "var", "dynamic", "nint", "nuint", "Task", "ValueTask", "List",
    "Dictionary", "HashSet", "IEnumerable", "IList", "IDictionary", "Exception",
    "StringBuilder", "DateTime", "TimeSpan", "Guid", "Uri", "Action", "Func",
)

_JAVA_KEYWORDS = (
    "abstract", "assert", "break", "case", "catch", "class", "const",
    "continue", "default", "do", "else", "enum", "extends", "final", "finally",
    "for", "goto", "if", "implements", "import", "instanceof", "interface",
    "native", "new", "package", "private", "protected", "public", "return",
    "static", "strictfp", "super", "switch", "synchronized", "this", "throw",
    "throws", "transient", "try", "volatile", "while", "var", "record",
    "sealed", "permits", "yield", "true", "false", "null", "non-sealed",
)
_JAVA_TYPES = (
    "boolean", "byte", "char", "double", "float", "int", "long", "short",
    "void", "String", "Integer", "Long", "Double", "Float", "Boolean", "Byte",
    "Short", "Character", "Object", "List", "ArrayList", "Map", "HashMap",
    "Set", "HashSet", "Collection", "Iterable", "Iterator", "Optional",
    "Stream", "Exception", "RuntimeException", "Throwable", "Thread",
    "Runnable", "Class", "System", "Math", "Arrays", "Collections",
    "StringBuilder", "StringBuffer", "Date", "LocalDate", "LocalDateTime",
    "BigDecimal", "BigInteger",
)

_JS_KEYWORDS = (
    "break", "case", "catch", "class", "const", "continue", "debugger",
    "default", "delete", "do", "else", "export", "extends", "finally", "for",
    "function", "if", "import", "in", "instanceof", "let", "new", "return",
    "super", "switch", "this", "throw", "try", "typeof", "var", "void", "while",
    "with", "yield", "async", "await", "of", "static", "get", "set", "true",
    "false", "null", "undefined",
)
_JS_TYPES = (
    "Array", "Boolean", "Date", "Error", "Function", "JSON", "Map", "Math",
    "Number", "Object", "Promise", "Proxy", "Reflect", "RegExp", "Set",
    "String", "Symbol", "WeakMap", "WeakSet", "BigInt", "Infinity", "NaN",
    "Intl", "globalThis", "ArrayBuffer", "Uint8Array", "URL",
)
_JS_BUILTINS = (
    "console", "document", "window", "global", "module", "exports", "require",
    "process", "setTimeout", "setInterval", "clearTimeout", "clearInterval",
    "fetch", "alert", "confirm", "prompt", "parseInt", "parseFloat", "isNaN",
    "encodeURIComponent", "decodeURIComponent", "structuredClone",
)

_TS_KEYWORDS = _JS_KEYWORDS + (
    "interface", "type", "enum", "namespace", "declare", "abstract",
    "implements", "private", "protected", "public", "readonly", "keyof",
    "infer", "is", "asserts", "satisfies", "override", "accessor", "out",
)
_TS_TYPES = _JS_TYPES + (
    "any", "unknown", "never", "void", "string", "number", "boolean", "object",
    "symbol", "bigint", "Partial", "Required", "Readonly", "Record", "Pick",
    "Omit", "Exclude", "Extract", "NonNullable", "ReturnType", "Parameters",
    "Awaited", "Element", "HTMLElement", "Event", "Node",
)

_PY_KEYWORDS = (
    "False", "None", "True", "and", "as", "assert", "async", "await", "break",
    "class", "continue", "def", "del", "elif", "else", "except", "finally",
    "for", "from", "global", "if", "import", "in", "is", "lambda", "nonlocal",
    "not", "or", "pass", "raise", "return", "try", "while", "with", "yield",
    "match", "case",
)
_PY_TYPES = (
    "int", "float", "complex", "bool", "str", "bytes", "bytearray", "list",
    "tuple", "dict", "set", "frozenset", "object", "type", "range", "slice",
    "Exception", "BaseException", "ValueError", "TypeError", "KeyError",
    "IndexError", "RuntimeError", "StopIteration", "OSError", "IOError",
    "AttributeError", "ImportError", "ZeroDivisionError",
    "NotImplementedError", "ArithmeticError", "AssertionError",
)
_PY_BUILTINS = (
    "print", "len", "open", "input", "abs", "all", "any", "ascii", "bin",
    "breakpoint", "callable", "chr", "classmethod", "compile", "delattr",
    "dir", "divmod", "enumerate", "eval", "exec", "filter", "format",
    "getattr", "globals", "hasattr", "hash", "help", "hex", "id",
    "isinstance", "issubclass", "iter", "map", "max", "min", "next", "oct",
    "ord", "pow", "print", "property", "repr", "reversed", "round", "setattr",
    "sorted", "staticmethod", "sum", "super", "vars", "zip", "__import__",
)
_PY_STRING = r'(?:[rRbBuUfF]{0,2})?"(?:\\.|[^"\\\n])*"?'


def _python_pattern() -> re.Pattern[str]:
    return _code_pattern(
        keywords=_PY_KEYWORDS,
        types=_PY_TYPES,
        builtins=_PY_BUILTINS,
        block_comment=None,
        line_comments=(),
        hash_comment=True,
        strings=(_TRIPLE_DOUBLE, _TRIPLE_SINGLE, _PY_STRING,
                 r"(?:[rRbBuUfF]{0,2})'(?:\\.|[^'\\\n])*'?"),
        before_strings=(("dec", _DECORATOR),),
        after_strings=(
            ("fn", r"(?<=def )\w+"),
            ("ty", r"(?<=class )\w+"),
            ("var", r"\b(?:self|cls)\b"),
            # 函数参数（含默认值/注解）里冒号前的名字；不含返回值注解。
            ("var", r"(?<=[(,])\s*[A-Za-z_]\w*(?=\s*:(?!=))"),
        ),
    )


# ------------------------------------------------------------- 各语言 --


def _build_patterns() -> dict[str, re.Pattern[str]]:
    """一次性编译所有语言的 pattern（导入时执行，单次成本很低）。"""
    patterns: dict[str, re.Pattern[str]] = {}

    # C / C++
    patterns["c"] = _code_pattern(
        keywords=_C_KEYWORDS, types=_C_TYPES, builtins=_C_FUNCS,
        before_strings=(("dec", _CPP_PREPROC),),
    )
    patterns["cpp"] = _code_pattern(
        keywords=_CPP_KEYWORDS, types=_CPP_TYPES, builtins=_C_FUNCS,
        before_strings=(("dec", _CPP_PREPROC),),
    )
    patterns["csharp"] = _code_pattern(
        keywords=_CS_KEYWORDS, types=_CS_TYPES,
        before_strings=(("dec", r"^[ \t]*#[^\n]*"),),
        strings=(_DOUBLE, _SINGLE, r'@"(?:""|[^"])*"?'),
    )
    patterns["java"] = _code_pattern(
        keywords=_JAVA_KEYWORDS, types=_JAVA_TYPES,
        before_strings=(("dec", _DECORATOR),),
    )
    patterns["javascript"] = _code_pattern(
        keywords=_JS_KEYWORDS, types=_JS_TYPES, builtins=_JS_BUILTINS,
        strings=(_DOUBLE, _SINGLE, _BACKTICK),
    )
    patterns["typescript"] = _code_pattern(
        keywords=_TS_KEYWORDS, types=_TS_TYPES, builtins=_JS_BUILTINS,
        strings=(_DOUBLE, _SINGLE, _BACKTICK),
        before_strings=(("dec", _DECORATOR),),
    )
    patterns["python"] = _python_pattern()
    patterns["go"] = _code_pattern(
        keywords=(
            "break", "default", "func", "interface", "select", "case", "defer",
            "go", "map", "struct", "chan", "else", "goto", "package", "switch",
            "const", "fallthrough", "if", "range", "type", "continue", "for",
            "import", "return", "var",
        ),
        types=(
            "bool", "byte", "complex64", "complex128", "error", "float32",
            "float64", "int", "int8", "int16", "int32", "int64", "rune",
            "string", "uint", "uint8", "uint16", "uint32", "uint64", "uintptr",
            "any",
        ),
        builtins=(
            "append", "cap", "close", "complex", "copy", "delete", "imag",
            "len", "make", "new", "panic", "print", "println", "real",
            "recover", "min", "max", "clear",
        ),
        strings=(_DOUBLE, _SINGLE, _BACKTICK),
    )
    patterns["rust"] = _code_pattern(
        keywords=(
            "as", "break", "const", "continue", "crate", "else", "enum",
            "extern", "false", "fn", "for", "if", "impl", "in", "let", "loop",
            "match", "mod", "move", "mut", "pub", "ref", "return", "self",
            "Self", "static", "struct", "super", "trait", "true", "type",
            "unsafe", "use", "where", "while", "async", "await", "dyn",
        ),
        types=(
            "i8", "i16", "i32", "i64", "i128", "isize", "u8", "u16", "u32",
            "u64", "u128", "usize", "f32", "f64", "bool", "char", "str",
            "String", "Vec", "Option", "Result", "Box", "Rc", "Arc", "RefCell",
            "Cell", "HashMap", "HashSet", "BTreeMap", "BTreeSet", "VecDeque",
            "LinkedList", "Cow", "Path", "PathBuf", "OsStr", "OsString",
        ),
        strings=(_DOUBLE, _SINGLE),
        before_strings=(("ty", r"'(?:[A-Za-z_]\w*)(?![\w'])"),),
        after_strings=(
            ("dec", r"#!?\[[^\]\n]*\]"),
            ("fn", r"[A-Za-z_]\w*!"),
            ("var", r"\b(?:self|Self)\b"),
        ),
    )
    patterns["php"] = _code_pattern(
        keywords=(
            "abstract", "and", "array", "as", "break", "callable", "case",
            "catch", "class", "clone", "const", "continue", "declare", "default",
            "do", "echo", "else", "elseif", "empty", "enddeclare", "endfor",
            "endforeach", "endif", "endswitch", "endwhile", "eval", "exit",
            "extends", "final", "finally", "fn", "for", "foreach", "function",
            "global", "goto", "if", "implements", "include", "include_once",
            "instanceof", "insteadof", "interface", "isset", "list", "match",
            "namespace", "new", "or", "print", "private", "protected", "public",
            "readonly", "require", "require_once", "return", "static", "switch",
            "throw", "trait", "try", "unset", "use", "var", "while", "xor",
            "yield", "true", "false", "null", "enum",
        ),
        types=(
            "int", "float", "string", "bool", "array", "object", "mixed",
            "void", "never", "callable", "iterable", "self", "parent",
        ),
        line_comments=("//", "#"),
        before_strings=(("dec", r"<\?php\b|<\?=|\?>"),),
        after_strings=(("var", r"\$[A-Za-z_]\w*"),),
    )
    patterns["ruby"] = _code_pattern(
        keywords=(
            "BEGIN", "END", "alias", "and", "begin", "break", "case", "class",
            "def", "defined?", "do", "else", "elsif", "end", "ensure", "false",
            "for", "if", "in", "module", "next", "nil", "not", "or", "redo",
            "rescue", "retry", "return", "self", "super", "then", "true",
            "undef", "unless", "until", "when", "while", "yield", "require",
            "require_relative", "attr_accessor", "attr_reader", "attr_writer",
        ),
        types=(
            "Integer", "Float", "String", "Symbol", "Array", "Hash", "Range",
            "Regexp", "Proc", "Time", "File", "IO", "Exception",
            "StandardError", "Object", "Class", "Module", "TrueClass",
            "FalseClass", "NilClass",
        ),
        block_comment=r"^=begin[\s\S]*?^=end[^\n]*",
        line_comments=(),
        hash_comment=True,
        after_strings=(
            ("fn", r"(?<=def )[\w?!]+"),
            ("ty", r"(?<=class )\w+"),
            ("str", r"(?<!:):[A-Za-z_]\w*[?!=]?"),
            ("var", r"[$@]{1,2}[A-Za-z_]\w*"),
        ),
    )
    patterns["shell"] = _code_pattern(
        keywords=(
            "if", "then", "else", "elif", "fi", "for", "while", "until", "do",
            "done", "case", "esac", "function", "in", "select", "time",
            "local", "export", "readonly", "declare", "source", "alias",
            "return", "break", "continue", "shift", "eval", "exec", "trap",
        ),
        builtins=(
            "echo", "printf", "cd", "pwd", "read", "test", "true", "false",
            "exit", "set", "unset", "shift", "export", "unset", "type", "env",
            "mkdir", "rm", "cp", "mv", "ls", "cat", "grep", "sed", "awk",
            "find", "xargs", "chmod", "chown", "curl", "wget", "git", "make",
        ),
        block_comment=None,
        line_comments=(),
        hash_comment=False,
        before_strings=(
            ("cmt", r"(?<!\S)#[^\n]*"),
            ("var", r"\$\{[^}\n]*\}"),
            ("var", r"\$\([^()\n]*\)"),
            ("var", r"\$[A-Za-z_]\w*"),
            ("var", r"\$[0-9@?#$!*\-]"),
        ),
        after_strings=(("var", r"\$(?=[A-Za-z_{0-9@?#$!*\-])"),),
    )
    patterns["powershell"] = _code_pattern(
        keywords=(
            "begin", "break", "catch", "class", "continue", "data", "define",
            "do", "dynamicparam", "else", "elseif", "end", "enum", "exit",
            "filter", "finally", "for", "foreach", "from", "function", "if",
            "in", "param", "process", "return", "switch", "throw", "trap",
            "try", "until", "using", "var", "while", "workflow", "parallel",
            "sequence",
        ),
        types=(
            "string", "int", "long", "double", "decimal", "bool", "boolean",
            "char", "byte", "datetime", "timespan", "hashtable", "array",
            "object", "void", "psobject", "pscustomobject", "xml", "scriptblock",
        ),
        block_comment=r"<#[\s\S]*?(?:#>|\Z)",
        line_comments=(),
        hash_comment=True,
        strings=(
            r'@"[ \t]*\n[\s\S]*?(?:\n"@|\Z)',
            r"@'[ \t]*\n[\s\S]*?(?:\n'@|\Z)",
            _DOUBLE,
            _SINGLE,
        ),
        before_strings=(
            ("var", r"\$\{[^}\n]*\}"),
            ("var", r"\$[A-Za-z_][\w:]*(?:\.[A-Za-z_]\w*)*"),
        ),
        after_strings=(
            ("fn", r"\b[A-Z][a-z]+-[A-Za-z]+\b"),
            ("var", r"\$\{[^}\n]*\}"),
            ("var", r"\$[A-Za-z_][\w:]*"),
        ),
    )
    patterns["batch"] = _code_pattern(
        keywords=(
            "if", "else", "for", "in", "do", "goto", "call", "exit", "set",
            "echo", "cd", "copy", "move", "del", "ren", "mkdir", "rmdir",
            "pushd", "popd", "start", "setlocal", "endlocal", "shift", "pause",
            "cls", "type", "findstr", "not", "errorlevel", "exist", "defined",
        ),
        block_comment=None,
        line_comments=(),
        strings=(_DOUBLE,),
        before_strings=(
            ("cmt", r"^[ \t]*(?:rem\b[^\n]*|::[^\n]*)"),
            ("var", r"%[^%\s]+%"),
            ("var", r"![A-Za-z_]\w*!"),
            ("var", r"%%?[A-Za-z0-9*]"),
        ),
        after_strings=(
            ("fn", r"^[ \t]*:[A-Za-z_]\w*"),
        ),
        flags=re.IGNORECASE,
    )
    patterns["sql"] = _code_pattern(
        keywords=(
            "select", "from", "where", "and", "or", "not", "null", "is", "in",
            "like", "between", "exists", "case", "when", "then", "else", "end",
            "join", "inner", "left", "right", "full", "outer", "cross", "on",
            "as", "order", "by", "group", "having", "limit", "offset", "union",
            "all", "distinct", "insert", "into", "values", "update", "set",
            "delete", "create", "table", "view", "index", "drop", "alter",
            "add", "column", "primary", "key", "foreign", "references",
            "constraint", "unique", "default", "check", "cascade", "transaction",
            "begin", "commit", "rollback", "grant", "revoke", "with",
            "recursive", "over", "partition", "window", "asc", "desc", "top",
            "fetch", "next", "rows", "only", "procedure", "function", "trigger",
            "returns", "declare", "cursor", "while", "loop", "return", "replace",
            "exec", "execute", "database", "schema", "user", "role", "use",
            "true", "false",
        ),
        types=(
            "int", "integer", "varchar", "nvarchar", "char", "nchar", "text",
            "date", "datetime", "timestamp", "decimal", "numeric", "float",
            "double", "real", "boolean", "bit", "blob", "json", "uuid", "bigint",
            "smallint", "tinyint", "serial", "money", "year", "time",
        ),
        builtins=(
            "count", "sum", "avg", "min", "max", "coalesce", "isnull", "ifnull",
            "nullif", "cast", "convert", "concat", "substring", "length", "upper",
            "lower", "trim", "now", "getdate", "dateadd", "datediff", "format",
            "round", "floor", "ceiling", "abs", "row_number", "rank",
            "dense_rank", "lag", "lead", "ntile",
        ),
        line_comments=("--",),
        strings=(r"'(?:''|\\.|[^'\\\n])*'?", _DOUBLE),
        before_strings=(("attr", r'"(?:""|[^"\n])*"'),),
        functions=False,
        attributes=False,
        flags=re.IGNORECASE,
    )
    patterns["json"] = _compile_tokens((
        ("cmt", r"//[^\n]*"),
        ("cmt", r"/\*[\s\S]*?(?:\*/|\Z)"),
        ("attr", r'"(?:\\.|[^"\\\n])*"(?=\s*:)'),
        ("str", _DOUBLE),
        ("kw", r"\b(?:true|false|null)\b"),
        ("num", r"-?\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b"),
        ("pun", r"[{}\[\],:]"),
    ))
    patterns["css"] = _compile_tokens((
        ("cmt", _C_BLOCK),
        ("str", _DOUBLE),
        ("str", _SINGLE),
        ("dec", r"@[A-Za-z-]+"),
        ("kw", r"!important\b"),
        ("tag", r"[.#][A-Za-z_][\w-]*(?=[^;{}]*\{)"),
        ("tag", r"\b[a-z][\w-]*(?=[^;{}]*\{)"),
        ("attr", r"--[\w-]+|[-A-Za-z_][\w-]*(?=\s*:)"),
        ("fn", r"[\w-]+(?=\s*\()"),
        ("num", r"#[0-9a-fA-F]{3,8}\b"),
        ("num", r"\b\d+(?:\.\d+)?(?:px|em|rem|%|vh|vw|vmin|vmax|s|ms|deg|fr|pt|ch|ex)?\b"),
        ("var", r"\$[A-Za-z_][\w-]*"),
        ("pun", r"[{}();:,>+~*!=]"),
    ))
    patterns["scss"] = _compile_tokens((
        ("cmt", _C_BLOCK),
        ("cmt", r"//[^\n]*"),
        ("str", _DOUBLE),
        ("str", _SINGLE),
        ("dec", r"@[A-Za-z-]+"),
        ("kw", r"!important\b"),
        ("tag", r"[.#%][A-Za-z_][\w-]*(?=[^;{}]*\{)"),
        ("tag", r"\b[a-z][\w-]*(?=[^;{}]*\{)"),
        ("attr", r"--[\w-]+|[-A-Za-z_][\w-]*(?=\s*:)"),
        ("fn", r"[\w-]+(?=\s*\()"),
        ("var", r"\$[A-Za-z_][\w-]*"),
        ("num", r"#[0-9a-fA-F]{3,8}\b"),
        ("num", r"\b\d+(?:\.\d+)?(?:px|em|rem|%|vh|vw|s|ms|deg|fr)?\b"),
        ("pun", r"[{}();:,>+~*!=&]"),
    ))
    patterns["yaml"] = _compile_tokens((
        ("cmt", r"#[^\n]*"),
        ("dec", r"^[ \t]*(?:---|\.\.\.)[ \t]*$"),
        ("str", _DOUBLE),
        ("str", r"'(?:''|[^'\n])*'?"),
        ("attr", r"^[ \t]*(?:-[ \t]+)?[\w./-]+(?=[ \t]*:)"),
        ("kw", r"\b(?:true|false|null|True|False|Null|TRUE|FALSE|NULL|yes|no|on|off|Yes|No|On|Off)\b"),
        ("num", _NUMBER),
        ("var", r"[&*][\w.-]+"),
        ("var", r"![\w./:-]+"),
        ("pun", r"[{}\[\],:?|>-]"),
    ))
    patterns["ini"] = _compile_tokens((
        ("cmt", r"^[ \t]*[;#][^\n]*"),
        ("tag", r"^[ \t]*\[[^\]\n]*\]"),
        ("str", _DOUBLE),
        ("str", _SINGLE),
        ("attr", r"^[ \t]*[\w.\- ]+(?=[=:])"),
        ("kw", r"\b(?:true|false|yes|no|on|off|null)\b"),
        ("num", _NUMBER),
        ("pun", r"[=:]"),
    ))
    patterns["toml"] = _compile_tokens((
        ("cmt", r"#[^\n]*"),
        ("tag", r"^[ \t]*\[\[?[^\]\n]*\]\]?"),
        ("str", _TRIPLE_DOUBLE),
        ("str", _DOUBLE),
        ("str", _SINGLE),
        ("attr", r"^[ \t]*[\w.-]+(?=[ \t]*=)"),
        ("kw", r"\b(?:true|false)\b"),
        ("num", r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)?\b"),
        ("num", _NUMBER),
        ("pun", r"[{}\[\],=.]"),
    ))
    patterns["properties"] = _compile_tokens((
        ("cmt", r"^[ \t]*[#!][^\n]*"),
        ("attr", r"^[ \t]*[^=:\s][^=:\n]*(?=[=:])"),
        ("str", _DOUBLE),
        ("str", _SINGLE),
        ("num", _NUMBER),
        ("var", r"\\u[0-9a-fA-F]{4}"),
        ("pun", r"[=:]"),
    ))
    patterns["makefile"] = _compile_tokens((
        ("cmt", r"#[^\n]*"),
        ("str", _DOUBLE),
        ("str", _SINGLE),
        ("kw", r"^[ \t]*(?:ifeq|ifneq|ifdef|ifndef|else|endif|include|-include|sinclude|define|endef|export|unexport|override|vpath)\b"),
        ("var", r"\$\((?:[^()\n]|\([^()\n]*\))*\)"),
        ("var", r"\$\{[^}\n]*\}"),
        ("var", r"\$[A-Za-z_]\w*"),
        ("attr", r"^[A-Za-z_][\w.-]*(?=[ \t]*[:+?]?=)"),
        ("fn", r"^[\w./-]+(?=[ \t]*:)"),
        ("var", r"\$[@<^+*?%]"),
        ("pun", r"[:=+?()$,;|]"),
    ))
    patterns["cmake"] = _compile_tokens((
        ("cmt", r"#\[\[[\s\S]*?(?:\]\]|\Z)"),
        ("cmt", r"#[^\n]*"),
        ("str", _DOUBLE),
        ("kw", r"\b(?:if|elseif|else|endif|foreach|endforeach|while|endwhile|function|endfunction|macro|endmacro|break|continue|return)\b"),
        ("var", r"\$\{[^}\n]*\}|\$ENV\{[^}\n]*\}"),
        ("fn", r"[A-Za-z_]\w*(?=\s*\()"),
        ("num", _NUMBER),
        ("pun", r"[(){};,]"),
    ))
    patterns["dockerfile"] = _compile_tokens((
        ("cmt", r"^[ \t]*#[^\n]*"),
        ("str", _DOUBLE),
        ("str", _SINGLE),
        ("kw", r"^[ \t]*(?:FROM|RUN|CMD|LABEL|MAINTAINER|EXPOSE|ENV|ADD|COPY|ENTRYPOINT|VOLUME|USER|WORKDIR|ARG|ONBUILD|STOPSIGNAL|HEALTHCHECK|SHELL)\b"),
        ("dec", r"--[\w-]+"),
        ("var", r"\$\{[^}\n]*\}"),
        ("var", r"\$[A-Za-z_]\w*"),
        ("num", _NUMBER),
        ("pun", r"[=:,]"),
    ), flags=re.IGNORECASE)
    patterns["asm"] = _compile_tokens((
        ("cmt", r";[^\n]*|//[^\n]*"),
        ("str", _DOUBLE),
        ("str", _SINGLE),
        ("dec", r"^[ \t]*\.[A-Za-z_][\w.]*"),
        ("fn", r"^[ \t]*[A-Za-z_.$][\w.$]*:"),
        ("kw", r"\b(?:mov|movq|movl|lea|push|pop|call|ret|jmp|je|jne|jz|jnz|ja|jb|jae|jbe|jg|jl|cmp|test|add|sub|mul|imul|div|idiv|and|or|xor|not|neg|inc|dec|shl|shr|sal|sar|nop|int|syscall|sysenter|leave|enter|xchg|cmov\w*|set\w*|fld|fst|fstp|addsd|subsd|mulsd|divsd|vaddsd|vsubsd|vmulsd|vdivsd|bl|bx|ldr|str|beq|bne|b|adr|svc|nop)\b"),
        ("ty", r"\b(?:rax|rbx|rcx|rdx|rsi|rdi|rbp|rsp|r8|r9|r10|r11|r12|r13|r14|r15|eax|ebx|ecx|edx|esi|edi|ebp|esp|ax|bx|cx|dx|al|ah|bl|bh|cl|ch|dl|dh|xmm\d{1,2}|ymm\d{1,2}|zmm\d{1,2}|r[0-9]{1,2}|sp|lr|pc|r[0-9]{1,2})\b"),
        ("num", r"\b(?:0x[0-9a-fA-F]+|0b[01]+|\d+)\b"),
        ("var", r"%[A-Za-z_]\w*|\$[A-Za-z_]\w*"),
        ("pun", r"[,:\[\](){}]"),
    ), flags=re.IGNORECASE)
    patterns["lua"] = _code_pattern(
        keywords=(
            "and", "break", "do", "else", "elseif", "end", "false", "for",
            "function", "goto", "if", "in", "local", "nil", "not", "or",
            "repeat", "return", "then", "true", "until", "while",
        ),
        types=("table", "string", "math", "io", "os", "coroutine", "utf8", "bit32"),
        builtins=(
            "print", "pairs", "ipairs", "next", "select", "type", "tostring",
            "tonumber", "require", "error", "pcall", "assert", "setmetatable",
            "getmetatable", "rawget", "rawset", "collectgarbage", "load",
            "loadstring",
        ),
        block_comment=r"--\[\[[\s\S]*?(?:\]\]|\Z)",
        line_comments=("--",),
        before_strings=(("str", r"\[\[[\s\S]*?(?:\]\]|\Z)"),),
    )
    patterns["perl"] = _code_pattern(
        keywords=(
            "my", "our", "local", "sub", "if", "elsif", "else", "unless",
            "while", "until", "for", "foreach", "do", "last", "next", "redo",
            "return", "package", "use", "require", "no", "BEGIN", "END", "and",
            "or", "not", "xor", "eq", "ne", "lt", "gt", "le", "ge", "cmp",
            "undef", "last", "continue",
        ),
        types=(
            "SCALAR", "ARRAY", "HASH", "CODE", "GLOB", "REF", "VERSION",
        ),
        builtins=(
            "print", "say", "open", "close", "chomp", "chop", "split", "join",
            "push", "pop", "shift", "unshift", "keys", "values", "each", "sort",
            "map", "grep", "length", "substr", "index", "sprintf", "printf",
            "die", "warn", "exists", "delete", "defined", "ref", "bless",
        ),
        line_comments=(),
        hash_comment=True,
        block_comment=None,
        after_strings=(
            ("fn", r"(?<=sub )[\w:]+"),
            ("var", r"[$@%&][A-Za-z_]\w*|\$[0-9]"),
        ),
    )
    patterns["r"] = _code_pattern(
        keywords=(
            "if", "else", "repeat", "while", "function", "for", "in", "next",
            "break", "TRUE", "FALSE", "NULL", "Inf", "NaN", "NA", "NA_integer_",
            "NA_real_", "NA_character_", "return", "library", "require",
        ),
        builtins=(
            "print", "cat", "paste", "paste0", "length", "c", "list",
            "data.frame", "matrix", "vector", "mean", "sum", "min", "max",
            "median", "sd", "var", "seq", "rep", "nrow", "ncol", "head", "tail",
            "str", "class", "is.null", "is.na", "as.numeric", "as.character",
            "read.csv", "write.csv", "apply", "lapply", "sapply", "ggplot",
            "setwd", "getwd", "source",
        ),
        line_comments=(),
        hash_comment=True,
        block_comment=None,
        strings=(_DOUBLE, _SINGLE),
        after_strings=(("fn", r"[A-Za-z_.][\w.]*(?=\s*<-\s*function)"),),
    )
    patterns["swift"] = _code_pattern(
        keywords=(
            "associatedtype", "class", "deinit", "enum", "extension",
            "fileprivate", "func", "import", "init", "inout", "internal",
            "let", "open", "operator", "private", "protocol", "public",
            "rethrows", "static", "struct", "subscript", "typealias", "var",
            "break", "case", "continue", "default", "defer", "do", "else",
            "fallthrough", "for", "guard", "if", "in", "repeat", "return",
            "switch", "where", "while", "as", "catch", "is", "super", "self",
            "Self", "throw", "throws", "try", "true", "false", "nil", "async",
            "await", "actor", "some", "any",
        ),
        types=(
            "Int", "Int8", "Int16", "Int32", "Int64", "UInt", "UInt8", "UInt16",
            "UInt32", "UInt64", "Float", "Double", "Bool", "String", "Character",
            "Array", "Dictionary", "Set", "Optional", "Any", "AnyObject", "Void",
            "Never", "Error", "Result", "Data", "Date", "URL", "CGFloat",
            "CGPoint",
        ),
        strings=(_TRIPLE_DOUBLE, _DOUBLE),
        before_strings=(("dec", _DECORATOR),),
        after_strings=(("var", r"\b(?:self|Self)\b"),),
    )
    patterns["kotlin"] = _code_pattern(
        keywords=(
            "as", "break", "class", "continue", "do", "else", "false", "for",
            "fun", "if", "in", "interface", "is", "null", "object", "package",
            "return", "super", "this", "throw", "true", "try", "typealias",
            "typeof", "val", "var", "when", "while", "by", "catch",
            "constructor", "delegate", "dynamic", "field", "file", "finally",
            "get", "import", "init", "param", "property", "receiver", "set",
            "setparam", "where", "actual", "abstract", "annotation",
            "companion", "const", "crossinline", "data", "enum", "expect",
            "external", "final", "infix", "inline", "inner", "internal",
            "lateinit", "noinline", "open", "operator", "out", "override",
            "private", "protected", "public", "reified", "sealed", "suspend",
            "tailrec", "vararg",
        ),
        types=(
            "Int", "Long", "Short", "Byte", "Float", "Double", "Boolean",
            "Char", "String", "Any", "Unit", "Nothing", "Array", "List",
            "MutableList", "Set", "MutableSet", "Map", "MutableMap", "Pair",
            "Triple", "Sequence", "Collection", "Iterable", "Result",
            "Throwable", "Exception", "Regex", "StringBuilder", "Comparable",
        ),
        strings=(_TRIPLE_DOUBLE, _DOUBLE, _SINGLE),
        before_strings=(("dec", _DECORATOR),),
    )
    patterns["scala"] = _code_pattern(
        keywords=(
            "abstract", "case", "catch", "class", "def", "do", "else",
            "extends", "false", "final", "finally", "for", "forSome", "if",
            "implicit", "import", "lazy", "match", "new", "null", "object",
            "override", "package", "private", "protected", "return", "sealed",
            "super", "this", "throw", "trait", "try", "true", "type", "val",
            "var", "while", "with", "yield", "given", "using", "enum", "export",
            "extension", "then", "transparent", "inline",
        ),
        types=(
            "Int", "Long", "Short", "Byte", "Float", "Double", "Boolean",
            "Char", "String", "Unit", "Any", "AnyRef", "AnyVal", "Nothing",
            "Null", "Option", "Some", "None", "List", "Seq", "Vector", "Set",
            "Map", "Array", "Iterable", "Iterator", "Either", "Left", "Right",
            "Future", "Try", "Success", "Failure",
        ),
        strings=(_TRIPLE_DOUBLE, _DOUBLE),
        before_strings=(("dec", _DECORATOR),),
    )
    patterns["dart"] = _code_pattern(
        keywords=(
            "abstract", "as", "assert", "async", "await", "break", "case",
            "catch", "class", "const", "continue", "covariant", "default",
            "deferred", "do", "dynamic", "else", "enum", "export", "extends",
            "extension", "external", "factory", "false", "final", "finally",
            "for", "Function", "get", "hide", "if", "implements", "import",
            "in", "interface", "is", "late", "library", "mixin", "new", "null",
            "on", "operator", "part", "rethrow", "return", "sealed", "set",
            "show", "static", "super", "switch", "sync", "this", "throw",
            "true", "try", "typedef", "var", "void", "when", "while", "with",
            "yield",
        ),
        types=(
            "int", "double", "num", "String", "bool", "List", "Map", "Set",
            "Future", "Stream", "Object", "Iterable", "Duration", "DateTime",
            "RegExp",
        ),
        strings=(_TRIPLE_DOUBLE, _DOUBLE, _SINGLE),
        before_strings=(("dec", _DECORATOR),),
    )
    return patterns


_PATTERNS: dict[str, re.Pattern[str]] = _build_patterns()


# --------------------------------------------------------------- HTML/XML --
# 外层：注释、DOCTYPE、CDATA、整段标签、实体、普通文本。
_HTML_OUTER = re.compile(
    r"(?P<cmt0><!--[\s\S]*?(?:-->|\Z))"
    r"|(?P<dec0><\?[\s\S]*?(?:\?>|\Z))"
    r"|(?P<dec1><![A-Za-z][^>]*>?)"
    r"|(?P<str0><!\[CDATA\[[\s\S]*?(?:\]\]>|\Z))"
    r"|(?P<tag0></?[A-Za-z][^<>]*>?)"
    r"|(?P<ent0>&(?:#\d+|#[xX][0-9a-fA-F]+|[A-Za-z][\w.-]*);)"
    r"|(?P<text0>[^<&]+)"
    r"|(?P<pun0>[<&])",
    re.MULTILINE,
)
# 标签内部：属性值、属性名、`=`/`/`/`>`、未加引号的值。
_HTML_TAG = re.compile(
    r"(?P<str0>\"[^\"]*\"|'[^']*')"
    r"|(?P<attr0>(?:[:@#*][A-Za-z_][\w:.-]*|[A-Za-z_][\w:.-]*))"
    r"|(?P<pun0>>|/>|/|=)"
    r"|(?P<text0>[^>/\s\"'=]+)",
    re.MULTILINE,
)
_TAG_NAME = re.compile(r"[A-Za-z][\w:.-]*")


def _html_tag_tokens(raw: str) -> Iterator[tuple[str | None, str]]:
    """把一段完整标签拆成：标点 + 标签名(t-x) + 属性(t-a) + 属性值(t-s)。"""
    index = 2 if raw.startswith("</") else 1
    yield "t-p", raw[:index]
    name = _TAG_NAME.match(raw, index)
    if name:
        yield "t-x", name.group()
        index = name.end()
    rest = raw[index:]
    pos = 0
    for match in _HTML_TAG.finditer(rest):
        if match.start() > pos:
            yield None, rest[pos:match.start()]
        group = match.lastgroup or ""
        cls = _TOKEN_CLASS.get(_GROUP_DIGITS.sub("", group))
        yield cls, match.group()
        pos = match.end()
    if pos < len(rest):
        yield None, rest[pos:]


def _html_tokens(text: str) -> Iterator[tuple[str | None, str]]:
    pos = 0
    for match in _HTML_OUTER.finditer(text):
        if match.start() > pos:
            yield None, text[pos:match.start()]
        group = match.lastgroup or ""
        value = match.group()
        if group.startswith("tag"):
            yield from _html_tag_tokens(value)
        else:
            yield _TOKEN_CLASS.get(_GROUP_DIGITS.sub("", group)), value
        pos = match.end()
    if pos < len(text):
        yield None, text[pos:]


# ------------------------------------------------------------------- diff --
_DIFF_META = (
    "diff ", "index ", "--- ", "+++ ", "new file", "deleted file", "rename ",
    "similarity ", "dissimilarity ", "Binary files", "Only in ",
)


def _diff_tokens(text: str) -> Iterator[tuple[str | None, str]]:
    """diff 逐行上色：meta/hunk 用 t-d/t-k，增行 t-s，删行 t-c。"""
    lines = text.split("\n")
    for index, line in enumerate(lines):
        if line.startswith(_DIFF_META):
            cls: str | None = "t-d"
        elif line.startswith("@@"):
            cls = "t-k"
        elif line.startswith("+++"):
            cls = "t-d"
        elif line.startswith("+"):
            cls = "t-s"
        elif line.startswith("---"):
            cls = "t-d"
        elif line.startswith("-"):
            cls = "t-c"
        elif line.startswith("\\"):
            cls = "t-c"
        else:
            cls = None
        yield cls, line
        if index + 1 < len(lines):
            yield None, "\n"


# ----------------------------------------------------------------- 渲染 --

def _render(tokens: Iterable[tuple[str | None, str]]) -> str:
    """把 (class, 文本) 流渲染成以行包裹的 HTML 片段。"""
    lines: list[list[str]] = [[]]
    current = lines[0]
    for cls, chunk in tokens:
        if not chunk:
            continue
        pieces = chunk.split("\n")
        if len(pieces) == 1:
            _append(current, cls, chunk)
            continue
        for index, piece in enumerate(pieces):
            if index:
                current = []
                lines.append(current)
            if piece:
                _append(current, cls, piece)
    return "\n".join(
        '<span class="cl">' + "".join(parts) + "</span>" for parts in lines
    )


def _append(target: list[str], cls: str | None, text: str) -> None:
    if cls is None:
        # 空白无需转义，是纯文本里的高频片段，走快路径。
        target.append(text if text.isspace() else _esc(text))
    else:
        target.append(f'<span class="{cls}">{_esc(text)}</span>')


def _tokens(pattern: re.Pattern[str], text: str) -> Iterator[tuple[str | None, str]]:
    pos = 0
    for match in pattern.finditer(text):
        start = match.start()
        if start > pos:
            yield None, text[pos:start]
        group = match.lastgroup or ""
        yield _TOKEN_CLASS.get(_GROUP_DIGITS.sub("", group)), match.group()
        pos = match.end()
    if pos < len(text):
        yield None, text[pos:]


# ----------------------------------------------------------------- 接口 --

def _normalize_text(text: str) -> str:
    """统一 CRLF/CR 为 LF，避免行尾出现 \\r。"""
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text


def highlight(text: str, language: str) -> str:
    """高亮 ``text``，返回可直接嵌入预览页的 HTML 片段。

    每一行包在 ``<span class="cl">`` 中（行间用 ``\\n`` 分隔），源码内容
    全部 HTML 转义；未闭合的块注释/多行字符串会一直保持到文件末尾，安全。
    """
    if not isinstance(text, str):
        text = str(text or "")
    source = _normalize_text(text)
    lang = _normalize_language(language)
    if lang == "diff":
        return _render(_diff_tokens(source))
    if lang in ("html", "xml", "vue"):
        return _render(_html_tokens(source))
    pattern = _PATTERNS.get(lang)
    if pattern is None:
        return _render(((None, source),))
    return _render(_tokens(pattern, source))
