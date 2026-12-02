# 现货跨平台监控 v1

更新：2026-11-27。只读扫描、监控、终端及 Telegram 研究提醒；不下单、不提现、不签名。面向“持 U → 转 U → 买币 → 转币 → 卖回 U”模式，当前价差不代表转账后仍可获得的利润。

## 启动

Python 3.9+，仅使用标准库。开发目标为 macOS、Windows 和 Linux；当前已在 Mac 实测，Windows 分支已做模拟测试，仍需 Windows 真机验收。在项目根目录运行：

```sh
python3 -X utf8 -m funding_arbi.spot_monitor --rounds 1
python3 -X utf8 -u -m funding_arbi.spot_monitor
```

默认每轮完成后等待 60 秒；终端及 Telegram 按 Token 身份分组显示 Top 5，每个 Token 展示全部入选路径；全部扫描候选仍存 SQLite。单个平台报错不会终止其他平台扫描。运行时显示各平台覆盖数量和错误，不沿用上一轮价格。

Telegram：通过 @BotFather 创建机器人，在目标聊天启动机器人，将凭据设置为服务器环境变量（不要提交进仓库）：

```sh
export TELEGRAM_BOT_TOKEN='你的机器人 token'
export TELEGRAM_CHAT_ID='目标聊天 ID'
python3 -X utf8 -u -m funding_arbi.spot_monitor --telegram
```

目前未配置真实机器人凭据，尚未进行真实消息送达验证。凭据仅用于 Telegram，不需要交易所 API Key 或钱包私钥。服务器可使用 systemd 管理以上命令，WorkingDirectory 指向项目目录，通过仅运行用户可读的 EnvironmentFile 设置凭据，Restart=on-failure。不要同时用多个实例写同一个数据库。

## 首批覆盖和限制

| 平台 | 当前采集范围 | 复查方式 |
|---|---|---|
| Binance、OKX、Bybit、Bitget、Gate、KuCoin、MEXC、Kraken | 公开现货 USDT/USDC 行情 | 候选订单簿按金额逐档计算 |
| Hyperliquid Spot、Aster Spot、Lighter Spot | 公开现货市场元数据及行情 | 候选现货订单簿；不使用永续价格 |
| Uniswap | Ethereum、Arbitrum、Base 的所配置 V3 池索引 | 指示性价格，非可成交 swap 报价 |
| PancakeSwap | BSC V3 池索引 | 同上 |
| Raydium、Orca | Solana 所配置池索引 | 同上 |
| Curve | Ethereum 池索引 | 同上 |
| Jupiter | 配置的币种观察列表，默认 SOL/USDC | 指定金额双向路由报价，未验证钱包可执行性 |

五个 AMM 数据来自 GeckoTerminal，每个配置的链/协议默认只取第一页，并筛选稳定币报价及流动性。**不是 DEX 全市场覆盖**；版本和链的范围以上表及配置代码为准。共享索引请求串行限速，429 后按 60/120/240 秒递增退避，最长 600 秒；成功后重置。主源失败时使用 DexScreener 按协议及 USDT/USDC 搜索的有限池样本，并明确标注备用索引，依旧不代表全市场或可成交报价。备用源缓存保留原接收时间，不把旧价格重新标成新价格。覆盖状态保留主源错误，不能把备用样本标为完整恢复。Jupiter 与 Raydium/Orca 的直接比较暂时排除，避免重复路由流动性。

## 信号规则

- 只比较相同报价币；USDT 和 USDC 不按 1:1 混算，稳定币本身默认不作为套利基础币。
- 相同 ticker 只是初筛线索；随后按规范化网络与完整合约地址核验，不自动合并 ETH/WETH、不同面额或不同 ticker。全部候选仍为 `executable=false`，网络快照通过不等于账户可执行。
- 买入用 ask，卖出用 bid；每轮优先对最多 12 个订单簿候选复查深度，默认本金为 1,000 报价币。深度不足、复查后价差消失则剔除。没有深度验证的价格只作观察。
- 默认价差门槛 0.5%；超过 20% 作为价格异常保存，不报警。过滤超过 90 秒的行情及超过 45 秒的双边时间差。无来源时间的索引行情只能按接收时间检查，不能保证上游价格新鲜。
- 不将一次性价差年化。静态毛额未扣费用；未知费用不按零处理，`net_profit` 保持未知。即使配置了费用，显示的也只是成本情景测算，不是锁定利润。
- 即时提醒只对入选 Top 5 的同链完整合约匹配、买方提币及卖方充值开放、盘口深度通过、完整成本净收益率达到门槛的路径触发，单轮即提醒；方向/市场维度冷却 30 分钟。其他情况每 5 分钟汇总。
- Telegram 每轮最多处理 5 条；失败下轮重试，超过 5 分钟过期，已不满足当前信号条件的通知作废。网络超时可能导致重复送达，不承诺 exactly-once。
- AMM 索引信号不进入新版 Token 表格或即时提醒；新版表格始终要求网络和盘口证据，不因旧 `alert_depth_only=false` 配置而放宽。

