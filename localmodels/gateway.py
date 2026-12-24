"""gateway - the hub's door: LM Studio's own API on http://localhost:1235, with the sharing rules applied to every request.

  localmodels gateway          # in the foreground; at login, launchd runs it (localmodels install)

For every request that makes a model work (chat, completions, embeddings, responses, messages):
  1. who: the project, the coding session, and the program, from the header X-Project (or a /p/<project>/ path),
     or else from the program on the other end of the connection (whois). X-Kind says what kind of run it is; X-Step
     what this request is for (the dash shows it); X-Run, X-Run-Total and X-Run-Done, the whole run it belongs to, and
     X-Phase, X-Phase-Total and X-Phase-Done, the phase of it (runs.py; a run's plan: POST /hub/runs).
     X-Run-ID identifies one generation, including when its display name is reused.
  2. a lease for that program on that model, kept two minutes after its last request, so no swap unloads it mid-run.
  3. a slot (llmshare.slot_any): all projects together never send LM Studio more than the model answers at once. A chat
     or ask request (a person is waiting) gets the next free slot before queued batch requests; otherwise first come,
     first served. A request whose program hung up while it waited is dropped, not sent. A program that says how long
     it will wait (X-Timeout: its own timeout in seconds; llmshare.post sends it) gets 503 with Retry-After at nine
     tenths of that, so the door's wait never outlives the program's.
  4. LM Studio answers; a streamed answer streams through as it comes. If the program hangs up during a long answer,
     the door hangs up on LM Studio too, which stops generating.
  5. one line in requests.jsonl: project, session, kind, model, seconds, waited, token counts. Never the content.
A model loaded as several copies (a family in models.json: two copies of 4 by default) is one model here: a request for it
goes to the first copy with a free slot, the first copy's slots filling before the second's, and the answer names the
model asked for. A copy that is down after a crash, or being drained for a recycle, gets nothing new while the others
answer; only when no copy is left to answer is the request held (up to 10 minutes) for the keeper to bring one back.
When LM Studio answers that the model crashed or is not loaded, or its server drops the connection, the door does not
pass that on: it waits for the keeper and sends the request once more; if that fails too, it answers 503 with
Retry-After. A genuine 400 (a bad request) passes through. The door's keeper keeps the copies loaded, loads a crashed
model again (crashes.py), takes a stalled copy out of routing and reloads it (watchdog.py: the door cuts each request in
flight there and sends it again elsewhere when nothing of it has reached the program) and recycles copies before the
crash band (recycle.py); while any program is using a model it
holds the Mac awake (caffeinate). Loading or unloading a model through the door is refused while another run is using
it (rule 3). Everything else passes straight through. If LM Studio's server is off, the door starts it (never when it is
already up: that restarts it) and tries once more.
Serves this Mac only (127.0.0.1 and ::1) and refuses web pages from other sites (Host, Origin and Sec-Fetch-Site are
checked: a browser's request from another site or port is refused, except a link that opens the dashboard page).
Switched off (maint.py): every request gets 503, or, switched off to peers only, goes to the peers' copies alone.
Paused (runs.pause, POST /hub/pause): a paused run's (or project's) requests wait here outside the queue until resumed; those
answering finish; one whose X-Timeout budget runs out first gets 503 "run paused" with Retry-After.

Peers (peers.py): a family a peer Mac has loaded with the same fingerprint is one more copy, after this Mac's own: the
next request goes to a peer only when every slot here is busy, never more than the peer said it has free for this Mac,
with the project, session, kind, step and run sent along. A peer that cannot take it (its door closed, its maintenance,
the token refused, no slot in time) answers before any byte reaches the program, so the request is sent again here. A Mac
that serves as a peer ("serve" in its settings) also listens on that address, bound to its interface, where it answers
only requests with the shared token, and only a model's work, the model listing and its own report (over_link).
"""
import fcntl, http.client, http.server, itertools, json, os, re, resource, select, socket, subprocess, sys, threading, time, traceback, urllib.parse, urllib.request

from . import HOME, VERSION, admission, affinity, batches, claims, crashes, dash, demand, errors, icon, llmshare, maint, names, ownership, peers, recycle, routing, runs, web, whois

llmshare.REMOTE = peers.LINK                            # slots on peers' copies are counted by this process's link
PORT = llmshare.HUB_PORT
UP = llmshare.LMSTUDIO
LINK_PASS = ('X-Project', 'X-Session', 'X-Kind', 'X-Step', 'X-Run', 'X-Run-Total', 'X-Run-Done', 'X-Phase', 'X-Phase-Total', 'X-Phase-Done')   # who a request is from, sent along to a peer
GEN = re.compile(r'/(chat/completions|completions|embeddings|responses|messages|chat)$')
SWAP = re.compile(r'/(load|unload)$')
PASS = ('content-type', 'authorization', 'accept', 'x-api-key', 'anthropic-version', 'anthropic-beta',
        'openai-organization', 'openai-project', 'openai-beta')
OWN = ('authorization', 'x-api-key', 'openai-organization', 'openai-project')  # client account credentials/metadata: local only
GONE = re.compile(r'crashed|no models? (?:are |is )?loaded|not loaded|model_not_found|has been unloaded|model unloaded', re.I)
# The engine's own failures (crashes.ENGINE, one list with the crash classifier's), which LM Studio answers with HTTP 400 while
# the instance may still be listed for a moment: "Channel Error" is what every request in flight gets when the generation
# thread dies; "[METAL] ... Insufficient Memory (...kIOGPUCommandBufferCallbackErrorOutOfMemory)" is the engine out of memory.
LOG_MAX, RETRY_AFTER, AWAKE_FOR = 20_000_000, 30, 600
UPSTREAM_WAIT = 3600       # seconds the gateway waits for LM Studio's answer (the watchdog cuts a stalled instance's requests long before)
CUTS = 4                   # times one request is sent again after the instance answering it stalled
RESEND_WAIT = 15           # seconds a request that failed as in a crash waits for the keeper to notice before it is sent again
PEERS_AGAIN = 30           # seconds a request deferred here waits before it asks again a peer that could not take it
# How each of LM Studio's APIs ends a stream that came out whole: OpenAI's chat and completions with `data: [DONE]`, the
# others with a last event of their own (Anthropic's messages, OpenAI's responses, LM Studio's own chat). An error event
# is an ending too: LM Studio said what went wrong, so nothing is cut short.
LAST_EVENTS = {'openai': {'error'}, 'anthropic': {'message_stop', 'error'}, 'native': {'chat.end', 'error'},
               'responses': {'response.completed', 'response.incomplete', 'response.failed', 'error'}}
FAILED_EVENTS = {'response.failed', 'error'}
UNKNOWN = dict(code='outcome_unknown', type='outcome_unknown', retryable=False,
               message='The backend may have executed a tool. Check its outcome before submitting another request.')
# What the door adds when a stream breaks off, in the stream's own format, so the program's own client reads it as an error.
CUT = {
    'openai': b'data: {"error": "LM Studio stream truncated (no terminal event)"}\n\ndata: [DONE]\n\n',
    'anthropic': b'event: error\ndata: {"type": "error", "error": {"type": "api_error", "message": "LM Studio stream truncated (no terminal event)"}}\n\n',
    'responses': b'event: error\ndata: {"type": "error", "code": "server_error", "message": "LM Studio stream truncated (no terminal event)"}\n\n',
    'native': b'event: error\ndata: {"type": "error", "error": {"type": "server_error", "message": "LM Studio stream truncated (no terminal event)"}}\n\n',
}
ICONS = {'/favicon.ico': 64, '/favicon.png': 64, '/apple-touch-icon.png': 180, '/apple-touch-icon-precomposed.png': 180}   # path -> pixels
FILES = {'/libre-franklin-400.woff2': 'font/woff2', '/libre-franklin-500.woff2': 'font/woff2',   # the dashboard's typeface (SIL OFL)
         '/pcb.svg': 'image/svg+xml'}                                                           # and the circuit board behind it; served beside the page
ANTHROPIC_ERROR = {400: 'invalid_request_error', 403: 'permission_error', 404: 'not_found_error', 409: 'invalid_request_error', 503: 'overloaded_error'}
_n, _lock, _live = itertools.count(1), threading.Lock(), {}
_marks = {}                  # this process's inflight marks: path -> record (beats() touches each, and writes again one an older reader removed)
_start = {'at': 0.0, 'since': time.time(), 'lock': threading.Lock()}
_conns = {'n': 0, 'ordinary': 0, 'lock': threading.Lock()}   # a drain ends when every accepted connection finishes
_internal = {'n': 0}         # internal errors (a 500 the gateway gave): a release on probation goes back after three
GENERATION = os.environ.get('LOCALMODELS_GEN') or None     # this worker's generation under the supervisor (None: a gateway on its own)
REQUEST_LINE_TIMEOUT = 30    # idle seconds for the request line and headers
UPLOAD_IDLE = 60             # between reads of a request body; generation has its own timeouts
BODY_LIMIT = 64_000_000      # decoded bytes, for both fixed-length and chunked uploads
MAX_CONNECTIONS = 256        # accepted connections per worker, not merely its listen backlog
OPERATOR_CONNECTIONS = 8
OPERATOR_BODY_BYTES = 65536  # room for pause and resume while inference holds the rest of the body budget
OPERATOR_READS = frozenset(('/', '/dash', '/dash/', '/hub/health', '/hub/status', '/hub/snapshot', '/hub/runs', '/hub/claims', *FILES, *ICONS))
BODY_BUDGET = 512_000_000    # decoded request bytes retained by all connections in this worker, queued ones included
RESPONSE_BUFFER = 20_000_000 # larger non-SSE responses stream instead of being buffered, unless metadata must be rewritten
RESPONSE_JSON_MAX = 256_000_000  # an unavoidable model/catalog rewrite gets a hard allocation bound
SELF = {'role': None, 'release': None, 'listeners': {}}    # what this worker is, for /hub/health (worker.py fills it)
_body_budget = {'n': 0, 'lock': threading.Lock()}


_code = {}


def code_digest():
    """The deploy digest of the code this process runs (computed once: a release never changes)."""
    if 'v' not in _code:
        from . import HOME, dash
        _code['v'] = dash.deploy_digest(HOME)
    return _code['v']


def conns():
    """The connections this process accepted and has not finished."""
    with _conns['lock']: return _conns['n']


def finish_refusal(conn):
    """Deliver the 503 before closing a socket whose client may still be writing its request."""
    until = time.monotonic() + 0.1
    try:
        conn.shutdown(socket.SHUT_WR)
        while True:
            left = until - time.monotonic()
            if left <= 0: break
            conn.settimeout(left)
            if not conn.recv(65536): break
    except OSError: pass


def holder_pid(pid):
    """The pid a hub lease is held under: the client's own; for a peer front or a client whois cannot name, the
    supervisor's (a worker's own pid ends with the worker), or this gateway's when it runs on its own."""
    return pid or int(os.environ.get('LOCALMODELS_SUPERVISOR') or 0) or os.getpid()


def mark_write(path, rec):
    """Write one of this process's inflight marks (and keep it, so the beat keeps it alive)."""
    blocker = dash.request_blocker(rec, now=time.time())
    if blocker: rec['blocker'] = blocker
    else: rec.pop('blocker', None)
    if rec.get('state') == 'queued': rec.setdefault('queued_since', blocker['since'])
    elif rec.get('state') != 'answering': rec.pop('queued_since', None)
    with _lock: _marks[path] = rec
    try: llmshare._write(path, rec)
    except OSError as e: errors.record('inflight mark: write', e)


def mark_done(path):
    """A request is over: its mark leaves the beat first, then the folder, so a beat never writes it back."""
    with _lock: _marks.pop(path, None)
    try: os.remove(path)
    except OSError: pass


# ---------------------------------------------------------------- the hub's records
def log(rec):
    """One line per request in requests.jsonl (the older half rolls over to requests.jsonl.1 past 20 MB), with the gateway
    that answered it (hub: its pid, gen: its generation under the supervisor)."""
    llmshare._append(llmshare.REQUESTS, dict(rec, hub=os.getpid(), **({'gen': GENERATION} if GENERATION else {})), roll_at=LOG_MAX)


def _lease_run(entry, run=None):
    """Expire idle models independently. In-flight requests can outlive the recent run history."""
    rec = entry['rec']
    now = time.time()
    recent = [r for r in rec.get('lately', ()) if now - r['at'] <= llmshare.STALE
              and (run is None or any(r[k] != run[k] for k in run))]
    if run is not None: recent.append(dict(run, at=now))
    rec['lately'] = recent
    rec['models'] = list(dict.fromkeys(r['model'] for r in entry['active'] + recent if r['model']))
    entry['n'] = len(entry['active'])


def begin_lease(pid, project, kind, model, who, front=None, run=None, sessions=()):
    """The hub's lease for a program that sends it requests: written at each request, refreshed while one is in flight,
    and left to age out two minutes after the last. front: the peer Mac that sent it over the link (one lease per front
    and project, so a swap here is refused while a front's batch uses the model). run, sessions: the run it names
    (runs.from_headers) and the coding session IDs a pause of it matches."""
    with _lock:
        holder = holder_pid(pid)
        path = llmshare.hub_lease_path(project, holder, front)
        e = _live.setdefault(path, dict(active=[], path=path, rec=dict(v=llmshare.VERSION, project=project, pid=holder, models=[], kind=kind, hub_pid=os.getpid(),
                                                       since=time.time(), via='hub', client=pid, app=who.get('app'), **({'from': front} if front else {}))))
        rec = e['rec']
        run = dict(model=model, run=(run or {}).get('run'), run_id=(run or {}).get('run_id'), sessions=list(sessions))
        e['active'].append(run)
        _lease_run(e, run)
        for k in ('session', 'host_session', 'harness'):
            if who.get(k): rec[k] = who[k]
        if kind != 'other': rec['kind'] = kind
        rec['beat'] = time.time()
        try:
            os.makedirs(llmshare.LEASES, exist_ok=True); llmshare._write(path, rec)
        except OSError as ex:
            e['active'].pop()
            _lease_run(e)
            if e['n'] <= 0: _live.pop(path, None)
            errors.record('hub lease: publish', ex)
            return None                                    # never run an unattributed, swap-unprotected request
        return e, run


def end_lease(lease):
    """Release the entry acquired by this request (begin_lease), even when adoption moved its file."""
    entry, run = lease
    with _lock:
        entry['active'].remove(run)
        _lease_run(entry, run)
        entry['rec']['beat'] = time.time()
        try: llmshare._write(entry['path'], entry['rec'])
        except OSError as e: errors.record('hub lease: refresh on completion', e)


