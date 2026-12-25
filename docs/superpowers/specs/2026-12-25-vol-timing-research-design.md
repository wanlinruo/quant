# Issue #160 研究方案设计：`combo` 波动率择时优化（非对称门控与连续波动率缩放）

- 对应 Issue：#160（Phase 6 研究，不修改线上 `combo` 参数与生产代码）
- 日期：2026-12-25（已根据独立方案审计结论修订）
- 关联基线：`docs/research/2026-10-30-combo.md`（#47）、`src/quant/strategies/combo.py`

---

## 1. 问题定义与研究目标

2026-11-02 ~ 2026-12-24 模拟盘复盘暴露了现行 `combo` 波动率择时（`QQQ` 20 日对称年化波动率 `> 30%` 时 `factor = 0.5`，否则 `1.0`）的三个潜在结构性缺陷：

1. **对称波动误伤**：下跌冲击后的 V 型反弹同样会放大 20 日实现波动率，导致反弹期被锁定在半仓；
2. **20 日等权滞后**：极端冲击日需满 20 个交易日才滚出窗口，解除减仓过慢；
3. **二元悬崖**：阈值边界（如 `30.4% → 29.5%`）一次性触发仓位翻倍调整，增加单日换手与冲击成本。

本研究旨在通过严格的 2015–2026 全区间对照回测，客观检验“非对称门控 / EWMA / 连续波动率目标化 / 迟滞带”能否在**不破坏风控底线（最大回撤、危机年份保护）**的前提下，改善 `combo` 的风险调整收益（夏普、卡玛）与换手质量。

---

## 2. 零生产影响边界与架构接线

- **只新增研究与测试文件，不修改 `src/`、`configs/` 与线上部署**：
  - 设计文档：`docs/superpowers/specs/2026-12-25-vol-timing-research-design.md`
  - 研究脚本：`scripts/research/vol_timing.py`
  - 单元测试：`tests/test_research_vol_timing.py`
  - 研究报告：`docs/research/2026-12-25-vol-timing.md`
- **策略接线方式（审计修订 B1）**：
  - 由于 `Combo.breakdown()` 直接内联计算 `vol` / `factor` 且 `ComboParams.from_mapping()` 拒绝未知键，`VolTimingCombo(Combo)` 通过构造函数接收纯函数化的 `TimingRule` 配置与可选 `min_weight_diff_override`，并覆写 `breakdown(self, ctx)`：复用 `super().breakdown(ctx)` 获取动量仓与 V2 仓的子仓权重，再用新规则在 `ctx.as_of` 及之前数据上计算的 `(vol, factor)` 重新调用 `merge_weights(...)` 返回新 `ComboBreakdown`。
  - 当需要为连续缩放方案测试更小的 `min_weight_diff` 时，`VolTimingCombo` 在实例级别覆写 `min_weight_diff`（`Backtester.__init__` 会自动读取 `strategy.min_weight_diff`）。

---

## 3. 实验矩阵与数学定义

全部实验均基于 `Combo` 默认双子仓（40% 动量选股持有过财报 + 60% 七姐妹 V2），统一使用 `QQQ` 含分红复权收盘价计算择时系数，且严格只使用 `ctx.as_of` 及之前数据（零前视偏差）。数据拉取自然日窗口按规则所需交易日数 `need` 动态换算为 `int((need + 10) * 1.6) + 20`，确保暖机充足；所有规则遇到数据不足、`NaN` 或零波动（`vol <= 1e-12`）时一律回退 `factor = 1.0`。

### 3.1 对照组（2 组，命名无前缀冲突）

| 代号 | 名称 | 规则 |
|---|---|---|
| `CTRL_base` | 现行基线 | `vol_20d > 0.30 → 0.5`，否则 `1.0`（强制校验复现 #47 基线） |
| `CTRL_no_timing` | 无择时对照 | 恒定 `factor = 1.0`（度量择时模块本身的净贡献） |

### 3.2 候选方案（5 个正式族 + 1 个探索项，含双侧相邻稳健性检验，共 19 组）

1. **A1：下行半波动率（Downside Semi-Volatility，3 组）**
   - 定义：取最近 `window=20` 个日收益率 $r_t$，分母固定为总窗口日数 $N=20$，与对称正态分布同量纲的年化下行波动率：
     $$\sigma_{\text{down}} = \sqrt{2 \cdot \frac{1}{N}\sum_{t=1}^{N} \min(r_t, 0)^2 \cdot 252}$$
   - 规则：$\sigma_{\text{down}} > \text{threshold} \implies 0.5$，否则 $1.0$。
   - 配置：`A1_downside_30`（主，30%），相邻：`A1_downside_25`（25%）、`A1_downside_35`（35%）。

2. **A2：波动率 + 趋势联合门控（Asymmetric Trend-Gated Vol，5 组）**
   - 定义：仅当 `vol_20d > threshold` **且** `QQQ close < SMA(QQQ, ma)` 时减仓至 `0.5`，否则 `1.0`（`SMA` 数据不足回退 `1.0`）。
   - 配置：`A2_trend_ma20`（主，MA20 / 30%）、`A2_trend_ma50`（MA50 / 30%），相邻：`A2_trend_ma20_t25`、`A2_trend_ma20_t35`、`A2_trend_ma50_t25`。

