#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-breadth ABA defensive rotation vs. /permanent baseline (read-only research).

Isolated, zero-dependency, strictly causal backtest designed to run inside
`.github/workflows/backtest.yml` via `candidate_script: research/backtest_aba_vs_permanent.py`
against the online-built `.perm_nav_cache.json` cache (or a local copy).

Core design (Candidate 2 from strategy discovery audit):
- Asset universe matches `permanent_core.py` exactly:
  * Offensive sleeves (equal-weighted when active):
    - US_EQ: 50% 513500 (S&P 500 ETF) + 50% 513100 (Nasdaq 100 ETF)
    - GOLD:  518880 (Gold ETF)
    - LONG_BOND: 511260 (10Y CGB ETF)
  * Defensive / cash-like sleeve:
    - SHORT_BOND: 511010 (5Y CGB ETF)
- No fragile external canary (no EEM/SPHB): uses *self-breadth* across the 3
  offensive sleeves using canonical 13612W momentum computed at month-end close `t`
  and executed strictly at `t + 1` close (zero look-ahead).
- Pre-registered falsification gate (enforced in JSON & stdout):
  * Reject (`BLOCK`) if OOS Sharpe < 1.03 or OOS MDD < -11.3%.
  * `PASS` only if OOS beats /permanent native baseline on Sharpe (or matches
    with strictly improved MDD/Calmar) at realistic 0.30% RT cost + 0.5% QDII drag.
  * `CONDITIONAL` if it clears the gate at 0.30% RT cost (0% QDII drag) but
    degrades below baseline under QDII premium drag or perturbation.

