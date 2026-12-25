# Issue #163 研究方案设计：动量选股仓优化（行业分散上限、风险调整动量与月内风控）

- 对应 Issue：#163（Phase 6 研究，不修改线上 `combo` 参数与生产代码）
- 日期：2026-12-25（已根据独立方案审计结论修订）
- 关联基线：`docs/research/2026-10-30-combo.md`（#47）、`src/quant/strategies/momentum_select.py`、`src/quant/strategies/combo.py`

---

## 1. 问题定义与研究目标

2026-11-02 ~ 2026-12-24 模拟盘复盘中，动量选股仓（占 `combo` 40% 目标权重）净亏损 `-$11,437`，暴露出三类结构性风险：

1. **行业过度集中**：2026-12 月入选 4 只标的（`AMGN / REGN / TMO / MPC`）中 3 只扎堆医疗健康（75%），缺乏行业分散上限；
2. **旧强势股滞留**：原始 126 日涨幅排序无波动率惩罚、无短期趋势过滤，导致能源股 `MPC` 在 11 月已明显走弱后仍于 12 月留榜，单只累计亏损 `-$11,621`；
3. **月内无个体止损**：调仓日入选后整月持有，单月遭遇趋势破位或大幅回撤只能被动扛至月末。

本研究旨在通过 2015–2026 全区间对照回测，客观检验 **GICS 行业分散上限（M1）**、**排序因子改进（M2）** 与 **月内个体止损（M3）** 在完整 `combo` 框架下的风险调整收益、行业集中度、回撤与换手表现。

---

## 2. 零生产影响边界与架构接线（审计修订 B1/B2）

- **只新增研究与测试文件，不修改 `src/`、`configs/` 与线上部署**：
  - 设计文档：`docs/superpowers/specs/2026-12-25-momentum-sleeve-research-design.md`
  - 研究脚本：`scripts/research/momentum_sleeve.py`
  - 单元测试：`tests/test_research_momentum_sleeve.py`
  - 研究报告：`docs/research/2026-12-25-momentum-sleeve.md`
- **等价预计算与标的裁剪约束（B1）**：
  - 在主进程使用**全量校验后 `bars`（598 只）**预计算各月末每个规则的候选排名/入选标的（约 142 个月末，零失真）；
  - 汇总**全部实验曾入选标的 ∪ V2 固定标的 ∪ QQQ/SPY** 构造 `slim_bars` 传给 `Backtester`（确保 M3 月内重放所需标的的 `open/close` 均在 `slim_bars` 内）；单元测试强制验证“预计算路径 vs 全量 `bars` 逐日重算”逐位等价。
- **V2 与择时缓存接线（B2）**：
  - `swing_timing_cache` 仅缓存每日 `(base.swing, base.swing_exits, base.vol)`；
  - `MomentumResearchCombo.breakdown(ctx)` 按当前 `ComboParams` 计算 `factor = p.vol_scale if vol is not None and vol > p.vol_threshold else 1.0`；当 `p.swing_weight == 0`（如 `CTRL_mom_only`）时强制 `swing = {}`、`swing_exits = {}`，确保 `CTRL_mom_only` 与 `#47` 单独动量仓口径完全一致。
  - 覆写 `warmup_days` 返回 `max(super().warmup_days(params), rule.history_needed + 30)`。

---

## 3. 实验矩阵与数学定义

全部 `combo` 组共享默认 V2 仓（60%）与现行波动率择时（`QQQ vol_20d > 30% → 0.5`），动量仓固定 `top_n=4`、`liquidity_top=200`、`min_price=5.0`、`min_history=252`、`trend_ma=120`、`dv_window=60`、`dv_short=20`、`dv_long=120`、`earnings_exit=False`；所有排序同分按 `(-score, symbol)` 升序打破平局；严格只使用 `ctx.as_of` 及之前数据（零前视偏差）。

### 3.1 对照组（2 组，不参与 G1–G4 门禁）

| 代号 | 名称 | 规则 |
|---|---|---|
| `CTRL_base` | 现行 `combo` 基线 | 原始 126d 涨幅前 4 + V2 + 现行择时（强制复现 `#47`：`24.4% / -20.5% / 1.26`） |
| `CTRL_mom_only` | 单独动量仓基线 | `mw=1.0, sw=0.0, vol_scale=1.0`（核对 `#47` 单独动量仓：`30.1% / -45.4% / 0.91`） |

### 3.2 正式主方案（6 组）与双侧相邻稳健性包络（12 组）+ 探索组合（2 组），总计 22 组

