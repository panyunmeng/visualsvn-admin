# 环境与路径

项目只依赖两类位置：**仓库根**（VisualSVN 的 `SVNParentPath`，含 `htpasswd`、`groups.conf`、
每个仓的 `conf/`）与**数据目录**（控制台的 `admin.db`、token、备份、日志）。两者都可以用环境变量
指向任意路径，代码里不写死。

## 典型生产布局

| 项目 | 值 |
| --- | --- |
| 仓库根 | `D:\SVNRepo` |
| 模板根 | `D:\模板仓库`（可选，仅建库模板用） |
| 控制台入口 | `http://<主机>/!/#/info` |
| 仓库 URL | `http://<主机>/<repo>/`（根路径，不带 `/svn`） |
| VisualSVN | `C:\Program Files\VisualSVN Server` |
| 应用目录 | `C:\ProgramData\VisualSVN Server\vsadmin` |
| 数据目录 | `D:\VSAdminData` |
| 安装备份 | `D:\VSAdminBackup\<时间戳>\` |
| 控制台监听 | `127.0.0.1:8099`，不对外开放 |

仓库与数据放同一个非系统盘是实践建议，不是硬要求；但数据目录与仓库根不应放在
`C:\Program Files` 下（升级会被覆盖，ACL 也不允许普通服务账户写）。

## 源码开发布局

| 用途 | 路径 |
| --- | --- |
| 源码 | `<任意目录>\visualsvn-admin` |
| 数据目录 | 任意可写目录，`VSVSN_ADMIN_DATA` 指过去 |
| 仓库根 | 任意目录，里面按 VisualSVN 结构放 `htpasswd`、`groups.conf`、`<repo>/conf/` |
| 端口 | `VSVSN_ADMIN_PORT`（默认 `8099`；调试常用 `8100`） |

直连模式（`VSVSN_DIRECT_MODE=1`）跳过 Apache 与共享 token 校验，只用于本机调试，不要用到生产。

## Subversion 工具

默认取 `C:\Program Files\VisualSVN Server\bin` 下的 `svnadmin` / `svnlook` / `svn` / `openssl`。
不装 VisualSVN 也能开发：用 `VSVSN_SVNADMIN`、`VSVSN_SVNLOOK`、`VSVSN_SVN`、`VSVSN_OPENSSL`
指向任何 Subversion 发行版（TortoiseSVN 自带同一套），实测 1.14 可用。

## 验证机约定

发布前在一台**与生产同构但不连生产**的机器上完整安装一次：跑 `deploy/install.ps1`、`verify-install.ps1`
与冒烟套件。验证机上可以创建临时账号和测试仓库；生产上只允许只读检查。

## 不要做的事

- 不要在验证机之外的机器上跑会建账号、写审计的冒烟脚本。
- 不要把生产环境的 `admin.db`、`htpasswd`、仓库备份复制到开发机。
- 不要在脚本里写死盘符：安装器参数与环境变量已经覆盖了所有路径。
