#!/usr/bin/env python3
"""The gateway's rules (localmodels/gateway.py), tested against a pretend LM Studio on a random port: hold-and-resend across a
crash-shaped failure (LM Studio's words, a dropped connection, or a copy gone from the listing), 503 with Retry-After when
the resend fails too, a genuine 400 passed through, routing around a copy that is down or draining, a named copy that is
not there, nothing loaded, a hold that runs out, a program that hangs up while it waits or during the answer, people
before batches in the queue, a chunked request body, a route with a trailing slash, a model left down, and every API
LM Studio serves (OpenAI chat, Anthropic messages, OpenAI responses, its own): how each stream ends, its token counts, its errors. Nothing real is
loaded or unloaded. `localmodels check` runs it; so can you: python3 tests/test_gateway.py
"""
import fcntl, select, http.client, http.server, io, json, os, re, shutil, socket, subprocess, sys, tempfile, threading, time, urllib.error, urllib.request
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _sandbox  # noqa: E402  (first: the state folder, port, LM Studio and lms point into a temporary folder)
from _sandbox import until
from localmodels import admission, crashes, gateway, llmshare, recycle, sessions

F, F2 = 'test/family', 'test/family:2'
ok = []


def t(name, good, note=''):
    ok.append(bool(good)); print(f"  {'ok  ' if good else 'FAIL'} {name}" + (f': {note}' if note else ''))


SSE = {   # streams as LM Studio sends them: each ends with its own last event, none with [DONE] (only OpenAI's chat does)
    'anthropic': [('message_start', dict(type='message_start', message=dict(id='m', model=F, usage=dict(input_tokens=12, output_tokens=1)))),
                  ('content_block_delta', dict(type='content_block_delta', index=0, delta=dict(type='text_delta', text='OK'))),
                  ('message_delta', dict(type='message_delta', delta=dict(stop_reason='end_turn'), usage=dict(output_tokens=5))),
                  ('message_stop', dict(type='message_stop'))],
    'responses': [('response.created', dict(type='response.created', response=dict(id='r', model=F))),
                  ('response.output_text.delta', dict(type='response.output_text.delta', delta='OK')),
                  ('response.completed', dict(type='response.completed', response=dict(id='r', model=F, usage=dict(input_tokens=7, output_tokens=4))))],
    'native-sse': [('chat.start', dict(type='chat.start', model_instance_id=F)),
                   ('message.delta', dict(type='message.delta', content='OK')),
                   ('chat.end', dict(type='chat.end', result=dict(model_instance_id=F, stats=dict(input_tokens=9, total_output_tokens=6))))],
}
SSE['anthropic-cut'] = SSE['anthropic'][:2]
SSE['anthropic-error'] = SSE['anthropic'][:2] + [('error', dict(type='error', error=dict(type='api_error', message='The model has crashed')))]
OOM = 'RuntimeError: [METAL] Command buffer execution failed: Insufficient Memory (00000008:kIOGPUCommandBufferCallbackErrorOutOfMemory)'


class Fake(http.server.BaseHTTPRequestHandler):
    """A pretend LM Studio: answers by a plan ('ok', 'crash', 'bad', 'odd', 'slow', 'reset'), and remembers who asked, in order."""
    plan, seen, slow, on_odd, on_unload, hang = [], [], 3.0, None, None, 8.0
    lock = threading.Lock()
    gates = {}

    def log_message(self, *a): pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path.lower().endswith('/unload') and Fake.on_unload: Fake.on_unload(body)   # the instance leaves the listing
        with Fake.lock:
            what = Fake.plan.pop(0) if Fake.plan else 'ok'
            Fake.seen.append((body.get('model'), body.get('tag'), what))
        if what == 'reset':                                   # the server drops the connection before any answer
            try: self.connection.shutdown(socket.SHUT_RDWR)
            except OSError: pass
            self.close_connection = True; return
        if what == 'slow': time.sleep(Fake.slow)
        if what == 'gated': Fake.gates[body['tag']].wait(30)
        if what in ('hang', 'sse-hang', 'body-hang'):        # a stalled engine: nothing comes, then the door cuts the connection
            if what == 'sse-hang':
                self.send_response(200); self.send_header('Content-Type', 'text/event-stream'); self.end_headers()
                self.wfile.write(b'data: {"choices":[{"delta":{"content":"One"}}]}\n\n'); self.wfile.flush()
            elif what == 'body-hang':
                self.send_response(200); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', '100')
                self.end_headers(); self.wfile.flush()       # headers arrive; the body then stays silent
            end = time.time() + Fake.hang
            while time.time() < end:
                time.sleep(0.1)
                try:
                    if self.connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b'': break   # the door hung up
                except BlockingIOError: pass
                except OSError: break
            self.close_connection = True; return
        if what == 'sse-cut':                                 # a stream that breaks off after one chunk, no [DONE]
            self.send_response(200); self.send_header('Content-Type', 'text/event-stream'); self.end_headers()
            self.wfile.write(b'data: {"choices":[{"delta":{"content":"One"}}]}\n\n'); self.wfile.flush()
            try: self.connection.shutdown(socket.SHUT_RDWR)
            except OSError: pass
            self.close_connection = True; return
        if what in SSE:                                       # a whole stream in one of LM Studio's other formats
            self.send_response(200); self.send_header('Content-Type', 'text/event-stream'); self.end_headers()
            try:
                for ev, data in SSE[what]: self.wfile.write((f'event: {ev}\n' if ev else '').encode() + b'data: ' + json.dumps(data).encode() + b'\n\n')
                if what.endswith('-cut'): self.connection.shutdown(socket.SHUT_RDWR)
            except OSError: pass
            self.close_connection = True; return
        if what == 'native':                                  # LM Studio's own REST API: the counts are in stats
            out, code = json.dumps(dict(model_instance_id=body.get('model'), output=[dict(type='message', content='OK')], stats=dict(input_tokens=9, total_output_tokens=6))).encode(), 200
        elif what == 'crash':
            out, code = json.dumps(dict(error='Error: The model has crashed without additional information. (Exit code: null)')).encode(), 400
        elif what == 'channel':                               # the generation thread died; the instance is still listed
            out, code = json.dumps(dict(error='Error: Channel Error')).encode(), 400
        elif what in ('oom', 'oom500'):                       # the engine out of memory, as a 400 or a 500
            out, code = json.dumps(dict(error=OOM)).encode(), 400 if what == 'oom' else 500
        elif what == 'bad':
            out, code = json.dumps(dict(error=dict(message="Invalid 'messages': must be an array", type='invalid_request_error'))).encode(), 400
        elif what == 'odd':
            if Fake.on_odd: Fake.on_odd()                     # the copy dies as it answers, with words the door has not seen
            out, code = json.dumps(dict(error='something new')).encode(), 400
        elif what == 'replica-text':
            out, code = json.dumps(dict(model=F2, choices=[dict(message=dict(content=F2, tool_calls=[dict(function=dict(arguments=F2))]))])).encode(), 200
        elif what == 'large':
            out, code = json.dumps(dict(model=body.get('model'), choices=[dict(message=dict(content='x' * 2000))])).encode(), 200
        else:
            out, code = json.dumps(dict(model=body.get('model'), choices=[dict(message=dict(content='OK ' + str(body.get('tag'))))],
                                        usage=dict(prompt_tokens=3, completion_tokens=2))).encode(), 200
        try:
            self.send_response(code); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(out)))
            self.end_headers()
            if what == 'delayed-body': time.sleep(1.3)
            self.wfile.write(out[:-1] if what == 'short-body' else out)
        except OSError: pass                                  # the door hung up on us (its program left)


def transport_frames():
    cases = [('openai', b'data: [DONE]\r\n\r\n', 'done'),
             ('openai', b'data:[DONE]\r\r', 'done'),
             ('openai', b'\xef\xbb\xbfdata:[DONE]\n\n', 'done'),
             ('openai', b'data: [DONE]suffix\n\n', None),
             ('openai', b'data: [DONE]\n', None),
             ('native', b'event: chat.end\n\n', None),
             ('native', b'event: chat.end\ndata: {\n\n', None),
             ('responses', b'event: response.completed\ndata: {"type":"response.completed"}\n', None),
             ('responses', b'data: {"type":"message_stop"}\n\n', None),
             ('anthropic', b'event:message_stop\ndata: {"type":\ndata:"message_stop"}\n\n', 'message_stop')]
    for api, wire, expected in cases:
        frames = list(gateway.stream_lines(io.BytesIO(wire), api, None))
        t(f'{api} terminal frame {wire!r}', [term for _, _, term in frames if term] == ([expected] if expected else []))
        if wire.endswith((b'\n\n', b'\r\n\r\n')):
            t('unmodified frame bytes', b''.join(data for data, _, _ in frames) == wire)
    t('MCP approval resumes server execution without a fresh tool declaration',
      gateway.backend_tools('responses', dict(input=[dict(type='mcp_approval_response', approve=True)])))
    t('namespaced client functions need no backend replay restriction',
      not gateway.backend_tools('responses', dict(tools=[dict(type='namespace', tools=[dict(type='function')])])))
    with patch.object(gateway.peers, 'LinkConnection'):
        headers = {}
        gateway.Upstream('POST', '/v1/responses', b'{}', headers, base='http://peer', until=time.monotonic() + 0.3)
        t('the peer receives at most the unused admission budget', 0 < float(headers.get('X-Timeout', 0)) <= 0.3)


def clear_leases():
    """Every lease in the sandbox removed. A gateway thread may be writing one meanwhile: its temporary file can be renamed
    between the listing and the removal."""
    for f in os.listdir(llmshare.LEASES):
        try: os.remove(os.path.join(llmshare.LEASES, f))
        except FileNotFoundError: pass


def main():
    transport_frames()
    box = tempfile.mkdtemp(prefix='localmodels-doortest-')
    try: run(box, transport_only='--transport-only' in sys.argv)
    finally: shutil.rmtree(box, ignore_errors=True)
    t('no hub path points into the live state folder (tests/_sandbox.py)', not _sandbox.stray(), _sandbox.stray())
    print(f'{sum(ok)} of {len(ok)} ok')
    return 0 if all(ok) else 1