3. **A3：EWMA 波动率（指数加权，降低等权滞后，3 组）**
   - 定义：截取截至 `as_of` 的最近 `warmup = max(120, span * 6)` 个交易日收益率（不足 `span` 条返回 `None → 1.0`），按零均值 RiskMetrics 口径 `(rets ** 2).ewm(span=span, adjust=False).mean().iloc[-1]` 开方并年化（$\times \sqrt{252}$）；大于 `0.30` 时 `0.5`，否则 `1.0`。
   - 配置：`A3_ewma_10`（`span=10`）、`A3_ewma_15`（主，`span=15`）、`A3_ewma_20`（相邻，`span=20`）。

4. **B1：连续波动率目标化（Continuous Vol Targeting，5 组，含 `min_weight_diff` 死区对照）**
   - 定义：`factor = clip(target_vol / vol_20d, 0.5, 1.0)`（`vol_20d <= 1e-12` 时回退 `1.0`）。
   - **死区审计修订（B2）**：由于 `Combo.min_weight_diff = 0.04` 会导致动量仓单标的（9.8% 有效权重）在 `factor ∈ (0.592, 1.0]` 区间完全不减仓、扭曲 40/60 子仓配比，因此同时测试：
     - 默认死区 `min_weight_diff=0.04`：`B1_cont_20_d04`、`B1_cont_25_d04`、`B1_cont_30_d04`；
     - 放开死区 `min_weight_diff=0.02`（对齐 `configs/base.yaml` 默认值）：`B1_cont_20_d02`、`B1_cont_25_d02`（真实检验连续缩放的净收益与换手代价；注：实验发现更小死区 `0.015` 会在个股隔夜大幅跳空如 `2025-02-04 PLTR` 时触发 `Backtester._submit` 同日重复 `client_order_id` 缺陷，已单列留待独立修复）。

5. **B2：迟滞带（Hysteresis Band，纯函数确定性重放，2 组）**
   - 定义：拉取截至 `as_of` 至少 `replay_days + vol_window + 1 = 271` 个交易日收盘价，逐日计算 `ddof=1` 的 `vol_20d`，在最近 `250` 个交易日上从初始状态 `1.0` 确定性重放：状态 `1.0` 时 `vol_20d > high → 0.5`；状态 `0.5` 时 `vol_20d < low → 1.0`。
   - 配置：`B2_hyst_30_26`（`30% / 26%`）、`B2_hyst_30_24`（`30% / 24%`）。

6. **C1（探索组，1 组）**：下行连续波动率目标化 `C1_downside_cont_25`（`clip(0.25 / downside_vol, 0.5, 1.0)`，`min_weight_diff=0.02`），明确标注为探索项。

---

## 4. 数据口径、区间切分与评估门禁

### 4.1 离线数据过滤与基线复现校验（审计修订 B3）
- 读取本地 `data/parquet` 全部已缓存标的并统一截断至 `end = 2026-10-28`，对每只标的显式运行 `validate_bars(symbol, df, cal, first, end, max_move=0.6)`，剔除未通过校验的标的（完整复刻 `#47` 口径）。
- 脚本执行强制基线校验：`CTRL_base` 必须复现 `#47` 基线（CAGR 误差 ≤ 0.2pct、MDD 误差 ≤ 0.2pct、Sharpe 误差 ≤ 0.02），否则中止并报错。

### 4.2 区间切分与模拟盘震荡期定性对照（审计修订 B4）
- **全区间**：`2015-01-02 ~ 2026-10-28`
- **样本内（调参区）**：`2015-01-02 ~ 2022-12-30`
- **历史伪样本外（OOS）**：`2023-01-03 ~ 2026-10-28`（注：与 `#47` 一致，该区间历史上已看过，叠加多组对照检验，仅作为历史稳健性参考，不替代未来真样本外）
- **补充定性对照（`2026-11-02 ~ 2026-12-24`，不参与优选打分）**：通过独立参数 `--paper-qqq PATH` 读取含暖机期（`>= 271` 交易日）的 `QQQ` 历史收盘价（不修改 `data/parquet`），对比各规则在真实模拟盘震荡期的减仓天数、解除半仓日期与切换次数。

### 4.3 诊断指标与晋级建议门禁（审计修订 W3/W4/W5/W6）
- **绩效指标**：累计收益、年化 CAGR、最大回撤 MDD、夏普 Sharpe、卡玛 Calmar、年化波动、年化单边换手 Turnover、交易笔数/胜率/盈亏比。
- **择时诊断指标**：减仓天数占比（`factor < 1.0`）、累计系数变动 $\sum |\Delta \text{factor}_t|$、大幅切换次数（`|\Delta \text{factor}| >= 0.05`）、实际平均总仓位（`weights.sum(axis=1)`，用于量化 `min_weight_diff` 死区吞噬效应）、危机子阶段（`2020-02-19 ~ 2020-06-30` 疫情熔断+V反）及关键年份（2018、2020、2022、2025、2026）逐年收益。
- **晋级建议门禁（严格防过拟合）**：候选方案须**同时满足**以下 4 项，才有资格建议进入后续模拟盘影子跟踪/立项评审；否则如实建议维持现行规则：
  1. 通过 `#47` 全部 5 项 `combo_checks`（含相邻设置 MDD ≥ `-30%` 且 Sharpe ≥ `1.0`）；
  2. **样本内与样本外双区间**的夏普与卡玛均不劣于 `CTRL_base`，且全区间夏普较 `CTRL_base` 实质提升 ≥ `+0.03`；
  3. 全区间最大回撤不劣于 `CTRL_base - 2.0%`；
  4. 年化单边换手绝对增量 ≤ `+1.5`（即 `turnover <= b0_turnover + 1.5`）。
