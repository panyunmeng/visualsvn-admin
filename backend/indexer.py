"""Background indexer for large installations.

A company server can hold 1000+ repositories. Walking every repository on each
HTTP request (svnlook + directory size) takes minutes, so the console keeps a
snapshot table and refreshes it on a timer:

  * `repo_stats`  - one row per repository (revision, author, date, size, uuid)
  * `activity`    - daily commit counts per repository and author

Requests only read SQLite; the only live calls are for a single repository's
detail page and explicit user actions.
"""
from __future__ import annotations

import os
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone

import config
import store
import vs

STATUS_LOCK = threading.Lock()


class IndexStatus:
    def __init__(self) -> None:
        self.running = False
        self.done = 0
        self.total = 0
        self.started_at = ""
        self.last_scan_at = ""
        self.last_duration = 0.0
        self.errors: list[str] = []
        self.last_error = ""

    def as_dict(self) -> dict:
        with STATUS_LOCK:
            return {
                "running": self.running,
                "done": self.done,
                "total": self.total,
                "progress": round(self.done / self.total * 100, 1) if self.total else 0,
                "started_at": self.started_at,
                "last_scan_at": self.last_scan_at,
                "last_duration": round(self.last_duration, 1),
                "interval": config.INDEX_INTERVAL,
                "age_seconds": _age_seconds(),
                "errors": self.errors[-5:],
                "last_error": self.last_error,
            }


STATUS = IndexStatus()


