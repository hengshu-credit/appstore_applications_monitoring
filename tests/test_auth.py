import concurrent.futures
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from appmon import auth
from appmon.db import connect
from appmon.web import create_app
from test_monitor import OceanBaseTestCase


class CorsTest(unittest.TestCase):
    def test_cross_origin_preflight_and_response(self):
        client = TestClient(create_app({}))
        for origin in ('https://client.example', 'http://localhost:4200', 'null'):
            with self.subTest(origin=origin):
                headers = {'Origin': origin, 'Sec-Fetch-Site': 'cross-site'}
                preflight = client.options('/api/watchlist', headers=headers | {
                    'Access-Control-Request-Method': 'POST',
                    'Access-Control-Request-Headers': 'content-type,x-csrf-token',
                })
                self.assertEqual(preflight.status_code, 200)
                self.assertIn('POST', preflight.headers['access-control-allow-methods'])
                self.assertIn('x-csrf-token', preflight.headers['access-control-allow-headers'])
                response = client.get('/unmapped', headers=headers)
                self.assertEqual(response.status_code, 404)
                for result in (preflight, response):
                    self.assertEqual(result.headers['access-control-allow-origin'], '*')
                    self.assertNotIn('access-control-allow-credentials', result.headers)


class AccountTest(OceanBaseTestCase):
    def client(self):
        return TestClient(create_app(self.cfg))

    def register(self, client, name='external-user'):
        result = client.post('/api/auth/register', json={'username': name, 'password': 'external-password', 'role': 'admin'})
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    def login(self, client, name='external-user', password='external-password'):
        result = client.post('/api/auth/login', json={'username': name, 'password': password})
        self.assertEqual(result.status_code, 200, result.text)
        client.headers['X-CSRF-Token'] = result.json()['csrf_token']
        return result.json()['user']

    def test_initialization_single_admin_persistence_and_no_token_bypass(self):
        client = self.client()
        self.assertTrue(client.get('/api/auth/config').json()['initialization_required'])
        self.assertEqual(client.post('/api/auth/register', json={'username':'early','password':'password-123'}).status_code, 403)
        self.login_admin(client)
        self.assertFalse(client.get('/api/auth/config').json()['initialization_required'])
        self.assertEqual(client.post('/api/auth/initialize', json={'username':'second','password':'password-123'}).status_code, 409)
        restarted = self.client(); restarted.cookies.update(client.cookies)
        self.assertEqual(restarted.get('/api/auth/me').status_code, 200)
        with patch.dict('os.environ', {'APPMON_API_TOKEN':'old-token'}):
            anonymous = self.client()
        self.assertEqual(anonymous.get('/api/apps', headers={'Authorization':'Bearer old-token'}).status_code, 401)
        self.assertEqual(anonymous.get('/api/exports/abc/download').status_code, 401)

    def test_simultaneous_initialization_has_exactly_one_winner(self):
        app = create_app(self.cfg)
        def attempt(index):
            with TestClient(app) as client:
                return client.post('/api/auth/initialize', json={'username':f'admin-{index}', 'password':'password-123'}).status_code
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(attempt, range(2)))
        self.assertEqual(sorted(results), [200, 409])
        self.assertEqual(self.db.execute("SELECT count(*) n FROM auth_users WHERE role='admin'").fetchone()['n'], 1)

    def test_shared_chart_and_target_detail_obey_resource_permissions(self):
        from appmon.intelligence import add_observation_target
        admin = self.login_admin(self.client()); client = self.client()
        self.register(client); self.login(client)
        self.assertEqual(admin.put('/api/auth/admin/roles/user', json={'permissions':['featured:read']}).status_code, 200)
        target = add_observation_target(self.db, {'store':'apple','country':'us','language':'en','kind':'featured'})
        identifier = target['id']
        self.assertEqual(client.get('/api/targets?kind=featured').status_code, 200)
        self.assertEqual(client.get(f'/api/targets/{identifier}').status_code, 200)
        self.assertEqual(client.get('/api/targets?kind=chart').status_code, 403)
        self.assertEqual(client.get('/api/targets').status_code, 403)
        self.assertEqual(admin.put('/api/auth/admin/roles/user', json={'permissions':['globalcharts:read']}).status_code, 200)
        self.assertEqual(client.get('/api/charts/detail?store=apple&country=us').status_code, 200)
        self.assertEqual(client.get(f'/api/targets/{identifier}').status_code, 403)

    def test_registration_csrf_cookie_logout_and_direct_api_permissions(self):
        admin = self.login_admin(self.client()); client = self.client()
        self.register(client); user = self.login(client)
        self.assertEqual(user['role'], 'user')
        self.assertEqual(client.get('/api/apps').status_code, 200)
        self.assertEqual(client.get('/api/auth/admin').status_code, 403)
        self.assertEqual(client.get('/api/exports/abc/download').status_code, 403)
        self.assertEqual(client.post('/api/watchlist', json={}).status_code, 403)
        self.assertEqual(client.put('/api/auth/profile', json={}, headers={'X-CSRF-Token':''}).status_code, 403)
        self.assertEqual(client.post('/api/auth/logout', json={}, headers={'Origin':'https://evil.example'}).status_code, 403)
        self.assertEqual(client.post('/api/auth/logout', json={}).status_code, 200)
        self.assertEqual(client.get('/api/apps').status_code, 401)
        response = admin.post('/api/auth/login', json={'username':'test-admin','password':'test-password-1234'})
        self.assertIn('HttpOnly', response.headers['set-cookie'])
        self.assertIn('SameSite=strict', response.headers['set-cookie'])

    def test_role_grants_live_expiry_override_and_disabled_user(self):
        admin = self.login_admin(self.client()); client = self.client()
        self.register(client); user = self.login(client)
        path = '/api/auth/admin/users/' + str(user['id'])
        self.assertEqual(admin.put('/api/auth/admin/roles/user', json={'permissions':['keywords:read']}).status_code, 200)
        self.assertEqual(client.get('/api/apps').status_code, 403)
        self.assertEqual(client.get('/api/keywords').status_code, 200)
        self.assertEqual(admin.put(path, json={'role':'member','member_until':time.time()+3600}).status_code, 200)
        self.assertEqual(client.get('/api/apps').status_code, 401)
        self.login(client)
        self.assertEqual(client.get('/api/apps').status_code, 200)
        self.db.execute('UPDATE auth_users SET member_until=%s WHERE id=%s', (time.time()-1, user['id']))
        self.assertEqual(client.get('/api/apps').status_code, 403)
        self.assertEqual(admin.put(path, json={'permissions':['apps:write']}).status_code, 200)
        updated = self.login(client)
        self.assertEqual(updated['permissions'], ['apps:read', 'apps:write'])
        self.assertEqual(client.get('/api/keywords').status_code, 403)
        self.assertEqual(admin.put(path, json={'enabled':False}).status_code, 200)
        self.assertEqual(client.get('/api/apps').status_code, 401)
        self.assertEqual(client.post('/api/auth/login', json={'username':'external-user','password':'external-password'}).status_code, 401)

    def test_upgrade_preserves_existing_role_permissions_and_audit_timestamp(self):
        admin = self.login_admin(self.client())
        admin.put('/api/auth/admin/roles/user', json={'permissions': ['events:read']})
        self.db.execute('ALTER TABLE auth_roles DROP COLUMN name')
        self.db.execute('ALTER TABLE auth_audit DROP COLUMN ended_at')
        self.db.execute('TRUNCATE TABLE auth_audit_heads')
        auth.initialize(self.db)
        auth.initialize(self.db)
        result = admin.get('/api/auth/admin').json()
        self.assertEqual(result['roles']['user'], ['events:read'])
        self.assertEqual(result['group_names'], auth.GROUP_NAMES)
        for row in admin.get('/api/auth/admin/audit').json():
            self.assertEqual(row['created_at'], row['ended_at'])

    def test_custom_groups_merge_only_selected_grants_and_refresh_live(self):
        admin = self.login_admin(self.client())
        roles, users = '/api/auth/admin/roles', '/api/auth/admin/users'
        group = admin.post(roles, json={'name': '运营', 'permissions': ['keywords:write']}).json()['role']
        second = admin.post(roles, json={'name': '审核', 'permissions': ['keywords:read', 'events:read']}).json()['role']
        self.assertEqual(admin.post(roles, json={'name': '运营', 'permissions': []}).status_code, 409)
        self.assertEqual(admin.post(roles, json={'name': '超级管理员', 'permissions': []}).status_code, 400)
        credentials = {'username': 'group-user', 'password': 'external-password'}
        for invalid in ([], ['admin'], ['unknown']):
            self.assertEqual(admin.post(users, json=credentials | {'group_ids': invalid}).status_code, 400)
        result = admin.post(users, json=credentials | {'group_ids': [group, second, second]})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertIn('recovery_code', result.json())
        path = users + '/' + str(result.json()['id'])
        client = self.client()
        principal = self.login(client, 'group-user')
        self.assertCountEqual(principal['group_ids'], [group, second])
        self.assertEqual(principal['permissions'], ['events:read', 'keywords:read', 'keywords:write'])
        self.assertEqual(client.get('/api/apps').status_code, 403)
        self.assertEqual(client.get('/api/keywords').status_code, 200)
        self.assertEqual(admin.put(roles + '/' + group, json={'name': '编辑', 'permissions': []}).status_code, 200)
        self.assertEqual(client.get('/api/auth/me').json()['user']['permissions'], ['events:read', 'keywords:read'])
        self.assertEqual(admin.get('/api/auth/admin').json()['group_names'][group], '编辑')
        self.assertEqual(client.put(path, json={'group_ids': ['member']}).status_code, 403)
        self.assertEqual(client.post(users, json=credentials).status_code, 403)
        self.assertEqual(client.post(roles, json={'name': 'test', 'permissions': []}).status_code, 403)
        self.assertEqual(admin.put(path, json={'group_ids': ['member', second], 'member_until': 1}).status_code, 200)
        expired = self.login(client, 'group-user')
        self.assertCountEqual(expired['permissions'], set(auth.DEFAULTS['user']) | {'events:read', 'keywords:read'})
        self.assertEqual(admin.put(path, json={'group_ids': [second]}).status_code, 200)
        self.assertEqual(self.login(client, 'group-user')['permissions'], ['events:read', 'keywords:read'])

    def test_consecutive_audit_intervals_are_per_actor_and_target(self):
        admin = self.login_admin(self.client())
        def record(actor, action, target):
            db = connect(self.cfg, initialize=False)
            try:
                with db:
                    auth.audit(db, actor, action, target)
            finally:
                db.close()
        record(1, 'update_user', 2)
        first = admin.get('/api/auth/admin/audit').json()[0]
        record(2, 'login', 2)
        with concurrent.futures.ThreadPoolExecutor(3) as pool:
            list(pool.map(lambda _: record(1, 'update_user', 2), range(6)))
        rows = admin.get('/api/auth/admin/audit').json()
        merged = [r for r in rows if r['action'] == 'update_user']
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]['created_at'], first['created_at'])
        self.assertGreater(merged[0]['ended_at'], first['ended_at'])
        record(1, 'update_user', 3)
        record(1, 'update_user', 2)
        record(1, 'profile', 2)
        record(1, 'update_user', 2)
        rows = admin.get('/api/auth/admin/audit').json()
        self.assertEqual([r['target_id'] for r in rows if r['action'] == 'update_user'], [2, 2, 3, 2])

    def test_legacy_audit_merges_before_limit_and_keeps_action_target_boundaries(self):
        admin = self.login_admin(self.client())
        # Legacy logins have no ended_at and no head. Another actor does not
        # interrupt this account's sequence, but a different action or target does.
        with self.db:
            self.db.execute('DELETE FROM auth_audit_heads')
            self.db.execute('DELETE FROM auth_audit')
            self.db.executemany('''INSERT INTO auth_audit(actor_id,target_id,action,created_at)
                VALUES(%s,%s,%s,%s)''', [(1, 1, 'login', n) for n in range(1, 251)])
            self.db.execute("INSERT INTO auth_audit(actor_id,target_id,action,created_at) VALUES(2,2,'login',251)")
            self.db.execute("INSERT INTO auth_audit(actor_id,target_id,action,created_at) VALUES(1,1,'login',252)")
            self.db.execute("INSERT INTO auth_audit(actor_id,target_id,action,created_at) VALUES(1,1,'profile',253)")
            self.db.execute("INSERT INTO auth_audit(actor_id,target_id,action,created_at) VALUES(1,1,'login',254)")
            self.db.execute("INSERT INTO auth_audit(actor_id,target_id,action,created_at) VALUES(1,2,'login',255)")
            self.db.execute("INSERT INTO auth_audit(actor_id,target_id,action,created_at) VALUES(NULL,NULL,'maintenance',256)")
            self.db.execute("INSERT INTO auth_audit(actor_id,target_id,action,created_at) VALUES(NULL,NULL,'maintenance',257)")
        rows = admin.get('/api/auth/admin/audit').json()
        self.assertEqual(len(rows), 6)
        self.assertEqual([(r['actor_id'], r['action'], r['created_at'], r['ended_at']) for r in rows],
                         [(None, 'maintenance', 256, 257), (1, 'login', 255, 255),
                          (1, 'login', 254, 254), (1, 'profile', 253, 253),
                          (1, 'login', 1, 252), (2, 'login', 251, 251)])
        self.assertEqual(self.db.execute('SELECT count(*) n FROM auth_audit').fetchone()['n'], 257)

    def test_audit_resumes_legacy_head_without_losing_start_time(self):
        self.login_admin(self.client())
        with self.db:
            self.db.execute('DELETE FROM auth_audit_heads')
            self.db.execute("UPDATE auth_audit SET created_at=10,ended_at=NULL WHERE action='login'")
            before = self.db.execute("SELECT id FROM auth_audit WHERE action='login'").fetchone()['id']
            with patch('appmon.auth.time.time', return_value=20):
                auth.audit(self.db, 1, 'login', 1)
        rows = self.db.execute("SELECT * FROM auth_audit WHERE action='login'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['id'], rows[0]['created_at'], rows[0]['ended_at']), (before, 10, 20))
        self.assertEqual(self.db.execute('SELECT last_id FROM auth_audit_heads WHERE actor_key=1').fetchone()['last_id'], before)

    def test_recovery_finds_username_rotates_code_and_revokes_sessions(self):
        self.login_admin(self.client()); client = self.client()
        created = self.register(client); self.login(client)
        anonymous = self.client()
        payload = {'recovery_code':created['recovery_code'], 'password':'changed-password'}
        response = anonymous.post('/api/auth/recover', json=payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['username'], 'external-user')
        self.assertNotEqual(response.json()['recovery_code'], created['recovery_code'])
        self.assertEqual(client.get('/api/auth/me').status_code, 401)
        self.assertEqual(anonymous.post('/api/auth/recover', json=payload).status_code, 400)
        self.login(client, password='changed-password')
        stored = self.db.execute("SELECT * FROM auth_users WHERE username='external-user'").fetchone()
        self.assertNotIn('changed-password', str(stored))
        self.assertNotIn(created['recovery_code'], str(stored))

    def test_profile_change_and_admin_reset_protect_superadmin(self):
        admin = self.login_admin(self.client()); client = self.client()
        self.register(client); user = self.login(client)
        self.assertEqual(client.put('/api/auth/profile', json={'current_password':'wrong','username':'changed'}).status_code, 400)
        self.assertEqual(client.put('/api/auth/profile', json={'current_password':'external-password','username':'changed','password':'new-password-123'}).status_code, 200)
        self.assertEqual(client.get('/api/auth/me').status_code, 401)
        self.login(client, 'changed', 'new-password-123')
        result = admin.put(f"/api/auth/admin/users/{user['id']}", json={'password':'admin-reset-password'})
        self.assertIn('recovery_code', result.json())
        self.assertEqual(client.get('/api/auth/me').status_code, 401)
        self.login(client, 'changed', 'admin-reset-password')
        identifier = admin.get('/api/auth/me').json()['user']['id']
        self.assertEqual(admin.put(f'/api/auth/admin/users/{identifier}', json={'enabled':False}).status_code, 403)
        self.assertTrue(admin.get('/api/auth/admin/audit').json())

    def test_registration_switch_and_invalid_grants(self):
        admin = self.login_admin(self.client())
        self.assertEqual(admin.put('/api/auth/admin/settings', json={'registration_enabled':False}).status_code, 200)
        self.assertEqual(self.client().post('/api/auth/register', json={'username':'blocked','password':'password-123'}).status_code, 403)
        self.assertEqual(admin.put('/api/auth/admin/roles/user', json={'permissions':['admin']}).status_code, 400)
        self.assertEqual(admin.put('/api/auth/admin/roles/admin', json={'permissions':[]}).status_code, 400)

    def test_delegated_account_management_cannot_cross_admin_or_grant_boundary(self):
        admin = self.login_admin(self.client()); manager = self.client(); other = self.client()
        self.register(manager, 'manager'); principal = self.login(manager, 'manager')
        self.register(other, 'other-user'); target = self.login(other, 'other-user')
        path = f"/api/auth/admin/users/{target['id']}"
        self.assertEqual(manager.put(path, json={'username':'edited-user'}).status_code, 403)
        base = auth.DEFAULTS['user']
        admin.put(f"/api/auth/admin/users/{principal['id']}", json={'permissions':base+['administration:read']})
        self.login(manager, 'manager')
        rows = manager.get('/api/auth/admin').json()['users']
        self.assertTrue(all(u['role'] != 'admin' for u in rows))
        self.assertEqual(manager.put(path, json={'username':'edited-user'}).status_code, 403)
        admin.put(f"/api/auth/admin/users/{principal['id']}", json={'permissions':base+['administration:write']})
        self.login(manager, 'manager')
        self.assertEqual(manager.put(path, json={'username':'edited-user'}).status_code, 200)
        admin_id = admin.get('/api/auth/me').json()['user']['id']
        self.assertEqual(manager.put(f'/api/auth/admin/users/{admin_id}', json={'password':'malicious-reset'}).status_code, 403)
        for payload in ({'permissions':['exports:write']}, {'permissions':['administration:write']}, {'role':'admin'}, {'role':'member'}):
            self.assertIn(manager.put(path,json=payload).status_code, (400,403))
        self.assertEqual(manager.put(f"/api/auth/admin/users/{principal['id']}", json={'permissions':list(auth.PERMISSIONS)}).status_code,403)
        self.assertEqual(manager.put('/api/auth/admin/roles/user', json={'permissions':[]}).status_code,403)
        self.assertEqual(manager.get('/api/auth/admin/audit').status_code,403)
        unchanged = self.db.execute('SELECT * FROM auth_users WHERE id=%s',(target['id'],)).fetchone()
        self.assertEqual(unchanged['role'],'user')
        self.assertEqual(manager.put(path,json={'permissions':['apps:read']}).status_code,200)

    def test_own_editor_superadmin_update_and_recovery_rotation(self):
        admin = self.login_admin(self.client())
        identifier = admin.get('/api/auth/me').json()['user']['id']
        self.assertEqual(admin.post('/api/auth/recovery-code',json={'current_password':'wrong'}).status_code,400)
        result = admin.post('/api/auth/recovery-code',json={'current_password':'test-password-1234'})
        self.assertEqual(result.status_code,200)
        code = result.json()['recovery_code']
        rotated = admin.post('/api/auth/recovery-code',json={'current_password':'test-password-1234'}).json()['recovery_code']
        self.assertNotEqual(code,rotated)
        self.assertEqual(self.client().post('/api/auth/recover',json={'recovery_code':code,'password':'new-password-123'}).status_code,400)
        self.assertEqual(admin.put(f'/api/auth/admin/users/{identifier}',json={'current_password':'test-password-1234','username':'new-admin','password':'new-password-123'}).status_code,200)
        self.assertEqual(admin.get('/api/auth/me').status_code,401)
        self.login(admin,'new-admin','new-password-123')
        user = self.client(); self.register(user); info = self.login(user)
        self.assertEqual(user.get('/api/auth/admin').status_code,403)
        self.assertEqual([u['id'] for u in user.get('/api/auth/admin?own=true').json()['users']],[info['id']])

    def test_operator_recovery_without_credentials_revokes_old_secrets(self):
        import io
        from appmon.account_recovery import run
        admin = self.login_admin(self.client())
        previous = admin.post('/api/auth/recovery-code',json={'current_password':'test-password-1234'}).json()['recovery_code']
        with patch('appmon.account_recovery.sys.stdin.isatty',return_value=False):
            with self.assertRaisesRegex(ValueError,'交互式终端'):run(self.db)
        output = io.StringIO()
        with patch('appmon.account_recovery.sys.stdin.isatty',return_value=True), patch('appmon.account_recovery.sys.stdout',output), patch.object(output,'isatty',return_value=True), patch('builtins.input',side_effect=['RESET','recovered-admin']), patch('appmon.account_recovery.getpass.getpass',side_effect=['new-secret-password','new-secret-password']):
            run(self.db)
        self.assertNotIn('new-secret-password',output.getvalue())
        self.assertEqual(admin.get('/api/auth/me').status_code,401)
        self.assertEqual(self.client().post('/api/auth/recover',json={'recovery_code':previous,'password':'new-password-123'}).status_code,400)
        self.login(admin,'recovered-admin','new-secret-password')
        self.assertEqual(self.db.execute("SELECT count(*) n FROM auth_audit WHERE action='operator_recover_admin'").fetchone()['n'],1)

    def test_throttle_is_shared_between_instances_and_expired_sessions_fail(self):
        self.login_admin(self.client())
        clients = [self.client(), self.client()]
        for index in range(12):
            self.assertEqual(clients[index % 2].post('/api/auth/login', json={'username':'missing-user','password':'bad'}).status_code, 401)
        self.assertEqual(clients[0].post('/api/auth/login', json={'username':'missing-user','password':'bad'}).status_code, 429)
        admin = self.login_admin(self.client())
        self.db.execute('UPDATE auth_sessions SET expires_at=0')
        self.assertEqual(admin.get('/api/auth/me').status_code, 401)

    def test_all_existing_business_routes_have_explicit_permission_mapping(self):
        app = create_app(self.cfg)
        # FastAPI exposes flattened routing through OpenAPI in this version.
        paths = app.openapi()['paths']
        for path, methods in paths.items():
            if not path.startswith('/api/') or path.startswith('/api/auth/') or path == '/api/openapi.json':
                continue
            for method in methods:
                self.assertNotEqual(auth.requirements(path, method.upper()), ['admin'], (path, method))
