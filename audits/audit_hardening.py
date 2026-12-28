#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0/P1/P2 工程化加固与量化边界回归审计：python3 audits/audit_hardening.py"""
import datetime
import inspect
import json
import math
import os
import sys
import tempfile
import time

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("PORTFOLIO_ALLOW_SAMPLE_SNAPSHOT", "1")
sys.path.insert(0, PROJ)

import cache_io
import dividend_core as dc
import dividend_data as dd
import dual_pool_core as dpc
import futures_engine as fe
import ops_center
import perm_regime_core as prc
import permanent_core as pc
import regime_switch_core as rsc
import server
from scripts import prepare_deploy as pd_mod


def main():
    # 1) P0-1: IV 信号过期 -> iv_degraded=True -> ops_center 显式 warn（禁止静默跳过）
    dates = ["2026-12-01", "2026-12-02", "2026-12-03"]
    stress, degraded = dpc._build_dual_stress_info({"iv_stale": True, "signal_blocked": True}, dates)
    assert stress == set() and degraded is True, "P0-1 dual_pool iv_degraded 断言失败"
    ev_perm, _ = ops_center._eval_permanent(
        {"end": "2026-12-15", "runs": {"rb10": {"last": {"dev": 2.0, "worst_leg": "黄金ETF", "worst_weight": 26.0, "worst_target": 25.0}}}},
        {"iv_stale": True, "signal_blocked": True, "iv_degraded": True, "iv_stale_reason": "MOVE 过期 15 天"},
    )
    assert ev_perm[0]["level"] == "warn", "P0-1 ops_center 未输出 warn"
    print("  [PASS] P0-1 IV_STALE_EXPLICIT_WARN")

    # 2) P0-2: 期货连续缺巴 > 1 天 -> stale_pos_days / max_consec_stale_days + ops_center warn
    dlist = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09"]
    fut = {"IC2603": {"2026-01-05": 5000.0, "2026-01-08": 5050.0, "2026-01-09": 5100.0}}
    spot = {d: 5000.0 for d in dlist}
    meta = {"IC2603": datetime.date(2026, 3, 20)}
    near = {d: "IC2603" for d in dlist}
    far = {d: "IC2603" for d in dlist}
    qmap = {d: ["IC2603"] for d in dlist}
    res_roll = fe.simulate_roll(fut, meta, dlist, near, far, qmap, spot=spot)
    assert res_roll["stale_pos_days"] == 2 and res_roll["max_consec_stale_days"] == 2
    ev_rf, _ = ops_center._eval_roll_futures({
        "end": "2026-12-15",
        "order": ["IC"],
        "lines": {"IC": {
            "latest": {
                "date": "2026-12-15", "holding": "IC2603", "expiry": "2027-03-19", "days_left": 90,
                "tail_consec_stale_days": 2, "max_consec_stale_days": 2,
            },
            "stale_pos_days": 2, "max_consec_stale_days": 2, "tail_consec_stale_days": 2,
        }},
    })
    assert any(x["level"] == "warn" and "缺巴" in x["title"] for x in ev_rf)
    print("  [PASS] P0-2 FUTURES_STALE_BAR_ALERT")

    # 3) P0-3: 洁净环境样本夹具回退
    with tempfile.TemporaryDirectory() as td:
        os.makedirs(os.path.join(td, "tests", "fixtures"), exist_ok=True)
        sample_dst = os.path.join(td, "tests", "fixtures", "snapshot.sample.json")
        with open(sample_dst, "w", encoding="utf-8") as f:
            f.write("{}")
        resolved, is_sample = cache_io.resolve_snapshot_path(td, allow_sample=True)
        assert is_sample is True and resolved == sample_dst
    print("  [PASS] P0-3 SAMPLE_SNAPSHOT_FALLBACK")

    # 4) P1: 整数手数 + 增量腿 open_fee_scale + FQJZ + 幸存者偏差量化
    base_d = datetime.date(2020, 1, 2)
    d_sim = [(base_d + datetime.timedelta(days=i)).isoformat() for i in range(420)]
    spot_sim = {}
    for i, d in enumerate(d_sim):
        if i < 260:
            spot_sim[d] = 7000.0 - i * 4.0
        elif i < 290:
            spot_sim[d] = 5000.0
        elif i < 340:
            spot_sim[d] = 6200.0
        else:
            spot_sim[d] = 5200.0
    perm_sim = {d: 100.0 for d in d_sim}

    calls = []
    def spy_runner(s, e, lev, open_fee_scale=1.0):
        calls.append((s, e, round(lev, 4), round(open_fee_scale, 4)))
        sub = [d for d in d_sim if s <= d <= e]
        return {"nav": [100.0] * len(sub), "max_risk_deg": 20.0, "l1_draws": 0, "min_perm_ratio": 100.0, "liquidated": False}

    sim_int = prc.simulate_perm_regime_v2(
        d_sim, spot_sim, perm_sim,
        min_warmup=250, leg_runner=spy_runner,
        integer_lots=True, account_capital=2_500_000.0, ic_mult=200.0,
    )
    scales = [c[3] for c in calls]
    # 期望 open_fee_scale 从单一事实源派生：(新杠杆 - 1.0) / 新杠杆；
    # 旧 2.0× 时为 0.5、当前 1.7× 时为 0.4118 —— 禁止写死具体数值。
    exp_up_scale = (prc.STAGE2_LIVE_LEV - prc.STAGE1_LEV) / prc.STAGE2_LIVE_LEV
    assert sim_int["integer_lots"] is True and 1.0 in scales and 0.0 in scales \
        and any(abs(s - exp_up_scale) < 1e-4 for s in scales), \
        "P1 增量腿手续费缩放未按杠杆派生: scales={}, expected={}".format(scales, exp_up_scale)

    calls2 = []
    def spy_runner2(s, e, lev, open_fee_scale=1.0):
        calls2.append((s, e, round(lev, 4), round(open_fee_scale, 4)))
        sub = [d for d in d_sim if s <= d <= e]
        return {"nav": [100.0] * len(sub), "max_risk_deg": 20.0, "l1_draws": 0, "min_perm_ratio": 100.0, "liquidated": False}

    sim_div_int = rsc.simulate_dividend_enhance_2x(
        d_sim, spot_sim, perm_sim,
        min_warmup=250, leg_runner=spy_runner2,
        integer_lots=True, account_capital=2_500_000.0, ic_mult=200.0,
    )
    scales2 = [c[3] for c in calls2]
    # 同上：股息增强两档上限从单一事实源派生，禁止写死 0.5/0.4118。
    exp_up_scale2 = (rsc.STAGE2_LEV - rsc.STAGE1_LEV) / rsc.STAGE2_LEV
    assert sim_div_int["integer_lots"] is True and 1.0 in scales2 and 0.0 in scales2 \
        and any(abs(s - exp_up_scale2) < 1e-4 for s in scales2), \
        "P1 股息增强增量腿手续费缩放未按杠杆派生: scales={}, expected={}".format(scales2, exp_up_scale2)

    fq = pc.build_fqjz_series({
        "2026-01-02": {"ljjz": 2.00, "jzzzl": 0.0},
        "2026-01-03": {"ljjz": 2.02, "jzzzl": 2.0},
        "2026-01-04": {"ljjz": 2.04, "jzzzl": None},
    })
    assert abs(fq["2026-01-03"] - 2.04) < 1e-6 and abs(fq["2026-01-04"] - 2.04 * (2.04 / 2.02)) < 1e-4

    # PR#20：survivorship_audit 已纳入 PIT ST 覆盖，必须传 st_events 事实源；
    # 否则 pit_covered=0 < st_count，has_survivorship_bias 恒 True（假红）。
    sa = dc.survivorship_audit(dd.load_universe(), dd.load_st_events())
    # PR#12：零幸存者偏差。已纳入历史退市股与北交所 920xxx，且无因缺日线被剔除的标的。
    # 证伪：移除 delisted/bse 或制造缺价都会令 has_survivorship_bias 翻 True，断言必红。
    assert sa["candidate_total"] > 0 and sa["has_survivorship_bias"] is False
    assert sa["delisted_included"] > 0 and sa["bse_included"] > 0
    assert sa["excluded_no_price"] == 0
    assert sa["pit_st_count"] > 0 and sa["pit_st_covered"] == sa["pit_st_count"]

    # 2026-12-20 方案A 证伪：判据分母只认真 ST 戴帽股，纯"退"字股不进分母。
    # 1) 真 ST 股缺 PIT 时间线 → 必须报红（防止放宽判据骗绿）。
    _fake_uni = {"stocks": [{"code": "000001", "name": "ST 测试", "delisted": False},
                            {"code": "600001", "name": "退市样本", "delisted": True}],
                 "candidate_total": 2, "excluded_no_price": 0}
    _red = dc.survivorship_audit(_fake_uni, {})
    assert _red["pit_st_count"] == 1 and _red["has_survivorship_bias"] is True
    # 2) 补齐 PIT 时间线 → 转绿（验证红是由真实缺覆盖触发，非恒定红）。
    _green = dc.survivorship_audit(_fake_uni, {"000001": [["2020-01-02", True]]})
    assert _green["pit_st_covered"] == 1 and _green["has_survivorship_bias"] is False
    # 3) 纯"退"字股（含退市股）无 ST 时间线 → 分母 0、不得报红（口径不误伤）。
    _retire_uni = {"stocks": [{"code": "600001", "name": "某某退", "delisted": True}],
                   "candidate_total": 1, "excluded_no_price": 0}
    _retire = dc.survivorship_audit(_retire_uni, {})
    assert _retire["pit_st_count"] == 0 and _retire["has_survivorship_bias"] is False
    print("  [PASS] P1 INTEGER_LOTS_INCREMENTAL_FEE_FQJZ_SURVIVORSHIP-ZERO-BIAS")

    # 5) P2: 熔断器 + DATA_DIR + 有界 HTTP 服务
    cb = cache_io._HostCircuitBreaker(fail_threshold=5, cooldown_sec=60.0)
    for _ in range(5):
        cb.record_failure("test.example.com")
    assert not cb.allow("test.example.com") and cb.snapshot()["test.example.com"]["open"] is True
    cb.reset()
    assert cb.allow("test.example.com")

    os.environ["DATA_DIR"] = "/tmp/test_pm_data_dir"
    assert cache_io.data_path("foo.json").startswith("/tmp/test_pm_data_dir")
    os.environ.pop("DATA_DIR", None)
    assert issubclass(server._BoundedHTTPServer, server.HTTPServer)
    print("  [PASS] P2 CIRCUIT_BREAKER_DATA_DIR_BOUNDED_SERVER")

    # 6) P0-4: 股息 Web 路径绝不阻塞联网重建 + 异步后台刷新单飞锁 + A 股交易日历新鲜度
    sig = inspect.signature(dc._compute_uncached)
    assert sig.parameters["allow_network"].default is False, "P0-4 Web 路径默认必须 allow_network=False"
    # 节假日新鲜度验证：2026 国庆 7 天长假（09-30 -> 10-08）仅经过 1 个交易日，不得误判陈旧
    assert dd._trading_days_elapsed(datetime.date(2026, 9, 30), datetime.date(2026, 10, 8)) == 1
    assert dd._trading_days_elapsed(datetime.date(2026, 12, 18), datetime.date(2026, 12, 22)) == 2
    assert dd._is_fresh({"price_end": "2026-09-30"}, max_age_days=1, today=datetime.date(2026, 10, 8)) is True
    assert dd._is_fresh({"price_end": "2026-12-18"}, max_age_days=1, today=datetime.date(2026, 12, 22)) is False
    # 非阻塞后台刷新单飞校验（使用隔离假 runner，不触网）
    _ran = []
    def _fake_runner():
        _ran.append(1)
        time.sleep(0.05)
        return {"price_end": "2026-12-21"}
    with dd._BG_LOCK:
        dd._BG_STATE["running"] = False
        dd._BG_STATE["last_end"] = 0.0
    assert dd.trigger_async_refresh(reason="unit_test", force=True, runner=_fake_runner) is True
    assert dd.trigger_async_refresh(reason="dup_test", force=True, runner=_fake_runner) is False
    time.sleep(0.15)
    st_bg = dd.get_refresh_status()
    assert st_bg["running"] is False and st_bg["last_ok"] is True and st_bg["last_price_end"] == "2026-12-21" and len(_ran) == 1
    assert hasattr(server, "_dividend_daily_refresh_loop")
    print("  [PASS] P0-4 DIVIDEND_BG_REFRESH_AND_CN_TRADING_CALENDAR")

    # 6b) P0 治本：增量日更（只追加新交易日） + 覆盖率 fail-closed + 有界超时释放占位
    # 默认 runner 必须已是增量更新，绝不能退回全量重建（防回归卡死）
    assert dd.trigger_async_refresh.__defaults__ is not None
    import inspect as _insp
    _trig_src = _insp.getsource(dd.trigger_async_refresh)
    # 只检查实际赋值语句行（排除 docstring/注释），防默认 runner 回归全量重建
    _runner_lines = [ln.strip() for ln in _trig_src.splitlines()
                     if ln.strip().startswith("fn = runner or")]
    assert _runner_lines == ["fn = runner or incremental_update"], \
        "后台默认 runner 必须为增量更新，实为 {}".format(_runner_lines)
    # 增量合并：假 fetcher 返回新日 + 越界未来日 + 非正数，断言只接受 (旧price_end, today] 的正价
    old_cache = dd.CACHE_PATH
    old_mem = dict(dd._MEM)
    try:
        with tempfile.TemporaryDirectory() as td_inc:
            fake_cache = os.path.join(td_inc, ".dividend_cache.json")
            base = {"prices": {"000001": {"2026-12-18": 10.0},
                               "000002": {"2026-12-18": 20.0}},
                    "divs": {"000001": [], "000002": []},
                    "fin": {"000001": [], "000002": []},
                    "debt": {"000001": [], "000002": []},
                    "price_end": "2026-12-18"}
            json.dump(base, open(fake_cache, "w", encoding="utf-8"))
            dd.CACHE_PATH = fake_cache
            dd._MEM.clear()
            dd._MEM.update({"data": None, "ts": 0.0, "sig": None})

            def _fake_delta(code, since):
                return {"2026-12-19": 11.0, "2026-12-21": 12.0,
                        "2026-12-31": 99.0, "2026-12-17": 9.0, "2026-12-22": -1.0}

            r_inc = dd.incremental_update(today=datetime.date(2026, 12, 22),
                                          delta_fetcher=_fake_delta, min_coverage=0.9,
                                          codes=["000001", "000002"], accept_today=True)
            disk2 = json.load(open(fake_cache, encoding="utf-8"))
            got = disk2["prices"]["000001"]
            assert r_inc["price_end"] == "2026-12-21" and disk2["price_end"] == "2026-12-21"
            assert got == {"2026-12-18": 10.0, "2026-12-19": 11.0, "2026-12-21": 12.0}, \
                "增量只接受 (旧price_end, today] 的正价，未来日/旧日/负价必须剔除"
            # 覆盖率不足 fail-closed：只有 1/2 只成功 -> 拒绝推进 price_end 且不写盘
            json.dump(base, open(fake_cache, "w", encoding="utf-8"))
            def _partial(code, since):
                return {"2026-12-21": 12.0} if code == "000001" else {}
            try:
                dd.incremental_update(today=datetime.date(2026, 12, 22),
                                      delta_fetcher=_partial, min_coverage=0.9,
                                      codes=["000001", "000002"], accept_today=True)
                raise AssertionError("覆盖率不足必须 fail-closed")
            except RuntimeError:
                disk3 = json.load(open(fake_cache, encoding="utf-8"))
                assert disk3["price_end"] == "2026-12-18", "fail-closed 不得污染旧缓存"
    finally:
        dd.CACHE_PATH = old_cache
        dd._MEM.clear()
        dd._MEM.update(old_mem)

    # 有界超时：卡死 runner 必须在 budget 内释放 running 占位并标记 timed_out
    def _stuck():
        time.sleep(3)
        return {"price_end": "2026-12-22"}
    with dd._BG_LOCK:
        dd._BG_STATE["running"] = False
        dd._BG_STATE["last_end"] = 0.0
    assert dd.trigger_async_refresh(reason="timeout-unit", force=True, runner=_stuck, timeout=0.2) is True
    time.sleep(0.6)
    st_to = dd.get_refresh_status()
    assert st_to["running"] is False and st_to["timed_out"] is True and st_to["last_ok"] is False, \
        "有界超时必须释放占位并 fail-closed"
    # 状态持久化文件存在（进程重启可恢复）
    assert os.path.isfile(dd._BG_STATE_PATH), "刷新状态必须落盘"
    print("  [PASS] P0-4b DIVIDEND_INCREMENTAL_UPDATE_AND_BOUNDED_TIMEOUT")

    # 6c) P0 治本：滞后≠不可用（显式标注，绝不冒充当日）+ 首页告警与加速解耦 + 僵尸占位自愈
    import unittest.mock as _mock
    _u = {"source": "unit", "strategy": "unit", "note": "unit",
          "stocks": [{"code": "000001", "name": "U1", "industry": "银行"}]}
    _days = [datetime.date(2026, 1, 1) + datetime.timedelta(days=i) for i in range(150)]
    _disk_u = {
        "prices": {"000001": {d.isoformat(): 10.0 + i * 0.01 for i, d in enumerate(_days)}},
        "divs": {"000001": []},
        "fin": {"000001": [{"report": "2025-12-31", "notice": "2026-04-01",
                            "sjltz": 5.0, "deps": 0.5}]},
        "debt": {"000001": [{"report": "2025-12-31", "notice": "2026-04-01", "dar": 30.0}]},
        "price_end": _days[-1].isoformat(), "updated": _days[-1].isoformat(), "market_scan": True,
    }
    _fake_out = {"dates": ["2026-12-20", "2026-12-21"], "values": [100.0, 101.0],
                 "price_values": [100.0, 100.5], "stats": {}, "price_stats": {},
                 "holdings": [], "trades": [], "rebal_events": [], "summary": {}}
    with _mock.patch.object(dd, "load_universe", return_value=_u), \
         _mock.patch.object(dd, "load_st_events", return_value={}), \
         _mock.patch.object(dd, "load_data", return_value={"stale": True, "reason": "unit_stale"}), \
         _mock.patch.object(dd, "_read_cache_disk", return_value=_disk_u), \
         _mock.patch.object(dc, "simulate", side_effect=lambda *a, **kw: dict(_fake_out)):
        out_lag = dc._compute_uncached()
    assert out_lag and out_lag.get("data_stale") is True and out_lag.get("data_age_days") > 0, \
        "滞后但缓存有效时必须出数且显式标注，不得冒充当日"
    _it, _ = ops_center._eval_dividend(out_lag)
    assert _it and _it[0]["level"] == "watch" and "行情滞后" in _it[0]["title"], \
        "滞后必须以 watch 显式提示"
    assert ops_center._eval_dividend(None)[0] == [], \
        "首页加速未计算不得报「数据暂不可用」假告警"
    with _mock.patch.object(dd, "load_universe", return_value=_u), \
         _mock.patch.object(dd, "load_data", return_value={"stale": True, "reason": "unit_missing"}), \
         _mock.patch.object(dd, "_read_cache_disk", return_value=None), \
         _mock.patch.object(dc, "simulate", side_effect=lambda *a, **kw: dict(_fake_out)):
        assert dc._compute_uncached() is None, "缓存缺失必须 fail-closed"
    with dd._BG_LOCK:
        dd._BG_STATE["running"] = True
        dd._BG_STATE["last_start"] = time.time() - 1000
    assert dd.trigger_async_refresh(reason="zombie-unit", force=True,
                                    runner=_fake_runner, timeout=60) is True, \
        "超过预算的僵尸 running 占位必须自愈重启"
    time.sleep(0.15)
    # 盘中保护：拒绝当日未收盘价，残缺横截面不得污染回测与候补池
    _pc = {"prices": {"000001": {"2026-12-24": 10.0}}, "divs": {"000001": []},
           "fin": {"000001": [{}]}, "debt": {}, "price_end": "2026-12-24",
           "updated": "2026-12-24", "market_scan": True}
    _wrote = []
    with _mock.patch.object(dd, "_read_cache_disk",
                            side_effect=lambda: json.loads(json.dumps(_pc))), \
         _mock.patch.object(dd, "atomic_write_json",
                            side_effect=lambda p, d: _wrote.append(d)), \
         _mock.patch.object(dd, "_fetch_kline_delta", return_value={"2026-12-25": 10.5}):
        res_intra = dd.incremental_update(today=datetime.date(2026, 12, 25), accept_today=False,
                                          codes=["000001"], delta_fetcher=dd._fetch_kline_delta)
    assert res_intra["price_end"] == "2026-12-24" and res_intra["updated"] == 0 and not _wrote, \
        "盘中仅当日未收盘价时必须空操作且不写盘"
    print("  [PASS] P0-4c DIVIDEND_STALE_VS_UNAVAILABLE_AND_ZOMBIE_SELFHEAL")

    # 7) P2: 部署瘦身脚本 stage/restore 闭环 + /perm-regime 负零防线
    with tempfile.TemporaryDirectory() as td_dep:
        repo_d = os.path.join(td_dep, "repo")
        stage_d = os.path.join(td_dep, "stage")
        os.makedirs(repo_d)
        with open(os.path.join(repo_d, ".dividend_cache.json"), "w", encoding="utf-8") as f:
            f.write('{"price_end":"2026-12-18"}')
        # 夹具必须使用真实文件名形态：隐藏 raw 与隐藏 .bak 都需被识别（防测试伪绿）
        with open(os.path.join(repo_d, ".dividend_price_raw.json"), "w", encoding="utf-8") as f:
            f.write("{}")
        with open(os.path.join(repo_d, ".dividend_price_raw_3000.bak"), "w", encoding="utf-8") as f:
            f.write("bak")
        with open(os.path.join(repo_d, "old.bak"), "w", encoding="utf-8") as f:
            f.write("bak")
        res_st = pd_mod.stage_for_deploy(repo_d, stage_d)
        assert res_st["xz_ok"] is True and os.path.isfile(os.path.join(repo_d, ".dividend_cache.json.xz"))
        assert set(res_st["moved"]) == {
            ".dividend_cache.json", ".dividend_price_raw.json",
            ".dividend_price_raw_3000.bak", "old.bak",
        }, "moved={}".format(res_st["moved"])
        assert not os.path.exists(os.path.join(repo_d, ".dividend_cache.json"))
        assert not os.path.exists(os.path.join(repo_d, ".dividend_price_raw.json"))
        assert not os.path.exists(os.path.join(repo_d, ".dividend_price_raw_3000.bak"))
        assert not os.path.exists(os.path.join(repo_d, "old.bak"))
        res_rs = pd_mod.restore_from_stage(repo_d, stage_d)
        assert len(res_rs["restored"]) == 4 and os.path.isfile(os.path.join(repo_d, ".dividend_cache.json"))
    _nz = round(-0.001, 2)
    if _nz == 0.0:
        _nz = 0.0
    assert math.copysign(1.0, _nz) > 0 and "{:+.2f}".format(_nz) == "+0.00"
    print("  [PASS] P2 DEPLOY_PREP_ROUNDTRIP_AND_NO_NEG_ZERO")

    # P0-5: 三态门禁契约可证伪（环境性豁免不得掩盖 FAIL 或白名单外 SKIP，strict 下任何 SKIP 必红）
    import importlib.util
    spec = importlib.util.spec_from_file_location("run_all_gate", os.path.join(PROJ, "audits", "run_all.py"))
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    n = len(gate.SCRIPTS)
    ws = ("audit_newgen.py", "audit_dividend.py", "audit_regime_switch.py")
    assert gate.decide([x for x in gate.SCRIPTS if x not in ws], ws, [], n,
                       strict=True, env_skip=ws, quiet=True) == 1, "strict 下豁免不得放行"
    assert gate.decide([x for x in gate.SCRIPTS if x not in ws], ws, [], n,
                       strict=False, env_skip=ws[:1], quiet=True) == 2, "白名单外 SKIP 不得放行"
    assert gate.decide([x for x in gate.SCRIPTS if x not in ws], ws, [], n,
                       strict=False, env_skip=ws, quiet=True) == 0, "环境性豁免未生效"
    assert gate.decide([x for x in gate.SCRIPTS if x != "audit_dual.py"], [], ["audit_dual.py"], n,
                       strict=False, env_skip=ws, quiet=True) == 1, "FAIL 不得被豁免"
    assert gate.decide(gate.SCRIPTS, [], [], n, strict=True, quiet=True) == 0, "全绿误判"
    print("  [PASS] P0-5 AUDIT_THREE_STATE_CONTRACT_FALSIFIABLE")
    print("=== P0/P1/P2 HARDENING AUDIT: PASS ===")


if __name__ == "__main__":
    main()
