"""Same-origin loopback entry for the local research workbench."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import secrets
from urllib.parse import urlsplit

from .archive import RunView, list_runs, run_title
from .jobs import Jobs

ASSETS = {'/': ('index.html', 'text/html'), '/board.js': ('board.js', 'text/javascript'),
          '/workbench.js': ('workbench.js', 'text/javascript'), '/board.css': ('board.css', 'text/css'),
          '/report.js': ('report.js', 'text/javascript'), '/report.css': ('report.css', 'text/css')}
RUN_ROUTE = r'([A-Za-z0-9][A-Za-z0-9_-]{0,99})'


def make_server(root, port=8767, *, token=None, subscription_enabled=False):
    token = token or secrets.token_urlsafe(32)
    assets = root / 'docs/designs/context_pipeline/workflow-board'
    jobs = Jobs(root, subscription_enabled=subscription_enabled)
    subscription_preset = None
    if subscription_enabled:
        from .subscription import subscription_settings
        subscription_preset = subscription_settings()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _send(self, status, content, mime):
            self.send_response(status)
            self.send_header('Content-Type', mime + '; charset=utf-8')
            self.send_header('Content-Length', str(len(content)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy',
                             "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                             "style-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(content)

        def _json(self, status, payload):
            self._send(status, json.dumps(payload, ensure_ascii=False).encode('utf-8'), 'application/json')

        def _local(self):
            hosts = {f'{host}:{self.server.server_port}' for host in ('127.0.0.1', 'localhost')}
            origin = self.headers.get('Origin')
            return self.headers.get('Host') in hosts and (origin is None or origin in {f'http://{h}' for h in hosts})

        def _authorized(self):
            return secrets.compare_digest(self.headers.get('X-FinResearch-Token', '').encode(), token.encode())

        def _events(self, progress):
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Connection', 'close')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.connection.settimeout(10)
            cursor = None
            try:
                while True:
                    data = progress.snapshot(cursor)
                    if data['seq'] != cursor:
                        cursor = data['seq']
                        frame = f"id: {cursor}\n" + 'data: ' + json.dumps(data, ensure_ascii=False) + '\n\n'
                    else:
                        frame = ': keepalive\n\n'
                    self.wfile.write(frame.encode())
                    self.wfile.flush()
                    if data['finished']:
                        return
            except OSError:
                return

        def do_GET(self):
            if not self._local():
                return self._json(403, {'error': 'LOCAL_ORIGIN_REQUIRED'})
            path = urlsplit(self.path).path
            if path in ASSETS:
                name, content_type = ASSETS[path]
                return self._send(200, (assets / name).read_bytes(), content_type)
            if re.fullmatch('/reports/' + RUN_ROUTE, path):
                return self._send(200, (assets / 'report.html').read_bytes(), 'text/html')
            if not self._authorized():
                return self._json(403, {'error': 'LOCAL_TOKEN_REQUIRED'})
            try:
                report = re.fullmatch('/api/runs/' + RUN_ROUTE + '/report', path)
                if report:
                    from .report import publication_view
                    try:
                        return self._json(200, publication_view(root, report[1]))
                    except FileNotFoundError:
                        return self._json(404, {'error': 'REPORT_NOT_PUBLISHED'})
                if path == '/api/runs':
                    entries = list_runs(root)
                    active = jobs.running
                    if active and not any(row['id'] == active for row in entries):
                        entries.insert(0, {'id': active, 'title': run_title(active)})
                    return self._json(200, {'runs': entries, 'activeRun': active,
                                            'subscriptionPreset': subscription_preset})
                stream = re.fullmatch(r'/api/runs/(workbench-[0-9a-f]{32})/events', path)
                if stream:
                    progress = jobs.events.get(stream[1])
                    if progress is None:
                        return self._json(404, {'error': 'NO_LIVE_EVENTS'})
                    return self._events(progress)
                match = re.fullmatch(r'/api/runs/([A-Za-z0-9][A-Za-z0-9_-]{0,99})(?:/artifacts/([a-f0-9]{64}))?', path)
                if not match:
                    return self._json(404, {'error': 'NOT_FOUND'})
                name, artifact = match.groups()
                job = jobs.snapshot(name)
                try:
                    view = RunView(root, name)
                except FileNotFoundError:
                    if job and not artifact:
                        return self._json(200, {'run': jobs.initializing_view(name, job)})
                    raise
                data = view.build()
                if not artifact:
                    if data['executionMode'] == 'CHATGPT_SUBSCRIPTION_LIVE':
                        from .subscription import reference_cost
                        cost = reference_cost(view.subscription['known_usage'])
                        data['referenceUsd'] = str(cost) if cost is not None else None
                    if job:
                        data['job'] = job
                        if job['mode'] != 'subscription':
                            data['origin'] = '离线工程任务'
                        if job['phase'] in {'INTERRUPTED', 'WORKER_ERROR'}:
                            data['status'] = {'INTERRUPTED': '工作台中断', 'WORKER_ERROR': '执行已停止'}[job['phase']]
                        if job['phase'] == 'RECEIPT_RESTORED':
                            data['status'] = '已恢复原回执，暂停在下一步'
                    return self._json(200, {'run': data})
                file = view.artifacts.get(artifact)
                if file is None:
                    return self._json(404, {'error': 'ARTIFACT_NOT_AVAILABLE'})
                return self._send(200, file.read_bytes(), 'text/plain')
            except FileNotFoundError:
                return self._json(404, {'error': 'RUN_NOT_FOUND'})
            except Exception as exc:
                return self._json(409, {'error': 'RUN_READ_FAILED', 'type': type(exc).__name__})

        def do_POST(self):
            if not self._local() or not self._authorized():
                return self._json(403, {'error': 'LOCAL_TOKEN_REQUIRED'})
            path = urlsplit(self.path).path
            try:
                size = int(self.headers.get('Content-Length', '-1'))
                if not 0 <= size <= 16_384 or self.headers.get_content_type() != 'application/json':
                    return self._json(400, {'error': 'INVALID_REQUEST_BODY'})
                self.connection.settimeout(5)
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    return self._json(400, {'error': 'INVALID_REQUEST_BODY'})
                if path == '/api/runs':
                    return self._json(202, {'id': jobs.create(body)})
                match = re.fullmatch(r'/api/runs/(workbench-[0-9a-f]{32})/(cancel|recover)', path)
                if match and not body:
                    action = jobs.cancel if match[2] == 'cancel' else jobs.recover
                    return self._json(202, {'job': action(match[1])})
                return self._json(404, {'error': 'NOT_FOUND'})
            except FileNotFoundError:
                return self._json(404, {'error': 'RUN_NOT_FOUND'})
            except ValueError as exc:
                code = str(exc)
                return self._json(409, {'error': code if re.fullmatch('[A-Z_]+', code) else 'INVALID_REQUEST'})
            except Exception:
                return self._json(409, {'error': 'WORKBENCH_REQUEST_FAILED'})

    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    server.daemon_threads = True
    server.workbench_token = token
    return server


def main(root):
    parser = argparse.ArgumentParser(description='本机研究工作台')
    parser.add_argument('--port', type=int, default=8767)
    parser.add_argument('--enable-subscription', action='store_true', help='显示需要当次明确授权的订阅模式')
    args = parser.parse_args()
    with make_server(root, args.port, subscription_enabled=args.enable_subscription) as server:
        print(f'http://127.0.0.1:{server.server_port}/#token={server.workbench_token}', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
