# Telegram 手动执行 V2

此版本提供私聊指令、持久化预览、确认、一次性提交和状态查询。执行层是可选依赖 `ccxt==4.5.95`，需 Python 3.10+；现货监控仍可独立运行于原 Python 3.9 环境。开发验收不实际下单或提现。

## 命令

```
/buy binance ETH/USDT 0.01 bid1
/sell binance ETH/USDT 0.01 ask1
/buy hyperliquid HYPE/USDC 1 bid1
/transfer binance okx USDT 10 arbitrum
/transfer bybit okx USDT 10 arbitrum
/confirm 请求ID
/status 请求ID
/cancel 请求ID
```

数量以基础币为单位，不能写 all；买卖价格可以写明确数字或 bid1/ask1。预览将价格固定，确认不追价；只发送限价 maker 单，若会立即吃单则拒绝。`/cancel` 仅取消尚未提交的计划，不撤销交易所订单。已挂单在交易所界面管理。

支持进入现货交易预检的适配器：Binance、OKX、Bybit、Bitget、Gate、KuCoin、Kraken、Hyperliquid。执行最终取决于账户权限、适配器响应及当地可用性。未配置 API 的平台会明确拒绝，不借用其他平台的身份或报价。只允许 USDT/USDC 报价现货，不支持杠杆、永续、期权或链上 swap。Hyperliquid 使用主账户地址和 API agent 私钥，禁用 CCXT 的自动推荐码、builder 授权和 builder 费用动作。

跨所提现执行入口：Binance、OKX、Bybit、Bitget、Gate、KuCoin；仅 USDT，必须存在源/目标同链完整合约证据和唯一的本地地址路线。Kraken/Hyperliquid 提现尚未适配，不自动桥接。Gate 等接口缺少费用/限额时会阻止预检；不能把“适配器存在”理解为每条链均已可执行。

## 部署

```
python -m venv .venv-execution
# Windows
.venv-execution\Scripts\python.exe -m pip install -r requirements-execution.txt
.venv-execution\Scripts\python.exe -X utf8 -m funding_arbi.server --command-worker
```

Mac/Linux 使用 `.venv-execution/bin/python`。Windows 可用管理员 PowerShell 执行 `scripts/install-windows-task.ps1 -Commands` 注册独立 `RobinArbi-Commands` 开机任务，再 `Start-ScheduledTask -TaskName RobinArbi-Commands`。日志为 `data/logs/commands.log`，与行情监控任务互不替代。同一 Bot 只能有一个 getUpdates 指令接收器，不能同时启动旧版 telegram_transfer 接收器。

`.env` 必须有 TELEGRAM_BOT_TOKEN、私聊 TELEGRAM_CHAT_ID、TELEGRAM_OPERATOR_USER_ID，三者需与本人私聊匹配。指令不接受群聊、转发、Bot 代发或超过120秒的旧消息。Hyperliquid 写操作另需 `HYPERLIQUID_API_SECRET`（API agent 私钥），不能用资产主钱包私钥替代；仅查询无需这个密钥。

## 本地执行策略

将 `configs/execution_policy.example.json` 复制为 `data/execution_policy.json`。此文件被 Git 忽略，随服务器账户数据管理，不在 Telegram 中修改。

默认 `live=false`：允许生成计划和查询，拒绝真实提交。用户完成 API 交易权限及各路线检查后，手动将其改为 `true`，再发送新的指令生成计划并确认。改单时无需重启，策略变化会使旧计划不能确认；改回 false 即禁止后续提交。已提交的订单/提现不会因关闭开关撤回。

默认单笔订单名义额100（按报价币），转账数量100 USDT，每 UTC 日累计预算500。累计预算将 USDT/USDC 的数值作为保守管理额度相加，不是账户折算收益或稳定币汇率声明。预算包含手续费预留，已提交计划不因成交/撤单退还额度。数量需明确，交易精度不满足时拒绝，不静默改变数量。

路线例子（所有占位内容必须改为实测值；不要直接开启验证标记）：

```json
{
  "source": "bybit",
  "destination": "okx",
  "asset": "USDT",
  "chain": "arbitrum",
  "source_network": "ARBONE",
  "destination_network": "ARBONE",
  "contract": "完整且与双边元数据一致的合约地址",
  "address": "你在OKX查询到并已添加到Bybit提现白名单的地址",
  "tag": null,
  "max_fee": "0.3",
  "whitelist_verified": false,
  "travel_rule_verified": false
}
```

`source_network` / `destination_network` 是所安装 CCXT 返回的网络代码，须实查，不是任意链别名。路线在 preview 和 confirm 时都要与目标充值接口的网络、完整地址、memo 及双边完整合约重新核对。两个 verified 字段是用户在交易所界面完成检查后的本地确认，不是程序自动证明白名单或监管规则已满足。API 仍会最终校验提现资格。

Bybit 从 FUND 提现（feeType=1，总扣款语义），OKX/KuCoin 检查 funding 账户，Binance 从现货钱包提现。不会自动从其他账户划转资金。预览给出保守手续费预留和净到账下界，不能当作确定报价。Binance 另查 Travel Rule questionnaire requirements；需要额外问卷时阻止该路线。

## 提交与异常

每条指令绑定 chat/user/message，写入 SQLite `manual_actions`。确认前锁定计划、核对每日限额、重查余额与规则、校验有效期和策略未改变；写请求前持久化 SUBMITTING。网络层只开放当前动作的固定写路径，并在第一次写之前消耗一次性许可。附加授权、内部划转及写请求重试均被拒绝。

超时、响应不完整或拒绝无法区分时保守标为 UNKNOWN，阻止其他提交。`/status` 查到客户端ID或既有交易所ID匹配的记录才更新为 SUBMITTED；查不到不证明没提交。SUBMITTED 仅代表交易所已接收，真正成交/提现状态看 result.status，提现完成也不等于目标账户已入账。某些平台不回显客户端提现ID，未知结果需要人工核对，不能换请求ID重发。

CHECKING 表示确认前复查阶段。进程在此阶段崩溃时，接收器重启会将该计划变为 BLOCKED，要求重新预览；SUBMITTING/UNKNOWN 不会被清除，也不自动恢复执行。数据库、日志和配置应保留并备份，禁止删除记录绕过未知结果或每日额度。

当前不提供自动连续搬运、任意地址提现、内部资金划转、自动撤改单、目的地到账追踪或衍生品交易。各平台实盘成交与提现未在开发阶段验收，先以小额、逐笔确认的方式由操作者自行验证。

参考：[CCXT Manual](https://github.com/ccxt/ccxt/wiki/Manual)、[Hyperliquid CCXT FAQ](https://docs.ccxt.com/docs/faq)、[Binance 提现接口](https://developers.binance.com/en/docs/catalog/core-trading-wallet/api/rest-api/capital)。
