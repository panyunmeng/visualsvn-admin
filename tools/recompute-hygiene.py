"""提交卫生规则批量重算（rc37 目录语义改造后的存量数据回填）。

rc19 的规则是"一套规则打全仓"，rc37 按目录类别（source/hardware/mech/docs/
production/other）重写后，库里已有的 commit_issue 需要用新规则重算一遍，否则
页面仍显示旧口径的误报。本工具只读仓库（svnlook）、只写控制台的 admin.db 中
``commit_issue`` / ``commit_quality`` 两张表，不启动服务、不改 SVN 内容。

用法（生产机管理员 PowerShell）::

    python tools\\recompute-hygiene.py --data-dir "D:\\VSAdminData" `
        --repos-root "D:\\SVNRepo" --backup-dir "D:\\VSAdminBackup"

    # 只重算某个仓（子串匹配），先看对比不落库
    python tools\\recompute-hygiene.py --data-dir ... --repos-root ... --repo 26218 --dry-run

口径：
* 目标 = 已审计过（commit_quality.audit_status='done'）或已有命中记录的提交；
  ``--only-with-issues`` 只重算后者；
* 基线日过滤沿用控制台口径：默认重算基线日之后的提交，``--since`` 可覆盖；
* 前/后对比按规则统计，并打印 P0/P1/P2 与总数变化；``--verbose`` 额外列出每个
  提交的新旧命中数。

Exit: 0 成功；1 有提交重算失败；2 参数错误。
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BACKEND = os.path.join(ROOT, "backend")
VENDOR = os.path.join(BACKEND, "vendor")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="按 rc37 目录语义规则重算已入库的提交卫生命中")
    parser.add_argument("--data-dir", default=os.environ.get("VSVSN_ADMIN_DATA", ""),
                        help="控制台数据目录（admin.db 所在），默认取 VSVSN_ADMIN_DATA")
    parser.add_argument("--repos-root", default=os.environ.get("VSVSN_REPOS_ROOT", ""),
                        help="仓库根目录，默认取 VSVSN_REPOS_ROOT")
    parser.add_argument("--backup-dir", default=os.environ.get("VSVSN_BACKUP_DB_DIR", ""),
                        help="数据库备份目录，默认沿用控制台配置")
    parser.add_argument("--repo", default="", help="只重算名称匹配该子串的仓库")
    parser.add_argument("--since", default="", help="只重算该日期（YYYY-MM-DD）之后的提交；"
                                                   "默认用控制台基线日")
    parser.add_argument("--only-with-issues", action="store_true",
                        help="只重算已有命中记录的提交（默认含已审计但零命中的提交，"
                             "因为新规则可能新增命中）")
    parser.add_argument("--limit", type=int, default=0, help="最多重算多少个提交（0=全部）")
    parser.add_argument("--dry-run", action="store_true", help="只统计不落库")
    parser.add_argument("--verbose", action="store_true", help="逐提交打印新旧命中数")
    return parser.parse_args()


def _apply_env(args: argparse.Namespace) -> None:
    if args.data_dir:
        os.environ["VSVSN_ADMIN_DATA"] = args.data_dir
    if args.repos_root:
        os.environ["VSVSN_REPOS_ROOT"] = args.repos_root
    if args.backup_dir:
        os.environ["VSVSN_BACKUP_DB_DIR"] = args.backup_dir
    os.environ.setdefault("VSVSN_TEMPLATE_DIRS", "")
    if os.path.isdir(VENDOR):
        sys.path.insert(0, VENDOR)
    if BACKEND not in sys.path:
        sys.path.insert(0, BACKEND)


def _target_revisions(store, since: str, repo_filter: str,
                      only_with_issues: bool) -> list[tuple[str, int, str]]:
    where = ["c.day >= ?"]
    params: list = [since]
    if repo_filter:
        where.append("c.repo LIKE ?")
        params.append("%" + repo_filter + "%")
    has_issue = ("EXISTS (SELECT 1 FROM commit_issue i WHERE i.repo = c.repo"
                 " AND i.revision = c.revision)")
    condition = has_issue if only_with_issues else (
        "(q.audit_status = 'done' OR " + has_issue + ")")
    sql = ("SELECT c.repo, c.revision, c.author FROM commits c"
           " LEFT JOIN commit_quality q ON q.repo = c.repo AND q.revision = c.revision"
           " WHERE " + " AND ".join(where) + " AND " + condition +
           " ORDER BY c.repo, c.revision")
    with store.connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [(row["repo"], int(row["revision"]), row["author"] or "") for row in rows]


def _rule_counts(store, repo_filter: str) -> dict[str, int]:
    sql = "SELECT rule_id, COUNT(*) AS n FROM commit_issue"
    params: list = []
    if repo_filter:
        sql += " WHERE repo LIKE ?"
        params.append("%" + repo_filter + "%")
    sql += " GROUP BY rule_id ORDER BY n DESC"
    with store.connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    return {row[0]: int(row[1]) for row in rows}


def _print_counts(title: str, counts: dict[str, int]) -> None:
    print(f"\n{title}")
    if not counts:
        print("  (无命中)")
        return
    for rule_id, count in sorted(counts.items(), key=lambda item: -item[1]):
        print(f"  {rule_id:<24} {count:>7}")


def main() -> int:
    args = _parse_args()
    if not (args.data_dir or os.environ.get("VSVSN_ADMIN_DATA")):
        print("缺少 --data-dir（或 VSVSN_ADMIN_DATA）", file=sys.stderr)
        return 2
    if not (args.repos_root or os.environ.get("VSVSN_REPOS_ROOT")):
        print("缺少 --repos-root（或 VSVSN_REPOS_ROOT）", file=sys.stderr)
        return 2

    _apply_env(args)
    import app as app_module  # noqa: E402  (import after env is set)
    import code_audit_rules  # noqa: E402
    import store  # noqa: E402

    store.init()
    since = args.since or store.get_audit_effective_from()
    targets = _target_revisions(store, since, args.repo, args.only_with_issues)
    if args.limit > 0:
        targets = targets[: args.limit]

    before = _rule_counts(store, args.repo)
    before_total = sum(before.values())
    print(f"数据目录：{os.environ.get('VSVSN_ADMIN_DATA')}")
    print(f"仓库根目录：{os.environ.get('VSVSN_REPOS_ROOT')}")
    print(f"基线日：{since}    目标提交：{len(targets)} 个"
          f"{'（dry-run，不落库）' if args.dry_run else ''}")
    _print_counts("重算前命中（按规则）", before)
    if args.dry_run:
        print(f"\n重算前合计：{before_total}")
        return 0
    if not targets:
        print("没有需要重算的提交（基线日之后没有已审计记录）")
        return 0

    failures: list[tuple[str, int, str]] = []
    changed_commits = 0
    old_by_key: dict[tuple[str, int], int] = {}
    with store.connect() as conn:
        rows = conn.execute("SELECT repo, revision, COUNT(*) AS n FROM commit_issue"
                            " GROUP BY repo, revision").fetchall()
        old_by_key = {(row["repo"], int(row["revision"])): int(row["n"])
                      for row in rows}

    for index, (repo, revision, author) in enumerate(targets, 1):
        try:
            snapshot, notes = app_module._audit_snapshot(repo, revision)
            findings = code_audit_rules.scan(snapshot)
            counts = store.upsert_commit_issues(repo, revision, author, findings,
                                                datetime.now().isoformat(timespec="seconds"))
        except Exception as exc:  # one bad revision must not stop the batch
            failures.append((repo, revision, str(exc)[:300]))
            print(f"[{index}/{len(targets)}] {repo}@r{revision} 失败：{exc}", file=sys.stderr)
            continue
        old_count = old_by_key.get((repo, revision), 0)
        if old_count != counts["total"]:
            changed_commits += 1
        if args.verbose:
            print(f"[{index}/{len(targets)}] {repo}@r{revision}: "
                  f"{old_count} -> {counts['total']} 条（P0 {counts['p0']} /"
                  f" P1 {counts['p1']} / P2 {counts['p2']}）")

    after = _rule_counts(store, args.repo)
    after_total = sum(after.values())
    _print_counts("重算后命中（按规则）", after)

    removed_rules = sorted(set(before) - set(after))
    added_rules = sorted(set(after) - set(before))
    print("\n规则变化：")
    for rule_id in removed_rules:
        print(f"  删除/归零  {rule_id}（原 {before[rule_id]} 条）")
    for rule_id in added_rules:
        print(f"  新增        {rule_id}（{after[rule_id]} 条）")
    for rule_id in sorted(set(before) & set(after)):
        delta = after[rule_id] - before[rule_id]
        if delta:
            print(f"  {rule_id:<24} {before[rule_id]:>7} -> {after[rule_id]:>7} "
                  f"({delta:+d})")
    print(f"\n命中合计：{before_total} -> {after_total}"
          f"（{after_total - before_total:+d}）")
    print(f"命中数发生变化的提交：{changed_commits} / {len(targets)}")
    if failures:
        print(f"\n失败 {len(failures)} 个提交：", file=sys.stderr)
        for repo, revision, error in failures[:20]:
            print(f"  {repo}@r{revision}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
