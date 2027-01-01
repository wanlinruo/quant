# Issue #174 研究方案设计：V2 仓动态龙头池（剥离“七姐妹”事后偏差与跨周期 Alpha 检验）

- 对应 Issue：#174（Phase 6 研究，不修改线上 `combo` 参数与生产代码）
- 日期：2027-01-01
- 关联基线：`docs/research/2026-10-30-combo.md`（#47）、`src/quant/strategies/swing_pullback.py`、`src/quant/strategies/combo.py`

---

## 1. 问题定义与研究目标

现行 `combo` 策略中，V2 波段仓占 60% 目标资金，单仓回测年化 `20.4%`、MDD `-15.5%`、夏普 `1.30`，是组合最核心的稳健收益来源。但 V2 的个股候选池写死了 8 只静态标的（`AAPL, MSFT, NVDA, GOOGL, AMZN, META, TSLA, MU`）+ `QQQ`，存在显著的**事后选股偏差（Hindsight Bias）**。

本研究旨在通过 2015–2026 纯离线对照回测，回答三个核心问题：
1. **剥离事后偏差后，V2 回踩规则本身还剩多少真实 Alpha？**
2. **用月末时点动态龙头池替换静态 8 股后，完整 `combo` 的收益、回撤、夏普、换手与两仓重合度如何变化？**
3. **在无事后偏差的动态池下，风险平价配比（`30/70`）相较现行 `40/60` 是否仍占优？**

---

## 2. 零生产影响边界与架构设计

- **只新增离线研究与测试文件，不修改 `src/`、`configs/`、不推 `main`、不触发生产部署**：
  - 设计文档：`docs/superpowers/specs/2027-01-01-v2-dynamic-pool-research-design.md`
  - 研究脚本：`scripts/research/v2_dynamic_pool.py`
  - 单元测试：`tests/test_research_v2_dynamic_pool.py`
  - 研究报告：`docs/research/2027-01-01-v2-dynamic-pool.md`
- **零前视偏差保证**：
  - 每个月末交易日 `me` 仅使用 `<= me` 的本地日线与 `sp500_history.csv` 时点成分股计算下月动态池；
  - 信号日 `t` 的新开仓候选池取自 `rebalance_day(cal, t)`（若 `t` 为月末则取 `t`，否则取上月末，严格满足 `me <= t`）；
  - 跨月换池规则：**仅限制新开仓池，不强制平仓已持仓标的**——上月进场、本月跌出动态池的股票，仍按原 V2 止损/破支撑/获利破 `MA10`/财报前离场/满 30 天规则自然离场；
  - 动态池内所有非 `QQQ` 个股均执行与静态 V2 相同的财报窗口过滤（财报前 5 日不开仓、前 2 日离场，复用本地 `earnings.csv` + `earnings_sp500.csv`）。
- **预计算加速与等价性**：
  - 动量仓与波动率择时缓存复用（当 `momentum_weight > 0` 且参数默认时与 `#47` 完全一致）；
  - V2 指标 `compute_inputs` 仅包含严格因果的滚动/平移计算，对每组实验曾入选的全部标的 ∪ `QQQ` 一次性预计算后，逐日切片至 `<= as_of` 执行 `simulate_dynamic_pool`；单元测试强制验证与逐日重算完全等价。

---

## 3. 实验矩阵（12 组）

全部实验共享现行 V2 交易规则（`trend_ma=120, slope_days=10, support_ma=20, confirm="close_strength", exit_ma=10, use_inverse=False`）、现行动量仓（`top_n=4`）与现行波动率择时（`QQQ vol_20d > 30% → 0.5`）。动态池均保留 `QQQ` 作为指数底座，基础过滤同动量仓（`min_history=252, min_price=5.0, dv_window=60`），排序同分按 `(-score, symbol)` 打破平局。

| 代号 | 族 | 候选池规则 | 组合配比 | 说明 |
|---|---|---|---|---|
| `CTRL_base` | 对照 | 静态七姐妹 + MU + QQQ | 40 / 60 | 复现 `#47` 基线（`24.4% / -20.5% / 1.26`） |
| `CTRL_v2_only` | 对照 | 静态七姐妹 + MU + QQQ | 0 / 100（无择时） | 复现 `#47` 单 V2 基线（`20.4% / -15.5% / 1.30`） |
| `D1_dv_10` | D1 主方案 | 时点 SP500 60d 日均成交额 **Top 10** + QQQ | 40 / 60 | 成交额龙头池核心方案 |
| `D1_dv_8` | D1 相邻 | 60d 日均成交额 Top 8 + QQQ | 40 / 60 | 池规模下界敏感性 |
| `D1_dv_15` | D1 相邻 | 60d 日均成交额 Top 15 + QQQ | 40 / 60 | 池规模上界敏感性 |
| `D1_dv_20` | D1 相邻 | 60d 日均成交额 Top 20 + QQQ | 40 / 60 | 宽池敏感性 |
| `D2_dvt_10` | D2 主方案 | 60d 成交额 Top 30 → `close > MA120` → 126d 涨幅 **Top 10** + QQQ | 40 / 60 | 成交额 × 趋势龙头池核心方案 |
| `D2_dvt_8` | D2 相邻 | 同上取 Top 8 + QQQ | 40 / 60 | 池规模下界敏感性 |
| `D2_dvt_15` | D2 相邻 | 同上取 Top 15 + QQQ | 40 / 60 | 池规模上界敏感性 |
| `D3_v2_dv10` | D3 单仓 | D1 Top 10 + QQQ | 0 / 100（无择时） | 单独检验动态 V2 真实 Alpha（对比 `CTRL_v2_only`） |
| `D3_v2_dvt10` | D3 单仓 | D2 Top 10 + QQQ | 0 / 100（无择时） | 单独检验趋势动态 V2 真实 Alpha |
| `D4_dv10_30_70` | D4 联动 | D1 Top 10 + QQQ | **30 / 70** | 检验动态池下风险平价配比是否依然占优 |

---

## 4. 数据口径与诊断维度

- **区间与数据**：`START = 2015-01-02`、`OOS_START = 2023-01-03`、`END = 2026-10-28`；复用本地 `data/parquet/bars/daily`（`validate_bars(..., max_move=0.6)`）、`sp500_history.csv`、`earnings.csv` + `earnings_sp500.csv`；成本模型同 `configs/base.yaml`（老虎固定式套餐 + 5 bps 滑点）。
- **核心诊断指标**：
  1. 全区间与双区间（`2015–2022` / `2023–2026`）CAGR、MDD、Sharpe、Calmar、Vol、Turnover；
  2. **静态七姐妹自然重合率**：按年份统计动态池月均自然选入 `{AAPL, MSFT, NVDA, GOOGL, AMZN, META, TSLA, MU}` 的比例；
  3. **两仓重合度与风控边界**：动量仓与 V2 仓同日持有相同标的的交易日占比、单只合计目标权重最大值（核查是否触及 `live.yaml` 的 `30%` 单只上限）；
  4. **高频持仓标的分布**与 **2015–2026 逐年收益对照**。
- **评估口径**：本研究以**压力测试与结构排雷**为首要目标（动态池天然去除事后选股红利，不苛求绝对年化高于静态七姐妹），重点判定动态池单仓是否具备真实稳健 Alpha（如单仓夏普 ≥ 1.0、完整 `combo` 通过 `#47` 全部 5 项基准检核）。
