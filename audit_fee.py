#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""手续费层故障注入审计（rootcause-guard：验证器必须可证伪）。

六组判据：
  1. 费率=0 逐点复现原引擎（spread_timing_core / roll_core）
  2. 费率加倍 → 单笔费用与总费用精确加倍
  3. 换手多的方案费用更高（base 89次 vs quarter 29次）
  4. 首日建仓费真实体现：扣费净值首点 < 100
  5. 无未来函数：截断到 T 日，与全序列前 T 日费用逐点一致
  6. 拖累方向：扣费收益 < 无费收益，且高换手拖累更大
"""
import sys
sys.path.insert(0, ".")

import fee_core as fc
import spread_timing_core as stc
import roll_core as rc

PASS = []
FAIL = []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print("%s %s  %s" % ("[PASS]" if ok else "[FAIL]", name, detail))


def main():
    s = fc.compute(force=True)
    if not s:
        print("[FAIL] compute failed")
        return 1
    base = stc._series()
    fut, spot, meta, dates, n0, pv = base
    holdings = fc._holdings_all(base)
    key = "spread_w500_h60"

    # 1) 费率=0 逐点复现
    o = stc.compute(force=True)
    gv = s["runs"][key]["gross"]["values"]
    ov = o["runs"][key]["ret"]
    g = s["runs"][key]["gross"]["ret"]
    maxdiff = max(abs(a - b) for a, b in zip(
        gv, o["runs"][key]["values"]))
    check("费率零复现现方案", abs(g - ov) < 1e-9 and maxdiff < 1e-9,
          "ret %.4f vs %.4f 逐点差 %.2e" % (g, ov, maxdiff))
    b_rc = rc.compute(force=True)["runs"]["base"]["ret"]
    check("费率零复现基线", abs(s["runs"]["base"]["gross"]["ret"] - b_rc) < 1e-9,
          "ret %.4f vs %.4f" % (s["runs"]["base"]["gross"]["ret"], b_rc))

    # 2) 费率加倍 → 费用加倍
    r = _run_at(fut, holdings[key], dates, n0, pv, fc.FEE_RATE)
    r2 = _run_at(fut, holdings[key], dates, n0, pv, fc.FEE_RATE * 2)
    ratio = r2["fee_total"] / r["fee_total"] if r["fee_total"] else 0
    check("费率加倍费用加倍", abs(ratio - 2.0) < 1e-9,
          "费用 %.2f → %.2f 倍数 %.6f" % (r["fee_total"], r2["fee_total"], ratio))

    # 3) 换手多费用高
    fb = s["runs"]["base"]["net"]["fee_total"]
    fq = s["runs"]["quarter"]["net"]["fee_total"]
    check("高换手费用更高", fb > fq,
          "base %d次 %.0f元 vs quarter %d次 %.0f元" %
          (s["runs"]["base"]["net"]["n_rolls"], fb,
           s["runs"]["quarter"]["net"]["n_rolls"], fq))

    # 4) 首日建仓费体现
    nv = s["runs"][key]["net"]["values"]
    check("首日建仓费压低净值", nv[0] < 100.0,
          "首点 %.5f（应<100）" % nv[0])

    # 5) 无未来函数：截断到 T 日费用与全序列前 T 日一致
    cut = 1200
    ev_full, cum_full = fc._fee_events(fut, holdings[key], dates[:cut], fc.FEE_RATE)
    ev_all, cum_all = fc._fee_events(fut, holdings[key], dates, fc.FEE_RATE)
    same = all(abs(a - b) < 1e-9 for a, b in zip(cum_full, cum_all[:cut]))
    check("无未来函数截断一致", same,
          "截断%d点 费用末值 %.2f vs %.2f" % (cut, cum_full[-1], cum_all[cut - 1]))

    # 6) 拖累方向 + 高换手拖累更大
    ok_dir = all(x["gross"]["ret"] > x["net"]["ret"] for x in s["runs"].values())
    drag_b = s["runs"]["base"]["drag_pp"]
    drag_q = s["runs"]["quarter"]["drag_pp"]
    check("扣费必降收益", ok_dir, "全部%d方案" % len(s["runs"]))
    check("高换手拖累更大", drag_b > drag_q,
          "base %.3fpp vs quarter %.3fpp" % (drag_b, drag_q))

    print("\n合计 PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


def _run_at(fut, holdings, dates, n0, pv, rate):
    daily, rolls, ic_cum = rc._backtest(fut, holdings, dates)
    events, cum = fc._fee_events(fut, holdings, dates, rate)
    return {"fee_total": cum[-1] if cum else 0.0, "n_rolls": len(rolls)}


if __name__ == "__main__":
    raise SystemExit(main())
