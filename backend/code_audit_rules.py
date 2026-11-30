"""Directory-aware code-hygiene rule engine (rc37).

The engine works on pre-collected *change snapshots* instead of touching the
working copy, so the same input always yields the same findings:

    snapshot = [
        {"path": "4.软件设计/3.2源代码/MOTOR/trunk/main.c", "change": "M",
         "is_binary": False, "size": 1234, "content": "<decoded text>",
         "encoding": "utf-8"},
        ...
    ]
    scan(snapshot) -> [{"rule_id", "severity", "path", "line", "snippet",
                        "title", "category", "why", "actionable"}, ...]

rc37 replaced the "one rule set for the whole repository" model: every path is
first tagged with a directory category (source / hardware / mech / docs /
production / template / other), and each rule only applies to the categories the
35-repository fact table says it makes sense for.  The category table and the
rule-per-category matrix are documented in ``docs/code-audit-design.md``; the
short version:

* hardware/mech/docs/production hold PCB/3D/office/archive binaries by design,
  so binary and large-file rules are silent or relaxed there;
* only ``3.2源代码`` (and trunk/branches/src) counts as ``source``: content
  quality (debug residue, TODO blocks, CRLF) is judged there, and binaries that
  belong to drawings/archives/media are reported as misplaced;
* GB2312/GBK/GB18030 are legitimate source encodings for chip-vendor editors;
  only undecodable text is reported (``encoding-unreadable``).

Nothing here reads the disk, calls an SVN client, opens a socket or asks a
model: the caller owns collection, this module only decides what is a violation.
"""
from __future__ import annotations

import re
from typing import Any, Sequence

SEVERITY_ORDER = ("P0", "P1", "P2")
# P0=5 / P1=2 / P2=0: only findings that can leak credentials or pollute the repo
# are worth a visible score; P2 is informational so large delivery files and
# client-supplied copies never punish an author.
SEVERITY_WEIGHTS = {"P0": 5, "P1": 2, "P2": 0}

CATEGORY_LABELS = {
    "source": "源代码",
    "hardware": "硬件/PCB",
    "mech": "机械/图纸",
    "docs": "文档资料",
    "production": "生产文件",
    "template": "模板",
    "other": "其他",
}
ALL_CATEGORIES = tuple(CATEGORY_LABELS)

RULES: tuple[dict[str, Any], ...] = (
    {
        "id": "artifact-committed",
        "severity": "P0",
        "title": "提交了构建产物或凭据文件",
        "description": "缓存目录、字节码、编译中间产物、admin.db/console-token 等不得入库。",
    },
    {
        "id": "temp-file",
        "severity": "P1",
        "title": "提交了临时/备份/重复副本文件",
        "description": (
            "~$、*.bak/*.tmp/Thumbs.db/.DS_Store、Copy of、xxx(1).*、"
            "编辑器与编译日志；源代码目录 P1，其余目录 P2 提示。"
        ),
    },
    {
        "id": "secret-leak",
        "severity": "P0",
        "title": "提交内容疑似泄露密钥",
        "description": "私钥块、云厂商令牌、密码/密钥赋值、.env 明文值；任何目录都判。",
    },
    {
        "id": "debug-residue",
        "severity": "P1",
        "title": "源代码遗留调试输出/未完成标记",
        "description": (
            "仅源代码目录：printf(\"debug、printf(\"DBG、assert(0)、#if 0 块内含调试输出；"
            "连续 10 行以上 TODO/FIXME 注释为 P2。"
        ),
    },
    {
        "id": "binary-in-source",
        "severity": "P1",
        "title": "归档/媒体文件放进了源代码目录",
        "description": (
            "仅源代码目录：归档/媒体/安装包等与源码无关的整包放错位置；"
            "PCB/原理图/3D 等设计文件与 .lib/.hex/.bin 构建产物属正常内容，不报。"
        ),
    },
    {
        "id": "large-file",
        "severity": "P1",
        "title": "单文件超过目录类别阈值",
        "description": (
            "源代码目录只报 >1MB 的大文本源码（P1）；硬件/机械/文档/生产目录阈值 64MB "
            "且降为 P2（图纸/资料大文件属正常）。"
        ),
    },
    {
        "id": "encoding-unreadable",
        "severity": "P1",
        "title": "无法识别文本编码",
        "description": (
            "UTF-8/GBK/GB18030/GB2312 均可接受；只有全部解码失败、含 NUL 或"
            "解码替换符 U+FFFD 时才报（可能是真二进制或被截断）。"
        ),
    },
    {
        "id": "crlf-mixed",
        "severity": "P2",
        "title": "源代码行尾混用 CRLF 与 LF",
        "description": "仅源代码目录：同一文件内同时存在 CRLF 与裸 LF。",
    },
    {
        "id": "filename-unsafe",
        "severity": "P1",
        "title": "文件名跨平台不安全",
        "description": "Windows 保留设备名、非法字符、结尾空格或点、超长路径段、相对路径段。",
    },
    {
        "id": "huge-commit",
        "severity": "P2",
        "title": "单次提交文件数超过 200",
        "description": "变更文件数超过阈值时提示拆分提交，便于评审与回滚。",
    },
    {
        "id": "web-in-hardware",
        "severity": "P1",
        "title": "硬件/机械目录出现网页文件",
        "description": (
            "仅硬件/机械目录：.htm/.html/.mht 等网页文件不属于图纸目录职责"
            "（实测 2.1工程 内 1 个 EDA 导出的 DRC .html）。"
        ),
    },
    {
        "id": "history-copy",
        "severity": "P1",
        "title": "出现 history 备份目录/文件",
        "description": (
            "目录名以 history 结尾，或非源代码目录出现 xxx_history 文件；"
            "源代码里叫 history.py 的模块不报。"
        ),
    },
    {
        "id": "empty-log",
        "severity": "P2",
        "title": "提交日志为空",
        "description": "由 backend/commit_quality.py 的提交日志红线负责，本引擎不重复实现。",
        "implemented": False,
    },
)
RULE_BY_ID: dict[str, dict[str, Any]] = {rule["id"]: rule for rule in RULES}

