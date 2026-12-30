#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""组合监控各组合历史回测与调仓记录模块（独立派生，零第三方依赖）。

核心设计（第一性原理）：
- 事实源：snapshot.json 中每个监控组合的基金清单、目标权重与全局调仓阈值。
- 净值口径：
  * 股票/债券/QDII/ETF 基金：复用 permanent_core 分红再投资复权净值 FQJZ（按东财 JZZZL 连乘，缺失回退 LJJZ）。
  * 货币基金（monitor_core.NAV_FIXED_ONE 白名单）：按东财 DWJZ（每万份收益）逐日复利连乘还原净值，
    避免误把 7 日年化（LJJZ）或 0% 涨跌幅（JZZZL）当作净值。
- 回测纪律：与 newgen_core 完全一致 —— 共同交易日交集、组合整体偏离 Σ|目标−实际|/2 > 阈值触发、
  严格次日收盘（T+1）执行并按实际双边换手扣除单边 0.3% 申赎摩擦；统计口径统一调用 metrics.nav_stats。
- 容错隔离：单组合或单只基金抓取失败时仅该组合降级，不影响其他组合及首页主链路。
"""
import datetime
import html as _html
import json
import logging
import math
import os
import time

_logger = logging.getLogger("portfolio.combo_bt")
from concurrent.futures import ThreadPoolExecutor

import monitor_core as mc
import permanent_core as pc
from cache_io import TTLCache, atomic_write_json, data_path, read_json, resolve_snapshot_path
from metrics import RF, nav_stats

BASE = os.path.dirname(os.path.abspath(__file__))
NAV_CACHE = data_path(".combo_bt_nav_cache.json", base_dir=BASE)
REBAL_COST_RATE = 0.003  # 单边 0.3%（场外基金申购/赎回摩擦，与 newgen_core 口径一致）
_CACHE = TTLCache(ttl=1800)


# ============ 货币基金净值还原（每万份收益逐日复利） ============
def _extract_mmf_rows(data, seg):
    rows = (data.get("Data") or {}).get("LSJZList") or []
    for x in rows:
        fsrq = x.get("FSRQ")
        raw_dw = x.get("DWJZ")
        if not fsrq or raw_dw in (None, "", "--"):
            continue
        try:
            dw = float(raw_dw)
        except (TypeError, ValueError):
            continue
        if -50.0 < dw < 500.0:
            seg[fsrq] = dw
    return len(rows)


def _fetch_mmf_range_raw(code, s, e):
    first = pc._fetch_page(code, 1, s, e)
    if first is None:
        return None
    total = int(first.get("TotalCount") or 0)
    seg = {}
    n1 = _extract_mmf_rows(first, seg)
    if not n1 or (total and len(seg) >= total):
        return seg
    if total > n1:
        pages = list(range(2, (total + n1 - 1) // n1 + 1))
        with ThreadPoolExecutor(max_workers=min(4, len(pages))) as ex:
            results = list(ex.map(lambda pg: pc._fetch_page(code, pg, s, e), pages))
        for data in results:
            if data is None:
                return None
            _extract_mmf_rows(data, seg)
    return seg


def build_mmf_nav_series(dwjz_by_date, anchor_nav=1.0):
    """将货币基金每日每万份收益 {date: dwjz} 复利还原为累计净值序列。"""
    if not dwjz_by_date:
        return {}
    dates = sorted(dwjz_by_date)
    out = {}
    cur = float(anchor_nav)
    for idx, d in enumerate(dates):
        if idx > 0:
            cur = cur * (1.0 + float(dwjz_by_date[d]) / 10000.0)
        out[d] = round(cur, 6)
    return out


def _fetch_mmf_one(code):
    this_year = time.localtime().tm_year
    years = list(range(2010, this_year + 1))

    def _one_year(year):
        for _ in range(3):
            seg = _fetch_mmf_range_raw(code, "{}-01-01".format(year), "{}-12-31".format(year))
            if seg is not None:
                return seg
        return {}

    raw_all = {}
    with ThreadPoolExecutor(max_workers=min(6, len(years))) as ex:
        for seg in ex.map(_one_year, years):
            raw_all.update(seg)
    return build_mmf_nav_series(raw_all, anchor_nav=1.0)


def _fetch_mmf_incremental(code, existing):
    last = max(existing)
    start = (datetime.date.fromisoformat(last) - datetime.timedelta(days=30)).isoformat()
    end = datetime.date.today().isoformat()
    raw_seg = _fetch_mmf_range_raw(code, start, end)
    if not raw_seg:
        return dict(existing)
    navs = dict(existing)
    overlap = sorted(d for d in raw_seg if d in navs)
    if overlap:
        anchor_d = overlap[0]
        sub_raw = {d: raw_seg[d] for d in raw_seg if d >= anchor_d}
        stitched = build_mmf_nav_series(sub_raw, anchor_nav=navs[anchor_d])
        navs.update({k: v for k, v in stitched.items() if k >= anchor_d})
    else:
        stitched = build_mmf_nav_series(raw_seg, anchor_nav=navs[last])
        navs.update({k: v for k, v in stitched.items() if k > last})
    return navs


# ============ 净值缓存与增量抓取 ============
def _seed_from_existing_caches():
    """冷启动时优先复用 .perm_nav_cache.json / .newgen_nav_cache.json 中已有的历史复权净值。"""
    merged = {}
    for fname in (".perm_nav_cache.json", ".newgen_nav_cache.json"):
        p = data_path(fname, base_dir=BASE)
        d = read_json(p)
        if isinstance(d, dict) and isinstance(d.get("navs"), dict):
            for k, v in d["navs"].items():
                if k not in mc.NAV_FIXED_ONE and isinstance(v, dict) and v:
                    merged[str(k)] = v
    return merged


def _load_nav_cache():
    d = read_json(NAV_CACHE)
    if isinstance(d, dict) and isinstance(d.get("navs"), dict):
        return {str(k): v for k, v in d["navs"].items() if isinstance(v, dict) and v}
    return _seed_from_existing_caches()


def _fetch_std_one(code):
    """抓单只标准/QDII基金全量复权净值（单年异常降级跳过，避免单个远年失败拖垮整只基金）。"""
    this_year = time.localtime().tm_year
    years = list(range(2010, this_year + 1))

    def _one_year(year):
        for _ in range(3):
            seg = pc._fetch_seg(code, year)
            if seg is not None:
                return seg
        _logger.warning("std nav year fetch failed code=%s year=%d; skipping year", code, year)
        return {}

    raw_all = {}
    with ThreadPoolExecutor(max_workers=min(6, len(years))) as ex:
        for seg in ex.map(_one_year, years):
            raw_all.update(seg)
    return pc.build_fqjz_series(raw_all)


def _fetch_codes(codes):
    """获取全部去重基金历史净值（单只失败不影响其余基金）。"""
    codes = sorted(set(str(c).strip() for c in codes if c and str(c).strip()))
    if not codes:
        return {}
    cached = _load_nav_cache()
    navs = dict(cached)
    missing = [c for c in codes if not navs.get(c)]
    existing_std = [c for c in codes if c not in missing and c not in mc.NAV_FIXED_ONE]
    existing_mmf = [c for c in codes if c not in missing and c in mc.NAV_FIXED_ONE]

    updated = False
    # 1. 已有标准基金：优先按重叠锚点批量增量更新；单只失败时降级为逐只增量，避免全批被一只拖垮
    if existing_std:
        try:
            inc = pc.fetch_incremental_codes(existing_std, navs)
            navs.update(inc)
            updated = True
        except Exception as exc:
            _logger.warning("incremental std nav batch failed (%s); falling back to per-fund", exc)
            for c in existing_std:
                try:
                    inc_one = pc.fetch_incremental_codes([c], {c: navs[c]})
                    if inc_one.get(c):
                        navs[c] = inc_one[c]
                        updated = True
                except Exception as exc_one:
                    _logger.warning("incremental std nav fetch failed code=%s err=%s", c, exc_one)

    # 2. 已有货币基金：逐只增量更新
    for c in existing_mmf:
        try:
            navs[c] = _fetch_mmf_incremental(c, navs[c])
            updated = True
        except Exception as exc:
            _logger.warning("incremental mmf nav fetch failed code=%s err=%s", c, exc)

    # 3. 缺失基金：并发拉取全量历史（单只异常隔离）
    if missing:
        def _fetch_any(code):
            try:
                if code in mc.NAV_FIXED_ONE:
                    return code, _fetch_mmf_one(code)
                return code, _fetch_std_one(code)
            except Exception as exc:
                _logger.warning("missing nav fetch failed code=%s err=%s", code, exc)
                return code, {}

        with ThreadPoolExecutor(max_workers=min(6, len(missing))) as ex:
            for code, series in ex.map(_fetch_any, missing):
                if series:
                    navs[code] = series
                    updated = True

    if updated:
        atomic_write_json(NAV_CACHE, {"navs": navs})
    return navs


# ============ 单组合回测引擎（纯函数，易于离线审计） ============
def compute_combo(name, funds, threshold, navs, cost_rate=REBAL_COST_RATE, rf=RF):
    """对单个监控组合做全历史回测，返回净值曲线、绩效指标与调仓记录。"""
    if not funds:
        return None
    legs = []
    for item in funds:
        code, fname, w_pct = str(item[0]).strip(), str(item[1]), float(item[2])
        if not code or w_pct <= 0:
            continue
        legs.append({"code": code, "name": fname, "target_pct": w_pct})
    if not legs:
        return None
    total_w = sum(l["target_pct"] for l in legs)
    if total_w <= 0:
        return None
    for l in legs:
        l["weight"] = l["target_pct"] / total_w

    codes = [l["code"] for l in legs]
    weights = [l["weight"] for l in legs]
    missing_codes = [c for c in codes if not navs.get(c)]
    if missing_codes:
        _logger.warning("combo_bt skipped combo=%s reason=missing_navs codes=%s", name, ",".join(missing_codes))
        return None

    # 过滤掉每只成分基金自身为 None/NaN/<=0 的异常交易日，避免 _shares_at 除零或污染曲线
    clean_navs = {}
    for c in codes:
        clean_navs[c] = {
            d: float(v)
            for d, v in navs[c].items()
            if isinstance(v, (int, float)) and math.isfinite(v) and v > 0
        }
        if not clean_navs[c]:
            _logger.warning("combo_bt skipped combo=%s reason=no_valid_navs code=%s", name, c)
            return None

    common = set(clean_navs[codes[0]])
    for c in codes[1:]:
        common &= set(clean_navs[c])
    valid_dates = sorted(common)
    aligned_navs = clean_navs

    # 跨市场 QDII / 错日公布净值基金可能出现严格交集 <2；此时严格因果前向填充（起点取各成分首日之最大者，绝不回填未来）
    if len(valid_dates) < 2 and len(codes) > 1:
        common_start = max(min(clean_navs[c]) for c in codes)
        union_dates = sorted({d for c in codes for d in clean_navs[c] if d >= common_start})
        if len(union_dates) >= 2:
            ff_navs = {c: {} for c in codes}
            last_val = {}
            for c in codes:
                prior = [d for d in clean_navs[c] if d <= common_start]
                last_val[c] = clean_navs[c][max(prior)]
            for d in union_dates:
                for c in codes:
                    if d in clean_navs[c]:
                        last_val[c] = clean_navs[c][d]
                    ff_navs[c][d] = last_val[c]
            aligned_navs = ff_navs
            valid_dates = union_dates
            _logger.info(
                "combo_bt aligned combo=%s via causal forward-fill start=%s points=%d",
                name, common_start, len(valid_dates),
            )

    if len(valid_dates) < 2:
        _logger.warning("combo_bt skipped combo=%s reason=insufficient_common_dates count=%d", name, len(valid_dates))
        return None
    dates = valid_dates
    start, end = dates[0], dates[-1]

    def _shares_at(d, total):
        return [w * total / aligned_navs[c][d] for w, c in zip(weights, codes)]

    def _replay(band):
        sh = _shares_at(start, 1.0)
        raw, events = [], []
        pending_rebal = False
        for i, d in enumerate(dates):
            mkt = [s * aligned_navs[c][d] for s, c in zip(sh, codes)]
            v = sum(mkt)
            if pending_rebal:
                tgt_mkt = [w * v for w in weights]
                traded = sum(abs(t - m) for t, m in zip(tgt_mkt, mkt))
                v = max(1e-9, v - traded * cost_rate)
                sh = _shares_at(d, v)
                mkt = [s * aligned_navs[c][d] for s, c in zip(sh, codes)]
                pending_rebal = False
            raw.append(v)
            cur_w = [m / v for m in mkt]
            dev = sum(abs(t * 100.0 - a * 100.0) for t, a in zip(weights, cur_w)) / 2.0
            if dev > band:
                exec_d = dates[i + 1] if i + 1 < len(dates) else None
                worst = max(range(len(legs)), key=lambda k: abs(cur_w[k] - weights[k]))
                w_act = cur_w[worst] * 100.0
                w_tgt = weights[worst] * 100.0
                snap = [
                    {
                        "code": legs[k]["code"],
                        "name": legs[k]["name"],
                        "w": round(cur_w[k] * 100.0, 2),
                        "t": round(weights[k] * 100.0, 2),
                        "r": round((aligned_navs[codes[k]][d] / aligned_navs[codes[k]][start] - 1.0) * 100.0, 2),
                    }
                    for k in range(len(legs))
                ]
                events.append({
                    "date": d,
                    "exec_date": exec_d,
                    "dev": round(dev, 2),
                    "leg": legs[worst]["name"],
                    "leg_code": legs[worst]["code"],
                    "weight": round(w_act, 2),
                    "target": round(w_tgt, 2),
                    "direction": "超配" if w_act >= w_tgt else "低配",
                    "snap": snap,
                })
                pending_rebal = True
        return [v / raw[0] * 100.0 for v in raw], events

    thr = float(threshold)
    vals_rb, events_rb = _replay(thr)
    vals_bh, _ = _replay(float("inf"))
    st_rb = nav_stats(vals_rb, dates, rf=rf)
    st_bh = nav_stats(vals_bh, dates, rf=rf)
    return {
        "combo": name,
        "start": start,
        "end": end,
        "points": len(dates),
        "threshold": thr,
        "rf": rf,
        "cost_rate": cost_rate,
        "dates": dates,
        "legs": legs,
        "rebal": dict(st_rb, values=vals_rb, events=events_rb),
        "bh": dict(st_bh, values=vals_bh),
    }


def _compute_uncached(snap=None):
    if snap is None:
        snap_path, _ = resolve_snapshot_path(BASE)
        snap = read_json(snap_path)
    if not isinstance(snap, dict) or not isinstance(snap.get("combos"), dict):
        return {}
    threshold = float(snap.get("threshold", 10.0))
    combos = snap["combos"]
    all_codes = []
    for c in combos.values():
        for item in c.get("funds") or []:
            if item and item[0] and str(item[0]).strip():
                all_codes.append(str(item[0]).strip())
    navs = _fetch_codes(all_codes)
    if not navs:
        _logger.warning("combo_bt skipped all combos reason=no_navs")
        return None
    out = {}
    for name, c in combos.items():
        try:
            bt = compute_combo(name, c.get("funds") or [], threshold, navs)
        except Exception as exc:
            _logger.warning("combo_bt failed combo=%s err=%s", name, exc)
            bt = None
        if bt is not None:
            out[name] = bt
    if not out:
        _logger.warning("combo_bt computed 0/%d combos; refusing to cache empty result", len(combos))
        return None
    if len(out) < len(combos):
        skipped = [n for n in combos if n not in out]
        _logger.warning("combo_bt partial result %d/%d skipped=%s", len(out), len(combos), ",".join(skipped))
    return out


def compute(force=False, snap=None):
    """返回 {combo_name: backtest_dict}（线程安全 Singleflight TTL 缓存）。"""
    if snap is not None:
        return _compute_uncached(snap=snap)
    return _CACHE.get_or_compute(_compute_uncached, force=force) or {}


# ============ 页面渲染与图表序列化 ============
def _fmt_signed(v, digits=1, suffix="%"):
    if v is None:
        return "—"
    return "{}{:.{d}f}{}".format("+" if v >= 0 else "", v, suffix, d=digits)


def _fmt_num(v, digits=2, suffix=""):
    if v is None:
        return "—"
    return "{:.{d}f}{}".format(v, suffix, d=digits)


def render_row_badge(bt):
    """组合列表行内的紧凑绩效速览（桌面端展示，移动端自动隐藏）。"""
    if not bt or not bt.get("rebal"):
        return ""
    rb = bt["rebal"]
    ann = rb.get("ann")
    mdd = rb.get("mdd")
    sh = rb.get("sharpe")
    tone = "is-up" if (ann is not None and ann >= 0) else "is-dn"
    return (
        '<span class="rank-perf" title="按阈值调仓历史回测（{s} → {e}）">'
        '年化 <b class="{tone}">{ann}</b>'
        '<i>·</i>回撤 <b>{mdd}</b>'
        '<i>·</i>夏普 <b>{sh}</b>'
        '</span>'
    ).format(
        s=_html.escape(bt["start"]),
        e=_html.escape(bt["end"]),
        tone=tone,
        ann=_fmt_signed(ann, 1, "%"),
        mdd=_fmt_num(mdd, 1, "%"),
        sh=_fmt_num(sh, 2),
    )


def render_combo_section(idx, bt):
    """渲染单个组合展开区内的净值曲线、核心绩效指标与调仓记录。"""
    if not bt or not bt.get("rebal") or not bt.get("bh"):
        return ""
    rb = bt["rebal"]
    bh = bt["bh"]
    thr = bt["threshold"]
    thr_txt = "{:g}".format(round(thr, 2))
    events = rb.get("events") or []

    ret_tone = "var(--over)" if rb["ret"] >= 0 else "var(--under)"
    ann_tone = "var(--over)" if rb["ann"] >= 0 else "var(--under)"
    calmar_txt = "{:.2f}".format(rb["calmar"]) if rb.get("calmar") is not None else "—"

    kpis_html = (
        '<div class="cb-kpis">'
        '<div class="cb-kpi"><span>累计收益</span>'
        '<b style="color:{rt}">{ret}</b>'
        '<small>买入持有 {bh_ret}</small></div>'
        '<div class="cb-kpi"><span>年化收益 (CAGR)</span>'
        '<b style="color:{at}">{ann}</b>'
        '<small>买入持有 {bh_ann}</small></div>'
        '<div class="cb-kpi"><span>最大回撤</span>'
        '<b style="color:var(--under)">{mdd}</b>'
        '<small>买入持有 {bh_mdd}</small></div>'
        '<div class="cb-kpi"><span>夏普比率</span>'
        '<b>{sh}</b>'
        '<small>波动 {vol} · 卡玛 {cal}</small></div>'
        '<div class="cb-kpi"><span>调仓次数</span>'
        '<b>{nev} 次</b>'
        '<small>{start} → {end}</small></div>'
        '</div>'
    ).format(
        rt=ret_tone, ret=_fmt_signed(rb["ret"], 1, "%"),
        bh_ret=_fmt_signed(bh["ret"], 1, "%"),
        at=ann_tone, ann=_fmt_signed(rb["ann"], 1, "%"),
        bh_ann=_fmt_signed(bh["ann"], 1, "%"),
        mdd=_fmt_num(rb["mdd"], 1, "%"),
        bh_mdd=_fmt_num(bh["mdd"], 1, "%"),
        sh=_fmt_num(rb["sharpe"], 2),
        vol=_fmt_num(rb["vol"], 1, "%"),
        cal=calmar_txt,
        nev=len(events),
        start=_html.escape(bt["start"]),
        end=_html.escape(bt["end"]),
    )

    chart_html = (
        '<div class="cb-chart-wrap" data-cb-host="{i}">'
        '<div class="cb-ctrl">'
        '<div class="cb-legend">'
        '<span><i style="background:var(--futu)"></i>{thr}pp 偏离调仓</span>'
        '<span><i class="dash" style="border-color:var(--faint2)"></i>买入持有（不平衡）</span>'
        '</div>'
        '<div class="pm-range" id="cbRange{i}" role="group" aria-label="净值区间">'
        '<button type="button" data-span="1y">近1年</button>'
        '<button type="button" data-span="3y">近3年</button>'
        '<button type="button" data-span="all" class="on">全部</button>'
        '</div>'
        '</div>'
        '<div class="cb-chart">'
        '<canvas id="cbCanvas{i}" role="img" aria-label="{combo} 净值曲线"></canvas>'
        '<div class="pf-tip" id="cbTip{i}"></div>'
        '</div>'
        '<div class="cb-hint">滚轮缩放 · 拖动平移 · 双击复位 · 点击蓝点查看调仓日持仓快照</div>'
        '<div class="cb-snap" id="cbSnap{i}" hidden></div>'
        '</div>'
    ).format(i=idx, thr=thr_txt, combo=_html.escape(str(bt["combo"])))

    # 调仓记录（按时间倒序展示，最近调仓排最前）
    if events:
        ev_rows = []
        total_ev = len(events)
        for rev_pos, e in enumerate(reversed(events)):
            seq_no = total_ev - rev_pos
            exec_txt = e["exec_date"] if e.get("exec_date") else "待 T+1"
            dir_cls = "over" if e["direction"] == "超配" else "under"
            ev_rows.append(
                '<tr class="cb-ev-row" data-cb-idx="{i}" data-ev-date="{d}">'
                '<td class="cb-col-no">#{no}</td>'
                '<td class="cb-col-dt">{d} <span class="cb-arr">→</span> {ex}</td>'
                '<td class="cb-col-dev"><b>{dev:.2f}pp</b></td>'
                '<td class="cb-col-leg">{leg} <span class="cb-code">{code}</span></td>'
                '<td class="cb-col-w">{w:.1f}% / {t:.1f}% <span class="{dcls}">{dir}</span></td>'
                '</tr>'.format(
                    i=idx, no=seq_no,
                    d=_html.escape(e["date"]), ex=_html.escape(exec_txt),
                    dev=e["dev"], leg=_html.escape(e["leg"]),
                    code=_html.escape(e["leg_code"]),
                    w=e["weight"], t=e["target"],
                    dcls=dir_cls, dir=_html.escape(e["direction"]),
                )
            )
        ev_body = (
            '<div class="cb-ev-scroll">'
            '<table class="cb-ev-tbl">'
            '<thead><tr>'
            '<th>#</th><th>触发日 → 执行日</th><th>组合偏离</th><th>最大偏离标的</th><th>实际 / 目标</th>'
            '</tr></thead>'
            '<tbody>' + "".join(ev_rows) + '</tbody>'
            '</table></div>'
        )
    else:
        ev_body = (
            '<div class="cb-ev-empty">回测区间（{s} → {e}）内未触发调仓，最大组合偏离未超 {thr}pp。</div>'
        ).format(s=_html.escape(bt["start"]), e=_html.escape(bt["end"]), thr=thr_txt)

    ev_html = (
        '<div class="cb-ev-wrap">'
        '<div class="cb-ev-head">'
        '<b>调仓记录</b>'
        '<span>共 {n} 次 · 偏离 &gt; {thr}pp 触发 · T+1 执行 · 单边 0.3% 摩擦</span>'
        '</div>'
        '{body}'
        '</div>'
    ).format(n=len(events), thr=thr_txt, body=ev_body)

    note_html = (
        '<div class="cb-note">'
        '回测口径：起点 {s}（{nl} 只成分基金共同首日）→ 截至 {e}（共 {pts} 个交易日）；'
        '分红再投资复权净值（FQJZ，货币基金按每万份收益日复利）；'
        '夏普率按日收益算术年化（RF={rf:.0f}%），年化收益为几何年化（CAGR）。'
        '</div>'
    ).format(
        s=_html.escape(bt["start"]), e=_html.escape(bt["end"]),
        nl=len(bt["legs"]), pts=bt["points"], rf=bt["rf"] * 100.0,
    )

    return '<div class="cb-panel">' + kpis_html + chart_html + ev_html + note_html + '</div>'


def chart_payload_all(indexed_bts):
    """将全部组合的净值曲线与调仓事件打包为单个紧凑 JSON（key 为 1-based 字符串索引）。"""
    out = {}
    for idx, bt in indexed_bts:
        if not bt or not bt.get("rebal") or not bt.get("bh"):
            continue
        dates = bt["dates"]
        d_idx = {d: i for i, d in enumerate(dates)}
        rb = bt["rebal"]
        bh = bt["bh"]
        ev_list = []
        for e in rb.get("events") or []:
            if e["date"] not in d_idx:
                continue
            ev_list.append({
                "i": d_idx[e["date"]],
                "d": e["date"],
                "ex": e.get("exec_date") or "",
                "dev": round(e["dev"], 2),
                "leg": e["leg"],
                "s": [[x["name"], x["w"], x["t"], x["r"]] for x in e.get("snap") or []],
            })
        out[str(idx)] = {
            "name": bt["combo"],
            "thr": round(bt["threshold"], 2),
            "d": dates,
            "rb": [round(v, 2) for v in rb["values"]],
            "bh": [round(v, 2) for v in bh["values"]],
            "ev": ev_list,
        }
    return json.dumps(out, separators=(",", ":"), ensure_ascii=False).replace("<", "\\u003c")


# ============ 样式与交互脚本（复用 window.PMChart） ============
CSS = """
.rank-perf{display:inline-flex;align-items:center;gap:5px;font-size:12px;color:var(--muted);
background:var(--surface);border:1px solid var(--line);border-radius:5px;padding:2px 8px;
white-space:nowrap;flex-shrink:0;font-variant-numeric:tabular-nums}
.rank-perf b{color:var(--ink);font-weight:650}
.rank-perf b.is-up{color:var(--over)}
.rank-perf b.is-dn{color:var(--under)}
.rank-perf i{font-style:normal;color:var(--line-strong)}
.cb-panel{margin:8px 0 12px 36px;display:flex;flex-direction:column;gap:10px;min-width:0}
.cb-kpis{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:8px}
.cb-kpi{background:var(--surface);border:1px solid var(--line);border-radius:6px;padding:10px 12px;
display:flex;flex-direction:column;gap:3px;min-width:0;font-variant-numeric:tabular-nums}
.cb-kpi span{font-size:12px;color:var(--muted);font-weight:500}
.cb-kpi b{font:700 18px/1.2 var(--num);color:var(--ink);letter-spacing:-.02em}
.cb-kpi small{font-size:11.5px;color:var(--faint2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.cb-chart-wrap{background:var(--surface);border:1px solid var(--line);border-radius:6px;padding:12px 14px 10px}
.cb-ctrl{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:8px}
.cb-legend{display:flex;align-items:center;gap:14px;flex-wrap:wrap;font-size:12.5px;color:var(--muted)}
.cb-legend span{display:inline-flex;align-items:center;gap:6px}
.cb-legend i{display:inline-block;width:14px;height:2.5px;border-radius:2px}
.cb-legend i.dash{height:0;border-top:2px dashed var(--faint2);background:none}
.cb-chart{position:relative;height:210px;width:100%}
.cb-chart canvas{display:block;width:100%;height:100%}
.cb-hint{margin-top:6px;font-size:11.5px;color:var(--faint2)}
.cb-snap{margin-top:8px;padding:10px 12px;background:var(--card);border:1px solid var(--line-strong);
border-left:3px solid var(--futu);border-radius:6px;font-size:12.5px;color:var(--strong);font-variant-numeric:tabular-nums}
.cb-snap-h{display:flex;align-items:flex-start;justify-content:space-between;flex-wrap:wrap;gap:4px 8px;margin-bottom:6px;color:var(--ink);font-weight:650;min-width:0;overflow-wrap:anywhere}
.cb-snap-x{background:transparent;border:0;color:var(--muted);cursor:pointer;font-size:13px;padding:0 4px;flex-shrink:0}
.cb-snap-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:4px 14px}
.cb-snap-row{display:flex;justify-content:space-between;flex-wrap:wrap;gap:2px 8px;font-size:12px;min-width:0;overflow-wrap:anywhere}
.cb-ev-wrap{background:var(--surface);border:1px solid var(--line);border-radius:6px;padding:10px 14px;min-width:0}
.cb-ev-head{display:flex;align-items:baseline;justify-content:space-between;flex-wrap:wrap;gap:6px;margin-bottom:8px}
.cb-ev-head b{font-size:13.5px;color:var(--ink);font-weight:650}
.cb-ev-head span{font-size:12px;color:var(--muted);overflow-wrap:break-word}
.cb-ev-scroll{max-height:210px;overflow-x:auto;overflow-y:auto;-webkit-overflow-scrolling:touch;border:1px solid var(--line);border-radius:5px;background:var(--card)}
.cb-ev-tbl{width:100%;border-collapse:collapse;font-size:12.5px;font-variant-numeric:tabular-nums}
.cb-ev-tbl th{position:sticky;top:0;background:var(--surface-2);color:var(--muted);font-weight:600;
text-align:left;padding:6px 10px;border-bottom:1px solid var(--line);white-space:nowrap}
.cb-ev-tbl td{padding:6px 10px;border-bottom:1px solid var(--grid-line);color:var(--strong);white-space:nowrap}
.cb-ev-tbl tr:last-child td{border-bottom:0}
.cb-ev-row{cursor:pointer;transition:background-color .14s var(--ease)}
.cb-ev-row:hover{background:var(--row-hover)}
.cb-col-no{color:var(--faint2);width:36px}
.cb-arr{color:var(--faint)}
.cb-col-dev b{color:var(--futu)}
.cb-code{color:var(--muted);font-size:11.5px;background:var(--surface-2);padding:1px 5px;border-radius:3px;margin-left:4px}
.cb-col-w .over{color:var(--over);font-weight:650;margin-left:4px}
.cb-col-w .under{color:var(--under);font-weight:650;margin-left:4px}
.cb-ev-empty{font-size:12.5px;color:var(--muted);padding:4px 0}
.cb-note{font-size:12px;color:var(--faint2);line-height:1.55;overflow-wrap:break-word}
@media(max-width:900px){
.rank-perf{display:none}
.cb-kpis{grid-template-columns:repeat(3,minmax(0,1fr))}
}
@media(max-width:720px){
.cb-panel{margin-left:0}
.cb-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}
.cb-chart{height:185px}
.cb-snap-grid{grid-template-columns:1fr}
.cb-ev-tbl{font-size:12px}
.cb-ev-tbl th,.cb-ev-tbl td{padding:5px 7px}
}
"""

CHART_JS = r"""
window.PMComboCharts = (function () {
  var el = document.getElementById('cbData');
  var ALL = null;
  try { ALL = el ? JSON.parse(el.textContent || '{}') : {}; } catch (e) { ALL = {}; }
  var inst = {};

  function showSnap(snapEl, ev, thr) {
    if (!snapEl || !ev) return;
    var rows = (ev.s || []).map(function (r) {
      var nm = r[0], w = Number(r[1]).toFixed(1), t = Number(r[2]).toFixed(1), ret = Number(r[3]);
      var rc = ret >= 0 ? 'var(--over)' : 'var(--under)';
      var rs = (ret >= 0 ? '+' : '') + ret.toFixed(1) + '%';
      return '<div class="cb-snap-row"><span>' + nm + '</span><span>权重 <b>' + w + '%</b> / ' + t + '% · <b style="color:' + rc + '">' + rs + '</b></span></div>';
    }).join('');
    var exTxt = ev.ex ? (' → 执行日 ' + ev.ex) : '（待 T+1 执行）';
    snapEl.innerHTML =
      '<div class="cb-snap-h">' +
      '<span>调仓触发 ' + ev.d + exTxt + ' · 偏离 ' + Number(ev.dev).toFixed(2) + 'pp（阈值 ' + thr + 'pp）</span>' +
      '<button type="button" class="cb-snap-x" aria-label="关闭">✕</button>' +
      '</div><div class="cb-snap-grid">' + rows + '</div>';
    snapEl.hidden = false;
    var x = snapEl.querySelector('.cb-snap-x');
    if (x) x.onclick = function () { snapEl.hidden = true; };
  }

  function initOne(id) {
    if (!window.PMChart) return null;
    var D = ALL[String(id)];
    var canvas = document.getElementById('cbCanvas' + id);
    if (!D || !canvas || !D.d || D.d.length < 2) return null;
    var tip = document.getElementById('cbTip' + id);
    var snap = document.getElementById('cbSnap' + id);
    var rangeEl = document.getElementById('cbRange' + id);
    var host = canvas.closest('.cb-chart-wrap') || document.documentElement;
    var n = D.d.length;
    var view = { a: 0, b: n - 1 };
    var hover = -1, pinned = -1, geom = null;
    var MINSPAN = Math.min(20, n - 1);
    var evByIdx = {};
    (D.ev || []).forEach(function (e) { evByIdx[e.i] = e; });

    function draw() {
      var prep = PMChart.prepCanvas(canvas);
      if (!prep) return;
      var ctx = prep.ctx, w = prep.w, h = prep.h;
      var padL = 46, padR = 14, padT = 12, padB = 24;
      var pw = w - padL - padR, ph = h - padT - padB;
      if (pw <= 10 || ph <= 10) return;
      var i0 = Math.max(0, Math.floor(view.a));
      var i1 = Math.min(n - 1, Math.ceil(view.b));
      var span = Math.max(1, view.b - view.a);
      var X = function (i) { return padL + (i - view.a) / span * pw; };

      var baseRb = D.rb[i0] || 100.0;
      var baseBh = D.bh[i0] || 100.0;
      var rbRel = [], bhRel = [];
      for (var i = 0; i < n; i++) {
        rbRel.push((D.rb[i] / baseRb - 1.0) * 100.0);
        bhRel.push((D.bh[i] / baseBh - 1.0) * 100.0);
      }
      var bd = PMChart.bounds([rbRel, bhRel], i0, i1, [0], 4);
      var Y = function (v) { return padT + (bd.max - v) / (bd.max - bd.min) * ph; };

      // 水平网格与 Y 轴刻度
      ctx.font = '500 10.5px "DIN Alternate",ui-monospace,"SF Mono",Menlo,sans-serif';
      ctx.textAlign = 'right';
      ctx.textBaseline = 'middle';
      for (var yv = bd.min; yv <= bd.max + bd.step * 0.25; yv += bd.step) {
        var gy = Y(yv);
        if (gy < padT - 2 || gy > padT + ph + 2) continue;
        PMChart.drawGridY(ctx, host, gy, padL, w, padR, Math.abs(yv) < 1e-6);
        ctx.fillStyle = PMChart.cv(host, '--faint2') || '#64748b';
        ctx.fillText((yv > 0 ? '+' : '') + Math.round(yv) + '%', padL - 6, gy);
      }
      PMChart.drawXAxis(ctx, host, function (k) { return D.d[k]; }, view, i0, i1, w, h, padL, padR, padT, padB, ph, X);

      var ptsBh = [], ptsRb = [];
      for (var k = i0; k <= i1; k++) {
        var px = X(k);
        ptsBh.push({ x: px, y: Y(bhRel[k]) });
        ptsRb.push({ x: px, y: Y(rbRel[k]) });
      }
      var cFutu = PMChart.cv(host, '--futu') || '#0038d1';
      var cMuted = PMChart.cv(host, '--faint2') || '#64748b';
      PMChart.fillArea(ctx, ptsRb, padT + ph, padT, cFutu, 0.14);
      PMChart.strokePts(ctx, ptsBh, cMuted, 1.3, [4, 3]);
      PMChart.strokePts(ctx, ptsRb, cFutu, 2.0, []);
      if (ptsRb.length) {
        var lastP = ptsRb[ptsRb.length - 1];
        PMChart.drawEndDot(ctx, host, lastP.x, lastP.y, cFutu, 2.6);
      }

      // 调仓触发点圆点
      var dots = [];
      (D.ev || []).forEach(function (ev) {
        if (ev.i < i0 || ev.i > i1) return;
        var ex = X(ev.i), ey = Y(rbRel[ev.i]);
        dots.push({ x: ex, y: ey, ev: ev });
        ctx.save();
        ctx.beginPath();
        ctx.arc(ex, ey, 3.8, 0, Math.PI * 2);
        ctx.fillStyle = cFutu;
        ctx.fill();
        ctx.strokeStyle = PMChart.cv(host, '--card') || '#ffffff';
        ctx.lineWidth = 1.5;
        ctx.stroke();
        ctx.restore();
      });

      geom = { padL: padL, padR: padR, padT: padT, padB: padB, pw: pw, ph: ph, dots: dots };

      var active = hover >= 0 ? hover : pinned;
      if (active >= i0 && active <= i1) {
        var hx = X(active);
        PMChart.drawCrosshair(ctx, host, hx, padT, ph, D.d[active], w, h, padB, padL, padR);
        PMChart.drawFocusDot(ctx, host, hx, Y(rbRel[active]), cFutu, 3.3);
        PMChart.drawFocusDot(ctx, host, hx, Y(bhRel[active]), cMuted, 2.6);
        var evHit = evByIdx[active];
        var evLine = evHit
          ? '<div style="margin-top:4px;padding-top:4px;border-top:1px solid var(--line)"><b>调仓触发</b><em>' + Number(evHit.dev).toFixed(2) + 'pp</em></div>'
          : '';
        var html =
          '<div class="pf-tip-d">' + D.d[active] + '</div>' +
          '<div><i style="background:' + cFutu + '"></i>' + D.thr + 'pp 调仓<em>' + PMChart.fmt(rbRel[active], 1) + '%</em></div>' +
          '<div><i style="background:' + cMuted + '"></i>买入持有<em>' + PMChart.fmt(bhRel[active], 1) + '%</em></div>' +
          evLine;
        PMChart.placeTip(tip, html, hx, w, padT);
      } else if (tip) {
        tip.style.display = 'none';
      }
    }

    var rangeCtrl = PMChart.bindRange(rangeEl, {
      getHi: function () { return n - 1; },
      getDate: function (i) { return D.d[i]; },
      view: view,
      getMinSpan: function () { return MINSPAN; },
      onChange: function () { hover = -1; pinned = -1; draw(); }
    });

    PMChart.bindInteractive({
      main: canvas,
      view: view,
      getHi: function () { return n - 1; },
      getMinSpan: function () { return MINSPAN; },
      getGeom: function () { return geom; },
      onHover: function (idx) { hover = idx; },
      onClick: function (p, g) {
        pinned = p.idx; hover = -1;
        if (g && g.dots) {
          for (var j = 0; j < g.dots.length; j++) {
            var dt = g.dots[j];
            if (Math.hypot(p.x - dt.x, p.y - dt.y) <= 12) {
              showSnap(snap, dt.ev, D.thr);
              return true;
            }
          }
        }
        return true;
      },
      onReset: function () {
        view.a = 0; view.b = n - 1; hover = -1; pinned = -1;
        if (snap) snap.hidden = true;
      },
      onViewport: function () { rangeCtrl.sync(); },
      redraw: draw
    });

    return {
      redraw: draw,
      focusDate: function (dateStr) {
        for (var j = 0; j < (D.ev || []).length; j++) {
          if (D.ev[j].d === dateStr) {
            pinned = D.ev[j].i;
            showSnap(snap, D.ev[j], D.thr);
            draw();
            return;
          }
        }
      }
    };
  }

  function ensure(id) {
    var key = String(id);
    if (!ALL[key]) return;
    if (!inst[key]) {
      inst[key] = initOne(key);
    }
    if (inst[key]) {
      requestAnimationFrame(function () { inst[key].redraw(); });
    }
  }

  document.addEventListener('click', function (e) {
    var tr = e.target && e.target.closest ? e.target.closest('.cb-ev-row') : null;
    if (!tr) return;
    var cid = tr.getAttribute('data-cb-idx');
    var dt = tr.getAttribute('data-ev-date');
    if (cid && dt) {
      ensure(cid);
      if (inst[cid]) inst[cid].focusDate(dt);
    }
  });

  return { ensure: ensure };
})();
"""
