# Portfolio Monitor 生产部署手册

## 方案 A：Docker Compose 一键部署（推荐，含 HTTPS 反代 + 定时运维 + 主动告警）

1. 准备环境变量与真实快照：
   ```bash
   cp deploy/.env.example deploy/.env
   # 编辑 deploy/.env：填入 PM_DOMAIN（如 monitor.example.com）、PM_BASIC_AUTH 与 ALERT_WEBHOOK_URL
   ```
2. 启动服务（主服务 + 定时运维 Sidecar + Caddy HTTPS 反代）：
   ```bash
   docker compose up -d --build
   ```
3. 将真实 `snapshot.json` 放入持久卷 `/data/snapshot.json`：
   ```bash
   docker cp snapshot.json portfolio-monitor-app:/data/snapshot.json
   docker compose restart app
   ```

## 方案 B：裸机 Linux systemd 部署

```bash
sudo cp deploy/systemd/portfolio-monitor.service /etc/systemd/system/
sudo cp deploy/systemd/portfolio-monitor-ops.service /etc/systemd/system/
sudo cp deploy/systemd/portfolio-monitor-ops.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now portfolio-monitor.service portfolio-monitor-ops.timer
```

## 实盘对账（整数手数 + 保证金风险度 + 权重偏离）

```bash
python3 scripts/reconcile_positions.py \
  --account deploy/broker_positions.sample.json \
  --target-lev 1.0 \
  --ic-spot 6150
```

## 启用 GitHub Actions CI 门禁

```bash
cp docs/ci.workflow.yml .github/workflows/ci.yml
git add .github/workflows/ci.yml && git commit -m "ci: enable github actions" && git push
```

## 补全全量已退市 A 股 + 北交所 920xxx 日线数据（零幸存者偏差）

```bash
pip install baostock
python3 scripts/fetch_delisted_baostock.py
python3 -c "import dividend_data; dividend_data.rebuild_all(use_raw=False)"
```
