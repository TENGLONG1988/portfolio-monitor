#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实盘账户持仓与模型信号对账脚本（含 IC 整数手数与保证金风险度核对）。

读取实盘账户 JSON（模板见 deploy/broker_positions.sample.json），核对：
1. IC 期货目标整数手数：floor(total_equity * target_leverage / (ic_spot * 200)) vs 实盘手数；
2. 期货保证金风险度：margin_used / futures_equity vs 风险上限（默认 70%，L1 警戒 85%）；
3. 永久/股息现货腿权重偏离：实盘市值占比 vs 目标权重（默认容差 3%）。

存在显著偏离或风险度超限时返回退出码 2，方便接入定时巡检与告警。
"""
import argparse
import json
import math
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

IC_MULT = 200.0


def reconcile_account(account, target_leverage, ic_spot, target_weights=None,
                      margin_rate=0.15, max_risk_deg=70.0, weight_tol_pct=3.0):
    """纯函数实盘对账，返回结构化差异报告。"""
    equity = float(account.get("total_equity_rmb") or 0.0)
    if equity <= 0 or ic_spot <= 0:
        raise ValueError("total_equity_rmb 与 ic_spot 必须为正数")

    one_lot_notional = float(ic_spot) * IC_MULT
    target_lots = int(math.floor(equity * float(target_leverage) / one_lot_notional)) if target_leverage > 0 else 0
    actual_lots = int(account.get("ic_lots") or 0)
    lot_diff = actual_lots - target_lots

    fut_equity = float(account.get("futures_equity_rmb") or 0.0)
    est_margin = actual_lots * one_lot_notional * float(margin_rate)
    risk_deg = (est_margin / fut_equity * 100.0) if fut_equity > 0 else (999.0 if actual_lots > 0 else 0.0)

    diffs = []
    if lot_diff != 0:
        diffs.append({
            "type": "IC_LOTS_DRIFT",
            "severity": "P0",
            "detail": f"IC 实际 {actual_lots} 手 vs 目标 {target_lots} 手（差 {lot_diff:+d} 手，单手名义 {one_lot_notional/10000:.1f} 万）",
        })
    if actual_lots > 0 and risk_deg > max_risk_deg:
        diffs.append({
            "type": "MARGIN_RISK_HIGH",
            "severity": "P0",
            "detail": f"期货保证金风险度 {risk_deg:.1f}% 超过上限 {max_risk_deg:.1f}%（期货权益 {fut_equity/10000:.1f} 万）",
        })

    holdings = account.get("holdings_rmb") or {}
    weight_report = []
    for code, tgt_w in sorted((target_weights or {}).items()):
        act_mv = float(holdings.get(code) or 0.0)
        act_w = act_mv / equity * 100.0
        tgt_pct = float(tgt_w) * 100.0
        drift = act_w - tgt_pct
        weight_report.append({
            "code": code,
            "target_pct": round(tgt_pct, 2),
            "actual_pct": round(act_w, 2),
            "drift_pct": round(drift, 2),
        })
        if abs(drift) > weight_tol_pct:
            diffs.append({
                "type": "WEIGHT_DRIFT",
                "severity": "P1",
                "detail": f"{code} 实盘权重 {act_w:.1f}% vs 目标 {tgt_pct:.1f}%（偏离 {drift:+.1f}%）",
            })

    return {
        "ok": len(diffs) == 0,
        "total_equity_rmb": round(equity, 2),
        "ic_spot": round(float(ic_spot), 2),
        "one_lot_wan": round(one_lot_notional / 10000.0, 2),
        "target_leverage": float(target_leverage),
        "target_lots": target_lots,
        "actual_lots": actual_lots,
        "lot_diff": lot_diff,
        "effective_leverage": round((actual_lots * one_lot_notional) / equity, 4),
        "margin_risk_deg_pct": round(risk_deg, 2),
        "weights": weight_report,
        "diffs": diffs,
    }


def main():
    ap = argparse.ArgumentParser(description="实盘账户持仓与模型目标对账")
    ap.add_argument("--account", required=True, help="实盘账户 JSON 路径")
    ap.add_argument("--target-lev", type=float, required=True, help="目标 IC 杠杆倍数（如 0.0 / 1.0 / 2.0）")
    ap.add_argument("--ic-spot", type=float, required=True, help="当前中证 500 点位")
    ap.add_argument("--margin-rate", type=float, default=0.15)
    ap.add_argument("--max-risk-deg", type=float, default=70.0)
    ap.add_argument("--weight-tol", type=float, default=3.0)
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args()

    with open(args.account, encoding="utf-8") as f:
        account = json.load(f)
    res = reconcile_account(
        account,
        target_leverage=args.target_lev,
        ic_spot=args.ic_spot,
        target_weights=account.get("target_weights"),
        margin_rate=args.margin_rate,
        max_risk_deg=args.max_risk_deg,
        weight_tol_pct=args.weight_tol,
    )
    if args.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(
            f"[reconcile] ok={res['ok']} equity={res['total_equity_rmb']/10000:.1f}万 "
            f"IC={res['actual_lots']}/{res['target_lots']}手 (eff_lev={res['effective_leverage']:.2f}x) "
            f"risk_deg={res['margin_risk_deg_pct']:.1f}%"
        )
        for d in res["diffs"]:
            print(f"  [{d['severity']}] {d['type']}: {d['detail']}")
    return 0 if res["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