# 已退役（改名/收窄）的规则 id：历史 commit_issues 行仍留在库里，报表和页面必须把它们
# 与现行规则分开，否则「二进制放错目录」这类已废弃判定会继续按 P1 计入周报（生产
# 2026-11-28 周报 187 条）。值是被谁取代，仅用于展示。
RETIRED_RULE_IDS: dict[str, str] = {
    "binary-in-wrong-dir": "binary-in-source",
    "big-file": "large-file",
    "mixed-encoding": "encoding-unreadable",
}

if len(RULE_BY_ID) != len(RULES):
    raise RuntimeError("RULES table contains duplicate ids")

BIG_FILE_BYTES = 5 * 1024 * 1024
HUGE_COMMIT_FILES = 200
MAX_FINDINGS_PER_RULE_PER_FILE = 10
CONTENT_PREVIEW_CHARS = 160
TODO_RUN_MIN_LINES = 10

# ---- directory category table (derived from the D:\SVNRepo fact scan) --------
# Root segment -> category, first match wins.  Product repos use 1.立项 ...
# 6.生产文件; the public firmware/lib repos use trunk/branches/tags.
ROOT_CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("docs", ("1.立项", "3.样品制作", "5.送样及反馈记录")),
    ("hardware", ("2.硬件设计", "硬件设计")),
    ("docs", ("4.软件设计",)),
    ("production", ("6.生产文件", "生产文件")),
    ("source", ("trunk", "branches", "tags", "src", "projects", "firmware", "sdk")),
    ("template", ("模板", "template仓库")),
    ("mech", ("结构", "机械")),
    ("other", ("tools", "skills")),
)
# Deeper components that override the root category.  Ordered: the specific
# names come first so 2.2原理图及PCB评审记录 stays docs while 2.1工程 stays
# hardware, and 4.软件设计/3.2源代码 overrides 4.软件设计 (docs) with source.
SEGMENT_CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("source", ("3.2源代码", "源代码")),
    ("docs", ("2.2原理图及pcb评审记录", "3.1软件设计流程图", "3.3软件测试",
              "3.4软件评审记录", "1.1客户资料", "docs", "doc", "文档",
              "说明书", "评审记录", "软件测试", "流程图", "规格书")),
    ("mech", ("3.1非标件图纸及规格书", "图纸", "结构", "机械", "3d")),
    ("production", ("1.生产制板文件", "2.bom单", "3.生产hex", "5.位号图",
                    "6.sop", "7.ipqc", "8.生产记录表", "0.产品承认书",
                    "4.生产测试标准", "生产文件")),
    ("hardware", ("2.1工程", "pcb", "原理图")),
)
CATEGORY_BASIS = {
    "source": "事实表：4.软件设计/3.2源代码 3623 文件（.h 1792/.c 1505/.lib 93），"
              "trunk/branches 为公司公共库代码，属于要审核的内容质量范围",
    "hardware": "事实表：2.硬件设计/2.1工程 111 文件（.schdoc 67/.pcbdoc 23/"
                ".prjpcb 15，P95 12 MB），图纸/工程文件本就是二进制",
    "mech": "事实表：3.1非标件图纸及规格书 30 文件，机械/图纸类目录",
    "docs": "事实表：1.立项/1.1客户资料 304 文件（pdf 119/xlsx 48/stp 34，P95 18 MB），"
            "资料类目录含客户大文件与压缩包属正常",
    "production": "事实表：6.生产文件 175 文件（docx 89/doc 46/pcbdoc 9/hex 1），"
                  "交付物含制板文件与生产 HEX",
    "template": "模板仓库目录",
    "other": "未命中产品目录语义（工具/技能/未分类），默认不参加内容质量评价",
}

