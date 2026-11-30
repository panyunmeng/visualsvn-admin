"""质量周报聚合（rc25）：纯函数 + 快照幂等；只读复用 commit_quality/申诉/豁免表。

口径见 docs/quality-report-design.md：7 天/周窗口、样本 <10 不显示百分比、误报率分母 0 显示 —。
"""
from __future__ import annotations

import json
import time
from datetime import date, datetime, timedelta

import store

WEEKDAY_MONDAY = 0
MIN_SAMPLE = 10


def parse_day(value: str) -> date:
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def week_start_of(day: date) -> date:
    return day - timedelta(days=(day.weekday() - WEEKDAY_MONDAY) % 7)


def week_bounds(week: str = "this", now: datetime | None = None) -> tuple[date, date, str]:
    """返回 (start_monday, end_monday_exclusive, label)。支持 this/last/YYYY-MM-DD。"""
    now = now or datetime.now()
    key = str(week or "this").strip().lower()
    if key in ("", "this", "current", "本周"):
        current = week_start_of(now.date())
    elif key in ("last", "prev", "上一周", "上周"):
        current = week_start_of(now.date()) - timedelta(days=7)
    else:
        current = week_start_of(parse_day(key))
    return current, current + timedelta(days=7), current.isoformat()


def window_iso(start: date, end: date) -> tuple[str, str]:
    return (start.isoformat() + "T00:00:00", end.isoformat() + "T00:00:00")


def pct(part: int, whole: int) -> float | None:
    if not whole:
        return None
    return round(part / whole * 100.0, 1)


def low_percent(low: int, judged: int) -> float | None:
    if judged < MIN_SAMPLE:
        return None
    return pct(low, judged)


def rate(part: int, whole: int) -> float | None:
    """分母 0 一律 null（页面显示 —，不显示 0%）。"""
    if not whole:
        return None
    return round(part / whole * 100.0, 1)


def _load_quality(start: date, end: date) -> list[dict]:
    start_iso, end_iso = window_iso(start, end)
    rows = store.quality_rows_between(start_iso, end_iso)
    wiped = store.quality_wipe_keys()
    waived = store.waived_commit_keys()
    return [row for row in rows
            if (row["repo"], int(row["revision"])) not in wiped
            and (row["repo"], int(row["revision"])) not in waived]


def _load_issues(start: date, end: date) -> list[dict]:
    start_iso, end_iso = window_iso(start, end)
    return store.commit_issues_between(start_iso, end_iso)


def _load_appeals() -> list[dict]:
    return store.quality_appeals(limit=100000)


def _retired_rule_ids() -> dict[str, str]:
    """当前上报里必须排除的退役规则 id → 取代它的规则 id。

    历史 commit_issues 行不会随规则改名/收窄而删除：``binary-in-wrong-dir`` 收窄成
    ``binary-in-source`` 后，旧行仍在库里，按 id 聚合会把「二进制放错目录」继续当成
    P1 问题（生产 2026-11-28 周报里就挂着 187 条）。退役规则只计入 retired_issues，
    不再进 per_rule 与问题总数。
    """
    try:
        import code_audit_rules
        return dict(code_audit_rules.RETIRED_RULE_IDS)
    except Exception:
        return {}


def _within(value: str, start: date, end: date) -> bool:
    if not value:
        return False
    try:
        stamp = parse_day(value)
    except ValueError:
        return False
    return start <= stamp < end


def _pending_total() -> int:
    wiped = store.quality_wipe_keys()
    waived = store.waived_commit_keys()
    total = 0
    for row in store.quality_rows_between("0000", "9999"):
        key = (row["repo"], int(row["revision"]))
        if row.get("verdict") == "low" and key not in wiped and key not in waived:
            total += 1
    return total


