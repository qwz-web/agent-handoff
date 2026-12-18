"""Loopback JSON API for a desktop front end; no browser UI is required."""
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import hashlib
import time
from urllib.parse import parse_qs, urlsplit

from . import __version__, service
from .backend import APIError
from .history import BridgeError
from .native import choose_project_folder, reveal_project_file


def browser_token(secret, port, now=None):
    """Short-lived page credential; never expose the persistent API token."""
    expires = int(time.time() if now is None else now) + 8 * 60 * 60
    body = f'{expires}.{secrets.token_urlsafe(24)}'
    signature = hmac.new(secret.encode(), f'{port}:{body}'.encode(), hashlib.sha256).hexdigest()
    return f'ui.{body}.{signature}'


def valid_browser_token(value, secret, port):
    try:
        prefix, expires, nonce, signature = value.split('.')
        if prefix != 'ui' or not nonce or int(expires) <= time.time() or len(value) > 256:
            return False
        expected = hmac.new(secret.encode(), f'{port}:{expires}.{nonce}'.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(signature, expected)
    except (ValueError, AttributeError):
        return False


def browser_page(secret, port):
    nonce = secrets.token_urlsafe(24)
    template = (Path(__file__).parent / 'web' / 'index.html').read_text(encoding='utf-8')
    project = json.dumps(str(Path(__file__).resolve().parent.parent), ensure_ascii=False).replace('<', '\\u003c')
    page = template.replace('__UI_NONCE__', nonce).replace('__BROWSER_TOKEN__', browser_token(secret, port)).replace('__DEFAULT_PROJECT__', project)
    policy = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
              "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
    return page.encode('utf-8'), {'Content-Security-Policy': policy, 'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY'}


def auth_token(state_dir):
    path = Path(state_dir) / 'api-token'
    # Concurrent server starts should share the same established credential.
    with service.state_lock(Path(state_dir) / 'locks' / 'token'):
        if not path.exists():
            service.create_once(path, (secrets.token_urlsafe(32) + '\n').encode())
        path.chmod(0o600)
        return path.read_text().strip()


def handler_for(backend, token, origins=()):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *_):
            pass  # Do not log private project paths / conversation requests.

        def reply(self, status, value=None, raw=None, content_type='application/json; charset=utf-8', headers=None):
            self.close_connection = True
            data = raw if raw is not None else (b'' if value is None else service.json_bytes(value))
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Connection', 'close')
            self.send_header('X-Content-Type-Options', 'nosniff')
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            origin = self.headers.get('Origin')
            if origin in origins:
                self.send_header('Access-Control-Allow-Origin', origin)
                self.send_header('Vary', 'Origin')
                self.send_header('Access-Control-Allow-Headers', 'Authorization, Content-Type')
                self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
            self.end_headers()
            if data:
                self.wfile.write(data)

        def check_access(self, preflight=False, public_page=False):
            port = self.server.server_port
            if self.headers.get('Host') not in (f'127.0.0.1:{port}', f'localhost:{port}'):
                raise APIError('invalid_host', '只接受本机 Host。', 403)
            origin = self.headers.get('Origin')
            if origin and origin not in origins and origin not in (f'http://127.0.0.1:{port}', f'http://localhost:{port}'):
                raise APIError('invalid_origin', 'Origin 未获允许。', 403)
            if public_page:
                # Public bootstrap is for same-origin / direct local navigation.
                # Never issue a page credential to a cross-origin fetch or frame.
                own_origins = (f'http://127.0.0.1:{port}', f'http://localhost:{port}')
                if origin and origin not in own_origins:
                    raise APIError('invalid_origin', '请直接在浏览器中打开本机控制台。', 403)
                site = self.headers.get('Sec-Fetch-Site')
                navigation = (self.headers.get('Sec-Fetch-Mode') == 'navigate'
                              and self.headers.get('Sec-Fetch-Dest') == 'document'
                              and self.headers.get('Sec-Fetch-User') == '?1')
                if site not in (None, 'none', 'same-origin') and not navigation:
                    raise APIError('invalid_origin', '控制台只接受本机直接访问。', 403)
                return
            authorization = self.headers.get('Authorization', '')
            if not preflight:
                if hmac.compare_digest(authorization.encode(), ('Bearer ' + token).encode()):
                    return
                credential = authorization.removeprefix('Bearer ')
                if not authorization.startswith('Bearer ') or not valid_browser_token(credential, token, port):
                    raise APIError('unauthorized', '需要本机服务的 Bearer token。请在浏览器中打开首页，或由客户端携带 token。', 401)
                if origin and origin not in (f'http://127.0.0.1:{port}', f'http://localhost:{port}'):
                    raise APIError('invalid_origin', '页面凭据仅限控制台同源请求。', 403)
                if self.headers.get('Sec-Fetch-Site') not in (None, 'none', 'same-origin'):
                    raise APIError('invalid_origin', '页面凭据仅限控制台同源请求。', 403)

        def body(self):
            length = self.headers.get('Content-Length')
            if self.headers.get('Transfer-Encoding') or length is None or not length.isdigit() or int(length) > 1024 * 1024:
                raise APIError('invalid_body', '需要长度不超过 1 MiB 的 JSON 请求体。')
            if self.headers.get('Content-Type', '').split(';')[0].strip() != 'application/json':
                raise APIError('invalid_content_type', 'Content-Type 必须是 application/json。', 415)
            data = json.loads(self.rfile.read(int(length)))
            if not isinstance(data, dict):
                raise APIError('invalid_body', '请求体必须是 JSON object。')
            return data

        def dispatch(self):
            parts = urlsplit(self.path)
            route = parts.path.rstrip('/').split('/')
            query = parse_qs(parts.query)
            if self.command == 'GET':
                if parts.path == '/health':
                    return {'service': 'local-session-bridge', 'version': __version__, 'status': 'ok'}
                if route == ['', 'v1', 'sessions']:
                    return backend.sessions(query.get('project', [None])[0], query.get('vendor', ['both'])[0], query.get('scope', ['project'])[0])
                if route == ['', 'v1', 'projects', 'status']:
                    return backend.project_status(query.get('project', [None])[0])
                if len(route) == 6 and route[:3] == ['', 'v1', 'sessions'] and route[5] == 'history':
                    return backend.session_history(query.get('project', [None])[0], route[3], route[4],
                                                   int(query.get('offset', ['0'])[0]), int(query.get('limit', ['50'])[0]),
                                                   include_tools=query.get('include_tools') == ['true'])
                if route == ['', 'v1', 'conversations']:
                    return backend.conversations()
                if len(route) == 4 and route[:3] == ['', 'v1', 'jobs']:
                    return backend.job(route[3])
                if len(route) == 4 and route[:3] == ['', 'v1', 'conversations']:
                    return backend.get(route[3])
                if len(route) == 5 and route[:3] == ['', 'v1', 'conversations'] and route[4] == 'history':
                    return backend.history(route[3], int(query.get('offset', ['0'])[0]), int(query.get('limit', ['100'])[0]))
            elif self.command == 'POST':
                body = self.body()
                if route[:3] == ['', 'v1', 'local']:
                    origin = self.headers.get('Origin')
                    if origin and origin not in (f'http://127.0.0.1:{self.server.server_port}',
                                                  f'http://localhost:{self.server.server_port}'):
                        raise APIError('invalid_origin', '本机窗口操作仅限控制台同源请求。', 403)
                if route == ['', 'v1', 'projects', 'relocations']:
                    if set(body) - {'current_path', 'previous_path', 'apply'} or not {'current_path', 'previous_path'} <= set(body):
                        raise APIError('invalid_argument', '需要 current_path、previous_path，可选 apply。')
                    return backend.relocate_project(**body)
                if route == ['', 'v1', 'projects', 'unlink']:
                    if set(body) != {'current_path', 'previous_path'}:
                        raise APIError('invalid_argument', '需要 current_path 和 previous_path。')
                    return backend.unlink_project(**body)
                if route == ['', 'v1', 'projects', 'sidebar']:
                    if set(body) != {'project_id', 'hidden'}:
                        raise APIError('invalid_argument', '需要 project_id 和 hidden。')
                    return backend.set_project_sidebar(**body)
                if route == ['', 'v1', 'projects', 'resolve-file']:
                    if set(body) != {'project', 'original_path'}:
                        raise APIError('invalid_argument', '需要 project 和 original_path。')
                    return backend.resolve_project_file(**body)
                if route == ['', 'v1', 'local', 'reveal-file']:
                    if set(body) != {'project', 'original_path'}:
                        raise APIError('invalid_argument', '需要 project 和 original_path。')
                    resolved = backend.resolve_project_file(**body)
                    if not resolved['exists']:
                        raise APIError('file_unavailable', '当前项目中未找到对应文件，历史引用仍保留。', 404)
                    return reveal_project_file(resolved['path'])
                if len(route) == 6 and route[:3] == ['', 'v1', 'sessions'] and route[5] == 'continuation':
                    if set(body) != {'project', 'original_cwd'}:
                        raise APIError('invalid_argument', '接续需要 project 和 original_cwd。')
                    return backend.continuation(body['project'], body['original_cwd'], route[3], route[4])
                if route == ['', 'v1', 'local', 'folder-picker']:
                    if set(body) - {'initial_directory'}:
                        raise APIError('invalid_argument', '选择文件夹仅支持可选的 initial_directory。')
                    # A configured CORS frontend must not open desktop windows.
                    origin = self.headers.get('Origin')
                    if origin and origin not in (f'http://127.0.0.1:{self.server.server_port}',
                                                  f'http://localhost:{self.server.server_port}'):
                        raise APIError('invalid_origin', '请在本机控制台中选择文件夹。', 403)
                    return choose_project_folder(body.get('initial_directory'))
                if len(route) == 6 and route[:3] == ['', 'v1', 'conversations'] and route[4:] == ['desktop', 'open']:
                    # Opens a native app window: console page or authenticated client only.
                    origin = self.headers.get('Origin')
                    if origin and origin not in (f'http://127.0.0.1:{self.server.server_port}',
                                                  f'http://localhost:{self.server.server_port}'):
                        raise APIError('invalid_origin', '请在本机控制台中打开桌面会话。', 403)
                    if set(body) - {'vendor'}:
                        raise APIError('invalid_argument', '打开桌面会话仅接受 vendor 参数。')
                    return backend.open_desktop(route[3], **body)
                if route == ['', 'v1', 'conversations']:
                    allowed = {'project', 'source_vendor', 'session_id', 'title'}
                    if set(body) - allowed or not {'project', 'source_vendor', 'session_id'} <= set(body):
                        raise APIError('invalid_argument', '绑定请求需要 project、source_vendor、session_id，可选 title。')
                    return backend.bind(**body)
                if len(route) == 5 and route[:3] == ['', 'v1', 'conversations'] and route[4] == 'unlink':
                    if body:
                        raise APIError('invalid_argument', '解除共享不需要参数。')
                    return backend.unlink(route[3])
                if len(route) == 5 and route[:3] == ['', 'v1', 'conversations'] and route[4] == 'switch':
                    allowed = {'target', 'expected_revision', 'request_id', 'dry_run'}
                    if set(body) - allowed or not {'target', 'expected_revision', 'request_id'} <= set(body):
                        raise APIError('invalid_argument', '切换请求需要 target、expected_revision、request_id，可选 dry_run。')
                    return backend.switch(route[3], **body)
                if len(route) == 5 and route[:3] == ['', 'v1', 'conversations'] and route[4] == 'switch-jobs':
                    if set(body) != {'target', 'expected_revision', 'request_id'}:
                        raise APIError('invalid_argument', '异步切换需要 target、expected_revision、request_id。')
                    return backend.queue_switch(route[3], **body)
            raise APIError('not_found', '没有这个接口。', 404)

        def handle_api(self):
            try:
                path = urlsplit(self.path).path
                if self.command == 'GET' and path in ('/', '/index.html'):
                    self.check_access(public_page=True)
                    page, headers = browser_page(token, self.server.server_port)
                    self.reply(200, raw=page, content_type='text/html; charset=utf-8', headers=headers)
                    return
                if self.command == 'GET' and path == '/favicon.ico':
                    self.check_access(preflight=True)
                    self.reply(204)
                    return
                self.check_access(self.command == 'OPTIONS')
                if self.command == 'OPTIONS':
                    self.reply(204)
                else:
                    self.reply(200, self.dispatch())
            except APIError as exc:
                self.close_connection = True
                self.reply(exc.status, {'error': exc.to_dict()})
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            except (BridgeError, OSError, ValueError, KeyError) as exc:
                self.close_connection = True
                self.reply(422, {'error': {'code': 'conversion_failed', 'message': str(exc)}})
            except Exception:
                self.close_connection = True
                self.reply(500, {'error': {'code': 'internal_error', 'message': '后端内部错误；绑定事务未提交时可用相同 request_id 重试。'}})

        do_GET = handle_api
        do_POST = handle_api
        do_OPTIONS = handle_api

    return Handler


def make_server(backend, port=8765, origins=()):
    token = auth_token(backend.config.state_dir)
    server = ThreadingHTTPServer(('127.0.0.1', port), handler_for(backend, token, origins))
    server.daemon_threads = False  # Let an in-flight conversion commit on shutdown.
    server.block_on_close = True
    return server, token


def serve(backend, port=8765, origins=()):
    server, token = make_server(backend, port, origins)
    connection = backend.config.state_dir / 'connection.json'
    service._replace_json(connection, {'base_url': f'http://127.0.0.1:{server.server_port}', 'token': token})
    import sys
    print(json.dumps({'status': 'listening', 'url': f'http://127.0.0.1:{server.server_port}',
                      'connection_file': str(connection)}, ensure_ascii=False), file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        connection.unlink(missing_ok=True)
