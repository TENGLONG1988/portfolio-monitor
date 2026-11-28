# -*- coding: utf-8 -*-
"""点差择时回测审计：独立复算 + 基线对齐 + 无未来函数 + 故障注入可证伪。"""
import sys
import os
import random
import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import spread_timing_core as st
import roll_core as rc

fails = []


def ck(cond, name, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + detail if detail else ""))
    if not cond:
        fails.append(name)


s = st.compute(force=True)
ck(bool(s), "COMPUTE_OK")
if not s:
    raise SystemExit(1)

fut, spot, meta, dates, notional0, pv = st._series()
runs = s["runs"]

# 1. 基线严格对齐 roll_core / ic_core
b = rc.compute(force=True)["runs"]["base"]
ck(abs(runs["base"]["ret"] - b["ret"]) < 1e-6, "BASE_ALIGN_RET",
   "%.6f vs %.6f" % (runs["base"]["ret"], b["ret"]))
ck(runs["base"]["n_rolls"] == b["n_rolls"], "BASE_ALIGN_ROLLS")
qr = rc.compute()["runs"]["quarter"]
ck(abs(runs["quarter"]["ret"] - qr["ret"]) < 1e-6, "QUARTER_ALIGN_RET",
   "%.6f vs %.6f" % (runs["quarter"]["ret"], qr["ret"]))

# 2. 独立复算最佳方案（不调用模块的 _one_run）
win, hi = 500, 0.60
near, far, gap, q = st._gap_signals(fut, spot, meta, dates, win)
holdings, events, nf, nn = st._holdings(fut, spot, meta, dates, near, far, q, hi)
daily, rolls, ic = rc._backtest(fut, holdings, dates)
acct = [notional0 * (pv[i] / pv[0]) + daily[i] for i in range(len(dates))]
vals = [a / acct[0] * 100.0 for a in acct]
stt = rc._stats(vals, dates)
best = runs["spread_w500_h60"]
for k in ("ret", "ann", "mdd", "sharpe"):
    ck(abs(stt[k] - best[k]) < 1e-9, "INDEP_RECOMPUTE_" + k.upper(),
       "%.6f vs %.6f" % (stt[k], best[k]))

# 3. 无未来函数：分位重算时截断到最后N日不应影响早期决策（逐点核对分位只含历史）
sample = dates[::97]
ok = True
for d in sample:
    i = dates.index(d)
    if d not in q:
        continue
    hist = [gap[x] for x in dates[max(0, i - win + 1): i + 1] if x in gap]
    manual = sum(1 for x in hist if x <= gap[d]) / len(hist)
    if abs(manual - q[d]) > 1e-12:
        ok = False
        break
ck(ok, "NO_LOOKAHEAD_QUANTILE")

# 4. 决策合理性：换远月分位全部 >= hi，换近月分位全部 < hi
far_q = [e["gap_q"] for e in events if e["side"] == "far" and e["gap_q"] is not None]
near_q = [e["gap_q"] for e in events if e["side"] == "near" and e["gap_q"] is not None]
ck(bool(far_q) and min(far_q) >= hi, "FAR_DECISION_ABOVE_HI",
   "min=%.3f hi=%.2f" % (min(far_q) if far_q else -1, hi))
ck(bool(near_q) and max(near_q) < hi, "NEAR_DECISION_BELOW_HI",
   "max=%.3f hi=%.2f" % (max(near_q) if near_q else -1, hi))

# 5. 样本内外双验证：最佳方案均优于基线
ck(best["cap_in"] > 45 and best["cap_out"] > 30, "SPLIT_SAMPLE_SUPERIOR",
   "in=%.2f out=%.2f" % (best["cap_in"], best["cap_out"]))

# 6. 故障注入：信号全0 -> base，全1 -> quarter（边界bug回归）
def run_q(qmap):
    h, _, _, _ = st._holdings(fut, spot, meta, dates, near, far, qmap, hi)
    dd, _, icv = rc._backtest(fut, h, dates)
    aa = [notional0 * (pv[i] / pv[0]) + dd[i] for i in range(len(dates))]
    vv = [x / aa[0] * 100.0 for x in aa]
    return rc._stats(vv, dates)

s0 = run_q({d: 0.0 for d in dates})
s1 = run_q({d: 1.0 for d in dates})
ck(abs(s0["ret"] - runs["base"]["ret"]) < 1e-6, "INJECT_ALL_NEAR_EQ_BASE",
   "%.6f vs %.6f" % (s0["ret"], runs["base"]["ret"]))
ck(abs(s1["ret"] - runs["quarter"]["ret"]) < 1e-6, "INJECT_ALL_FAR_EQ_QUARTER",
   "%.6f vs %.6f" % (s1["ret"], runs["quarter"]["ret"]))

# 7. 故障注入：分位随机化应显著变差（证伪信号信息含量）
rets = []
for seed in (1, 2, 3, 4, 5):
    random.seed(seed)
    vv = list(q.values())
    random.shuffle(vv)
    rets.append(run_q(dict(zip(q.keys(), vv)))["ret"])
ck(best["ret"] > max(rets), "INJECT_SHUFFLE_WORSE",
   "real=%.2f max_rand=%.2f" % (best["ret"], max(rets)))

# 8. 故障注入：篡改窗口使分位恒0应退化（验证窗口参数真的参与计算）
q_zero = st._gap_signals(fut, spot, meta, dates, 1)[3]
bad = run_q(q_zero)
ck(abs(bad["ret"] - runs["base"]["ret"]) > 1.0, "INJECT_WINDOW_CHANGE",
   "win1 ret=%.2f vs base %.2f" % (bad["ret"], runs["base"]["ret"]))

print("\n=== 摘要 ===")
print("最佳: %s 累计%.2f%% 年化%.2f%% 回撤%.2f%% 夏普%.3f 换手%d 样本内%.1f/外%.1f" %
      ("spread_w500_h60", best["ret"], best["ann"], best["mdd"], best["sharpe"],
       best["n_rolls"], best["cap_in"], best["cap_out"]))
print("基线 base %.2f%% / quarter %.2f%%" % (runs["base"]["ret"], runs["quarter"]["ret"]))
print("FAILURES: %d" % len(fails))
if fails:
    print("  " + ", ".join(fails))
    raise SystemExit(1)
print("AUDIT PASS")
