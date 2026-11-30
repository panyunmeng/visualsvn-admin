"""质量周报的 CSV 导出（作者维度 + 合计行）。

为什么用作者维度：周会要按人跟踪整改，页面 per_author 已有判定/低质量/低质量率；
CSV 把同一份聚合结果导出，避免"页面看一个数、导出另一个数"。

格式约定：UTF-8 BOM（Excel 直开）、csv 模块转义（作者名含逗号不串列）、
低质量率 None（样本 0）导出为空单元格而不是 0（0% 与"无数据"语义不同）。
"""

from __future__ import annotations

import csv
import io

HEADER = ["周", "作者", "判定数", "低质量数", "低质量率(%)", "样本充足"]
TOTAL_LABEL = "合计"


def _rate_text(value: object) -> str:
    if value is None:
        return ""
    try:
        return "%.1f" % float(value)
    except (TypeError, ValueError):
        return ""


def build(report: dict) -> str:
    """从 quality_report.aggregate/build 的结果生成 CSV 文本（含 BOM）。"""
    report = report or {}
    week = str(report.get("week_label") or "").strip()
    if not week:
        week = "%s ~ %s" % (report.get("week_start") or "", report.get("week_end") or "")
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(HEADER)

    rows = report.get("per_author")
    for item in (rows or []):
        if not isinstance(item, dict):
            continue
        judged = int(item.get("judged") or 0)
        low = int(item.get("low") or 0)
        writer.writerow([
            week,
            str(item.get("author") or ""),
            judged,
            low,
            _rate_text(item.get("judged_low_percent")),
            "是" if judged >= 10 else "否",
        ])

    totals = report.get("totals") or {}
    judged_total = int(totals.get("judged") or 0)
    writer.writerow([
        week,
        TOTAL_LABEL,
        judged_total,
        int(totals.get("low") or 0),
        _rate_text(totals.get("low_percent")),
        "是" if totals.get("sample_sufficient") else "否",
    ])
    return "\ufeff" + buffer.getvalue()


def filename(week_label: str) -> str:
    import datetime
    import re

    raw = str(week_label or "").strip()
    # 周标签形如 "2026-11-16 ~ 2026-11-22"：把分隔符统一成 _ 再删除其余不安全字符，
    # 保留可读的日期区间（早期版本直接删除 ~ 与空格，日期会粘成 2026-11-162026-11-22）
    raw = re.sub(r"[\s~]+", "_", raw)
    safe = re.sub(r"[^0-9A-Za-z_-]+", "", raw).strip("_")[:40] or "week"
    return f"quality-report-{safe}-{datetime.date.today().isoformat()}.csv"
