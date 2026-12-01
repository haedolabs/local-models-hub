#!/usr/bin/env python3
"""Zero-downtime handoffs, tested end to end in a sandbox: a supervisor on a free port with releases in a temporary state
folder, a pretend LM Studio in this process, a pretend lms. While every deploy runs, threads open a new connection every
10 ms on 127.0.0.1 and [::1] and a long stream is in flight: not one may be refused, reset or cut. Then a release that
cannot start (it is marked bad, the serving worker untouched), the supervisor killed (the workers serve on, a new one
adopts them) and a stop (everything ends within 5 s). `localmodels check` runs it; so can you: python3 tests/test_handoff.py
"""
import contextlib, http.client, http.server, json, os, shutil, signal, socket, stat, subprocess, sys, tempfile, threading, time, urllib.error, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from localmodels import dash, llmshare, supervisor as SUP  # noqa: E402

F = 'qwen/qwen3.6-35b-a3b'
ok = []


def t(name, good, note=''):
    ok.append(bool(good)); print(f"  {'ok  ' if good else 'FAIL'} {name}" + (f': {note}' if note else ''), flush=True)


class Fake(http.server.BaseHTTPRequestHandler):
    """A pretend LM Studio: model listings, plain answers, and a stream held open until the test releases it."""
    protocol_version = 'HTTP/1.0'

    def log_message(self, *a): pass

    def do_GET(self):
        if self.path.startswith('/api/v0/models'): body = dict(data=[dict(id=i, state='loaded', loaded_context_length=4096) for i in (F, F + ':2')])
        else: body = dict(data=[dict(id=i) for i in (F, F + ':2')])
        out = json.dumps(body).encode()
        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(out))); self.end_headers(); self.wfile.write(out)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])) or b'{}')
        if body.get('stream'):
            self.send_response(200); self.send_header('Content-Type', 'text/event-stream'); self.end_headers()
            try:
                for k in range(16):
                    self.wfile.write(b'data: ' + json.dumps(dict(choices=[dict(delta=dict(content=f'{k} '))])).encode() + b'\n\n')
                    self.wfile.flush()
                    if k == 0 and not self.server.finish_stream.wait(90): return
                self.wfile.write(b'data: [DONE]\n\n')
            except (BrokenPipeError, ConnectionResetError): pass  # a test deliberately killed the worker holding this stream
            return
        out = json.dumps(dict(model=body.get('model'), choices=[dict(message=dict(content='OK'))], usage=dict(prompt_tokens=3, completion_tokens=1))).encode()
        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(out))); self.end_headers(); self.wfile.write(out)


def free_port():
    s = socket.socket(); s.bind(('127.0.0.1', 0)); p = s.getsockname()[1]; s.close(); return p


def build(state, name, change=None):
    """A release folder (cli.build_release, as install builds one): from this checkout, or from a copy change(folder) alters."""
    from localmodels import cli
    if not change: return cli.build_release(ROOT, state)
    src = os.path.join(os.path.dirname(state), f'src-{name}')
    for rel in dash.deploy_files(ROOT):
        os.makedirs(os.path.dirname(os.path.join(src, rel)), exist_ok=True); shutil.copy2(os.path.join(ROOT, rel), os.path.join(src, rel))
    change(src)
    return cli.build_release(src, state)


def saturated(d):
    """A change: the release reads this Mac's CPU as saturated (routing.ticks: 99 busy ticks in every 100)."""
    open(os.path.join(d, 'localmodels', 'routing.py'), 'a').write(
        '\n\n_fake = [0]\n\n\ndef ticks():\n    _fake[0] += 1000\n    return (99 * _fake[0], 0, _fake[0], 0)\n')


def calm(d):
    """A change: the release reads this Mac's CPU as calm (1 busy tick in every 100)."""
    open(os.path.join(d, 'localmodels', 'routing.py'), 'a').write(
        '\n\n_fake = [0]\n\n\ndef ticks():\n    _fake[0] += 1000\n    return (_fake[0], 0, 99 * _fake[0], 0)\n')


