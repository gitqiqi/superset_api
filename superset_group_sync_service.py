#!/usr/bin/env python3
"""Sync book employees into Superset accounts and department groups."""
import argparse
import hmac
import hashlib
import re
import json
import logging
import os
from pathlib import Path
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg2
import psycopg2.extras
import requests
import sync_runtime


def load_env():
    for line in Path(__file__).with_name('.env').read_text().splitlines() if Path(__file__).with_name('.env').exists() else []:
        line = line.strip()
        if line and not line.startswith('#') and '=' in line:
            key, value = line.split('=', 1)
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            os.environ.setdefault(key.strip(), value)


def boolean(value):
    if isinstance(value, bool):
        return value
    if str(value).lower() in ('true', '1'):
        return True
    if str(value).lower() in ('false', '0'):
        return False
    raise ValueError('Expected boolean')


class Client:
    def __init__(self):
        self.base = os.environ['SUPERSET_URL'].rstrip('/')
        self.session = requests.Session()
        token = self.call('POST', '/api/v1/security/login', json={
            'username': os.environ['SUPERSET_USERNAME'],
            'password': os.environ['SUPERSET_PASSWORD'], 'provider': 'db', 'refresh': True})['access_token']
        self.session.headers['Authorization'] = 'Bearer ' + token
        self.session.headers['X-CSRFToken'] = self.call('GET', '/api/v1/security/csrf_token/')['result']

    def call(self, method, path, **kwargs):
        run_id = os.getenv('SYNC_CURRENT_RUN')
        # Never journal payloads: user-creation requests contain passwords.
        if run_id and method in ('POST', 'PUT') and '/security/login' not in path:
            sync_runtime.event(run_id, 'api_write_started', {'method': method, 'path': path})
        try:
            r = self.session.request(method, self.base + path, timeout=30, **kwargs)
        except requests.RequestException:
            if run_id:
                sync_runtime.event(run_id, 'api_network_error', {'method': method, 'path': path})
            raise
        if run_id and not r.ok:
            sync_runtime.event(run_id, 'api_error', {'method': method, 'path': path, 'http_status': r.status_code})
        if run_id and r.ok and method in ('POST', 'PUT') and '/security/login' not in path:
            sync_runtime.event(run_id, 'api_write_completed', {'method': method, 'path': path})
        if not r.ok:
            # Avoid logging server response bodies containing credentials or personal data.
            raise RuntimeError(f'Superset API {method} {path}: HTTP {r.status_code}')
        return r.json()

    def all(self, resource):
        rows = []
        page = 0
        while True:
            data = self.call('GET', f'/api/v1/security/{resource}/', params={
                'q': json.dumps({'page': page, 'page_size': 100, 'order_column': 'id', 'order_direction': 'asc'})})
            part = data['result']
            rows.extend(part)
            if len(rows) >= data['count']:
                return rows
            if not part:
                raise RuntimeError('Incomplete paginated response; sync aborted')
            page += 1


