"""Issue #175 动量仓降摩擦研究脚本的单元测试。"""

from __future__ import annotations

import importlib.util
import math
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from quant.strategies.momentum_select import MomentumParams, rank_momentum

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "research" / "momentum_buffer.py"


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("momentum_buffer_research", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


MB = _load_module()


def test_default_rule_matches_production_rank_momentum() -> None:
    """默认 BufferRule() 必须与生产 rank_momentum 排序完全一致。"""
    rng = np.random.default_rng(7)
    idx = pd.bdate_range("2023-01-02", periods=300)
    syms = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]
    close = pd.DataFrame(
        {s: 50.0 * np.cumprod(1.0 + rng.normal(0.001, 0.015, len(idx))) for s in syms},
        index=idx,
    )
    volume = pd.DataFrame(
        {s: np.linspace(1_000_000.0, 2_000_000.0, len(idx)) for s in syms},
        index=idx,
    )
    mp = MomentumParams()
    prod = rank_momentum(close, volume, syms, mp)
    cust = MB.rank_momentum_buffer(close, volume, syms, mp, MB.BufferRule())
    assert cust == prod


def test_clenow_scores_penalizes_noisy_jump_versus_smooth_trend() -> None:
    """相同起终点涨幅下，平滑指数上涨标的的 Clenow 得分必须显著高于单日跳空锯齿标的。"""
    n = 126
    idx = pd.bdate_range("2024-01-02", periods=n)
    smooth = 100.0 * np.exp(np.linspace(0.0, math.log(1.5), n))
    # 末期单日财报跳空：前 120 天横盘 100，最后 6 天跳涨到 150（原始 126d 涨幅与 SMOOTH 完全相同）
    jumpy = np.concatenate([np.full(n - 6, 100.0), np.full(6, 150.0)])
    flat = np.full(n, 100.0)
    close = pd.DataFrame({"SMOOTH": smooth, "JUMPY": jumpy, "FLAT": flat}, index=idx)
    sc = MB.clenow_scores(close, n)
    # 平滑指数上涨 R^2 = 1.0，年化斜率应精确等于 (1.5)^(252/125) - 1
    expected_smooth = math.exp(252.0 * math.log(1.5) / (n - 1)) - 1.0
    assert float(sc["SMOOTH"]) == pytest.approx(expected_smooth, rel=1e-6)
    assert float(sc["SMOOTH"]) > float(sc["JUMPY"]) * 1.5
    assert float(sc["FLAT"]) == pytest.approx(0.0, abs=1e-12)


def test_apply_rank_buffer_keeps_top_k_and_evicts_outside_k() -> None:
    """Rank Buffer 保留仍在前 K 名内的旧持仓，剔除跌出前 K 或不在合格榜内的旧持仓。"""
    ranking = ["S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8", "S9", "S10", "S11"]
    # 旧持仓：S6 在前 10（保留）、S11 跌出前 10（剔除）、OLD 不在合格榜（如破 MA120，剔除）
    prev = ["S6", "S11", "OLD", "S2"]
    picks = MB.apply_rank_buffer(ranking, prev, top_n=4, buffer_rank=10)
    # S2(排2) 与 S6(排6) 保留，空出 2 槽由未持有的 S1、S3 补入
    assert picks == ["S2", "S6", "S1", "S3"]

    # buffer_rank=None 时退化为硬换前 4
    hard = MB.apply_rank_buffer(ranking, prev, top_n=4, buffer_rank=None)
    assert hard == ["S1", "S2", "S3", "S4"]