def aggregate(start: date, end: date) -> dict:
    """窗口内聚合（纯计算；输入=store 读取的只读行）。"""
    quality = _load_quality(start, end)
    issues = _load_issues(start, end)
    appeals = _load_appeals()
    judged = len(quality)
    low_rows = [row for row in quality if row.get("verdict") == "low"]
    low = len(low_rows)
    authors: dict[str, dict] = {}
    for row in quality:
        author = row.get("author") or "（未知作者）"
        entry = authors.setdefault(author, {"author": author, "judged": 0, "low": 0,
                                            "judged_low_percent": None})
        entry["judged"] += 1
        if row.get("verdict") == "low":
            entry["low"] += 1
    for entry in authors.values():
        entry["judged_low_percent"] = low_percent(entry["low"], entry["judged"])
    author_list = sorted(authors.values(), key=lambda item: (-item["low"], item["author"]))
    retired_rules_map = _retired_rule_ids()
    rules: dict[str, dict] = {}
    retired: dict[str, dict] = {}
    for issue in issues:
        rule_id = str(issue.get("rule_id") or "")
        if not rule_id:
            continue
        severity = str(issue.get("severity") or "")
        if rule_id in retired_rules_map:
            entry = retired.setdefault(rule_id, {"rule_id": rule_id, "count": 0,
                                                 "severity": severity,
                                                 "replaced_by": retired_rules_map[rule_id]})
            entry["count"] += 1
            continue
        entry = rules.setdefault(rule_id, {"rule_id": rule_id, "count": 0,
                                           "severity": severity})
        entry["count"] += 1
    rule_list = sorted(rules.values(), key=lambda item: (-item["count"], item["rule_id"]))
    retired_list = sorted(retired.values(), key=lambda item: (-item["count"], item["rule_id"]))

    submitted = [item for item in appeals if _within(item.get("created_at") or "", start, end)]
    handled = [item for item in appeals if _within(item.get("decided_at") or "", start, end)]
    waived = [item for item in handled if item.get("state") == "waived"]
    rejected = [item for item in handled if item.get("state") == "rejected"]
    submitted_handled = [item for item in submitted
                         if item.get("state") in ("waived", "rejected")]
    return {
        "week_start": start.isoformat(), "week_end": end.isoformat(),
        "week_label": "%s ~ %s" % (start.isoformat(), (end - timedelta(days=1)).isoformat()),
        "totals": {
            "judged": judged, "low": low,
            "low_percent": low_percent(low, judged),
            "sample_sufficient": judged >= MIN_SAMPLE,
            "pending_total": _pending_total(),
            "pending_added": low,
            "false_positive_rate": rate(len(waived), len(handled)),
            "appeal_submitted": len(submitted),
            "appeal_handled": len(handled),
            "appeal_handled_rate": rate(len(submitted_handled), len(submitted)),
            "appeal_waived": len(waived), "appeal_rejected": len(rejected),
            "retired_issues": sum(item["count"] for item in retired_list),
        },
        "per_author": author_list[:20],
        "per_rule": rule_list[:10],
        "retired_rules": retired_list[:10],
        "generated_at": store.now(),
        "source": "live",
    }


def _previous(start: date) -> tuple[date, date]:
    return start - timedelta(days=7), start


def compare(report: dict) -> dict:
    start = parse_day(report["week_start"])
    end = parse_day(report["week_end"])
    prev_start, prev_end = _previous(start)
    prev = aggregate(prev_start, prev_end)
    totals = report["totals"]
    prev_totals = prev["totals"]
    return {
        "previous": {"week_start": prev["week_start"], "week_end": prev["week_end"],
                     "low": prev_totals["low"], "judged": prev_totals["judged"],
                     "low_percent": prev_totals["low_percent"]},
        "low_delta": totals["low"] - prev_totals["low"],
        "judged_delta": totals["judged"] - prev_totals["judged"],
        "low_percent_delta": (None if totals["low_percent"] is None
                              or prev_totals["low_percent"] is None
                              else round(totals["low_percent"] - prev_totals["low_percent"], 1)),
        "pending_delta": totals["pending_added"] - prev_totals["pending_added"],
    }


