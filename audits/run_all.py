#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键运行全部生产审计闸门（三态：0=PASS / 1=FAIL / 2=SKIP_NO_DATA）：
- 默认模式：python3 audits/run_all.py（有 SKIP_NO_DATA 时返回 2，绝不计绿）
- 严格模式：python3 audits/run_all.py --strict（或 AUDIT_STRICT=1；任何 SKIP 均判 FAIL 返回 1）
"""
import os
import subprocess
import sys

os.environ.setdefault("PORTFOLIO_ALLOW_SAMPLE_SNAPSHOT", "1")
STRICT = ("--strict" in sys.argv[1:]) or (os.environ.get("AUDIT_STRICT") == "1")
DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = [
    "test_retry.py",
    "audit_dual.py",
    "audit_structure.py",
    "audit_pages.py",
    "audit_newgen.py",
    "audit_combo_backtest.py",
    "audit_consistency.py",
    "audit_usd_bond.py",
    "audit_dividend.py",
    "audit_d9v.py",
    "audit_iv_momentum.py",
    "audit_ops_center.py",
    "audit_dual_pool.py",
    "audit_regime_switch.py",
    "audit_perm_regime.py",
    "audit_hardening.py",
    "audit_production.py",
]

passed = []
skipped = []
failed = []
for name in SCRIPTS:
    path = os.path.join(DIR, name)
    print("\n================ {} ================".format(name))
    rc = subprocess.call([sys.executable, path])
    if rc == 0:
        passed.append(name)
    elif rc == 2:
        skipped.append(name)
    else:
        failed.append(name)

print("\n================ SUMMARY ================")
print("PASS: {}/{} | SKIP_NO_DATA: {}/{} | FAIL: {}/{}".format(
    len(passed), len(SCRIPTS), len(skipped), len(SCRIPTS), len(failed), len(SCRIPTS)))
if skipped:
    print("SKIP_NO_DATA ({}): {}".format(len(skipped), ", ".join(skipped)))
if failed:
    print("FAILED ({}): {}".format(len(failed), ", ".join(failed)))
    sys.exit(1)
if skipped:
    if STRICT:
        print("STRICT MODE FAILED: 存在 SKIP_NO_DATA，严禁缺缓存计绿！")
        sys.exit(1)
    print("INCOMPLETE (SKIP_NO_DATA): 本地缓存未全量就绪，不可宣称全绿 PASS（返回码 2）。")
    sys.exit(2)
print("ALL {} AUDITS PASSED!".format(len(SCRIPTS)))
sys.exit(0)
