# Funding Arbi：只读市场数据基础层

现货跨平台监控 v1 已实现：16 个平台/协议的公开行情采集（已停用 MEXC）、候选盘口复查、按 Token 分组的收益 Top 5 表格、SQLite 记录及 Telegram 定时/即时提醒。DEX 当前为有限池索引/观察列表，所有路线均未验证为可交易。运行 `python3 -m funding_arbi.spot_monitor`，详见 [监控使用文档](docs/spot-monitor.md) 和 [后续搬运系统设计](docs/spot-transfer-arbitrage-prd.md)。

每次汇总和即时提醒顶部显示已配置交易所的账户资产表；目前支持 Binance、OKX、Bybit、Gate、KuCoin、Bitget 的指定账户余额，不代表全账户净资产。

市场和链/合约身份目录持久化在 `data/spot_monitor.sqlite3` 的 `catalog_*` 表中；重启可复用未过期的成功网络缓存。

Telegram、交易所 API 及钱包密钥预留位统一放在根目录 `.env`，空白模板见 [.env.example](.env.example)。现货监控和 Deribit 命令自动加载；钱包密钥当前不参与现货交易。

Python 3.9+，仅使用标准库，无须 API Key。支持 Binance USDT 永续、OKX USDT 线性永续、Hyperliquid 原生永续（不含 HIP-3）。不包含下单、转账、账户查询或自动交易。

## 运行

在项目目录执行：

```bash
python3 -m funding_arbi instruments --exchange binance
python3 -m funding_arbi snapshot --exchange binance --symbol BTCUSDT
python3 -m funding_arbi snapshot --exchange okx --symbol BTC-USDT-SWAP
python3 -m funding_arbi snapshot --exchange hyperliquid --symbol BTC
python3 -m funding_arbi orderbook --exchange okx --symbol BTC-USDT-SWAP
python3 -m funding_arbi history --exchange hyperliquid --symbol BTC --start-ms 1794412800000 --end-ms 1794499200000 --output data/hl_history.json
python3 -m unittest discover -s tests -v
```

所有命令支持 `--output data/example.json`。未指定则打印 JSON；错误写入 stderr 并返回非零退出码。时间范围使用 UTC Unix 毫秒。历史查询省略 `--end-ms` 时取本机当前时间。

## Python 接口

```python
from funding_arbi import Client

client = Client('binance')
snapshot = client.snapshot('BTCUSDT')
instruments = client.instruments()
book = client.orderbook('BTCUSDT')
events = client.funding_history('BTCUSDT', 1794412800000, 1794499200000)
```

## 数据语义

- 资金费率和价格保留原始十进制字符串；`0.0001` 表示 `0.01%`。计算时使用 `decimal.Decimal`。
- snapshot 的 `funding_rate` 是当前估计值，`rate_kind=estimate`，不能当成最终到账费率；历史使用 `rate_kind=settled`。
- `funding_time_ms` 对应本条费率的待结算事件。OKX 使用 `fundingTime`，不是 `nextFundingTime`；历史采用 `realizedRate`。
- Binance 从 fundingInfo 获取调整后的周期，未列出的合约采用文档默认 8 小时，并用 `interval_source` 标明。
- OKX 周期由两个未来结算时间之差得到，不能用于回填历史周期。
- Hyperliquid 当前周期为 1 小时；下一次结算时间由本机 UTC 时钟推算，`funding_time_source=inferred_from_local_clock`。接口未提供上下文时间戳，`source_time_ms=null`；该时间不能用于抢结算交易。
- `request_started_ms`、`received_at_ms` 是本机请求时间；`source_time_ms` 是接口数据时间，不等同于抓取时间。多次请求并非原子快照，应在策略层检查陈旧数据和跨越结算边界。
- Hyperliquid 的 `index_price` 保存 oraclePx；OKX 当前未另行查询指数价格，值为 null。
- instruments 和 orderbook 保留原生字段。**OKX 盘口数量是合约张数**，必须结合合约 ctVal、ctValCcy 转为基础资产数量后才能比较深度。
- 不自动将同名资产视为同一标的，也不默认 USDT 与 USDC 等值。
- history 自动分页、按原始时间排序并去重，保留毫秒级结算时间；当前周期不能代表历史周期。
- 历史接口存在保留期与数据可用性限制；空结果不代表零资金费，也不保证请求区间覆盖完整。CLI 用 coverage 标注，后续研究须检查缺口。
- raw 字段保留原始响应，便于审计和后续扩展。

