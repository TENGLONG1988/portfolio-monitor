#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""永久低谷轮动策略引擎（/perm-regime）：常态持有永久投资组合，中证 500 进入低谷区切换至「滚 IC + 场内永久组合双池」。

与 /regime（股息率 D8 ⇄ 滚 IC+永久双池）采用完全一致的 A2+E3a 严格因果进出场信号与 T+1 执行框架：
1. 两种运行态：
   - 防守态（PERMANENT，常态）：100% 持有场内永久投资组合（/permanent 主策略，原生 ±40% 偏离阈值再平衡）。
   - 进攻态（IC_DUAL，低谷）：按当期总资金独立复位 1.0× 名义切入「IC + 场内永久投资组合双池 v1」
     （35% 期货保证金池 + 65% 场内永久投资组合，15% 公司保证金、波动率自适应目标水位、T+1 严格交收）。
2. 严格因果进出场判定（直接复用 regime_switch_core.compute_regime_signals，零重复逻辑）：
   - 入场（A2）：满足预热期（>=250 日）与冷却期（>=60 交易日）后，
     满足「中证 500 5Y 滚动分位 <= 25% 且 近 3 日 IC 季月年化贴水中位数 >= 8.0%」，或极端深坑兜底「5Y 分位 <= 10%」。
   - 出场（E3a）：持有至少 20 交易日后，站上「5Y 滚动分位 >= 65%」打开右侧止盈开关，此后收盘跌破 MA60 退出。
3. 更低的物理切换摩擦（0.20% 保守双边）：
   - 常态本就持有 100% 永久投资组合，切入双池时 65% 永久底仓不动，仅需腾挪 35% ETF 筹措期货保证金池；
   - 叠加 IC 建仓/平仓滑点（已在 dual_pool_core 中按每腿 1.0 点计入），单次切换再额外扣除 0.20% 保守摩擦（覆盖 35% ETF 换手与 QDII 溢价缓冲）。
