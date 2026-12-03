#!/usr/bin/env python3
"""Self-hosted OAuth resource gateway to separate local GUAP PRO MCP workers."""
from __future__ import annotations

import argparse
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from http.cookiejar import CookieJar, DefaultCookiePolicy
import json
import logging
from pathlib import Path
import re
from urllib.parse import urlsplit

import anyio
import httpx
import jwt
import uvicorn
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from guap_mcp import DNS_NAME, TOKEN_PATTERN, read_private, unique_fields

RESOURCE_PATH = '/mcp'
METADATA_PATH = '/.well-known/oauth-protected-resource/mcp'
SCOPE = 'guap:read'
MAX_REQUEST = 16_384
MAX_RESPONSE = 1_048_576
MAX_LIFETIME = 900
NAME = re.compile(r'[A-Za-z0-9_.:-]{1,128}', re.ASCII)
JWT_VALUE = re.compile(rb'[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+')
SCOPES = re.compile(r'[\x21\x23-\x5b\x5d-\x7e]+(?: [\x21\x23-\x5b\x5d-\x7e]+)*')


@dataclass(frozen=True)
class Worker:
    port: int
    token: str = field(repr=False)


class RejectCookies(DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        return False

    def return_ok(self, cookie, request):
        return False


def https_url(value, *, allow_path=False):
    if (not isinstance(value, str) or not value.isascii() or any(ord(c) < 33 for c in value)
            or not value.startswith('https://')):
        raise ValueError('expected canonical HTTPS URL')
    p = urlsplit(value)
    if (not p.hostname or not DNS_NAME.fullmatch(p.hostname) or p.netloc != p.hostname
            or p.query or p.fragment or '?' in value or '#' in value
            or (p.path and (not allow_path or not re.fullmatch(r'(?:/[A-Za-z0-9_-]+)+', p.path)))):
        raise ValueError('expected canonical HTTPS URL')
    return p


def safe_name(value):
    return isinstance(value, str) and bool(NAME.fullmatch(value)) and value not in {'.', '..'}


def header(scope, name):
    values = [v for k, v in scope['headers'] if k == name]
    return values[0] if len(values) == 1 else None


def response(status, headers=None):
    return Response(status_code=status, headers={'Cache-Control': 'no-store', **(headers or {})})


def authenticate(raw, *, issuer, resource, client_id, keys):
    if not raw or raw[:7].lower() != b'bearer ' or len(raw) > 8192 or not JWT_VALUE.fullmatch(raw[7:]):
        raise ValueError('invalid token')
    token = raw[7:]
    try:
        h = jwt.get_unverified_header(token)
        kid = h.get('kid')
        if h.get('alg') != 'RS256' or not safe_name(kid) or kid not in keys or 'crit' in h:
            raise ValueError('invalid token header')
        claims = jwt.decode(token, keys[kid], algorithms=['RS256'], issuer=issuer, audience=resource,
                            options={'require': ['iss', 'aud', 'sub', 'iat', 'exp', 'azp', 'typ', 'scope']})
        iat, exp = claims['iat'], claims['exp']
        scopes = claims['scope']
        if (claims['typ'] != 'Bearer' or claims['azp'] != client_id or not safe_name(claims['sub'])
                or type(iat) is not int or type(exp) is not int or not 0 < exp - iat <= MAX_LIFETIME
                or ('nbf' in claims and type(claims['nbf']) is not int)
                or not isinstance(scopes, str) or len(scopes) > 1024 or not SCOPES.fullmatch(scopes)):
            raise ValueError('invalid token claims')
        return claims['sub'], scopes.split(' ')
    except (jwt.PyJWTError, TypeError, OverflowError, RecursionError):
        raise ValueError('invalid token') from None


def create_app(*, origin, issuer, client_id, keys, workers, transport=None):
    authority = https_url(origin).netloc.encode('ascii')
    https_url(issuer, allow_path=True)
    if not safe_name(client_id) or not 1 <= len(keys) <= 8 or not 1 <= len(workers) <= 128:
        raise ValueError('invalid OAuth settings')
    keys, workers = dict(keys), dict(workers)
    if any(not safe_name(kid) or not isinstance(key, RSAPublicKey) or key.key_size < 2048
           for kid, key in keys.items()):
        raise ValueError('invalid issuer keys')
    if any(not safe_name(sub) or not isinstance(w, Worker) or type(w.port) is not int or not 1024 <= w.port <= 65535
           or not isinstance(w.token, str) or not TOKEN_PATTERN.fullmatch(w.token) for sub, w in workers.items()):
        raise ValueError('invalid worker configuration')
    if len({w.port for w in workers.values()}) != len(workers) or len({w.token for w in workers.values()}) != len(workers):
        raise ValueError('OAuth principals must have distinct local workers and worker credentials')
    resource = origin + RESOURCE_PATH
    challenge = f'Bearer resource_metadata="{origin + METADATA_PATH}", scope="{SCOPE}"'
    metadata = {'resource': resource, 'authorization_servers': [issuer],
                'scopes_supported': [SCOPE], 'bearer_methods_supported': ['header']}

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(transport=transport, follow_redirects=False, trust_env=False,
                                     timeout=httpx.Timeout(14, connect=2, pool=2),
                                     limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
                                     cookies=CookieJar(policy=RejectCookies())) as client:
            app.state.client = client
            yield

    async def oauth_metadata(_request):
        return JSONResponse(metadata, headers={'Cache-Control': 'no-store'})

    async def mcp_route(request):
        try:
            sub, scopes = authenticate(header(request.scope, b'authorization'), issuer=issuer,
                                       resource=resource, client_id=client_id, keys=keys)
        except ValueError:
            return response(401, {'WWW-Authenticate': challenge})
        if SCOPE not in scopes:
            return response(403, {'WWW-Authenticate': challenge + ', error="insufficient_scope"'})
        worker = workers.get(sub)
        if worker is None:
            return response(403)
        if request.method != 'POST':
            return response(405, {'Allow': 'POST'})
        content_type = header(request.scope, b'content-type')
        if not content_type or content_type.split(b';', 1)[0].lower() != b'application/json':
            return response(415)
        version = header(request.scope, b'mcp-protocol-version')
        if version is not None and not re.fullmatch(rb'[0-9]{4}-[0-9]{2}-[0-9]{2}', version):
            return response(400)
        upstream_headers = {'Authorization': 'Bearer ' + worker.token, 'Accept': 'application/json, text/event-stream',
                            'Content-Type': 'application/json', 'Accept-Encoding': 'identity'}
        if version is not None:
            upstream_headers['MCP-Protocol-Version'] = version.decode('ascii')
        try:
            body = bytearray()
            with anyio.fail_after(5):
                async for chunk in request.stream():
                    if len(chunk) > MAX_REQUEST - len(body):
                        return response(413)
                    body.extend(chunk)
        except (TimeoutError, ClientDisconnect):
            return response(408)
        try:
            client = request.app.state.client
            with anyio.fail_after(16):
                async with client.stream('POST', f'http://127.0.0.1:{worker.port}/mcp',
                                         headers=upstream_headers, content=bytes(body)) as upstream:
                    status = upstream.status_code
                    if status in {202, 204}:
                        return response(status)
                    if (status not in {200, 400, 406, 413, 415, 422}
                            or upstream.headers.get('content-type', '').split(';', 1)[0] != 'application/json'
                            or upstream.headers.get('content-encoding', 'identity').lower() != 'identity'):
                        return response(502)
                    result = bytearray()
                    async for chunk in upstream.aiter_bytes():
                        if len(chunk) > MAX_RESPONSE - len(result):
                            return response(502)
                        result.extend(chunk)
                    return Response(bytes(result), status_code=status, media_type='application/json',
                                    headers={'Cache-Control': 'no-store'})
        except (httpx.HTTPError, TimeoutError):
            return response(502)

    app = Starlette(routes=[Route(METADATA_PATH, oauth_metadata, methods=['GET']),
                            Route(RESOURCE_PATH, mcp_route, methods=['POST', 'GET', 'DELETE'])], lifespan=lifespan)

    async def boundary(scope, receive, send):
        if scope['type'] != 'http':
            return await app(scope, receive, send)
        path = scope['path']
        raw_path = scope.get('raw_path', b'')
        if (path not in {RESOURCE_PATH, METADATA_PATH} or scope['query_string']
                or raw_path != path.encode('ascii')):
            return await response(404)(scope, receive, send)
        host = header(scope, b'host')
        if not host or host.lower() not in {authority, authority + b':443'} or any(
                name == b'origin' for name, _ in scope['headers']):
            return await response(403)(scope, receive, send)
        await app(scope, receive, send)

    return boundary


def load_config(path):
    raw = json.loads(read_private(path), object_pairs_hook=unique_fields)
    if not isinstance(raw, dict) or set(raw) != {'origin', 'issuer', 'client_id', 'keys', 'workers'}:
        raise ValueError('invalid config fields')
    keys = {}
    for kid, file in raw['keys'].items():
        pem = Path(file)
        if not pem.is_absolute():
            raise ValueError('absolute key file required')
        keys[kid] = load_pem_public_key(read_private(pem).encode('ascii'))
    workers = {}
    for sub, worker in raw['workers'].items():
        if set(worker) != {'port', 'token_file'}:
            raise ValueError('invalid worker fields')
        token_file = Path(worker['token_file'])
        if not token_file.is_absolute():
            raise ValueError('absolute token file required')
        workers[sub] = Worker(worker['port'], read_private(token_file).strip())
    return create_app(origin=raw['origin'], issuer=raw['issuer'], client_id=raw['client_id'], keys=keys, workers=workers)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--port', type=int, default=18780)
    args = parser.parse_args(argv)
    if not args.config.is_absolute() or not 1024 <= args.port <= 65535:
        parser.error('absolute config path and unprivileged port required')
    try:
        app = load_config(args.config)
    except (AttributeError, OSError, ValueError, TypeError, RecursionError):
        parser.error('invalid private OAuth configuration')
    for namespace in ('httpx', 'httpcore'):
        logger = logging.getLogger(namespace)
        logger.addHandler(logging.NullHandler())
        logger.propagate = False
    uvicorn.run(app, host='127.0.0.1', port=args.port, access_log=False, proxy_headers=False,
                limit_concurrency=32, log_level='warning', ws='none')


if __name__ == '__main__':
    main()
