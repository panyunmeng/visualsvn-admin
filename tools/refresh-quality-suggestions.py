#!/usr/bin/env python
"""存量回填：给历史 rules 判定记录补 problems/template/改写示例（不重新判定）。

为什么单独脚本而不是 worker --refresh：
- worker 走 HTTP 待判队列，只能处理“未判定”的提交；存量记录已判定，worker 不会拉取；
- 本脚本直接、窄范围更新 ``commit_quality.fields/suggestion`` 两列，**不改 verdict/score/
  judged_by/judged_at**，不触发新判定、不调模型，失败可重跑（幂等）；
- 生产一次回填 1294 条 rules 记录，连接 SQLite 单进程写、默认串行，避免与后台索引抢锁。

用法（生产先 dry-run，再执行并留输出日志）：

    python tools/refresh-quality-suggestions.py --data-dir D:\\VSAdminData --dry-run
    python tools/refresh-quality-suggestions.py --data-dir D:\\VSAdminData --limit 2000

默认只处理 judged_by IN ('rules','rules-fallback','classifier-uncertain') 且 verdict='low'
的记录（rules 路径）；--all-rules 连 ok 记录也补 template（suggestion 仍为空）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="回填历史质量判定的整改建议（不重判）")
    parser.add_argument("--data-dir", default=os.environ.get("VSVSN_ADMIN_DATA", ""),
                        help="admin.db 所在目录（默认读环境变量 VSVSN_ADMIN_DATA）")
    parser.add_argument("--db", default="", help="直接指定 admin.db 路径（优先于 --data-dir）")
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少条（0=全部）")
    parser.add_argument("--since", default="", help="只处理 judged_at >= 该日期 YYYY-MM-DD")
    parser.add_argument("--dry-run", action="store_true", help="只输出样例与统计，不写库")
    parser.add_argument("--all-rules", action="store_true",
                        help="连 rules 判定的 ok 记录也补通用模板")
    parser.add_argument("--sample", type=int, default=5, help="dry-run 打印样例条数")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    db_path = args.db or (os.path.join(args.data_dir, "admin.db") if args.data_dir else "")
    if not db_path or not os.path.isfile(db_path):
        print("找不到 admin.db：请传 --data-dir 或 --db（生产路径 D:\\VSAdminData）", flush=True)
        return 2
    os.environ["VSVSN_ADMIN_DATA"] = os.path.dirname(os.path.abspath(db_path))
    sys.path.insert(0, str(BACKEND))
    import commit_quality
    import store

    fields_sql = "SELECT q.repo, q.revision, q.verdict, q.judged_by, q.fields, q.suggestion,"
    fields_sql += " q.judged_at, COALESCE(c.message, '') AS message, COALESCE(c.paths, '') AS paths"
    fields_sql += " FROM commit_quality q LEFT JOIN commits c"
    fields_sql += " ON c.repo = q.repo AND c.revision = q.revision"
    where = ["q.judged_by IN ('rules', 'rules-fallback', 'classifier-uncertain')"]
    params: list = []
    if not args.all_rules:
        where.append("q.verdict = 'low'")
    if args.since:
        where.append("q.judged_at >= ?")
        params.append(str(args.since))
    sql = fields_sql + " WHERE " + " AND ".join(where) + " ORDER BY q.judged_at DESC"
    if args.limit and args.limit > 0:
        sql += " LIMIT ?"
        params.append(int(args.limit))
    with store.connect() as conn:
        rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
    print("待回填 rules 记录：%d 条%s" % (len(rows), "（dry-run）" if args.dry_run else ""),
          flush=True)
    started = time.time()
    updated = 0
    skipped = 0
    samples = []
    pending_updates: list[tuple[str, str, str, int]] = []
    for row in rows:
        rules = commit_quality.evaluate_rules(row.get("message") or "",
                                              row.get("paths") or "").get("rules") or []
        plan = commit_quality.improve_plan(row.get("message") or "", row.get("paths") or "",
                                            rules, row.get("repo") or "")
        try:
            fields = json.loads(row.get("fields") or "{}")
        except (TypeError, ValueError):
            fields = {}
        if not isinstance(fields, dict):
            fields = {}
        changed = False
        if plan.get("problems") and fields.get("problems") != plan["problems"]:
            fields["problems"] = plan["problems"]
            changed = True
        if not fields.get("template"):
            fields["template"] = plan.get("template") or ""
            changed = True
        suggestion = row.get("suggestion") or ""
        if not suggestion and plan.get("suggestion"):
            suggestion = plan["suggestion"]
            changed = True
        if not changed:
            skipped += 1
            continue
        if len(samples) < max(0, args.sample):
            samples.append({"repo": row.get("repo"), "revision": row.get("revision"),
                            "message": (row.get("message") or "")[:60],
                            "problems": [item.get("rule") for item in plan.get("problems") or []],
                            "suggestion": suggestion})
        if not args.dry_run:
            pending_updates.append((json.dumps(fields, ensure_ascii=False), suggestion,
                                    str(row.get("repo") or ""), int(row.get("revision") or 0)))
        updated += 1
        if not args.dry_run and len(pending_updates) >= 200:
            with store.connect() as conn:
                conn.executemany("UPDATE commit_quality SET fields=?, suggestion=?"
                                 " WHERE repo=? AND revision=?", pending_updates)
            pending_updates = []
    if pending_updates and not args.dry_run:
        with store.connect() as conn:
            conn.executemany("UPDATE commit_quality SET fields=?, suggestion=?"
                             " WHERE repo=? AND revision=?", pending_updates)
    elapsed = time.time() - started
    print("完成：更新 %d 条，跳过 %d 条，耗时 %.2fs" % (updated, skipped, elapsed), flush=True)
    for sample in samples:
        print(json.dumps(sample, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