def beats():
    """Every BEAT: the hub leases of programs with a request in flight are refreshed, and those idle for STALE removed;
    every inflight mark of this process is touched (a registered gateway's mark lives while touched), and one an older
    reader removed is written again."""
    while True:
        time.sleep(llmshare.BEAT)
        with _lock:
            for path, rec in list(_marks.items()):
                try: os.utime(path, None)
                except FileNotFoundError:
                    try: llmshare._write(path, rec)
                    except OSError: pass
                except OSError: pass
            for path, e in list(_live.items()):
                prior = e['rec']['models']
                _lease_run(e)
                if e['n'] > 0 or (e['rec']['models'] and prior != e['rec']['models']):
                    if e['n']: e['rec']['beat'] = time.time()
                    try: llmshare._write(path, e['rec'])
                    except OSError as ex: errors.record('hub lease: heartbeat', ex)
                elif time.time() - e['rec'].get('beat', 0) > llmshare.STALE:
                    _live.pop(path, None)
                    try: os.remove(path)
                    except OSError: pass


def rekey(old, new):
    """A new supervisor adopted this worker: the hub leases held under the old supervisor's pid move to the new one's
    (the new file written, the old one removed), so no lease names a process that is gone."""
    with _lock:
        os.environ['LOCALMODELS_SUPERVISOR'] = str(new)
        for path, e in list(_live.items()):
            if e['rec'].get('pid') != old: continue
            npath = llmshare.hub_lease_path(e['rec'].get('project'), new, e['rec'].get('from'))
            if not npath: continue
            e['rec'], e['path'] = dict(e['rec'], pid=new), npath
            _live[npath] = _live.pop(path)
            try: llmshare._write(npath, e['rec'])
            except OSError as ex: errors.record('hub lease: re-key', ex); continue
            try: os.remove(path)
            except OSError: pass


def own_kind(pid):
    """The kind of run a program says it is doing, from its own lease (a batch, a chat...), if it holds one."""
    for f in llmshare.run_leases(pid):
        try: return json.load(open(f)).get('kind')
        except (OSError, ValueError): pass
    return None


def server_up(timeout=3):
    """Whether LM Studio's server is up: only a refused connection means down (llmshare.server_up)."""
    return llmshare.server_up(timeout, UP)


_switches = []                                           # threads loading models for a person; a draining worker waits for them


def switching():
    """Whether a switch-on or a model switch started here is still loading: cut short, it could leave nothing loaded."""
    _switches[:] = [th for th in _switches if th.is_alive()]
    return bool(_switches)


def _in_background(name, fn, *args):
    th = threading.Thread(target=fn, args=args, name=name, daemon=True)
    th.start(); _switches.append(th)


def _switch_on():
    from . import models
    try:
        for w in models.switch_on(): print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {w}", flush=True)
    except Exception as e: errors.record('switch on', e)


def start_lmstudio(why='a request could not connect'):
    """LM Studio's server, started only when it is down (starting a running one restarts it and cuts every request in
    flight): one start across every process on this Mac, at most one a minute from the request path, never during
    maintenance (the person is working on LM Studio). -> whether it answers now."""
    if maint.on(): return False
    _start['at'] = time.time()
    return llmshare.start_server(why, debounce=60, url=UP)


def wait_for_start(until):
    if until is None: return start_lmstudio()
    with _start['lock']:
        worker = _start.get('worker')
        if worker is None or not worker.is_alive():
            ready = threading.Event()
            def start():
                if start_lmstudio(): ready.set()
            worker = threading.Thread(target=start, daemon=True)
            _start.update(worker=worker, ready=ready)
            worker.start()
        ready = _start['ready']
    worker.join(remaining(until))
    remaining(until)
    return ready.is_set()


def dialect(route):
    """Which of LM Studio's APIs a route is: 'anthropic' (/v1/messages), 'responses' (/v1/responses), 'native'
    (LM Studio's own /api/...), or 'openai' (chat, completions, embeddings)."""
    if route.endswith('/messages'): return 'anthropic'
    if route.endswith('/responses'): return 'responses'
    if route.startswith('/api/') and route.endswith('/chat'): return 'native'
    return 'openai'


def rename_model(obj, api, rename):
    """Substitute the requested id in this protocol's metadata only. Return whether serialization is needed."""
    if not rename or not isinstance(obj, dict): return False
    fields = [(obj, 'model')]
    if api == 'anthropic': fields.append((obj.get('message'), 'model'))
    elif api == 'responses': fields.append((obj.get('response'), 'model'))
    elif api == 'native': fields.extend([(obj, 'model_instance_id'), (obj.get('result'), 'model_instance_id')])
    changed = False
    for parent, key in fields:
        if isinstance(parent, dict) and parent.get(key) == rename[0]:
            parent[key], changed = rename[1], True
    return changed


def server_tool(tool):
    if not isinstance(tool, dict): return False
    kind = tool.get('type')
    if kind == 'namespace':
        nested = tool.get('tools')
        return isinstance(nested, list) and any(server_tool(t) for t in nested)
    if kind == 'tool_search' and tool.get('execution') == 'client': return False
    if kind == 'shell' and isinstance(tool.get('environment'), dict): return tool['environment'].get('type') != 'local'
    return kind not in ('function', 'custom', 'computer_use_preview', 'computer', 'local_shell', 'apply_patch')


def backend_tools(api, request):
    if api == 'native': return bool(request.get('integrations'))
    if api != 'responses': return False
    inputs = request.get('input')
    if isinstance(inputs, list) and any(isinstance(x, dict) and x.get('type') == 'mcp_approval_response' and x.get('approve') for x in inputs):
        return True
    tools = request.get('tools')
    return isinstance(tools, list) and any(server_tool(tool) for tool in tools)


def sse_lines(resp):
    """SSE permits LF, CRLF, and CR, including a CRLF split across reads."""
    pending, cr = [], False
    while True:
        try: chunk = resp.read1(65536)
        except (http.client.HTTPException, OSError): chunk = b''
        if cr:
            cr = False
            if chunk.startswith(b'\n'):
                pending.append(b'\r\n')
                chunk = chunk[1:]
            else: pending.append(b'\r')
            yield b''.join(pending)
            pending.clear()
            if not chunk: continue
        if not chunk: return
        if chunk.endswith(b'\r'): chunk, cr = chunk[:-1], True
        start = 0
        for end in re.finditer(rb'\r\n|[\r\n]', chunk):
            pending.append(chunk[start:end.end()])
            yield b''.join(pending)
            pending.clear()
            start = end.end()
        if start < len(chunk): pending.append(chunk[start:])


def stream_lines(resp, api, rename):
    """Yield complete SSE frames, their decoded data, and any validated terminal event."""
    frame, first = [], True
    for line in sse_lines(resp):
        if line not in (b'\n', b'\r\n', b'\r'):
            frame.append(line)
            continue
        event, parts = None, []
        for raw in frame:
            if first and raw.startswith(b'\xef\xbb\xbf'): raw = raw[3:]
            first = False
            field, _, value = raw.rstrip(b'\r\n').partition(b':')
            if value.startswith(b' '): value = value[1:]
            if field == b'event': event = value.decode('utf-8', 'replace')
            elif field == b'data': parts.append(value)
        data = b'\n'.join(parts)
        try: obj = json.loads(data) if data else None
        except (ValueError, RecursionError): obj = None
        terminal = None
        if api == 'openai' and data == b'[DONE]': terminal = 'done'
        elif isinstance(obj, dict):
            name = obj.get('type', event)
            if isinstance(name, str) and name in LAST_EVENTS[api] and (not event or event == name): terminal = name
            if api == 'openai' and obj.get('error'): terminal = 'error'
        if rename_model(obj, api, rename):
            frame = [s for s in frame if s.removeprefix(b'\xef\xbb\xbf').rstrip(b'\r\n').partition(b':')[0] != b'data']
            frame.append(b'data: ' + json.dumps(obj, separators=(',', ':')).encode() + line)
        yield b''.join(frame) + line, obj, terminal
        frame.clear()
        first = False


def visible_text(api, event):
    """First user-visible streamed text. Ignore role, reasoning and tool argument events."""
    if not isinstance(event, dict): return False
    def text(s): return isinstance(s, str) and bool(s.strip())
    delta = event.get('delta')
    if api == 'responses': return event.get('type') == 'response.output_text.delta' and text(delta)
    if api == 'native': return event.get('type') == 'message.delta' and text(event.get('content'))
    if api == 'anthropic':
        return (event.get('type') == 'content_block_delta' and isinstance(delta, dict)
                and delta.get('type') == 'text_delta' and text(delta.get('text')))
    choices = event.get('choices')
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict): continue
            delta = choice.get('delta')
            if text(choice.get('text')) or (isinstance(delta, dict) and text(delta.get('content'))): return True
    return False


def embedding_count(value):
    """Count embedding inputs without retaining data. A flat token array represents one input."""
    def tokens(v):
        return isinstance(v, list) and bool(v) and all(type(t) is int and t >= 0 for t in v)
    if isinstance(value, str) or tokens(value): return 1
    if isinstance(value, list) and value and (all(isinstance(s, str) for s in value) or all(map(tokens, value))):
        return len(value)
    return None


def agent_tags(headers):
    """Only known categories may enter shared metrics or travel to a peer."""
    from . import agent
    tags = {}
    stage, profile = headers.get('X-Hub-Stage'), headers.get('X-Hub-Profile')
    if stage in agent.STAGES: tags['stage'] = stage
    if profile in agent.PROFILES: tags['profile'] = profile
    return tags


def counts(obj):
    """The token counts in an answer or in one stream event, wherever its API puts them: `usage` (OpenAI, Anthropic's
    message_delta), `message.usage` (Anthropic's message_start), `response.usage` (OpenAI's responses), `stats` or
    `result.stats` (LM Studio's own). -> {'prompt_tokens': n, 'completion_tokens': n}, holding only what it says."""
    if not isinstance(obj, dict): return {}
    inner = lambda k, sub: obj.get(k).get(sub) if isinstance(obj.get(k), dict) else None
    out = {}
    for u in (obj.get('usage'), inner('message', 'usage'), inner('response', 'usage'), obj.get('stats'), inner('result', 'stats')):
        if not isinstance(u, dict): continue
        p = u.get('prompt_tokens') or u.get('input_tokens')
        c = u.get('completion_tokens') or u.get('output_tokens') or u.get('total_output_tokens')
        if isinstance(p, int): out['prompt_tokens'] = max(p, out.get('prompt_tokens', 0))
        if isinstance(c, int): out['completion_tokens'] = max(c, out.get('completion_tokens', 0))
    return out


def merge(a, b):
    """Counts from two stream events together: each count is the largest said (streams repeat or grow them, never shrink)."""
    return {k: max(a.get(k, 0), b.get(k, 0)) for k in set(a) | set(b)}


def _usage(u):
    u = u or {}
    return (u.get('prompt_tokens') or u.get('input_tokens') or 0), (u.get('completion_tokens') or u.get('output_tokens') or 0)


def client_gone(sock):
    """Whether the program on the other end has hung up (its socket reads as closed). It sent its whole request already,
    so anything readable now is the end."""
    try:
        r, _, _ = select.select([sock], [], [], 0)
        return bool(r) and sock.recv(1, socket.MSG_PEEK) == b''
    except (OSError, ValueError): return True


def known(model):
    """Whether the keeper knows this model (a family in the settings, or one it has seen loaded): then 'not loaded' from
    LM Studio means a crash, not a typo."""
    base = llmshare.family(model)
    if base in (llmshare.settings().get('families') or {}): return True
    return base in {llmshare.family(i) for i in (crashes._read().get('seen') or {})}


def _listed():
    """The instance ids LM Studio's server lists now (its REST API, read fresh), or None when it does not answer."""
    llmshare._api['at'] = 0.0
    ids = llmshare.api_models()
    return set(ids) if ids is not None else None


def peer_words(said):
    """What the hub records of a peer's error text: only the engine's failure words in it, if any ('' otherwise). The
    text came from the peer's LM Studio, and can quote the prompt it failed on."""
    return crashes.engine_failure(str(said or '')) or ''


def peer_states():
    """Each peer's state in a few words, for a 503 while switched off to peers only: 'm4pro down (ECONNREFUSED)'."""
    return '; '.join(f"{p['name']} {p['state']}" + (f" ({p['why']})" if p.get('why') else '') for p in peers.LINK.view()) or 'no peer configured'


def _keepalive(sock):
    """TCP keepalive on a connection to a peer: a link that dies during a long answer is noticed in about 25 s (the
    peer's system answers the probes even while its model is busy), not after the hour a read may take."""
    for level, opt, val in ((socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1), (socket.IPPROTO_TCP, getattr(socket, 'TCP_KEEPALIVE', 0x10), 10),
                            (socket.IPPROTO_TCP, getattr(socket, 'TCP_KEEPINTVL', 0x101), 5), (socket.IPPROTO_TCP, getattr(socket, 'TCP_KEEPCNT', 0x102), 3)):
        try: sock.setsockopt(level, opt, val)
        except OSError: pass


class BeforeDispatch(OSError):
    """No HTTP request bytes have been sent."""


class DeadlineExpired(TimeoutError):
    """The original admission and recovery budget is exhausted."""


def remaining(until):
    left = until - time.monotonic()
    if left <= 0: raise DeadlineExpired('request admission deadline reached')
    return left


class Upstream:
    """One request to LM Studio (or to a peer's door: base) over our own connection, so a thread watching the program
    can cut it short."""
    def __init__(self, method, path, body, headers, base=None, until=None):
        u = urllib.parse.urlsplit(base or UP)
        wait = peers.CONNECT if base else UPSTREAM_WAIT
        if until: wait = min(wait, remaining(until))
        if base:                                         # a peer: connect within seconds, then wait as long as the answer takes
            self.conn = peers.LinkConnection(u.hostname, u.port or 80, timeout=wait)   # only over the link's interface
        else: self.conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=wait)
        try:
            self.conn.connect()
            if base: _keepalive(self.conn.sock)
            self.conn.sock.settimeout(UPSTREAM_WAIT)
            if until:
                left = remaining(until)
                if base: headers['X-Timeout'] = str(min(peers.PEER_WAIT, left))
        except OSError as e:
            self.conn.close()
            raise BeforeDispatch(str(e)) from e
        try: self.conn.request(method, path, body=body, headers=headers)
        except (OSError, http.client.HTTPException):
            self.conn.close()
            raise
        self.sock = self.conn.sock                         # getresponse detaches a connection-close socket while its reader still owns the fd
        self.resp = None
        self.aborted = False

    def wait(self):
        self.resp = self.conn.getresponse()
        return self.resp

    def abort(self):
        self.aborted = True
        try: self.sock.shutdown(socket.SHUT_RDWR)
        except OSError: pass

    def chunk(self, amount=1_000_000):
        """HTTPResponse.read1 bounds memory but does not itself report an early EOF on a fixed-length body."""
        data = self.resp.read1(amount)
        if self.aborted: raise ConnectionAbortedError('upstream request cancelled')
        if not data and self.resp.length: raise http.client.IncompleteRead(b'', self.resp.length)
        return data

    def prefix(self, limit):
        """Read the body up to limit + 1 bytes so a caller can distinguish a complete body from a large one."""
        out = bytearray()
        while len(out) <= limit:
            chunk = self.chunk(min(1_000_000, limit + 1 - len(out)))
            if not chunk: break
            out.extend(chunk)
        return bytes(out)

    def close(self):
        if self.resp is not None: self.resp.close()
        try: self.conn.close()
        except OSError: pass


