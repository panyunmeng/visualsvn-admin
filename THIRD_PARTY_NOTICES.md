# 第三方组件声明

本项目以 MIT 许可发布，但 `backend/vendor/` 下随附了若干 Python 包的发行文件，它们遵循各自的
许可。各包自带许可文本（位于 `backend/vendor/*.dist-info/` 内），以该文本为准。

| 组件 | 版本 | 许可 | 用途 |
| --- | --- | --- | --- |
| Flask | 3.1.3 | BSD-3-Clause | Web 框架 |
| Werkzeug | 3.1.9 | BSD-3-Clause | WSGI 工具 |
| Jinja2 | 3.1.6 | BSD-3-Clause | 模板 |
| itsdangerous | 2.2.0 | BSD-3-Clause | 签名 |
| click | 8.5.1 | BSD-3-Clause | CLI |
| blinker | 1.9.0 | MIT | 信号 |
| MarkupSafe | 3.0.4 | BSD-3-Clause | 转义 |
| waitress | 3.0.2 | ZPL-2.1 | WSGI 服务器 |
| bcrypt | 5.0.0 | Apache-2.0 | 口令哈希 |
| pypinyin | 0.55.0 | MIT | 拼音排序 |

## 未随仓库分发的组件

- **VisualSVN Server**：商业软件，本项目不分发其任何二进制或前端资源。安装与使用需你自行获得合法授权。
- **Subversion / Apache**：由 VisualSVN Server 自带，同样不由本项目分发。
- **VisualSVN 原生 WebUI 资源**（`WebUI/` 下的 JS/CSS/XSL/字体）：版权归 VisualSVN Software Ltd.，
  本项目不分发；NativeShell 只替换 `/!/` 入口与自有静态资源。

## 商标

VisualSVN 是 VisualSVN Software Ltd. 的商标。本项目与该公司无隶属或背书关系。
