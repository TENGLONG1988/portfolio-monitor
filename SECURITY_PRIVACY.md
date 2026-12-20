# 安全与隐私护城河规范（SECURITY_PRIVACY.md）

本仓库（`TENGLONG1988/portfolio-monitor`）为公开的量化监控与研究工作台。为保护实盘资产、账户凭证与个人隐私，所有代码修改、自动化脚本、AI Agent 协作与公网部署必须遵守以下底线。

## 1. 监控/研究、AI Agent 与实盘交易严格解耦

- **零实盘凭证**：严禁在仓库文件、Git 历史、AI Agent 工作目录/记忆或运行时环境变量中保存任何券商、支付宝（Alipay）、华宝证券（Huabao）、Coinbase 等平台的 API Key、Secret、Token、交易密码或 Cookie。
- **单向只读边界**：监控与研究脚本仅用于行情分析、指标计算与风险观察，不接入自动下单、资金划转或持仓变更接口。任何实盘执行必须由人工在独立受信客户端中完成。
- **示例配置脱敏**：仓库仅允许提交脱敏占位模板（如 `.env.example`、`deploy/.env.example`、`deploy/broker_positions.sample.json`），禁止出现真实密钥或可复用凭证。

## 2. 公开仓库 OSINT 与隐私卫生

严禁向公开仓库提交或泄露以下信息：

- **实时持仓与运行态快照**：`snapshot.json`（及 `snapshot*.json`）、`deploy/broker_positions.json`、`.ops_history.json`、`.alert_watchdog_state.json`、`backups/` 等。
- **环境变量与密钥文件**：`.env`、`.env.*`、`*.pem`、`*.key`、`credentials*.json`、含 `secret` / `token` 的本地配置。
- **真实财务与身份信息**：真实净值/权益金额、银行账单、税务/身份证件/护照记录、支付宝或券商导出的 `.csv` / `.xlsx` / `.pdf` 个人对账单。
- **本地环境路径**：个人设备绝对路径、用户名、内网 IP 或私钥目录路径（文档与代码中统一使用相对路径或环境变量占位符）。

若不慎提交了敏感信息，**删除文件不够**：必须立即轮换对应凭证，并清理 Git 历史（如 `git filter-repo` 或强推重写）后再恢复同步。

## 3. 安全只读抓取与部署隔离

- **数据目录隔离**：所有运行态缓存、快照与导出文件必须写入独立 `DATA_DIR`（位于仓库工作树之外或被 `.gitignore` 严格忽略），禁止混入源码目录。
- **超时与无状态抓取**：外部公开行情抓取必须设置显式请求超时（connect/read timeout），遵循最小权限与只读原则，**不携带登录态 Cookie 或个人会话凭证**。
- **公网部署强制鉴权**：通过 Docker / Caddy / systemd 等方式暴露至公网时，必须在反向代理或应用层强制启用身份验证（HTTPS + Auth），禁止将含持仓或监控指标的接口裸奔至公网。

## 4. 提交前安全自检命令（Pre-Commit Check）

每次 `git commit` / `git push` 前建议执行。一键全历史自检（弥补 GitHub 在线搜索 `incomplete_results` 盲区，只报命中数量与文件名、不回显疑似值）：

```bash
# 0) 一键全历史安全自检（退出码 0=无硬信号 / 1=需人工处置）
bash scripts/security_scan.sh
```

以下命令做暂存区的即时细粒度检查：

```bash
# 1) 查看待提交文件清单，确认无快照、私有持仓、.env 或导出账单
git status --short
git diff --cached --name-only

# 2) 验证关键敏感路径是否被 .gitignore 正确拦截
git check-ignore -v .env deploy/.env deploy/broker_positions.json snapshot.json test_secret.txt my_tax_export.pdf

# 3) 扫描暂存区是否误含密钥、Token 或真实财务导出关键词
git diff --cached | grep -niE "(api[_-]?key|secret|token|password|cookie|private[_-]?key|BEGIN [A-Z ]+ PRIVATE KEY|alipay|huabao|coinbase)" || echo "OK: no obvious secrets in staged diff"

# 4) 如已安装 gitleaks，建议执行增量扫描
command -v gitleaks >/dev/null 2>&1 && gitleaks protect --staged --verbose || echo "Skip: gitleaks not installed"
```