# ---------------------------------------------------------------- the door
class InputError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class NoConversationHost(Exception):
    """No eligible replica on the required LM Studio host."""


class NoBatchReplica(Exception):
    """The last permitted copy disappeared before admission could take its slot."""


class NoReplica(Exception):
    """The last candidate disappeared during slot admission; recheck recovery."""


class NoPeer(Exception):
    """Switched off to peers only, and no peer is left that could serve the request while it waited (down, maintenance,
    the family gone): it is answered 503 now, as on arrival, not when its slot wait runs out."""


class Paused(Exception):
    """Its run was paused while it waited in the queue: it steps out of the queue and waits for the resume (runs.pause)."""


class BatchPaused(Exception):
    """Return a durable item to its runner instead of holding the request open."""


class PausedOut(Exception):
    """Its run is still paused and the program's own budget (X-Timeout) has run out: 503 "run paused" with Retry-After."""


class Door(http.server.BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'
    server_version = f'localmodels-hub/{VERSION}'
    _sent, _dialect, _link = False, 'openai', None      # _link: the front's name, for a request that came over the link
    _stall = None                                        # the instance a forward was cut from because it stalled (watchdog.py)
    _batch_pin, _batch_peers, _batch_context = None, (), 0
    _link_pin = None
    _shifted = False                                     # the last slot order put a peer first for the CPU shift (routing.py)
    _reserved = 0                                        # decoded body bytes charged to this worker's BODY_BUDGET
    _operator = False
    _store_response, _owner, _answer_host = False, None, None
    _legacy_peers = False
    _away, _away_why = False, None                       # deferred as opportunistic work on this Mac, and a peer can take it: peers'
                                                         # copies alone; why it is deferred, for its mark
    _wanted, _skipped, _skipped_at = None, (), 0.0       # the model this request asked for, the peers it could not be sent to and when
                                                         # the last was added, for _held
    _unsafe, _dispatched, _until = False, False, None
    _sessions = ()                                       # the coding session IDs a session pause matches (runs.session_paused)

    def log_message(self, *a): pass

    def setup(self):
        self.timeout = REQUEST_LINE_TIMEOUT                  # (StreamRequestHandler.setup applies it to the connection)
        self._header_deadline = time.monotonic() + REQUEST_LINE_TIMEOUT
        super().setup()

    def parse_request(self):
        ok = super().parse_request()
        if not ok: return False
        if time.monotonic() > getattr(self, '_header_deadline', time.monotonic()):
            self.close_connection = True
            self._send(408, dict(error='request line and headers exceeded their absolute time limit'))
            return False
        self.connection.settimeout(None)
        return ok

    def _reserve_body(self, n):
        if n <= 0: return
        with _body_budget['lock']:
            limit = BODY_BUDGET if self._operator else BODY_BUDGET - OPERATOR_BODY_BYTES
            if _body_budget['n'] + n > limit:
                raise InputError(429, 'too much request data in flight; retry after an existing upload or request finishes')
            _body_budget['n'] += n
        self._reserved += n

    def _release_body(self):
        with _body_budget['lock']:
            _body_budget['n'] = max(0, _body_budget['n'] - self._reserved)
        self._reserved = 0

    def end_headers(self):
        if getattr(self, '_run_id', None): self.send_header('X-Run-ID', self._run_id)
        try:                                                 # every answer says when maintenance is announced or on
            h = maint.header(maint.read())
            if h: self.send_header('X-Hub-Maintenance', h)
        except Exception as e: errors.record('maintenance header', e)
        super().end_headers()

    def _send(self, code, obj, retry_after=None, admission=None, batch_hold=None):
        if self._dialect == 'anthropic' and code >= 400 and isinstance(obj, dict) and isinstance(obj.get('error'), str):
            obj = dict(type='error', error=dict(type=ANTHROPIC_ERROR.get(code, 'api_error'), message=obj['error']))   # as Anthropic's SDKs read it
        b = json.dumps(obj).encode()
        try:
            self.send_response(code); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(b)))
            self.send_header('Cache-Control', 'no-store'); self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            if retry_after: self.send_header('Retry-After', str(int(retry_after)))
            if admission: self.send_header('X-Hub-Admission', admission)
            if isinstance(obj, dict) and obj.get('error') == UNKNOWN: self.send_header('x-should-retry', 'false')
            if batch_hold: self.send_header('X-Batch-' + batch_hold, '1')
            self.end_headers(); self.wfile.write(b)
        except (BrokenPipeError, ConnectionResetError, OSError): pass
        self._sent = True
        return code, {}

    def _raw(self, code, data, ctype):
        try:
            self.send_response(code); self.send_header('Content-Type', ctype); self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store'); self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            if ctype.startswith('text/html'):
                self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                 "connect-src 'self'; img-src 'self' data:; font-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
            self.end_headers(); self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, OSError): pass
        self._sent = True
        return code, {}

    def _allowed(self):
        """A loopback Host; an Origin, if any, that is the gateway's own; and from a browser (Sec-Fetch-Site, which
        programs do not send) only the dashboard's own requests or an address typed in. A browser sends no Origin on a
        cross-site <img>, <script>, <iframe> or link, so the Origin alone lets those through; of them only a top-level
        navigation to the dashboard page is served, so a link to it from another site still opens it."""
        host = (self.headers.get('Host') or '').lower()
        if host not in (f'localhost:{PORT}', f'127.0.0.1:{PORT}', f'[::1]:{PORT}'): return False
        o = self.headers.get('Origin')
        if o and not re.match(rf'^https?://(localhost|127\.0\.0\.1|\[::1\]):{PORT}$', o): return False
        site = (self.headers.get('Sec-Fetch-Site') or '').lower()
        if site in ('', 'same-origin', 'none'): return True
        return (self.command == 'GET' and self.path.split('?')[0] == '/' and (self.headers.get('Sec-Fetch-Mode') or '').lower() == 'navigate'
                and (self.headers.get('Sec-Fetch-Dest') or '').lower() == 'document')

    def _body(self):
        """The request body: by Content-Length, or chunked (some HTTP libraries send it so)."""
        lengths = self.headers.get_all('Content-Length', [])
        encodings = self.headers.get_all('Transfer-Encoding', [])
        self.connection.settimeout(UPLOAD_IDLE)
        try:
            if encodings:
                if lengths or [e.lower().strip() for e in encodings] != ['chunked']: raise InputError(400, 'invalid transfer encoding')
                return self._chunks()
            if not lengths: return b''
            if len(lengths) != 1 or not re.fullmatch(r'[0-9]+', lengths[0]): raise InputError(400, 'invalid Content-Length')
            digits = lengths[0].lstrip('0') or '0'
            if len(digits) > len(str(BODY_LIMIT)) or int(digits) > BODY_LIMIT: raise InputError(413, 'request body too large')
            n = int(digits)
            self._reserve_body(n)
            data = self.rfile.read(n)
            if len(data) != n: raise InputError(400, 'incomplete request body')
            return data
        except socket.timeout: raise InputError(408, 'request body timed out')
        finally: self.connection.settimeout(None)

    def _chunks(self):
        out = bytearray()
        while True:
            line = self.rfile.readline(65537)
            size = line.partition(b';')[0].rstrip(b'\r\n')
            if len(line) > 65536 or not line.endswith(b'\r\n') or not re.fullmatch(rb'[0-9a-fA-F]+', size):
                raise InputError(400, 'invalid chunk size')
            n = int(size, 16)
            if len(out) + n > BODY_LIMIT: raise InputError(413, 'request body too large')
            if not n: break
            self._reserve_body(n)
            data = self.rfile.read(n)
            if len(data) != n or self.rfile.read(2) != b'\r\n': raise InputError(400, 'incomplete chunk')
            out.extend(data)
        total = 0
        while total < 65536:
            line = self.rfile.readline(65537 - total)
            if line == b'\r\n': return bytes(out)
            if not line.endswith(b'\r\n') or b':' not in line: break
            total += len(line)
        raise InputError(400, 'invalid chunk trailers')

    def do_GET(self): self.any('GET')
    def do_POST(self): self.any('POST')
    def do_PUT(self): self.any('PUT')
    def do_DELETE(self): self.any('DELETE')
    def do_OPTIONS(self): self._send(403, dict(error='forbidden: local clients only (Host must be localhost; cross-origin browser requests are rejected)'))

    def any(self, method):
        self._run_id, self._sessions = None, ()
        self._away, self._away_why, self._wanted, self._skipped, self._skipped_at = False, None, None, (), 0.0
        route = self.path.split('?', 1)[0]
        if route.startswith('/hub/'): route = route.rstrip('/')
        self._operator = not self.server.link and ((method == 'GET' and route in OPERATOR_READS)
                          or (method == 'POST' and route in ('/hub/pause', '/hub/resume')))
        if not self._operator:
            with _conns['lock']:
                full = _conns['ordinary'] >= MAX_CONNECTIONS - OPERATOR_CONNECTIONS
                if not full: _conns['ordinary'] += 1
            if full:
                self._dialect = dialect(route)
                self._send(503, dict(error='gateway request capacity reached; retry shortly'), retry_after=5, admission='capacity')
                self.close_connection = True
                finish_refusal(self.connection)
                return
        try: self._any(method)
        except InputError as e:
            self.close_connection = True
            self._send(e.status, dict(error=str(e)), admission='capacity' if e.status == 429 else None)
        except (BrokenPipeError, ConnectionResetError): pass
        except Exception as e:                               # never a bare reset: the client gets an answer, the error record the reason
            errors.record(f"{method} {self.path.split('?')[0]}", e); _internal['n'] += 1
            if not self._sent:
                if self._unsafe and self._dispatched: self._send(422, dict(error=UNKNOWN))
                else: self._send(500, dict(error=f'internal gateway error: {type(e).__name__}: {e}'))
        finally:
            self._release_body()
            if not self._operator:
                with _conns['lock']: _conns['ordinary'] -= 1

    def _any(self, method):
        if getattr(self.server, 'link', False): return self.over_link(method)
        if not self._allowed(): return self._send(403, dict(error='forbidden: local clients only (Host must be localhost; cross-origin browser requests are rejected)'))
        path, project = self.path, self.headers.get('X-Project')
        if path.startswith('/hub/'): return self.hub(method, path)
        if method == 'GET' and path.split('?')[0] in ('/', '/dash', '/dash/'): return self._raw(200, web.page(), 'text/html; charset=utf-8')
        if method == 'GET' and path.split('?')[0] in ICONS: return self._raw(200, icon.png(ICONS[path.split('?')[0]]), 'image/png')
        if method == 'GET' and path.split('?')[0] in FILES: return self._raw(200, web.asset(path.split('?')[0][1:]), FILES[path.split('?')[0]])
        m = re.match(r'^/p/([A-Za-z0-9._ -]{1,80})(/.*)$', path)
        if m: project, path = project or m.group(1), m.group(2)
        body = self._body()
        bad_json = False
        try: j = json.loads(body) if body else {}
        except ValueError: j, bad_json = {}, True
        if not isinstance(j, dict): j, bad_json = {}, True
        route = path.split('?')[0].rstrip('/')
        path = route + ('?' + path.split('?', 1)[1] if '?' in path else '')   # LM Studio's router knows no trailing slash
        route = route.lower()
        self._dialect = dialect(route)
        if method == 'POST' and SWAP.search(route):
            return self._swap(path, body, j, route.endswith('/unload'))
        if method == 'POST' and GEN.search(route):
            if bad_json: return self._send(400, dict(error='generation requests require a JSON object body'))
            if not isinstance(j.get('model'), str) or not j['model'].strip():
                return self._send(400, dict(error='generation requests require a nonempty model id'))
            return self.generate(path, body, j, project)
        return self.forward(method, path, body, False)

    def _swap(self, path, body, j, unloading):
        with llmshare.swapping(wait=0) as got:
            if not got: return self._send(409, dict(error='another model change is in progress'))
            names = {str(j[k]) for k in ('model', 'identifier', 'instance_id') if j.get(k)}
            rows, ok = llmshare.loaded(fresh=True, force=True, sure=True)
            if not ok: return self._send(409, dict(error='swap refused: the loaded instances could not be read'))
            targets = names | {r['id'] for r in rows if not names or r.get('key') in names}
            with llmshare.swap_guard(targets) as why:
                if why: return self._send(409, dict(error='swap refused: ' + '; '.join(why) + '. Retry when it finishes.'))
                before = _listed() if unloading else None
                self.forward('POST', path, body, False, watch_client=False)   # keep the swap reserved through its upstream result
                if before:
                    after = _listed()
                    if after is not None and before - after: crashes.unloaded_now(sorted(before - after))
                llmshare.loaded(fresh=True, force=True)

    def _switch_options(self):
        def invalid_constant(value):
            raise ValueError(value)
        try: options = json.loads(self._body() or b'{}', parse_constant=invalid_constant)
        except (ValueError, RecursionError): options = None
        if not isinstance(options, dict): raise InputError(400, 'model switch options must be a JSON object')
        for flag in ('force', 'peers', 'serve'):
            if flag in options and not isinstance(options[flag], bool): raise InputError(400, f'{flag} must be a JSON boolean')
        return options

    def _switch_request(self):
        try: j = json.loads(self._body() or b'{}')
        except (ValueError, RecursionError): j = None
        if not isinstance(j, dict): return self._send(400, dict(ok=False, error='a switch request is a JSON object'))
        host = self.client_address[0]
        pid = whois.peer_pid(self.client_address[1], PORT, '[::1]' if ':' in host else '127.0.0.1') or 0
        project = self.headers.get('X-Project') or (whois.identity(pid) if pid else {}).get('project')
        return self._send(*demand.put(project, j.get('model'), j.get('queued'), j.get('why', ''), j.get('context'), j.get('parallel'), j.get('id'), pid))

    def _switch_on_now(self):
        if not maint.switched_off(): return self._send(200, dict(ok=True, note='not switched off', maintenance=maint.view()))
        _in_background('switch-on', _switch_on)
        return self._send(202, dict(ok=True, note='switching on: the families loaded before are being loaded'))

    def over_link(self, method):
        """A request from a peer's hub (this Mac serves as a peer): only with the shared token, never from a web page, and
        only what a front needs: a model's work, the model listing, this Mac's report, and switching its local models off
        and on, and requesting a downloaded embedding from this Mac's instance manager. General model loads, unloads,
        recycles, maintenance windows and the dashboard stay on loopback."""
        if self.headers.get('Origin'): return self._send(403, dict(error='forbidden: requests with an Origin header are not accepted on the peer link'))
        if not peers.token_ok(self.headers.get('X-Hub-Token')):
            return self._send(401, dict(error='unauthorized: missing or invalid X-Hub-Token (peer-token)'))
        if (self.headers.get('Host') or '').lower() not in self.server.hosts: return self._send(403, dict(error='forbidden: Host does not match the link listener address'))
        self._link = llmshare.clean(self.headers.get('X-Hub-From'), 40) or 'a peer'
        self._link_pin = self.headers.get('X-Hub-Fingerprint')
        path = self.path
        route = path.split('?')[0].rstrip('/').lower()
        if method == 'POST' and route in batches.INFERENCE_PATHS: return self.batch_inference(route)
        if method == 'GET' and route == '/hub/peer': return self._send(200, peers.report(self._link))
        if method == 'POST' and route == peers.EMBED_ROUTE:
            from . import models
            try: req = json.loads(self._body())
            except ValueError: req = None
            return self._send(*models.request_embeddings(req.get('models') if isinstance(req, dict) else None))
        if method == 'GET' and route == '/hub/health':
            return self._send(200, dict(ok=True, hub='local-models', version=VERSION, name=peers.me(), maintenance=maint.view(), handoff=1, code=code_digest()))
        if method == 'GET' and route in ('/v1/models', '/api/v0/models', '/api/v1/models'): return self.forward('GET', path, b'', False)
        if method == 'POST' and route in ownership.ROUTES.values():
            if self.headers.get('X-Conversation-Host') != ownership.host():
                return self._send(503, dict(error='the originating LM Studio host is unavailable'), retry_after=5)
            route = next(k for k, alias in ownership.ROUTES.items() if alias == route)
            path = route + path[len(path.split('?')[0]):]
        if method == 'POST' and GEN.search(route) and not SWAP.search(route):
            body = self._body()
            try: j = json.loads(body) if body else {}
            except ValueError: j = None
            if not isinstance(j, dict): return self._send(400, dict(error='generation requests require a JSON object body'))
            if not isinstance(j.get('model'), str) or not j['model'].strip():
                return self._send(400, dict(error='generation requests require a nonempty model id'))
            self._dialect = dialect(route)
            return self.generate(path.split('?')[0].rstrip('/') + ('?' + path.split('?', 1)[1] if '?' in path else ''), body, j, self.headers.get('X-Project'))
        if method == 'POST' and route == '/hub/off':
            from . import models
            j = self._switch_options()
            why = llmshare.clean(j.get('why'), 100)
            return self._send(*models.switch_off(j.get('force', False), f'from {self._link}' + (f': {why}' if why else '')))
        if method == 'POST' and route == '/hub/on':
            self._body()
            return self._switch_on_now()
        return self._send(403, dict(error=f'forbidden on the peer link: only inference endpoints, the model list, /hub/peer, /hub/health and POST /hub/off, /hub/on, {peers.EMBED_ROUTE} are served'))

    # ---- a request that makes a model work
    def batch_inference(self, route):
        value = self.headers.get('X-Batch-Pin') or ''
        if not re.fullmatch('[0-9a-f]{64}', value): return self._send(400, dict(error='a model fingerprint is required'))
        if route in batches.GENERATION_ROUTES.values() and not re.fullmatch('[0-9a-f]{32}', self.headers.get('X-Run-ID') or ''):
            return self._send(400, dict(error='generation-bound inference requires X-Run-ID'))
        if not self._link and not self.headers.get('X-Run-ID'):
            # Detached legacy runners must yield to recovery before their run names can be resolved again.
            return self._send(503, dict(error='local pinned inference requires X-Run-ID'), retry_after=1)
        context = self.headers.get('X-Batch-Context')
        if context is not None:
            if not re.fullmatch('[1-9][0-9]{0,9}', context):
                return self._send(400, dict(error='X-Batch-Context must be a positive context length'))
            self._batch_context = int(context)
        elif self.headers.get('X-Step') == 'batch item':
            # Legacy agent runners identified their turns but did not send their trimming context.
            return self._send(503, dict(error='agent inference requires the saved batch context'), retry_after=5)
        body = self._body()
        try: j = json.loads(body)
        except ValueError: j = None
        if not isinstance(j, dict) or not isinstance(j.get('model'), str) or not j['model'] or j.get('stream'):
            return self._send(400, dict(error='a non-streaming request with a model is required'))
        self._batch_pin = value
        self._batch_peers = set((self.headers.get('X-Batch-Peers') or '').split(',')) - {''}
        try: runs.decode_batch_names(self.headers)
        except ValueError as e: return self._send(400, dict(error=str(e)))
        return self.generate(batches.INFERENCE_PATHS[route], body, j, self.headers.get('X-Project'))

    def _conversation(self, path, j):
        route = path.split('?')[0].rstrip('/').lower()
        self._store_response = route in ownership.ROUTES and j.get('store') is not False
        self._owner = self._answer_host = None
        self._history = 0
        if route not in ownership.ROUTES: return
        self._conversation_api = dialect(route)
        previous = j.get('previous_response_id')
        if previous is None: return
        if not isinstance(previous, str) or not previous.strip():
            return 400, 'previous_response_id must be a nonempty string'
        self._owner, self._history = ownership.resolve(self._conversation_api, previous)
        if not self._owner:
            return 400, 'unknown, expired, or ambiguous previous_response_id; start a new conversation with its history'
        if self._link and self._owner != ownership.host():
            return 503, 'the originating LM Studio host is unavailable on this link'

    def _context_need(self, body, j, model, embeds):
        window = admission.window(model)
        need = admission.estimate(body, j, window, not embeds)
        if self._history is None: return window or max(65536, need)
        need += self._history
        return min(window, need) if window else need

    def _remember_response(self, obj, peer, usage=None):
        if not self._store_response or not isinstance(obj, dict): return
        api = self._conversation_api
        # Some terminal SSE frames carry the type only on the event: line.
        kind = obj.get('type')
        if kind and kind not in ('chat.end', 'response.completed', 'response.incomplete'): return
        prompt, completion = _usage(usage or counts(obj))
        tokens = None
        if type(prompt) is int and type(completion) is int and prompt > 0 and completion > 0:
            tokens = prompt + completion
            if self._history and prompt < self._history: tokens += self._history
        obj = obj.get('result' if api == 'native' else 'response', obj)
        if not isinstance(obj, dict): return
        value = obj.get('response_id' if api == 'native' else 'id')
        if isinstance(value, str) and value:
            ownership.remember(api, value, self._answer_host if peer else ownership.host(), tokens)

    def _candidates(self, model, skip=(), kind=None, prefer=None, plan=None):
        """The copies this request may go to right now, in the order it takes them: the model's loaded copies, less those
        down after a crash or being drained for a recycle, and the family's copies on peers (peers.LINK: those up, with
        the same model, and not skipped because this request failed there), in the slot order of routing.order: a person
        waiting (chat, ask) takes this Mac's copies first, anything else each Mac's first copy before a second copy on
        any one Mac; while this Mac's CPU is saturated, the peers' first for every kind; prefer (the conversation's own
        copy, affinity.py) first. A request that names one copy goes to that copy, or to its siblings when that copy is
        down, draining or stalled. [] when nothing can answer: the door then holds, or answers 503, never forwards the
        bare id. A request that came over the link is answered here only (no chains of Macs). Switched off to peers only:
        the peers' copies alone, a full one included (waited for as a slot here is); the same for one request deferred here
        as opportunistic work (self._away). self._shifted: whether the CPU shift
        put peers first in the last order built."""
        if maint.peers_only() or self._away: out = []
        else:
            away = crashes.down_copies(model) | recycle.draining() | crashes.stalled_copies(model)
            out = [c for c in llmshare.copies(model, pinned=bool(self._batch_pin)) if c not in away]
            if not out and llmshare.family(model) != model:
                out = [c for c in llmshare.copies(llmshare.family(model), pinned=bool(self._batch_pin)) if c not in away]
            if self._link and out and llmshare.family(model) not in (llmshare.settings().get('families') or {}):
                # An embedding requested by a front need not be in local settings. Never forward an unlisted id for JIT loading.
                loaded = {r['id'] for r in llmshare.loaded() if r['state'] != 'LOADING'}
                out = [c for c in out if c in loaded]
        if (self._batch_pin or self._link_pin) and out:
            rows, ok = llmshare.loaded(sure=True)
            ids = {r['id'] for r in rows if ok and r['state'] != 'LOADING' and r['id'] in out
                   and (r.get('context') or 0) >= self._batch_context
                   and (not self._batch_pin or batches.pin(peers.fingerprint(r)) == self._batch_pin)
                   and (not self._link_pin or peers.offer_pin(peers.fingerprint(r)) == self._link_pin)}
            out = [c for c in out if c in ids]
        there = []
        self._legacy_peers = False
        if self._owner and self._owner != ownership.host(): out = []
        if not self._unsafe and not self._link and (llmshare.family(model) == model or not out):
            there = peers.LINK.replicas(model, skip, full=maint.peers_only() or self._away or bool(self._owner))
            if self._store_response or self._owner:
                hosts = {c: peers.LINK.conversation_host(c) for c in there}
                self._legacy_peers = any(not host for host in hosts.values())
                there = [c for c, host in hosts.items() if host and (not self._owner or host == self._owner)]
            if self._batch_pin:
                there = [c for c in there if peers.split(c)[1] in self._batch_peers
                         and batches.pin(peers.LINK.batch_fingerprint(c, self._batch_context)) == self._batch_pin]
        shifted = bool(there) and routing.saturated()
        got = routing.order(out, there, kind, peers.LINK.first_free, prefer, shifted, routing.peer_saturated, plan=plan)
        self._shifted = shifted and bool(got) and peers.split(got[0])[1] is not None
        return got

    def _check_run(self, project, run):
        if self._run_id and not self._link: runs.active(self._run_id, project, run)

    def _inactive_run(self, error):
        if self._batch_pin: return self._send(409, dict(error=str(error)), batch_hold='Ended')
        return self._send(400, dict(error=str(error)))

    def _session_pause(self, pause, j):
        """POST /hub/pause or /hub/resume with {"session", "harness"?, "why"?}: one coding session's requests (runs.pause_session).
        With X-Project, only a session this Mac has seen in that project (dash.session_facts): a request of it now, a live
        claim, or its record."""
        sid, harness = j.get('session'), j.get('harness')
        if not isinstance(sid, str) or not sid.strip() or len(sid) > 200 or any(k in j for k in ('project', 'run', 'run_id', 'key')):
            return self._send(400, dict(error='a session pause takes {"session", "harness"?, "why"?} and no project, run or key'))
        if harness is not None and harness not in llmshare.HARNESS_NAMES:
            return self._send(400, dict(error=f"harness must be one of {', '.join(llmshare.HARNESS_NAMES)}"))
        known, projects = dash.session_facts(sid)
        scope = self.headers.get('X-Project')
        if scope and scope not in projects: return self._send(403, dict(error='that session has no request, claim or record in this project'))
        if not pause:
            gone = runs.resume_session(sid)
            return self._send(200, dict(ok=True, resumed=[names.pause(r) for r in gone], still=None, note=None if gone else 'that session was not paused'))
        try: rec, new = runs.pause_session(sid, harness or known, j.get('why') or '', projects)
        except ValueError as e: return self._send(400, dict(error=str(e)))
        return self._send(200, dict(ok=True, paused=names.pause(rec), new=new, words=names.pause_words(rec)))

    def _held(self, project, run, run_id, kind):
        """The pause that holds this request, else its deferral as opportunistic work (runs.deferred_for), unless a peer can
        take the deferred request: then nothing holds it and self._away keeps it off this Mac's copies. A durable batch's
        runner defers its own job before it dispatches (batches.background_hold), and a request that came over the link is
        the front's to defer, so both wait for a pause alone."""
        self._away, self._away_why = False, None
        p = runs.paused_for(project, run, run_id, self._sessions)
        if p or self._batch_pin or self._link: return p
        d = runs.deferred_for(project, run, kind)
        if d and self._wanted:                               # deferred from this Mac's replicas alone: a peer that serves the model
            self._away = True                                # takes it, a full one waited for as a slot here is
            if not self._candidates(self._wanted, self._skipped) and self._skipped and time.monotonic() - self._skipped_at >= PEERS_AGAIN:
                self._skipped.clear()                        # a peer that could not take it earlier is asked again
            if not self._candidates(self._wanted, self._skipped): self._away = False
            else: self._away_why = d['deferred']
        return None if self._away else d

    def _to_peers(self, project, run, kind):
        """Whether this request is deferred here as opportunistic work and goes to a peer, looked at now (_held)."""
        self._held(project, run, self._run_id, kind)
        return self._away

    def _pause_hold(self, project, run, rec, mark, until=None):
        """Wait while this request's run (or its project) is paused (runs.pause) or deferred as opportunistic work
        (runs.classify): out of the queue, its mark 'paused', so no request waits behind it; requests already answering are
        not touched. -> seconds held. PausedOut when the program's own budget runs out first; ConnectionAbortedError when the
        program hangs up."""
        p = self._held(project, run, rec.get('run_id'), rec.get('kind'))
        if not p: return 0.0
        runs.session_saw(self._sessions, project)
        if self._batch_pin: raise BatchPaused
        h0 = time.time()
        rec.pop('away', None)
        rec.update(state='paused', copy=None, cands=[], until=None, paused_at=h0, **({'deferred': p['deferred']} if p.get('deferred') else {}))
        mark_write(mark, rec)
        try:
            while p:
                self._check_run(project, run)
                if client_gone(self.connection): raise ConnectionAbortedError('client closed the connection while its run was paused')
                if until and time.monotonic() >= until: raise PausedOut(p, time.time() - h0)
                time.sleep(min(runs.PAUSE_LOOK, max(0, until - time.monotonic())) if until else runs.PAUSE_LOOK)
                runs.session_saw(self._sessions, project)            # its session may have been paused while it waits
                p = self._held(project, run, rec.get('run_id'), rec.get('kind'))
                if p and p.get('deferred') != rec.get('deferred'):   # the reason changed, or a pause took over from a deferral
                    rec['blocked_at'] = time.time()                  # the hold goes on; its blocker is new
                    if p.get('deferred'): rec['deferred'] = p['deferred']
                    else: rec.pop('deferred', None)
                    mark_write(mark, rec)
        finally: runs.session_saw(self._sessions, project)
        resumed = time.time()
        rec.pop('paused_at', None); rec.pop('deferred', None); rec.pop('blocked_at', None)
        rec.update(state='queued', t0=resumed, paused=rec.get('paused', 0) + resumed - h0)
        mark_write(mark, rec)
        return resumed - h0

    def _hold(self, model, rec, mark, t0, until=None):
        """Wait while no copy can answer: the model crashed and is loading again, or the only copy is being recycled.
        Up to HOLD seconds in all, or until the program's own budget runs out. -> seconds held."""
        h0 = time.monotonic()
        until = min(t0 + crashes.HOLD, until) if until else t0 + crashes.HOLD
        while not self._candidates(model) and time.monotonic() < until:
            self._check_run(rec['project'], rec.get('run'))
            if self._held(rec['project'], rec.get('run'), self._run_id, rec.get('kind')): break
            if self._owner or self._legacy_peers: break
            if maint.peers_only(): break                  # nothing comes back here: a request no peer takes is answered at once
            if crashes.reloading(model): state = 'held: reloading after a crash'
            elif recycle.draining() & set(llmshare.copies(llmshare.family(model))) or model in recycle.draining(): state = 'held: instance being recycled'
            elif crashes.stalled_copies(model): state = 'held: instance stalled, being reloaded'
            elif llmshare.listing_age() > 1e8 and time.monotonic() - h0 < 30: state = 'held: waiting for the first model listing'   # a gateway just started
            else: break                                   # nothing loaded and nothing on the way: generate answers at once
            if rec.get('state') != state:
                rec.update(state=state); mark_write(mark, rec)
            if client_gone(self.connection): break
            time.sleep(min(1, max(0, until - time.monotonic())))
        return time.monotonic() - h0

    def generate(self, path, body, j, project):
        if not isinstance(j, dict) or not isinstance(j.get('model'), str) or not j['model'].strip():
            return self._send(400, dict(error='generation requests require a nonempty model id'))
        t0, host, front = time.time(), self.client_address[0], self._link
        started = time.monotonic()
        self._stream_start, self._first_content = started, None
        tags = agent_tags(self.headers)
        embeds = path.split('?')[0].rstrip('/').endswith('/embeddings')
        inputs = embedding_count(j.get('input')) if embeds else None
        refusal = self._conversation(path, j)
        if refusal: return self._send(refusal[0], dict(error=refusal[1]))
        if front:                                          # over the link: the front named the program; nothing here to look up
            pid, who = 0, dict(app=f'peer gateway {front}')
        else:
            pid = whois.peer_pid(self.client_address[1], PORT, '[::1]' if ':' in host else '127.0.0.1') or 0
            who = whois.identity(pid) if pid else {}
        project = llmshare.clean(project or who.get('project') or 'unknown', 80) or 'unknown'
        sid = llmshare.clean(self.headers.get('X-Session') or who.get('session'), 120) or None
        harness = self.headers.get('X-Hub-Harness') if front else who.get('harness') if sid == who.get('session') else None   # an X-Session tag is not the harness's session
        who = dict(who, session=sid, harness=harness if harness in llmshare.HARNESS_NAMES else None)
        self._sessions = () if self._batch_pin else tuple(s for s in (who.get('session'), who.get('host_session')) if s)
        kind = 'batch' if self._batch_pin else llmshare.clean(self.headers.get('X-Kind'), 20).lower()
        if kind not in llmshare.KINDS: kind = (own_kind(pid) if pid else None) or 'other'
        step = llmshare.clean(self.headers.get('X-Step'), 120) or None
        # The authenticated front owns the plan; a peer need not share its state directory.
        try:
            if len(self.headers.get_all('X-Run-ID', [])) > 1: raise ValueError('one X-Run-ID required')
            if front and self.headers.get('X-Run-ID'):
                run = runs.from_headers(self.headers)
                rid = self.headers['X-Run-ID']
                if not run or not re.fullmatch('[0-9a-f]{32}', rid): raise ValueError('invalid linked run')
                run['run_id'] = rid
            else: run = runs.from_headers(self.headers, project)
        except runs.InactiveRun as e: return self._inactive_run(e)
        except ValueError as e: return self._send(400, dict(error=str(e)))
        self._run_id = run.get('run_id')
        model = llmshare.clean(j.get('model'), 200)
        try: xt = float(self.headers.get('X-Timeout') or 0)
        except ValueError: xt = 0
        until = self._until = started + 0.9 * min(86400.0, xt) if xt > 0 else None
        self._unsafe = backend_tools(self._dialect, j)
        if front and self._unsafe:
            return self._send(422, dict(error='requests that execute backend tools require a local gateway connection'))
        code, usage, waited, chosen, held, note, tries, peer = 0, {}, 0.0, model, 0.0, None, 0, None
        paused, runname = 0.0, run.get('run')
        cpu0, shifted = routing.ticks(), False           # this Mac's CPU over the request (its row's cpu), and whether the shift applied
        lease = None
        mark, need, room, prefer = None, 0, [None], None   # what the finally reads, whatever fails before the request goes out
        try:                                               # from the lease on: the finally always releases it and the marker
            with llmshare.family_access([model]) as available:
                if not available:
                    note = 'model swap in progress'
                    code, _ = self._send(503, dict(error=note), retry_after=1)
                    return
                lease = begin_lease(pid, project, kind, model, who, front, run, self._sessions)
                if lease is None:
                    code, note = 503, 'could not publish the request lease; refusing to run without swap protection'
                    self._send(code, dict(error=note), retry_after=RETRY_AFTER)
                    return
            n = next(_n)
            mark = os.path.join(llmshare.INFLIGHT, f'{os.getpid()}-{n}.json')
            rec = dict(hub_pid=os.getpid(), pid=pid, project=project, session=who.get('session'), host_session=who.get('host_session'),
                       **({'harness': who['harness']} if who.get('harness') else {}), kind=kind, model=model, app=who.get('app'), since=t0, t0=t0, n=n, prio=0 if kind in llmshare.PEOPLE else 1,
                       state='queued', cands=[], until=None, **({'gen': GENERATION} if GENERATION else {}), **({'step': step} if step else {}), **run,
                       **({'via': 'link', 'from': front} if front else {}))
            try: os.makedirs(llmshare.INFLIGHT, exist_ok=True)
            except OSError as e: errors.record('inflight folder', e)
            mark_write(mark, rec)

            def publish(cands, u):                         # the queued mark: this request's place in every gateway's queue
                rec.update(state='queued', copy=None, cands=list(cands), until=round(u, 1)); mark_write(mark, rec)
            sent_along = {k: llmshare.clean(v, 120) for k, v in ((k, self.headers.get(k)) for k in LINK_PASS) if v}
            sent_along.update({'X-Project': project, 'X-Kind': kind, **({'X-Session': who['session']} if who.get('session') else {}),
                               **({'X-Hub-Harness': who['harness']} if who.get('session') and who.get('harness') else {})})
            if tags: sent_along.update({'X-Hub-' + k.title(): v for k, v in tags.items()})
            if runname: sent_along['X-Run'] = runname
            if self._run_id: sent_along['X-Run-ID'] = self._run_id
            need = self._context_need(body, j, model, embeds)
            akey = None if embeds else affinity.key(j, model)                       # its conversation: back to the copy that served it
            prefer = None                                                           # (affinity.py; a digest, in memory only)
            try: asked = max(0, int(next((j[k] for k in ('max_tokens', 'max_completion_tokens', 'max_output_tokens') if j.get(k) is not None), 0)))
            except (TypeError, ValueError, OverflowError): asked = 0          # the answer it asked for, in tokens (0: none said)

            plan = routing.request(kind, tags.get('stage'), need, asked, embeds, embedding_inputs=inputs)
            if plan and plan.short: rec['short'] = True

            def waiting(unfit):                            # admission: the copies it waits on for room, not for a slot
                words = admission.why_waiting(unfit, llmshare.load_here(unfit), need) if unfit else None
                if words: room[0] = words
                if rec.get('wait_for') != words:
                    if words: rec['wait_for'] = words
                    else: rec.pop('wait_for', None)
                    mark_write(mark, rec)

            def check_pause():
                if self._held(project, runname, self._run_id, kind):
                    if self._batch_pin: raise BatchPaused
                    raise Paused
                if rec.get('away') != self._away_why:      # deferred here and queued for a peer: its mark says so
                    if self._away_why: rec['away'] = self._away_why
                    else: rec.pop('away', None)
                    mark_write(mark, rec)

            def validate_grant():
                if not self._run_id or front:
                    check_pause()
                    return
                # A pause or end committed before this reservation must win; a later one leaves it in flight.
                with llmshare.flocked(runs.PAUSES + '.lock'):
                    self._check_run(project, runname)
                    check_pause()

            def eligible():                                # the slot order, the conversation's own copy first (routing.order)
                self._check_run(project, runname)
                check_pause()
                candidates = self._candidates(model, skip, kind, affinity.preferred(akey), plan=plan)
                if self._batch_pin and not candidates: raise NoBatchReplica
                if self._owner and not candidates: raise NoConversationHost
                if self._legacy_peers and not candidates: raise NoConversationHost
                if not candidates and maint.peers_only(): raise NoPeer   # a full peer is waited for; none at all is a 503 now
                if not candidates: raise NoReplica
                return candidates

            base = llmshare.family(model)
            self._wanted = model
            m = maint.refusing()
            if m:
                ra = maint.retry_after(m)
                code, _ = self._send(503, dict(error=f'service unavailable: {maint.words(m)}; retry in {ra} s'), retry_after=ra, admission='unavailable')
                note = 'maintenance'
            elif self._owner and not self._candidates(model):
                raise NoConversationHost
            elif not maint.peers_only() and crashes.left_down(model) and not self._candidates(model) and not self._to_peers(project, runname, kind):
                code, _ = self._send(503, dict(error=f'{base} unavailable: crash recovery stopped after repeated failures; the instance manager retries hourly, or load it now: localmodels use {base}'), retry_after=600)
                note = 'unloaded after crashes'
            else:
                attempt, skip, cuts, busy = 1, set(), 0, 0     # skip: the peers this request could not be sent to; cuts: resent after a stall;
                self._wanted, self._skipped = model, skip
                                                               # busy: refusals by a peer still up, switched off to peers only
                while True:
                    if self._owner and not self._candidates(model, skip): raise NoConversationHost
                    paused += self._pause_hold(project, runname, rec, mark, until)
                    tries += 1
                    held += self._hold(model, rec, mark, started, until)
                    if until: remaining(until)
                    if client_gone(self.connection):
                        code, note = 499, ('client closed the connection while queued' if tries == 1 else f'client closed the connection while held for a resend (after: {note})'); break
                    if not self._candidates(model, skip):  # the hold ran out, or no copy is loaded and none is on the way
                        if self._held(project, runname, self._run_id, kind) or self._candidates(model, skip):   # held, or that look changed
                            tries -= 1                                                                          # where it may go
                            continue
                        if self._batch_pin: raise NoBatchReplica
                        if self._owner: raise NoConversationHost
                        if self._legacy_peers: raise NoConversationHost
                        why = (f'the advertised replica of {base} is no longer available' if self._link_pin else
                               f'local models switched off here (peers only) and the peer refused it {busy} times for want of a slot or room ({peer_states()})'
                               if maint.peers_only() and busy >= peers.BUSY_TRIES else
                               f'local models switched off here (peers only) and no peer can take this request now ({peer_states()})' if maint.peers_only() else
                               f'{base} is still reloading after a crash' if crashes.reloading(model) else
                               f'{base} is being recycled' if recycle.draining() else
                               f'{base}: its instance stalled and is being reloaded' if crashes.stalled_copies(model) else f'no instance of {base} is loaded (localmodels use {base})')
                        code, _ = self._send(503, dict(error=f'{why}; retry in {RETRY_AFTER} s'), retry_after=RETRY_AFTER,
                                             admission='unavailable' if self._link_pin else None)
                        note = why; break
                    rec.update(state='queued', copy=None); mark_write(mark, rec)     # queued again after a hold or a resend
                    prefer = affinity.preferred(akey)
                    queue_start = time.time()
                    try:
                        with llmshare.slot_any(eligible, wait=min(3600.0, remaining(until)) if until else 3600,
                                               ticket=llmshare._mark_key(rec), publish=publish, need=need, fits=admission.fits, waiting=waiting,
                                               cancelled=lambda: client_gone(self.connection), validate_grant=validate_grant, plan=plan) as (chosen, w):
                            if self._away and peers.split(chosen)[1] is None: raise Paused    # deferred here after this copy was offered
                            waited += w
                            if until: remaining(until)
                            shifted = self._shifted and peers.split(chosen)[1] is not None
                            if client_gone(self.connection): code, note = 499, 'client closed the connection while queued'; break
                            m = maint.refusing()
                            if m:                                       # maintenance began while it waited for its turn
                                ra = maint.retry_after(m)
                                code, _ = self._send(503, dict(error=f'service unavailable: {maint.words(m)}; retry in {ra} s'), retry_after=ra, admission='unavailable')
                                note = 'maintenance'; break
                            rec.pop('wait_for', None); rec.pop('away', None)
                            rec.update(state='answering', answering_since=time.time(), copy=chosen, ctx=need,   # ctx: recycle.plan counts it
                                       ep=path.split('?')[0].rstrip('/').rsplit('/', 1)[-1].lower(), answer=asked)   # the watchdog leaves embeddings out,
                            mark_write(mark, rec)                                                                       # and gives a long answer longer
                            peer = peers.split(chosen)[1]
                            service_start = time.monotonic()
                            if peer:                                    # a copy on a peer: it is asked for the family, and names it back
                                sent = json.dumps(dict(j, model=base)).encode()
                                peer_path = path
                                if self._owner or self._store_response:
                                    self._answer_host = peers.LINK.conversation_host(chosen)
                                    if not self._answer_host or (self._owner and self._answer_host != self._owner):
                                        raise NoConversationHost
                                    sent_along['X-Conversation-Host'] = self._answer_host
                                    route, sep, query = path.partition('?')
                                    peer_path = ownership.ROUTES[route.rstrip('/').lower()] + sep + query
                                code, usage, why = self.forward('POST', peer_path, sent, bool(j.get('stream')), (base, model) if base != model else None, model, chosen, sent_along)
                            else:
                                sent = json.dumps(dict(j, model=chosen)).encode() if chosen != j.get('model') else body
                                code, usage, why = self.forward('POST', path, sent, bool(j.get('stream')), (chosen, model) if chosen != model else None, model, copy=chosen)
                            if plan and code == 200 and not why and not getattr(self, '_note', None):
                                plan.observe(chosen, time.monotonic() - service_start)
                    except (NoReplica, Paused):
                        waited += time.time() - queue_start
                        tries -= 1; continue
                    stalled, self._stall = self._stall, None
                    if why and self._unsafe and self._dispatched and code != 499:
                        note = why
                        code, _ = self._send(422, dict(error=UNKNOWN))
                        break
                    if not why:                                         # answered, or a genuine error passed through
                        if peer: peers.LINK.answered(chosen)
                        if code == 200: affinity.remember(akey, chosen)
                        note = getattr(self, '_note', None) or note; break
                    if peer and not self._sent and code != 499 and len(skip) < 16:   # the peer could not take it, and nothing reached
                        if (maint.peers_only() or self._away) and peers.LINK.up(chosen) and busy < peers.BUSY_TRIES:   # the program. Peers only, and it is still
                            busy += 1; note = f'requeued for peer {peer}: {why}'      # up: it was full (no slot or room in time), so back in the
                            continue                                                  # queue for it, after the look its refusal asked for
                        skip.add(peer); self._skipped_at = time.monotonic(); note = f'requeued locally: {why}'   # back in the queue, here or another peer
                        continue
                    if stalled and not self._sent and code != 499 and cuts < CUTS:   # the instance stalled (watchdog.py) and nothing reached the
                        cuts += 1; note = f'resent: {why}'                           # program: back in the queue at once; the stalled instance is
                        continue                                                     # out of routing until it is reloaded (queued again above)
                    note = why; crashes.nudge()
                    if attempt == 2 or code == 499: break
                    attempt += 1
                    rec.update(state='held: reloading after a crash', copy=None); mark_write(mark, rec)
                    for _ in range(RESEND_WAIT):                        # the keeper notices within seconds; _hold waits for the rest
                        if client_gone(self.connection):
                            raise ConnectionAbortedError('client closed the connection while held for a resend')
                        if crashes.reloading(model) or not self._candidates(model, skip): break
                        time.sleep(min(1, remaining(until)) if until else 1)
                if note and not self._sent and code != 499:
                    code, _ = self._send(503, dict(error=f'no response from the model ({note}); the instance manager is reloading it; retry in {RETRY_AFTER} s'), retry_after=RETRY_AFTER)
        except runs.InactiveRun as e:
            if mark and rec.get('paused_at'): paused += time.time() - rec['paused_at']    # ended while held: the hold never returned its time
            waited = max(0.0, time.time() - t0 - held - paused)
            note = str(e)
            code, _ = self._inactive_run(e)
        except NoConversationHost:
            code = 503
            note = ('the originating LM Studio host has no eligible replica available' if self._owner else
                    'no eligible host supports stored responses; upgrade the peer gateway or start a new request with store=false')
            self._send(code, dict(error=note), retry_after=5)
        except NoBatchReplica:
            code, note = 503, 'no permitted replica of the pinned model is available'
            self._send(code, dict(error=note), retry_after=5)
        except BatchPaused:
            note = runs.PAUSED
            code, _ = self._send(503, dict(error=note), retry_after=runs.PAUSE_RETRY, batch_hold='Paused')
        except PausedOut as e:
            paused += e.args[1]
            waited = max(0.0, time.time() - t0 - held - paused)
            note = runs.PAUSED
            pause_rec = e.args[0]
            if pause_rec.get('deferred'):
                note = runs.DEFERRED
                words = f'{runs.defer_words(pause_rec)} It runs when this Mac has spare capacity (localmodels profile)'
            else:
                if pause_rec.get('session') and not pause_rec.get('project'):       # a session is named by its title
                    seen = names.pause(pause_rec, hide=names.private(project), quiet=())
                    if self.server.link: seen = dict(seen, title=None)               # a peer gets titles only in the peer report
                    pause_text = names.view_words(seen)
                else: pause_text = runs.pause_words(pause_rec)
                words = f'{pause_text} ({runs.resume_words(pause_rec)})'
            code, _ = self._send(503, dict(error=f'{runs.PAUSED}: {words}; the client X-Timeout budget expired while it waited; retry in {runs.PAUSE_RETRY} s'),
                                 retry_after=runs.PAUSE_RETRY)
        except NoPeer:
            waited = max(0.0, time.time() - t0 - held - paused)
            code, note = 503, f'local models switched off here (peers only) and no peer can take this request now ({peer_states()})'
            self._send(code, dict(error=f'{note}; retry in {RETRY_AFTER} s'), retry_after=RETRY_AFTER)
        except ConnectionAbortedError as e:
            if mark and rec.get('paused_at'): paused += time.time() - rec['paused_at']
            code, note, waited = 499, str(e), max(0.0, time.time() - t0 - held - paused)
        except TimeoutError as e:
            waited = max(0.0, time.time() - t0 - held - paused)
            capacity = isinstance(e, llmshare.SlotTimeout) and not self._dispatched
            note = 'slot wait timed out' if capacity else 'request timed out'
            code, _ = self._send(503, dict(error=str(e) + ('; the client X-Timeout budget expired' if until else '')),
                                 retry_after=60, admission='capacity' if capacity else None)
        finally:
            if lease: end_lease(lease)                     # before its mark goes: a swap's check reads the marks, then the leases
            if mark: mark_done(mark)
            if code >= 400 and code != 499 and note not in ('maintenance', runs.PAUSED, runs.DEFERRED) and not peers.split(chosen)[1]: crashes.nudge()   # maybe the model crashed: the keeper looks at once
            p, c = _usage(usage)
            cpu = routing.since(cpu0)
            ended = time.time()
            log(dict(at=ended, since=t0, project=project, session=who.get('session'), host_session=who.get('host_session'),
                     **({'harness': who['harness']} if who.get('harness') else {}), kind=kind, model=model, copy=chosen, endpoint=path.split('?')[0].rstrip('/').rsplit('/', 1)[-1], status=code, stream=bool(j.get('stream')),
                     seconds=round(ended - t0, 2), waited=round(held + (waited or 0), 2), prompt_tokens=p, completion_tokens=c,
                     bytes=admission.prompt_bytes(body), ctx=need, **({'wait_for': room[0]} if room[0] else {}),   # sizes only, never content
                     **({'continuation': True} if self._owner else {}),
                     **({'held': round(held, 2)} if held else {}), **({'paused': round(paused, 1)} if paused else {}), **({'note': note} if note else {}), **({'step': step} if step else {}),
                     **({'tries': tries} if tries > 1 else {}), **({'affinity': 'same' if chosen == prefer else 'moved'} if prefer and code == 200 else {}), **run, **({'peer': peers.split(chosen)[1]} if peers.split(chosen)[1] else {}),
                     **({'from': front} if front else {}), **({'cpu': cpu} if cpu is not None else {}),   # this Mac's CPU busy over it
                     **tags, **({'embedding_inputs': inputs} if inputs else {}),
                     **({'first_content': self._first_content} if self._first_content is not None else {}),
                     **({'peers_first': True} if shifted else {})))

    def _response_meta(self, resp):
        """Safe end-to-end metadata for SDKs; transport framing and hop-by-hop headers stay under the gateway's control."""
        for k, v in resp.getheaders():
            key = k.lower()
            if key in ('request-id', 'x-request-id', 'retry-after', 'retry-after-ms') or key.startswith(('anthropic-ratelimit-', 'x-ratelimit-')):
                self.send_header(k, v)

    def forward(self, method, path, body, stream, rename=None, model=None, peer=None, along=None, copy=None, watch_client=True):
        """Pass one request to LM Studio and its answer back; rename=(copy, model): the answer names the model asked
        for, not the copy that answered. -> (status, usage, why): why is None when the program got an answer (or a genuine
        error), else words for a failure the program did not see: a crashed or unloaded model, a dropped connection.
        peer: a copy on a peer ('<family> on <peer>'): the request goes to that Mac's door with the token and along (who it
        is from), and why is also set when the peer could not take it (its door closed, its maintenance, the token, no
        slot in time): nothing reached the program, so the door sends it again here. copy: the instance on this Mac that
        answers it; once the watchdog marks it stalled, the request is cut (self._stall says so): before any byte reached
        the program, generate sends it again; a stream already under way ends with an error event."""
        headers = {k: v for k, v in self.headers.items() if k.lower() in PASS}
        if method in ('POST', 'PUT'): headers['Content-Length'] = str(len(body))
        name, target = (peers.split(peer)[1], None) if peer else (None, None)
        if peer:
            target, extra = peers.LINK.target(peer)
            if not target: return 502, {}, f'peer {name}: model offer no longer available'
            headers = {k: v for k, v in headers.items() if k.lower() not in OWN}   # the client's own credentials stay on this Mac
            headers.update(along or {}); headers.update(extra); headers['X-Timeout'] = str(peers.PEER_WAIT)
            if self._batch_pin:
                if self._batch_context:
                    headers['X-Batch-Context'] = str(self._batch_context)
                    path = batches.DURABLE_ROUTES[path]
                else: path = batches.ROUTES[path]
                headers['X-Batch-Pin'] = self._batch_pin
                runs.encode_batch_names(headers)
        who = f'peer {name}' if name else 'LM Studio'
        peer_catalog = method == 'GET' and not self._link and path.split('?')[0] == '/api/v0/models' and maint.peers_only()
        up = None
        for attempt in (1, 2):
            self._dispatched = False
            if self._until: remaining(self._until)
            try:
                up = Upstream(method, path, body if method in ('POST', 'PUT') else None, headers, base=target, until=self._until)
                self._dispatched = True
                break
            except DeadlineExpired: raise
            except (OSError, http.client.HTTPException) as e:
                self._dispatched = not isinstance(e, BeforeDispatch)
                if self._unsafe and self._dispatched: return 502, {}, 'request write failed after dispatch began'
                if peer:
                    w = peers.reach_words(e.__cause__ or e); peers.LINK.failed(peer, 0, w)
                    return 502, {}, f'peer {name}: {w}'
                if peer_catalog:
                    code, _ = self._send(200, peers.embedding_catalog(dict(object='list', data=[])))
                    return code, {}, None
                if self._until: remaining(self._until)
                if attempt == 1 and not self._dispatched and wait_for_start(self._until): continue
                if model: return 502, {}, f"LM Studio server unreachable at {UP} ({e})"
                code, _ = self._send(502, dict(error=f"LM Studio server unreachable at {UP} ({e}): start it in LM Studio's Developer tab, or run: lms server start"))
                return code, {}, None
        gone, cut, done = [False], [False], threading.Event()
        mine = copy if model and not peer else None                  # an instance on this Mac: the watchdog may mark it stalled
        def watch():
            while not done.wait(1):
                if client_gone(self.connection): gone[0] = True; up.abort(); return
                if mine and mine in crashes.stalled_copies(mine): cut[0] = True; up.abort(); return
        if watch_client: threading.Thread(target=watch, daemon=True).start()
        try: resp = up.wait()
        except (http.client.HTTPException, OSError) as e:
            done.set(); up.close()
            if gone[0]: return 499, {}, 'client closed the connection during the response'
            if cut[0]:                                               # nothing reached the program: generate sends it again elsewhere
                self._stall = mine
                return 502, {}, f'instance {mine} stalled (no engine activity in LM Studio\'s log); request cut'
            if peer:
                w = peers.reach_words(e) if isinstance(e, OSError) else f'connection dropped before the response ({type(e).__name__})'
                peers.LINK.failed(peer, 0, w)
                return 502, {}, f'peer {name}: {w}'
            said = (f'no response from LM Studio within {UPSTREAM_WAIT} s' if isinstance(e, socket.timeout)
                    else f'LM Studio closed the connection before responding ({type(e).__name__})')
            if model: return 502, {}, said
            code, _ = self._send(502, dict(error=said))
            return code, {}, None
        code, ctype, usage = resp.status, resp.getheader('Content-Type') or 'application/json', {}
        try:
            if code >= 400 and peer and resp.getheader('X-Hub-Admission') in ('capacity', 'unavailable'):
                self._dispatched = False
                data = up.prefix(200_000)[:200_000]
                try: said = json.loads(data).get('error')
                except (ValueError, AttributeError): said = None
                said = said.get('message') if isinstance(said, dict) else said
                said = peer_words(said)                                      # never the text as it came: it can quote a prompt
                peers.LINK.failed(peer, code, said, dict(resp.getheaders()))
                return code, {}, f'peer {name} returned HTTP {code}' + (f' ({said})' if said else '')
            if code >= 400:
                data = up.prefix(200_000)[:200_000]
                text = data.decode('utf-8', 'replace')
                failed = crashes.engine_failure(text)
                if self._unsafe and (code >= 500 or code in (408, 409, 429)):
                    return code, {}, f'{who} returned HTTP {code} after dispatch'
                if model and not peer and known(model) and (code < 500 or failed):   # a 5xx in the engine's words is a crash too
                    if re.search(r'crashed', text, re.I): return code, {}, f'LM Studio returned HTTP {code}: model crashed'
                    if failed: return code, {}, f'LM Studio returned HTTP {code}: engine failure ({failed})'
                    if GONE.search(text): return code, {}, f'LM Studio returned HTTP {code}: model not loaded'
                    asked = rename[0] if rename else model                  # the words are new: is the copy that answered still there?
                    there = llmshare.api_models()
                    rows = {r['id'] for r in llmshare.loaded(fresh=True, force=True)}
                    if (there is not None and asked not in there) or (there is None and asked not in rows):
                        return code, {}, f'LM Studio returned HTTP {code}; the instance is no longer listed'
                self.send_response(code); self.send_header('Content-Type', ctype); self.send_header('Content-Length', str(len(data)))
                self._response_meta(resp); self.end_headers(); self._sent = True
                self.wfile.write(data)
                return code, {}, None
            if stream and 'event-stream' in ctype:
                self.send_response(code); self.send_header('Content-Type', ctype); self.send_header('Cache-Control', 'no-cache')
                self._response_meta(resp); self.end_headers(); self._sent = True
                whole = failed = False
                for data, ev, terminal in stream_lines(resp, self._dialect, rename):
                    usage = merge(usage, counts(ev))
                    if terminal:
                        whole = True
                        failed = failed or terminal in FAILED_EVENTS
                        if terminal in ('chat.end', 'response.completed', 'response.incomplete'):
                            self._remember_response(ev, peer, usage)
                    self.wfile.write(data)
                    self.wfile.flush()
                    if (getattr(self, '_stream_start', None) is not None and self._first_content is None
                            and visible_text(self._dialect, ev)):
                        self._first_content = round(time.monotonic() - self._stream_start, 4)
                if gone[0]: return 499, usage, 'client closed the connection during the response'
                look = peers.WAKE.set if peer else crashes.nudge                # who looks at once: the link, or this Mac's keeper
                if whole and failed: self._note = f'{who}: stream ended with an error event' if peer else 'LM Studio stream ended with an error event'; look()
                if not whole:                                                # the stream ended without its last event: cut short
                    self._note = (f'{who}: stream truncated (no terminal event)' if peer else f'instance {mine} stalled: stream cut' if cut[0]
                                  else 'LM Studio stream truncated (no terminal event)'); look()
                    if self._unsafe:
                        event = dict(UNKNOWN, type='error') if self._dialect == 'responses' else dict(type='error', error=UNKNOWN)
                        self.wfile.write(b'event: error\ndata: ' + json.dumps(event).encode() + b'\n\n')
                    else: self.wfile.write(CUT.get(self._dialect, CUT['openai']))
                self.wfile.flush()
                # The wire status is already sent. Record the failed inference without replaying its output.
                return (502 if failed or not whole else code), usage, None
            remember = self._store_response
            if rename or peer_catalog or remember:
                data = up.prefix(RESPONSE_JSON_MAX)
                if len(data) > RESPONSE_JSON_MAX:
                    if self._unsafe: return 502, {}, 'tool response exceeded the JSON buffer'
                    self._send(502, dict(error='response too large to process its model metadata safely'))
                    return 502, {}, None
            else:
                data = up.prefix(RESPONSE_BUFFER)
            if not rename and not peer_catalog and not remember and len(data) > RESPONSE_BUFFER:
                # A large response (a bulk embedding, say) needs no JSON parse: send its prefix, then apply backpressure
                # while copying the remainder in bounded chunks. Its upstream Content-Length still describes the whole body.
                self.send_response(code); self.send_header('Content-Type', ctype)
                length = resp.getheader('Content-Length')
                if not resp.chunked and length is not None and length.isdigit(): self.send_header('Content-Length', length)
                else: self.close_connection = True
                self._response_meta(resp); self.end_headers(); self._sent = True
                self.wfile.write(data)
                while True:
                    chunk = up.chunk()
                    if not chunk: break
                    self.wfile.write(chunk)
                self.wfile.flush()
                return code, usage, None
            try:
                obj = json.loads(data)
                usage = counts(obj)
                if remember and isinstance(obj, dict): self._remember_response(obj, peer)
                if peer_catalog and isinstance(obj, dict) and isinstance(obj.get('data'), list):
                    data = json.dumps(peers.embedding_catalog(obj)).encode()
                elif rename_model(obj, self._dialect, rename): data = json.dumps(obj, separators=(',', ':')).encode()
            except (ValueError, RecursionError):
                if self._unsafe: return 502, {}, 'invalid JSON tool response'
            self.send_response(code); self.send_header('Content-Type', ctype); self.send_header('Content-Length', str(len(data)))
            self._response_meta(resp); self.end_headers(); self._sent = True
            self.wfile.write(data)
            return code, usage, None
        except (http.client.HTTPException, OSError) as e:
            if gone[0] or client_gone(self.connection): return 499, usage, 'client closed the connection during the response'
            why = f'{who} response truncated ({type(e).__name__})'
            if self._sent:
                self.close_connection, self._note = True, why
                return 502, usage, None
            if peer: peers.LINK.failed(peer, 0, f'response truncated ({type(e).__name__})')
            if cut[0]:
                self._stall = mine
                return 502, {}, f'instance {mine} stalled (no engine activity in LM Studio\'s log); response cut'
            if not model: self._send(502, dict(error=why))
            return 502, {}, why
        finally: done.set(); up.close()

    def _own_project(self):
        """The project of the program on the other end of this connection (whois), as a request without X-Project gets."""
        host = self.client_address[0]
        pid = whois.peer_pid(self.client_address[1], PORT, '[::1]' if ':' in host else '127.0.0.1') if not self._link else 0
        return (whois.identity(pid) if pid else {}).get('project')

    # ---- the hub's own pages
    def hub(self, method, path):
        route = path.split('?')[0].rstrip('/')
        if method == 'POST' and route in batches.INFERENCE_PATHS: return self.batch_inference(route)
        if route == '/hub/batches' or route.startswith('/hub/batches/'):
            if self.headers.get('Origin') or self.headers.get('Sec-Fetch-Mode') or self.headers.get('Sec-Fetch-Site'):
                return self._send(403, dict(error='batch records are available only to the calling project'))
            cwd = whois.caller_folder(self.connection)
            if not cwd: return self._send(403, dict(error='could not identify the calling project'))
            keys = self.headers.get_all('Idempotency-Key', [])
            if len(keys) > 1: return self._send(400, dict(error='expected at most one Idempotency-Key header'))
            code, obj = batches.api(method, path, self._body() if method == 'POST' else b'', self.headers.get_content_type(), cwd,
                                    keys[0] if keys else None)
            return self._send(code, obj)
        if route == '/hub/health':
            m = maint.read()
            sup = llmshare.supervisor()
            return self._send(200, dict(ok=True, hub='local-models', version=VERSION, pid=os.getpid(), port=PORT, since=round(_start['since']), lmstudio=UP,
                                        write_problem=llmshare.write_problem(),
                                        maintenance=dict(phase=m['phase'], start=m.get('start'), end=m.get('end'), why=m.get('why'), words=maint.words(m)) if m else None,
                                        code=code_digest(), release=SELF['release'], gen=GENERATION, role=SELF['role'], handoff=1, state_protocol=llmshare.STATE_PROTOCOL,
                                        channel=int(os.environ.get('LOCALMODELS_CHANNEL') or 0) or None,
                                        supervisor={k: sup.get(k) for k in ('pid', 'digest', 'run', 'started')} if sup else None,
                                        listeners=SELF['listeners'], gateways=llmshare.live_gateways(), roles=llmshare.roles()))
        q = urllib.parse.parse_qs(path.partition('?')[2])
        try:
            if route == '/hub/efficiency' and method == 'GET':
                values = urllib.parse.parse_qs(path.partition('?')[2], keep_blank_values=True).get('hours', ['24'])
                if len(values) != 1 or not re.fullmatch(r'(?:[1-9]|1[0-9]|2[0-4])', values[0]):
                    return self._send(400, dict(error='hours must be an integer from 1 to 24'))
                return self._send(200, web.efficiency(int(values[0])))
            if route == '/hub/profile' and method == 'POST':
                from . import hardware
                try: options = json.loads(self._body())
                except (ValueError, RecursionError): options = None
                if not isinstance(options, dict) or set(options) != {'profile'} or not isinstance(options['profile'], str):
                    return self._send(400, dict(error='expected a JSON object with one profile name'))
                try: state = hardware.set_profile(options['profile'])
                except ValueError as e: return self._send(400, dict(error=str(e)))
                return self._send(200, state)
            if route == '/hub/snapshot': return self._send(200, web.snapshot())
            if route == '/hub/history': return self._send(200, web.history((q.get('minutes') or [60])[0]))
            if route == '/hub/recent': return self._send(200, web.recent((q.get('n') or [25])[0]))
            if route == '/hub/claims' and method == 'GET': return self._send(200, claims.view())   # which session works in which checkout, here and on each peer
            if route == '/hub/accent': return self._send(200, web.accent())        # the Mac's accent, for the page's color setting
            if route == '/hub/peer': return self._send(200, peers.report())          # what this Mac would tell a front
            if route == '/hub/link':                                                # this Mac's look at its peers (POST: look now)
                if peers.LINK.leader:
                    if method == 'POST': peers.LINK.poll(force=True)
                    seen = peers.LINK.view()
                else:                                                               # the poller is another gateway: ask it, then read its look
                    if method == 'POST': peers.ask_poll(3)
                    seen = peers.view()
                return self._send(200, dict(me=peers.me(), peers=claims.screen_peers(seen), serving=peers.serving(), listening=peers.listen_words(),
                                            problems=peers.problems()))
            if route == '/hub/recycle' and method == 'POST':
                body = self._body()
                try: j = json.loads(body) if body else {}
                except ValueError: j = {}
                model = (j.get('model') if isinstance(j, dict) else None) or (q.get('model') or [None])[0] or next(iter(llmshare.settings().get('families') or {}), None)
                fam = recycle.fresh_start(model) if model else None
                crashes.nudge()
                return self._send(200, dict(ok=bool(fam), family=fam, note='an instance past half its recycle threshold is recycled before the batch starts' if fam else 'unknown family, or recycling is disabled for it'))
            if route == '/hub/off' and method == 'POST':                              # switch the local models off (the dashboard's button), or to peers only
                from . import models
                j = self._switch_options()
                return self._send(*models.switch_off(j.get('force', False), llmshare.clean(j.get('why'), 100), peers_only=j.get('peers', False)))
            if route == '/hub/on' and method == 'POST': return self._switch_on_now()     # and on again: the reload runs in the background
            if route == '/hub/models' and method == 'GET':                           # the models this Mac can switch to
                from . import models
                return self._send(200, models.catalog())
            if route == '/hub/use' and method == 'POST':                              # switch to one: checked now, loaded in the background
                from . import models
                j = self._switch_options()
                model, serve = j.get('model'), j.get('serve', True)
                if not isinstance(model, str) or not model.strip(): return self._send(400, dict(error='model must be a nonempty id'))
                code, out = models.switch_check(model, j.get('context'), j.get('parallel'), serve)
                if code != 200: return self._send(code, dict(out, error=llmshare.shown(out.get('error'), names.project)))
                at = maint.use_started(model, serve)
                if not at: return self._send(409, dict(ok=False, error='another model switch is under way'))
                _in_background('model-switch', lambda: models.switch_to(out['key'], model, out['context'], out['parallel'], serve, at=at))
                return self._send(202, dict(out, serve=serve))
            if route == '/hub/switch-requests' and method == 'GET': return self._send(200, demand.api(self.headers.get('X-Project')))
            if route == '/hub/switch-requests' and method == 'POST': return self._switch_request()   # a program's queued work asks for a model
            if route in ('/hub/link/off', '/hub/link/on') and method == 'POST':      # a peer's local models off or on (localmodels peer off|on)
                j = self._switch_options()
                if not isinstance(j.get('peer'), str) or not j['peer'].strip(): return self._send(400, dict(error='peer must be a nonempty name'))
                code, out = peers.switch(j['peer'], route.endswith('/on'), j.get('force', False), j.get('why') or '')
                if code < 300: peers.LINK.poll(force=True)
                return self._send(code, out)
            if route in ('/hub/pause', '/hub/resume') and method == 'POST':        # pause a run (or a whole project) at the gateway, or resume it
                try: j = json.loads(self._body() or b'{}')
                except ValueError: j = None
                if not isinstance(j, dict): return self._send(400, dict(error='pause and resume require a JSON object'))
                if 'session' in j: return self._session_pause(route == '/hub/pause', j)
                project, run = j.get('project'), j.get('run')
                scope = self.headers.get('X-Project')
                if 'key' in j and (not isinstance(j['key'], str) or not re.fullmatch(r'[0-9a-f]{16}|[0-9a-f]{32}', j['key'])):
                    return self._send(400, dict(error='invalid control key'))
                if 'run_id' in j and 'key' in j and j['run_id'] != j['key']:
                    return self._send(400, dict(error='run_id and key identify different controls'))
                if run is not None and (not isinstance(run, str) or not run.strip()):
                    return self._send(400, dict(error='run must be a nonempty name'))
                if scope and project and scope != project: return self._send(400, dict(error='project mismatch'))
                project = scope or project
                rid = None
                if 'run_id' in j or (isinstance(j.get('key'), str) and len(j['key']) == 32):
                    rid = j.get('run_id', j.get('key'))
                    try:
                        plan = runs.resolve(rid, project, run)
                        project, run = plan['project'], plan['run']
                    except ValueError as e: return self._send(404, dict(error=str(e)))
                elif j.get('key'):                                                  # the dashboard's opaque key: the names stay off the page
                    known = [(r['project'], r.get('run')) for r in runs.pauses()]
                    us = dash.users(shown=False)
                    known += [(u.get('project'), r) for u in us for r in [(u.get('batch') or {}).get('name') or None] + list(u.get('runs') or []) + [None]]
                    matches = {(p, r) for p, r in known if p and (not project or p == project) and (run is None or r == run)
                               and runs.pause_key(p, r) == j['key']}
                    project, run = matches.pop() if len(matches) == 1 else (None, None)
                    if not project: return self._send(404, dict(error='no run or project with that key is using the models or paused now'))
                legacy_key = bool(j.get('key') and not rid)
                if not isinstance(project, str) or not project.strip():
                    return self._send(400, dict(error='the body must be a JSON object: {"project", "run"?, "why"?} or {"key"} (a run is paused by its project and the name its requests send as X-Run; no run: the whole project)'))
                if route == '/hub/pause':
                    try: rec, new = runs.pause(project, run, j.get('why') or '', run_id=rid, legacy_key=legacy_key)
                    except ValueError as e: return self._send(400, dict(error=str(e)))
                    return self._send(200, dict(ok=True, paused=names.pause(rec), new=new, words=names.pause_words(rec)))
                try: gone = runs.resume(project, run, run_id=rid, legacy_key=legacy_key)
                except ValueError as e: return self._send(400, dict(error=str(e)))
                still = runs.paused_for(llmshare.clean(project, 80), llmshare.clean(run, 80) or None, rid)
                return self._send(200, dict(ok=True, resumed=[names.pause(r) for r in gone], still=names.pause(still) if still else None,
                                            note=None if not still else f'its project is still paused: {names.pause_words(still)}'))
            if route == '/hub/runs':                                                # the runs going on, each phase estimated (POST: declare a run's plan)
                if method != 'POST':                                               # each run with the pause that holds it (or None), and every pause
                    ids = urllib.parse.parse_qs(path.partition('?')[2], keep_blank_values=True).get('run_id')
                    if ids is not None:
                        if len(ids) != 1 or not ids[0]: return self._send(400, dict(error='one run_id required'))
                        try: return self._send(200, runs.inspect(ids[0], self.headers.get('X-Project')))
                        except ValueError as e: return self._send(404, dict(error=str(e)))
                    view = {p['key']: p for p in web.pauses_view()}
                    def listed(g):
                        p = runs.paused_for(g['project'], g['name'] if g.get('kind') == 'run' else None)   # a phase read from step words: its project's only
                        return dict(names.run(g), paused=view.get(names.pause_key(p)) if p else None)
                    return self._send(200, dict(runs=[listed(g) for g in sorted(dash.live_runs().values(), key=lambda g: -g['started'])], paused=list(view.values())))
                try: j = json.loads(self._body() or b'{}')
                except ValueError: j = None
                if not isinstance(j, dict): return self._send(400, dict(error='the body must be a JSON object: {"run", "phases": [{"name", "items"}]}'))
                if 'end' in j and not isinstance(j['end'], bool): return self._send(400, dict(error='end must be a JSON boolean'))
                scope = self.headers.get('X-Project')
                if scope and j.get('project') and scope != j['project']: return self._send(400, dict(error='project mismatch'))
                project = llmshare.clean(scope or j.get('project'), 80)
                if not scope and batches.legacy_plan(j):
                    # A timed-out POST may still be in the listener backlog after its runner exits.
                    pid = whois.caller_pid(self.connection)
                    args = whois.args_env(pid)[0] if pid else []
                    if not args or args[-2:-1] == ['agent-run'] or whois.caller_pid(self.connection) != pid or client_gone(self.connection):
                        return self._send(409, dict(error='ambiguous legacy batch phase declaration; specify run_id'))
                try:
                    if 'run_id' in j: project = runs.resolve(j['run_id'], project, j.get('run'))['project']
                    plan = runs.declare(project or self._own_project() or 'unknown', j.get('run'), j.get('phases'), end=j.get('end', False), run_id=j.get('run_id'))
                except ValueError as e: return self._send(400, dict(error=str(e)))
                return self._send(200, dict(ok=True, plan=plan, run_id=plan['run_id']))
            if route == '/hub/extensions':                                          # the extensions, each answering or not (the dashboard's launcher)
                return self._send(200, dict(extensions=web.extensions()))
            if route == '/hub/extensions/run' and method == 'POST':                 # one of an extension's own verbs, on a person's click (Start)
                try: j = json.loads(self._body() or b'{}')
                except ValueError: j = None
                if not isinstance(j, dict) or not isinstance(j.get('id'), str) or not isinstance(j.get('verb'), str):
                    return self._send(400, dict(error='the body must be a JSON object: {"id": <extension>, "verb": <one its manifest lists>}'))
                from . import extensions
                code, out = extensions.run(j['id'], j['verb'])
                web._cache.pop('extensions', None)                                  # the launcher reads it afresh
                return self._send(code, out)
            if route == '/hub/errors':                                              # what the error record holds (localmodels errors)
                if names.presenting(): return self._send(200, dict(errors=[], presenting=True))
                return self._send(200, dict(errors=errors.recent((q.get('minutes') or [1440])[0], 200)))
            if route == '/hub/client-error' and method == 'POST':                     # the dashboard's own render errors
                body = self._body()[:8000]
                try: j = json.loads(body) if body else {}
                except ValueError: j = {}
                if not isinstance(j, dict): j = {}
                errors.record(f"dashboard: {str(j.get('where') or '?')[:60]}", words=str(j.get('error') or 'error')[:300],
                              trace=str(j.get('stack') or '')[:800], source='dashboard')
                return self._send(200, dict(ok=True))
        except InputError: raise
        except Exception as e:
            errors.record(f'{method} {route}', e); _internal['n'] += 1
            return self._send(500, dict(error=f'{type(e).__name__}: {e}'))
        if route == '/hub/status':
            flying, leases, history = llmshare.inflight(), llmshare.leases(), llmshare.by_project(llmshare.requests_log(1))
            if names.presenting():
                def shown(r):
                    out = names.user(r)
                    for k in ('session', 'host_session', 'log_dir', 'title', 'lately'): out.pop(k, None)
                    return out
                flying, leases = [shown(r) for r in flying], [shown(r) for r in leases]
                grouped = {}
                for p, v in history.items():
                    key = names.project(p)
                    cur = grouped.setdefault(key, dict(requests=0, tokens=0, waited=0.0, seconds=0.0))
                    for k in cur: cur[k] += v.get(k, 0)
                history = grouped
            return self._send(200, dict(inflight=flying, leases=leases, loaded=llmshare.loaded(), batches=batches.overview(),
                                        last_hour=history, waiting=llmshare.waiting()))
        return self._send(404, dict(error='not found; hub endpoints: /hub/health, /hub/status, /hub/snapshot, /hub/history, /hub/recent, /hub/efficiency, POST /hub/profile, /hub/peer, /hub/link, /hub/errors, /hub/runs, /hub/claims, /hub/extensions, /hub/models, /hub/switch-requests, POST /hub/runs, POST /hub/use, POST /hub/switch-requests, POST /hub/pause, POST /hub/resume, POST /hub/recycle, POST /hub/off, POST /hub/on, POST /hub/link/off, POST /hub/link/on, POST /hub/extensions/run, POST /hub/client-error'))


