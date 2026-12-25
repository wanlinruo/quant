# Issue #164 研究方案设计：波段 V2 仓 ATR 波动率自适应止损与高波动市防洗盘

- 对应 Issue：#164（Phase 6 研究，不修改线上 `combo` 参数与生产代码）
- 日期：2026-12-25（已根据独立方案审计结论修订）
- 关联基线：`docs/research/2026-10-30-combo.md`（#47）、`src/quant/strategies/swing_pullback.py`、`src/quant/strategies/combo.py`

---

## 1. 问题定义与研究目标

2026-11-02 ~ 2026-12-24 模拟盘复盘显示，波段 V2 仓（占 `combo` 60% 目标权重）的 120 日趋势过滤表现优异（完全躲过 `NVDA -29.7%`、`MU -8.8%`、`TSLA -2.6%`），但在高波动市出现明显固定阈值洗盘：

1. **固定 7% 止损未随波动率自适应**：`META` 同期年化波动率达 `44.7%`（日均标准差约 `2.8%`），`7%` 止损仅约 `2.5` 个日标准差，于 `11-20` 绝对低点 `$579` 被止损后大涨 `+27.6%`；
2. **`support_break = 3%` 潜在截断效应**：`swing_pullback.py` 中除 `stop_pct=7%` 外，还有 `close < SMA(20) * (1 - 3%)` 跌破支撑线离场规则——若仅放宽硬止损而不联动支撑破位阈值，高波股仍可能提前被 `support_break` 震出；
3. **止损后快速回补与获利离场均线敏感度**：`AAPL` 出现 `12-14` 止损后 `12-22` 略高价回补；需同步检验 `exit_ma=10` 假跌破频率与止损后冷却期效果。

---

## 2. 零生产影响边界与架构接线（审计修订 B1/W3/W4）

- **只新增研究与测试文件，不修改 `src/`、`configs/` 与线上部署**：
  - 设计文档：`docs/superpowers/specs/2026-12-25-swing-atr-research-design.md`
  - 研究脚本：`scripts/research/swing_atr.py`
  - 单元测试：`tests/test_research_swing_atr.py`
  - 研究报告：`docs/research/2026-12-25-swing-atr.md`
- **等价预计算与标的裁剪**：
  - 主进程用全量校验后 `bars`（598 只）预计算每日 `(momentum, rebalance_day, ranking, universe_size, vol)`（`mom_vol_cache`），并仅向 `Backtester` 传入 `所有基线动量入选标的 ∪ 9 只固定标的` 构成的 `slim_bars`（约 173 只）。
  - `SwingResearchCombo(Combo)` 覆写 `breakdown(self, ctx)`：
    - 仅当 `p.momentum_weight > 0` 且 `not p.momentum_params()` 时复用 `mom_vol_cache` 的动量权重（若传入非空动量参数则回退实时计算）；
    - `factor` 严格按当前 `ComboParams` 计算：`p.vol_scale if vol is not None and vol > p.vol_threshold else 1.0`；
    - V2 仓数据窗口长度 `need = p.trend_ma + p.replay_days + max(p.vol_window, rule.atr_window) + 10`（默认 `atr_window=20` 时与原 `SwingPullback` 完全相等）；`exit_ma` 单一真相源通过 `combo_params={"swing": {"exit_ma": ...}}` 传入 `SwingParams`；
    - 单元测试强制验证：默认 `SwingRule()` 与 `SwingPullback.target_weights_with_exits` 逐日逐位完全一致。

---

## 3. 实验矩阵与数学定义

### 3.1 ATR(20) 与无前视入场锁定机制（审计修订 B1/W1）
- 真实波幅（使用含分红复权 OHLC，首日无 $C_{t-1}$ 严格保持 NaN，不 `skipna`）：
  $$\text{TR}_t = \max\bigl(H_t - L_t,\; |H_t - C_{t-1}|,\; |L_t - C_{t-1}|\bigr)$$
- `ATR_pct[t] = SMA(TR, 20)[t] / C_t`（`min_periods=20`，`C_t <= 0` 或 NaN 时记 NaN 并回退默认 `stop_pct = 0.07`）。
- **状态传递（杜绝 1 天前视偏差）**：
  - 定义 `_Pending(weight: float, stop_pct: float, support_break: float)`，`_Holding` 同步携带 `stop_pct` 与 `support_break`；
  - 信号日 `t_sig`（索引 `i`）算出 `picks` 后，立即基于 `atr_pct[i]` 锁定 `(stop_dist[s], support_break[s])` 传入定仓逻辑并封装为 `_Pending`；次日 `t_entry` 开盘建仓直接从 `_Pending` 解包写入 `_Holding`；循环结束后用 `{s: p.weight for s, p in pending.items()}` 合并目标权重。

### 3.2 对照组（2 组，不参与 G1–G4 门禁）

| 代号 | 名称 | 规则 |
|---|---|---|
| `CTRL_base` | 现行 `combo` 基线 | V2 默认固定 `7%` 止损 + 动量仓 + 现行择时（强制复现 `#47`：`24.4% / -20.5% / 1.26`） |
| `CTRL_v2_only` | 单独 V2 仓基线 | `mw=0.0, sw=1.0, vol_scale=1.0`（经 `Combo` 路径 `min_weight_diff=0.04`，与 `#47` `scripts/research/combo.py` 一致，核对 `20.4% / -15.5% / 1.30`） |

