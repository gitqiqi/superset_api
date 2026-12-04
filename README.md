# Superset 员工与部门组同步

Hologres只读查询员工，Superset API写账号和部门组。每轮统一按来源摘要判断：无状态或字段变化才同步；成功后保存状态，无变化不访问Superset。不是CDC，每轮仍读取来源快照。

## 来源与授权范围

- 数据库db：book.admin_user、book.admin_organ；仅del_flag=0且status=1的有效员工。
- 邮箱：admin_user.employee_id = bi.dim_org_auth_dingtalk_user_info_df.job_number。工号去首尾空格，非空邮箱唯一时采用；冲突或空值不覆盖已有邮箱。
- 登录账号为来源mobile，按精确手机号匹配Superset username。重复手机号或无部门时跳过。
- 部门沿用原逻辑：parent_ids第4段，不足4段用自身部门。组名为GROUP_PREFIX加部门名。
- 只替换受管前缀内的组，保留手动组和非受管直接角色；不删除组，不自动停用离职账号，不覆盖已有姓名或密码。
- 新组无角色，需在Superset手动绑定；加入已有组会继承组权限。前缀必须专用于此服务。

## 账号初始密码

创建新账号时直接使用 SUPERSET_INITIAL_PASSWORD，默认12345678；不读取盒子密码、不复制哈希。已有账号密码不修改，员工修改密码后后续同步也不会覆盖。密码不进入摘要、状态或日志。统一认证尚未接入，新账号使用Superset本地初始密码登录。

## 安装与运行

Python 3.10+，需要访问Hologres PostgreSQL端口80及Superset HTTPS。

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
chmod 600 .env
# 填写HOLO_*及SUPERSET_*；不要提交真实凭据
.venv/bin/python superset_group_sync_service.py --reconcile
.venv/bin/python superset_group_sync_service.py --mobile 你的测试手机号
# 写入
.venv/bin/python superset_group_sync_service.py --reconcile --apply
# 忽略摘要，强制核对目标端人工变化
.venv/bin/python superset_group_sync_service.py --reconcile --force
.venv/bin/python superset_group_sync_service.py --status
```

正常运行不检测Superset侧人工变化，需要时--force核对。不要删除或遗漏迁移SYNC_STATE_DIR，否则下一轮会重新对账。

## 定时及故障

服务器使用 [systemd部署说明](deploy/README.md)：完成后间隔5分钟再次运行，单轮10分钟上限。不要同时开启内置MONITOR_ENABLED轮询。默认部署service为预览，必须显式添加--apply才写入。

SQLite保存运行状态、账号变更和API错误路径/状态码；失败最多重试3轮，只重试未成功保存状态的员工。单账号失败不阻止后续员工，创建超时后重新读现状，避免盲目重放POST。进程中断后锁自动释放，下轮标记遗留running为interrupted。无部门等跳过项使运行状态为blocked，不冒充success。

日志不记录API请求体或密码，但账号ID、邮箱、组名属于员工信息，须限制状态目录及日志访问。SQLite暂不自动清理，按内部保留期限定期归档。没有自动失败告警；应由服务器监控检查failed/blocked及长时间未成功运行。

HTTP模式可选：设置SYNC_API_KEY后直接运行脚本，单人POST /sync/superset/group、批量POST /sync/superset/group/reconcile，请求头X-API-Key，JSON支持mobile、dry_run（默认true）、force（默认false）。绑定本机地址；systemd模式不需要HTTP服务。

## 测试

```bash
.venv/bin/python -m unittest discover -s . -p 'test_*.py' -v
```

测试使用模拟数据和临时SQLite，不写生产Superset。

## 盒子角色同步

通过 book.admin_user.role_id 关联 book.admin_role.id，使用 role_name 创建或复用 ROLE_PREFIX+角色名（默认box_role_）。新建角色为空权限，管理员在Superset配置看板等权限；不复制盒子权限、不复用同名Admin等内置角色。员工角色变化时替换受管前缀角色，保留其他手动角色。来源角色为空时保留现有角色。前缀需专用；不要中途更换，旧前缀角色不会自动清理。角色ID和名称参与增量摘要。本版本升级会重新核对现有员工一次。