class Server(http.server.ThreadingHTTPServer):
    """One listener of this gateway. Every connection it accepts is counted until socketserver's shutdown_request (which
    every accepted connection passes exactly once: after its handler, on an error, or refused by verify_request), so a
    draining worker knows when it is done."""
    daemon_threads, request_queue_size, link = True, 128, False

    def get_request(self):
        with _conns['lock']:
            # Hold a shared lock from before the first accept until the last connection closes.
            # A protocol-changing supervisor can then reserve an idle worker without racing accept().
            gate = _conns.get('gate') if not _conns['n'] else None
            if gate: fcntl.flock(gate, fcntl.LOCK_SH | fcntl.LOCK_NB)
            try:
                conn, addr = self.socket.accept()
                try: conn.setblocking(True)       # macOS inherits the listener's O_NONBLOCK
                except OSError: conn.close(); raise
            except OSError:
                if gate: fcntl.flock(gate, fcntl.LOCK_UN)
                raise
            _conns['n'] += 1
        return conn, addr

    def verify_request(self, request, client_address):
        """Bound live handler threads as well as the listen backlog; excess clients get an explicit retryable refusal."""
        with _conns['lock']: full = _conns['n'] > MAX_CONNECTIONS
        if not full: return True
        body = json.dumps(dict(error='gateway connection limit reached; retry shortly')).encode()
        try:
            request.settimeout(1.0)
            request.sendall(b'HTTP/1.0 503 Service Unavailable\r\nRetry-After: 5\r\nX-Hub-Admission: capacity\r\nContent-Type: application/json\r\nContent-Length: '
                            + str(len(body)).encode() + b'\r\n\r\n' + body)
            finish_refusal(request)
        except OSError: pass
        return False

    def shutdown_request(self, request):
        try: super().shutdown_request(request)
        finally:
            with _conns['lock']:
                _conns['n'] -= 1
                if not _conns['n'] and _conns.get('gate'): fcntl.flock(_conns['gate'], fcntl.LOCK_UN)