@patch.object(gateway.whois, 'peer_pid', lambda *a: 0)  # requests in this suite supply their own attribution
def run(box, transport_only=False):
    for name in ('SLOTS', 'LEASES', 'INFLIGHT'): setattr(llmshare, name, os.path.join(box, name.lower()))
    from localmodels import names as _names, peers as _peers           # never this Mac's live settings, names or peers
    llmshare.MODELS, _names.FILE = os.path.join(box, 'models.json'), os.path.join(box, 'names.json')   # (the repo's defaults apply)
    _peers.STATE, _peers.TOKEN_FILE = os.path.join(box, 'link.json'), os.path.join(box, 'peer-token')
    llmshare.REQUESTS, llmshare.WAITS = os.path.join(box, 'requests.jsonl'), os.path.join(box, 'waits.jsonl')
    crashes.STATE, crashes.RECORD, crashes.LOGS = os.path.join(box, 'keeper.json'), os.path.join(box, 'crashes.jsonl'), os.path.join(box, 'logs')
    crashes._seen_state.update(at=0.0, st={})
    row = lambda i: dict(id=i, key=F, state='IDLE', size='1 GB', bytes=2**30, context=4096, parallel=1)
    rows = [row(F), row(F2)]
    llmshare.loaded, llmshare.parallel_of, llmshare.read_ok = (_sandbox.listing(lambda fresh=False, force=False: list(rows))), (lambda m: 1), (lambda: True)
    llmshare.api_models = lambda timeout=3: {r['id']: 4096 for r in rows}
    llmshare._ps['good_at'] = time.time()                     # this gateway has had a model listing (the stub above is it)
    llmshare.settings = lambda: dict(families={F: dict(key=F, copies=2, context=4096, parallel=1, recycle=False)}, batch_at_once=2, headroom_gb=1)
    up = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Fake); threading.Thread(target=up.serve_forever, daemon=True).start()
    door = gateway.Server(('127.0.0.1', 0), gateway.Door); threading.Thread(target=door.serve_forever, daemon=True).start()
    gateway.UP, gateway.PORT = f'http://127.0.0.1:{up.server_address[1]}', door.server_address[1]
    url = f'http://localhost:{gateway.PORT}'

    def ask(model=F, tag=None, kind='test', timeout=60, path='/v1/chat/completions', headers=None, pad=0, max_tokens=None, messages=None):
        body = dict(model=model, messages=messages if messages is not None else [{'role': 'user', 'content': 'x' * pad}] if pad else [], tag=tag,
                    **({'max_tokens': max_tokens} if max_tokens else {}))
        req = urllib.request.Request(url + path, data=json.dumps(body).encode(),
                                     headers={'Content-Type': 'application/json', 'X-Project': 'local-models', 'X-Kind': kind, **(headers or {})})
        try: r = urllib.request.urlopen(req, timeout=timeout); return r.status, json.load(r), dict(r.headers)
        except urllib.error.HTTPError as e: return e.code, None, dict(e.headers)

    def rows_logged(n=1):
        time.sleep(0.4)
        lines = open(llmshare.REQUESTS).read().strip().split('\n')
        return [json.loads(l) for l in lines[-n:]]

    def plan(*what):
        with Fake.lock: Fake.plan[:] = list(what); Fake.seen.clear()

    def raw(model, tag, kind='batch', close_after=None, stream=False, path='/v1/chat/completions'):
        """A request sent by hand over a socket; close_after: hang up that many seconds later (a program giving up)."""
        s = socket.create_connection(('127.0.0.1', gateway.PORT))
        body = json.dumps(dict(model=model, messages=[], tag=tag, stream=stream)).encode()
        s.sendall(b'POST %s HTTP/1.0\r\nHost: localhost:%d\r\nX-Kind: %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n' % (path.encode(), gateway.PORT, kind.encode(), len(body)) + body)
        if close_after is not None: time.sleep(close_after); s.close(); return None
        return s

    try:
        for route, extra, failure in [('/api/v1/chat', dict(integrations=['mcp/tool']), 'reset'),
                                      ('/v1/responses', dict(tools=[dict(type='mcp')]), 'short-body')]:
            plan(failure, 'ok')
            req = urllib.request.Request(url + route, data=json.dumps(dict(model=F, **extra)).encode(),
                                         headers={'Content-Type': 'application/json'})
            try: urllib.request.urlopen(req, timeout=10); error = {}
            except urllib.error.HTTPError as e:
                error = json.load(e)['error']
                t('unknown outcomes suppress SDK retries', e.code == 422 and e.headers.get('x-should-retry') == 'false' and not e.headers.get('Retry-After'))
            t('a lost response from a backend tool is never replayed',
              isinstance(error, dict) and error.get('code') == 'outcome_unknown'
              and error.get('retryable') is False and len(Fake.seen) == 1)
        plan('reset', 'ok')
        req = urllib.request.Request(url + '/v1/responses', data=json.dumps(dict(model=F, tools=[dict(type='function', name='client')])).encode(),
                                     headers={'Content-Type': 'application/json'})
        with patch.object(gateway, 'RESEND_WAIT', 0):
            t('client-executed functions permit transport recovery', urllib.request.urlopen(req, timeout=10).status == 200 and len(Fake.seen) == 2)
        plan('reset', 'ok')
        t0 = time.monotonic()
        code, _, h = ask(headers={'X-Timeout': '0.8'})
        t('the original deadline also bounds crash recovery before a resend',
          code == 503 and time.monotonic() - t0 < 1.5 and len(Fake.seen) == 1 and h.get('X-Hub-Admission') != 'capacity')
        plan('slow')
        with patch.object(Fake, 'slow', 0.8):
            code, _, _ = ask(headers={'X-Timeout': '0.5'})
            t('a valid generation can complete after its admission deadline', code == 200)
        req = urllib.request.Request(url + '/api/v1/chat', data=json.dumps(dict(model=F, integrations=['mcp/tool'])).encode(),
                                     headers={'Content-Type': 'application/json'})
        upstream = gateway.Upstream
        attempts = []
        def refused_once(*args, **kwargs):
            attempts.append(1)
            if len(attempts) == 1: raise gateway.BeforeDispatch('connection refused')
            return upstream(*args, **kwargs)
        plan('ok')
        with patch.object(gateway, 'Upstream', refused_once), patch.object(gateway, 'start_lmstudio', return_value=True):
            t('a proven connect refusal may retry a backend tool', urllib.request.urlopen(req, timeout=10).status == 200 and len(Fake.seen) == 1)
        with patch.object(gateway, 'Upstream', side_effect=BrokenPipeError()) as send, patch.object(gateway, 'start_lmstudio') as start:
            try: urllib.request.urlopen(req, timeout=10); error = {}
            except urllib.error.HTTPError as e: error = json.load(e)['error']
            t('an ambiguous request write never restarts and resends', error.get('code') == 'outcome_unknown' and send.call_count == 1 and not start.called)
        plan('body-hang', 'ok')
        with patch.object(crashes, 'stalled_copies', side_effect=lambda model: {model} if Fake.seen else set()):
            try: urllib.request.urlopen(req, timeout=10); error = {}
            except urllib.error.HTTPError as e: error = json.load(e)['error']
            t('the watchdog never replays a tool whose body stalled', error.get('code') == 'outcome_unknown' and len(Fake.seen) == 1)
        req = urllib.request.Request(url + '/v1/responses', data=json.dumps(dict(model=F, tools=[dict(type='mcp')], stream=True)).encode(),
                                     headers={'Content-Type': 'application/json'})
        plan('sse-cut', 'ok')
        with urllib.request.urlopen(req, timeout=10) as response:
            frames = list(gateway.stream_lines(response, 'responses', None))
        error = frames[-1][1]
        t('a truncated backend tool stream ends with a nonretryable error event',
          frames[-1][2] == 'error' and error.get('code') == 'outcome_unknown' and error.get('retryable') is False and len(Fake.seen) == 1)
        plan('oom500', 'ok')
        forward = gateway.Door.forward
        def through_peer(handler, method, path, body, stream, rename=None, model=None, **kwargs):
            return forward(handler, method, path, body, stream, rename, model, peer=F + ' on test-peer')
        with patch.object(gateway.Door, 'forward', through_peer), patch.object(_peers.LINK, 'target', return_value=(gateway.UP, {})), \
                patch.object(_peers, 'LinkConnection', http.client.HTTPConnection), patch.object(_peers.LINK, 'failed') as failed:
            code, _, _ = ask()
            t('a peer HTTP error without an admission marker passes through once', code == 500 and len(Fake.seen) == 1 and not failed.called)
        if transport_only: return
        print("the door: a crash-shaped failure is held and resent")
        plan('crash', 'ok')
        code, r, h = ask(tag='a')
        row_ = rows_logged()[0]
        t('LM Studio says the model crashed: the request is sent again and answered', code == 200 and r and r['choices'][0]['message']['content'] == 'OK a'
          and [s[2] for s in Fake.seen] == ['crash', 'ok'], (code, Fake.seen))
        t('the log says it took two tries, in classified words', row_.get('tries') == 2 and row_.get('note') == 'LM Studio returned HTTP 400: model crashed', {k: row_.get(k) for k in ('tries', 'note', 'status')})
        plan('crash', 'crash')
        code, r, h = ask(tag='b')
        t('failing twice: 503 with Retry-After, never LM Studio\'s 400', code == 503 and h.get('Retry-After') == str(gateway.RETRY_AFTER), (code, h.get('Retry-After')))
        plan('channel', 'ok')
        code, r, h = ask(tag='e')
        row_ = rows_logged()[0]
        t('an engine failure (400 "Channel Error") while the instance is still listed is resent, never passed through',
          code == 200 and r and r['choices'][0]['message']['content'] == 'OK e' and [s[2] for s in Fake.seen] == ['channel', 'ok']
          and row_.get('tries') == 2 and row_.get('note') == 'LM Studio returned HTTP 400: engine failure (Channel Error)',
          (code, Fake.seen, {k: row_.get(k) for k in ('tries', 'note', 'status')}))
        for what, n in (('oom', 400), ('oom500', 500)):
            plan(what, 'ok')
            code, r, h = ask(tag='o' + what)
            row_ = rows_logged()[0]
            t(f'Metal out of memory ({n} "[METAL] Command buffer execution failed: Insufficient Memory (...OutOfMemory)") with the instance still listed: resent, never passed through',
              code == 200 and r and r['choices'][0]['message']['content'] == 'OK o' + what and [s[2] for s in Fake.seen] == [what, 'ok']
              and row_.get('tries') == 2 and row_.get('note') == f'LM Studio returned HTTP {n}: engine failure (Insufficient Memory)',
              (code, Fake.seen, {k: row_.get(k) for k in ('tries', 'note', 'status')}))
        t('the gateway and the crash classifier read one list of engine-failure words', not hasattr(gateway, 'ENGINE') and crashes.ENGINE.search(OOM)
          and crashes.engine_failure('Error: Channel Error') == 'Channel Error', crashes.engine_failure(OOM))
        plan('bad')
        code, r, h = ask(tag='c')
        t('a genuine 400 passes through once', code == 400 and len(Fake.seen) == 1, (code, Fake.seen))
        plan('short-body', 'ok')
        code, r, h = ask(tag='framing')
        t('a short fixed-length answer is retried before any bytes are sent', code == 200 and r.get('choices') and len(Fake.seen) == 2)
        plan('delayed-body')
        code, r, h = ask(tag='delayed')
        t('a valid body delayed after its headers is read on the original request', code == 200 and r.get('choices') and len(Fake.seen) == 1)
        plan('short-body')
        with patch.object(gateway, 'RESPONSE_BUFFER', 24):
            try: ask(tag='truncated-after-headers'); truncated = False
            except http.client.IncompleteRead: truncated = True
        t('after headers reach the client, an incomplete body closes the response and records a failure without a retry',
          truncated and len(Fake.seen) == 1 and rows_logged()[0].get('status') == 502)
        plan('reset', 'ok')
        code, r, h = ask(tag='r')
        row_ = rows_logged()[0]
        t('LM Studio drops the connection before answering: sent again, answered, no server start', code == 200 and row_.get('tries') == 2 and 'closed the connection' in (row_.get('note') or ''), (code, row_.get('note')))
        plan('odd', 'ok')
        Fake.on_odd = lambda: rows.pop(0) if rows and rows[0]['id'] == F else None
        code, r, h = ask(tag='s')
        Fake.on_odd = None
        row_ = rows_logged()[0]
        t('a 400 with unknown words from a copy that is gone from the listing: treated as a crash, answered by the other copy',
          code == 200 and Fake.seen[-1][0] == F2 and 'no longer listed' in (row_.get('note') or ''), (code, Fake.seen, row_.get('note')))
        rows.insert(0, row(F))

        print('the door: copies that are down, draining, missing or left down')
        plan()
        with crashes._state() as st: st['down'] = {F: dict(crashed=time.time(), models=[F], state='loading again')}
        code, r, h = ask(tag='d')
        row_ = rows_logged()[0]
        t('copy 1 down after a crash: copy 2 answers at once, and the answer names the model asked for',
          code == 200 and r['model'] == F and Fake.seen[0][0] == F2 and row_.get('copy') == F2 and not row_.get('held'), (code, r and r.get('model'), Fake.seen, row_.get('held')))
        with crashes._state() as st: st['down'] = {F: dict(crashed=time.time(), models=[F, F2], state='loading again')}
        got, t0 = {}, time.time()
        th = threading.Thread(target=lambda: got.update(zip(('code', 'r', 'h'), ask(tag='e')))); th.start()
        marks = until(lambda: [m for m in llmshare.inflight() if m.get('state') == 'held: reloading after a crash'], 15)   # held, then 2 s
        held_state = marks and marks[0].get('state')
        time.sleep(2)
        with crashes._state() as st: st['down'] = {}
        th.join(30)
        row_ = rows_logged()[0]
        t('both copies down: held until one is back, then answered', got.get('code') == 200 and held_state == 'held: reloading after a crash'
          and 2 <= row_.get('held', 0) < 8, (got.get('code'), held_state, row_.get('held')))
        old_hold, crashes.HOLD = crashes.HOLD, 2
        with crashes._state() as st: st['down'] = {F: dict(crashed=time.time(), models=[F, F2], state='loading again')}
        plan(); t0 = time.time()
        code, r, h = ask(tag='h')
        t('the hold runs out with nothing back: 503 with Retry-After, nothing forwarded', code == 503 and h.get('Retry-After') and 2 <= time.time() - t0 < 6 and not Fake.seen, (code, round(time.time() - t0, 1), Fake.seen))
        crashes.HOLD = old_hold
        with crashes._state() as st: st['down'] = {}
        with crashes._state() as st: st['recycle'] = dict(job=dict(copy=F, family=F, state='draining', since=time.time(), why='test'), last={}, fresh={}, retry_after=0)
        plan()
        code, r, h = ask(tag='f')
        t('copy 1 draining for a recycle: copy 2 answers', code == 200 and Fake.seen[0][0] == F2, Fake.seen)
        plan()
        code, r, h = ask(model=F, tag='f2')
        with crashes._state() as st: st['recycle'] = dict(job=dict(copy=F2, family=F, state='draining', since=time.time(), why='test'), last={}, fresh={}, retry_after=0)
        plan()
        code, r, h = ask(model=F2, tag='n')
        t('a request naming the copy that is draining goes to its sibling', code == 200 and Fake.seen[0][0] == F, Fake.seen)
        with crashes._state() as st: st['recycle'] = dict(job=None, last={}, fresh={}, retry_after=0)
        rows.pop(); plan()                                          # copy 2 not loaded
        code, r, h = ask(model=F2, tag='m')
        t('a request naming a copy that is not loaded goes to the family\'s loaded copy', code == 200 and Fake.seen[0][0] == F and r['model'] == F2, (code, Fake.seen, r and r.get('model')))
        with crashes._state() as st: st['down'] = {F: dict(crashed=time.time(), models=[F2], state='left down', why='test', since=time.time())}
        plan()
        code, r, h = ask(tag='l')
        t('a family left down but with a copy loaded: that copy answers', code == 200 and Fake.seen[0][0] == F, (code, Fake.seen))
        rows.clear(); plan()
        code, r, h = ask(tag='g')
        t('a model left down and nothing loaded: 503 at once, nothing forwarded (no stray just-in-time load)', code == 503 and h.get('Retry-After') == '600' and not Fake.seen, (code, Fake.seen))
        with crashes._state() as st: st['down'] = {}
        plan(); t0 = time.time()
        code, r, h = ask(tag='z')
        t('a family in the settings with nothing loaded and nothing on the way: 503 within a second, never the bare id',
          code == 503 and time.time() - t0 < 2 and not Fake.seen and 'no copy' in json.loads(urllib.request.urlopen(url + '/hub/health').read() and b'{}') if False else code == 503 and time.time() - t0 < 2 and not Fake.seen, (code, Fake.seen))
        llmshare._ps['good_at'] = 0.0; plan(); got = {}
        th = threading.Thread(target=lambda: got.update(r=ask(tag='w'))); th.start()
        held = until(lambda: [m for m in llmshare.inflight() if m.get('state') == 'held: waiting for the first model listing'], 10)
        rows.append(row(F)); llmshare._ps['good_at'] = time.time(); th.join(10)
        t('a gateway that has never had a model listing holds the request (up to 30 s) instead of answering 503, then answers',
          held and got.get('r') and got['r'][0] == 200, (held and held[0].get('state'), got.get('r') and got['r'][0]))
        rows.clear(); plan()
        code, r, h = ask(model='other/unknown', tag='u')
        t('an unknown model with no loaded instance is refused, never forwarded to LM Studio\'s just-in-time loader',
          code == 503 and not Fake.seen, (code, Fake.seen))
        code, _, _ = ask(model=None, tag='no-model')
        t('a generation request without a model is a 400, never inference against an arbitrary first loaded model', code == 400 and not Fake.seen)
        req = urllib.request.Request(url + '/v1/chat/completions', data=b'{not json', headers={'Content-Type': 'application/json'})
        try: urllib.request.urlopen(req, timeout=10); code = 200
        except urllib.error.HTTPError as e: code = e.code
        t('malformed generation JSON is a clean 400 without reaching the engine', code == 400 and not Fake.seen)
        rows[:] = [row(F), row(F2)]

        with llmshare.slot(F, wait=2):
            plan('replica-text')
            code, result, _ = ask()
            t('only the response model is renamed, including when the answer is exactly the replica id',
              code == 200 and result['model'] == F and result['choices'][0]['message'] == dict(content=F2, tool_calls=[dict(function=dict(arguments=F2))]))
            for route, event, meta in (('/v1/chat/completions', 'message_stop', dict(model=F2)),
                                       ('/v1/messages', 'message_start', dict(message=dict(model=F2))),
                                       ('/v1/responses', 'response.completed', dict(response=dict(model=F2))),
                                       ('/api/v1/chat', 'chat.end', dict(result=dict(model_instance_id=F2)))):
                payload = dict(meta, type=event, delta=dict(text=F2, arguments=F2))
                SSE['replica-sse'] = [(event, payload), ('message_stop', dict(type='message_stop'))]
                plan('replica-sse')
                with raw(F, 'replica', stream=True, path=route) as s, s.makefile('rb') as stream:
                    events = [json.loads(line[6:]) for line in stream if line.startswith(b'data: {')]
                key = next(iter(meta))
                wanted = F if key == 'model' else {next(iter(meta[key])): F}
                t(f'{route}: the stream names the requested model and keeps the replica id in generated fields',
                  events[0][key] == wanted and events[0]['delta'] == payload['delta'])

        print('the door: the queue and programs that leave')
        plan('gated', 'gated')
        Fake.gates = {f'slow{i}': threading.Event() for i in range(2)}
        ths = [threading.Thread(target=ask, kwargs=dict(tag=f'slow{i}', kind='batch')) for i in range(2)]
        for x in ths: x.start()
        assert until(lambda: len(Fake.seen) == 2, 10)
        threading.Thread(target=raw, args=(F, 'ghost'), kwargs=dict(close_after=0.5)).start()   # gives up while it waits
        t('a disconnected waiter leaves admission while all slots are still occupied',
          until(lambda: any(r.get('status') == 499 for r in llmshare.requests_log(1)), 10) and all(x.is_alive() for x in ths))
        from localmodels import batches, runs
        path = batches.GENERATION_ROUTES['/v1/chat/completions']
        pinned = {'X-Batch-Pin': batches.pin(_peers.fingerprint(rows[0])),
                  'X-Run-ID': runs.declare('local-models', 'eligible replicas')['run_id']}
        lost = []
        waiter = threading.Thread(target=lambda: lost.append(ask(tag='lost-replica', path=path, headers=pinned)))
        waiter.start()
        assert until(lambda: llmshare.waiting_here()['others'] == 1, 10)
        for r in rows: r['bytes'] += 1
        waiter.join(5)
        for r in rows: r['bytes'] -= 1
        t('a queued pinned request reports the loss of its eligible replicas without waiting for a slot timeout',
          lost and lost[0][0] == 503 and lost[0][2].get('Retry-After') and not any(s[1] == 'lost-replica' for s in Fake.seen))
        lost.clear()
        waiter = threading.Thread(target=lambda: lost.append(ask(tag='lost-ordinary')))
        waiter.start()
        assert until(lambda: llmshare.waiting_here()['others'] == 1, 10)
        saved = rows[:]; rows.clear()
        try: waiter.join(5)
        finally: rows.extend(saved)
        t('an ordinary waiter leaves admission when the last replica disappears',
          lost and lost[0][0] == 503 and not lost[0][2].get('X-Hub-Admission'))
        batch = threading.Thread(target=lambda: ask(tag='batch', kind='ask', path=path, headers=pinned)); batch.start()
        assert until(lambda: llmshare.waiting_here()['others'] == 1, 10)
        chat = threading.Thread(target=lambda: ask(tag='chat', kind='chat')); chat.start()
        assert until(lambda: llmshare.waiting_here()['people'] == 1, 10)
        Fake.gates['slow0'].set()
        assert until(lambda: any(s[1] == 'chat' for s in Fake.seen), 10)
        Fake.gates['slow1'].set()
        for x in ths + [batch, chat]: x.join(30)
        tags = [s_[1] for s_ in Fake.seen]
        ghost_rows = [r_ for r_ in rows_logged(7) if r_.get('status') == 499]
        t('a program that hung up while waiting is dropped, not sent', 'ghost' not in tags and len(ghost_rows) == 1 and 'client closed' in ghost_rows[0].get('note', ''), (tags, [g.get('note') for g in ghost_rows]))
        t('the chat request got the next free slot before the earlier pinned batch, even with an interactive header', tags.index('chat') < tags.index('batch'), tags)
        plan('slow'); Fake.slow = 8.0; t_leave = time.time()
        s = raw(F, 'leaver', kind='test')
        time.sleep(1.2); s.close()                                   # gives up during the answer, 6.8 s before LM Studio would finish it

        def let_go():
            f_, r_ = llmshare.busy_slots(), rows_logged()[0]
            return (not f_.get(llmshare._safe(F)) and r_.get('status') == 499 and 'during the response' in (r_.get('note') or '')) and (f_, r_)
        got_ = until(let_go, 5)
        freed, row_ = got_ or (llmshare.busy_slots(), rows_logged()[0])
        t('a program that hangs up during a long answer: the door hangs up on LM Studio, the slot is free within seconds',
          bool(got_), (freed, row_.get('status'), row_.get('note')))
        time.sleep(max(0, t_leave + Fake.slow + 0.5 - time.time())); Fake.slow = 3.0
        started = time.time(); plan('body-hang'); s = raw(F, 'body-leaver', kind='test'); time.sleep(1.2); s.close()
        left = until(lambda: next((r for r in llmshare.recent_requests(1, 1)
                                  if r.get('status') == 499 and 'during the response' in (r.get('note') or '')), None), 5)
        recent_left = [] if left else [(r.get('at'), r.get('status'), r.get('note')) for r in llmshare.recent_requests(5, 1)]
        t('a disconnect after response headers but before the non-streaming body also aborts upstream generation', bool(left), left or recent_left)
        plan('sse-hang')
        with raw(F, 'stream-leaver', kind='test', stream=True) as client:
            client.settimeout(5)
            prefix = b''
            while b'"One"' not in prefix:
                part = client.recv(4096)
                if not part: break
                prefix += part
        t('closing a silent HTTP/1.0 stream frees its prediction slot before the engine ends its response',
          b'"One"' in prefix and until(lambda: not llmshare.busy_slots() and not llmshare.inflight(), 4))
        gateway._live.clear()                              # isolate the next tests from this fixture's intentional two-minute idle lease
        clear_leases()
        plan('gated', 'gated')
        Fake.gates = {f'busy{i}': threading.Event() for i in range(2)}
        ths = [threading.Thread(target=ask, kwargs=dict(tag=f'busy{i}', kind='batch')) for i in range(2)]
        for x in ths: x.start()
        try:
            assert until(lambda: len(Fake.seen) == 2, 10)
            t0 = time.monotonic()
            code, r, h = ask(tag='budget', kind='batch', headers={'X-Timeout': '5', 'X-Step': 'queue deadline test'})
            took = time.monotonic() - t0
            row_ = until(lambda: next((r for r in llmshare.recent_requests(5, 1) if r.get('step') == 'queue deadline test'), None), 10) or {}
        finally:
            for gate in Fake.gates.values(): gate.set()
        for x in ths: x.join(30)
        try: kinds = [json.loads(l).get('kind') for l in open(llmshare.WAITS)]
        except OSError: kinds = []
        t('a 5 s client budget gets 503 with Retry-After before the deadline; nothing is forwarded and the row records the wait',
          code == 503 and h.get('Retry-After') and 4.4 <= took < 5 and 'budget' not in [s_[1] for s_ in Fake.seen] and row_.get('status') == 503 and 4.4 <= (row_.get('waited') or 0) < 5
          and h.get('X-Hub-Admission') == 'capacity' and 'slot timeout' in kinds, (code, round(took, 1), row_.get('waited'), kinds[-1:]))
        Fake.slow = 3.0

        print('the door: requests as programs send them')
        plan()
        s = socket.create_connection(('127.0.0.1', gateway.PORT))
        chunk = json.dumps(dict(model=F, messages=[], tag='chunked')).encode()
        s.sendall(b'POST /v1/chat/completions HTTP/1.0\r\nHost: localhost:%d\r\nX-Kind: test\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n' % gateway.PORT
                  + b'%x\r\n' % len(chunk[:10]) + chunk[:10] + b'\r\n' + b'%x\r\n' % len(chunk[10:]) + chunk[10:] + b'\r\n0\r\n\r\n')
        s.settimeout(30); data = b''
        while True:
            part = s.recv(65536)
            if not part: break
            data += part
        s.close()
        t('a chunked request body is read whole', data.startswith(b'HTTP/1.0 200') and b'OK chunked' in data and Fake.seen and Fake.seen[0][1] == 'chunked', data[:60])
        with patch.object(gateway, 'BODY_LIMIT', 16):
            plan()
            t('the fixed-length body limit is applied before forwarding', ask(tag='limit')[0] == 413 and not Fake.seen)
            handler = object.__new__(gateway.Door)
            for data, status in ((b'11\r\n', 413), (b'5\r\nabc', 400), (b'Z\r\n', 400)):
                handler.rfile = io.BytesIO(data)
                try: handler._chunks(); actual = 200
                except gateway.InputError as e: actual = e.status
                finally: handler._release_body()             # direct parser fixture: Door.any() normally supplies this finally
                t('the chunked reader rejects oversize and incomplete input without forwarding a prefix', actual == status)
        with socket.socket() as conn:
            handler = object.__new__(gateway.Door)
            handler.connection = conn; conn.settimeout(2)
            with patch.object(http.server.BaseHTTPRequestHandler, 'parse_request', lambda h: h.connection.gettimeout()):
                t('headers retain the idle deadline; generation has no upload deadline', handler.parse_request() == 2 and conn.gettimeout() is None)
            handler.headers = http.client.HTTPMessage()
            handler.headers['Content-Length'] = '1'
            with patch.object(handler, 'rfile', create=True) as reader:
                reader.read.side_effect = socket.timeout()
                try: handler._body(); status = 200
                except gateway.InputError as e: status = e.status
                finally: handler._release_body()
                t('a stalled upload receives a timeout and releases its deadline', status == 408 and conn.gettimeout() is None)
        plan()
        code, r, h = ask(tag='slash', path='/v1/chat/completions/')
        row_ = rows_logged()[0]
        t('a route with a trailing slash still takes a turn and is logged', code == 200 and row_.get('endpoint') == 'completions' and row_.get('status') == 200, (code, row_.get('endpoint')))
        plan('sse-cut'); crashes.WAKE.clear(); crashes._seen_state['nudged'] = 0   # the nudge is throttled to one in 5 s
        s = raw(F, 'cut', kind='test', stream=True); s.settimeout(30); data = b''
        while True:
            part = s.recv(65536)
            if not part: break
            data += part
        s.close()
        row_ = rows_logged()[0]
        t('a stream that breaks off ends with an error event and [DONE]; the row says cut; the keeper looks',
          b'"content":"One"' in data and b'stream truncated' in data and data.rstrip().endswith(b'data: [DONE]') and 'truncated' in (row_.get('note') or '') and crashes.WAKE.is_set(),
          (data[-120:], row_.get('note')))
        plan()
        code, r, h = ask(tag='caps', path='/v1/CHAT/completions')
        t('a route in uppercase takes a turn too', code == 200 and rows_logged()[0].get('endpoint') == 'completions', code)
        req = urllib.request.Request(url + '/v1/chat/completions', data=b'{}', headers={'Content-Type': 'application/json', 'Origin': 'http://localhost:3000'})
        try: urllib.request.urlopen(req, timeout=5); code = 200
        except urllib.error.HTTPError as e: code = e.code
        t("a web page from another local port is refused", code == 403, code)

        def get(path, site=None, mode=None, dest=None):
            h = {k: v for k, v in (('Sec-Fetch-Site', site), ('Sec-Fetch-Mode', mode), ('Sec-Fetch-Dest', dest)) if v}
            try: return urllib.request.urlopen(urllib.request.Request(url + path, headers=h), timeout=10).status
            except urllib.error.HTTPError as e: return e.code
        codes = [get(p, 'cross-site', 'no-cors', d) for p, d in (('/hub/errors?minutes=x', 'image'), ('/v1/models', 'script'), ('/favicon.png', 'image'))]
        t("a browser's cross-site GET, which carries no Origin (an <img>, a <script>), is refused", codes == [403, 403, 403], codes)
        t('so is a page on another local port (same-site), and the dashboard framed by another site',
          (get('/hub/health', 'same-site', 'no-cors', 'script'), get('/', 'cross-site', 'navigate', 'iframe')) == (403, 403))
        t('a link from another site opens the dashboard; a navigation from another site to any other route is refused',
          (get('/', 'cross-site', 'navigate', 'document'), get('/hub/errors?minutes=x', 'cross-site', 'navigate', 'document')) == (200, 403))
        codes = (get('/hub/health', 'same-origin', 'cors', 'empty'), get('/', 'none', 'navigate', 'document'), get('/hub/health'))
        t("the dashboard's own requests (same-origin), an address typed in (none) and a program (no such header) are served", codes == (200, 200, 200), codes)
        from localmodels import web
        real_run = web.subprocess.run
        try:
            seen = []
            for out, code in (('5\n', 0), ('', 1), ('x\n', 0)):    # Purple; no key (Multicolor: blue); unreadable
                web.subprocess.run = lambda *a, **k: web.subprocess.CompletedProcess(a, code, out, '')
                seen.append(web.accent())
        finally: web.subprocess.run = real_run
        t("/hub/accent: the Mac's accent as System Settings stores it; no key or an unreadable one is Multicolor's blue",
          seen == [dict(name='Purple', color='#953d96'), dict(name='Multicolor', color='#007aff'), dict(name='Multicolor', color='#007aff')]
          and get('/hub/accent') == 200, seen)
        from localmodels import errors
        codes = [get(p) for p in ('/hub/errors?minutes=x', '/hub/history?minutes=x', '/hub/recent?n=x')]
        t('a window or a count that is not a number falls back to the default: answered, and nothing recorded as an error',
          codes == [200, 200, 200] and not [r for r in errors.recent(5) if r['where'].startswith('GET /hub/')], (codes, errors.recent(5)[:1]))
        from localmodels import names
        names.set_present(5, [])
        try:
            raw_errors = json.load(urllib.request.urlopen(url + '/hub/errors', timeout=10))
            raw_status = json.load(urllib.request.urlopen(url + '/hub/status', timeout=10))
            t('presentation mode covers raw error and status endpoints too, not only the rendered dashboard',
              raw_errors == dict(errors=[], presenting=True) and '"session"' not in json.dumps(raw_status)
              and 'host_session' not in json.dumps(raw_status) and raw_status['leases'] and 'lately' not in json.dumps(raw_status), (raw_errors, list(raw_status)))
        finally: names.present_off()
        held = lambda: (len(os.listdir(llmshare.INFLIGHT)) if os.path.isdir(llmshare.INFLIGHT) else 0, sum(e['n'] for e in gateway._live.values()))
        def held_detail():
            marks = []
            for f in os.listdir(llmshare.INFLIGHT) if os.path.isdir(llmshare.INFLIGHT) else []:
                try: marks.append(json.load(open(os.path.join(llmshare.INFLIGHT, f))))
                except (OSError, ValueError): marks.append(dict(file=f))
            return held(), marks
        plan(); time.sleep(0.3)
        code, r, h = ask(tag='inf', max_tokens=1e999)
        cleaned = until(lambda: held() == (0, 0), 5)
        if not cleaned:
            import faulthandler; faulthandler.dump_traceback()
        t('a request whose max_tokens is not finite (1e999) is answered, and leaves no marker or lease count behind', code == 200 and cleaned, (code, held_detail()))
        real_est, admission.estimate = admission.estimate, lambda *a, **k: 1 / 0
        try: code, r, h = ask(tag='broken')
        finally: admission.estimate = real_est
        time.sleep(0.3)
        t('a request that fails before it is sent (its estimate raises) answers 500 and leaves no marker or lease count', code == 500 and held() == (0, 0), (code, held_detail()))
        req = urllib.request.Request(url + '/api/v1/models/Unload', data=json.dumps(dict(instance_id=F2, model='other/x')).encode(), headers={'Content-Type': 'application/json'})
        ps_ok, llmshare._ps['ok'] = llmshare._ps['ok'], True
        plan()
        with llmshare.lease('someone', [F2], 'batch'):
            llmshare._write(os.path.join(llmshare.LEASES, 'someone-1-1.json'), dict(v=2, project='someone', pid=1, models=[F2], kind='batch', since=time.time(), beat=time.time()))
            try: urllib.request.urlopen(req, timeout=5); code = 200
            except urllib.error.HTTPError as e: code, reason = e.code, json.load(e)['error']
        t('an unload naming a leased copy is refused for that project before reaching LM Studio', code == 409 and 'someone' in reason and not Fake.seen)
        clear_leases()   # no run uses the models now (this suite's own leases too)
        plan(); saved_rows = list(rows); rows[:] = [row(F), row(F2)]
        with crashes._state() as st: st.setdefault('seen', {})[F2] = dict(loaded=True, since=time.time() - 60, at=time.time())
        during = {}
        def unload_while_admitting(body):
            during['gateway'] = ask(tag='during-swap')[0]
            # A separate llmshare client tries a local slot after the blocker check but before the instance disappears.
            rc = subprocess.run([sys.executable, '-c', 'import sys; from localmodels import llmshare as L; sys.exit(L._take_slot(sys.argv[1]) is not None)', F2], timeout=5)
            during['direct'] = rc.returncode
            rows[:] = [r for r in rows if r['id'] != body.get('instance_id')]
        Fake.on_unload = unload_while_admitting
        req = urllib.request.Request(url + '/api/v1/models/unload', data=json.dumps(dict(instance_id=F2)).encode(), headers={'Content-Type': 'application/json'})
        with llmshare.slot(F2, wait=2):
            try: urllib.request.urlopen(req, timeout=5); reason = ''
            except urllib.error.HTTPError as e: reason = json.load(e)['error']
        t('a slot acquired first blocks the HTTP swap, even without a lease', 'slot' in reason and not Fake.seen)
        try: code = urllib.request.urlopen(req, timeout=5).status
        except urllib.error.HTTPError as e: code = e.code
        finally: llmshare._ps['ok'] = ps_ok
        for _ in range(20):                                  # the door marks it after it has answered the program
            st = crashes._read(fresh=True)
            if not (st.get('seen') or {}).get(F2, {}).get('loaded'): break
            time.sleep(0.1)
        t('an unload sent through the door: the instance it took is marked unloaded on purpose (LM Studio logs no unload line for it), never read as a crash',
          code == 200 and not (st.get('seen') or {}).get(F2, {}).get('loaded') and F2 not in (st.get('missing') or {}), (code, (st.get('seen') or {}).get(F2)))
        t('a swap reserved first excludes both HTTP and cross-process slot admission through the unload',
          during == dict(gateway=503, direct=0) and 'during-swap' not in [s[1] for s in Fake.seen], during)
        Fake.on_unload = None; rows[:] = saved_rows

        # Run the adoption between forwarding the request and returning its answer.
        old, new = os.getppid(), os.getpid()
        with patch.dict(os.environ, LOCALMODELS_SUPERVISOR=str(old)), patch.object(door, 'link', True), \
             patch.object(door, 'hosts', {f'localhost:{gateway.PORT}'}, create=True), patch.object(_peers, 'token_ok', return_value=True):
            path = llmshare.hub_lease_path('adopted', new, 'front')
            wait = gateway.Upstream.wait
            def adopt(up):
                gateway.rekey(old, new)
                during['lease'] = gateway._live[path]['n']
                return wait(up)
            with patch.object(gateway.Upstream, 'wait', adopt):
                plan()
                code, _, _ = ask(tag='adoption', headers={'X-Project': 'adopted', 'X-Hub-From': 'front'})
            t('a peer request spanning adoption completes and releases its new holder’s count',
              code == 200 and during.get('lease') == 1 and until(lambda: gateway._live[path]['n'] == 0, 2))
            # end_lease writes the final heartbeat under this lock just after decrementing the count.
            with gateway._lock, patch.object(llmshare, 'STALE', 0): llmshare.leases()
            t('the adopted lease ages out after the last request', not os.path.exists(path))

        plan()
        code, r, h = ask(tag='run', headers={'X-Project': 'run-header-check', 'X-Run': 'report', 'X-Run-Total': '420', 'X-Run-Done': '17', 'X-Step': 'extract 18 of 420'})
        row_ = until(lambda: next((r for r in llmshare.recent_requests(5, 1) if r.get('project') == 'run-header-check'), None), 10) or {}
        t('the run headers are logged with the request (name, total, done), never anything else about it',
          code == 200 and (row_.get('run'), row_.get('run_total'), row_.get('run_done'), row_.get('step')) == ('report', 420, 17, 'extract 18 of 420'),
          (code, {k: row_.get(k) for k in ('run', 'run_total', 'run_done')}))
        plan('slow'); Fake.slow = 2.0
        th = threading.Thread(target=ask, kwargs=dict(tag='runlive', headers={'X-Run': 'report', 'X-Run-Total': '420', 'X-Run-Done': '18'})); th.start()
        live = until(lambda: [f for f in llmshare.inflight() if f.get('run') == 'report'], 10)
        th.join(30); Fake.slow = 3.0
        t('a request in flight carries its run too, so the dash moves on at once', live and live[0].get('run_done') == 18, live)

        print('the door: a run in phases, its plan declared (POST /hub/runs) and each request counted in its phase')
        from localmodels import runs
        runs.PLANS = os.path.join(box, 'runs')
        def runs_post(body, headers=None):
            req = urllib.request.Request(url + '/hub/runs', data=json.dumps(body).encode(), headers={'Content-Type': 'application/json', **(headers or {})})
            try: r = urllib.request.urlopen(req, timeout=10); return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b'{}')
        code, body = runs_post({'run': 'survey', 'phases': [{'name': 'B', 'items': 3}, {'name': 'C', 'items': 2}]}, {'X-Project': 'local-models'})
        t('a plan declared: 200, and the plan as stored, its phases in order', code == 200 and [p['name'] for p in body['plan']['phases']] == ['B', 'C']
          and body['plan']['project'] == 'local-models', (code, body))
        declared_at = body['plan']['since']
        code, body = runs_post({'run': 'survey', 'phases': [{'name': 'B', 'items': 'three'}]}, {'X-Project': 'local-models'})
        t('a plan the hub cannot take: 400 with the reason', code == 400 and 'whole number' in body.get('error', ''), (code, body))
        plan()
        code, r, h = ask(tag='phase', headers={'X-Run': 'survey', 'X-Phase': 'B', 'X-Phase-Total': '3', 'X-Phase-Done': '1'})
        row_ = until(lambda: next((r for r in llmshare.recent_requests(5, 1) if r.get('run') == 'survey'), None), 10) or {}
        t('the phase headers and exact request start are logged', code == 200 and declared_at <= row_.get('since', 0) <= row_.get('at', 0)
          and (row_.get('phase'), row_.get('phase_total'), row_.get('phase_done')) == ('B', 3, 1), row_)
        got = json.loads(urllib.request.urlopen(url + '/hub/runs', timeout=10).read())
        mine = [g for g in got.get('runs', []) if g.get('name') == 'survey']
        t('GET /hub/runs: the run with its phases, B at work and C waiting', mine and [(p['name'], p['state']) for p in mine[0]['phases']] == [('B', 'running'), ('C', 'waiting')]
          and (mine[0]['done'], mine[0]['total']) == (1, 5), mine)

        print('the door: maintenance, announced and on')
        from localmodels import maint
        maint.FILE = os.path.join(box, 'maintenance.json')
        maint.announce(start=time.time() + 600, minutes=30, why='updating LM Studio')
        plan()
        code, r, h = ask(tag='announced')
        t('announced: requests are answered, and every answer carries the notice', code == 200 and (h.get('X-Hub-Maintenance') or '').startswith('announced'), h.get('X-Hub-Maintenance'))
        plan('slow'); Fake.slow = 3.0
        got = {}
        th = threading.Thread(target=lambda: got.update(zip(('code', 'r', 'h'), ask(tag='inflight')))); th.start()
        time.sleep(1.0)
        maint.begin()
        th.join(30)
        t('a request being answered when maintenance starts finishes', got.get('code') == 200, got.get('code'))
        plan()
        code, r, h = ask(tag='during')
        ra = int(h.get('Retry-After') or 0)
        t('on: a new request gets 503 with Retry-After to the end and the notice, nothing forwarded',
          code == 503 and 1700 <= ra <= 1800 and h.get('X-Hub-Maintenance', '').startswith('on') and not Fake.seen, (code, ra, h.get('X-Hub-Maintenance'), Fake.seen))
        req = urllib.request.Request(url + '/v1/messages', data=json.dumps(dict(model=F, messages=[])).encode(), headers={'Content-Type': 'application/json', 'X-Kind': 'test'})
        try: urllib.request.urlopen(req, timeout=10); code, err = 200, {}
        except urllib.error.HTTPError as e: code, err = e.code, json.loads(e.read() or b'{}')
        t("on, Anthropic's API: overloaded_error in words that name the maintenance", code == 503 and err.get('error', {}).get('type') == 'overloaded_error' and 'maintenance' in err['error'].get('message', ''), err)
        health = json.loads(urllib.request.urlopen(url + '/hub/health', timeout=5).read())
        t('the health page says it too', (health.get('maintenance') or {}).get('phase') == 'on', health.get('maintenance'))
        was = gateway._start['at']
        t("on: the door never starts LM Studio's server (the person is working on it)", gateway.start_lmstudio('test') is False and gateway._start['at'] == was)
        maint.end()
        plan()
        code, r, h = ask(tag='after')
        t('off: answered again, no notice', code == 200 and not h.get('X-Hub-Maintenance'), (code, h.get('X-Hub-Maintenance')))
        plan('slow', 'slow'); Fake.slow = 4.0
        ths = [threading.Thread(target=ask, kwargs=dict(tag=f'fill{i}', kind='batch')) for i in range(2)]
        for x in ths: x.start()
        time.sleep(0.8)
        got = {}
        th = threading.Thread(target=lambda: got.update(zip(('code', 'r', 'h'), ask(tag='queued', kind='batch')))); th.start()
        time.sleep(0.8)
        maint.announce(start=time.time() - 1, minutes=10, why='test')
        for x in ths + [th]: x.join(30)
        maint.end(); Fake.slow = 3.0
        t('a request still waiting for its turn when maintenance starts is refused at its turn, never sent',
          got.get('code') == 503 and 'queued' not in [s_[1] for s_ in Fake.seen], (got.get('code'), Fake.seen))

        print('the door: a run paused (POST /hub/pause) and resumed (POST /hub/resume)')
        from localmodels import runs

        def hub_call(route, body):
            try: r = urllib.request.urlopen(urllib.request.Request(url + route, data=json.dumps(body).encode(), headers={'Content-Type': 'application/json'}), timeout=10); return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b'{}')
        RUN = {'X-Run': 'pausetest', 'X-Run-Total': '10', 'X-Run-Done': '1'}
        identity = runs_post({'project': 'local-models', 'run': 'generation'})[1]['plan']['run_id']
        selector = {'run_id': identity}
        def inspect_run():
            return json.loads(urllib.request.urlopen(url + '/hub/runs?run_id=' + identity).read())
        plan()
        code, _, hdr = ask(tag='identified', headers={'X-Run-ID': identity, 'X-Run-Done': '2', 'X-Run-Total': '7'})
        t('ID-only inference is attributed to the declared generation', code == 200 and hdr.get('X-Run-ID') == identity
          and rows_logged()[0].get('run_id') == identity and inspect_run()['done'] == 2)
        t('a different project cannot control a generation', hub_call('/hub/pause', dict(selector, project='different'))[0] >= 400)
        for bad in (dict(project='local-models', key=''), dict(project='local-models', run=''),
                    dict(project='different', key=runs.pause_key('local-models')), dict(selector, key='different')):
            t('an invalid or conflicting control cannot pause a wider scope',
              hub_call('/hub/pause', bad)[0] >= 400 and not runs.pauses(), bad)
        t('ID pause is visible immediately', hub_call('/hub/pause', dict(selector, why='operator hold'))[0] == 200
          and inspect_run()['blockers'][0]['reason'] == 'operator hold')
        t('ID resume removes the blocker', hub_call('/hub/resume', selector)[0] == 200 and not inspect_run()['blockers'])
        from localmodels import cli
        import contextlib
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = cli.pause_cmd('inspect', ['--run-id', identity])
        t('CLI reads the same generation and progress', result == 0 and json.loads(output.getvalue())['done'] == 2)
        t('an invalid end flag cannot close a run', runs_post(dict(selector, project='local-models', end='false'))[0] == 400
          and not inspect_run()['ended'])
        take = llmshare._take_fitting
        def end_at_grant(*args):
            held, copy = take(*args)
            if held is not None:
                runs.declare('local-models', 'generation', end=True, run_id=identity)
            return held, copy
        plan()
        with patch.object(llmshare, '_take_fitting', end_at_grant):
            t('an end committed at slot reservation prevents dispatch and releases the slot',
              ask(tag='ended-at-grant', headers={'X-Run-ID': identity})[0] == 400 and not Fake.seen and not llmshare.busy_slots())
        successor = runs_post({'project': 'local-models', 'run': 'generation'})[1]['plan']['run_id']
        t('control of an old ID cannot affect its successor', successor != identity and hub_call('/hub/pause', selector)[0] >= 400)
        t('inference and plan updates reject an old ID', ask(tag='stale', headers={'X-Run-ID': identity})[0] == 400
          and runs_post(dict(selector, project='local-models', run='generation', end=True))[0] == 400)
        code, body = hub_call('/hub/pause', {'project': 'local-models', 'run': 'pausetest', 'why': 'test'})
        t('pause: 200, and the record names the project and the run', code == 200 and (runs.paused_for('local-models', 'pausetest') or {}).get('run') == 'pausetest', (code, body))
        plan()
        t0_ = time.time()
        code, r, h = ask(tag='paused-budget', kind='batch', headers=dict(RUN, **{'X-Timeout': '5'}))
        t("a paused run's request waits, never forwarded; when the program's own budget (X-Timeout) runs out: 503 \"run paused\" with Retry-After",
          code == 503 and int(h.get('Retry-After') or 0) == runs.PAUSE_RETRY and time.time() - t0_ >= 4 and 'paused-budget' not in [s_[1] for s_ in Fake.seen],
          (code, h.get('Retry-After'), round(time.time() - t0_, 1), Fake.seen))
        code, r, h = ask(tag='other-run', kind='batch', headers={'X-Run': 'another', 'X-Run-Total': '3', 'X-Run-Done': '0'})
        t('another run of the same project is answered while that one is paused', code == 200, code)
        got = {}
        th = threading.Thread(target=lambda: got.update(zip(('code', 'r', 'h'), ask(tag='held', kind='batch', headers=RUN, timeout=60)))); th.start()
        end = time.time() + 10
        held = []
        while time.time() < end and not held:
            time.sleep(0.2); held = [m for m in llmshare.inflight() if m.get('state') == 'paused']
        snap = json.loads(urllib.request.urlopen(url + '/hub/snapshot', timeout=10).read())
        mine = [u for u in snap.get('users') or [] if (u.get('paused') or {}).get('key')]
        t('held: its mark says paused (not queued, so no one waits behind it), and the snapshot shows the run paused with its request held',
          held and not llmshare.waiting().get('others') and mine and mine[0].get('held') == 1 and any(p.get('held') == 1 for p in snap.get('paused') or []),
          (held, llmshare.waiting(), [(u.get('project'), u.get('paused'), u.get('held')) for u in snap.get('users') or []], snap.get('paused')))
        listed = json.loads(urllib.request.urlopen(url + '/hub/runs', timeout=10).read())
        mine_run = next((g for g in listed.get('runs') or [] if g.get('project') == 'local-models' and g.get('name') == 'pausetest'), {})
        t('GET /hub/runs, where a program reads its own run: the run says it is paused (since when, its scope, its requests held), '
          'and every pause in force is listed, so a client can tell paused from stuck',
          (mine_run.get('paused') or {}).get('scope') == 'run' and (mine_run.get('paused') or {}).get('held') == 1 and (mine_run.get('paused') or {}).get('at')
          and any(p.get('run') == 'pausetest' and p.get('held') == 1 for p in listed.get('paused') or [])
          and all(not g.get('paused') for g in listed.get('runs') or [] if g.get('name') != 'pausetest'),
          ([(g.get('project'), g.get('name'), g.get('kind'), g.get('paused')) for g in listed.get('runs') or []], listed.get('paused')))
        key = mine[0]['paused']['key'] if mine else None       # a paused row's button resumes the pause that holds it
        tickets = []
        def compare_ticket(ticket):
            marks = [m for m in llmshare.inflight() if m.get('run') == 'pausetest' and m.get('cands')]
            if marks: tickets.append((ticket, llmshare._mark_key(marks[0]), marks[0]['since']))
            return set()
        with gateway._body_budget['lock']: held_bytes = gateway._body_budget['n']
        with patch.object(llmshare, '_ahead_elsewhere', compare_ticket), patch.object(gateway, 'MAX_CONNECTIONS', 2), \
                patch.object(gateway, 'OPERATOR_CONNECTIONS', 1), patch.object(gateway, 'BODY_BUDGET', held_bytes + gateway.OPERATOR_BODY_BYTES):
            extra, _, headers = ask(tag='ordinary-capacity')
            t('a held request can use the last ordinary connection; status and resume retain capacity',
              extra == 503 and headers.get('Retry-After') and get('/hub/status') == 200, extra)
            code, body = hub_call('/hub/resume', {'key': key})
            th.join(20)
        t('a resumed request publishes its exact new admission ticket to the other workers',
          tickets and all(local == published and local[1] > arrival for local, published, arrival in tickets), tickets)
        t('resume by dashboard key with the ordinary body budget full: the held request completes',
          held_bytes > 0 and code == 200 and got.get('code') == 200 and not runs.paused_for('local-models', 'pausetest'), (code, body, got.get('code')))
        row_ = rows_logged()[0]
        t('its row says how long it was held for the pause', row_.get('paused', 0) > 0 and row_.get('status') == 200, row_)
        plan('slow', 'slow'); Fake.slow = 3.0
        ths = [threading.Thread(target=ask, kwargs=dict(tag=f'busy{i}', kind='batch')) for i in range(2)]
        for x in ths: x.start()
        time.sleep(0.8)
        got = {}
        th = threading.Thread(target=lambda: got.update(zip(('code', 'r', 'h'), ask(tag='queued-then-paused', kind='batch', headers=RUN, timeout=60)))); th.start()
        time.sleep(0.8)
        code, body = hub_call('/hub/pause', {'project': 'local-models', 'run': 'pausetest'})
        for x in ths: x.join(30)
        time.sleep(1.5)
        t('a request queued when its run is paused steps out of the queue: the slots free up and it is not sent',
          code == 200 and 'queued-then-paused' not in [s_[1] for s_ in Fake.seen] and th.is_alive(), (code, Fake.seen))
        clear_leases()                                       # the requests before it, of no run
        with gateway._lock: kept = [e for e in gateway._live.values() if e['n'] > 0]
        for e in kept: e['rec']['lately'] = [r for r in e['rec']['lately'] if r['run'] == 'pausetest']; llmshare._write(e['path'], e['rec'])
        t('its lease names the run each request is for, so a swap knows the lease is a paused run\'s', kept and all(e['rec']['lately'] for e in kept)
          and runs.pauses() and llmshare.swap_blockers([F], note=False) == [], (kept, llmshare.swap_blockers([F], note=False)))
        hub_call('/hub/resume', {'project': 'local-models', 'run': 'pausetest'})
        th.join(20)
        t('resumed: it is sent and answered', got.get('code') == 200 and 'queued-then-paused' in [s_[1] for s_ in Fake.seen], (got.get('code'), Fake.seen))
        t('...and its lease holds the model again', any('local-models' in w for w in llmshare.swap_blockers([F], note=False)), llmshare.swap_blockers([F], note=False))
        plan()
        code, body = hub_call('/hub/pause', {'project': 'local-models'})
        code2, r, h = ask(tag='whole-project', kind='batch', headers={'X-Timeout': '5'})
        t('a whole project paused: its requests with no run wait too, then 503 "run paused"', code == 200 and code2 == 503 and 'whole-project' not in [s_[1] for s_ in Fake.seen], (code, code2))
        code, body = hub_call('/hub/resume', {'project': 'local-models'})
        code2, r, h = ask(tag='project-back')
        t('the project resumed: answered again', code == 200 and code2 == 200 and not runs.pauses(), (code, code2, runs.pauses()))
        code, body = hub_call('/hub/pause', {})
        t('a pause that names nothing: 400', code == 400, (code, body))

        print('the door: a run classified as opportunistic waits for spare capacity (runs.classify)')
        why = {'now': 'Economy defers opportunistic work.'}
        OPP = {'X-Run': 'opptest', 'X-Run-Total': '10', 'X-Run-Done': '1'}

        def ask_text(tag, headers):
            req = urllib.request.Request(url + '/v1/chat/completions', data=json.dumps(dict(model=F, messages=[], tag=tag)).encode(),
                                         headers={'Content-Type': 'application/json', 'X-Project': 'local-models', 'X-Kind': 'batch', **headers})
            try: r = urllib.request.urlopen(req, timeout=30); return r.status, '', dict(r.headers)
            except urllib.error.HTTPError as e: return e.code, (json.loads(e.read() or b'{}').get('error') or ''), dict(e.headers)
        with patch.object(runs, 'capacity', lambda fresh=False: why['now']):
            runs.classify('local-models', 'opptest')
            plan()
            t0_ = time.time()
            code, text, h = ask_text('deferred-budget', dict(OPP, **{'X-Timeout': '5'}))
            t("a classified run's request waits, never forwarded; when the program's own budget runs out: 503 that starts with "
              '"run paused" (the hub\'s agents keep waiting on it) and gives the reason, with Retry-After',
              code == 503 and text.startswith(runs.PAUSED) and 'Economy defers opportunistic work' in text and 'opportunistic' in text
              and int(h.get('Retry-After') or 0) == runs.PAUSE_RETRY and time.time() - t0_ >= 4 and 'deferred-budget' not in [s_[1] for s_ in Fake.seen],
              (code, text, h.get('Retry-After'), round(time.time() - t0_, 1), Fake.seen))
            t('its row notes the deferral', rows_logged()[0].get('note') == runs.DEFERRED and rows_logged()[0].get('paused', 0) >= 4, rows_logged()[0])
            code, r, h = ask(tag='deferred-person', kind='ask', headers=OPP)
            t('a request of that run a person waits on is answered', code == 200, code)
            code, r, h = ask(tag='deferred-other', kind='batch', headers={'X-Run': 'another', 'X-Run-Total': '3', 'X-Run-Done': '0'})
            t('another run of the same project is answered', code == 200, code)
            got = {}
            th = threading.Thread(target=lambda: got.update(zip(('code', 'r', 'h'), ask(tag='deferred-held', kind='batch', headers=OPP, timeout=60)))); th.start()
            end, held = time.time() + 10, []
            while time.time() < end and not held:
                time.sleep(0.2); held = [m for m in llmshare.inflight() if m.get('state') == 'paused']
            snap = json.loads(urllib.request.urlopen(url + '/hub/snapshot', timeout=10).read())
            mine = [u for u in snap.get('users') or [] if u.get('deferred')]
            t('held: its mark is out of the queue with the reason, and the snapshot shows its client as opportunistic with one request '
              'deferred, not paused',
              held and held[0].get('deferred') == why['now'] and not llmshare.waiting().get('others') and mine and mine[0].get('deferred') == 1
              and mine[0].get('opportunistic') and not mine[0].get('paused') and not snap.get('paused')
              and any(b.get('reason', '').startswith('deferred') for b in mine[0].get('blockers') or []),
              (held, [(u.get('project'), u.get('deferred'), u.get('opportunistic'), u.get('paused'), u.get('blockers')) for u in snap.get('users') or []], snap.get('paused')))
            from localmodels import dash
            t('the status line counts it as deferred', any('1 deferred' in dash.client_state(u) and 'paused' not in dash.client_state(u) for u in dash.users()),
              [dash.client_state(u) for u in dash.users()])
            why['now'] = ''
            th.join(20)
            t('capacity back: it is sent and answered, and its row says how long it was held',
              got.get('code') == 200 and 'deferred-held' in [s_[1] for s_ in Fake.seen] and rows_logged()[0].get('paused', 0) > 0, (got.get('code'), Fake.seen, rows_logged()[0]))
            plan('slow', 'slow'); Fake.slow = 3.0
            ths = [threading.Thread(target=ask, kwargs=dict(tag=f'occupied{i}', kind='batch')) for i in range(2)]
            for x in ths: x.start()
            time.sleep(0.8)
            got = {}
            th = threading.Thread(target=lambda: got.update(zip(('code', 'r', 'h'), ask(tag='queued-then-deferred', kind='batch', headers=OPP, timeout=60)))); th.start()
            time.sleep(0.8)
            why['now'] = 'A CPU-heavy job is running.'
            for x in ths: x.join(30)
            time.sleep(1.5)
            t('a request queued when capacity goes steps out of the queue and is not sent',
              'queued-then-deferred' not in [s_[1] for s_ in Fake.seen] and th.is_alive(), Fake.seen)
            why['now'] = ''
            th.join(20)
            t('...and is answered once capacity returns', got.get('code') == 200, got.get('code'))
            plan()
            why['now'] = 'Economy defers opportunistic work.'
            got = {}
            th = threading.Thread(target=lambda: got.update(zip(('code', 'r', 'h'), ask(tag='deferred-then-paused', kind='batch', headers=OPP, timeout=60)))); th.start()
            marks = lambda: [m for m in llmshare.inflight() if m.get('run') == 'opptest' and m.get('state') == 'paused']
            until(lambda: any(m.get('deferred') for m in marks()), 10)
            time.sleep(1.2)
            why['now'] = 'A CPU-heavy job is running.'
            until(lambda: any(m.get('deferred') == why['now'] for m in marks()), 10)
            m_ = (marks() or [{}])[0]
            t('a deferral whose reason changes says since when the new one holds', m_.get('deferred') == why['now'] and m_.get('blocked_at', 0) >= m_.get('paused_at', 0) + 1, m_)
            runs.pause('local-models', 'opptest')
            until(lambda: marks() and not any(m.get('deferred') for m in marks()), 10)
            m_ = (marks() or [{}])[0]
            t('a pause takes over from a deferral: the mark says paused from when it took over, and keeps when the hold began',
              m_ and not m_.get('deferred') and m_.get('blocked_at', 0) >= m_.get('paused_at', 0) + 1, m_)
            runs.resume('local-models', 'opptest')
            until(lambda: any(m.get('deferred') for m in marks()), 10)
            why['now'] = ''
            th.join(20)
            t('...and after the resume and with capacity it is answered', got.get('code') == 200, got.get('code'))
            why['now'] = 'Economy defers opportunistic work.'
            ident = runs_post({'project': 'local-models', 'run': 'oppgen'})[1]['plan']['run_id']
            runs.classify('local-models', 'oppgen')
            got = {}
            th = threading.Thread(target=lambda: got.update(zip(('code', 'r', 'h'), ask(tag='ended-while-held', kind='batch', headers={'X-Run-ID': ident}, timeout=60)))); th.start()
            until(lambda: any(m.get('run') == 'oppgen' and m.get('state') == 'paused' for m in llmshare.inflight()), 10)
            time.sleep(2.2)
            runs_post(dict(run_id=ident, project='local-models', run='oppgen', end=True))
            th.join(20)
            row_ = rows_logged()[0]
            t('a run ended while its request was held: refused, and its row keeps how long it was held',
              got.get('code') in (400, 409) and row_.get('paused', 0) >= 2 and 'ended-while-held' not in [s_[1] for s_ in Fake.seen], (got.get('code'), row_))
            runs.unclassify('local-models', 'oppgen')
            runs.unclassify('local-models', 'opptest')
            code, r, h = ask(tag='ordinary-again', kind='batch', headers=OPP)
            t('made ordinary again: answered whatever the capacity', code == 200 and not runs.opportunistic(), code)

        print('the door: one coding session paused and resumed (POST /hub/pause {"session"})')
        sid = 'session-0199c3a1-test'

        def ask_error(tag, headers):
            req = urllib.request.Request(url + '/v1/chat/completions', data=json.dumps(dict(model=F, messages=[], tag=tag)).encode(),
                                         headers={'Content-Type': 'application/json', 'X-Project': 'local-models', **headers})
            try: return urllib.request.urlopen(req, timeout=30).status, ''
            except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b'{}').get('error', '')
        for bad in ({'session': sid, 'project': 'local-models'}, {'session': ''}, {'session': sid, 'harness': 'unknown'}, {'session': 7}):
            t('a session pause names a session and nothing wider', hub_call('/hub/pause', bad)[0] == 400 and not runs.session_pauses(), bad)
        refused = urllib.request.Request(url + '/hub/pause', data=json.dumps({'session': sid}).encode(), headers={'Content-Type': 'application/json', 'X-Project': 'elsewhere'})
        try: scoped = urllib.request.urlopen(refused, timeout=10).status
        except urllib.error.HTTPError as e: scoped = e.code
        t('a client scoped to a project (X-Project) cannot pause a session it has never seen there', scoped == 403 and not runs.session_pauses(), scoped)
        code, body = hub_call('/hub/pause', {'session': sid, 'harness': 'codex', 'why': 'review'})
        t('pause: 200, recorded apart from the run pauses, named by its harness', code == 200 and runs.session_paused(sid) and not runs.pauses()
          and (body.get('paused') or {}).get('key') == 's:' + sid and body.get('words', '').startswith('Codex session'), (code, body))
        plan()
        code2, err = ask_error('session-held', {'X-Session': sid, 'X-Timeout': '4'})
        t("a paused session's request waits, never sent; past its budget: 503 \"run paused\" with the command that resumes it",
          code2 == 503 and err.startswith(runs.PAUSED) and f'localmodels resume --session {sid}' in err and 'session-held' not in [s_[1] for s_ in Fake.seen], (code2, err))
        t("another session's request is answered meanwhile", ask(tag='other-session', headers={'X-Session': 'another-session'})[0] == 200)
        got = {}
        th = threading.Thread(target=lambda: got.update(zip(('code', 'r', 'h'), ask(tag='session-resumed', headers={'X-Session': sid}, timeout=60)))); th.start()
        held = until(lambda: [m for m in llmshare.inflight() if m.get('state') == 'paused' and m.get('session') == sid], 10)
        snap = json.loads(urllib.request.urlopen(url + '/hub/snapshot', timeout=10).read())
        mine = [p for p in snap.get('paused') or [] if p.get('scope') == 'session']
        t('the snapshot lists the session pause with its request held', held and mine and mine[0].get('held') == 1 and mine[0].get('client') == 'Codex'
          and mine[0].get('project') is None, mine)
        web._cache.pop('snapshot', None)                         # cached for 2 s: the switch-on check below needs its own
        code, body = hub_call('/hub/resume', {'session': sid})
        th.join(20)
        t('resumed: the held request is sent and answered, and its row says how long it was held',
          code == 200 and got.get('code') == 200 and not runs.session_paused(sid) and rows_logged()[0].get('paused', 0) > 0, (code, body, got.get('code')))
        code, body = hub_call('/hub/resume', {'session': sid})
        t('resuming a session not paused: 200 with a note', code == 200 and body.get('note') and not body.get('resumed'), body)
        named = 'session-0199c3a1-named'                        # a session whose desktop record holds a title
        os.makedirs(os.path.join(sessions.DESKTOP, 'a', 'o'), exist_ok=True)
        with open(os.path.join(sessions.DESKTOP, 'a', 'o', f'local_{named}.json'), 'w') as f:
            json.dump(dict(sessionId='local_' + named, cliSessionId=named, title='Sweep the steps', cwd=os.path.join(_sandbox.BOX, 'Projects', 'acme')), f)
        sessions._index['at'] = 0.0
        code, body = hub_call('/hub/pause', {'session': named})
        t('a pause of a titled session is answered with its title', code == 200 and (body.get('words') or '').startswith('coding session "Sweep the steps", since'), (code, body))
        plan()
        code2, err = ask_error('named-held', {'X-Session': named, 'X-Timeout': '4'})
        t('its 503 names it by title, and the command that resumes it by ID',
          code2 == 503 and 'coding session "Sweep the steps"' in err and f'localmodels resume --session {named}' in err, (code2, err))
        code3, err3 = ask_error('vault-held', {'X-Session': named, 'X-Project': 'vault', 'X-Timeout': '4'})
        kept = (runs.session_paused(named) or {}).get('projects') or []
        t('a held request\'s project is kept on the pause, after the request has gone', code3 == 503 and 'vault' in kept, (code3, kept))
        hub_call('/hub/pause', {'project': 'nook'})
        code5, err5 = ask_error('nook-held', {'X-Session': named, 'X-Project': 'nook', 'X-Timeout': '4'})
        kept = (runs.session_paused(named) or {}).get('projects') or []
        t('a request its project\'s pause holds is kept on its session\'s pause too', code5 == 503 and 'nook' in kept, (code5, kept))
        late, waiting = 'session-0199c3a1-late', []             # paused only once its request already waits
        th = threading.Thread(target=lambda: waiting.append(ask_error('nook-late', {'X-Session': late, 'X-Project': 'nook', 'X-Timeout': '6'})))
        th.start(); time.sleep(1.5)
        runs.pause_session(late, 'claude-code')
        for _ in range(12):
            kept = (runs.session_paused(late) or {}).get('projects') or []
            if kept: break
            time.sleep(0.25)
        t('a session paused while its request waits keeps the project on its pause before the wait ends',
          th.is_alive() and kept == ['nook'], (th.is_alive(), kept))
        th.join(20); runs.resume_session(late)
        hub_call('/hub/resume', {'project': 'nook'})
        link = gateway.LinkServer(('127.0.0.1', 0), gateway.Door)
        link.hosts = {f'127.0.0.1:{link.server_port}'}
        threading.Thread(target=link.serve_forever, daemon=True).start()
        with open(_peers.TOKEN_FILE, 'w') as f: f.write('a' * 32)
        os.chmod(_peers.TOKEN_FILE, 0o600)
        req = urllib.request.Request(f'http://127.0.0.1:{link.server_port}/v1/chat/completions', data=json.dumps(dict(model=F, messages=[])).encode(),
                                     headers={'Content-Type': 'application/json', 'X-Project': 'local-models', 'X-Session': named, 'X-Timeout': '4',
                                              'X-Hub-From': 'front', 'X-Hub-Token': 'a' * 32})
        try: code4, err4 = urllib.request.urlopen(req, timeout=30).status, ''
        except urllib.error.HTTPError as e: code4, err4 = e.code, json.loads(e.read() or b'{}').get('error', '')
        link.shutdown(); link.server_close()
        t('over the link the 503 gives the ID and no title', code4 == 503 and 'Sweep the steps' not in err4 and named in err4, (code4, err4))
        hub_call('/hub/resume', {'session': named})

        print('the door: switched off (POST /hub/off) and on again (POST /hub/on)')
        maint.OFF = os.path.join(box, 'off.json')
        def hub_post(route, body):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            try: r = urllib.request.urlopen(urllib.request.Request(url + route, data=data, headers={'Content-Type': 'application/json'}), timeout=10); return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b'{}')
        invalid = (b'{"force":', b'{"why":NaN}', [], None, {'force': 'false'}, {'peers': 1}, {'force': True, 'peers': None})
        codes = [hub_post('/hub/off', body)[0] for body in invalid]
        t('invalid switch-off bodies and non-boolean flags return 400 without switching off', codes == [400] * len(invalid)
          and maint.switched_off() is None, codes)
        code, body = hub_post('/hub/off', b'')
        if code == 409: code, body = hub_post('/hub/off', {'force': True})        # the sandbox's lms cannot list: a blocker until forced
        t('switched off: 200, and the record says so', code == 200 and maint.switched_off(), (code, body))
        plan()
        code, r, h = ask(tag='switched-off')
        t('switched off: a request gets 503 with the header naming it, Retry-After 300 s, nothing forwarded',
          code == 503 and int(h.get('Retry-After') or 0) == maint.OFF_RETRY and 'switched-off' in (h.get('X-Hub-Maintenance') or '') and 'switched-off' not in [s_[1] for s_ in Fake.seen], (code, h.get('X-Hub-Maintenance'), h.get('Retry-After')))
        health = json.loads(urllib.request.urlopen(url + '/hub/health', timeout=5).read())
        t('the health page says it', 'switched off' in ((health.get('maintenance') or {}).get('words') or ''), health.get('maintenance'))
        t("switched off: the door never starts LM Studio's server", gateway.start_lmstudio('test') is False)
        code, body = hub_post('/hub/on', {})
        end = time.time() + 20
        while maint.switched_off() and time.time() < end: time.sleep(0.2)
        t('on: 202, and the record goes', code == 202 and maint.switched_off() is None, (code, body))
        snap = json.loads(urllib.request.urlopen(url + '/hub/snapshot', timeout=10).read())
        t("on: the dashboard's snapshot carries the switch-on (loading, then its outcome)", (snap.get('switching') or {}).get('phase') in ('loading', 'done'), snap.get('switching'))
        plan()
        code, r, h = ask(tag='switched-on')
        t('on: answered again', code == 200, (code, r))

        print('the door: switched off to peers only (POST /hub/off {"peers": true}), with no peer to take anything')
        code, body = hub_post('/hub/off', {'peers': True})
        t('peers only: 200 at once, no lease refuses it', code == 200 and maint.peers_only(), (code, body))
        plan()
        code, r, h = ask(tag='peers-only')
        err = (r or {}).get('error') if isinstance(r, dict) else None
        t('a request no peer can take: 503 with Retry-After 30 s, the header says peers-only, nothing sent to this Mac\'s LM Studio',
          code == 503 and h.get('Retry-After') == str(gateway.RETRY_AFTER) and (h.get('X-Hub-Maintenance') or '').startswith('peers-only') and not Fake.seen,
          (code, h.get('Retry-After'), h.get('X-Hub-Maintenance'), Fake.seen))
        row_ = rows_logged()[0]
        t('...and the row says why, in words', 'peers only' in (row_.get('note') or '') and 'no peer can take' in (row_.get('note') or ''), row_.get('note'))
        t("peers only: the door never starts LM Studio's server either", gateway.start_lmstudio('test') is False)
        code, body = hub_post('/hub/on', {})
        end = time.time() + 20
        while maint.switched_off() and time.time() < end: time.sleep(0.2)
        plan()
        code, r, h = ask(tag='peers-only-on')
        t('on: answered here again', code == 200 and Fake.seen and Fake.seen[0][1] == 'peers-only-on', (code, Fake.seen))

        print('the door: the dashboard switches models (GET /hub/models, POST /hub/use)')
        maint.USING = os.path.join(box, 'using.json')
        from localmodels import models as models_
        with patch.object(models_, 'catalog', return_value=dict(models=[dict(id='test/other')])):
            got = json.loads(urllib.request.urlopen(url + '/hub/models', timeout=10).read())
        t('the models to switch to', got.get('models') == [dict(id='test/other')], got)
        entered, release, calls = threading.Event(), threading.Event(), []
        def switch_(*a, **k):
            calls.append(a); entered.set(); release.wait(10); maint.use_done(True, 'test/other loaded')
        with patch.object(models_, 'switch_check', return_value=(200, dict(ok=True, id='test/other', key='test/other', context=8192, parallel=2))), \
             patch.object(models_, 'switch_to', side_effect=switch_):
            codes = [hub_post('/hub/use', body)[0] for body in (b'{', [], {}, {'model': 3}, {'model': 'x', 'serve': 1})]
            t('a switch that names no model: 400', codes == [400] * 5 and not calls, codes)
            code, body = hub_post('/hub/use', {'model': 'test/other', 'context': 8192, 'parallel': 2, 'serve': False})
            entered.wait(5)
            t('accepted at once (202), the load in the background', code == 202 and calls == [('test/other', 'test/other', 8192, 2, False)], (code, body, calls))
            web._cache.clear()
            snap = json.loads(urllib.request.urlopen(url + '/hub/snapshot', timeout=10).read())
            t("the dashboard's snapshot carries it", (snap.get('model_switch') or {}).get('phase') == 'loading' and snap['model_switch']['model'] == 'test/other', snap.get('model_switch'))
            t('a second switch meanwhile: 409', hub_post('/hub/use', {'model': 'test/other'})[0] == 409 and len(calls) == 1, calls)
            t('a worker told to drain waits for the switch', gateway.switching())
            release.set()
            end = time.time() + 5
            while gateway.switching() and time.time() < end: time.sleep(0.05)
            t('...and no longer once it is done', not gateway.switching())
        with patch.object(models_, 'switch_check', return_value=(409, dict(ok=False, error='in use'))), patch.object(models_, 'switch_to') as never:
            code, body = hub_post('/hub/use', {'model': 'test/other'})
            t('a refused switch: its code and why, nothing started', code == 409 and body.get('error') == 'in use' and not never.called, (code, body))
        kept = open(_names.FILE).read() if os.path.exists(_names.FILE) else None
        with open(_names.FILE, 'w') as f: json.dump({'projects': {'hidden-folder': {'name': 'Hidden', 'private': True}}}, f)
        _names._cache['mtime'] = None
        named = 'a batch in the \x1fhidden-folder\x1f project (since 09:12) is using test/other'
        with patch.object(models_, 'switch_check', return_value=(409, dict(ok=False, error='not now: ' + named))), patch.object(models_, 'switch_to'):
            code, body = hub_post('/hub/use', {'model': 'test/other'})
        said = body.get('error') or ''
        t("a switch refused for another project's run names that project as the screens do", code == 409 and 'Hidden' in said and 'hidden-folder' not in said, body)
        with open(maint.USING, 'w') as f:
            json.dump(dict(v=1, at=time.time(), pid=0, model='test/other', serve=True, by=None, done=time.time(), ok=False,
                           words='could not load test/other again: not now: ' + named), f)
        web._cache.clear()
        snap = json.loads(urllib.request.urlopen(url + '/hub/snapshot', timeout=10).read())
        said = (snap.get('model_switch') or {}).get('words') or ''
        t("a failed switch's words on the dashboard name another project as the screens do",
          'Hidden' in said and 'hidden-folder' not in said and '\x1f' not in said, snap.get('model_switch'))
        kept_on = open(maint.SWITCHING).read() if os.path.exists(maint.SWITCHING) else None
        with open(maint.SWITCHING, 'w') as f:
            json.dump(dict(v=1, at=time.time(), pid=0, families=['test/family'], done=time.time(), ok=False,
                           words='could not load test/family: /Users/someone/models/family failed'), f)
        peer = dict(name='peer-x', state='up', families={}, switching=dict(v=1, at=time.time(), pid=0, families=['test/family'], done=time.time(),
                                                                         ok=False, words='could not load test/family: /Users/someone/models/family failed'))
        with patch.object(web.peers, 'view', return_value=[peer]):
            web._cache.clear()
            urllib.request.urlopen(url + '/hub/snapshot', timeout=10).read()   # the snapshot just before screenshot mode is cached
            _names.set_present(5, [])
            try: snap = json.loads(urllib.request.urlopen(url + '/hub/snapshot', timeout=10).read())
            finally: _names.present_off(); web._cache.clear()
        ms, so = snap.get('model_switch') or {}, snap.get('switching') or {}
        po = next(((p.get('switching') or {}) for p in snap.get('peers') or [] if p.get('name') == 'peer-x'), {})
        t("screenshot mode shows failed model switches and switch-ons, this Mac's and a peer's, with no error details, also at once",
          all(x.get('ok') is False and x.get('words') == '' for x in (ms, so, po)), (ms, so, po))
        def as_another_process(keep, at):
            """Screenshot mode as `localmodels present` writes it from another process: this one's last look at it stands."""
            with open(_names._present_file(), 'w') as f: json.dump(dict(until=round(time.time() + 300), keep=keep, set_at=round(time.time())), f)
            os.utime(_names._present_file(), (at, at))
        seen, views = lambda *a: dict(keep=(_names.presenting() or {}).get('keep')), {}
        with patch.object(web, '_snapshot', side_effect=seen), patch.object(web, '_history', side_effect=seen), \
             patch('localmodels.llmshare.requests_log', side_effect=lambda hours: seen()['keep']), \
             patch('localmodels.hardware.view', return_value=dict(profile='balanced', effective='balanced')), \
             patch('localmodels.hardware.plan', return_value=dict(families=[])), patch('localmodels.efficiency.summary', side_effect=lambda rows: dict(keep=rows)):
            for name, view in (('snapshot', web.snapshot), ('history', web.history), ('efficiency', web.efficiency)):
                _names.present_off(); web._cache.clear()
                try:
                    got = [view()['keep']]
                    for n, keep in enumerate((['music'], [])):
                        as_another_process(keep, time.time() + n + 1)
                        got.append(view()['keep'])
                finally: _names.present_off(); web._cache.clear()
                views[name] = got
        t('cached views follow screenshot mode at once, each on its own, also when another process turns it on or changes the projects it names',
          all(v == [None, ['music'], []] for v in views.values()) and len(views) == 3, views)
        def names_as_another_process(projects, at):
            """The display settings as `localmodels name` writes them from another process: this one's last look at them stands."""
            with open(_names.FILE, 'w') as f: json.dump({'projects': projects}, f)
            os.utime(_names.FILE, (at, at))
        hidden, private_views = lambda *a: dict(private=_names.private('alpha')), {}
        with patch.object(web, '_snapshot', side_effect=hidden), patch.object(web, '_history', side_effect=hidden), \
             patch('localmodels.llmshare.requests_log', side_effect=lambda hours: hidden()['private']), \
             patch('localmodels.hardware.view', return_value=dict(profile='balanced', effective='balanced')), \
             patch('localmodels.hardware.plan', return_value=dict(families=[])), patch('localmodels.efficiency.summary', side_effect=lambda rows: dict(private=rows)):
            for name, view in (('snapshot', web.snapshot), ('history', web.history), ('efficiency', web.efficiency)):
                names_as_another_process({}, time.time() + 1); web._cache.clear()
                got = [view()['private']]
                for n, projects in enumerate(({'alpha': {'name': 'Alpha', 'private': True}}, {})):
                    names_as_another_process(projects, time.time() + n + 2)
                    got.append(view()['private'])
                private_views[name] = got
        web._cache.clear()
        t('cached views follow the display settings at once, each on its own: a project another process makes private is hidden in the next view, and shown once it is not',
          all(v == [False, True, False] for v in private_views.values()) and len(private_views) == 3, private_views)
        with patch.object(web, '_snapshot', return_value={}):
            for n in range(3):
                as_another_process(['music'], time.time() + 10 + n); web.snapshot()
                _names.present_off(); web.snapshot()
                names_as_another_process({'alpha': {'private': bool(n % 2)}}, time.time() + 20 + n); web.snapshot()
            held = [k for k in web._cache if 'snapshot' in str(k)]
        web._cache.clear()
        t('a cached view keeps one value, however often what the screens show changes', len(held) == 1, held)
        with patch('localmodels.errors.recent', return_value=[dict(at=time.time(), where='gateway: GET /hub/x', error='OSError: /Users/someone/private/x')]):
            try:
                shown_before = json.loads(urllib.request.urlopen(url + '/hub/errors', timeout=10).read())
                as_another_process([], time.time() + 30)
                shown_after = json.loads(urllib.request.urlopen(url + '/hub/errors', timeout=10).read())
            finally: _names.present_off()
        t('a response read straight from the record follows screenshot mode at once when another process turns it on: no error details',
          shown_before.get('errors') and shown_after == dict(errors=[], presenting=True), (shown_before, shown_after))

        class Waited:
            """A lock that tells when a caller waits for it."""
            def __init__(self): self.lock, self.waiting = threading.Lock(), threading.Event()
            def acquire(self, blocking=True, timeout=-1):
                if blocking and self.lock.locked(): self.waiting.set()
                return self.lock.acquire(blocking, timeout)
            def release(self): self.lock.release()
            def __enter__(self): self.acquire(); return self
            def __exit__(self, *a): self.release()
        def slow_look(write_old, write_new, read, state):
            """A look at a settings file whose read is slow, overlapped by a newer look after a newer write. -> what the overlap
            showed, and the state the looks left (state(): as they left it, no later look can mend it first)."""
            inside, go, slow, lock, done, held = threading.Event(), threading.Event(), threading.Event(), Waited(), {}, {}
            class SlowJson:
                """names' json, whose first load returns what it read only once another look had its chance."""
                def __getattr__(self, name): return getattr(json, name)
                def load(self, f):
                    d = json.load(f)
                    if not slow.is_set(): slow.set(); inside.set(); held['released'] = go.wait(5)   # False: it ran on alone, the looks never overlapped
                    return d
            write_old()
            with patch.object(_names, 'json', SlowJson()), patch.object(_names, '_look_lock', lock, create=True):
                older = threading.Thread(target=lambda: done.update(older=read())); older.start()
                went_in = inside.wait(5)
                write_new()
                newer = threading.Thread(target=lambda: done.update(newer=read())); newer.start()
                end = time.time() + 5
                while time.time() < end and 'newer' not in done and not lock.waiting.is_set(): time.sleep(0.01)
                met = 'newer' in done or lock.waiting.is_set()
                go.set(); older.join(5); newer.join(5)
                return dict(overlapped=went_in and met and bool(held.get('released')), ended=not older.is_alive() and not newer.is_alive(),
                            newer=done.get('newer'), last=state())
        try:
            _names._present.update(rev=None, data={})
            screen = slow_look(lambda: as_another_process(['music'], time.time() + 3), lambda: as_another_process([], time.time() + 4),
                               lambda: (_names.presenting() or {}).get('keep'), lambda: (_names._present.get('data') or {}).get('keep'))
        finally: _names.present_off(); web._cache.clear()
        t('a slow look at screenshot mode never puts back what it read over a newer look: the projects named are the newest',
          screen['overlapped'] and screen['ended'] and screen['last'] == [] and screen['newer'] == [], screen)
        try:
            _names._cache.update(rev=None, data={})
            marked = lambda: bool((((_names._cache.get('data') or {}).get('projects') or {}).get('alpha') or {}).get('private'))
            shown = slow_look(lambda: names_as_another_process({}, time.time() + 5),
                              lambda: names_as_another_process({'alpha': {'private': True}}, time.time() + 6),
                              lambda: _names.private('alpha'), marked)
        finally: web._cache.clear()
        t('...nor one at the display settings: a project another process makes private stays private',
          shown['overlapped'] and shown['ended'] and shown['last'] is True and shown['newer'] is True, shown)
        real_open, broke = open, {}
        def breaks_once(target):
            """open, as names reads its settings with it, failing once for `target` as a busy process can (no file descriptor left)."""
            def opening(path, *a, **k):
                if path == target() and not broke.get(path): broke[path] = True; raise OSError(24, 'Too many open files')
                return real_open(path, *a, **k)
            return patch.object(_names, 'open', side_effect=opening, create=True)
        names_as_another_process({'alpha': {'name': 'Alpha', 'private': True}}, time.time() + 60)
        with breaks_once(lambda: _names.FILE): during = (_names.project('alpha'), _names.private('alpha'))
        after = (_names.project('alpha'), _names.private('alpha'))
        t("display settings that cannot be read for a moment show no project's name meanwhile, and are read again at the next look: a private project never shows",
          during == ('other', True) and after == ('Alpha', True), (during, after))
        names_as_another_process({'alpha': {'name': 'Alpha'}}, time.time() + 70)
        shown_first = _names.private('alpha')
        st = os.stat(_names.FILE)
        with open(_names.FILE, 'w') as f: json.dump({'projects': {'alpha': {'name': 'Alpha', 'private': True}}}, f)
        os.utime(_names.FILE, ns=(st.st_atime_ns, st.st_mtime_ns))               # copied with its timestamps kept, as cp -p does
        t("display settings written with their old timestamps kept are read again: a project made private is hidden",
          shown_first is False and _names.private('alpha') is True, shown_first)
        as_another_process(['music'], time.time() + 80)
        try:
            with breaks_once(_names._present_file): during = _names.presenting()
            after = _names.presenting()
        finally: _names.present_off()
        t("screenshot mode that cannot be read for a moment counts as on, with no project kept, and is read again at the next look",
          during is not None and during.get('keep') == [] and (after or {}).get('keep') == ['music'], (during, after))
        began, gate, calls, out, lock = threading.Event(), threading.Event(), [], {}, Waited()
        def probe():
            calls.append(1)
            keep = (_names.presenting() or {}).get('keep')
            if len(calls) == 1: began.set(); gate.wait(5)
            return keep
        with patch.dict(web._locks, {'probe': lock}):
            first = threading.Thread(target=lambda: out.update(first=web._cached('probe', 60, probe, screens=True))); first.start()
            began.wait(5)
            second = threading.Thread(target=lambda: out.update(waiting=web._cached('probe', 60, probe, screens=True))); second.start()
            lock.waiting.wait(5)                                                 # it looked before the mode came on, and waits
            as_another_process(['music'], time.time() + 90)
            gate.set(); first.join(5); second.join(5)
        _names.present_off(); web._cache.pop('probe', None)
        t("a cached view computed while screenshot mode comes on is computed again before anyone gets it: the caller computing it and one waiting for it both get the mode's view",
          out == dict(first=['music'], waiting=['music']), out)
        from localmodels import dash
        dash._cache.pop('lasthour', None)
        with patch('localmodels.llmshare.requests_log', return_value=[dict(project='alpha')]), \
             patch('localmodels.llmshare.by_project', side_effect=lambda rows: [r.get('project') for r in rows]):
            try:
                hour_before = dash.last_hour()
                as_another_process([], time.time() + 100)
                hour_during = dash.last_hour()
            finally: _names.present_off(); dash._cache.pop('lasthour', None)
        t("the terminal dashboard's and MCP status's last hour follow screenshot mode at once: no project shows by name once it is on",
          hour_before == ['Alpha'] and hour_during == ['other'], (hour_before, hour_during))
        names_as_another_process({'alpha': {'name': 'Alpha', 'private': True}}, time.time() + 110)
        job = _names.user(dict(project='alpha', batch=dict(name='nightly', now=[dict(job='extract', step='extract 3 of 9', since=time.time(), pct=10, left=60)])))
        jobs = [j.get('job') for j in (job.get('batch') or {}).get('now') or []]
        t("a private project's job with no label shows under a generic name: every screen gets text for it",
          bool(jobs) and all(isinstance(j, str) and j and 'extract' not in j for j in jobs), job)
        names_as_another_process({'alpha': {'name': 'Alpha'}, 'Alpha': {'private': True}}, time.time() + 120)
        real_load, reads = _names._load, []
        def flaky():
            reads.append(1); return real_load() if len(reads) == 1 else None
        with patch.object(_names, '_load', side_effect=flaky): during = _names.private('alpha')
        t("a project's display settings come from one read: a read that fails partway never shows a private project as public",
          during is True and _names.private('alpha') is True, (during, len(reads)))
        flips = []
        def flipping():
            keep = (_names.presenting() or {}).get('keep')
            flips.append(keep)
            as_another_process(['music'] if len(flips) % 2 else ['jazz'], time.time() + 130 + len(flips))
            return keep
        try:
            got = web._cached('flip', 60, flipping, screens=True)
            cached = 'flip' in web._cache
        finally: _names.present_off(); web._cache.pop('flip', None)
        t("a cached view whose screenshot mode keeps changing while it is computed is computed with no project named, and not kept",
          got == [] and not cached, (got, flips, cached))
        from localmodels import dash
        turned = {}
        def hour_turns_it_on():
            if not turned: turned['on'] = True; as_another_process([], time.time() + 150)
            return []
        try:
            with patch.object(dash, 'users', side_effect=lambda: [dict(project=_names.project('alpha'))]), \
                 patch.object(dash, 'last_hour', side_effect=hour_turns_it_on), patch.object(dash, 'recent_sessions', return_value=[]):
                snap = dash.snapshot()
        finally: _names.present_off()
        t("the terminal dashboard's and MCP status's snapshot is taken whole while screenshot mode holds still: none of it names a project once it is on",
          turned and [u.get('project') for u in snap.get('users') or []] == ['other'], snap.get('users'))
        names_as_another_process({'alpha': {'name': 'Alpha', 'private': True}}, time.time() + 160)
        with open(_names.FILE) as f: held = f.read()
        with patch.object(_names, '_load', return_value=None):
            try: _names.set_project('beta', 'Beta'); refused = False
            except OSError: refused = True
        with open(_names.FILE) as f: now_held = f.read()
        t("a name set while the display settings cannot be read is refused: what they hold is never written over",
          refused and now_held == held, (refused, now_held))
        if kept_on is None: os.remove(maint.SWITCHING)
        else:
            with open(maint.SWITCHING, 'w') as f: f.write(kept_on)
        os.remove(maint.USING)
        if kept is None: os.remove(_names.FILE)
        else:
            with open(_names.FILE, 'w') as f: f.write(kept)
        _names._cache.update(rev=None, data={})

        print('the door: switch requests from queued work (GET and POST /hub/switch-requests)')
        from localmodels import demand
        demand.FILE = os.path.join(box, 'switch-requests.json')
        def ask_switch(body, project=None):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            headers = dict({'Content-Type': 'application/json'}, **({'X-Project': project} if project else {}))
            try: r = urllib.request.urlopen(urllib.request.Request(url + '/hub/switch-requests', data=data, headers=headers), timeout=10); return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e: return e.code, json.loads(e.read() or b'{}')
        listed = lambda project=None: json.loads(urllib.request.urlopen(urllib.request.Request(
            url + '/hub/switch-requests', headers={'X-Project': project} if project else {}), timeout=10).read())
        opts = dict(ok=True, id='test/other', key='test/other', context=8192, parallel=2, current=False, peers=[])
        with patch.object(models_, 'switch_options', return_value=(200, opts)), patch.object(crashes, 'nudge') as nudge:
            bad = (b'{', b'[]', {'model': 'test/other'}, {'model': 'test/other', 'queued': -1}, {'model': 'test/other', 'queued': 2, 'id': 'a b'})
            codes = [ask_switch(b, 'music')[0] for b in bad]
            t('a switch request that is not a JSON object, or names no work: 400, nothing recorded', codes == [400] * len(bad) and not listed()['requests'], codes)
            code, body = ask_switch({'model': 'test/other', 'queued': 2})
            t('no X-Project and no program to name it after: 400, naming the header', code == 400 and 'X-Project' in body.get('error', ''), (code, body))
            with patch.object(gateway.whois, 'peer_pid', return_value=os.getpid()), patch.object(gateway.whois, 'identity', return_value=dict(project='lyrics')):
                code, body = ask_switch({'model': 'test/other', 'queued': 1})
            t('...else the project of the program that sent it, known by its pid', code == 200 and body['id'] == demand._key('lyrics', os.getpid()), (code, body))
            code, body = ask_switch({'model': 'test/other', 'queued': 3, 'why': 'card checks', 'id': 'run-1'}, 'music')
            got = listed()
            t('a request: 200 and waiting under its X-Project, the instance manager woken; listed with the most queued first',
              code == 200 and body['state'] == 'waiting' and body['id'] == demand._key('music', 'run-1') and nudge.called
              and [(r['project'], r['queued'], r['why']) for r in got['requests']] == [('music', 3, 'card checks'), ('lyrics', 1, '')], (code, body, got))
            mine = listed('music').get('mine')
            t("with X-Project, the listing adds that project's own requests (mine); without it, none",
              [(r['project'], r['why']) for r in mine or []] == [('music', 'card checks')] and 'mine' not in got, (mine, got))
            web._cache.clear()
            snap = json.loads(urllib.request.urlopen(url + '/hub/snapshot', timeout=10).read())
            t("the dashboard's snapshot carries them", [r['project'] for r in (snap.get('switch_requests') or {}).get('requests', [])] == ['music', 'lyrics'], snap.get('switch_requests'))
            code, body = ask_switch({'model': 'test/other', 'queued': 0, 'id': 'run-1'}, 'music')
            t('queued 0 withdraws it', code == 200 and body['state'] == 'withdrawn' and [r['project'] for r in listed()['requests']] == ['lyrics'], (code, body))
        with patch.object(models_, 'switch_options', return_value=(404, dict(ok=False, error='test/none is not a downloaded chat model'))):
            code, body = ask_switch({'model': 'test/none', 'queued': 2}, 'music')
        t("a model the hub does not have: the catalog's 404 and its words", code == 404 and 'not a downloaded' in body.get('error', ''), (code, body))
        os.remove(demand.FILE)

        print('the client: llmshare.switch_request renews its request while the work runs, then withdraws it')
        sent = []
        def put_(project, model, queued, why='', context=None, parallel=None, rid=None, pid=0, now=None):
            sent.append((project, model, queued, why, context, parallel, rid))
            return 200, dict(ok=True, id=f'{project}/{rid}', state='ready' if len(sent) > 2 else 'waiting', words='')
        with patch.object(llmshare, 'HUB', url), patch.object(llmshare, 'RENEW', 0.2), patch.object(gateway.demand, 'put', side_effect=put_):
            with llmshare.switch_request('music', 'test/other', 5, 'card checks', context=8192, parallel=2) as sr:
                first, ready = sr.state, sr.wait(timeout=10, poll=0.1)
                time.sleep(0.6); sr.send(2)
        rid = sent[0][-1] if sent else None
        t('sent with its options, waiting, then ready', first == 'waiting' and ready and sent[0] == ('music', 'test/other', 5, 'card checks', 8192, 2, rid), sent[:2])
        t('renewed while the block runs, with the work left, under one id', len(sent) >= 5 and (2 in [s_[2] for s_ in sent]) and {s_[-1] for s_ in sent} == {rid}, sent)
        t('withdrawn at the end', sent[-1][2] == 0, sent[-1:])
        with patch.object(llmshare, 'HUB', url), patch.object(llmshare, 'RENEW', 0.1), \
             patch.object(gateway.demand, 'put', return_value=(404, dict(ok=False, error='test/none is not a downloaded chat model'))) as refused:
            with llmshare.switch_request('music', 'test/none', 5) as sr:
                got = (sr.state, sr.words, sr.wait(timeout=5, poll=0.1)); time.sleep(0.4)
        t("refused: at once, with the hub's words; not renewed, nothing to withdraw",
          got == ('refused', 'test/none is not a downloaded chat model', False) and refused.call_count == 1, (got, refused.call_count))
        with patch.object(llmshare, 'HUB', 'http://127.0.0.1:9'):
            sr = llmshare.SwitchRequest('music', 'test/other', 5)
            got = (sr.send(), sr.wait(timeout=0.3, poll=0.1))
        t('no gateway: unanswered, and the wait ends at its timeout', got == ('unanswered', False), got)

        print('the door: an instance that stalls (watchdog.py): its request cut and sent again, nothing new routed to it')
        plan('hang', 'ok'); Fake.hang = 10.0
        got = {}
        th = threading.Thread(target=lambda: got.update(zip(('code', 'r', 'h'), ask(tag='stuck')))); th.start()
        time.sleep(1.2)
        on = [m_.get('copy') for m_ in llmshare.inflight() if m_.get('state') == 'answering']
        crashes.stall(on[0] if on else F, 'stalled: test')
        th.join(30)
        row_ = rows_logged()[0]
        t('a request on an instance marked stalled is cut within a second or two and answered by its sibling',
          got.get('code') == 200 and [s_[0] for s_ in Fake.seen] == [F, F2] and (got.get('r') or {}).get('choices', [{}])[0].get('message', {}).get('content') == 'OK stuck'
          and row_.get('seconds', 99) < 6, (got.get('code'), Fake.seen, row_.get('seconds')))
        t('the row: answered by the sibling, two tries, resent because the instance stalled', row_.get('copy') == F2 and row_.get('tries') == 2
          and 'resent' in (row_.get('note') or '') and 'stalled' in row_['note'], {k: row_.get(k) for k in ('copy', 'tries', 'note')})
        plan()
        code, r, h = ask(tag='after-stall')
        t('while it is stalled, new requests go to its sibling', code == 200 and Fake.seen and Fake.seen[0][0] == F2, (code, Fake.seen))
        plan('sse-hang'); Fake.hang = 10.0
        crashes.loaded_now([F]); crashes.stall(F2, 'stalled: test'); time.sleep(1.1)
        got = {}
        def stream():
            s_ = raw(F, 'stuck-stream', kind='test', stream=True); s_.settimeout(30); data = b''
            while True:
                part = s_.recv(65536)
                if not part: break
                data += part
            s_.close(); got['data'] = data
        th = threading.Thread(target=stream); th.start()
        time.sleep(1.2)
        crashes.stall(F, 'stalled: test')
        th.join(30)
        row_ = rows_logged()[0]
        t('a stream under way on an instance that stalls: cut at once, ending with an error event, the row says stalled',
          b'"content":"One"' in got.get('data', b'') and b'stream truncated' in got.get('data', b'') and 'stalled: stream cut' in (row_.get('note') or ''), (got.get('data', b'')[-100:], row_.get('note')))
        old_hold, crashes.HOLD = crashes.HOLD, 2
        plan(); t0 = time.time()
        code, r, h = ask(tag='both-stalled')
        t('every instance stalled: held while they are reloaded, then 503 with Retry-After, nothing forwarded',
          code == 503 and h.get('Retry-After') and 2 <= time.time() - t0 < 6 and not Fake.seen, (code, round(time.time() - t0, 1), Fake.seen))
        crashes.HOLD = old_hold
        crashes.loaded_now([F, F2])
        plan()
        code, r, h = ask(tag='reloaded')
        t('reloaded: the stall is over, served again', code == 200 and not crashes.stalled_copies(), (code, crashes.stalled_copies()))
        old_wait, old_resend = gateway.UPSTREAM_WAIT, gateway.RESEND_WAIT
        gateway.UPSTREAM_WAIT, gateway.RESEND_WAIT = 1, 1
        plan('slow', 'ok'); Fake.slow = 2.5
        code, r, h = ask(tag='timeout')
        row_ = rows_logged()[0]
        gateway.UPSTREAM_WAIT, gateway.RESEND_WAIT = old_wait, old_resend; Fake.slow = 3.0
        t("no answer from LM Studio within the gateway's wait: said as that, never as a closed connection, and sent again",
          code == 200 and row_.get('tries') == 2 and 'no response from LM Studio within 1 s' in (row_.get('note') or ''), (code, row_.get('note')))
        time.sleep(2)

        print("the door: every API LM Studio serves (OpenAI chat, Anthropic messages, OpenAI responses, LM Studio's own)")
        def streamed(what, path):
            plan(what); crashes.WAKE.clear(); crashes._seen_state['nudged'] = 0
            s = raw(F, what, kind='test', stream=True, path=path); s.settimeout(30); data = b''
            while True:
                part = s.recv(65536)
                if not part: break
                data += part
            s.close()
            return data, rows_logged()[0]
        for what, path, want in (('anthropic', '/v1/messages', (12, 5)), ('responses', '/v1/responses', (7, 4)), ('native-sse', '/api/v1/chat', (9, 6))):
            data, row_ = streamed(what, path)
            t(f'{path} streamed: its own last event ends it whole, nothing added, nothing flagged',
              data.rstrip().endswith(b'}') and b'stream truncated' not in data and b'[DONE]' not in data and not row_.get('note') and not crashes.WAKE.is_set(),
              (data[-80:], row_.get('note')))
            t(f'{path} streamed: its tokens are counted (they feed the recycle band)', (row_.get('prompt_tokens'), row_.get('completion_tokens')) == want,
              (row_.get('prompt_tokens'), row_.get('completion_tokens')))
        plan('native')
        code, r, h = ask(tag='native', path='/api/v1/chat')
        row_ = rows_logged()[0]
        t("LM Studio's own API, not streamed: its tokens are counted from stats", code == 200 and (row_.get('prompt_tokens'), row_.get('completion_tokens')) == (9, 6),
          (code, row_.get('prompt_tokens'), row_.get('completion_tokens')))
        plan('large'); was_buffer = gateway.RESPONSE_BUFFER; gateway.RESPONSE_BUFFER = 1000
        try: code, r, _ = ask(tag='large')
        finally: gateway.RESPONSE_BUFFER = was_buffer
        t('a non-SSE response beyond the parse buffer streams to the client whole instead of being retained whole in memory',
          code == 200 and r and len(r['choices'][0]['message']['content']) == 2000, code)
        data, row_ = streamed('anthropic-cut', '/v1/messages')
        t('an Anthropic stream that breaks off ends with an Anthropic error event, no [DONE]; the row says cut; the keeper looks',
          b'event: error' in data and b'"type": "error"' in data and b'api_error' in data and b'[DONE]' not in data and 'truncated' in (row_.get('note') or '') and crashes.WAKE.is_set(),
          (data[-160:], row_.get('note')))
        data, row_ = streamed('anthropic-error', '/v1/messages')
        t("a stream LM Studio ends with its own error event: passed as it is, nothing added; the row says so; the keeper looks",
          data.rstrip().endswith(b'crashed"}}') and b'stream truncated' not in data and 'with an error' in (row_.get('note') or '') and crashes.WAKE.is_set(),
          (data[-100:], row_.get('note')))
        saved = list(rows); rows.clear(); plan()
        req = urllib.request.Request(url + '/v1/messages', data=json.dumps(dict(model=F, messages=[])).encode(), headers={'Content-Type': 'application/json', 'X-Kind': 'test'})
        try: urllib.request.urlopen(req, timeout=10); code, err = 200, {}
        except urllib.error.HTTPError as e: code, err = e.code, json.loads(e.read() or b'{}')
        t("the door's own refusal on /v1/messages is shaped as Anthropic's clients read it, with Retry-After",
          code == 503 and err.get('type') == 'error' and err.get('error', {}).get('type') == 'overloaded_error' and err['error'].get('message'), (code, err))
        req = urllib.request.Request(url + '/v1/chat/completions', data=json.dumps(dict(model=F, messages=[])).encode(), headers={'Content-Type': 'application/json', 'X-Kind': 'test'})
        try: urllib.request.urlopen(req, timeout=10); code, err = 200, {}
        except urllib.error.HTTPError as e: code, err = e.code, json.loads(e.read() or b'{}')
        t('the same refusal on the OpenAI path keeps the shape programs already read', code == 503 and isinstance(err.get('error'), str), (code, err))
        rows[:] = saved
        drained_budget = until(lambda: gateway._body_budget['n'] == 0, 5)
        t('every completed or disconnected request releases its decoded-body reservation', bool(drained_budget), gateway._body_budget['n'])
        if not drained_budget:
            with gateway._body_budget['lock']: gateway._body_budget['n'] = 0
        handler = object.__new__(gateway.Door); handler._reserved = 0
        was_budget = gateway.BODY_BUDGET; gateway.BODY_BUDGET = gateway.OPERATOR_BODY_BYTES + 100
        try:
            handler._reserve_body(60)
            try: handler._reserve_body(50); limited = False
            except gateway.InputError as e: limited = e.status == 429
            operator = object.__new__(gateway.Door); operator._operator = True
            operator._reserve_body(50); operator._release_body()
            handler._release_body()
            t('decoded request bodies have a worker-wide memory budget, released after the request', limited and gateway._body_budget['n'] == 0)
        finally:
            handler._release_body(); gateway.BODY_BUDGET = was_budget
        a, b = socket.socketpair(); b.settimeout(2)
        was_connections = gateway.MAX_CONNECTIONS; gateway.MAX_CONNECTIONS = 0
        with gateway._conns['lock']: was_count = gateway._conns['n']; gateway._conns['n'] = 1
        try:
            b.sendall(b'GET /hub/health HTTP/1.0\r\n\r\n'); b.shutdown(socket.SHUT_WR)
            allowed = door.verify_request(a, ('127.0.0.1', 12345)); answer = b.recv(1024)
            t('the connection limit is an active 503 with Retry-After, not just a listen backlog',
              not allowed and answer.startswith(b'HTTP/1.0 503') and b'Retry-After: 5' in answer, answer[:100])
            t('a capacity refusal closes its response and consumes the pending request before closing the socket', a.recv(1) == b'')
        finally:
            gateway.MAX_CONNECTIONS = was_connections
            with gateway._conns['lock']: gateway._conns['n'] = was_count
            a.close(); b.close()
        plan()
        with patch.object(llmshare, 'HUB', url), patch.object(llmshare, 'LMSTUDIO', gateway.UP), patch.dict(llmshare._hub, at=0), \
                patch.object(gateway, 'MAX_CONNECTIONS', 0):
            try:
                llmshare.post('/v1/chat/completions', dict(model=F, messages=[]), 'test', timeout=5)
                code, retry = 200, None
            except urllib.error.HTTPError as e:
                code, retry = e.code, e.headers.get('Retry-After')
                e.close()
            t('a health 503 keeps inference at the gateway: the client gets its Retry-After and LM Studio sees nothing',
              code == 503 and retry == '5' and not Fake.seen, (code, retry, Fake.seen))
        with patch.object(llmshare, 'HUB', f'http://127.0.0.1:{_sandbox._free_port()}'), \
                patch.object(llmshare, 'LMSTUDIO', gateway.UP), patch.dict(llmshare._hub, at=0):
            plan()
            answer = llmshare.post('/v1/chat/completions', dict(model=F, messages=[]), 'test', timeout=5)
            t('a refused health connection still permits direct inference', answer.get('choices') and len(Fake.seen) == 1)
        st_ = llmshare.waiting_here()
        t('nobody waits once the queue is empty', st_ == dict(people=0, others=0), st_)

        print('worker rules: the request-line timeout, the connection count, the queued marks')
        gateway.REQUEST_LINE_TIMEOUT = 1
        idle = socket.create_connection(('127.0.0.1', gateway.PORT)); idle.settimeout(5); t0 = time.time()
        try: closed = idle.recv(1) == b''
        except OSError: closed = True
        t('a connection that sends no request line is closed after the request-line timeout', closed and 0.8 < time.time() - t0 < 3, round(time.time() - t0, 2))
        idle.close()
        late = socket.create_connection(('127.0.0.1', gateway.PORT))
        body = json.dumps(dict(model=F, messages=[], tag='late')).encode()
        late.sendall(b'POST /v1/chat/completions HTTP/1.0\r\nHost: localhost:%d\r\nX-Kind: test\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n' % (gateway.PORT, len(body)))
        time.sleep(2.5); late.sendall(body); late.settimeout(20)
        got = b''
        while True:
            x = late.recv(65536)
            if not x: break
            got += x
        late.close()
        t('a request whose body comes 2.5 s after its headers is answered (only the request line is timed)', got.startswith(b'HTTP/1.0 200'), got[:40])
        plan('slow'); Fake.slow = 2.0
        code, r, h = ask(tag='slowly')
        t('an answer that takes longer than the timeout is never cut', code == 200, code)
        gateway.REQUEST_LINE_TIMEOUT = 30
        raw(F, 'gone', close_after=0.3); time.sleep(1.0)
        t('the connection count returns to 0 after answers, streams, refusals and a client that left', gateway.conns() == 0, gateway.conns())
        lis = gateway.Server(('127.0.0.1', 0), gateway.Door); lis.socket.setblocking(False)
        c = socket.create_connection(lis.server_address); select.select([lis.socket], [], [], 2)
        conn, _ = lis.get_request(); n1 = gateway.conns()
        t('get_request: a blocking socket from a non-blocking listener, counted', conn.getblocking() and conn.gettimeout() is None and n1 == 1, (conn.getblocking(), conn.gettimeout(), n1))
        lis.shutdown_request(conn); c.close()
        class Refusing(gateway.Server):
            def verify_request(self, request, client_address): return False
        rf = Refusing(('127.0.0.1', 0), gateway.Door); threading.Thread(target=rf.serve_forever, daemon=True).start()
        c = socket.create_connection(rf.server_address); c.settimeout(5)
        try: c.recv(1)
        except OSError: pass
        c.close(); time.sleep(0.3); rf.shutdown(); rf.server_close(); lis.server_close()
        t('the verify_request-false path is counted out too', gateway.conns() == 0, gateway.conns())
        held_slot = open(os.path.join(llmshare.SLOTS, llmshare._safe(F), 'slot-0.lock'), 'a+'); fcntl.flock(held_slot, fcntl.LOCK_EX)
        held2 = open(os.path.join(llmshare.SLOTS, llmshare._safe(F2), 'slot-0.lock'), 'a+'); fcntl.flock(held2, fcntl.LOCK_EX)
        plan(); got = {}
        th = threading.Thread(target=lambda: got.update(r=ask(tag='q', kind='batch'))); th.start(); time.sleep(1.0)
        q = [m for m in llmshare.inflight() if m.get('state') == 'queued']
        fcntl.flock(held_slot, fcntl.LOCK_UN); held_slot.close(); fcntl.flock(held2, fcntl.LOCK_UN); held2.close(); th.join(10)
        mk = q[0] if q else {}
        t('a waiting request is queued in its mark with its place in every gateway\'s queue: kind, since, candidates, deadline',
          mk.get('prio') == 1 and mk.get('t0') and sorted(mk.get('cands') or []) == sorted([F, F2]) and mk.get('until', 0) > time.time() and mk.get('n'), mk)
        t('...and then answered', got.get('r') and got['r'][0] == 200, got.get('r') and got['r'][0])

        print('admission by context size: an instance takes a request while its context in flight fits its budget')
        real_par, real_set = llmshare.parallel_of, llmshare.settings
        llmshare.parallel_of = lambda m: 2                         # two slots a copy, a budget of 10,000 tokens each
        llmshare.settings = lambda: dict(families={F: dict(key=F, copies=2, context=16384, parallel=2, recycle=False, admit=dict(tokens=10000))},
                                         batch_at_once=4, headroom_gb=1)
        admission._ratio.update(at=time.time() + 3600, v=3.0)      # 3 bytes a token, as before any request of this Mac is on record
        real_free, admission.free_gib = admission.free_gib, (lambda: 64.0)   # memory to spare: the budget alone decides here
        big, small = 21000, 600                                      # bytes of prompt: ~7,000 tokens and ~200, plus 100 of answer each
        plan('slow', 'slow', 'slow', 'slow'); Fake.slow = 3.0
        got, marks_seen = {}, {}
        def go(tag, pad, delay):
            time.sleep(delay); got[tag] = ask(tag=tag, kind='batch', pad=pad, max_tokens=100, headers={'X-Step': tag})
        ths = [threading.Thread(target=go, args=a) for a in (('A', big, 0), ('B', big, 0.4), ('C', small, 0.8), ('D', big, 1.2))]
        for x in ths: x.start()
        time.sleep(2.0)
        marks_seen = {m.get('step'): m for m in llmshare.inflight()}
        for x in ths: x.join(30)
        Fake.slow = 3.0
        where = {s_[1]: s_[0] for s_ in Fake.seen}
        logged = {r_.get('step'): r_ for r_ in rows_logged(4)}
        t('a long request goes to the copy with room, though the first copy has a slot free; a short one fits beside it',
          [s_[1] for s_ in Fake.seen][:3] == ['A', 'B', 'C'] and (where.get('A'), where.get('B'), where.get('C')) == (F, F2, F), (Fake.seen, got.get('A', [0])[0]))
        d = marks_seen.get('D') or {}
        t('one that fits no copy waits, and its in-flight marker says why: the context budget',
          d.get('state') == 'queued' and 'context budget' in (d.get('wait_for') or '') and '10,000' in d.get('wait_for', ''), d)
        t('...then runs as soon as a copy has room, and its row says what it waited for',
          got.get('D', [0])[0] == 200 and where.get('D') == F and 'context budget' in (logged.get('D') or {}).get('wait_for', '') and (logged.get('D') or {}).get('waited', 0) >= 1,
          (got.get('D', [0])[0], where.get('D'), {k: (logged.get('D') or {}).get(k) for k in ('waited', 'wait_for')}))
        a = logged.get('A') or {}
        t('each row keeps the request\'s size (body bytes, estimated context), never its content',
          a.get('bytes', 0) > big and 7000 <= a.get('ctx', 0) <= 7300 and 'x' * 50 not in json.dumps(a), {k: a.get(k) for k in ('bytes', 'ctx')})
        t('every room is given back when the requests end', llmshare.load_here() == {}, llmshare.load_here())

        print('admission: a long request is never starved by short ones (backfilling, then a reservation)')
        real_reserve, llmshare.RESERVE = llmshare.RESERVE, 1
        llmshare.parallel_of = lambda m: 3
        saved = list(rows); rows[:] = [row(F)]                      # one copy of 3 slots
        plan('slow', 'slow', 'slow', 'slow')
        s_pad, e_pad = 6000, 24000                                   # ~2,100 and ~8,100 tokens: a short one fits beside another, not beside the long one
        ths = [threading.Thread(target=go, args=a) for a in (('S1', s_pad, 0), ('E', e_pad, 0.3), ('S2', s_pad, 0.6), ('S3', s_pad, 2.0))]
        for x in ths: x.start()
        for x in ths: x.join(40)
        order = [s_[1] for s_ in Fake.seen]
        t('a short request behind the long one takes the room it leaves (backfill); after RESERVE the long one keeps its place, so the next short one waits behind it',
          order == ['S1', 'S2', 'E', 'S3'] and all(got.get(k, [0])[0] == 200 for k in ('S1', 'S2', 'E', 'S3')), (order, {k: got.get(k, [0])[0] for k in ('S1', 'S2', 'E', 'S3')}))
        llmshare.RESERVE, llmshare.parallel_of, llmshare.settings, admission.free_gib = real_reserve, real_par, real_set, real_free
        rows[:] = saved
        admission._ratio.update(at=0.0, v=admission.RATIO)

        print('which code the gateway runs: its digest in /hub/health, compared by every caller')
        from localmodels import dash
        health = json.load(urllib.request.urlopen(url + '/hub/health', timeout=5))
        t('/hub/health carries the digest of the code the gateway loaded (its release digest)', health.get('code') == dash.deploy_digest(gateway.HOME), health.get('code'))
        real_h, real_up = dash.health, llmshare.hub_up
        llmshare.hub_up = lambda fresh=False: True
        try:
            got = {}
            for c in ('0' * 16, '0' * 12):                     # a release's digest, and a gateway from before releases
                dash.health = lambda fresh=False: dict(health, code=c); dash._cache.pop('stale', None); got[len(c)] = dash.door()['stale']
            dash.health = lambda fresh=False: health; dash._cache.pop('stale', None); got['same'] = dash.door()['stale']
        finally: llmshare.hub_up, dash.health = real_up, real_h; dash._cache.pop('stale', None)
        t('a gateway that runs other code than the caller reads as stale, by its own digest (either form); the same code does not',
          got == {16: True, 12: True, 'same': False}, got)
        print('a second gateway on the same port: it leaves the running one alone')
        os.makedirs(llmshare.INFLIGHT, exist_ok=True)
        mine = os.path.join(llmshare.INFLIGHT, 'running-gateway-1.json'); llmshare._write(mine, dict(hub_pid=os.getpid(), since=time.time(), state='answering'))
        port_was = gateway.PORT
        try: code2 = gateway.main()
        finally: gateway.PORT = port_was
        t("a start that finds the port taken returns 1 and leaves the running gateway's in-flight markers", code2 == 1 and os.path.exists(mine), (code2, os.path.exists(mine)))
        os.remove(mine)
        print("prefix affinity (affinity.py): a conversation's follow-ups go back to the copy that served it, while it has a free slot")
        from localmodels import affinity
        affinity._seen.clear(); plan()
        conv = lambda claim, *more: [{'role': 'system', 'content': 'You check claims.'}, {'role': 'user', 'content': claim}] + list(more)
        turn = ({'role': 'assistant', 'content': 'reading'}, {'role': 'user', 'content': 'tool result'})
        on = lambda tag: next((s[0] for s in Fake.seen if s[1] == tag), None)

        def busy(tag, messages):                           # one slow request holds a copy's only slot
            th = threading.Thread(target=ask, kwargs=dict(tag=tag, messages=messages)); th.start()
            until(lambda: any(s[1] == tag for s in Fake.seen), 10)
            return th
        plan('slow')
        th = busy('hold-1', conv('another conversation'))
        code1, _, _ = ask(tag='a1', messages=conv('claim 1')); th.join()
        code2, _, _ = ask(tag='a2', messages=conv('claim 1', *turn))
        row2 = rows_logged()[0]
        code3, _, _ = ask(tag='b1', messages=conv('claim 2'))
        row3 = rows_logged()[0]
        t('copy 1 busy: the first turn goes to copy 2', code1 == 200 and on('hold-1') == F and on('a1') == F2, Fake.seen)
        t('its follow-up goes back to copy 2 with both copies free (without the rule, copy 1)', code2 == 200 and on('a2') == F2
          and row2.get('affinity') == 'same', (on('a2'), row2.get('affinity')))
        t('a new conversation with the same system prompt is not tied to it: copy 1, nothing preferred', code3 == 200 and on('b1') == F
          and 'affinity' not in row3, (on('b1'), row3.get('affinity')))
        plan('slow')
        th = busy('hold-2', conv('claim 1', *turn, *turn))
        t0_ = time.time(); code4, _, _ = ask(tag='a3', messages=conv('claim 1', *turn, *turn, *turn)); took = time.time() - t0_; th.join()
        row4 = rows_logged(2)
        row4 = next((r_ for r_ in row4 if r_.get('seconds', 9) < 2), row4[-1])
        t('its copy busy: the follow-up takes the other copy at once and never waits for it', code4 == 200 and on('hold-2') == F2 and on('a3') == F
          and took < 2 and row4.get('affinity') == 'moved', (on('hold-2'), on('a3'), round(took, 2), row4.get('affinity')))
        plan()
        n_ = len(affinity._seen)
        ask(tag='e1', path='/v1/embeddings', messages=conv('claim 3'))
        t('embeddings are never keyed', 'affinity' not in rows_logged()[0] and len(affinity._seen) == n_ == 3, (rows_logged()[0].get('affinity'), n_, len(affinity._seen)))
        t('only digests and copy names are kept: no prompt text in memory or in the row', all(len(k) == 24 and isinstance(v[0], str) for k, v in affinity._seen.items())
          and 'claim' not in json.dumps(rows_logged(6)) and 'claim' not in repr(affinity._seen), list(affinity._seen.items())[:1])
        affinity._seen.clear()

        print('the icon: a PNG at the standard paths, drawn from the theme tokens')
        import struct, zlib
        from localmodels import icon
        def fetch(path):
            r = urllib.request.urlopen(url + path, timeout=30); return r.status, r.headers.get('Content-Type'), r.read()
        def pixel(data, x, y):
            w = struct.unpack('>I', data[16:20])[0]; at, raw = 8, b''
            while at < len(data):
                n, kind = struct.unpack('>I', data[at:at + 4])[0], data[at + 4:at + 8]
                if kind == b'IDAT': raw += data[at + 8:at + 8 + n]
                at += 12 + n
            rows = zlib.decompress(raw); o = y * (1 + 4 * w) + 1 + 4 * x
            return tuple(rows[o:o + 4])
        die = icon.DIE
        got = {path: fetch(path) for path in ('/favicon.ico', '/favicon.png', '/apple-touch-icon.png')}
        t('/favicon.ico, /favicon.png and /apple-touch-icon.png answer PNG images, 64 and 180 pixels square',
          all(c == 200 and ct == 'image/png' and d[:8] == b'\x89PNG\r\n\x1a\n' for c, ct, d in got.values())
          and [struct.unpack('>II', got[p][2][16:24]) for p in ('/favicon.ico', '/apple-touch-icon.png')] == [(64, 64), (180, 180)], {p: v[:2] for p, v in got.items()})
        d = got['/favicon.png'][2]
        t('its die is sapphire, its corner is transparent', pixel(d, 32, 32) == die + (255,) and pixel(d, 0, 0)[3] == 0, (pixel(d, 32, 32), pixel(d, 0, 0)))
        fonts = {f: fetch(f) for f in ('/libre-franklin-400.woff2', '/libre-franklin-500.woff2')}
        t('the typeface of the page answers as WOFF2 from the gateway itself, both weights',
          all(c == 200 and ct == 'font/woff2' and d[:4] == b'wOF2' for c, ct, d in fonts.values()), {f: v[:2] for f, v in fonts.items()})
        board = fetch('/pcb.svg')
        t('so does the circuit board behind it, as SVG', board[0] == 200 and board[1] == 'image/svg+xml' and board[2].lstrip().startswith(b'<svg'), board[:2])
        page = urllib.request.urlopen(url + '/', timeout=10).read()
        t('the page links it (tab, bookmarks, favorites)', b'rel="icon" type="image/png" sizes="64x64" href="/favicon.png"' in page and b'rel="apple-touch-icon"' in page)
        t('the page asks for nothing from another site', not re.search(rb'(?:src|href)="https?://(?!localhost)|url\("?https?://', page.replace(b'https://haedolabs.com', b'')), re.findall(rb'https?://[^"\' )]+', page)[:5])

        print('the demo: generic batches through the gateway, made-up records, every request named')
        from localmodels import demo
        n0 = len(open(llmshare.REQUESTS).read().strip().split('\n')); plan()
        out = demo.run(url=url, minutes=0.03, workers=3, model=F, say=lambda *x: None, seed=7)
        time.sleep(0.5)
        new = [json.loads(l) for l in open(llmshare.REQUESTS).read().strip().split('\n')[n0:]]
        t('three generic projects, as batches with their progress and steps; nothing else named',
          new and {r['project'] for r in new} == {'research', 'evals', 'docs'} and all(r.get('kind') == 'batch' and r.get('status') == 200 for r in new)
          and {r.get('run') for r in new} == {'consistency check', 'answer grading', 'summaries'} and all(r.get('run_total') and ' of ' in (r.get('step') or '') for r in new),
          (len(new), sorted({r['project'] for r in new}), new[:1]))
        t('the demo says what it did: answers, no errors', all(v['done'] > 0 and v['errors'] == 0 for v in out.values()), {k: (v['done'], v['errors']) for k, v in out.items()})
        text = demo.ledger(__import__('random').Random(1)) + demo.grading(__import__('random').Random(1)) + demo.notes(__import__('random').Random(1))
        t('its records are made up: stock lines, sums and planning notes', 'balance' in text and ' = ' in text and 'week' in text)
    finally:
        door.shutdown(); up.shutdown()


if __name__ == '__main__':
    sys.exit(main())
