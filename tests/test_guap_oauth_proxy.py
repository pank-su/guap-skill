import asyncio
import contextlib
import datetime as dt
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest

try:
    from mcp import ClientSession
except ModuleNotFoundError as exc:
    if exc.name != 'mcp':
        raise
    raise unittest.SkipTest('optional Alice MCP dependencies not installed') from None

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization
from mcp.client.streamable_http import streamable_http_client

from starlette.testclient import TestClient

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'guap-pro' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import guap_oauth_proxy as proxy

ISSUER = 'https://idp.example.test/realms/guap'
ORIGIN = 'https://mcp.example.test'
RESOURCE = ORIGIN + '/mcp'
CLIENT = 'alice-guap'
WORKERS = {'student-1': proxy.Worker(18781, 'A' * 43), 'student-2': proxy.Worker(18782, 'B' * 43)}
INIT = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
    'protocolVersion': '2025-11-25', 'capabilities': {}, 'clientInfo': {'name': 'test', 'version': '1'}}}
TOOL = {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
        'params': {'name': 'guap_list_tasks', 'arguments': {}}}
HEADERS = {'Accept': 'application/json, text/event-stream'}


class OAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.other = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def token(self, *, key=None, kid='current', **claims):
        now = int(dt.datetime.now(dt.timezone.utc).timestamp())
        payload = {'iss': ISSUER, 'aud': RESOURCE, 'typ': 'Bearer', 'azp': CLIENT, 'scope': 'guap:read',
                   'sub': 'student-1', 'iat': now, 'exp': now + 300} | claims
        return jwt.encode(payload, key or self.key, algorithm='RS256', headers={'kid': kid})

    def transport(self, handler):
        return proxy.create_app(origin=ORIGIN, issuer=ISSUER, client_id=CLIENT,
            keys={'current': self.key.public_key()}, workers=WORKERS, transport=httpx.MockTransport(handler))

    def auth(self, token):
        return HEADERS | {'Authorization': 'Bearer ' + token}

    def test_concurrent_signed_subjects_get_only_their_own_worker(self):
        async def upstream(request):
            body = await request.aread()
            data = json.loads(body)
            port = request.url.port
            assert request.url.host == '127.0.0.1' and request.url.path == '/mcp'
            assert port in (18781, 18782)
            correct = WORKERS['student-1' if port == 18781 else 'student-2']
            assert request.headers['Authorization'] == 'Bearer ' + correct.token
            assert 'cookie' not in request.headers and 'x-guap-user' not in request.headers
            await asyncio.sleep(.015 if port == 18781 else .005)
            return httpx.Response(200, json={'jsonrpc': '2.0', 'id': data['id'], 'result': {'for_port': port}},
                                  headers={'Set-Cookie': 'never=forward', 'X-Unsafe': 'never'})


        async def calls(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
                async def call(user, expected):
                    headers = self.auth(self.token(sub=user)) | {'Cookie': 'demo=unused', 'X-Guap-User': 'student-2'}
                    response = await client.post('/mcp', headers=headers, json=TOOL)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()['result']['for_port'], expected)
                    self.assertNotIn('Set-Cookie', response.headers)
                    self.assertNotIn('X-Unsafe', response.headers)
                    self.assertEqual(response.headers['Cache-Control'], 'no-store')
                await asyncio.gather(call('student-1', 18781), call('student-2', 18782))
                await call('student-1', 18781)
        app = self.transport(upstream)
        with TestClient(app, base_url=ORIGIN) as browser:
            assert browser.portal is not None
            browser.portal.call(calls, app)

    def test_mcp_discovery_challenge_and_wrong_credentials_fail_closed(self):
        with TestClient(self.transport(lambda _: self.fail('worker contacted')), base_url=ORIGIN) as c:
            public = '/.well-known/oauth-protected-resource/mcp'
            metadata = c.get(public).json()
            self.assertEqual(metadata['resource'], RESOURCE)
            self.assertEqual(metadata['authorization_servers'], [ISSUER])
            self.assertEqual(metadata['scopes_supported'], ['guap:read'])
            r = c.post('/mcp', headers=HEADERS, json=INIT)
            self.assertEqual(r.status_code, 401)
            self.assertIn(ORIGIN + public, r.headers['WWW-Authenticate'])
            for token in (self.token(key=self.other), self.token(iss='https://else.invalid'),
                          self.token(aud='other'), self.token(azp='other'), self.token(exp=1),
                          self.token(typ='ID'), self.token(kid='unknown'), self.token(iat=True),
                          self.token(sub='../other'), self.token(scope='guap:read\topenid')):
                with self.subTest(case=token[:25]):
                    self.assertEqual(c.post('/mcp', headers=self.auth(token), json=TOOL).status_code, 401)
            for token in (self.token(sub='unassigned'), self.token(scope='openid')):
                self.assertEqual(c.post('/mcp', headers=self.auth(token), json=TOOL).status_code, 403)
            self.assertEqual(c.post('/mcp?token=ignored', headers=self.auth(self.token()), json=TOOL).status_code, 404)
            self.assertEqual(c.post('/mcp', headers=self.auth(self.token()) | {'Origin': 'https://other.test'},
                                    json=TOOL).status_code, 403)
            self.assertEqual(c.post('/mcp', headers=self.auth(self.token()) | {'Host': 'else.test'},
                                    json=TOOL).status_code, 403)
            duplicate = list(self.auth(self.token()).items()) + [('Authorization', 'Bearer second')]
            self.assertEqual(c.post('/mcp', headers=duplicate, json=INIT).status_code, 401)

    def test_bounds_and_non_json_upstream_responses(self):
        async def upstream(request):
            code, body, headers = replies.pop(0)
            return httpx.Response(code, content=body, headers=headers)
        replies = [(302, b'', {'location': 'https://wrong.invalid/mcp'}),
                   (200, b'<html>private</html>', {'content-type': 'text/html'}),
                   (200, b' ' * (2**20 + 1), {'content-type': 'application/json'})]
        with TestClient(self.transport(upstream), base_url=ORIGIN) as c:
            auth = self.auth(self.token())
            with c.stream('POST', '/mcp', headers=auth | {'Content-Type': 'application/json'},
                          content=iter([b' ' * 9000] * 2)) as r:
                self.assertEqual(r.status_code, 413)
            for _ in range(3):
                r = c.post('/mcp', headers=auth, json=INIT)
                self.assertEqual(r.status_code, 502)
                self.assertNotIn('Location', r.headers)
            self.assertEqual(replies, [])

    def test_real_socket_mcp_workers_and_actual_cli(self):
        with contextlib.ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()

            def private_file(name, data):
                path = root / name
                fd = os.open(path, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600)
                with os.fdopen(fd, 'wb') as f:
                    f.write(data)
                return str(path)

            issuer_key = private_file('issuer.pem', self.key.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))

            def start(argv):
                with socket.socket() as listener:
                    listener.bind(('127.0.0.1', 0))
                    port = listener.getsockname()[1]
                proc = subprocess.Popen([sys.executable, *argv, str(port)],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

                def close():
                    if proc.poll() is None:
                        proc.terminate()
                    proc.communicate(timeout=8)

                stack.callback(close)
                deadline = time.monotonic() + 8
                while True:
                    try:
                        with socket.create_connection(('127.0.0.1', port), timeout=.2):
                            return port
                    except OSError:
                        if proc.poll() is not None:
                            self.fail(proc.communicate()[1][:2000].decode(errors='replace'))
                        if time.monotonic() > deadline:
                            self.fail('local service failed to listen')
                        time.sleep(.05)

            fixture = ('import sys; from pathlib import Path; import uvicorn; import guap_mcp as m;'
                       'token = Path(sys.argv[2]).read_text(); '
                       'm.cabinet_call = lambda path, tool, args: {"source":"fixture", "task":sys.argv[1]}; '
                       'uvicorn.run(m.create_app(session_dir=Path("/unused-fixture"), token=token),'
                       'host="127.0.0.1", port=int(sys.argv[3]), access_log=False, log_level="warning")')
            workers = {}
            for sub, marker in [('student-1', 'fixture-one'), ('student-2', 'fixture-two')]:
                secret = private_file(sub, WORKERS[sub].token.encode())
                workers[sub] = {'token_file': secret, 'port': start([
                    '-c', 'import sys; sys.path.insert(0, ' + repr(str(SCRIPTS)) + '); ' + fixture, marker, secret])}
            conf = private_file('gateway.json', json.dumps({'origin': ORIGIN, 'issuer': ISSUER,
                'client_id': CLIENT, 'keys': {'current': issuer_key}, 'workers': workers}).encode())
            port = start([str(SCRIPTS / 'guap_oauth_proxy.py'), '--config', conf, '--port'])
            url = f'http://127.0.0.1:{port}/mcp'

            async def exercise():
                async def as_student(sub, marker):
                    headers = {'Host': 'mcp.example.test', 'Authorization': 'Bearer ' + self.token(sub=sub)}
                    async with httpx.AsyncClient(headers=headers, trust_env=False, timeout=6) as http:
                        async with streamable_http_client(url, http_client=http) as (read, write, _):
                            async with ClientSession(read, write) as session:
                                self.assertEqual((await session.initialize()).serverInfo.name, 'GUAP PRO')
                                tools = {tool.name for tool in (await session.list_tools()).tools}
                                self.assertEqual(tools, {'guap_list_tasks', 'guap_get_task', 'guap_schedule',
                                    'guap_materials', 'guap_subjects', 'guap_get_subject', 'guap_grades',
                                    'guap_reports', 'guap_notices', 'guap_professors', 'guap_profile'})
                                data = await session.call_tool('guap_list_tasks', {})
                                self.assertEqual(data.structuredContent, {'source': 'fixture', 'task': marker})
                await asyncio.gather(as_student('student-1', 'fixture-one'), as_student('student-2', 'fixture-two'))
            asyncio.run(exercise())