## 配置与产物

默认配置：[configs/spot_monitor.json](../configs/spot_monitor.json)。自定义 JSON 通过 `--config 路径` 覆盖默认值。`min_spread="0.005"` 表示 0.5%，不是 0.005%。交易费率优先自动查询账户 API，失败时按后文的公开普通档规则估算；不需要手动设置 `fee_rates`。转账成本由逐腿路线模型计算，`route_costs` 旧汇总假设不作为新版通道与费用证明。

- `data/spot_monitor_report.json`：最新覆盖状态、Top 5 Token、深度错误及新报警 ID。
- `data/spot_monitor.sqlite3`：全部扫描报告、候选状态、报警和发送状态，可重启续用。
- 默认扫描记录保留 24 小时；报警记录保留用于审计。SQLite 删除记录不会自动缩小文件，长期部署应规划归档。
- `store_raw=true` 可保存原始采集证据，会增加磁盘占用。

可用 `--rounds 2 --interval 60` 验证连续运行；用 `python3 -m unittest discover -s tests -v` 执行测试。覆盖限流/部分失败、价格新鲜度、深度、未知成本、信号去重以及 Telegram 失败和过期信号处理。目前已接入部分场所的网络与充提快照；账户级可提额度、历史转账延迟与机会存活率尚未实现；交易费率自动查询见后文。

## Windows 兼容与运行约定

本节针对现货监控模块，不代表仓库内所有历史研究脚本均已通过 Windows 验证。

- 文件锁按系统分支加载：macOS/Linux 使用 `fcntl`，Windows 使用 `msvcrt`；同一数据库不允许多个监控进程并发运行。进程关闭后锁释放。
- 文件路径使用 `pathlib`，可使用含空格和中文的路径；CLI 路径应加引号。默认数据目录相对于当前工作目录，启动前先进入项目根目录。
- JSON 配置按 UTF-8 读取，也接受 Windows 编辑器常见的 UTF-8 BOM；报告按 UTF-8 写入。不要将配置保存为 UTF-16 或系统 ANSI 编码。
- 两种系统均建议使用 `-X utf8 -u`，统一中文输出和重定向日志的编码，并及时刷新日志。
- 业务逻辑不依赖 shell、systemd 或 Unix 命令。后续增加依赖、文件操作和进程管理时，必须检查 Windows 支持；平台专属逻辑隔离在系统分支。

Windows PowerShell（项目路径按实际修改）：

```powershell
Set-Location 'C:\robinFundingArbi'
python -X utf8 -m unittest discover -s tests -v
python -X utf8 -u -m funding_arbi.spot_monitor --rounds 2

$env:TELEGRAM_BOT_TOKEN = '你的机器人 token'
$env:TELEGRAM_CHAT_ID = '你的聊天 ID'
python -X utf8 -u -m funding_arbi.spot_monitor --telegram
```

若系统使用 Python Launcher，可把 `python` 替换为 `py -3`。PowerShell 不使用 `export` 或 `source .env`，监控程序现会自动加载项目根目录 `.env` 的凭据配置；已设置的进程环境变量优先。上面的 PowerShell 环境变量仅作用于当前会话及其子进程。

Mac 验收包括单元测试、真实行情连续扫描、中文及空格路径写入、数据库跨进程互斥与释放。Windows 上线前还需实测：以上测试命令、连续扫描、重复实例阻止、Ctrl+C 后重启、UTF-8 报告及日志、Telegram 送达；任务计划程序的工作目录、运行用户和环境变量必须显式配置。

## 同币、同链与转账成本核验（2026-11-27）

重要案例：MEXC 官方于 2026-01-14 将 Sleepless AI 的 ticker 从 AI 改为 SLEEPLESSAI。当前实测 MEXC `AIUSDT` 的 `fullName` 是 Gensyn；Gate AI 返回 BSC 合约 `0xBDA011D7F8EC00F66C1923B049B94c67d148d8b2`，而 Bitget/KuCoin AI 包含 Gensyn 网络合约 `0x4e742319f6b0fec4afa504fc8ed3ceab0fb751a2`，KuCoin 还包含 Ethereum 合约 `0x4d7078ddd6ccfed2f85db5b7d3ff16828d378d48`。这些证据说明旧版按 ticker 报警可能混入不同资产，不能使用旧 AI 提醒交易。新版不会将公告中的历史合约当作当前充提状态，也不会自动将不同 ticker 合并。

