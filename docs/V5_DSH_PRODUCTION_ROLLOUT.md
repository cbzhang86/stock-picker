# Stock-Picker V5：DSH 分阶段生产切换手册

更新日期：2026-12-04

## 1. 本次启用边界

核心目标保持不变：交易日尾盘生成 A 股候选，由人决定是否买入，目标在下一交易日按纪律卖出；系统不自动下单。

本阶段仅把“G 模型当日成交额因子缺少严格同口径 14:50 历史样本及独立 OOS”从硬熔断改为显著风险提示。以下门禁继续生效：

- 交易日和连续竞价时间；
- 全市场报价新鲜度、股票池来源和覆盖率；
- 候选日线必须覆盖最近完整交易日；
- 成交额必须为有来源标识的人民币真实字段，覆盖不足时停推；
- ST／退市、涨跌停代理、盘口卖一、数量为正及报价接收时点；
- 推荐、事务提交、报告输出各阶段的二次时效检查；
- 5 日运营证据、60 日独立前向 OOS、统一成本账本和人工批准的总验收。

因此，V5 现在可以在数据合格时输出带代码的 G 模型正式候选，但 `production_ready` 在完整证据形成前仍为 `false`。正式候选仍只是人工决策输入，不是收益承诺。

## 2. 当前文件是否需要“覆盖”

不需要把 V5 文件复制到另一个旧目录。当前生产注册表已经指向原项目路径：

`C:\Users\Administrator\Documents\stock-picker-v2\scripts\run_v5_scheduler_daemon.py`

V5 是在同一仓库、同一路径上的增量升级。当前运行分支为 `codex/v5-stage1`，守护进程读取的就是该工作区文件。手工逐文件覆盖容易遗漏迁移、测试和回滚关系，禁止这样部署。

要把版本正式并入 `main`，应在保护现有未提交文件后审阅并合并整个分支；不得使用 `git reset --hard`、不得清理未跟踪文件，也不得覆盖 `data/cache/trade_calendar.json`。当前工作区有用户自己的交易日历修改和运行状态，切分支或合并前必须再次记录 `git status --short` 和该文件 SHA-256。

## 3. 旧入口与 V5 入口映射

| 职责 | 原项目 | V5 生产路径 | 切换收益 |
|---|---|---|---|
| 调度宿主 | 外部任务直接运行 `daily_job.py`，曾在 15:11 才启动 | `run_v5_scheduler_daemon.py` 每 30 秒轮询，14:25 预热、14:50 调用受支持入口 | 降低宿主延迟；有互斥、有限重试、心跳和回执 |
| 单次生产入口 | 直接运行 `daily_job.py` 或 `eod_stock_picker.py` | `run_v5_production.py` → `daily_job.py --host-briefing` | 唯一运行标识、超时、查重、日志和可核验结果 |
| 短线选股 | `eod_stock_picker.py --mode short` 可被直接调用 | 仍复用原策略，但正式落库只能经过生产事务入口 | 避免直接调用产生半成品或重复正式记录 |
| 报告 | 同日报告可能被旧任务误复用 | 本次报告、简报、路径和 SHA-256 与运行回执绑定；不同尝试不覆盖 | DSH 能确认拿到的是“本次”结果 |
| 预测库 | `data/db/predictions.db` | 保留原库和历史行，新增 V5 来源、事务和文件审计表 | 历史不覆盖，正式推荐可追溯 |
| 行情证据 | 日线缓存和即时行情口径混杂，尾盘才逐股补抓历史行情 | `intraday_quotes_v5.db` 保存同运行全市场快照；`v5_kline_factor_cache.db` 保存 BaoStock 未复权日线、除权参考价、人民币成交额、采集时点和单位，策略在尾盘只读缓存 | 能复核当时系统真正看到了什么，避免尾盘外部接口风暴及除权跳变污染因子 |
| 股票池 | 当前名单隐式参与历史和生产 | `universe_v5.db` 保存来源、完成时间和快照编号 | 防止名单过期或运行内发生漂移 |
| 交易日历 | `trade_calendar.json` 会被旧逻辑联网改写 | 用户文件只读；运行时使用 `data/run_state/v5_trade_calendar.json` | 不覆盖用户修改；过期和跨年状态可见 |
| 模型研究 | 旧 T+1 代理和多套指标混用 | 独立前向面板、影子趋势／反转模型、统一账本、冻结证据包 | 报价代理、模拟成交和真实交易不再混称 |
| 验收 | 测试通过或有报告即被视为可用 | `reference_service_ready`、`formal_data_ready`、`model_ready`、`production_ready` 四层分离 | 允许逐步启用但不虚报生产成熟度 |

