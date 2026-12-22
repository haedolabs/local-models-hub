"""dash - the live console of the local models: who is using them, by project and coding session, recent sessions
on this Mac, and how busy the Mac is. Reads only.

  localmodels dash             live, every second, in the terminal (Ctrl-C to stop)
  localmodels dash --once      one look
  localmodels dash --json      machine output
  localmodels dash --no-color

LM STUDIO      server state, gateway state, each loaded instance: generating or idle, slots, memory, tokens processed
               since load against the recycle threshold, instances down or being recycled, peer replicas
CLIENTS        every process with a request in flight or a lease held, by project: via the gateway or direct to LM
               Studio, its coding session, current step, batch and job progress, local agent jobs
SESSIONS       the active coding sessions, by project: working or idle, subagents, workflows, the checkout
               each holds (claims.py)
LAST HOUR      requests through the gateway by project: count, tokens, time queued
THE MAC        the programs using the most processor and memory; the bar: time, memory, load, free disk
"""
import collections, glob, hashlib, json, os, re, shutil, subprocess, sys, time, urllib.request

from . import HOME, claims, llmshare, maint, names, runs, sessions, whois

COLOR = sys.stdout.isatty() and '--no-color' not in sys.argv
TRUE = os.environ.get('COLORTERM', '').lower() in ('truecolor', '24bit')


def _fg(rgb, n):
    """A foreground color: exact where the terminal takes 24-bit color, else the nearest of the 256."""
    return '38;2;%d;%d;%d' % rgb if TRUE else f'38;5;{n}'


# The Haedo Labs™ palette, as on the dashboard: sapphire and its steps, the shared beige-grey, off-white, the hairline grey.
# The letters keep their old roles: g good, y warning, r critical (off-white: no red), c the accent, m Claude, b rules.
C = dict(g=_fg((135, 172, 232), 110), y=_fg((188, 164, 150), 181), r=_fg((236, 231, 223), 255), c=_fg((69, 120, 206), 68),
         m=_fg((169, 198, 244), 153), b=_fg((94, 90, 84), 240), w=_fg((236, 231, 223), 255), B='1', d='2', R='7')
INSTALLED = None                                         # SHARED/hub: the copy launchd runs the gateway from (_state_paths)


@llmshare.on_state
def _state_paths(root):
    global INSTALLED
    INSTALLED = os.path.join(root, 'hub')


PROVIDERS = []                                            # (title, fn): a project's own rows, added to its own view
_cache, _files = {}, {}
ENV = dict(os.environ, LC_ALL='C')                        # ps and vm_stat print numbers the same way whatever the Mac's language


def k(text, *codes):
    return f"\033[{';'.join(C[x] for x in codes)}m{text}\033[0m" if COLOR else str(text)


def sh(cmd, timeout=10):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=ENV)
        return r.stdout + r.stderr
    except (OSError, subprocess.SubprocessError): return ''


def every(key, seconds, fn, screens=False):
    """fn(), reused for `seconds` (the dash refreshes every second; some readings need not). screens: the value shows what
    the screens show, so it is reused only while that holds (names.screen_key) and computed while it holds still (names.steady)."""
    look = names.screen_key if screens else lambda: None
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < seconds and hit[2] == look(): return hit[1]
    val, tag = names.steady(fn) if screens else (fn(), None)
    if not (screens and tag is None): _cache[key] = (time.time(), val, tag)   # one computed with every name hidden is not kept
    return val


def _file(path, parse):
    """A file's parsed contents, reread only when it changed."""
    try: m = os.path.getmtime(path)
    except OSError: return None
    hit = _files.get(path)
    if hit and hit[0] == m: return hit[1]
    try: val = parse(path)
    except (OSError, ValueError): val = None
    _files[path] = (m, val)
    if len(_files) > 4000:
        for p in sorted(_files, key=lambda p: _files[p][0])[:2000]: _files.pop(p, None)
    return val


def ago(t):
    s = max(0, int(time.time() - t))
    return f'{s}s' if s < 120 else f'{s // 60}m' if s < 7200 else f'{s // 3600}h'


def short(model):
    return re.sub(r'^[^/]+/', '', model or '?')


def add_provider(title, fn):
    """Another program adds its own rows to its own view: fn() -> [{kind, what, since, pct, left, by}]."""
    PROVIDERS.append((title, fn))


# ---------------------------------------------------------------- gather
def digest(folder, pages=True):
    """The hub's code in a folder, as 12 hex digits; pages=False leaves out the dashboard page (read per request)."""
    h = hashlib.sha1()
    for f in sorted(glob.glob(os.path.join(folder, 'localmodels', '*.py')) + (glob.glob(os.path.join(folder, 'localmodels', '*.html')) if pages else [])):
        try: h.update(os.path.basename(f).encode()); h.update(open(f, 'rb').read())
        except OSError: pass
    return h.hexdigest()[:12]


DEPLOYED = ('localmodels', os.path.join('bin', 'localmodels'), 'LICENSE', os.path.join('.claude-plugin', 'plugin.json'))


def deploy_files(root):
    """The files a release holds, relative to root: localmodels/ (no __pycache__, .pyc or dotfiles), bin/localmodels,
    LICENSE and the plugin manifest (the dashboard's corner reads the last two)."""
    out = []
    for top in DEPLOYED:
        p = os.path.join(root, top)
        if os.path.isdir(p):
            for d, dirs, files in os.walk(p):
                dirs[:] = sorted(x for x in dirs if x != '__pycache__' and not x.startswith('.'))
                out += [os.path.relpath(os.path.join(d, f), root) for f in files if not f.endswith('.pyc') and not f.startswith('.')]
        elif os.path.isfile(p): out.append(top)
    return sorted(out)


def deploy_digest(root):
    """What a release is: sha256 over its files' relative paths and bytes, 16 hex characters (a release folder's name, and
    the code a gateway says it runs in /hub/health)."""
    h = hashlib.sha256()
    for rel in deploy_files(root):
        try: data = open(os.path.join(root, rel), 'rb').read()
        except OSError: continue
        h.update(rel.encode() + b'\0'); h.update(len(data).to_bytes(8, 'big')); h.update(data)
    return h.hexdigest()[:16]


def health(fresh=False):
    """The serving gateway's /hub/health, or None when none answers (cached 2 s)."""
    def get():
        try: return json.load(llmshare.urlopen(llmshare.HUB + '/hub/health', timeout=1))
        except (OSError, ValueError): return None
    if fresh: _cache.pop('health', None)
    return every('health', 2, get)