def _age_seconds() -> float | None:
    last = STATUS.last_scan_at
    if not last:
        return None
    try:
        return round((datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds(), 1)
    except ValueError:
        return None


def _iso_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


_YOUNGEST_CACHE: dict[str, tuple[float, int]] = {}
_YOUNGEST_TTL = 2.0


def _youngest_fast(name: str) -> int | None:
    """Read the current revision from the FSFS metadata without spawning a process."""
    now_ts = time.time()
    hit = _YOUNGEST_CACHE.get(name)
    if hit and hit[0] > now_ts:
        return hit[1]
    for relative in ("db/current", "current"):
        path = os.path.join(vs.repo_path(name), relative.replace("/", os.sep))
        try:
            with open(path, "r", encoding="ascii", errors="ignore") as fh:
                first = fh.readline().strip().split()
            if first and first[0].isdigit():
                revision = int(first[0])
                _YOUNGEST_CACHE[name] = (now_ts + _YOUNGEST_TTL, revision)
                return revision
        except OSError:
            continue
    return None


def _youngest(name: str) -> int:
    try:
        out = vs._run_svnlook(["youngest", vs.repo_path(name)]).stdout.strip()
        return int(out) if out.isdigit() else 0
    except Exception:
        return 0


def _last_change(name: str, revision: int) -> tuple[str, str]:
    if revision <= 0:
        return "", ""
    try:
        lines = vs._run_svnlook(["info", "-r", str(revision), vs.repo_path(name)]).stdout.splitlines()
        author = vs.repair_mojibake(lines[0].strip() if lines else "")
        stamp = lines[1].split(" (")[0].strip() if len(lines) > 1 else ""
        return author, stamp
    except Exception:
        return "", ""


def _needs_size(existing: dict | None, revision: int) -> bool:
    if not existing:
        return True
    if existing.get("revision") != revision:
        return True
    size_at = existing.get("size_at") or ""
    if not size_at:
        return True
    try:
        last = datetime.fromisoformat(size_at)
    except ValueError:
        return True
    return (datetime.now(timezone.utc) - last) > timedelta(hours=config.SIZE_REFRESH_HOURS)


def _last_message(name: str, revision: int) -> str:
    if revision <= 0:
        return ""
    try:
        text = vs._run_svnlook(["log", "-r", str(revision), vs.repo_path(name)]).stdout.strip()
        return vs.repair_mojibake(text.splitlines()[0][:160]) if text else ""
    except Exception:
        return ""


def _activity_since(existing: dict | None) -> int:
    """First revision we still need to account for."""
    if not existing or existing.get("revision") is None:
        return 0
    return int(existing.get("revision") or 0)


def _collect_activity(name: str, start_rev: int, youngest: int) -> tuple[dict[tuple[str, str], int], list[dict]]:
    """Return ((day, author) -> commits, commit details) for the requested window."""
    details: list[dict] = []
    if youngest <= 0:
        return {}, details
    path = vs.repo_path(name)
    args = [config.SVN, "log", "--xml", "-v", "-r", f"{start_rev + 1}:HEAD", "file:///" + path.replace("\\", "/")]
    if start_rev <= 0:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=config.ACTIVITY_BACKFILL_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        args = [config.SVN, "log", "--xml", "-v", "-r", f"{{{cutoff}}}:HEAD", "file:///" + path.replace("\\", "/")]
    proc = vs._run(args, timeout=300)
    counts: dict[tuple[str, str], int] = {}
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(proc.stdout)
    except ET.ParseError:
        return {}
    for node in root.findall("logentry"):
        revision = int(node.get("revision") or 0)
        date = (node.findtext("date") or "")
        author = vs.repair_mojibake((node.findtext("author") or "").strip())
        if not date:
            continue
        paths = [
            vs.repair_mojibake((item.get("action") or "") + " " + (item.text or "").strip())
            for item in node.findall("paths/path")
        ]
        details.append(
            {
                "revision": revision,
                "author": author,
                "day": date[:10],
                "ts": date,
                "message": vs.repair_mojibake((node.findtext("msg") or "").strip())[:2000],
                "files": len(paths),
                "paths": "\n".join(paths)[:8000],
            }
        )
        if start_rev and revision <= start_rev:
            continue
        key = (date[:10], author)
        counts[key] = counts.get(key, 0) + 1
    return counts, details


_REPO_LOCKS: dict[str, threading.Lock] = {}
_REPO_LOCKS_GUARD = threading.Lock()


def refresh_repo(name: str, existing: dict | None = None) -> bool:
    """Serialize per repository so a scan and a create/copy cannot double count."""
    with _repo_lock(name):
        return _refresh_repo_unlocked(name, existing)


def _repo_lock(name: str) -> threading.Lock:
    with _REPO_LOCKS_GUARD:
        return _REPO_LOCKS.setdefault(name, threading.Lock())


def _refresh_repo_unlocked(name: str, existing: dict | None = None) -> bool:
    """Re-index a single repository. Used by scans and right after user actions."""
    try:
        if existing is None:
            existing = store.repo_stat(name)
        fast = _youngest_fast(name)
        youngest = fast if fast is not None else _youngest(name)
        unchanged = bool(existing) and existing.get("revision") == youngest and not _needs_size(existing, youngest)
        if unchanged:
            return True
        author, changed = _last_change(name, youngest)
        size = existing.get("size_bytes", 0) if existing else 0
        size_at = existing.get("size_at", "") if existing else ""
        if _needs_size(existing, youngest):
            size = vs.dir_size(vs.repo_path(name))
            size_at = _iso_now()
        uuid = existing.get("uuid", "") if existing else ""
        if not uuid:
            try:
                uuid = vs._run_svnlook(["uuid", vs.repo_path(name)]).stdout.strip()
            except Exception:
                uuid = ""

        previous_rev = _activity_since(existing)
        if existing is not None and youngest < previous_rev:
            # A repo rolled back/recreated outside the console: drop revisions
            # higher than the current youngest (one-time, not every scan).
            try:
                store.prune_commits_above(name, youngest)
            except Exception:
                logging.exception("prune stale commits failed for %s", name)
        if existing is None or youngest < previous_rev:
            counts, details = _collect_activity(name, 0, youngest)
            store.reset_activity(name)
            store.add_activity(name, counts)
            store.add_commits(name, details)
        elif youngest > previous_rev:
            counts, details = _collect_activity(name, previous_rev, youngest)
            store.add_activity(name, counts)
            store.add_commits(name, details)

        message = existing.get("last_message", "") if existing else ""
        if existing is None or youngest != previous_rev:
            message = _last_message(name, youngest)

        _YOUNGEST_CACHE[name] = (time.time() + _YOUNGEST_TTL, youngest)
        store.upsert_repo_stat(
            {
                "name": name,
                "revision": youngest,
                "last_changed": changed,
                "last_author": author,
                "size_bytes": size,
                "uuid": uuid,
                "indexed_at": _iso_now(),
                "size_at": size_at,
                "last_message": message,
                "error": "",
            }
        )
        return True
    except Exception as exc:  # a broken repository must not break the caller
        with STATUS_LOCK:
            STATUS.errors.append(f"{name}: {exc}")
        store.upsert_repo_stat(
            {"name": name, "revision": 0, "indexed_at": _iso_now(), "error": str(exc)[:300]}
        )
        return False


def forget_repo(name: str) -> None:
    _YOUNGEST_CACHE.pop(name, None)
    """Drop a repository from the snapshot (delete / rename)."""
    store.delete_repo_stat(name)
    store.reset_activity(name)


def _cleanup_staging() -> None:
    """Remove dump files left behind by abandoned downloads."""
    try:
        cutoff = time.time() - 6 * 3600
        for entry in os.listdir(config.STAGING_DIR):
            if not entry.endswith(".dump"):
                continue
            path = os.path.join(config.STAGING_DIR, entry)
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
            except OSError:
                continue
    except OSError:
        pass


def scan_once() -> dict:
    """Refresh the snapshot for every repository. Safe to run repeatedly."""
    started = time.time()
    with STATUS_LOCK:
        if STATUS.running:
            return STATUS.as_dict()
        first_scan = not bool(STATUS.last_scan_at)
        STATUS.running = True
        STATUS.done = 0
        STATUS.total = 0
        STATUS.started_at = _iso_now()
        STATUS.errors = []
        STATUS.last_error = ""

    scan_started = _iso_now()
    names = vs.list_repo_names()
    existing_map = store.repo_stats_map()
    existing_derived = store.derived_group_map()
    with STATUS_LOCK:
        STATUS.total = len(names)

    collected_authz: dict[str, dict] = {}
    for index, name in enumerate(names, start=1):
        refresh_repo(name, existing_map.get(name))
        with STATUS_LOCK:
            STATUS.done = index
        try:
            # Parse from disk (not from the previous snapshot) so external authz
            # edits and template copies show up on this scan.
            sections = vs.parse_authz(vs.read_authz(name))
            collected_authz[name] = sections
            referenced = sorted({account[1:].strip().lower()
                                 for rules in sections.values() for account in rules
                                 if account.startswith("@")})
            # Avoid 1000 SQLite writes per scan when nothing changed; these
            # writes were a source of intermittent latency under load.
            if set(referenced) != set(existing_derived.get(name, [])):
                store.set_derived_groups(name, referenced)
        except Exception:
            pass
        if config.INDEX_BATCH_SLEEP:
            time.sleep(config.INDEX_BATCH_SLEEP)

    # One-time stale-revision cleanup on the first scan after startup. This is
    # rare (external rollback/recreate) and used to run a DELETE per repo on
    # every 60s scan, contributing to latency.
    if first_scan:
        for name, stat in store.repo_stats_map().items():
            try:
                store.prune_commits_above(name, int(stat.get("revision") or 0))
            except Exception:
                pass

    # Publish the parsed rules once per scan: request-side scope building reads
    # plain dictionaries instead of opening 1000 authz files.
    try:
        vs.set_authz_snapshot(collected_authz)
    except Exception:
        pass

    removed = store.prune_repo_stats(set(names), scan_started)
    _cleanup_staging()
    # Retention cleanup is cheap but pointless every minute; run at most 6-hourly.
    try:
        last_prune = float(store.get_meta("index_last_retention", "0") or 0)
    except ValueError:
        last_prune = 0.0
    if time.time() - last_prune > 6 * 3600:
        store.prune_activity(config.ACTIVITY_DAYS + 7)
        store.prune_commits(config.ACTIVITY_DAYS)
        store.set_meta("index_last_retention", str(int(time.time())))

    duration = time.time() - started
    with STATUS_LOCK:
        STATUS.running = False
        STATUS.last_scan_at = _iso_now()
        STATUS.last_duration = duration
    store.set_meta("index_last_scan", STATUS.last_scan_at)
    store.set_meta("index_last_duration", f"{duration:.1f}")
    store.set_meta("index_repos", str(len(names)))
    store.set_meta("index_removed", str(removed))
    return STATUS.as_dict()


_REFRESH_PENDING = False


def maybe_refresh() -> None:
    """Kick one background scan when the snapshot is older than the threshold.

    Read endpoints call this so a fresh commit shows up within seconds instead of
    waiting for the next timer tick. A pending flag stops the thundering herd:
    without it every concurrent request started its own scan and the console
    starved.
    """
    global _REFRESH_PENDING
    with STATUS_LOCK:
        if STATUS.running or _REFRESH_PENDING or not STATUS.last_scan_at:
            return
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(STATUS.last_scan_at)).total_seconds()
        except ValueError:
            return
        # Do not let read traffic trigger a scan every few seconds: the timer
        # already scans on INDEX_INTERVAL. Pages were effectively forcing a full
        # scan every 15s, which kept the indexer busy continuously on 1000-repo
        # installations and made refreshes feel stuck.
        if age < max(30.0, float(config.INDEX_INTERVAL)):
            return
        _REFRESH_PENDING = True
    threading.Thread(target=_guarded_scan, name="vsadmin-index-stale", daemon=True).start()


def _guarded_scan() -> None:
    global _REFRESH_PENDING
    try:
        scan_once()
    except Exception:
        traceback.print_exc()
        with STATUS_LOCK:
            STATUS.running = False
    finally:
        with STATUS_LOCK:
            _REFRESH_PENDING = False


def _loop() -> None:
    time.sleep(3)
    while True:
        try:
            scan_once()
        except Exception:
            traceback.print_exc()
            with STATUS_LOCK:
                STATUS.last_error = "扫描异常，详见控制台日志"
                STATUS.running = False
        time.sleep(max(30, config.INDEX_INTERVAL))


def start() -> None:
    thread = threading.Thread(target=_loop, name="vsadmin-indexer", daemon=True)
    thread.start()
