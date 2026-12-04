# Linux 服务器部署（systemd）

新账号使用 SUPERSET_INITIAL_PASSWORD，默认12345678，不写入日志；已有账号密码不修改。统一登录尚未接入，同步账号不代表统一登录已可用。

将代码上传到 /opt/superset_api，不上传本机 .env、__pycache__、state 或测试输出。需要 Python 3.10+，可访问 Hologres PostgreSQL 协议 和 Superset HTTPS。

以下命令在服务器执行：

```bash
sudo useradd --system --home /nonexistent --shell /usr/sbin/nologin superset-sync
sudo python3 -m venv /opt/superset_api/.venv
sudo /opt/superset_api/.venv/bin/pip install -r /opt/superset_api/requirements.txt
sudo install -m 600 /opt/superset_api/.env.example /etc/superset-sync.env
sudoedit /etc/superset-sync.env
sudo install -m 644 /opt/superset_api/deploy/superset-sync.service /etc/systemd/system/
sudo install -m 644 /opt/superset_api/deploy/superset-sync.timer /etc/systemd/system/
sudo systemctl daemon-reload
```

填写 /etc/superset-sync.env：Hologres 只读连接、Superset 管理凭据、账号初始化策略。GROUP_PREFIX 必须专用于本同步服务。定时模式不监听 HTTP，不需要 SYNC_API_KEY；不要同时开启内置 MONITOR_ENABLED。

先预览：编辑 service，把 ExecStart 末尾的 --apply 去掉，执行：

```bash
sudo systemctl daemon-reload
sudo systemctl start superset-sync.service
sudo journalctl -u superset-sync.service -n 100 --no-pager
```

确认结果和账号登录策略后，恢复 --apply，再执行一次，确认后开启定时器：

```bash
sudo systemctl daemon-reload
sudo systemctl start superset-sync.service
sudo systemctl enable --now superset-sync.timer
systemctl list-timers superset-sync.timer
```

查看最近20次状态：

```bash
sudo -u superset-sync env SYNC_STATE_DIR=/var/lib/superset-sync /opt/superset_api/.venv/bin/python /opt/superset_api/superset_group_sync_service.py --status
```

SQLite 文件 /var/lib/superset-sync/runs.sqlite3：runs 保存 run_id、开始/结束时间（Unix 时间）、状态、尝试次数；events 保存 API 写操作开始/完成、错误路径/HTTP状态、账号结果及组变更前后 ID。未记录请求体、密码或 Token；记录仍有员工账号ID和部门信息，只限运维访问。可用 sqlite3 按 run_id 查询详情：

```sql
SELECT datetime(at,'unixepoch'),kind,detail FROM events
WHERE run_id='替换为实际run_id' ORDER BY id;
```

重试为整轮重新对账，默认3次、指数退避5/10秒；每次重新读取 Superset 现状，不盲目重放创建 POST。超时后若服务端实际创建成功，下一轮按账号/组名称找到后继续。永久错误也最多重试3次；参数错误直接失败。失败不回滚已完成账号，下一次定时运行会继续核对。认证401通过新一轮登录恢复。源库故障不执行账号变更。

进程锁覆盖整轮及重试，CLI和服务共享同一状态目录时不会并行写入。进程异常退出后锁由操作系统释放；下一轮把遗留 running 标记为 interrupted。服务超时可能留下 running，下一轮启动后修正。不要在不同机器同时运行。

停止：sudo systemctl disable --now superset-sync.timer；必要时 sudo systemctl stop superset-sync.service。日志保留由 journald 配置管理；SQLite 记录不自动清理，定期备份并按企业保留期限归档，避免持续增长。

数据来源已切换到 Hologres 数据库 db：book.admin_user、book.admin_organ、bi.dim_org_auth_dingtalk_user_info_df。使用 HOLO_* 环境变量，端口80为 PostgreSQL 协议，连接显式启用只读事务及60秒语句超时；不再直连盒子 MySQL。

当前版本定时任务默认按摘要增量，仅变化员工访问 Superset。状态目录须随服务器迁移。必要时在 service 的 ExecStart 添加 --force 执行一次全量核对，完成后去掉，避免每5分钟全量。普通增量不会发现目标端人工变更。

整轮运行上限为10分钟（TimeoutStartSec=10min），超时由systemd终止，锁随进程退出释放。定时器在本轮结束后间隔5分钟再次执行；成功记录保留，失败/未完成记录下一轮重试。连续失败告警尚未实现，可通过systemctl状态和journalctl排查。更新服务器配置后需重新安装service文件并执行 systemctl daemon-reload。

账号创建策略更新：不再使用统一初始密码，SUPERSET_INITIAL_PASSWORD 已废弃。来源为 book.admin_user.mobile/password；只有 SOURCE_PASSWORD_FORMAT=plaintext 且密码非空、非哈希形态时，创建 API 才直接使用来源密码。缺失、疑似哈希或格式未确认时跳过创建，预览同样显示阻断原因，不推进增量状态。已有账号不重置密码。当前来源为32位十六进制形态，不能用 API 复制成可验证原密码的账号，应接统一认证。密码不写入状态、摘要、日志或输出。

最新密码策略：新账号创建时使用 SUPERSET_INITIAL_PASSWORD（默认12345678），不再读取盒子密码，SOURCE_PASSWORD_FORMAT不再使用。已有账号密码不变。更新/etc/superset-sync.env后下次任务自动读取，无需重载systemd；改service文件才需daemon-reload。
