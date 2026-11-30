"""Thin bridge to VisualSVN Server.

Repository lifecycle is driven through the vendor tooling:
  * creation/rename  -> VisualSVN PowerShell module (keeps the console in sync)
  * copy/template    -> svnadmin hotcopy / svn import
  * delete           -> move into the console's recycle bin (never os.remove)
Authorization is expressed in the standard Subversion authz format that
VisualSVN reads from <repo>/conf/VisualSVN-SvnAuthz.ini.
"""
from __future__ import annotations

import hmac
import locale
import logging
import os
import re
import shutil
import stat
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Iterable

import config
import svn_local


class VsError(RuntimeError):
    pass


# ------------------------------------------------------------------- cache --
_CACHE: dict[str, tuple[float, object]] = {}
_CACHE_LOCK = threading.Lock()


def cached(key: str, ttl: float, producer):
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and hit[0] > now:
            return hit[1]
    value = producer()
    with _CACHE_LOCK:
        _CACHE[key] = (now + ttl, value)
    return value


def invalidate(prefix: str = "") -> None:
    with _CACHE_LOCK:
        for key in [k for k in _CACHE if k.startswith(prefix)]:
            _CACHE.pop(key, None)


def _looks_cjk(text: str) -> bool:
    return any("\u3400" <= ch <= "\u9fff" for ch in text)


def repair_mojibake(text: str) -> str:
    """Fix SVN's double-encoded UTF-8 output on Windows (svn log --xml).

    With no console, svn sometimes emits UTF-8 bytes decoded as cp1252 and
    re-encoded as UTF-8 (e.g. "调整" -> "è°ƒ..."). Only repair when the
    original has no CJK but the cp1252 round-trip produces CJK, so normal
    Latin text and file contents are untouched.
    """
    if not text or _looks_cjk(text):
        return text
    reverse = {}
    for byte in range(256):
        try:
            reverse[bytes([byte]).decode("cp1252")] = byte
        except UnicodeDecodeError:
            # Python cp1252 leaves 0x81/0x8D/0x8F/0x90/0x9D undefined; SVN
            # still emits them as the matching control characters.
            reverse[chr(byte)] = byte
    try:
        raw = bytes(reverse[ch] for ch in text)
        fixed = raw.decode("utf-8")
    except (KeyError, UnicodeDecodeError):
        return text
    return fixed if _looks_cjk(fixed) else text


def _decode(raw: bytes | str) -> str:
    """Decode SVN CLI output.

    Paths/messages use the console code page while file contents in a diff can
    be arbitrary bytes. Decoding the whole buffer strictly fails on a single bad
    byte, which used to turn every Chinese path into U+FFFD; decode line by line
    and fall back per line instead.
    """
    if isinstance(raw, str):
        return raw
    if not raw:
        return ""
    preferred = locale.getpreferredencoding(False) or ""
    candidates = ["utf-8", "cp936", "gb18030"]
    if preferred and preferred.lower() not in ("utf-8", "utf8", "cp65001", "cp936", "gbk", "gb18030"):
        candidates.append(preferred)
    candidates.append("cp1252")
    out: list[str] = []
    for line in raw.splitlines(keepends=True):
        for enc in candidates:
            try:
                out.append(line.decode(enc))
                break
            except (UnicodeDecodeError, LookupError):
                continue
        else:
            out.append(line.decode("utf-8", "replace"))
    return "".join(out)


def _run(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        args,
        capture_output=True,
        timeout=timeout,
    )
    return subprocess.CompletedProcess(
        args,
        proc.returncode,
        _decode(proc.stdout or b""),
        _decode(proc.stderr or b""),
    )


def _run_svnlook(args: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    """svnlook 专用：与 `_run` 同形状，但用 svn_local 的脱离控制台调用方式。

    svnlook 的 ANSI argv 转换取“继承的控制台输出码页”，UTF-8 控制台（65001）
    下中文仓路径会 E720003；`svn` 走的是 file:/// 百分号编码 URL（纯 ASCII
    argv），不受此影响，所以只有 svnlook 需要这个封装。
    """
    proc = svn_local.run_svnlook(config.SVNLOOK, args, timeout=timeout)
    return subprocess.CompletedProcess(
        [config.SVNLOOK] + list(args),
        proc.returncode,
        _decode(proc.stdout or b""),
        _decode(proc.stderr or b""),
    )


def _visualsvn_available() -> bool:
    """True when the VisualSVN Server PowerShell module exists on this host."""
    try:
        return os.path.isfile(config.PS_MODULE)
    except (OSError, TypeError):
        return False


def _ps_quote(text: str) -> str:
    """Escape a value for a single-quoted PowerShell literal."""
    return str(text).replace("'", "''")


def _ps(script: str, timeout: int = 180) -> str:
    """Run a PowerShell snippet with the VisualSVN module imported."""
    full = (
        "$ErrorActionPreference='Stop';"
        f"Import-Module '{config.PS_MODULE}' -Force -WarningAction SilentlyContinue;"
        + script
    )
    proc = _run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", full],
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise VsError((proc.stderr or proc.stdout or "PowerShell failed").strip())
    return (proc.stdout or "").strip()


# --------------------------------------------------------------------- repos --
@dataclass
class Repo:
    name: str
    size_bytes: int = 0
    revision: int = 0
    last_changed: str = ""
    last_author: str = ""
    uuid: str = ""
    readonly: bool = False

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "size_bytes": self.size_bytes,
            "size_text": human_size(self.size_bytes),
            "revision": self.revision,
            "last_changed": self.last_changed,
            "last_author": self.last_author,
            "uuid": self.uuid,
            "readonly": self.readonly,
            "url": config.repo_url(self.name),
        }


