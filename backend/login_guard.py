"""登录失败统计（纯函数，便于回归）。

为什么单独成模块（2026-11-27 生产复盘的结论）：

* SVN 客户端（TortoiseSVN/svn CLI）每次访问会先发**不带凭据的 OPTIONS 探测**，
  Apache 回 401 挑战，客户端再带凭据重试。生产 svn_access 里 3306 条 401 中
  **3209 条是 OPTIONS**（97%），用户名全为空——它们不是"密码错"；
  真正的凭据错误（能解析出用户名）全库只有 31 条。
* 旧实现把 OPTIONS 401 也计入失败，且用户名空时按 IP 建桶，于是任何一台机器
  正常浏览/刷新 SVN 15 分钟就能攒 30+ 条挑战 401 → 给每个 IP 各报一次
  「登录失败激增」，形成告警风暴（用户 2026-11-27 反馈的 4 条通知）。

现在的口径：
1. 只把**带用户名的 401** 当作账号爆破信号（按账号聚合）；
2. 一个来源 IP 对 **>=5 个不同账号** 持续 401 才算撞库；
3. 不带用户名的 401 仅统计 **非 OPTIONS** 方法，且阈值提高到
   max(200, threshold*5)，单独报「未认证探测」——正常客户端挑战不会命中。
"""

from __future__ import annotations

from dataclasses import dataclass, field

DEFAULT_MINUTES = 15
DEFAULT_THRESHOLD = 30
SPRAY_MIN_ACCOUNTS = 5
UNAUTH_MIN = 200
UNAUTH_FACTOR = 5


@dataclass
class Bucket:
    key: str
    kind: str
    failures: int = 0
    ips: set[str] = field(default_factory=set)
    accounts: set[str] = field(default_factory=set)
    last: str = ""


def _finding(key: str, kind: str, failures: int, ips: list[str], last: str) -> dict:
    return {"key": key, "kind": kind, "failures": failures, "ips": ips[:5], "last": last}


def aggregate(console_rows, svn_rows, minutes: int = DEFAULT_MINUTES,
              threshold: int = DEFAULT_THRESHOLD) -> list[dict]:
    """把原始失败行聚合成告警 findings（不发送告警、不写库，纯计算）。"""
    accounts: dict[str, Bucket] = {}
    ip_accounts: dict[str, Bucket] = {}
    unauth: dict[str, Bucket] = {}
    unauth_threshold = max(UNAUTH_MIN, int(threshold) * UNAUTH_FACTOR)

    def note_ip_failure(ip: str, key: str) -> None:
        if not ip:
            return
        bucket = ip_accounts.setdefault(ip, Bucket(key=ip, kind="distributed"))
        bucket.failures += 1
        if key:
            bucket.accounts.add(key)

    # 控制台登录失败（audit.login-failed）：actor 是尝试的账号名；没有账号名时退化为 IP
    for row in console_rows or []:
        actor = str(row.get("actor") or "").strip()
        ip = str(row.get("ip") or "").strip()
        if ip in ("127.0.0.1", "::1"):
            continue
        key = actor or ip
        if not key:
            continue
        bucket = accounts.setdefault(key, Bucket(key=key, kind="console"))
        bucket.failures += 1
        if ip:
            bucket.ips.add(ip)
            note_ip_failure(ip, key)
        bucket.last = max(bucket.last, str(row.get("ts") or ""))

    # SVN 访问日志 401：OPTIONS 是未带凭据的探测（挑战），不是密码错误，直接排除
    for row in svn_rows or []:
        username = str(row.get("username") or "").strip()
        ip = str(row.get("ip") or "").strip()
        method = str(row.get("method") or "").upper()
        failures = int(row.get("failures") or 0)
        last = str(row.get("last_ts") or "")
        if ip in ("127.0.0.1", "::1"):
            continue
        if method == "OPTIONS":
            continue
        if username:
            bucket = accounts.setdefault(username, Bucket(key=username, kind="svn"))
            bucket.failures += failures
            if ip:
                bucket.ips.add(ip)
            bucket.last = max(bucket.last, last)
            for _ in range(failures):
                note_ip_failure(ip, username)
            continue
        # 无用户名、非 OPTIONS：可能是脚本探测；单独按 IP 统计，阈值更高
        if not ip:
            continue
        bucket = unauth.setdefault(ip, Bucket(key="ip:" + ip, kind="unauthenticated"))
        bucket.failures += failures
        bucket.ips.add(ip)
        bucket.last = max(bucket.last, last)

    findings: list[dict] = []
    for bucket in accounts.values():
        if bucket.failures < threshold:
            continue
        findings.append(_finding(bucket.key, bucket.kind, bucket.failures,
                                 sorted(ip for ip in bucket.ips if ip), bucket.last))
    for ip, bucket in ip_accounts.items():
        if bucket.failures < threshold or len(bucket.accounts) < SPRAY_MIN_ACCOUNTS:
            continue
        findings.append(_finding("ip:" + ip, "distributed", bucket.failures, [ip], bucket.last))
    for ip, bucket in unauth.items():
        if bucket.failures < unauth_threshold:
            continue
        findings.append(_finding("ip:" + ip, "unauthenticated", bucket.failures, [ip], bucket.last))
    return findings


def counts(console_rows, svn_rows) -> dict:
    """可信失败次数：OPTIONS 401 是未带凭据的挑战，不算失败。

    页面/概览上"15 分钟失败认证 N 次"必须与告警判定同一口径，否则会重新分裂成
    "数字按旧口径涨、告警按新口径不报"或反之。2026-11-27 生产概览的
    「15 分钟内失败认证 N 次，疑似暴力破解」仍是旧口径（status>=400 全算），
    一天报了 22 条，本条函数是统一入口。
    """
    console = len(list(console_rows or []))
    svn_total = 0
    svn_credible = 0
    for row in svn_rows or []:
        failures = int(row.get("failures") or 0)
        svn_total += failures
        if str(row.get("method") or "").upper() == "OPTIONS":
            continue
        svn_credible += failures
    return {"console": console, "svn": svn_credible,
            "excluded_options": svn_total - svn_credible,
            "total": console + svn_credible}


def message_for(finding: dict, minutes: int = DEFAULT_MINUTES) -> str:
    """告警正文（与旧版文案保持同一风格，便于老通知可读）。"""
    kind = finding.get("kind")
    key = str(finding.get("key") or "")
    failures = int(finding.get("failures") or 0)
    ips = ", ".join(finding.get("ips") or []) or "-"
    if kind == "distributed":
        ip = ips.split(",")[0].strip()
        # 撞库 finding 的 key 是 "ip:1.2.3.4"，这里只报来源
        return (f"疑似撞库：来源 {ip} 在 {minutes} 分钟内对多个账号"
                f"失败 {failures} 次（来源 {ips}）")
    if kind == "unauthenticated":
        return (f"疑似未认证探测：来源 {ips} 在 {minutes} 分钟内 401 失败 {failures} 次"
                f"（无有效用户名，非 SVN 客户端 OPTIONS 挑战）")
    return (f"疑似持续爆破：{key} 在 {minutes} 分钟内失败 {failures} 次"
            f"（{kind}，来源 {ips}）")