def business_users(mobiles=None):
    if mobiles == []:
        return []
    sql = '''SELECT au.id, au.mobile, au.user_name, au.role_id AS source_role_id, ar.role_name AS source_role_name, parent.name AS department, dt.email
    FROM book.admin_user au
    LEFT JOIN book.admin_role ar ON ar.id=au.role_id
    LEFT JOIN (
        SELECT TRIM(job_number) AS job_number, MAX(NULLIF(TRIM(email), '')) AS email
        FROM bi.dim_org_auth_dingtalk_user_info_df
        WHERE NULLIF(TRIM(job_number), '') IS NOT NULL
        GROUP BY TRIM(job_number)
        HAVING COUNT(DISTINCT NULLIF(TRIM(email), '')) = 1
    ) dt ON dt.job_number=TRIM(au.employee_id)
    LEFT JOIN book.admin_organ ao ON ao.id=au.admin_organ_id AND ao.del_flag=0
    LEFT JOIN book.admin_organ parent ON parent.id = CASE
        WHEN LENGTH(ao.parent_ids)-LENGTH(REPLACE(ao.parent_ids, ',', ''))+1 >= 4
        THEN CASE WHEN split_part(ao.parent_ids, ',', 4) ~ '^[0-9]+$'
             THEN split_part(ao.parent_ids, ',', 4)::BIGINT ELSE au.admin_organ_id END
        ELSE au.admin_organ_id END AND parent.del_flag=0
    WHERE au.del_flag=0 AND au.status=1 AND au.mobile IS NOT NULL AND au.mobile <> '' {}'''
    conn = psycopg2.connect(host=os.environ['HOLO_HOST'], port=int(os.getenv('HOLO_PORT', '80')),
        user=os.environ['HOLO_USER'], password=os.environ['HOLO_PASSWORD'],
        dbname=os.getenv('HOLO_DATABASE', 'db'), connect_timeout=15,
        cursor_factory=psycopg2.extras.RealDictCursor,
        options='-c default_transaction_read_only=on -c statement_timeout=60000')
    conn.set_session(readonly=True)
    try:
        rows = []
        with conn.cursor() as cur:
            if mobiles is not None:
                cur.execute(sql.format('AND au.mobile IN (' + ','.join(['%s'] * len(mobiles)) + ')'), mobiles)
                rows.extend(cur.fetchall())
            else:
                # Read a single statement snapshot; do not recompute DingTalk aggregation per page.
                cur.execute(sql.format('ORDER BY au.id'))
                rows.extend(cur.fetchall())
        return rows
    finally:
        conn.close()


lock = threading.Lock()


