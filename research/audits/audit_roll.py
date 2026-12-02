#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""滚期策略回测审计：独立复算 + 基线对齐 + 故障注入可证伪。"""
import sys, os, datetime, json
BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import roll_core as rc, ic_core, permanent_core

fails = []
def ck(cond, name, detail=""):
    if not cond:
        fails.append(name + (" | " + detail if detail else ""))

s = rc.compute(force=True)
ck(bool(s), "compute 非 None")
if not s:
    print("FAIL compute"); sys.exit(1)

# G1 基线严格对齐 ic_core（事实源对照）
b = ic_core.compute(force=True)
r0 = s["runs"]["base"]
ck(b and abs(r0["ret"] - b["ret"]) < 0.01, "BASE_RET 对齐 ic_core",
   "%.4f vs %.4f" % (r0["ret"], b["ret"] if b else -1))
ck(b and abs(r0["ic_ret"] - b["ic_pnl_pct"]) < 0.01, "BASE_IC 对齐 ic_core")
ck(b and r0["n_rolls"] == b["n_rolls"], "BASE_ROLLS 对齐 ic_core")
ck(s["start"] == b["start"] and s["end"] == b["end"], "BASE_DATES 对齐 ic_core")

# G2 独立复算：不调用 rc._backtest，从 holdings 原生累加验证 IC 收益
fut, spot = rc._load()
meta = rc._meta(fut)
pv_perm = permanent_core.compute()
pmap = dict(zip(pv_perm["dates"], pv_perm["values"]))
dates = [d for d in pv_perm["dates"] if d in spot and d in set(x for c in fut for x in fut[c])
         and rc._candidates(fut, spot, meta, d, datetime.date.fromisoformat(d))]
sp_ret = (spot[dates[-1]] / spot[dates[0]] - 1) * 100
for key in ["base", "quarter", "deep", "early", "thresh"]:
    r = s["runs"][key]
    h = rc._build_holdings(fut, spot, meta, dates, key)
    # 原生逐日盯市（独立实现）
    cum = 0.0; pos = None; prev = None
    for d in dates:
        code = h.get(d); close = fut.get(code, {}).get(d) if code else None
        if close is None: continue
        if pos is None: pos, prev = code, close
        elif code == pos: cum += (close - prev) * rc.MULT; prev = close
        else: pos, prev = code, close
    ic_pct = cum / s["notional0"] * 100
    ck(abs(ic_pct - r["ic_ret"]) < 0.01, "IC_" + key + " 独立复算",
       "%.4f vs %.4f" % (ic_pct, r["ic_ret"]))
    cap = ic_pct - sp_ret
    ck(abs(cap - (r["ic_ret"] - sp_ret)) < 0.01, "CAP_" + key)

# G3 候选合约只用真实报价、未到期、期限内
for d in [dates[0], dates[len(dates)//2], dates[-1]]:
    dd = datetime.date.fromisoformat(d)
    for x in rc._candidates(fut, spot, meta, d, dd):
        ck(d in fut[x["code"]], "CAND_QUOTE")
        ck(x["exp"] >= dd, "CAND_EXP")
        ck(x["days"] <= rc.MAX_TERM_DAYS, "CAND_TERM")

# G4 季月策略最优性（本次结论的判据）
runs = s["runs"]
ck(runs["quarter"]["ret"] > runs["base"]["ret"], "QUARTER_GT_BASE_RET",
   "%.2f vs %.2f" % (runs["quarter"]["ret"], runs["base"]["ret"]))
ck(runs["quarter"]["mdd"] > runs["base"]["mdd"], "QUARTER_LT_BASE_MDD")
ck(runs["quarter"]["n_rolls"] < runs["base"]["n_rolls"], "QUARTER_LT_BASE_ROLLS")
ck(runs["early"]["ret"] < runs["base"]["ret"], "EARLY_WORSE_THAN_BASE")
ck(runs["thresh"]["ret"] < runs["base"]["ret"], "THRESH_WORSE_THAN_BASE")

# 故障注入：篡改事实源必须变红
orig = rc._candidates
try:
    rc._candidates = lambda *a, **k: []
    bad = rc._build_holdings(fut, spot, meta, dates, "base")
    ck(all(v is None for v in bad.values()), "INJECT_EMPTY_CAND")
finally:
    rc._candidates = orig

# 篡改策略参数：把季月窗口改成近月窗口，季月策略必须退化为基线附近（可证伪）
origlo, orighi = rc.QUARTER_LO, rc.QUARTER_HI
try:
    rc.QUARTER_LO, rc.QUARTER_HI = 1, 45
    rc._CACHE["series"] = None; rc._CACHE["ts"] = 0.0
    bad2 = rc.compute(force=True)
    ck(bad2 and abs(bad2["runs"]["quarter"]["ret"] - bad2["runs"]["base"]["ret"]) < 1.0,
       "INJECT_QUARTER_WINDOW",
       "%.2f vs %.2f" % (bad2["runs"]["quarter"]["ret"], bad2["runs"]["base"]["ret"]))
finally:
    rc.QUARTER_LO, rc.QUARTER_HI = origlo, orighi
    rc._CACHE["series"] = None; rc._CACHE["ts"] = 0.0

print("=== 滚期策略审计 ===")
print("基线对齐: ret %.2f / IC %.2f / rolls %d" % (r0["ret"], r0["ic_ret"], r0["n_rolls"]))
print("最优策略: %s ret %.2f%% ann %.2f%% mdd %.2f%% sharpe %.3f rolls %d" % (
    runs["quarter"]["label"], runs["quarter"]["ret"], runs["quarter"]["ann"],
    runs["quarter"]["mdd"], runs["quarter"]["sharpe"], runs["quarter"]["n_rolls"]))
if fails:
    print("FAILURES (%d):" % len(fails))
    for f in fails: print("  - " + f)
    sys.exit(1)
print("PASS (0 failures), 故障注入全红")