class Server6(Server):
    address_family = socket.AF_INET6


class LinkServer(Server):
    """The door's listener for its peers' hubs (this Mac serves as a peer): on one address, bound to its interface."""
    link, hosts, iface = True, frozenset(), None


class LinkServer6(LinkServer):
    address_family = socket.AF_INET6


def restrict_link(sock, address):
    iface = peers.interface_of(address)
    if not iface: raise OSError(f'no interface holds {address}')
    peers.bind_interface(sock, iface)
    return iface


def link_server(address, port):
    """A listener on this address only, bound to the interface that holds it (IP_BOUND_IF), so a packet for it that
    arrives on another interface is not answered: bind and listen back to back (HTTPServer.server_bind would look up the
    host's name in between), non-blocking like every listener the gateways share. -> the server, not yet serving."""
    six = ':' in address
    srv = (LinkServer6 if six else LinkServer)((address, port), Door, bind_and_activate=False)
    try:
        srv.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.iface = restrict_link(srv.socket, address)
        srv.socket.bind((address, port))
        srv.socket.listen(srv.request_queue_size)
        srv.socket.setblocking(False)
    except OSError: srv.server_close(); raise
    srv.server_address = srv.socket.getsockname()
    srv.server_name, srv.server_port = address, port
    host = f'[{address}]' if six else address
    srv.hosts = frozenset({f'{host}:{port}'.lower()})
    return srv