### 数据接入

| 场所 | 网络信息来源 | 配置 |
|---|---|---|
| Binance | GET /sapi/v1/capital/config/getall | BINANCE_API_KEY、BINANCE_API_SECRET |
| MEXC | GET /api/v3/capital/config/getall | MEXC_API_KEY、MEXC_API_SECRET |
| OKX | GET /api/v5/asset/currencies | OKX_API_KEY、OKX_API_SECRET、OKX_API_PASSPHRASE |
| Bybit | GET /v5/asset/coin/query-info | BYBIT_API_KEY、BYBIT_API_SECRET |
| Bitget | GET /api/v2/spot/public/coins | 公开，无需密钥 |
| KuCoin | GET /api/v3/currencies 批量 | 公开，无需密钥 |
| Gate | GET /api/v4/spot/currencies 批量 | 公开，无需密钥；当前适配未提供提币费 |
| Kraken、Hyperliquid、Aster、Lighter | 当前未实现完整充提网络适配 | 显示未知，默认不报警 |
| AMM、Jupiter | 已有报价中的链与 token 地址 | 展示池/路由资产身份；未验证协议转入转出，默认不放行 |

上述认证接口仅用于只读元数据查询，不需要启用下单或提现写权限。MEXC 对应 SPOT_WITHDRAW_READ。只保存归一化网络信息，不保存 getall 返回的账户余额、签名 URL 或凭据。认证请求尚未使用真实密钥实测；没有凭据或查询失败均显示未知。MEXC 缺少凭据时额外读取公开 exchangeInfo，展示项目名和合约线索，但不会据此猜测网络或充提状态。接口适用于上述全球站域名，地区实体须另行适配。

Mac 环境变量示例（只在本机填写，不发到聊天）：

```sh
export BINANCE_API_KEY='只读 key'
export BINANCE_API_SECRET='对应 secret'
export MEXC_API_KEY='只读 key'
export MEXC_API_SECRET='对应 secret'
python3 -X utf8 -u -m funding_arbi.spot_monitor --telegram
```

Windows 使用 `$env:BINANCE_API_KEY = '只读 key'` 等 PowerShell 语法，命令用 `python -X utf8 -u ...`。已运行的进程不会自动获得新终端的环境变量，修改后需要重启监控。

### 判定与展示

- 每轮对全部非异常价差候选的资产进行网络查询，七个已适配 CEX 使用批量接口，同轮每所只请求一次，缓存默认 300 秒；不再被前 40 条高价差候选挤占。旧字段 `network_candidates=40` 仅保留为优先候选费率查询预算，优先分配给网络已通过的路径。盘口复查同样优先网络可通的候选。
- 必须有规范化的共同网络、完整合约一致、计价单位一致、买入所提币开放、卖出所充值开放；EVM 地址忽略大小写，Solana/Tron 地址保留大小写。未知网络别名不自动猜测。
- 原生币仅使用代码中明确的链与资产对应关系；两个空合约不是同币证据。不同链即使合约文本相同也不放行。
- `network_verified` 仅表示 API 快照兼容；`blocked` 表示已知不互通；`unknown` 表示缺证据。确认区块数不换算为保证到账时间。Memo/Tag、最小充提额、提币上限、网络拥堵和查询时间保存在报告中。
- 默认 `alert_require_network=true`。未知/阻塞路线不产生新报警，旧版待发送的未核验提醒会作废；发送积压提醒时使用当前候选数据复核。已知成本测算不盈利的候选同样不报警。
- 终端及 Telegram 在买卖双方资产旁显示网络、地址首尾片段与充提状态。完整合约和全部网络保存在 JSON Top 5 Token / SQLite 候选记录中；长 Telegram 表格按行分段；部分过长网络名称缩写，完整信息见本地报告。匹配始终使用完整地址。
- 网络状态会变化，匹配不保证账户额度、白名单、Travel Rule、充值地址、Memo、代币税或转账后的可成交卖价。当前不生成充值地址，不发起任何转账。

### 成本情景

新网络成本模型覆盖三腿：资金起点 U → 买入所，买入所基础币 → 卖出所，卖出所 U → 资金起点。需要配置 `funding_venue`，自动读取交易对账户费率，并取得三腿的网络/费用证据；缺失任一腿不输出完整净额。资金起点与某一端相同时，该腿不转账，费用为零。

配置示例（无需手工填写交易费率，风险预留仍由用户设置）：

```json
{
  "funding_venue": "binance",
  "transport_risk_fraction": "0.005"
}
```

金额预算包含初始转 U 费用。模型按买入手续费扣基础币、卖出手续费扣报价币测算；扣完提币固定费和比例费后，用实际剩余数量重新逐档计算卖出金额，检查已提供的最小提币/充值额与单次最大提币额。多个已匹配网络中选择当前费用可计算、金额满足条件的低成本路径。

