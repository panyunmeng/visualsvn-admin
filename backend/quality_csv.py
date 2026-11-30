"""提交规范低质量/待复核明细的 CSV 导出。

用途：管理员把「低质量 + 待人工复核」明细带走做周会/整改跟踪；页面表格只给看，
导出必须与页面同一口径（同一个 `_build_quality_report` 结果），否则两边数字对不上。

格式约定：
* UTF-8 BOM：Excel 双击打开不乱码（公司同事仍以 Excel 为主）；
* 逗号分隔 + csv 模块转义：日志里带逗号/引号/换行都不能破坏列；
* 列固定，顺序见 HEADER；长文本截断到 MAX_TEXT，避免单格超过 Excel 上限。
"""

from __future__ import annotations

import csv
import io

HEADER = ["类别", "仓库", "修订", "作者", "时间", "判定来源", "模型", "仓库规则原因", "整改建议", "原始日志"]
MAX_TEXT = 600

CATEGORY_LOW = "低质量"
CATEGORY_UNKNOWN = "待人工复核"


def _clip(text: object, limit: int = MAX_TEXT) -> str:
    value = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    return value[:limit]


def _reason_text(item: dict) -> str:
    reasons = [str(reason) for reason in (item.get("reasons") or []) if reason]
    if reasons:
        return "；".join(reasons)
    problems = ((item.get("fields") or {}).get("problems") or [])
    titles = [str(problem.get("title") or problem.get("rule") or "") for problem in problems
              if isinstance(problem, dict)]
    titles = [title for title in titles if title]
    return "；".join(titles)


def _row(category: str, item: dict) -> list[str]:
    return [
        category,
        _clip(item.get("repo"), 200),
        str(item.get("revision") or ""),
        _clip(item.get("author"), 120),
        _clip(item.get("date"), 40),
        _clip(item.get("judged_by"), 40),
        _clip(item.get("model"), 80),
        _clip(_reason_text(item)),
        _clip(item.get("suggestion")),
        _clip(item.get("message")),
    ]


def build(low_items: list[dict] | None, unknown_items: list[dict] | None) -> str:
    """生成 CSV 文本（含 BOM）；空结果也返回只有表头的 CSV，便于确认导出成功。"""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(HEADER)
    for item in (low_items or []):
        if isinstance(item, dict):
            writer.writerow(_row(CATEGORY_LOW, item))
    for item in (unknown_items or []):
        if isinstance(item, dict):
            writer.writerow(_row(CATEGORY_UNKNOWN, item))
    return "\ufeff" + buffer.getvalue()


def filename(days: int) -> str:
    import datetime

    return f"commit-quality-{int(days)}d-{datetime.date.today().isoformat()}.csv"