def human_size(num: int) -> str:
    value = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def repo_path(name: str) -> str:
    """Resolve a repository path, refusing traversal outside REPOS_ROOT.

    VisualSVN allows Unicode repository names (production uses names such as
    "26218_DEM.GJ.GDJ206_SampleRailSaw1810EA"), so the guard validates the shape
    (one path component, no traversal) instead of an ASCII-only pattern.
    """
    invalid = os.path.join(config.REPOS_ROOT, "__invalid_repo_name__")
    if not isinstance(name, str):
        return invalid
    candidate = name.strip()
    if (not candidate or candidate in (".", "..")
            or "/" in candidate or "\\" in candidate or "\x00" in candidate
            or candidate.endswith(".") or candidate.endswith(" ")):
        return invalid
    root = os.path.realpath(config.REPOS_ROOT)
    path = os.path.realpath(os.path.join(root, candidate))
    if os.path.dirname(path) != root:
        return invalid
    return path


def _normalize_repo_path(path: str) -> str:
    """Normalize a repository-relative path; refuse traversal."""
    raw = str(path or "/").strip().replace("\\", "/")
    if not raw.startswith("/"):
        raw = "/" + raw
    parts: list[str] = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise VsError("路径不合法")
        parts.append(part)
    return "/" + "/".join(parts) if parts else "/"


def _repo_uri(name: str, path: str = "/") -> str:
    from pathlib import Path
    from urllib.parse import quote

    base = Path(repo_path(name)).as_uri()
    normalized = _normalize_repo_path(path)
    if normalized == "/":
        return base
    encoded = "/".join(quote(part, safe="") for part in normalized.strip("/").split("/"))
    return base + "/" + encoded


def _friendly_svn_error(text: str, fallback: str) -> str:
    """Map svn stderr to a user-facing message without server paths.

    Raw SVN errors contain `file:///D:/SVNRepo/...`; returning them to ordinary
    accounts leaks the server layout.
    """
    low = (text or "").lower()
    if ("w160013" in low or "e160013" in low or "path not found" in low
            or "w170000" in low or "e170000" in low):
        return "目录或文件不存在"
    if "w195007" in low or "refers to a directory" in low or "is a directory" in low:
        return "这是目录，请选择文件预览"
    if "not a directory" in low or "e195012" in low:
        return "该路径不是目录"
    return fallback


def list_repo_tree(name: str, path: str = "/") -> dict:
    """List one repository directory (HEAD) for the web file browser."""
    import xml.etree.ElementTree as ET

    if not repo_exists(name):
        raise VsError(f"仓库不存在：{name}")
    normalized = _normalize_repo_path(path)
    uri = _repo_uri(name, normalized)
    proc = _run([config.SVN, "ls", "--xml", "--non-interactive", "-r", "HEAD", uri], timeout=60)
    if proc.returncode != 0:
        import logging
        logging.warning("repo tree failed for %s %s: %s", name, normalized, (proc.stderr or proc.stdout or "")[:500])
        raise VsError(_friendly_svn_error(proc.stderr or proc.stdout or "", "读取目录失败"))
    try:
        root = ET.fromstring(proc.stdout)
    except ET.ParseError:
        raise VsError("目录结构解析失败")
    items = []
    for entry in root.findall(".//entry"):
        kind = entry.get("kind") or "file"
        entry_name = (entry.findtext("name") or "").strip()
        if not entry_name:
            continue
        commit = entry.find("commit")
        items.append({
            "name": entry_name,
            "path": (normalized.rstrip("/") + "/" + entry_name) if normalized != "/" else "/" + entry_name,
            "kind": kind,
            "size": int(entry.findtext("size") or 0) if kind == "file" else 0,
            "revision": int(commit.get("revision") or 0) if commit is not None else 0,
            "author": (commit.findtext("author") or "").strip() if commit is not None else "",
            "date": (commit.findtext("date") or "").strip() if commit is not None else "",
        })
    items.sort(key=lambda item: (0 if item["kind"] == "dir" else 1, item["name"].lower()))
    youngest = youngest_revision(name)
    return {"path": normalized, "revision": youngest, "items": items}


def read_repo_file(name: str, path: str, revision: int | None = None,
                   limit: int = 2 * 1024 * 1024) -> dict:
    """Return one file's content at a revision (text preview; binary flagged)."""
    import subprocess

    if not repo_exists(name):
        raise VsError(f"仓库不存在：{name}")
    normalized = _normalize_repo_path(path)
    if normalized == "/":
        raise VsError("请选择一个文件")
    rev = str(int(revision)) if revision else "HEAD"
    if not revision:
        head = youngest_revision(name)
        rev = str(head) if head else "HEAD"
    uri = _repo_uri(name, normalized)
    proc = subprocess.run(
        [config.SVN, "cat", "--non-interactive", "-r", rev, uri],
        capture_output=True, timeout=60,
    )
    if proc.returncode != 0:
        import logging
        raw_err = _decode(proc.stderr or proc.stdout or b"")
        logging.warning("repo file failed for %s %s: %s", name, normalized, raw_err[:500])
        raise VsError(_friendly_svn_error(raw_err, "读取文件失败"))
    raw = proc.stdout or b""
    size = len(raw)
    truncated = size > limit
    data = raw[:limit]
    binary = b"\x00" in data[:8192]
    return {
        "path": normalized,
        "revision": rev,
        "size": size,
        "binary": binary,
        "truncated": truncated,
        "text": "" if binary else _decode(data),
    }


def repo_file_bytes(name: str, path: str, revision: int | None = None) -> bytes:
    """Raw file bytes (downloads / image / PDF / office parsing)."""
    import subprocess

    if not repo_exists(name):
        raise VsError(f"仓库不存在：{name}")
    normalized = _normalize_repo_path(path)
    if normalized == "/":
        raise VsError("请选择一个文件")
    rev = str(int(revision)) if revision else "HEAD"
    if not revision:
        head = youngest_revision(name)
        rev = str(head) if head else "HEAD"
    uri = _repo_uri(name, normalized)
    proc = subprocess.run(
        [config.SVN, "cat", "--non-interactive", "-r", rev, uri],
        capture_output=True, timeout=120,
    )
    if proc.returncode != 0:
        raw_err = _decode(proc.stderr or proc.stdout or b"")
        raise VsError(_friendly_svn_error(raw_err, "读取文件失败"))
    return proc.stdout or b""