## 4. DSH 当前生产运行方式

### 4.1 日常自动运行

当前用户登录后，注册表项 `StockPickerV5Scheduler` 启动唯一的 `pythonw` 守护进程。正常交易日流程为：

1. 14:15–14:25：仅在日历未知时刷新；12 月 15 日后还主动检查下一年覆盖。单次 90 秒、至少间隔 120 秒、每天最多两次。
2. 14:25–14:45：检查当日股票池及最近完整交易日的日线／真实成交额缓存，缺失时分别预热；各自最多两次。日线单次任务最长 900 秒，不阻塞 14:50 后的缓存只读策略计算。
3. 14:50 起：调用 `run_v5_production.py`，同日正式成功后不再重复。
4. 14:45–14:57 内且全部数据门禁通过时，允许生成正式候选；晚运行仍生成参考简报，但不能伪装成 14:50 信号。
5. 生产完成后自动更新验收快照和影子前向样本；15:10–16:00 在当日简报已成功的前提下，优先追加当日完整日线，为下一交易日准备成交额历史。盘后增量失败时，下一交易日 14:25 前还会有限补救。

### 4.2 DSH 必查状态

在 PowerShell 中执行：

```powershell
Set-Location 'C:\Users\Administrator\Documents\stock-picker-v2'

# 只能有一个守护进程
Get-CimInstance Win32_Process |
  Where-Object { $_.Name -eq 'pythonw.exe' -and $_.CommandLine -match 'run_v5_scheduler_daemon.py' } |
  Select-Object ProcessId, CreationDate, CommandLine

# 心跳应持续更新；盘前通常为 wait_for_window
Get-Content 'data\run_state\v5_scheduler_daemon.json'

# 日线预热状态及缓存；coverage.sufficient=true 才表示达到 80% 门槛
Get-Content 'data\run_state\v5_kline_prewarm.json' -ErrorAction SilentlyContinue
Get-Item 'data\cache\v5_kline_factor_cache.db'

# 查看当日生产日志和最新回执
Get-Content 'data\logs\v5_scheduler_daemon.log' -Tail 80
Get-ChildItem 'data\run_state\v5_scheduler' -File |
  Sort-Object LastWriteTime | Select-Object -Last 4 FullName,LastWriteTime

# 查看自动验收；production_ready=false 不妨碍查看正式候选，但禁止宣称模型已验收
Get-Content 'data\run_state\v5_acceptance_latest.json'

# 查看股票池／ST／退市名称状态的前向 PIT 覆盖；缺失历史不会回填
python scripts\audit_v5_pit_coverage.py

# 下一次合格 14:50 运行后应出现独立模型影子库；它只留研究证据，不改变生产评分
Get-Item 'data\cache\model_shadow_v5.db' -ErrorAction SilentlyContinue

# 核对冻结 ElasticNet 工件；release_eligible 必须保持 false
python -c "from core.model_challengers_v5 import load_challenger_artifact; print(load_challenger_artifact('references/v5_elastic_net_proxy_artifact_20261204.json'))"

# 冻结后的前向模型成熟度；首个可计入日为 2026-12-07，T+1 后才会成熟
python scripts\audit_v5_model_shadow.py --start 2026-12-07 --end 2027-03-31 --top-n 3
```

`v5_acceptance_latest.json` 是最近一次自动生产运行生成的快照。首次部署新版本后、下一次生产任务完成前，它可能仍显示旧版本的门禁文字。需要即时复核当前代码口径时，运行只读审计；返回码 1 表示总验收尚未通过，不等同于审计程序故障：