def build(week: str = "this", now: datetime | None = None) -> dict:
    start, end, _label = week_bounds(week, now)
    report = aggregate(start, end)
    report["comparison"] = compare(report)
    snapshot = store.quality_snapshot(start.isoformat())
    if snapshot:
        report["source"] = "snapshot"
        report["snapshot_generated_at"] = snapshot.get("generated_at") or ""
    return report


def generate(week: str = "last", now: datetime | None = None) -> dict:
    """生成/覆盖指定周快照（幂等：同周 REPLACE）。"""
    start, end, _label = week_bounds(week, now)
    report = aggregate(start, end)
    report.pop("comparison", None)
    payload = {
        "week_start": start.isoformat(), "week_end": end.isoformat(),
        "totals_json": json.dumps(report["totals"], ensure_ascii=False),
        "per_author_json": json.dumps(report["per_author"], ensure_ascii=False),
        "per_rule_json": json.dumps(report["per_rule"], ensure_ascii=False),
        "generated_at": report["generated_at"],
    }
    store.upsert_quality_snapshot(**payload)
    return {"week_start": start.isoformat(), "week_end": end.isoformat(),
            "totals": report["totals"], "per_author": report["per_author"],
            "per_rule": report["per_rule"], "generated_at": report["generated_at"],
            "source": "generated"}


def home_summary(now: datetime | None = None) -> dict:
    start, end, _label = week_bounds("this", now)
    report = aggregate(start, end)
    report["comparison"] = compare(report)
    totals = report["totals"]
    return {"week_start": report["week_start"], "week_end": report["week_end"],
            "low": totals["low"], "judged": totals["judged"],
            "low_percent": totals["low_percent"],
            "pending_total": totals["pending_total"],
            "pending_added": totals["pending_added"],
            "false_positive_rate": totals["false_positive_rate"],
            "trend": report["comparison"]["low_delta"],
            "source": report["source"]}


def my_pending(author: str, limit: int = 3) -> dict:
    wiped = store.quality_wipe_keys()
    waived = store.waived_commit_keys()
    rows = [row for row in store.quality_rows_between("0000", "9999")
            if row.get("verdict") == "low"
            and (row.get("author") or "") == author
            and (row["repo"], int(row["revision"])) not in wiped
            and (row["repo"], int(row["revision"])) not in waived]
    rows.sort(key=lambda item: item.get("judged_at") or "", reverse=True)
    issues = store.commit_issues_for_commits(
        [(row["repo"], int(row["revision"])) for row in rows[: max(1, int(limit))]])
    issue_map: dict[tuple[str, int], list[dict]] = {}
    for issue in issues:
        issue_map.setdefault((issue["repo"], int(issue["revision"])), []).append(issue)
    items = []
    for row in rows[: max(1, int(limit))]:
        key = (row["repo"], int(row["revision"]))
        items.append({
            "repo": row["repo"], "revision": int(row["revision"]),
            "judged_at": row.get("judged_at") or "",
            "reasons": row.get("reasons") or "[]",
            "rules": sorted({str(issue.get("rule_id") or "")
                             for issue in issue_map.get(key, []) if issue.get("rule_id")}),
        })
    return {"count": len(rows), "items": items}


# ------------------------------------------------------------- 后台生成 --
def loop_generate(now: datetime | None = None) -> str:
    """周一 0 点生成上一周快照；返回 generated/skip。幂等由 week_start 主键保证。"""
    now = now or datetime.now()
    if now.weekday() != WEEKDAY_MONDAY:
        return "skip-not-monday"
    start, _end, _label = week_bounds("last", now)
    if store.quality_snapshot(start.isoformat()):
        return "skip-exists"
    generate("last", now)
    return "generated"


def loop() -> None:
    time.sleep(60)
    while True:
        try:
            if store.get_meta("quality_report_bootstrap", "") != "1":
                generate("last")
                store.set_meta("quality_report_bootstrap", "1")
            loop_generate()
        except Exception:
            import logging

            logging.exception("quality report loop failed")
        time.sleep(3600)