def repo_path_kind(name: str, path: str) -> str:
    """Return 'file' or 'dir' for a repository path."""
    normalized = _normalize_repo_path(path)
    if normalized == "/":
        return "dir"
    proc = _run([config.SVN, "info", "--non-interactive", "--show-item", "kind",
                 _repo_uri(name, normalized)], timeout=60)
    if proc.returncode != 0:
        raise VsError(_friendly_svn_error(proc.stderr or proc.stdout or "", "路径不存在"))
    kind = (proc.stdout or "").strip().lower()
    if kind not in ("file", "dir"):
        raise VsError("路径不存在")
    return kind


def repo_file_diff(name: str, revision: int, path: str) -> tuple[str, bool]:
    """Diff of one changed file between `revision` and its parent."""
    rev = int(revision)
    if rev < 1:
        raise VsError("版本号必须大于 0")
    normalized = _normalize_repo_path(path)
    uri = _repo_uri(name, normalized)
    proc = _run([config.SVN, "diff", "--non-interactive", "-c", str(rev), uri], timeout=180)
    if proc.returncode != 0:
        raise VsError(_friendly_svn_error(proc.stderr or proc.stdout or "", "读取文件差异失败"))
    text = proc.stdout or ""
    limit = config.DIFF_LIMIT
    raw = text.encode("utf-8", "replace")
    if len(raw) > limit:
        raw = raw[:limit]
        cut = raw.rfind(b"\n")
        if cut > limit // 2:
            raw = raw[:cut]
        text = raw.decode("utf-8", "replace")
        truncated = True
    else:
        truncated = False
    return text, truncated


def export_path(name: str, path: str, destination: str) -> None:
    """svn export one file/dir at HEAD into a local destination."""
    normalized = _normalize_repo_path(path)
    uri = _repo_uri(name, normalized)
    os.makedirs(os.path.dirname(destination) or ".", exist_ok=True)
    proc = _run([config.SVN, "export", "--non-interactive", "--force", "--ignore-externals",
                 "-q", uri, destination], timeout=600)
    if proc.returncode != 0:
        raise VsError(_friendly_svn_error(proc.stderr or proc.stdout or "", "导出失败"))


def repo_diff(name: str, revision: int) -> tuple[str, bool]:
    """Unified diff for one revision, using a file URL so Unicode repo paths work."""
    from pathlib import Path

    path = repo_path(name)
    if not os.path.isfile(os.path.join(path, "format")):
        raise VsError(f"仓库不存在：{name}")
    rev = int(revision)
    if rev < 1:
        raise VsError("版本号必须大于 0")
    proc = _run([config.SVN, "diff", "--non-interactive", "-c", str(rev),
                 Path(path).as_uri()], timeout=180)
    if proc.returncode != 0:
        raise VsError((proc.stderr or proc.stdout or "读取差异失败").strip()[:500])
    text = proc.stdout or ""
    truncated = False
    limit = config.DIFF_LIMIT
    raw = text.encode("utf-8", "replace")
    if len(raw) > limit:
        raw = raw[:limit]
        cut = raw.rfind(b"\n")
        if cut > limit // 2:
            raw = raw[:cut]
        text = raw.decode("utf-8", "replace")
        truncated = True
    return text, truncated


def repo_exists(name: str) -> bool:
    return os.path.isfile(os.path.join(repo_path(name), "format"))


def youngest_revision(name: str = "", path: str | None = None) -> int:
    """Youngest revision without spawning svnlook when possible.

    FSFS keeps it in ``<repo>/db/current``: reading that file is ~100x cheaper
    than a subprocess and, unlike svnlook/svnadmin, it cannot be affected by the
    Windows console code page (Subversion derives its ANSI argv conversion from
    the inherited console output code page; see backend/svn_local.py). Falls
    back to svnlook for non-FSFS repos, now through the console-independent
    ``_run_svnlook``.
    """
    repo_dir = path if path is not None else repo_path(name)
    try:
        with open(os.path.join(repo_dir, "db", "current"), "rb") as fh:
            head = fh.read(64).split()
        if head:
            return int(head[0])
    except (OSError, ValueError, IndexError):
        pass
    try:
        return int(_run_svnlook(["youngest", repo_dir]).stdout.strip() or 0)
    except Exception:
        return 0


def list_repo_names() -> list[str]:
    if not os.path.isdir(config.REPOS_ROOT):
        return []
    names = []
    for entry in os.scandir(config.REPOS_ROOT):
        if entry.is_dir() and os.path.isfile(os.path.join(entry.path, "format")):
            names.append(entry.name)
    return sorted(names, key=str.lower)


def dir_size(path: str) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def repo_info(name: str) -> Repo:
    return cached(f"info:{name}", 20.0, lambda: _repo_info(name))  # type: ignore[return-value]


def _repo_info(name: str) -> Repo:
    path = repo_path(name)
    if not repo_exists(name):
        raise VsError(f"仓库 {name} 不存在")
    repo = Repo(name=name, size_bytes=cached(f"size:{name}", 120.0, lambda: dir_size(path)))  # type: ignore[arg-type]
    repo.revision = youngest_revision(name, path)
    if repo.revision > 0:
        try:
            # svnlook info prints: author, timestamp, revision, message
            meta = _run_svnlook(["info", "-r", str(repo.revision), path]).stdout
            lines = meta.splitlines()
            if lines:
                repo.last_author = lines[0].strip()
            if len(lines) > 1:
                stamp = lines[1].strip()
                repo.last_changed = stamp.split(" (")[0].strip()
        except Exception:
            pass
    try:
        repo.uuid = _run_svnlook(["uuid", path]).stdout.strip()
    except Exception:
        pass
    return repo


