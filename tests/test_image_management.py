import base64
import json
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import httpx
from app.main import Settings, create_app, database_connection


PNG = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9WlYb4wAAAAASUVORK5CYII='


class NativeManagementTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.prefix = '/internal/image-admin'
        self.calls = 0
        self.account_token = secrets.token_urlsafe(42)
        self.service_token = secrets.token_urlsafe(42)
        self.headers = {'Authorization': 'Bearer ' + self.service_token}

        async def upstream(request):
            if request.url.path == '/api/accounts':
                return httpx.Response(200, json={'items': [{'email': 'test@example.org', 'access_token': self.account_token,
                                                            'status': '正常', 'type': 'team', 'quota': 12}]})
            if request.url.path == '/api/accounts/refresh':
                self.assertEqual(json.loads(request.content)['access_tokens'], [self.account_token])
                return httpx.Response(200, json={'progress_id': 'abc'})
            if request.url.path == '/api/accounts/refresh/progress/abc':
                return httpx.Response(200, json={'done': True, 'total': 1, 'processed': 1, 'result': {'errors': []}})
            if request.url.path == '/v1/models':
                return httpx.Response(200, json={'data': [{'id': 'gpt-image-2'}]})
            self.assertEqual(request.url.path, '/v1/images/edits')
            self.calls += 1
            return httpx.Response(200, json={'data': [{'b64_json': PNG}]})

        app = create_app(Settings(self.directory, 'https://example.invalid', 'unused-upstream', False,
                                  httpx.MockTransport(upstream), 'operator', 'test-password-123',
                                  image_admin_service_token=self.service_token))
        self.life = app.router.lifespan_context(app)
        await self.life.__aenter__()
        self.addAsyncCleanup(self.life.__aexit__, None, None, None)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver')
        self.addAsyncCleanup(self.client.aclose)

    async def test_key_scope_edit_admission_revoke(self):
        self.assertEqual((await self.client.get(self.prefix + '/keys')).status_code, 401)
        response = await self.client.post(self.prefix + '/keys', headers=self.headers, json={'name': 'integration', 'credit_exempt': True})
        self.assertEqual(response.status_code, 201)
        key, item = response.json()['key'], response.json()['item']
        self.assertEqual(item['credit_exempt'], 1)
        key_header = {'Authorization': 'Bearer ' + key}
        self.assertEqual((await self.client.get(self.prefix + '/keys', headers=key_header)).status_code, 401)
        self.assertEqual((await self.client.get('/v1/models', headers=self.headers)).status_code, 401)
        listing = await self.client.get(self.prefix + '/keys', headers=self.headers)
        self.assertNotIn(key, listing.text)
        url = self.prefix + '/keys/' + item['id']
        self.assertEqual((await self.client.patch(url, headers=self.headers, json={'max_concurrency': 9, 'credit_exempt': False})).status_code, 422)
        patch = await self.client.patch(url, headers=self.headers, json={'max_concurrency': 4, 'credit_exempt': False})
        self.assertEqual(patch.json()['item']['max_concurrency'], 4)
        self.assertFalse(patch.json()['item']['credit_exempt'])
        self.assertEqual((await self.client.delete(url, headers=self.headers)).status_code, 200)
        self.assertEqual((await self.client.get('/v1/models', headers=key_header)).status_code, 401)

    async def test_account_sync_and_refresh(self):
        url = self.prefix + '/accounts'
        result = await self.client.get(url, headers=self.headers)
        self.assertNotIn(self.account_token, result.text)
        item = result.json()['items'][0]
        self.assertIsNone(item['last_refreshed_at'])
        response = await self.client.post(url + '/refresh', headers=self.headers, json={'account_ids': [item['id']]})
        self.assertEqual(response.json()['progress_id'], 'abc')
        await self.client.get(url + '/refresh/abc', headers=self.headers)
        self.assertTrue((await self.client.get(url, headers=self.headers)).json()['items'][0]['last_refreshed_at'])
        overview = await self.client.get(self.prefix + '/overview', headers=self.headers)
        self.assertEqual(overview.json()['available_count'], 1)
        self.assertEqual(overview.json()['sync']['result'], 'unknown')
        (self.directory / 'image-admin-sync.json').write_text(json.dumps({'last_run_at': '2026-12-03T12:30:30+00:00',
            'result': 'failed', 'error': '快照拉取超时', 'timer_active': True}))
        self.assertEqual((await self.client.get(self.prefix + '/overview', headers=self.headers)).json()['sync']['result'], 'failed')

    async def test_generate_replay_media_and_source(self):
        with database_connection(self.directory / 'astrogate.db') as db:
            db.execute('UPDATE users SET credits=1')
        headers = {**self.headers, 'Idempotency-Key': 'replay-one'}
        body = {'prompt': 'Blue sky', 'image_data_urls': ['data:image/png;base64,' + PNG] * 2}
        url = self.prefix + '/generate'
        response = await self.client.post(url, headers=headers, json=body)
        self.assertEqual(response.status_code, 200)
        job_id = response.json()['id']
        replay = await self.client.post(url, headers=headers, json=body)
        self.assertEqual(replay.json()['id'], job_id)
        self.assertEqual(self.calls, 1)
        self.assertEqual(replay.json()['credits'], 0)
        self.assertEqual((await self.client.post(url, headers=headers, json={**body,'prompt':'changed'})).status_code, 409)
        listing = await self.client.get(self.prefix + '/jobs?source=console', headers=self.headers)
        self.assertEqual(listing.json()['total'], 1)
        detail_url = self.prefix + '/jobs/' + job_id
        detail = (await self.client.get(detail_url, headers=self.headers)).json()
        self.assertEqual(detail['stored_reference_indices'], [0,1])
        self.assertEqual(detail['prompt'], body['prompt'])
        self.assertIsNotNone(detail['duration_seconds'])
        for media in ('/result', '/references/1'):
            self.assertEqual((await self.client.get(detail_url + media)).status_code, 401)
            self.assertEqual((await self.client.get(detail_url + media, headers=self.headers)).content, base64.b64decode(PNG))
