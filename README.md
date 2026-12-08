# 🏛️ A股智能选股系统

[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green)](#许可证)
[![Skill](https://img.shields.io/badge/Skill-SKILL.md-8A2BE2)](SKILL.md)

**Stock-Picker V4.5（2026-12-08 数据源加固版）— 全栈多因子量化选股框架**

17 个数据源健康登记键 / 12 个网络主机 / 21 个因子口径 · 短线尾盘 + 长线持股双策略 · 真实 K 线回测引擎 · OOS 验证权重 · 市场宽度闸门 · 专家 Ensemble 第二意见（覆盖率门控） · 复盘笔记预测-对账闭环

[简体中文](README.md) · [English](README.en.md)

> **当前基线（2026-12-08 实测）**：全量 **1077 单元测试通过 / 0 失败**（144 个测试文件，约 2 分钟）；隔离动态冒烟 **35 通过 / 0 失败**；一键门禁 **10 通过 / 0 失败 / 1 告警 / 2 跳过**（告警来自绩效漂移监控：PSI=0.276 超 0.25，且基准窗口仅 23 天 < 声明 60 天）。V5 审计链尚未完成生产验收。
>
> **历史状态（2026-09-21）**：代码冻结（稳定版 v-G），进入观察期。当时规模为 565 个用例 + 门禁 9/0 全绿。
>
> **本次增量（2026-12-08）**：数据源加固五件事——腾讯行情单点依赖补新浪备用源、股票池补 689/302 代码段、长线三因子补缺失让渡判定、证据链环境变量改由调度层注入、候选池 5 分钟线纳入盘后备料。逐项说明见 [数据源](#数据源) 与 [已知限制](#已知限制与真实风险)。

---

## 目录

- [项目简介](#项目简介)
- [功能特性](#功能特性)
- [快速开始](#快速开始)
- [短线策略](#短线策略)
- [回测引擎](#回测引擎)
- [权重体系](#权重体系)
- [系统架构](#系统架构)
- [数据源](#数据源)
- [数据现状](#数据现状2026-12-08-实测)
- [自动化时间表](#自动化时间表)
- [已知限制与真实风险](#已知限制与真实风险)
- [AI 助手集成](#ai-助手集成)
- [致谢](#致谢)
- [许可证](#许可证)

---

## 项目简介

Stock-Picker 是一个面向 A 股市场的全栈量化选股系统，覆盖从数据采集、因子计算、策略评分到回测验证的完整闭环。

A 股量化投资面临三大核心问题：

- **数据源分散** — 行情、资金流、龙虎榜、北向资金分布在不同平台
- **接口易被封** — 东方财富 WAF 风控拦截非浏览器 HTTP 请求，同花顺按日返回整日榜
- **策略验证难** — 缺乏真实历史数据用于回测验证

本项目通过以下方案解决：

- **数据源优先级回退链** — mootdx TCP（永不封 IP）→ 腾讯 HTTP → 新浪 HTTP（备用）→ 东财限流
- **统一限流层** — 所有东财接口经 `em_get()` 串行限流
- **真实 K 线回测** — 零 `np.random`，无前视偏差，open_t1 严格 T+1 口径
- **权重按尾部收益说话**（V4.4 起）— 不照搬研报中位数，也不以 IC 高低分配权重，而是用「训练期寻优 → 持有期盲测」验证 Top-N 实际收益；方案 G 已通过 2.2 年全市场 OOS 验证与 6 个区间稳健性检验

---

## 功能特性

### 📊 数据能力 — 17 个健康登记键 / 12 个网络主机 / 8 路独立熔断

> 口径说明（2026-12-08 重新核对代码）：接入实体 **8 类**（mootdx / 腾讯 / 新浪 / 同花顺 / ASHareHub / 东财 / akshare / baostock），
> `core/data_engine.py` 里实际出现的网络主机 **12 个**，纳入健康状态登记 **17 个键**（`_source_status`），
> 纳入独立熔断 **8 个**（`_source_available`）。早期文档写作「8 数据源 / 16 网络端点」，端点数字无代码依据，已按实测更正。

- **mootdx TCP 直连** — K 线 + 财务快照 37 字段，永不封 IP，~0.1s/只
- **腾讯财经 HTTP** — 全市场 5000+ 只实时行情，主源，单批 400 只，实测全市场 ~3s
- **新浪财经 HTTP（新增备用源）** — 腾讯批次连续两次失败时自动接管，字段位与腾讯不同（成交量单位是「股」不是「手」），已按 0.01 换算；不提供换手率 / 量比 / PE / PB / 市值，这些列**置 None 而不是伪造 0**
- **同花顺 10jqka** — 强势股 + 题材归因，零鉴权，~0.24s
- **ASHareHub** — 个股北向持仓 / 资金流 / 技术因子 / 概念板块 / 财务指标，日配额 100 次/天（本地安全闸门 90）
- **东财 datacenter-web** — 北向资金日度净流入汇总，零鉴权（估算口径，简报标注 T-1）
- **东财（em_get 限流）** — 板块归属 / 龙虎榜
- **akshare** — 大单资金流 / A 股代码列表（名册分 18 段翻页，实测 85–143 秒）
- **独立熔断** — 8 个数据源独立熔断；恢复入口挂在 `get_all_quotes()`，10 分钟自动恢复
- **降级影响登记** — `_SOURCE_FACTOR_IMPACT` 显式声明每个数据源故障时波及的因子与权重合计，简报首屏警示不漏算（有守卫测试锁定）

### 🧠 策略能力

1. **短线尾盘** — 多因子加权评分 + 专家 Ensemble 第二意见 + 市场环境评估 → 初筛 5000+ → 预评分 → Top 200 详评 → 动态门槛 → 宽度闸门 → 仓位分配
2. **长线持股** — ROE + PE + PB 基本面评分，3-6 个月持有周期（5 因子：fundamental 0.40 / momentum 0.25 / valuation 0.20 / institutional 0.15 / north_flow 0.00）
3. **市场宽度闸门**（V4.5）— 用「站上 MA20 的股票占比」判定今天能不能建仓：宽度 ≤ 40% 整日不建仓；宽度 ≥ 65% 推 3 只、55%~65% 推 2 只、其余 1 只
4. **策略健康度展示** — kill-switch 从「触发即停推」改为「健康度提示」：近 20 个有结果交易日的累计收益随推荐下发（`rec['strategy_health']`），简报渲染风险提示，是否参与由使用者权衡
5. **影子推荐**（V4.4）— 极端市况（极差市停推 / 拥挤度断路器 / 门槛零达标）当日照常评分并以 `mode='shadow'` 落库，但不下发、不进正式统计——破解「停推日不落库 → 永远攒不出冰点期该不该推证据」的样本删失
6. **市场环境感知** — 涨跌比 / 打板情绪复合分（封板率×0.4 + 连板晋级率×0.3 + 昨日涨停溢价×0.3）/ 中位数涨幅 / 强势股数 / 北向资金 → 综合分
7. **技术评分** — 6 维度系统化评分（趋势 30 + 乖离 20 + 量能 15 + 支撑 10 + MACD 15 + RSI 10）
8. **组合优化** — 评分加权仓位分配，单只上限 40%、保底 10%
9. **缺失数据三语义**（V4.4）— 因子缺失**让渡**（权重分给有数据的因子，不冒充中性 50）、专家覆盖率不足**弃权**、其余如实计入；每处显式声明，与 OOS 的 NaN 剔除口径对齐。2026-12-08 补齐长线三因子（fundamental / valuation / institutional）的让渡判定——此前它们缺失时会静默按 50 分计入，长线 0.40 权重实际被中性化
10. **专家 Ensemble 第二意见** — 5 维独立评分与主模型差异检测：一致微调上拉、分歧降权、严重冲突（Δ>25）标记并降仓；维度覆盖率 < 40% 时**弃权**而非失明压分（`MIN_EXPERT_COVERAGE=0.40`）
11. **组合层风控三件套** — 同板块最多 2 只 + 持仓两两相关性 ≤0.85 + 波动率保险丝（全市场中位涨幅超 3% 触发降仓）
12. **追高惩罚** — 当日涨幅 >7% 按线性砍分（最高 -50%），依据 A 股短线反转效应
13. **执行证据链**（V5）— 每笔推荐可回溯到当时的行情快照、特征 spec hash 与模型版本；由调度层注入 `V5_SCHEDULER_RUN_ID` 等环境变量后自动开启（2026-12-08 前该变量无人写入，证据链自 2026-12-04 起停摆）
14. **复盘对账闭环**（V4.4）— 每日为 Top-5 写结构化复盘笔记（LLM 只填 thesis / key_factors / prediction / missed_risk），T+1 由程序回填真实涨跌并对照，周命中率 ≤50% 即熔断；月度把 bad 笔记高频标签蒸馏为候选规则（LLM 产生假设，量化验证决定采纳）

### 🔄 自学习反馈闭环

1. SQLite 持久化存储每次推荐及因子分解得分（`(date, code, mode)` 唯一索引防重，批次级）
2. 自动回填 T+1 / T+5 / T+20 真实收益（独立脚本 `backfill_pending.py`，每日 23:00 定时）
3. Ridge 回归将因子得分映射到实际收益率（`check_and_report()` 只产报告，**不自动写入**）
4. 权重校准主路径：`calibrate_weights.py` 按 walk-forward OOS IC 分配（三口径取悲观值、负 IC 归零、单因子上限 0.50）；`--apply` 有**双闸门**——人工审批 + `--accept-ic-objective` 显式确认（IC 目标与尾部收益判据存在已知分歧，必须人工对照），被拒时退出码 2 且不动 `v1.json`
5. 新权重持久化到 `v1.json`（加载优先级 v1.json > config.yml > DEFAULT_WEIGHTS），下次启动自动加载
6. 坍缩保护（单因子 ≥ 80% 跳过）、列名不匹配自动填充 0.5

---

## 快速开始

### 环境要求

- Python 3.10+，Windows / Linux / macOS
- 网络：国内国外均可（mootdx TCP 和腾讯 API 不受地域限制）

### 安装

```bash
git clone https://github.com/cbzhang86/stock-picker.git
cd stock-picker
pip install -r requirements.txt

# 可选：注册免费 ASHareHub API Key
export ASHAREHUB_API_KEY="ash_your_key_here"
```

### 第一次运行

```bash
python scripts/daily_job.py --time-mode eod
```

这是本产品唯一的可成交交付：每个交易日 **14:45–14:57**（决策窗口 14:45–14:56，留 1 分钟缓冲）由 `scripts/eod_stock_picker.py --mode short` 产出**评分排名清单**——代码、名称、总评分、建议仓位（默认最多 3 只、同一板块最多 2 只、弱市自动收缩）、所属板块、买入参考价，以及卖出纪律（**不设止盈 / 止损 4.0×ATR（自适应）/ T+5 时间止损**，从 `config.yml` 实时渲染）。推荐只数按市场宽度分档（宽度 ≥65% 推 3 只、55%~65% 推 2 只、其余 1 只）；宽度不足 40% 时整日不建仓。当天 14:53–14:57 你自己手动买入，之后按上述纪律手动卖出。窗口外只出参考简报、不发布正式推荐。产物在 `data/reports/short_<日期>.md` 与 `data/reports/short_<日期>_briefing.md`。

### 其他命令

```bash
# 查看模型状态和近期表现
python scripts/eod_stock_picker.py --status

# 长线策略
python scripts/eod_stock_picker.py --mode long

# 统一 CLI 入口：一个命令记住所有常用操作（8 个子命令）
python scripts/pick.py pick          # 尾盘短线选股（正式交付，交易日自动分流请用 daily_job）
python scripts/pick.py health        # 快速门禁
python scripts/pick.py backfill      # T+1/T+5/T+20 结果回填
python scripts/pick.py oos           # 全量 OOS 因子诊断
python scripts/pick.py backtest      # 回测
python scripts/pick.py prefetch      # 数据预取
python scripts/pick.py calibrate     # 权重校准建议（不自动生效）
python scripts/pick.py slippage      # 尾盘滑点校准

# 统一调度入口（6 种 time-mode：auto/eod/afterclose/prefetch/maintenance/nightly）
python scripts/daily_job.py                          # auto：交易日按时间自动分流
python scripts/daily_job.py --time-mode afterclose   # 15:05 后盘后备料（五条数据线）
python scripts/daily_job.py --time-mode nightly      # 19:00 后夜间预热（补当天 V5 快照）

# 回测验证（默认近 3 个月）
python scripts/run_backtest.py --mode short

# 回测版本对比
python scripts/run_backtest.py --list
python scripts/run_backtest.py --compare 1 2

# 回归门禁（任何代码/权重改动后必跑；--full 追加 OOS 面板诊断）
python scripts/evaluate_all.py

# V5 发布回归：在系统临时目录创建一致性副本，依次运行 V5 与全量测试
# 不要直接在生产工作区运行 unittest discover
python scripts/verify_v5_isolated.py                    # V5 + 全量 + 动态冒烟
python scripts/verify_v5_isolated.py --suite smoke      # 仅动态冒烟（35 项）

# 复盘笔记（预测-对账闭环）
python scripts/postmortem.py stats --days 7      # 命中率；退出码 1 = 熔断
python scripts/postmortem.py candidates --month 2026-09

# 门槛重校（≥15 个交易日实测后使用）
python scripts/recalibrate_thresholds.py --from-run-context

# 健康检查（10 项）
python scripts/verify.py
```

`verify_v5_isolated.py` 会排除锁文件和 SQLite WAL/SHM 旁路文件，并在私有暂存区
取得稳定的主库/WAL 副本后通过 SQLite backup API 生成可校验数据库；测试写入只发生在
临时工作区。每次运行在系统临时目录保留 `manifest.json` 和分套件日志，成功时删除测试
工作区，失败时保留现场。`--suite v5|full|smoke|all` 可选择范围，`--keep-workspace` 可保留成功
副本。该入口是本机发布回归门禁，不等于真实交易日调度、60 日前向 OOS、成交/成本及
人工审阅验收；仓库目前没有跟踪的远程 CI 工作流。

> ⚠️ `scripts/verify_runtime_smoke.py` 只允许在隔离副本里运行，直接执行会被拒绝（退出码 2）。

---

## 短线策略

### 完整流程（实测耗时取自 2026-12-07/08 生产运行）

| 步骤 | 操作 | 耗时 |
|------|------|------|
| 1 | `get_all_codes()` — 读股票池快照或代码缓存 | 0.001s |
| 2 | `get_all_quotes()` — 腾讯 API 拉全市场行情（13 批 × 400 只，单批失败自动重试 + 新浪兜底） | ~3s（5031 只实测 3.02s） |
| 3 | `get_ths_hot_stocks()` — 同花顺强势股 + 题材归因 | ~0.24s（82 只） |
| 4 | `_prefilter()` — 初筛：非 ST / 成交额 > 3000 万 / 非涨跌停 | ~0.5s |
| 5 | 5 维预评分 — 流动性 30 + 活跃度 20 + 动量 15 + 风险 20 + PE 15 → Top 200 | ~0.3s |
| 6 | `get_main_fund()` — 大单资金流全量缓存 | ~25s |
| 7 | `get_kline()` × 200 — mootdx TCP 3 线程并行拉取 K 线 | ~25s |
| 8 | 横截面百分位 — RPS / liq_dev / vol_dev（kline_df 60 日窗口，零配额） | ~0.1s |
| 9 | `scoring_model.score()` — 加权评分 + 防凑数检查 | ~0.2s |
| 10 | `expert_ensemble` — 覆盖率门控（<0.40 弃权） | ~0.1s |
| 11 | `portfolio_optimizer` — 评分加权仓位分配 | ~0.05s |
| 12 | 板块 + 龙虎榜补充（仅 Top 3） | ~8s |
| 13 | 交付前四道复检 + 输出简报 + 落库 | 见下 |

**交付前复检**（任一不通过即 `skip_reason='数据时效熔断：...'`，连影子行都不落）：行情新鲜度（≤120 秒）→ 决策窗口（连续竞价 13:00–14:57）→ 股票池来源可追溯（快照 id / 采集时间 / 来源三件套齐全）→ K 线完整性（候选股 60 日窗口）。随后是盘口质量复检（买卖一价差）。2026-12-08 起，实盘交付复检以**行情快照采集时刻**为时效基准（AShareHub 每日 100 次限额不允许并行化详评，墙钟复检会把处理耗时误判为行情过期）；`short_term.buy.quote_freshness.max_pipeline_seconds`（默认 360 秒）是硬护栏，采集到复检超过它即熔断，防止陈旧快照被无限放宽。设置 `enabled: false` 可回落旧墙钟语义。

**端到端实测**：`daily_job.py --time-mode eod` 171–347 秒；2026-12-07 那次 14:46:11 起跑、14:52:45 结束（中间含两次股票池采集失败合计 217 秒）。

### 因子权重（V4.5：9 个生效因子 + 单因子上限 0.30，hot_theme 归零）

> **权重唯一事实源 = `data/weights/v1.json`**（ScoringModel 加载优先级 v1.json > config.yml > 代码默认值，三层已同步一致有测试锁定）。
> 调整权重唯一入口 `python scripts/calibrate_weights.py`（`--apply` 需人工审批 + `--accept-ic-objective` 显式确认）。
> **禁止手改数字。**

| 因子 | 权重 | 数据源 | 计算方式 | OOS IC |
|------|------|--------|---------|--------|
| 题材热度 hot_theme | **0%** | 10jqka 三源融合 | 强势股 + 题材标签（二值 50/70） | 2026-12-07 归零：热榜为前视量（可成交宇宙仅剩 272 行/684 天，占 0.0099%），IC +0.0048 排末位 |
| 缩量偏离 liq_dev | **30%** | mootdx K 线 60 日 | `log(amount) − 60日常态` 取反百分位 | +0.0654（ICIR 0.535，与规模正交 −0.088） |
| 反转 reversal_20d | 22.6% | 全市场涨幅排位 | 20 日收益百分位取反 | +0.0506（t=7.3） |
| 波动收敛偏离 vol_dev | 15.8% | mootdx K 线 60 日 | `vol20 − 60日常态` 取反百分位 | +0.0263（ICIR 0.225） |
| 低波动 volatility | 13.5% | mootdx K 线 | 20 日波动率取反 | 低波动异象 |
| 动量/RPS | 4.5% | 全市场涨幅排位 | 20 日收益百分位 → 0-100 | −0.0346 负贡献，保留作噪声分散 |
| 技术形态 | 4.5% | mootdx K 线 6 维 | 趋势 30 + 乖离 20 + 量能 15 + 支撑 10 + MACD 15 + RSI 10 | −0.0251 负贡献 |
| 量价配合 | 4.5% | 量比 + 尾盘结构 | 0.8~2.0 = 80 分 | −0.0172 负贡献 |
| 龙虎榜 | 2.3% | 东财 datacenter | 上榜且机构净买入为正 | −0.0019 噪声 |
| 主力资金流 | 2.3% | 大单 / ASHareHub / 同花顺 | 横截面百分位排名 | +0.0057 弱正（历史 coverage 仅 0.19%） |
| 北向资金 | 0% | — | 2024-08 政策停公开，恒中性 50 | — |
| size / liquidity | 0% | 估值快照 / — | size 待快照 ≥60 交易日验证；liquidity 已证伪（84% 是小市值效应） | — |
| 估值/事件（待验证） | 0% | 通达信 / 公告 | 链路已通，快照积累中 | 待验证 |
| 风险 | 过滤层 | risk_filter.py | 前置拦截，不占权重（硬拦截直接 0 分） | — |

**权重的实证依据**（方案 G 沿革 2024-01 ~ 2026-09，299.9 万行 / 647 交易日 / 5225 只，剔除接近涨停，扣全部成本；2026-12-07 在此基础上把 hot_theme 归零并加单因子 cap 0.30，见 [产品定义](docs/产品定义_20261207.md) §4.15）：

- Top5 日均超额 **+1.845%（t=21.4）**，对比旧基线（hot/rev 等权）+0.850%（t=9.4）
- 6 个子区间全部成立；训练/持有切分寻优确认 G 已在持有期前沿（500 组随机搜索无一显著超越）
- **关键结论：IC 高 ≠ 赚钱多**。等权 4 腿方案 IC 最高（0.0743）但 Top5 超额仅 +0.13%/日——权重必须以尾部收益为准，不能按 IC 分配

### 动态门槛

强市 **76** / 中性 **77** / 弱市 **78** / 极差市 **78**（`config.yml` 基准 78，`dynamic_min_score` 可覆盖）。

⚠️ 2026-12-07 把 hot_theme 归零后，分数分布**整体上移约 20 分**（旧口径每日 TOP1 中位 66.1、≥75 占 0.0%；新口径 TOP1 中位 85-86、p5=79.4），所以门槛同步从 65/70/75 重标到 76/77/78。继续抬高（80/82/84）实测单向降收益（+30.36% → +29.37% → +27.41%），真正起过滤作用的是宽度闸门。

### 市场宽度闸门

`core/market_gate.py` 用「站上 20 日均线的股票占比」当闸门：

| 宽度 | 行为 |
|---|---|
| ≥ 65% | 开闸，推 3 只 |
| 55% ~ 65% | 开闸，推 2 只 |
| 40% ~ 55% | 开闸，推 1 只 |
| ≤ 40% | **关闸，今日不建仓** |

实测 **2026-12-04 宽度 25.64%（5183 只有效）/ 2026-12-07 宽度 21.37%（5184 只有效）**，连续两日关闸。注意 14:46 时当日 K 线尚未落库，`_lookup` 取的是上一个已收盘交易日，因此盘中读到的总是「昨天的宽度」——这是刻意设计，不是缓存 bug。

---

## 回测引擎

### 核心特性

1. **数据源** — mootdx 真实 K 线，零 `np.random`，无前视偏差
2. **成交口径（回测引擎）** — **open_t1（回测引擎唯一口径）**：决策日 T 推荐 → 下一交易日开盘买入，严格 T+1 制度；close_t0（当日尾盘买）分支已于 2026-09-17 移除。注意这与**实盘执行口径**不同：实盘是 T 日尾盘 14:53–14:57 买入、之后按「不设止盈 / 止损 4.0×ATR（自适应）/ T+5 时间止损」卖出（见 [产品定义](docs/产品定义_20261207.md) §4.15）。两者持有期不同，数字不可直接混比
3. **成本模型** — 佣金万三 + 分级滑点 + 印花税 0.05%（仅卖出）+ 过户费（早期版本漏计印花税/过户费，单笔双边低估约 0.051%，已修复）。全部成本常量由 `core/costs.py` 从 `config.yml` 读取，不再硬编码
4. **交易规则** — **不设止盈 / 止损 4.0×ATR（自适应）/ T+5 时间止损**（同日双触按止损先成交的保守假设回测）。唯一来源 `config.yml` 的 `short_term.sell` 段（`take_profit: 0` / `stop_mode: atr` / `atr_mult: 4.0` / `time_stop_days: 5`）。2026-12-07 之前是「+2% 止盈 / −2% 止损 / T+3」，实测该组合的盈亏比只有 0.73、平衡胜率 58.0% > 实际 52.2%，是负期望；换成新纪律后组合层年化 +30.36%、回撤 −13.3%（见 [产品定义](docs/产品定义_20261207.md) §4.8 与 §4.15）。
5. **仓位模拟** — 按 `allocation_pct` 分配资金，逐日 T+1 开盘买 / 收盘卖
6. **基准** — 沪深 300（`399300`）+ 中证 1000（`000852`）多基准对标
7. **可交易性校验** — `tradability_check: true`，剔除停牌 / 一字板 / 涨跌停无法成交的样本

### 输出指标

总交易次数 / 胜率 / 平均收益 T+1/T+5 / 最大单笔盈亏 / 最大回撤 / 夏普比率 / 策略总收益 / 超额收益 / 权益曲线 / 月度收益表 / 因子 IC 信息系数 / 赢输分差 / 交易明细 / 优化建议

### 历史回测参照（2026-04-01 ~ 2026-06-27，min_score=60 旧配置）

> ⚠️ 口径警示：以下成绩产生于 `min_score=60` + 旧权重体系。当前为动态门槛（76/77/78）+ 方案 G 权重（hot_theme 已归零）+ 宽度闸门，**同区间重跑结果完全不同**——历史高收益不可复现，是「挤水分」（momentum 降权 + 涨停代理过滤 + 回测口径 hot_theme 中性化）而非代码退化。引用时必须带上 min_score 与权重版本。

| 指标 | 数值 |
|------|------|
| 总交易次数 | 95 次（区间 260 个交易日，日均 ~1.5 笔） |
| 胜率 | 57.9% |
| 平均收益 T+1 | +1.63% |
| 平均收益 T+5 | +5.87% |
| 最大回撤 | -13.93% |
| 夏普比率 | 4.36 |
| 策略收益 | +62.50% |
| 沪深 300 | +7.56% |
| 超额收益 | +54.94% |

**关于回测口径的重要限制**：修复前（2026-09-05 前）回测中 `capital_flow` 被强制中性化；2026-09-05 已修复为沿用 `_prefilter` 从 `factor_daily.db` 快照透传的历史值，缺失才置 `None`。但 `factor_daily.db` 历史覆盖率仅 ~10%，多数票仍无历史资金流可用——上述成绩实际检验的是 K 线三因子（动量 + 技术 + 量价），与实盘多因子模型不是同一套打分，两者不可直接比较。

### 已知限制

- 资金流 / 题材 / 龙虎榜 / 北向数据在回测中不可用 —— 当日大单不可回溯
- mootdx 提供约 600 个交易日（~2.5 年），无法回测更早区间
- 全区间回测（260 交易日）为 CPU 密集，需 6+ 小时；验证改动请用短窗口对比 `--list` 历史基准

---

## 权重体系

### 判据与验证流程

```
假设 → OOS 面板验证（2.2 年 × 5225 只）→ 训练期寻优 → 持有期盲测 → 人工审批 → 三层同步写入
```

**两条铁律**：

1. **任何新因子/新权重必须先过 OOS 才能上岗**——未验证的因子一律零权重先采集
2. **判据是 Top-N 尾部收益，不是 IC**——IC 最高 ≠ 最赚钱（实证：等权 4 腿 IC 0.0743，Top5 超额仅 +0.13%/日，t=2.4）

### 权重三层（硬契约，有测试锁定）

| 层 | 文件 | 说明 |
|---|---|---|
| 生效层 | `data/weights/v1.json` | ScoringModel 实际加载，唯一生效来源（short 15 键 / long 5 键） |
| 兜底层 | `config.yml` `short_term.weights` | 已同步为 G 值，含完整论证注释 |
| 兜底层 | `core/scoring_model.py` `DEFAULT_WEIGHTS` | 代码内置默认值 |

三层必须一致；任一层被单独改动会触发告警（语义比较，只在真不一致时打印）。改动唯一入口是 `calibrate_weights.py`。

### 优化器（`feedback/optimizer.py`）

- **算法**：`sklearn.linear_model.Ridge(alpha=1.0)`
- **输入**：因子原始得分 → 实际 T+1 收益率
- **输出**：归一化新权重（负系数截断为 0）
- **触发条件**：胜率 < 50% 或自上次优化以来新增 ≥ 50 条，且数据新鲜度检查通过
- **坍缩保护**：单因子 ≥ 80% 跳过优化
- **三段式工作流**：`check_and_report()` 只报告不写入 → 用户审批 → `apply_from_report()` 执行写入
- **当前状态**：`apply_from_report()` 无调用方（刻意停用），`data/reports/` 下累积的建议报告不落地是预期行为

### 已证伪的因子（避免重复踩坑）

| 候选 | 结论 | 证据 |
|---|---|---|
| `liquidity`（−log amount） | 不启用 | 与规模代理相关 **0.838**，84% 是小市值效应；ICIR 0.418 低于正交化后的 liq_dev（0.535） |
| `amihud20`（非流动性） | 不启用 | 与规模代理相关 **0.900**，只是规模的另一个化身 |
| 波动率**水平**成分 | 让位于偏离成分 | vol_dev ICIR 0.225 > vol_level 0.126 |
| 等权 4 腿（IC 最优方案） | 不采纳 | IC 最高但几乎不赚钱（+0.13%/日，t=2.4） |
| 坐标精修的"训练期最优" | 不采纳 | 训练期 t 更高（18.0）、持有期更差（+1.754%）——教科书式过拟合特征 |
| `hot_theme`（二值 50/70） | 2026-12-07 归零 | 当日榜是前视量；86.7% 的热榜票当日封板买不进；隔夜跳空 +2.13% 而 14:50 买入吃不到；真实回测 5,184 笔里绝大多数 run 是 0 笔热榜票 |

---

## 系统架构

```
stock-picker/
│
├── core/                          # 核心引擎（73 个模块 / 19,508 行）
│   ├── data_engine.py             # 多源数据融合（17 健康键 / 12 主机 / 8 熔断 / 双行情源 / 降级影响登记）
│   ├── factor_library.py          # 21 个因子口径的 0-100 评分映射（含 liq_dev / vol_dev 偏离因子）
│   ├── factor_registry.py         # 因子清单唯一来源（其它模块导入派生列表）
│   ├── scoring_model.py           # 加权评分 + 权重加载 + 缺失让渡 + 追高惩罚
│   ├── market_gate.py             # 市场宽度闸门（MA20 站上率 → 开闸/关闸 + 建议只数）
│   ├── technical_scorer.py        # 6 维度 100 分制技术分析
│   ├── risk_filter.py             # 风险前置过滤（含 board_limits 板宽口径）
│   ├── risk_controls_v5.py        # 账本级盘前额度校验（研究件，生产未接线）
│   ├── backtest_engine.py         # 回测引擎（open_t1 口径、完整成本、多基准）
│   ├── backtest_store.py          # 回测结果 SQLite 持久化
│   ├── portfolio_optimizer.py     # 仓位分配
│   ├── expert_ensemble.py         # 5 维专家第二意见（覆盖率门控）
│   ├── oos_validator.py           # walk-forward 样本外 IC 验证
│   ├── oos_comparison.py          # 方案对照
│   ├── costs.py                   # 成本常量唯一读取入口（读 config.yml）
│   ├── trading_calendar.py        # 集中式交易日历（本地缓存 + 运行时日历）
│   ├── ashare_session.py          # 连续竞价窗口定义（9:30-11:30 / 13:00-14:57）
│   ├── data_quality_monitor.py    # 数据质量巡检（行情新鲜度 / 决策窗口 / 股票池来源 / K 线完整性）
│   ├── drift_monitor.py           # 绩效漂移监控 PSI
│   ├── fundamental_provider.py    # 估值/基本面（点时化防前视，只读缓存）
│   ├── event_provider.py          # 公告/事件催化
│   ├── factor_standardizer.py     # 横截面标准化（实验开关）
│   ├── v5_kline_cache.py          # V5 日线快照库（带 provenance 的只读快照）
│   ├── v5_universe_cache.py       # V5 股票池快照库（30 分钟时效）
│   ├── pit_*.py (6 个)            # Point-in-Time 时点库：K 线 / 分钟 / 股票池 / 校验 / 覆盖审计
│   ├── intraday_*.py (4 个)       # 盘中快照、特征、覆盖、OOS 面板
│   ├── tail_shadow_*.py (3 个)    # 尾盘影子评分、审计、评估
│   ├── model_*.py (5 个)          # 影子模型、challenger、发布证据链
│   ├── ledger_*.py (5 个)         # 执行账本、标签、指标、对比、拆分
│   ├── execution_*.py (3 个)      # 执行成本、证据、账本
│   └── numeric.py                 # 数值兜底唯一入口（None/NaN/inf 统一处理）
│
├── strategies/                    # 策略层（3 个模块 / 2,044 行）
│   ├── short_term.py              # 短线尾盘策略（多因子 + 市场评估 + ensemble + 组合风控 + 影子模式 + 交付复检）
│   ├── long_term.py               # 长线策略（基本面 5 因子）
│   └── base.py                    # 策略抽象基类
│
├── reports/                       # 报告层（5 个模块 / 1,142 行）
│   ├── market_briefing.py         # 每日市场简报（含降级警示块 + 三处登记校验）
│   ├── short_delivery.py          # 短线交付渲染（含卖出纪律实时渲染）
│   ├── backtest_report.py         # 回测报告渲染
│   └── daily_report.py            # Markdown 报告文件存储
│
├── feedback/                      # 反馈循环（4 个模块 / 1,790 行）
│   ├── tracker.py                 # SQLite 预测追踪（批次级防重）
│   ├── optimizer.py               # Ridge 回归权重优化器
│   ├── drift_sample.py            # 漂移日度样本
│   └── data_collector.py          # 因子仓库（逐日快照）
│
├── scripts/                       # 用户入口（64 个脚本 / 16,180 行）
│   ├── eod_stock_picker.py        # 主入口（尾盘选股 / 长线 / --status）
│   ├── daily_job.py               # 每日统一调度（6 种 time-mode）
│   ├── pick.py                    # 统一 CLI 入口（8 个子命令）
│   ├── verify.py                  # 10 项健康检查
│   ├── verify_v5_isolated.py      # 隔离副本中的 V5 + 全量 + 动态冒烟发布回归
│   ├── verify_runtime_smoke.py    # 35 项动态冒烟（仅允许在隔离副本内运行）
│   ├── evaluate_all.py            # 回归门禁（--full：10 通过 / 1 告警 / 2 跳过）
│   ├── calibrate_weights.py       # OOS 权重校准（双闸门）
│   ├── recalibrate_thresholds.py  # 门槛重校（实测/OOS 代理双模式）
│   ├── postmortem.py              # 复盘笔记（预测-对账闭环）
│   ├── backfill_pending.py        # T+1/T+5/T+20 回填
│   ├── prewarm_v5_kline.py        # V5 日线快照预热（bulk + 个股双通道）
│   ├── prewarm_v5_universe.py     # V5 股票池快照采集
│   ├── collect_v5_minutes_pool.py # 候选池 5 分钟线采集（--scope pool|market）
│   ├── collect_intraday_quotes.py # 盘中快照采集
│   ├── update_kline_daily.py      # 盘后日线增量更新
│   ├── snapshot_valuation_daily.py# 估值快照
│   ├── backup_predictions.py      # 数据库每日备份（integrity_check + 原子替换）
│   ├── seed_drift_samples.py      # 漂移样本补算
│   ├── run_v5_production.py       # 审计级生产运行器（注入证据链环境变量）
│   ├── run_v5_scheduler_daemon.py # 登录态守护（已于 2026-12-05 停）
│   ├── calibrate_slippage.py      # 尾盘滑点校准
│   ├── capacity_check.py          # 资金容量测算
│   ├── multiple_testing.py        # DSR/PBO 多重检验审计
│   ├── prefetch_tdx.py            # 通达信估值/事件预取
│   └── prefetch_asharehub.py      # 非交易日配额预取
│
├── tests/                         # 1077 个单元测试（144 个文件 / 19,040 行）
├── config.yml                     # 中心配置（权重 / 闸门 / 卖出纪律 / 成本 / 维护开关）
├── SKILL.md                       # AI 助手技能文件
├── CHEATSHEET.md                  # 使用备忘录
├── requirements.txt               # Python 依赖
├── archive/                       # 归档（一次性探针、已下线模块、过期文档）
│
└── data/                          # 运行时数据（694 MB，自动创建）
    ├── cache/                     # K 线 / 快照 / 因子 / 回测 / 复盘笔记（681 MB）
    ├── db/                        # predictions.db（推荐 + 结果 + 证据链三张空表）
    ├── backup/                    # predictions_YYYYMMDD.db（保留 14 份）
    ├── reports/                   # 每日报告 + 简报 + run_context + 权重校准建议
    ├── logs/                      # daily_job_YYYYMMDD.log
    ├── run_state/                 # 回执、心跳、日历、锁
    └── weights/                   # v1.json 生效权重 + 历史版本
```

**分层原则**：上层不得绕过下层直接读数据库；因子清单只在 `factor_registry.py` 声明一次，其它模块导入派生列表；数值兜底统一走 `core/numeric.py`（架构守卫测试 `tests/test_architecture_ssot_20260923.py` 锁定）。

---

## 数据源

| 数据源 | 用途 | 协议 | 特性 |
|--------|------|------|------|
| mootdx TCP | K 线 + 财务 37 字段 | TCP 7709 | 永不封 IP，~0.1s/只，多级回退第一位 |
| 腾讯财经 HTTP | 全市场实时行情（主源） | HTTP | 5000+ 只，不封 IP，单批 400 只，全市场 ~3s |
| **新浪财经 HTTP** | 全市场实时行情（**备用源**） | HTTP | 腾讯连败两批后自动接管；只给价/量/额/买卖一，换手率、量比、PE/PB、市值一律 None（不伪造） |
| 同花顺 10jqka | 强势股 + 题材归因 | HTTP | 零鉴权，~0.24s；**按日返回整日榜，盘中拿不到当日榜** |
| 东财 datacenter-web | 北向资金汇总 | HTTP | 日度净流入（估算口径，T-1），零鉴权 |
| ASHareHub | 北向持仓/资金流/技术/概念/财务 | HTTP | 4 端共享 100 次/天（本地闸门 90） |
| 东财 em_get | 板块归属 / 龙虎榜 | HTTP | 串行限流，WAF 保护 |
| akshare | 大单资金流 / 代码列表 | HTTP | 名册 18 段翻页，85–143 秒 |
| baostock | 日线快照（19:00 后发布） | TCP | 单进程串行，并发会撞登录态 |

**12 个网络主机**（`core/data_engine.py` 实测）：`hq.sinajs.cn` / `money.finance.sina.com.cn` / `qt.gtimg.cn` / `zx.10jqka.com.cn` / `data.eastmoney.com` / `datacenter-web.eastmoney.com` / `finance.sina.com.cn` / `kuaixun.eastmoney.com` / `np-weblist.eastmoney.com` / `push2.eastmoney.com` / `push2his.eastmoney.com` / `quote.eastmoney.com`。

**17 个健康登记键**：`akshare_codes` / `tencent_quote` / `sina_quote` / `mootdx_kline` / `baostock_kline` / `akshare_fund_flow` / `akshare_north_flow` / `ths_fund_flow` / `big_deal` / `lockup` / `ths_hot` / `eastmoney_blocks` / `dragon_tiger` / `asharehub_moneyflow` / `asharehub_tech_factors` / `asharehub_concepts` / `asharehub_financial`。

其中纳入 `_source_available` 独立熔断的是 8 个：`big_deal` / `ths_fund_flow` / `akshare_north_flow` / `lockup` / `asharehub_moneyflow` / `asharehub_tech_factors` / `asharehub_concepts` / `asharehub_financial`。

熔断每 10 分钟自动恢复（`_recover_sources()`），恢复入口在 `get_all_quotes()`。

**新增数据源/新因子的四处同步登记（硬要求）**：

1. `_source_available`（熔断）与 `_source_status`（健康报告）**键名必须一致** —— `_update_source_status()` 内部有 `if source_key in self._source_status` 判断，未登记的键会被**静默丢弃**：熔断已生效但报告仍显示正常，故障不可见
2. `_SOURCE_FACTOR_IMPACT`（降级影响表）—— 漏登记会导致简报首屏的「受影响因子权重合计」严重低估（K 线源故障实际波及 liq_dev / vol_dev / volatility / liquidity / reversal_20d；新浪备用源故障波及 size / valuation_fundamental / liquidity）
3. OOS 注册（`oos_validator.K_FACTORS`）—— 否则新因子无法参与样本外校验
4. 板宽口径（`core/risk_filter.py` 的 `BOARD_LIMITS` / `factor_library` 的涨停判定 / `backtest_engine` 的 20cm 判定 / `short_term` 的 is_20cm / `oos_validator` 的成长板判定）—— 新增代码段必须同步 5 处

以上均有**守卫测试**锁定：新增因子漏登记任何一处，测试直接失败。

---

## 数据现状（2026-12-08 实测）

### 核心库

| 库 | 规模 | 内容 |
|---|---|---|
| `data/cache/kline_cache.db` | **430 MB / 3,341,546 行 / 5,241 只 / 741 个交易日** | 日线主库，2023-11-16 ~ 2026-12-07，近 5 日每天 5,208–5,221 只；深度分布：<20 根仅 1 只、20~60 根 13 只、≥60 根 5,227 只 |
| `data/cache/v5_kline_factor_cache.db` | **109 MB / 649,929 行** | V5 带 provenance 的日线快照；现有两个 required_date 桶：2026-12-04（5,615 只）与 2026-12-07（5,275 只） |
| `data/cache/universe_v5.db` | 2 MB / 5 个快照 | 股票池快照，最新 **2026-12-08T09:17:36 / 5,031 只**（此前 12-05 为 5,222 只） |
| `data/cache/minute_history_v5.db` | 0.7 MB / 215 快照 / 13,772 根 | 5 分钟线，覆盖 214 只，最新 **2026-12-08T10:29**（此前停在 2026-11-16） |
| `data/cache/factor_daily.db` | 25 MB | valuation_snapshot 161,872（2026-09-18~12-07）/ hot_stocks 55,449（2024-01-03~12-07）/ candidate_daily 5,269 / capital_flow 10,799 / drift_daily_sample 32（止于 11-10）/ dragon_tiger 92（止于 11-10）/ north_flow 178（止于 2026-07-10） |
| `data/db/predictions.db` | 0.3 MB | predictions 178 / outcomes 178；证据链三表（prediction_provenance_v5 / recommendation_artifacts_v5 / recommendation_outbox_v5）**均为 0 行** |
| `data/cache/backtest_cache.db` | 0.5 MB | 112 个回测 run / 5,184 笔交易 / 86 条 run_meta |
| `data/cache/tail_shadow_v5.db` | 4.3 MB | 尾盘影子评分 2 个 run / 20,058 条评分（停在 2026-12-04） |
| `data/cache/intraday_quotes_v5.db` | 4.8 MB | 盘中快照 3 个 / 15,668 条行情（停在 2026-12-04 14:50） |

### 数据新鲜度（按写盘时间排序）

**活**：minute_history_v5 2026-12-08 10:31 · kline_cache 12-08 09:58 · trade_calendar 12-08 09:58 · universe_v5 12-08 09:17 · codes_cache 12-08 09:17 · factor_daily 12-07 23:02 · v5_kline_factor_cache 12-07 23:02 · postmortem_notes 12-07 19:38 · backtest_cache 12-07 18:20

**停摆**：eastmoney_prefetch 12-05 20:31 · asharehub_prefetch 12-05 14:58 · v5_kline_cache（旧库，已不读）12-04 19:43 · tail_shadow_v5 12-04 15:01 · intraday_quotes_v5 12-04 15:00 · kline_verified_v5 12-04 14:59 · valuation_history 2026-09-18 · tdx_fundamentals 09-05 · events 09-05

> 停摆的库里，只有 **intraday_quotes_v5 / tail_shadow_v5** 属于「本该每天写但没写」——根因是 `V5_SCHEDULER_RUN_ID` 此前无人注入（2026-12-08 已由 `daily_job.py` 补齐，首次真实写入要等下一个 14:46）。其余属于设计上的低频/已下线。

### 关键缺口（诚实清单）

1. **分钟级历史基本是空的** — 2026-12-08 之前只有 2 只票 3,940 根；现已纳入盘后备料（候选池口径，日均 ~200–250 只，~0.2 MB/日）
2. **长线基本面只有 5 只票有数据** — `tdx_fundamentals.db` 的 fundamentals 表仅 5 行（600519/300750/002594/600183/002415），`fundamentals_history` 0 行。长线 fundamental 权重 0.40 实际长期走中性 50 分（2026-12-08 已让缺失显式让渡，不再静默计入）
3. **证据链自 2026-12-04 起停摆** — 已修根因，待下一个交易日验证首次落库
4. **北向资金 2026-07-10 后无新数据** — 2024-08 起官方停止实时披露，权重已置 0
5. **股票池口径漂移** — akshare 名册本月把 192 只改标 ST（ST 108 / *ST 84），股票池从 5,222 掉到 5,031（−3.7%）。`universe_provenance_reason` 只校验代码清单自洽、不与昨日比对，因此不会熔断；影响是横向可比性

---

## 自动化时间表

| 时间 | 任务 | 内容 |
|------|------|------|
| 交易日 14:28 | 盘前股票池快照预采 | `prewarm_v5_universe.py`：akshare 名册分 18 段翻页，实测 85–143 秒。提前采完，14:46 时快照年龄约 15–18 分钟，仍在 `read_universe(max_age_seconds=1800)` 的 30 分钟有效期内，把 100 多秒移出最关键的窗口 |
| 交易日 14:46 | **尾盘短线选股（唯一可执行清单）** | `daily_job.py --time-mode eod`：全市场初筛 → 多因子加权评分 → 宽度闸门 → 输出评分排名、逐只建议仓位、所属板块、买入参考价与**卖出纪律（不设止盈 / 止损 4.0×ATR / T+5 时间止损）**，落 `data/reports/short_<日期>_briefing.md`。**窗口外只出参考简报、不发布正式推荐。** 实测 171–347 秒 |
| 交易日 15:30 | 盘后回填与备料（**不出买入指令**） | `daily_job.py --time-mode afterclose`：补全市场日线 → 备份 predictions.db → 估值快照 → 漂移日度样本 → 候选池 5 分钟线 → 补 v5 日线快照。**只备料，不出任何清单。** |
| 交易日 19:05 | 夜间预热（**补当天 V5 日线快照**） | `daily_job.py --time-mode nightly`：baostock 当天日线要到 19:00 之后才发布，15:30 那次只能退到上一交易日；缺当天桶会让「明天 14:46」的 `get_kline(cache_only)` 全市场读空并触发成交额覆盖熔断。幂等，已到 60 日深度直接 `already_ready` |
| 交易日 19:35 | 收盘复盘 | `postmortem.py` add/backfill；周五额外输出周命中率（≤50% 首行标注复盘熔断） |
| 每天 23:00 | T+1 结果回填 | `pick.py backfill` → `backfill_pending.py`；等日线落定后再算，与策略无时序依赖 |
| 每周日 20:00 | 系统周度健康检查 | `pick.py health` + `eod_stock_picker.py --status` + 近 7 日状态统计 + 备份校验 |
| 每周一 08:30 | OOS 因子健康诊断 | `evaluate_all.py --full`：IC 衰减 / 恒值 / 相关性 + OOS 面板 |
| 每月 1 日 09:00 | 月度权重校准建议 | `calibrate_weights.py --method consensus`，只出提案，绝不 `--apply` |
| 非交易日 | 备份 + 日线补齐 + 估值快照 + V5 日线预热 | `daily_job.py` 节假日分支自动分流，带当日 marker 防重（ASHareHub 预取在配额已用尽时为空转，属正常） |

> 9 条定时任务全部 `active`，由 DSH 的 schedule 提供，**不依赖 Windows 计划任务**（`schtasks` 里没有本项目的条目）。旧的登录态守护 `run_v5_scheduler_daemon.py` 已于 2026-12-05 19:05 停止，其功能已被 14:46 / 19:05 两条定时任务取代。

---

## 已知限制与真实风险

### 结构性边界

1. **决策时点是 14:46，不是收盘** — 实测 14:50 的全市场价格与当日收盘价：中位差 **+0.13%（12-04）/ −0.08%（12-03）**，绝对偏差中位 0.15–0.22 个百分点，|偏差| >1% 的占 1.6–2.9%；对照上午 10:07 中位差 +0.55%、绝对偏差中位 0.82%、|偏差| >1% 占 **42%**。越早越差，14:46–14:50 已经是能用收盘价近似的最晚可用时点（连续竞价到 14:57，还要留 14:53–14:57 手动下单）
2. **回测口径 ≠ 实盘口径** — 回测是 T+1 开盘买，实盘是 T 日尾盘买，差一个隔夜跳空
3. **宽度闸门会让很多天没有推荐** — 2026-12-04（25.6%）与 12-07（21.4%）连续关闸，这是设计行为
4. **同花顺热榜盘中拿不到当日榜** — 实测 09:21 请求当日返回的是上一交易日的 53 行；当日榜要到盘中稍后才开始生长且极稀疏。这是 hot_theme 归零的直接原因之一
5. **实时行情主源只有腾讯** — 2026-12-08 补了新浪备用源，但备用源缺 4 类字段（换手率 / 量比 / PE / PB / 市值），故障期间这些因子会被判中性

### 运维风险

- **akshare 名册接口慢且会抖** — 85–143 秒，2026-12-07 两次采集失败（各 109.6 / 107.2 秒后报错），现已加 3 次重试 + 14:28 预采 + 列名别名解析
- **baostock 日线 19:00 才发布** — 15:30 的盘后预热只能写上一交易日的桶，当天桶必须靠 19:05 的夜间任务
- **ASHareHub 日配额 100 次** — 上一交易日用满 90 后，非交易日的预取会空转到 0 只（正常现象，不是故障）
- **回测缓存与语义校验** — 全量回测 6+ 小时，改动请用短窗口

### 什么时候才需要再动代码

① 门槛重校给出明确建议；② 复盘命中率连续熔断；③ 某个数据源长期失效触发降级警示；④ 想扩充新的因子方向（流程已固化：先 OOS 验证 → 再进权重 → 联动点有守卫测试兜底）

---

## AI 助手集成

本项目通过 `SKILL.md` 支持与 AI 编程助手对话式交互。`SKILL.md` 是按通用 Skill 规范写的单文件说明书，放在仓库根目录：

- 支持技能的助手 — 从项目根目录读取 `SKILL.md` 后即可对话式调用
- 其他助手 — 直接把 `SKILL.md` 作为上下文附件，或按该助手的技能目录约定放置

### 示例对话

> "今天有什么推荐？" → 运行短线策略
> "茅台基本面怎么样" → 显示 ROE / EPS / 估值
> "跑一下回测" → 执行回测引擎
> "对比两次回测" → 查看历史回测记录对比
> "检查系统健康" → 运行 verify.py 10 项检查
> "复盘命中率多少？" → 运行 postmortem.py stats

---

## 致谢

本项目参考和借鉴了以下开源项目和社区的思路：

- **[a-stock-data](https://github.com/simonlin1212/a-stock-data)** (Simon Lin) — 数据源架构模式、`em_get` 限流设计、同花顺热点/板块归属/龙虎榜 API 参考实现
- **[Sequoia-X](https://github.com/sngyai/Sequoia-X)** — 形态识别策略（金叉/海龟/高旗形等）RPS 排位逻辑
- **[daily-stock-analysis](https://github.com/ZhuLinsen/daily_stock_analysis)** — StockTrendAnalyzer 技术评分体系设计思路
- **[mootdx](https://github.com/mootdx/mootdx)** — 通达信 TCP 行情协议 Python 封装，提供稳定 K 线 + 财务数据
- **[akshare](https://github.com/akfamily/akshare)** — A 股数据接口标准，提供大单数据和代码列表

---

## 许可证

MIT（仓库内暂无 LICENSE 文件，以本节声明为准）

---

<div align="center">
由 <a href="https://github.com/cbzhang86">cbzhang86</a> 维护

如果这个项目对你有帮助，欢迎 ⭐
</div>
