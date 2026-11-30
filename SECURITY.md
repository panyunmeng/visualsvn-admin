# 安全策略

## 报告方式

安全相关问题请通过 GitHub 仓库的 **Security → Report a vulnerability**（私密 Advisory）提交，不要开公开 issue，也不要在 issue 里贴真实仓库地址、账号、令牌或服务器信息。

## 响应预期

这是一个个人维护的开源项目，**不提供安全响应 SLA**。作者会尽力处理，但不承诺确认时间与修复时间。请自行评估在生产环境使用前是否需要独立审计。

## 部署建议（降低风险的最低要求）

- 控制台只监听 `127.0.0.1`，由 Apache 反代并强制 Basic 认证；不要把 8099 直接暴露到网络。
- 数据目录（`admin.db`、`console-token.txt`、`quality-llm.json`）放在应用目录之外，ACL 仅 SYSTEM 与 Administrators。
- 修改权限、账户等高危操作保留二次确认与审计；生产环境先用一台验收机演练安装与升级。
- 及时升级 VisualSVN Server 与 Python；本项目的安装器会在修改 `httpd.conf` 前备份。

## 不在范围内

- VisualSVN Server 自身的漏洞 —— 请报告给 VisualSVN Software Ltd.
- 由用户自备的 LLM 服务、反向代理、证书引起的问题。
