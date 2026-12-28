#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键运行全部生产审计闸门（三态：0=PASS / 1=FAIL / 2=SKIP_NO_DATA）：
- 默认模式：python3 audits/run_all.py（有 SKIP_NO_DATA 时返回 2，绝不计绿）
- 严格模式：python3 audits/run_all.py --strict（或 AUDIT_STRICT=1；任何 SKIP 均判 FAIL 返回 1）
- CI 环境性豁免：AUDIT_ENV_SKIP 仅允许显式声明的脚本因干净 checkout 缺持久大缓存而 SKIP；
  此时仍打印 INCOMPLETE，绝不宣称 ALL PASSED；FAIL 或白名单外 SKIP 一律返回 1。
"""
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


def decide(passed, skipped, failed, total, strict=False, env_skip=(), quiet=False):
    """三态判定（纯函数，可独立证伪）：FAIL 或白名单外 SKIP 必红，严格模式任何 SKIP 必红。"""
    env_skip = set(env_skip)
    unwaived = list(skipped) if strict else [s for s in skipped if s not in env_skip]
    if not quiet:
        print("\n================ SUMMARY ================")
        print("PASS: {}/{} | SKIP_NO_DATA: {}/{} | FAIL: {}/{}".format(
            len(passed), total, len(skipped), total, len(failed), total))
        if skipped:
            print("SKIP_NO_DATA ({}): {}".format(len(skipped), ", ".join(skipped)))
        if failed:
            print("FAILED ({}): {}".format(len(failed), ", ".join(failed)))
    if failed:
        return 1
    if unwaived:
        if strict:
            if not quiet:
                print("STRICT MODE FAILED: 存在 SKIP_NO_DATA，严禁缺缓存计绿！")
            return 1
        if not quiet:
            print("INCOMPLETE (SKIP_NO_DATA): 本地缓存未全量就绪，不可宣称全绿 PASS（返回码 2）。")
        return 2
    if skipped:
        if not quiet:
            print("INCOMPLETE (CI ENV SKIP): 仅 {} 因 CI 无持久缓存未完成，不可宣称全绿 PASS。".format(
                ", ".join(skipped)))
        return 0
    if not quiet:
        print("ALL {} AUDITS PASSED!".format(total))
    return 0


if __name__ == "__main__":
    STRICT = ("--strict" in sys.argv[1:]) or (os.environ.get("AUDIT_STRICT") == "1")
    ENV_SKIP = [] if STRICT else [
        x.strip() for x in os.environ.get("AUDIT_ENV_SKIP", "").split(",") if x.strip()
    ]
    passed, skipped, failed = [], [], []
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
    sys.exit(decide(passed, skipped, failed, len(SCRIPTS),
                    strict=STRICT, env_skip=ENV_SKIP))
