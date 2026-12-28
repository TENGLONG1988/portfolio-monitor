#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多区间对比回撤评估工具（只读研究方法，非审计门禁）。

学习并落地外部文章《新策略来了！十年年化最高21%，回撤全在20%以内》的
双轨窗口评估法：
  1. 滚动重叠窗口：观察不同起点下的路径稳健性（起点敏感性）；
  2. 连续互不重叠分段：排除重叠窗口重复计入同一段行情造成的伪稳健。

纪律：
  - 所有年化 / 最大回撤 / 夏普 / 区间总收益一律调用 metrics.nav_stats 从
    本仓真实净值切片派生，禁止写死任何绩效数值；
  - 达标阈值是可配置研究参数（默认取文章目标 15% / -20%，仅作外部参考，
    不是本仓门禁，也不覆盖本仓已有的 reality_gate）；
  - 不写运行态日期或系统时间到输出；不修改缓存与策略参数。
"""
import argparse
import datetime
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import metrics

# 文章声称的对比窗口，仅用于同起止日并排核对（日期来源见研究档案 §3）
ARTICLE_ROLLING = [
    ("r1", "2011-08-15", "2021-08-13"),
    ("r2", "2013-08-15", "2023-08-15"),
    ("r3", "2016-08-15", "2026-08-14"),
    ("r4", "2020-08-17", "2026-08-14"),
]
ARTICLE_NONOVERLAP = [
    ("第1个五年", "2011-08-15", "2016-08-12"),
    ("第2个五年", "2016-08-15", "2021-08-13"),
    ("第3个五年", "2021-08-16", "2026-08-14"),
]


def _idx_range(dates, start, end):
    lo = next((i for i, d in enumerate(dates) if d >= start), None)
    hi = next((i for i in range(len(dates) - 1, -1, -1) if dates[i] <= end), None)
    if lo is None or hi is None or hi <= lo:
        return None
    return lo, hi


def window_stats(dates, values, start=None, end=None):
    """取 [start, end] 交易日切片，各段重归首点，调用全站统一 nav_stats。"""
    if start is None:
        start = dates[0]
    if end is None:
        end = dates[-1]
    r = _idx_range(dates, start, end)
    if r is None:
        return None
    lo, hi = r
    st = metrics.nav_stats(values[lo:hi + 1], dates[lo:hi + 1])
    st.update({"start": dates[lo], "end": dates[hi], "points": hi - lo + 1})
    return st


def rolling_windows(dates, span_years, step_years):
    """从起点正向按固定步长开等长窗口，并补一个以数据末日收尾的窗口。"""
    d0 = datetime.date.fromisoformat(dates[0])
    d1 = datetime.date.fromisoformat(dates[-1])
    span = datetime.timedelta(days=int(round(span_years * 365.0)))
    step = datetime.timedelta(days=int(round(step_years * 365.0)))
    out, seen = [], set()
    cur = d0
    while cur + span <= d1:
        s, e = cur.isoformat(), (cur + span).isoformat()
        if (s, e) not in seen:
            seen.add((s, e))
            out.append(("roll-{}→{}".format(s[:7], e[:7]), s, e))
        cur += step
    tail_s = (d1 - span).isoformat()
    tail_e = d1.isoformat()
    if (tail_s, tail_e) not in seen and datetime.date.fromisoformat(tail_s) >= d0:
        out.append(("tail-{}→{}".format(tail_s[:7], tail_e[:7]), tail_s, tail_e))
    return out


def nonoverlap_windows(dates, seg_years):
    """从起点连续切互不重叠等长段；尾部不足一段的残余单独列出并标注。"""
    d0 = datetime.date.fromisoformat(dates[0])
    d1 = datetime.date.fromisoformat(dates[-1])
    seg = datetime.timedelta(days=int(round(seg_years * 365.0)))
    out, i, cur = [], 1, d0
    while cur + seg <= d1:
        out.append(("seg{}".format(i), cur.isoformat(), (cur + seg).isoformat()))
        cur += seg
        i += 1
    if cur < d1:
        out.append(("residual", cur.isoformat(), d1.isoformat()))
    return out


def judge(st, min_ann, max_mdd):
    ann_ok = st.get("ann") is not None and st["ann"] >= min_ann
    mdd_ok = st.get("mdd") is not None and st["mdd"] >= max_mdd
    return {"ann_ok": ann_ok, "mdd_ok": mdd_ok, "pass": ann_ok and mdd_ok}


def evaluate(dates, values, windows, min_ann, max_mdd):
    rows = []
    for label, start, end in windows:
        st = window_stats(dates, values, start, end)
        if st is None:
            continue
        st["label"] = label
        st.update(judge(st, min_ann, max_mdd))
        rows.append(st)
    return rows


def load_local_series():
    """单一事实源：本仓真实缓存派生的红利 2.0 / 3.0 净值。"""
    import dividend_core as dc
    d = dc.compute()
    out = {"红利 2.0（本仓均衡基准）": d["dates"], "红利 3.0（本仓价值精选）": d["dates"]}
    series = {"红利 2.0（本仓均衡基准）": d["values"]}
    if d.get("d9v") and len(d["d9v"].get("values", [])) == len(d["dates"]):
        series["红利 3.0（本仓价值精选）"] = d["d9v"]["values"]
    else:
        out.pop("红利 3.0（本仓价值精选）")
    return out, series


def load_nav_file(path):
    d = json.load(open(path, encoding="utf-8"))
    return d["dates"], d["values"]


def main():
    ap = argparse.ArgumentParser(description="多区间对比回撤评估（只读，非门禁）")
    ap.add_argument("--mode", choices=("all", "article", "rolling", "nonoverlap"), default="all")
    ap.add_argument("--span-years", type=float, default=10.0)
    ap.add_argument("--step-years", type=float, default=3.0)
    ap.add_argument("--seg-years", type=float, default=5.0)
    ap.add_argument("--min-ann", type=float, default=15.0, help="外部参考判据：年化下限(%)")
    ap.add_argument("--max-mdd", type=float, default=-20.0, help="外部参考判据：最大回撤下限(%)")
    ap.add_argument("--nav-file", help="自定义 JSON: {dates:[...], values:[...]}; 默认取本仓红利 2.0/3.0")
    ap.add_argument("--json", action="store_true", help="输出机读 JSON")
    args = ap.parse_args()

    if args.nav_file:
        dates, values = load_nav_file(args.nav_file)
        all_dates, series = {"custom": dates}, {"custom": values}
    else:
        all_dates, series = load_local_series()

    # (标题, 窗口列表, 绑定的序列名；None 表示对所有序列各评估一次)
    windows = []
    if args.mode in ("all", "article"):
        windows.append(("文章四区间（滚动重叠 · 文章声称日期）", ARTICLE_ROLLING, None))
        windows.append(("文章三区间（连续不重叠 · 文章声称日期）", ARTICLE_NONOVERLAP, None))
    if args.mode in ("all", "rolling"):
        for name, ds in all_dates.items():
            windows.append(("滚动重叠 {}年/步长{}年".format(args.span_years, args.step_years),
                            rolling_windows(ds, args.span_years, args.step_years), name))
    if args.mode in ("all", "nonoverlap"):
        for name, ds in all_dates.items():
            windows.append(("连续不重叠 {}年段".format(args.seg_years),
                            nonoverlap_windows(ds, args.seg_years), name))

    result = {"criteria": {"min_ann_pct": args.min_ann, "max_mdd_pct": args.max_mdd,
                           "source": "外部文章研究目标，非本仓门禁"}, "groups": []}
    for title, wins, bound in windows:
        names = [bound] if bound else list(all_dates.keys())
        for name in names:
            if name in all_dates and name in series:
                result["groups"].append({
                    "title": "{} | {}".format(name, title),
                    "rows": evaluate(all_dates[name], series[name], wins, args.min_ann, args.max_mdd),
                })

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    print("判据（外部文章参考，非本仓门禁）：年化 >= {:.2f}% 且 最大回撤 >= {:.2f}%".format(
        args.min_ann, args.max_mdd))
    for g in result["groups"]:
        print("\n=== {} ===".format(g["title"]))
        for r in g["rows"]:
            ann = "—" if r["ann"] is None else "{:+.2f}%".format(r["ann"])
            print("  {:<14s} {} → {}  n={:<5d} 年化={:<9s} MDD={:+.2f}%  夏普={:.3f} 总收益={:+.2f}%  {}".format(
                r["label"], r["start"], r["end"], r["points"], ann, r["mdd"], r["sharpe"], r["ret"],
                "✅" if r["pass"] else ("年化❌" if r["mdd_ok"] else ("回撤❌" if r["ann_ok"] else "双❌"))))


if __name__ == "__main__":
    main()
