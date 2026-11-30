"""Persistent state: administrators, audit trail, recycle bin."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import time
import threading
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import Any

import config
import vs

SCHEMA = """
CREATE TABLE IF NOT EXISTS admins (
    username    TEXT PRIMARY KEY,
    role        TEXT NOT NULL,
    note        TEXT DEFAULT '',
    created_at  TEXT NOT NULL,
    created_by  TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS audit (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    actor   TEXT NOT NULL,
    action  TEXT NOT NULL,
    target  TEXT DEFAULT '',
    detail  TEXT DEFAULT '',
    result  TEXT DEFAULT 'ok'
);
CREATE TABLE IF NOT EXISTS recycle (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    path        TEXT NOT NULL,
    size_bytes  INTEGER DEFAULT 0,
    deleted_at  TEXT NOT NULL,
    deleted_by  TEXT NOT NULL,
    reason      TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS account_archive (
    username   TEXT PRIMARY KEY,
    hash_line  TEXT NOT NULL,
    state      TEXT NOT NULL,
    note       TEXT DEFAULT '',
    updated_at TEXT NOT NULL,
    updated_by TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS group_meta (
    group_name   TEXT PRIMARY KEY,
    display_name TEXT DEFAULT '',
    note         TEXT DEFAULT '',
    updated_at   TEXT NOT NULL,
    updated_by   TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS user_meta (
    username     TEXT PRIMARY KEY,
    display_name TEXT DEFAULT '',
    note         TEXT DEFAULT '',
    updated_at   TEXT NOT NULL,
    updated_by   TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS authz_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    repo       TEXT NOT NULL,
    authz      TEXT NOT NULL,
    actor      TEXT DEFAULT '',
    note       TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_authz_history_repo ON authz_history(repo, id DESC);
CREATE TABLE IF NOT EXISTS repo_group_derived (
    name       TEXT PRIMARY KEY,
    groups     TEXT DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS repo_groups (
    name   TEXT PRIMARY KEY,
    group_name TEXT NOT NULL,
    source TEXT DEFAULT 'explicit',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS repo_meta (
    name        TEXT PRIMARY KEY,
    description TEXT DEFAULT '',
    updated_at  TEXT NOT NULL,
    updated_by  TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS backups (
    id          TEXT PRIMARY KEY,
    repo        TEXT NOT NULL,
    kind        TEXT NOT NULL,
    path        TEXT NOT NULL,
    size_bytes  INTEGER DEFAULT 0,
    created_at  TEXT NOT NULL,
    created_by  TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS repo_stats (
    name          TEXT PRIMARY KEY,
    revision      INTEGER DEFAULT 0,
    last_changed  TEXT DEFAULT '',
    last_author   TEXT DEFAULT '',
    size_bytes    INTEGER DEFAULT 0,
    uuid          TEXT DEFAULT '',
    indexed_at    TEXT NOT NULL,
    size_at       TEXT DEFAULT '',
    last_message  TEXT DEFAULT '',
    error         TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS activity (
    repo    TEXT NOT NULL,
    day     TEXT NOT NULL,
    author  TEXT NOT NULL,
    commits INTEGER DEFAULT 0,
    PRIMARY KEY (repo, day, author)
);
CREATE TABLE IF NOT EXISTS commits (
    repo      TEXT NOT NULL,
    revision  INTEGER NOT NULL,
    author    TEXT DEFAULT '',
    day       TEXT NOT NULL,
    ts        TEXT DEFAULT '',
    message   TEXT DEFAULT '',
    files     INTEGER DEFAULT 0,
    paths     TEXT DEFAULT '',
    PRIMARY KEY (repo, revision)
);
CREATE INDEX IF NOT EXISTS idx_commits_day ON commits(day);
CREATE TABLE IF NOT EXISTS commit_quality_appeal (
    id         TEXT PRIMARY KEY,
    repo       TEXT NOT NULL,
    revision   INTEGER NOT NULL,
    author     TEXT NOT NULL,
    reason     TEXT DEFAULT '',
    state      TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decided_by TEXT DEFAULT '',
    decided_at TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_quality_appeal_state ON commit_quality_appeal(state);
CREATE INDEX IF NOT EXISTS idx_quality_appeal_commit ON commit_quality_appeal(repo, revision);
CREATE TABLE IF NOT EXISTS commit_quality (
    repo       TEXT NOT NULL,
    revision   INTEGER NOT NULL,
    verdict    TEXT NOT NULL,
    score      INTEGER,
    reasons    TEXT DEFAULT '[]',
    fields     TEXT DEFAULT '{}',
    suggestion TEXT DEFAULT '',
    judged_by  TEXT DEFAULT '',
    model      TEXT DEFAULT '',
    judged_at  TEXT NOT NULL,
    PRIMARY KEY (repo, revision)
);
CREATE INDEX IF NOT EXISTS idx_quality_verdict ON commit_quality(verdict);
CREATE TABLE IF NOT EXISTS commit_quality_wipe (
    repo      TEXT NOT NULL,
    revision  INTEGER NOT NULL,
    actor     TEXT DEFAULT '',
    message   TEXT DEFAULT '',
    at        TEXT NOT NULL,
    PRIMARY KEY (repo, revision)
);
CREATE TABLE IF NOT EXISTS log_rewrites (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    at         TEXT NOT NULL,
    repo       TEXT NOT NULL,
    revision   INTEGER NOT NULL,
    actor      TEXT NOT NULL,
    authz      TEXT NOT NULL DEFAULT '',
    old_log    TEXT NOT NULL DEFAULT '',
    new_log    TEXT NOT NULL DEFAULT '',
    old_sha256 TEXT DEFAULT '',
    new_sha256 TEXT DEFAULT '',
    truncated  INTEGER NOT NULL DEFAULT 0,
    source     TEXT NOT NULL DEFAULT 'hook',
    UNIQUE (repo, revision, at, new_sha256)
);
CREATE INDEX IF NOT EXISTS idx_log_rewrites_repo_rev ON log_rewrites(repo, revision);
CREATE INDEX IF NOT EXISTS idx_log_rewrites_at ON log_rewrites(at);
CREATE TABLE IF NOT EXISTS commit_issue (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    repo       TEXT NOT NULL,
    revision   INTEGER NOT NULL,
    author     TEXT DEFAULT '',
    path       TEXT DEFAULT '',
    rule_id    TEXT NOT NULL,
    severity   TEXT NOT NULL,
    line       INTEGER DEFAULT 0,
    snippet    TEXT DEFAULT '',
    actionable INTEGER DEFAULT 1,
    category   TEXT DEFAULT '',
    why        TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_commit_issue_key
    ON commit_issue(repo, revision, rule_id, path, line);
CREATE INDEX IF NOT EXISTS idx_commit_issue_author ON commit_issue(author);
CREATE TABLE IF NOT EXISTS commit_review (
    repo       TEXT NOT NULL,
    revision   INTEGER NOT NULL,
    author     TEXT DEFAULT '',
    issues     TEXT DEFAULT '[]',
    model      TEXT DEFAULT '',
    truncated  INTEGER DEFAULT 0,
    error      TEXT DEFAULT '',
    skipped    INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (repo, revision)
);
CREATE TABLE IF NOT EXISTS access_request (
    id          TEXT PRIMARY KEY,
    batch_id    TEXT DEFAULT '',
    requester   TEXT NOT NULL,
    repo        TEXT NOT NULL,
    path        TEXT DEFAULT '/',
    access      TEXT DEFAULT 'rw',
    reason      TEXT DEFAULT '',
    state       TEXT NOT NULL,
    expires_at  TEXT DEFAULT '',
    created_at  TEXT NOT NULL,
    decided_by  TEXT DEFAULT '',
    decided_at  TEXT DEFAULT '',
    decide_note TEXT DEFAULT '',
    applied_at  TEXT DEFAULT '',
    last_error  TEXT DEFAULT '',
    revoked_at  TEXT DEFAULT '',
    revoke_reason TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_request_state ON access_request(state);
CREATE INDEX IF NOT EXISTS idx_request_requester ON access_request(requester);
CREATE TABLE IF NOT EXISTS notice (
    id        TEXT PRIMARY KEY,
    username  TEXT NOT NULL,
    ts        TEXT NOT NULL,
    kind      TEXT DEFAULT 'info',
    title     TEXT DEFAULT '',
    body      TEXT DEFAULT '',
    link      TEXT DEFAULT '',
    read_at   TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_notice_user ON notice(username, read_at);
CREATE TABLE IF NOT EXISTS handover (
    id         TEXT PRIMARY KEY,
    username   TEXT NOT NULL,
    actor      TEXT NOT NULL,
    target     TEXT DEFAULT '',
    mode       TEXT DEFAULT 'revoke',
    items      TEXT DEFAULT '[]',
    groups     TEXT DEFAULT '[]',
    note       TEXT DEFAULT '',
    result     TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    rolled_back_at TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_handover_user ON handover(username);

CREATE TABLE IF NOT EXISTS handover_pending (
    id         TEXT PRIMARY KEY,
    username   TEXT NOT NULL,
    target     TEXT NOT NULL,
    actor      TEXT NOT NULL,
    reason     TEXT DEFAULT '',
    options    TEXT DEFAULT '{}',
    state      TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decided_by TEXT DEFAULT '',
    decided_at TEXT DEFAULT '',
    note       TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_handover_pending_state ON handover_pending(state);

CREATE TABLE IF NOT EXISTS access_subscription (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    username   TEXT NOT NULL,
    repo       TEXT NOT NULL,
    path       TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(username, repo, path)
);
CREATE INDEX IF NOT EXISTS idx_access_subscription_repo ON access_subscription(repo);

CREATE TABLE IF NOT EXISTS api_token (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    prefix     TEXT NOT NULL,
    owner      TEXT NOT NULL,
    scope      TEXT NOT NULL DEFAULT 'readonly',
    created_at TEXT NOT NULL,
    created_by TEXT DEFAULT '',
    last_used_at TEXT DEFAULT '',
    revoked_at TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_api_token_hash ON api_token(token_hash);

CREATE TABLE IF NOT EXISTS alert_webhook (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    url         TEXT NOT NULL,
    event_type  TEXT NOT NULL DEFAULT 'warning',
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT NOT NULL,
    created_by  TEXT DEFAULT '',
    last_sent_at TEXT DEFAULT '',
    last_status TEXT DEFAULT ''
);



CREATE TABLE IF NOT EXISTS repo_quota (
    repo       TEXT PRIMARY KEY,
    bytes      INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    updated_by TEXT DEFAULT ''
);




CREATE TABLE IF NOT EXISTS owner_change (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL,
    actor    TEXT NOT NULL,
    ts       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_owner_change_user ON owner_change(username, ts);

CREATE TABLE IF NOT EXISTS backup_policies (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    policy_scope  TEXT DEFAULT '{}',
    schedule      TEXT DEFAULT 'daily 02:00',
    kinds         TEXT DEFAULT 'hotcopy',
    keep_count    INTEGER DEFAULT 10,
    keep_days     INTEGER DEFAULT 30,
    target_dir    TEXT DEFAULT '',
    drill_enabled INTEGER DEFAULT 0,
    enabled       INTEGER DEFAULT 1,
    last_run      TEXT DEFAULT '',
    last_status   TEXT DEFAULT '',
    last_error    TEXT DEFAULT '',
    fail_count    INTEGER DEFAULT 0,
    created_at    TEXT NOT NULL,
    created_by    TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS backup_drills (
    id               TEXT PRIMARY KEY,
    repo             TEXT NOT NULL,
    backup_id        TEXT DEFAULT '',
    ok               INTEGER DEFAULT 0,
    seconds          REAL DEFAULT 0,
    source_revision  INTEGER DEFAULT 0,
    restored_revision INTEGER DEFAULT 0,
    files            INTEGER DEFAULT 0,
    error            TEXT DEFAULT '',
    created_at       TEXT NOT NULL,
    created_by       TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_drill_repo ON backup_drills(repo, created_at);

CREATE TABLE IF NOT EXISTS svn_access (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts       TEXT NOT NULL,
    ts_epoch REAL DEFAULT 0,
    username TEXT DEFAULT '',
    ip       TEXT DEFAULT '',
    action   TEXT DEFAULT '',
    method   TEXT DEFAULT '',
    repo     TEXT DEFAULT '',
    path     TEXT DEFAULT '',
    uri      TEXT DEFAULT '',
    status   INTEGER DEFAULT 0,
    bytes    INTEGER DEFAULT 0,
    source   TEXT DEFAULT 'new',
    parsed   INTEGER DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_svn_access_ts ON svn_access(ts_epoch);
CREATE INDEX IF NOT EXISTS idx_svn_access_user ON svn_access(username, ts_epoch);
CREATE INDEX IF NOT EXISTS idx_svn_access_repo ON svn_access(repo, ts_epoch);

CREATE TABLE IF NOT EXISTS file_index (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    repo     TEXT NOT NULL,
    path     TEXT NOT NULL,
    name     TEXT NOT NULL,
    kind     TEXT DEFAULT 'file',
    size     INTEGER DEFAULT 0,
    revision INTEGER DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_file_index_unique ON file_index(repo, path);
CREATE INDEX IF NOT EXISTS idx_file_index_name ON file_index(name);
CREATE INDEX IF NOT EXISTS idx_file_index_path ON file_index(path);
CREATE TABLE IF NOT EXISTS file_index_meta (
    repo         TEXT PRIMARY KEY,
    youngest_rev INTEGER DEFAULT 0,
    indexed_at   TEXT DEFAULT '',
    row_count    INTEGER DEFAULT 0,
    error        TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS repo_tags (
    repo        TEXT NOT NULL,
    tag         TEXT NOT NULL,
    category    TEXT NOT NULL,
    source      TEXT DEFAULT 'auto',
    status      TEXT DEFAULT 'pending',
    locked      INTEGER DEFAULT 0,
    confidence  REAL DEFAULT 0,
    explain     TEXT DEFAULT '',
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (repo, tag, category)
);
CREATE INDEX IF NOT EXISTS idx_repo_tags_repo ON repo_tags(repo);
CREATE INDEX IF NOT EXISTS idx_repo_tags_category ON repo_tags(category, tag);

CREATE TABLE IF NOT EXISTS quality_weekly_snapshot (
    week_start    TEXT PRIMARY KEY,
    week_end      TEXT NOT NULL,
    totals_json   TEXT NOT NULL,
    per_author_json TEXT NOT NULL,
    per_rule_json TEXT NOT NULL,
    generated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS doc_completeness (
    repo        TEXT NOT NULL,
    category    TEXT NOT NULL,
    status      TEXT NOT NULL,
    matched_paths_json TEXT DEFAULT '[]',
    manual      INTEGER DEFAULT 0,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (repo, category)
);

CREATE TABLE IF NOT EXISTS delivery_readiness (
    repo            TEXT PRIMARY KEY,
    status          TEXT NOT NULL,
    missing_json    TEXT DEFAULT '{}',
    hex_parsed_json TEXT DEFAULT '[]',
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS highrisk_request (
    id              TEXT PRIMARY KEY,
    kind            TEXT NOT NULL,
    repo            TEXT DEFAULT '',
    target          TEXT DEFAULT '',
    payload         TEXT DEFAULT '{}',
    reason          TEXT DEFAULT '',
    requester       TEXT NOT NULL,
    state           TEXT NOT NULL DEFAULT 'pending',
    token           TEXT DEFAULT '',
    token_expires   REAL DEFAULT 0,
    token_used      INTEGER DEFAULT 0,
    created_at      TEXT NOT NULL,
    decided_by      TEXT DEFAULT '',
    decided_at      TEXT DEFAULT '',
    decide_note     TEXT DEFAULT '',
    executed_at     TEXT DEFAULT '',
    last_error      TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_hr_state ON highrisk_request(state, created_at);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    config.ensure_dirs()
    conn = sqlite3.connect(config.DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _newest_db_backup() -> str | None:
    folder = config.BACKUP_DB_DIR
    try:
        files = [os.path.join(folder, name) for name in os.listdir(folder) if name.endswith(".db")]
    except OSError:
        return None
    if not files:
        return None
    return max(files, key=os.path.getmtime)


def _recover_if_needed() -> None:
    """Restore or quarantine a missing/corrupt console database instead of crash-looping."""
    path = config.DB_PATH
    if not os.path.isfile(path):
        backup = _newest_db_backup()
        if backup:
            shutil.copy2(backup, path)
            logging.warning("admin.db 缺失，已从备份恢复：%s", backup)
        return
    try:
        with sqlite3.connect(path, timeout=15) as conn:
            status = conn.execute("PRAGMA quick_check").fetchone()[0]
        if status == "ok":
            return
        reason = f"quick_check: {status}"
    except sqlite3.DatabaseError as exc:
        # Only corruption-like errors justify replacing the database. A transient
        # lock or I/O error must not throw away the last day of audit data.
        message = str(exc).lower()
        if "not a database" not in message and "malformed" not in message and "corrupt" not in message:
            logging.warning("admin.db 暂时无法检查（%s），保留原库", exc)
            return
        reason = str(exc)
    except Exception as exc:
        logging.warning("admin.db 检查异常（%s），保留原库", exc)
        return

    backup = _newest_db_backup()
    if backup:
        try:
            with sqlite3.connect(backup, timeout=15) as check:
                if check.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    logging.error("备份本身未通过校验：%s", backup)
                    backup = None
        except Exception:
            backup = None
    stamp = now().replace(":", "").replace(" ", "-")
    broken = f"{path}.corrupt-{stamp}"
    try:
        os.replace(path, broken)
    except OSError:
        pass
    # stale WAL/SHM belong to the old database; keep them aside instead of
    # letting them confuse the restored copy
    for suffix in ("-wal", "-shm"):
        stale = path + suffix
        if os.path.exists(stale):
            try:
                os.replace(stale, f"{stale}.corrupt-{stamp}")
            except OSError:
                pass
    logging.error("admin.db 损坏（%s），已改名 %s", reason, broken)
    if backup:
        shutil.copy2(backup, path)
        logging.warning("已从备份恢复 admin.db：%s", backup)
    else:
        logging.error("没有可用备份，将以空库重建（管理员需要重新 bootstrap）")


def _ensure_columns(conn) -> None:
    """老库原地补列（不重建、不丢数据）；新库由 SCHEMA 直接建好。"""
    def columns(table: str) -> set[str]:
        try:
            rows = conn.execute("PRAGMA table_info(%s)" % table).fetchall()
        except sqlite3.Error:
            return set()
        return {row[1] for row in rows}

    for table, specs in (
        ("commit_quality", (
            ("issue_count_p0", "INTEGER DEFAULT 0"),
            ("issue_count_p1", "INTEGER DEFAULT 0"),
            ("issue_count_p2", "INTEGER DEFAULT 0"),
            ("audit_status", "TEXT DEFAULT ''"),
        )),
        ("commit_quality_appeal", (
            ("rule_id", "TEXT DEFAULT ''"),
            ("path", "TEXT DEFAULT ''"),
        )),
        ("commit_issue", (
            ("category", "TEXT DEFAULT ''"),
            ("why", "TEXT DEFAULT ''"),
        )),
        ("svn_access", (
            ("source", "TEXT DEFAULT 'new'"),
            ("parsed", "INTEGER DEFAULT 1"),
        )),
    ):
        existing = columns(table)
        for name, ddl in specs:
            if existing and name not in existing:
                conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, name, ddl))


def init(auto_recover: bool = True) -> None:
    """建库/补表。``auto_recover=False`` 时不做"缺失库从备份恢复"，

    给离线脚本用：临时数据目录（测试、一次性维护）不应被最近的备份库覆盖，
    否则脚本读到的会是生产/验收机的旧数据。
    """
    config.ensure_dirs()
    if auto_recover:
        _recover_if_needed()
    try:
        rebuild_backups_from_disk()
    except Exception:
        pass
    with connect() as conn:
        conn.executescript(SCHEMA)
        _ensure_columns(conn)
        _tag_legacy_access(conn)
        _migrate(conn)
        backfill_legacy_audit_status(conn)
    _bootstrap()


def _unescape_backslash_x(text: str) -> str:
    """把 Apache 访问日志里的 ``\\xE9\\x87\\x91`` 还原成 UTF-8 文本。

    mod_log_config 的 ``%U`` 会把 URI 里的非 ASCII 字节写成 ``\\xHH`` 转义
    （Apache 2.4 的 log_escape），旧版控制台原样入库后访问审计里就是
    ``\\xe9\\x87\\x91\\xe8\\x9e\\x8d...`` 这种字面量。这里按字节收集后统一
    按 UTF-8 解码；不含转义的普通文本原样返回。
    """
    if not re.search(r"\\x[0-9A-Fa-f]{2}", text):
        return text
    raw = bytearray()
    index = 0
    while index < len(text):
        match = re.match(r"\\x([0-9A-Fa-f]{2})", text[index:])
        if match:
            raw.append(int(match.group(1), 16))
            index += 4
        else:
            raw.extend(text[index].encode("utf-8"))
            index += 1
    return raw.decode("utf-8", "replace")


def decode_url_text(value: Any, rounds: int = 2) -> str:
    """把 Apache 访问日志里的 percent-encoded 仓库/路径还原成可读文本。

    SVN 客户端把中文仓库名、中文文件路径按 UTF-8 百分号编码发送，Apache 的
    ``%U`` 有时原样记录编码后的 URL，有时把非 ASCII 字节转义成 ``\\xHH``。
    旧版本控制台直接入库，访问审计页因此显示 ``%E8%BD%AF%E4%BB%B6...`` 或
    ``\\xe9\\x87\\x91...`` 这类乱码。这里先按字节转义还原，再最多解码两轮
    百分号（部分客户端会二次编码）。
    """
    text = str(value if value is not None else "")
    text = _unescape_backslash_x(text)
    for _ in range(max(1, rounds)):
        if not re.search(r"%[0-9A-Fa-f]{2}", text):
            break
        try:
            decoded = urllib.parse.unquote(text, errors="strict")
        except (UnicodeDecodeError, LookupError):
            decoded = urllib.parse.unquote(text)
        if decoded == text:
            break
        text = decoded
    return text


def _tag_legacy_access(conn: sqlite3.Connection) -> None:
    """把升级前的 svn_access 行标记为 legacy（历史缺陷：旧解析器产出不可用数据）。

    只打标记、不删除；页面默认隐藏 legacy，管理员可切换查看原样。只执行一次，
    用 meta 标记保证新库与后续启动不会把新行误标为 legacy。
    """
    try:
        tagged = conn.execute(
            "SELECT value FROM meta WHERE key = 'svn_access_legacy_tagged'").fetchone()
    except sqlite3.Error:
        return
    if tagged:
        return
    conn.execute("UPDATE svn_access SET source = 'legacy', parsed = 0"
                 " WHERE COALESCE(source, '') IN ('', 'new')")
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES"
                 " ('svn_access_legacy_tagged', ?)", (now(),))


def backfill_legacy_audit_status(conn: sqlite3.Connection) -> int:
    """历史行回填 audit_status：有判定结论却空着的行不再算“待判定”。

    rc20 之前写入的 commit_quality 行只有 verdict、没有 audit_status，
    页面“待判定”按 audit_status 统计就会永远显示这批历史行（线上实际 340 条）。
    ok/low 视为已判定（done），unknown 视为跳过（skipped）；返回更新行数。
    """
    cur = conn.execute(
        """UPDATE commit_quality
              SET audit_status = CASE WHEN verdict IN ('ok','low') THEN 'done' ELSE 'skipped' END
            WHERE audit_status IS NULL OR audit_status = ''""")
    return int(cur.rowcount or 0)


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after the first deployment."""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(repo_stats)").fetchall()}
    if "last_message" not in columns:
        conn.execute("ALTER TABLE repo_stats ADD COLUMN last_message TEXT DEFAULT ''")
    admin_columns = {row["name"] for row in conn.execute("PRAGMA table_info(admins)").fetchall()}
    if "groups" not in admin_columns:
        conn.execute("ALTER TABLE admins ADD COLUMN groups TEXT DEFAULT '[]'")
    owner_columns = {row["name"] for row in conn.execute("PRAGMA table_info(owner_change)").fetchall()}
    if "actor_lower" not in owner_columns:
        conn.execute("ALTER TABLE owner_change ADD COLUMN actor_lower TEXT DEFAULT ''")
    if "ts_epoch" not in owner_columns:
        conn.execute("ALTER TABLE owner_change ADD COLUMN ts_epoch REAL DEFAULT 0")
    # idempotent backfill: also repairs a previous partial migration
    for row in conn.execute("SELECT id, actor, ts, actor_lower, ts_epoch FROM owner_change").fetchall():
        actor_lower = str(row["actor_lower"] or "").lower() or str(row["actor"] or "").lower()
        epoch = float(row["ts_epoch"] or 0) or _iso_epoch(row["ts"])
        if actor_lower != str(row["actor_lower"] or "") or epoch != float(row["ts_epoch"] or 0):
            conn.execute("UPDATE owner_change SET actor_lower = ?, ts_epoch = ? WHERE id = ?",
                         (actor_lower, epoch, row["id"]))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_owner_change_actor ON owner_change(actor_lower, ts_epoch)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_owner_change_user_ts ON owner_change(username, ts_epoch)")
    backup_columns = {row["name"] for row in conn.execute("PRAGMA table_info(backups)").fetchall()}
    if "policy_id" not in backup_columns:
        conn.execute("ALTER TABLE backups ADD COLUMN policy_id TEXT DEFAULT ''")
    repo_meta_columns = {row["name"] for row in conn.execute("PRAGMA table_info(repo_meta)").fetchall()}
    for column, ddl in (
        ("owner", "ALTER TABLE repo_meta ADD COLUMN owner TEXT DEFAULT ''"),
        ("project", "ALTER TABLE repo_meta ADD COLUMN project TEXT DEFAULT ''"),
        ("state", "ALTER TABLE repo_meta ADD COLUMN state TEXT DEFAULT 'active'"),
        ("state_reason", "ALTER TABLE repo_meta ADD COLUMN state_reason TEXT DEFAULT ''"),
        ("state_at", "ALTER TABLE repo_meta ADD COLUMN state_at TEXT DEFAULT ''"),
        ("state_by", "ALTER TABLE repo_meta ADD COLUMN state_by TEXT DEFAULT ''"),
        ("frozen_authz", "ALTER TABLE repo_meta ADD COLUMN frozen_authz TEXT DEFAULT ''"),
    ):
        if column not in repo_meta_columns:
            conn.execute(ddl)
    audit_columns = {row["name"] for row in conn.execute("PRAGMA table_info(audit)").fetchall()}
    if "prev_hash" not in audit_columns:
        conn.execute("ALTER TABLE audit ADD COLUMN prev_hash TEXT DEFAULT ''")
    if "chain_hash" not in audit_columns:
        conn.execute("ALTER TABLE audit ADD COLUMN chain_hash TEXT DEFAULT ''")
        row = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 AS start FROM audit").fetchone()
        conn.execute("INSERT INTO meta(key, value) VALUES ('audit_chain_start_id', ?) "
                     "ON CONFLICT(key) DO NOTHING", (str(row["start"]),))
    meta_columns = {row["name"] for row in conn.execute("PRAGMA table_info(user_meta)").fetchall()}
    if "auth_epoch" not in meta_columns:
        conn.execute("ALTER TABLE user_meta ADD COLUMN auth_epoch INTEGER DEFAULT 0")
    for column, ddl in (
        ("kind", "ALTER TABLE user_meta ADD COLUMN kind TEXT DEFAULT ''"),
        ("expiry", "ALTER TABLE user_meta ADD COLUMN expiry TEXT DEFAULT ''"),
        ("owner", "ALTER TABLE user_meta ADD COLUMN owner TEXT DEFAULT ''"),
        ("auto_internal", "ALTER TABLE user_meta ADD COLUMN auto_internal INTEGER DEFAULT 0"),
    ):
        if column not in meta_columns:
            conn.execute(ddl)
    request_columns = {row["name"] for row in conn.execute("PRAGMA table_info(access_request)").fetchall()}
    for column, ddl in (("remind7_at", "ALTER TABLE access_request ADD COLUMN remind7_at TEXT DEFAULT ''"),
                        ("remind1_at", "ALTER TABLE access_request ADD COLUMN remind1_at TEXT DEFAULT ''")):
        if column not in request_columns:
            conn.execute(ddl)
    for column, ddl in (
        ("assignee", "ALTER TABLE access_request ADD COLUMN assignee TEXT DEFAULT ''"),
        ("transferred_by", "ALTER TABLE access_request ADD COLUMN transferred_by TEXT DEFAULT ''"),
        ("transferred_at", "ALTER TABLE access_request ADD COLUMN transferred_at TEXT DEFAULT ''"),
        ("reminded_at", "ALTER TABLE access_request ADD COLUMN reminded_at TEXT DEFAULT ''"),
        ("last_reminded_at", "ALTER TABLE access_request ADD COLUMN last_reminded_at TEXT DEFAULT ''"),
    ):
        if column not in request_columns:
            conn.execute(ddl)
    _migrate_svn_access_encoding(conn)


def _backfill_access_text(conn: sqlite3.Connection, marker: str,
                          fields: tuple[str, ...]) -> None:
    """Decode one batch of historical ``svn_access`` text columns (idempotent)."""
    if conn.execute("SELECT value FROM meta WHERE key = ?", (marker,)).fetchone():
        return
    try:
        present = {row["name"] for row in
                   conn.execute("PRAGMA table_info(svn_access)").fetchall()}
        fields = tuple(field for field in fields if field in present)
        if not fields:
            return
        conditions = []
        for field in fields:
            conditions.append("instr(" + field + ", '%') > 0")
            conditions.append("instr(" + field + ", char(92) || 'x') > 0")
        rows = conn.execute(
            "SELECT id, " + ", ".join(fields) + " FROM svn_access WHERE "
            + " OR ".join(conditions)
        ).fetchall()
        changes = 0
        for row in rows:
            values = [decode_url_text(row[field]) for field in fields]
            if values == [row[field] for field in fields]:
                continue
            assignments = ", ".join(field + " = ?" for field in fields)
            conn.execute("UPDATE svn_access SET " + assignments + " WHERE id = ?",
                         (*values, row["id"]))
            changes += 1
        if changes:
            logging.info("访问审计历史记录解码完成（%s）：%d 行", marker, changes)
    except sqlite3.Error as exc:  # 表不存在/只读库时不要阻断启动
        logging.warning("访问审计历史记录解码跳过（%s）：%s", marker, exc)
    conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (marker, now()),
    )


def _migrate_svn_access_encoding(conn: sqlite3.Connection) -> None:
    """一次性回填：把历史访问审计里的 percent-encoded 仓库名/路径/动作解码。

    只在首次升级后执行一次（meta 标记），可重复执行、可跨版本追加新批次：

    * v1：repo/path/uri 的 ``%XX``；
    * v2：repo/path/uri 的 Apache ``\\xHH`` 字节转义（``%U`` 对非 ASCII 的写法）；
    * v3：``action`` 列——生产只读验收发现它仍显示 ``%E8...``。SVN-ACTION 的格式是
      ``update /4.%E8... r116``，路径藏在 action 里，所以这一列也必须解码。
    """
    _backfill_access_text(conn, "svn_access_uri_decoded", ("repo", "path", "uri"))
    _backfill_access_text(conn, "svn_access_uri_decoded_v2", ("repo", "path", "uri"))
    _backfill_access_text(conn, "svn_access_uri_decoded_v3", ("action",))


def _bootstrap() -> None:
    with connect() as conn:
        count = conn.execute("SELECT COUNT(*) AS c FROM admins").fetchone()["c"]
    if count:
        return
    data: dict[str, Any] = {"superadmins": ["admin"], "admins": [], "viewers": []}
    if os.path.isfile(config.BOOTSTRAP_PATH):
        try:
            # install.ps1 used to write this file with a UTF-8 BOM on PowerShell
            # 5.1, which made json.load fail and silently fall back to "admin".
            with open(config.BOOTSTRAP_PATH, "r", encoding="utf-8-sig") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                data = loaded
        except Exception as exc:
            logging.error("bootstrap.json 解析失败（%s），已回退默认 admin：%s", config.BOOTSTRAP_PATH, exc)
            with connect() as conn:
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES ('bootstrap_error', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (f"{now()} {exc}",),
                )
    ts = now()
    with connect() as conn:
        for role, key in (("superadmin", "superadmins"), ("admin", "admins"), ("viewer", "viewers")):
            for user in data.get(key, []) or []:
                conn.execute(
                    "INSERT OR REPLACE INTO admins(username, role, note, created_at, created_by) VALUES (?,?,?,?,?)",
                    (user, role, "bootstrap", ts, "system"),
                )


# ------------------------------------------------------------------- rbacs --
def delete_archived(username: str) -> bool:
    """Forget a disabled/deleted account permanently (no restore, no password)."""
    with connect() as conn:
        cur = conn.execute("DELETE FROM account_archive WHERE username = ? COLLATE NOCASE", (username,))
        conn.execute("DELETE FROM user_meta WHERE username = ? COLLATE NOCASE", (username,))
        return cur.rowcount > 0


def delete_archived_exact(username: str) -> bool:
    """Purge one archive row by exact spelling and its metadata (case-insensitive meta)."""
    with connect() as conn:
        cur = conn.execute("DELETE FROM account_archive WHERE username = ?", (username,))
        conn.execute("DELETE FROM user_meta WHERE username = ?", (username,))
        return cur.rowcount > 0


def archive_account(username: str, hash_line: str, state: str,
                    note: str = "", actor: str = "") -> None:
    with connect() as conn:
        conn.execute(
            """INSERT INTO account_archive(username, hash_line, state, note, updated_at, updated_by)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(username) DO UPDATE SET
                   hash_line=excluded.hash_line, state=excluded.state, note=excluded.note,
                   updated_at=excluded.updated_at, updated_by=excluded.updated_by""",
            (username, hash_line, state, note, now(), actor),
        )


def get_archived(username: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM account_archive WHERE username = ? COLLATE NOCASE", (username,)
        ).fetchone()
    return dict(row) if row else None


def list_archived() -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM account_archive ORDER BY updated_at DESC").fetchall()
    return [dict(r) for r in rows]


def drop_archived(username: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM account_archive WHERE username = ? COLLATE NOCASE", (username,))


def set_group_meta(name: str, display_name: str = "", note: str | None = None,
                   delete: bool = False, actor: str = "") -> None:
    with connect() as conn:
        if delete:
            conn.execute("DELETE FROM group_meta WHERE group_name = ? COLLATE NOCASE", (name,))
            return
        row = conn.execute(
            "SELECT * FROM group_meta WHERE group_name = ? COLLATE NOCASE", (name,)
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE group_meta SET display_name = ?, note = COALESCE(?, note), updated_at = ?, updated_by = ? "
                "WHERE group_name = ?",
                (display_name.strip(), note, now(), actor, row["group_name"]),
            )
        else:
            conn.execute(
                "INSERT INTO group_meta(group_name, display_name, note, updated_at, updated_by) VALUES (?,?,?,?,?)",
                (name, display_name.strip(), note or "", now(), actor),
            )


def group_meta_map() -> dict[str, dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM group_meta").fetchall()
    return {row["group_name"].lower(): dict(row) for row in rows}


def get_auth_epoch(username: str) -> int:
    for attempt in (username, username.strip()):
        try:
            with connect() as conn:
                row = conn.execute(
                    "SELECT auth_epoch FROM user_meta WHERE lower(username) = lower(?)",
                    (attempt,)).fetchone()
            if row and row["auth_epoch"] is not None:
                return int(row["auth_epoch"])
        except Exception:
            continue
    return 0


def bump_auth_epoch(username: str) -> int:
    with connect() as conn:
        row = conn.execute("SELECT 1 FROM user_meta WHERE lower(username) = lower(?)",
                           (username,)).fetchone()
        if not row:
            conn.execute(
                "INSERT INTO user_meta(username, kind, expiry, owner, auto_internal, "
                "display_name, note, auth_epoch, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (username, "", "", "", 0, "", "", 1, now()))
            return 1
        conn.execute(
            "UPDATE user_meta SET auth_epoch = COALESCE(auth_epoch, 0) + 1, updated_at = ? "
            "WHERE lower(username) = lower(?)", (now(), username))
        row = conn.execute(
            "SELECT auth_epoch FROM user_meta WHERE lower(username) = lower(?)",
            (username,)).fetchone()
        return int(row["auth_epoch"] or 0) if row else 1


def set_user_meta(username: str, display_name: str | None = None, note: str | None = None,
                  actor: str = "", kind: str | None = None, expiry: str | None = None,
                  owner: str | None = None, auto_internal: int | None = None) -> None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM user_meta WHERE username = ? COLLATE NOCASE", (username,)
        ).fetchone()
        if row:
            assignments = ["updated_at = ?", "updated_by = ?"]
            values: list = [now(), actor]
            if display_name is not None:
                assignments.append("display_name = ?")
                values.append(display_name.strip())
            if note is not None:
                assignments.append("note = ?")
                values.append(note)
            if kind is not None:
                assignments.append("kind = ?")
                values.append(kind)
            if expiry is not None:
                assignments.append("expiry = ?")
                values.append(expiry)
            if owner is not None:
                assignments.append("owner = ?")
                values.append(owner)
            if auto_internal is not None:
                assignments.append("auto_internal = ?")
                values.append(int(auto_internal))
            values.append(row["username"])
            conn.execute(
                f"UPDATE user_meta SET {', '.join(assignments)} WHERE username = ?", values
            )
        else:
            conn.execute(
                "INSERT INTO user_meta(username, display_name, note, kind, expiry, owner, auto_internal, updated_at, updated_by) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (username, (display_name or "").strip(), note or "", kind or "", expiry or "", owner or "",
                 int(auto_internal or 0), now(), actor),
            )


def add_handover(record: dict) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO handover(id, username, actor, target, mode, items, groups, note, result, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (record["id"], record["username"], record["actor"], record.get("target", ""),
             record.get("mode", "revoke"), json.dumps(record.get("items", []), ensure_ascii=False),
             json.dumps(record.get("groups", []), ensure_ascii=False), record.get("note", ""),
             record.get("result", ""), now()),
        )


def set_repo_quota(repo: str, limit_bytes: int, actor: str = "") -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO repo_quota(repo, bytes, updated_at, updated_by) VALUES (?,?,?,?) "
            "ON CONFLICT(repo) DO UPDATE SET bytes=excluded.bytes, "
            "updated_at=excluded.updated_at, updated_by=excluded.updated_by",
            (repo, max(0, int(limit_bytes or 0)), now(), actor))


def delete_repo_quota(repo: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM repo_quota WHERE repo = ?", (repo,))


def get_repo_quotas() -> dict[str, dict]:
    with connect() as conn:
        rows = conn.execute("SELECT repo, bytes, updated_at, updated_by FROM repo_quota").fetchall()
    return {row["repo"]: dict(row) for row in rows}


def create_api_token(token_id: str, name: str, token_hash: str, prefix: str,
                     owner: str, actor: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO api_token(id, name, token_hash, prefix, owner, scope, created_at, "
            "created_by) VALUES (?,?,?,?,?,'readonly',?,?)",
            (token_id, name, token_hash, prefix, owner, now(), actor))


def get_api_token_by_hash(token_hash: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM api_token WHERE token_hash = ? AND revoked_at = ''",
            (token_hash,)).fetchone()
    return dict(row) if row else None


def list_api_tokens() -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, name, prefix, owner, scope, created_at, created_by, last_used_at, "
            "revoked_at FROM api_token ORDER BY created_at DESC").fetchall()
    return [dict(row) for row in rows]


def revoke_api_token(token_id: str) -> bool:
    with connect() as conn:
        cur = conn.execute(
            "UPDATE api_token SET revoked_at = ? WHERE id = ? AND revoked_at = ''",
            (now(), token_id))
        return cur.rowcount == 1


def touch_api_token(token_id: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE api_token SET last_used_at = ? WHERE id = ?", (now(), token_id))


def add_alert_webhook(webhook_id: str, name: str, url: str, event_type: str,
                      actor: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO alert_webhook(id, name, url, event_type, enabled, created_at, created_by) "
            "VALUES (?,?,?,?,1,?,?)",
            (webhook_id, name, url, event_type, now(), actor))


def list_alert_webhooks() -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM alert_webhook ORDER BY created_at DESC").fetchall()
    return [dict(row) for row in rows]


def delete_alert_webhook(webhook_id: str) -> bool:
    with connect() as conn:
        cur = conn.execute("DELETE FROM alert_webhook WHERE id = ?", (webhook_id,))
        return cur.rowcount == 1


def touch_alert_webhook(webhook_id: str, status: str) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE alert_webhook SET last_sent_at = ?, last_status = ? WHERE id = ?",
            (now(), status[:200], webhook_id))


def normalize_subscription_path(path: str) -> str:
    value = str(path or "/").strip()
    if not value.startswith("/"):
        value = "/" + value
    value = "/" + value.strip("/")
    return value or "/"


def upsert_access_subscription(username: str, repo: str, path: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO access_subscription(username, repo, path, created_at) VALUES (?,?,?,?) "
            "ON CONFLICT(username, repo, path) DO NOTHING",
            (username, repo, normalize_subscription_path(path), now()))


def delete_access_subscription(username: str, repo: str, path: str) -> None:
    with connect() as conn:
        conn.execute(
            "DELETE FROM access_subscription WHERE username = ? COLLATE NOCASE "
            "AND repo = ? AND path = ?",
            (username, repo, normalize_subscription_path(path)))


def list_access_subscriptions(username: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT repo, path, created_at FROM access_subscription "
            "WHERE username = ? COLLATE NOCASE ORDER BY repo, path", (username,)).fetchall()
    return [dict(row) for row in rows]


def access_subscribers(repo: str, path: str) -> list[str]:
    target = normalize_subscription_path(path)
    with connect() as conn:
        rows = conn.execute(
            "SELECT username, path FROM access_subscription WHERE repo = ?", (repo,)).fetchall()
    hits: list[str] = []
    for row in rows:
        prefix = normalize_subscription_path(row["path"])
        if prefix == "/" or target == prefix or target.startswith(prefix.rstrip("/") + "/"):
            if row["username"] not in hits:
                hits.append(row["username"])
    return hits


def add_handover_pending(item: dict) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO handover_pending(id, username, target, actor, reason, options, state, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (item["id"], item["username"], item["target"], item["actor"],
             item.get("reason", ""), json.dumps(item.get("options", {}), ensure_ascii=False),
             item.get("state", "pending"), now()))


def list_handover_pending(state: str = "pending", limit: int = 100) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM handover_pending WHERE state = ? ORDER BY created_at DESC LIMIT ?",
            (state, max(1, min(int(limit or 100), 500)))).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        try:
            item["options"] = json.loads(item.get("options") or "{}")
        except ValueError:
            item["options"] = {}
        items.append(item)
    return items


def get_handover_pending(pid: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM handover_pending WHERE id = ?", (pid,)).fetchone()
    if not row:
        return None
    item = dict(row)
    try:
        item["options"] = json.loads(item.get("options") or "{}")
    except ValueError:
        item["options"] = {}
    return item


def decide_handover_pending(pid: str, from_state: str, to_state: str,
                            decided_by: str, note: str = "") -> bool:
    with connect() as conn:
        cur = conn.execute(
            "UPDATE handover_pending SET state = ?, decided_by = ?, decided_at = ?, note = ? "
            "WHERE id = ? AND state = ?",
            (to_state, decided_by, now(), note[:400], pid, from_state))
        return cur.rowcount == 1


def list_handovers(username: str = "", limit: int = 50) -> list[dict]:
    with connect() as conn:
        if username:
            rows = conn.execute(
                "SELECT * FROM handover WHERE lower(username) = lower(?) ORDER BY created_at DESC LIMIT ?",
                (username, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM handover ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        for key in ("items", "groups"):
            try:
                item[key] = json.loads(item.get(key) or "[]")
            except Exception:
                item[key] = []
        out.append(item)
    return out


def get_handover(handover_id: str) -> dict | None:
    rows = [row for row in list_handovers(limit=1000) if row["id"] == handover_id]
    return rows[0] if rows else None


def mark_handover_rolled_back(handover_id: str) -> None:
    with connect() as conn:
        conn.execute("UPDATE handover SET rolled_back_at = ? WHERE id = ?", (now(), handover_id))


def notice_contains_since(username: str, kind: str, since: str, needle: str) -> bool:
    """Dedupe key: same recipient+kind+needle inside the window (e.g. one per account/day)."""
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM notice WHERE lower(username) = lower(?) AND kind = ? AND ts >= ? "
            "AND (title LIKE ? OR body LIKE ?) LIMIT 1",
            (username, kind, since, f"%{needle}%", f"%{needle}%"),
        ).fetchone()
    return bool(row)


def notice_sent_since(username: str, kind: str, since: str) -> bool:
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM notice WHERE lower(username) = lower(?) AND kind = ? AND ts >= ? LIMIT 1",
            (username, kind, since),
        ).fetchone()
    return bool(row)


def expiring_accounts(today: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM user_meta WHERE expiry <> '' AND expiry <= ? ORDER BY expiry",
            (today,),
        ).fetchall()
    return [dict(row) for row in rows]


def user_meta_map() -> dict[str, dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM user_meta").fetchall()
    return {row["username"].lower(): dict(row) for row in rows}


def get_user_meta(username: str) -> dict:
    return user_meta_map().get(username.lower(), {})


def get_admin_groups(username: str) -> list[str]:
    with connect() as conn:
        row = conn.execute(
            "SELECT groups FROM admins WHERE username = ? COLLATE NOCASE", (username,)
        ).fetchone()
    if not row or not row["groups"]:
        return []
    try:
        value = json.loads(row["groups"])
        return [str(item) for item in value] if isinstance(value, list) else []
    except (ValueError, TypeError):
        return []


def set_admin_groups(username: str, groups: list[str]) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE admins SET groups = ? WHERE username = ? COLLATE NOCASE",
            (json.dumps(sorted(set(groups))), username),
        )


SLA_PENDING_HOURS_DEFAULT = 24
SLA_PENDING_HOURS_MIN = 1
SLA_PENDING_HOURS_MAX = 720


def get_sla_pending_hours() -> int:
    """审批时效的限时（小时）；未配置/非法值回落默认 24，范围 1～720。"""
    raw = get_meta("sla_pending_hours", "")
    try:
        value = int(float(str(raw).strip() or 0))
    except (TypeError, ValueError):
        value = 0
    if value <= 0:
        return SLA_PENDING_HOURS_DEFAULT
    return max(SLA_PENDING_HOURS_MIN, min(value, SLA_PENDING_HOURS_MAX))


def set_sla_pending_hours(hours: int) -> int:
    value = max(SLA_PENDING_HOURS_MIN, min(int(hours), SLA_PENDING_HOURS_MAX))
    set_meta("sla_pending_hours", str(value))
    return value


def create_access_request(item: dict) -> dict:
    with connect() as conn:
        conn.execute(
            """INSERT INTO access_request
               (id, batch_id, requester, repo, path, access, reason, state, expires_at, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (item["id"], item.get("batch_id", ""), item["requester"], item["repo"],
             item.get("path", "/"), item.get("access", "rw"), item.get("reason", ""),
             item.get("state", "pending"), item.get("expires_at", ""), now()),
        )
    return get_access_request(item["id"]) or {}


def get_access_request(request_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM access_request WHERE id = ?", (request_id,)).fetchone()
    return dict(row) if row else None


def list_access_requests(requester: str = "", state: str = "", repo: str = "",
                         repos: set[str] | None = None, limit: int | None = 200) -> list[dict]:
    where, params = [], []
    if requester:
        where.append("lower(requester) = lower(?)")
        params.append(requester)
    if state:
        where.append("state = ?")
        params.append(state)
    if repo:
        where.append("repo = ?")
        params.append(repo)
    if repos is not None:
        if not repos:
            return []
        names = sorted(repos)
        chunks = [names[i:i + 400] for i in range(0, len(names), 400)]
        clause = " OR ".join("repo IN (%s)" % ",".join("?" * len(c)) for c in chunks)
        where.append(f"({clause})")
        params += [n for c in chunks for n in c]
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    sql = f"SELECT * FROM access_request{clause} ORDER BY created_at DESC"
    args = list(params)
    if limit is not None:
        sql += " LIMIT ?"
        args.append(limit)
    with connect() as conn:
        rows = conn.execute(sql, args).fetchall()
    return [dict(r) for r in rows]


def pending_duplicate(requester: str, repo: str, path: str, access: str) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM access_request WHERE state = 'pending' AND lower(requester) = lower(?) "
            "AND repo = ? AND path = ? AND access = ?",
            (requester, repo, path, access),
        ).fetchone()
    return dict(row) if row else None


def update_access_request(request_id: str, **fields) -> None:
    if not fields:
        return
    assignments = ", ".join(f"{key} = ?" for key in fields)
    with connect() as conn:
        conn.execute(
            f"UPDATE access_request SET {assignments} WHERE id = ?",
            list(fields.values()) + [request_id],
        )


def _iso_epoch(text: str) -> float:
    from datetime import datetime, timezone

    if not text:
        return 0.0
    try:
        moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def claim_request(request_id: str, expected_assignee: str, actor: str,
                  actor_role: str, to_state: str = "approving") -> bool:
    """CAS claim: state must still be pending and the assignee must not have changed."""
    expected = (expected_assignee or "").strip()
    with connect() as conn:
        cur = conn.execute(
            "UPDATE access_request SET state = ?, decided_at = ? WHERE id = ? AND state = 'pending' "
            "AND (assignee = '' OR lower(assignee) = lower(?) OR ? = 'superadmin')",
            (to_state, now(), request_id, expected, actor_role),
        )
        return cur.rowcount == 1


def assign_request(request_id: str, expected_assignee: str, assignee: str,
                   transferred_by: str, transferred_at: str) -> bool:
    """CAS transfer: only if the assignee is still the one we validated against."""
    expected = (expected_assignee or "").strip()
    with connect() as conn:
        cur = conn.execute(
            "UPDATE access_request SET assignee = ?, transferred_by = ?, transferred_at = ? "
            "WHERE id = ? AND state = 'pending' "
            "AND ((assignee = '' AND ? = '') OR lower(assignee) = lower(?))",
            (assignee, transferred_by, transferred_at, request_id, expected, expected),
        )
        return cur.rowcount == 1


def recover_stuck_requests(seconds: int = 600) -> int:
    """Transient states (approving/expiring/revoking) left by a crash go back a step."""
    from datetime import datetime, timedelta, timezone

    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(timespec="seconds")
    recovered = 0
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, state FROM access_request WHERE state IN ('approving','expiring','revoking') "
            "AND (decided_at = '' OR decided_at < ?)",
            (cutoff,),
        ).fetchall()
        for row in rows:
            target = "pending" if row["state"] == "approving" else "approved"
            cur = conn.execute(
                "UPDATE access_request SET state = ? WHERE id = ? AND state = ?",
                (target, row["id"], row["state"]),
            )
            recovered += cur.rowcount
    return recovered


def create_highrisk(item: dict) -> dict:
    with connect() as conn:
        conn.execute(
            """INSERT INTO highrisk_request
               (id, kind, repo, target, payload, reason, requester, state, created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (item["id"], item["kind"], item.get("repo", ""), item.get("target", ""),
             json.dumps(item.get("payload") or {}, ensure_ascii=False), item.get("reason", ""),
             item["requester"], item.get("state", "pending"), now()),
        )
    return get_highrisk(item["id"]) or {}


def get_highrisk(request_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM highrisk_request WHERE id = ?", (request_id,)).fetchone()
    return dict(row) if row else None


def list_highrisk(state: str = "", limit: int = 100) -> list[dict]:
    with connect() as conn:
        if state:
            rows = conn.execute(
                "SELECT * FROM highrisk_request WHERE state = ? ORDER BY created_at DESC LIMIT ?",
                (state, limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM highrisk_request ORDER BY created_at DESC LIMIT ?",
                (limit,)).fetchall()
    return [dict(row) for row in rows]


def transition_highrisk(request_id: str, from_state: str, to_state: str, **fields) -> bool:
    assignments = ["state = ?"] + [f"{key} = ?" for key in fields]
    with connect() as conn:
        cur = conn.execute(
            f"UPDATE highrisk_request SET {', '.join(assignments)} WHERE id = ? AND state = ?",
            [to_state] + list(fields.values()) + [request_id, from_state],
        )
        return cur.rowcount == 1


def expire_highrisk_pending(hours: int = 24) -> list[dict]:
    from datetime import datetime, timedelta, timezone

    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    expired = []
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM highrisk_request WHERE state = 'pending'").fetchall()
        for row in rows:
            try:
                created = datetime.fromisoformat(str(row["created_at"]))
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if created <= cutoff:
                cur = conn.execute(
                    "UPDATE highrisk_request SET state = 'expired', decided_at = ? "
                    "WHERE id = ? AND state = 'pending'", (now(), row["id"]))
                if cur.rowcount:
                    expired.append(dict(row))
    return expired


def prune_highrisk_requests(days: int = 180) -> int:
    from datetime import datetime, timedelta, timezone

    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with connect() as conn:
        cur = conn.execute(
            "DELETE FROM highrisk_request WHERE state IN ('approved','rejected','expired','executed','failed') "
            "AND created_at < ?", (cutoff,))
        return cur.rowcount


def prune_notices(days: int = 180) -> int:
    from datetime import datetime, timedelta, timezone

    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    with connect() as conn:
        cur = conn.execute("DELETE FROM notice WHERE read_at <> '' AND ts < ?", (cutoff,))
        return cur.rowcount


def consume_highrisk_token(token: str, actor: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM highrisk_request WHERE token = ?", (token,)).fetchone()
        if not row:
            return None
        item = dict(row)
        if item["state"] != "approved" or item.get("token_used"):
            return None
        if float(item.get("token_expires") or 0) < __import__("time").time():
            return None
        cur = conn.execute(
            "UPDATE highrisk_request SET token_used = 1, executed_at = ? "
            "WHERE id = ? AND token_used = 0", (now(), item["id"]))
        if not cur.rowcount:
            return None
        item["token_used"] = 1
        return item


def mark_request_reminded(request_id: str, days: int) -> bool:
    column = "remind7_at" if int(days) >= 7 else "remind1_at"
    with connect() as conn:
        cur = conn.execute(f"UPDATE access_request SET {column} = ? WHERE id = ? AND {column} = ''",
                           (now(), request_id))
        return cur.rowcount == 1


def transition_request(request_id: str, from_state: str, to_state: str, **fields) -> bool:
    """Atomically move a request between states; False means someone else won."""
    assignments = ["state = ?"] + [f"{key} = ?" for key in fields]
    with connect() as conn:
        cur = conn.execute(
            f"UPDATE access_request SET {', '.join(assignments)} WHERE id = ? AND state = ?",
            [to_state] + list(fields.values()) + [request_id, from_state],
        )
        return cur.rowcount == 1


def update_request_if_state(request_id: str, expected_state: str, **fields) -> bool:
    """Update non-state fields only when the request is still in the expected state."""
    if not fields:
        return False
    assignments = ", ".join(f"{key} = ?" for key in fields)
    with connect() as conn:
        cur = conn.execute(
            f"UPDATE access_request SET {assignments} WHERE id = ? AND state = ?",
            list(fields.values()) + [request_id, expected_state],
        )
        return cur.rowcount == 1


def mark_reminded(request_id: str, cutoff_epoch: float) -> bool:
    """Atomic reminder throttle compared in epoch seconds (timezone-safe)."""
    with connect() as conn:
        row = conn.execute(
            "SELECT last_reminded_at, state FROM access_request WHERE id = ?", (request_id,)
        ).fetchone()
        if not row or row["state"] != "pending":
            return False
        previous = row["last_reminded_at"] or ""
        if previous and _iso_epoch(previous) > cutoff_epoch:
            return False
        cur = conn.execute(
            "UPDATE access_request SET last_reminded_at = ? "
            "WHERE id = ? AND state = 'pending' AND last_reminded_at = ?",
            (now(), request_id, previous),
        )
        return cur.rowcount == 1


def record_owner_change(username: str, actor: str) -> None:
    from datetime import datetime, timezone

    with connect() as conn:
        conn.execute(
            "INSERT INTO owner_change(username, actor, actor_lower, ts, ts_epoch) VALUES (?,?,?,?,?)",
            (str(username or "").strip().lower(), actor, str(actor or "").lower(), now(),
             datetime.now(timezone.utc).timestamp()),
        )


def claim_owner_change(username: str, actor: str, per_account: int = 5,
                       per_actor: int = 5, seconds: int = 3600) -> int | None:
    """Atomically check both limits and record the change.

    Returns the claim row id (so callers can release it if the downstream write
    fails), or None when a limit is hit.
    """
    from datetime import datetime, timezone

    cutoff = datetime.now(timezone.utc).timestamp() - seconds
    uname = str(username or "").strip().lower()
    actor_lower = str(actor or "").lower()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        account_count = conn.execute(
            "SELECT COUNT(*) FROM owner_change WHERE username = ? AND ts_epoch >= ?",
            (uname, cutoff),
        ).fetchone()[0]
        actor_count = conn.execute(
            "SELECT COUNT(*) FROM owner_change WHERE actor_lower = ? AND ts_epoch >= ?",
            (actor_lower, cutoff),
        ).fetchone()[0]
        if account_count >= per_account or actor_count >= per_actor:
            conn.rollback()
            return None
        cur = conn.execute(
            "INSERT INTO owner_change(username, actor, actor_lower, ts, ts_epoch) VALUES (?,?,?,?,?)",
            (uname, actor, actor_lower, now(), datetime.now(timezone.utc).timestamp()),
        )
        conn.commit()
        return int(cur.lastrowid)


def release_owner_change(claim_id: int | None) -> None:
    """Give the quota back when the write that consumed it failed."""
    if not claim_id:
        return
    with connect() as conn:
        conn.execute("DELETE FROM owner_change WHERE id = ?", (claim_id,))


def prune_owner_changes(days: int = 30) -> int:
    from datetime import datetime, timezone

    cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
    with connect() as conn:
        cur = conn.execute("DELETE FROM owner_change WHERE ts_epoch < ?", (cutoff,))
        return cur.rowcount


def owner_change_count(username: str, seconds: int, actor: str = "") -> int:
    from datetime import datetime, timezone

    cutoff = datetime.now(timezone.utc).timestamp() - seconds
    with connect() as conn:
        if actor:
            row = conn.execute(
                "SELECT COUNT(*) FROM owner_change WHERE username = ? AND actor_lower = ? AND ts_epoch >= ?",
                (str(username or "").strip().lower(), actor.lower(), cutoff),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) FROM owner_change WHERE username = ? AND ts_epoch >= ?",
                (str(username or "").strip().lower(), cutoff),
            ).fetchone()
    return row[0]


def owner_change_actor_count(actor: str, seconds: int) -> int:
    from datetime import datetime, timezone

    cutoff = datetime.now(timezone.utc).timestamp() - seconds
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM owner_change WHERE actor_lower = ? AND ts_epoch >= ?",
            (actor.lower(), cutoff),
        ).fetchone()
    return row[0]


def recent_audit_contains(actor: str, action: str, needle: str, seconds: int) -> int:
    """Count audit rows whose detail mentions needle (actor empty = any operator)."""
    from datetime import datetime, timezone

    cutoff = datetime.now(timezone.utc).timestamp() - seconds
    with connect() as conn:
        if actor:
            rows = conn.execute(
                "SELECT ts, detail FROM audit WHERE lower(actor) = lower(?) AND action = ? "
                "ORDER BY ts DESC LIMIT 500",
                (actor, action),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT ts, detail FROM audit WHERE action = ? ORDER BY ts DESC LIMIT 500",
                (action,),
            ).fetchall()
    return sum(1 for row in rows
               if needle in str(row["detail"] or "") and _iso_epoch(row["ts"]) >= cutoff)


def recent_audit_count(actor: str, action: str, seconds: int) -> int:
    from datetime import datetime, timezone

    cutoff = datetime.now(timezone.utc).timestamp() - seconds
    with connect() as conn:
        rows = conn.execute(
            "SELECT ts FROM audit WHERE lower(actor) = lower(?) AND action = ? "
            "ORDER BY ts DESC LIMIT 500",
            (actor, action),
        ).fetchall()
    return sum(1 for row in rows if _iso_epoch(row["ts"]) >= cutoff)


def due_access_requests() -> list[dict]:
    from datetime import datetime, timezone

    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM access_request WHERE state = 'approved' AND expires_at <> ''"
        ).fetchall()
    due = []
    now_ts = datetime.now(timezone.utc).timestamp()
    for row in rows:
        item = dict(row)
        try:
            moment = datetime.fromisoformat(str(item["expires_at"]).replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            if moment.timestamp() <= now_ts:
                due.append(item)
        except ValueError:
            continue
    return due


def delete_repo_requests(repo: str) -> int:
    """When a repository is purged, its permission requests are meaningless."""
    with connect() as conn:
        cur = conn.execute("DELETE FROM access_request WHERE repo = ?", (repo,))
        conn.execute("DELETE FROM notice WHERE link = ?", ("#/requests",))
    return cur.rowcount


NOTICE_CATEGORIES = ("security", "access", "account", "system")
DEFAULT_NOTIFY_PREFS = {"security": True, "access": True, "account": True, "system": True}


def notice_category(kind: str) -> str:
    key = str(kind or "").lower()
    if key.startswith(("alert", "security", "login", "watchdog", "audit")):
        return "security"
    if key.startswith(("request", "handover", "access")):
        return "access"
    if key.startswith("account"):
        return "account"
    return "system"


def get_notify_prefs(username: str) -> dict:
    prefs = dict(DEFAULT_NOTIFY_PREFS)
    try:
        raw = get_meta("notify_prefs:" + str(username or "").lower(), "") or ""
        if raw:
            saved = json.loads(raw)
            if isinstance(saved, dict):
                for key in NOTICE_CATEGORIES:
                    if key in saved:
                        prefs[key] = bool(saved[key])
    except Exception:
        pass
    prefs["security"] = True  # 安全类通知不允许关闭
    return prefs


def set_notify_prefs(username: str, prefs: dict) -> dict:
    current = get_notify_prefs(username)
    for key in NOTICE_CATEGORIES:
        if key == "security":
            continue
        if key in prefs:
            current[key] = bool(prefs[key])
    current["security"] = True
    set_meta("notify_prefs:" + str(username or "").lower(),
             json.dumps(current, ensure_ascii=False))
    return current


def add_notice(username: str, kind: str, title: str, body: str = "", link: str = "") -> None:
    category = notice_category(kind)
    if category != "security":
        try:
            if not get_notify_prefs(username).get(category, True):
                return
        except Exception:
            pass
    with connect() as conn:
        conn.execute(
            "INSERT INTO notice(id, username, ts, kind, title, body, link) VALUES (?,?,?,?,?,?,?)",
            (uuid.uuid4().hex[:16], username, now(), kind, title[:200], body[:1000], link[:300]),
        )


def list_notices(username: str, state: str = "all", limit: int = 100,
                 offset: int = 0) -> list[dict]:
    clause = "lower(username) = lower(?)"
    params: list = [username]
    if state == "unread":
        clause += " AND read_at = ''"
    elif state == "read":
        clause += " AND read_at <> ''"
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM notice WHERE " + clause + " ORDER BY ts DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
    return [dict(r) for r in rows]


def has_recent_notice(username: str, kind: str, title: str,
                      minutes: int = 30, body_contains: str = "") -> bool:
    """Suppress repeated alerts for the same incident within a cooldown."""
    from datetime import timedelta

    cutoff = (datetime.now(timezone.utc).astimezone()
              - timedelta(minutes=minutes)).isoformat(timespec="seconds")
    clause = ("lower(username) = lower(?) AND kind = ? AND title = ? AND ts >= ?")
    params: list = [username, kind, title, cutoff]
    if body_contains:
        clause += " AND instr(body, ?) > 0"
        params.append(body_contains)
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM notice WHERE " + clause + " LIMIT 1", params).fetchone()
    return row is not None


def notice_counts(username: str) -> dict:
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN read_at = '' THEN 1 ELSE 0 END) AS unread "
            "FROM notice WHERE lower(username) = lower(?)", (username,)).fetchone()
    return {"total": int(row["total"] or 0), "unread": int(row["unread"] or 0)}


def count_notices(username: str, state: str = "all") -> int:
    clause = "lower(username) = lower(?)"
    params: list = [username]
    if state == "unread":
        clause += " AND read_at = ''"
    elif state == "read":
        clause += " AND read_at <> ''"
    with connect() as conn:
        row = conn.execute("SELECT COUNT(*) AS c FROM notice WHERE " + clause, params).fetchone()
    return int(row["c"] or 0)


def clear_read_notices(username: str) -> int:
    with connect() as conn:
        cur = conn.execute(
            "DELETE FROM notice WHERE lower(username) = lower(?) AND read_at <> ''",
            (username,))
        return cur.rowcount


def delete_notice(username: str, notice_id: str) -> bool:
    with connect() as conn:
        cur = conn.execute(
            "DELETE FROM notice WHERE id = ? AND lower(username) = lower(?)",
            (notice_id, username))
        return cur.rowcount > 0


def unread_notice_count(username: str) -> int:
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM notice WHERE lower(username) = lower(?) AND read_at = ''",
            (username,),
        ).fetchone()
    return row["c"]


def mark_notices(username: str, ids: list[str], unread: bool = False) -> int:
    """批量标记已读/未读；只允许操作自己的通知。"""
    clean = [str(item) for item in (ids or []) if str(item).strip()][:200]
    if not clean:
        return 0
    marks = ", ".join("?" for _ in clean)
    stamp = "" if unread else now()
    with connect() as conn:
        cur = conn.execute(
            "UPDATE notice SET read_at = ? WHERE lower(username) = lower(?) "
            "AND id IN (" + marks + ")", (stamp, username, *clean))
    return cur.rowcount


def mark_notice_read(username: str, notice_id: str = "") -> int:
    with connect() as conn:
        if notice_id:
            cur = conn.execute(
                "UPDATE notice SET read_at = ? WHERE id = ? AND lower(username) = lower(?) AND read_at = ''",
                (now(), notice_id, username),
            )
        else:
            cur = conn.execute(
                "UPDATE notice SET read_at = ? WHERE lower(username) = lower(?) AND read_at = ''",
                (now(), username),
            )
        return cur.rowcount


def add_authz_version(repo: str, authz: str, actor: str = "", note: str = "") -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO authz_history(repo, authz, actor, note, created_at) VALUES (?,?,?,?,?)",
            (repo, authz or "", actor, note, now()),
        )
        # keep the history bounded per repository
        conn.execute(
            "DELETE FROM authz_history WHERE repo = ? AND id NOT IN "
            "(SELECT id FROM authz_history WHERE repo = ? ORDER BY id DESC LIMIT 50)",
            (repo, repo),
        )


def list_authz_versions(repo: str, limit: int = 20) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, repo, actor, note, created_at FROM authz_history "
            "WHERE repo = ? ORDER BY id DESC LIMIT ?",
            (repo, max(1, min(limit, 50))),
        ).fetchall()
    return [dict(r) for r in rows]


def get_authz_version(version_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM authz_history WHERE id = ?", (version_id,)).fetchone()
    return dict(row) if row else None


def set_derived_groups(name: str, groups: list[str]) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO repo_group_derived(name, groups, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET groups = excluded.groups, updated_at = excluded.updated_at",
            (name, ",".join(sorted(groups)), now()),
        )


def derived_group_map() -> dict[str, list[str]]:
    with connect() as conn:
        rows = conn.execute("SELECT name, groups FROM repo_group_derived").fetchall()
    return {row["name"]: [g for g in (row["groups"] or "").split(",") if g] for row in rows}


def repo_group_map() -> dict[str, str]:
    with connect() as conn:
        rows = conn.execute("SELECT name, group_name FROM repo_groups").fetchall()
    return {row["name"]: row["group_name"] for row in rows}


def set_repo_group(name: str, group_name: str) -> None:
    with connect() as conn:
        conn.execute(
            """INSERT INTO repo_groups(name, group_name, source, updated_at) VALUES (?,?,?,?)
               ON CONFLICT(name) DO UPDATE SET group_name=excluded.group_name, updated_at=excluded.updated_at""",
            (name, group_name, "explicit", now()),
        )


def get_role(username: str) -> str:
    with connect() as conn:
        row = conn.execute("SELECT role FROM admins WHERE username = ? COLLATE NOCASE", (username,)).fetchone()
    return row["role"] if row else ""


def list_admins() -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM admins ORDER BY role, username").fetchall()
    result = []
    for row in rows:
        item = dict(row)
        try:
            item["groups"] = json.loads(item.get("groups") or "[]")
        except (ValueError, TypeError):
            item["groups"] = []
        result.append(item)
    return result


def set_admin(username: str, role: str, note: str = "", actor: str = "system",
              groups: list[str] | None = None) -> None:
    if role not in config.ROLES:
        raise ValueError("非法角色")
    with connect() as conn:
        conn.execute(
            "INSERT INTO admins(username, role, note, created_at, created_by, groups) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(username) DO UPDATE SET role=excluded.role, note=excluded.note, "
            "groups=COALESCE(excluded.groups, admins.groups)",
            (username, role, note, now(), actor,
             json.dumps(sorted(set(groups or []))) if groups is not None else None),
        )


def remove_admin(username: str) -> bool:
    with connect() as conn:
        cur = conn.execute("DELETE FROM admins WHERE username = ? COLLATE NOCASE", (username,))
    return cur.rowcount > 0


# ------------------------------------------------------------------- audit --
_AUDIT_LOCK = threading.Lock()


def _audit_row_hash(ts: str, actor: str, action: str, target: str, detail: str,
                    result: str, prev_hash: str) -> str:
    import hashlib

    canonical = "|".join([ts, actor, action, target, detail, result, prev_hash])
    return hashlib.sha256(canonical.encode("utf-8", "replace")).hexdigest()


def audit(actor: str, action: str, target: str = "", detail: str = "", result: str = "ok") -> None:
    stamp = now()
    detail = detail[:2000]
    with _AUDIT_LOCK:
        with connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT chain_hash FROM audit ORDER BY id DESC LIMIT 1").fetchone()
            prev = str(row["chain_hash"] or "") if row else ""
            chain = _audit_row_hash(stamp, actor, action, target, detail, result, prev)
            conn.execute(
                "INSERT INTO audit(ts, actor, action, target, detail, result, prev_hash, chain_hash) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (stamp, actor, action, target, detail, result, prev, chain),
            )
            conn.commit()


def verify_audit_chain() -> dict:
    """Recompute the hash chain from its migration start; report first broken row."""
    try:
        start = int(get_meta("audit_chain_start_id", "1") or 1)
    except ValueError:
        start = 1
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, ts, actor, action, target, detail, result, prev_hash, chain_hash "
            "FROM audit WHERE id >= ? ORDER BY id", (start,)).fetchall()
    prev = ""
    for row in rows:
        expected = _audit_row_hash(row["ts"], row["actor"], row["action"],
                                   row["target"] or "", row["detail"] or "",
                                   row["result"] or "ok", prev)
        if str(row["prev_hash"] or "") != prev or str(row["chain_hash"] or "") != expected:
            return {"ok": False, "total": len(rows), "legacy_before": start - 1,
                    "broken_at": row["id"], "checked": rows.index(row) + 1}
        prev = expected
    return {"ok": True, "total": len(rows), "legacy_before": start - 1,
            "last_hash": prev[:16] if prev else ""}


def list_audit(limit: int = 200) -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


PERMISSION_TIMELINE_ACTIONS = (
    "request-apply", "request-approve", "request-reject", "request-revoke",
    "request-transfer", "request-renew", "request-batch-approve", "request-batch-reject",
    "handover-apply", "handover-inherit", "handover-rollback",
    "account-attr", "account-owner-changed", "group", "group-repair",
    "access-review", "access-retention",
)


def query_permission_timeline(user: str, limit: int = 20, offset: int = 0) -> tuple[list[dict], int]:
    """与某账户权限相关的时间线（只读）。"""
    user = str(user or "").strip()
    if not user:
        return [], 0
    like = f"%{user}%"
    actions = list(PERMISSION_TIMELINE_ACTIONS)
    marks = ",".join("?" * len(actions))
    where = ("(actor = ? COLLATE NOCASE OR target LIKE ? OR detail LIKE ?)"
             f" AND action IN ({marks})")
    params: list = [user, like, like] + actions
    limit = max(1, min(int(limit or 20), 50))
    offset = max(0, int(offset or 0))
    with connect() as conn:
        total = conn.execute(f"SELECT COUNT(*) AS c FROM audit WHERE {where}",
                             params).fetchone()["c"]
        rows = conn.execute(
            f"SELECT id, ts, actor, action, target, detail, result FROM audit WHERE {where} "
            "ORDER BY id DESC LIMIT ? OFFSET ?", params + [limit, offset]).fetchall()
    return [dict(row) for row in rows], total


def query_audit(
    limit: int = 100,
    offset: int = 0,
    actor: str = "",
    action: str = "",
    result: str = "",
    date_from: str = "",
    date_to: str = "",
    text: str = "",
    owner_only: str = "",
    exclude_action: str = "",
) -> tuple[list[dict], int]:
    where, params = [], []
    if actor:
        where.append("actor = ? COLLATE NOCASE")
        params.append(actor)
    if action:
        where.append("action = ?")
        params.append(action)
    if exclude_action:
        # /audit 默认能看到全部；勾选“隐藏系统扫描”时排除 login-scan 这类每 30s 的噪音
        where.append("action <> ?")
        params.append(exclude_action)
    if result:
        where.append("result = ?")
        params.append(result)
    if owner_only:
        where.append("lower(actor) = lower(?)")
        params.append(owner_only)
    if date_from:
        where.append("ts >= ?")
        params.append(date_from)
    if date_to:
        where.append("ts <= ?")
        params.append(date_to + "T23:59:59+08:00")
    if text:
        where.append("(target LIKE ? OR detail LIKE ? OR actor LIKE ? OR action LIKE ?)")
        like = f"%{text}%"
        params += [like, like, like, like]
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    with connect() as conn:
        total = conn.execute(f"SELECT COUNT(*) AS c FROM audit{clause}", params).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM audit{clause} ORDER BY id DESC LIMIT ? OFFSET ?", params + [limit, offset]
        ).fetchall()
    return [dict(r) for r in rows], total


def audit_actions() -> list[str]:
    with connect() as conn:
        rows = conn.execute("SELECT DISTINCT action FROM audit ORDER BY action").fetchall()
    return [r["action"] for r in rows]


# --------------------------------------------------------------- repo meta --
def get_repo_meta() -> dict[str, dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM repo_meta").fetchall()
    return {r["name"]: dict(r) for r in rows}


def set_repo_meta(name: str, description: str, actor: str = "") -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO repo_meta(name, description, updated_at, updated_by) VALUES (?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET description=excluded.description, updated_at=excluded.updated_at, updated_by=excluded.updated_by",
            (name, description, now(), actor),
        )


def set_repo_info(name: str, actor: str = "", owner: str | None = None,
                  project: str | None = None) -> None:
    with connect() as conn:
        row = conn.execute("SELECT 1 FROM repo_meta WHERE name = ?", (name,)).fetchone()
        if not row:
            conn.execute("INSERT INTO repo_meta(name, description, updated_at, updated_by) VALUES (?,?,?,?)",
                         (name, "", now(), actor))
        if owner is not None:
            conn.execute("UPDATE repo_meta SET owner = ?, updated_at = ?, updated_by = ? WHERE name = ?",
                         (owner, now(), actor, name))
        if project is not None:
            conn.execute("UPDATE repo_meta SET project = ?, updated_at = ?, updated_by = ? WHERE name = ?",
                         (project, now(), actor, name))


def set_repo_state(name: str, state: str, reason: str, actor: str,
                   frozen_authz: str | None = None) -> None:
    with connect() as conn:
        row = conn.execute("SELECT 1 FROM repo_meta WHERE name = ?", (name,)).fetchone()
        if not row:
            conn.execute("INSERT INTO repo_meta(name, description, updated_at, updated_by) VALUES (?,?,?,?)",
                         (name, "", now(), actor))
        conn.execute(
            "UPDATE repo_meta SET state = ?, state_reason = ?, state_at = ?, state_by = ?, "
            "frozen_authz = COALESCE(?, frozen_authz), updated_at = ?, updated_by = ? WHERE name = ?",
            (state, reason, now(), actor, frozen_authz, now(), actor, name),
        )


def get_repo_state(name: str) -> dict:
    info = get_repo_meta().get(name) or {}
    return {"state": info.get("state") or "active",
            "reason": info.get("state_reason") or "",
            "at": info.get("state_at") or "",
            "by": info.get("state_by") or "",
            "frozen_authz": info.get("frozen_authz") or "",
            "owner": info.get("owner") or "",
            "project": info.get("project") or ""}


def drop_repo_meta(name: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM repo_meta WHERE name = ?", (name,))


# ----------------------------------------------------------------- backups --
def create_backup_policy(record: dict) -> dict:
    with connect() as conn:
        conn.execute(
            """INSERT INTO backup_policies
               (id, name, policy_scope, schedule, kinds, keep_count, keep_days, target_dir,
                drill_enabled, enabled, created_at, created_by)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (record["id"], record["name"], json.dumps(record.get("scope") or {}, ensure_ascii=False),
             record.get("schedule", "daily 02:00"), ",".join(record.get("kinds") or ["hotcopy"]),
             int(record.get("keep_count") or 10), int(record.get("keep_days") or 30),
             record.get("target_dir", ""), 1 if record.get("drill_enabled") else 0,
             1 if record.get("enabled", True) else 0, now(), record.get("created_by", "")),
        )
    return get_backup_policy(record["id"]) or {}


def get_backup_policy(policy_id: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM backup_policies WHERE id = ?", (policy_id,)).fetchone()
    return _backup_policy_row(row) if row else None


def _backup_policy_row(row) -> dict:
    item = dict(row)
    try:
        item["scope"] = json.loads(item.get("policy_scope") or "{}")
    except Exception:
        item["scope"] = {}
    item["kinds"] = [kind for kind in str(item.get("kinds") or "").split(",") if kind]
    item["enabled"] = bool(item.get("enabled"))
    item["drill_enabled"] = bool(item.get("drill_enabled"))
    return item


def list_backup_policies() -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM backup_policies ORDER BY created_at").fetchall()
    return [_backup_policy_row(row) for row in rows]


def update_backup_policy(policy_id: str, **fields) -> None:
    if not fields:
        return
    if "scope" in fields:
        fields["policy_scope"] = json.dumps(fields.pop("scope") or {}, ensure_ascii=False)
    if "kinds" in fields:
        fields["kinds"] = ",".join(fields.pop("kinds") or [])
    if "enabled" in fields:
        fields["enabled"] = 1 if fields["enabled"] else 0
    if "drill_enabled" in fields:
        fields["drill_enabled"] = 1 if fields["drill_enabled"] else 0
    assignments = ", ".join(f"{key} = ?" for key in fields)
    with connect() as conn:
        conn.execute(f"UPDATE backup_policies SET {assignments} WHERE id = ?",
                     list(fields.values()) + [policy_id])


def delete_backup_policy(policy_id: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM backup_policies WHERE id = ?", (policy_id,))


def add_access_events(events: list[dict]) -> int:
    if not events:
        return 0
    with connect() as conn:
        conn.executemany(
            "INSERT INTO svn_access(ts, ts_epoch, username, ip, action, method, repo, path, "
            "uri, status, bytes, source, parsed) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(item["ts"], item["ts_epoch"], item.get("username", ""), item.get("ip", ""),
              item.get("action", ""), item.get("method", ""), item.get("repo", ""),
              item.get("path", "/"), item.get("uri", ""), int(item.get("status") or 0),
              int(item.get("bytes") or 0), item.get("source", "new"),
              int(item.get("parsed", 1))) for item in events],
        )
    return len(events)


def _access_legacy_where(legacy: str = "hide") -> str:
    """旧审计数据（历史缺陷解析结果）默认隐藏；管理员可切 only 查看原样。"""
    mode = str(legacy or "hide").lower()
    if mode in ("all", "include"):
        return ""
    if mode == "only":
        return "COALESCE(source, '') = 'legacy'"
    return "COALESCE(source, 'new') <> 'legacy'"


def access_legacy_count() -> int:
    with connect() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM svn_access"
                           " WHERE COALESCE(source, '') = 'legacy'").fetchone()
    return int((row or {"n": 0})["n"] or 0)


def list_access_events(user: str = "", repo: str = "", path: str = "", action: str = "",
                       ip: str = "", since_epoch: float = 0, until_epoch: float = 0,
                       allowed: set[str] | None = None, page: int = 1, size: int = 50,
                       legacy: str = "hide") -> dict:
    where, params = [], []
    legacy_where = _access_legacy_where(legacy)
    if legacy_where:
        where.append(legacy_where)
    if user:
        where.append("lower(username) = lower(?)")
        params.append(user)
    if repo:
        where.append("lower(repo) = lower(?)")
        params.append(repo)
    if path:
        where.append("path LIKE ?")
        params.append(f"%{path}%")
    if action:
        # SVN-ACTION 是 "update /路径 rN" 形式；按动词前缀匹配，也兼容精确值/“-”
        where.append("(action = ? OR action LIKE ?)")
        params += [action, action + " %"]
    if ip:
        where.append("ip = ?")
        params.append(ip)
    if since_epoch:
        where.append("ts_epoch >= ?")
        params.append(since_epoch)
    if until_epoch:
        where.append("ts_epoch <= ?")
        params.append(until_epoch)
    if allowed is not None:
        if not allowed:
            return {"items": [], "total": 0, "page": page, "size": size, "pages": 0}
        names = sorted(allowed)
        chunks = [names[i:i + 400] for i in range(0, len(names), 400)]
        clause = " OR ".join("repo IN (%s)" % ",".join("?" * len(c)) for c in chunks)
        where.append(f"({clause})")
        params += [name for chunk in chunks for name in chunk]
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    with connect() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM svn_access{clause}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT * FROM svn_access{clause} ORDER BY ts_epoch DESC, id DESC LIMIT ? OFFSET ?",
            params + [size, (page - 1) * size],
        ).fetchall()
    return {"items": [dict(row) for row in rows], "total": total, "page": page,
            "size": size, "pages": max(1, (total + size - 1) // size)}


def access_summary(since_epoch: float, allowed: set[str] | None = None,
                   legacy: str = "hide") -> dict:
    where = ["ts_epoch >= ?"]
    params: list = [since_epoch]
    legacy_where = _access_legacy_where(legacy)
    if legacy_where:
        where.append(legacy_where)
    if allowed is not None:
        if not allowed:
            return {"total": 0, "users": [], "repos": [], "actions": []}
        names = sorted(allowed)
        chunks = [names[i:i + 400] for i in range(0, len(names), 400)]
        clause = " OR ".join("repo IN (%s)" % ",".join("?" * len(c)) for c in chunks)
        where.append(f"({clause})")
        params += [name for chunk in chunks for name in chunk]
    clause = " WHERE " + " AND ".join(where)
    with connect() as conn:
        total = conn.execute(f"SELECT COUNT(*) FROM svn_access{clause}", params).fetchone()[0]
        users = conn.execute(
            f"SELECT username, COUNT(*) AS count FROM svn_access{clause} "
            "GROUP BY lower(username) ORDER BY count DESC LIMIT 10", params).fetchall()
        repos = conn.execute(
            f"SELECT repo, COUNT(*) AS count FROM svn_access{clause} "
            "GROUP BY lower(repo) ORDER BY count DESC LIMIT 10", params).fetchall()
        actions = conn.execute(
            f"SELECT action, COUNT(*) AS count FROM svn_access{clause} "
            "GROUP BY action ORDER BY count DESC LIMIT 10", params).fetchall()
    return {"total": total, "users": [dict(row) for row in users],
            "repos": [dict(row) for row in repos],
            "actions": [dict(row) for row in actions]}


def access_user_trace(username: str, days: int = 180) -> dict:
    from datetime import datetime, timezone

    cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
    with connect() as conn:
        rows = conn.execute(
            "SELECT repo, path, action, ip, ts, ts_epoch, bytes FROM svn_access "
            "WHERE lower(username) = lower(?) AND ts_epoch >= ?"
            " AND COALESCE(source, 'new') <> 'legacy' ORDER BY ts_epoch",
            (username, cutoff),
        ).fetchall()
    repos: dict[str, dict] = {}
    for row in rows:
        entry = repos.setdefault(row["repo"], {"repo": row["repo"], "count": 0,
                                               "actions": set(), "ips": set(),
                                               "first": row["ts"], "last": row["ts"],
                                               "bytes": 0, "paths": set()})
        entry["count"] += 1
        entry["actions"].add(row["action"] or "-")
        entry["ips"].add(row["ip"] or "-")
        entry["first"] = min(entry["first"], row["ts"])
        entry["last"] = max(entry["last"], row["ts"])
        entry["bytes"] += int(row["bytes"] or 0)
        entry["paths"].add(row["path"] or "/")
    result = []
    for entry in repos.values():
        entry["actions"] = sorted(entry["actions"])
        entry["ips"] = sorted(entry["ips"])
        entry["paths"] = sorted(entry["paths"])[:40]
        result.append(entry)
    result.sort(key=lambda item: item["count"], reverse=True)
    return {"user": username, "days": days, "events": len(rows), "repos": result}


def svn_access_last_used() -> dict:
    with connect() as conn:
        rows = conn.execute(
            "SELECT repo, path, username, MAX(ts) AS last_ts FROM svn_access "
            "WHERE username <> '' GROUP BY repo, path, username").fetchall()
    return {(row["repo"], row["path"], row["username"]): row["last_ts"] for row in rows}


def recent_svn_failures(minutes: int = 10) -> list[dict]:
    import time as _time

    cutoff = _time.time() - minutes * 60
    with connect() as conn:
        rows = conn.execute(
            "SELECT username, ip, method, COUNT(*) AS failures, MAX(ts) AS last_ts, MAX(ts_epoch) AS last_epoch "
            "FROM svn_access WHERE status = 401 AND ts_epoch >= ?"
            " AND COALESCE(source, 'new') <> 'legacy' "
            "GROUP BY username, ip, method ORDER BY failures DESC", (cutoff,)).fetchall()
    return [dict(row) for row in rows]


def recent_login_failed(minutes: int = 10) -> list[dict]:
    from datetime import datetime, timedelta, timezone

    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    with connect() as conn:
        rows = conn.execute(
            "SELECT actor, target AS ip, ts FROM audit WHERE action = 'login-failed' AND ts >= ? "
            "ORDER BY id DESC", (cutoff,)).fetchall()
    return [dict(row) for row in rows]


def prune_access_events(days: int = 180) -> int:
    from datetime import datetime, timezone

    cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
    with connect() as conn:
        cur = conn.execute("DELETE FROM svn_access WHERE ts_epoch < ?", (cutoff,))
        return cur.rowcount


def replace_file_index(repo: str, rows: list[dict], youngest_rev: int,
                        error: str = "") -> int:
    """单仓索引整体重建（幂等）：删旧行 + 批量插入 + 更新 meta。

    全量重建而非差量补丁：单仓文件数不大，重建最可靠，避免索引与仓库不一致。
    """
    with connect() as conn:
        conn.execute("DELETE FROM file_index WHERE repo = ?", (repo,))
        if rows:
            conn.executemany(
                "INSERT OR REPLACE INTO file_index(repo, path, name, kind, size, revision)"
                " VALUES (?,?,?,?,?,?)",
                [(row.get("repo", repo), row["path"], row["name"], row.get("kind", "file"),
                  int(row.get("size") or 0), int(row.get("revision") or youngest_rev))
                 for row in rows],
            )
        conn.execute(
            "INSERT INTO file_index_meta(repo, youngest_rev, indexed_at, row_count, error)"
            " VALUES (?,?,?,?,?) ON CONFLICT(repo) DO UPDATE SET"
            " youngest_rev = excluded.youngest_rev, indexed_at = excluded.indexed_at,"
            " row_count = excluded.row_count, error = excluded.error",
            (repo, int(youngest_rev), now(), len(rows), error),
        )
    return len(rows)


def file_index_meta() -> dict[str, dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM file_index_meta").fetchall()
    return {row["repo"]: dict(row) for row in rows}


def file_index_stats() -> dict:
    with connect() as conn:
        row = conn.execute("SELECT COUNT(*) AS n, COUNT(DISTINCT repo) AS repos"
                           " FROM file_index").fetchone()
        meta = conn.execute("SELECT COUNT(*) AS indexed,"
                            " SUM(row_count) AS rows, MAX(indexed_at) AS last_at"
                            " FROM file_index_meta WHERE error = ''").fetchone()
        errors = conn.execute("SELECT COUNT(*) AS n FROM file_index_meta"
                              " WHERE error <> ''").fetchone()
    return {"rows": int((row or {"n": 0})["n"] or 0),
            "repos": int((row or {"repos": 0})["repos"] or 0),
            "indexed_repos": int((meta or {"indexed": 0})["indexed"] or 0),
            "meta_rows": int((meta or {"rows": 0})["rows"] or 0),
            "last_indexed_at": (meta or {"last_at": ""})["last_at"] or "",
            "error_repos": int((errors or {"n": 0})["n"] or 0)}


def _like_escape(text: str) -> str:
    return (str(text or "").replace("\\", "\\\\")
            .replace("%", "\\%").replace("_", "\\_"))


def search_file_index(q: str, ext: str = "", repo_pattern: str = "",
                      allowed: set[str] | None = None, page: int = 1,
                      size: int = 50, fetch_limit: int = 2000) -> dict:
    """文件名/路径子串搜索；返回原始命中数与分页行（权限过滤由调用方做）。

    排序：文件名前缀 > 文件名包含 > 仅路径包含，再按仓库名/路径。
    """
    needle = str(q or "").strip()
    if not needle:
        return {"items": [], "raw_total": 0, "page": page, "size": size}
    escaped = _like_escape(needle)
    like = "%" + escaped + "%"
    prefix = escaped + "%"
    where = ["(name LIKE ? ESCAPE '\\' OR path LIKE ? ESCAPE '\\')"]
    params: list = [like, like]
    ext_clean = str(ext or "").strip().lstrip(".").lstrip("*")
    if ext_clean:
        ext_pattern = "%." + _like_escape(ext_clean)
        where.append("(name LIKE ? ESCAPE '\\' OR path LIKE ? ESCAPE '\\')")
        params += [ext_pattern, ext_pattern]
    repo_clean = str(repo_pattern or "").strip()
    if repo_clean:
        repo_like = _like_escape(repo_clean).replace("*", "%")
        where.append("repo LIKE ? ESCAPE '\\'")
        params.append(repo_like)
    if allowed is not None:
        if not allowed:
            return {"items": [], "raw_total": 0, "page": page, "size": size}
        names = sorted(allowed)
        chunks = [names[i:i + 400] for i in range(0, len(names), 400)]
        clause = " OR ".join("repo IN (%s)" % ",".join("?" * len(chunk)) for chunk in chunks)
        where.append("(" + clause + ")")
        params += [name for chunk in chunks for name in chunk]
    clause = " WHERE " + " AND ".join(where)
    order = (" ORDER BY CASE WHEN name LIKE ? ESCAPE '\\' THEN 0"
             " ELSE 1 END,"
             " CASE WHEN name LIKE ? ESCAPE '\\' THEN 0 ELSE 1 END, repo, path")
    with connect() as conn:
        raw_total = conn.execute(f"SELECT COUNT(*) FROM file_index{clause}",
                                 params).fetchone()[0]
        rows = conn.execute(
            f"SELECT repo, path, name, kind, size, revision FROM file_index{clause}"
            + order + " LIMIT ? OFFSET ?",
            params + [prefix, like, max(1, int(fetch_limit)),
                      (max(1, int(page)) - 1) * int(size)],
        ).fetchall()
    return {"items": [dict(row) for row in rows], "raw_total": int(raw_total or 0),
            "page": page, "size": size}


def set_file_index_error(repo: str, error: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO file_index_meta(repo, youngest_rev, indexed_at, row_count, error)"
            " VALUES (?,0,?,0,?) ON CONFLICT(repo) DO UPDATE SET error = excluded.error,"
            " indexed_at = excluded.indexed_at", (repo, now(), str(error)[:300]))


# ------------------------------------------------------------ repo tags --
def repo_tags_rows() -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM repo_tags").fetchall()
    return [dict(row) for row in rows]


def upsert_repo_tag(repo: str, tag: str, category: str, source: str = "auto",
                    status: str = "pending", locked: int = 0, confidence: float = 0.0,
                    explain: str = "") -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO repo_tags(repo, tag, category, source, status, locked,"
            " confidence, explain, updated_at) VALUES (?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(repo, tag, category) DO UPDATE SET"
            " source=excluded.source, status=excluded.status, locked=excluded.locked,"
            " confidence=excluded.confidence, explain=excluded.explain,"
            " updated_at=excluded.updated_at",
            (repo, tag, category, source, status, int(locked), float(confidence),
             str(explain or "")[:300], now()),
        )


def delete_pending_auto(repo: str, category: str) -> None:
    """重算前清掉该仓该类别的待确认自动标签（保留人工/锁定/墓碑）。"""
    with connect() as conn:
        conn.execute("DELETE FROM repo_tags WHERE repo=? AND category=?"
                     " AND source='auto' AND status='pending' AND locked=0", (repo, category))


def set_repo_tag_fields(repo: str, tag: str, category: str, **fields) -> int:
    allowed = {"source", "status", "locked", "confidence", "explain"}
    sets = []
    params = []
    for key, value in fields.items():
        if key not in allowed:
            continue
        sets.append(f"{key}=?")
        params.append(int(value) if key == "locked" else value)
    if not sets:
        return 0
    with connect() as conn:
        cursor = conn.execute(
            f"UPDATE repo_tags SET {', '.join(sets)}, updated_at=? WHERE repo=? AND tag=? AND category=?",
            params + [now(), repo, tag, category])
    return cursor.rowcount


def remove_repo_tag(repo: str, tag: str, category: str) -> int:
    with connect() as conn:
        cursor = conn.execute("DELETE FROM repo_tags WHERE repo=? AND tag=? AND category=?",
                              (repo, tag, category))
    return cursor.rowcount


def commit_quality_counts(repo: str, since_iso: str) -> tuple[int, int]:
    """近 N 天该仓已判定条数与 low 条数（质量档推断用）。"""
    try:
        with connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n, SUM(CASE WHEN verdict='low' THEN 1 ELSE 0 END) AS low"
                " FROM commit_quality WHERE repo=? AND judged_at>=?",
                (repo, since_iso)).fetchone()
    except Exception:
        return 0, 0
    return int((row or {"n": 0})["n"] or 0), int((row or {"low": 0})["low"] or 0)


def repo_stats_all() -> dict[str, dict]:
    with connect() as conn:
        rows = conn.execute("SELECT name, revision, last_changed FROM repo_stats").fetchall()
    return {row["name"]: dict(row) for row in rows}


def file_index_files(repo: str, files_only: bool = False) -> list[str]:
    sql = "SELECT path FROM file_index WHERE repo = ?"
    if files_only:
        sql += " AND kind = 'file'"
    sql += " ORDER BY path"
    with connect() as conn:
        rows = conn.execute(sql, (repo,)).fetchall()
    return [row["path"] for row in rows]


def quality_counts_since(since_iso: str) -> dict[str, tuple[int, int]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT repo, COUNT(*) AS n,"
            " SUM(CASE WHEN verdict='low' THEN 1 ELSE 0 END) AS low"
            " FROM commit_quality WHERE judged_at >= ? GROUP BY repo",
            (since_iso,)).fetchall()
    return {row["repo"]: (int(row["n"] or 0), int(row["low"] or 0)) for row in rows}


# ------------------------------------------------------ quality weekly --
def quality_rows_between(start_iso: str, end_iso: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT q.repo, q.revision, q.verdict, q.judged_at, q.reasons,"
            " COALESCE(c.author, '') AS author"
            " FROM commit_quality q LEFT JOIN commits c"
            " ON c.repo = q.repo AND c.revision = q.revision"
            " WHERE q.judged_at >= ? AND q.judged_at < ?",
            (start_iso, end_iso)).fetchall()
    return [dict(row) for row in rows]


def commit_issues_between(start_iso: str, end_iso: str) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, repo, revision, author, rule_id, severity, path, created_at"
            " FROM commit_issue WHERE created_at >= ? AND created_at < ?",
            (start_iso, end_iso)).fetchall()
    return [dict(row) for row in rows]


def commit_issues_for_commits(pairs: list[tuple[str, int]]) -> list[dict]:
    if not pairs:
        return []
    result: list[dict] = []
    with connect() as conn:
        for start in range(0, len(pairs), 200):
            chunk = pairs[start:start + 200]
            clause = " OR ".join("(repo = ? AND revision = ?)" for _ in chunk)
            params = [value for pair in chunk for value in pair]
            rows = conn.execute(
                "SELECT repo, revision, rule_id, severity, path FROM commit_issue"
                " WHERE " + clause, params).fetchall()
            result.extend(dict(row) for row in rows)
    return result


def upsert_quality_snapshot(week_start: str, week_end: str, totals_json: str,
                            per_author_json: str, per_rule_json: str,
                            generated_at: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO quality_weekly_snapshot(week_start, week_end, totals_json,"
            " per_author_json, per_rule_json, generated_at) VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(week_start) DO UPDATE SET week_end=excluded.week_end,"
            " totals_json=excluded.totals_json, per_author_json=excluded.per_author_json,"
            " per_rule_json=excluded.per_rule_json, generated_at=excluded.generated_at",
            (week_start, week_end, totals_json, per_author_json, per_rule_json,
             generated_at))


def quality_snapshot(week_start: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM quality_weekly_snapshot WHERE week_start = ?",
                           (week_start,)).fetchone()
    return dict(row) if row else None


# ------------------------------------------------ doc completeness --
def file_index_meta_all() -> dict[str, dict]:
    with connect() as conn:
        rows = conn.execute("SELECT repo, youngest_rev, indexed_at, row_count, error"
                            " FROM file_index_meta").fetchall()
    return {row["repo"]: dict(row) for row in rows}


def doc_completeness_rows() -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM doc_completeness").fetchall()
    return [dict(row) for row in rows]


def replace_doc_completeness(rows: list[dict]) -> None:
    """幂等重算：一条事务内清空非人工行后 UPSERT；人工「不适用」行保留。"""
    if not rows:
        return
    repos = sorted({row["repo"] for row in rows})
    timestamp = now()
    with connect() as conn:
        for repo in repos:
            conn.execute("DELETE FROM doc_completeness WHERE repo = ? AND manual = 0", (repo,))
        conn.executemany(
            "INSERT INTO doc_completeness(repo, category, status, matched_paths_json,"
            " manual, updated_at) VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(repo, category) DO UPDATE SET status=excluded.status,"
            " matched_paths_json=excluded.matched_paths_json,"
            " manual=excluded.manual, updated_at=excluded.updated_at",
            [(row["repo"], row["category"], row["status"],
              row.get("matched_paths_json") or "[]", int(row.get("manual") or 0), timestamp)
             for row in rows])


def set_doc_override(repo: str, category: str, not_applicable: bool) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO doc_completeness(repo, category, status, matched_paths_json,"
            " manual, updated_at) VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(repo, category) DO UPDATE SET status=excluded.status,"
            " manual=excluded.manual, updated_at=excluded.updated_at",
            (repo, category, "不适用" if not_applicable else "缺",
             "[]" if not_applicable else "[]", 1 if not_applicable else 0, now()))


# ------------------------------------------------ delivery readiness --
def delivery_readiness_rows() -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM delivery_readiness").fetchall()
    return [dict(row) for row in rows]


def replace_delivery_readiness(rows: list[dict]) -> None:
    if not rows:
        return
    timestamp = now()
    with connect() as conn:
        conn.executemany(
            "INSERT INTO delivery_readiness(repo, status, missing_json,"
            " hex_parsed_json, updated_at) VALUES (?,?,?,?,?)"
            " ON CONFLICT(repo) DO UPDATE SET status=excluded.status,"
            " missing_json=excluded.missing_json,"
            " hex_parsed_json=excluded.hex_parsed_json, updated_at=excluded.updated_at",
            [(row["repo"], row["status"], row.get("missing_json") or "{}",
              row.get("hex_parsed_json") or "[]", timestamp) for row in rows])


def add_drill(record: dict) -> None:
    with connect() as conn:
        conn.execute(
            """INSERT INTO backup_drills
               (id, repo, backup_id, ok, seconds, source_revision, restored_revision, files,
                error, created_at, created_by) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (record["id"], record["repo"], record.get("backup_id", ""),
             1 if record.get("ok") else 0, float(record.get("seconds") or 0),
             int(record.get("source_revision") or 0), int(record.get("restored_revision") or 0),
             int(record.get("files") or 0), record.get("error", ""), now(),
             record.get("created_by", "")),
        )


def list_drills(limit: int = 50) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM backup_drills ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(row) for row in rows]


def add_backup(record: dict, actor: str = "") -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO backups(id, repo, kind, path, size_bytes, created_at, created_by, policy_id) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (record["id"], record["repo"], record["kind"], record["path"], record.get("size_bytes", 0),
             now(), actor, record.get("policy_id", "")),
        )


def rebuild_backups_from_disk() -> int:
    """Re-create backup rows from manifest.json files after a database loss."""
    import json as _json

    restored = 0
    try:
        entries = os.listdir(config.BACKUP_DIR)
    except OSError:
        return 0
    existing = {item["id"] for item in list_backups()}
    for entry in entries:
        folder = os.path.join(config.BACKUP_DIR, entry)
        manifest_path = os.path.join(folder, "manifest.json")
        if not os.path.isfile(manifest_path):
            continue
        try:
            with open(manifest_path, "r", encoding="utf-8") as fh:
                manifest = _json.load(fh)
        except Exception:
            continue
        backup_id = manifest.get("id") or entry
        if backup_id in existing:
            continue
        add_backup(
            {
                "id": backup_id,
                "repo": manifest.get("repo", ""),
                "kind": manifest.get("kind", "hotcopy"),
                "path": folder,
                "size_bytes": vs.dir_size(folder),
            },
            "manifest",
        )
        restored += 1
    return restored


def list_backups() -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM backups ORDER BY created_at DESC").fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["size_text"] = vs.human_size(item.get("size_bytes") or 0)
        item["available"] = os.path.isdir(item["path"])
        out.append(item)
    return out


def prune_dangling(existing_repos: set[str], known_groups: set[str]) -> dict:
    """Remove console rows that reference repositories/groups which no longer exist."""
    counts: dict[str, int] = {}
    if not existing_repos:
        return counts
    names = sorted(existing_repos)
    chunks = [names[i:i + 400] for i in range(0, len(names), 400)]
    repo_placeholders = " OR ".join("name IN (%s)" % ",".join("?" * len(c)) for c in chunks)
    with connect() as conn:
        for table in ("repo_stats", "repo_meta", "repo_group_derived", "repo_groups",
                      "commits", "activity"):
            try:
                cur = conn.execute(
                    f"DELETE FROM {table} WHERE NOT ({repo_placeholders})",
                    [n for c in chunks for n in c],
                )
                counts[table] = cur.rowcount
            except sqlite3.OperationalError:
                continue
        try:
            drill_placeholders = " OR ".join(
                "repo IN (%s)" % ",".join("?" * len(c)) for c in chunks)
            cur = conn.execute(
                f"DELETE FROM backup_drills WHERE NOT ({drill_placeholders})",
                [n for c in chunks for n in c],
            )
            counts["backup_drills"] = cur.rowcount
        except sqlite3.OperationalError:
            pass
        if known_groups:
            group_list = sorted(known_groups)
            gchunks = [group_list[i:i + 400] for i in range(0, len(group_list), 400)]
            gplace = " OR ".join("group_name IN (%s)" % ",".join("?" * len(c)) for c in gchunks)
            try:
                cur = conn.execute(f"DELETE FROM repo_groups WHERE NOT ({gplace})",
                                   [g for c in gchunks for g in c])
                counts["repo_groups_missing_group"] = cur.rowcount
            except sqlite3.OperationalError:
                pass
    return counts


def _trash_backup(path: str) -> None:
    """Move a retired backup to backups/.trash so a mistaken prune can be inspected."""
    import shutil as _shutil
    from datetime import datetime, timezone

    trash = config.BACKUP_TRASH
    os.makedirs(trash, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    target = os.path.join(trash, f"{os.path.basename(path)}-{stamp}")
    try:
        if os.path.isdir(path):
            _shutil.move(path, target)
        manifest = path + ".manifest.json"
        if os.path.isfile(manifest):
            _shutil.move(manifest, target + ".manifest.json")
    except Exception:
        import shutil as _shutil2

        _shutil2.rmtree(path, ignore_errors=True)


def prune_repo_backups(repo: str, keep: int = 10, keep_days: int = 0,
                       kind: str = "") -> int:
    """Keep the newest N backups (optionally per kind) and retires older ones.

    Policies of different kinds (daily hotcopy, weekly dump) must not delete each
    other's copies, so callers pass kind=; the very newest backup of a repository
    is never removed.
    """
    from datetime import datetime, timezone

    with connect() as conn:
        all_rows = conn.execute(
            "SELECT * FROM backups WHERE repo = ? ORDER BY created_at DESC", (repo,)
        ).fetchall()
    rows = [row for row in all_rows
            if not kind or str(row["kind"] or "") == str(kind)]
    newest_overall = str(all_rows[0]["id"]) if all_rows else ""
    cutoff = datetime.now(timezone.utc).timestamp() - keep_days * 86400 if keep_days else 0
    removed = 0
    for index, row in enumerate(rows):
        too_many = index >= keep
        too_old = False
        if keep_days:
            try:
                moment = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=timezone.utc)
                too_old = moment.timestamp() < cutoff
            except ValueError:
                too_old = False
        if not too_many and not too_old:
            continue
        if str(row["id"]) == newest_overall:
            continue
        _trash_backup(row["path"])
        with connect() as conn:
            conn.execute("DELETE FROM backups WHERE id = ?", (row["id"],))
        removed += 1
    return removed


def prune_backup_trash(days: int = 7) -> int:
    import shutil as _shutil
    from datetime import datetime, timezone

    if not os.path.isdir(config.BACKUP_TRASH):
        return 0
    cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
    removed = 0
    for name in os.listdir(config.BACKUP_TRASH):
        path = os.path.join(config.BACKUP_TRASH, name)
        try:
            if os.path.getmtime(path) < cutoff:
                if os.path.isdir(path):
                    _shutil.rmtree(path, ignore_errors=True)
                else:
                    os.remove(path)
                removed += 1
        except OSError:
            continue
    return removed


def delete_backup(backup_id: str) -> None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM backups WHERE id = ?", (backup_id,)).fetchone()
    if not row:
        raise vs.VsError("备份不存在")
    if os.path.isdir(row["path"]):
        _rmtree_force(row["path"])
    with connect() as conn:
        conn.execute("DELETE FROM backups WHERE id = ?", (backup_id,))


# ---------------------------------------------------------------- indexing --
def upsert_repo_stat(record: dict) -> None:
    with connect() as conn:
        conn.execute(
            """INSERT INTO repo_stats(name, revision, last_changed, last_author, size_bytes,
                                      uuid, indexed_at, size_at, last_message, error)
               VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(name) DO UPDATE SET
                   revision=excluded.revision,
                   last_changed=excluded.last_changed,
                   last_author=excluded.last_author,
                   size_bytes=excluded.size_bytes,
                   uuid=excluded.uuid,
                   indexed_at=excluded.indexed_at,
                   size_at=excluded.size_at,
                   last_message=excluded.last_message,
                   error=excluded.error""",
            (
                record["name"],
                record.get("revision", 0),
                record.get("last_changed", ""),
                record.get("last_author", ""),
                record.get("size_bytes", 0),
                record.get("uuid", ""),
                record.get("indexed_at") or now(),
                record.get("size_at", ""),
                record.get("last_message", ""),
                record.get("error", ""),
            ),
        )


def repo_stats() -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM repo_stats ORDER BY name COLLATE NOCASE").fetchall()
    return [dict(r) for r in rows]


def repo_stats_map() -> dict[str, dict]:
    """All snapshot rows in one query: a scan must not issue 1000 selects."""
    with connect() as conn:
        rows = conn.execute("SELECT * FROM repo_stats").fetchall()
    return {row["name"]: dict(row) for row in rows}


def repo_stat(name: str) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM repo_stats WHERE name = ?", (name,)).fetchone()
    return dict(row) if row else None


def delete_repo_stat(name: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM repo_stats WHERE name = ?", (name,))


def prune_commits_above(repo: str, youngest: int) -> int:
    """Drop indexed revisions higher than the repository's current youngest.

    Repositories can be recreated/rolled back outside the console (e.g. a
    restore); keeping higher revisions leaves audit links that return
    "No such revision" until the retention prune.
    """
    with connect() as conn:
        cur = conn.execute("DELETE FROM commits WHERE repo = ? AND revision > ?",
                           (repo, int(youngest)))
        return cur.rowcount


def prune_repo_stats(names: set[str], before: str = "") -> int:
    """Drop rows for repositories that disappeared.

    `before` is the scan start timestamp: a repository created while the scan was
    running must survive, otherwise the fresh row is deleted and the list hides
    the new repository until the next scan.
    """
    with connect() as conn:
        rows = conn.execute("SELECT name, indexed_at FROM repo_stats").fetchall()
        gone = [r["name"] for r in rows if r["name"] not in names and (not before or (r["indexed_at"] or "") < before)]
        if gone:
            conn.executemany("DELETE FROM repo_stats WHERE name = ?", [(n,) for n in gone])
            # Otherwise the commits page keeps links to a repository that no
            # longer exists (audit drawer opens "无法打开仓库").
            conn.executemany("DELETE FROM commits WHERE repo = ?", [(n,) for n in gone])
        return len(gone)


def add_activity(repo: str, counts: dict[tuple[str, str], int]) -> None:
    if not counts:
        return
    with connect() as conn:
        conn.executemany(
            """INSERT INTO activity(repo, day, author, commits) VALUES (?,?,?,?)
               ON CONFLICT(repo, day, author) DO UPDATE SET commits = commits + excluded.commits""",
            [(repo, day, author, n) for (day, author), n in counts.items()],
        )


def add_commits(repo: str, entries: list[dict]) -> int:
    """Upsert commit rows captured while indexing a repository."""
    if not entries:
        return 0
    rows = []
    for entry in entries:
        rows.append(
            (
                repo,
                int(entry.get("revision") or 0),
                entry.get("author", ""),
                entry.get("day", ""),
                entry.get("ts", ""),
                entry.get("message", ""),
                int(entry.get("files") or 0),
                entry.get("paths", ""),
            )
        )
    with connect() as conn:
        conn.executemany(
            """INSERT INTO commits(repo, revision, author, day, ts, message, files, paths)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(repo, revision) DO UPDATE SET
                   author=excluded.author, day=excluded.day, ts=excluded.ts,
                   message=excluded.message, files=excluded.files, paths=excluded.paths""",
            rows,
        )
    return len(rows)


def search_commit_paths(query: str, allowed: set[str] | None, days: int = 180,
                        limit: int = 60) -> list[dict]:
    """Fast path search over paths captured from commit history (no svnlook walk)."""
    from datetime import date, timedelta

    cutoff = (date.today() - timedelta(days=days)).isoformat()
    needle = query.lower()
    with connect() as conn:
        rows = conn.execute(
            "SELECT repo, revision, paths FROM commits WHERE day >= ? AND paths <> '' "
            "ORDER BY ts DESC LIMIT 20000",
            (cutoff,),
        ).fetchall()
    hits: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        repo = row["repo"]
        if allowed is not None and repo not in allowed:
            continue
        for line in (row["paths"] or "").splitlines():
            # stored as "<action> <path>"
            _, _, path = line.partition(" ")
            path = path.strip()
            if not path or needle not in path.lower():
                continue
            key = (repo, path)
            if key in seen:
                continue
            seen.add(key)
            hits.append({"repo": repo, "path": path, "kind": "path",
                         "score": 150, "revision": row["revision"]})
            if len(hits) >= limit:
                return hits
    return hits


def query_commits(day: str, repo: str = "", author: str = "", query: str = "",
                  limit: int = 100, offset: int = 0,
                  allowed: set[str] | None = None) -> tuple[list[dict], int]:
    where = ["day = ?"]
    params: list = [day]
    if allowed is not None:
        if not allowed:
            return [], 0
        names = sorted(allowed)
        chunks = [names[i:i + 400] for i in range(0, len(names), 400)]
        clause = " OR ".join("repo IN (%s)" % ",".join("?" * len(c)) for c in chunks)
        where.append(f"({clause})")
        params += [n for c in chunks for n in c]
    if repo:
        where.append("repo = ?")
        params.append(repo)
    if author:
        where.append("author = ? COLLATE NOCASE")
        params.append(author)
    if query:
        where.append("(message LIKE ? OR repo LIKE ?)")
        like = f"%{query}%"
        params += [like, like]
    clause = " WHERE " + " AND ".join(where)
    with connect() as conn:
        total = conn.execute(f"SELECT COUNT(*) AS c FROM commits{clause}", params).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM commits{clause} ORDER BY ts DESC, repo, revision DESC LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
    return [dict(r) for r in rows], total


def commit_days(allowed: set[str] | None = None, author: str = "") -> list[dict]:
    where_parts: list[str] = []
    params: list = []
    if allowed is not None:
        if not allowed:
            return []
        names = sorted(allowed)
        chunks = [names[i:i + 400] for i in range(0, len(names), 400)]
        clause = " OR ".join("repo IN (%s)" % ",".join("?" * len(c)) for c in chunks)
        where_parts.append(f"({clause})")
        params += [n for c in chunks for n in c]
    if author:
        where_parts.append("author = ? COLLATE NOCASE")
        params.append(author)
    where = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""
    with connect() as conn:
        rows = conn.execute(
            "SELECT day, COUNT(*) AS commits FROM commits" + where +
            " GROUP BY day ORDER BY day DESC LIMIT 60",
            params,
        ).fetchall()
    return [dict(r) for r in rows]


def commit_summary(day: str, allowed: set[str] | None = None, author: str = "") -> dict:
    conditions: list[str] = ["day = ?"]
    params: list = [day]
    if allowed is not None:
        if not allowed:
            return {"total": 0, "files": 0, "authors": [], "repos": []}
        names = sorted(allowed)
        chunks = [names[i:i + 400] for i in range(0, len(names), 400)]
        clause = " OR ".join("repo IN (%s)" % ",".join("?" * len(c)) for c in chunks)
        conditions.append(f"({clause})")
        params += [n for c in chunks for n in c]
    if author:
        conditions.append("author = ? COLLATE NOCASE")
        params.append(author)
    where = " WHERE " + " AND ".join(conditions)
    with connect() as conn:
        authors = conn.execute(
            "SELECT author, COUNT(*) AS commits FROM commits" + where +
            " AND author <> '' GROUP BY author ORDER BY commits DESC LIMIT 20",
            params,
        ).fetchall()
        repos = conn.execute(
            "SELECT repo, COUNT(*) AS commits FROM commits" + where +
            " GROUP BY repo ORDER BY commits DESC LIMIT 50",
            params,
        ).fetchall()
        total = conn.execute(
            "SELECT COUNT(*) AS c FROM commits" + where, params
        ).fetchone()["c"]
        files = conn.execute(
            "SELECT COALESCE(SUM(files),0) AS f FROM commits" + where, params
        ).fetchone()["f"]
    return {"total": total, "files": files,
            "authors": [dict(r) for r in authors], "repos": [dict(r) for r in repos]}


def prune_commits(keep_days: int) -> None:
    from datetime import datetime, timedelta

    cutoff = (datetime.now() - timedelta(days=keep_days)).strftime("%Y-%m-%d")
    with connect() as conn:
        conn.execute("DELETE FROM commits WHERE day < ?", (cutoff,))


# ----------------------------------------------------- commit quality (D13) --
COMMIT_QUALITY_TIERS_KEY = "commit_quality_tiers"  # 旧版档位键（保留以便清理，但不再使用）
QUALITY_TIERS = ("strict", "standard", "loose")


def commits_in_window(days: int = 30, allowed: set[str] | None = None,
                      repo: str = "", author: str = "",
                      limit: int = 20000, since: str = "") -> list[dict]:
    """Indexed commits in the last N days (no svn call), ordered per author.

    Order matters: debt/streak rules compare an author's consecutive verdicts, so
    rows are sorted by (author, ts, repo, revision). ``since`` overrides ``days``
    with an explicit baseline day (YYYY-MM-DD) for the quality feature.
    """
    from datetime import date, timedelta

    days = max(1, min(int(days or 30), 365))
    cutoff = (since or (date.today() - timedelta(days=days)).isoformat())
    where = ["day >= ?"]
    params: list = [cutoff]
    if allowed is not None:
        if not allowed:
            return []
        names = sorted(allowed)
        chunks = [names[i:i + 400] for i in range(0, len(names), 400)]
        clause = " OR ".join("repo IN (%s)" % ",".join("?" * len(c)) for c in chunks)
        where.append(f"({clause})")
        params += [n for c in chunks for n in c]
    if repo:
        where.append("repo = ?")
        params.append(repo)
    if author:
        where.append("author = ? COLLATE NOCASE")
        params.append(author)
    clause = " WHERE " + " AND ".join(where)
    with connect() as conn:
        rows = conn.execute(
            "SELECT repo, revision, author, day, ts, message, paths FROM commits" + clause +
            " ORDER BY author COLLATE NOCASE, ts, repo, revision LIMIT ?",
            params + [max(1, min(int(limit or 20000), 50000))],
        ).fetchall()
    return [dict(r) for r in rows]


def commits_count_before(cutoff: str, allowed: set[str] | None = None) -> int:
    """基线日之前的历史提交数量（页面折叠为“历史参考”，不计入统计）。"""
    where = ["day < ?"]
    params: list = [cutoff]
    if allowed is not None:
        if not allowed:
            return 0
        names = sorted(allowed)
        chunks = [names[i:i + 400] for i in range(0, len(names), 400)]
        clause = " OR ".join("repo IN (%s)" % ",".join("?" * len(c)) for c in chunks)
        where.append(f"({clause})")
        params += [n for c in chunks for n in c]
    with connect() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM commits WHERE " + " AND ".join(where),
                           params).fetchone()
    return int((row or {})["n"] or 0)


def commits_indexed() -> int:
    with connect() as conn:
        return int(conn.execute("SELECT COUNT(*) AS n FROM commits").fetchone()["n"] or 0)


def update_commit_message(repo: str, revision: int, message: str) -> int:
    """日志被网页改写后同步索引里的 message，列表立即显示新日志。"""
    with connect() as conn:
        cursor = conn.execute("UPDATE commits SET message = ? WHERE repo = ? AND revision = ?",
                              (str(message or ""), str(repo or ""), int(revision or 0)))
    return cursor.rowcount


def get_commit(repo: str, revision: int) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM commits WHERE repo = ? AND revision = ?",
            (repo, int(revision))).fetchone()
    return dict(row) if row else None


def quality_verdicts(keys: set[tuple[str, int]] | None = None) -> dict[tuple[str, int], dict]:
    rows = []
    with connect() as conn:
        if keys is None:
            rows = conn.execute("SELECT * FROM commit_quality").fetchall()
        else:
            for repo, revision in list(keys)[:2000]:
                row = conn.execute(
                    "SELECT * FROM commit_quality WHERE repo = ? AND revision = ?",
                    (repo, int(revision))).fetchone()
                if row:
                    rows.append(row)
    out: dict[tuple[str, int], dict] = {}
    for row in rows:
        item = dict(row)
        for key, default in (("reasons", []), ("fields", {})):
            if key in item and isinstance(item[key], str):
                try:
                    item[key] = json.loads(item[key]) if item[key].strip() else default
                except ValueError:
                    item[key] = default
        out[(item["repo"], int(item["revision"]))] = item
    return out


def upsert_quality_verdicts(items: list[dict]) -> int:
    rows = []
    for item in items:
        rows.append((
            str(item.get("repo") or ""),
            int(item.get("revision") or 0),
            str(item.get("verdict") or "unknown"),
            int(item["score"]) if item.get("score") not in (None, "") else None,
            json.dumps(item.get("reasons") or [], ensure_ascii=False),
            json.dumps(item.get("fields") or {}, ensure_ascii=False),
            str(item.get("suggestion") or ""),
            str(item.get("judged_by") or ""),
            str(item.get("model") or ""),
            str(item.get("judged_at") or ""),
        ))
    if not rows:
        return 0
    with connect() as conn:
        conn.executemany(
            """INSERT INTO commit_quality(repo, revision, verdict, score, reasons, fields,
                                         suggestion, judged_by, model, judged_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(repo, revision) DO UPDATE SET
                   verdict=excluded.verdict, score=excluded.score, reasons=excluded.reasons,
                   fields=excluded.fields, suggestion=excluded.suggestion,
                   judged_by=excluded.judged_by, model=excluded.model,
                   judged_at=excluded.judged_at""", rows)
    return len(rows)


def quality_retry_before() -> str:
    """管理员点过「重判失败条目」的时间点；只有早于它的失败记录会被重新排队。"""
    return str(get_meta("quality_retry_before", "") or "")


def set_quality_retry_before(value: str) -> None:
    set_meta("quality_retry_before", str(value or ""))


def quality_failed_count(since: str) -> int:
    """基线日之后判定失败（llm-failed / llm-rate-limited）的条数。"""
    with connect() as conn:
        row = conn.execute(
            """SELECT COUNT(*) AS n FROM commits c JOIN commit_quality q
                 ON q.repo = c.repo AND q.revision = c.revision
               WHERE c.day >= ? AND q.verdict = 'unknown'
                 AND q.judged_by IN ('llm-failed','llm-rate-limited')""",
            (since,)).fetchone()
    return int((row or {})["n"] or 0)


def quality_pending(since: str, limit: int = 200) -> list[dict]:
    """基线日之后待判提交（worker 拉取用），含变更文件清单。

    失败重试：判定失败不是结论（verdict 仍是 unknown），管理员触发重判后
    judged_at 早于 quality_retry_before 的失败行会重新入队；重判成功会刷新
    judged_at，因此不会无限重试，也不需要额外的 attempts 列。
    """
    retry_before = quality_retry_before()
    with connect() as conn:
        rows = conn.execute(
            """SELECT c.repo, c.revision, c.author, c.day, c.ts, c.message, c.paths
               FROM commits c LEFT JOIN commit_quality q
                 ON q.repo = c.repo AND q.revision = c.revision
               WHERE c.day >= ? AND (
                   q.repo IS NULL
                   OR (q.verdict = 'unknown'
                       AND q.judged_by IN ('llm-failed','llm-rate-limited')
                       AND ? <> '' AND q.judged_at < ?)
               )
               ORDER BY c.ts, c.repo, c.revision LIMIT ?""",
            (since, retry_before, retry_before,
             max(1, min(int(limit or 200), 1000)))).fetchall()
    return [dict(r) for r in rows]


def quality_pending_count(since: str) -> int:
    retry_before = quality_retry_before()
    with connect() as conn:
        row = conn.execute(
            """SELECT COUNT(*) AS n FROM commits c LEFT JOIN commit_quality q
                 ON q.repo = c.repo AND q.revision = c.revision
               WHERE c.day >= ? AND (
                   q.repo IS NULL
                   OR (q.verdict = 'unknown'
                       AND q.judged_by IN ('llm-failed','llm-rate-limited')
                       AND ? <> '' AND q.judged_at < ?)
               )""", (since, retry_before, retry_before)).fetchone()
    return int((row or {})["n"] or 0)


def quality_daily_lows(days: int = 30) -> list[dict]:
    """每日低质量条数（累积，不随统计窗口裁剪；攒满 30 天才更有参考意义）。"""
    from datetime import date, timedelta

    cutoff = (date.today() - timedelta(days=max(1, min(int(days or 30), 90)))).isoformat()
    with connect() as conn:
        rows = conn.execute(
            "SELECT c.day AS day, COUNT(*) AS low FROM commits c"
            " JOIN commit_quality q ON q.repo = c.repo AND q.revision = c.revision"
            " WHERE q.verdict = 'low' AND c.day >= ? GROUP BY c.day ORDER BY c.day",
            (cutoff,)).fetchall()
    return [{"day": row["day"], "low": int(row["low"])} for row in rows]


def quality_last_judged_at() -> str:
    with connect() as conn:
        row = conn.execute("SELECT MAX(judged_at) AS at FROM commit_quality").fetchone()
    return str((row or {})["at"] or "")


def quality_wipe_keys() -> set[tuple[str, int]]:
    with connect() as conn:
        rows = conn.execute("SELECT repo, revision FROM commit_quality_wipe").fetchall()
    return {(str(r["repo"]), int(r["revision"])) for r in rows}


# ------------------------------------------------- rc19 提交卫生（audit） --
AUDIT_PUBLISH_MODES = ("self", "aggregate", "detail")
AUDIT_MODE_LABELS = {"self": "仅本人与管理员可见", "aggregate": "公示账户聚合（不列明细）",
                     "detail": "公示具体问题清单"}


def get_audit_publish_mode() -> str:
    raw = (get_meta("audit_publish_mode", "") or "").strip().lower()
    return raw if raw in AUDIT_PUBLISH_MODES else "self"


def set_audit_publish_mode(mode: str) -> None:
    if mode not in AUDIT_PUBLISH_MODES:
        raise ValueError("公示模式必须是 self / aggregate / detail")
    set_meta("audit_publish_mode", mode)


def get_audit_effective_from(default: str = "2026-11-25") -> str:
    raw = (get_meta("audit_effective_from", "") or "").strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
        return raw
    # 没写基线键时不要落到常量：先认"功能第一次装到本机"的日期，否则每次升级
    # 看起来都像换了个基线（用户 2026-11-28 明确：基线以首次安装为准）。
    install_at = (get_meta("quality_first_install_at", "") or "").strip()[:10]
    if re.match(r"^\d{4}-\d{2}-\d{2}$", install_at):
        return install_at
    return default


def set_audit_effective_from(day: str) -> None:
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", str(day or "")):
        raise ValueError("基线日必须是 YYYY-MM-DD")
    set_meta("audit_effective_from", day)


def upsert_commit_issues(repo: str, revision: int, author: str,
                         findings: list[dict], created_at: str) -> dict:
    """覆盖式写入某次提交的规则命中，并同步 commit_quality 的计数/审计状态。"""
    counts = {"p0": 0, "p1": 0, "p2": 0, "total": 0}
    rows = []
    for finding in findings or []:
        rule_id = str(finding.get("rule_id") or "")
        if not rule_id:
            continue
        severity = str(finding.get("severity") or "P2").upper()
        if severity not in ("P0", "P1", "P2"):
            severity = "P2"
        counts[severity.lower()] += 1
        counts["total"] += 1
        rows.append((repo, int(revision), author or "", str(finding.get("path") or ""),
                     rule_id, severity, int(finding.get("line") or 0),
                     str(finding.get("snippet") or "")[:200],
                     1 if finding.get("actionable", True) else 0,
                     str(finding.get("category") or ""),
                     str(finding.get("why") or "")[:400], created_at))
    with connect() as conn:
        conn.execute("DELETE FROM commit_issue WHERE repo = ? AND revision = ?",
                     (repo, int(revision)))
        if rows:
            conn.executemany(
                "INSERT OR IGNORE INTO commit_issue(repo, revision, author, path, rule_id,"
                " severity, line, snippet, actionable, category, why, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        conn.execute(
            "INSERT OR IGNORE INTO commit_quality(repo, revision, verdict, judged_at, audit_status)"
            " VALUES (?, ?, '', '', 'done')", (repo, int(revision)))
        conn.execute(
            "UPDATE commit_quality SET issue_count_p0 = ?, issue_count_p1 = ?,"
            " issue_count_p2 = ?, audit_status = 'done' WHERE repo = ? AND revision = ?",
            (counts["p0"], counts["p1"], counts["p2"], repo, int(revision)))
    return counts


def mark_audit_status(repo: str, revision: int, status: str = "skipped") -> None:
    with connect() as conn:
        conn.execute("DELETE FROM commit_issue WHERE repo = ? AND revision = ?",
                     (repo, int(revision)))
        conn.execute(
            "INSERT OR IGNORE INTO commit_quality(repo, revision, verdict, judged_at, audit_status)"
            " VALUES (?, ?, '', '', ?)", (repo, int(revision), status))
        conn.execute(
            "UPDATE commit_quality SET issue_count_p0 = 0, issue_count_p1 = 0,"
            " issue_count_p2 = 0, audit_status = ? WHERE repo = ? AND revision = ?",
            (status, repo, int(revision)))


def pending_audit_revisions(since: str, limit: int = 50) -> list[dict]:
    """基线日之后、还没有 audit_status 的提交（worker/批量扫描的待办队列）。"""
    with connect() as conn:
        rows = conn.execute(
            """SELECT c.repo, c.revision, c.author, c.day, c.ts, c.message, c.paths
               FROM commits c LEFT JOIN commit_quality q
                 ON q.repo = c.repo AND q.revision = c.revision
               WHERE c.day >= ? AND (q.audit_status IS NULL OR q.audit_status = '')
               ORDER BY c.ts, c.repo, c.revision LIMIT ?""",
            (since, max(1, min(int(limit or 50), 500)))).fetchall()
    return [dict(row) for row in rows]


def pending_audit_count(since: str) -> int:
    with connect() as conn:
        row = conn.execute(
            """SELECT COUNT(*) AS n FROM commits c LEFT JOIN commit_quality q
                 ON q.repo = c.repo AND q.revision = c.revision
               WHERE c.day >= ? AND (q.audit_status IS NULL OR q.audit_status = '')""",
            (since,)).fetchone()
    return int((row or {})["n"] or 0)


def commit_issues_for_revision(repo: str, revision: int) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM commit_issue WHERE repo = ? AND revision = ?"
            " ORDER BY severity, path, line, rule_id", (repo, int(revision))).fetchall()
    return [dict(row) for row in rows]


def list_commit_issues(allowed: set[str] | None, author: str = "", repo: str = "",
                       limit: int = 2000) -> list[dict]:
    where, params = [], []
    if allowed is not None:
        if not allowed:
            return []
        names = sorted(allowed)
        chunks = [names[i:i + 400] for i in range(0, len(names), 400)]
        clause = " OR ".join("i.repo IN (%s)" % ",".join("?" * len(c)) for c in chunks)
        where.append(f"({clause})")
        params += [n for c in chunks for n in c]
    if author:
        where.append("i.author = ? COLLATE NOCASE")
        params.append(author)
    if repo:
        where.append("i.repo = ?")
        params.append(repo)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    with connect() as conn:
        rows = conn.execute(
            "SELECT i.*, c.day, c.ts FROM commit_issue i"
            " LEFT JOIN commits c ON c.repo = i.repo AND c.revision = i.revision"
            + clause + " ORDER BY i.revision DESC, i.id LIMIT ?",
            params + [max(1, min(int(limit or 2000), 20000))]).fetchall()
    return [dict(row) for row in rows]


def waived_issue_keys() -> set[tuple[str, int, str, str]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT repo, revision, rule_id, path FROM commit_quality_appeal"
            " WHERE state = 'waived' AND rule_id <> ''").fetchall()
    return {(str(r["repo"]), int(r["revision"]), str(r["rule_id"]), str(r["path"]))
            for r in rows}


def add_audit_appeal(repo: str, revision: int, author: str, rule_id: str, path: str,
                     reason: str, created_at: str) -> dict:
    existing = quality_appeal_for(repo, revision)
    if existing and existing.get("state") == "pending" and existing.get("rule_id") == rule_id:
        return existing
    appeal_id = uuid.uuid4().hex[:12]
    with connect() as conn:
        conn.execute(
            "INSERT INTO commit_quality_appeal(id, repo, revision, author, reason, state,"
            " created_at, rule_id, path) VALUES (?,?,?,?,?,'pending',?,?,?)",
            (appeal_id, repo, int(revision), author, reason or "", created_at, rule_id, path))
        row = conn.execute("SELECT * FROM commit_quality_appeal WHERE id = ?",
                           (appeal_id,)).fetchone()
    return dict(row) if row else {}


# ------------------------------------------------- rc20 语义评审（只提示） --
def upsert_commit_review(repo: str, revision: int, author: str, issues: list,
                         model: str = "", truncated: bool = False, error: str = "",
                         skipped: bool = False, created_at: str = "") -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO commit_review(repo, revision, author, issues, model, truncated,"
            " error, skipped, created_at) VALUES (?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(repo, revision) DO UPDATE SET author=excluded.author,"
            " issues=excluded.issues, model=excluded.model, truncated=excluded.truncated,"
            " error=excluded.error, skipped=excluded.skipped, created_at=excluded.created_at",
            (repo, int(revision), author or "", json.dumps(issues or [], ensure_ascii=False),
             model or "", 1 if truncated else 0, error or "", 1 if skipped else 0, created_at))


def get_commit_review(repo: str, revision: int) -> dict | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM commit_review WHERE repo = ? AND revision = ?",
                           (repo, int(revision))).fetchone()
    if not row:
        return None
    item = dict(row)
    try:
        item["issues"] = json.loads(item["issues"] or "[]")
    except ValueError:
        item["issues"] = []
    return item


def list_commit_reviews(allowed: set[str] | None, author: str = "", repo: str = "",
                        limit: int = 100) -> list[dict]:
    where, params = [], []
    if allowed is not None:
        if not allowed:
            return []
        names = sorted(allowed)
        chunks = [names[i:i + 400] for i in range(0, len(names), 400)]
        clause = " OR ".join("repo IN (%s)" % ",".join("?" * len(c)) for c in chunks)
        where.append(f"({clause})")
        params += [n for c in chunks for n in c]
    if author:
        where.append("author = ? COLLATE NOCASE")
        params.append(author)
    if repo:
        where.append("repo = ?")
        params.append(repo)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM commit_review" + clause +
            " ORDER BY revision DESC LIMIT ?", params + [max(1, min(int(limit or 100), 500))]
        ).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        try:
            item["issues"] = json.loads(item["issues"] or "[]")
        except ValueError:
            item["issues"] = []
        out.append(item)
    return out


def add_quality_wipe(repo: str, revision: int, actor: str, message: str, at: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO commit_quality_wipe(repo, revision, actor, message, at) VALUES (?,?,?,?,?) "
            "ON CONFLICT(repo, revision) DO UPDATE SET actor=excluded.actor, "
            "message=excluded.message, at=excluded.at",
            (repo, int(revision), actor, message, at))



def waived_commit_keys() -> set[tuple[str, int]]:
    """Commits whose appeal an administrator accepted: excluded from statistics."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT repo, revision FROM commit_quality_appeal WHERE state = 'waived'"
        ).fetchall()
    return {(str(r["repo"]), int(r["revision"])) for r in rows}


def waived_revisions(repo: str) -> set[int]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT revision FROM commit_quality_appeal WHERE repo = ? AND state = 'waived'",
            (repo,)).fetchall()
    return {int(r["revision"]) for r in rows}


def quality_appeals(state: str = "", limit: int = 200) -> list[dict]:
    where, params = "", []
    if state:
        where = " WHERE state = ?"
        params.append(state)
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM commit_quality_appeal" + where +
            " ORDER BY created_at DESC LIMIT ?", params + [max(1, min(int(limit), 500))]
        ).fetchall()
    return [dict(r) for r in rows]


def quality_appeal_for(repo: str, revision: int) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM commit_quality_appeal WHERE repo = ? AND revision = ?"
            " ORDER BY created_at DESC LIMIT 1", (repo, int(revision))).fetchone()
    return dict(row) if row else None


def add_quality_appeal(repo: str, revision: int, author: str, reason: str,
                       created_at: str) -> dict:
    """Insert a pending appeal. One pending appeal per commit, re-appeal allowed."""
    existing = quality_appeal_for(repo, revision)
    if existing and existing.get("state") == "pending":
        return existing
    appeal_id = uuid.uuid4().hex[:12]
    with connect() as conn:
        conn.execute(
            "INSERT INTO commit_quality_appeal(id, repo, revision, author, reason, state, created_at)"
            " VALUES (?,?,?,?,?,'pending',?)",
            (appeal_id, repo, int(revision), author, reason or "", created_at))
    return quality_appeal_for(repo, revision) or {}


def decide_quality_appeal(appeal_id: str, state: str, decided_by: str,
                          decided_at: str) -> dict | None:
    if state not in ("waived", "rejected"):
        raise ValueError("状态必须是 waived / rejected")
    with connect() as conn:
        row = conn.execute("SELECT * FROM commit_quality_appeal WHERE id = ?",
                           (appeal_id,)).fetchone()
        if not row:
            return None
        if row["state"] != "pending":
            raise ValueError("该申诉已处理")
        conn.execute(
            "UPDATE commit_quality_appeal SET state = ?, decided_by = ?, decided_at = ?"
            " WHERE id = ?", (state, decided_by, decided_at, appeal_id))
        updated = conn.execute("SELECT * FROM commit_quality_appeal WHERE id = ?",
                               (appeal_id,)).fetchone()
    return dict(updated) if updated else None



def reset_activity(repo: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM activity WHERE repo = ?", (repo,))


def prune_activity(keep_days: int) -> None:
    from datetime import datetime, timedelta

    cutoff = (datetime.now() - timedelta(days=keep_days)).strftime("%Y-%m-%d")
    with connect() as conn:
        conn.execute("DELETE FROM activity WHERE day < ?", (cutoff,))


def failure_count_recent(minutes: int = 15) -> int:
    """最近 N 分钟失败认证次数（SVN 访问日志）。"""
    minutes = max(1, min(int(minutes or 15), 24 * 60))
    cutoff = time.time() - minutes * 60
    with connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM svn_access WHERE ts_epoch >= ? AND status >= 400"
            " AND COALESCE(source, 'new') <> 'legacy'",
            (cutoff,)).fetchone()
    return int((row or {})["n"] or 0)


def after_hours_events(hours: int = 24, start_hour: int = 8, end_hour: int = 20) -> dict:
    """最近 N 小时非工作时间（默认 20:00–08:00）的权限类变更。"""
    from datetime import datetime, timedelta

    hours = max(1, min(int(hours or 24), 24 * 30))
    cutoff = (datetime.now() - timedelta(hours=hours)).isoformat(timespec="seconds")
    access_actions = ("authz", "access", "handover-inherit-approve", "handover-inherit-request",
                      "repo-quota", "group")
    with connect() as conn:
        rows = conn.execute(
            "SELECT ts, actor, action, target FROM audit WHERE ts >= ? "
            "ORDER BY ts DESC LIMIT 500", (cutoff,)).fetchall()
    items = []
    for row in rows:
        if row["action"] not in access_actions:
            continue
        try:
            hour = int(str(row["ts"])[11:13])
        except (ValueError, IndexError):
            continue
        if start_hour <= hour < end_hour:
            continue
        items.append({"ts": row["ts"], "actor": row["actor"],
                      "action": row["action"], "target": row["target"]})
    return {"count": len(items), "items": items[:20]}


def usage_report(days: int = 30) -> dict:
    """使用报表（只读聚合）：提交趋势、活跃仓库/作者、访问量、失败认证。"""
    from datetime import datetime, timedelta

    days = max(1, min(int(days if days is not None else 30), 365))
    start_day = (datetime.now() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    start_epoch = (datetime.now() - timedelta(days=days)).timestamp()
    with connect() as conn:
        repo_rows = conn.execute(
            "SELECT repo, SUM(commits) AS commits FROM activity WHERE day >= ? "
            "GROUP BY repo ORDER BY commits DESC LIMIT 10", (start_day,)).fetchall()
        author_rows = conn.execute(
            "SELECT author, SUM(commits) AS commits FROM activity WHERE day >= ? "
            "GROUP BY author ORDER BY commits DESC LIMIT 10", (start_day,)).fetchall()
        repo_events = conn.execute(
            "SELECT repo, COUNT(*) AS events FROM svn_access WHERE ts_epoch >= ? AND repo <> ''"
            " AND COALESCE(source, 'new') <> 'legacy'"
            " GROUP BY repo ORDER BY events DESC LIMIT 10", (start_epoch,)).fetchall()
        fail_rows = conn.execute(
            "SELECT substr(ts, 1, 10) AS day, COUNT(*) AS fails FROM svn_access "
            "WHERE ts_epoch >= ? AND status >= 400"
            " AND COALESCE(source, 'new') <> 'legacy'"
            " GROUP BY day ORDER BY day", (start_epoch,)).fetchall()
        totals = conn.execute(
            "SELECT COUNT(*) AS events, COUNT(DISTINCT username) AS users, "
            "SUM(CASE WHEN status >= 400 THEN 1 ELSE 0 END) AS fails "
            "FROM svn_access WHERE ts_epoch >= ? AND COALESCE(source, 'new') <> 'legacy'", (start_epoch,)).fetchone()
    activity = query_activity(days=days)
    return {
        "days": days,
        "commit_total": int(activity.get("total") or 0),
        "commit_series": activity.get("series") or [],
        "top_repos": [{"repo": row["repo"], "commits": int(row["commits"] or 0)}
                      for row in repo_rows],
        "top_authors": [{"author": row["author"], "commits": int(row["commits"] or 0)}
                        for row in author_rows],
        "repo_events": [{"repo": row["repo"], "events": int(row["events"] or 0)}
                        for row in repo_events],
        "fail_series": [{"day": row["day"], "fails": int(row["fails"] or 0)} for row in fail_rows],
        "access_total": int((totals or {})["events"] or 0),
        "access_users": int((totals or {})["users"] or 0),
        "fail_total": int((totals or {})["fails"] or 0),
    }


def query_activity(days: int = 30, allowed: set[str] | None = None,
                   author: str = "") -> dict:
    from datetime import datetime, timedelta

    days = max(1, min(days, 365))
    start = (datetime.now() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    where = "day >= ?"
    params: list = [start]
    if allowed is not None:
        if not allowed:
            return {
                "days": days,
                "total": 0,
                "series": [],
                "authors": [],
                "repos": [],
            }
        names = sorted(allowed)
        chunks = [names[i:i + 400] for i in range(0, len(names), 400)]
        clause = " OR ".join("repo IN (%s)" % ",".join("?" * len(c)) for c in chunks)
        where = f"day >= ? AND ({clause})"
        params += [n for c in chunks for n in c]
    if author:
        where += " AND author = ? COLLATE NOCASE"
        params.append(author)
    with connect() as conn:
        series = conn.execute(
            f"SELECT day, SUM(commits) AS commits FROM activity WHERE {where} GROUP BY day ORDER BY day",
            params,
        ).fetchall()
        authors = conn.execute(
            f"SELECT author, SUM(commits) AS commits FROM activity WHERE {where} AND author <> '' "
            "GROUP BY author ORDER BY commits DESC LIMIT 10",
            params,
        ).fetchall()
        repos = conn.execute(
            f"SELECT repo, SUM(commits) AS commits, MAX(day) AS last FROM activity WHERE {where} "
            "GROUP BY repo ORDER BY commits DESC LIMIT 10",
            params,
        ).fetchall()
        total = conn.execute(f"SELECT COALESCE(SUM(commits),0) AS c FROM activity WHERE {where}", params).fetchone()["c"]
        active_repos = conn.execute(
            f"SELECT COUNT(DISTINCT repo) AS c FROM activity WHERE {where} AND repo <> ''",
            params,
        ).fetchone()["c"]
    by_day = {r["day"]: r["commits"] for r in series}
    days_list = [(datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days - 1, -1, -1)]
    return {
        "days": days,
        "total": total,
        "active_repos": active_repos,
        "series": [{"date": d, "commits": by_day.get(d, 0)} for d in days_list],
        "authors": [dict(r) for r in authors],
        "repos": [dict(r) for r in repos],
    }


def query_activity_authors(days: int = 30, allowed: set[str] | None = None,
                            limit: int = 500, offset: int = 0) -> tuple[list[dict], int]:
    """全量作者提交排行（分页），用于“作者排行 → 查看全部”。"""
    from datetime import datetime, timedelta

    days = max(1, min(days, 365))
    limit = max(1, min(int(limit or 500), 2000))
    offset = max(0, int(offset or 0))
    start = (datetime.now() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    where = "day >= ? AND author <> ''"
    params: list = [start]
    if allowed is not None:
        if not allowed:
            return [], 0
        names = sorted(allowed)
        chunks = [names[i:i + 400] for i in range(0, len(names), 400)]
        clause = " OR ".join("repo IN (%s)" % ",".join("?" * len(c)) for c in chunks)
        where += f" AND ({clause})"
        params += [n for c in chunks for n in c]
    with connect() as conn:
        rows = conn.execute(
            f"SELECT author, SUM(commits) AS commits FROM activity WHERE {where} "
            "GROUP BY author ORDER BY commits DESC, author ASC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        total = conn.execute(
            f"SELECT COUNT(DISTINCT author) AS c FROM activity WHERE {where}", params
        ).fetchone()["c"]
    return [dict(row) for row in rows], int(total)


def query_user_activity(author: str, days: int = 30) -> dict:
    from datetime import datetime, timedelta

    days = max(1, min(days, 365))
    start = (datetime.now() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    with connect() as conn:
        series = conn.execute(
            "SELECT day, SUM(commits) AS commits FROM activity WHERE author = ? AND day >= ? GROUP BY day",
            (author, start),
        ).fetchall()
        repos = conn.execute(
            "SELECT repo, SUM(commits) AS commits FROM activity WHERE author = ? AND day >= ? "
            "GROUP BY repo ORDER BY commits DESC LIMIT 20",
            (author, start),
        ).fetchall()
        total = conn.execute(
            "SELECT COALESCE(SUM(commits),0) AS c FROM activity WHERE author = ? AND day >= ?",
            (author, start),
        ).fetchone()["c"]
    by_day = {r["day"]: r["commits"] for r in series}
    days_list = [(datetime.now() - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days - 1, -1, -1)]
    return {
        "days": days,
        "total": total,
        "series": [{"date": d, "commits": by_day.get(d, 0)} for d in days_list],
        "repos": [dict(r) for r in repos],
    }


def get_meta(key: str, default: str | None = None) -> str | None:
    with connect() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


REPO_ATTRS_META = "repo_attributes_json"


def repo_attributes() -> dict[str, dict]:
    """仓库属性（如 cert_required）；损坏的 JSON 当空表，不阻塞看板。"""
    raw = get_meta(REPO_ATTRS_META, "") or ""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(repo): dict(attrs) for repo, attrs in data.items()
            if isinstance(attrs, dict)}


def set_repo_attribute(repo: str, key: str, enabled: bool) -> dict[str, dict]:
    """设置/清除单个仓库属性；返回最新的全量属性表。"""
    data = repo_attributes()
    attrs = data.setdefault(str(repo), {})
    if enabled:
        attrs[str(key)] = True
    else:
        attrs.pop(str(key), None)
    if not attrs:
        data.pop(str(repo), None)
    set_meta(REPO_ATTRS_META, json.dumps(data, ensure_ascii=False, sort_keys=True))
    return data


def set_meta(key: str, value: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


# ----------------------------------------------------------------- recycle --
def _move_tree(src: str, dst: str) -> None:
    """Move a repository directory, including across volumes.

    `os.rename` fails with WinError 17 when repositories live on D: and the
    recycle bin is on C:. Fall back to copy + forced removal. Only a genuine
    cross-device error may fall back: an in-use/denied rename must not start a
    second copy. Never delete a destination we did not create.
    """
    if os.path.exists(dst):
        raise vs.VsError(f"目标已存在：{dst}")
    try:
        os.rename(src, dst)
        return
    except OSError as exc:
        if getattr(exc, "winerror", None) not in (17, 18) and exc.errno not in (18,):
            raise vs.VsError(f"移动仓库失败：{exc}") from exc
    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        need = vs.dir_size(src)
        free = shutil.disk_usage(os.path.dirname(dst)).free
        if need and free < need:
            raise vs.VsError(f"磁盘空间不足：需要 {vs.human_size(need)}，剩余 {vs.human_size(free)}")
        shutil.copytree(src, dst)
    except Exception as exc:
        try:
            _rmtree_force(dst)
        except Exception:
            pass
        if isinstance(exc, vs.VsError):
            raise
        raise vs.VsError(f"移动仓库失败：{exc}") from exc
    try:
        _rmtree_force(src)
    except Exception:
        # The destination is complete; never delete it just because cleanup of
        # the source failed. Keep both copies and let the operator inspect.
        logging.warning("recycle move: source cleanup failed, copy kept at %s", dst, exc_info=True)


def move_to_recycle(name: str, actor: str, reason: str = "") -> dict:
    """Move a repository directory into the recycle bin. Never deletes data."""
    if not vs.repo_exists(name):
        raise vs.VsError(f"仓库不存在：{name}")
    config.ensure_dirs()
    rid = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    dest = os.path.join(config.RECYCLE_DIR, rid)
    size = vs.dir_size(vs.repo_path(name))
    _move_tree(vs.repo_path(name), dest)
    vs.invalidate()
    with connect() as conn:
        conn.execute(
            "INSERT INTO recycle(id, name, path, size_bytes, deleted_at, deleted_by, reason) VALUES (?,?,?,?,?,?,?)",
            (rid, name, dest, size, now(), actor, reason),
        )
    return {
        "id": rid,
        "name": name,
        "size_bytes": size,
        "size_text": vs.human_size(size),
        "deleted_at": now(),
        "deleted_by": actor,
        "reason": reason,
    }


def list_recycle() -> list[dict]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM recycle ORDER BY deleted_at DESC").fetchall()
    out = []
    stale = []
    for row in rows:
        item = dict(row)
        item["size_text"] = vs.human_size(item.get("size_bytes") or 0)
        item["available"] = os.path.isdir(item["path"])
        if not item["available"]:
            stale.append(item["id"])
        out.append(item)
    # Never delete the record just because the folder is momentarily unreadable:
    # the operator must see that something is missing instead of it vanishing.
    return out


def restore_from_recycle(rid: str) -> str:
    with connect() as conn:
        row = conn.execute("SELECT * FROM recycle WHERE id = ?", (rid,)).fetchone()
    if not row:
        raise vs.VsError("回收站记录不存在")
    src = row["path"]
    target = vs.repo_path(row["name"])
    if not os.path.isdir(src):
        raise vs.VsError("回收站中的文件已丢失")
    if os.path.exists(target):
        raise vs.VsError(f"同名仓库已存在：{row['name']}")
    _move_tree(src, target)
    vs.invalidate()
    with connect() as conn:
        conn.execute("DELETE FROM recycle WHERE id = ?", (rid,))
    return row["name"]


def _rmtree_force(path: str) -> None:
    """Remove a tree even when Subversion marked files read-only."""

    def _on_error(func, target, _exc):
        try:
            os.chmod(target, 0o777)
            func(target)
        except Exception:
            pass

    shutil.rmtree(path, onerror=_on_error)
    if os.path.isdir(path):
        shutil.rmtree(path)


def purge_from_recycle(rid: str) -> None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM recycle WHERE id = ?", (rid,)).fetchone()
    if not row:
        raise vs.VsError("回收站记录不存在")
    if os.path.isdir(row["path"]):
        _rmtree_force(row["path"])
    vs.invalidate()
    with connect() as conn:
        conn.execute("DELETE FROM recycle WHERE id = ?", (rid,))


# ------------------------------------------------ svn:log 改写历史（rc55） --
LOG_REWRITE_CAP = 4096


def log_rewrite_add(repo: str, revision: int, actor: str, authz: str,
                    old_log: str, new_log: str, old_sha256: str = "",
                    new_sha256: str = "", truncated: bool = False,
                    at: str | None = None, source: str = "hook") -> int:
    """记录一次 svn:log 改写；UNIQUE(repo,revision,at,new_sha) 保证钩子重试不写重复行。"""
    # 钩子传的是仓库绝对路径（D:\\SVNRepo\\xxx），控制台统一按仓库名查询/展示；
    # 不归一化的话 rewrite-history 按仓名查不到任何记录（rc55 生产实改测试发现）。
    repo = str(repo or "").strip()
    if repo and (os.path.sep in repo or "/" in repo):
        repo = os.path.basename(repo.rstrip("\\/"))
    cap = LOG_REWRITE_CAP
    old_text = str(old_log or "")[:cap]
    new_text = str(new_log or "")[:cap]
    is_trunc = bool(truncated) or len(str(old_log or "")) > cap or len(str(new_log or "")) > cap
    with connect() as conn:
        cursor = conn.execute(
            "INSERT OR IGNORE INTO log_rewrites"
            "(at, repo, revision, actor, authz, old_log, new_log, old_sha256,"
            " new_sha256, truncated, source)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (at or now(), repo, int(revision), actor, authz, old_text, new_text,
             old_sha256, new_sha256, int(is_trunc), source))
        return cursor.rowcount


def log_rewrites_for(repo: str, revision: int, limit: int = 50) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, at, repo, revision, actor, authz, old_log, new_log,"
            " old_sha256, new_sha256, truncated, source FROM log_rewrites"
            " WHERE repo=? AND revision=? ORDER BY at DESC, id DESC LIMIT ?",
            (repo, int(revision), max(1, min(int(limit), 200)))).fetchall()
    return [dict(row) for row in rows]


def log_rewrites_recent(actor: str = "", limit: int = 100) -> list[dict]:
    with connect() as conn:
        if actor:
            rows = conn.execute(
                "SELECT id, at, repo, revision, actor, authz, old_sha256, new_sha256,"
                " truncated, source FROM log_rewrites WHERE actor=?"
                " ORDER BY at DESC, id DESC LIMIT ?", (actor, max(1, min(int(limit), 500)))).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, at, repo, revision, actor, authz, old_sha256, new_sha256,"
                " truncated, source FROM log_rewrites"
                " ORDER BY at DESC, id DESC LIMIT ?", (max(1, min(int(limit), 500)),)).fetchall()
    return [dict(row) for row in rows]


def log_rewrite_get(rewrite_id: int) -> dict | None:
    with connect() as conn:
        row = conn.execute(
            "SELECT id, at, repo, revision, actor, authz, old_log, new_log,"
            " old_sha256, new_sha256, truncated, source FROM log_rewrites WHERE id=?",
            (int(rewrite_id),)).fetchone()
    return dict(row) if row else None


def log_rewrites_prune(before_iso: str) -> int:
    """删除早于 before_iso 的改写记录（保留策略由维护任务调用）。"""
    with connect() as conn:
        cursor = conn.execute("DELETE FROM log_rewrites WHERE at < ?", (before_iso,))
        return cursor.rowcount