`net_after_transfer` 是三腿费用后的静态情景净额；`cost_scenario_profit` 再扣 `本金 × transport_risk_fraction`。两者都不是保证收益，`net_profit` 仍为空。未配置风险预留时只显示前者；未知充值税费、精度舍入和账户限制仍须核验。配置的风险预留并非基于历史延迟验证的风控模型。

旧版 `route_costs.total_quote_cost` 汇总假设仍保留兼容，但新版监控输出由逐腿网络成本覆盖，不再用该汇总值代替通道验证。DEX 的 gas、钱包授权、swap 税和协议桥费用尚未完整接入，不输出 DEX 完整净收益。

资料：[MEXC 改名公告](https://www.mexc.com/announcements/article/mexc-to-rename-sleepless-ai-ai-to-sleepless-ai-sleeplessai-17827791532998)、[Binance 钱包 API](https://developers.binance.info/en/docs/catalog/core-trading-wallet/api/rest-api/capital)、[MEXC 钱包 API](https://www.mexc.com/api-docs/spot-v3/wallet-endpoints)、[Bitget 币种 API](https://www.bitget.com/legacy-docs/classic/spot/market/Get-Coin-List)、[KuCoin 币种 API](https://www.kucoin.com/docs-new/api-3470155)、[Gate 网络 API](https://www.gate.com/docs/developers/apiv4/en/wallet/)、[Bybit 币种 API](https://bybit-exchange.github.io/docs/v5/asset/coin-info)、[OKX API](https://www.okx.com/docs-v5/en/)。

## 自动读取交易费率（2026-11-27）

现货监控不再要求手动配置 `fee_rates`。按每个交易对查询账户 taker 费率，成功则优先使用；缺少凭据、权限不足、接口失败或返回无法验证时，使用交易对公开基础费率或普通用户档费率快照，并明确标记“估算”。本次默认将“最低档”理解为最低账户等级（普通用户/VIP 0），不假设拥有最高 VIP 折扣。旧 `fee_rates` 配置保留兼容，但不覆盖监控中新取得的 API/兜底数据。

| 场所 | 账户只读费率接口 | 兜底 |
|---|---|---|
| Binance | GET /api/v3/account/commission，按 symbol | 普通档快照，USDT taker 0.1%，USDC 0.095% |
| MEXC | GET /api/v3/tradeFee，按 symbol | 公开 exchangeInfo 中对应交易对的 takerCommission |
| OKX | GET /api/v5/account/trade-fee + public/instruments 费率分组 | 全球站普通现货档 0.1% 情景估算；地区实体可能不同 |
| Bybit | GET /v5/account/fee-rate，category=spot | 普通加密货币现货档 0.1% 快照 |
| Bitget | GET /api/v2/common/trade-rate，businessType=spot | public/symbols 中对应交易对的 takerFeeRate |
| KuCoin | GET /api/v1/trade-fees，按 symbols | allTickers 的基础 takerFeeRate × takerCoefficient |
| Gate | GET /api/v4/wallet/fee，按 currency_pair | VIP 0 现货 0.1% 快照 |
| Kraken | POST /0/private/TradeVolume，按 pair，只读查询 | 当前官网 Pro Tier 1 现货 taker 0.8% 快照，不使用历史的 0.4% 表 |
| Hyperliquid | 账户费率尚未适配 | 普通档现货 taker 0.07% 快照 |
| Aster、Lighter、AMM/Jupiter | 尚未适配账户/池费用计算 | 未确认公开适用费率，保留未知，不默认为零 |

上述费率以 2026-11-27 检索到的全球站文档/公开接口为依据。快照不是运行时抓取网页；未来公开表变更需要更新代码中的 BASE 表。活动、地区实体、特殊分组及账户折扣可能使实际费率不同。公共接口即时读取的交易对基础费率优先于通用表，返回零费率时保留真实零值。

凭据为 `场所大写_API_KEY`、`场所大写_API_SECRET`；OKX、Bitget、KuCoin 还需要对应的 `_API_PASSPHRASE`。KuCoin 使用 V2 API Key；Kraken Secret 是平台提供的 base64 编码值。MEXC 费率查询需要 SPOT_ACCOUNT_READ，充提元数据另需 SPOT_WITHDRAW_READ。全部只读，无需开通交易和提现写权限。认证请求目前只有模拟测试，需用户配置真实密钥后验证实际账户读取。

特殊处理：

- Binance 将 taker、buyer/seller 附加费、taxCommission、specialCommission 分开合计。BNB 抵扣是否启用不代表余额充足，因此当前展示“账户 API，抵扣前费率”，不直接套用 BNB 折扣。
- OKX 按交易对的 groupId 选择费率，收费负数转为成本正数；返佣不当成手续费，无法建模时退回估算并记录原因。
- Kraken 的 fee 是百分数，除以 100 后进入统一计算。交易对请求只接受唯一对应结果。
- `fee_cache_seconds=300`，缓存键为场所＋交易对；过期后重新查询，失败不继续冒充旧账户实际费率。每条记录带 `source`、`checked_ms`、`error`，快照另带出处和检索日期。
- 终端与 Telegram 分别展示买入/卖出 taker 百分比、来源和读取时间。三腿转账成本仍依赖资金起点和有效充提证据，已知交易费率不代表未知提币费可按零计算。

验证包含实际零费率优先、账户接口失败兜底、费率过期重取、签名参数、错误脱敏、Binance 方向/税费合计、OKX 费率组与符号、KuCoin 系数、Kraken 百分数转换。实际账户费率最终仍需用成交记录核对。

官方参考：[Binance 账户费率](https://developers.binance.com/en/docs/catalog/core-trading-spot-trading/api/rest-api/account)、[Binance 普通档](https://www.binance.com/en/fee/trading)、[MEXC API](https://mexcdevelop.github.io/apidocs/spot_v3_en/)、[Bitget](https://www.bitget.com/docs/catalog/classic-common-public/classic-common)、[KuCoin](https://www.kucoin.com/docs-new/api-3470150)、[Bybit](https://bybit-exchange.github.io/docs/v5/account/fee-rate)、[Gate](https://www.gate.com/announcements/article/50390)、[Kraken Pro](https://www.kraken.com/pro/fees)、[Hyperliquid](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees)。

## Token 分组表格与通知节奏

- 最新 JSON 使用 `top5`，替代旧 `top10`。每个元素包含 `token_key`、Token 名、身份参考链/完整合约和 `paths`。相同 ticker 但不同合约不会合并；无法证实跨链等价的身份分开列出。
- 排名按各 Token 最佳路径的单次净收益率降序，不年化。优先使用扣运输风险预留后的 `cost_scenario_profit / budget`，未配置预留时使用 `net_after_transfer / budget` 并标明“未计运输风险”。USDT、USDC 金额不直接合并比较，表中保留报价币。
- 每个 Token 下列出网络与盘口均通过的买入所→卖出所路径，并显示收益、费率来源、三腿成本和各场所支持的链及合约片段。成本尚未齐全的路径保留但排在完整净收益路径之后，净收益写“未知”。已知亏损、充提关闭、身份未知、仅有索引价的路径不进入该表，仍可在 SQLite 查看扫描证据。
- `summary_interval_seconds=300`：启动先输出一份；之后没有新的即时提醒时，在 5 分钟到期后的下一轮扫描完成时输出最新汇总。扫描频率仍由 `interval_seconds` 控制，网络请求耗时会带来轮询延迟。无可列路径也输出空结果与覆盖缺口，不沿用旧行情。
- `urgent_min_return="0.005"`：默认“好机会”为完整成本净收益率至少 0.5%，同时满足同链同合约、充提开放、盘口通过及正净收益。发现后单轮即提醒，不等待 `confirm_rounds` 的旧两轮确认，也不等待周期汇总。由于仍是轮询，这不表示逐笔实时行情推送。已有 30 分钟冷却继续生效，避免重复刷屏。
- 同轮即时事件合并成一个 Token 分组报告；触发即时提醒后重新开始计算 5 分钟汇总间隔。发送前重新检查当前路径，消失或不再达标的路径不继续推送。
- 终端和 Telegram 使用同一表格布局；Telegram 使用转义后的 HTML `<pre>` 保留等宽表格，长报告自动按行分段，保留全部入选路径。分段失败会重试整个事件，可能重复已送达片段。
- 周期报告和即时事件均保存到 alerts 表。新汇总替换未发送的旧汇总；超过行情最大年龄的周期报告不再发送。JSON/SQLite 仍每轮更新，不受展示节奏限制。

配置示例：

```json
{
  "summary_interval_seconds": 300,
  "urgent_min_return": "0.005"
}
```

## 空榜修复与移动端版式

空榜汇总现在使用新加坡时间（SGT，UTC+8），只保留行情覆盖、筛选漏斗及需要处理的问题。Token 表格采用短场所代码、三列收益表和独立的费用/网络小表，控制手机横向宽度。Telegram 标题加粗，表格使用等宽格式；完整错误、币种信息和筛除原因在 JSON 的 `diagnostics` / SQLite 中查询。

`.env` 可以直接使用下面的跨平台格式，不需要 shell 的 `export` 或 PowerShell 的 `$env:`：

```dotenv
BINANCE_API_KEY='你的只读 key'
BINANCE_API_SECRET='你的 secret'
MEXC_API_KEY='你的只读 key'
MEXC_API_SECRET='你的 secret'
TELEGRAM_BOT_TOKEN='你的 bot token'
TELEGRAM_CHAT_ID='你的 chat id'
```

程序只读取已支持的凭据变量，不执行文件里的命令、不展开变量或命令替换，不覆盖现有环境变量，解析失败不输出凭据值。不要把文件提交到仓库。修改配置后重启进程。

2026-11-27 Mac 实测：17 个场所均取得行情，其中 4 个 DEX 通过备用源取得有限样本；全候选网络查询发现 4 条同链同合约、充提开放的路线，盘口复查剔除其中 2 条价差消失和 2 条深度不足的路线。这是一次采样结果，不保证后续持续有 17 所行情或有可交易机会。Binance/MEXC/OKX/Bybit 的实时充提信息依旧需要用户配置只读凭据；缺少凭据不会通过备用价格数据伪造充提状态。

新增公开源依据：[Gate 批量币种](https://www.gate.com/docs/developers/apiv4/en/spot/)、[KuCoin 批量币种](https://www.kucoin.com/docs-new/rest/spot-trading/market-data/get-all-currencies)、[DexScreener API](https://docs.dexscreener.com/api/reference)。


## 两部分展示

终端、Telegram 周期汇总及即时提醒均分成两部分：

1. **已核验套利路径**：保留原有按 Token 排序的 Top 5，要求同链同合约、充提开放、盘口复查通过。费用未齐时收益标为未知，不能触发好机会提醒。
2. **其他关注 Top 5**：排除第一部分已出现的链＋完整合约身份，按已知净收益率优先、未知时按毛价差排序，每个身份列出候选路径及未入选原因（充提关闭、深度不足、成本未齐等）。仅收录两边同链、完整合约及计价单位一致的候选；身份未知、合约不匹配、异常价差和非正毛价差不展示。

两部分均以规范链 ID＋完整合约身份为分组键，简称仅为显示标签。相同简称不同合约分开，相同合约地址但不同链分开，同链同合约不同简称可以合并。原生币使用明确链映射的 native 身份，不能将缺失合约一律当作原生币。第二部分确认资产身份，但不代表转账可用，也不会触发套利报警。JSON 中对应字段为 `top5` 和 `watchlist_top5`。各路径保留报价币及链/合约信息。

## 统一 .env 配置

项目根目录已提供本机 `.env`（值留空）和可分享的空白模板 `.env.example`。直接编辑 `.env` 引号中的值，无需另外执行 export。配置包括：

- Telegram Bot Token、Chat ID。
- Binance、OKX、Bybit、Bitget、Gate、KuCoin、MEXC、Kraken 的 API Key / Secret；OKX、Bitget、KuCoin 另填 Passphrase。
- Jupiter API Key。
- Deribit 测试网及主网 Client ID / Secret；独立的 `deribit_trade` 命令也读取同一个文件。
- `WALLET_EVM_PRIVATE_KEY`、`WALLET_SOLANA_PRIVATE_KEY`：钱包密钥预留位。现货监控不使用这些值签名或交易，未实现钱包格式验证。Hyperliquid、Aster、Lighter 仍使用公开行情，尚未接入私有认证。

无需使用的项留空，当前只读监控无需填写钱包私钥。文件以 UTF-8 保存，支持 Windows BOM；无变量插值或命令执行。已有系统环境变量优先，修改文件后重启。凭据不写入配置 JSON、扫描报告或日志。`.gitignore` 忽略 `.env` 及其变体，仅允许空白模板 `.env.example`；本机新建文件权限为 600，Windows 部署需由账户文件权限控制。

填写 Telegram 后，在项目目录运行：

```bash
python3 -m funding_arbi.spot_monitor --telegram
```

Windows 可将 `python3` 换为 `python`。若旧进程仍在运行，先在其窗口按 Ctrl+C 再重启，避免同时使用同一数据库。

身份核验独立于充提状态：仅使用有效期内且无查询错误的网络元数据；DEX 的协议转账尚未验证不影响已取得的链/合约身份匹配。EVM 地址忽略大小写，Solana 等非 EVM 地址保留大小写。缺少身份的记录保留在扫描证据中，不凑满 Top 5。多链路径优先按成本计算实际选定的转币链归组，未选定时按确定顺序选择一个已匹配身份，不把不同链直接视为等价资产。

当前行情粗筛仍通过交易对简称寻找潜在价格对，再核验身份；因此不同交易所使用不同简称的资产可能尚未被发现。分组层已支持别名合并，不代表扫描器已实现全市场别名发现。

观察表使用原因编号，表格下逐条列出具体原因，避免长文字撑宽 Telegram 表格。每条原因明确标注“买入所 交易所名 / 卖出所 交易所名”；充提问题同时标注规范链名，例如“卖出所 gate：ethereum 充值关闭”。两边都有阻碍时全部显示。缺少只读凭据、网络资料查询失败、接口未适配、币种资料缺失分别展示。盘口深度不足等无法定位到单边的现有证据明确描述为双边问题，不猜测是哪家交易所。

## 本地市场与身份数据库

市场目录与现有扫描记录共用 `data/spot_monitor.sqlite3`，也跟随 `--db` 参数。启动时自动创建表，扫描完成后更新，不需要部署数据库服务，Mac / Windows 均使用 Python 标准库 SQLite。

| 表或视图 | 用途 |
|---|---|
| catalog_markets | 所有本轮取得的市场；交易所、原始交易对、简称、报价币、DEX 链/身份、首次和最近观测时间、数据源类型 |
| catalog_currencies | CEX 币种资料的最近查询时间、名称及错误原因 |
| catalog_networks | 完整链/合约身份、计价单位、充值/提现状态及其查询时间 |
| catalog_asset_map | 市场与身份映射查询视图；DEX 充提状态为空，标注协议转账未验证 |
| catalog_network_cache | 批量币种接口的缓存快照，用于重启后恢复尚未过期的成功查询 |

Binance、MEXC、OKX、Bybit、Bitget、KuCoin、Gate 支持批量币种资料接口，扫描会为这些场所所有已取得的现货市场登记身份，而不只是出现价差的市场。DEX 保存已采集池子的链和完整合约；范围仍受当前行情适配器限制。其他未实现网络接口的平台保留市场信息，不能推断身份。

网络缓存只在启动时恢复未过期、无错误的成功快照，使用原始查询时间，默认有效期 300 秒。充提状态不会因为读取数据库而获得新的时间戳。失败缓存不跨进程复用，以便配置好 API 后立即重试。数据库写入在主扫描线程完成，网络工作线程不使用 SQLite 连接。

合约变更时替换该场所币种的网络快照；查询失败时记录错误，并移除该币种旧的活动映射，防止沿用失效身份。目录不受 24 小时扫描记录清理影响，但不是永久身份真值：未再次出现的市场仍保留原 last_seen_ms，不代表仍在交易；视图查询也必须检查时间与 error。不保存 API Key、Secret 或钱包密钥。

可用 SQLite 客户端查询，例如：

```sql
SELECT venue, market, base, quote, chain, contract,
       deposit, withdraw, checked_ms, error
FROM catalog_asset_map
WHERE base = 'ZKL'
ORDER BY chain, identity, venue;
```

这里 base 仅用于人工查找，身份判断仍必须使用 chain 和完整 identity，并核对 denomination。数据库不缓存行情供下一轮套利计算；每轮行情仍重新获取。当前本次新增是市场/身份目录与网络缓存持久化，尚未将行情粗筛改造成全市场跨简称的身份匹配，也未实现后台独立刷新调度。

## MEXC 停用与账户资产表

MEXC 已从默认扫描名单移除，剩余 16 个场所。旧自定义配置中的 mexc 也会被过滤；若 funding_venue 仍指定 mexc，启动会提示更换。历史扫描与目录记录保留，但不进入新扫描。适配器源代码保留，不再运行 MEXC 查询。

现货监控每轮开始时并发查询已配置 API 的交易所余额（只读 GET）。终端、Telegram 的周期汇总和即时提醒顶部均显示精简资产表：每家交易所一行，最后增加总计；列为交易所、账户价值（USDT）。明细币种、可用/冻结数量及每家查询时间保留在 JSON/SQLite，不在通知中逐项展开。未知估值显示“—”；失败显示 HTTP/API 错误码或缺失配置，不当作零余额。资产随报告保存到 SQLite 和 JSON；不保存凭据，不复用上一轮余额伪装成功。通知频率仍是约 5 分钟汇总及好机会即时提醒。

| 场所 | 当前读取范围 | 接口 |
|---|---|---|
| Binance | 现货 | GET /api/v3/account |
| OKX | 交易账户现金余额，可能含统一账户 | GET /api/v5/account/balance |
| Bybit | UNIFIED 钱包余额；可用额不根据余额减冻结推算 | GET /v5/account/wallet-balance |
| Gate | 现货 | GET /api/v4/spot/accounts |
| KuCoin | main / trade / trade_hf，分账户显示 | GET /api/v1/accounts |
| Bitget | 现货（已适配，当前未配置 API，未实测） | GET /api/v2/spot/account/assets |

当前不是全账户净资产统计，不覆盖理财、合约仓位估值、链上钱包、OKX/Bybit 独立资金账户及其他未接入账户；不将不同币种或 USDT/USDC 按 1:1 汇总。OKX/Bybit 如接口返回非零负债，会在表下单独列出。账户 API Key 所属账户范围决定可见资产；不会遍历其他子账户。Kraken / Hyperliquid 等私有余额尚未适配，若配置相关 API 会明确提示。

2026-11-27 本机只读实测：Binance、OKX、Bybit、Gate、KuCoin 的账户余额与 BTC/USDT 账户费率均读取成功，充提网络资料均取得。OKX 余额请求补齐 User-Agent 后正常；KuCoin 网络列表中的 chains=null 已兼容。此结果为当次验证，不保证后续持续可用。未进行交易、提现或测试 Telegram 推送。

官方字段参考：[Binance](https://developers.binance.com/en/docs/catalog/core-trading-spot-trading/api/rest-api/account)、[OKX](https://www.okx.com/docs-v5/en/)、[Bybit](https://bybit-exchange.github.io/docs/v5/account/wallet-balance)、[Gate](https://www.gate.com/docs/developers/apiv4/en/spot/)、[KuCoin](https://www.kucoin.tr/docs/rest/account/basic-info/get-account-list-spot-margin-trade_hf)、[Bitget](https://www.bitget.com/legacy-docs/classic/spot/account/Get-Account-Assets)。

资产估值使用本轮新鲜的同交易所现货买一价，仅采用直接 USDT 交易对，属于指示估值，不是按盘口深度可兑现的金额。USDT 本身按计价单位 1 处理；USDC 和其他稳定币也必须有实际同所 USDT 行情，不按 1:1 假设。不借用其他交易所的同名币价格。未计价 Token 不计入价值，也不显示缺价数量或状态列；无任何已估值余额时总计为“—”。余额估值未扣除账户负债，不代表净资产。详细估值缺口保存在 assets[].valuation.unpriced。

展示口径更新：资产区仅保留“交易所 / 账户价值”两列和总计行，隐藏未估值 Token 及其数量。读取失败仍以“—”和交易所错误原因显示。账户价值是已接入持仓按当轮行情计算的估值，仍未扣负债，不等同于交易所全账户净资产。

## Telegram 三部分消息与样式

每次周期汇总和即时提醒按顺序发送三部分，均带相同报告时间和编号：

- 🔵 1/3 账户价值：每所一行与总计。
- 🟢 2/3 已核验套利路径：覆盖、核验结果及入选路径；无机会也单独发送。
- 🟡 3/3 其他关注 Top 5：身份已确认的观察候选和具体未入选原因。

每部分标题、Token 标题、收益/费用/网络等小标题加粗；表格使用等宽 pre，说明使用斜体；分隔线区分标题与正文。使用标准 emoji 提供色彩辨识，不依赖 Telegram 不支持的自定义文字颜色。所有外部文本均进行 HTML 转义。依据 [Telegram HTML 格式说明](https://core.telegram.org/bots/api#html-style)。

单部分过长会独立续发，续页保留类别图标、编号、报告时间和续页号，不把不同部分拼在一起。消息间隔保持 1.1 秒。三部分全部成功后才将事件标记为已发送；中途失败仍按原有整事件重试机制，可能重复已成功的部分。终端继续展示完整报告。此次用模拟发送验证顺序、分段、转义与重试状态，未额外向真实 Telegram 推送测试消息。

Token 标题统一使用“◆ 序号. 简称 · 链”（例如“◆ 3. DIN · BSC”）并加粗。“候选路径”和“未入选原因”保留加粗，但不添加表情符号。

## Hyperliquid 账户接入

在 `.env` 设置 `HYPERLIQUID_WALLET_ADDRESS` 为持有资产的主账户地址。只读 `/info` 查询无需私钥；API agent 地址不能替代主账户地址，服务器不需要复制 `HYPERLIQUID_API_SECRET`。

支持 unifiedAccount 的统一持仓及 standard/disabled 的现货持仓；标准模式不包含独立永续账户。其他模式暂报未支持，不返回虚假的零资产。通过 userAbstraction 识别模式，统一模式不叠加 clearinghouseState，避免重复计价。范围是 HyperCore 持仓市值，不包括 Vault、质押、HyperEVM、借贷负债及另行计算的未实现盈亏，不宣称是整个钱包净资产。

原生 USDC（token index 0）按 USDC 计值；其他持仓按 token index 关联同所 USDC 交易对，使用新鲜买一价估值，无法估值的不计入。资产表分别汇总 USDT 与 USDC，不假设两者 1:1。资产查询不改变现货套利的链身份核验或交易执行能力。

接口依据：[Hyperliquid Info](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint)、[账户模式](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/account-abstraction-modes)。