```powershell
python scripts/audit_v5_production_acceptance.py `
  --start 2026-12-02 `
  --end (Get-Date -Format 'yyyy-MM-dd')
```

当天需要检查的成功条件：

- 14:25 左右出现成功股票池快照，或正式运行自行取得新鲜快照；
- `v5_kline_factor_cache.db` 的 `required_date` 覆盖最近完整交易日，`source=baostock`、`volume_unit=shares`、`amount_unit=CNY`、`return_reference=provider_preclose`，成交额及除权参考价合格覆盖不低于 80%；
- 14:50 后只有一个 `briefing_ready` 成功回执；
- `host_status=formal` 才是带代码的尾盘候选，`reference` 只表示参考简报；
- 回执中的简报文件存在且 SHA-256 一致；
- 当日盘中快照 `decision_eligible=1`、覆盖率达到门禁；
- 风险提示中明确保留 G 模型 14:50 同口径证据不足的说明。
- 当次正式运行日志包含“已保存真实尾盘模型挑战者因子矩阵”，且 `model_shadow_v5.db` 的运行标识与当次调度一致；缺失时不得把该日计入挑战模型 OOS 样本。

### 4.3 只在自动任务漏跑时人工补执行

不得直接运行 `eod_stock_picker.py` 或 `daily_job.py` 作为生产补单。确认当天没有成功回执后，只能使用：

```powershell
python scripts/run_v5_production.py `
  --scheduled-date (Get-Date -Format 'yyyy-MM-dd') `
  --trigger dsh_manual_recovery `
  --timeout-seconds 1800
```

晚于尾盘窗口时该命令只应生成参考简报。不得把晚跑结果改名成正式推荐，也不得补造 14:50 行情。

### 4.4 记录人工委托和真实 T+1 成交

推荐系统不会连接券商，也不会自动下单。DSH 只能在用户完成委托后，把券商订单回报、成交回报和费用凭据明确录入独立账本。默认数据库为 `data/run_state/v5_manual_trade_ledger.db`；它与预测库、研究账本和模型影子库隔离。

首次使用时建立一个长期账户账本，`created-at` 和后续全部时间均使用无时区北京时间：

```powershell
python scripts\v5_manual_trade_ledger.py init `
  --ledger-id actual-account-1 `
  --initial-cash 100000 `
  --created-at 2026-12-07T09:00:00
```

买入订单必须记录信号、委托和券商订单编号。若来自正式推荐，还必须同时提供推荐运行标识、名次及当次报告文件；命令会保存报告 SHA-256，而不是只相信文件名。券商导出文件、截图归档或交割单用 `--evidence-file` 固定摘要，文件内容不会被解析、复制或上传：

```powershell
python scripts\v5_manual_trade_ledger.py order `
  --ledger-id actual-account-1 --order-id 20261207-600000-buy-1 `
  --external-order-id <券商订单编号> --code 600000 --side buy `
  --signal-time 2026-12-07T14:50:05 --signal-price 10.00 `
  --submitted-at 2026-12-07T14:50:20 --limit-price 10.01 --quantity 100 `
  --arrival-time 2026-12-07T14:50:05 --arrival-price 10.00 `
  --recommendation-run-id <当次scheduler_run_id> --recommendation-rank 1 `
  --recommendation-report-file <当次正式报告路径> `
  --evidence-source broker_order_export --evidence-reference <本机归档编号> `
  --evidence-file <券商订单回报文件>
```

每笔实际成交单独追加。`fee` 必须是最终实际费用；费用分项 JSON 必须恰好包含 `commission`、`transfer`、`stamp`、`other`、`total`，合计须与 `fee` 一致。部分成交重复执行该命令，未成交不得补造成交：

```powershell
python scripts\v5_manual_trade_ledger.py fill `
  --ledger-id actual-account-1 --order-id 20261207-600000-buy-1 `
  --external-fill-id <券商成交编号> --filled-at 2026-12-07T14:50:23 `
  --price 10.01 --quantity 100 --fee 5.01 `
  --fee-components-json <费用分项JSON> `
  --evidence-source broker_fill_export --evidence-reference <本机归档编号> `
  --evidence-file <券商成交回报或交割单>
