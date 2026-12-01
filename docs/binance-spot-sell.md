# Binance 现货 ask1 挂单卖出

脚本：`funding_arbi/binance_spot_sell.py`。读取 Binance 现货可用余额，选择直接 USDT 现货交易对，按当时 ask1 提交 SELL / LIMIT_MAKER。默认只预览；实际提交仅由用户自行运行带 --submit 的命令触发。

## 运行

使用根目录 .env 的 BINANCE_API_KEY / BINANCE_API_SECRET。查询需要相应只读权限；用户实际执行需要 API 现货交易权限，无需提现权限。

预览（无下单）：

```bash
python3 -m funding_arbi.binance_spot_sell
```

输出每币数量、ask1 和全部成交时的毛额，逐项显示跳过原因，保存 `data/orders/binance_spot_sell/preview.json`。

用户自行提交真实订单：

```bash
python3 -m funding_arbi.binance_spot_sell --submit --batch sell_001
```

这会处理运行时账户所有满足规则的现货可用资产，包括 ETH、BNB、USDC 等；仅 USDT 本身不卖。提交命令会重新生成候选，并在每笔提交前重新读取余额、挂单和 ask1，并非执行上次 preview.json 中的固定价格计划。单笔数量不会超过本次执行开始时计算的数量。前一次预览与本次提交之间新增的持仓可能进入本次候选；需要先确认账户范围符合预期。

查询成交/挂单状态（只读交易所接口）：

```bash
python3 -m funding_arbi.binance_spot_sell --status --batch sell_001
```

Windows 将 python3 换成 python 即可。--journal-dir 可改变本地日志目录，但应始终使用同一目录，以保留重复请求保护；不支持多台机器共享执行。

## 数量、价格与跳过规则

- 只使用 free 余额，不动冻结资金、不撤已有挂单、不赎回理财、不划转其他账户。
- 数量按 LOT_SIZE.stepSize 向下取整，尾数保留；检查最小/最大数量、PRICE_FILTER、MIN_NOTIONAL / NOTIONAL。
- 无直接 USDT 交易对、交易暂停、不支持 LIMIT_MAKER、该基础资产任一现货市场已有挂单、数量或金额太小均跳过。
- 超过单笔最大数量/金额也跳过，不自动拆单。
- 卖价使用查询时的真实 ask1，不把价格改为 bid1。提交前本地报价超过 5 秒则不提交。
- LIMIT_MAKER 如果会立即成交成为 taker，由交易所拒绝。程序不会降价、改用普通 LIMIT 或市价单，也不会自动重报。
- 价格百分比限制、账户订单数等动态规则仍由交易所最终检查；脚本不声称本地预检覆盖了所有交易所限制。
- 预计毛额为数量乘 ask1，未扣费且不保证成交。成交手续费取决于账户实际规则。
- 挂单后不持续追踪 ask1、不自动撤改单。--status 返回交易所 status、executedQty、cummulativeQuoteQty 等；提交成功不等于全部卖出，累计报价成交额也不是扣费后的净到账。

## 提交记录与未知结果

每次使用唯一 batch（1–20 位字母、数字、下划线或短横线；preview 保留）。本地先独占创建批次文件，再在每笔请求前持久化 SUBMITTING 意图和固定 clientOrderId。执行进程使用跨平台文件锁。

同批次永不重复提交，包括已经全部成交的批次。每笔请求只发一次，不做写请求自动重试。明确拒绝或读取失败停止后续提交；超时、服务端错误、响应无法确认等记 UNKNOWN 并停止。批次状态 SUBMISSION_FINISHED 只表示提交循环结束，不表示全部成交。

任何历史批次存在 SUBMITTING / UNKNOWN 时，新批次也被阻止。先运行 --status：只有通过 clientOrderId 查到 symbol、订单 ID 和客户端 ID 匹配的真实订单，才将本地未知记录更新为已确认提交。查询不到订单不能证明之前未提交，不能靠换批次名盲目重发；需要结合交易所订单/成交记录人工核对。不要删除或手动伪造日志绕过检查。

若已经提交的订单仍挂着，可在 Binance 官方界面自行管理；本脚本没有撤单功能。

## 验证

180 项项目测试通过。新增测试覆盖精度向下取整、ask1、零碎资产和暂停交易、现有挂单、持久化先于下单、批次去重、跨批次未知结果拦截、超时不重试、状态查询、错误脱敏及默认预览不提交。

2026-11-27 真实只读预览取得 4 笔候选：ETH、BNB、USDC、POL，毛额约 307.05 USDT。只是当时的快照，不代表下次运行相同。开发验证未发出真实下单或撤单请求。

参考：[Binance 交易过滤规则](https://developers.binance.com/en/docs/products/spot/filters)、[Binance 现货下单](https://developers.binance.com/en/docs/catalog/core-trading-spot-trading/api/rest-api/trade)。
