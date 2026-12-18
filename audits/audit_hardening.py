#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0/P1/P2 工程化加固与量化边界回归审计：python3 audits/audit_hardening.py"""
import datetime
import os
import sys
import tempfile

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("PORTFOLIO_ALLOW_SAMPLE_SNAPSHOT", "1")
sys.path.insert(0, PROJ)

import cache_io
import dividend_core as dc
import dividend_data as dd
import dual_pool_core as dpc
import futures_engine as fe
import ops_center
import perm_regime_core as prc
import permanent_core as pc
import regime_switch_core as rsc
import server


def main():
    # 1) P0-1: IV 信号过期 -> iv_degraded=True -> ops_center 显式 warn（禁止静默跳过）
    dates = ["2026-12-01", "2026-12-02", "2026-12-03"]
    stress, degraded = dpc._build_dual_stress_info({"iv_stale": True, "signal_blocked": True}, dates)
    assert stress == set() and degraded is True, "P0-1 dual_pool iv_degraded 断言失败"
    ev_perm, _ = ops_center._eval_permanent(
        {"end": "2026-12-15", "runs": {"rb10": {"last": {"dev": 2.0, "worst_leg": "黄金ETF", "worst_weight": 26.0, "worst_target": 25.0}}}},
        {"iv_stale": True, "signal_blocked": True, "iv_degraded": True, "iv_stale_reason": "MOVE 过期 15 天"},
    )
    assert ev_perm[0]["level"] == "warn", "P0-1 ops_center 未输出 warn"
    print("  [PASS] P0-1 IV_STALE_EXPLICIT_WARN")

    # 2) P0-2: 期货连续缺巴 > 1 天 -> stale_pos_days / max_consec_stale_days + ops_center warn
    dlist = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09"]
    fut = {"IC2603": {"2026-01-05": 5000.0, "2026-01-08": 5050.0, "2026-01-09": 5100.0}}
    spot = {d: 5000.0 for d in dlist}
    meta = {"IC2603": datetime.date(2026, 3, 20)}
    near = {d: "IC2603" for d in dlist}
    far = {d: "IC2603" for d in dlist}
    qmap = {d: ["IC2603"] for d in dlist}
    res_roll = fe.simulate_roll(fut, meta, dlist, near, far, qmap, spot=spot)
    assert res_roll["stale_pos_days"] == 2 and res_roll["max_consec_stale_days"] == 2
    ev_rf, _ = ops_center._eval_roll_futures({
        "end": "2026-12-15",
        "order": ["IC"],
        "lines": {"IC": {
            "latest": {
                "date": "2026-12-15", "holding": "IC2603", "expiry": "2027-03-19", "days_left": 90,
                "tail_consec_stale_days": 2, "max_consec_stale_days": 2,
            },
            "stale_pos_days": 2, "max_consec_stale_days": 2, "tail_consec_stale_days": 2,
        }},
    })
    assert any(x["level"] == "warn" and "缺巴" in x["title"] for x in ev_rf)
    print("  [PASS] P0-2 FUTURES_STALE_BAR_ALERT")

    # 3) P0-3: 洁净环境样本夹具回退
    with tempfile.TemporaryDirectory() as td:
        os.makedirs(os.path.join(td, "tests", "fixtures"), exist_ok=True)
        sample_dst = os.path.join(td, "tests", "fixtures", "snapshot.sample.json")
        with open(sample_dst, "w", encoding="utf-8") as f:
            f.write("{}")
        resolved, is_sample = cache_io.resolve_snapshot_path(td, allow_sample=True)
        assert is_sample is True and resolved == sample_dst
    print("  [PASS] P0-3 SAMPLE_SNAPSHOT_FALLBACK")

    # 4) P1: 整数手数 + 增量腿 open_fee_scale + FQJZ + 幸存者偏差量化
    base_d = datetime.date(2020, 1, 2)
    d_sim = [(base_d + datetime.timedelta(days=i)).isoformat() for i in range(420)]
    spot_sim = {}
    for i, d in enumerate(d_sim):
        if i < 260:
            spot_sim[d] = 7000.0 - i * 4.0
        elif i < 290:
            spot_sim[d] = 5000.0
        elif i < 340:
            spot_sim[d] = 6200.0
        else:
            spot_sim[d] = 5200.0
    perm_sim = {d: 100.0 for d in d_sim}

    calls = []
    def spy_runner(s, e, lev, open_fee_scale=1.0):
        calls.append((s, e, round(lev, 4), round(open_fee_scale, 4)))
        sub = [d for d in d_sim if s <= d <= e]
        return {"nav": [100.0] * len(sub), "max_risk_deg": 20.0, "l1_draws": 0, "min_perm_ratio": 100.0, "liquidated": False}

    sim_int = prc.simulate_perm_regime_v2(
        d_sim, spot_sim, perm_sim,
        min_warmup=250, leg_runner=spy_runner,
        integer_lots=True, account_capital=2_500_000.0, ic_mult=200.0,
    )
    scales = [c[3] for c in calls]
    assert sim_int["integer_lots"] is True and 1.0 in scales and 0.5 in scales and 0.0 in scales

    calls2 = []
    def spy_runner2(s, e, lev, open_fee_scale=1.0):
        calls2.append((s, e, round(lev, 4), round(open_fee_scale, 4)))
        sub = [d for d in d_sim if s <= d <= e]
        return {"nav": [100.0] * len(sub), "max_risk_deg": 20.0, "l1_draws": 0, "min_perm_ratio": 100.0, "liquidated": False}

    sim_div_int = rsc.simulate_dividend_enhance_2x(
        d_sim, spot_sim, perm_sim,
        min_warmup=250, leg_runner=spy_runner2,
        integer_lots=True, account_capital=2_500_000.0, ic_mult=200.0,
    )
    scales2 = [c[3] for c in calls2]
    assert sim_div_int["integer_lots"] is True and 1.0 in scales2 and 0.5 in scales2 and 0.0 in scales2

    fq = pc.build_fqjz_series({
        "2026-01-02": {"ljjz": 2.00, "jzzzl": 0.0},
        "2026-01-03": {"ljjz": 2.02, "jzzzl": 2.0},
        "2026-01-04": {"ljjz": 2.04, "jzzzl": None},
    })
    assert abs(fq["2026-01-03"] - 2.04) < 1e-6 and abs(fq["2026-01-04"] - 2.04 * (2.04 / 2.02)) < 1e-4

    sa = dc.survivorship_audit(dd.load_universe())
    # PR#12：零幸存者偏差。已纳入历史退市股与北交所 920xxx，且无因缺日线被剔除的标的。
    # 证伪：移除 delisted/bse 或制造缺价都会令 has_survivorship_bias 翻 True，断言必红。
    assert sa["candidate_total"] > 0 and sa["has_survivorship_bias"] is False
    assert sa["delisted_included"] > 0 and sa["bse_included"] > 0
    assert sa["excluded_no_price"] == 0
    print("  [PASS] P1 INTEGER_LOTS_INCREMENTAL_FEE_FQJZ_SURVIVORSHIP-ZERO-BIAS")

    # 5) P2: 熔断器 + DATA_DIR + 有界 HTTP 服务
    cb = cache_io._HostCircuitBreaker(fail_threshold=5, cooldown_sec=60.0)
    for _ in range(5):
        cb.record_failure("test.example.com")
    assert not cb.allow("test.example.com") and cb.snapshot()["test.example.com"]["open"] is True
    cb.reset()
    assert cb.allow("test.example.com")

    os.environ["DATA_DIR"] = "/tmp/test_pm_data_dir"
    assert cache_io.data_path("foo.json").startswith("/tmp/test_pm_data_dir")
    os.environ.pop("DATA_DIR", None)
    assert issubclass(server._BoundedHTTPServer, server.HTTPServer)
    print("  [PASS] P2 CIRCUIT_BREAKER_DATA_DIR_BOUNDED_SERVER")
    print("=== P0/P1/P2 HARDENING AUDIT: PASS ===")


if __name__ == "__main__":
    main()
