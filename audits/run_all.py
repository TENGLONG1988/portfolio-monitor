#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键运行全部在线生产审计闸门：python3 audits/run_all.py"""
import os
import subprocess
import sys

os.environ.setdefault("PORTFOLIO_ALLOW_SAMPLE_SNAPSHOT", "1")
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

failed = []
for name in SCRIPTS:
    path = os.path.join(DIR, name)
    print("\n================ {} ================".format(name))
    rc = subprocess.call([sys.executable, path])
    if rc != 0:
        failed.append(name)

print("\n================ SUMMARY ================")
if failed:
    print("FAILED ({}/{}): {}".format(len(failed), len(SCRIPTS), ", ".join(failed)))
    sys.exit(1)
print("ALL {} AUDITS PASSED!".format(len(SCRIPTS)))
sys.exit(0)