# ------------------------------------------------------------------ create --
def create_repo(name: str, template: str | None = None) -> str:
    """Create a repository. Returns the effective authz text of the new repo."""
    path = repo_path(name)
    if os.path.exists(path):
        raise VsError(f"目标已存在：{name}")
    if template and template != "empty":
        _copy_template(template, name)
        invalidate()
        return read_authz(name)
    # Direct svnadmin create is ~100ms; the PowerShell VisualSVN cmdlet costs
    # ~1.5s per call, which dominated bulk creation throughput. svnadmin on
    # Windows mangles non-ASCII paths on the command line (produces a GBK-named
    # directory that does not match the requested Unicode name), so create in
    # an ASCII staging dir and rename in Python.
    os.makedirs(config.REPOS_ROOT, exist_ok=True)
    staging = os.path.join(config.REPOS_ROOT, ".create-" + uuid.uuid4().hex)
    try:
        proc = _run([config.SVNADMIN, "create", staging])
        if proc.returncode != 0:
            raise VsError((proc.stderr or proc.stdout or "创建仓库失败").strip()[:500])
        os.replace(staging, path)
    except Exception:
        _rmtree_force(staging)
        raise
    invalidate()
    return read_authz(name)


def template_roots() -> list[str]:
    return [root for root in config.TEMPLATE_DIRS]


def template_path(template: str) -> str:
    """Resolve a template id against every configured root."""
    if not template or any(ch in template for ch in ("/", "\\")) or ".." in template:
        raise VsError(f"模板标识不合法：{template}")
    for root in config.TEMPLATE_DIRS:
        candidate = os.path.join(root, template)
        if os.path.isdir(candidate):
            return candidate
    raise VsError(f"模板不存在：{template}")


def _template_meta(folder: str) -> dict:
    meta_file = os.path.join(folder, "template.json")
    if os.path.isfile(meta_file):
        try:
            import json

            with open(meta_file, "r", encoding="utf-8-sig") as fh:
                return json.load(fh) or {}
        except Exception:
            return {}
    return {}


TEMPLATE_META_FILES = {"template.json", "authz.ini"}


def _template_kind(folder: str) -> str:
    """repo = full Subversion repository, folder = plain file tree."""
    if os.path.isfile(os.path.join(folder, "format")):
        return "repo"
    if os.path.isdir(os.path.join(folder, "content")):
        return "folder"
    for entry in os.listdir(folder):
        if entry.startswith(".") or entry in TEMPLATE_META_FILES:
            continue
        return "folder"
    return ""


def _template_content_dir(folder: str) -> str:
    content = os.path.join(folder, "content")
    return content if os.path.isdir(content) else folder


def _template_authz(folder: str, kind: str) -> str:
    candidates = []
    if kind == "repo":
        candidates.append(os.path.join(folder, "conf", "VisualSVN-SvnAuthz.ini"))
    candidates.append(os.path.join(folder, "authz.ini"))
    for path in candidates:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
                return fh.read()
    return ""


def template_authz(template: str) -> str:
    """Permission file shipped with a template (before it is copied)."""
    try:
        folder = template_path(template)
    except VsError:
        return ""
    return _template_authz(folder, _template_kind(folder))


def repo_templates() -> list[dict]:
    """Templates live outside the repositories root, so they are never listed
    as repositories and never served over SVN."""
    out: list[dict] = []
    seen: set[str] = set()
    for root in config.TEMPLATE_DIRS:
        if not os.path.isdir(root):
            continue
        for entry in sorted(os.listdir(root)):
            folder = os.path.join(root, entry)
            if not os.path.isdir(folder) or entry.startswith(".") or entry in seen:
                continue
            kind = _template_kind(folder)
            if not kind:
                continue
            seen.add(entry)
            meta = _template_meta(folder)
            authz = _template_authz(folder, kind)
            out.append(
                {
                    "name": entry,
                    "kind": kind,
                    "label": meta.get("label") or entry,
                    "description": meta.get("description", ""),
                    "has_authz": bool(authz.strip()),
                    "root": root,
                }
            )
    # legacy: tpl-* repositories kept inside the repositories root
    for name in list_repo_names():
        if name.lower().startswith("tpl-"):
            out.append(
                {
                    "name": name,
                    "kind": "repo",
                    "label": name[4:],
                    "description": "",
                    "has_authz": True,
                    "root": config.REPOS_ROOT,
                }
            )
    return out


def _rmtree_force(path: str) -> None:
    """Remove a tree even when SVN template files carry the read-only attribute.

    shutil.rmtree() raises WinError 5 on such files; a cross-volume
    shutil.move() ends with that rmtree, which is exactly how template copies
    failed with "...\\tplrepo-*\\repo\\db\\revs\\0\\0".
    """
    def _onerror(func, target, _exc):
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except Exception:
            pass

    shutil.rmtree(path, onerror=_onerror)


def _clear_readonly(root: str) -> None:
    for base, _dirs, files in os.walk(root):
        for name in files:
            try:
                os.chmod(os.path.join(base, name), stat.S_IWRITE)
            except OSError:
                pass


def _cleanup_template_staging(parent: str, max_age: float = 6 * 3600) -> None:
    """Drop .tplrepo-* leftovers from a crashed copy (best effort)."""
    try:
        entries = list(os.scandir(parent))
    except OSError:
        return
    now = time.time()
    for entry in entries:
        if not entry.name.startswith(".tplrepo-"):
            continue
        try:
            if entry.is_dir() and now - entry.stat().st_mtime > max_age:
                _rmtree_force(entry.path)
        except OSError:
            continue


def _stage_plain_folder(folder: str) -> str:
    """Copy a plain template tree without its console metadata."""
    import tempfile

    staging = tempfile.mkdtemp(prefix="tpl-")
    for entry in os.listdir(folder):
        if entry in TEMPLATE_META_FILES or entry.startswith("."):
            continue
        src = os.path.join(folder, entry)
        dst = os.path.join(staging, entry)
        if os.path.isdir(src):
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)
    return staging