def link_words(e, address, port):
    """Why a link listener could not be bound, by errno."""
    import errno as _errno
    if e.errno == _errno.EADDRINUSE: why = 'address in use by another process'
    elif e.errno == _errno.EADDRNOTAVAIL: why = 'address not configured on any interface (assign the Thunderbolt Bridge static address)'
    else: why = e.strerror or str(e)
    return f'link listener not bound to {address}:{port}: {why}'


def retire(srv):
    """Stop serving a link listener that is no longer wanted without resetting what waits in its backlog: stop its serve
    loop, answer every connection already queued, then close this process's copy."""
    srv.shutdown()
    while True:
        try: conn, addr = srv.get_request()
        except OSError: break                                # BlockingIOError: the backlog is empty
        if srv.verify_request(conn, addr): srv.process_request(conn, addr)
        else: srv.shutdown_request(conn)
    srv.server_close()


def listen_link(stop=None, adopted=None, hold=None, drop=None):
    """The link-listener role's loop, in one gateway on this Mac: while the settings say this Mac serves as a peer
    ("serve": {"address": ...}), it listens there (checked every 5 s, so a change needs no restart; an address not on this
    Mac yet, the Thunderbolt Bridge still coming up, is tried again). adopted: {key: server} the supervisor passed down
    (served as they are); hold(key, srv) and drop(key) tell the supervisor of a listener bound or retired here. The words
    go to run/link-listener.json, which every gateway reads. stop: it returns, closing nothing (the next holder adopts)."""
    cur, said, owned = None, None, dict(adopted or {})     # key -> server: 'link:<address>:<port>'
    served = set()
    while stop is None or not stop.is_set():
        try:
            want = peers.serving()
            key = f"link:{want['address']}:{want['port']}" if want else None
            for k in [k for k in owned if k != key]:           # no longer wanted: retired, its backlog answered
                if drop: drop(k)
                srv = owned.pop(k)
                if cur == k: cur = None
                if k in served: retire(srv); served.discard(k)
                else: srv.server_close()
                print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} gateway: link listener on {k[5:]} stopped", flush=True)
            if key and key != cur:
                problem = peers.serve_problem(want['address']) or peers.token_problem()
                if problem: words = f'link listener not started: {problem}'
                else:
                    try:
                        srv = owned.get(key)
                        if srv is None:
                            srv = owned[key] = link_server(want['address'], want['port'])
                            if hold: hold(key, srv)
                        if key not in served:
                            threading.Thread(target=srv.serve_forever, kwargs=dict(poll_interval=0.5), daemon=True, name=f'serve {key}').start(); served.add(key)
                        cur = key
                        port_name = peers.ports().get(srv.iface) if srv.iface else None
                        words = (f"listening on {want['address']}:{want['port']} for peers (token required)"
                                 + (f", interface {srv.iface}" + (f' ({port_name})' if port_name else '') if srv.iface else '')
                                 + ('' if not srv.iface or peers.bridge(srv.iface, {srv.iface: port_name}) or peers.loopback(want['address'])
                                    else '; warning: not the Thunderbolt Bridge') + (f'; {peers.address_words(want["address"])}' if peers.address_words(want['address']) else ''))
                    except OSError as e: words = link_words(e, want['address'], want['port'])
                _listen_words(key, words)
                if words != said: print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} gateway: {words}", flush=True); said = words
            elif not key and cur is not None or not key and said:
                cur, said = None, None; _listen_words(None, None)
        except Exception as e: errors.record('link listener', e)
        if stop is None: time.sleep(5)
        elif stop.wait(5): break
    peers.LISTEN['words'] = None
    for k in served:                                        # stop serving here; the copies stay with the supervisor
        try: owned[k].shutdown(); owned[k].server_close()
        except Exception as e: errors.record('link listener: hand over', e)