```

未成交撤单使用 `cancel`，券商拒单使用 `reject`。T+1 卖出仍先用 `order --side sell --exit-reason t1_exit`，再按真实回报使用 `fill`；账本会拒绝买入当日卖出和可卖股数不足。每个交易日 15:00 后用 `mark --prices-json` 保存全部持仓的收盘估值及来源；缺少逐交易日估值时仍可审计逐笔净盈亏，但不会计算组合 Sharpe、最大回撤或 Calmar。

只读审计：

```powershell
python scripts\v5_manual_trade_ledger.py audit --ledger-id actual-account-1

python scripts\audit_v5_production_acceptance.py `
  --start 2026-12-07 --end (Get-Date -Format 'yyyy-MM-dd') `
  --manual-ledger-id actual-account-1
```

事件只能按实际发生顺序追加，事件内容、顺序和尾部锚点由 SHA-256 链复核。该链可发现数据库内保留记录的改写、重排或单独截尾，但不能证明外部券商文件本身真实；因此凭据原件仍须保留并备份。实际人工交易可回答“账户真实赚亏多少”，但人工二次筛选会产生选择效应，不能替代全推荐队列至少 60 个独立 OOS 日的模型验收。

## 5. 安装、重启与回滚

首次安装当前用户调度：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass `
  -File scripts/install_v5_user_scheduler.ps1 -Install
```

已有登录项时，安装器会拒绝覆盖。需要重新注册或重启时，先确认命令行确为本项目，再按顺序执行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass `
  -File scripts/install_v5_user_scheduler.ps1 -Uninstall

powershell -NoProfile -ExecutionPolicy Bypass `
  -File scripts/install_v5_user_scheduler.ps1 -Install
```

回滚调度但保留所有证据：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass `
  -File scripts/install_v5_user_scheduler.ps1 -Uninstall
```

本次解除 G 模型口径硬熔断没有数据库迁移，也没有修改生产权重。代码回滚应使用对应 Git 提交的 `git revert`，然后重新安装／启动守护进程。回滚不得删除 `predictions.db`、盘中快照、影子库、报告、日志或回执。

## 6. 与阶段 0 初始项目相比的主要改进

1. **从“任务可能盘后才启动”变成可观测的尾盘生产链。** 预热、14:50 调度、互斥、有限重试、超时、唯一回执和心跳把迟到原因定位到具体阶段。
2. **从“有缓存就用”变成按最新交易日、来源和时点验证。** 过期缓存、部分响应、来源降级和跨年未知均有明确状态，不能静默生成正式候选。
3. **分钟数据不再凭函数名假定正确。** Mootdx 频率、800 条分页限制、量额单位和 VWAP 语义被拆开验证；不完整或事后下载数据不能冒充当时可得数据。
4. **14:50 行情与收盘价分离。** 连续竞价快照、接收时间、卖一观察和 14:57 收盘集合竞价不再混为一个“收盘成交价”。
5. **T+1 目标重新成为主口径。** 信号日尾盘入场与严格下一交易日退出分别记录；停牌、跌停、未成交和延后退出不会被强行算成正常 T+1 收益。
6. **统一订单／成交／费用账本。** 订单、部分成交、撤单、退出原因、费用、滑点和净收益可以从同一账本复算，逐笔指标与组合指标不再各算一套。
7. **历史与研究证据分层。** PIT 股票池、行情快照、事件可用时间、Purged／Embargo、Walk-forward、DSR/PBO、因子 IC/消融和模型比较都有明确接口；代理数据不会自动成为生产证据。
8. **趋势与反转并行影子采集。** 不预设方向优劣，保存同一真实横截面的预注册评分，并能从源快照重放验证。
9. **正式推荐原子化。** 推荐、报告、简报和文件摘要绑定同一事务；失败、重复运行或时效失效不会覆盖旧记录。
10. **测试与生产数据隔离。** 全量测试在 SQLite 一致性副本中运行，带套件超时和进程树清理，避免测试污染活跃 WAL 或无限挂起。
11. **历史日线移出尾盘关键路径。** 一次性引导建立至少 30 个真实完整交易日，日常按完整交易日增量；策略只读来源明确的本地缓存，缺失保持缺失并由覆盖门禁处理，不再在 14:50 后串行访问数百只股票的外部接口。

