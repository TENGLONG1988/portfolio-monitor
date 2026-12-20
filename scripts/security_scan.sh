#!/usr/bin/env bash
# 公开仓库安全自检：全历史凭证 / 隐私边界扫描（零第三方依赖）。
# 只报「命中数量 + 文件名」，绝不打印匹配行内容，避免把疑似值回显进公开日志。
# 弥补 GitHub 在线代码搜索 incomplete_results 的盲区：扫全部分支 + 全部 commit。
# 注意：1/2 段扫全历史，命中代表「曾经泄漏过」——即使已从工作树删除也会报红，
# 这是有意的（泄漏过的凭证必须轮换，删除文件不等于安全）；确认已轮换后人工销项。
#
# 用法：bash scripts/security_scan.sh
# 退出码：0 = 无硬信号命中；1 = 命中硬信号（需人工处置）；2 = 运行环境异常。
#
# 判定分级：
#   [RED]   硬信号——高熵凭证特征 / 私钥头 / 快照入库 / 隐私数据文件命中，必须处置
#   [WARN]  软信号——关键词命中，已确认是占位符/测试假值/代码读环境变量，供人工复核
set -uo pipefail

cd "$(dirname "$0")/.." || exit 2

RED=0
WARN=0

# 全历史 commit 列表（空仓库时给空串，git grep 无 rev 退化为工作树）
REVS=$(git rev-list --all 2>/dev/null)

note() { printf '%s\n' "$*"; }

# ---------- 1. 硬信号：真实凭证特征（全历史） ----------
# 命中即 RED。只输出文件名去重，不输出行内容。
HARD_PAT='AKIA[0-9A-Z]{16}|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|-----BEGIN (RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----'
hard_files=""
if [ -n "$REVS" ]; then
    hard_files=$(git grep -liE "$HARD_PAT" $REVS -- 2>/dev/null | sed 's/^[^:]*://' | sort -u)
fi
if [ -n "$hard_files" ]; then
    n=$(printf '%s\n' "$hard_files" | wc -l | tr -d ' ')
    note "[RED] 硬凭证特征命中 ${n} 个文件（全历史）："
    printf '%s\n' "$hard_files" | sed 's/^/        /'
    RED=$((RED + n))
else
    note "[OK] 1/5 硬凭证特征：0 命中"
fi

# ---------- 2. 敏感文件名（全历史任意路径） ----------
SENS_PAT='(^|/)(\.env|\.env\.[^e][^x][^a][^m][^p][^l][^e]|id_rsa|id_ed25519|credentials\.json|.*\.pem|.*\.key)$|broker_positions\.json$'
sens_files=""
if [ -n "$REVS" ]; then
    sens_files=$(git log --all --name-only --pretty=format: 2>/dev/null | sort -u | grep -iE "$SENS_PAT")
fi
if [ -n "$sens_files" ]; then
    n=$(printf '%s\n' "$sens_files" | wc -l | tr -d ' ')
    note "[RED] 敏感文件名命中 ${n} 个（全历史）："
    printf '%s\n' "$sens_files" | sed 's/^/        /'
    RED=$((RED + n))
else
    note "[OK] 2/5 敏感文件：0 命中"
fi

# ---------- 3. 数据文件隐私（邮箱 / 本地绝对路径 / 内网地址） ----------
# 只扫入库的 JSON，只报文件名与命中类别计数，不打印具体值。
py_out=$(python3 - <<'PY' 2>/dev/null
import glob, json, re, sys
pats = {
    "email":     re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    "localpath": re.compile(r"/Users/[A-Za-z0-9_]+"),
    "intranet":  re.compile(r"(?:localhost|127\.0\.0\.1|192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+)"),
}
rows = []
for path in sorted(glob.glob("*.json")):
    try:
        text = open(path, encoding="utf-8").read()
    except Exception:
        continue
    hits = {k: len(p.findall(text)) for k, p in pats.items()}
    for k, n in hits.items():
        if n:
            rows.append((path, k, n))
for path, k, n in rows:
    print(f"{path}|{k}|{n}")
PY
)
if [ -n "$py_out" ]; then
    note "[RED] 数据文件隐私命中（只列文件+类别+数量，不列值）："
    printf '%s\n' "$py_out" | while IFS='|' read -r f k n; do
        note "        ${f}  ${k}=${n}"
    done
    RED=$((RED + $(printf '%s\n' "$py_out" | wc -l | tr -d ' ')))
else
    note "[OK] 3/5 数据文件隐私：0 命中"
fi

# ---------- 4. 真实快照是否入库（当前工作树） ----------
snap=$(git ls-files 'snapshot*.json' 2>/dev/null | grep -v 'tests/fixtures/')
if [ -n "$snap" ]; then
    n=$(printf '%s\n' "$snap" | wc -l | tr -d ' ')
    note "[RED] 真实快照入库 ${n} 个："
    printf '%s\n' "$snap" | sed 's/^/        /'
    RED=$((RED + n))
else
    note "[OK] 4/5 快照入库：0 命中"
fi

# ---------- 5. gitignore 拦截验证（关键隐私路径必须被忽略） ----------
must_ignore=(.env deploy/.env deploy/broker_positions.json snapshot.json)
leak=0
for p in "${must_ignore[@]}"; do
    if ! git check-ignore -q "$p" 2>/dev/null; then
        note "        ${p} 未被 .gitignore 拦截"
        leak=$((leak + 1))
    fi
done
if [ "$leak" -gt 0 ]; then
    note "[RED] gitignore 拦截缺失 ${leak} 项"
    RED=$((RED + leak))
else
    note "[OK] 5/5 gitignore 拦截：${#must_ignore[@]}/${#must_ignore[@]}"
fi

# ---------- 6. 软信号：关键词命中（人工复核，不直接判红） ----------
# 已知例外：deploy/.env.example 占位符、audit_production.py 测试假值、
# server.py / alert_watchdog.py 读环境变量代码、注释里的 token 字样。
soft=$(git grep -liE 'api[_-]?key|secret|token|password|webhook|cookie|bearer' -- '*.py' '*.json' '*.md' '*.yml' '*.yaml' '*.sh' 2>/dev/null | sort -u)
if [ -n "$soft" ]; then
    n=$(printf '%s\n' "$soft" | wc -l | tr -d ' ')
    note "[WARN] 关键词命中 ${n} 个文件（需人工确认是占位符/测试值/代码，非真实凭证）："
    printf '%s\n' "$soft" | sed 's/^/        /'
    WARN=$n
fi

note "----"
note "结论：RED=${RED}  WARN=${WARN}"
if [ "$RED" -gt 0 ]; then
    note "FAIL：存在硬信号命中，禁止提交/发布，先人工处置。"
    exit 1
fi
note "PASS：无硬信号命中。WARN 项请人工复核后再提交。"
exit 0
