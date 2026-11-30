# 参与贡献

## 项目定位先说清楚

这是一个**个人作品**，以 MIT 许可「按现状」发布。欢迎 issue 与 pull request，但作者**不提供技术支持、不承诺响应时间、不保证修复**。提问前请先读 README、`docs/` 和已有 issue；能自己通过日志与代码定位的问题，请附上定位结论。

以下情况通常不会有回复：

- 环境准备、VisualSVN 安装与授权、网络/证书配置类问题；
- 未按本文步骤复现的问题；
- 要求定制功能或远程排障。

## 提交前

1. **跑测试**：`python tests\run_release_checks.py`。改到前端或安装器时，另需真实 VisualSVN 环境跑
   `--with-smoke --with-preview-live`。
2. **补回归测试**：修一个 bug 就在 `tests/` 里加断言，或扩展既有用例。只改代码不补测试的 PR 会被要求补上。
3. **别碰数据真值**：仓库、`htpasswd`、`groups.conf`、`VisualSVN-SvnAuthz.ini` 是 VisualSVN 的资产，
   改动必须走控制台既有接口，不要直接编辑或另建副本。
4. **`.ps1` 带 UTF-8 BOM**：Windows PowerShell 5.1 会把无 BOM 的 UTF-8 当 ANSI，中文注释可能吞掉引号。
5. **不提交**：`admin.db`、`console-token.txt`、任何密钥/令牌、备份、日志、`.corrupt-*`。

## 代码约定

- Python 3.12，后端不引入新依赖优先使用标准库与已 vendored 的包（见 `backend/vendor/`）。
- 前端是无构建步骤的 SPA，直接改 `webui/admin/` 下的文件即可，不引入打包器。
- 注释写「为什么」，不写「做了什么」；推导不出又查不到的事实（第三方行为、协议限制、踩坑原因）才留注释。
- 权限与安全的改动请在 PR 描述里写清影响面与回滚方式。

## 提交信息

中文，说清「改了什么 + 为什么」：

```
✨ feat(权限): 目录树授权支持组继承预览

原实现按用户逐个展开组，1000 个仓时要 40 s；改为按 (repo, path, group) 缓存后降到 1.2 s。
```

## 许可

提交即表示同意以 MIT 许可发布你的贡献。