### 3.3 正式主方案（5 组）与双侧相邻包络（10 组）+ 探索组合（2 组），总计 19 组

| 主方案代号 | 族 | 双侧相邻组（用于 G1 稳健性） | 数学定义与边界条件（审计修订 B2/B3） |
|---|---|---|---|
| `S1_atr_25` | S1 ATR 止损 | `S1_atr_20` (k=2.0), `S1_atr_30` (k=3.0) | 仅将固定 `stop_pct=7%` 替换为信号日锁定的 `clip(k * ATR_pct, 0.06, 0.14)`；保留现行 `support_break=3%` 与 `_size`。 |
| `S2_atr_sb_25` | S2 ATR + 联动支撑破位 | `S2_atr_sb_20` (k=2.0), `S2_atr_sb_30` (k=3.0) | 在 S1 基础上，同步将单笔 `support_break` 锁定为 `clip(0.5 * stop_dist, 0.03, 0.07)`，消除高波股在触发 ATR 止损前被固定 3% 支撑破位截断的效应。 |
| `S3_atr_rb_25` | S3 ATR + 等风险定仓 | `S3_atr_rb_20` (k=2.0), `S3_atr_rb_30` (k=3.0) | 在 S1 基础上，在 `_size` 的 **`room` 缩放之前**将单只上限替换为 `cap = min(p.max_weight, 0.021 / stop_dist[s])`（`0.021 = 0.30 × 0.07`，精确等价于基准单笔最大风险敞口，低波股不降仓、高波股按比例缩仓）。 |
| `S4_exit_ma15` | S4 离场均线敏感性 | `S4_exit_ma5` (MA5), `S4_exit_ma20` (MA20) | 保留现行 `7%` 止损，仅通过 `combo_params={"swing": {"exit_ma": ...}}` 调整已获利离场均线（注：下侧 `MA5` 跨过基准 `MA10`，属非对称更宽下界包络）。 |
| `S5_cool_5` | S5 止损后冷却期 | `S5_cool_3` (3 日), `S5_cool_10` (10 日) | 在 250 日确定性重放内按**交易日序号 `i`** 维护 `cooldown_until[s]`：于 `i_exit` 因硬止损或跌破支撑线离场时记 `cooldown_until[s] = i_exit + cooldown`，`_candidates` 拦截 `i <= cooldown_until.get(s, -1)`（连续 `cooldown` 个交易日禁入，第 `i_exit + cooldown + 1` 日解禁；`cooldown < 250`）。 |

- **探索组合（2 组，明确标注探索项，不参与主门禁刷榜）**：
  - `C1_atr25_sb_rb`：ATR `k=2.5` + 联动支撑破位 + 等风险定仓 `2.1%`；
  - `C2_atr25_ma15_cool5`：ATR `k=2.5` + `exit_ma=15` + 5 日冷却期。

---

## 4. 数据口径、诊断指标与晋级门禁

- **数据与区间**：同 `#47` / `#160` / `#163`（`2015-01-02 ~ 2026-10-28`，样本内 `2015–2022`，历史伪样本外 `2023–2026-10`，598 只校验有效标的）。
- **双基线自动校验**：`CTRL_base`（CAGR `24.4%` ± `0.2pct`、MDD `-20.5%` ± `0.2pct`、Sharpe `1.26` ± `0.02`）与 `CTRL_v2_only`（CAGR `20.4%` ± `0.2pct`、MDD `-15.5%` ± `0.2pct`、Sharpe `1.30` ± `0.02`）。
- **V2 仓专属诊断指标（审计修订 W2/S2）**：
  - 仅在 `simulate_custom` 中 `t == as_of` 当日记录结构化离场类别 `exit_cats`（杜绝 250 日重放重复计数），汇总 V2 信号离场分布：硬止损 / 跌破支撑线 / 跌破获利均线 / 财报与满期；
  - 统计 `t == as_of` 新触发进场时锁定的 `stop_dist` 均值及触及下界 `6%` / 上界 `14%` 比例；
  - 区分展示 **V2 信号离场分布** 与 **组合整体 FIFO 交易统计**（笔数 / 胜率 / 盈亏比 / 平均持有天数），以及关键年份（2018、2020、2022、2024、2025、2026）逐年收益。
- **4 项晋级建议门禁**：
  1. **G1**：通过 `#47` 全部 5 项 `combo_checks`（含双侧相邻设置 MDD ≥ `-30%` 且 Sharpe ≥ `1.0`）；
  2. **G2**：样本内与历史伪样本外双区间夏普与卡玛均不劣于 `CTRL_base`，且全区间夏普较 `CTRL_base` 实质提升 ≥ `+0.03`；
  3. **G3**：全区间最大回撤 `MDD >= CTRL_base.MDD - 0.02`（最大回撤绝对值恶化 ≤ `2.0pct`）；
  4. **G4**：年化单边换手绝对增量 ≤ `+1.5`。
