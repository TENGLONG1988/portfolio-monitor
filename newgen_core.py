#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
新生代组合回测 —— 独立派生模块（与永久组合、偏离监控口径隔离）。

用户原话（2026-11-27）：「单独来一个页面把新生代组合像永久投资组合一样做个回测，
偏离率8%，10%再平衡，不平衡三种方案做到一个回测图里对比。」

设计（第一性原理）：
- 标的与权重：从 snapshot.json 的「新生代」组合派生（10 只基金各 10%），
  不在本模块写死标的/权重；组合定义变化自动跟随，避免第二信源漂移。
- 净值源：东财 lsjz，复用 permanent_core 的通用抓取函数（同一事实源通道、
  同一完整性校验），但用独立磁盘缓存，绝不污染永久组合的缓存。
- 三方案（用户明确要求）：买入持有（不平衡）、10% 偏离再平衡、8% 偏离再平衡。
  共用同一净值/日期源，只以偏离阈值区分，杜绝各档实现漂移。
- 偏离口径：dev = Σ|目标权重 − 实际权重| / 2，单位 pp（单边换手比例），
  与 monitor_core._compute / permanent_core 的 combo 档逐字一致；阈值 8pp / 10pp。
- 买入持有 = 偏离阈值无穷大（永不触发），同一回测函数。
- 三方案均计算累计收益、最大回撤、年化收益、夏普率、波动率。
- 绘图：复用 permanent_core 的 CHART_JS / CSS（数据驱动，lines 数组自适应）。
- 只算、只画，不写运行态、不碰 store、不改 core。断网/抓取失败 fail-closed。
"""
import json
import os
import statistics
import time
from concurrent.futures import ThreadPoolExecutor

import permanent_core as pc

BASE = os.path.dirname(os.path.abspath(__file__))
SNAPSHOT = os.path.join(BASE, "snapshot.json")
NAV_CACHE = os.path.join(BASE, ".newgen_nav_cache.json")
COMBO = "新生代"

# 三方案：买入持有 + 两档组合口径再平衡（用户指定 8% / 10%）
BANDS = [
    {"key": "rb10", "label": "10% 偏离", "mode": "combo", "band": 10.0,
     "color": "var(--accent)", "unit": "pp"},
    {"key": "rb8", "label": "8% 偏离", "mode": "combo", "band": 8.0,
     "color": "var(--over)", "unit": "pp"},
]
RF = pc.RF  # 夏普无风险利率与永久组合同源，页面如实标注

_CACHE = {"ts": 0.0, "navs": None, "series": None}
_TTL = 1800


def _legs_from_snapshot():
    """标的与权重从 snapshot「新生代」派生，只在运行时读，不写死。"""
    try:
        d = json.load(open(SNAPSHOT, "r", encoding="utf-8"))
        funds = d["combos"][COMBO]["funds"]
    except Exception:
        return None
    legs = [{"code": str(code), "name": str(name), "weight": float(w) / 100.0,
             "role": str(name)} for code, name, w in funds]
    if not legs or abs(sum(l["weight"] for l in legs) - 1.0) > 1e-6:
        return None
    return legs


def _load_nav_cache(codes):
    try:
        d = json.load(open(NAV_CACHE, "r", encoding="utf-8"))["navs"]
        if all(isinstance(d.get(c), dict) and d[c] for c in codes):
            return d
    except Exception:
        pass
    return None


def _save_nav_cache(navs):
    try:
        tmp = NAV_CACHE + ".tmp"
        json.dump({"navs": navs}, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
        os.replace(tmp, NAV_CACHE)
    except Exception:
        pass


def _fetch_all(legs):
    """全历史抓取：增量优先，失败退回缓存（由 end 日期如实呈现，不冒充当日）。"""
    codes = [l["code"] for l in legs]
    cached = _load_nav_cache(codes)
    navs = None
    if cached:
        try:
            last = min(max(cached[c]) for c in codes)
            import datetime
            y, m, dd = map(int, last.split("-"))
            start = (datetime.date(y, m, dd) - datetime.timedelta(days=30)).isoformat()
            this_year = time.localtime().tm_year
            with ThreadPoolExecutor(max_workers=len(codes)) as ex:
                segs = list(ex.map(lambda c: pc._fetch_seg(c, this_year), codes))
            if any(s is None for s in segs):
                raise RuntimeError("增量抓取失败")
            navs = {c: dict(cached[c]) for c in codes}
            for c, seg in zip(codes, segs):
                navs[c].update({k: v for k, v in seg.items() if k >= start})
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
    if any(not navs.get(c) for c in codes):
        return None
    _save_nav_cache(navs)
    return navs


def compute(force=False):
    """三方案回测结果 dict，失败返回 None。带进程内 TTL 缓存。"""
    now = time.time()
    if not force and _CACHE["series"] and _CACHE["navs"] and now - _CACHE["ts"] < _TTL:
        return _CACHE["series"]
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

    def replay(band):
        """combo 口径回放；band=inf → 份额恒定 → 买入持有。"""
        sh = shares_at(start, 1.0)
        raw, events = [], []
        for d in dates:
            mkt = [s * navs[c][d] for s, c in zip(sh, codes)]
            v = sum(mkt)
            raw.append(v)
            cur_w = [m / v for m in mkt]
            dev = sum(abs(t * 100.0 - a * 100.0) for t, a in zip(weights, cur_w)) / 2.0
            if dev > band:
                worst = max(range(len(legs)), key=lambda i: abs(cur_w[i] - weights[i]))
                snap = [{"w": cur_w[k] * 100.0,
                         "r": (navs[c][d] / navs[c][start] - 1.0) * 100.0}
                        for k, c in enumerate(codes)]
                events.append({"date": d, "dev": dev, "mode": "combo",
                               "leg": legs[worst]["name"], "weight": cur_w[worst] * 100.0,
                               "target": weights[worst] * 100.0, "snap": snap})
                sh = shares_at(d, v)
        return [v / raw[0] * 100.0 for v in raw], events

    def stats(values):
        peak, mdd = values[0], 0.0
        for v in values:
            peak = max(peak, v)
            mdd = min(mdd, (v / peak - 1) * 100.0)
        import datetime as _dt
        days = (_dt.date(*map(int, end.split("-"))) - _dt.date(*map(int, start.split("-")))).days
        ann = ((values[-1] / values[0]) ** (365.0 / days) - 1) * 100.0 if days > 0 else 0.0
        rets = [values[i] / values[i - 1] - 1.0 for i in range(1, len(values))]
        sd = statistics.pstdev(rets) if len(rets) > 1 else 0.0
        sharpe = (statistics.mean(rets) * 252.0 - RF) / (sd * (252.0 ** 0.5)) if sd > 0 else 0.0
        return {"ret": (values[-1] / values[0] - 1) * 100.0, "ann": ann,
                "mdd": mdd, "sharpe": sharpe, "vol": sd * (252.0 ** 0.5) * 100.0}

    values_bh, _ = replay(float("inf"))
    runs = {}
    for cfg in BANDS:
        vals, ev = replay(cfg["band"])
        runs[cfg["key"]] = dict(stats(vals), values=vals, events=ev,
                                band=cfg["band"], label=cfg["label"])
    st_bh = stats(values_bh)
    all_events = []
    for cfg in BANDS:
        for e in runs[cfg["key"]]["events"]:
            all_events.append(dict(e, band_label=cfg["label"]))
    all_events.sort(key=lambda e: (e["date"], e["band_label"]))
    series = {
        "dates": dates, "values_bh": values_bh, "start": start, "end": end,
        "points": len(dates), "runs": runs, "bands": BANDS, "rf": RF,
        "all_events": all_events, "legs": legs,
        "bh_ret": st_bh["ret"], "bh_ann": st_bh["ann"], "bh_mdd": st_bh["mdd"],
        "bh_sharpe": st_bh["sharpe"], "bh_vol": st_bh["vol"],
        "n_legs": len(legs),
    }
    _CACHE["ts"] = now
    _CACHE["navs"] = navs
    _CACHE["series"] = series
    return series


def chart_payload(series):
    """绘图数据源：日期 + 三条净值 + 各档触发点 + 标的元信息。"""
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
                      "width": width, "v": vals, "ev": ev})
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
    """生成完整 HTML 板块；复用永久组合的绘图 JS 与 CSS。"""
    if not series:
        return ""
    chart_html = (
        '<div class="pf-chart" id="pfChart">'
        '<canvas id="pfCanvas" role="img" '
        'aria-label="新生代组合净值走势：三方案对照，滚轮或双指缩放，点击圆点查看当时持仓"></canvas>'
        '<div class="pf-tip" id="pfTip"></div>'
        '</div>'
        '<div class="pf-hint">滚轮/双指缩放 · 拖动平移 · 双击复位 · 点击曲线锁定当日三方案收益 · 点圆点看当时持仓 · 点空白放大</div>'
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
    cmp_html = _cmp_row("买入持有（不平衡）", "var(--faint2)", series["bh_ret"],
                        series["bh_ann"], series["bh_mdd"], series["bh_sharpe"], 0)
    for cfg in series["bands"]:
        r = series["runs"][cfg["key"]]
        cmp_html += _cmp_row(cfg["label"], cfg["color"], r["ret"], r["ann"],
                             r["mdd"], r["sharpe"], len(r["events"]))

    return (
        '<section class="perm-panel">'
        '<div class="pf-head">新生代组合回测 <span>10 只基金等权 · 三方案对照</span></div>'
        '<div class="pf-stats">'
        '<div><span>累计收益·买入持有</span><b style="color:{tone}">{sign}{ret:.1f}%</b></div>'
        '<div><span>年化收益</span><b>{asign}{ann:.1f}%</b></div>'
        '<div><span>最大回撤</span><b style="color:var(--under)">{mdd:.1f}%</b></div>'
        '<div><span>夏普率</span><b>{sharpe:.3f}</b></div>'
        '<div><span>两档触发合计</span><b>{nev} 次</b></div>'
        '</div>'
        '{chart}'
        '<div class="pf-cmp-list">{cmp}</div>'
        '<div class="pf-legs">{legs}</div>'
        '<div class="pf-rule">'
        '<b>三方案与偏离口径</b>'
        '<div><b>买入持有（不平衡）</b>（灰虚线）：起点按目标权重买入后份额恒定，全程不再调整。</div>'
        '<div><b>10% / 8% 偏离</b>（橙/红）：用户指定阈值，偏离率口径与「组合列表」完全一致：'
        'Σ|目标权重 − 实际权重| / 2，单位 pp（单边换手比例）。方案名沿用习惯写法 10% / 8%，'
        '其偏离率数值单位为 pp，与组合列表一致。</div>'
        '<div>三方案均为按日检查、触发即全组合重置回目标权重；带内不动。'
        '共用同一净值与日期源，只以阈值区分。曲线上圆点标记触发日；滚轮/双指可缩放、拖动平移、'
        '双击复位，点击曲线任意位置锁定该日三方案收益率（含全屏放大后），点击圆点查看该时点各基金占比与自起点累计收益。</div>'
        '<div class="pf-evlist">{ev}</div>'
        '</div>'
        '<div class="pf-note">起点 {start}（{nlegs} 只基金共同净值首日，数据派生非写死）· 本板块数据截至 {end} · '
        '归一化为100 · 权重来自组合列表「新生代」目标配置 · 未计交易成本与税费<br>'
        '本板块须 {nlegs} 只标的同时有净值才计入，故基准日可能晚于上方「组合数据截至」；'
        '两者取不同净值源，日期不同属正常，不是数据缺失或错误。<br>'
        '夏普率按日收益年化：算术年化收益减无风险利率 {rf:.0f}%，除以日收益标准差×√252；'
        '年化收益列为几何年化，两者口径不同</div>'
        '</section>'
    ).format(tone=tone_ret, sign=sign, ret=series["bh_ret"],
             asign="+" if series["bh_ann"] >= 0 else "", ann=series["bh_ann"],
             mdd=series["bh_mdd"], sharpe=series["bh_sharpe"], chart=chart_html,
             cmp=cmp_html, legs=legs_html, start=series["start"], end=series["end"],
             nev=len(ev), ev=ev_html, nlegs=series["n_legs"], rf=series["rf"] * 100.0)


# 复用永久组合的数据驱动绘图层；本模块的 lines 数组自带三方案，native 特判自然不触发。
# 追加窄屏对比行覆盖：三方案名称较长，原 flex 单行会把「买入持有（不平衡）」
# 挤成竖排；改为名称独占首行、指标第二行，避免截断。
CSS = pc.CSS + """
<style>
@media(max-width:480px){
  .pf-cmp-row{flex-wrap:wrap;gap:4px 8px;padding:8px 9px}
  .pf-cmp-name{flex:0 0 100%;font-weight:600;white-space:nowrap}
  .pf-cmp-ret{width:auto;flex:1;text-align:left}
  .pf-cmp-ann,.pf-cmp-mdd,.pf-cmp-sh,.pf-cmp-ev{flex:1;width:auto;text-align:right}
}
</style>
"""