def door():
    """The gateway: up or not; whether it runs the code in this checkout now (the serving gateway's code digest, from
    /hub/health; for a gateway older than that, the installed copy's files); and the generations still draining."""
    up = llmshare.hub_up(fresh=True)

    def stale():
        h = health()
        code = (h or {}).get('code')
        if code: return code != (deploy_digest(HOME) if len(code) == 16 else digest(HOME, pages=False))   # 12 hex: a gateway from before releases
        return os.path.isdir(INSTALLED) and digest(INSTALLED) != digest(HOME)
    draining = [dict(gen=r.get('gen'), pid=r['pid'], open=r.get('open')) for r in llmshare.live_gateways() if r.get('role') == 'draining']
    return dict(up=up, port=llmshare.HUB_PORT, stale=bool(every('stale', 10, stale)), draining=draining,
                write_problem=(health() or {}).get('write_problem') if up else None)


def lmstudio():
    def server():
        try: llmshare.urlopen(llmshare.LMSTUDIO + '/v1/models', timeout=3); return 'on'
        except (TimeoutError, urllib.error.URLError) as e:
            if isinstance(getattr(e, 'reason', e), (TimeoutError, OSError)) and not isinstance(getattr(e, 'reason', None), ConnectionRefusedError):
                return (_cache.get('server') or (0, 'on'))[1]       # slow under load: as it was
            return 'off'
        except OSError: return 'off'
    models = llmshare.loaded()                                        # the listing the door keeps (read at most every 20 s)
    busy = every('busy', 1, llmshare.busy_slots)
    models = [dict(m, busy=busy.get(llmshare._safe(m['id']), 0)) for m in models]
    return dict(server=every('server', 3, server), models=models, families=families(models))


def _chat_active(m):
    """Whether a chat instance is actively running inference (generating, processing a prompt, etc.), excluding
    embedding models, IDLE, LOADING, and UNLOADING."""
    if not isinstance(m, dict) or m.get('type') == 'embedding' or llmshare.embedding(m.get('id')): return False
    state = str(m.get('state') or '').strip().upper()
    return bool(state) and state not in ('IDLE', 'LOADING', 'UNLOADING')


def family_words(f):
    """A loaded model in a few plain words: 'qwen/qwen3.6-35b-a3b as 2 copies, 8 at once (3 busy, 75.5 GB)'."""
    m = f['copies'][0]
    if f.get('kind') == 'embedding':
        return f"{f['id']}: embedding model, {'kept loaded' if llmshare.embedding(f['id']) else 'loaded'} ({m['state'].lower()}, {m.get('size')})"
    if f['busy'] or any(_chat_active(c) for c in f['copies']): state = 'generating'
    elif m.get('state') == 'IDLE' and any(c.get('state') == 'IDLE' and llmshare.model_busy(c) for c in f['copies']): state = 'queued'
    else: state = m['state'].lower()
    if len(f['copies']) > 1: return f"{f['id']}: {len(f['copies'])} replicas, {f['at_once']} slots ({state}, {f['busy']} active, {f['size']:.1f} GB)"
    return f"{f['id']}: 1 instance, {f['at_once']} slots ({state}, {f['busy']} active, {m.get('size')})"


def families(models):
    """The loaded models grouped by family (a model loaded as two copies is one model):
    [{id, kind, copies: [models], at_once, busy, size}], first copy first; kind 'embedding' for an embedding model (its
    family's kind, or LM Studio's type), whose slots are no batch's: at_once 0."""
    out = {}
    for m in models: out.setdefault(llmshare.family(m['id']), []).append(m)
    from .models import gb
    def kind(f, ms): return 'embedding' if llmshare.embedding(f) or any(m.get('type') == 'embedding' for m in ms) else 'llm'
    return [dict(id=f, kind=kind(f, ms), copies=sorted(ms, key=lambda m: (m['id'] != f, len(m['id']), m['id'])),
                 at_once=0 if kind(f, ms) == 'embedding' else sum(m['parallel'] or 0 for m in ms),
                 busy=sum(m.get('busy', 0) for m in ms), size=sum(gb(m.get('size')) for m in ms)) for f, ms in out.items()]


def embedding_words(models=None):
    """Each embedding family in the settings that is not loaded now, in words: ['<id>: embedding model not loaded: why']."""
    from . import models as M
    return [f"{e['id']}: embedding model not loaded: {e['words']}" for e in M.embeddings_view(models) if not e['loaded']]


