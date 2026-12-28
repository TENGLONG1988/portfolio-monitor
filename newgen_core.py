#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""新生代组合回测 —— 独立派生模块。

优化要点：
- 复用 permanent_core.fetch_incremental_codes（支持 1 月跨年增量）与 cache_io Singleflight 缓存。
- 统计口径统一调用 metrics.nav_stats；绘图复用 permanent_core.CHART_JS + PMChart。
"""
import json
import os
from concurrent.futures import ThreadPoolExecutor

import permanent_core as pc
from cache_io import TTLCache, atomic_write_json, data_path, read_json, resolve_snapshot_path
from metrics import RF, nav_stats

BASE = os.path.dirname(os.path.abspath(__file__))
SNAPSHOT = os.path.join(BASE, "snapshot.json")
NAV_CACHE = data_path(".newgen_nav_cache.json", base_dir=BASE)
COMBO = "新生代"
REBAL_COST_RATE = 0.003  # 单边 0.3%（模拟场外基金申购/赎回摩擦）

BANDS = [
    {"key": "rb10", "label": "10% 偏离", "mode": "combo", "band": 10.0,
     "color": "var(--accent)", "unit": "pp"},
    {"key": "rb8", "label": "8% 偏离", "mode": "combo", "band": 8.0,
     "color": "var(--over)", "unit": "pp"},
]

_CACHE = TTLCache(ttl=1800)
_TTL = 1800


def _legs_from_snapshot():
    snap_path, _ = resolve_snapshot_path(BASE)
    d = read_json(snap_path)
    if not isinstance(d, dict):
        return None
    try:
        funds = d["combos"][COMBO]["funds"]
    except Exception:
        return None
    legs = [{"code": str(code), "name": str(name), "weight": float(w) / 100.0,
             "role": str(name)} for code, name, w in funds]
    if not legs or abs(sum(l["weight"] for l in legs) - 1.0) > 1e-6:
        return None
    return legs


def _load_nav_cache(codes):
    d = read_json(NAV_CACHE)
    if not isinstance(d, dict) or not isinstance(d.get("navs"), dict):
        return None
    navs = d["navs"]
    if all(isinstance(navs.get(c), dict) and navs[c] for c in codes):
        return navs
    return None


def _fetch_all(legs):
    codes = [l["code"] for l in legs]
    cached = _load_nav_cache(codes)
    navs = None
    if cached:
        try:
            navs = pc.fetch_incremental_codes(codes, cached)
            atomic_write_json(NAV_CACHE, {"navs": navs})
        except Exception:
            navs = cached
    if navs is None:
        try:
            with ThreadPoolExecutor(max_workers=5) as ex:
                vals = list(ex.map(pc._fetch_one, codes))
        except Exception:
            return None
        navs = dict(zip(codes, vals))
        if any(not navs.get(c) for c in codes):
            return None
        atomic_write_json(NAV_CACHE, {"navs": navs})
    if any(not navs.get(c) for c in codes):
        return None
    return navs


def _compute_uncached():
    legs = _legs_from_snapshot()
    if not legs:
        return None
    navs = _fetch_all(legs)
    if not navs:
        return None
    codes = [l["code"] for l in legs]
    weights = [l["weight"] for l in legs]
    common = set(navs[codes[0]])
    for c in codes[1:]:
        common &= set(navs[c])
    if len(common) < 2:
        return None
    dates = sorted(common)
    start, end = dates[0], dates[-1]
    if any(navs[c][start] <= 0 for c in codes):
        return None

    def shares_at(d, total):
        return [w * total / navs[c][d] for w, c in zip(weights, codes)]

    def replay(band, cost_rate=REBAL_COST_RATE):
        sh = shares_at(start, 1.0)
        raw, events = [], []
        pending_rebal = False
        for i, d in enumerate(dates):
            mkt = [s * navs[c][d] for s, c in zip(sh, codes)]
            v = sum(mkt)
            if pending_rebal:
                tgt_mkt = [w * v for w in weights]
                traded = sum(abs(t - m) for t, m in zip(tgt_mkt, mkt))
                v = max(1e-9, v - traded * cost_rate)
                sh = shares_at(d, v)
                mkt = [s * navs[c][d] for s, c in zip(sh, codes)]
                pending_rebal = False
            raw.append(v)
            cur_w = [m / v for m in mkt]
            dev = sum(abs(t * 100.0 - a * 100.0) for t, a in zip(weights, cur_w)) / 2.0
            if dev > band:
                exec_d = dates[i + 1] if i + 1 < len(dates) else None
                worst = max(range(len(legs)), key=lambda k: abs(cur_w[k] - weights[k]))
                snap = [{"w": cur_w[k] * 100.0,
                         "r": (navs[c][d] / navs[c][start] - 1.0) * 100.0}
                        for k, c in enumerate(codes)]
                events.append({"date": d, "exec_date": exec_d, "dev": dev, "mode": "combo",
                               "leg": legs[worst]["name"], "weight": cur_w[worst] * 100.0,
                               "target": weights[worst] * 100.0, "snap": snap})
                pending_rebal = True
        return [v / raw[0] * 100.0 for v in raw], events

    values_bh, _ = replay(float("inf"))
    runs = {}
    for cfg in BANDS:
        vals, ev = replay(cfg["band"])
        runs[cfg["key"]] = dict(nav_stats(vals, dates, rf=RF), values=vals, events=ev,
                                band=cfg["band"], label=cfg["label"])
    st_bh = nav_stats(values_bh, dates, rf=RF)
    all_events = []
    for cfg in BANDS:
        for e in runs[cfg["key"]]["events"]:
            all_events.append(dict(e, band_label=cfg["label"]))
    all_events.sort(key=lambda e: (e["date"], e["band_label"]))
    return {
        "dates": dates, "values_bh": values_bh, "start": start, "end": end,
        "points": len(dates), "runs": runs, "bands": BANDS, "rf": RF,
        "all_events": all_events, "legs": legs,
        "bh_ret": st_bh["ret"], "bh_ann": st_bh["ann"], "bh_mdd": st_bh["mdd"],
        "bh_sharpe": st_bh["sharpe"], "bh_vol": st_bh["vol"],
        "n_legs": len(legs),
    }


def compute(force=False):
    """三方案回测结果 dict，失败返回 None（线程安全 Singleflight TTL 缓存）。"""
    return _CACHE.get_or_compute(_compute_uncached, force=force)


def chart_payload(series):
    idx = {d: i for i, d in enumerate(series["dates"])}
    style = {
        "bh": ("买入持有（不平衡）", "--faint2", [4, 3], 1.2),
        "rb10": ("10% 偏离", "--accent", [], 1.5),
        "rb8": ("8% 偏离", "--over", [], 1.5),
    }
    legs = [{"code": l["code"], "name": l["name"], "role": l["role"],
             "t": round(l["weight"] * 100.0, 2)} for l in series["legs"]]
    lines = []
    for key in ["bh"] + [c["key"] for c in series["bands"]]:
        label, color, dash, width = style[key]
        if key == "bh":
            vals, ev_raw = series["values_bh"], []
        else:
            vals = series["runs"][key]["values"]
            ev_raw = series["runs"][key]["events"]
        ev = []
        for e in ev_raw:
            if e["date"] not in idx:
                continue
            ev.append({"i": idx[e["date"]], "d": e["date"],
                       "dev": round(e["dev"], 2),
                       "unit": "%" if e.get("mode") == "rel" else "pp",
                       "s": [[round(x["w"], 2), round(x["r"], 2)] for x in e["snap"]]})
        lines.append({"key": key, "label": label, "color": color, "dash": dash,
                      "width": width,
                      "v": [round(x, 9) if isinstance(x, (int, float)) else x for x in vals],
                      "ev": ev})
    return json.dumps({"d": series["dates"], "legs": legs, "lines": lines},
                      separators=(",", ":"), ensure_ascii=False)


def _pct(x):
    return "{:g}".format(round(x, 2))


def _cmp_row(label, color, ret, ann, mdd, sharpe, nev):
    tone = "var(--over)" if ret >= 0 else "var(--under)"
    return ('<div class="pf-cmp-row">'
            '<span class="pf-swatch" style="background:{}"></span>'
            '<span class="pf-cmp-name">{}</span>'
            '<span class="pf-cmp-ret" style="color:{}">{}{:.1f}%</span>'
            '<span class="pf-cmp-ann">年化 {}{:.1f}%</span>'
            '<span class="pf-cmp-mdd">回撤 {:.1f}%</span>'
            '<span class="pf-cmp-sh">夏普 {:.3f}</span>'
            '<span class="pf-cmp-ev">{} 次</span>'
            '</div>').format(color, label, tone, "+" if ret >= 0 else "", ret,
                             "+" if ann >= 0 else "", ann, mdd, sharpe, nev)


def render_block(series):
    if not series:
        return ""
    legend_html = (
        '<div class="pf-ctrl">'
        '<div class="pf-legend">'
        '<span><i class="dash" style="border-color:var(--faint2)"></i>买入持有（不平衡）</span>'
        '<span><i style="background:var(--accent)"></i>10% 偏离</span>'
        '<span><i style="background:var(--over)"></i>8% 偏离</span>'
        '</div>'
        '<div class="pm-range" id="pfRange" role="group" aria-label="时间区间">'
        '<button type="button" data-span="1y">近1年</button>'
        '<button type="button" data-span="3y">近3年</button>'
        '<button type="button" data-span="all" class="on">全部</button>'
        '</div></div>'
    )
    chart_html = (
        legend_html +
        '<div class="pf-chart" id="pfChart">'
        '<canvas id="pfCanvas" role="img" '
        'aria-label="新生代组合净值走势：三方案对照，滚轮或双指缩放，点击圆点查看当时持仓"></canvas>'
        '<div class="pf-tip" id="pfTip"></div>'
        '</div>'
        '<div class="pf-hint">滚轮缩放 · 拖动平移 · 双击复位 · 点圆点看当时持仓 · 点空白全屏</div>'
        '<div class="pf-fs" id="pfFs" hidden>'
        '<div class="pf-fs-bar"><span>新生代组合走势 · 全屏</span>'
        '<button type="button" id="pfFsReset">复位</button>'
        '<button type="button" id="pfFsClose">关闭 ✕</button></div>'
        '<div class="pf-fs-body">'
        '<canvas id="pfFsCanvas"></canvas><div class="pf-tip" id="pfFsTip"></div>'
        '</div></div>'
        '<div class="pf-snap" id="pfSnap" hidden></div>'
        '<div class="pf-snap" id="pfFsSnap" hidden></div>'
        '<script type="application/json" id="pfData">' + chart_payload(series) + '</script>'
        '<script>' + pc.CHART_JS + '</script>'
    )
    legs_html = "".join(
        '<span class="pf-leg"><b>{}</b> {}% <i>{}</i></span>'.format(
            l["name"], _pct(l["weight"] * 100.0), l["code"]) for l in series["legs"])
    ev = series.get("all_events", [])
    ev_html = "".join(
        '<div class="pf-ev"><span>{}</span> [{}] {} 权重 {:.1f}% / 目标 {}%，'
        '触发偏离 {:.2f}{}</div>'.format(
            e["date"], e["band_label"], e["leg"], e["weight"], _pct(e["target"]), e["dev"],
            "%" if e.get("mode") == "rel" else "pp") for e in ev)
    ev_html = ('<div class="pf-ev-title">全部再平衡触发记录 · 共 {} 次'
               '（含 10% / 8% 两档，买入持有 0 次）</div>').format(len(ev)) + (
        ev_html or '<div class="pf-ev">回测区间内未触发再平衡</div>')

    tone_ret = "var(--over)" if series["bh_ret"] >= 0 else "var(--under)"
    sign = "+" if series["bh_ret"] >= 0 else ""
    best_rb = max(series["runs"].values(), key=lambda r: r["ret"])
    excess = best_rb["ret"] - series["bh_ret"]
    ex_tone = "var(--over)" if excess >= 0 else "var(--under)"
    cmp_head = (
        '<div class="pf-cmp-head">'
        '<span class="pf-cmp-name">方案</span>'
        '<span class="pf-cmp-ret">累计收益</span>'
        '<span class="pf-cmp-ann">年化</span>'
        '<span class="pf-cmp-mdd">最大回撤</span>'
        '<span class="pf-cmp-vol">年化波动</span>'
        '<span class="pf-cmp-sh">夏普率</span>'
        '<span class="pf-cmp-ev">触发</span>'
        '</div>'
    )
    cmp_html = cmp_head + pc._cmp_row("买入持有（不平衡）", "var(--faint2)", series["bh_ret"],
                                      series["bh_ann"], series["bh_mdd"], series["bh_sharpe"],
                                      series["bh_vol"], 0)
    for cfg in series["bands"]:
        r = series["runs"][cfg["key"]]
        cmp_html += pc._cmp_row(cfg["label"], cfg["color"], r["ret"], r["ann"],
                                r["mdd"], r["sharpe"], r["vol"], len(r["events"]))

    return (
        '<section class="perm-panel">'
        '<div class="pf-head"><b>新生代组合回测</b><span>10 只基金等权 · 三方案对照 · {start} → {end}</span></div>'
        '<div class="pf-stats">'
        '<div class="pf-kpi"><span>累计收益·买入持有</span><b style="color:{tone}">{sign}{ret:.1f}%</b><small>最优再平衡 {bret:+.1f}%</small></div>'
        '<div class="pf-kpi"><span>最优再平衡超额</span><b style="color:{extone}">{ex:+.1f}pp</b><small>回撤降 {mddi:.1f}pp · 夏普 {shd:+.3f}</small></div>'
        '<div class="pf-kpi"><span>年化收益 / 夏普</span><b>{asign}{ann:.1f}%</b><small>夏普 {sharpe:.3f} · 波动 {vol:.1f}%</small></div>'
        '<div class="pf-kpi"><span>最大回撤</span><b style="color:var(--under)">{mdd:.1f}%</b><small>再平衡 {bmdd:.1f}%</small></div>'
        '<div class="pf-kpi"><span>两档触发合计</span><b>{nev} 次</b><small>点击图上圆点看当时持仓</small></div>'
        '</div>'
        '{chart}'
        '<div class="pf-cmp-list">{cmp}</div>'
        '<div class="pf-legs">{legs}</div>'
        '<div class="pf-info-grid">'
        '<div class="pf-rule">'
        '<b>三方案说明</b>'
        '<div><b>买入持有（不平衡）</b>（灰虚线）：初始按目标权重买入，之后不再调仓。</div>'
        '<div><b>10% / 8% 偏离</b>（橙/红）：按整体偏离率 Σ|目标权重 − 实际权重| / 2（单位 pp）逐日检查，超阈值即重置回目标权重。</div>'
        '</div>'
        '<div class="pf-rule pf-ev-box">{ev}</div>'
        '</div>'
        '<div class="pf-note">起点 {start}（{nlegs} 只基金共同首日）· 本板块数据截至 {end} · '
        '当前持仓事后归因视图（存在后视选基偏差，且未模拟场外 T+3 赎回在途空窗，不作实盘参数优化依据）；严格 LJJZ，次日执行并计单边 0.3% 申赎摩擦。'
        '夏普率按日收益算术年化（无风险利率 {rf:.0f}%），年化列为几何年化（CAGR）。</div>'
        '</section>'
    ).format(tone=tone_ret, sign=sign, ret=series["bh_ret"], bret=best_rb["ret"],
             extone=ex_tone, ex=excess,
             mddi=abs(series["bh_mdd"]) - abs(best_rb["mdd"]),
             shd=best_rb["sharpe"] - series["bh_sharpe"],
             asign="+" if series["bh_ann"] >= 0 else "", ann=series["bh_ann"],
             mdd=series["bh_mdd"], bmdd=best_rb["mdd"], sharpe=series["bh_sharpe"], vol=series["bh_vol"],
             chart=chart_html, cmp=cmp_html, legs=legs_html, start=series["start"], end=series["end"],
             nev=len(ev), ev=ev_html, nlegs=series["n_legs"], rf=series["rf"] * 100.0)


CSS = pc.CSS
