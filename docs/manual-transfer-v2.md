# V2：Telegram 手动跨所转账

## 当前开发状态（更新）

已实现独立 Telegram 长轮询收件进程和 Binance → OKX 只读预检。尚未实现提现、账户划转、确认执行或到账追踪。下面“实施顺序”保留整体路线，本节描述实际可运行能力。

启动前，在项目根目录 .env 填写：

```dotenv
TELEGRAM_OPERATOR_USER_ID='你的 Telegram 数字用户 ID'
```

还需要已有的 TELEGRAM_BOT_TOKEN、TELEGRAM_CHAT_ID（必须为操作员与 Bot 的私聊 ID）、BINANCE_API_KEY / API_SECRET、OKX_API_KEY / API_SECRET / API_PASSPHRASE。操作员必须同时匹配 user_id 和 chat_id，不按用户名授权；该操作员配置位已加入本机 .env 与模板，默认留空。只读预检不需要开启提现权限；若未开启，会明确列为后续执行阻碍，不影响查询其他预检资料。

在项目目录运行（与现货监控分开一个窗口）：

```bash
python3 -m funding_arbi.telegram_transfer
```

Windows 可使用 python。在指定私聊中发送：

```
/help
/transfer binance okx USDT 100 arbitrum
/status 上一次返回的请求ID
```

预检回复包括所选链、两所原始网络名、匹配的完整合约、OKX 充值地址及附加标签、源可用余额、网络费、数量与步长限制、最低充值额和 API 提现/IP 限制状态。100 为请求数量；未确定实际扣款口径前，以 amount+fee 做余额预留、amount-fee 做保守到账情景，不将其当作已验证的真实扣款和到账值。可用余额不是可提现额度。

OKX 地址接口 ctAddr 只有末六位，不能用于身份证明；完整身份来自币种网络接口。若所选链存在 selected=true 地址，优先采用该候选；多个不同 selected 地址或无 selected 且存在多个不同地址时阻止预检。selected 表示官网当前选中地址，不证明已经通过源交易所提现白名单或用户账户绑定。地址特殊附件 pmtId/addrEx 暂不支持，明确阻止；缺少必需 memo/tag 也阻止。EVM 地址仅作基本格式检查，非 EVM 地址格式核验仍列为待验证。

只有基础检查无阻碍时才标记 PREVIEW_ONLY，仍不是 READY。任何确定阻碍标记 BLOCKED，所有结果 execution_enabled=false。/confirm 不会执行资金操作。状态查询展示持久化快照，过期时提示重新预检，不将旧查询时间刷新为当前时间。

不启动 Telegram 的本地真实只读预检：

```bash
python3 -m funding_arbi.telegram_transfer --preview "/transfer binance okx USDT 100 arbitrum"
```

该命令会显示账户充值地址与余额，请在自己的终端使用。它不发送 Telegram 消息。仅校验指令语法仍可用 transfer_commands 模块。

### 收件恢复与进程限制

- 默认数据库 data/transfer_requests.sqlite3，可用 --db 指定。
- 一批 updates 与下一次 offset 在同一事务中落库，之后才处理；重放通过 chat_id/message_id 去重。
- 预检结果和回复持久化，回复失败后重启从已保存的分段进度继续。发送成功但尚未写入进度时崩溃，可能重复一段 TG 回复，不会产生资金操作。
- 数据库绑定 Bot ID。项目 data 目录中的 Bot 专属锁阻止本机同项目重复运行接收器；不要在另一台服务器同时运行同一 Bot 的 getUpdates。
- 启动检查 getWebhookInfo；存在 webhook 时退出，不自动删除已有服务。
- 长轮询 25 秒。网络错误或 Telegram 拒绝时退出并保留请求，修复后重启；当前未实现后台服务管理和自动重连。
- 120 秒以外或未来时间的指令不执行预检；转发、编辑消息、群组、机器人及其他发送者不创建请求。
- 当前数据库尚无自动清理策略，包含指令、充值地址和预检结果，请仅供本机/服务器授权账户访问。

测试覆盖消息去重、读取位置持久化、失败恢复、错误操作员、过期指令、无执行接口、完整合约匹配、Arbitrum One 别名、地址不唯一、memo、费用缺失、余额不足及接口白名单。

## 当前目标与边界

从 V1 被动监控扩展为用户主动发指令创建跨所转账请求。先做用户本人 CEX 账户之间的单笔转账，不做买卖、不做套利循环、不接入跨链桥或链上钱包签名。MEXC 排除。指令币种简称仅用于定位账户资产，必须再按所选链和完整合约核验身份，不能单靠简称决定转账。

第一条验证路径建议 Binance → OKX，USDT，链待实时账户通道核验后明确选择，不预设最便宜或最快。Binance、OKX、Bybit、Gate、KuCoin 的读取接口曾实测通过，不代表提现权限已开启，也不代表这些账户已满足地址白名单、Travel Rule、区域限制或额度要求。

## 目标交互

示例（当前可由独立收件进程触发只读预检）：

```
/transfer binance okx USDT 100 arbitrum
```

100 表示源平台提现请求数量，实际账户扣款、手续费及目标到账数量由平台规则计算，不能假设扣款或到账都恰好为 100。用户不在 TG 指令里输入任意收款地址；系统根据目标账户及所选链读取充值地址和 memo/tag，再与已登记目标账户及放行路线核对。

推荐首期流程：指令 → 预检结果卡片 → 用户确认绑定的计划 → 提交 → 状态通知。预检卡片包含源/目标账户、两所原始网络名及规范链、完整合约、收款地址和 memo/tag、请求数量、总扣款、手续费、预计净到账、最低额和资金所在账户。确认只对该不可变计划和有效期生效，地址或费用等关键参数改变则重新预检。

