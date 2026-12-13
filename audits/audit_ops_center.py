#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全站操作指令汇总中心（ops_center）离线单元测试与端到端验证。"""
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import ops_center as oc
import server


def _run_tests():
    with tempfile.TemporaryDirectory() as td:
        hfile = os.path.join(td, "ops_hist.json")

        # 1. 全站无操作场景（全部 ok）
        results_ok = [{
            "combo": "示例组合A", "date": "2026-12-11", "dev": 3.2,
            "cfg": {"funds": [("000001", "基金甲", 50.0), ("000002", "基金乙", 50.0)]},
            "new_actual": {"000001": 53.2, "000002": 46.8},
        }]
        mgr_ok = {"total": 8, "normal": 8, "changed_detail": [], "failed": [],
                  "details": {}, "baseline_as_of": "2026-12-01"}
        rf_ok = {
            "end": "2026-12-11", "hi": 0.60, "order": ["IC", "IF"],
            "lines": {
                "IC": {
                    "ev": [{"d": "2026-11-20", "from": "IC2611", "to": "IC2612",
                            "side": "near", "old": 6200.0, "new": 6170.0,
                            "spread": -30.0, "spread_pct": -0.48}],
                    "latest": {
                        "date": "2026-12-11", "holding": "IC2612", "expiry": "2026-12-18",
                        "days_left": 7, "near": "IC2612", "far": "IC2703",
                        "q": 0.72, "target_side": "far", "target": "IC2703",
                        "rolled_today": None,
                    },
                },
                "IF": {"ev": [], "latest": {"date": "2026-12-11", "holding": "IF2612",
                                            "days_left": 7, "rolled_today": None}},
            },
        }
        perm_ok = {
            "end": "2026-12-11", "all_events": [],
            "runs": {
                "native": {"events": [], "latest": {"date": "2026-12-11", "dev": 12.5,
                                                    "worst_leg": "黄金ETF", "weights": []}},
                "rb10": {"events": [], "latest": {"date": "2026-12-11", "dev": 3.4}},
                "rb8": {"events": [], "latest": {"date": "2026-12-11", "dev": 3.4}},
            },
        }
        iv_ok = {"events": [], "iv_stale": False,
                 "latest_state": {"state": {"美股": "normal", "黄金": "normal", "20年美债": "normal"}}}
        div_ok = {
            "end": "2026-12-11", "trades": [], "rebal_events": [],
            "holdings": [{"code": "600036", "name": "招商银行", "yield": 5.2, "status": "高息守息"}],
            "summary": {"holding_count": 25, "invested_pct": 99.1, "avg_yield": 5.12},
        }
        ops1 = oc.build_ops(results=results_ok, threshold=10.0, mgr=mgr_ok,
                            rf=rf_ok, perm=perm_ok, iv_series=iv_ok, div=div_ok,
                            history_file=hfile, today="2026-12-11")
        assert ops1["action_count"] == 0, f"expected 0 actions, got {ops1['action_count']}"
        assert len(ops1["history"]) == 1, f"expected 1 backfilled roll history, got {len(ops1['history'])}"
        assert "今日无待执行操作" in oc.render_banner(ops1)
        print("  [PASS] UNIT-OPS-ALL-OK")

        # 2. 全站触发操作场景（组合偏离>=10% + 经理变更 + 滚IC到期换月 + 永久组合触发 + 股息率买卖）
        results_act = [{
            "combo": "全天候组合", "date": "2026-12-18", "dev": 11.4,
            "cfg": {"funds": [("000001", "美股ETF", 40.0), ("000002", "国债ETF", 60.0)]},
            "new_actual": {"000001": 51.4, "000002": 48.6},
        }]
        mgr_act = {
            "total": 8, "normal": 7,
            "changed_detail": [{"code": "001234", "name": "主动价值A", "from": "张三", "to": "李四"}],
            "failed": [], "details": {}, "baseline_as_of": "2026-12-01",
        }
        rf_act = {
            "end": "2026-12-18", "hi": 0.60, "order": ["IC"],
            "lines": {
                "IC": {
                    "ev": [{"d": "2026-12-18", "from": "IC2612", "to": "IC2703",
                            "side": "far", "old": 6200.0, "new": 6120.0,
                            "spread": -80.0, "spread_pct": -1.29}],
                    "latest": {
                        "date": "2026-12-18", "holding": "IC2703", "expiry": "2027-03-19",
                        "days_left": 91, "near": "IC2701", "far": "IC2703",
                        "q": 0.81, "target_side": "far", "target": "IC2703",
                        "rolled_today": {"d": "2026-12-18", "from": "IC2612", "to": "IC2703",
                                         "side": "far", "old": 6200.0, "new": 6120.0,
                                         "spread": -80.0, "spread_pct": -1.29},
                    },
                },
            },
        }
        perm_act = {
            "end": "2026-12-18",
            "all_events": [{"date": "2026-12-18", "band_label": "原生 ±40%",
                            "mode": "rel", "dev": 42.3, "leg": "黄金ETF",
                            "weight": 35.6, "target": 25.0}],
            "runs": {
                "native": {"events": [{"date": "2026-12-18", "mode": "rel", "dev": 42.3,
                                       "leg": "黄金ETF", "weight": 35.6, "target": 25.0}],
                           "latest": {"date": "2026-12-18", "dev": 42.3, "worst_leg": "黄金ETF",
                                      "weights": [{"code": "518880", "name": "黄金ETF", "w": 35.6, "t": 25.0}]}},
                "rb10": {"events": [], "latest": {"date": "2026-12-18", "dev": 10.6}},
                "rb8": {"events": [], "latest": {"date": "2026-12-18", "dev": 10.6}},
            },
        }
        iv_act = {
            "events": [{"date": "2026-12-18", "exec_date": None, "cat": "美股",
                        "leg": "513500", "action": "降权", "iv": 32.5, "mom": -4.2}],
            "iv_stale": False,
            "latest_state": {"state": {"美股": "stress", "黄金": "normal", "20年美债": "normal"}},
        }
        div_act = {
            "end": "2026-12-18",
            "trades": [
                {"date": "2026-12-18", "code": "600900", "name": "长江电力",
                 "action": "卖出", "price": 32.0, "yield": 2.85, "reason": "股息率<3.0%（估值过激止盈）"},
                {"date": "2026-12-18", "code": "601088", "name": "中国神华",
                 "action": "买入", "price": 38.5, "yield": 5.80, "reason": "D8达标"},
            ],
            "rebal_events": [],
            "holdings": [], "summary": {"holding_count": 25, "invested_pct": 99.0, "avg_yield": 5.2},
        }
        ops2 = oc.build_ops(results=results_act, threshold=10.0, mgr=mgr_act,
                            rf=rf_act, perm=perm_act, iv_series=iv_act, div=div_act,
                            history_file=hfile, today="2026-12-18")
        assert ops2["action_count"] == 5, f"expected 5 actions, got {ops2['action_count']}"
        html = oc.render_banner(ops2)
        assert "全站操作指令汇总" in html
        assert "待执行 5 项" in html
        assert "平 IC2612、同步开 IC2703" in html
        assert "卖出超配：美股ETF +11.4pp" in html
        assert "mgrAck('001234')" in html
        assert "长江电力" in html and "中国神华" in html
        assert "历史操作指令记录" in html
        print("  [PASS] UNIT-OPS-ALL-ACTION")

        # 3. 历史记录持久化与幂等去重
        n_before = len(ops2["history"])
        ops3 = oc.build_ops(results=results_act, threshold=10.0, mgr=mgr_act,
                            rf=rf_act, perm=perm_act, iv_series=iv_act, div=div_act,
                            history_file=hfile, today="2026-12-18")
        assert len(ops3["history"]) == n_before, "history dedup failed"
        assert os.path.exists(hfile), "history file not persisted"
        # 验证降序排序
        dates = [x["date"] for x in ops3["history"]]
        assert dates == sorted(dates, reverse=True), "history not sorted descending"
        print("  [PASS] UNIT-OPS-HISTORY-PERSIST-DEDUP")

        # 4. server.render_html 集成渲染验证
        page = server.render_html(results_act, {"combos": {}, "updated_at": "2026-12-18"},
                                  mgr=mgr_act, active="/", ops=ops2)
        assert 'id="opsCenter"' in page
        assert 'id="opsHist"' in page
        assert "全站操作指令汇总" in page
        print("  [PASS] UNIT-OPS-SERVER-INTEGRATION")

        # 5. 交割周二盘前/盘中换月预警验证（日K仍停在周一 dl=4，按真实自然日周二 dl=3 必须立即触发 action）
        rf_preclose = {
            "end": "2026-12-14", "early_days": 3, "slope_thresh": 0.0, "order": ["IC", "IF"],
            "lines": {
                "IC": {
                    "ev": [],
                    "latest": {
                        "date": "2026-12-14", "holding": "IC2612", "expiry": "2026-12-18",
                        "days_left": 4, "near": "IC2701", "far": "IC2703",
                        "near_ann": 10.5, "far_ann": 11.2, "slope": 0.7,
                        "target_side": "far", "target": "IC2703", "rolled_today": None,
                    },
                },
                "IF": {
                    "ev": [],
                    "latest": {
                        "date": "2026-12-14", "holding": "IF2612", "expiry": "2026-12-18",
                        "days_left": 4, "near": "IF2701", "far": "IF2703",
                        "near_ann": 9.8, "far_ann": 8.9, "slope": -0.9,
                        "target_side": "near", "target": "IF2701", "rolled_today": None,
                    },
                },
            },
        }
        ops_pre = oc.build_ops(results=results_ok, threshold=10.0, mgr=mgr_ok,
                               rf=rf_preclose, perm=perm_ok, iv_series=iv_ok, div=div_ok,
                               history_file=hfile, today="2026-12-15")
        assert ops_pre["action_count"] == 1, f"expected 1 pre-close action, got {ops_pre['action_count']}"
        ic_item = [x for x in ops_pre["items"] if x["key"] == "ic_roll"][0]
        assert ic_item["level"] == "action", f"expected action level, got {ic_item['level']}"
        assert "收盘前执行" in ic_item["title"], f"missing pre-close title: {ic_item['title']}"
        assert "14:45" in ic_item["detail"] and "IF 今日收盘前平 IF2612 开 IF2701" in ic_item["detail"], ic_item["detail"]
        print("  [PASS] UNIT-OPS-PRECLOSE-ROLL-ALERT")

        # 6. 强平告警、IV 滞后阻断（fail-closed）与永久组合 T+1 执行日提醒
        rf_liq = {
            "end": "2026-12-18", "hi": 0.60, "order": ["IC"],
            "lines": {"IC": {"ev": [], "liquidated": True, "liquidated_date": "2024-02-05",
                             "latest": {"date": "2026-12-18", "holding": None}}},
        }
        perm_t1 = {
            "end": "2026-12-19", "all_events": [],
            "runs": {
                "native": {"events": [{"date": "2026-12-18", "exec_date": "2026-12-19",
                                       "mode": "rel", "dev": 41.2, "leg": "黄金ETF",
                                       "weight": 35.3, "target": 25.0}],
                           "latest": {"date": "2026-12-19", "dev": 1.0, "worst_leg": "黄金ETF", "weights": []}},
                "rb10": {"events": [], "latest": {"date": "2026-12-19", "dev": 1.0}},
                "rb8": {"events": [], "latest": {"date": "2026-12-19", "dev": 1.0}},
            },
        }
        iv_blocked = {
            "events": [{"date": "2026-12-19", "exec_date": None, "cat": "美股",
                        "leg": "513500", "action": "降权", "iv": 35.0, "mom": -5.0}],
            "iv_stale": True, "signal_blocked": True,
            "latest_state": {"state": {"美股": "normal", "黄金": "normal", "长债": "normal"}},
        }
        ops4 = oc.build_ops(results=results_ok, threshold=10.0, mgr=mgr_ok,
                            rf=rf_liq, perm=perm_t1, iv_series=iv_blocked, div=div_ok,
                            history_file=hfile)
        by_key = {x["key"]: x for x in ops4["items"]}
        assert "触发 12% 保证金强平" in by_key["ic_roll"]["title"]
        assert by_key["ic_roll"]["level"] == "warn"
        assert "今日收盘执行 原生±40%" in by_key["permanent"]["detail"]
        assert "已阻断 IV 调仓信号" in by_key["permanent"]["detail"]
        assert "今日触发【美股 降权】" not in by_key["permanent"]["detail"]
        print("  [PASS] UNIT-OPS-HARDENING-LINKAGE")

    print("=== ops_center 验证 === PASS")


if __name__ == "__main__":
    _run_tests()