4. 零股息率依赖：不依赖 /dividend 预热，仅需 /permanent 与 IC 期货缓存即可独立运行。
"""
import datetime
import html as _html
import json
import os
import sys

_BASE = os.path.dirname(os.path.abspath(__file__))
if _BASE not in sys.path:
    sys.path.insert(0, _BASE)

import dual_pool_core as dpc
import futures_engine as fe
import permanent_core as pc
import regime_switch_core as rsc
import roll_futures_core as rfc
from cache_io import TTLCache
from metrics import RF, nav_stats

# 永久底仓 65% 不动，仅腾挪 35% ETF 进出期货保证金池；保守计入 0.20% 单次切换摩擦
SWITCH_FRICTION = 0.0020

_CACHE = TTLCache(ttl=1800)

PR_CSS = rsc.RS_CSS
PR_CHART_JS = rsc.RS_CHART_JS.replace(
    "常态防守态 · 股息率D8",
    "常态防守态 · 永久投资组合",
)


def _esc(s):
    return _html.escape(str(s or ""), quote=True)


def _fmt_pct(v):
    return "—" if v is None else "{:+.1f}%".format(v)


def _fmt_ratio(v):
    return "—" if v is None else "{:.2f}".format(v)


def simulate_perm_regime(dates, spot_map, perm_nav_map, dual_nav_map,
                         ic_ann_disc_map=None, switch_friction=SWITCH_FRICTION,
                         dual_leg_runner=None, **signal_kwargs):
    """复用 regime_switch_core 严格 T+1 回测引擎，将防守态基准替换为永久投资组合。"""
    sim = rsc.simulate_regime_switch(
        dates, spot_map, perm_nav_map, dual_nav_map,
        ic_ann_disc_map=ic_ann_disc_map,
        switch_friction=switch_friction,
        dual_leg_runner=dual_leg_runner,
        **signal_kwargs,
    )
    # 规范化语义字段（保留原字段兼容，同时提供 perm_* 语义别名）
    sim["perm_nav"] = sim["div_nav"]
    sim["perm_stats"] = sim["div_stats"]
    sim["switch_friction"] = switch_friction
    for c in sim["cycles"]:
        c["perm_ret"] = c["div_ret"]
    return sim


def _compute_uncached():
    rf_cache = rfc._load_cache()
    if not rf_cache:
        rf_res = rfc.compute()
        rf_cache = rfc._load_cache() if rf_res else None
    perm = pc.compute()
    if not rf_cache or not perm or not perm.get("dates") or not perm.get("values"):
        return None
    perm_navs = pc.read_json(pc._NAV_CACHE)["navs"]

    ic_data = rf_cache.get("IC") or {}
    fut, spot = ic_data.get("fut") or {}, ic_data.get("spot") or {}
    meta = fe.build_meta("IC", fut)
    if not fut or not spot or not meta:
        return None

    perm_strat_map = dict(zip(perm["dates"], perm["values"]))
    perm_common = set.intersection(*[set(perm_navs[c]) for c in dpc.PERM_CODES])
    ic_valid = {
        d for d in (set(spot) & perm_common & set(perm_strat_map))
        if fe.candidates(fut, spot, meta, d, datetime.date.fromisoformat(d))
    }
    common_dates = sorted(ic_valid)
    if len(common_dates) < 260:
        return None

    near, far, _, qmap = fe.gap_signals(fut, spot, meta, common_dates, fe.WINDOW)

    # 每日 IC 季月年化贴水率（严格仅用当日已收盘合约，零未来函数）
    ic_ann_disc = {}
    for d in common_dates:
        f_code = far.get(d) or near.get(d)
        fp = fe._close_of(fut.get(f_code, {}).get(d)) if f_code else None
        sp = spot.get(d)
        dl = (meta[f_code] - datetime.date.fromisoformat(d)).days if f_code in meta else 0
        if fp and sp and dl > 0:
            ic_ann_disc[d] = fe.ann_discount(sp, fp, dl)

    # 1) 全周期连续 IC 双池 v1 基准（对比用）
    dual_res = dpc.simulate_dual_pool(
        "IC", fut, spot, meta, perm_navs, common_dates, near, far, qmap,
        capital_ratio=1.0, use_bridge=False, dynamic_target=True, use_iv_linkage=False,
    )
    if not dual_res:
        return None
    dual_map = dict(zip(common_dates, dual_res["nav"]))

    # 2) 每轮进攻窗口独立按 1.0× 总资金复位模拟 IC 双池 v1
    def _run_ic_leg(start_d, end_d):
        sub_d = [d for d in common_dates if start_d <= d <= end_d]
        if len(sub_d) < 2:
            return None
        return dpc.simulate_dual_pool(
            "IC", fut, spot, meta, perm_navs, sub_d, near, far, qmap,
            capital_ratio=1.0, use_bridge=False, dynamic_target=True, use_iv_linkage=False,
        )

    # 3) 中证 500 现货基准（归一化至 100，便于对照低谷入场与右侧出场时机）
    s0 = float(spot[common_dates[0]])
    spot_norm = [float(spot[d]) / s0 * 100.0 for d in common_dates]
    spot_stats = nav_stats(spot_norm, common_dates, rf=RF)

    sim = simulate_perm_regime(
        common_dates, spot, perm_strat_map, dual_map,
        ic_ann_disc_map=ic_ann_disc,
        switch_friction=SWITCH_FRICTION,
        dual_leg_runner=_run_ic_leg,
    )
    sim["ready"] = True
    sim["spot_nav"] = spot_norm
    sim["spot_stats"] = spot_stats
    sim["dual_meta"] = {
        "max_risk_deg": dual_res["max_risk_deg"],
        "l1_draws": dual_res["l1_draws"],
        "recycles": dual_res["recycles"],
        "liquidated": dual_res["liquidated"],
        "stale_pos_days": dual_res.get("stale_pos_days", 0),
    }
    return sim


def compute(force=False):
    """产出永久低谷轮动策略回测与当日信号（线程安全 TTL 缓存）。"""
    return _CACHE.get_or_compute(_compute_uncached, force=force)


def render_block(series):
    """渲染「永久低谷轮动」完整网页板块（温度计 + 现实放行门 + 交互曲线 + 指标卡 + 逐轮超额表 + 切换流水）。"""
    if not series:
        return ""
    lt = series["latest"]
    is_off = (lt["active_regime"] == "IC_DUAL")
    hero_cls = "rs-hero is-offense" if is_off else "rs-hero is-defense"
    if is_off and lt.get("armed_exit"):
        state_txt = "低谷进攻态（右侧止盈监控中 · 破 MA60 退）"
    elif is_off:
        state_txt = "A 股低谷进攻态 · 滚 IC + 永久组合双池"
    else:
        state_txt = "常态防守态 · 永久投资组合"

    disc_txt = "{:+.1f}%".format(lt["basis_med3"]) if lt.get("basis_med3") is not None else "—"
    ma_diff = ((lt["spot"] / lt["ma60"] - 1.0) * 100.0) if lt.get("ma60") else 0.0
    fric_pct = series.get("switch_friction", SWITCH_FRICTION) * 100.0

    hero = (
        '<div class="{cls}">'
        '<div class="rs-state"><small>当前执行状态（截至 {dt}）</small><strong>{st}</strong></div>'
        '<div class="rs-kpi"><span>中证 500 现货</span><b>{sp:,.1f}</b><em>相对 MA60 {md:+.1f}%</em></div>'
        '<div class="rs-kpi"><span>5 年滚动分位</span><b>{pct:.1f}%</b><em>进 ≤25%(兜底10%) / 启退 ≥65%</em></div>'
        '<div class="rs-kpi"><span>IC 季月 3 日中位贴水</span><b>{disc}</b><em>进场共振门槛 ≥ +8.0%</em></div>'
        '<div class="rs-kpi"><span>60 日均线（MA60）</span><b>{ma:,.1f}</b><em>过 65% 后跌破即退</em></div>'
        '</div>'
    ).format(
        cls=hero_cls, dt=_esc(lt["date"]), st=_esc(state_txt),
        sp=lt["spot"], md=ma_diff, pct=lt["pct_5y"], disc=_esc(disc_txt), ma=lt["ma60"],
    )

    rg = series["reality_gate"]
    gate_cls = "rs-gate pass" if rg["pass"] else "rs-gate fail"
    gate_lbl = "✓ 现实放行门通过" if rg["pass"] else "⚠ 现实放行门未通过（建议死守纯永久投资组合）"
    gate_bar = (
        '<div class="{cls}">'
        '<span><b>{lbl}</b> · 相对纯永久投资组合年化净超额 '
        '<span class="{ac}">{aa:+.2f}%</span>（门槛 ≥ +1.50%）</span>'
        '<span>夏普差值 <span class="{sc}">{sd:+.2f}</span> · 逐轮胜率 <b>{w}/{t}</b>（扣 {fp:.2f}% 切仓摩擦）</span>'
        '</div>'
    ).format(
        cls=gate_cls, lbl=gate_lbl,
        ac="up" if rg["ann_alpha"] >= 0 else "down", aa=rg["ann_alpha"],
        sc="up" if rg["sharpe_diff"] >= 0 else "down", sd=rg["sharpe_diff"],
        w=rg["wins"], t=rg["total"], fp=fric_pct,
    )

    lines_cfg = [
        ("rot", "永久低谷轮动（主策略）", "var(--rs-main)", 2.4, series["rot_nav"], series["rot_stats"]),
        ("perm", "纯永久投资组合", "var(--rs-div)", 1.7, series["perm_nav"], series["perm_stats"]),
        ("dual", "纯 IC+永久双池", "var(--rs-dual)", 1.7, series["dual_nav"], series["dual_stats"]),
        ("spot", "中证 500 现货", "var(--rs-perm)", 1.4, series["spot_nav"], series["spot_stats"]),
    ]
    payload = {
        "d": series["dates"],
        "reg": [1 if x == "IC_DUAL" else 0 for x in series["regime_path"]],
        "lines": [
            {"key": k, "label": lbl, "color": col, "width": w, "v": [round(x, 3) for x in v]}
            for k, lbl, col, w, v, _ in lines_cfg
        ],
    }
    legend = "".join(
        '<button type="button" data-key="{k}" aria-pressed="true" style="--sw:{c}">'
        '<i></i>{lbl}<em>{ret:+.1f}%</em></button>'.format(
            k=k, c=col, lbl=lbl, ret=st["ret"])
        for k, lbl, col, _, _, st in lines_cfg
    )
    cards = []
    for k, lbl, col, _, _, st in lines_cfg:
        extra_row = (
            '<div class="rs-mrow"><span>防守 / 进攻占比</span><em>{d:.0f}% / {o:.0f}%</em></div>'.format(
                d=series["defense_pct"], o=series["offense_pct"])
            if k == "rot" else
            '<div class="rs-mrow"><span>策略定位</span><em>{}</em></div>'.format(
                "常态全天候底仓" if k == "perm" else ("全周期进攻基准" if k == "dual" else "A 股标的现货"))
        )
        cards.append(
            '<div class="rs-mcard" style="--sw:{c}">'
            '<div class="rs-mhead"><i></i>{lbl}</div>'
            '<div class="rs-mrow"><span>累计收益</span><em class="{rc}">{ret}</em></div>'
            '<div class="rs-mrow"><span>年化收益</span><em class="{ac}">{ann}</em></div>'
            '<div class="rs-mrow"><span>最大回撤</span><em class="down">{mdd}</em></div>'
            '<div class="rs-mrow"><span>夏普率</span><em>{shp}</em></div>'
            '<div class="rs-mrow"><span>年化波动</span><em>{vol:.1f}%</em></div>'
            '{extra}'
            '</div>'.format(
                c=col, lbl=lbl,
                rc="up" if st["ret"] >= 0 else "down", ret=_fmt_pct(st["ret"]),
                ac="up" if (st["ann"] or 0) >= 0 else "down", ann=_fmt_pct(st["ann"]),
                mdd=_fmt_pct(st["mdd"]), shp=_fmt_ratio(st["sharpe"]),
                vol=st["vol"], extra=extra_row,
            )
        )

    cyc_rows = []
    for c in series["cycles"]:
        ex_cls = "up" if c["net_excess"] >= 0 else "down"
        mdd_txt = "{:.1f}%".format(c["ic_mdd"]) if c["ic_mdd"] is not None else "—"
        dr_txt = str(c["ic_draws"]) if c["ic_draws"] is not None else "—"
        cyc_rows.append(
            "<tr><td>第 {no} 轮</td><td>{ent} → {ext}（{days}日）</td><td>{rsn}</td>"
            "<td>{ic:+.1f}%</td><td>{pm:+.1f}%</td><td><b class=\"{ec}\">{ex:+.1f}%</b></td>"
            "<td>{mdd}</td><td>{dr}</td><td>{ly:.1f}年</td></tr>".format(
                no=c["cycle_no"], ent=_esc(c["enter_date"]), ext=_esc(c["exit_date"]),
                days=c["days"], rsn=_esc(c["enter_reason"]),
                ic=c["ic_ret"], pm=c["perm_ret"], ec=ex_cls, ex=c["net_excess"],
                mdd=mdd_txt, dr=dr_txt, ly=c["lookback_yrs"],
            )
        )
    cyc_table = (
        '<div class="rs-sec-title">逐轮进攻窗口净超额核验（每轮独立复位 1.0× IC 双池 vs 同期永久投资组合）</div>'
        '<div class="rs-tbl-wrap"><table class="rs-tbl">'
        '<thead><tr><th>轮次</th><th>T+1 执行区间</th><th>入场触发依据</th>'
        '<th>IC双池收益</th><th>同期永久组合</th><th>扣摩擦净超额</th>'
        '<th>段内回撤</th><th>抽血次数</th><th>5Y实看样本</th></tr></thead>'
        '<tbody>{}</tbody></table></div>'
    ).format("".join(cyc_rows) if cyc_rows else '<tr><td colspan="9">共同窗口内尚未触发进攻轮次</td></tr>')

    ev_rows = []
    for e in reversed(series["events"]):
        to_off = (e["to"] == "IC_DUAL")
        tag = '<span class="rs-tag {}">{}</span>'.format(
            "to-offense" if to_off else "to-defense",
            "切入 IC+永久双池" if to_off else "切回 永久投资组合",
        )
        b_txt = "{:+.1f}%".format(e["basis_med3"]) if e.get("basis_med3") is not None else "—"
        ev_rows.append(
            "<tr><td>{sd}</td><td>{ed}</td><td>{tag}</td><td>{rsn}</td><td>{sp:,.1f}</td>"
            "<td>{pct:.1f}%</td><td>{ma:,.1f}</td><td>{disc}</td></tr>".format(
                sd=_esc(e["signal_date"]), ed=_esc(e["exec_date"]), tag=tag, rsn=_esc(e["reason"]),
                sp=e["spot"], pct=e["pct_5y"], ma=e["ma60"], disc=_esc(b_txt),
            )
        )
    ev_table = (
        '<div class="rs-sec-title">历史状态切换流水（共 {} 次，严格 T+1 收盘执行）</div>'
        '<div class="rs-tbl-wrap"><table class="rs-tbl">'
        '<thead><tr><th>信号日</th><th>T+1 执行日</th><th>切换指令</th><th>触发条件</th>'
        '<th>中证500</th><th>5年分位</th><th>MA60</th><th>3日中位贴水</th></tr></thead>'
        '<tbody>{}</tbody></table></div>'
    ).format(
        len(series["events"]),
        "".join(ev_rows) if ev_rows else '<tr><td colspan="8">共同窗口内尚未触发状态切换</td></tr>',
    )

    dm = series["dual_meta"]
    note = (
        "共同窗口 {start} → {end}（{pts} 个交易日）。常态 100% 持有<b>场内永久投资组合</b>（/permanent 主策略，占比 {dp:.1f}%）；"
        "满足冷却期（退出后 ≥60 交易日）且中证 500 触发<b>「5 年分位 ≤ 25% 且 近 3 日 IC 季月年化贴水中位数 ≥ +8.0%」</b>"
        "或极端深坑兜底<b>「5 年分位 ≤ 10%」</b>时，次一交易日（T+1）收盘保留 65% 永久底仓不动、腾挪 35% 资金切入"
        "<b>IC + 场内永久组合双池 v1</b>（1.0× 独立复位，15% 公司保证金，全周期最大风险度 {mrd:.1f}%，零强平、换月断档 {st} 天）；"
        "持有满 20 日后若 5 年分位站上 <b>≥ 65%</b> 则开启右侧止盈开关，此后收盘跌破 <b>MA60</b> 平掉期货并买回永久底仓。"
        "因 65% 永久底仓无需买卖，单次切换扣除 <b>{fp:.2f}%</b> 保守摩擦（低于股息率切换的 0.50%）。"
        "样本局限提示：2019–2024 早期信号 5Y 分位实际回看不足 5 年（2022-04 约 2.7 年），且历史样本仅含 3 轮大底。"
    ).format(
        start=series["start"], end=series["end"], pts=series["points"],
        dp=series["defense_pct"], mrd=dm["max_risk_deg"], st=dm.get("stale_pos_days", 0),
        fp=fric_pct,
    )

    return (
        '<section class="rs-panel">'
        '<div class="rs-head"><b>永久低谷轮动策略（永久投资组合 ⇄ 滚 IC+永久双池）</b>'
        '<span>共同窗口 {start} → {end} · 浅红底色为低谷进攻区间</span></div>'
        '{hero}'
        '{gate_bar}'
        '<div class="rs-ctrl">'
        '<div class="rs-legend" id="rsLegend" role="group" aria-label="曲线显示控制">{legend}</div>'
        '<div class="pm-range" id="rsRange" role="group" aria-label="时间区间">'
        '<button type="button" data-span="1y">近1年</button>'
        '<button type="button" data-span="3y">近3年</button>'
        '<button type="button" data-span="all" class="on">全部</button></div>'
        '</div>'
        '<div class="rs-chart" id="rsChart">'
        '<canvas id="rsCanvas" role="img" aria-label="永久低谷轮动策略与基准净值对比"></canvas>'
        '<div class="pf-tip" id="rsTip"></div></div>'
        '<div class="rs-hint">浅红底色区间 = 滚 IC+永久组合双池进攻态（65% 永久底仓不动，35% 腾挪为 IC 保证金池）· 滚轮/双指缩放 · 点击曲线锁定当日读数 · 点击空白全屏</div>'
        '<div class="rs-fs" id="rsFs" hidden>'
        '<div class="rs-fs-bar"><span>永久低谷轮动策略走势 · 全屏</span>'
        '<button type="button" id="rsFsReset">复位</button>'
        '<button type="button" id="rsFsClose">关闭 ✕</button></div>'
        '<div class="rs-fs-body"><canvas id="rsFsCanvas"></canvas><div class="pf-tip" id="rsFsTip"></div></div>'
        '</div>'
        '<script type="application/json" id="rsData">{payload}</script>'
        '<script>{js}</script>'
        '<div class="rs-metrics">{cards}</div>'
        '{cyc_table}'
        '{ev_table}'
        '<div class="rs-note"><b>策略口径、风控纪律与样本局限：</b>{note}</div>'
        '</section>'
    ).format(
        start=series["start"], end=series["end"], hero=hero, gate_bar=gate_bar, legend=legend,
        payload=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        js=PR_CHART_JS, cards="".join(cards), cyc_table=cyc_table, ev_table=ev_table, note=note,
    )
