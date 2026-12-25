#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""幂等挂载脚本：在 dividend_core.py 的 _compute_uncached 与 render_block 末尾接入 dividend_d9v 对比曲线。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "dividend_core.py"


def main():
    src = TARGET.read_text(encoding="utf-8")
    changed = False
    a1 = (
        '        out["data_stale"] = False\n'
        '        out["data_age_days"] = 0\n'
        '    return out'
    )
    b1 = (
        '        out["data_stale"] = False\n'
        '        out["data_age_days"] = 0\n'
        '    if params is None:\n'
        '        import dividend_d9v as _d9v\n'
        '        _d9v.attach_d9v(out, data, uni, st_events)\n'
        '    return out'
    )
    if "attach_d9v" not in src and a1 in src:
        src = src.replace(a1, b1, 1)
        changed = True

    a2 = '        \'<script>\' + CHART_JS + \'</script>\'\n        \'</div>\'\n    )'
    b2 = (
        '        \'<script>\' + CHART_JS + \'</script>\'\n'
        '        \'</div>\'\n'
        '    )\n'
        '    import dividend_d9v as _d9v\n'
        '    return _d9v.render_d9v_overlay(r, html)'
    )
    if "render_d9v_overlay" not in src and a2 in src:
        src = src.replace('    return (\n        \'<div class="dv-panel">\'\n', '    html = (\n        \'<div class="dv-panel">\'\n', 1)
        src = src.replace(a2, b2, 1)
        changed = True

    if changed:
        TARGET.write_text(src, encoding="utf-8")
        print("Wired dividend_d9v into dividend_core.py successfully.")
    else:
        print("Already wired (no changes needed).")


if __name__ == "__main__":
    main()