| 主方案代号 | 族 | 双侧相邻组（用于 G1 稳健性） | 数学定义与边界条件 |
|---|---|---|---|
| `M1_sec_cap2` | M1 行业上限 | `M1_sec_cap1` (≤1), `M1_sec_cap3` (≤3) | 在原 `rank_momentum` 列表顺次选 `top_n=4`，同 GICS 一级行业最多入选 `cap` 只；未覆盖旧成分股视为独立占位行业 `UNKNOWN:<symbol>`。不足 4 只时保持各 `1/4` 权重。 |
| `M2a_sharpe_126` | M2a 风险调整动量 | `M2a_sharpe_63` (63d), `M2a_sharpe_189` (189d) | 排序得分 `ret_L / vol_L`；`vol_L` 要求最近 `L` 个日收益率无缺失（`count == L`）且年化标准差（`ddof=1`）`> 1e-12`；显式要求 **`ret_L > 0`**（避免负收益除以波动率引发排序反转）。 |
| `M2b_skip_21` | M2b Skip-1M | `M2b_skip_10` (10d), `M2b_skip_42` (42d) | 排序得分 `close[-1 - skip] / close[-1 - 126] - 1`（分子分母非 NaN 且分母 `> 0`），仍要求末日 `close > MA120` 与放量。 |
| `M2c_short_ma50` | M2c 短期趋势过滤 | `M2c_short_ma20` (MA20), `M2c_short_ma80` (MA80) | 原 126d 涨幅排序，额外要求调仓日末日 `close > SMA(close, short_ma)`（满窗非 NaN）。 |
| `M3a_exit_ma50` | M3a 月内均线止损 | `M3a_exit_ma20` (MA20), `M3a_exit_ma80` (MA80) | `as_of == me` 不触发；`as_of >= entry_day` 在 `[entry_day, as_of]` 逐日重放，`close[d] < SMA(close, exit_ma)[d]`（`min_periods=exit_ma`，数据起点锚定 `me` 前推）即当月离场不补回。报告单列首日触发占比（识别“入场已破位”副作用）。 |
| `M3b_trail_15` | M3b 月内移动止损 | `M3b_trail_12` (-12%), `M3b_trail_20` (-20%) | `as_of >= entry_day` 在 `[entry_day, as_of]` 逐日重放，高水位 `peak` 以 `[entry_day, as_of]` 首个有效 `open`（缺失则回退首个有效 `close`）初始化并逐日更新 `max(peak, close[d])`，`close[d] / peak - 1 <= -trail_pct` 即当月离场不补回；续持标的在新月 `entry_day` 重置高水位。 |

- **探索组合（2 组，不参与主门禁刷榜）**：
  - `C1_sec2_sharpe126`：单行业 ≤ 2 只 + 风险调整动量 126d；
  - `C2_sec2_ma50_trail15`：单行业 ≤ 2 只 + `close > MA50` 过滤 + 月内 `-15%` 移动回撤止损。

---

## 4. 数据口径、GICS 局限披露、诊断指标与晋级门禁

### 4.1 数据、区间与基线校验
- 回测区间：`START = 2015-01-02`、`OOS_START = 2023-01-03`、`END = 2026-10-28`（与 `#47`/`#160` 完全一致；注：第 1 节所述 `2026-11-02 ~ 12-24` 模拟盘震荡期位于本次离线回测区间之后）。
- 离线复用本地 `data/parquet`（逐只 `validate_bars(..., max_move=0.6)`）、`sp500_history.csv`、`earnings.csv` + `earnings_sp500.csv` 及 `sp500_gics.csv`。
- 强制双基线校验：`CTRL_base` 须复现 `#47`（CAGR ≤ `0.002`、MDD ≤ `0.002`、Sharpe ≤ `0.02`）；同步核验 `CTRL_mom_only` 与 `#47` 单独动量仓一致。

### 4.2 GICS 静态快照前视偏差与覆盖率披露（审计修订 W3）
- `sp500_gics.csv` 为 2026 年当前静态成分快照，历史回测存在两类已知偏差：
  1. **GICS 历史重分类前视**：2016-09 房地产独立、2018-09 通信服务独立（`GOOGL/META/NFLX/DIS` 等迁出 IT/可选消费）、2023-03 支付与数据处理迁出 IT；
  2. **旧成分股非随机缺失**：未覆盖标的均为历史移出/退市标的，按 `UNKNOWN:<symbol>` 处理免受行业碰撞且不计入同行业聚集。
- 报告中将按区间（`2015–2022` vs `2023–2026`）披露实际入选标的的 GICS 映射覆盖率。

### 4.3 动量仓专属诊断指标与晋级建议门禁
- **诊断指标**：最大单行业持股数均值、单行业 ≥ 3 只（≥75%）月份占比、已映射 GICS 占比、月均实际入选只数、月内止损触发率（按 `(rebalance_day, symbol)` 去重计 `离场股-月 / 总股-月`）、M3a 首日触发占比、FIFO 笔数/胜率/盈亏比、关键年份逐年收益（2018、2020、2022、2024、2025、2026）。
- **4 项晋级建议门禁（沿用 `#160` 标准）**：
  1. **G1**：通过 `#47` 全部 5 项 `combo_checks`（含双侧相邻设置 MDD ≥ `-30%` 且 Sharpe ≥ `1.0`）；
  2. **G2**：样本内与历史伪样本外双区间夏普与卡玛均不劣于 `CTRL_base`，且全区间夏普较 `CTRL_base` 实质提升 ≥ `+0.03`；
  3. **G3**：全区间最大回撤不劣于 `CTRL_base - 2.0%`；
  4. **G4**：年化单边换手绝对增量 ≤ `+1.5`（`turnover <= b0_turnover + 1.5`）。