def sync(payload):
    dry_run = boolean(payload.get('dry_run', True))
    prefix = os.getenv('GROUP_PREFIX', 'box_')
    if not prefix.strip():
        raise ValueError('GROUP_PREFIX must not be empty')
    mobile = str(payload.get('mobile', '')).strip()
    if not lock.acquire(blocking=False):
        raise RuntimeError('Another sync is running')
    try:
        started = time.monotonic()
        # Source scan remains read-only; unchanged employees cause no Superset requests.
        records = business_users([mobile] if mobile else None)
        source_seconds = round(time.monotonic() - started, 3)
        logging.info('Source read completed: rows=%s elapsed=%.3fs', len(records), source_seconds)
        source_count = len(records)
        by_mobile = {}
        for row in records:
            by_mobile.setdefault(str(row['mobile']).strip(), []).append(row)
        baseline = sync_runtime.fingerprints()
        scope = os.environ['SUPERSET_URL'].rstrip('/') if 'SUPERSET_URL' in os.environ else 'default'
        pending = {}
        skipped_unchanged = 0
        for phone, matches in list(by_mobile.items()):
            if len(matches) != 1:
                continue
            row = matches[0]
            key = scope + ':' + str(row['id'])
            digest = hashlib.sha256(json.dumps({
                'version': 4, 'mobile': phone, 'name': row.get('user_name'),
                'department': row.get('department'), 'email': row.get('email'),
                'group_prefix': prefix, 'source_role_id': row.get('source_role_id'),
                'source_role_name': row.get('source_role_name'), 'role_prefix': os.getenv('ROLE_PREFIX', 'box_role_'),
            }, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            if not boolean(payload.get('force', False)) and baseline.get(key) == digest:
                del by_mobile[phone]
                skipped_unchanged += 1
            else:
                pending[phone] = (key, digest)
        if not by_mobile:
            return {'dry_run': dry_run, 'source_count': source_count,
                    'source_seconds': source_seconds, 'skipped_unchanged': skipped_unchanged, 'total': 0, 'results': []}
        api = Client()
        users = api.all('users')
        existing = {u['username']: u for u in users}
        email_owners = {str(u['email']).strip().lower(): u['id'] for u in users if u.get('email')}
        users = [existing.get(phone, {'id': None, 'username': phone}) for phone in sorted(by_mobile)]
        groups = api.all('groups')
        by_name = {}
        for g in groups:
            if g['name'] in by_name:
                raise RuntimeError('Duplicate group names; sync aborted')
            by_name[g['name']] = g['id']
        managed = {gid for name, gid in by_name.items() if name.startswith(prefix)}
        role_prefix = os.getenv('ROLE_PREFIX', 'box_role_')
        if not role_prefix.strip():
            raise ValueError('ROLE_PREFIX must not be empty')
        roles = api.all('roles')
        role_map = {r['name']: r['id'] for r in roles}
        managed_roles = {r['id'] for r in roles if r['name'].startswith(role_prefix)}
        base_role_name = os.getenv('GROUP_BASE_ROLE', 'BI_BASE_VIEWER').strip()
        base_role_id = role_map.get(base_role_name)
        if base_role_name and base_role_id is None:
            raise ValueError('Configured GROUP_BASE_ROLE does not exist')
        if not dry_run and base_role_id is not None:
            for group in groups:
                current_group_roles = {r['id'] for r in group.get('roles', [])}
                if group['name'].startswith(prefix) and base_role_id not in current_group_roles:
                    api.call('PUT', f"/api/v1/security/groups/{group['id']}",
                             json={'roles': sorted(current_group_roles | {base_role_id})})
        results = []
        for user in users:
            try:
                matches = by_mobile.get(user['username'], [])
                if len(matches) != 1 or not matches[0].get('department'):
                    results.append({'user_id': user['id'], 'action': 'skipped',
                        'reason': 'Business match missing, ambiguous, or department missing'})
                    continue
                name = prefix + matches[0]['department'].strip()
                if len(name) > 100:
                    results.append({'user_id': user['id'], 'action': 'skipped', 'reason': 'Group name exceeds 100 characters'})
                    continue
                # Create only after a unique valid book employee and department are confirmed.
                person = matches[0]
                role_name = role_prefix + str(person.get('source_role_name') or '').strip() if person.get('source_role_name') else None
                target_role = role_map.get(role_name)
                if role_name and len(role_name) > 64:
                    raise ValueError('Role name exceeds 64 characters')
                if role_name and target_role is None and not dry_run:
                    role_response = api.call('POST', '/api/v1/security/roles/', json={'name': role_name})
                    target_role = role_response.get('id', role_response.get('result', {}).get('id'))
                    if target_role is None:
                        raise RuntimeError('Role creation returned no ID')
                    role_map[role_name] = target_role
                    managed_roles.add(target_role)
                source_email = str(person.get('email') or '').strip()
                if source_email and ('@' not in source_email or any(c.isspace() for c in source_email)):
                    source_email = ''
                email_conflict = bool(source_email and source_email.lower() in email_owners
                                      and email_owners[source_email.lower()] != user['id'])
                if email_conflict:
                    source_email = ''
                created_account = user['id'] is None
                if created_account:
                    password = os.getenv('SUPERSET_INITIAL_PASSWORD', '12345678')
                    if not password:
                        raise ValueError('SUPERSET_INITIAL_PASSWORD must not be empty')
                    if dry_run:
                        results.append({'user_id': None, 'business_user_id': person['id'],
                            'target_group': name, 'action': 'would_create_account_and_sync_group'})
                        continue
                    # Superset requires nonempty roles or groups during account creation.
                    target = by_name.get(name)
                    if target is None:
                        group = api.call('POST', '/api/v1/security/groups/', json={
                            'name': name, 'description': 'Business department group managed by sync service',
                            'roles': [base_role_id] if base_role_id is not None else [], 'users': []})
                        target = group.get('id', group.get('result', {}).get('id'))
                        if target is None:
                            raise RuntimeError('Group creation returned no ID')
                        by_name[name] = target
                        managed.add(target)
                    # No automatic roles. Access is inherited from manually configured group roles.
                    created = api.call('POST', '/api/v1/security/users/', json={
                        'username': user['username'], 'first_name': person.get('user_name') or user['username'],
                        'last_name': '', 'email': source_email or user['username'] + '@' + os.getenv('SUPERSET_EMAIL_DOMAIN', 'genyuanxue.local'),
                        'password': password, 'active': True, 'roles': [target_role] if target_role else [], 'groups': [target]})
                    user['id'] = created.get('id', created.get('result', {}).get('id'))
                    if user['id'] is None:
                        raise RuntimeError('Account creation returned no ID')
                if not dry_run and created_account:
                    email_owners[(source_email or user['username'] + '@' + os.getenv('SUPERSET_EMAIL_DOMAIN', 'genyuanxue.local')).lower()] = user['id']
                # Read current membership immediately before planning/writing.
                detail = api.call('GET', f"/api/v1/security/users/{user['id']}")['result']
                current_roles = {r['id'] for r in detail.get('roles', [])}
                desired_roles = (current_roles - managed_roles) | ({target_role} if target_role else set()) if role_name else current_roles
                role_changed = bool(role_name and (target_role is None or current_roles != desired_roles))
                if role_changed and not dry_run:
                    api.call('PUT', f"/api/v1/security/users/{user['id']}", json={'roles': sorted(desired_roles)})
                    checked = api.call('GET', f"/api/v1/security/users/{user['id']}")['result']
                    if {r['id'] for r in checked.get('roles', [])} != desired_roles:
                        raise RuntimeError('Role verification failed')
                before_email = detail.get('email')
                email_changed = bool(source_email and source_email != before_email)
                if email_changed and not dry_run:
                    api.call('PUT', f"/api/v1/security/users/{user['id']}", json={'email': source_email})
                    if api.call('GET', f"/api/v1/security/users/{user['id']}")['result'].get('email') != source_email:
                        raise RuntimeError('Email verification failed')
                    if before_email:
                        email_owners.pop(before_email.lower(), None)
                    email_owners[source_email.lower()] = user['id']
                current = {g['id'] for g in detail.get('groups', [])}
                target = by_name.get(name)
                desired = (current - managed) | ({target} if target is not None else set())
                changed = target is None or current != desired
                if changed and not dry_run:
                    if target is None:
                        created = api.call('POST', '/api/v1/security/groups/', json={
                            'name': name, 'description': 'Business department group managed by sync service', 'roles': [base_role_id] if base_role_id is not None else [], 'users': []})
                        target = created.get('id', created.get('result', {}).get('id'))
                        if target is None:
                            raise RuntimeError('Group creation returned no ID')
                        by_name[name] = target
                        managed.add(target)
                    desired = (current - managed) | {target}
                    # Only write groups: preserve active status, password and direct roles.
                    api.call('PUT', f"/api/v1/security/users/{user['id']}", json={'groups': sorted(desired)})
                    verified = api.call('GET', f"/api/v1/security/users/{user['id']}")['result']
                    if {g['id'] for g in verified.get('groups', [])} != desired:
                        raise RuntimeError('Membership verification failed')
                results.append({'user_id': user['id'], 'target_group': name,
                    'action': 'created_account_and_synced_group' if created_account else (('would_update' if dry_run else 'updated') if (changed or email_changed or role_changed) else 'unchanged'),
                    'role_name': role_name, 'role_changed': role_changed, 'before_role_ids': sorted(current_roles), 'after_role_ids': sorted(desired_roles),
                    'email_conflict': email_conflict, 'email_changed': email_changed, 'before_email': before_email, 'after_email': source_email if email_changed else before_email,
                    'before_group_ids': sorted(current), 'after_group_ids': sorted(desired),
                    'removed_managed_group_ids': sorted((current & managed) - ({target} if target else set()))})
                if os.getenv('SYNC_CURRENT_RUN'):
                    sync_runtime.event(os.environ['SYNC_CURRENT_RUN'], 'account_completed', results[-1])
                if not dry_run and not email_conflict:
                    sync_runtime.save_fingerprint(*pending[user['username']])
            except Exception as exc:
                failure = {'user_id': user['id'], 'business_user_id': by_mobile[user['username']][0]['id'],
                           'action': 'failed', 'error_type': type(exc).__name__}
                results.append(failure)
                if os.getenv('SYNC_CURRENT_RUN'):
                    sync_runtime.event(os.environ['SYNC_CURRENT_RUN'], 'account_failed', failure)
        return {'dry_run': dry_run, 'source_count': source_count, 'source_seconds': source_seconds, 'elapsed_seconds': round(time.monotonic()-started,3), 'failed': sum(x['action']=='failed' for x in results), 'blocked': sum(x['action']=='skipped' for x in results), 'skipped_unchanged': skipped_unchanged, 'total': len(results), 'results': results}
    finally:
        lock.release()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def respond(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.respond(200 if self.path == '/health' else 404, {'ok': self.path == '/health'})

    def do_POST(self):
        key = os.getenv('SYNC_API_KEY', '')
        if not key or not hmac.compare_digest(self.headers.get('X-API-Key', ''), key):
            self.respond(401, {'error': 'Unauthorized'})
            return
        if self.path not in ('/sync/superset/group', '/sync/superset/group/reconcile'):
            self.respond(404, {'error': 'Not found'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if length < 0 or length > 16384:
                raise ValueError('Invalid payload length')
            payload = json.loads(self.rfile.read(length) or b'{}')
            if not isinstance(payload, dict):
                raise ValueError('Expected JSON object')
            if self.path == '/sync/superset/group' and not payload.get('mobile'):
                raise ValueError('mobile is required')
            self.respond(200, sync_runtime.execute(sync, payload))
        except ValueError:
            self.respond(400, {'error': 'Invalid request payload'})
        except Exception:
            logging.error('Sync request failed; inspect connectivity/configuration and retry')
            self.respond(500, {'error': 'Sync failed; changes may be partial, reconcile can be retried'})


def monitor(stop):
    interval = max(30, int(os.getenv('MONITOR_INTERVAL_SECONDS', '300')))
    while not stop.wait(interval):
        try:
            result = sync_runtime.execute(sync, {'dry_run': boolean(os.getenv('MONITOR_DRY_RUN', 'true'))})
            logging.info('Monitor completed: %s accounts', result['total'])
        except Exception:
            logging.error('Monitor sync failed; next cycle will retry')


def main():
    load_env()
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument('--force', action='store_true', help='Ignore source fingerprints and reconcile all selected employees')
    parser.add_argument('--status', action='store_true', help='Show last 20 persisted runs')
    parser.add_argument('--reconcile', action='store_true')
    parser.add_argument('--mobile')
    parser.add_argument('--apply', action='store_true', help='Apply instead of preview (CLI only)')
    args = parser.parse_args()
    if args.status:
        print(json.dumps(sync_runtime.status(), ensure_ascii=False, indent=2))
        return
    if args.reconcile or args.mobile:
        print(json.dumps(sync_runtime.execute(sync, {'mobile': args.mobile or '', 'dry_run': not args.apply, 'force': args.force}), ensure_ascii=False, indent=2))
        return
    if args.apply:
        parser.error('--apply requires --reconcile or --mobile')
    if not os.getenv('SYNC_API_KEY'):
        parser.error('SYNC_API_KEY is required for HTTP service')
    stop = threading.Event()
    if boolean(os.getenv('MONITOR_ENABLED', 'false')):
        threading.Thread(target=monitor, args=(stop,), daemon=True).start()
    server = ThreadingHTTPServer((os.getenv('SYNC_HOST', '127.0.0.1'), int(os.getenv('SYNC_PORT', '8089'))), Handler)
    try:
        server.serve_forever()
    finally:
        stop.set()
        server.server_close()


if __name__ == '__main__':
    main()
