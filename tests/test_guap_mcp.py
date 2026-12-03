import asyncio
import datetime as dt
from http.cookiejar import CookieJar
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

try:
    from mcp import ClientSession
except ModuleNotFoundError as exc:
    if exc.name != 'mcp':
        raise
    raise unittest.SkipTest('optional Alice MCP dependencies not installed') from None

import httpx
from mcp.client.streamable_http import streamable_http_client
from starlette.testclient import TestClient

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'guap-pro' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import guap_mcp
from session_client import WireResponse

TOKEN = 'A' * 43
HEADERS = {'Accept': 'application/json, text/event-stream'}
INIT = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
    'protocolVersion': '2025-11-25', 'capabilities': {}, 'clientInfo': {'name': 'test', 'version': '1'}}}
TOOLS = {'guap_list_tasks', 'guap_get_task', 'guap_schedule'}


def browser_client(app):
    return TestClient(app, base_url='http://127.0.0.1')


def call(name, arguments):
    return {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': name, 'arguments': arguments}}


class TransportTests(unittest.TestCase):
    def test_real_sdk_client_discovers_and_calls_demo_over_http(self):
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            port = reserve.getsockname()[1]
        process = subprocess.Popen([sys.executable, str(SCRIPTS / 'guap_mcp.py'), '--port', str(port)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            url = f'http://127.0.0.1:{port}/mcp'
            until = time.monotonic() + 8
            while True:
                try:
                    with socket.create_connection(('127.0.0.1', port), timeout=.2):
                        break
                except OSError:
                    if process.poll() is not None or time.monotonic() > until:
                        self.fail('server failed to boot')
                    time.sleep(.05)

            async def visit():
                async with httpx.AsyncClient(timeout=5) as http, streamable_http_client(url, http_client=http) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        self.assertEqual((await session.initialize()).serverInfo.name, 'GUAP PRO')
                        tools = (await session.list_tools()).tools
                        self.assertEqual({tool.name for tool in tools}, TOOLS)
                        self.assertTrue(all(tool.annotations.readOnlyHint for tool in tools))
                        data = await session.call_tool('guap_list_tasks', {})
                        self.assertFalse(data.isError)
                        self.assertEqual(data.structuredContent['source'], 'demo')
                        task = await session.call_tool('guap_get_task', {'task_id': data.structuredContent['tasks'][0]['id']})
                        self.assertFalse(task.isError)
                        self.assertEqual(task.structuredContent['task']['id'], data.structuredContent['tasks'][0]['id'])
                        lessons = await session.call_tool('guap_schedule', {'date': '2026-12-03'})
                        self.assertEqual(lessons.structuredContent['date'], '2026-12-03')
                        self.assertTrue(lessons.structuredContent['lessons'])
            asyncio.run(visit())
        finally:
            process.terminate()
            process.communicate(timeout=10)

    def test_http_rejects_bad_host_origin_big_body_and_query(self):
        with browser_client(guap_mcp.create_app()) as client:
            for headers in [{'host': 'evil.test'}, {'origin': 'https://evil.test'}, {'origin': 'null'}]:
                with self.subTest(headers=headers):
                    self.assertEqual(client.post('/mcp', json=INIT, headers=HEADERS | headers).status_code, 403)
            self.assertEqual(client.post('/mcp?token=forbidden', json=INIT, headers=HEADERS).status_code, 404)
            with client.stream('POST', '/mcp', content=iter([b' ' * 9000] * 2),
                               headers=HEADERS | {'content-type': 'application/json'}) as response:
                self.assertEqual(response.status_code, 413)

    def test_only_bearer_auth_for_live_including_discovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            with browser_client(guap_mcp.create_app(session_dir=Path(tmp).resolve(), token=TOKEN)) as client:
                for headers in [{}, {'Authorization': 'Bearer wrong'}, {'Authorization': TOKEN}]:
                    self.assertEqual(client.post('/mcp', json=INIT, headers=HEADERS | headers).status_code, 401)
                duplicates = list(HEADERS.items()) + [('Authorization', f'Bearer {TOKEN}')] * 2
                self.assertEqual(client.post('/mcp', json=INIT, headers=duplicates).status_code, 401)
                good = HEADERS | {'Authorization': f'Bearer {TOKEN}'}
                response = client.post('/mcp', json=INIT, headers=good)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers['cache-control'], 'no-store')
                response = client.post('/mcp', json=call('guap_list_tasks', {}), headers=good)
                self.assertTrue(response.json()['result']['isError'])
                self.assertIn('access_not_granted', response.text)

    def test_public_dns_host_is_case_insensitive_but_not_a_wildcard(self):
        with browser_client(guap_mcp.create_app(public_host='Mcp.Example.test')) as client:
            for host in ('mcp.example.test', 'MCP.Example.TEST:443'):
                self.assertEqual(client.post('/mcp', json=INIT, headers=HEADERS | {'Host': host}).status_code, 200)
            for host in ('mcp.example.test.evil.test', 'mcp.example.test:8080'):
                self.assertEqual(client.post('/mcp', json=INIT, headers=HEADERS | {'Host': host}).status_code, 403)

    def test_demo_cannot_run_writes_or_invalid_inputs(self):
        with browser_client(guap_mcp.create_app()) as client:
            for tool, args in [('guap_upload', {}), ('guap_get_task', {'task_id': '../../'}),
                               ('guap_get_task', {'task_id': 1.0}), ('guap_schedule', {'date': '2026-02-31'}),
                               ('guap_schedule', {'date': '20261203'}), ('guap_list_tasks', {'url': 'https://evil.test'})]:
                with self.subTest(tool=tool, args=args):
                    result = client.post('/mcp', json=call(tool, args), headers=HEADERS).json()['result']
                    self.assertTrue(result['isError'])


class CabinetTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.temp).resolve()
        self.permit = self.root / 'alice-mcp-permit.json'
        self.valid = {'version': 1, 'enabled': True, 'scope': ['guap_get_task'],
                      'expires_at': (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).isoformat()}

    def grant(self, data=None, mode=0o600):
        self.permit.write_text(json.dumps(self.valid if data is None else data))
        self.permit.chmod(mode)

    def invoke(self, tool='guap_get_task', args=None):
        with browser_client(guap_mcp.create_app(session_dir=self.root, token=TOKEN)) as client:
            return client.post('/mcp', json=call(tool, args if args is not None else {'task_id': 41}),
                               headers=HEADERS | {'Authorization': f'Bearer {TOKEN}'}).json()['result']

    def test_missing_unsafe_expired_or_overbroad_permit_does_not_read_cookies(self):
        with patch.object(guap_mcp.SessionClient, 'load', side_effect=AssertionError('cookie read')) as load:
            for data, mode in [(None, 0), (self.valid, 0o644), (self.valid | {'enabled': False}, 0o600),
                               (self.valid | {'version': True}, 0o600),
                               (self.valid | {'scope': ['guap_get_task', 'upload']}, 0o600),
                               (self.valid | {'expires_at': '2000-01-01T12:00:00Z'}, 0o600)]:
                with self.subTest(data=data, mode=mode):
                    if mode:
                        self.grant(data, mode)
                    self.assertIn('access_not_granted', json.dumps(self.invoke()))
            self.grant()
            self.assertIn('access_not_granted', json.dumps(self.invoke('guap_list_tasks', {})))
            load.assert_not_called()

    def test_live_calls_only_fixed_read_route_and_projects_task_fields(self):
        self.grant()
        html = '<h3>Лабораторная № 2</h3><h5>Описание задания</h5><p>Сделать расчёт</p><a href="/inside/student/tasks/private-proof/download">файл</a>'
        def load(client):
            client.jar = CookieJar()
            client.generation = 'a' * 32
        with patch.object(guap_mcp.SessionClient, 'load', load), \
             patch.object(guap_mcp.SessionClient, 'fetch_cabinet', return_value=html) as fetch, \
             patch.object(guap_mcp.SessionClient, 'silent_renew') as renew, \
             patch.object(guap_mcp.SessionStore, 'save'):
            result = self.invoke()
            fetch.assert_called_once_with('https://pro.guap.ru/inside/student/tasks/41', allow_redirects=False)
            renew.assert_not_called()
        self.assertFalse(result.get('isError', False))
        result = result['structuredContent']
        self.assertEqual(result['source'], 'guap-pro')
        self.assertEqual(result['task']['name'], 'Лабораторная № 2')
        self.assertEqual(result['task']['description'], 'Сделать расчёт')
        self.assertNotIn('private-proof', json.dumps(result))

    def test_revocation_during_fetch_discards_result(self):
        self.grant()
        def load(client):
            client.jar = CookieJar()
            client.generation = 'a' * 32
        def fetch(_url, *, allow_redirects):
            self.assertFalse(allow_redirects)
            self.permit.unlink()
            return '<h3>не выдавать</h3>'
        with patch.object(guap_mcp.SessionClient, 'load', load), \
             patch.object(guap_mcp.SessionClient, 'fetch_cabinet', side_effect=fetch), \
             patch.object(guap_mcp.SessionStore, 'save') as save:
            result = self.invoke()
            self.assertTrue(result['isError'])
            self.assertIn('access_not_granted', json.dumps(result))
            save.assert_not_called()

    def test_live_mode_cannot_start_without_separate_token(self):
        for token in (None, '', 'short'):
            with self.assertRaises(ValueError):
                guap_mcp.create_app(session_dir=self.root, token=token)

    def test_bad_upstream_error_is_not_forwarded(self):
        self.grant()
        with patch.object(guap_mcp.SessionClient, 'load', side_effect=RuntimeError('sensitive value')):
            result = self.invoke()
            self.assertTrue(result['isError'])
            self.assertIn('guap_unavailable', json.dumps(result))
            self.assertNotIn('sensitive value', json.dumps(result))

    def test_redirect_is_never_followed_in_live_mode(self):
        self.grant()
        def load(client):
            client.jar = CookieJar()
            client.generation = 'a' * 32
        for location, error in (('/inside/profile', 'guap_unavailable'),
                                ('/oauth/login', 'reauth_required')):
            with self.subTest(location=location), patch.object(guap_mcp.SessionClient, 'load', load), \
                 patch('session_client.wire', side_effect=[WireResponse(302, {'Location': location}, ''),
                       WireResponse(200, {}, '<a href="/logout">Выйти</a><h3>Приватное</h3>')]) as wire, \
                 patch.object(guap_mcp.SessionStore, 'save') as save:
                result = self.invoke()
                self.assertTrue(result['isError'])
                self.assertEqual(result['content'][0]['text'], error)
                self.assertEqual(wire.call_count, 1)
                save.assert_not_called()

    def test_cli_rejects_relative_token_file_before_opening_it(self):
        with patch.object(guap_mcp, 'read_private') as reader, patch.object(guap_mcp.uvicorn, 'run'):
            with self.assertRaises(SystemExit) as exc:
                guap_mcp.main(['--session-dir', str(self.root), '--token-file', 'relative-token'])
            self.assertEqual(exc.exception.code, 2)
            reader.assert_not_called()

    def test_live_catalog_discovers_scoped_read_tools(self):
        expected = TOOLS | {'guap_materials', 'guap_subjects', 'guap_get_subject', 'guap_grades',
                            'guap_reports', 'guap_notices', 'guap_professors', 'guap_profile'}
        with browser_client(guap_mcp.create_app(session_dir=self.root, token=TOKEN)) as client:
            result = client.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list', 'params': {}},
                                 headers=HEADERS | {'Authorization': f'Bearer {TOKEN}'}).json()['result']
        self.assertEqual({t['name'] for t in result['tools']}, expected)
        self.assertTrue(all(t['annotations']['readOnlyHint'] for t in result['tools']))

    def test_live_catalog_has_exact_paths_and_projection(self):
        table = '<table><tr><th>Дисциплина</th><th>Оценка</th><th>Статус</th><th>Ссылка</th></tr><tr><td>Физика</td><td>5</td><td>Проверено</td><td>SENSITIVE</td></tr></table>'
        profile = '<h3>Пример</h3><h5>Группа: М000</h5><h5>Номер студенческого билета/ зачетной книжки: SENSITIVE</h5>'
        source = '<a href="/inside/profile/24">Преподаватель</a>'
        subject = '<div class="card"><a href="/inside/students/subjects/24">Физика</a>' + source + '</div>'
        materials = '<table><tr><td><a href="/inside/private/SENSITIVE">файл</a></td><td>Физика</td><td>Методичка</td></tr></table>'
        notice = '<div class="card"><h4>Объявление</h4><p>Текст https://example.test/SENSITIVE</p></div>'
        cases = [
            ('guap_materials', {'subject_id': 24, 'page': 2}, '/inside/student/materials?subject=24&perPage=25&page=2', materials, 'Методичка'),
            ('guap_subjects', {}, '/inside/students/subjects', subject, 'Физика'),
            ('guap_get_subject', {'subject_id': 24}, '/inside/students/subjects/24', '<h3>Физика</h3>' + table, 'Физика'),
            ('guap_grades', {'semester': 4}, '/inside/student/marks?semester=4', table, '5'),
            ('guap_reports', {'page': 3}, '/inside/student/reports?perPage=25&page=3', table, 'Проверено'),
            ('guap_notices', {}, '/inside/student/notice?perPage=25&page=1', notice, 'Объявление'),
            ('guap_professors', {'name': 'Иванов'}, '/inside/student/professors?fullname=%D0%98%D0%B2%D0%B0%D0%BD%D0%BE%D0%B2&perPage=25', source, 'Преподаватель'),
            ('guap_profile', {}, '/inside/profile', profile, 'М000'),
        ]
        def load(client):
            client.jar = CookieJar()
            client.generation = 'a' * 32
        for name, params, path, html, expected in cases:
            with self.subTest(tool=name), patch.object(guap_mcp.SessionClient, 'load', load), \
                 patch.object(guap_mcp.SessionClient, 'fetch_cabinet', return_value=html) as fetch, \
                 patch.object(guap_mcp.SessionStore, 'save'):
                self.grant(self.valid | {'scope': [name]})
                result = self.invoke(name, params)
                self.assertFalse(result.get('isError', False), result)
                fetch.assert_called_once_with('https://pro.guap.ru' + path, allow_redirects=False)
                data = result['structuredContent']
                self.assertEqual(data['source'], 'guap-pro')
                self.assertIn(expected, json.dumps(data, ensure_ascii=False))
                self.assertNotIn('SENSITIVE', json.dumps(data, ensure_ascii=False))