## 范围与限制

单次只读查询工具，没有后台轮询、WebSocket、持久数据库、限流调度或自动重试。HTTP 429/平台错误直接报告，调用者应降低频率；历史翻页间隔 250ms。请求超时默认 15 秒。公开接口连通不代表账户可交易，部分地区可能无法访问。

`data/` 中是开发期间实测抓取的数据和 smoke_report.json，不是持续更新的行情。研究具体策略前需要重新抓取、检查时间戳和历史完整性，并加入真实手续费和成交成本。

## 官方 API 参考

- Binance: https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Get-Funding-Rate-Info
- OKX: https://www.okx.com/docs-v5/en/#public-data-rest-api-get-funding-rate
- Hyperliquid: https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint/perpetuals

## 两类只读监控（新增）

范围与指标见 [监控产品文档](docs/funding-monitor-prd.md)。资金双向调拨、账户管理和下单均属于后续自动交易阶段。

```bash
# 默认持续扫描 Binance / Hyperliquid 全市场，Ctrl+C 停止
python3 -m funding_arbi.monitor

# 每 60 秒监控一次，共 10 轮；历史分批补齐
python3 -m funding_arbi.monitor --history-days 7 --rounds 10 --interval 60

# 可选择输出与存储位置
python3 -m funding_arbi.monitor --config configs/natgas.json --db data/monitor.sqlite3 --output data/monitor_report.json
```

配置 `configs/natgas.json` 指定两条原生合约、相同基础资产数量、单次成交费率和基差风险预算。示例数量 100 仅用于观察，不是仓位建议。`fee_rate` 是十进制比例，双腿开平仓共四次费用；缺少任一费率或风险预算时净收益为 null。时间缓冲及数据年龄默认值是观察用参数，未通过实盘校准。

指定 `--config` 时为单组合报告（默认一轮），包含：

- `long_term`：双方向 7/30/90 天资金费代理指标、历史边界和缺口线索。未扣基差与费用，不代表稳定收益。
- `short_term`：按结算事件枚举退出窗口，输出逐次资金费、当前盘口往返成本和配置费用后的静态情景。不预测未来基差，也不输出可执行交易许可。
- `errors`：平台查询或历史加载失败，不用旧快照静默补齐。

SQLite 保存原始快照与盘口、去重结算事件以及每轮报告。JSON 文件是最新一轮，历史报告在数据库中。可用 Ctrl+C 停止连续监控。当前为 CLI，不包含网页、推送告警或常驻服务。

Hyperliquid snapshot 已支持带 DEX 前缀的合约，例如：

```bash
python3 -m funding_arbi snapshot --exchange hyperliquid --symbol xyz:NATGAS
```

Python 的 `Client('hyperliquid').instruments(dex='xyz')` 可查询该 DEX 元数据。历史与盘口直接传 `xyz:NATGAS`。默认 instruments 仍只返回原生 DEX。

终端和最新 JSON 报告默认仅展示排序前 10 个短期窗口，`total_windows` 保留候选总数；SQLite 中仍保存完整报告。终端展示方向、UTC 退出时间、资金费情景与净收益情景。费用或风险预算缺失时按毛资金费排序，不表示净盈利。


## 全市场持续监控

```bash
# 默认每 60 秒一轮，持续运行；交互终端原地刷新两个 Top 10 榜
python3 -m funding_arbi.monitor

# 只跑一轮，或验证连续两轮
python3 -m funding_arbi.monitor --rounds 1
python3 -m funding_arbi.monitor --rounds 2 --interval 10

# 保留原来的单组合精细盘口分析
python3 -m funding_arbi.monitor --config configs/natgas.json --rounds 1
```

全市场批量获取 Binance USDⓈ-M 接口内所有在交易的普通／TradFi 永续，以及 Hyperliquid 原生和动态发现的 HIP-3 DEX。币本位 Binance COIN-M 不在本次线性合约范围。全量原始数据写入 SQLite `market_scans`。

只将 Binance 的 USDT/USDC/USD1 报价合约与 HL 精确同名标的列为**未验证研究候选**；其余合约仍采集但不参与配对榜。不做模糊别名匹配，不擅自转换 1000/k 单位。HIP-3 同名不代表相同参考月份或同等权益，全部候选均未获得交易资格。

短期榜每个合约对只保留当前起未来 8 小时内最佳毛资金费退出窗口，按每腿等名义本金 10,000 美元的静态费率代理排序。该扫描不逐一抓取全市场盘口，不扣费用，不预测基差，**不是净盈利榜**。HL 下一结算时间按本机时钟推算，当前费率复制到后续事件；不自动跨过已过期的下一结算时点。