# ---- large-file thresholds per category -------------------------------------
# Source: only large *text* source files are a smell; rc19 reported every >5MB
# binary, which produced false positives on PCB/3D/delivery files.  Other
# categories keep a generous 64MB guard: fact-table P95 is 18MB (docs) / 12MB
# (hardware), so normal drawings never trip it and truly absurd files still show.
SOURCE_TEXT_BYTES = 1024 * 1024
CATEGORY_LARGE_BYTES = {
    "hardware": 64 * 1024 * 1024,
    "mech": 64 * 1024 * 1024,
    "docs": 64 * 1024 * 1024,
    "production": 64 * 1024 * 1024,
    "template": 64 * 1024 * 1024,
    "other": 128 * 1024 * 1024,
}
SOURCE_TEXT_EXTS = (
    ".c", ".h", ".cc", ".cpp", ".hpp", ".s", ".asm", ".py", ".js", ".ts",
    ".json", ".ini", ".uvprojx", ".uvoptx", ".md", ".cmake", ".mk", ".sh",
    ".ps1", ".bat", ".scvd", ".sct", ".jscope",
)

# Binaries that are a mistake inside a source tree.  .lib/.hex/.bin/.so/.a/.ko
# plus tool/reference files (.xlsx/.pdf/.jpg) are deliberately absent: the fact
# table shows them inside 3.2源代码 already (93 .lib, 8 xlsx, datasheet jpgs).
#
# Design/CAD binaries (.PcbDoc/.SchDoc/.PrjPcb/.step/.dwg…) are also absent by
# 用户裁决（2026-11-28）：只有源码才是文本文件，PCB/原理图/结构件本就是二进制，
# 用"是不是二进制"判断"放错位置"是错的。这里只保留与源码无关的整包/媒体/安装包
# ——它们进源码目录才是真的位置错误。
SOURCE_BINARY_DENY_EXTS = (
    ".zip", ".7z", ".rar", ".gz", ".tar",
    ".mp4", ".avi", ".mov", ".mp3", ".wav", ".iso", ".msi",
)

WEB_FILE_EXTS = (".htm", ".html", ".xhtml", ".mht", ".mhtml", ".shtml")

ARTIFACT_DIR_NAMES = frozenset({
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox",
    ".cache", ".eggs", ".vs",
})
ARTIFACT_SUFFIXES = (".pyc", ".pyo", ".o", ".obj", ".class", ".ilk", ".exp")
ARTIFACT_NAMES = frozenset({
    "admin.db", "admin.db-wal", "admin.db-shm", "console-token.txt",
})
TEMP_SUFFIXES = (".bak", ".tmp", ".temp", ".old", ".orig", ".rej", ".swp",
                 ".swo", ".dwl", ".dwl2")
TEMP_NAMES = frozenset({"thumbs.db", "desktop.ini", ".ds_store", "jlinklog.txt"})
COPY_OF_RE = re.compile(r"^copy of .+", re.IGNORECASE)
DUPLICATE_COPY_RE = re.compile(r"\(\d+\)\.[^.]+$")
LOG_NAME_RE = re.compile(r"(^|[_\-\s])log\.txt$|\.log$", re.IGNORECASE)
# Release-gate evidence logs under docs/ are committed on purpose.
TEMP_EVIDENCE_PREFIX = "docs/"

HISTORY_DIR_RE = re.compile(r"(^|[_\-\s])history$", re.IGNORECASE)
HISTORY_FILE_RE = re.compile(r"(^|[_\-\s])history(\.[^.]+)?$", re.IGNORECASE)

ALLOWED_ENCODINGS = frozenset({
    "utf-8", "utf8", "ascii", "us-ascii", "utf-8-sig", "utf8-sig",
    "gbk", "gb2312", "gb18030", "gb-18030",
    # 采集层对"UTF-8/GB18030 都解不开、但坏字节极少"的文件标记 mixed：
    # 混合编码的中文源码不是二进制，也不是"无法识别"。
    "mixed",
})

DEBUG_STRING_MARKERS = ('printf("debug', 'printf("DBG')
DEBUG_BLOCK_MARKER_RE = re.compile(r"\bprintf\s*\(|\bDBG\b|assert\(0\)|\b__debug")