这些改进主要提升的是准时性、数据真实性、可解释性、可恢复性和统计可信度；它们不能自动把一个尚未验证的模型变成盈利模型。

## 7. 相对原 V5 规划仍未补齐的缺口

| 缺口 | 当前状态 | 补齐方式 |
|---|---|---|
| 5 个真实运营交易日 | 当前只有 2 日，且首日缺合格快照 | 守护进程连续运行；旧坏日滚出最近 5 日窗口后再验收 |
| 60 个独立前向 OOS 日 | 影子模型只有 1 个 cohort、0 个成熟 cohort | 每日冻结 14:50 入场，严格用下一交易日同尾盘退出；不补造历史 |
| G 模型 14:50 同口径证据 | 本次只取消硬熔断，证据缺口仍存在 | 将当日成交额定义冻结为明确的截至时点特征，用真实前向样本与不含该因子的基准配对比较 |
| 实际成交和滑点 | 当前主要是报价与研究回放 | DSH／用户记录实际委托、成交、未成交、费用和退出；与统一账本逐笔对账 |
| 实际券商成本 | 账本可重放声明费率，但尚未核对用户账户 | 提供券商费率单并冻结版本；避免与交易所费用重复计提 |
| 历史股票池／ST／退市完整性 | 12 月 3–4 日旧快照只保存过滤后的代码；新的原始状态快照尚待首个交易日采集 | 守护进程按日同时冻结完整当前名册、原始名称及 ST／退市名称状态；用 `audit_v5_pit_coverage.py` 量化，缺失日期保持未知 |
| 模型横向比较 | 已有等权、线性、Meta-Labeling 和市场状态研究组件，真实样本不足 | 在同一数据、成本、执行和时间切分下比较；保留全部试验，不只展示赢家 |
| 免费日线源稳定性 | 2026-12-04 一次性引导已成功，但全市场单日接口曾超过 300 秒，逐股通道也出现连接退化 | 盘后优先增量、尾盘前有限补救；持续审计覆盖率和耗时，失败只降为参考简报，不使用代理成交额 |
| 分年度／分状态稳健性 | 工具和审阅契约已建立，真实前向窗口不足 | 60 日只是最低门槛；继续滚动积累并做分状态置信区间和回撤审查 |
| CI 与离线灾备 | 本机隔离门禁完整，仓库仍无权威远程 CI | 后续接入只读依赖／脱敏夹具的 CI；定期演练从备份恢复到新库，禁止在生产原件试演 |

## 8. 分阶段放行判定

- **阶段 A——参考服务：** 晚跑也交付参考简报，不含可冒充 14:50 的正式信号。
- **阶段 B——当前启用：** 数据门禁全部通过时允许输出 G 模型正式候选，并显著展示未验证口径提示；只供人工小规模观察。
- **阶段 C——运营稳定：** 最近 5 个交易日调度、快照、报告和影子采集全部通过。
- **阶段 D——模型验收：** 至少 60 个独立 OOS 日，统一账本扣费后净期望为正，相对冻结基准的配对置信区间下界为正，并完成分年度、市场状态、多重检验和人工批准。

只有阶段 D 才能把 `production_ready` 解释为模型与生产链共同通过；在此之前，正式候选仍须控制仓位并由人独立判断。

## 9. 模型挑战赛当前状态

已冻结生产 G，并完成 Logistic、ElasticNet、梯度提升树、LightGBM 和三组 G 消融的同窗口日线代理初筛。该初筛使用完整 T 日数据，不代表 14:50 可得性或真实成交，结果文件明确禁止放行；其作用是把值得投入真实前向样本的算法从猜测变成可复查清单。

生产任务现会把合格 14:50 横截面的 G 因子矩阵写到独立 `data/cache/model_shadow_v5.db`，并从 2026-12-07 14:50 起同时保存冻结 ElasticNet 的前向分数，供后续用相同真实时点、相同 T+1 标签和相同成本比较。这个 ElasticNet 只由完整日线代理训练，工件固定 `release_eligible=false`；它不参与生产排序、简报选股或权重更新。DSH 不需要安装 LightGBM 来运行生产推荐；只有研究挑战者训练需要 `pip install -r requirements-research.txt`。在模型阶段 D 通过前，不得覆盖 `data/weights/v1.json`，也不得把代理报告中的高收益写进生产简报。