长期榜仅对已有足够 30 天历史边界的组合展示历史资金费差，仍未验证中间完整性、基差、费用及持续性。无历史时不展示虚构的长期收益。每轮实时榜输出后，按合约对顺序补齐一组历史，默认请求 90 天；覆盖大量市场需要持续运行，下一轮显示新历史结果。重复启动会重新请求初始历史，数据库事件去重。

榜单与每轮报告写入原有报告表；最新 JSON 使用全市场结构（counts / short_term / long_term / errors / rejected）。源数据过期或下一结算时间失效会剔除；单个 DEX 失败保留其余覆盖并显示错误，本轮不沿用旧行情。每轮采集完成后刷新，接口变慢时实际刷新周期可能超过 interval。

### 年化展示口径

所有终端收益率统一为 365 天单利 APR（非复利 APY），JSON 保留原始费率及新增年化字段，年化字段为小数比例。

- 平台 APR = 当前每期费率 × 365 天 / 结算周期。
- 短期窗口 APR = 窗口累计费率差 × 365 天 / 从本轮计算时刻到退出时刻的时长。
- 历史 APR = 历史累计费率差 × 365 / 样本天数。
- 单组合模式按做多腿入场标记名义本金计算毛/净情景收益率，再按窗口时长年化；不是实际分配资金收益率。

此次仅统一展示，排序仍沿用原逻辑（全市场按窗口毛资金费、单组合按净情景金额或毛资金费），不因极短窗口的高年化改变选窗。临近结算时窗口 APR 可能极高，不代表机会可重复、可成交或未来一年收益。两腿平台 APR 之差通常不等于错峰窗口 APR。

## Deribit 期权公开数据与研究

独立入口，避免把期权误混入永续资金费率榜；无需 API Key，不含下单接口。

```bash
python3 -m funding_arbi.deribit instruments --currency USDC --output data/deribit_instruments.json
python3 -m funding_arbi.deribit summary --currency USDC --output data/deribit_summary.json
python3 -m funding_arbi.deribit orderbook --symbol BTC_USDC-25DEC26-50000-P
python3 -m funding_arbi.deribit deliveries --index btc_usdc --count 100
python3 -m funding_arbi.deribit trades --symbol ETH_USDC-30OCT26-2450-P --start-ms 1790928000000 --end-ms 1791014399999 --output data/deribit_trades.json
python3 -m scripts.research_deribit
```

`trades` 使用 history.deribit.com，按合约成交序号分页，保留同毫秒成交；空结果不代表数据完整。`--expired` 只请求接口可返回的到期合约，不保证完整历史合约目录。保留原始币种、合约乘数及 API 数量单位，不能将所有合约数量统一视为张数。

研究输出在 `data/research/deribit/`，含原始期权链、盘口、100 个每日交割价、选定到期合约的成交与 `report.json`。报价分析只计算 BTC/ETH USDC 线性期权；研究脚本的固定历史样本日期用于复现实验，并非自动滚动回测。当前期限选择限定 4–14、21–45、46–90 天区间；没有对应期限会明确记录缺失。

权利金年化是到期无赔付时的收益上限，分母为完整 10,000 USDC。历史成交情景不能视为自己的可成交回测，未模拟历史盘口、保证金路径和强平。研究说明见 [Deribit 卖期权分析](docs/deribit-options-research.md)。

## Deribit 卖 Put：ask1 Maker 挂单

新增独立交易入口 `funding_arbi.deribit_trade`。当前支持活跃的 **USDC 结算线性 Put**，不支持裸卖 Call 或币本位期权。`--amount` 是标的币数量，例如 ETH 合约的 `7` 表示 7 ETH；不是 USDC 金额，也不是统一的合约张数。

默认 **testnet + 仅预览**。主网预览无需密钥，也不会认证或发单：

```bash
python3 -m funding_arbi.deribit_trade sell --network mainnet \
  --symbol ETH_USDC-25DEC26-1400-P --amount 7 --label eth-put-20261125-01
```

程序读取提交前盘口的 ask1，发送 `limit`、`good_til_cancelled`、`post_only=true`、`reject_post_only=true`。盘口变化导致立即成交时，交易所拒单，不自动改价或改为 taker。没有 ask1、盘口超过 10 秒、合约到期、数量或价格精度不符都会拒绝。挂单后不会持续跟随新的 ask1，不保证成交；部分成交后剩余数量继续挂单。`gross_premium_if_fully_filled` 是全部成交才可能收到的毛权利金，不是成交收入。