_WINDOWS_UNSAFE_CHARS = re.compile(r'[\x00-\x1f\x7f<>:"\\|?*]')
_WINDOWS_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{index}" for index in range(1, 10)}
    | {f"lpt{index}" for index in range(1, 10)}
)
_SEGMENT_MAX_BYTES = 255
_PATH_MAX_CHARS = 4096

_IF0_START_RE = re.compile(r"^#\s*if\s+0\b")
_IF_ANY_RE = re.compile(r"^#\s*(?:if|ifdef|ifndef)\b")
_ENDIF_RE = re.compile(r"^#\s*endif\b")
_TODO_LINE_RE = re.compile(r"^\s*//\s*(?:TODO|FIXME)\b", re.IGNORECASE)
_NEWLINE_RE = re.compile(r"\r?\n")

# Shape-based secret patterns.  Deliberately not entropy-based: a documentation
# example key (AWS's AKIA...EXAMPLE) is flagged too, which is acceptable because
# a redacted P0 finding can be appealed/written off, while a missed live key
# cannot be un-leaked.  Snippets are redacted and carry the token length so the
# author can find the value without it being copied into the public page.
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str], int | None], ...] = (
    ("private-key",
     re.compile(r"-----BEGIN(?: [A-Z0-9]+)* PRIVATE KEY-----"), None),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b"), 0),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), 0),
    ("provider-key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), 0),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), 0),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), 0),
    ("jwt", re.compile(
        r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), 0),
    ("assigned-secret", re.compile(
        r"(?i)(?<![A-Za-z0-9])"
        r"(password|passwd|pwd|secret|api[_-]?key|apikey|access[_-]?key|"
        r"secret[_-]?key|auth[_-]?token|access[_-]?token|token)"
        r"\b\s*[:=：]\s*(['\"])([^'\"]{6,})\2"), 3),
    ("assigned-secret-cjk", re.compile(
        r"(?:密码|口令|密钥|令牌)\s*[:=：]\s*['\"]([^'\"]{6,})['\"]"), 1),
    ("env-secret", re.compile(
        r"(?m)^[ \t]*(?:export[ \t]+)?"
        r"[A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|API_?KEY|ACCESS_KEY|TOKEN)"
        r"[A-Z0-9_]*[ \t]*=[ \t]*([^\s#'\"]{6,})[ \t]*$"), 1),
)
_SECRET_PLACEHOLDER_RE = re.compile(
    r"(?i)^(?:x{3,}|\*{3,}|\.{3,}|<[^>]*>|\$\{[^}]*\}|\$[A-Z_][A-Z0-9_]*|"
    r"%[A-Z0-9_]+%|your[_-].*|example.*|sample.*|dummy.*|test.*|"
    r"placeholder.*|changeme|change[_-]?me|todo|tbd|none|null|password|"
    r"passwd|secret|token|api[_-]?key|[-_]+)$")


def classify_path(path: str) -> dict[str, str]:
    """Tag a repo-relative path with a directory category (table-driven).

    Returns ``{"category": ..., "label": ..., "basis": ..., "segment": ...}``.
    Processing walks left to right so deeper, more specific directory names win:
    4.软件设计 -> docs, 4.软件设计/3.2源代码 -> source; 2.硬件设计 ->
    hardware, 2.硬件设计/2.2原理图及PCB评审记录 -> docs.
    """
    parts = [part for part in str(path or "").replace("\\", "/").split("/") if part]
    category = "other"
    matched = ""
    dirs = parts[:-1]  # the filename never decides the category (x.PcbDoc 含 "doc")
    if dirs:
        root = dirs[0].lower()
        for candidate, patterns in ROOT_CATEGORY_RULES:
            if any(pattern in root for pattern in patterns):
                category, matched = candidate, dirs[0]
                break
        for component in dirs[1:]:
            lowered = component.lower()
            for candidate, patterns in SEGMENT_CATEGORY_RULES:
                if any(pattern in lowered for pattern in patterns):
                    category, matched = candidate, component
                    break
    return {
        "category": category,
        "label": CATEGORY_LABELS[category],
        "basis": CATEGORY_BASIS[category],
        "segment": matched,
    }


def _why(rule_id: str, category: str, extra: str = "") -> str:
    """Chinese rationale shown next to every finding (fact table + rule scope)."""
    rule_scope = {
        "artifact-committed": "构建产物/凭据文件在任何目录都不应入库",
        "temp-file": "临时/备份/重复副本文件不属于版本库内容",
        "secret-leak": "密钥泄露与目录职责无关，任何目录都必须报",
        "debug-residue": "只在源代码目录做内容质量审核",
        "binary-in-source": "设计文件与构建产物不算放错；只报归档/媒体整包",
        "large-file": "按目录类别的文件体积分布设阈值",
        "encoding-unreadable": "UTF-8/GBK/GB18030/GB2312 均可接受，只有解不出才报",
        "crlf-mixed": "只在源代码目录维护统一行尾",
        "filename-unsafe": "文件名需在 Windows 检出/验收机可用",
        "huge-commit": "提交规模与目录无关",
        "web-in-hardware": "网页文件不属于硬件/机械图纸目录职责",
        "history-copy": "history 备份副本会造成版本树重复",
        "empty-log": "由提交日志质量模块负责",
    }.get(rule_id, "")
    text = f"{CATEGORY_LABELS[category]}（{CATEGORY_BASIS[category]}）：{rule_scope}"
    if extra:
        text += f"；{extra}"
    return text


RULE_POLICY: dict[str, dict[str, Any]] = {
    "artifact-committed": {"categories": ALL_CATEGORIES, "severity": "P0"},
    "temp-file": {
        "categories": ALL_CATEGORIES, "severity": "P1",
        "severity_by_category": {"hardware": "P2", "mech": "P2", "docs": "P2",
                                 "production": "P2", "other": "P2",
                                 "template": "P2"},
    },
    "secret-leak": {"categories": ALL_CATEGORIES, "severity": "P0"},
    "debug-residue": {"categories": ("source",), "severity": "P1"},
    "binary-in-source": {"categories": ("source",), "severity": "P1"},
    "large-file": {"categories": ALL_CATEGORIES, "severity": "P1"},
    "encoding-unreadable": {"categories": ("source", "hardware", "mech", "docs", "production", "template"), "severity": "P1"},
    "crlf-mixed": {"categories": ("source",), "severity": "P2"},
    "filename-unsafe": {"categories": ALL_CATEGORIES, "severity": "P1"},
    "huge-commit": {"categories": ALL_CATEGORIES, "severity": "P2"},
    "web-in-hardware": {"categories": ("hardware", "mech"), "severity": "P1"},
    "history-copy": {
        "categories": ("source", "hardware", "mech", "docs", "production",
                       "template"), "severity": "P1",
    },
}


def _severity_for(rule_id: str, category: str) -> str:
    policy = RULE_POLICY[rule_id]
    return (policy.get("severity_by_category", {}).get(category)
            or policy["severity"])


def _finding(rule_id: str, path: str, line: int, snippet: Any, *,
             category: str, severity: str | None = None,
             actionable: bool = True, extra: str = "") -> dict[str, Any]:
    rule = RULE_BY_ID[rule_id]
    return {
        "rule_id": rule_id,
        "severity": severity or _severity_for(rule_id, category),
        "path": path,
        "line": max(0, int(line)),
        "snippet": _clip(snippet),
        "title": rule["title"],
        "category": category,
        "why": _why(rule_id, category, extra),
        "actionable": bool(actionable),
    }


def _clip(text: Any, limit: int = CONTENT_PREVIEW_CHARS) -> str:
    compact = " ".join(str(text or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1] + "…"


def _line_at(content: str, offset: int) -> tuple[int, str]:
    line_no = content.count("\n", 0, offset) + 1
    start = content.rfind("\n", 0, offset) + 1
    end = content.find("\n", offset)
    if end < 0:
        end = len(content)
    return line_no, content[start:end].rstrip("\r")


def _redact(value: str) -> str:
    """First 4 chars + length: enough to locate, not enough to reuse."""
    return f"{value[:4]}*** (len={len(value)})"


def _is_placeholder(value: str) -> bool:
    if _SECRET_PLACEHOLDER_RE.match(value):
        return True
    lowered = value.lower()
    return "os.environ" in lowered or "getenv(" in lowered


def _redact_line(line: str) -> str:
    text = line
    for _kind, pattern, group in _SECRET_PATTERNS:
        if group is None:
            continue

        def _replace(match: re.Match[str], group: int = group) -> str:
            try:
                secret = match.group(group)
            except IndexError:
                return match.group(0)
            return match.group(0).replace(secret, _redact(secret))

        text = pattern.sub(_replace, text)
    return _clip(text)


def _scan_secrets(path: str, content: str, category: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    seen_lines: set[int] = set()
    for _kind, pattern, group in _SECRET_PATTERNS:
        for match in pattern.finditer(content):
            try:
                offset = match.start(group) if group is not None else match.start()
            except IndexError:
                continue
            if group is not None and _is_placeholder(match.group(group)):
                continue
            line_no, line = _line_at(content, offset)
            if line_no in seen_lines:
                continue
            seen_lines.add(line_no)
            findings.append(_finding("secret-leak", path, line_no,
                                     _redact_line(line), category=category))
            if len(findings) >= MAX_FINDINGS_PER_RULE_PER_FILE:
                return findings
    return findings


def _if0_blocks(lines: Sequence[str]) -> list[tuple[int, int, bool]]:
    blocks: list[tuple[int, int, bool]] = []
    index = 0
    while index < len(lines):
        if not _IF0_START_RE.match(lines[index].strip()):
            index += 1
            continue
        start = index
        depth = 1
        cursor = index + 1
        while cursor < len(lines):
            stripped = lines[cursor].strip()
            if _ENDIF_RE.match(stripped):
                depth -= 1
            elif _IF_ANY_RE.match(stripped):
                depth += 1
            if depth == 0:
                break
            cursor += 1
        terminated = cursor < len(lines)
        end = cursor if terminated else len(lines) - 1
        blocks.append((start, end, terminated))
        index = cursor + 1
    return blocks


def _if0_debug_findings(path: str, lines: Sequence[str], category: str,
                        reported_lines: set[int]) -> list[dict[str, Any]]:
    """``#if 0`` is normal firmware conditional compilation, not residue.

    Only a disabled block that still contains debug output is reported; blocks
    wrapping ordinary business code (or empty blocks) stay silent.  Lines already
    flagged by the literal-marker pass are not counted twice.
    """
    findings: list[dict[str, Any]] = []
    for start, end, terminated in _if0_blocks(lines):
        inner_start = start + 2  # 1-based line after #if 0
        inner_end = end if terminated else end + 1
        debug_lines = [line_no for line_no in range(inner_start, inner_end + 1)
                       if line_no not in reported_lines
                       and DEBUG_BLOCK_MARKER_RE.search(lines[line_no - 1])]
        if not debug_lines:
            continue
        findings.append(_finding(
            "debug-residue", path, start + 1,
            f"#if 0 禁用块内含调试输出（首次在第 {debug_lines[0]} 行，"
            f"共 {len(debug_lines)} 处）", category=category))
    return findings


def _todo_run_findings(path: str, lines: Sequence[str],
                       category: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    run_start: int | None = None
    for index in range(len(lines) + 1):
        is_todo = (index < len(lines)
                   and bool(_TODO_LINE_RE.match(lines[index])))
        if is_todo and run_start is None:
            run_start = index
        elif not is_todo and run_start is not None:
            run_len = index - run_start
            if run_len >= TODO_RUN_MIN_LINES:
                findings.append(_finding(
                    "debug-residue", path, run_start + 1,
                    f"连续 {run_len} 行 TODO/FIXME 注释", category=category,
                    severity="P2"))
            run_start = None
    return findings


def _scan_debug(path: str, content: str, category: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    lines = content.splitlines()
    reported: set[int] = set()
    for line_no, line in enumerate(lines, 1):
        if any(marker in line for marker in DEBUG_STRING_MARKERS) \
                or "assert(0)" in line:
            findings.append(_finding("debug-residue", path, line_no, line,
                                     category=category))
            reported.add(line_no)
            if len(findings) >= MAX_FINDINGS_PER_RULE_PER_FILE:
                return findings
    findings.extend(_if0_debug_findings(path, lines, category, reported))
    findings.extend(_todo_run_findings(path, lines, category))
    return findings


def _artifact_hit(path: str) -> str:
    segments = [segment for segment in path.lower().split("/") if segment]
    if not segments:
        return ""
    for segment in segments[:-1]:
        if segment in ARTIFACT_DIR_NAMES or segment.endswith(".egg-info"):
            return f"缓存/产物目录 {segment}"
    name = segments[-1]
    if name in ARTIFACT_NAMES:
        return f"禁止入库文件 {name}"
    for suffix in ARTIFACT_SUFFIXES:
        if name.endswith(suffix):
            return f"构建/编译产物扩展名 {suffix}"
    return ""


def _temp_hit(path: str) -> str:
    lowered = path.lower()
    segments = [segment for segment in lowered.split("/") if segment]
    if not segments:
        return ""
    name = segments[-1]
    if name in TEMP_NAMES:
        return f"系统临时文件 {segments[-1]}"
    if name.startswith("~$"):
        return "Office 临时锁文件"
    if name.startswith("copy of ") or COPY_OF_RE.match(name):
        return "Copy of 副本"
    if DUPLICATE_COPY_RE.search(name):
        return "重复副本（(1)/(2) 命名）"
    for suffix in TEMP_SUFFIXES:
        if name.endswith(suffix):
            return f"备份/临时扩展名 {suffix}"
    if LOG_NAME_RE.search(name) and not lowered.startswith(TEMP_EVIDENCE_PREFIX):
        return "编辑器/编译日志"
    return ""


def _filename_problem(path: str) -> str:
    # svnlook changed 对新增目录输出带尾斜杠的条目（"A   4.软件设计/3.2源代码/新目录/"）。
    # 旧实现把尾斜杠当"路径分隔符异常"报 P1，整仓导入时会把每个新增目录都算成问题；
    # 生产实测 3 条「文件名跨平台不安全」全部是正常目录（2026-11-28 只读取证）。
    path = str(path or "").rstrip("/")
    if not path:
        return "路径为空"
    if path.startswith("/") or "//" in path:
        return "路径分隔符异常"
    if _WINDOWS_UNSAFE_CHARS.search(path):
        return "含 Windows 非法字符或控制字符"
    if len(path) > _PATH_MAX_CHARS:
        return f"路径超过 {_PATH_MAX_CHARS} 字符"
    for segment in path.split("/"):
        if segment in (".", ".."):
            return "含相对路径段"
        if segment.endswith((" ", ".")):
            return f"路径段 {segment!r} 以空格或点结尾"
        base = segment.split(".", 1)[0].lower()
        if base in _WINDOWS_RESERVED_NAMES:
            return f"路径段 {segment!r} 是 Windows 保留设备名"
        if len(segment.encode("utf-8")) > _SEGMENT_MAX_BYTES:
            return f"路径段超过 {_SEGMENT_MAX_BYTES} 字节"
    return ""


def _history_hit(path: str, category: str) -> str:
    parts = [part for part in path.split("/") if part]
    for segment in parts[:-1]:
        if HISTORY_DIR_RE.search(segment):
            return f"history 备份目录 {segment}"
    if not parts:
        return ""
    stem = parts[-1].rsplit(".", 1)[0]
    if category != "source" and stem.lower() != "history" \
            and HISTORY_FILE_RE.search(parts[-1]):
        return f"history 备份文件 {parts[-1]}"
    return ""


def _is_binary(snapshot: dict[str, Any]) -> bool:
    return bool(snapshot.get("is_binary")) or snapshot.get("content") is None


def _size_bytes(snapshot: dict[str, Any]) -> int:
    raw = snapshot.get("size")
    try:
        size = int(raw)
    except (TypeError, ValueError):
        size = -1
    if size >= 0:
        return size
    content = snapshot.get("content")
    if isinstance(content, str):
        return len(content.encode("utf-8", "replace"))
    return 0


def _human_size(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} B"


def _encoding_problem(encoding: Any, content: str) -> str:
    normalized = str(encoding or "").strip().lower().replace("_", "-")
    if normalized and normalized not in ALLOWED_ENCODINGS:
        return (f"编码 {normalized} 解码失败（UTF-8/GBK/GB18030/GB2312 均可接受，"
                "可能是真二进制或被截断）")
    if "\x00" in content:
        return "文本含 NUL 控制字符（可能是真二进制或被截断）"
    # 混合编码的中文工程很常见（同一文件里 GBK 与 UTF-8 注释并存），任何单一编码
    # 都会留下 U+FFFD。零星坏字节不代表"无法识别"，只有系统性失败才算：坏字节
    # ≥20 个且占比 ≥1%（真二进制/截断会成片坏；生产实测 waitWnd.c 只坏几个字节）。
    bad = content.count("\ufffd")
    if bad >= 20 and bad / max(len(content), 1) >= 0.01:
        return "文本含解码替换符 U+FFFD（成片无法解码，可能是真二进制或被截断）"
    return ""


def _crlf_mixed_line(content: str) -> int:
    endings = [(match.start(), match.group(0))
               for match in _NEWLINE_RE.finditer(content)]
    if not endings:
        return 0
    first_style = endings[0][1]
    for offset, style in endings:
        if style != first_style:
            return content.count("\n", 0, offset) + 1
    return 0


def _sorted(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def _key(item: dict[str, Any]) -> tuple[Any, ...]:
        severity = item["severity"]
        rank = (SEVERITY_ORDER.index(severity)
                if severity in SEVERITY_ORDER else len(SEVERITY_ORDER))
        return rank, item["path"], item["line"], item["rule_id"], item["snippet"]

    return sorted(findings, key=_key)


def weighted_score(findings: Sequence[dict[str, Any]]) -> int:
    """Public score contribution: non-actionable and P2 findings add nothing."""
    return sum(SEVERITY_WEIGHTS.get(str(item.get("severity")), 0)
               for item in findings if item.get("actionable", True))


def _large_file_finding(path: str, size: int, category: str,
                        threshold: int) -> dict[str, Any]:
    extra = (f"源代码大文本阈值 {_human_size(SOURCE_TEXT_BYTES)}"
             if category == "source"
             else f"该类别阈值 {_human_size(threshold)}（事实表 P95 远低于此）")
    severity = "P1" if category == "source" else "P2"
    return _finding("large-file", path, 0,
                    f"{_human_size(size)} 超过{_human_size(threshold)}",
                    category=category, severity=severity, extra=extra)


def scan(snapshot: Sequence[dict[str, Any]] | None, *,
         big_file_bytes: int = BIG_FILE_BYTES,
         huge_commit_files: int = HUGE_COMMIT_FILES,
         binary_allowed_prefixes: Sequence[str] | None = None) -> list[dict[str, Any]]:
    """Evaluate one commit's change snapshots and return sorted findings.

    ``big_file_bytes`` is kept for backwards compatibility with rc19 callers; it
    is only used for the legacy fallback where a path is outside every known
    category (category threshold from CATEGORY_LARGE_BYTES applies otherwise).
    ``binary_allowed_prefixes`` is likewise legacy and no longer needed: binary
    placement is now decided by the directory category table.

    Pure function: no I/O, no network, no model.  Findings are sorted by
    severity, then path, line, rule id and snippet, so two calls on the same
    snapshot return identical lists (and reordering the snapshot does not change
    the result).
    """
    del big_file_bytes, binary_allowed_prefixes  # legacy rc19 parameters
    files = [item for item in (snapshot or []) if isinstance(item, dict)]
    findings: list[dict[str, Any]] = []

    for item in files:
        path = str(item.get("path") or "").strip()
        if not path:
            continue
        if str(item.get("change") or "").strip().upper().startswith("D"):
            continue

        info = classify_path(path)
        category = info["category"]

        artifact = _artifact_hit(path)
        if artifact:
            findings.append(_finding("artifact-committed", path, 0, artifact,
                                     category=category))

        temp = _temp_hit(path)
        has_temp = bool(temp)
        if temp:
            findings.append(_finding("temp-file", path, 0, temp,
                                     category=category))

        problem = _filename_problem(path)
        if problem:
            findings.append(_finding("filename-unsafe", path, 0, problem,
                                     category=category))

        history = ""
        if category in RULE_POLICY["history-copy"]["categories"]:
            history = _history_hit(path, category)
        if history:
            findings.append(_finding("history-copy", path, 0, history,
                                     category=category))

        size = _size_bytes(item)
        binary = _is_binary(item)

        if category in RULE_POLICY["web-in-hardware"]["categories"] \
                and path.lower().endswith(WEB_FILE_EXTS):
            findings.append(_finding(
                "web-in-hardware", path, 0,
                f"硬件/图纸目录出现网页文件 {path.rsplit('/', 1)[-1]}",
                category=category))

        if category == "source":
            if size > SOURCE_TEXT_BYTES and path.lower().endswith(SOURCE_TEXT_EXTS):
                findings.append(_large_file_finding(
                    path, size, category, SOURCE_TEXT_BYTES))
            if path.lower().endswith(SOURCE_BINARY_DENY_EXTS):
                findings.append(_finding(
                    "binary-in-source", path, 0,
                    f"归档/媒体文件（{_human_size(size)}）放进了源代码目录",
                    category=category))
        else:
            limit = CATEGORY_LARGE_BYTES.get(category, 128 * 1024 * 1024)
            if size > limit:
                findings.append(_large_file_finding(path, size, category, limit))

        content = item.get("content")
        if binary or not isinstance(content, str) or not content:
            # Binaries never carry content rules; their path/size rules already ran.
            continue

        encoding_problem = ""
        if category in RULE_POLICY["encoding-unreadable"]["categories"]:
            encoding_problem = _encoding_problem(item.get("encoding"), content)
        if encoding_problem:
            findings.append(_finding("encoding-unreadable", path, 0,
                                     encoding_problem, category=category))

        findings.extend(_scan_secrets(path, content, category))

        if category != "source" or has_temp:
            # Content quality (debug residue / line endings) only applies to
            # source files; editor/build logs already carry a temp-file finding.
            continue

        crlf_line = _crlf_mixed_line(content)
        if crlf_line:
            findings.append(_finding("crlf-mixed", path, crlf_line,
                                     "同一文件混用 CRLF 与 LF 行尾",
                                     category=category))
        findings.extend(_scan_debug(path, content, category))

    if len(files) > huge_commit_files:
        findings.append(_finding(
            "huge-commit", "", 0,
            f"本次变更 {len(files)} 个文件，超过阈值 {huge_commit_files}",
            category="other", severity="P2"))

    return _sorted(findings)
