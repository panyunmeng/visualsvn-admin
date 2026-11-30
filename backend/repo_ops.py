"""Rich repository operations: history, activity, hooks, verification, backups.

Kept separate from `vs` so the low-level VisualSVN bridge stays small.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Iterator

import config
import vs


# ------------------------------------------------------------------ history --
def _parse_log(xml_text: str) -> list[dict]:
    if not xml_text.strip():
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    entries = []
    for node in root.findall("logentry"):
        entries.append(
            {
                "revision": int(node.get("revision") or 0),
                "author": (node.findtext("author") or "").strip(),
                "date": (node.findtext("date") or "").strip(),
                "message": (node.findtext("msg") or "").strip(),
                "paths": [
                    {
                        "action": p.get("action") or "",
                        "path": (p.text or "").strip(),
                        "kind": p.get("kind") or "",
                        "copyfrom": p.get("copyfrom-path") or "",
                    }
                    for p in node.findall("paths/path")
                ],
            }
        )
    return entries


def repo_log(name: str, limit: int = 50, offset: int = 0, query: str = "") -> tuple[list[dict], int]:
    path = vs.repo_path(name)
    if not vs.repo_exists(name):
        raise vs.VsError(f"仓库 {name} 不存在")
    try:
        youngest = vs.youngest_revision(name, path)
    except Exception:
        youngest = 0
    if youngest <= 0:
        return [], 0

    def fetch(count: int) -> list[dict]:
        proc = vs._run(
            [config.SVN, "log", "--xml", "-v", "-r", "HEAD:1", "-l", str(count),
             "file:///" + path.replace("\\", "/")],
            timeout=30,
        )
        return _parse_log(proc.stdout)

    needle = (query or "").strip().lower()
    if not needle:
        # No filter: the youngest revision is the exact total.
        entries = fetch(min(youngest, limit + offset))
        return entries[offset: offset + limit], youngest

    # Filtered search: scan a bounded window so the count is real, not a page size.
    window = min(youngest, 2000)
    matched = [
        entry for entry in fetch(window)
        if needle in entry["message"].lower()
        or needle in entry["author"].lower()
        or any(needle in item["path"].lower() for item in entry["paths"])
    ]
    return matched[offset: offset + limit], len(matched)


def repo_activity(days: int = 30) -> dict:
    days = max(1, min(days, 365))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    day_keys = [(datetime.now(timezone.utc) - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days - 1, -1, -1)]
    series = {key: 0 for key in day_keys}
    authors: dict[str, int] = {}
    per_repo: list[dict] = []
    total = 0
    for name in vs.list_repo_names():
        path = vs.repo_path(name)
        proc = vs._run(
            [config.SVN, "log", "--xml", "-r", f"{{{since}}}:HEAD", "file:///" + path.replace("\\", "/")],
            timeout=120,
        )
        entries = _parse_log(proc.stdout)
        for entry in entries:
            total += 1
            stamp = entry["date"][:10]
            if stamp in series:
                series[stamp] += 1
            if entry["author"]:
                authors[entry["author"]] = authors.get(entry["author"], 0) + 1
        if entries:
            per_repo.append({"name": name, "commits": len(entries), "last": entries[0]["date"]})
    per_repo.sort(key=lambda r: -r["commits"])
    return {
        "days": days,
        "total": total,
        "series": [{"date": k, "commits": v} for k, v in series.items()],
        "authors": sorted(({"author": k, "commits": v} for k, v in authors.items()), key=lambda a: -a["commits"])[:10],
        "repos": per_repo[:10],
    }


# ------------------------------------------------------------------- hooks --
def hooks_list(name: str) -> list[dict]:
    base = os.path.join(vs.repo_path(name), "hooks")
    out = []
    for hook in config.HOOK_NAMES:
        files = [f for f in os.listdir(base) if f.startswith(hook + ".") and not f.endswith(".tmpl")] if os.path.isdir(base) else []
        active = files[0] if files else ""
        out.append(
            {
                "name": hook,
                "file": active,
                "enabled": bool(active),
                "size": os.path.getsize(os.path.join(base, active)) if active else 0,
            }
        )
    return out


def hook_read(name: str, hook: str) -> dict:
    if hook not in config.HOOK_NAMES:
        raise vs.VsError("未知的钩子")
    base = os.path.join(vs.repo_path(name), "hooks")
    for ext in config.HOOK_EXTENSIONS:
        candidate = os.path.join(base, hook + ext)
        if os.path.isfile(candidate):
            with open(candidate, "r", encoding="utf-8", errors="replace") as fh:
                return {"name": hook, "file": hook + ext, "content": fh.read(), "enabled": True}
    return {"name": hook, "file": "", "content": "", "enabled": False}


def hook_write(name: str, hook: str, content: str, enabled: bool) -> dict:
    if hook not in config.HOOK_NAMES:
        raise vs.VsError("未知的钩子")
    base = os.path.join(vs.repo_path(name), "hooks")
    os.makedirs(base, exist_ok=True)
    # one active hook per name: drop other extensions first
    for ext in config.HOOK_EXTENSIONS:
        candidate = os.path.join(base, hook + ext)
        if os.path.isfile(candidate):
            os.remove(candidate)
    if not enabled:
        return {"name": hook, "enabled": False, "file": ""}
    target = os.path.join(base, hook + ".bat")
    body = content.replace("\r\n", "\n").replace("\n", "\r\n")
    with open(target, "w", encoding="utf-8", newline="") as fh:
        fh.write(body)
    return {"name": hook, "enabled": True, "file": hook + ".bat"}


# -------------------------------------------------------------- verify/dump --
def verify_repo(name: str, timeout: int = 300) -> dict:
    path = vs.repo_path(name)
    if not vs.repo_exists(name):
        raise vs.VsError(f"仓库 {name} 不存在")
    started = datetime.now()
    proc = vs._run([config.SVNADMIN, "verify", "--quiet", path], timeout=timeout)
    elapsed = (datetime.now() - started).total_seconds()
    output = (proc.stdout or "") + (proc.stderr or "")
    return {
        "ok": proc.returncode == 0,
        "output": output.strip()[-4000:],
        "seconds": round(elapsed, 1),
    }


def dump_stream(name: str, revision_range: str = "") -> Iterator[bytes]:
    path = vs.repo_path(name)
    args = [config.SVNADMIN, "dump", path]
    if revision_range:
        args += ["-r", revision_range]
    proc = subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            yield chunk
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
        proc.wait(timeout=600)


# ---------------------------------------------------------------- backups ----
def path_exists(name: str, path: str) -> bool:
    """Check whether a path exists inside the repository (file:// URL, no auth)."""
    clean = "/" + (path or "").strip("/")
    if clean == "/":
        return True
    import config
    url = "file:///" + vs.repo_path(name).replace("\\", "/") + clean
    proc = vs._run([config.SVN, "ls", url, "--non-interactive"], timeout=30)
    return proc.returncode == 0


def _tree_digest(root: str) -> tuple[str, int, int]:
    """Deterministic digest over (relative path, size) pairs — cheap integrity check."""
    import hashlib

    digest = hashlib.sha256()
    files = 0
    total = 0
    for base, _dirs, names in os.walk(root):
        for name in sorted(names):
            path = os.path.join(base, name)
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            rel = os.path.relpath(path, root).replace("\\", "/")
            digest.update(f"{rel}\0{size}\n".encode("utf-8", "replace"))
            files += 1
            total += size
    return digest.hexdigest(), files, total


def _sha256_file(path: str) -> str:
    import hashlib

    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def manifest_path_for(backup_dir: str) -> str:
    return backup_dir + ".manifest.json"


def read_manifest(backup_dir: str) -> dict:
    """Manifest lives next to the backup so the repo copy itself stays clean."""
    import json as _json

    for candidate in (manifest_path_for(backup_dir), os.path.join(backup_dir, "manifest.json")):
        if os.path.isfile(candidate):
            try:
                with open(candidate, "r", encoding="utf-8") as fh:
                    return _json.load(fh) or {}
            except Exception:
                return {}
    return {}


def create_backup(name: str, kind: str = "hotcopy", target_dir: str = "",
                  policy_id: str = "") -> dict:
    if not vs.repo_exists(name):
        raise vs.VsError(f"仓库 {name} 不存在")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_id = f"{name}-{stamp}-{uuid.uuid4().hex[:4]}"
    base_dir = target_dir or config.BACKUP_DIR
    target = os.path.join(base_dir, backup_id)
    os.makedirs(base_dir, exist_ok=True)
    if kind == "hotcopy":
        proc = vs._run([config.SVNADMIN, "hotcopy", vs.repo_path(name), target], timeout=300)
        if proc.returncode != 0:
            shutil.rmtree(target, ignore_errors=True)
            raise vs.VsError(proc.stderr.strip() or "hotcopy 失败")
        sha256, files, total = _tree_digest(target)
        verify_error = ""
        proc = vs._run([config.SVNADMIN, "verify", "--quiet", target], timeout=600)
        if proc.returncode != 0:
            verify_error = vs._decode(proc.stderr or b"") or "verify 失败"
    else:
        os.makedirs(target, exist_ok=True)
        dump_file = os.path.join(target, name + ".dump")
        with open(dump_file, "wb") as fh:
            proc = subprocess.run(
                [config.SVNADMIN, "dump", vs.repo_path(name)],
                stdout=fh,
                stderr=subprocess.PIPE,
                timeout=1800,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        if proc.returncode != 0:
            shutil.rmtree(target, ignore_errors=True)
            raise vs.VsError((proc.stderr or b"").decode("utf-8", "replace") or "dump 失败")
        files = 1
        total = os.path.getsize(dump_file)
        sha256 = _sha256_file(dump_file)
        import tempfile  # noqa: F401

        os.makedirs(config.STAGING_DIR, exist_ok=True)
        tmp_repo = os.path.join(config.STAGING_DIR, f"verify-{uuid.uuid4().hex[:8]}")
        verify_error = ""
        try:
            vs._run([config.SVNADMIN, "create", tmp_repo])
            with open(dump_file, "rb") as fh:
                proc = subprocess.run([config.SVNADMIN, "load", "--quiet", tmp_repo], stdin=fh,
                                      capture_output=True, timeout=1800,
                                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if proc.returncode == 0:
                proc = vs._run([config.SVNADMIN, "verify", "--quiet", tmp_repo], timeout=600)
            if proc.returncode != 0:
                verify_error = vs._decode(proc.stderr or b"") or "dump 校验失败"
        finally:
            shutil.rmtree(tmp_repo, ignore_errors=True)
    if verify_error:
        shutil.rmtree(target, ignore_errors=True)
        raise vs.VsError(f"备份校验失败：{verify_error[:160]}")
    verified_at = datetime.now().astimezone().isoformat(timespec="seconds")
    manifest = {
        "id": backup_id,
        "repo": name,
        "kind": kind,
        "created_at": verified_at,
        "authz": vs.read_authz(name),
        "size_bytes": total,
        "files": files,
        "sha256": sha256,
        "verified_at": verified_at,
    }
    import json as _json

    with open(manifest_path_for(target), "w", encoding="utf-8") as fh:
        _json.dump(manifest, fh, ensure_ascii=False, indent=2)
    return {
        "id": backup_id,
        "repo": name,
        "kind": kind,
        "path": target,
        "size_bytes": total,
        "files": files,
        "sha256": sha256,
        "verified_at": verified_at,
        "target_dir": base_dir,
        "policy_id": policy_id,
    }


def validate_backup(backup_dir: str, deep: bool = True) -> tuple[bool, str]:
    """Re-check a backup before restoring it; returns (ok, reason)."""
    if not os.path.isdir(backup_dir):
        return False, "备份目录不存在"
    manifest = read_manifest(backup_dir)
    if not manifest.get("sha256"):
        return True, "旧备份无校验信息，跳过完整性校验"
    kind = manifest.get("kind") or "hotcopy"
    if kind == "dump":
        dump_file = next((os.path.join(backup_dir, f) for f in os.listdir(backup_dir)
                          if f.endswith(".dump")), "")
        if not dump_file:
            return False, "备份中找不到 dump 文件"
        if _sha256_file(dump_file) != manifest["sha256"]:
            return False, "dump 文件 sha256 与清单不一致，备份可能已损坏"
        return True, "ok"
    digest, _files, _total = _tree_digest(backup_dir)
    if digest != manifest["sha256"]:
        return False, "备份文件清单与 sha256 不一致，备份可能已损坏"
    if not deep:
        return True, "ok (hash only)"
    proc = vs._run([config.SVNADMIN, "verify", "--quiet", backup_dir], timeout=600)
    if proc.returncode != 0:
        return False, "svnadmin verify 失败：" + (vs._decode(proc.stderr or b"")[:120])
    return True, "ok"
