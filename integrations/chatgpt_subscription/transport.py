"""Finite Responses/SSE transport. Never repairs financial content or retries."""
import asyncio
import hashlib
import json
import re
import time

import httpx

from .contracts import IntegrationError, SubscriptionConfig, encoded, digest


class StreamFailure(IntegrationError):
    def __init__(self, code, *, evidence=None, reliable=False):
        super().__init__(code)
        self.code = code
        self.evidence = evidence or {}
        self.reliable = reliable


def known_failure_usage(failure):
    responses=[failure.evidence.get('response')]
    responses.extend(e.get('response') for e in failure.evidence.get('events',[]) if isinstance(e,dict))
    for response in reversed(responses):
        usage=response.get('usage') if isinstance(response,dict) else None
        if (isinstance(usage,dict) and all(type(usage.get(k)) is int and usage[k]>=0
                for k in ('input_tokens','output_tokens','total_tokens'))
                and usage['total_tokens']==usage['input_tokens']+usage['output_tokens']):return usage
    return None


def safe_error_code(code,fallback):
    return code if isinstance(code,str) and re.fullmatch(r'[a-zA-Z0-9_.-]{1,100}',code) else fallback


def request_body(config, pending):
    config = SubscriptionConfig.model_validate(config)
    if pending.get('offline_repair_only'):
        raise IntegrationError('OFFLINE_REPAIR_MUST_NOT_BE_SENT')
    if pending['identity']['role'] not in ('PLANNER', 'ANALYSIS', 'WRITER', 'PROBE'):
        raise IntegrationError('UNSUPPORTED_MODEL_ROLE')
    messages = pending['messages']
    if (len(messages) != 2 or [m.get('role') for m in messages] != ['system', 'user']
            or any(type(m.get('content')) is not str for m in messages)):
        raise IntegrationError('UNSUPPORTED_MESSAGE_LAYOUT')
    body = {'model': config.model, 'instructions': messages[0]['content'],
        'input': [{'role': 'user', 'content': [{'type': 'input_text', 'text': messages[1]['content']}]}],
        'store': False, 'stream': True, 'reasoning': {'effort': config.reasoning_effort}}
    if config.service_tier is not None:
        body['service_tier'] = config.service_tier
    wire = encoded(body).encode('utf8')
    if len(wire) > config.maximum_wire_utf8_bytes:
        raise IntegrationError('FULL_API_REQUEST_EXCEEDS_BYTE_LIMIT_NO_TRUNCATION')
    return body


def completed_text(response):
    if not isinstance(response,dict):
        raise StreamFailure('FINAL_RESPONSE_SCHEMA_INVALID',reliable=True)
    if response.get('status') != 'completed':
        raise StreamFailure('RESPONSE_NOT_COMPLETED', evidence={'response': response}, reliable=True)
    texts = []
    for item in response.get('output', []):
        if not isinstance(item,dict):raise StreamFailure('FINAL_RESPONSE_SCHEMA_INVALID',reliable=True)
        if item.get('type') == 'reasoning':
            continue
        if item.get('type') != 'message' or item.get('role') != 'assistant' or item.get('status') != 'completed':
            raise StreamFailure('UNEXPECTED_OUTPUT_OR_TOOL', evidence={'response': response}, reliable=True)
        for content in item.get('content', []):
            if not isinstance(content,dict):raise StreamFailure('FINAL_RESPONSE_SCHEMA_INVALID',reliable=True)
            if content.get('type') != 'output_text' or not isinstance(content.get('text'), str):
                raise StreamFailure('REFUSAL_OR_UNSUPPORTED_CONTENT', evidence={'response': response}, reliable=True)
            texts.append(content['text'])
    # Multiple assistant messages are not an unambiguous single research reply.
    if len([x for x in response.get('output', []) if x.get('type') == 'message']) != 1:
        raise StreamFailure('AMBIGUOUS_FINAL_MESSAGE', evidence={'response': response}, reliable=True)
    text = ''.join(texts)
    if not text.strip():
        raise StreamFailure('EMPTY_FINAL_OUTPUT', evidence={'response': response}, reliable=True)
    usage = response.get('usage')
    if not isinstance(usage, dict) or any(type(usage.get(k)) is not int or usage[k] < 0
            for k in ('input_tokens', 'output_tokens', 'total_tokens')):
        raise StreamFailure('COMPLETED_USAGE_MISSING_OR_INVALID', evidence={'response': response}, reliable=True)
    if usage['total_tokens'] != usage['input_tokens'] + usage['output_tokens']:
        raise StreamFailure('USAGE_TOTAL_INCONSISTENT', evidence={'response': response}, reliable=True)
    return text


