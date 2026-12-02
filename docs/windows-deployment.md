# Windows Server 部署（只读现货监控）

此方案仅启动现货扫描和 Telegram 通知，不启动下单、提现或 Telegram 指令接收器。使用 Python 标准库，无需额外 pip 依赖。

## 1. 下载与配置

安装 Git 和 Python（示例使用 Python 3.12；为所有用户安装，使 SYSTEM 也能访问解释器）。在服务器 PowerShell 中运行：

```powershell
git clone https://github.com/roxx123123/robinArbi.git C:\apps\robinArbi
cd C:\apps\robinArbi
py -3.12 -m venv .venv
Copy-Item .env.example .env
notepad .env
```

已有 `.env` 时不要再次执行 Copy-Item。填写 Telegram 和需要的交易所只读 API；监控无需钱包私钥或交易/提现权限。交易所 API 的 IP 白名单要允许服务器出口 IP。私有仓库克隆需先完成 GitHub 身份认证，勿把访问令牌写进仓库 URL。

项目目录应位于本机磁盘，管理员和 SYSTEM 可读写，普通用户不应有修改代码、`.env` 或读取账户日志的权限。下文任务使用 SYSTEM 运行，因此不要放在其他普通用户可写的共享目录。任务不会继承远程桌面终端临时设置的环境变量；凭据使用项目 `.env`，且系统环境变量仍优先。

## 2. 首次验收

```powershell
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -X utf8 -u -m funding_arbi.spot_monitor --rounds 1 --telegram
```

第二条会真实发送监控通知，但不会交易。确认账户/API 覆盖及 Telegram 三部分消息；不要只看进程是否运行。服务器需要访问交易所和 Telegram 的 HTTPS 接口，并保持系统时间同步。运行一轮失败时先检查控制台原因，不要直接安装任务掩盖错误。

## 3. 安装后台开机任务

以管理员身份打开 PowerShell，进入项目目录：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\install-windows-task.ps1
Start-ScheduledTask -TaskName 'RobinArbi-Monitor'
```

ExecutionPolicy 参数仅作用于此进程，不永久更改系统策略。脚本注册任务但不自动启动；同名任务存在会拒绝覆盖。任务使用固定虚拟环境、项目工作目录和 UTF-8，在开机后以 SYSTEM 身份运行，无需用户登录，不受远程桌面断开或注销影响。异常退出按一分钟间隔尝试重启，最多 999 次；取消默认执行时长限制，并阻止重复任务实例。

服务器仍需保持开机且不休眠，脚本不会修改电源设置。不要同时在 Mac 和服务器运行同一套通知，以免重复提醒；验收后在 Mac 原终端 Ctrl+C 停止旧进程。

## 4. 日志、状态与维护

```powershell
Get-ScheduledTask -TaskName 'RobinArbi-Monitor' | Select-Object TaskName,State
Get-ScheduledTaskInfo -TaskName 'RobinArbi-Monitor'
Get-Content .\data\logs\monitor.log -Encoding UTF8 -Tail 60 -Wait
Get-Item .\data\spot_monitor_report.json | Select-Object LastWriteTime,Length
```

服务器入口 `python -X utf8 -u -m funding_arbi.server --telegram` 自动切换到项目根目录。输出写入 UTF-8 滚动日志，每份约 5 MiB，保留五份备份（总计约 30 MiB，单条超大记录可能超出）。日志包含账户价值和行情，请按账户资料管理。异常终止只记异常类型，避免原始异常 URL 泄露密钥；需要更细排查时先停止任务，再以前台监控命令复现。

健康判断要同时看报告修改时间和 Telegram 实际到达时间，任务 Running 不代表采集/发送成功。五分钟汇总在扫描结束时检查，不保证精确每 300 秒送达；网络变慢会推迟。本版本自动恢复覆盖进程异常退出，不包含进程卡死看门狗或外部断线报警。滚动日志不限制 SQLite 大小，数据库仍按原规则保留扫描记录、长期保留报警审计。

停止、更新、重新启动：

```powershell
Stop-ScheduledTask -TaskName 'RobinArbi-Monitor'
# 确认任务已不再 Running 后更新
git pull --ff-only
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -v
# 确认测试通过后启动
Start-ScheduledTask -TaskName 'RobinArbi-Monitor'
```

任务停止属于强制终止，SQLite 下次打开会恢复事务。备份数据库时先停任务，复制整个 data 目录（包含可能存在的 WAL 文件），不要仅复制运行中的 sqlite3 主文件。代码更新不覆盖被 Git 忽略的 `.env` 和 data。

卸载任务（保留代码和数据）：

```powershell
Stop-ScheduledTask -TaskName 'RobinArbi-Monitor'
Unregister-ScheduledTask -TaskName 'RobinArbi-Monitor' -Confirm:$false
```

## 验证范围

新增服务器入口测试覆盖工作目录、中文日志、异常脱敏和重复进程阻止。GitHub Actions 配置 Windows/Linux × Python 3.9/3.12 测试矩阵，并检查 PowerShell 脚本语法。Mac 本地与 Windows Server 2016（Python 3.9.13）实机均通过 183 项测试。2026-12-02 已在服务器 C:\apps\robinArbi 完成部署、账户查询和计划任务启动验证；未重启服务器测试开机恢复。Windows PowerShell 5.1 读取 UTF-8 日志或 JSON 时需显式指定 `-Encoding UTF8`，否则中文可能乱码，JSON 解析也可能失败。

任务参数依据：[Microsoft New-ScheduledTaskSettingsSet](https://learn.microsoft.com/en-us/powershell/module/scheduledtasks/new-scheduledtasksettingsset)。
