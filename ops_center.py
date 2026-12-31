#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全站操作指令汇总中心（汇总全站监控可执行指令 + 持久化历史记录）。

覆盖模块：
1. 组合偏离监控（/）：偏离率 >= 阈值时输出超配卖出 / 低配买入明细。
2. 基金经理监控（/）：主动基金经理变更提醒（保留「已知晓 / 关闭报警」闭环）。
3. 滚 IC / 滚期指（/dual）：依据期限结构斜率（季月年化贴水 >= 下月年化贴水）与提前 3 自然日换月规则，
   明确当日是否进入换月窗口、平旧开新具体合约及年化贴水依据。
4. 永久投资组合（/permanent）：原生 ±40% / 10pp / 8pp 偏离检测 + IV 动量双因子
   日频触发 / 次日执行指令。
5. 红利 2.0（/dividend）：最新交易日买卖指令、季初 1/Vol120 逆波再平衡及临近止盈观察。
6. 美元债久期（/usd-bond）：季报低频状态与观点/持仓背离计数。
"""
import datetime
import html as _html
import json
import logging
import os
import threading

_logger = logging.getLogger("portfolio.ops_center")

from cache_io import atomic_write_json, data_path, read_json

BASE = os.path.dirname(os.path.abspath(__file__))
HISTORY_FILE = data_path(".ops_history.json", base_dir=BASE)
MAX_HISTORY = 200
_HISTORY_LOCK = threading.Lock()

LEVEL_RANK = {"action": 0, "warn": 1, "watch": 2, "ok": 3}
LEVEL_LABEL = {
    "action": "需操作",
    "warn": "告警",
    "watch": "临近",
    "ok": "无需操作",
}


def _esc(s):
    return _html.escape(str(s or ""), quote=True)


_CN_TZ = datetime.timezone(datetime.timedelta(hours=8))


def today_cn():
    return datetime.datetime.now(_CN_TZ).date()


def _today_str():
    return today_cn().isoformat()


def _combo_adjust_hint(r):
    """根据目标权重与实际权重，生成具体减仓/加仓指引。"""
    funds = (r.get("cfg") or {}).get("funds") or []
    actual = r.get("new_actual") or {}
    overs, unders = [], []
    for code, name, target in funds:
        act = actual.get(code)
        if act is None:
            continue
        diff = float(act) - float(target)
        if diff >= 1.0:
            overs.append((diff, name, code))
        elif diff <= -1.0:
            unders.append((diff, name, code))
    overs.sort(key=lambda x: -x[0])
    unders.sort(key=lambda x: x[0])
    parts = []
    if overs:
        parts.append("卖出超配：" + "、".join("{} {:+.1f}pp".format(n, d) for d, n, _ in overs[:3]))
    if unders:
        parts.append("买入低配：" + "、".join("{} {:+.1f}pp".format(n, d) for d, n, _ in unders[:3]))
    return "；".join(parts) if parts else "按目标权重执行再平衡"


def _eval_combos(results, threshold):
    items = []
    hist = []
    if not results:
        return [{
            "key": "combo", "cat": "combo", "module": "组合监控", "link": "/",
            "level": "warn", "date": "",
            "title": "组合偏离数据暂不可用",
            "detail": "未能拉取最新组合净值，暂不生成再平衡指令。",
        }], hist

    as_of = max((r.get("date") or "" for r in results), default="")
    triggered = [r for r in results if float(r.get("dev", 0.0)) >= float(threshold)]
    near = [r for r in results
            if float(threshold) * 0.8 <= float(r.get("dev", 0.0)) < float(threshold)]

    for r in sorted(triggered, key=lambda x: -float(x.get("dev", 0.0))):
        name = r["combo"]
        dev = float(r["dev"])
        d = r.get("date") or as_of
        hint = _combo_adjust_hint(r)
        title = "【{}】偏离 {:.2f}%（>= {:.0f}%），建议再平衡".format(name, dev, threshold)
        items.append({
            "key": "combo:" + name, "cat": "combo", "module": "组合监控", "link": "/",
            "level": "action", "date": d, "title": title, "detail": hint,
        })
        hist.append({
            "id": "{}|combo|{}".format(d, name),
            "date": d, "cat": "combo", "module": "组合监控", "link": "/",
            "level": "action", "title": title, "detail": hint,
        })

    if not triggered:
        top = max(results, key=lambda x: float(x.get("dev", 0.0)))
        if near:
            names = "、".join("{} {:.2f}%".format(r["combo"], float(r["dev"]))
                             for r in sorted(near, key=lambda x: -float(x["dev"]))[:3])
            items.append({
                "key": "combo", "cat": "combo", "module": "组合监控", "link": "/",
                "level": "watch", "date": as_of,
                "title": "组合偏离临近 {:.0f}% 阈值，暂不操作".format(threshold),
                "detail": "接近阈值：{}；未达 {:.0f}% 触发线，继续持有。".format(names, threshold),
            })
        else:
            items.append({
                "key": "combo", "cat": "combo", "module": "组合监控", "link": "/",
                "level": "ok", "date": as_of,
                "title": "全部 {} 个组合无需再平衡".format(len(results)),
                "detail": "当前最高偏离：{} {:.2f}%（阈值 {:.0f}%）。".format(
                    top["combo"], float(top["dev"]), threshold),
            })
    return items, hist


def _eval_managers(mgr):
    items = []
    hist = []
    if not mgr:
        return items, hist
    changed = mgr.get("changed_detail") or []
    failed = mgr.get("failed") or []
    base = mgr.get("baseline_as_of") or ""
    total = mgr.get("total") or 0
    today = _today_str()

    for d in changed:
        code = d["code"]
        title = "【{} {}】基金经理变更：{} → {}".format(d["name"], code, d["from"], d["to"])
        detail = "请核查新任基金经理风格与业绩，确认是否调出或替换该主动基金。"
        items.append({
            "key": "mgr:" + code, "cat": "mgr", "module": "基金经理", "link": "/",
            "level": "action", "date": today,
            "title": title, "detail": detail,
            "mgr_ack_code": code,
        })
        hist.append({
            "id": "{}|mgr|{}|{}".format(today, code, d["to"]),
            "date": today, "cat": "mgr", "module": "基金经理", "link": "/",
            "level": "action", "title": title, "detail": detail,
        })

    for code in failed:
        info = (mgr.get("details") or {}).get(code, {})
        nm = info.get("name") or code
        items.append({
            "key": "mgr_fail:" + code, "cat": "mgr", "module": "基金经理", "link": "/",
            "level": "warn", "date": base,
            "title": "【{} {}】基金经理核对失败".format(nm, code),
            "detail": "暂沿用基准经理 {}，请稍后刷新复核。".format(info.get("baseline") or "—"),
        })

    if not changed and not failed:
        items.append({
            "key": "mgr", "cat": "mgr", "module": "基金经理", "link": "/",
            "level": "ok", "date": base,
            "title": "主动基金 {} 只经理无变动".format(total),
            "detail": "基准日期 {}，全部主动基金经理正常履职，无需操作。".format(base or "—"),
        })
    return items, hist


def _parse_iso_date(s):
    if isinstance(s, datetime.date):
        return s
    if not s:
        return None
    try:
        return datetime.date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def _effective_days_left(days_left, expiry_str, last_date_str, today_d, early_days):
    """结合最新已收盘日与真实自然日，识别“今日进入提前换月窗口但日K尚未收盘”的盘前/盘中场景。

    仅当最新行情日期距 today_d 在 1~10 自然日内（覆盖周末与长假）且距交割日 0 <= dl_today <= early_days 时
    触发盘前/盘中换月预警，避免历史离线快照被当前日期误触发。
    """
    exp_d = _parse_iso_date(expiry_str)
    last_d = _parse_iso_date(last_date_str)
    if exp_d and last_d and today_d:
        gap = (today_d - last_d).days
        if 0 < gap <= 10:
            dl_today = (exp_d - today_d).days
            if 0 <= dl_today <= early_days:
                return dl_today, True
    return days_left, False


def _eval_roll_futures(rf, today=None):
    items = []
    hist = []
    if not rf or not isinstance(rf.get("lines"), dict):
        return [{
            "key": "ic_roll", "cat": "futures", "module": "滚 IC / 期指", "link": "/dual",
            "level": "warn", "date": "",
            "title": "滚期指数据暂不可用",
            "detail": "期货行情缓存尚未就绪，可进入「滚期指」页触发刷新。",
        }], hist

    hi_pct = float(rf.get("hi", 0.60)) * 100.0
    early_days = int(rf.get("early_days", 3))
    slope_thresh = float(rf.get("slope_thresh", 0.0))
    as_of = rf.get("end") or ""
    today_d = _parse_iso_date(today) or today_cn()

    # 采集近期换月历史（优先 IC 及其他品种最新换月记录）
    for code in rf.get("order") or ("IC",):
        line = rf["lines"].get(code) or {}
        for ev in (line.get("ev") or [])[-4:]:
            side_txt = "季月" if ev.get("side") == "far" else "下月"
            t = "{} 换月：平 {} 开 {}（{}）".format(code, ev["from"], ev["to"], side_txt)
            det = "旧合约 {:.1f} → 新合约 {:.1f}，价差 {:+.1f} 点（{:+.2f}%）。".format(
                float(ev.get("old") or 0), float(ev.get("new") or 0),
                float(ev.get("spread") or 0), float(ev.get("spread_pct") or 0))
            hist.append({
                "id": "{}|roll|{}|{}->{}".format(ev["d"], code, ev["from"], ev["to"]),
                "date": ev["d"], "cat": "futures", "module": "滚期指", "link": "/dual",
                "level": "action", "title": t, "detail": det,
            })

    # 重点评估 IC，同时检查 IF/IH/IM 是否在今日触发换月或强平
    ic = rf["lines"].get("IC") or {}
    ic_lt = ic.get("latest") or {}
    liq_codes = [
        "{}({})".format(c, (rf["lines"].get(c) or {}).get("liquidated_date") or "—")
        for c in (rf.get("order") or ("IC",))
        if (rf["lines"].get(c) or {}).get("liquidated")
    ]
    if ic.get("liquidated"):
        return [{
            "key": "ic_roll", "cat": "futures", "module": "滚 IC / 期指", "link": "/dual",
            "level": "warn", "date": ic.get("liquidated_date") or as_of,
            "title": "滚期指触发 12% 保证金强平（已冻结，不可实盘）",
            "detail": "固定低保证金口径下已强平品种：{}。实盘须按全额名义价值（≤1×杠杆）或分级追保方案配足备用金。".format(
                "、".join(liq_codes)),
        }], hist
    if not ic_lt:
        return [{
            "key": "ic_roll", "cat": "futures", "module": "滚 IC / 期指", "link": "/dual",
            "level": "warn", "date": as_of,
            "title": "IC 最新合约状态缺失",
            "detail": "请进入「滚期指」页查看完整行情。",
        }], hist

    d = ic_lt.get("date") or as_of
    hold = ic_lt.get("holding") or "—"
    exp = ic_lt.get("expiry") or "—"
    dl = ic_lt.get("days_left")
    near_ann = ic_lt.get("near_ann")
    far_ann = ic_lt.get("far_ann")
    slope = ic_lt.get("slope")
    q = ic_lt.get("q")
    q_pct = (q * 100.0) if q is not None else None
    side = ic_lt.get("target_side")
    side_txt = "季月" if side == "far" else "下月"
    tgt = ic_lt.get("target") or "—"
    rolled = ic_lt.get("rolled_today")

    near_code = ic_lt.get("near")
    far_code = ic_lt.get("far")
    near_days = ic_lt.get("near_days")
    far_days = ic_lt.get("far_days")
    near_pts = ic_lt.get("near_pts")
    far_pts = ic_lt.get("far_pts")
    if near_ann is not None and far_ann is not None and slope is not None:
        if near_code and far_code and near_days is not None and far_days is not None and near_pts is not None and far_pts is not None:
            sig_desc = (
                "季月 {}（剩{}天，贴 {:+.1f} 点 / 年化 {:.1f}%）vs "
                "下月 {}（剩{}天，贴 {:+.1f} 点 / 年化 {:.1f}%）（斜率 {:+.1f}pp，阈值 {:+.1f}%）"
            ).format(
                far_code, far_days, float(far_pts), float(far_ann),
                near_code, near_days, float(near_pts), float(near_ann),
                float(slope), slope_thresh,
            )
        else:
            sig_desc = "季月年化贴水 {:.1f}% vs 下月 {:.1f}%（斜率 {:+.1f}pp，阈值 {:+.1f}%）".format(
                float(far_ann), float(near_ann), float(slope), slope_thresh)
    else:
        q_txt = "{:.1f}%".format(q_pct) if q_pct is not None else "—"
        sig_desc = "500 日点差分位 {}（阈值 {:.0f}%）".format(q_txt, hi_pct)

    eff_dl, is_preclose = _effective_days_left(dl, exp, d, today_d, early_days)

    other_rolls = []
    for code in rf.get("order") or ():
        if code == "IC":
            continue
        lt = (rf["lines"].get(code) or {}).get("latest") or {}
        if lt.get("rolled_today"):
            r = lt["rolled_today"]
            other_rolls.append("{} 平 {} 开 {}".format(code, r["from"], r["to"]))
        else:
            o_dl, o_pre = _effective_days_left(
                lt.get("days_left"), lt.get("expiry"), lt.get("date") or as_of, today_d, early_days
            )
            if o_dl is not None and o_dl <= early_days:
                prefix_txt = "今日收盘前平" if o_pre else "进入提前{}天换月窗口，切至".format(early_days)
                if o_pre:
                    other_rolls.append("{} {} {} 开 {}（暂指）".format(
                        code, prefix_txt, lt.get("holding") or "—", lt.get("target") or "—"))
                else:
                    other_rolls.append("{} 持仓 {} {} {}".format(
                        code, lt.get("holding") or "—", prefix_txt, lt.get("target") or "—"))

    if rolled:
        r_side = "季月" if rolled.get("side") == "far" else "下月"
        title = "滚 IC 今日换月：收盘平 {}、同步开 {}（{}）".format(
            rolled["from"], rolled["to"], r_side)
        if rolled.get("far_ann") is not None and rolled.get("near_ann") is not None:
            r_sig = "季月年化 {:.1f}% vs 下月 {:.1f}%（斜率 {:+.1f}pp）".format(
                float(rolled["far_ann"]), float(rolled["near_ann"]), float(rolled.get("slope") or 0))
        else:
            r_sig = sig_desc
        detail = ("{}，按规则选{}合约；旧价 {:.1f} / 新价 {:.1f}，价差 {:+.1f} 点。").format(
            r_sig, r_side,
            float(rolled.get("old") or 0), float(rolled.get("new") or 0),
            float(rolled.get("spread") or 0))
        level = "action"
    elif eff_dl is not None and eff_dl <= early_days:
        if is_preclose:
            action_d = today_d.isoformat()
            title = "滚 IC 今日换月日（收盘前执行）：平 {}、同步开 {}（暂指{}）".format(hold, tgt, side_txt)
            detail = ("持仓 {} 距交割日（{}）按今日（{}）计仅剩 {} 天（≤ 提前 {} 天窗口）；"
                      "截至上一收盘（{}）{}，请在 14:45–14:55 按实时盘口复核后同步切至{} {}。").format(
                hold, exp, action_d, eff_dl, early_days, d, sig_desc, side_txt, tgt)
        else:
            action_d = d
            title = "滚 IC 今日换月窗口：收盘平 {}、开 {}（{}）".format(hold, tgt, side_txt)
            detail = "持仓 {} 距交割日（{}）仅剩 {} 天（≤ 提前 {} 天窗口），{}，收盘同步切至{} {}。".format(
                hold, exp, eff_dl, early_days, sig_desc, side_txt, tgt)
        level = "action"
        hist.append({
            "id": "{}|roll|IC|{}->{}".format(action_d, hold, tgt),
            "date": action_d, "cat": "futures", "module": "滚期指", "link": "/dual",
            "level": "action", "title": title, "detail": detail,
        })
    elif eff_dl is not None and eff_dl <= early_days + 3:
        title = "滚 IC 临近换月（{} 距到期 {} 天），今日无需操作".format(hold, dl)
        detail = "到期日 {}（提前 {} 天换月）；当前 {}，暂指向 {} {}。".format(
            exp, early_days, sig_desc, side_txt, tgt)
        level = "watch"
    else:
        dl_txt = "{} 天".format(dl) if dl is not None else "—"
        wait_txt = "，距换月窗口还有 {} 天".format(eff_dl - early_days) if (eff_dl is not None and eff_dl > early_days) else ""
        title = "滚 IC 今日无需操作（当前持有 {}{}）".format(hold, wait_txt)
        detail = "到期日 {}（剩 {}，提前 {} 天换月）；当前市场结构：{}，结构偏{} {}（非换月日不调仓）。".format(
            exp, dl_txt, early_days, sig_desc, side_txt, tgt)
        level = "ok"

    if other_rolls:
        detail += " 其余品种今日换月：" + "；".join(other_rolls) + "。"
        if level != "action":
            level = "action"
            title = "滚期指今日换月：" + "；".join(other_rolls)

    stale_warns = []
    for code in rf.get("order") or ("IC",):
        ln = rf["lines"].get(code) or {}
        lt = ln.get("latest") or {}
        tail_st = int(lt.get("tail_consec_stale_days") or ln.get("tail_consec_stale_days") or 0)
        max_st = int(lt.get("max_consec_stale_days") or ln.get("max_consec_stale_days") or 0)
        if tail_st > 1 or max_st > 1:
            stale_warns.append("{}({} 连续缺巴 {} 天/历史最大 {} 天)".format(
                code, lt.get("holding") or "—", tail_st, max_st))
    if stale_warns:
        warn_msg = "持仓合约行情连续缺巴超过 1 天（{}），静默沿用前价可能掩盖真实保证金穿仓风险，请立即核查行情源。".format(
            "、".join(stale_warns))
        detail = detail + " " + warn_msg
        if level != "action":
            level = "warn"
            title = "滚期指持仓合约连续缺巴告警（需核查行情与保证金）"

    items.append({
        "key": "ic_roll", "cat": "futures", "module": "滚 IC / 期指", "link": "/dual",
        "level": level, "date": d, "title": title, "detail": detail,
    })
    return items, hist


def _eval_permanent(perm, iv_series=None):
    items = []
    hist = []
    if not perm:
        return [{
            "key": "permanent", "cat": "permanent", "module": "永久投资组合", "link": "/permanent",
            "level": "warn", "date": "",
            "title": "永久组合数据暂不可用",
            "detail": "ETF 累计净值缓存尚未就绪，可进入「永久投资组合」页重试。",
        }], hist

    as_of = perm.get("end") or ""
    runs = perm.get("runs") or {}
    native = runs.get("native") or {}
    rb10 = runs.get("rb10") or {}
    rb8 = runs.get("rb8") or {}

    # 合并永久组合历史再平衡事件
    for e in (perm.get("all_events") or [])[-8:]:
        u = "%" if e.get("mode") == "rel" else "pp"
        t = "永久组合 [{}] 触发再平衡（偏离 {:.2f}{}）".format(
            e.get("band_label", ""), float(e.get("dev") or 0), u)
        det = "最大偏离腿：{}（当时 {:.1f}% / 目标 {:g}%），五腿重置回目标权重。".format(
            e.get("leg", ""), float(e.get("weight") or 0), float(e.get("target") or 0))
        hist.append({
            "id": "{}|perm|{}|{}".format(e["date"], e.get("band_label", ""), e.get("leg", "")),
            "date": e["date"], "cat": "permanent", "module": "永久投资组合", "link": "/permanent",
            "level": "action", "title": t, "detail": det,
        })

    # 合并 IV+动量历史事件
    iv_events = (iv_series or {}).get("events") or []
    for e in iv_events[-8:]:
        cat = e.get("cat") or e.get("leg") or ""
        ex_d = e.get("exec_date") or "次一交易日"
        t = "永久组合 IV+动量：{} {}".format(cat, e.get("action", ""))
        det = "日频触发（前日美盘 IV {:.1f}，月动量 {:+.2f}%），于 {} 收盘执行换仓。".format(
            float(e.get("iv") or 0), float(e.get("mom") or 0), ex_d)
        hist.append({
            "id": "{}|ivmom|{}|{}".format(e["date"], cat, e.get("action", "")),
            "date": e["date"], "cat": "permanent", "module": "永久投资组合", "link": "/permanent",
            "level": "action", "title": t, "detail": det,
        })

    # 当日判定（严格区分信号日与次日执行日；IV 滞后时 fail-closed 阻断指令）
    trig_parts = []
    for key, label in (("native", "原生±40%"), ("rb10", "10%偏离"), ("rb8", "8%偏离")):
        r = runs.get(key) or {}
        evs = r.get("events") or []
        if not evs:
            continue
        ev = evs[-1]
        u = "%" if ev.get("mode") == "rel" else "pp"
        if ev.get("exec_date") == as_of:
            trig_parts.append("今日收盘执行 {}（{} 触发，{} 偏离 {:.2f}{}）".format(
                label, ev["date"], ev["leg"], float(ev["dev"]), u))
        elif ev.get("date") == as_of:
            trig_parts.append("今日触发 {}（{} 偏离 {:.2f}{}，次一交易日收盘执行）".format(
                label, ev["leg"], float(ev["dev"]), u))

    iv_blocked = bool(
        (iv_series or {}).get("signal_blocked")
        or (iv_series or {}).get("iv_stale")
        or (iv_series or {}).get("iv_degraded")
        or ((iv_series or {}).get("latest_state") or {}).get("signal_blocked")
    )
    iv_today = [] if iv_blocked else [
        e for e in iv_events if e.get("date") == as_of or e.get("exec_date") == as_of
    ]
    iv_msgs = []
    for e in iv_today:
        cat = e.get("cat") or e.get("leg") or ""
        if e.get("exec_date") == as_of:
            iv_msgs.append("今日收盘执行【{} {}】（{} 日频信号）".format(cat, e["action"], e["date"]))
        else:
            iv_msgs.append("今日触发【{} {}】（次一交易日收盘执行）".format(cat, e["action"]))

    nat_lt = native.get("latest") or {}
    rb10_lt = rb10.get("latest") or {}
    nat_dev = nat_lt.get("dev")
    c_dev = rb10_lt.get("dev")
    stale_note = "；注意：IV 静态快照已滞后，已阻断 IV 调仓信号，请更新" if iv_blocked else ""

    if trig_parts or iv_msgs:
        act_list = []
        if trig_parts:
            act_list.append("再平衡触发：" + "、".join(trig_parts) + "，将五腿重置回目标权重")
        if iv_msgs:
            act_list.append("IV+动量：" + "、".join(iv_msgs))
        w_hint = ""
        if nat_lt.get("weights"):
            w_hint = " 当前权重：" + " / ".join(
                "{} {:.1f}%(目标{:g}%)".format(x["name"], x["w"], x["t"])
                for x in nat_lt["weights"])
        items.append({
            "key": "permanent", "cat": "permanent", "module": "永久投资组合", "link": "/permanent",
            "level": "action", "date": as_of,
            "title": "永久投资组合触发调仓指令",
            "detail": "；".join(act_list) + "。" + w_hint + stale_note,
        })
    elif iv_blocked:
        iv_end_txt = (iv_series or {}).get("iv_end") or "未知"
        items.append({
            "key": "permanent", "cat": "permanent", "module": "永久投资组合", "link": "/permanent",
            "level": "warn", "date": as_of,
            "title": "永久组合 IV 风控信号已过期降级（双池压力收紧已失效）",
            "detail": "IV 快照止于 {}，已超过最大允许滞后天数，已阻断 IV 调仓并触发双池降级告警；请运行 scripts/update_iv_signals.py 刷新 VIX/GVZ/MOVE。原生相对偏离 {:.1f}%、组合偏离 {:.2f}pp。".format(
                iv_end_txt, float(nat_dev or 0), float(c_dev or 0)),
        })
    elif (nat_dev is not None and nat_dev >= 32.0) or (c_dev is not None and c_dev >= 8.0):
        items.append({
            "key": "permanent", "cat": "permanent", "module": "永久投资组合", "link": "/permanent",
            "level": "watch", "date": as_of,
            "title": "永久组合偏离临近阈值，今日暂无需再平衡",
            "detail": "原生相对偏离 {:.1f}%（阈值 40%，最大腿 {}）、组合偏离 {:.2f}pp（阈值 10pp / 8pp）{}。".format(
                float(nat_dev or 0), nat_lt.get("worst_leg") or "—", float(c_dev or 0), stale_note),
        })
    else:
        iv_st = (iv_series or {}).get("latest_state", {}).get("state") or {}
        stressed = [k for k, v in iv_st.items() if v == "stress"]
        iv_txt = "IV+动量降权中：" + "、".join(stressed) if stressed else "IV+动量全类正常"
        items.append({
            "key": "permanent", "cat": "permanent", "module": "永久投资组合", "link": "/permanent",
            "level": "ok", "date": as_of,
            "title": "永久投资组合今日无需再平衡",
            "detail": "原生相对偏离 {:.1f}%（阈值 40%）、组合偏离 {:.2f}pp（阈值 10pp）；{}{}。".format(
                float(nat_dev or 0), float(c_dev or 0), iv_txt, stale_note),
        })
    return items, hist


def _eval_dividend(div):
    items = []
    hist = []
    # 首页极速首屏（include_slow=False）只 peek 进程内缓存；未计算≠数据不可用，
    # 不得把渲染加速策略暴露为「数据暂不可用」告警。真实故障由 /dividend 与 healthz fail-closed 表达。
    if not div:
        return [], hist

    as_of = div.get("end") or ""
    trades = div.get("trades") or []
    rebal_events = div.get("rebal_events") or []
    holdings = div.get("holdings") or []
    sm = div.get("summary") or {}

    # 采集近期买卖流水与季初再平衡历史
    for t in trades[-12:]:
        ttl = "红利 2.0 {}：{} {}（{:.2f}%）".format(
            t["action"], t["code"], t["name"], float(t.get("yield") or 0))
        det = "价格 {:.2f}，原因：{}。".format(float(t.get("price") or 0), t.get("reason") or "")
        hist.append({
            "id": "{}|div|{}|{}".format(t["date"], t["action"], t["code"]),
            "date": t["date"], "cat": "dividend", "module": "红利", "link": "/dividend",
            "level": "action", "title": ttl, "detail": det,
        })
    for rb in rebal_events[-6:]:
        ttl = "红利 2.0 季初 1/Vol120 再平衡（{} 笔）".format(rb.get("count", 0))
        parts = []
        if rb.get("trims"):
            parts.append("减仓：" + "、".join(rb["trims"][:4]))
        if rb.get("adds"):
            parts.append("加仓：" + "、".join(rb["adds"][:4]))
        hist.append({
            "id": "{}|div_rebal|{}".format(rb["date"], rb.get("count", 0)),
            "date": rb["date"], "cat": "dividend", "module": "红利", "link": "/dividend",
            "level": "action", "title": ttl, "detail": "；".join(parts) + "。",
        })

    today_trades = [t for t in trades if t.get("date") == as_of]
    today_rebal = [rb for rb in rebal_events if rb.get("date") == as_of]

    if today_trades or today_rebal:
        sells = [t for t in today_trades if t.get("action") == "卖出"]
        buys = [t for t in today_trades if t.get("action") == "买入"]
        segs = []
        if sells:
            segs.append("卖出：" + "、".join("{} {}（{}）".format(
                t["code"], t["name"], t.get("reason", "")) for t in sells[:4]))
        if buys:
            segs.append("买入：" + "、".join("{} {}（股息率 {:.2f}%）".format(
                t["code"], t["name"], float(t.get("yield") or 0)) for t in buys[:4]))
        if today_rebal:
            rb = today_rebal[-1]
            segs.append("季初逆波再平衡 {} 笔".format(rb.get("count", 0)))
        items.append({
            "key": "dividend", "cat": "dividend", "module": "红利", "link": "/dividend",
            "level": "action", "date": as_of,
            "title": "红利 2.0 今日有调仓指令（卖 {} / 买 {}）".format(len(sells), len(buys)),
            "detail": "；".join(segs) + "。",
        })
    else:
        near_tp = [h for h in holdings if "3%" in (h.get("status") or "")]
        if near_tp:
            names = "、".join("{} {}({:.2f}%)".format(h["code"], h["name"], float(h["yield"]))
                             for h in near_tp[:3])
            items.append({
                "key": "dividend", "cat": "dividend", "module": "红利", "link": "/dividend",
                "level": "watch", "date": as_of,
                "title": "红利 2.0 今日无调仓指令（{} 只接近 3% 止盈）".format(len(near_tp)),
                "detail": "临近止盈：{}；当前持仓 {} 只，组合均息 {:.2f}%，继续持股守息。".format(
                    names, sm.get("holding_count", len(holdings)), float(sm.get("avg_yield") or 0)),
            })
        else:
            items.append({
                "key": "dividend", "cat": "dividend", "module": "红利", "link": "/dividend",
                "level": "ok", "date": as_of,
                "title": "红利 2.0 今日无调仓指令",
                "detail": "当前持仓 {} 只（仓位 {:.1f}%，均息 {:.2f}%），无买卖与再平衡触发，继续持股守息。".format(
                    sm.get("holding_count", len(holdings)),
                    float(sm.get("invested_pct") or 0),
                    float(sm.get("avg_yield") or 0)),
            })
    if div.get("data_stale") and items:
        it = items[0]
        it["level"] = "watch"
        it["title"] += "（行情滞后 {} 个交易日）".format(int(div.get("data_age_days") or 0))
        it["detail"] += " " + str(div.get("data_stale_reason") or "")
    return items, hist


def _eval_usd_bond(ubd):
    if not ubd or not ubd.get("summary"):
        return [], []
    s = ubd["summary"]
    funds = ubd.get("funds") or {}
    diverge = [f["short"] for f in funds.values() if f.get("consistency") == "背离"]
    latest = s.get("latest") or ""
    if diverge:
        detail = "报告期 {}（季报低频监控）：观点与持仓背离 {} 只（{}），平均修正久期代理 {:.2f} 年。".format(
            latest, len(diverge), "、".join(diverge[:4]), float(s.get("avg_wam") or 0))
    else:
        detail = "报告期 {}（季报低频监控）：平均修正久期代理 {:.2f} 年，观点与持仓无背离。".format(
            latest, float(s.get("avg_wam") or 0))
    return [{
        "key": "usd_bond", "cat": "usd_bond", "module": "美元债久期", "link": "/usd-bond",
        "level": "ok", "date": latest,
        "title": "美元债久期季报状态正常（无日频操作）",
        "detail": detail,
    }], []



def _eval_perm_regime(pr):
    """监控「永久增强两档 1.7× 实盘方案」三态信号、MA60 5日计数、急跌阀与整数手定仓（含0→1首手≤1.5×容差）。"""
    if not pr or not isinstance(pr.get("latest"), dict):
        return [], []
    lt = pr["latest"]
    hist = []
    stage_cn = {"PERMANENT": "纯永久防守", "IC_1X": "左侧 1.0× 底仓", "IC_HIGH": "右侧 1.7× 满载"}
    for ev in (pr.get("events") or [])[-4:]:
        t = "永久增强 1.7×：{} → {}".format(
            stage_cn.get(ev.get("from"), ev.get("from")),
            stage_cn.get(ev.get("to"), ev.get("to")),
        )
        det = "信号日 {} → T+1 执行日 {}；{}（中证500 {:.1f}，5Y分位 {:.1f}%）。".format(
            ev.get("signal_date") or "", ev.get("exec_date") or "",
            ev.get("reason") or "", float(ev.get("spot") or 0), float(ev.get("pct_5y") or 0),
        )
        hist.append({
            "id": "{}|perm_regime|{}->{}".format(ev.get("exec_date") or "", ev.get("from"), ev.get("to")),
            "date": ev.get("exec_date") or "", "cat": "perm_regime", "module": "永久增强1.7×",
            "link": "/perm-regime", "level": "action", "title": t, "detail": det,
        })

    dt = lt.get("date") or ""
    st = lt.get("active_stage") or "PERMANENT"
    pto = lt.get("pending_to")
    prsn = lt.get("pending_reason") or ""
    pct = float(lt.get("pct_5y") or 0.0)
    sp = float(lt.get("spot") or 0.0)
    ma = float(lt.get("ma60") or 0.0)
    disc = lt.get("basis_med3")
    disc_txt = "{:+.1f}%".format(float(disc)) if disc is not None else "—"
    lot_w = float(lt.get("one_lot_wan") or 130.0)
    mc_w = float(lt.get("min_capital_wan") or 150.0)
    abv = int(lt.get("above_ma_streak") or 0)
    blw = int(lt.get("below_ma_streak") or 0)
    cd_d = int(lt.get("ma_confirm_days") or 5)
    armed = bool(lt.get("armed_exit"))
    cd_left = int(lt.get("cooldown_left") or 0)

    if pto:
        if pto == "IC_1X" and st == "PERMANENT":
            title = "明日 T+1 切入左侧 1.0× 底仓（永久增强 1.7× 实盘）"
            detail = "{}；按 floor(总权益×1.0/{:.1f}万) 开仓 IC（floor=0 但单手/总权益≤1.5×时允许开1手），35% 现钱全放期货户 + 65% 去短债 3 资产永久。".format(
                prsn, lot_w)
        elif pto == "IC_HIGH":
            title = "明日 T+1 升至右侧 1.7× 满载（永久增强 1.7× 实盘）"
            detail = "{}；按 floor(实时总权益×1.7/{:.1f}万) 定仓（严禁按初始本金翻倍，常规多手建议≥{:.0f}万），约 59.5% 现钱全放期货户抗 18% 提保 + 4.5σ 水线。".format(
                prsn, lot_w, mc_w)
        elif pto == "IC_1X" and st == "IC_HIGH":
            title = "明日 T+1 降杠杆回 1.0× 底仓（连续 {} 日破 MA60）".format(cd_d)
            detail = "{}；按 floor(实时总权益×1.0/{:.1f}万) 减半 IC 手数，保留底仓防范 2012 级假突破。".format(
                prsn, lot_w)
        else:
            title = "明日 T+1 全部退出 IC 回 100% 永久组合（止盈归防）"
            detail = "{}；平掉全部 IC 合约并买回 4 资产永久投资组合，进入 60 交易日冷却期。".format(prsn)
        item = {
            "key": "perm_regime", "cat": "perm_regime", "module": "永久增强1.7×", "link": "/perm-regime",
            "level": "action", "date": dt, "title": title, "detail": detail,
        }
        hist.append({
            "id": "{}|perm_regime_sig|{}->{}".format(dt, st, pto),
            "date": dt, "cat": "perm_regime", "module": "永久增强1.7×", "link": "/perm-regime",
            "level": "action", "title": title, "detail": detail,
        })
        return [item], hist

    # 临近状态预警
    if st == "PERMANENT" and cd_left == 0 and pct <= 30.0:
        return [{
            "key": "perm_regime", "cat": "perm_regime", "module": "永久增强1.7×", "link": "/perm-regime",
            "level": "watch", "date": dt,
            "title": "永久增强临近左侧 1.0× 进场区（5Y分位 {:.1f}%）".format(pct),
            "detail": "中证500 {:.1f}（MA60 {:.1f}），IC 3日中位贴水 {}（门槛 ≤25% 且 ≥+8.0%，或 ≤10% 兜底）；当前单手 IC ≈ {:.1f} 万。".format(
                sp, ma, disc_txt, lot_w),
        }], hist
    if st == "IC_1X" and abv >= max(1, cd_d - 2):
        return [{
            "key": "perm_regime", "cat": "perm_regime", "module": "永久增强1.7×", "link": "/perm-regime",
            "level": "watch", "date": dt,
            "title": "永久增强已连续 {}/{} 日站上 MA60，临近升至 1.7×".format(abv, cd_d),
            "detail": "提前核查账户实时权益能否按 floor(权益×1.7/{:.1f}万) 开出目标手数，并备足约 59.5% 现钱直放期货户。".format(lot_w),
        }], hist
    if st == "IC_HIGH" and (armed or blw >= max(1, cd_d - 2)):
        reason_w = "已过 65% 止盈开关（任意 1 日破 MA60 全退）" if armed else "已连续 {}/{} 日破 MA60（满 {} 日降回 1.0×）".format(blw, cd_d, cd_d)
        return [{
            "key": "perm_regime", "cat": "perm_regime", "module": "永久增强1.7×", "link": "/perm-regime",
            "level": "watch", "date": dt,
            "title": "永久增强 1.7× 临近风控/止盈动作",
            "detail": "{}；中证500 {:.1f} vs MA60 {:.1f}（5Y分位 {:.1f}%）。节前或提保 +3% 时确保约 59.5% 现钱全在期货户。".format(
                reason_w, sp, ma, pct),
        }], hist

    # 正常持有
    if st == "IC_HIGH":
        title = "永久增强右侧 1.7× 持有中，今日无调仓指令"
        detail = "中证500 {:.1f}（MA60 {:.1f}，5Y分位 {:.1f}%）；保持 35% 名义现钱全放期货户（18% 提保下可抗盘中 -20.7%），连续 5 日破 MA60 降回 1.0×。".format(
            sp, ma, pct)
    elif st == "IC_1X":
        title = "永久增强左侧 1.0× 底仓持有中，今日无调仓指令"
        detail = "中证500 {:.1f}（MA60 {:.1f}，5Y分位 {:.1f}%，站上 MA60 {}/{} 日）；满 {} 日后 T+1 升至 1.7×。".format(
            sp, ma, pct, abv, cd_d, cd_d)
    else:
        cd_txt = "（冷却期剩 {} 日）".format(cd_left) if cd_left > 0 else ""
        title = "永久增强常态防守中（100% 永久组合），无需操作"
        detail = "中证500 {:.1f}，真 5Y 分位 {:.1f}%（进场 ≤25% 且贴水 ≥+8%，当前 {}）{}；单手 IC ≈ {:.1f} 万。".format(
            sp, pct, disc_txt, cd_txt, lot_w)
    return [{
        "key": "perm_regime", "cat": "perm_regime", "module": "永久增强1.7×", "link": "/perm-regime",
        "level": "ok", "date": dt, "title": title, "detail": detail,
    }], hist




def _eval_dividend_enhance(dr):
    """监控「红利增强」（/regime）T+1 状态切换、右侧止盈开关、真 5 年分位预警与整数手资金分层提示。"""
    if not dr or not isinstance(dr.get("latest"), dict):
        return [], []
    lt = dr["latest"]
    hist = []
    reg_cn = {"DIVIDEND": "红利 2.0 防守", "IC_DUAL": "IC+3资产永久进攻"}
    for ev in (dr.get("events") or [])[-4:]:
        t = "红利增强：{} → {}".format(
            reg_cn.get(ev.get("from"), ev.get("from")),
            reg_cn.get(ev.get("to"), ev.get("to")),
        )
        det = "信号日 {} → T+1 执行日 {}；{}（中证500 {:.1f}，真5Y分位 {:.1f}%）。".format(
            ev.get("signal_date") or "", ev.get("exec_date") or "",
            ev.get("reason") or "", float(ev.get("spot") or 0), float(ev.get("pct_5y") or 0),
        )
        hist.append({
            "id": "{}|dividend_enhance|{}->{}".format(ev.get("exec_date") or "", ev.get("from"), ev.get("to")),
            "date": ev.get("exec_date") or "", "cat": "dividend_enhance", "module": "红利增强",
            "link": "/regime", "level": "action", "title": t, "detail": det,
        })

    dt = lt.get("date") or ""
    active = lt.get("active_regime") or "DIVIDEND"
    pend = dr.get("pending_signal")
    pct = float(lt.get("pct_5y") or 0.0)
    sp = float(lt.get("spot") or 0.0)
    ma = float(lt.get("ma60") or 0.0)
    disc = lt.get("basis_med3")
    disc_txt = "{:+.1f}%".format(float(disc)) if disc is not None else "—"
    lot_w = float(lt.get("one_lot_wan") or round(sp * 200.0 / 10000.0, 1) or 130.0)
    armed = bool(lt.get("armed_exit"))

    if isinstance(pend, dict) and pend.get("to_regime"):
        pto = pend["to_regime"]
        prsn = pend.get("reason") or ""
        if pto == "IC_DUAL":
            title = "明日 T+1 切入进攻态（红利增强 1.0× 主线）"
            detail = "{}；按 floor(总权益×1.0/{:.1f}万) 开仓 IC（floor=0 但单手/总权益≤1.5×允许开1手；term_slope 提前 3 日换月），35% 现钱放期货户 + 65% 去短债 3 资产永久（≥250万可参考 1.7× 两档+急跌阀）。".format(
                prsn, lot_w)
        else:
            title = "明日 T+1 退出 IC 切回 100% 红利 2.0（止盈归防）"
            detail = "{}；平掉全部 IC 合约并切回红利 2.0，进入 60 交易日冷却期。".format(prsn)
        item = {
            "key": "dividend_enhance", "cat": "dividend_enhance", "module": "红利增强", "link": "/regime",
            "level": "action", "date": dt, "title": title, "detail": detail,
        }
        hist.append({
            "id": "{}|dividend_enhance_sig|{}->{}".format(dt, active, pto),
            "date": dt, "cat": "dividend_enhance", "module": "红利增强", "link": "/regime",
            "level": "action", "title": title, "detail": detail,
        })
        return [item], hist

    if active == "DIVIDEND" and pct <= 30.0:
        return [{
            "key": "dividend_enhance", "cat": "dividend_enhance", "module": "红利增强", "link": "/regime",
            "level": "watch", "date": dt,
            "title": "红利增强临近低谷进场区（真 5Y 分位 {:.1f}%）".format(pct),
            "detail": "中证500 {:.1f}（MA60 {:.1f}），IC 3日中位贴水 {}（门槛 ≤25% 且 ≥+8.0%，或 ≤10% 兜底）；当前 1 手 IC ≈ {:.1f} 万（70–149万首手≤1.5×可开1手，150–249万建议1.0×，≥250万可对照1.7×两档）。".format(
                sp, ma, disc_txt, lot_w),
        }], hist
    if active == "IC_DUAL" and armed:
        return [{
            "key": "dividend_enhance", "cat": "dividend_enhance", "module": "红利增强", "link": "/regime",
            "level": "watch", "date": dt,
            "title": "红利增强已触发 65% 止盈开关，监控 MA60 跌破退出",
            "detail": "中证500 {:.1f} vs MA60 {:.1f}（真5Y分位 {:.1f}%）；任意 1 日收盘跌破 MA60 即于 T+1 全部退出回红利 2.0。".format(
                sp, ma, pct),
        }], hist

    title = (
        "红利增强进攻态持有中（1.0× 主线），今日无调仓指令"
        if active == "IC_DUAL" else
        "红利增强防守态持有红利 2.0，今日无调仓指令"
    )
    detail = "中证500 {:.1f}（MA60 {:.1f}），真 5Y 分位 {:.1f}%，IC 3日中位贴水 {}；1 手 IC ≈ {:.1f} 万。".format(
        sp, ma, pct, disc_txt, lot_w)
    return [{
        "key": "dividend_enhance", "cat": "dividend_enhance", "module": "红利增强", "link": "/regime",
        "level": "ok", "date": dt, "title": title, "detail": detail,
    }], hist


def _eval_gold_macro(gm):
    """监控「黄金宏观」（/gold-macro）：美债 10Y 实际利率 DFII10 阶梯阈值 + 央行购金变量，自动联动 /ops-healthz 与 Bark 推送。"""
    if not gm or not isinstance(gm.get("latest"), dict) or not isinstance(gm.get("regime"), dict):
        return [], []
    lt = gm["latest"]
    reg = gm["regime"]
    cb_reg = gm.get("cb_regime") or {}
    dt = lt.get("date") or ""
    val = float(lt.get("dfii10") or 0.0)
    ma60 = lt.get("ma60")
    c60 = lt.get("chg_60d_bp")
    dgs = lt.get("dgs10")
    be = lt.get("t10yie")
    code = reg.get("code") or "HIGH_REAL"
    lvl = reg.get("ops_level") or "ok"

    decomp = (
        "10Y名义 {:.2f}% − 通胀预期 {:.2f}%".format(float(dgs), float(be))
        if (dgs is not None and be is not None) else "FRED DFII10"
    )
    ma_txt = "MA60 {:.2f}%".format(float(ma60)) if ma60 is not None else "MA60 —"
    c60_txt = "60日 {:+.0f}bp".format(float(c60)) if c60 is not None else "60日 —"
    cb_lbl = cb_reg.get("label") or "央行购金跟踪中"

    hist = []
    if lt.get("is_stale"):
        days = int(lt.get("stale_days") or 0)
        title = "黄金宏观数据过期（DFII10 停留在 {}，滞后 {} 天）".format(dt, days)
        detail = "最新读数 {:.2f}%（{}），请检查服务器访问 FRED 网络连通性。".format(val, decomp)
        return [{
            "key": "gold_macro", "cat": "gold_macro", "module": "黄金宏观", "link": "/gold-macro",
            "level": "warn", "date": dt, "title": title, "detail": detail,
        }], hist

    if code in ("NEG_REAL", "LOW_REAL"):
        title = "黄金宏观触发{}：美债 10Y 实际利率 {:.2f}%".format(reg.get("short", "击球区"), val)
        detail = "{}（{}，{}）；{}；{}".format(decomp, ma_txt, c60_txt, cb_lbl, reg.get("action_hint", ""))
        hist.append({
            "id": "{}|gold_macro|{}".format(dt, code),
            "date": dt, "cat": "gold_macro", "module": "黄金宏观", "link": "/gold-macro",
            "level": "action", "title": title, "detail": detail,
        })
    elif code == "ACCUMULATE":
        title = "黄金宏观进入分批建仓区：美债 10Y 实际利率 {:.2f}%".format(val)
        detail = "{}（{}，{}）；{}；{}".format(decomp, ma_txt, c60_txt, cb_lbl, reg.get("action_hint", ""))
        hist.append({
            "id": "{}|gold_macro|{}".format(dt, code),
            "date": dt, "cat": "gold_macro", "module": "黄金宏观", "link": "/gold-macro",
            "level": "warn", "title": title, "detail": detail,
        })
    elif code == "TREND_TURN":
        title = "黄金宏观高位拐点预警：美债 10Y 实际利率 {:.2f}%（{}）".format(val, c60_txt)
        detail = "{}（{}）；{}；{}".format(decomp, ma_txt, cb_lbl, reg.get("action_hint", ""))
    else:
        title = "黄金宏观高息压制中（DFII10 {:.2f}%），观望/持底仓".format(val)
        detail = "{}（{}，{}）；{}；跌破 1.5% 触发 Bark 建仓提醒，跌破 0.5%/0% 触发强击球区推送。".format(
            decomp, ma_txt, c60_txt, cb_lbl,
        )

    return [{
        "key": "gold_macro", "cat": "gold_macro", "module": "黄金宏观", "link": "/gold-macro",
        "level": lvl, "date": dt, "title": title, "detail": detail,
    }], hist


def merge_history(new_records, history_file=HISTORY_FILE, max_items=MAX_HISTORY):
    """线程安全合并并持久化历史操作指令记录（按 id 去重，仅在变化时原子写盘）。"""
    with _HISTORY_LOCK:
        existing = read_json(history_file)
        if not isinstance(existing, list):
            existing = []
        by_id = {}
        for rec in existing:
            if isinstance(rec, dict) and rec.get("id"):
                by_id[rec["id"]] = rec
        changed = False
        now_d = _today_str()
        for rec in new_records:
            rid = rec.get("id")
            if not rid:
                continue
            item = dict(rec)
            item.setdefault("recorded_at", now_d)
            prev = by_id.get(rid)
            if prev is None or (prev.get("title") != item.get("title")
                                or prev.get("detail") != item.get("detail")):
                by_id[rid] = item
                changed = True
        merged = sorted(
            by_id.values(),
            key=lambda x: (x.get("date") or "", x.get("cat") or "", x.get("id") or ""),
            reverse=True,
        )[:max_items]
        if changed or (not os.path.exists(history_file) and merged):
            try:
                atomic_write_json(history_file, merged)
            except Exception as exc:
                _logger.warning("persist ops history failed path=%s err=%s", history_file, exc)
        return merged


def build_ops(results=None, threshold=10.0, mgr=None, rf=None,
              perm=None, iv_series=None, div=None, ubd=None, perm_regime=None,
              dividend_enhance=None, gold_macro=None,
              history_file=HISTORY_FILE, today=None):
    """汇总全站各监控模块的操作指令与持久化历史记录。"""
    items = []
    hist_new = []
    for fn, args in (
        (_eval_combos, (results, threshold)),
        (_eval_managers, (mgr,)),
        (_eval_roll_futures, (rf, today)),
        (_eval_permanent, (perm, iv_series)),
        (_eval_dividend, (div,)),
        (_eval_usd_bond, (ubd,)),
        (_eval_perm_regime, (perm_regime,)),
        (_eval_dividend_enhance, (dividend_enhance,)),
        (_eval_gold_macro, (gold_macro,)),
    ):
        sub_items, sub_hist = fn(*args)
        items.extend(sub_items)
        hist_new.extend(sub_hist)

    items.sort(key=lambda x: (LEVEL_RANK.get(x["level"], 9), x.get("key", "")))
    history = merge_history(hist_new, history_file=history_file)

    action_cnt = sum(1 for x in items if x["level"] == "action")
    warn_cnt = sum(1 for x in items if x["level"] == "warn")
    watch_cnt = sum(1 for x in items if x["level"] == "watch")
    as_of = max((x.get("date") or "" for x in items if len(x.get("date") or "") == 10),
                default=_today_str())
    return {
        "as_of": as_of,
        "items": items,
        "history": history,
        "action_count": action_cnt,
        "warn_count": warn_cnt,
        "watch_count": watch_cnt,
        "total_modules": len(items),
    }


def render_banner(ops):
    """渲染首页顶部「全站操作指令汇总」板块（含当日指令 + 可折叠历史记录）。"""
    if not ops:
        return ""
    items = ops.get("items") or []
    history = ops.get("history") or []
    act_n = ops.get("action_count", 0)
    warn_n = ops.get("warn_count", 0)
    watch_n = ops.get("watch_count", 0)
    as_of = ops.get("as_of") or ""

    if act_n > 0:
        panel_cls = "ops-panel is-action"
        badge_cls = "ops-badge is-action"
        badge_txt = "待执行 {} 项".format(act_n)
    elif warn_n > 0:
        panel_cls = "ops-panel is-warn"
        badge_cls = "ops-badge is-warn"
        badge_txt = "数据告警 {} 项".format(warn_n)
    elif watch_n > 0:
        panel_cls = "ops-panel is-watch"
        badge_cls = "ops-badge is-watch"
        badge_txt = "临近观察 {} 项".format(watch_n)
    else:
        panel_cls = "ops-panel is-ok"
        badge_cls = "ops-badge is-ok"
        badge_txt = "✓ 今日无待执行操作"

    rows_html = []
    for it in items:
        lv = it.get("level", "ok")
        lv_lbl = LEVEL_LABEL.get(lv, "正常")
        ack_code = it.get("mgr_ack_code")
        ops_btns = ""
        row_attr = ""
        if ack_code:
            row_attr = ' data-mgr-code="{}"'.format(_esc(ack_code))
            ops_btns = (
                '<span class="ops-mgr-btns">'
                '<button type="button" class="mgr-ack" onclick="mgrAck(\'{c}\')">已知晓变更</button>'
                '<button type="button" class="mgr-close" disabled onclick="mgrClose(\'{c}\')">关闭报警</button>'
                '</span>'
            ).format(c=_esc(ack_code))
        dt_html = '<span class="ops-dt">{}</span>'.format(_esc(it.get("date") or "")) if it.get("date") else ""
        rows_html.append(
            '<div class="ops-row is-{lv}"{attr}>'
            '<span class="ops-dot"></span>'
            '<a class="ops-mod" href="{link}">{mod}</a>'
            '<span class="ops-lv is-{lv}">{lvl}</span>'
            '<div class="ops-body">'
            '<div class="ops-title">{title}{dt}</div>'
            '<div class="ops-detail">{detail}</div>'
            '</div>'
            '{btns}'
            '</div>'.format(
                lv=_esc(lv), attr=row_attr,
                link=_esc(it.get("link") or "/"),
                mod=_esc(it.get("module") or ""),
                lvl=_esc(lv_lbl),
                title=_esc(it.get("title") or ""),
                dt=dt_html,
                detail=_esc(it.get("detail") or ""),
                btns=ops_btns,
            )
        )

    # 历史记录折叠区（带模块筛选胶囊）
    hist_rows = []
    for h in history[:60]:
        hist_rows.append(
            '<div class="ops-hrow" data-cat="{cat}">'
            '<span class="ops-hd">{date}</span>'
            '<a class="ops-hmod" href="{link}">{mod}</a>'
            '<div class="ops-htxt"><b>{title}</b><span>{detail}</span></div>'
            '</div>'.format(
                cat=_esc(h.get("cat") or "all"),
                date=_esc(h.get("date") or ""),
                link=_esc(h.get("link") or "/"),
                mod=_esc(h.get("module") or ""),
                title=_esc(h.get("title") or ""),
                detail=_esc(h.get("detail") or ""),
            )
        )
    hist_body = (
        '<div class="ops-hfilters" role="group" aria-label="按策略筛选历史记录">'
        '<button type="button" class="on" data-hcat="all">全部 ({total})</button>'
        '<button type="button" data-hcat="combo">组合偏离</button>'
        '<button type="button" data-hcat="mgr">基金经理</button>'
        '<button type="button" data-hcat="futures">滚期指</button>'
        '<button type="button" data-hcat="permanent">永久组合</button>'
        '<button type="button" data-hcat="dividend">红利</button>'
        '</div>'
        '<div class="ops-hlist">{rows}</div>'
    ).format(
        total=len(history),
        rows="".join(hist_rows) if hist_rows else '<div class="ops-hempty">暂无历史操作指令记录</div>',
    )

    return (
        '<section class="{pcls}" id="opsCenter">'
        '<div class="ops-head">'
        '<div class="ops-htitle">全站操作指令汇总'
        '<span>覆盖组合偏离 · 基金经理 · 滚 IC/期指 · 永久组合 · 红利 · 红利增强 · 永久增强 · 美元债{dt}</span></div>'
        '<span class="{bcls}" id="opsBadge">{btxt}</span>'
        '</div>'
        '<div class="ops-list">{rows}</div>'
        '<details class="ops-hist" id="opsHist">'
        '<summary>历史操作指令记录<span>共 {hcnt} 条（点击展开 / 按策略筛选）</span></summary>'
        '{hbody}'
        '</details>'
        '</section>'
    ).format(
        pcls=panel_cls,
        dt=(" · 截至 " + _esc(as_of)) if as_of else "",
        bcls=badge_cls,
        btxt=_esc(badge_txt),
        rows="".join(rows_html),
        hcnt=len(history),
        hbody=hist_body,
    )


OPS_CSS = """
<style>
.ops-panel{background:var(--card);border:1px solid var(--line);border-left:3.5px solid var(--under);
border-radius:8px;padding:14px 18px;margin-bottom:16px;box-shadow:var(--shadow)}
.ops-panel.is-action{border-color:var(--alert-line);border-left:3.5px solid var(--over)}
.ops-panel.is-warn,.ops-panel.is-watch{border-left:3.5px solid var(--accent)}
.ops-head{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;
padding-bottom:10px;border-bottom:1px solid var(--line)}
.ops-htitle{font-size:var(--text-body);font-weight:700;color:var(--ink);display:flex;align-items:baseline;flex-wrap:wrap;gap:8px}
.ops-htitle span{font-weight:400;color:var(--muted);font-size:var(--text-sm);font-variant-numeric:tabular-nums}
.ops-badge{font-size:var(--text-sm);font-weight:650;padding:3px 10px;border-radius:5px;white-space:nowrap}
.ops-badge.is-ok{color:var(--under);background:var(--soft-ok)}
.ops-badge.is-action{color:var(--over);background:var(--soft-bad)}
.ops-badge.is-warn,.ops-badge.is-watch{color:var(--accent);background:var(--surface-2)}
.ops-list{display:flex;flex-direction:column}
.ops-row{display:flex;align-items:flex-start;gap:10px;padding:9px 0;border-bottom:1px solid var(--line)}
.ops-row:last-child{border-bottom:0}
.ops-dot{width:7px;height:7px;border-radius:2px;margin-top:7px;flex-shrink:0;background:var(--under)}
.ops-row.is-action .ops-dot{background:var(--over)}
.ops-row.is-warn .ops-dot,.ops-row.is-watch .ops-dot{background:var(--accent)}
.ops-mod{flex:none;font-size:12px;font-weight:650;color:var(--futu);background:var(--futu-soft);
padding:2px 8px;border-radius:4px;text-decoration:none;white-space:nowrap;margin-top:1px}
.ops-mod:hover{text-decoration:underline}
.ops-lv{flex:none;font-size:11.5px;font-weight:650;padding:2px 7px;border-radius:4px;white-space:nowrap;margin-top:1px}
.ops-lv.is-action{color:var(--over);background:var(--soft-bad)}
.ops-lv.is-warn,.ops-lv.is-watch{color:var(--accent);background:var(--surface-2)}
.ops-lv.is-ok{color:var(--under);background:var(--soft-ok)}
.ops-body{flex:1;min-width:0}
.ops-title{font-size:var(--text-sm);font-weight:650;color:var(--ink);line-height:1.5;overflow-wrap:break-word}
.ops-row.is-action .ops-title{color:var(--over)}
.ops-dt{font:500 11.5px/1 var(--num);color:var(--faint2);margin-left:8px;font-variant-numeric:tabular-nums}
.ops-detail{font-size:12.5px;color:var(--muted);line-height:1.58;margin-top:2px;font-variant-numeric:tabular-nums;overflow-wrap:break-word}
.ops-mgr-btns{display:flex;gap:6px;flex-shrink:0;margin-left:auto}
.ops-mgr-btns button{font-family:inherit;font-size:12px;font-weight:580;padding:4px 10px;border-radius:5px;cursor:pointer;
border:1px solid var(--line-strong);background:var(--surface);color:var(--ink)}
.ops-mgr-btns .mgr-ack:hover:not(:disabled){border-color:var(--futu);color:var(--futu);background:var(--futu-soft)}
.ops-mgr-btns .mgr-close:disabled{opacity:.38;cursor:not-allowed}
.ops-mgr-btns .mgr-close:not(:disabled){background:var(--over);color:#fff;border-color:var(--over)}
.ops-hist{margin-top:8px;padding-top:9px;border-top:1px dashed var(--line)}
.ops-hist>summary{cursor:pointer;font-size:var(--text-sm);font-weight:620;color:var(--strong);
list-style:none;display:flex;align-items:center;gap:8px;user-select:none}
.ops-hist>summary::-webkit-details-marker{display:none}
.ops-hist>summary::before{content:"▸";color:var(--futu);font-size:12px;transition:transform .16s}
.ops-hist[open]>summary::before{transform:rotate(90deg)}
.ops-hist>summary span{font-weight:400;color:var(--muted);font-size:12px}
.ops-hfilters{display:flex;gap:6px;flex-wrap:wrap;margin:10px 0 8px}
.ops-hfilters button{font-family:inherit;font-size:12px;font-weight:550;padding:3px 9px;border-radius:14px;
border:1px solid var(--line);background:var(--surface);color:var(--muted);cursor:pointer}
.ops-hfilters button.on{border-color:var(--futu);color:var(--futu);background:var(--futu-soft);font-weight:650}
.ops-hlist{max-height:280px;overflow-y:auto;border:1px solid var(--line);border-radius:6px;background:var(--surface)}
.ops-hrow{display:flex;align-items:baseline;gap:10px;padding:7px 11px;border-bottom:1px solid var(--line);font-size:12.5px}
.ops-hrow:last-child{border-bottom:0}
.ops-hd{flex:none;font:600 12px/1.4 var(--num);color:var(--muted);font-variant-numeric:tabular-nums;width:78px}
.ops-hmod{flex:none;font-size:11.5px;font-weight:620;color:var(--futu);text-decoration:none;width:72px;white-space:nowrap}
.ops-hmod:hover{text-decoration:underline}
.ops-htxt{flex:1;min-width:0;line-height:1.5;color:var(--strong);overflow-wrap:break-word}
.ops-htxt b{color:var(--ink);font-weight:620;margin-right:6px}
.ops-htxt span{color:var(--muted)}
.ops-hempty{padding:14px;text-align:center;color:var(--muted);font-size:12.5px}
@media(max-width:640px){
.ops-panel{padding:12px 13px}
.ops-row{flex-wrap:wrap;gap:6px 8px}
.ops-body{flex:0 0 100%}
.ops-mgr-btns{margin-left:0}
.ops-hrow{flex-wrap:wrap;gap:4px 8px}
.ops-hd,.ops-hmod{width:auto}
.ops-htxt{flex:0 0 100%}
}
</style>
"""


OPS_JS = """
<script>
(function(){
  var KEY='fund-drift-mgr-alert';
  var state={};
  try{ state=JSON.parse(localStorage.getItem(KEY)||'{}'); }catch(e){ state={}; }
  function save(){ try{ localStorage.setItem(KEY,JSON.stringify(state)); }catch(e){ void e; } }
  window.mgrAck=function(code){
    state[code]=state[code]||{}; state[code].ack=true; save();
    var row=document.querySelector('.ops-row[data-mgr-code="'+code+'"]');
    if(row){ var b=row.querySelector('.mgr-close'); if(b) b.disabled=false;
      var a=row.querySelector('.mgr-ack'); if(a){a.textContent='已确认';a.disabled=true;} }
  };
  window.mgrClose=function(code){
    if(!state[code]||!state[code].ack) return;
    state[code].closed=true; save();
    var row=document.querySelector('.ops-row[data-mgr-code="'+code+'"]');
    if(row) row.style.display='none';
  };
  Object.keys(state).forEach(function(code){
    var row=document.querySelector('.ops-row[data-mgr-code="'+code+'"]');
    if(!row) return;
    if(state[code].closed){ row.style.display='none'; return; }
    if(state[code].ack){ var b=row.querySelector('.mgr-close'); if(b) b.disabled=false;
      var a=row.querySelector('.mgr-ack'); if(a){a.textContent='已确认';a.disabled=true;} }
  });
  var bar=document.querySelector('#opsHist .ops-hfilters');
  if(bar){
    var btns=bar.querySelectorAll('button[data-hcat]');
    var rows=document.querySelectorAll('#opsHist .ops-hrow');
    Array.prototype.forEach.call(btns,function(btn){
      btn.addEventListener('click',function(){
        var cat=btn.getAttribute('data-hcat');
        Array.prototype.forEach.call(btns,function(x){ x.classList.remove('on'); });
        btn.classList.add('on');
        Array.prototype.forEach.call(rows,function(r){
          r.style.display=(cat==='all'||r.getAttribute('data-cat')===cat)?'':'none';
        });
      });
    });
  }
})();
</script>
"""