def _copy_template(template: str, name: str) -> None:
    try:
        folder = template_path(template)
    except VsError:
        folder = ""
    if folder:
        kind = _template_kind(folder)
        dst = repo_path(name)
        if kind == "repo":
            # SVN's Windows CLI mangles non-ASCII local paths in argv (the
            # production template root is D:\模板仓库). Copy the static template
            # tree with Python, set the UUID in an ASCII staging path, then move
            # the finished repository to its Unicode destination.
            import tempfile

            parent = os.path.dirname(dst)
            os.makedirs(parent, exist_ok=True)
            _cleanup_template_staging(parent)
            # Stage on the destination volume: shutil.move() across volumes
            # copies and then rmtree()s the source, and SVN template files can
            # be read-only -> WinError 5 on db\revs\0\0. A same-volume rename
            # avoids deleting the source tree entirely.
            staging = tempfile.mkdtemp(prefix=".tplrepo-", dir=parent)
            tmp_dst = os.path.join(staging, "repo")
            created = False
            try:
                shutil.copytree(folder, tmp_dst)
                _clear_readonly(tmp_dst)
                proc = _run([config.SVNADMIN, "setuuid", tmp_dst])
                if proc.returncode != 0:
                    raise VsError(proc.stderr.strip() or "模板仓库 setuuid 失败")
                os.replace(tmp_dst, dst)
                created = True
            except Exception:
                if created:
                    _rmtree_force(dst)
                raise
            finally:
                _rmtree_force(staging)
            authz = _template_authz(folder, kind)
            if authz.strip() and not os.path.isfile(authz_path(name)):
                write_authz(name, authz)
            return
        if kind == "folder":
            create_repo(name, template=None)
            source = _template_content_dir(folder)
            staging = ""
            try:
                staging = _stage_plain_folder(source)
                source = staging
                entries = [e for e in os.listdir(source) if not e.startswith(".")]
                if entries:
                    from pathlib import Path

                    proc = _run(
                        [config.SVN, "import", source, Path(dst).as_uri(),
                         "-m", f"从模板 {template} 初始化"],
                        timeout=900,
                    )
                    if proc.returncode != 0:
                        _rmtree_force(dst)
                        raise VsError(proc.stderr.strip() or "模板导入失败")
            finally:
                if staging:
                    _rmtree_force(staging)
            authz = _template_authz(folder, kind)
            if authz.strip():
                write_authz(name, authz)
            return
        raise VsError(f"模板目录结构不合法：{template}")
    # legacy: repository named tpl-* inside the repositories root
    if repo_exists(template):
        dst = repo_path(name)
        proc = _run([config.SVNADMIN, "hotcopy", repo_path(template), dst])
        if proc.returncode != 0:
            shutil.rmtree(dst, ignore_errors=True)
            raise VsError(proc.stderr.strip() or "hotcopy 失败")
        _run([config.SVNADMIN, "setuuid", dst])
        return
    raise VsError(f"模板不存在：{template}")


def copy_repo(src: str, dst_name: str) -> None:
    if not repo_exists(src):
        raise VsError(f"源仓库不存在：{src}")
    target = repo_path(dst_name)
    if os.path.exists(target):
        raise VsError(f"目标已存在：{dst_name}")
    proc = _run([config.SVNADMIN, "hotcopy", repo_path(src), target], timeout=900)
    if proc.returncode != 0:
        shutil.rmtree(target, ignore_errors=True)
        raise VsError(proc.stderr.strip() or "hotcopy 失败")
    invalidate()


# Errors that mean "VisualSVN does not manage a repository with this name", as
# opposed to a permission/lock problem. Matched on the fully-qualified error id
# (`CmdletizationQuery_NotFound`) and the object type (`PS_Svn_Repository`) so
# both English and Chinese PowerShell output are recognised.
_UNMANAGED_REPO_MARKERS = ("ps_svn_repository", "cmdletizationquery_notfound", "找不到任何")


def _is_unmanaged_repo_error(text: str) -> bool:
    raw = text or ""
    low = raw.lower()
    return any(marker in low or marker in raw for marker in _UNMANAGED_REPO_MARKERS)


def _friendly_rename_error(text: str) -> str:
    """Translate a VisualSVN cmdlet failure into a user-facing Chinese message.

    The raw PowerShell text can contain an English exception and a fully
    qualified .NET type; the rename dialog must never show that.
    """
    raw = text or ""
    low = raw.lower()
    if "noninteractive" in low or "read and prompt" in low:
        return "仓库改名失败：VisualSVN 命令需要交互确认，控制台无法自动完成；请升级到已修复的版本，或在 VisualSVN 控制台里改名。"
    if ("access is denied" in low or "sharing violation" in low or "拒绝访问" in raw
            or "being used by another process" in low or "另一个程序" in raw):
        return "仓库改名失败：仓库可能正在被 VisualSVN 使用，请稍后重试，或在 VisualSVN 控制台里改名。"
    return "仓库改名失败，请稍后重试；若仍失败，请在 VisualSVN 控制台里改名。"


def _fs_rename_blocker(path: str) -> str:
    """Why a filesystem rename would be unsafe, as a user-facing Chinese reason.

    A FSFS repository is a plain directory tree, and delete/restore already move
    it with filesystem operations. Rename only differs because a live server may
    hold handles: refuse when an unfinished transaction, a lock file or a SQLite
    WAL says the repository is in use, instead of renaming under a running
    process and letting the two views diverge.
    """
    if os.path.isdir(os.path.join(path, "db", "vdfs")):
        return "该仓库由 VisualSVN 的 VDFS 复制功能管理，不支持文件系统改名，请在 VisualSVN 控制台里改名。"
    for rel in (("db", "transactions"), ("db", "txn-protorevs")):
        folder = os.path.join(path, *rel)
        if not os.path.isdir(folder):
            continue
        try:
            if os.listdir(folder):
                return "仓库存在未完成的提交事务，暂不能改名；请稍后重试，或使用 VisualSVN 控制台。"
        except OSError:
            return "无法检查仓库事务状态，暂不能改名，请使用 VisualSVN 控制台。"
    # SVN's own path locks live in <repo>/locks as XML files without a .lock
    # suffix (they are semantic locks, not filesystem locks); a *.lock file
    # means a process holds the repository open.
    for folder in (path, os.path.join(path, "db"), os.path.join(path, "db", "transactions")):
        if not os.path.isdir(folder):
            continue
        try:
            names = os.listdir(folder)
        except OSError:
            return "无法检查仓库锁定状态，暂不能改名，请使用 VisualSVN 控制台。"
        for name in names:
            if name.lower().endswith(".lock"):
                return f"仓库存在锁定文件（{name}），可能正被占用；请稍后重试，或使用 VisualSVN 控制台。"
    for suffix in ("-wal", "-shm"):
        if os.path.isfile(os.path.join(path, "db", "rep-cache.db" + suffix)):
            return "仓库缓存文件正在被占用，暂不能改名；请稍后重试，或使用 VisualSVN 控制台。"
    return ""