认证从环境变量读取，测试网和主网独立：

- 测试网：`DERIBIT_TESTNET_CLIENT_ID`、`DERIBIT_TESTNET_CLIENT_SECRET`
- 主网：`DERIBIT_MAINNET_CLIENT_ID`、`DERIBIT_MAINNET_CLIENT_SECRET`

在本机设置密钥，API Key 需具备 `trade:read_write`，不需要提现权限。密钥不通过 CLI 参数传递；认证经 HTTPS POST 发送，token 仅保留在内存。代码不会自动加载 `.env`。

在已设置测试网密钥后，以下命令**会真实提交测试网订单**：

```bash
python3 -m funding_arbi.deribit_trade sell --network testnet \
  --symbol ETH_USDC-25DEC26-1400-P --amount 0.1 --label test-eth-put-01 --submit
```

测试网合约与主网不一定一致，请先查询该网络的可用合约或运行预览。要提交主网订单，显式使用 `--network mainnet --submit` 及主网密钥；提交时会重新读取 ask1，不保证和先前预览价格相同。

查单和撤单：

```bash
python3 -m funding_arbi.deribit_trade state --network mainnet --label eth-put-20261125-01

# 先预览撤单；加 --submit 才发送撤单
python3 -m funding_arbi.deribit_trade cancel --network mainnet --order-id YOUR_ORDER_ID
python3 -m funding_arbi.deribit_trade cancel --network mainnet --order-id YOUR_ORDER_ID --submit
```

查单保留交易所原始 `order_state`、`filled_amount`、价格等字段。撤单只能取消未成交部分，不会平掉已成交的期权仓位。

每次新订单使用唯一 `--label`。提交前先查询交易所是否存在该标签，并将提交意图以独占文件方式写入 `data/orders/deribit/<network>/<label>.json`。同一日志目录内重复标签拒绝提交；标签并不是交易所原生幂等键，不能防止不同机器使用不同日志目录同时提交。

网络异常、HTTP异常或响应不完整时，订单结果可能未知，**不自动重试**。先按标签查询并在交易所核对，不要仅更换标签重发；查不到记录也不一定意味着原订单没有提交。日志保留 `submission_intent` / `unknown` / `submitted` / `rejected_or_not_sent`。查询历史受交易所保留范围限制。

这是单次挂单执行工具，不是自动策略管理器：不会自动检查整个账户的风险预算、足额备付或现有仓位，不自动平仓、展期或追价；卖单可能抵消已有多头 Put，也可能建立空头。交易所仍执行保证金校验。下单数量和账户资金由操作者确认，预览里的 `strike_liability` 不是初始保证金。

接口依据：[private/sell](https://docs.deribit.com/api-reference/trading/private-sell)、[public/auth](https://docs.deribit.com/api-reference/authentication/public-auth)。本次验证包含单元测试及主网只读预览，未使用账户密钥，也未提交测试网或主网订单。

## V2 手动转账（开发中）

新增 [Telegram 手动跨所转账方案](docs/manual-transfer-v2.md) 与指令解析/鉴权/去重草稿层。可运行 `python3 -m funding_arbi.transfer_commands "/transfer binance okx USDT 100 arbitrum"` 本地预览；已增加 `python3 -m funding_arbi.telegram_transfer` 收件进程及 Binance → OKX 只读预检（需配置操作员 ID）；尚未实现真实提现，不能转账。

## Binance 现货卖出工具

运行 `python3 -m funding_arbi.binance_spot_sell` 只读预览按 ask1 卖出为 USDT 的清单。用户自行加 `--submit --batch 唯一编号` 才会提交真实 LIMIT_MAKER 卖单；支持 `--status --batch 编号` 查询，详情见 [使用文档](docs/binance-spot-sell.md)。

## Windows Server 部署

提供 UTF-8 滚动日志入口和开机计划任务脚本，异常退出后自动重启，只启动只读现货监控。参见 [Windows 部署步骤](docs/windows-deployment.md)。

## Telegram 手动执行 V2

现货买卖、USDT 跨所提现的预览/确认/查状态流程已加入，默认 `live=false`；不会因启动接收器自动交易。支持平台、地址白名单、额度、未知结果处理和 Windows 独立任务见 [Telegram 执行文档](docs/telegram-actions-v2.md)。
