"""Same-origin loopback entry for the local research workbench."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import secrets
from urllib.parse import urlsplit

from .archive import RunView, list_runs, run_title
from .jobs import Jobs
from .research import RESEARCH_ID, ResearchDesk
from .local_results import list_results
from .adaptive.engine import catalog as adaptive_runs
from finresearch.storage.session_store import UnsafeResume

ASSETS = {'/': ('index.html', 'text/html'), '/board.js': ('board.js', 'text/javascript'),
          '/workbench.js': ('workbench.js', 'text/javascript'), '/board.css': ('board.css', 'text/css'),
          '/source-page.js': ('source-page.js', 'text/javascript'), '/source-page.css': ('source-page.css', 'text/css'),
          '/report.js': ('report.js', 'text/javascript'), '/report.css': ('report.css', 'text/css'),
          '/index.html': ('index.html', 'text/html'), '/demo': ('demo.html', 'text/html'),
          '/demo.html': ('demo.html', 'text/html'), '/demo.js': ('demo.js', 'text/javascript'),
          '/demo-tree.js': ('demo-tree.js', 'text/javascript'),
          '/demo-detail.js': ('demo-detail.js', 'text/javascript'),
          '/demo.css': ('demo.css', 'text/css'), '/demo-detail.css': ('demo-detail.css', 'text/css'),
          '/wafer-cover.png': ('wafer-cover.png', 'image/png'),
          '/demo-mark.svg': ('demo-mark.svg', 'image/svg+xml'),
          '/research': ('research.html', 'text/html'), '/research.html': ('research.html', 'text/html'),
          '/research.js': ('research.js', 'text/javascript'), '/research-tree.js': ('research-tree.js', 'text/javascript'),
          '/research-map.js': ('research-map.js', 'text/javascript'),
          '/research-start.js': ('research-start.js', 'text/javascript'),
          '/research-skyline.svg': ('research-skyline.svg', 'image/svg+xml'),
          '/research-map.css': ('research-map.css', 'text/css'),
          '/research.css': ('research.css', 'text/css')}
RUN_ROUTE = r'([A-Za-z0-9][A-Za-z0-9_-]{0,99})'


def make_server(root, port=8767, *, token=None, subscription_enabled=False, candidate_subscription=None, market_sender=None):
    token = token or secrets.token_urlsafe(32)
    assets = root / 'docs/designs/context_pipeline/workflow-board'
    jobs = Jobs(root, subscription_enabled=subscription_enabled)
    research = ResearchDesk(root, subscription=candidate_subscription, market_sender=market_sender)
    subscription_preset = None
    if subscription_enabled:
        from .subscription import subscription_settings
        subscription_preset = subscription_settings()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _send(self, status, content, mime):
            self.send_response(status)
            self.send_header('Content-Type', mime + ('; charset=utf-8' if mime.startswith(('text/', 'application/json')) else ''))
            self.send_header('Content-Length', str(len(content)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy',
                             "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                             "style-src 'self'; img-src 'self' blob:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
            try:
                self.end_headers()
                self.wfile.write(content)
            except ConnectionError:
                # Navigating to a report can close an in-flight snapshot read.
                self.close_connection = True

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
            if path in ('/demo','/demo.html') or (path in ('/','/index.html') and not urlsplit(self.path).query):
                self.send_response(302)
                self.send_header('Location', '/research' if path.startswith('/demo') else '/research?history=all')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            if path in ASSETS:
                name, content_type = ASSETS[path]
                return self._send(200, (assets / name).read_bytes(), content_type)
            if re.fullmatch('/reports/' + RUN_ROUTE, path):
                return self._send(200, (assets / 'report.html').read_bytes(), 'text/html')
            if not self._authorized():
                return self._json(403, {'error': 'LOCAL_TOKEN_REQUIRED'})
            try:
                if path == '/api/research':
                    return self._json(200, {**research.options(), 'localRuns': list_results(root)+adaptive_runs(root)})
                current = re.fullmatch('/api/research/(' + RESEARCH_ID + ')', path)
                if current:
                    return self._json(200, research.snapshot(current[1]))
                preview = re.fullmatch('/api/research/(' + RESEARCH_ID + ')/preview/([a-f0-9]{64})', path)
                if preview:
                    live = research.live_plans.get(preview.groups())
                    if live is None:
                        return self._send(204, b'', 'text/plain')
                    return self._events(live)
                page = re.fullmatch('/api/runs/' + RUN_ROUTE + r'/pages/([a-f0-9]{64})/([1-9][0-9]{0,4})', path)
                if page:
                    from .sources import page_preview
                    try:
                        png = page_preview(root, page[1], page[2], int(page[3]))
                    except (FileNotFoundError, ImportError):
                        return self._json(404, {'error': 'PAGE_NOT_AVAILABLE'})
                    return self._send(200, png, 'image/png')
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
                research_action = re.fullmatch('/api/research/(' + RESEARCH_ID
                    + ')/(response|review-templates|requirements|reply|advance|example-step|protocol-review|subscription-step|recover-subscription)', path)
                # Model replies may include escaped JSON and per-company evidence declarations.
                limit = 2_000_000 if research_action or path == '/api/research' else 16_384
                if not 0 <= size <= limit or self.headers.get_content_type() != 'application/json':
                    return self._json(400, {'error': 'INVALID_REQUEST_BODY'})
                self.connection.settimeout(5)
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    return self._json(400, {'error': 'INVALID_REQUEST_BODY'})
                if path == '/api/research':
                    return self._json(200, research.create(body))
                if research_action:
                    return self._json(200, research.action(*research_action.groups(), body))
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
                if path.startswith('/api/research') and not re.fullmatch('[A-Z_]+', code):
                    # Pydantic's full string includes potentially long raw model input.
                    from pydantic import ValidationError
                    detail = ', '.join('.'.join(str(k) for k in err['loc']) + ' ' + err['msg']
                        for err in exc.errors(include_input=False)[:3]) if isinstance(exc, ValidationError) else code
                    return self._json(409, {'error': 'INVALID_RESEARCH_INPUT', 'message': detail[:400]})
                return self._json(409, {'error': code if re.fullmatch('[A-Z_]+', code) else 'INVALID_REQUEST'})
            except UnsafeResume:
                return self._json(409, {'error': 'RESEARCH_RESUME_REFUSED'})
            except Exception:
                return self._json(409, {'error': 'WORKBENCH_REQUEST_FAILED'})

    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    server.daemon_threads = True
    server.workbench_token = token
    return server


def main(root):
    parser = argparse.ArgumentParser(description='本机研究工作台')
    parser.add_argument('--port', type=int, default=8767)
    parser.add_argument('--enable-candidate-subscription', action='store_true', help='在研究页启用逐任务授权的 ChatGPT 订阅自主研究')
    parser.add_argument('--login-subscription', action='store_true', help='用官方授权页登录并获取订阅模型目录后退出')
    parser.add_argument('--enable-subscription', action='store_true', help='显示需要当次明确授权的订阅模式')
    parser.add_argument('--open-research', nargs='?', const='', metavar='RUN_ID',
                        help='在默认浏览器打开蓝白研究工作台，可指定任务名')
    args = parser.parse_args()
    if args.login_subscription:
        from integrations.chatgpt_subscription.account import AccountStore
        account = AccountStore()
        account.login()
        account.models('main')
        print('订阅已登录，模型目录已更新。')
        return
    if args.open_research and not re.fullmatch(RUN_ROUTE, args.open_research):
        parser.error('研究任务名只能使用字母、数字、连字符和下划线，最多 100 字符。')
    settings = {'subscription_enabled':args.enable_subscription}
    if args.enable_candidate_subscription:
        from .candidate_subscription import CandidateSubscription
        settings['candidate_subscription'] = CandidateSubscription()
    with make_server(root, args.port, **settings) as server:
        base = f'http://127.0.0.1:{server.server_port}'
        if args.open_research is not None:
            import webbrowser
            url = base + '/research' + ('?run=' + args.open_research if args.open_research else '')
            print(url, flush=True)
            if not webbrowser.open(url + '#token=' + server.workbench_token):
                raise RuntimeError('浏览器未打开，请重新启动工作台并使用终端给出的本机入口。')
        else:
            print(base + '/#token=' + server.workbench_token, flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