若后续希望一条指令直接提交，可启用用户事先配置的固定账户/链/地址路线和单笔、日累计限额；不能将任意聊天文本直接转成提现请求。实际资金操作由用户自行运行部署的程序完成。

## 当前差距

| 模块 | 当前可复用 | 仍需开发/确认 |
|---|---|---|
| Telegram | sendMessage 通知、getUpdates 长轮询、持久化 offset、单机 Bot 锁、webhook 冲突检查 | 服务托管、自动重连和执行确认交互 |
| 操作员 | user_id＋chat_id 双校验、仅私聊、拒绝转发、120 秒消息有效期、help/status/错误回复 | 填写实际操作员 ID；执行确认/取消命令 |
| 资产身份 | 全合约和规范链匹配、目录缓存 | 转账时实时刷新两所网络资料，绑定两所原始 network 参数，处理换币/暂停 |
| 收款地址 | 已读取 OKX 所选链充值地址及 memo/tag，处理 selected 与多地址歧义 | 源提现白名单、地址绑定/变更核验、特殊附件及其他方向 |
| 资金 | 已接入部分现货/统一账户余额 | 可提现金额、资金账户余额、在途及预留额、必要的同所账户划转；余额估值不能用于额度判断 |
| 费用与额度 | 部分公开提币费和最低额 | 账户实际额度、收费方式、手续费资产、精度、最小到账、所需受益人资料 |
| 提现 | 无 | 专用签名写接口、权限与 IP 白名单、客户端请求 ID、记录与状态查询 |
| 持久化 | SQLite、单机监控锁；本次新增转账草稿去重 | 资金预留、提交前落库、执行进程锁、未知结果恢复、日限额和事件审计 |
| 到账确认 | 无 | 源提现记录＋链上 txid＋目标充值记录及可用状态匹配；不能仅看余额增加 |

现有 routes.transfer 只是数量和费用计算函数，不是向交易所转账。deribit_trade 的写接口只用于 Deribit 期权订单，不可复用为 CEX 钱包转账。

## 实施顺序与验收

1. **指令草稿层（本次已实现）**：严格解析六段指令；显式链；正十进制数量；两所必须不同；MEXC 不可选。操作员身份不符、转发、过期指令不入库；同 chat_id/message_id 重放返回同一 request_id。
2. **只读预检及 TG 收件（基础已实现）**：先接一对交易所的充值地址、账户及实时网络资料；返回可审阅的费用/地址计划。无地址、未知费用、链不匹配、资金不足均明确阻止提交。命令接收先写请求再推进 offset；崩溃恢复不能遗失请求或重复提交。
3. **提现与状态适配**：增加源提现、源提现查询、目标充值查询及所需内部划转。先使用模拟响应验证；真实资金测试由用户在自己的程序中完成。
4. **闭环与扩展**：验证提交超时、重启、重复 TG 消息、目标延迟、暂停充提等异常，再扩展双向及其他所。

完整状态规划：
AWAITING_PREFLIGHT → AWAITING_CONFIRMATION → READY → SUBMITTING → WITHDRAW_PENDING → DEPOSIT_PENDING → COMPLETED。
预检失败为 REJECTED；未提交前可 CANCELLED；提交后超时/结果不明为 UNKNOWN，必须先查询对账，不自动重发。提现被平台受理不能算目标到账，链上成功也不能算目标账户已可用。

完成标准：命令可鉴权去重、预检证据完整、提交意图先落库、重复确认不重复提现、网络失败不误重试、目标充值可归属到该请求、费用和扣账到账数量可对账。

## 本次代码与运行方式

新增 `funding_arbi/transfer_commands.py`，含严格解析、可测试的 TG update 校验入口和 transfer_requests 表。它没有网络请求或执行器，只能保存 AWAITING_PREFLIGHT 草稿。接收函数必须由可信 Telegram API 收件层调用；用户提供的任意 JSON 不能作为可信身份。

本地语法预览：

```bash
python3 -m funding_arbi.transfer_commands "/transfer binance okx USDT 100 arbitrum"
```

输出明确标记 identity_verified=false、execution_enabled=false。不读取或移动资金，不代表通道已验证。现有监控进程仍只负责通知；独立启动 telegram_transfer 接收器后，真实 TG 指令可创建草稿并触发只读预检。

## 官方接口依据

- [Binance 钱包接口与提现请求](https://developers.binance.com/en/docs/catalog/core-trading-wallet/api/rest-api/capital)：必须显式指定 network；withdrawOrderId 用于关联查询，不盲目假设严格幂等。
- [Bybit 提现](https://bybit-exchange.github.io/docs/v5/asset/withdraw)：requestId 的幂等语义、accountType、链和受益人参数须按平台实现。
- [Bybit 提现记录](https://bybit-exchange.github.io/docs/v5/asset/withdraw/withdraw-record)：源端查询是到账对账的一部分。
- [OKX API](https://www.okx.com/docs-v5/en/)：目标充值地址、账户划转、提现/充值记录按实际账户模式适配。
- [Telegram getUpdates](https://core.telegram.org/bots/api#getupdates)：本地长轮询，无需 Windows 服务器开放入站 HTTP；持久化 offset 与请求去重分别处理。

本次实测：Bot 认证正常，无 webhook；Binance → OKX 的 USDT/Arbitrum 完整合约与充值地址查询成功，100 USDT 请求因源余额不足（含手续费预留）被阻止。未启动长期接收器、未发送测试 TG 消息、未转账。169 项测试通过。
