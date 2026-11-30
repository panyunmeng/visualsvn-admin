"""设置中心：把「原来只能安装时定」的可运行期项搬到 Web（阈值/保留/路径只读）。

只收录满足两点的项：① 运行期读取、改完不需要重装服务；② 有明确上下界，写错会立刻
可见。安装期事实（程序目录、数据目录、仓库根、模板目录、SVN 根、端口、计划任务账户）
不在可写范围，只读展示并说明为什么——改它们要迁移数据或重装服务，不属于「设置」。
"""
from __future__ import annotations

import json
import os

import config
import store

META_PREFIX = "settings:"

# key, 分组, 标签, 说明, 默认值, 最小值, 最大值, 单位
FIELDS = (
    ("disk_warn_percent", "告警阈值", "磁盘占用提醒线", "占用率达到即告警（warn）", 75, 50, 99, "%"),
    ("disk_danger_percent", "告警阈值", "磁盘占用危险线", "占用率达到即告警（danger）", 85, 51, 100, "%"),
    ("disk_floor_gb", "告警阈值", "磁盘余量硬下限", "低于该空闲量判 danger（防临时文件写满）", 1, 0, 500, "GB"),
    ("backup_fresh_days", "备份与门禁", "备份新鲜期", "启用策略覆盖的仓库在该天数内有备份才算新鲜", 2, 1, 30, "天"),
    ("backup_integrity_days", "备份与门禁", "完整性校验时效", "最近一次校验通过在该天数内才判定通过", 8, 1, 90, "天"),
    ("drill_fresh_days", "备份与门禁", "恢复演练时效", "开启演练的策略在该天数内有通过演练", 45, 1, 365, "天"),
    ("notices_keep_days", "保留策略", "通知保留天数", "维护任务清理已读通知的天数", 90, 7, 730, "天"),
    ("backup_keep_count", "保留策略", "仓库备份保留份数", "默认保留份数（策略未单独设置时）", 10, 1, 200, "份"),
    ("backup_keep_days", "保留策略", "仓库备份保留天数", "0 = 只按份数保留", 0, 0, 3650, "天"),
)
FIELD_BY_KEY = {row[0]: row for row in FIELDS}


def _meta_key(key: str) -> str:
    return META_PREFIX + key


def get_int(key: str, default: int | None = None) -> int:
    """读取整型设置；meta 缺失/损坏时回退默认值（调用方无需容错）。"""
    row = FIELD_BY_KEY.get(key)
    fallback = row[4] if default is None and row else (default if default is not None else 0)
    try:
        raw = store.get_meta(_meta_key(key), "")
        return int(str(raw).strip()) if str(raw).strip() else int(fallback)
    except (TypeError, ValueError):
        return int(fallback)


def install_info() -> dict:
    """安装期事实：只读展示，改它们要迁移数据或重装服务。"""
    install_root = os.environ.get("VSVSN_INSTALL_ROOT") or _default_install_root()
    return {
        "version": _read_version(install_root),
        "install_root": install_root,
        "data_dir": config.DATA_DIR,
        "repos_root": config.REPOS_ROOT,
        "template_dirs": list(getattr(config, "TEMPLATE_DIRS", []) or []),
        "svn_root": getattr(config, "VS_ROOT", ""),
        "repos_url_prefix": getattr(config, "REPO_URL_PREFIX", ""),
        "console_port": getattr(config, "PORT", 0),
        "readonly_reason": ("数据目录/仓库根/模板目录/端口由安装器写入服务配置；"
                            "修改需要迁移数据或重装服务，不在设置页开放。"),
    }


def _default_install_root() -> str:
    """程序目录 = backend 的上一层（安装后是 C:\\ProgramData\\VisualSVN Server\\vsadmin）。"""
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.dirname(here)


def _read_version(install_root: str) -> str:
    path = os.path.join(install_root, "VERSION") if install_root else ""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def read_all() -> dict:
    groups: dict[str, list] = {}
    values = {}
    for key, group, label, desc, default, low, high, unit in FIELDS:
        value = get_int(key)
        values[key] = value
        groups.setdefault(group, []).append({
            "key": key, "label": label, "description": desc,
            "default": default, "min": low, "max": high, "unit": unit,
            "value": value,
        })
    return {
        "fields": values,
        "groups": [{"name": name, "fields": rows} for name, rows in groups.items()],
        "install": install_info(),
        "meta_prefix": META_PREFIX,
        "updated_at": store.get_meta("settings:updated_at", "") or "",
    }


def update(payload: dict) -> dict:
    """校验并写入整型设置；未知 key 直接拒绝，越界给出上下界。"""
    payload = payload or {}
    changed = {}
    for key, value in payload.items():
        row = FIELD_BY_KEY.get(str(key))
        if not row:
            raise ValueError("未知设置项：" + str(key))
        _k, _g, label, _d, _default, low, high, unit = row
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise ValueError(label + " 必须是整数") from None
        if number < low or number > high:
            raise ValueError("%s 需在 %d~%d %s" % (label, low, high, unit))
        changed[key] = number
    if not changed:
        raise ValueError("没有需要保存的设置项")
    # 交叉校验：danger 线必须高于 warn 线，否则同一块盘会同时命中两档。
    warn = changed.get("disk_warn_percent", get_int("disk_warn_percent"))
    danger = changed.get("disk_danger_percent", get_int("disk_danger_percent"))
    if danger <= warn:
        raise ValueError("磁盘危险线必须高于提醒线")
    for key, number in changed.items():
        store.set_meta(_meta_key(key), str(number))
    store.set_meta("settings:updated_at", store.now())
    store.audit("system", "settings", "update",
                ",".join("%s=%s" % (key, value) for key, value in sorted(changed.items())))
    return read_all()