def self_test_limit(seconds):
    """A change: each self-test request has `seconds` on a calm CPU (SELF_TEST, 20), so a slow one shows sooner."""
    def change(d):
        p = os.path.join(d, 'localmodels', 'worker.py')
        s = open(p).read()
        if 'SELF_TEST = 20 ' not in s: raise AssertionError(f'SELF_TEST = 20 not in {p}')
        open(p, 'w').write(s.replace('SELF_TEST = 20 ', f'SELF_TEST = {seconds} ', 1))
    return change


def slow_snapshot(seconds):
    """A change: the release's /hub/snapshot (the self-test's slowest request on a cold worker) answers after `seconds`."""
    def change(d):
        open(os.path.join(d, 'localmodels', 'web.py'), 'a').write(
            f'\n\n_snapshot_now = snapshot\n\n\ndef snapshot():\n    time.sleep({seconds})\n    return _snapshot_now()\n')
    return change


def changes(*fns):
    """One change made of several, applied in order."""
    def change(d):
        for fn in fns: fn(d)
    return change


def call(state, op, timeout=180, **fields):
    """One operation on the supervisor's control socket. -> its final reply."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(timeout)
    s.connect(os.path.join(state, 'run', 'supervisor.sock'))
    s.sendall((json.dumps(dict(op=op, **fields)) + '\n').encode())
    buf, last = b'', {}
    while True:
        x = s.recv(65536)
        if not x: break
        buf += x
        while b'\n' in buf:
            line, buf = buf.split(b'\n', 1)
            m = json.loads(line)
            if m.get('done'): s.close(); return m
            last = m
    s.close(); return last


def health(port, host='127.0.0.1', timeout=3):
    url = f"http://{'[::1]' if host == '::1' else host}:{port}/hub/health"
    req = urllib.request.Request(url, headers={'Host': f'localhost:{port}'})
    return json.load(urllib.request.urlopen(req, timeout=timeout))


class Hammer:
    """Threads that open a new connection every 10 ms, on each address, and keep every failure: a connection refused, reset
    or cut, or one answered after more than 10 s (STRETCH times that while this Mac's CPU is saturated: routing.Patience)."""
    def __init__(self, port):
        self.port, self.stop, self.errors, self.n, self.pids, self.threads = port, threading.Event(), [], 0, set(), []

    def run(self, host):
        from localmodels import routing
        while not self.stop.is_set():
            patience = routing.Patience(10)
            try:
                self.pids.add(health(self.port, host, timeout=10 * routing.STRETCH).get('pid')); self.n += 1
                if patience.over(): self.errors.append(f'{host}: answered after {patience.waited():.0f} s with the CPU not saturated')
            except Exception as e: self.errors.append(f'{host}: {type(e).__name__}: {e}')
            time.sleep(0.01)

    def __enter__(self):
        for host in ('127.0.0.1', '127.0.0.1', '::1', '::1'):
            th = threading.Thread(target=self.run, args=(host,), daemon=True); th.start(); self.threads.append(th)
        return self

    def __exit__(self, *a):
        self.stop.set()
        for th in self.threads: th.join(15)


@contextlib.contextmanager
def held_stream(port, upstream):
    """Yield after the client receives the first event. Let the upstream finish only after the handoff or worker exit."""
    req = urllib.request.Request(f'http://127.0.0.1:{port}/v1/chat/completions', data=json.dumps(dict(model=F, messages=[], stream=True)).encode(),
                                 headers={'Content-Type': 'application/json', 'Host': f'localhost:{port}', 'X-Project': 'test', 'X-Kind': 'test'})
    finish = upstream.finish_stream = threading.Event()
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            first = r.readline()
            assert r.status == 200 and first.startswith(b'data: {'), (r.status, first)
            out = dict(status=r.status, events=1, done=False)
            yield out
            finish.set()
            try: data = r.read()
            except (http.client.HTTPException, OSError) as e: out['error'] = str(e)
            else: out.update(done=data.rstrip().endswith(b'[DONE]'), events=1 + data.count(b'data: '))
    finally: finish.set()


def wait_for(fn, seconds, every=0.1):
    """fn's first true value within `seconds`, STRETCH times that while this Mac's CPU is saturated (routing.Patience, the
    rule the deploys under test follow), else None."""
    from localmodels import routing
    patience = routing.Patience(seconds)
    while not patience.over():
        try:
            v = fn()
            if v: return v
        except Exception: pass                               # not recorded: a test waiting for something to come up
        time.sleep(every)
    return None


def main():
    box = tempfile.mkdtemp(prefix='lmh-')
    procs = []
    try: run(box, procs)
    finally:
        if os.environ.get('KEEP_LOG'): shutil.copy(os.path.join(box, 'gateway.log'), os.environ['KEEP_LOG'])
        for p in procs:
            if p.poll() is None: p.kill()
        for pid in [r['pid'] for r in SUP.registry()] if os.path.isdir(os.path.join(box, 's')) else []:
            try: os.kill(pid, signal.SIGKILL)
            except OSError: pass
        shutil.rmtree(box, ignore_errors=True)
    print(f'{sum(ok)} of {len(ok)} ok')
    return 0 if all(ok) else 1


class FakeConn:
    """A lifeline the test reads: what the supervisor sends a worker."""
    def __init__(self):
        self.sock, self.peer = socket.socketpair()
        self.peer.setblocking(False); self.kind = self.pid = None

    def got(self):
        try: return [json.loads(l)['op'] for l in self.peer.recv(65536).decode().split('\n') if l]
        except BlockingIOError: return []

    def said(self):
        """Every message sent to a client on this connection: progress lines and the final answer."""
        try: return [json.loads(l) for l in self.peer.recv(65536).decode().split('\n') if l]
        except BlockingIOError: return []


def busy_ticks(busy):
    """CPU readings that say `busy` of every 100 ticks are busy."""
    n = [0]
    def ticks():
        n[0] += 100; return (busy * n[0], 0, (100 - busy) * n[0], 0)
    return ticks


def unit_patience():
    """routing.Patience, the rule every deploy time limit follows: its seconds while this Mac's CPU is calm, STRETCH times
    that while the CPU stays saturated, its seconds when there is no CPU reading."""
    from localmodels import routing
    P = getattr(routing, 'Patience', None)
    if P is None: return t('routing.Patience: a time limit that stretches while the CPU is saturated', False, 'no routing.Patience')
    stretch = routing.STRETCH

    def run(ticks, seconds=0.2):
        real = routing.ticks; routing.ticks = ticks
        try:
            p, t0 = P(seconds), time.time()
            while not p.over(): time.sleep(0.02)
            return time.time() - t0, p
        finally: routing.ticks = real
    took, p = run(busy_ticks(20))
    t('calm (20% busy): it runs out after its seconds', 0.2 <= took < 1.2 and not p.saturated, (round(took, 2), p.busy))
    took, p = run(busy_ticks(99))
    t('saturated (99% busy): it runs STRETCH times longer and says the CPU was saturated', 0.2 * stretch <= took < 0.2 * stretch + 1.5
      and p.saturated and p.busy == 0.99, (round(took, 2), p.busy, stretch))
    took, p = run(lambda: None)
    t('no CPU reading: its seconds, as before', 0.2 <= took < 1.2 and not p.saturated, round(took, 2))


def unit_cpu_copy():
    """The supervisor imports nothing from the package, so it keeps its own copy of the CPU reading: the same counters, the
    same threshold and the same stretch as routing.py."""
    from localmodels import routing
    a = getattr(SUP, 'cpu_ticks', lambda: None)()
    b = routing.ticks()
    t("the supervisor's own CPU reading is routing's: four counters that only grow, the same SATURATED and STRETCH",
      a and b and len(a) == 4 and all(y >= x for x, y in zip(a, b)) and getattr(SUP, 'SATURATED', None) == getattr(routing, 'SATURATED', 0)
      and getattr(SUP, 'STRETCH', None) == getattr(routing, 'STRETCH', 0), (a, b))


def unit_warmup_limit(state):
    """The supervisor's warm-up limit (READY_MAX) on a saturated CPU: a worker still warming past it keeps warming, up to
    STRETCH times as long, and the client hears why; one that runs out then is answered busy, its release not marked bad
    (a time-out on a saturated CPU proves nothing about the code). On a calm CPU, READY_MAX stands."""
    from unittest.mock import patch
    stretch = getattr(SUP, 'STRETCH', 6)
    rel = os.path.join(state, 'releases', 'unit-warming')

    def attempt(busy, waited):
        s, conn = SUP.Supervisor(), FakeConn()
        w = SUP.Worker(987001, 9, rel, None)
        s.workers[w.pid] = w
        ticks = busy_ticks(busy)
        with patch.object(SUP, 'cpu_ticks', ticks, create=True):
            w.started, w.warm_cpu = time.time() - waited, ticks()
            s.deploy = dict(release=rel, c=conn, overlap=True, started=w.started, respawns=0, why='deploy', wait=0, worker=w,
                            state='warming', old=None)
            s.advance(); s.advance()                       # two ticks: a progress line is sent once
        said = conn.said()
        conn.sock.close(); conn.peer.close()
        return s, [m for m in said if m.get('progress')], next((m for m in said if m.get('done')), None)
    s, progress, done = attempt(99, SUP.READY_MAX + 1)
    t('past READY_MAX on a saturated CPU the new worker keeps warming, and the client is told once why',
      s.deploy is not None and s.deploy.get('state') == 'warming' and done is None and len(progress) == 1 and 'CPU' in progress[0]['progress'],
      (s.deploy and s.deploy.get('state'), progress, done))
    s, progress, done = attempt(99, SUP.READY_MAX * stretch + 1)
    t('past STRETCH times READY_MAX: answered busy (the CPU named, with the reading), the release not marked bad',
      done and not done.get('ok') and str(done.get('words')).startswith('busy') and done.get('saturated') and 'unit-warming' not in s.state['bad']
      and s.deploy is None, (done, s.state['bad']))
    s, progress, done = attempt(20, SUP.READY_MAX + 1)
    t('on a calm CPU, READY_MAX stands: not ready, not busy, not marked bad (the worker was aborted)',
      done and not done.get('ok') and 'not ready within' in str(done.get('words')) and not done.get('saturated') and 'unit-warming' not in s.state['bad'],
      done)
    s = SUP.Supervisor()
    old = SUP.Worker(987002, 1, rel)
    old.role, old.conn = 'draining', object()
    s.workers[old.pid] = old
    began = time.time() - SUP.FAILOPEN_AFTER - SUP.READY_MAX
    s.deploy = dict(state='waiting-old', c=None, started=began, overlap=False, release=rel, why='deploy')
    s.no_worker_since = began
    with patch.object(s, 'failopen') as failopen, patch.object(s, 'spawn', return_value=SUP.Worker(987003, 2, rel)):
        s.tick()
        t('fail-open leaves the listeners alone during a no-overlap drain', not failopen.called and s.no_worker_since is None)
        del s.workers[old.pid]
        s.advance(); s.advance()
        t('after an unbounded drain the replacement has its full warm-up allowance', s.deploy and s.deploy['state'] == 'warming')
    try: os.remove(os.path.join(state, 'run', 'supervisor.json'))
    except OSError: pass


def unit_restart(state, r1, r2, r3):
    """Review finding: a restarted supervisor forgot what its workers run, and the hub link decided what started next."""
    n = lambda d: os.path.basename(d)
    json.dump(dict(pid=1, current=n(r2), last_good=n(r1), bad=[n(r3)], next_gen=7, probation=dict(release=n(r2), until=time.time() + 60, pid=4242)),
              open(os.path.join(state, 'run', 'supervisor.json'), 'w')) if os.path.isdir(os.path.join(state, 'run')) else None
    s = SUP.Supervisor(); s.restore()
    t('restored from supervisor.json: current, last good, bad, the next gen and the probation under way',
      s.state['current'] == n(r2) and s.state['last_good'] == n(r1) and s.state['bad'] == [n(r3)] and s.state['next_gen'] == 7
      and (s.state.get('probation') or {}).get('release') == n(r2), s.state)
    hub = os.path.join(state, 'hub')
    if os.path.lexists(hub): os.remove(hub)
    os.symlink(os.path.relpath(r3, state), hub)            # the link points at a release that failed
    t('with no worker serving, a new one starts from the release that last served, not from the hub link',
      s.release_dir(None) == os.path.realpath(r2), s.release_dir(None))
    s.state['bad'].append(n(r2))
    t('...and from the last good one when that release is marked bad', s.release_dir(None) == os.path.realpath(r1), s.release_dir(None))
    s.state['bad'].remove(n(r2))
    os.remove(hub)
    a, b = FakeConn(), FakeConn()
    s.hello(a, dict(pid=91001, gen=4, role='serving', release=n(r2), state_protocol=0, accepting=True, keys=[]))
    current = SUP.release_info(r2)['state_protocol']
    s.hello(b, dict(pid=91002, gen=5, role='serving', release=n(r2), state_protocol=current, accepting=True, keys=[]))
    wa, wb = s.workers[91001], s.workers[91002]
    t('an adopted worker keeps the release and state protocol it said in its hello', wa.release == os.path.realpath(r2) and wa.protocol == 0 and wb.protocol == current,
      (wa.release, wa.protocol))
    time.sleep(0.1)
    t('two serving workers adopted (a crash during the overlap): the newest gen serves, every older one drains',
      'drain' in a.got() and 'drain' not in b.got() and wa.role == 'draining' and wb.role == 'serving', (wa.role, wb.role))
    t("a deploy compares state protocols with the serving worker's own (not its release's file)",
      s.same_protocol(SUP.release_info(r1), wb) and not s.same_protocol(SUP.release_info(r1), wa), (SUP.release_info(r1) or {}).get('state_protocol'))
    for c in (a, b): c.sock.close(); c.peer.close()
    os.remove(os.path.join(state, 'run', 'supervisor.json'))


def cpu_deploys(state, port):
    """Deploys while this Mac's CPU is saturated, read through each release's own CPU readings (routing.ticks), so the
    sandbox's real load plays no part. With every core held by another program's work, a cold worker's self-test request
    took more than its 20 s, and the release was marked bad though nothing was wrong with it."""
    print("deploys while this Mac's CPU is saturated (each release reads its own CPU readings)")
    name = os.path.basename
    # 10 s a request on a calm CPU, 60 s on a saturated one; the slow answer takes 15 s more than the request's own work (a
    # cold /hub/snapshot took 10 s with this Mac's real CPU saturated), so it needs the stretch and fits in it
    rs = build(state, 'r-slow-sat', changes(self_test_limit(10), slow_snapshot(15), saturated))
    with Hammer(port) as hm:
        r = call(state, 'deploy', release=name(rs))
        serves = wait_for(lambda: health(port).get('code') == name(rs), 10)
    st = call(state, 'status')
    t('a self-test request slower than its limit on a saturated CPU: the limit stretches, and the release serves',
      r.get('ok') and serves and name(rs) not in (st.get('bad') or []) and not hm.errors, (r, st.get('bad'), hm.errors[:3]))
    g0 = health(port).get('gen')
    rh = build(state, 'r-hang-sat', changes(self_test_limit(1), slow_snapshot(60), saturated))     # gives up at 6 s
    with Hammer(port) as hm: r = call(state, 'deploy', release=name(rh))
    st = call(state, 'status')
    t('one that outlasts even the stretched limit on a saturated CPU: answered busy (the CPU named), the release not marked bad',
      not r.get('ok') and str(r.get('words') or r.get('why') or '').startswith('busy') and r.get('saturated') and 'CPU' in str(r.get('words'))
      and name(rh) not in (st.get('bad') or []), (r, st.get('bad')))
    t('...and the serving worker untouched, nothing refused meanwhile', health(port).get('gen') == g0 and not hm.errors, (health(port).get('gen'), g0, hm.errors[:3]))
    rc = build(state, 'r-slow-calm', changes(self_test_limit(10), slow_snapshot(15), calm))
    with Hammer(port) as hm: r = call(state, 'deploy', release=name(rc))
    st = call(state, 'status')
    t('the same slow request on a calm CPU still fails its release: marked bad, the serving worker untouched',
      not r.get('ok') and not r.get('saturated') and name(rc) in (st.get('bad') or []) and health(port).get('gen') == g0 and not hm.errors,
      (r, st.get('bad'), hm.errors[:3]))


def run(box, procs):
    state, port = os.path.join(box, 's'), free_port()
    os.makedirs(os.path.join(state, 'releases')); os.makedirs(os.path.join(box, 'logs'))
    SUP.SHARED, SUP.RUN = state, os.path.join(state, 'run')                 # this process reads the same registry
    up = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Fake); threading.Thread(target=up.serve_forever, daemon=True).start()
    ps = os.path.join(box, 'ps.json')
    json.dump([dict(identifier=i, modelKey=F, status='idle', sizeBytes=2**30, contextLength=65536, parallel=4, type='llm') for i in (F, F + ':2')], open(ps, 'w'))
    lms = os.path.join(box, 'lms')
    open(lms, 'w').write(f'#!/bin/sh\ncase "$1" in ps) cat {ps};; *) echo ok;; esac\n'); os.chmod(lms, stat.S_IRWXU)
    r1 = build(state, 'r1')
    r2 = build(state, 'r2', lambda d: open(os.path.join(d, 'localmodels', 'marker.txt'), 'w').write('r2\n'))
    r3 = build(state, 'r3', lambda d: open(os.path.join(d, 'localmodels', 'web.py'), 'a').write('\nraise RuntimeError("this release cannot start")\n'))
    os.makedirs(os.path.join(state, 'run'), mode=0o700, exist_ok=True)
    print('what a supervisor knows after a restart (unit: no worker started)')
    unit_restart(state, r1, r2, r3)
    print("deploy time limits on a saturated CPU (units: routing.Patience, the supervisor's copy of the CPU reading, its warm-up limit)")
    unit_patience()
    unit_cpu_copy()
    unit_warmup_limit(state)
    os.symlink(os.path.relpath(r1, state), os.path.join(state, 'hub'))
    env = dict(os.environ, HOME=box, LOCALMODELS_STATE=state, LOCALMODELS_PORT=str(port), LMSTUDIO_URL=f'http://127.0.0.1:{up.server_address[1]}', LMS=lms,
               LMSTUDIO_LOGS=os.path.join(box, 'logs'), LOCALMODELS_PY=sys.executable, LOCALMODELS_NO_KEEPER='1',
               LOCALMODELS_TIMINGS=json.dumps(dict(SOAK=0.5, PROBATION=5, FAILOPEN_AFTER=60)))
    logf = open(os.path.join(box, 'gateway.log'), 'w')
    start = lambda: subprocess.Popen([sys.executable, os.path.join(state, 'hub', 'bin', 'localmodels'), 'gateway'], env=env, stdout=logf, stderr=logf)

    def tail(n=30):
        logf.flush()
        return '\n'.join(open(os.path.join(box, 'gateway.log')).read().split('\n')[-n:])

    print('a supervisor, and its first worker')
    sup = start(); procs.append(sup)
    h = wait_for(lambda: health(port).get('role') == 'serving' and health(port), 60)
    t('the supervisor starts gen 1 from the release the hub points at; it serves on 127.0.0.1 and [::1]',
      h and h.get('code') == os.path.basename(r1) and h.get('gen') == '1' and wait_for(lambda: health(port, '::1'), 5), h and {k: h.get(k) for k in ('code', 'gen', 'role')} or tail())
    def initial_deploy_done():
        st = call(state, 'status')
        return st if st.get('current') == os.path.basename(r1) and not st.get('deploy') else None
    st = wait_for(initial_deploy_done, 30) or {}
    t('status: one serving worker, the listeners, the run', st.get('ok') and [w['role'] for w in st.get('workers', [])] == ['serving'] and sorted(st.get('listeners') or {}) == ['v4', 'v6'], st)
    t('the roles are taken by the serving worker', wait_for(lambda: set(health(port).get('roles') or {}) >= {'peer-poller', 'memory-sampler', 'link-listener', 'batch-runner'}, 10),
      health(port).get('roles'))
    if os.environ.get('ONLY_CPU'):                         # (to work on the saturated-CPU deploys alone)
        cpu_deploys(state, port); up.shutdown(); return

    print('a deploy under load: a new connection every 10 ms on each address, a long stream in flight')
    with Hammer(port) as hm:
        with held_stream(port, up) as out: r = call(state, 'deploy', release=os.path.basename(r2))
        def new_worker():
            h = health(port)
            return h if h.get('pid') == r.get('pid') else None
        h = wait_for(new_worker, 10) or {}
    t('the deploy: gen 2 serves release 2', r.get('ok') and h.get('code') == os.path.basename(r2) and h.get('gen') == '2', r)
    t('not one connection refused, reset or cut while it happened', not hm.errors and hm.n > 50, (hm.n, hm.errors[:3]))
    t('both workers answered during the overlap', len(hm.pids) >= 2, hm.pids)
    t('the stream that began on gen 1 ended whole, after gen 2 took over', out.get('status') == 200 and out.get('done') and out.get('events') == 17, out)
    gone = wait_for(lambda: [w for w in call(state, 'status').get('workers', []) if w['gen'] == 1] == [], 20)
    t('gen 1 drained and exited once its stream had finished', gone, call(state, 'status').get('workers'))
    t('the roles moved to gen 2', wait_for(lambda: set((health(port).get('roles') or {}).values()) == {h.get('pid')}, 10), health(port).get('roles'))
    t('the hub link points at release 2', os.path.realpath(os.path.join(state, 'hub')) == os.path.realpath(r2), os.readlink(os.path.join(state, 'hub')))
    rel = json.load(open(os.path.join(r2, 'RELEASE.json')))
    t('a release is named by its digest and says what it holds', rel.get('digest') == os.path.basename(r2) and rel.get('state_protocol') == llmshare.STATE_PROTOCOL
      and rel.get('supervisor') == SUP.supervisor_digest(r2) and dash.deploy_digest(r2) == os.path.basename(r2), rel)

    print('a release that cannot start')
    with Hammer(port) as hm:
        r = call(state, 'deploy', release=os.path.basename(r3))
    st = call(state, 'status')
    t('refused: its worker failed while warming, and the release is marked bad', not r.get('ok') and os.path.basename(r3) in (st.get('bad') or []), r)
    t('the serving worker is untouched, and nothing was refused meanwhile', health(port).get('gen') == '2' and not hm.errors, hm.errors[:3])
    r = call(state, 'deploy', release=os.path.basename(r3))
    t('a bad release is refused at once without --force', not r.get('ok') and 'marked bad' in str(r.get('why')), r)

    print('the supervisor killed, then started again')
    sup.send_signal(signal.SIGKILL); sup.wait(5)
    with Hammer(port) as hm: wait_for(lambda: hm.n > 20, 15)
    t('its workers serve on (nothing refused) with no supervisor', not hm.errors and hm.n > 20, (hm.n, hm.errors[:3]))
    sup = start(); procs.append(sup)
    st = wait_for(lambda: (lambda s: s if [w for w in s.get('workers', []) if w.get('adopted') and w['role'] == 'serving'] and sorted(s.get('listeners') or {}) == ['v4', 'v6'] else None)(call(state, 'status', timeout=5)), 30)
    t('a new supervisor adopts the serving worker and its listeners', st, st or tail())
    ad = [w for w in (st or {}).get('workers', []) if w.get('adopted')]
    t('...knowing the release it runs and the release that last served', ad and ad[0].get('release') == os.path.basename(r2)
      and (st or {}).get('current') == os.path.basename(r2) and os.path.basename(r3) in ((st or {}).get('bad') or []), st)
    with Hammer(port) as hm:
        r = call(state, 'deploy', release=os.path.basename(r1))
    t('...and hands off from it to release 1, nothing refused', r.get('ok') and health(port).get('code') == os.path.basename(r1) and not hm.errors, (r, hm.errors[:3]))

    cpu_deploys(state, port)

    print('stop')
    t0 = time.time(); sup.send_signal(signal.SIGTERM)
    try: sup.wait(10)
    except subprocess.TimeoutExpired: pass
    done = wait_for(lambda: not SUP.registry(), 10)
    t('SIGTERM with no detach marker: the supervisor and every worker exit within 5 s', sup.poll() is not None and done and time.time() - t0 < 5.5, (sup.poll(), SUP.registry(), round(time.time() - t0, 1)))
    try: health(port, timeout=2); refused = False
    except (urllib.error.URLError, ConnectionError, OSError): refused = True
    t('then the port is closed: clients go straight to LM Studio', refused)
    up.shutdown()


if __name__ == '__main__':
    sys.exit(main())