def _listen_words(key, words):
    peers.LISTEN['words'] = words
    try:
        os.makedirs(llmshare.RUN, mode=0o700, exist_ok=True)
        llmshare._write(os.path.join(llmshare.RUN, 'link-listener.json'), dict(key=key, words=words, pid=os.getpid(), at=round(time.time(), 1)))
    except OSError as e: errors.record('link listener: words', e)


def awake(caf, idle_since):
    """Hold the Mac awake (caffeinate -i) while any program is using a model, and let go ten minutes after the last."""
    busy = bool(llmshare.inflight() or llmshare.leases())
    now = time.time()
    if busy:
        idle_since = now
        if caf is None or caf.poll() is not None:
            try: caf = subprocess.Popen(['caffeinate', '-i', '-w', str(os.getpid())], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError: caf = None
    elif caf is not None and now - idle_since > AWAKE_FOR:
        try: caf.terminate()
        except OSError: pass
        caf = None
    return caf, idle_since


def keeper(stop=None):
    """The instance-manager role's loop, in one gateway on this Mac: keep a family's copies loaded whenever its first copy
    is, load a crashed model again and recycle copies due (models.keep), then serve the switch requests (demand.step), at
    once, every 20 s, and when a request through any gateway fails or a switch request comes (crashes.nudge). Keep-awake is make-before-break: this holder starts its own caffeinate first, and
    never ends one when it gives the role up (that one ends with its process). stop: it returns between two passes, never
    inside one (a pass may hold the swap lock through a load)."""
    from . import models
    last, caf, idle_since = None, None, time.time()
    try: caf, idle_since = awake(caf, idle_since)
    except Exception as e: errors.record('keep-awake (caffeinate)', e)
    while stop is None or not stop.is_set():
        try:
            did = models.keep()
            if did and did != last: print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {'; '.join(did)}", flush=True)
            last = did or last
        except Exception as e: errors.record('instance manager', e)
        try:
            did = demand.step()
            if did: print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {'; '.join(did)}", flush=True)
        except Exception as e: errors.record('switch requests', e)
        try: caf, idle_since = awake(caf, idle_since)
        except Exception as e: errors.record('keep-awake (caffeinate)', e)
        if crashes.wait_nudge(20, stop) and not (stop is not None and stop.is_set()):
            time.sleep(1)                                # a request just failed: give LM Studio a moment to log why


def main(argv=()):
    llmshare.KEEP_GOOD = True                             # this process keeps the last good settings for the next start
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (min(max(soft, 8192), hard), hard))   # a thread, a socket and a lock per waiting request
    except (ValueError, OSError): pass
    try: srv = Server(('127.0.0.1', PORT), Door)
    except OSError:
        print(f'port {PORT} in use: the gateway is probably already running ({llmshare.HUB}/hub/health)', flush=True); return 1
    try:                                                  # the port is this process's now: what an earlier run left is stale
        import glob
        for f in glob.glob(os.path.join(llmshare.INFLIGHT, '*.json')): os.remove(f)
    except OSError: pass
    llmshare.leases()
    try:                                                  # some programs try ::1 first for "localhost"
        srv6 = Server6(('::1', PORT), Door); threading.Thread(target=srv6.serve_forever, daemon=True).start()
    except OSError: pass
    threading.Thread(target=beats, daemon=True).start()
    threading.Thread(target=listen_link, daemon=True).start()          # this Mac as a peer, when the settings say so
    threading.Thread(target=peers.poller, daemon=True).start()         # this Mac's look at its peers, when it has any
    threading.Thread(target=batches.recover, daemon=True).start()
    if not os.environ.get('LOCALMODELS_NO_KEEPER'): threading.Thread(target=keeper, daemon=True).start()
    threading.Thread(target=web.sampler, daemon=True).start()           # memory every 15 s, for the dashboard's chart
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} local-models gateway {VERSION} listening on {llmshare.HUB} -> LM Studio at {UP}", flush=True)
    try: srv.serve_forever()
    except KeyboardInterrupt: pass
    return 0