def consume_sse(chunks, *, maximum_bytes, deadline, check_cancelled=lambda: None,
                maximum_text_bytes=None, maximum_event_bytes=None, maximum_events=None,
                observe_event=None, observe_text=None):
    """Bound protocol traffic separately from the delivered UTF-8 answer."""
    pending, events, deltas = b'', [], []
    received = 0
    text_bytes = 0
    maximum_text_bytes = maximum_bytes if maximum_text_bytes is None else maximum_text_bytes
    maximum_event_bytes = maximum_bytes if maximum_event_bytes is None else maximum_event_bytes
    maximum_events = maximum_bytes if maximum_events is None else maximum_events
    if any(type(n) is not int or n <= 0 for n in
           (maximum_bytes, maximum_text_bytes, maximum_event_bytes, maximum_events)):
        raise IntegrationError('INVALID_STREAM_RESOURCE_LIMITS')
    terminal = None
    rejected_chunk = None

    def evidence():
        return {'events': events, 'partial_text': ''.join(deltas), 'received_bytes': received,
            'text_bytes': text_bytes, 'event_count': len(events),
            'pending_bytes': len(pending), 'pending_sha256': hashlib.sha256(pending).hexdigest(),
            'rejected_chunk': rejected_chunk,
            'limits': {'stream_bytes': maximum_bytes, 'text_bytes': maximum_text_bytes,
                'event_bytes': maximum_event_bytes, 'events': maximum_events}}

    def event(raw):
        nonlocal terminal, text_bytes
        if len(raw) > maximum_event_bytes:
            raise StreamFailure('SSE_EVENT_BYTE_LIMIT', evidence=evidence())
        data = []
        for line in raw.split(b'\n'):
            if line.startswith(b'data:'):
                data.append(line[5:].lstrip(b' '))
        if not data:
            return
        if terminal is not None:
            # A conventional end marker after the terminal event is harmless.
            if b'\n'.join(data) == b'[DONE]':
                return
            raise StreamFailure('EVENT_AFTER_TERMINAL', evidence=evidence(), reliable=True)
        try:
            value = json.loads(b'\n'.join(data).decode('utf8'))
        except (ValueError, UnicodeError):
            raise StreamFailure('MALFORMED_SSE_EVENT', evidence=evidence()) from None
        if not isinstance(value, dict) or not isinstance(value.get('type'), str):
            raise StreamFailure('MALFORMED_SSE_EVENT', evidence=evidence())
        if len(events) >= maximum_events:
            raise StreamFailure('SSE_EVENT_COUNT_LIMIT', evidence=evidence())
        events.append(value)
        kind = value['type']
        if observe_event is not None:
            observe_event(kind)
        if kind == 'response.output_text.delta':
            if type(value.get('delta')) is not str:
                raise StreamFailure('INVALID_TEXT_DELTA', evidence=evidence())
            text_bytes += len(value['delta'].encode('utf8'))
            if text_bytes > maximum_text_bytes:
                raise StreamFailure('OUTPUT_TEXT_BYTE_LIMIT', evidence=evidence())
            deltas.append(value['delta'])
            if observe_text is not None:
                observe_text(value['delta'])
        elif kind in ('response.completed', 'response.failed', 'response.incomplete', 'error'):
            terminal = value

    try:
        for chunk in chunks:
            check_cancelled()
            if time.monotonic() >= deadline:
                raise StreamFailure('STREAM_DEADLINE_EXCEEDED', evidence=evidence())
            if not isinstance(chunk, bytes):
                raise StreamFailure('STREAM_NOT_BYTES', evidence=evidence())
            received += len(chunk)
            if received > maximum_bytes:
                rejected_chunk = {'bytes': len(chunk), 'sha256': hashlib.sha256(chunk).hexdigest()}
                raise StreamFailure('RECEIVED_STREAM_BYTE_LIMIT', evidence=evidence())
            pending += chunk
            # CRLF may itself be split across chunks; normalize after combining.
            pending = pending.replace(b'\r\n', b'\n')
            while b'\n\n' in pending:
                raw, pending = pending.split(b'\n\n', 1)
                event(raw)
                if terminal is not None:
                    break
            if terminal is not None:
                pending=b''
                break  # The authoritative terminal event, not socket EOF, ends inference.
            if len(pending) > maximum_event_bytes:
                raise StreamFailure('SSE_EVENT_BYTE_LIMIT', evidence=evidence())
        if pending.strip():
            # EOF dispatch is valid SSE, but a truncated JSON event is not.
            event(pending)
    except StreamFailure:
        raise
    except Exception:
        raise StreamFailure('STREAM_INTERRUPTED', evidence=evidence()) from None
    if terminal is None:
        raise StreamFailure('NO_COMPLETED_TERMINAL_EVENT', evidence=evidence())
    if terminal['type'] != 'response.completed':
        response = terminal.get('response', {})
        error=response.get('error') if isinstance(response,dict) else None
        error=error or terminal.get('error')
        code=error.get('code') if isinstance(error,dict) else None
        raise StreamFailure(safe_error_code(code,terminal['type']), evidence=evidence(), reliable=True)
    response = terminal.get('response', {})
    try:
        text = completed_text(response)
    except StreamFailure as failure:
        failure.evidence = evidence()
        raise
    if len(text.encode('utf8')) > maximum_text_bytes:
        raise StreamFailure('FINAL_OUTPUT_EXCEEDS_BYTE_LIMIT', evidence=evidence(), reliable=True)
    if deltas and ''.join(deltas) != text:
        raise StreamFailure('DELTA_FINAL_TEXT_MISMATCH', evidence=evidence(), reliable=True)
    return {'raw_text': text, 'response': response, 'events': events,
        'usage': response['usage'], 'received_bytes': received, 'text_bytes': len(text.encode('utf8')),
        'event_count': len(events), 'response_sha256': digest(response)}


