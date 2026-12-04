# Superset 部门用户组同步

业务来源为 book 库。参考 grafana_api 的业务员工/部门查询实现，独立运行，不修改 Grafana 服务。
以 book 库有效员工为源，以手机号匹配 Superset username。缺失账号自动创建，已有账号只更新部门组，不修改其密码、启用状态、直接角色或用户组的角色权限。新建账号使用 SUPERSET_INITIAL_PASSWORD，默认12345678，不写入日志；初始邮箱使用手机号加 SUPERSET_EMAIL_DOMAIN，需按实际情况调整。统一登录需另行接入，初始密码不代表员工可用盒子密码登录。

## 配置与运行

需要 Python 3.10+。安装 requirements.txt，复制 .env.example 为 .env，填入Hologres 与 Superset 管理账号配置。不要提交真实凭据。

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
# 填写 .env 后预览所有已有账号
.venv/bin/python superset_group_sync_service.py --reconcile
# 预览单人
.venv/bin/python superset_group_sync_service.py --mobile 17537180952
# 确认预览后执行
.venv/bin/python superset_group_sync_service.py --reconcile --apply
# HTTP 服务
.venv/bin/python superset_group_sync_service.py
```

接口默认预览，只有 dry_run=false 才写入。单人接口必须提供 mobile。

```bash
curl -X POST http://127.0.0.1:8089/sync/superset/group \
  -H "X-API-Key: $SYNC_API_KEY" -H 'Content-Type: application/json' \
  -d '{"mobile":"17537180952","dry_run":true}'
curl -X POST http://127.0.0.1:8089/sync/superset/group/reconcile \
  -H "X-API-Key: $SYNC_API_KEY" -H 'Content-Type: application/json' \
  -d '{"dry_run":true}'
```

## 同步边界

- 部门层级沿用原项目：parent_ids 的第4段，不足4段则取自身组织 ID。
- 只同步 del_flag=0、status=1 的业务员工。查不到、手机号重复、部门为空时跳过，保留现状，不自动判定离职/停用。
- 组名为 box_部门名称，按名称复用或创建；新组不带任何角色，需管理员在 Superset 手动绑定角色后才产生相应权限。
- box_ 是受管命名空间；调部门时移除账号原有 box_ 组，加入目标组，保留其他手动组。部署前确认没有同前缀的非同步组；必要时改用独有 GROUP_PREFIX。
- 组角色保留，账号直接角色保留。通过加入已有组继承该组现有权限，因此上线前应核对组角色。
- 不删除空组；不自动改名/识别部门改名；改名后按新组处理。
- 服务内串行执行。不要同时运行多个服务或 CLI 写入；同步期间避免人工编辑同一账号的组，否则存在覆盖竞态。
- API 故障会中止本次同步，已完成的更新不回滚；重试会核对现状。Superset API 请求超时30秒。
- Superset 账号列表、用户组列表采用分页读取；book 员工按 ID 每500条分页扫描。
- 可选定时核对：MONITOR_ENABLED=true；默认 MONITOR_DRY_RUN=true，只预览。首次在一个间隔后运行。
- 支持缺失账号自动创建；不提供离职停用、自动角色授权。

## 验证

```bash
.venv/bin/python -m unittest -v test_sync.py
```

测试使用模拟 API/业务数据，不连接生产数据库，不写生产 Superset。

## 服务器运行管理

详见 [deploy/README.md](deploy/README.md)。新增 SQLite 持久化状态、变更事件、跨进程锁、指数退避重试与 systemd 定时器。`--status` 可查看最近20次运行。不同时启用内置监控和 systemd timer。

## 邮箱同步

通过 book.admin_user.employee_id 工号关联 bi.dim_org_auth_dingtalk_user_info_df.job_number，读取 email；同工号多条记录只有非空邮箱一致时才采用，存在不同邮箱时跳过邮箱同步；空或明显无效的邮箱不覆盖已有值。新账号无有效来源邮箱时仍使用占位邮箱。预览和变更日志包含邮箱前后值，需限制状态目录访问。已有账号邮箱通过 API 更新并回读校验。

数据来源已切换到 Hologres 数据库 db：book.admin_user、book.admin_organ、bi.dim_org_auth_dingtalk_user_info_df。使用 HOLO_* 环境变量，端口80为 PostgreSQL 协议，连接显式启用只读事务及60秒语句超时；不再直连盒子 MySQL。

## 增量模式（默认）

首次没有本地基线时全量对账。每轮仍读取 Holo 员工快照，按来源员工ID保存字段摘要；手机号、姓名、部门、邮箱或组前缀变化时才处理该员工。没有变化时不调用 Superset API。只有账号处理成功后才更新 SQLite employee_state，预览、跳过及失败不推进基线；部分成功后重试会跳过已成功员工。

这是“来源快照＋摘要增量”，不是 CDC，不依赖 update_date，因此也能发现钉钉邮箱单独变化。账号已有字段的更新范围仍为邮箱及部门组；姓名参与变化检测但暂不覆盖现有姓名。离职/删除仍不自动停用。

普通运行受本地摘要限制，不会发现 Superset 侧人工修改；需要时用 `--reconcile --force` 预览、`--reconcile --force --apply` 强制对账，HTTP请求对应 `force:true`。建议定期维护时强制核对。删除状态库或换服务器未迁移状态库，会重新全量对账。必须持久化 SYNC_STATE_DIR，不要放临时目录。

账号创建策略更新：不再使用统一初始密码，SUPERSET_INITIAL_PASSWORD 已废弃。来源为 book.admin_user.mobile/password；只有 SOURCE_PASSWORD_FORMAT=plaintext 且密码非空、非哈希形态时，创建 API 才直接使用来源密码。缺失、疑似哈希或格式未确认时跳过创建，预览同样显示阻断原因，不推进增量状态。已有账号不重置密码。当前来源为32位十六进制形态，不能用 API 复制成可验证原密码的账号，应接统一认证。密码不写入状态、摘要、日志或输出。
