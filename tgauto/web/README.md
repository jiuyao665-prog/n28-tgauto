# tgauto/web 后端服务说明

本目录包含 419FT / N28 系统的主站 API、独立管理后台与各业务存储/调度模块。

## 主要入口

| 文件 | 默认端口 | 说明 |
|---|---|---|
| `api.py` | `127.0.0.1:8899` | 主站 API 与前端入口（Waitress 多线程），负责双彩种轮询、引擎调度、算法接口与 TG 交互 |
| `admin_site.py` | `127.0.0.1:8898` | 独立管理员后台（`/admin/`），含总览、用户/卡密管理、双彩种监控、服务器监控与优化、安全中心 |
| `tgbot.py` | — | Telegram 机器人服务（通过环境变量 `TG_BOT_TOKEN` 启动） |

## 核心业务模块

- **调度与核心策略**：`engine_dispatch.py`、`engine_core.py`、`engine_core_mart.py`、`custom_play.py`
- **7 大引擎任务模块**：`freebet_store.py`（自定义玩法）、`chase_store.py`（自动追号）、`bet_store.py`（杀组算法）、`pair_store.py`（特殊杀组）、`follow_watch.py`（跟投模式）、`dragon_store.py`（长龙捕手）、`wait_store.py`（伺机而动）
- **辅助与运维**：`report_store.py`（自动报数）、`redpacket_grab.py`（自动抢红包）、`sys_optimizer.py`（定期自动优化与内存回收）、`odds_model.py`（赔率表缓存）
- **安全与权限**：`security_shield.py`（WAF / FIM）、`ip_guard.py`（阶梯封禁）、`captcha.py`（图形验证码）、`user_ctx.py`（多用户与双彩种上下文隔离）

## 本地启动

```bash
cd tgauto/web
python3 api.py          # 主站 http://127.0.0.1:8899
python3 admin_site.py   # 后台 http://127.0.0.1:8898/admin/
```

## 运行时数据（已列入 `.gitignore`）

运行过程中会在本目录及 `data/` 下自动生成 `users.json`、`sessions.json`、`admins.json`、`cards.json`、`security_private/`、`logs/` 与 `*.session` 等文件，请勿提交至代码仓库。