def send(config, body, token, *, maximum_bytes, deadline, check_cancelled=lambda: None, observe_output=None):
    """One POST with an absolute deadline across headers and every stream read.

    HTTP read timeouts alone restart after each read and cannot enforce the
    overall deadline. The private runner bounds async I/O without background
    workers, while keeping the public producer and SSE parser synchronous.
    """
    config = SubscriptionConfig.model_validate(config)
    check_cancelled()
    remaining = min(config.single_call_timeout_seconds, deadline - time.monotonic())
    if remaining <= 0:
        raise IntegrationError('NO_TIME_BEFORE_SEND')
    started = time.monotonic()
    trace = {'version': 'subscription-transport-diagnostics-1', 'http_status': None,
        'http_version': None, 'response_headers': {}, 'headers_ms': None,
             'first_byte_ms': None, 'last_byte_ms': None, 'first_event_ms': None,
             'first_output_text_ms': None,
        'last_event_ms': None, 'eof_ms': None, 'terminal_event': None,
        'end_reason': None, 'exception_kind': None, 'cleanup_errors': []}

    def elapsed():
        return round((time.monotonic() - started) * 1000, 3)

    def exception_kind(exc):
        # Do not persist exception messages, URLs, headers or arbitrary class names.
        if isinstance(exc, TimeoutError):
            return 'ABSOLUTE_DEADLINE' if time.monotonic() >= deadline else 'TIMEOUT'
        if isinstance(exc, httpx.TimeoutException):
            return 'HTTP_TIMEOUT'
        if isinstance(exc, httpx.ProtocolError):
            return 'HTTP_PROTOCOL_ERROR'
        if isinstance(exc, httpx.NetworkError):
            return 'HTTP_NETWORK_ERROR'
        return 'OTHER_ERROR'

    def observe_event(kind):
        now = elapsed()
        if trace['first_event_ms'] is None:
            trace['first_event_ms'] = now
        if kind == 'response.output_text.delta' and trace['first_output_text_ms'] is None:
            trace['first_output_text_ms'] = now
        trace['last_event_ms'] = now
        if kind in {'response.completed', 'response.failed', 'response.incomplete', 'error'}:
            trace['terminal_event'] = kind
        if kind != 'response.output_text.delta':
            notify(kind, None)

    def notify(kind, text):
        if observe_output is not None:
            try:
                observe_output(kind, text, lambda value: not token or token not in value)
            except Exception:
                pass  # A preview consumer must not affect the supplier receipt.

    def safe_headers(response):
        values = {}
        for name in ('x-request-id', 'content-type', 'content-length', 'content-encoding',
                     'transfer-encoding', 'date', 'retry-after'):
            value = response.headers.get(name)
            if value is not None:
                if token and token in value:
                    values[name] = '[REDACTED]'
                elif all(32 <= ord(c) < 127 for c in value):
                    values[name] = value[:256]
        return values

    try:
        with asyncio.Runner() as runner:
            client=httpx.AsyncClient(timeout=remaining,follow_redirects=False)
            response=None
            async def bounded(awaitable):
                left=deadline-time.monotonic()
                if left<=0:
                    awaitable.close() if hasattr(awaitable,'close') else None
                    raise TimeoutError()
                return await asyncio.wait_for(awaitable,timeout=left)
            try:
                request=client.build_request('POST',config.base_url+'/responses',
                    content=encoded(body).encode('utf8'),headers={'Authorization':'Bearer '+token,
                    'Content-Type':'application/json','Accept':'text/event-stream'})
                response=runner.run(bounded(client.send(request,stream=True)))
                trace.update(http_status=response.status_code, http_version=response.http_version,
                    response_headers=safe_headers(response), headers_ms=elapsed())
                iterator=response.aiter_bytes().__aiter__()
                def chunks():
                    while True:
                        check_cancelled()
                        try:
                            chunk = runner.run(bounded(iterator.__anext__()))
                        except StopAsyncIteration:
                            trace['eof_ms'] = elapsed()
                            return
                        except Exception as exc:
                            trace['exception_kind'] = exception_kind(exc)
                            raise
                        if chunk:
                            now = elapsed()
                            if trace['first_byte_ms'] is None:
                                trace['first_byte_ms'] = now
                            trace['last_byte_ms'] = now
                        yield chunk
                if response.status_code != 200:
                    content = b''
                    for part in chunks():
                        content += part
                        if len(content) > maximum_bytes or time.monotonic() >= deadline:
                            raise StreamFailure('HTTP_ERROR_BODY_INCOMPLETE')
                    try:
                        error = json.loads(content).get('error', {})
                        code = safe_error_code(error.get('code') if isinstance(error,dict) else None,'HTTP_'+str(response.status_code))
                    except ValueError:
                        code = 'HTTP_' + str(response.status_code)
                    raise StreamFailure(str(code), evidence={'http_status': response.status_code,
                        'request_id': trace['response_headers'].get('x-request-id')}, reliable=True)
                result = consume_sse(chunks(), maximum_bytes=config.maximum_stream_utf8_bytes,
                    maximum_text_bytes=maximum_bytes, maximum_event_bytes=config.maximum_event_utf8_bytes,
                    maximum_events=config.maximum_stream_events, deadline=deadline,
                    check_cancelled=check_cancelled, observe_event=observe_event,
                    observe_text=(lambda text: notify('response.output_text.delta', text)) if observe_output else None)
                trace.update(end_reason='COMPLETED', duration_ms=elapsed())
                result['transport'] = trace
                return result
            finally:
                # A close failure must not discard a completed receipt or replace
                # the original EOF/timeout evidence. No second request is sent.
                for close in ([response.aclose] if response is not None else []) + [client.aclose]:
                    try:
                        runner.run(close())
                    except Exception as exc:
                        trace['cleanup_errors'].append(exception_kind(exc))
    except StreamFailure as failure:
        if trace['http_status'] not in (None, 200):
            reason = 'HTTP_ERROR'
        elif trace['exception_kind']:
            reason = 'READ_OR_DEADLINE_ERROR'
        elif failure.code == 'NO_COMPLETED_TERMINAL_EVENT' and trace['eof_ms'] is not None:
            reason = 'HTTP_EOF_WITHOUT_TERMINAL'
        elif trace['terminal_event'] in {'response.failed', 'response.incomplete', 'error'}:
            reason = 'APPLICATION_FAILURE_TERMINAL'
        else:
            reason = 'SSE_VALIDATION_OR_LOCAL_LIMIT'
        trace.update(end_reason=reason, duration_ms=elapsed())
        failure.evidence = {**failure.evidence, 'transport': trace}
        raise
    except IntegrationError:
        raise
    except Exception as exc:
        # Never include HTTP client exceptions: they can contain credentials/URLs.
        trace.update(end_reason='HTTP_TRANSPORT_ERROR', exception_kind=exception_kind(exc), duration_ms=elapsed())
        raise StreamFailure('HTTP_TRANSPORT_UNKNOWN', evidence={'transport': trace}) from None
