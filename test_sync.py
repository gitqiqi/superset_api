import copy
import os
import tempfile
import unittest
from unittest.mock import patch
import superset_group_sync_service as app


class FakeClient:
    def __init__(self):
        self.users = [{'id': 1, 'username': '13800000000'}]
        self.groups = [{'id': 10, 'name': 'box_旧部门'}, {'id': 11, 'name': '手动组'}, {'id': 12, 'name': 'box_财务'}]
        self.membership = [10, 11]
        self.writes = []
        self.roles = [9]
        self.email = "old@example.com"

    def all(self, resource):
        if resource == 'roles':
            return [{'id': 9, 'name': '手动角色'}, {'id': 30, 'name': 'box_role_财务'}]
        return copy.deepcopy(getattr(self, resource))

    def call(self, method, path, **kwargs):
        if method == 'GET':
            return {'result': {'groups': [{'id': x} for x in self.membership], 'roles': [{'id': r} for r in self.roles], 'email': self.email}}
        self.writes.append((method, path, kwargs['json']))
        if method == 'PUT' and '/groups/' in path:
            gid = int(path.rstrip('/').split('/')[-1])
            next(g for g in self.groups if g['id'] == gid)['roles'] = [{'id': r} for r in kwargs['json']['roles']]
            return {}
        if method == 'PUT':
            if set(kwargs['json']) == {'roles'}:
                self.roles = kwargs['json']['roles']
                return {}
            if set(kwargs['json']) == {'email'}:
                self.email = kwargs['json']['email']
                return {}
            assert set(kwargs['json']) == {'groups'}
            self.membership = kwargs['json']['groups']
            return {}
        if path == '/api/v1/security/users/':
            self.membership = []
            return {'id': 2}
        gid = 20
        self.groups.append({'id': gid, 'name': kwargs['json']['name']})
        return {'id': gid}


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_env = patch.dict(os.environ, {'SYNC_STATE_DIR': self.tmp.name})
        self.state_env.start()
        self.addCleanup(self.state_env.stop)
        self.api = FakeClient()
        self.rows = [{'id': 101, 'mobile': '13800000000', 'department': '财务', 'source_password': 'source-test-password!'}]
        self.client_patch = patch.object(app, 'Client', return_value=self.api)
        self.db_patch = patch.object(app, 'business_users', side_effect=lambda _: self.rows)
        self.client_patch.start()
        self.db_patch.start()
        self.addCleanup(self.client_patch.stop)
        self.addCleanup(self.db_patch.stop)
        self.env = patch.dict(os.environ, {'GROUP_PREFIX': 'box_', 'SOURCE_PASSWORD_FORMAT': 'plaintext', 'GROUP_BASE_ROLE': ''})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_base_role_is_added_to_department_groups_only(self):
        original_all = self.api.all
        self.api.groups[0]['roles'] = [{'id': 77}]
        with patch.dict(os.environ, {'GROUP_BASE_ROLE': 'BI_BASE_VIEWER'}):
            with patch.object(self.api, 'all', side_effect=lambda resource: original_all(resource) + ([{'id': 7, 'name': 'BI_BASE_VIEWER'}] if resource == 'roles' else [])):
                app.sync({'dry_run': False})
        self.assertEqual({r['id'] for r in self.api.groups[0]['roles']}, {7, 77})
        self.assertNotIn('roles', self.api.groups[1])
        self.assertEqual(self.api.groups[2]['roles'], [{'id': 7}])

    def test_preview_never_writes(self):
        result = app.sync({})
        self.assertEqual(result['results'][0]['action'], 'would_update')
        self.assertEqual(self.api.writes, [])

    def test_department_transfer_preserves_manual_groups_and_is_idempotent(self):
        app.sync({'dry_run': False})
        self.assertEqual(self.api.membership, [11, 12])
        result = app.sync({'dry_run': False})
        self.assertEqual(result['skipped_unchanged'], 1)
        self.assertEqual(len(self.api.writes), 1)

    def test_missing_business_user_does_not_change_existing_account(self):
        self.rows = []
        self.assertEqual(app.sync({'dry_run': False})['results'], [])
        self.assertEqual(self.api.writes, [])

    def test_duplicate_business_mobile_is_skipped(self):
        self.rows = self.rows * 2
        result = app.sync({'dry_run': False})
        self.assertEqual(result['results'][0]['action'], 'skipped')
        self.assertEqual(self.api.writes, [])

    def test_missing_superset_account_preview(self):
        self.api.users = []
        result = app.sync({})
        self.assertEqual(result['results'][0]['action'], 'would_create_account_and_sync_group')
        self.assertEqual(self.api.writes, [])

    def test_conflicting_email_does_not_block_new_account(self):
        self.api.users = [{'id': 99, 'username': 'other', 'email': 'shared@example.com'}]
        self.rows[0]['email'] = 'shared@example.com'
        result = app.sync({'dry_run': False})
        creation = next(w[2] for w in self.api.writes if w[1] == '/api/v1/security/users/')
        self.assertEqual(creation['email'], '13800000000@genyuanxue.local')
        self.assertTrue(result['results'][0]['email_conflict'])
        self.assertEqual(result['failed'], 0)

    def test_conflicting_email_preserves_existing_email(self):
        self.api.users.append({'id': 99, 'username': 'other', 'email': 'shared@example.com'})
        self.rows[0]['email'] = 'shared@example.com'
        result = app.sync({'dry_run': False})
        self.assertEqual(self.api.email, 'old@example.com')
        self.assertTrue(result['results'][0]['email_conflict'])
        self.assertEqual(result['failed'], 0)

    def test_creation_uses_default_not_source_hash(self):
        self.api.users = []
        self.rows[0]['source_password'] = 'a' * 32
        with patch.dict(os.environ):
            os.environ.pop('SUPERSET_INITIAL_PASSWORD', None)
            app.sync({'dry_run': False})
        self.assertEqual(self.api.writes[0][2]['password'], '12345678')

    def test_create_missing_account_without_roles(self):
        self.api.users = []
        with patch.dict(os.environ, {'SUPERSET_INITIAL_PASSWORD': 'test-only-password'}):
            result = app.sync({'dry_run': False})
        creation = self.api.writes[0]
        self.assertEqual(creation[1], '/api/v1/security/users/')
        self.assertEqual(creation[2]['roles'], [])
        self.assertEqual(creation[2]['groups'], [12])
        self.assertEqual(creation[2]['password'], 'test-only-password')
        self.assertEqual(creation[2]['username'], '13800000000')
        self.assertEqual(result['results'][0]['action'], 'created_account_and_synced_group')
        self.assertNotIn('test-only-password', str(result))

    def test_create_group_without_roles(self):
        self.rows[0]['department'] = '新部门'
        app.sync({'dry_run': False})
        self.assertEqual(self.api.writes[0][2]['roles'], [])
        self.assertEqual(self.api.membership, [11, 20])

    def test_email_update_and_repeat(self):
        self.rows[0]['email'] = 'work@example.com'
        app.sync({'dry_run': False})
        self.assertEqual(self.api.email, 'work@example.com')
        self.assertEqual(app.sync({'dry_run': False})['skipped_unchanged'], 1)

    def test_email_preview_and_blank_preserve(self):
        self.rows[0]['email'] = 'new@example.com'
        result = app.sync({})
        self.assertTrue(result['results'][0]['email_changed'])
        self.assertEqual(self.api.email, 'old@example.com')
        self.rows[0]['email'] = ''
        app.sync({'dry_run': False})
        self.assertEqual(self.api.email, 'old@example.com')

    def test_incremental_skips_api_and_email_change_rechecks(self):
        app.sync({'dry_run': False})
        with patch.object(app, 'Client', side_effect=AssertionError('API should not be called')):
            self.assertEqual(app.sync({'dry_run': False})['skipped_unchanged'], 1)
        self.rows[0]['email'] = 'changed@example.com'
        app.sync({'dry_run': False})
        self.assertEqual(self.api.email, 'changed@example.com')

    def test_force_bypasses_baseline(self):
        app.sync({'dry_run': False})
        self.assertEqual(app.sync({'dry_run': True, 'force': True})['total'], 1)

    def test_preview_does_not_advance_baseline(self):
        app.sync({})
        self.assertEqual(app.sync({})['total'], 1)

    def test_failed_account_does_not_stop_next_employee(self):
        self.rows.append({'id': 102, 'mobile': '13900000000', 'department': '财务', 'email': ''})
        self.api.users.append({'id': 2, 'username': '13900000000'})
        original = self.api.call
        def call(method, path, **kwargs):
            if path.endswith('/users/1'):
                raise RuntimeError('unavailable')
            return original(method, path, **kwargs)
        with patch.object(self.api, 'call', side_effect=call):
            result = app.sync({'dry_run': False})
        self.assertEqual(result['failed'], 1)
        self.assertTrue(any(x['action'] == 'updated' for x in result['results']))
        self.assertEqual(len(app.sync_runtime.fingerprints()), 1)

    def test_source_role_assigned_preserving_manual_role(self):
        self.rows[0]['source_role_id'] = 3
        self.rows[0]['source_role_name'] = '财务'
        result = app.sync({'dry_run': False})
        self.assertEqual(self.api.roles, [9, 30])
        self.assertTrue(result['results'][0]['role_changed'])
        self.assertEqual(app.sync({'dry_run': False})['skipped_unchanged'], 1)

    def test_empty_prefix_rejected(self):
        with patch.dict(os.environ, {'GROUP_PREFIX': ''}):
            with self.assertRaises(ValueError):
                app.sync({'dry_run': False})


if __name__ == '__main__':
    unittest.main()