def _fs_rename_repo(old: str, new: str, old_path: str, new_path: str) -> None:
    """Same-volume, no-overwrite directory rename with safety checks.

    os.rename() on Windows refuses to overwrite and either renames atomically or
    leaves both names untouched, so there is nothing to roll back when the call
    fails. A post-rename check still rolls back if the directory ended up in an
    unexpected state.
    """
    if os.path.dirname(old_path) != os.path.dirname(new_path):
        raise VsError("只能在同一个仓库根目录内改名")
    blocker = _fs_rename_blocker(old_path)
    if blocker:
        raise VsError(blocker)
    try:
        os.rename(old_path, new_path)
    except FileExistsError:
        raise VsError(f"目标已存在：{new}")
    except OSError as exc:
        logging.warning("filesystem rename failed for %s -> %s: %s", old, new, exc)
        raise VsError("仓库改名失败：仓库可能正在被使用或权限不足，请稍后重试；若仍失败，请在 VisualSVN 控制台里改名。") from exc
    if not repo_exists(new) or os.path.exists(old_path):
        try:
            os.rename(new_path, old_path)
        except OSError:
            logging.exception("filesystem rename rollback failed for %s -> %s", new, old)
        raise VsError("仓库改名后校验失败，已尝试回滚，请检查仓库根目录状态。")
    invalidate()


def rename_repo(old: str, new: str) -> dict:
    """Rename a repository; returns ``{"method": ..., "reason": ...}``.

    VisualSVN's Rename-SvnRepository is a CDXML cmdlet declared
    ``ConfirmImpact="High"``, so PowerShell asks for confirmation by default;
    ``_ps`` runs with ``-NonInteractive``, where that prompt becomes an error for
    every repository (native ones included). ``-Confirm:$false`` is required for
    the command to run at all.

    The cmdlet also resolves repositories by name under VisualSVN's configured
    RepositoriesRoot. The console's REPOS_ROOT is an independent setting (dev and
    uxlab runs point it at a temp copy), so a directory the server was never
    configured with cannot be found by the cmdlet, even though create/copy/delete
    all operate on it through the filesystem. Only for that exact "not managed
    here" error, and only after the safety checks above, fall back to renaming
    the directory the same way delete/restore already do.
    """
    old_path = repo_path(old)
    new_path = repo_path(new)
    if not repo_exists(old):
        raise VsError(f"仓库不存在：{old}")
    if os.path.exists(new_path):
        raise VsError(f"目标已存在：{new}")
    if _visualsvn_available():
        try:
            _ps(f"Rename-SvnRepository -Name '{_ps_quote(old)}' "
                f"-NewName '{_ps_quote(new)}' -Confirm:$false | Out-Null")
            invalidate()
            return {"method": "visualsvn", "reason": ""}
        except VsError as exc:
            raw = str(exc or "")
            if not _is_unmanaged_repo_error(raw):
                logging.warning("Rename-SvnRepository failed for %s -> %s: %s", old, new, raw)
                raise VsError(_friendly_rename_error(raw)) from exc
            reason = "仓库不在 VisualSVN 管理的仓库根内，改用文件系统改名"
    else:
        reason = "本机未安装 VisualSVN PowerShell 模块，改用文件系统改名"
    _fs_rename_repo(old, new, old_path, new_path)
    return {"method": "fs", "reason": reason}


def repo_tree(name: str) -> list[str]:
    """Full path listing at HEAD, cached until the revision changes."""

    def build() -> list[str]:
        try:
            youngest = int(_run_svnlook(["youngest", repo_path(name)]).stdout.strip() or 0)
        except Exception:
            return []
        if not youngest:
            return []
        out = _run_svnlook(["tree", "--full-paths", "-r", str(youngest), repo_path(name)])
        return [line for line in out.stdout.splitlines() if line]

    key = f"tree:{name}"
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
    if hit and hit[0] > time.time():
        return hit[1]  # type: ignore[return-value]
    value = build()
    with _CACHE_LOCK:
        _CACHE[key] = (time.time() + 60.0, value)
    return value


# ------------------------------------------------------------------- authz --
SECTION_RE = re.compile(r"^\[(?P<section>[^\]]+)\]\s*$")

# A 1000-repository installation used to re-read and re-parse every authz file
# on the request path: the per-file TTL expires in lockstep, so one unlucky
# request every 45 s paid for the whole tree (and concurrent overview calls paid
# several times over). The background indexer now publishes an immutable
# snapshot after each scan; requests only do dict lookups. Authz writes update
# the single affected entry immediately, and externally edited files are picked
# up by the next scan.
_AUTHZ_SNAPSHOT: dict = {"at": 0.0, "sections": {}}
# RLock：authz_snapshot() 持锁时可能调用 _build_authz_snapshot()，后者会再次
# 进入 set_authz_snapshot()；用普通 Lock 会在快照过期/为空时自死锁。
_AUTHZ_SNAPSHOT_LOCK = threading.RLock()
AUTHZ_SNAPSHOT_TTL = 180.0


def set_authz_snapshot(sections: dict) -> None:
    global _AUTHZ_SNAPSHOT
    with _AUTHZ_SNAPSHOT_LOCK:
        _AUTHZ_SNAPSHOT = {"at": time.time(), "sections": dict(sections)}


def _build_authz_snapshot(names=None) -> dict:
    names = list(names) if names is not None else list_repo_names()
    sections = {}
    for name in names:
        try:
            sections[name] = parse_authz(read_authz(name))
        except Exception:
            sections[name] = {}
    set_authz_snapshot(sections)
    return _AUTHZ_SNAPSHOT


def authz_snapshot() -> dict:
    snap = _AUTHZ_SNAPSHOT
    if snap["at"] and time.time() - snap["at"] <= AUTHZ_SNAPSHOT_TTL:
        return snap
    with _AUTHZ_SNAPSHOT_LOCK:
        snap = _AUTHZ_SNAPSHOT
        if snap["at"] and time.time() - snap["at"] <= AUTHZ_SNAPSHOT_TTL:
            return snap
        return _build_authz_snapshot()


