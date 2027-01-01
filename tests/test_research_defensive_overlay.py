"""Issue #176 跨资产防御层与 Combo V2 收口研究脚本的单元测试。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "research" / "defensive_overlay.py"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("defensive_overlay_research", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


DO = _load_module()


def test_select_defensive_asset_picks_strongest_above_ma120_and_shy() -> None:
    """仅当 GLD/TLT 同时跑赢 SHY 且高于 MA120 时入选，否则回退 SHY 或现金。"""
    n = 140
    idx = pd.bdate_range("2024-01-02", periods=n)
    shy = np.linspace(100.0, 102.0, n)  # +2%
    gld_up = np.linspace(100.0, 120.0, n)  # +20%, > MA120
    tlt_up = np.linspace(100.0, 110.0, n)  # +10%, > MA120
    gld_dn = np.linspace(120.0, 95.0, n)  # 下跌破 MA120
    tlt_dn = np.linspace(115.0, 90.0, n)  # 下跌破 MA120

    df_bull = pd.DataFrame({"GLD": gld_up, "TLT": tlt_up, "SHY": shy}, index=idx)
    assert DO.select_defensive_asset(df_bull, lookback=63, trend_ma=120) == "GLD"

    df_bear = pd.DataFrame({"GLD": gld_dn, "TLT": tlt_dn, "SHY": shy}, index=idx)
    assert DO.select_defensive_asset(df_bear, lookback=63, trend_ma=120, fallback_shy=True) == "SHY"
    assert DO.select_defensive_asset(df_bear, lookback=63, trend_ma=120, fallback_shy=False) is None


def test_merge_defensive_weights_overlay_and_sleeve_respect_bounds() -> None:
    """overlay 仅在闲置现金 >= 阈值时生效；sleeve 按比例缩放权益且总权重严格 <= 1.0。"""
    eq = {"AAPL": 0.30, "NVDA": 0.30}  # 总权益 0.60，闲置 0.40

    # overlay 阈值 0.25：闲置 0.40 >= 0.25 → 补入 GLD=0.40
    r_ov = DO.DefensiveRule(def_mode="overlay", idle_threshold=0.25)
    w_ov = DO.merge_defensive_weights(eq, "GLD", r_ov)
    assert w_ov == pytest.approx({"AAPL": 0.30, "NVDA": 0.30, "GLD": 0.40})
    assert sum(w_ov.values()) <= 1.0 + 1e-9

    # 闲置 0.20 < 0.25 → 不触发防御层
    eq_high = {"AAPL": 0.40, "NVDA": 0.40}
    w_skip = DO.merge_defensive_weights(eq_high, "GLD", r_ov)
    assert w_skip == eq_high

    # sleeve 20%：权益缩放 0.8x（各 0.24），防御仓 0.20
    r_sl = DO.DefensiveRule(def_mode="sleeve", sleeve_weight=0.20)
    w_sl = DO.merge_defensive_weights(eq, "TLT", r_sl)
    assert w_sl == pytest.approx({"AAPL": 0.24, "NVDA": 0.24, "TLT": 0.20})
    assert sum(w_sl.values()) <= 1.0 + 1e-9
