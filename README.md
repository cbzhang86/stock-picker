# A股智能选股系统

[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green)](#许可证)
[![Skill](https://img.shields.io/badge/Skill-SKILL.md-8A2BE2)](SKILL.md)

**Stock-Picker V4.5 — 全栈多因子量化选股框架。** 交易日尾盘从全市场筛出一份「评分排名 + 建议仓位 + 买卖纪律」清单，帮你做决定；下单和买卖由你手动完成，系统不会自动交易。

[简体中文](README.md) · [English](README.en.md)

> **项目状态**：1077 个单元测试通过（144 个文件，约 2 分钟）；隔离冒烟 35 项通过；回归门禁 10 通过 / 0 失败 / 1 告警 / 2 跳过。V5 审计链尚未完成生产验收，详见 [已知限制](#已知限制与真实风险)。

---

## 目录

- [项目简介](#项目简介)
- [功能特性](#功能特性)
- [快速开始](#快速开始)
- [使用指南](#使用指南)
- [输出解读](#输出解读)
- [策略原理](#策略原理)
- [回测](#回测)
- [系统架构](#系统架构)
- [数据源](#数据源)
- [配置](#配置)
- [质量与验证](#质量与验证)
- [数据现状](#数据现状)
- [已知限制与真实风险](#已知限制与真实风险)
- [常见问题](#常见问题)
- [参与贡献](#参与贡献)
- [更多资料](#更多资料)
- [致谢](#致谢)
- [许可证](#许可证)

---

## 项目简介

A 股量化投资有三个绕不开的问题：

- **数据源分散** — 行情、资金流、龙虎榜、北向资金分布在不同平台
- **接口易被封** — 东方财富 WAF 拦截非浏览器请求，同花顺按日返回整日榜
- **策略验证难** — 缺乏真实历史数据做回测验证

本项目的应对方式：

- **数据源优先级回退链** — mootdx TCP（永不封 IP）→ 腾讯 HTTP → 新浪 HTTP（备用）→ 东财限流
- **统一限流层** — 所有东财接口经 `em_get()` 串行限流
- **真实 K 线回测** — 零 `np.random`，无前视偏差，open_t1 严格 T+1 口径
- **权重按尾部收益说话**（V4.4 起）— 不照搬研报中位数，也不按 IC 高低分配，而是「训练期寻优 → 持有期盲测」验证 Top-N 实际收益；方案 G 已通过 2.2 年全市场 OOS 验证与 6 个区间稳健性检验

**适合谁**：自己下单、想要有据可依的投资者。
**不适合谁**：想要全自动交易或收益承诺的场景。本项目是决策辅助工具，不构成投资建议。

---

## 功能特性

### 选股与策略

1. **短线尾盘** — 多因子加权评分 + 专家 Ensemble 第二意见 + 市场环境评估 → 初筛 5000+ → 预评分 → Top 200 详评 → 动态门槛 → 宽度闸门 → 仓位分配
2. **长线持股** — ROE + PE + PB 基本面评分，3–6 个月持有周期（5 因子：fundamental 0.40 / momentum 0.25 / valuation 0.20 / institutional 0.15 / north_flow 0.00）
3. **市场宽度闸门** — 用「站上 MA20 的股票占比」判定今天能不能建仓：宽度 ≤ 40% 整日不建仓；≥65% 推 3 只、55%~65% 推 2 只、其余 1 只
4. **策略健康度展示** — kill-switch 从「触发即停推」改为「健康度提示」：近 20 个有结果交易日的累计收益随推荐下发，是否参与由使用者权衡
5. **影子推荐** — 极端市况（极差市停推 / 拥挤度断路器 / 门槛零达标）当日照常评分并以 `mode='shadow'` 落库，但不下发、不进正式统计——解决「停推日不落库 → 攒不出冰点期该不该推证据」的样本删失
6. **市场环境感知** — 涨跌比 / 打板情绪复合分 / 中位数涨幅 / 强势股数 / 北向资金 → 综合分
7. **技术评分** — 6 维度系统化评分（趋势 30 + 乖离 20 + 量能 15 + 支撑 10 + MACD 15 + RSI 10）
8. **组合优化** — 评分加权仓位分配，单只上限 40%、保底 10%
9. **缺失数据三语义** — 因子缺失**让渡**（权重分给有数据的因子，不冒充中性 50）、专家覆盖率不足**弃权**、其余如实计入；与 OOS 的 NaN 剔除口径对齐
10. **专家 Ensemble 第二意见** — 5 维独立评分与主模型差异检测：一致微调上拉、分歧降权、严重冲突（Δ>25）标记并降仓；维度覆盖率 < 40% 时弃权
11. **组合层风控三件套** — 同板块最多 2 只 + 持仓两两相关性 ≤0.85 + 波动率保险丝
12. **追高惩罚** — 当日涨幅 >7% 按线性砍分（最高 -50%），依据 A 股短线反转效应

### 数据与交付

- **17 个健康登记键 / 12 个网络主机 / 8 路独立熔断** — 单源故障自动降级，10 分钟自动恢复
- **降级影响登记** — `_SOURCE_FACTOR_IMPACT` 显式声明每个数据源故障波及的因子与权重合计，简报首屏警示不漏算
- **每日简报** — 推荐清单、市场情况、数据源降级、绩效漂移状态一页可读
- **决策一页纸** — 从 `run_context` 抽取闸门状态、集成结论、仓位因子，回答「这个决定是怎么来的、能不能信」；与简报互补，不重复渲染
- **运行告警** — 严重 / 警告 / 提示三级，关键数据源失效（受影响权重 ≥30%）判为严重
- **执行证据链（V5）** — 每笔推荐可回溯到当时的行情快照、特征 spec hash 与模型版本
- **复盘对账闭环** — 每日为 Top-5 写结构化复盘笔记，T+1 由程序回填真实涨跌并对照，周命中率 ≤50% 熔断

### 自学习反馈闭环

1. SQLite 持久化每次推荐及因子分解得分（`(date, code, mode)` 唯一索引防重）
2. 自动回填 T+1 / T+5 / T+20 真实收益（独立脚本 `backfill_pending.py`，每日 23:00）
3. Ridge 回归将因子得分映射到实际收益率（`check_and_report()` 只产报告，**不自动写入**）
4. 权重校准主路径：`calibrate_weights.py` 按 walk-forward OOS IC 分配（三口径取悲观值、负 IC 归零、单因子上限 0.50）；`--apply` 需人工审批 + `--accept-ic-objective` 显式确认
5. 新权重持久化到 `v1.json`（加载优先级 v1.json > config.yml > 代码默认值），下次启动自动加载
6. 坍缩保护（单因子 ≥ 80% 跳过）、列名不匹配自动填充 0.5

---

## 快速开始

### 环境要求

- Python 3.10+，Windows / Linux / macOS
- 网络：国内国外均可（mootdx TCP 和腾讯 API 不受地域限制）
- ASHareHub 为可选数据源，免费注册即可启用更多因子

### 安装

```bash
git clone https://github.com/cbzhang86/stock-picker.git
cd stock-picker
pip install -r requirements.txt

# 可选：注册免费 ASHareHub API Key
export ASHAREHUB_API_KEY="ash_your_key_here"   # Windows 用 set 或 PowerShell $env:
```

### 第一次运行

```bash
python scripts/daily_job.py --time-mode eod
```

系统按北京时间自动分流。**每个交易日 14:45–14:57（决策窗口 14:45–14:56，留 1 分钟缓冲）才会产出正式推荐**；窗口外只出参考简报，不发布正式清单。

### 运行后你会得到什么

| 文件 | 内容 |
|------|------|
| `data/reports/short_<日期>_briefing.md` | 每日简报：推荐清单 + 数据源降级提示 + 决策一页纸 + 运行告警 |
| `data/reports/short_<日期>.md` | 完整评分报告 |
| `data/reports/decision_onepager_<日期>.json` | 机器可读的决策依据，便于追溯 |

清单里每只标的包含：代码、名称、总评分、建议仓位、所属板块、买入参考价，以及卖出纪律（从 `config.yml` 实时渲染）。

---

## 使用指南

### 每天怎么用

| 时间（北京时间） | 发生什么 | 你要做什么 |
|------|------|------|
| 交易日 14:28 | 自动预采当日股票池快照 | 无需操作 |
| 交易日 14:46 | 自动生成尾盘选股清单 | 查看简报，决定买不买 |
| 交易日 14:53–14:57 | 手动买入窗口 | 按清单自己下单 |
| 交易日 15:30 | 盘后补数据、备份、备料（**不出买入指令**） | 无需操作 |
| 交易日 19:05 | 夜间补当天 V5 日线快照 | 无需操作 |
| 交易日 19:35 | 收盘复盘 | 看命中率（≤50% 标注熔断） |
| 每天 23:00 | 回填 T+1/T+5/T+20 实际结果 | 无需操作 |
| 每周日 20:00 | 系统周度健康检查 | 看健康报告 |
| 每周一 08:30 | 因子健康诊断 | 看是否漂移告警 |
| 每月 1 日 09:00 | 权重校准建议 | 看提案，不自动生效 |

> 定时任务由 DSH 的 schedule 提供并处于启用状态，不依赖 Windows 计划任务。旧的登录态守护 `run_v5_scheduler_daemon.py` 已停止，功能由 14:46 / 19:05 两条定时任务取代。

### 统一 CLI：一个命令记住常用操作

```bash
python scripts/pick.py pick          # 尾盘短线选股（正式交付请用 daily_job 自动分流）
python scripts/pick.py health        # 快速门禁
python scripts/pick.py backfill      # T+1/T+5/T+20 结果回填
python scripts/pick.py oos           # 全量 OOS 因子诊断
python scripts/pick.py backtest      # 回测
python scripts/pick.py prefetch      # 数据预取
python scripts/pick.py calibrate     # 权重校准建议（不自动生效）
python scripts/pick.py slippage      # 尾盘滑点校准
```

### 调度入口

```bash
python scripts/daily_job.py                          # auto：交易日按时间自动分流
python scripts/daily_job.py --time-mode eod          # 尾盘选股（14:45–14:57）
python scripts/daily_job.py --time-mode afterclose   # 15:05 后盘后备料（五条数据线）
python scripts/daily_job.py --time-mode nightly      # 19:00 后夜间预热
python scripts/eod_stock_picker.py --status          # 查看模型状态与近期表现
python scripts/eod_stock_picker.py --mode long       # 长线策略
```

### 回测与健康检查

```bash
python scripts/run_backtest.py --mode short          # 回测（默认近 3 个月）
python scripts/run_backtest.py --list                # 历史回测列表
python scripts/run_backtest.py --compare 1 2         # 版本对比
python scripts/evaluate_all.py                       # 回归门禁（--full 追加 OOS 面板）
python scripts/verify.py                             # 10 项健康检查
python scripts/postmortem.py stats --days 7          # 复盘命中率（退出码 1 = 熔断）
```

---

## 输出解读

### 评分与仓位

- **总评分**：0–100 的多因子加权得分，分数越高排名越靠前。
- **建议仓位**：评分加权分配，单只上限 40%、保底 10%。
- **推荐只数**：宽度 ≥65% 推 3 只、55%~65% 推 2 只、40%~55% 推 1 只；≤40% 当日不建仓。
- **同板块最多 2 只**，持仓相关性 ≤0.85，另有波动率熔断降仓。

### 卖出纪律（实盘）

- **不设止盈**：让盈利仓位按趋势运行。
- **止损 4.0×ATR**：按个股近 14 日真实波动幅度自适应，避免固定百分比把波动大的票压回去。
- **T+5 时间止损**：持有超过 5 个交易日仍未达预期则离场。

> 回测引擎采用「T+1 开盘买入」口径，与实盘「T 日尾盘买入」不同，两者收益数字不可直接比较。

### 决策一页纸

简报里的「📋 决策一页纸」回答「今天这个决定是怎么来的、能不能信」：市场宽度闸门为何开合、集成策略是否弃权或丢弃标的、仓位为何压缩、哪些数据源降级。它和每日简报「买什么」互为补充。完整结构化版本在同日 `decision_onepager_<日期>.json`。

### 运行告警

简报里的「🚨 运行告警」分三级：

- **严重**：关键数据源失效（受影响因子权重合计 ≥30%）、运行上下文缺失或过期。
- **警告**：集成策略丢弃标的、市场闸门关闭、收益熔断触发、策略停推。
- **提示**：预算受限源、集成策略未启用，或一切正常。

### 每日简报示例（2026-09-23 真实 run_context）

```
📋 决策一页纸（决策依据，与简报互补）
────────────────────────────────────────
日期 20260923 ｜ run_id 20260923 ｜ 决策状态 未知
市场 弱市（总分 44.5） ｜ 生效门槛 最低分 75 / 配置 75 / 上限 2 只
风控 killswitch 否（累计 2.33% / 20 日） ｜ 仓位压缩 0.5 ｜ 跳市 否
regime 波动断路器 否（中位绝对涨跌 0.63%） ｜ 连亏 否（scale 1）
数据源降级摘要 失败 4 / 受限 0；明细见简报首屏警示（本页不重复全文）
推荐 0 只 ｜ 最高分 未知 ｜ 停推原因 无
```

---

## 策略原理

### 完整流程（实测耗时取自 2026-12-07/08 生产运行）

| 步骤 | 操作 | 耗时 |
|------|------|------|
| 1 | `get_all_codes()` — 读股票池快照或代码缓存 | 0.001s |
| 2 | `get_all_quotes()` — 腾讯 API 拉全市场行情（13 批 × 400 只，失败自动重试 + 新浪兜底） | ~3s（5031 只实测 3.02s） |
| 3 | `get_ths_hot_stocks()` — 同花顺强势股 + 题材归因 | ~0.24s（82 只） |
| 4 | `_prefilter()` — 初筛：非 ST / 成交额 > 3000 万 / 非涨跌停 | ~0.5s |
| 5 | 5 维预评分 → Top 200 | ~0.3s |
| 6 | `get_main_fund()` — 大单资金流全量缓存 | ~25s |
| 7 | `get_kline()` × 200 — mootdx TCP 3 线程并行拉取 K 线 | ~25s |
| 8 | 横截面百分位 — RPS / liq_dev / vol_dev | ~0.1s |
| 9 | `scoring_model.score()` — 加权评分 + 防凑数检查 | ~0.2s |
| 10 | `expert_ensemble` — 覆盖率门控（<0.40 弃权） | ~0.1s |
| 11 | `portfolio_optimizer` — 评分加权仓位分配 | ~0.05s |
| 12 | 板块 + 龙虎榜补充（仅 Top 3） | ~8s |
| 13 | 交付前四道复检 + 输出简报 + 落库 | 见下 |

**交付前复检**（任一不通过即停推，连影子行都不落）：行情新鲜度 → 决策窗口 → 股票池来源可追溯 → K 线完整性，随后是盘口质量复检。实盘交付以**行情快照采集时刻**为时效基准，`short_term.buy.quote_freshness.max_pipeline_seconds`（默认 360 秒）是硬护栏。端到端实测 171–347 秒。

### 因子权重（9 个生效因子 + 单因子上限 0.30）

> **权重唯一事实源 = `data/weights/v1.json`**（加载优先级 v1.json > config.yml > 代码默认值，三层已同步一致且有测试锁定）。
> 调整唯一入口 `python scripts/calibrate_weights.py`（`--apply` 需人工审批 + `--accept-ic-objective` 显式确认）。**禁止手改数字。**

| 因子 | 权重 | 数据源 | 计算方式 | OOS IC |
|------|------|--------|---------|--------|
| 题材热度 hot_theme | **0%** | 10jqka 三源融合 | 强势股 + 题材标签（二值 50/70） | 2026-12-07 归零：热榜为前视量 |
| 缩量偏离 liq_dev | **30%** | mootdx K 线 60 日 | `log(amount) − 60日常态` 取反百分位 | +0.0654（ICIR 0.535） |
| 反转 reversal_20d | 22.6% | 全市场涨幅排位 | 20 日收益百分位取反 | +0.0506（t=7.3） |
| 波动收敛偏离 vol_dev | 15.8% | mootdx K 线 60 日 | `vol20 − 60日常态` 取反百分位 | +0.0263（ICIR 0.225） |
| 低波动 volatility | 13.5% | mootdx K 线 | 20 日波动率取反 | 低波动异象 |
| 动量/RPS | 4.5% | 全市场涨幅排位 | 20 日收益百分位 → 0-100 | −0.0346（噪声分散） |
| 技术形态 | 4.5% | mootdx K 线 6 维 | 趋势 30 + 乖离 20 + 量能 15 + 支撑 10 + MACD 15 + RSI 10 | −0.0251 |
| 量价配合 | 4.5% | 量比 + 尾盘结构 | 0.8~2.0 = 80 分 | −0.0172 |
| 龙虎榜 | 2.3% | 东财 datacenter | 上榜且机构净买入为正 | −0.0019 |
| 主力资金流 | 2.3% | 大单 / ASHareHub / 同花顺 | 横截面百分位排名 | +0.0057 |
| 北向资金 | 0% | — | 2024-08 政策停公开，恒中性 50 | — |
| size / liquidity | 0% | 估值快照 / — | size 待快照 ≥60 交易日验证；liquidity 已证伪 | — |
| 风险 | 过滤层 | `risk_filter.py` | 前置拦截，不占权重 | — |

**实证依据**（方案 G，2024-01 ~ 2026-09，299.9 万行 / 647 交易日 / 5225 只，扣全部成本）：Top5 日均超额 **+1.845%（t=21.4）**，6 个子区间全部成立。**关键结论：IC 高 ≠ 赚钱多**——等权 4 腿方案 IC 最高（0.0743）但 Top5 超额仅 +0.13%/日。

### 动态门槛与市场宽度闸门

强市 **76** / 中性 **77** / 弱市 **78** / 极差市 **78**（`config.yml` 基准 78，`dynamic_min_score` 可覆盖）。hot_theme 归零后分数分布整体上移约 20 分，门槛同步重标；真正起过滤作用的是宽度闸门。

| 宽度（站上 MA20 占比） | 行为 |
|---|---|
| ≥ 65% | 开闸，推 3 只 |
| 55% ~ 65% | 开闸，推 2 只 |
| 40% ~ 55% | 开闸，推 1 只 |
| ≤ 40% | **关闸，今日不建仓** |

> 14:46 时当日 K 线尚未落库，闸门取上一个已收盘交易日，盘中读到的总是「昨天的宽度」——刻意设计，不是缓存 bug。

### 权重的验证流程

```
假设 → OOS 面板验证（2.2 年 × 5225 只）→ 训练期寻优 → 持有期盲测 → 人工审批 → 三层同步写入
```

两条铁律：① 任何新因子/新权重必须先过 OOS 才能上岗；② 判据是 Top-N 尾部收益，不是 IC。

已证伪的因子（避免重复踩坑）：`liquidity`（与规模代理相关 0.838，84% 是小市值效应）、`amihud20`（相关 0.900）、波动率**水平**成分（让位于偏离成分）、等权 4 腿（IC 最高但几乎不赚钱）、坐标精修的「训练期最优」（教科书式过拟合）、`hot_theme`（当日榜是前视量，86.7% 的热榜票当日封板买不进）。

---

## 回测

### 核心特性

1. **数据源** — mootdx 真实 K 线，零 `np.random`，无前视偏差
2. **成交口径** — open_t1（回测引擎唯一口径）：决策日 T 推荐 → 下一交易日开盘买入，严格 T+1；与实盘 T 日尾盘买入不同，数字不可直接混比
3. **成本模型** — 佣金万三 + 分级滑点 + 印花税 0.05%（仅卖出）+ 过户费；常量由 `core/costs.py` 从 `config.yml` 读取
4. **交易规则** — 不设止盈 / 止损 4.0×ATR / T+5 时间止损；唯一来源 `config.yml` 的 `short_term.sell` 段
5. **仓位模拟** — 按 `allocation_pct` 分配资金，逐日 T+1 开盘买 / 收盘卖
6. **基准** — 沪深 300（`399300`）+ 中证 1000（`000852`）多基准对标
7. **可交易性校验** — `tradability_check: true`，剔除停牌 / 一字板 / 涨跌停无法成交的样本

### 输出指标

总交易次数 / 胜率 / 平均收益 T+1/T+5 / 最大单笔盈亏 / 最大回撤 / 夏普比率 / 策略总收益 / 超额收益 / 权益曲线 / 月度收益表 / 因子 IC / 赢输分差 / 交易明细。

### 历史回测参照（2026-04-01 ~ 2026-06-27，min_score=60 旧配置）

| 指标 | 数值 |
|------|------|
| 总交易次数 | 95 次（260 个交易日） |
| 胜率 | 57.9% |
| 平均收益 T+1 | +1.63% |
| 平均收益 T+5 | +5.87% |
| 最大回撤 | -13.93% |
| 夏普比率 | 4.36 |
| 策略收益 | +62.50% |
| 超额收益（对沪深 300） | +54.94% |

> ⚠️ 该成绩产生于旧配置（min_score=60 + 旧权重）。当前为动态门槛 76/77/78 + 方案 G 权重 + 宽度闸门，**同区间重跑结果完全不同**，不可直接复现或引用。

---

## 系统架构

```
stock-picker/
├── core/                          # 核心引擎（data_engine / factor_library / scoring_model /
│                                  #   market_gate / backtest_engine / expert_ensemble /
│                                  #   portfolio_optimizer / oos_validator / costs / numeric 等）
├── strategies/                    # 策略层（short_term / long_term / base）
├── reports/                       # 报告层（market_briefing / decision_onepager / alerts /
│                                  #   short_delivery / backtest_report / daily_report）
├── feedback/                      # 反馈循环（tracker / optimizer / drift_sample / data_collector）
├── scripts/                       # 用户入口（pick / daily_job / eod_stock_picker / verify /
│                                  #   evaluate_all / calibrate_weights / backfill_pending 等）
├── tests/                         # 1077 个单元测试（144 个文件）
├── docs/                          # 设计文档与因子知识库（study-vault）
├── config.yml                     # 中心配置（权重 / 闸门 / 卖出纪律 / 成本 / 维护开关）
├── SKILL.md                       # AI 助手技能文件
├── CHEATSHEET.md                  # 使用备忘录
├── requirements.txt               # Python 依赖
├── archive/                       # 归档（一次性探针、已下线模块、过期文档）
└── data/                          # 运行时数据（自动创建）
    ├── cache/                     # K 线 / 快照 / 因子 / 回测 / 复盘笔记
    ├── db/                        # predictions.db（推荐 + 结果 + 证据链）
    ├── backup/                    # predictions_YYYYMMDD.db（保留 14 份）
    ├── reports/                   # 每日报告 + 简报 + run_context + 决策一页纸
    ├── logs/                      # daily_job_YYYYMMDD.log
    ├── run_state/                 # 回执、心跳、日历、验收状态
    └── weights/                   # v1.json 生效权重 + 历史版本
```

**分层原则**：上层不得绕过下层直接读数据库；因子清单只在 `factor_registry.py` 声明一次；数值兜底统一走 `core/numeric.py`（`None` / `NaN` / `Inf` 与非数值一律显式处理，业务 0 保留）。架构守卫测试锁定这些约束。

---

## 数据源

| 数据源 | 用途 | 协议 | 特性 |
|--------|------|------|------|
| mootdx TCP | K 线 + 财务 37 字段 | TCP 7709 | 永不封 IP，~0.1s/只，回退链第一位 |
| 腾讯财经 HTTP | 全市场实时行情（主源） | HTTP | 5000+ 只，单批 400 只，全市场 ~3s |
| **新浪财经 HTTP** | 全市场实时行情（**备用源**） | HTTP | 腾讯连败两批后接管；只给价/量/额/买卖一，换手率 / 量比 / PE / PB / 市值一律 None（不伪造） |
| 同花顺 10jqka | 强势股 + 题材归因 | HTTP | 零鉴权，~0.24s；按日返回整日榜，盘中拿不到当日榜 |
| 东财 datacenter-web | 北向资金汇总 | HTTP | 日度净流入（估算口径，T-1），零鉴权 |
| ASHareHub | 北向持仓 / 资金流 / 技术 / 概念 / 财务 | HTTP | 4 端共享 100 次/天（本地闸门 90） |
| 东财 em_get | 板块归属 / 龙虎榜 | HTTP | 串行限流，WAF 保护 |
| akshare | 大单资金流 / 代码列表 | HTTP | 名册 18 段翻页，85–143 秒 |
| baostock | 日线快照（19:00 后发布） | TCP | 单进程串行，并发会撞登录态 |

**17 个健康登记键**：`akshare_codes` / `tencent_quote` / `sina_quote` / `mootdx_kline` / `baostock_kline` / `akshare_fund_flow` / `akshare_north_flow` / `ths_fund_flow` / `big_deal` / `lockup` / `ths_hot` / `eastmoney_blocks` / `dragon_tiger` / `asharehub_moneyflow` / `asharehub_tech_factors` / `asharehub_concepts` / `asharehub_financial`。其中 8 个纳入独立熔断，每 10 分钟自动恢复。

**新增数据源 / 新因子的四处同步登记（硬要求）**：① `_source_available`（熔断）与 `_source_status`（健康报告）键名一致，否则未登记键会被静默丢弃；② `_SOURCE_FACTOR_IMPACT`（降级影响表），漏登记会导致简报权重合计严重低估；③ OOS 注册（`oos_validator.K_FACTORS`）；④ 板宽口径（`risk_filter.BOARD_LIMITS` 等 5 处）。以上均有守卫测试锁定。

---

## 配置

`config.yml` 是中心配置，关键段：

| 段 | 作用 |
|----|------|
| `short_term.weights` / `long_term.weights` | 权重兜底层（生效层是 `data/weights/v1.json`） |
| `short_term.buy` | 动态门槛、宽度闸门、ensemble、killswitch、拥挤度、行情新鲜度 |
| `short_term.sell` | **卖出纪律唯一来源**：take_profit=0 / stop_mode=atr / atr_mult=4.0 / time_stop_days=5 |
| `long_term.hold_period` | 持有期兼容键（3/6 个月，无 Python 生产读取方，仅兼容外部宿主） |
| `backtest` | 初始资金 / 仓位口径 / 成交可交易性 / 佣金滑点印花税 / 多基准 |
| `maintenance` | 盘后五条数据线、周度预取、备份、V5 门禁等开关 |
| `model` | `version_dir` / `min_records_for_optimize` 为兼容键，非生产开关 |
| `notifications.console` | 兼容键，实际推送由外部宿主代管 |

可用 `python scripts/audit_config_hygiene.py` 查看哪些键是惰性兼容键——它只标注、不激活、不改配置。

---

## 质量与验证

| 检查 | 命令 | 说明 |
|------|------|------|
| 单元测试 | `python -m unittest discover -s tests -v` | 1077 项通过 |
| 快速门禁 | `python scripts/evaluate_all.py` | `--full` 追加 OOS 面板诊断 |
| 10 项健康检查 | `python scripts/verify.py` | 数据与文件一致性 |
| 发布回归 | `python scripts/verify_v5_isolated.py` | 系统临时目录一致性副本，依次跑 V5 + 全量 + 动态冒烟；**不要在直接生产工作区跑 unittest discover** |
| 只读审计工具 | `python scripts/audit_ensemble_oos.py` / `audit_benchmark_window.py` / `audit_maturity_closure.py` / `audit_pipeline_cost.py` / `audit_config_hygiene.py` | 覆盖度、基准窗口、放行闭环、流水线成本、配置卫生；全部只读，不改数据 |

> `scripts/verify_runtime_smoke.py` 只允许在隔离副本里运行，直接执行会被拒绝（退出码 2）。仓库目前没有跟踪的远程 CI 工作流。

---

## 数据现状

### 核心库（2026-12-08 实测）

| 库 | 规模 | 内容 |
|----|------|------|
| `data/cache/kline_cache.db` | 430 MB / 3,341,546 行 / 5,241 只 / 741 个交易日 | 日线主库，2023-11-16 ~ 2026-12-07 |
| `data/cache/v5_kline_factor_cache.db` | 109 MB / 649,929 行 | V5 带 provenance 的日线快照 |
| `data/cache/universe_v5.db` | 2 MB / 5 个快照 | 股票池快照，最新 2026-12-08 / 5,031 只 |
| `data/cache/minute_history_v5.db` | 0.7 MB / 215 快照 / 13,772 根 | 5 分钟线，覆盖 214 只 |
| `data/cache/factor_daily.db` | 25 MB | 估值快照 / 热榜 / 候选池 / 资金流 / 漂移样本 |
| `data/db/predictions.db` | 0.3 MB | predictions 178 / outcomes 178；证据链三表暂为 0 行 |
| `data/cache/backtest_cache.db` | 0.5 MB | 112 个回测 run / 5,184 笔交易 |

### 关键缺口

1. **分钟级历史基本是空的** — 已纳入盘后备料（候选池口径，日均 ~200–250 只）
2. **长线基本面只有 5 只票有数据** — `tdx_fundamentals.db` 的 fundamentals 表仅 5 行；缺失时显式让渡，不再静默按中性 50 计入
3. **证据链自 2026-12-04 起停摆** — 根因已修（调度层注入运行标识），待下一个交易日验证首次落库
4. **北向资金 2026-07-10 后无新数据** — 2024-08 起官方停止实时披露，权重已置 0
5. **股票池口径漂移** — akshare 名册本月把 192 只改标 ST，股票池从 5,222 掉到 5,031（−3.7%）

### 只读审计的当前结论

- **ensemble OOS 覆盖**：44 份 run_context 中 OOS 样本 0/60 天，不足以对专家第二意见下结论
- **长周期基准覆盖**：399300 = 620 个交易日、000852 = 652 个交易日，均达标
- **放行闭环**：`production_ready=False`；报价代理成熟度仅作研究，不参与放行；当前 verdict=insufficient
- **流水线成本**：db 合计 709.6 MiB，最大项 `kline_cache.db` 430.7 MiB；端到端 total p90=262s、max=591s

---

## 已知限制与真实风险

### 结构性边界

1. **决策时点是 14:46，不是收盘** — 14:50 全市场价格与当日收盘价中位差 +0.13%（12-04）/ −0.08%（12-03）；14:46–14:50 已是能用收盘价近似的最晚可用时点
2. **回测口径 ≠ 实盘口径** — 回测 T+1 开盘买，实盘 T 日尾盘买，差一个隔夜跳空
3. **宽度闸门会让很多天没有推荐** — 2026-12-04（25.6%）与 12-07（21.4%）连续关闸，这是设计行为
4. **同花顺热榜盘中拿不到当日榜** — 这是 hot_theme 归零的直接原因之一
5. **实时行情主源只有腾讯** — 2026-12-08 补了新浪备用源，但备用源缺 4 类字段，故障期间这些因子判中性

### 运维风险

- **akshare 名册接口慢且会抖** — 85–143 秒，已加 3 次重试 + 14:28 预采
- **baostock 日线 19:00 才发布** — 15:30 的盘后预热只能写上一交易日的桶，当天桶靠 19:05 补齐
- **ASHareHub 日配额 100 次** — 用满 90 后非交易日预取会空转（正常现象，不是故障）
- **回测缓存与语义校验** — 全量回测 6+ 小时，改动请用短窗口

---

## 常见问题

**Q：为什么今天没有推荐？**
A：多半是市场宽度闸门关闭（宽度 ≤40%），或行情/股票池来源复检未通过。简报的「决策一页纸」会写明原因。这是设计行为，不是故障。

**Q：回测收益很好，实盘为什么对不上？**
A：回测是 T+1 开盘买，实盘是 T 日尾盘买，差一个隔夜跳空；且历史回测成绩来自旧配置，与当前口径不同。不要直接混比。

**Q：能自动下单吗？**
A：不能，也不打算。系统只产出清单和简报，买卖由你手动完成。

**Q：为什么某个因子权重是 0？**
A：该因子未通过 OOS 验证、或已被证伪（如 liquidity、hot_theme）、或官方停止披露（北向资金）。调整权重必须走 `calibrate_weights.py`，不要手改。

**Q：数据源降级了怎么办？**
A：简报首屏会列出失败源和受影响的因子权重合计；合计 ≥30% 判为严重告警。当天可按告警级别决定是否降低仓位或跳过。

**Q：决策一页纸和每日简报是什么关系？**
A：简报回答「今天市场怎么样、买什么」，一页纸回答「今天这个决定怎么来的、能不能信」。前者是人读叙事，后者从运行记录抽取，互为补充、不合一。

---

## 参与贡献

- 新因子 / 新数据源必须走「OOS 验证 → 四处同步登记 → 守卫测试」流程，详见 [数据源](#数据源) 与 [权重的验证流程](#权重的验证流程)。
- 权重唯一生效来源是 `data/weights/v1.json`，修改只走 `scripts/calibrate_weights.py`。
- 任何代码 / 权重改动后请跑 `python scripts/evaluate_all.py` 与 `python scripts/verify_v5_isolated.py`。
- 维护类清单见 [docs/下一步工作方案_2026-09-18.md](docs/下一步工作方案_2026-09-18.md)；历史修复记录见 [docs/](docs/) 目录。

---

## 更多资料

- [CHEATSHEET.md](CHEATSHEET.md) — 命令速查
- [SKILL.md](SKILL.md) — 通过 AI 助手对话式使用
- [docs/项目介绍_20261207.md](docs/项目介绍_20261207.md) — 项目设计与运行机制
- [docs/产品定义_20261207.md](docs/产品定义_20261207.md) — 策略与权重的产品定义
- [docs/因子扩容与权重论证_20260918.md](docs/因子扩容与权重论证_20260918.md) — 因子 OOS 证据
- [docs/study-vault/README.md](docs/study-vault/README.md) — 因子知识库

---

## 致谢

参考并借鉴了以下开源项目和社区的思路：

- **[a-stock-data](https://github.com/simonlin1212/a-stock-data)** — 数据源架构模式、`em_get` 限流设计
- **[Sequoia-X](https://github.com/sngyai/Sequoia-X)** — 形态识别与 RPS 排位逻辑
- **[daily-stock-analysis](https://github.com/ZhuLinsen/daily_stock_analysis)** — 技术评分体系设计思路
- **[mootdx](https://github.com/mootdx/mootdx)** — 通达信 TCP 行情协议 Python 封装
- **[akshare](https://github.com/akfamily/akshare)** — A 股数据接口标准

---

## 许可证

MIT（仓库内暂无 LICENSE 文件，以本节声明为准）。

---

<div align="center">
由 <a href="https://github.com/cbzhang86">cbzhang86</a> 维护 · 如果这个项目对你有帮助，欢迎 ⭐
</div>