def _update_authz_snapshot(name: str, sections: dict) -> None:
    global _AUTHZ_SNAPSHOT
    with _AUTHZ_SNAPSHOT_LOCK:
        merged = dict(_AUTHZ_SNAPSHOT["sections"])
        merged[name] = sections
        _AUTHZ_SNAPSHOT = {"at": _AUTHZ_SNAPSHOT["at"] or time.time(), "sections": merged}


def authz_path(name: str) -> str:
    return os.path.join(repo_path(name), "conf", "VisualSVN-SvnAuthz.ini")


def read_authz(name: str) -> str:
    path = authz_path(name)
    if not os.path.isfile(path):
        return ""
    with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
        return fh.read()


def authz_sections(name: str) -> dict:
    """Parsed authz rules, served from the indexer's snapshot when available."""
    snap = _AUTHZ_SNAPSHOT
    if name in snap["sections"]:
        return snap["sections"][name]
    # A repository created after the last scan: read it once and cache briefly;
    # the next scan folds it into the snapshot.
    return cached(f"authz:{name}", 45.0, lambda: parse_authz(read_authz(name)))


_WRITE_LOCK = threading.Lock()


def mutate_authz(name: str, mutator) -> tuple[str, str, object]:
    """Atomic read-modify-write of the authz file.

    Returns (previous_text, new_text, mutator_result). The write lock is held for
    the whole cycle so concurrent approvals/expiry cannot lose updates.
    """
    with _WRITE_LOCK:
        previous = read_authz(name)
        sections = parse_authz(previous)
        result = mutator(sections)
        new_text = render_authz(sections)
        _write_authz_unlocked(name, new_text)
        invalidate(f"authz:{name}")
    return previous, new_text, result


def write_authz(name: str, text: str) -> None:
    """Serialize authz writes: two administrators must not interleave."""
    with _WRITE_LOCK:
        _write_authz_unlocked(name, text)


