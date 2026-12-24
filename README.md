# 419FT / N28 双彩种自动投注与控制台系统

基于 Python（Flask + Waitress + Telethon）与轻量原生前端构建的多用户 Telegram 自动投注、算法分析、自动报数与管理后台系统，支持 **加拿大28（`jnd28`）** 与 **哈希28（`hash28`）** 双彩种完全隔离运行。

> **隐私与安全声明**：本仓库为纯净源码导出，不包含任何用户数据、管理员凭据、Telegram 会话（`*.session`）、支付密钥、SMTP 密码或运行日志。所有敏感配置均通过环境变量或运行时目录加载。

---

## 核心特性

### 1. 双彩种完全隔离
- 支持 **加拿大28（`jnd28`）** 与 **哈希28（`hash28`）** 独立切换，开奖源、历史数据集、算法池、策略配置、收藏算法、余额与收益统计完全隔离。
- 自动报数、自动抢红包、服务通知等模块按彩种能力自动隔离。

### 2. 统一多任务投注引擎（7 大模块 + 策略下注）
- **策略下注**：支持马丁 7 档倍投（按 A/B/C 独立档位推进与自动适配资金）及自定义组合策略。
- **统一任务化悬浮窗编辑**：`自定义玩法`、`自动追号`、`杀组算法`、`特殊杀组`、`跟投模式`、`长龙捕手`、`伺机而动` 全部采用统一紧凑任务行 + 居中悬浮窗编辑器，支持多任务并行、独立开关与静默自动保存。
- **严格整数下注与余额校准**：全站下注金额统一取整；结合下注前后余额回执进行盈亏校准。
- **排行榜**：内置「高手榜 / 菜逼榜」，支持按当日 / 7 日 / 总榜及多币种（USDT / KK币 等）独立排行。

### 3. 算法大厅与自动报数
- **算法大厅**：内置精选杀组/杀码算法 + 每彩种独立 **1000 编号随机算法池**，支持多维实时排序、收藏隔离、历史最高连中/连挂持久化。
- **自动报数**：支持多规则定时/按期播报、自定义格式模板、连输自动重开与邮件/消息提醒。
- **自动抢红包**：支持实时监控、延时解锁红包定时抢取及沾一沾类红包。

### 4. 独立管理员后台（电脑 & 手机双端适配）
- 独立进程与独立管理员认证体系（单管理员锁定 + 阶梯 IP 封禁 + 图形验证码 + WAF + 文件防篡改 FIM）。
- **服务器监控与优化**：实时展示 CPU（含宿主机 Steal 抢占）、内存、磁盘、进程线程/FD/TG连接/缓存占用；内置**定期自动优化**守护线程与**一键手动/深度优化**（回收空闲 TG Worker、裁剪快照缓存、清理临时文件、`gc.collect()` + glibc `malloc_trim` 归还内存）。

---

## 目录结构

```text
.
├── n28-frontend/              # 主站前端（HTML / CSS / JS / 静态资源）
├── tgauto/
│   ├── pc28_source.py         # 加拿大28开奖源
│   ├── hash28_source.py       # 哈希28开奖源
│   ├── n28_engine.py          # 数据集管理与增量追加
│   ├── random_kill.py         # 杀码 / 杀组核心引擎
│   ├── random_algo_pool.py    # 1000 编号随机算法池
│   ├── admin-frontend/        # 独立管理员后台前端（PC + 移动端适配）
│   └── web/
│       ├── api.py             # 主站后端入口（Waitress，默认 127.0.0.1:8899）
│       ├── admin_site.py      # 独立管理后台入口（Waitress，默认 127.0.0.1:8898）
│       ├── engine_dispatch.py # 多用户投注调度与结算核心
│       ├── engine_core_mart.py# 马丁策略状态机
│       ├── freebet_store.py   # 自定义玩法多任务模块
│       ├── bet_store.py       # 杀组算法任务模块
│       ├── chase_store.py     # 自动追号模块（支持单号自定义金额）
│       ├── dragon_store.py    # 长龙捕手模块
│       ├── wait_store.py      # 伺机而动模块
│       ├── pair_store.py      # 特殊杀组模块
│       ├── report_store.py    # 自动报数模块
│       ├── redpacket_grab.py  # 自动抢红包模块
│       ├── tg_api.py          # Telethon 单账号管理与并发队列
│       ├── sys_optimizer.py   # 定期自动优化与运行时监控采集
│       ├── security_shield.py # WAF / 防 CC / FIM 文件防篡改
│       └── requirements.txt   # Python 依赖
├── water/                     # 独立辅助机器人与 Web 服务
├── redeploy.sh                # 安全部署脚本
└── UPDATE_SUMMARY.md          # 版本迭代与安全加固更新日志
```

---

## 环境变量配置

部署前请通过 systemd `EnvironmentFile` 或 shell 环境变量注入所需密钥（切勿写入代码仓库）：

| 变量名 | 说明 |
|---|---|
| `N28_HOST` / `N28_PORT` | 主站监听地址与端口（默认 `127.0.0.1:8899`） |
| `N28_THREADS` | 主站 Waitress 工作线程数（默认 `24`） |
| `N28_ADMIN_HOST` / `N28_ADMIN_PORT` | 管理后台监听地址与端口（默认 `127.0.0.1:8898`） |
| `TG_API_ID` / `TG_API_HASH` | Telegram 客户端 API 凭据 |
| `TG_BOT_TOKEN` | Telegram 机器人 Token（可选） |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASS` | 邮件通知 SMTP 配置（可选） |
| `KKPAY_MERCHANT_ID` / `KKPAY_SECRET` | KKPay 支付回调配置（可选） |
| `OKPAY_APP_ID` / `OKPAY_TOKEN` | OKPay 支付回调配置（可选） |

---

## 快速启动

```bash
# 1. 创建虚拟环境并安装依赖
python3 -m venv venv
source venv/bin/activate
pip install -r tgauto/web/requirements.txt waitress telethon cryptg

# 2. 启动主站服务（默认 127.0.0.1:8899）
python tgauto/web/api.py

# 3. 启动独立管理员后台（默认 127.0.0.1:8898/admin/）
python tgauto/web/admin_site.py
```

生产环境建议配合 **Nginx 反向代理**（静态资源 `/assets/` 与 `/admin/assets/` 开启 `gzip_static on`）及 **systemd** 托管 `n28-api.service` 与 `n28-admin.service`。

---

## 更新日志

详见 [UPDATE_SUMMARY.md](./UPDATE_SUMMARY.md)。