统一验收 JSON 的 `model_challenger_maturity` 会自动列出冻结 G、三组 G 消融和 ElasticNet 的 cohort 数、成熟 cohort、胜率、Profit Factor、日收益代理、回撤代理及相对 G 的配对区块 Bootstrap。该字段使用入场卖一与 T+1 同时点买一，只是偏保守的报价侧比较；它明确保持 `execution_verified=false`、`costs_applied=false`，不能代替人工成交账本和券商费用。

同一字段还包含冻结的成本敏感性，而不是只看毛收益。三个预注册情景均假设每只证券按 10,000 元报价名义金额，佣金率 0.03%、单边最低 5 元、过户费率 0.001%、卖出印花税率 0.05%，并分别增加每边 0、5、10 个基点的不利滑点。输出保存完整情景和规范 SHA-256；达到 20 个对齐日后，每个情景单独将挑战者与冻结 G 做配对区块 Bootstrap。以上费率只是统一比较用的零售账户假设，不代表用户券商真实费率，也未处理盘口数量、排队或部分成交，所以 `cost_sensitivity_applied=true` 不会把 `costs_applied` 或 `execution_verified` 改成真。真实净收益仍以 4.4 节人工成交账本为准。

## 10. 股票池与风险名称状态的前向 PIT 采集

原 `universe_v5.db` 只保存已经按当前名称过滤后的代码，不能回答“哪些 ST／退市名称证券在当时被排除”。从本版本起，14:25 股票池预热先把 AkShare 当前名册中沪深候选范围的代码、原始名称、`listed`、名称推导的 `st` 与 `delisting` 追加到独立 `data/cache/universe_status_v5.db`，再把过滤后的可选代码写入原股票池库。两库使用相同来源和同一采集时点；状态库不覆盖旧行。

这里的 `effective_at` 与 `available_at` 均等于真实观察时间，只说明该时刻已看到此状态，不反推风险警示何时首次生效，也不把名册缺席解释为已经退市。`suspended` 保持未知，正式执行资格仍由当次新鲜行情、交易状态与既有质量门禁判断。

只读审计命令：

```powershell
python scripts\audit_v5_pit_coverage.py

# 审核指定区间是否逐交易日具备成对快照；默认至少要求 60 个交易日
python scripts\audit_v5_pit_coverage.py `
  --start 2026-12-07 --end 2027-03-31
```

`forward_selection_ready` 只表示审计时点存在同日、同源、同采集时点且未过期的股票池与状态快照，并且由原始状态重算的可选代码集合完全一致。`historical_research_ready` 还要求独立只读交易日历给出的全部预期交易日均有有效成对快照，且不少于 60 日。统一生产验收会展示 `pit_universe_coverage`，但历史 PIT 成熟度暂不替代当次盘中快照门禁，也不会单独开启 `production_ready`。

## 11. 除权除息参考价与因子连续序列

原 `v5_kline_cache.db` 虽保存未复权执行价格和真实成交额，但丢弃了 BaoStock 响应中的 `preclose`。除权除息日的原始收盘价不能直接与前一日原始收盘价计算策略收益，否则会把公司行为机械价差误当成趋势或反转。新版本改用独立 `v5_kline_factor_cache.db`：原始 OHLC 继续用于执行和展示，日收益用当日 `close / preclose - 1`，再累乘为仅供 MACD、均线、20 日动量及相关性使用的 `factor_close`。

正式因子链要求最近窗口的 `preclose` 全部来自供应商并大于零；旧缓存、缺字段或用前一行收盘价代替时，数据质量门禁失败并允许生成参考简报。守护进程发现旧格式基础缓存时会自动重新拉取最多 35 个真实完整交易日，而不是推算缺失参考价。新缓存是独立文件，不覆盖旧缓存；回滚代码即可重新读取旧文件，新文件保留供审计。