def _write_authz_unlocked(name: str, rules: str) -> None:
    """Replace the rule body while keeping VisualSVN's generated header."""
    path = authz_path(name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    body = rules.strip("\r\n")
    text = "\r\n".join(config.DEFAULT_AUTHZ_HEADER) + "\r\n\r\n" + body + "\r\n"
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
    os.replace(tmp, path)
    invalidate(f"authz:{name}")
    try:
        _update_authz_snapshot(name, parse_authz(text))
    except Exception:
        pass


def parse_authz(text: str) -> dict[str, dict[str, str]]:
    """{'/': {'*': 'r', 'alice': 'rw'}} - rule values verbatim."""
    sections: dict[str, dict[str, str]] = {}
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        match = SECTION_RE.match(line)
        if match:
            current = match.group("section").strip()
            sections.setdefault(current, {})
            continue
        if current and "=" in line:
            who, value = line.split("=", 1)
            sections[current][who.strip()] = value.strip()
    return sections


ACCESS_LEVELS = {"": "inherit", "r": "read", "rw": "readwrite", "none": "none", "w": "write"}


ACCESS_RANK = {"rw": 2, "readwrite": 2, "r": 1, "read": 1}


def best_access(rules: dict[str, str], user: str, groups_of_user: list[str]) -> str:
    """SVN takes the most permissive rule that matches the user.

    Verified against the real server: a user in @engineer=r and @group1-hard=rw
    gets read+write; "*" also participates in the max() even when a group rule
    explicitly denies.
    """
    candidates = [user] + ["@" + group for group in groups_of_user] + ["*"]
    best = 0
    for key in candidates:
        if key not in rules:
            continue
        value = str(rules[key] or "").strip().lower()
        # 空值 = VisualSVN 的 Inherit；未知值同样按继承处理（不参与 max）
        if value in ("", "inherit"):
            continue
        best = max(best, ACCESS_RANK.get(value, 0))
    return "readwrite" if best >= 2 else ("read" if best == 1 else "none")


def effective_access(sections: dict[str, dict[str, str]], user: str,
                     groups: dict[str, list[str]], path: str = "/") -> str:
    """某账户在某路径的生效权限（readwrite / read / none）。

    语义见 docs/permission-diff-design.md：从根到叶子逐 section 解析，空值=继承、
    显式 none=拒绝、显式账户 > 组 > 通配、越近的 section 越优先。旧实现先合并
    section 再取 max，子 section 的空值会把父 section 的组允许覆盖掉，导致
    验收机真实 authz 上“@engineer=（继承）”被算成 none（rc21 修复）。
    """
    from permission_engine import resolve_access

    groups_of_user = [group for group, members in groups.items() if user in members]
    resolved = resolve_access(sections, user, groups_of_user, path)
    return {"rw": "readwrite", "ro": "read", "none": "none"}.get(
        resolved.get("access", "none"), "none")


def add_rule(name: str, path: str, account: str, access: str) -> None:
    text = read_authz(name)
    sections = parse_authz(text)
    section = sections.get(path, {})
    section[account] = access
    sections[path] = section
    write_authz(name, render_authz(sections))


_AUTHZ_PATH_BAD = set("\r\n[]=;#\x00")


def valid_authz_path(path: str) -> bool:
    """Authz section paths must be plain absolute SVN paths.

    Rejecting CR/LF/brackets/=/; prevents injecting extra sections such as
    "/trunk\n[/]\n* = rw" into the generated authz file.
    """
    if not isinstance(path, str):
        return False
    if not path.startswith("/") or len(path) > 512:
        return False
    if any(ch in _AUTHZ_PATH_BAD for ch in path):
        return False
    if "\\" in path:
        return False
    return True


def render_authz(sections: dict[str, dict[str, str]]) -> str:
    for section in sections:
        if not valid_authz_path(section):
            raise VsError(f"非法的权限路径：{section!r}")
    return _render_authz_unchecked(sections)


def _render_authz_unchecked(sections: dict[str, dict[str, str]]) -> str:
    chunks = []
    order = sorted(sections, key=lambda p: (p != "groups", p != "/", p))
    for path in order:
        rules = sections[path]
        if not rules:
            continue
        lines = [f"[{path}]"]
        for who in sorted(rules):
            lines.append(f"{who} = {rules[who]}")
        chunks.append("\n".join(lines))
    return "\n\n".join(chunks)


# -------------------------------------------------------------- htpasswd ----
def list_users() -> list[str]:
    users = []
    try:
        with open(config.HTPASSWD, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and ":" in line:
                    users.append(line.split(":", 1)[0])
    except OSError:
        pass
    seen: dict[str, str] = {}
    for user in users:
        seen.setdefault(user.lower(), user)
    return sorted(seen.values(), key=str.lower)


def _hash_password(password: str) -> str:
    proc = _run([config.OPENSSL, "passwd", "-apr1", password])
    if proc.returncode != 0:
        raise VsError("生成密码哈希失败")
    return proc.stdout.strip()


def password_hash(user: str) -> str:
    """The apr1 hash for a user, or '' when the account has none."""
    try:
        with open(config.HTPASSWD, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or ":" not in line:
                    continue
                name, value = line.split(":", 1)
                if name == user:
                    return value.strip()
    except OSError:
        pass
    return ""


def verify_password(user: str, password: str) -> bool:
    """Verify htpasswd formats accepted by Apache/VisualSVN.

    Production VisualSVN may store bcrypt ($2y$/$2b$), {SHA} or APR1 hashes.
    Form login must accept exactly what Apache Basic accepts.
    """
    stored = password_hash(user)
    if not stored:
        return False
    if stored.startswith("$apr1$"):
        if stored.count("$") < 3:
            return False
        salt = stored.split("$")[2]
        proc = _run([config.OPENSSL, "passwd", "-apr1", "-salt", salt, password])
        if proc.returncode != 0:
            return False
        return hmac.compare_digest(proc.stdout.strip(), stored)
    if stored.startswith(("$2a$", "$2b$", "$2y$")):
        try:
            import bcrypt
            candidate = stored
            if candidate.startswith("$2y$"):
                candidate = "$2b$" + candidate[4:]
            return bool(bcrypt.checkpw(password.encode("utf-8"), candidate.encode("ascii")))
        except Exception:
            return False
    if stored.startswith("{SHA}"):
        import base64
        import hashlib
        digest = base64.b64encode(hashlib.sha1(password.encode("utf-8")).digest()).decode("ascii")
        return hmac.compare_digest(stored[5:], digest)
    if stored.startswith("{PLAIN}"):
        return hmac.compare_digest(stored[7:], password)
    # Last resort: ask the local Apache/VisualSVN Basic endpoint. This supports
    # every htpasswd scheme Apache accepts (SHA-crypt, SSHA, custom builds...).
    try:
        import base64
        import urllib.error
        import urllib.request
        token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        req = urllib.request.Request("http://127.0.0.1/!/", method="GET")
        req.add_header("Authorization", "Basic " + token)
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                return resp.status < 400
        except urllib.error.HTTPError as exc:
            return exc.code != 401
    except Exception:
        return False


def set_user_password(user: str, password: str) -> None:
    with _WRITE_LOCK:
        _set_user_password_unlocked(user, password)


def _set_user_password_unlocked(user: str, password: str) -> None:
    hashed = _hash_password(password)
    lines: list[str] = []
    found = False
    with open(config.HTPASSWD, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            stripped = line.rstrip("\r\n")
            if ":" in stripped and stripped.split(":", 1)[0].lower() == user.lower():
                stored = stripped.split(":", 1)[0]
                lines.append(f"{stored}:{hashed}")  # keep the original spelling
                found = True
            elif stripped:
                lines.append(stripped)
    if not found:
        lines.append(f"{user}:{hashed}")
    tmp = config.HTPASSWD + ".tmp"
    with open(tmp, "w", encoding="ascii", newline="\r\n") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(tmp, config.HTPASSWD)


def htpasswd_line(user: str) -> str | None:
    """Raw htpasswd row for a user, so a disabled account keeps its password hash."""
    try:
        with open(config.HTPASSWD, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if stripped and not stripped.startswith("#") and stripped.split(":", 1)[0].lower() == user.lower():
                    return stripped
    except OSError:
        return None
    return None


def add_user_line(line: str) -> None:
    with _WRITE_LOCK:
        _add_user_line_unlocked(line)


def _add_user_line_unlocked(line: str) -> None:
    line = (line or "").strip()
    if not line or ":" not in line:
        raise VsError("无效的 htpasswd 记录")
    user = line.split(":", 1)[0]
    lines = []
    replaced = False
    try:
        with open(config.HTPASSWD, "r", encoding="utf-8", errors="replace") as fh:
            for row in fh:
                stripped = row.strip()
                if not stripped:
                    continue
                if stripped.split(":", 1)[0].lower() == user.lower():
                    lines.append(line)
                    replaced = True
                else:
                    lines.append(stripped)
    except OSError:
        pass
    if not replaced:
        lines.append(line)
    tmp = config.HTPASSWD + ".tmp"
    with open(tmp, "w", encoding="ascii", newline="\r\n") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(tmp, config.HTPASSWD)


def remove_user(user: str, before_remove=None) -> bool:
    """Remove an account under the htpasswd write lock.

    `before_remove` runs while the lock is still held so callers can archive the
    password hash atomically (disable/delete cannot race a password change).
    """
    with _WRITE_LOCK:
        line = htpasswd_line(user)
        if line is None:
            return False
        if before_remove is not None:
            before_remove(line)
        lines = []
        with open(config.HTPASSWD, "r", encoding="utf-8", errors="replace") as fh:
            for row in fh:
                stripped = row.rstrip("\r\n")
                if ":" in stripped and stripped.split(":", 1)[0].lower() == user.lower():
                    continue
                if stripped:
                    lines.append(stripped)
        tmp = config.HTPASSWD + ".tmp"
        with open(tmp, "w", encoding="ascii", newline="\r\n") as fh:
            fh.write("\n".join(lines) + "\n")
        os.replace(tmp, config.HTPASSWD)
        return True