def batch(log_dir):
    """A batch folder's progress (plan.json, one .running file per job at work, one .json per job done)."""
    if not log_dir or not os.path.isdir(log_dir): return None
    def read_json(path):
        with open(path) as f: return json.load(f)
    plan = _file(os.path.join(log_dir, 'plan.json'), read_json)
    plan = plan if isinstance(plan, dict) else {}         # a client's file: a shape it did not mean is no plan, never an exception
    done = [f for f in glob.glob(os.path.join(log_dir, '*.json')) if os.path.basename(f) not in ('summary.json', 'plan.json', 'jobs.json', 'runner.json')]
    times = []
    for f in done:
        r = _file(f, read_json)
        if isinstance(r, dict): times.append(r.get('seconds') or 0)
    jobs = plan.get('jobs')
    total = len(jobs) if isinstance(jobs, list) and jobs else None
    typical = sorted(times)[len(times) // 2] if times else None
    running = glob.glob(os.path.join(log_dir, '*.running'))
    parallel = plan.get('parallel')                        # a number, or a word ("hub slots"): then the jobs running now stand for it
    parallel = parallel if isinstance(parallel, int) and not isinstance(parallel, bool) and parallel > 0 else max(1, len(running))
    left = (total - len(done)) * (sum(times) / len(times)) / parallel if total and times and total > len(done) else None
    now = []
    for r in running:
        try:
            raw = open(r).read(); info = json.loads(raw) if raw.startswith('{') else dict(since=float(raw or time.time()))
        except (OSError, ValueError): info = {}
        since = info.get('since') or time.time()
        if (info.get('pid') and not llmshare._alive(info['pid'])) or time.time() - since > 4 * 3600: continue   # a runner that died left it
        pct = min(95, int(100 * (time.time() - since) / typical)) if typical else None
        now.append(dict(job=os.path.basename(r)[:-8], since=since, step=info.get('step'), pct=pct,
                        left=max(0, int(typical - (time.time() - since))) if typical else None))
    return dict(name=os.path.basename(log_dir.rstrip('/')), done=len(done), total=total, left=int(left) if left else None,
                finish=time.time() + int(left) if left else None,     # as runs.py gives it: every progress with a time left has its finish
                pct=int(100 * len(done) / total) if total else None, now=sorted(now, key=lambda x: x['since']))


def live_runs():
    """The runs going on now (runs.py): from the last 3 hours of requests and those in flight, with each run name's last
    pace and each phase's tokens per item on this Mac (the last 7 days, reread every 10 minutes) for an estimate before
    the first unit is done, and the runs' declared plans (POST /hub/runs)."""
    rows, marks = every('runrows', 5, lambda: llmshare.requests_log(3)), llmshare.inflight()
    week = lambda: llmshare.requests_log(24 * 7)
    hist = every('runhist', 600, lambda: (lambda w: (runs.history(w), runs.costs(w)))(week()))
    out = runs.progress(rows, marks, history=hist[0], plans=every('runplans', 5, runs.plans), costs=hist[1])
    for g in out.values():                       # a named run's work lately: per item, per request, where, what failed (runs.stats)
        if g.get('kind') == 'run' and g.get('started'):
            try: g['stats'] = runs.stats(rows, marks, g['project'], g['name'], g['started'], run_id=g.get('run_id'))
            except Exception as e:
                from . import errors; errors.record('dash: run stats', e)
    return out


def going_plans():
    """The declared run plans (POST /hub/runs) whose run is going on now. A plan never ended stays on disk for days; screens
    list only the runs live_runs() counts as going."""
    live, since = every('going', 5, live_runs), time.time() - runs.ACTIVE
    return [p for p in every('runplans', 5, runs.plans) if not p.get('ended')
            and ((p.get('updated') or 0) >= since or live.get((p['project'], p['run']), {}).get('kind') == 'run')]


def attach_runs(out):
    """Give each program its batch and its job: a run it named (X-Run) is the batch, and the phase it is on now (its step
    words, "check 10 of 50") the job; a phase read from step words alone is a job with no batch size known. The row's
    'since' becomes when the batch (or the job) began, not when the program first used a model. Progress that cannot be
    read is recorded and leaves the rows as they are: it never takes the client list with it."""
    try: live = live_runs()
    except Exception as e:
        from . import errors; errors.record('dash: run progress', e); return
    processes = collections.Counter(r['project'] for r in out)
    by_project = collections.defaultdict(list)
    for g in live.values(): by_project[g['project']].append(g)
    for r in out:
        r.setdefault('job', None)
        project = r['project']
        observed = r.get('runs') or []
        ids = r.get('run_ids', [])
        match = None
        if len(ids) > 1: continue
        if len(observed) == 1 and observed[0]:
            candidate = live.get((project, observed[0]))
            if candidate and candidate['kind'] == 'run' and (not ids or candidate.get('run_id') == ids[0]):
                match = candidate
        elif observed == [None] and processes[project] == 1:
            phase = runs.parse_step(r.get('step'))
            candidate = live.get((project, phase[0])) if phase else None
            if candidate and candidate['kind'] == 'phase': match = candidate
        elif not observed and r.get('lease') and processes[project] == 1 and len(by_project[project]) == 1:
            candidate = by_project[project][0]
            if not candidate.get('run_id'): match = candidate
        if not match: continue
        if match['kind'] == 'run':
            own = r.get('batch') if r.get('batch') and not r['batch'].get('name') else None
            r['batch'] = dict(match, now=(own or {}).get('now') or [])
            r['job'] = match.get('job') or (dict(own, name=own.get('phase') or None) if own else None)
            r['since'] = match['started']
        elif not r.get('batch'):
            r['job'], r['since'] = dict(match), match['started']


def request_blocker(mark, now=None):
    """The mark's current wait. Older gateways recorded only request and pause start times. away: the request is deferred
    from this Mac's replicas as opportunistic work and queued for a peer's (gateway.Door._away)."""
    state = mark.get('state') or ''
    if state == 'answering': return None
    if state == 'paused': reason = f"deferred: {mark['deferred'].rstrip('.')}" if mark.get('deferred') else 'paused; resume required'
    elif state == 'queued' and mark.get('away'): reason = f"deferred here: {mark['away'].rstrip('.')}; waiting for a slot on a peer"
    elif state == 'queued': reason = mark.get('wait_for') or ('waiting for a slot' if mark.get('cands') else 'waiting for admission')
    else: reason = state.removeprefix('held: ') or 'waiting for admission'
    previous = mark.get('blocker')
    if previous and previous['reason'] == reason: return previous
    return dict(reason=reason, since=mark.get('blocked_at') or mark.get('paused_at') or now or mark.get('since'), automatic=state != 'paused' or bool(mark.get('deferred')))


def client_state(row):
    row = dict(row, held=(row.get('held') or 0) - (row.get('deferred') or 0))     # held by a pause; deferred has its own count
    parts = [f"{row[k]} {label}" for k, label in (('answering', 'active'), ('waiting', 'queued'), ('blocked', 'blocked'), ('held', 'paused'),
             ('deferred', 'deferred'), ('direct', 'direct to LM Studio (bypassing the gateway)')) if row.get(k)]
    reasons = dict.fromkeys(b['reason'] for b in row.get('blockers', []))
    return ' · '.join(parts + list(reasons)) or 'idle (lease held)'


def users(shown=True):
    """Every program using a local model now, one row per program: [{pid, project, app, harness, session, title, claim,
    kind, models, since, answering, waiting, direct, via, step, batch}], busiest first."""
    rows = {}

    def row(pid, project=None):
        r = rows.get((pid, project))
        if r is None:
            r = rows[pid, project] = dict(pid=pid, project=project, app=None, harness=None, session=None, host_session=None, kind=None, models=[], since=time.time(), blocked=0, blockers=[],
                                 answering=0, waiting=0, held=0, deferred=0, direct=0, via=None, step=None, batch=None, lease=False)
        return r
    for d in llmshare.leases():                      # a front's requests over the link: one row per front and project
        r = row(('link', d['from'], d.get('project')) if d.get('from') else d.get('pid'), d.get('project'))
        r['project'] = r['project'] or d.get('project')
        if d.get('via') != 'hub' or not r['kind']:                # a run's own lease says what it is; the hub's only that it is
            r['kind'] = d.get('kind') if d.get('via') != 'hub' or d.get('kind') != 'other' else (r['kind'] or 'other')
        if d.get('via') != 'hub': r['lease'] = True
        r['via'] = r['via'] or ('hub' if d.get('via') == 'hub' else None)
        r['models'] += [m for m in d.get('models') or [] if m not in r['models']]
        r['since'] = min(r['since'], d.get('since') or time.time())
        for f in ('session', 'host_session', 'harness', 'app', 'step'): r[f] = r[f] or d.get(f)
        if d.get('log_dir'):
            try: r['batch'] = batch(d['log_dir'])          # a client's folder: progress that cannot be read is recorded, the row stays
            except Exception as e:
                from . import errors; errors.record('dash: batch progress', e)
        elif d.get('total'): r['batch'] = dict(name='', done=d.get('done', 0), total=d['total'], pct=int(100 * d.get('done', 0) / max(1, d['total'])), left=None, now=[])
    for f in llmshare.inflight():
        r = row(('link', f['from'], f.get('project')) if f.get('from') else f.get('pid') or ('hub', f.get('project')), f.get('project'))
        r['via'] = 'hub'
        r[{'queued': 'waiting', 'paused': 'held', 'answering': 'answering'}.get(f.get('state'), 'blocked')] += 1
        if f.get('state') == 'paused' and f.get('deferred'): r['deferred'] += 1    # of those held: waiting for spare capacity, not for a resume
        blocker = request_blocker(f)
        if blocker: r['blockers'].append(blocker)
        if f.get('run') not in r.setdefault('runs', []): r['runs'].append(f.get('run'))
        if f.get('run_id') not in r.setdefault('run_ids', []): r['run_ids'].append(f.get('run_id'))
        if f.get('model') and f['model'] not in r['models']: r['models'].append(f['model'])
        for x in ('session', 'host_session', 'harness', 'app', 'project', 'step'): r[x] = r[x] or f.get(x)
        r['since'] = min(r['since'], f.get('since') or time.time())
    lm = every('lmpid', 30, lambda: {p for p, (_, c) in _procs().items() if 'LM Studio' in c or '.lmstudio' in c})
    hubs = gateway_pids()
    for pid, n in every('direct', 3, lambda: whois.clients_of(1234, skip=lm | hubs)).items():
        who = whois.identity(pid)
        r = row(pid, who.get('project'))
        r['direct'] = n
        for x in ('session', 'host_session', 'harness', 'app'): r[x] = r[x] or who.get(x)
        r['project'] = r['project'] or who.get('project') or who.get('app')
    out, held = [], claims.titled(claims.current())
    for r in rows.values():
        if not r['project']: r['project'] = '?'
        r['session_source'] = sessions.source_of(r['session'], r['host_session'], r['harness'])
        r['session_root'], r['title'] = sessions.root_title(r['session'], r['host_session'], r['harness'])
        link = isinstance(r['pid'], tuple) and r['pid'][0] == 'link'     # a front's requests: their claims are on the front
        folder = whois.identity(r['pid']).get('folder') if isinstance(r['pid'], int) and r['pid'] > 0 else None
        r['claim'], r['claim_match'] = claims.match(r['harness'], r['session'], folder, held) if held and not link else (None, None)
        sp = runs.session_paused(r['session'], r['host_session'])
        r['session_paused'] = names.pause(sp, hide=names.private(r['project']), quiet=()) if sp else None   # this row's own project decides
        out.append(r)
    models = lmstudio()['models']
    busy = [m['id'] for m in llmshare.chat_rows(models) if _chat_active(m)]
    if busy and not any(r['answering'] or r['direct'] for r in out):
        _cache.setdefault('own', (time.time(), None))           # LM Studio says "generating" a moment after a request ends:
        if time.time() - _cache['own'][0] >= 3:                  # name its own chat window only after 3 s of it
            out.append(dict(pid=0, project="LM Studio's own chat", app='LM Studio', kind='chat', models=busy, since=_cache['own'][0],
                            answering=1, waiting=0, held=0, direct=0, via=None, step=None, batch=None, title=None, session=None, lease=False))
    else: _cache.pop('own', None)
    attach_runs(out)                                            # matched on the names as seen; then shown as the person named them
    for r in out:                                               # its pause control: the key names the run (or the project) without the names
        observed, progress = r.get('runs') or [], r.get('batch') or {}
        rn = observed[0] if len(observed) == 1 else None
        if not observed and progress.get('kind') == 'run': rn = progress['name']
        ids = r.get('run_ids') or []
        rid = ids[0] if len(ids) == 1 else None
        scope = 'run' if rn else 'project'
        if len(observed) > 1 or len(ids) > 1 or (progress and not rn): scope = None
        if scope == 'run':
            plan = runs.current(r['project'], rn)
            if plan and (plan.get('ended') or plan.get('run_id') != rid): scope = None
            if rid and not plan: scope = None
        p = runs.paused_for(r['project'], rn, rid) if scope == 'run' else runs.paused_for(r['project'])
        r['pause_scope'] = scope
        r['run_id'] = rid if scope == 'run' else None
        r['pause_key'] = (rid or runs.pause_key(r['project'], rn)) if scope else None
        r['paused'] = names.pause(p) if p else None
        r['opportunistic'] = any(runs.opportunistic_for(r['project'], name) for name in ([rn] if rn else observed or [None]))
    if shown: out = [names.user(r) for r in out]               # shown=False: the names as seen (localmodels name lists them)
    return sorted(out, key=lambda r: (-(r['answering'] + r['direct'] + r['waiting'] + r['held'] + r.get('blocked', 0) > 0), r['since']))


def _procs():
    out = {}
    for line in sh(['ps', '-axo', 'pid=,ppid=,command=']).split('\n'):
        m = re.match(r'\s*(\d+)\s+(\d+)\s+(.*)', line)
        if m: out[int(m.group(1))] = (int(m.group(2)), m.group(3))
    return out


def gateway_words():
    """The gateway's workers in one line, from the registry: 'gateway: gen 8 (pid 4123) serving 3f9a12c0 since 10:42;
    draining: gen 7 (pid 3988): 5 connections, 2 queued, oldest 14 min'. None when no gateway is registered."""
    rows = llmshare.live_gateways()
    if not rows: return None
    clock = lambda t: time.strftime('%H:%M', time.localtime(float(t or 0)))
    parts = [f"gen {r.get('gen')} (pid {r['pid']}) {r.get('role') or '?'} {str(r.get('code') or '')[:8]} since {clock(r.get('started'))}"
             for r in rows if r.get('role') in ('serving', 'warming')]
    draining = [r for r in rows if r.get('role') == 'draining']
    if draining:
        parts.append('draining: ' + ', '.join(f"gen {r.get('gen')} (pid {r['pid']}): {r.get('open') or 0} connections, {r.get('queued') or 0} queued"
                                               + (f", oldest {int(float(r['oldest']) // 60)} min" if r.get('oldest') else '') for r in draining))
    return 'gateway: ' + '; '.join(parts)


def gateway_pids():
    """The gateway processes on this Mac (never counted as clients that bypass the gateway): the registry's live gateways,
    draining ones included, and the supervisor; a gateway older than the registry by its marks, or by /hub/health when no
    gateway is registered (a worker never asks its own port)."""
    pids = {r['pid'] for r in llmshare.live_gateways()}
    sup = llmshare.supervisor()
    if sup: pids.add(sup.get('pid'))
    pids |= {f.get('hub_pid') for f in llmshare.inflight() if llmshare.gateway_live(f.get('hub_pid')) is None}
    if not pids and not os.environ.get('LOCALMODELS_LISTEN'): pids.add(_hub_pid())
    return {p for p in pids if p}


def _hub_pid():
    h = health()
    return h.get('pid') if isinstance(h, dict) else None


def recent_sessions(hours=3, users=None):
    """The coding sessions that are active: working, using the models, paused, holding a live claim, or written within
    runs.ACTIVE. Read from the last hours' records (sessions.recent), each with its claims and its session pause, plus a row
    for each session that holds a claim without being listed (claims.attach)."""
    raw = claims.attach(every(('sessions', hours), 3, lambda: sessions.recent(hours)))
    quiet = None
    for c in raw:
        sp = runs.session_paused(c['id'], c.get('host'))
        if sp and quiet is None: quiet = names.private_sessions(llmshare.inflight())     # read once for every paused row
        c['paused'] = names.pause(sp, hide=names.private(c.get('project') or '?'), quiet=quiet) if sp else None
    cs = [names.session(c) for c in raw]
    if users is not None:
        using = {u[k] for u in users for k in ('session', 'host_session', 'session_root') if u.get(k)}
        for c in cs: c['uses'] = c['id'] in using or c.get('host') in using
    since = time.time() - runs.ACTIVE
    return [c for c in cs if c.get('working') or c.get('uses') or c.get('paused') or c.get('claims') or c['last'] >= since]


def session_facts(session):
    """What this Mac knows of a coding session: (its harness or None, the projects it was seen in), from its requests and
    leases now, its live claims, and the session records the hub reads. A request counts only when the gateway found its
    session in the program's own environment (its harness known): an X-Session tag, or a front's word over the link, could
    name any session."""
    harness, projects = None, set()
    ids = sessions.aliases(session)                             # the desktop app's ID and Claude Code's name one session
    for c in claims.current():
        if not (isinstance(c['session'], str) and ids & sessions.aliases(c['session'])): continue
        harness = harness or (c['harness'] if c['harness'] in llmshare.HARNESS_NAMES else None)
        if c.get('project'): projects.add(c['project'])
    for r in users(shown=False):
        if not r.get('harness') or (isinstance(r.get('pid'), tuple) and r['pid'][0] == 'link'): continue
        if ids & {r.get('session'), r.get('host_session')}:
            harness = harness or r.get('harness')
            if r.get('project') and r['project'] != '?': projects.add(r['project'])
    for c in every(('sessions', 3), 3, lambda: sessions.recent(3)):
        if ids & {c.get('id'), c.get('host')}:
            harness = harness or {'Claude Code': 'claude-code', 'OpenCode': 'opencode'}.get(c.get('source') or 'Claude Code')
            if c.get('project'): projects.add(c['project'])
    return harness, projects


def claude(hours=3):
    """Claude-only view for existing dashboard clients."""
    return sessions.by_source(recent_sessions(hours))['Claude Code']


def last_hour():
    return every('lasthour', 10, lambda: llmshare.by_project([names.request(r) for r in llmshare.requests_log(1)]), screens=True)


NAMES = {'LM Studio': 'LM Studio (the local models)', 'WindowServer': 'the screen', 'kernel_task': 'macOS itself', 'claude': 'Claude Code',
         'python3': 'a script', 'Python': 'a script', 'Google Chrome': 'Chrome', 'Claude': 'the Claude app', 'mds_stores': 'Spotlight, indexing',
         'backupd': 'Time Machine', 'com.apple.WebKit': 'web pages', 'node': "node (LM Studio's models run here)", 'Safari': 'Safari'}


def top(n=6):
    merged = {}
    for line in sh(['ps', '-Arco', 'pcpu,rss,comm']).split('\n')[1:]:
        p = line.split(None, 2)
        if len(p) < 3: continue
        name = os.path.basename(p[2])
        nice = next((v for kk, v in NAMES.items() if name.startswith(kk)), name)
        m = merged.setdefault(nice, dict(name=nice, cpu=0.0, mem=0.0))
        try: m['cpu'] += float(p[0].replace(',', '.')); m['mem'] += int(p[1]) / 2**20
        except ValueError: continue
    return sorted(merged.values(), key=lambda r: -r['cpu'])[:n]


def memory():
    """This host's memory in GiB: (used, total), used as Activity Monitor's "Memory Used". A peer reports the same figure."""
    from . import admission, models
    sample = admission.host_sample(max_age=None)
    return (sample['used'], sample['total']) if sample else models.memory()


_cpu = {'lib': None, 'prev': None}


def _cpu_ticks():
    """Per-core CPU ticks (user, system, idle, nice) from host_processor_info, or None where it is not available."""
    import ctypes, ctypes.util
    if _cpu['lib'] is None:
        lib = ctypes.CDLL(ctypes.util.find_library('c'))
        lib.mach_host_self.restype = ctypes.c_uint
        _cpu['lib'] = (lib, ctypes.c_uint.in_dll(lib, 'mach_task_self_'))
    lib, task = _cpu['lib']
    n, info, cnt = ctypes.c_uint(), ctypes.POINTER(ctypes.c_int)(), ctypes.c_uint()
    if lib.host_processor_info(lib.mach_host_self(), 2, ctypes.byref(n), ctypes.byref(info), ctypes.byref(cnt)) != 0: return None
    try: return [tuple(info[i * 4 + k] & 0xffffffff for k in range(4)) for i in range(n.value)]
    finally: lib.vm_deallocate(task, ctypes.cast(info, ctypes.c_void_p), ctypes.c_size_t(cnt.value * 4))   # the kernel's copy, returned


def soc():
    """This Mac's chip at work: {name, cpu: [% busy per core], cpu_pct, gpu_pct, gpu_cores, gpu_mem_gb}. Core load is the
    share of non-idle ticks since the last reading (a first reading samples 0.25 s); the GPU's from IOAccelerator."""
    now, cur = time.time(), _cpu_ticks()
    prev = _cpu['prev']
    if cur and (not prev or now - prev[0] > 30): time.sleep(0.25); prev, cur = (now, cur), _cpu_ticks()
    cores = None
    if cur and prev and len(prev[1]) == len(cur):
        cores = []
        for a, b in zip(prev[1], cur):
            d = [(y - x) & 0xffffffff for x, y in zip(a, b)]
            cores.append(round(100 * (d[0] + d[1] + d[3]) / max(1, sum(d))))
    if cur: _cpu['prev'] = (time.time(), cur)
    io = sh(['ioreg', '-r', '-d', '1', '-w', '0', '-c', 'IOAccelerator'])
    num = lambda k: int((re.search(rf'"{re.escape(k)}"\s*=\s*(\d+)', io) or [0, -1])[1])
    gpu, mem = num('Device Utilization %'), num('In use system memory')
    gcores = every('gpu-cores', 86400, lambda: num('gpu-core-count'))
    return dict(name=every('cpu-name', 86400, lambda: sh(['sysctl', '-n', 'machdep.cpu.brand_string']).strip()),
                cpu=cores, cpu_pct=round(sum(cores) / len(cores)) if cores else None,
                gpu_pct=gpu if gpu >= 0 else None, gpu_cores=gcores if gcores > 0 else None,
                gpu_mem_gb=round(mem / 2**30, 1) if mem >= 0 else None)


def mac():
    from . import admission, models
    sample = admission.host_sample(max_age=None)
    used, total = (sample['used'], sample['total']) if sample else models.memory()
    load = sh(['sysctl', '-n', 'vm.loadavg']).strip('{} \n').split()[:3]
    try: st = os.statvfs('/System/Volumes/Data'); free = st.f_bavail * st.f_frsize / 1e9
    except OSError: free = 0
    return dict(used=used, total=total, load=load, free=free, memory_at=sample.get('at'))


def pool(m=None, ps=None):
    """Memory across this Mac and its peers that are up and report it: {used, total, hosts: [{name, used, total}]}, this
    Mac first; one host when there are no peers. m: mac() if already read; ps: peers.view() if already read."""
    from . import peers
    used, total = (m['used'], m['total']) if m else memory()
    hosts = [dict(name=peers.me(), used=round(used, 1), total=round(total, 1))]
    for p in (peers.view() if ps is None else ps) or []:
        mm = p.get('memory') if isinstance(p.get('memory'), dict) else {}
        if p.get('state') in ('up', 'maintenance') and mm.get('total'):
            hosts.append(dict(name=p.get('name'), used=round(float(mm.get('used') or 0), 1), total=round(float(mm['total']), 1)))
    return dict(used=round(sum(h['used'] for h in hosts), 1), total=round(sum(h['total'] for h in hosts), 1), hosts=hosts)


def snapshot():
    """The terminal dash's reading, all of it computed while what the screens show held still (names.steady)."""
    return names.steady(_snapshot)[0]


def _snapshot():
    extra = {}
    for title, fn in PROVIDERS:
        try: extra[title] = fn()
        except Exception as e:
            extra[title] = [dict(kind='note', what=f'could not read: {e}', since=time.time())]
            from . import errors; errors.record(f'dash: {title}', e)
    from . import peers
    local, remote, clients = mac(), claims.screen_peers(peers.view()), users()
    cs = recent_sessions(users=clients)
    return dict(time=time.strftime('%H:%M:%S'), door=door(), lmstudio=lmstudio(), users=clients, sessions=cs, claude=sessions.by_source(cs)['Claude Code'],
                last_hour=last_hour(), top=every('top', 5, top), mac=local, extra=extra, crashes=every('crashes', 5, crash_view),
                maintenance=maint.view(), switching=maint.switching(), peers=remote, pool=pool(local, remote), heavy=heavy_queue(),
                switch_requests=switch_request_lines())


def heavy_queue():
    """The heavy-run queue (heavy.queue), or None; a failure to read it is recorded and shows as no queue."""
    try:
        from . import heavy
        return heavy.queue()
    except Exception as e:
        from . import errors; errors.record('dash: heavy runs', e)
        return None


def switch_request_lines():
    """The switch requests (demand.lines), or none; a failure to read them is recorded and shows as none."""
    try:
        from . import demand
        return demand.lines()
    except Exception as e:
        from . import errors; errors.record('dash: switch requests', e)
        return []


def heavy_lines(q):
    """The heavy-run queue as plain lines: the holder with its time so far and estimate, then each waiter in order."""
    if not q: return []
    from .timings import span
    out = []
    if q.get('pid') is not None:
        est = '' if not q.get('expect') else (f" of about {span(q['expect'])}" if q.get('left', 0) >= 0 else f", {span(-q['left'])} over its {span(q['expect'])}")
        out.append(f"heavy run  {q.get('project') or '?'} · {q['what']} · {span(q['seconds'])}{est}")
        if q.get('warning'): out.append(f"heavy run  warning: {q['warning']}")
    for i, w in enumerate(q.get('waiting') or [], 1):
        turn = '' if w.get('turn_in') is None else ' · turn in about ' + span(w['turn_in']) if w['turn_in'] >= 60 else ' · next'
        out.append(f"waiting {i}  {w.get('project') or '?'} · {w['what']} · {span(w['seconds'])}{turn}")
    return out


def crash_view():
    """Models down after a crash now, the last crash of the day in a line, and the recycle in progress (crashes.py, recycle.py)."""
    from . import crashes, recycle
    down = crashes.down()
    day = [x for x in crashes.history(1) if not any(d['family'] == x['family'] for d in down)]
    j = recycle.job()
    return dict(down=down, last=crashes.words(day[0]) if day else None, brief=crashes.brief(day[0]) if day else None, recycling=recycle.words(j) if j else None)


def pause_note(r):
    """' · paused since 21:10, 2 requests held' for a client whose run (or project) is paused (runs.pause), else ''."""
    p = r.get('paused')
    if not p: return ''
    return (f" · paused since {time.strftime('%H:%M', time.localtime(p.get('at') or 0))}" + (' (the whole project)' if p.get('scope') == 'project' else '')
            + (f", {r['held']} request{'s' if r['held'] != 1 else ''} held" if r.get('held') else ''))


def kind_words(r):
    return r.get('kind') or 'other'


def running(s=None):
    """What is running for another program's page: coding sessions (kind claude, opencode, codex, kimi, antigravity or
    shell) and every program using a local model, with a batch's agents under it."""
    s = s or snapshot()
    rows, cs = [], s.get('sessions', s.get('claude', []))
    for c in cs:
        if not c['working']: continue
        extra = (f" · {c['subagents']} subagent{'s' if c['subagents'] != 1 else ''}" if c['subagents'] else '') + \
                ''.join(f" · workflow {w['finished']} of {w['agents']} done" for w in c['workflows'] if w['live'] and w['running'])
        source = c.get('source') or 'Claude Code'
        rows.append(dict(kind=sessions.SOURCES.get(source, 'session'), what=f"{c['project']} · {(c['title'] or names.generic_session(source))[:40]}{extra}", since=c['last'], pct=None, left=None))
    for source, group in sessions.by_source(cs).items():
        if any(c['working'] for c in group): continue
        rows.append(dict(kind=sessions.SOURCES.get(source, 'session'), what=f"{source}: idle ({len(group)} session{'s' if len(group) != 1 else ''})",
                         since=time.time(), pct=None, left=None, idle=True))
    for r in s['users']:
        b = r.get('batch') or {}
        by = sessions.SOURCES.get(sessions.source_of(r.get('session'), r.get('host_session'), r.get('harness')))
        state = client_state(r)
        what = f"{r['project']}: {kind_words(r)} on {', '.join(short(m) for m in r['models'][:2]) or 'a model'} · {state}" + pause_note(r) + (f" · {r['step']}" if r.get('step') else '')
        rows.append(dict(kind=r.get('kind') if r.get('kind') in ('batch', 'chat') else 'local', what=what, since=r['since'],
                         pct=b.get('pct'), left=b.get('left'), by=by))
        for j in b.get('now', []):
            rows.append(dict(kind='agent', what=j['job'] + (f" · {j['step']}" if j.get('step') else ''), since=j['since'], pct=j['pct'], left=j['left'],
                             by=by))
    for title, xs in (s.get('extra') or {}).items(): rows += xs
    return rows


# ---------------------------------------------------------------- draw
ANSI = re.compile(r'\033\[[0-9;]*m')


def fit(line, w):
    """Cut a colored line to w visible characters."""
    out, seen, i = [], 0, 0
    while i < len(line) and seen < w:
        m = ANSI.match(line, i)
        if m: out.append(m.group(0)); i = m.end(); continue
        out.append(line[i]); seen += 1; i += 1
    return ''.join(out) + ('\033[0m' if COLOR else '')


def _left(sec):
    sec = int(sec)
    if sec < 90: return f'{sec}s left'
    if sec < 5400: return f'{round(sec / 60)}m left'
    if sec < 172800: return f'{sec // 3600}h{round(sec % 3600 / 60):02d}m left'
    return f'{sec // 86400}d{round(sec % 86400 / 3600)}h left'


def prog(pct, left, since):
    if pct is None: return k(f'{ago(since)} so far', 'd')
    fill = pct // 17
    return k('█' * fill, 'c') + k('░' * (6 - fill), 'd') + f' {pct:>2}%' + (f' ~{_left(left)}' if left else ' estimating' if pct < 100 else ' finishing')


def show(s, w=80, h=24):
    rule = lambda title: k('──[ ', 'b') + k(title, 'B', 'c') + k(' ]' + '─' * max(0, w - len(title) - 6), 'b')
    sections = []
    # LM Studio and the door
    lm, dr = s['lmstudio'], s['door']
    srv = k('up', 'g', 'B') if lm['server'] == 'on' else k('down', 'r', 'B')
    hub = (k('listening', 'g', 'B') if dr['up'] else k('down', 'r', 'B')) + f" on :{dr['port']}" + \
          (k(' · stale code: localmodels install', 'y') if dr['up'] and dr['stale'] else '')
    L = [f"  LM Studio server {srv} · gateway {hub}"]
    if s.get('maintenance'): L.append('  ' + k('⚠ ' + s['maintenance']['words'][:w - 6], 'r' if s['maintenance']['phase'] == 'on' else 'y', 'B'))
    word = lambda m: (k('generating', 'y', 'B') if m.get('busy') or _chat_active(m)
                      else k('queued', 'y') if m.get('state') == 'IDLE' and llmshare.model_busy(m)
                      else k('idle', 'g') if m.get('state') == 'IDLE' else k(str(m.get('state') or '').lower(), 'y'))
    for f in lm['families']:
        if len(f['copies']) == 1:
            m = f['copies'][0]
            L.append(f"  {k(m['id'], 'B')}: {word(m)} · {m['busy']}/{m['parallel']} slots active · {m.get('size') or '?'}")
            continue
        L.append(f"  {k(f['id'], 'B')} · {len(f['copies'])} replicas · {f['busy']}/{f['at_once']} slots active · {f['size']:.1f} GB")
        L.append('    ' + '   '.join(f"replica {i} {word(m)} · {m['busy']}/{m['parallel']} active" for i, m in enumerate(f['copies'], 1)))
    for p in s.get('peers') or []:                 # each peer: its instances are replicas of a family, after the local ones
        if p.get('state') != 'up': L.append('  ' + k((p.get('words') or p['name'])[:w - 4], 'r' if p.get('state') in ('down', 'refused') else 'y')); continue
        for fid, f in (p.get('families') or {}).items():
            if not f.get('match'): L.append('  ' + k(f"peer {p['name']}: {fid} excluded ({f.get('why')})"[:w - 4], 'y')); continue
            L.append(f"  {k(fid, 'B')} @ peer {k(p['name'], 'B')} · {f.get('busy')}/{f.get('slots')} slots busy · {f.get('here')} from this gateway"
                     + (f" · {p['rtt_ms']:.0f} ms RTT" if p.get('rtt_ms') is not None else ''))
    if not lm['models']: L.append('  ' + k('no model loaded', 'd'))
    cr = s.get('crashes') or {}
    for d in cr.get('down') or []: L.append('  ' + k('! ' + d['words'], 'r' if d['state'] == 'left down' else 'y', 'B'))
    if cr.get('recycling'): L.append('  ' + k(cr['recycling'][:w - 4], 'y'))
    if cr.get('brief'): L.append('  ' + k('last crash: ' + cr['brief'], 'd'))
    sections.append(['LM Studio', L, 2 + len(cr.get('down') or []) + (1 if s.get('maintenance') else 0)])
    # who is using the models
    L = []
    for r in s['users']:
        b = r.get('batch') or {}
        state = client_state(r)
        lines = []                                  # the batch and the job, each a bar with its time left and finish
        for word, p in (('batch', b if b.get('total') else None), ('job', r.get('job'))):
            if not p or not p.get('total'): continue
            fin = k(f" → {time.strftime('%H:%M', time.localtime(p['finish']))}", 'c') if p.get('finish') else ''
            lines.append(f"    {k(word.ljust(5), 'B')} {prog(p.get('pct'), p.get('left'), r['since'])} {p['done']}/{p['total']}{fin} {k((p.get('name') or '')[:24], 'd')}")
        source = sessions.source_of(r.get('session'), r.get('host_session'), r.get('harness'))
        who = k(f'← {source}', 'm', 'B') + (f" · {r['title']}" if r.get('title') else '') if source else \
            k(f"← {r['app']}", 'd') if r.get('app') else ''
        flag = k(' ⚠ direct to LM Studio', 'r') if r['direct'] and r.get('via') != 'hub' else ''
        step = k(f" · {r['step'][:30]}", 'd') if r.get('step') and not lines else ''
        L.append(f"  {k(r['project'][:14].ljust(14), 'B')} {kind_words(r):<9} {state}{k(pause_note(r), 'y')}{step}{flag} {k(ago(r['since']), 'd')} {who}")
        L += lines
        for j in b.get('now', [])[:3]:
            L.append(f"    {k('agent', 'y')} {(j['job'] + (' · ' + j['step'] if j.get('step') else ''))[:44]:<44} {prog(j['pct'], j['left'], j['since'])}")
    if not L: L.append('  ' + k('no active clients', 'd'))
    L += ['  ' + k(x, 'y' if x.startswith('heavy') else 'd') for x in heavy_lines(s.get('heavy'))]   # CPU-heavy jobs: why builds and the models may be slow
    L += ['  ' + k(x, 'd') for x in s.get('switch_requests') or []]
    sections.append(['clients', L, 1])
    # Coding sessions, every project
    cs = s.get('sessions', s.get('claude', []))
    work = [c for c in cs if c['working']]
    uses = {r.get('session') for r in s['users'] if r.get('session')}
    L = [f"  {k(str(len(work)) + ' working', 'm', 'B') if work else k('none working', 'd')}"
         f" in {len({c['project'] for c in work})} project{'s' if len({c['project'] for c in work}) != 1 else ''}"
         f" · {len(cs) - len(work)} idle · active only"]
    for c in cs[:8]:
        st = k('working'.ljust(9), 'm', 'B') if c['working'] else k(f"idle {ago(c['last'])}".ljust(9), 'd')
        bits = (f" · {c['subagents']} subagent{'s' if c['subagents'] != 1 else ''}" if c['subagents'] else '') + \
               ''.join(f" · workflow {x['finished']}/{x['agents']}" for x in c['workflows'] if x['live'] and x['running']) + \
                (k(' · uses a local model', 'y') if c.get('uses', c['id'] in uses) else '')
        held = ''.join(k(' · in ' + claims.place(x), 'd') for x in (c.get('claims') or [])[:1])
        L.append(f"  {k(c['project'][:14].ljust(14), 'B')} {c.get('source', 'Claude Code'):<11} {st} {(c['title'] or '')[:36]}{bits}{held}")
    sections.append(['Coding sessions', L, 1])
    # another program's own rows
    for title, xs in (s.get('extra') or {}).items():
        if not xs: continue
        L = [f"  {k(x.get('kind', '').ljust(6), 'c', 'B')} {x['what'][:40]:<40} {prog(x.get('pct'), x.get('left'), x.get('since') or time.time())}"
             + (k(f" ← {x['by']}", 'm' if x.get('by') in sessions.SOURCES.values() else 'd') if x.get('by') else '') for x in xs]
        sections.append([title, L, 1])
    # the last hour, through the hub
    lh = s['last_hour']
    if lh:
        parts = [f"{k(p, 'B')} {v['requests']} req · {v['tokens'] / 1000:.0f}k tok" + (f" · waited {v['waited'] / 60:.1f}m" if v['waited'] > 30 else '')
                 for p, v in sorted(lh.items(), key=lambda x: -x[1]['requests'])]
        sections.append(['last hour, via the gateway', ['  ' + ' │ '.join(parts)], 1])
    # the Mac
    L = []
    for t in s['top'][:3]:
        hot = 'r' if t['cpu'] > 200 else 'y' if t['cpu'] > 50 else 'g'
        L.append(f"  {k(format(t['cpu'], '6.0f') + '%', hot)} cpu  {t['mem']:6.1f} GB  {t['name']}")
    sections.append(['the mac', L, 1])
    # fit h lines: trim the longest sections first, never below their least
    room = h - 2 - len(sections)
    while sum(len(x[1]) for x in sections) > room:
        big = max(sections, key=lambda x: len(x[1]) - x[2])
        if len(big[1]) <= big[2]: break
        big[1] = big[1][:-1]
    body = [k(' local models ', 'R', 'B', 'c') + k(f"  what's running · {s['time']}", 'B')]
    for title, lines, _ in sections: body += [rule(title)] + lines
    body = [fit(l, w) for l in body][:h - 1]
    body += [''] * (h - 1 - len(body))
    m, pl = s['mac'], s.get('pool') or dict(used=s['mac']['used'], total=s['mac']['total'], hosts=[s['mac']])
    share = max(h['used'] / max(1, h['total']) for h in pl['hosts'])           # the fullest host, not the pool's average
    memc = 'r' if share > 0.85 else 'y' if share > 0.65 else 'g'
    busy = sum(r['answering'] + r['direct'] for r in s['users'])
    status = (f" {s['time']} │ mem {pl['used']:.0f}/{pl['total']:.0f}G" + (f" ({len(pl['hosts'])} hosts)" if len(pl['hosts']) > 1 else '')
              + f" │ load {m['load'][0] if m['load'] else '?'} │ {m['free']:.0f}G free │ gateway {'up' if dr['up'] else 'down'} │ {busy} active ")
    return '\n'.join(body + [k(status[:w].ljust(w), 'R', memc)])


def main(argv=(), watch=()):
    a = list(argv)
    if '--json' in a: print(json.dumps(snapshot(), indent=1, default=str)); return 0
    size = shutil.get_terminal_size((80, 24))
    w, h = max(60, size.columns), max(16, size.lines)
    if '--once' not in a and sys.stdout.isatty():
        files = [os.path.abspath(f) for f in watch] + glob.glob(os.path.join(HOME, 'localmodels', '*.py'))
        born = {f: os.path.getmtime(f) for f in files if os.path.exists(f)}
        try:
            while True:
                if any(os.path.exists(f) and os.path.getmtime(f) != t for f, t in born.items()):
                    os.execv(sys.executable, [sys.executable] + sys.argv)   # its code changed: start again with the new code
                size = shutil.get_terminal_size((80, 24)); w, h = max(60, size.columns), max(16, size.lines)
                frame = show(snapshot(), w, h)
                sys.stdout.write('\033[H\033[2J' + frame); sys.stdout.flush(); time.sleep(1)
        except KeyboardInterrupt: return 0
    print(show(snapshot(), w, h))
    return 0
