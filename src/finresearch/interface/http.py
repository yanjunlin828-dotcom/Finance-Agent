"""Loopback JSON API; no frontend, subprocess workers or supplier connections."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import secrets
from urllib.parse import urlsplit

from .pipeline import ResearchPipeline
from finresearch.storage.local_paths import io_path
from finresearch.workflow.orchestration.context_profiles import DEFAULT_CONTEXT_PROFILE, profile_matrix


def run_path(root, name):
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,99}', name):
        raise ValueError('run must be a simple unique directory name')
    return io_path(root) / 'storage/pipeline_runs' / name


class PipelineApi:
    def __init__(self, root):
        self.root = io_path(root)

    def dispatch(self, method, path, body=None):
        if method == 'GET' and path == '/health':
            return {'workflow': 'CONTEXT_PIPELINE_OFFLINE_1', 'live_enabled': False}
        if method == 'GET' and path == '/profiles':
            return {'profiles': profile_matrix(), 'live_enabled': False}
        if method == 'POST' and path == '/runs':
            if not {'run', 'request', 'envelope'} <= set(body) or set(body) - {'run', 'request', 'envelope', 'profile', 'analysis_ingress', 'planning_ingress', 'public_filing_policy'}:
                raise ValueError('Expected run/request/envelope and optional profile, analysis_ingress, planning_ingress, public_filing_policy')
            pipeline = ResearchPipeline.create(self.root, run_path(self.root, body['run']), body['request'], body['envelope'],
                context_profile=body.get('profile', DEFAULT_CONTEXT_PROFILE), analysis_ingress=body.get('analysis_ingress'),
                planning_ingress=body.get('planning_ingress'), public_filing_policy=body.get('public_filing_policy'))
            return pipeline.advance()
        match = re.fullmatch(r'/runs/([A-Za-z0-9_-]+)/([a-z-]+)', path)
        if not match:
            raise ValueError('Unknown API route')
        name, action = match.groups()
        if method == 'GET' and action == 'archive':
            return ResearchPipeline.read_archive(self.root, run_path(self.root, name))
        if (method, action) not in {('GET', 'status'), ('POST', 'advance'), ('POST', 'response'),
                                     ('POST', 'requirements'), ('POST', 'reply'), ('POST', 'cancel'), ('POST', 'review-templates')}:
            raise ValueError('Unsupported API method/action')
        pipeline = ResearchPipeline.open(run_path(self.root, name))
        if action == 'status': return pipeline.status()
        if action == 'advance': return pipeline.advance()
        if action == 'cancel': return pipeline.cancel()
        if action == 'response':
            if set(body) != {'request_id', 'raw_text'}:
                raise ValueError('Expected request_id/raw_text')
            return pipeline.submit(body['request_id'], body['raw_text'])
        if action == 'requirements':
            if set(body) != {'company_id', 'declarations'}:
                raise ValueError('Expected company_id/declarations')
            return pipeline.register_requirements(body['company_id'], body['declarations'])
        if action == 'review-templates':
            if set(body) != {'profiles', 'expected_state_sha256'}:
                raise ValueError('Expected profiles/expected_state_sha256')
            return pipeline.review_templates(body['profiles'], expected_state_sha256=body['expected_state_sha256'])
        if set(body) != {'research', 'reply'} or type(body['research']) is not bool:
            raise ValueError('Expected research boolean and reply')
        return pipeline.reply(body['reply'], research=body['research'])


def make_server(root, port=8766, *, token=None):
    api = PipelineApi(root)
    token = token or secrets.token_urlsafe(32)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args): pass
        def _handle(self):
            host = f'127.0.0.1:{self.server.server_port}'
            allowed = {host, f'localhost:{self.server.server_port}'}
            origin = self.headers.get('Origin')
            if (self.headers.get('Host') not in allowed or origin is not None and origin not in {f'http://{h}' for h in allowed}
                    or self.headers.get('X-FinResearch-Token') != token):
                return self._send(403, {'error': 'LOCAL_TOKEN_REQUIRED'})
            try:
                body = None
                if self.command == 'POST':
                    if self.headers.get_content_type() != 'application/json':
                        raise ValueError('Content-Type must be application/json')
                    size = int(self.headers.get('Content-Length', '-1'))
                    if not 0 <= size <= 2_000_000:
                        return self._send(413, {'error': 'REQUEST_TOO_LARGE'})
                    self.connection.settimeout(10)
                    body = json.loads(self.rfile.read(size))
                    if not isinstance(body, dict): raise ValueError('JSON object required')
                value = api.dispatch(self.command, urlsplit(self.path).path, body)
                return self._send(200, value)
            except Exception as exc:
                return self._send(409, {'error': type(exc).__name__, 'message': str(exc)[:600]})
        def _send(self, status, value):
            data = json.dumps(value, ensure_ascii=False, default=str).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(data)
        do_GET = _handle
        do_POST = _handle
    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    server.daemon_threads = True
    server.api_token = token
    return server


def serve(root, port):
    server = make_server(root, port)
    print(json.dumps({'url': f'http://127.0.0.1:{server.server_port}', 'header': 'X-FinResearch-Token',
                      'token': server.api_token, 'live_enabled': False}), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