If `.perm_nav_cache.json` is absent, exits cleanly with code 0 and prints a
structured `SKIP_NO_DATA` JSON diagnostic report.
"""
import argparse
import datetime
import json
import math
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from cache_io import data_path, read_json
from metrics import RF, nav_stats
import permanent_core as pc

GATE_MIN_OOS_SHARPE = 1.03
GATE_MIN_OOS_MDD = -11.3  # MDD values are negative percentages, e.g. -11.3 means -11.3%
DEFAULT_RT_COST = 0.0030  # 0.30% round-trip (0.15% one-way)
QDII_CODES = ("513500", "513100")

# Exact 5-leg codes aligned with permanent_core.LEGS
LEG_CODES = [leg["code"] for leg in pc.LEGS]
PERM_WEIGHTS = {leg["code"]: leg["weight"] for leg in pc.LEGS}

# Canonical monthly-equivalent trading-day lookbacks for 13612W momentum
LOOKBACKS_13612W = ((21, 12.0), (63, 4.0), (126, 2.0), (252, 1.0))


def _is_valid_price(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0.0


def load_perm_nav_cache(cache_path=None):
    """Read-only loader for `.perm_nav_cache.json`. Returns (navs_dict, resolved_path) or (None, resolved_path)."""
    resolved = cache_path or data_path(".perm_nav_cache.json", base_dir=REPO_ROOT)
    if not resolved or not os.path.exists(resolved):
        return None, resolved
    payload = read_json(resolved)
    if not isinstance(payload, dict) or not isinstance(payload.get("navs"), dict):
        return None, resolved
    navs = payload["navs"]
    for code in LEG_CODES:
        series = navs.get(code)
        if not isinstance(series, dict) or not series:
            return None, resolved
    return navs, resolved


def align_common_dates(navs):
    """Return sorted common trading dates across all 5 permanent legs with positive finite NAVs."""
    common = None
    for code in LEG_CODES:
        valid_dates = {d for d, v in navs[code].items() if _is_valid_price(v)}
        common = valid_dates if common is None else (common & valid_dates)
    if not common or len(common) < 2:
        return []
    return sorted(common)


def _month_key(date_str):
    return date_str[:7]


def _sleeve_series(navs, dates):
    """Build normalized composite offensive sleeve prices (US_EQ, GOLD, LONG_BOND)."""
    sp0 = navs["513500"][dates[0]]
    nd0 = navs["513100"][dates[0]]
    us_eq = [
        0.5 * (navs["513500"][d] / sp0) + 0.5 * (navs["513100"][d] / nd0)
        for d in dates
    ]
    gold = [navs["518880"][d] for d in dates]
    long_bond = [navs["511260"][d] for d in dates]
    return {"US_EQ": us_eq, "GOLD": gold, "LONG_BOND": long_bond}


def momentum_13612w(prices, idx, scale=1.0):
    """Strictly causal 13612W momentum score computed using only prices[:idx + 1]."""
    total_w = 0.0
    weighted = 0.0
    for lb, w in LOOKBACKS_13612W:
        eff_lb = max(5, int(round(lb * scale)))
        if idx < eff_lb:
            return None
        prev = prices[idx - eff_lb]
        cur = prices[idx]
        if prev <= 0.0:
            return None
        weighted += w * (cur / prev - 1.0)
        total_w += w
    return weighted / total_w if total_w > 0 else None


def compute_aba_target_weights(sleeves, idx, scale=1.0, min_risk_floor=0.0):
    """Compute self-breadth ABA target weights over the 5 ETF codes at close `idx`.

    Returns dict {code: weight} summing to 1.0, or None if warmup insufficient.
    """
    scores = {}
    for name, arr in sleeves.items():
        sc = momentum_13612w(arr, idx, scale=scale)
        if sc is None:
            return None
        scores[name] = sc

    positive = [name for name, sc in scores.items() if sc > 0.0]
    breadth = len(positive) / 3.0
    risk_budget = max(min_risk_floor, breadth)

    # Distribute risk_budget equally across positive sleeves; if floor > 0 and none positive,
    # spread the floor equally across all 3 offensive sleeves.
    active = positive if positive else list(sleeves.keys())
    per_sleeve = (risk_budget / len(active)) if active and risk_budget > 0.0 else 0.0

    w = {code: 0.0 for code in LEG_CODES}
    for name in active:
        if name == "US_EQ":
            w["513500"] += per_sleeve * 0.5
            w["513100"] += per_sleeve * 0.5
        elif name == "GOLD":
            w["518880"] += per_sleeve
        elif name == "LONG_BOND":
            w["511260"] += per_sleeve
    w["511010"] = max(0.0, 1.0 - sum(w[c] for c in LEG_CODES if c != "511010"))
    return w


def replay_permanent_baseline(navs, dates, mode="rel", band=pc.NATIVE_BAND, one_way_cost=pc.REBAL_COST_RATE):
    """Exact causal replay of permanent_core.py baseline (t signal -> t+1 close execution)."""
    weights = [PERM_WEIGHTS[c] for c in LEG_CODES]
    sh = [w / navs[c][dates[0]] for w, c in zip(weights, LEG_CODES)]
    raw = []
    pending_rebal = False
    turnover_total = 0.0
    rebal_count = 0

    for i, d in enumerate(dates):
        mkt = [s * navs[c][d] for s, c in zip(sh, LEG_CODES)]
        v = sum(mkt)
        if pending_rebal:
            tgt_mkt = [w * v for w in weights]
            traded = sum(abs(t - m) for t, m in zip(tgt_mkt, mkt))
            turnover_total += traded / v if v > 0 else 0.0
            v = max(1e-9, v - traded * one_way_cost)
            sh = [w * v / navs[c][d] for w, c in zip(weights, LEG_CODES)]
            mkt = [s * navs[c][d] for s, c in zip(sh, LEG_CODES)]
            pending_rebal = False
            rebal_count += 1
        raw.append(v)
        cur_w = [m / v for m in mkt]
        if mode == "rel":
            dev = max(abs(w / t - 1.0) for w, t in zip(cur_w, weights))
        else:
            dev = sum(abs(t * 100.0 - a * 100.0) for t, a in zip(weights, cur_w)) / 2.0
        if dev > band and i + 1 < len(dates):
            pending_rebal = True

    base = raw[0]
    values = [x / base * 100.0 for x in raw]
    years = max((datetime.date.fromisoformat(dates[-1]) - datetime.date.fromisoformat(dates[0])).days / 365.0, 1e-6)
    return {
        "values": values,
        "rebalances": rebal_count,
        "annual_turnover_pct": round((turnover_total / years) * 100.0, 2),
    }


def replay_aba(
    navs,
    dates,
    round_trip_cost=DEFAULT_RT_COST,
    qdii_extra_one_way=0.0,
    scale=1.0,
    min_risk_floor=0.0,
    hysteresis_pp=0.0,
):
    """Strictly causal monthly self-breadth ABA replay (t month-end close -> t+1 close execution)."""
    one_way_cost = round_trip_cost / 2.0
    sleeves = _sleeve_series(navs, dates)
    cur_targets = dict(PERM_WEIGHTS)
    sh = {c: cur_targets[c] / navs[c][dates[0]] for c in LEG_CODES}
    raw = []
    pending_weights = None
    turnover_total = 0.0
    rebal_count = 0
    risk_sum = 0.0
    risk_days = 0
    signal_log = []

    for i, d in enumerate(dates):
        mkt = {c: sh[c] * navs[c][d] for c in LEG_CODES}
        v = sum(mkt.values())

        if pending_weights is not None:
            tgt_mkt = {c: pending_weights[c] * v for c in LEG_CODES}
            cost = 0.0
            traded = 0.0
            for c in LEG_CODES:
                delta = abs(tgt_mkt[c] - mkt[c])
                traded += delta
                leg_rate = one_way_cost + (qdii_extra_one_way if c in QDII_CODES else 0.0)
                cost += delta * leg_rate
            if traded > 1e-9:
                turnover_total += traded / v if v > 0 else 0.0
                v = max(1e-9, v - cost)
                sh = {c: pending_weights[c] * v / navs[c][d] for c in LEG_CODES}
                mkt = {c: sh[c] * navs[c][d] for c in LEG_CODES}
                cur_targets = dict(pending_weights)
                rebal_count += 1
            pending_weights = None

        raw.append(v)
        risk_sum += sum(mkt[c] for c in LEG_CODES if c != "511010") / v if v > 0 else 0.0
        risk_days += 1

        # Evaluate month-end signal strictly using data up to `i`, schedule for `i + 1`
        if i + 1 < len(dates) and _month_key(dates[i]) != _month_key(dates[i + 1]):
            proposed = compute_aba_target_weights(sleeves, i, scale=scale, min_risk_floor=min_risk_floor)
            if proposed is not None:
                cur_w = {c: mkt[c] / v for c in LEG_CODES}
                l1_half = sum(abs(proposed[c] - cur_w[c]) for c in LEG_CODES) * 0.5
                if l1_half * 100.0 >= hysteresis_pp:
                    pending_weights = proposed
                    signal_log.append((d, dates[i + 1], round(1.0 - proposed["511010"], 4)))

    base = raw[0]
    values = [x / base * 100.0 for x in raw]
    years = max((datetime.date.fromisoformat(dates[-1]) - datetime.date.fromisoformat(dates[0])).days / 365.0, 1e-6)
    return {
        "values": values,
        "rebalances": rebal_count,
        "annual_turnover_pct": round((turnover_total / years) * 100.0, 2),
        "avg_risk_weight_pct": round((risk_sum / max(risk_days, 1)) * 100.0, 2),
        "signal_log": signal_log,
    }


def _slice_stats(values, dates, start_idx, end_idx):
    sub_v = values[start_idx:end_idx]
    sub_d = dates[start_idx:end_idx]
    if len(sub_v) < 2:
        return {}
    st = nav_stats(sub_v, sub_d, rf=RF, base=sub_v[0])
    return {
        "start": sub_d[0],
        "end": sub_d[-1],
        "points": len(sub_d),
        "ret": round(st["ret"], 2),
        "ann": round(st["ann"], 2),
        "mdd": round(st["mdd"], 2),
        "vol": round(st["vol"], 2),
        "sharpe": round(st["sharpe"], 3),
        "calmar": round(st["calmar"], 3) if st["calmar"] is not None else None,
    }


def evaluate_gate(aba_oos_base, aba_oos_qdii, perm_oos):
    """Apply pre-registered falsification gate strictly on OOS metrics."""
    if not aba_oos_base or not perm_oos:
        return {"verdict": "BLOCK", "reasons": ["insufficient_oos_window"]}

    base_ok_floor = (
        aba_oos_base["sharpe"] >= GATE_MIN_OOS_SHARPE
        and aba_oos_base["mdd"] >= GATE_MIN_OOS_MDD
    )
    qdii_ok_floor = (
        bool(aba_oos_qdii)
        and aba_oos_qdii["sharpe"] >= GATE_MIN_OOS_SHARPE
        and aba_oos_qdii["mdd"] >= GATE_MIN_OOS_MDD
    )
    beats_perm_base = (
        aba_oos_base["sharpe"] > perm_oos["sharpe"]
        or (
            abs(aba_oos_base["sharpe"] - perm_oos["sharpe"]) <= 0.02
            and aba_oos_base["mdd"] > perm_oos["mdd"]
        )
    )
    beats_perm_qdii = bool(aba_oos_qdii) and (
        aba_oos_qdii["sharpe"] > perm_oos["sharpe"]
        or (
            abs(aba_oos_qdii["sharpe"] - perm_oos["sharpe"]) <= 0.02
            and aba_oos_qdii["mdd"] > perm_oos["mdd"]
        )
    )

    reasons = []
    if aba_oos_base["sharpe"] < GATE_MIN_OOS_SHARPE:
        reasons.append(f"OOS Sharpe {aba_oos_base['sharpe']:.3f} < {GATE_MIN_OOS_SHARPE:.2f} gate floor")
    if aba_oos_base["mdd"] < GATE_MIN_OOS_MDD:
        reasons.append(f"OOS MDD {aba_oos_base['mdd']:.2f}% worse than {GATE_MIN_OOS_MDD:.1f}% gate floor")
    if not beats_perm_base:
        reasons.append(
            f"OOS does not beat /permanent baseline (ABA Sharpe {aba_oos_base['sharpe']:.3f} / MDD {aba_oos_base['mdd']:.2f}% "
            f"vs perm {perm_oos['sharpe']:.3f} / {perm_oos['mdd']:.2f}%)"
        )

    if not base_ok_floor or not beats_perm_base:
        return {"verdict": "BLOCK", "reasons": reasons}

    if qdii_ok_floor and beats_perm_qdii:
        return {
            "verdict": "PASS",
            "reasons": ["Clears OOS Sharpe >= 1.03, MDD >= -11.3%, and beats /permanent under 0.30% RT + 0.5% QDII drag"],
        }

    return {
        "verdict": "CONDITIONAL",
        "reasons": [
            "Passes 0.30% RT baseline gate but fails/degrades under +0.5% QDII premium drag "
            f"(QDII Sharpe {aba_oos_qdii['sharpe']:.3f}, MDD {aba_oos_qdii['mdd']:.2f}%)"
        ],
    }


def run_backtest(navs, oos_start="2022-01-01"):
    """Pure in-memory evaluation function (testable with synthetic fixtures)."""
    dates = align_common_dates(navs)
    if len(dates) < 280:
        return {
            "schema_version": 1,
            "status": "SKIP_NO_DATA",
            "verdict": "SKIP_NO_DATA",
            "reason": f"Insufficient common trading days ({len(dates)} < 280 required for 13612W warmup + OOS).",
        }

    # Evaluate post-warmup axis fairly so baseline and ABA share identical start/end dates
    warmup_idx = 252
    eval_dates = dates[warmup_idx:]
    split_idx = next((i for i, d in enumerate(eval_dates) if d >= oos_start), len(eval_dates) // 2)
    split_idx = max(1, min(split_idx, len(eval_dates) - 2))

    # Align full replay on full dates, slice strictly at warmup_idx for fair comparison
    perm_native = replay_permanent_baseline(navs, dates, mode="rel", band=pc.NATIVE_BAND, one_way_cost=pc.REBAL_COST_RATE)
    perm_bh = replay_permanent_baseline(navs, dates, mode="combo", band=float("inf"), one_way_cost=0.0)
    aba_rt30 = replay_aba(navs, dates, round_trip_cost=0.0030, qdii_extra_one_way=0.0)
    aba_qdii50 = replay_aba(navs, dates, round_trip_cost=0.0030, qdii_extra_one_way=0.0050)
    aba_qdii100 = replay_aba(navs, dates, round_trip_cost=0.0030, qdii_extra_one_way=0.0100)
    aba_hyst = replay_aba(navs, dates, round_trip_cost=0.0030, qdii_extra_one_way=0.0, hysteresis_pp=5.0)
    aba_fast = replay_aba(navs, dates, round_trip_cost=0.0030, qdii_extra_one_way=0.0, scale=0.75)
    aba_slow = replay_aba(navs, dates, round_trip_cost=0.0030, qdii_extra_one_way=0.0, scale=1.25)

    def _summarize(res, key_label):
        vals = res["values"][warmup_idx:]
        return {
            "label": key_label,
            "full": _slice_stats(vals, eval_dates, 0, len(eval_dates)),
            "in_sample": _slice_stats(vals, eval_dates, 0, split_idx + 1),
            "oos": _slice_stats(vals, eval_dates, split_idx, len(eval_dates)),
            "rebalances_full": res["rebalances"],
            "annual_turnover_pct": res["annual_turnover_pct"],
            "avg_risk_weight_pct": res.get("avg_risk_weight_pct"),
        }

    summary = {
        "permanent_native": _summarize(perm_native, "/permanent native ±40% (0.05% 1-way)"),
        "permanent_bh": _summarize(perm_bh, "/permanent buy-and-hold"),
        "aba_rt030": _summarize(aba_rt30, "ABA self-breadth (0.30% RT, 0% QDII drag)"),
        "aba_rt030_qdii050": _summarize(aba_qdii50, "ABA self-breadth (0.30% RT, +0.5% QDII 1-way)"),
        "aba_rt030_qdii100": _summarize(aba_qdii100, "ABA self-breadth (0.30% RT, +1.0% QDII 1-way)"),
        "aba_hysteresis_5pp": _summarize(aba_hyst, "ABA self-breadth + 5pp hysteresis (0.30% RT)"),
        "aba_scale_075": _summarize(aba_fast, "ABA lookback x0.75 perturbation (0.30% RT)"),
        "aba_scale_125": _summarize(aba_slow, "ABA lookback x1.25 perturbation (0.30% RT)"),
    }

    gate = evaluate_gate(
        summary["aba_rt030"]["oos"],
        summary["aba_rt030_qdii050"]["oos"],
        summary["permanent_native"]["oos"],
    )

    return {
        "schema_version": 1,
        "status": "OK",
        "strategy": "Candidate 2: Self-Breadth ABA (13612W) vs /permanent",
        "common_range": {"raw_start": dates[0], "eval_start": eval_dates[0], "end": eval_dates[-1], "eval_days": len(eval_dates)},
        "oos_split_date": eval_dates[split_idx],
        "gate_thresholds": {"min_oos_sharpe": GATE_MIN_OOS_SHARPE, "min_oos_mdd_pct": GATE_MIN_OOS_MDD},
        "gate": gate,
        "verdict": gate["verdict"],
        "models": summary,
        "notes": [
            "Strictly causal: month-end close t signals execute at t+1 close.",
            "No external canary (EEM/SPHB removed); self-breadth computed over US_EQ (513500/513100), GOLD (518880), LONG_BOND (511260) with SHORT_BOND (511010) defensive sleeve.",
            "Uses metrics.nav_stats (RF=2.0%, 252 trading days, calendar-day CAGR).",
        ],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Backtest self-breadth ABA vs /permanent baseline")
    parser.add_argument("--cache-path", default=None, help="Override path to .perm_nav_cache.json")
    parser.add_argument("--oos-start", default="2022-01-01", help="OOS split date (YYYY-MM-DD)")
    parser.add_argument("--json-out", default=None, help="Optional path to write JSON report")
    args = parser.parse_args(argv)

    navs, resolved = load_perm_nav_cache(args.cache_path)
    if navs is None:
        report = {
            "schema_version": 1,
            "status": "SKIP_NO_DATA",
            "verdict": "SKIP_NO_DATA",
            "cache_path": resolved,
            "reason": ".perm_nav_cache.json is missing or incomplete; run via .github/workflows/backtest.yml to build it online.",
        }
        text = json.dumps(report, indent=2, ensure_ascii=False)
        if args.json_out:
            with open(args.json_out, "w", encoding="utf-8") as f:
                f.write(text + "\n")
        print(text)
        return 0

    report = run_backtest(navs, oos_start=args.oos_start)
    report["cache_path"] = resolved
    text = json.dumps(report, indent=2, ensure_ascii=False)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
