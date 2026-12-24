"""runs - a whole run's progress and time left, for the dash, read from the hub's own request records.

A program says what its run is with three optional headers on each request (any language, no library needed):
  X-Run: <name>        the run: the same on every request of it
  X-Run-Total: <n>     units of work in the whole run (it may rise as the program learns more)
  X-Run-Done: <n>      units finished so far, as the program counts them
The program counts, because only it knows what a unit is: an item may take several requests, a retry, an agent's
back-and-forth. A request without them whose X-Step reads "<phase> N of M" still shows that phase's progress, counting
the items whose request was answered.

A run in phases (run -> phase -> item) says which phase each request is for, and may declare its plan once:
  X-Phase: <name>      the phase this request is for (with X-Run)
  X-Phase-Total: <n>   items in this phase;  X-Phase-Done: <n>  items of it finished so far
  POST /hub/runs       {"run": name, "phases": [{"name", "items", "approx"}...]}: the phases to come, in order, with
                       their sizes; sent again, it updates phases by name and appends new ones; {"end": true} closes it.
The estimate is in tokens, converted to time by the throughput the run is getting: a phase's time left is its items
left x its tokens per item / the run's tokens per second over the last 15 minutes. Tokens per item comes from the phase
itself once it has finished a few items ("measured"), else from the same phase in an earlier run on this Mac ("an
earlier run"), else from this run's other phases ("this run's other phases"). The throughput is measured, so the
estimate follows the load: another project taking half the slots doubles it, a peer joining shortens it.

Time left is measured, never assumed: the pace over the last 15 minutes or the last 20 units, whichever reaches further
back, so it follows a run that speeds up or slows down. Before this run has finished 3 units, the pace of the last run of
the same name on this Mac; with neither, it says it is estimating. Each Mac's estimate is its own.
"""
import glob, hashlib, json, os, re, time, urllib.parse, uuid

from . import llmshare

GAP = 20 * 60        # a pause this long between a run's requests starts a new run of the same name
ACTIVE = 15 * 60     # a run with no request for this long is no longer shown as running
WINDOW, UNITS, FEW = 15 * 60, 20, 3
STEP = re.compile(r'^(.*\S)\s+(\d+)\s+of\s+(\d+)\s*$')
PLANS = os.path.join(llmshare.SHARED, 'runs')   # one plan per project and run (POST /hub/runs)
KEEP = 2 * 86400     # a plan not updated for this long is no longer read; its run's requests renew it before then (from_headers)
RENEW = 3600         # a plan not updated for this long is renewed by its run's next request
MAX_PHASES = 100


def parse_step(step):
    """'extract files 8 of 360' -> ('extract files', 8, 360); None when the step does not say where it is."""
    m = STEP.match(str(step or ''))
    if not m or int(m.group(3)) <= 0: return None
    return m.group(1), int(m.group(2)), int(m.group(3))


def _count(v):
    try: n = int(str(v).strip())
    except (TypeError, ValueError): return None
    return n if 0 <= n <= 10**9 else None


_BATCH_NAMES = ('X-Project', 'X-Run', 'X-Phase')


def encode_batch_names(headers):
    """Keep each name in the legacy Latin-1 wire format unless it needs UTF-8."""
    encoded = []
    for field in _BATCH_NAMES:
        try: headers.get(field, '').encode('latin1')
        except UnicodeEncodeError:
            encoded.append(field)
            headers[field] = urllib.parse.quote(headers[field], safe='')
    if encoded: headers['X-Batch-UTF8'] = ','.join(encoded)


def decode_batch_names(headers):
    """Only marked fields use percent encoding. HTTPMessage appends on assignment."""
    if 'X-Batch-UTF8' not in headers: return
    fields = headers['X-Batch-UTF8'].split(',')
    del headers['X-Batch-UTF8']
    if len(fields) != len(set(fields)): raise ValueError('duplicate batch name')
    for field in fields:
        if field not in _BATCH_NAMES or field not in headers: raise ValueError('unknown batch name')
        value = urllib.parse.unquote(headers[field], errors='strict')
        if re.search(r'[\x00-\x1f\x7f]', value): raise ValueError('invalid batch name')
        del headers[field]
        headers[field] = value


def from_headers(h, project=None):
    """The run a request says it belongs to: {run, run_total, run_done}, holding only what the headers say well."""
    name = llmshare.clean(h.get('X-Run'), 80)
    plan = None
    if project:
        if h.get('X-Run-ID') is not None:
            plan = active(h.get('X-Run-ID'), project, name)
            name = plan['run']
        elif name:
            plan = current(project, name)
            if not plan or plan.get('ended'):
                plan = declare(project, name)
        if plan and RENEW < time.time() - (plan.get('updated') or 0) <= KEEP:      # one already dropped stays dropped: its phases and
            plan = declare(project, name, run_id=plan['run_id'])                     # their counts are an earlier run's
    if not name: return {}
    out = dict(run=name)
    if plan and not plan.get('ended'): out['run_id'] = plan['run_id']
    for k, field in (('X-Run-Total', 'run_total'), ('X-Run-Done', 'run_done')):
        n = _count(h.get(k))
        if n is not None: out[field] = n
    phase = llmshare.clean(h.get('X-Phase'), 60)
    if phase:
        out['phase'] = phase
        for k, field in (('X-Phase-Total', 'phase_total'), ('X-Phase-Done', 'phase_done')):
            n = _count(h.get(k))
            if n is not None: out[field] = n
    return out


# ---------------------------------------------------------------- run plans
def _identity(project, run):
    return hashlib.sha256(f'{project}\0{run or ""}'.encode()).hexdigest()


def _read_plan(path):
    try:
        with open(path) as f: plan = json.load(f)
    except (OSError, ValueError): return None
    return plan if isinstance(plan, dict) and isinstance(plan.get('phases'), list) else None


def _paths(project, run):
    return (os.path.join(PLANS, f'{llmshare._safe(project)}--{llmshare._safe(run)}.json'),
            os.path.join(PLANS, _identity(project, run) + '.json'))


def _locate(project, run):
    legacy, unique = _paths(project, run)
    path = unique if os.path.isfile(unique) else legacy
    plan = _read_plan(path)
    if plan and (plan.get('project'), plan.get('run')) != (project, run):
        return unique, None
    return path, plan


def _identify(path, plan):
    run_id = plan['run_id'] = uuid.uuid4().hex
    folder = os.path.join(PLANS, 'ids')
    os.makedirs(folder, exist_ok=True)
    llmshare._write(os.path.join(folder, run_id), os.path.basename(path))


def _publish_generation(path, plan, inherit_pause):
    with llmshare.flocked(PAUSES + '.lock'):
        recs = pauses()
        own = [r for r in recs if (r['project'], r.get('run')) == (plan['project'], plan['run'])]
        if own:
            kept = [r for r in recs if r not in own]
            if inherit_pause:
                kept.extend(dict(r, run_id=plan['run_id']) for r in own if not r.get('run_id'))
            _pauses_write(kept)
        llmshare._write(path, plan)


def current(project, run):
    path, plan = _locate(project, run)
    if plan and not plan.get('run_id'):
        with llmshare.flocked(_paths(project, run)[0] + '.lock'):
            path, plan = _locate(project, run)
            if plan and not plan.get('run_id'):
                _identify(path, plan)
                _publish_generation(path, plan, not plan.get('ended'))
    return plan


def resolve(run_id, project=None, run=None, namespace=None):
    if not isinstance(run_id, str) or not re.fullmatch('[0-9a-f]{32}', run_id):
        raise ValueError('invalid run_id')
    try:
        with open(os.path.join(PLANS, 'ids', run_id)) as f: filename = json.load(f)
        plan = _read_plan(os.path.join(PLANS, os.path.basename(filename)))
    except (OSError, ValueError, TypeError): plan = None
    if (not plan or plan.get('run_id') != run_id or (project and plan['project'] != project)
            or (run and plan['run'] != run) or (namespace and plan.get('namespace') not in (None, namespace))):
        raise ValueError('unknown or superseded run_id in this project')
    return plan


class InactiveRun(ValueError):
    """The generation is unknown, ended, or no longer matches the request."""


def active(run_id, project, run):
    try: plan = resolve(run_id, project, run)
    except ValueError as e: raise InactiveRun(str(e)) from e
    if plan.get('ended'): raise InactiveRun('run has ended')
    return plan


class LegacyGenerationEnded(ValueError):
    """A legacy batch is older than the current execution of its label."""


class NamespaceConflict(ValueError):
    """Another project folder owns the active run with this name."""


def declare(project, run, phases=None, end=False, now=None, run_id=None, namespace=None, legacy_started=None):
    """Serialize each run's read/modify/write transaction across gateway workers and CLI processes."""
    project, run = llmshare.clean(project, 80), llmshare.clean(run, 80)
    if run_id is not None:
        run = resolve(run_id, project, run)['run']
    legacy, _ = _paths(project, run)
    with llmshare.flocked(legacy + '.lock'):
        path, old = _locate(project, run)
        if legacy_started and old and (old.get('ended') or old.get('since', 0) > legacy_started):
            raise LegacyGenerationEnded('legacy job belongs to an ended run')
        if namespace and old and not old.get('ended') and old.get('namespace') not in (None, namespace):
            raise NamespaceConflict('run belongs to another project folder')
        if run_id is not None and (not old or old.get('run_id') != run_id or (old.get('ended') and not end)):
            raise ValueError('run has ended or been superseded')
        return _declare(project, run, phases, end, now, path, old, namespace)


def _declare(project, run, phases, end, now, path, old, namespace):
    """Write or update a run's plan: phases matched by name (items, approx, done updated; an items of None forgets the
    size), new ones appended in the order given. end closes the run. A run declared again after it ended starts afresh.
    -> the plan. ValueError, with the reason, for a body the hub cannot take."""
    now = now or time.time()
    if not run: raise ValueError('a plan needs "run": the name the requests send as X-Run')
    if not project: raise ValueError('a plan needs a project (X-Project, or "project" in the body)')
    if phases is not None and not isinstance(phases, list): raise ValueError('"phases" must be a list of {"name", "items", "approx"}')
    previous_id = old.get('run_id') if old else None
    previous = bool(old and old.get('ended') and not end)
    if previous: old = None
    plan = old or dict(v=1, project=project, run=run, since=now, phases=[])
    if namespace: plan['namespace'] = namespace
    have = {p.get('name'): p for p in plan['phases'] if isinstance(p, dict)}
    for p in phases or []:
        if not isinstance(p, dict): raise ValueError('each phase must be an object: {"name", "items", "approx"}')
        name = llmshare.clean(p.get('name'), 60)
        if not name: raise ValueError('each phase needs a "name": the X-Phase its requests send')
        cur = have.get(name)
        if cur is None: cur = have[name] = dict(name=name); plan['phases'].append(cur)
        for k in ('items', 'done'):
            if k not in p: continue
            if p[k] is None: cur.pop(k, None); continue
            n = _count(p[k])
            if n is None: raise ValueError(f'phase {name}: "{k}" must be a whole number, not {p[k]!r}')
            cur[k] = n
        if 'approx' in p: cur['approx'] = bool(p['approx'])
    if len(plan['phases']) > MAX_PHASES: raise ValueError(f'at most {MAX_PHASES} phases')
    plan.update(updated=now, ended=now if end else None)
    identifying = not plan.get('run_id')
    if identifying: _identify(path, plan)
    if identifying or end:
        _publish_generation(path, plan, not end and not previous)
    else: llmshare._write(path, plan)
    if previous and previous_id and re.fullmatch('[0-9a-f]{32}', previous_id):
        try: os.unlink(os.path.join(PLANS, 'ids', previous_id))
        except FileNotFoundError: pass
    return plan


# ---------------------------------------------------------------- pauses: a run, or a whole project, held at the gateway
PAUSES = None            # paused.json in the shared state: [{project, run (None: the whole project), at, why}]
PAUSE_LOOK = 1.0         # seconds between a held request's looks at the record
PAUSE_RETRY = 30         # Retry-After on the 503 a held request gets when its program's own budget (X-Timeout) runs out
PAUSED = 'run paused'    # the words that 503 starts with: the hub's own client (agent.py) keeps waiting on them
SESSION_PAUSES = None    # paused-sessions.json: [{session, harness, at, why, projects, projects_more}]: one coding session's requests. Kept apart from
                         # paused.json, which a worker from before session pauses also reads and rewrites
PROJECTS_KEPT = 100      # the projects a session pause lists of those its session was seen in
OPPORTUNISTIC = None     # opportunistic.json: [{project, run, at}]: the projects and runs whose requests wait for spare capacity
DEFERRED = 'deferred as opportunistic work'   # the note on a held request's row when its program's budget ran out first
CAPACITY_LOOK = 1.0      # seconds one reading of this Mac's spare capacity serves every held request
_pause_cache = {'mtime': None, 'recs': []}
_session_cache = {'mtime': None, 'recs': []}
_opportunistic_cache = {'mtime': None, 'recs': []}
_capacity = {'at': None, 'profile': None, 'why': ''}


@llmshare.on_state
def _pause_path(root):
    global PAUSES, PLANS, SESSION_PAUSES, OPPORTUNISTIC
    PLANS = os.path.join(root, 'runs')
    OPPORTUNISTIC = os.path.join(root, 'opportunistic.json'); _opportunistic_cache.update(mtime=None, recs=[]); _capacity.update(at=None, profile=None, why='')
    PAUSES = os.path.join(root, 'paused.json'); _pause_cache.update(mtime=None, recs=[])
    SESSION_PAUSES = os.path.join(root, 'paused-sessions.json'); _session_cache.update(mtime=None, recs=[])


def pauses():
    """Every pause in force, oldest first: [{project, run, at, why}]; run None pauses the whole project."""
    try: m = os.stat(PAUSES).st_mtime_ns
    except OSError: return []
    if m != _pause_cache['mtime']:
        try:
            with open(PAUSES) as f: d = json.load(f)
        except (OSError, ValueError): d = None
        recs = d.get('paused') if isinstance(d, dict) and isinstance(d.get('paused'), list) else []
        _pause_cache.update(mtime=m, recs=[r for r in recs if isinstance(r, dict) and r.get('project')])
    return list(_pause_cache['recs'])


def paused_for(project, run=None, run_id=None, sessions=()):
    """The pause that holds a request of this project and run (its run's own, else its project's), else the pause of the
    coding session it came from (sessions: its session IDs, the harness's and the desktop app's), or None."""
    project_pause = None
    for r in pauses():
        if r['project'] != project or (r.get('run') and r['run'] != run): continue
        if not r.get('run'):
            project_pause = r
            continue
        if r.get('run_id') and not run_id: run_id = (current(project, run) or {}).get('run_id')
        if not r.get('run_id') or r['run_id'] == run_id: return r
    return project_pause or (session_paused(*sessions) if sessions else None)


def opportunistic():
    """Every classification, oldest first: [{project, run, at}]; run None classifies every request of the project."""
    try: m = os.stat(OPPORTUNISTIC).st_mtime_ns
    except OSError: return []
    if m != _opportunistic_cache['mtime']:
        try: recs = _classified()
        except ValueError: return list(_opportunistic_cache['recs'])    # the last good reading stands; the next call reads again
        _opportunistic_cache.update(mtime=m, recs=recs)
    return list(_opportunistic_cache['recs'])


def _classified():
    """The record as it is on disk, [] when there is none. ValueError when it is there and cannot be read, so that no
    caller rewrites it from an empty reading."""
    try:
        with open(OPPORTUNISTIC) as f: d = json.load(f)
    except FileNotFoundError: return []
    except (OSError, ValueError) as e: raise ValueError(f'{OPPORTUNISTIC} cannot be read ({e}); repair or remove it') from e
    recs = d.get('opportunistic') if isinstance(d, dict) and isinstance(d.get('opportunistic'), list) else []
    return [r for r in recs if isinstance(r, dict) and r.get('project') and isinstance(r['project'], str)]


def opportunistic_for(project, run=None):
    """The classification that covers a request of this project and run (its run's own, else its project's), or None."""
    whole = None
    for r in opportunistic():
        if r['project'] != project: continue
        if not r.get('run'): whole = r
        elif r['run'] == run: return r
    return whole


def _opportunistic_write(recs):
    os.makedirs(os.path.dirname(OPPORTUNISTIC), exist_ok=True)
    llmshare._write(OPPORTUNISTIC, dict(v=1, opportunistic=recs)); _opportunistic_cache.update(mtime=None, recs=list(recs))


def classify(project, run=None, now=None):
    """Classify a project's requests (run: one run's) as opportunistic: those no person waits on run only while this Mac
    has spare capacity for such work (hardware.background), and wait at the gateway otherwise, out of the queue, as a
    paused run's do. -> (the record, whether it is new). ValueError for a classification that names no project, or
    when the record on disk cannot be read."""
    project, run = llmshare.clean(project, 80), llmshare.clean(run, 80) or None
    if not project: raise ValueError('a classification needs a project')
    with llmshare.flocked(OPPORTUNISTIC + '.lock'):
        recs = _classified()
        have = next((r for r in recs if r['project'] == project and (r.get('run') or None) == run), None)
        if have: return have, False
        rec = dict(project=project, run=run, at=now or time.time())
        _opportunistic_write(recs + [rec])
        return rec, True


def unclassify(project, run=None):
    """Make a run's requests (run None: the project's own classification) ordinary again. -> the records removed.
    ValueError when the record on disk cannot be read."""
    project, run = llmshare.clean(project, 80), llmshare.clean(run, 80) or None
    with llmshare.flocked(OPPORTUNISTIC + '.lock'):
        recs = _classified()
        gone = [r for r in recs if r['project'] == project and (r.get('run') or None) == run]
        if gone: _opportunistic_write([r for r in recs if r not in gone])
        return gone


def capacity(fresh=False):
    """'' while opportunistic work can run on this Mac (hardware.background), else the reason it waits. One reading serves
    every held request for CAPACITY_LOOK seconds, or until the operating profile changes. A reading that fails holds nothing."""
    now, seen = time.monotonic(), dict(_capacity)
    try:
        from . import hardware
        if not (fresh or hardware.profile() != seen['profile'] or seen['at'] is None or now - seen['at'] >= CAPACITY_LOOK): return seen['why']
        v = hardware.view()
        why, name = ('' if v['background'] else v['reason']), v.get('profile')     # kept under the profile the reading was made with
    except Exception as e:
        from . import errors
        errors.record('runs: capacity for opportunistic work', e)
        why, name = '', None
    _capacity.update(at=now, profile=name, why=why)
    return why


def deferred_for(project, run=None, kind=None):
    """The classification that holds a request now, with the reason as `deferred`: its project or run is opportunistic, no
    person waits on its kind, and this Mac has no spare capacity for such work. Else None."""
    if kind in llmshare.PEOPLE: return None
    rec = opportunistic_for(project, run)
    why = capacity() if rec else ''
    return dict(rec, deferred=why) if why else None


def held_for(project, run=None, run_id=None, sessions=(), kind=None):
    """What holds a request at the gateway: its pause (paused_for), else its deferral (deferred_for)."""
    return paused_for(project, run, run_id, sessions) or deferred_for(project, run, kind)


def defer_words(rec):
    """'local-models · survey is classified as opportunistic and deferred: Economy defers opportunistic work.'"""
    return (f"{rec['project']}{' · ' + rec['run'] if rec.get('run') else ''} is classified as opportunistic and deferred: "
            f"{rec.get('deferred') or 'no spare capacity'}")


def session_pauses():
    """Every session pause in force, oldest first: [{session, harness, at, why, projects, projects_more}]."""
    try: m = os.stat(SESSION_PAUSES).st_mtime_ns
    except OSError: return []
    if m != _session_cache['mtime']: _session_cache.update(mtime=m, recs=_session_read())
    return list(_session_cache['recs'])


def _session_read():
    """The session pauses as the file holds them now. A writer changes these under the lock, never the cached records
    other threads read without it."""
    try:
        with open(SESSION_PAUSES) as f: d = json.load(f)
    except (OSError, ValueError, RecursionError): d = None
    recs = d.get('paused') if isinstance(d, dict) and isinstance(d.get('paused'), list) else []
    return [_session_rec(r) for r in recs if isinstance(r, dict) and isinstance(r.get('session'), str) and r['session']]


def _session_rec(r):
    """A session pause as read back (another version of the hub may have written it), its optional fields checked: an odd
    harness is dropped, an odd reason or time cleared, and an odd project list replaced by the mark that keeps the reason
    hidden (projects_more)."""
    out = {k: v for k, v in r.items() if k not in ('project', 'run', 'run_id')}     # a session pause names none
    if not isinstance(out.get('harness'), str) or not out['harness']: out.pop('harness', None)
    if not isinstance(out.get('why'), str): out['why'] = ''
    at = out.get('at')
    if not (isinstance(at, (int, float)) and not isinstance(at, bool) and 0 <= at < 2 ** 34): out['at'] = 0.0
    if not _projects_ok(out.get('projects')): out.pop('projects', None); out['projects_more'] = True
    return out


def _projects_ok(ps):
    return ps is None or isinstance(ps, list) and all(isinstance(p, str) for p in ps)


def session_paused(*ids):
    """The pause of the first of these session IDs that is paused, or None."""
    ids = [i for i in ids if i]
    if not ids: return None
    return next((r for r in session_pauses() if r['session'] in ids), None)


def _session_write(recs):
    os.makedirs(os.path.dirname(SESSION_PAUSES), exist_ok=True)
    llmshare._write(SESSION_PAUSES, dict(v=1, paused=recs)); _session_cache['mtime'] = None


def pause_session(session, harness=None, why='', projects=(), now=None):
    """Pause one coding session's requests: those answering finish, the rest wait at the gateway, out of the queue, until
    resume_session(). A durable batch it submitted keeps its own control (its run_id). PROJECTS, those the session was seen
    in, are kept (and added to on a pause of a session already paused) so a screen can hide the reason beside a private
    one. -> (the record, whether it is new)."""
    session = llmshare.clean(session, 200)
    if not session: raise ValueError('a session pause needs a session ID')
    harness = llmshare.clean(harness, 40) or None
    with llmshare.flocked(PAUSES + '.lock'):                  # the lock a request's grant takes: a pause before it wins
        recs = _session_read()
        have = next((r for r in recs if r['session'] == session), None)
        if have:
            if _seen_in(have, projects): _session_write(recs)
            return have, False
        rec = dict(session=session, at=now or time.time(), why=llmshare.clean(why, 120) or '', **({'harness': harness} if harness else {}))
        _seen_in(rec, projects)
        _session_write(recs + [rec])
        return rec, True


def session_saw(ids, project):
    """A held request of a paused session, whatever pause holds it: add its project to those the session's pauses saw, so
    every screen hides the session's title and the reason beside a private one, after the request has gone too."""
    from . import sessions
    project = llmshare.clean(project, 200)
    ids = {j for i in ids if i for j in sessions.aliases(i)}           # a pause may name the session by another of its IDs
    new = lambda r: r['session'] in ids and not r.get('projects_more') and project not in (r.get('projects') or [])
    if not project or not any(new(r) for r in session_pauses()): return
    try:
        with llmshare.flocked(PAUSES + '.lock'):
            recs = _session_read()
            added = [_seen_in(r, (project,)) for r in recs if r['session'] in ids]
            if any(added): _session_write(recs)
    except OSError as e:
        from . import errors
        errors.record('session pause: projects', e)


def _seen_in(rec, projects):
    """Add PROJECTS to those a session pause's session was seen in. -> whether the record changed. Past PROJECTS_KEPT the
    rest are dropped and the record marked (projects_more), so a screen hides the reason rather than show it beside a
    private project the record no longer lists."""
    ok = _projects_ok(rec.get('projects'))
    old = list(rec.get('projects') or []) if ok else []
    every = sorted(set(old) | {q for q in (llmshare.clean(p, 200) for p in projects if isinstance(p, str)) if q})
    more = not ok or bool(rec.get('projects_more')) or len(every) > PROJECTS_KEPT
    if ok and every[:PROJECTS_KEPT] == old and more == bool(rec.get('projects_more')): return False
    for k in ('projects', 'projects_more'): rec.pop(k, None)
    if every: rec['projects'] = every[:PROJECTS_KEPT]
    if more: rec['projects_more'] = True
    return True


def resume_session(session):
    """Resume a coding session's requests. -> the records removed ([] when it was not paused)."""
    session = llmshare.clean(session, 200)
    with llmshare.flocked(PAUSES + '.lock'):
        recs = _session_read()
        gone = [r for r in recs if r['session'] == session]
        if gone: _session_write([r for r in recs if r not in gone])
        return gone


def lease_held(lease, leases, marks, fams):
    """Whether a pause holds everything a lease stands for on these families, so that they are not in use, and how many of
    its requests are still finishing here: -> (held, finishing). What it stands for: its program's requests now (marks:
    llmshare.inflight()) and those its hub leases (among leases) name in their last STALE seconds. A family with neither is
    held only by a pause of the whole project, since nothing ties the lease to a run there."""
    project, pid, front = lease.get('project'), client(lease), lease.get('from')
    mine = [m for m in marks if (m.get('project'), m.get('pid') or 0, m.get('from')) == (project, pid, front) and llmshare.family(m.get('model') or '') in fams]
    lately = [r for d in leases if d.get('via') == 'hub' and (d.get('project'), client(d), d.get('from')) == (project, pid, front)
              for r in d.get('lately') or [] if time.time() - r['at'] <= llmshare.STALE and llmshare.family(r['model']) in fams]
    tied = {llmshare.family(r['model']) for r in mine + lately} == set(fams)
    if not ((tied or paused_for(project))
            and all(paused_for(project, m.get('run'), m.get('run_id'), (m.get('session'), m.get('host_session'))) for m in mine)
            and all(paused_for(project, r['run'], r['run_id'], r['sessions']) for r in lately)): return False, 0
    here = sum(1 for m in mine if m.get('state') != 'paused' and not (m.get('state') == 'answering' and ' on ' in str(m.get('copy'))))
    return not here, here


def client(lease):
    """The program a lease is for: its pid, 0 for one the gateway could not name (its hub lease is under another pid)."""
    return lease.get('client', lease.get('pid')) or 0


def pause_key(project, run=None):
    """An opaque name for a run (or a whole project) a screen can send back without the names: screenshot mode hides them."""
    return _identity(project, run)[:16]


def _pauses_write(recs):
    os.makedirs(os.path.dirname(PAUSES), exist_ok=True)
    llmshare._write(PAUSES, dict(v=1, paused=recs)); _pause_cache['mtime'] = None


def pause(project, run=None, why='', now=None, run_id=None, legacy_key=False):
    """Pause a run (run None: every request of the project): its requests that are answering finish, the rest wait at the
    gateway, out of the queue, until resume(). -> (the record, whether it is new). ValueError for a pause that names nothing."""
    project, run = llmshare.clean(project, 80), llmshare.clean(run, 80) or None
    if run and run_id is None: current(project, run)
    with llmshare.flocked(PAUSES + '.lock'):
        plan = None
        if run_id is not None: plan = resolve(run_id, project, run)
        elif run: plan = _locate(project, run)[1]
        if legacy_key and plan: raise ValueError('refresh the run control to obtain its run_id')
        if plan:
            if plan.get('ended'): raise ValueError('run has ended')
            project, run, run_id = plan['project'], plan['run'], plan['run_id']
        if not project: raise ValueError('a pause needs a project or run_id')
        recs = pauses()
        have = next((r for r in recs if r['project'] == project and r.get('run') == run and r.get('run_id') in (None, run_id)), None)
        if have: return have, False
        rec = dict(project=project, run=run, at=now or time.time(), why=llmshare.clean(why, 120) or '')
        if run_id: rec['run_id'] = run_id
        _pauses_write(recs + [rec])
        return rec, True


def resume(project, run=None, run_id=None, legacy_key=False):
    """Resume a run, or (run None) the whole project and every run of it. -> the records removed ([] when none was paused)."""
    project, run = llmshare.clean(project, 80), llmshare.clean(run, 80) or None
    with llmshare.flocked(PAUSES + '.lock'):
        if legacy_key and run and _locate(project, run)[1]: raise ValueError('refresh the run control to obtain its run_id')
        if run_id is not None:
            plan = resolve(run_id, project, run)
            if plan.get('ended'): raise ValueError('run has ended')
            project, run = plan['project'], plan['run']
        recs = pauses()
        gone = [r for r in recs if r['project'] == project and (run is None or r.get('run') == run)
                and (not run_id or r.get('run_id') in (None, run_id))]
        if gone: _pauses_write([r for r in recs if r not in gone])
        return gone


def pause_words(rec):
    """'local-models · survey, since 21:10', or for a session 'Codex session 0199c3a1, since 21:10' (the names as recorded: a
    screen maps them through names.py)."""
    since = f", since {time.strftime('%H:%M', time.localtime(rec.get('at') or 0))}"
    if rec.get('session') and not rec.get('project'):
        return f"{llmshare.HARNESS_NAMES.get(rec.get('harness'), 'coding')} session {rec['session'][:8]}{since}"
    return f"{rec['project']}{' · ' + rec['run'] if rec.get('run') else ' (every request)'}{since}"


def resume_words(rec):
    """The command that resumes a pause."""
    if rec.get('session') and not rec.get('project'): return f"localmodels resume --session {rec['session']}"
    return 'localmodels resume' + (f" --run-id {rec['run_id']}" if rec.get('run_id') else f" {rec['project']}" + (f" {rec['run']}" if rec.get('run') else ''))


def plans(now=None):
    """The plans in use: updated within KEEP, and not ended more than ACTIVE ago. A file of the wrong shape is skipped."""
    now = now or time.time()
    out = []
    for f in sorted(glob.glob(os.path.join(PLANS, '*.json'))):
        try: p = json.load(open(f))
        except (OSError, ValueError): continue
        if not isinstance(p, dict) or not p.get('run') or not p.get('project') or not isinstance(p.get('phases'), list): continue
        if now - (p.get('updated') or 0) > KEEP or (p.get('ended') and now - p['ended'] > ACTIVE): continue
        if not p.get('run_id'):
            p = current(p['project'], p['run'])
            if not p: continue
        p['phases'] = [x for x in p['phases'] if isinstance(x, dict) and x.get('name')]
        out.append(p)
    return out


def _request_start(r):
    if r.get('since') is not None: return r['since']
    return (r.get('at') or 0) - (r.get('seconds') or 0)


def _events(rows, inflight=()):
    """{(project, name, kind): [event]} where an event is one request: start, end (None while in flight), and what it
    said. kind is 'run' (X-Run) or 'phase' (step words alone): a run and a phase of the same name are counted apart."""
    out = {}
    for r, live in [(r, False) for r in rows] + [(f, True) for f in inflight]:
        project = r.get('project') or '?'
        start = _request_start(r)
        ev = dict(start=start or 0, end=None if live else r.get('at') or 0, ok=not live and r.get('status') == 200, step=r.get('step'),
                  tokens=0 if live else (r.get('prompt_tokens') or 0) + (r.get('completion_tokens') or 0))
        if r.get('run'):
            out.setdefault((project, r['run'], 'run'), []).append(dict(ev, kind='run', done=r.get('run_done'), total=r.get('run_total')))
        else:
            p = parse_step(r.get('step'))
            if p: out.setdefault((project, p[0], 'phase'), []).append(dict(ev, kind='phase', n=p[1], total=p[2]))
    return out


def _episodes(evs):
    """A key's events split into runs: a pause of GAP between requests starts a new one, and so does a named run whose
    count drops below half of where it had got to (the same run started again; requests sent side by side arrive a
    few units out of order, never half)."""
    eps, last_end, best = [], None, 0
    for e in sorted(evs, key=lambda e: e['start']):
        again = e.get('done') is not None and best >= 4 and e['done'] < best / 2
        if not eps or again or (last_end is not None and e['start'] - last_end > GAP): eps.append([]); best = 0
        if e.get('done') is not None: best = max(best, e['done'])
        eps[-1].append(e)
        last_end = max(last_end or 0, e['end'] or e['start'])
    return eps


def _points(ep):
    """[(time, units done by then)] rising, and the units done at the start of this run."""
    if ep[0]['kind'] == 'run':
        pts, best = [], None
        for e in sorted((e for e in ep if e.get('done') is not None), key=lambda e: e['start']):
            best = e['done'] if best is None else max(best, e['done'])
            pts.append((e['start'], best))
        return pts, (pts[0][1] if pts else 0)
    seen, pts = set(), []
    for e in sorted((e for e in ep if e['ok']), key=lambda e: e['end']):
        if e['n'] not in seen: seen.add(e['n']); pts.append((e['end'], len(seen)))
    return pts, 0


def _base(pts, first, started, now):
    """Where "lately" begins: (time, units done then), the last WINDOW seconds or the last UNITS units, whichever reaches
    further back; the run's start when it is younger than both."""
    done = pts[-1][1]
    picks = [x[-1] for x in ([p for p in pts if p[0] <= now - WINDOW], [p for p in pts if p[1] <= done - UNITS]) if x]
    return min(picks) if picks else (started, first)


def _pace(pts, first, started, now):
    """Seconds per unit lately: over the last WINDOW seconds or the last UNITS units, whichever reaches further back."""
    if not pts: return None
    base = _base(pts, first, started, now)
    units, secs = pts[-1][1] - base[1], now - base[0]
    return secs / units if units > 0 and secs > 0 else None


def history(rows):
    """{key: seconds per unit} from the last run of each name in these records that finished at least FEW units."""
    out = {}
    for key, evs in _events(rows).items():
        for ep in _episodes(evs):
            pts, first = _points(ep)
            if not pts or pts[-1][1] - first < FEW: continue
            start, end = min(e['start'] for e in ep), max(e['end'] or e['start'] for e in ep)
            out[key] = (end - start) / (pts[-1][1] - first)
    return out


def _job(ep, now):
    """The job a named run is on now: the phase its latest step names ("check 10 of 50"), counted the way a phase from step
    words is (items answered), with its own pace, time left and finish. None when its steps do not say where they are."""
    steps = [(e, parse_step(e.get('step'))) for e in ep]
    steps = [(e, p) for e, p in steps if p]
    if not steps: return None
    name = max(steps, key=lambda x: x[0]['start'])[1][0]
    evs = [dict(e, kind='phase', n=p[1], total=p[2]) for e, p in steps if p[0] == name]
    total = max(evs, key=lambda e: e['start'])['total']
    pts, _ = _points(evs)
    done = pts[-1][1] if pts else 0
    started = min(e['start'] for e in evs)
    pace = _pace(pts, 0, started, now)
    left = 0 if done >= total else int((total - done) * pace) if pace else None
    return dict(name=name, done=done, total=max(total, done), pct=min(100, int(100 * done / total)), left=left,
                finish=now + left if left is not None else None, started=started)


# ---------------------------------------------------------------- runs in phases: an estimate in tokens
BASES = ('measured', 'this run earlier', 'an earlier run', "this run's other phases")   # most certain first


def _phase_events(rows, inflight=()):
    """{(project, run): {phase: [event]}} for the requests that name a phase, each event with its done and total."""
    out = {}
    for r, live in [(r, False) for r in rows] + [(f, True) for f in inflight]:
        if not r.get('run') or not r.get('phase'): continue
        start = _request_start(r)
        ev = dict(start=start or 0, end=None if live else r.get('at') or 0, kind='run', done=r.get('phase_done'), total=r.get('phase_total'),
                  tokens=0 if live else (r.get('prompt_tokens') or 0) + (r.get('completion_tokens') or 0))
        out.setdefault((r.get('project') or '?', r['run']), {}).setdefault(r['phase'], []).append(ev)
    return out


def _cost(ep, now, recent=True):
    """Tokens per item in an episode of one phase: the tokens of the requests that ended by its last count, over the items
    counted since the base (lately when recent, else the whole episode). None before FEW items."""
    pts, first = _points(ep)
    if not pts: return None
    started = min(e['start'] for e in ep)
    base = _base(pts, first, started, now) if recent else (started, first)
    items = pts[-1][1] - base[1]
    tokens = sum(e['tokens'] for e in ep if e['end'] and base[0] < e['end'] <= pts[-1][0] + 1)
    return tokens / items if items >= FEW and tokens > 0 else None


def costs(rows):
    """{(project, phase): tokens per item} and {(project, run, phase): ...} from the last episode of each that finished at
    least FEW items, for the estimate of a phase before it has measured itself."""
    out = {}
    for (project, run), phases in _phase_events(rows).items():
        for phase, evs in phases.items():
            for ep in _episodes(evs):
                c = _cost(ep, 0, recent=False)
                if not c: continue
                end = max(e['end'] or e['start'] for e in ep)
                for key in ((project, phase), (project, run, phase)):
                    if key not in out or out[key][1] <= end: out[key] = (c, end)
    return {k: v[0] for k, v in out.items()}


def _throughput(evs, now):
    """The run's tokens per second lately: what its requests that ended in the last WINDOW seconds were given, over that
    window (or since the run began, when it is younger). None with nothing ended lately."""
    if not evs: return None
    since = max(now - WINDOW, min(e['start'] for e in evs))
    tokens = sum(e['tokens'] for e in evs if e['end'] and e['end'] > now - WINDOW)
    return tokens / (now - since) if tokens > 0 and now - since >= 60 else None


def phased(project, run, plan, phases_evs, now, costs=None):
    """A run in phases: {name, project, kind 'run', scope 'whole run', done, total, pct, left, finish, basis, started,
    phases: [{name, state ('done', 'running', 'waiting'), done, total, approx, pct, left, finish, basis, started, ended,
    tokens_per_item}], job: the phase at work}. Time left is None until every phase still to do has an estimate;
    at_least then holds what is known."""
    costs = costs or {}
    order = [p['name'] for p in (plan or {}).get('phases', [])]
    order += sorted((n for n in phases_evs if n not in order), key=lambda n: min(e['start'] for e in phases_evs[n]))
    declared = {p['name']: p for p in (plan or {}).get('phases', [])}
    last = {n: _episodes(evs)[-1] for n, evs in phases_evs.items()}
    rate = _throughput([e for ep in last.values() for e in ep], now)
    began = [order.index(n) for n in last]
    out = []
    for i, name in enumerate(order):
        ep, d = last.get(name), declared.get(name, {})
        pts, _ = _points(ep) if ep else ([], 0)
        done = max(pts[-1][1] if pts else 0, d.get('done') or 0)
        total = next((e['total'] for e in sorted(ep or [], key=lambda e: -e['start']) if e.get('total')), None) or d.get('items')
        live = bool(ep) and any(e['end'] is None for e in ep)
        later = not d.get('durable_counts') and any(j > i for j in began)
        if total is not None and done >= total and not live or (not live and later): state = 'done'
        elif ep and (live or now - max(e['end'] or e['start'] for e in ep) <= ACTIVE): state = 'running'
        else: state = 'waiting'
        if state == 'done' and total is not None: done = total
        total = max(total, done) if total is not None else None
        tpi, basis = (_cost(ep, now) if ep else None), None
        if tpi: basis = 'measured'
        elif (project, run, name) in costs: tpi, basis = costs[(project, run, name)], 'this run earlier'
        elif (project, name) in costs: tpi, basis = costs[(project, name)], 'an earlier run'
        out.append(dict(name=name, state=state, done=done, total=total, approx=bool(d.get('approx')), tpi=tpi, basis=basis,
                        started=min(e['start'] for e in ep) if ep else None,
                        ended=max(e['end'] or e['start'] for e in ep) if ep and state == 'done' else None))
    known = [(p['tpi'], p['done']) for p in out if p['tpi'] and p['basis'] in ('measured', 'this run earlier')]
    mean = sum(c * max(1, n) for c, n in known) / sum(max(1, n) for c, n in known) if known else None
    acc, sure, at_least, worst = 0.0, True, 0.0, 0
    for p in out:
        if p['state'] != 'done' and not p['tpi'] and mean: p['tpi'], p['basis'] = mean, "this run's other phases"
        if p['state'] == 'done': p['left'] = 0
        elif p['total'] is not None and p['tpi'] and rate: p['left'] = int((p['total'] - p['done']) * p['tpi'] / rate)
        else: p['left'] = None
        if p['state'] != 'done':
            if p['left'] is None: sure = False
            else: acc += p['left']; at_least += p['left']
            if p['basis'] in BASES: worst = max(worst, BASES.index(p['basis']))
        p['finish'] = now + acc if p['state'] != 'done' and sure and p['left'] is not None else None
        p['pct'] = min(100, int(100 * p['done'] / p['total'])) if p['total'] else None
        tpi = p.pop('tpi', None); p['tokens_per_item'] = int(tpi) if tpi else None
    total = sum(p['total'] for p in out if p['total'] is not None) or None
    done = sum(p['done'] for p in out)
    todo = [p for p in out if p['state'] != 'done']
    left = int(acc) if sure and todo else 0 if not todo else None
    at_work = [p for p in out if p['state'] == 'running'] or todo[:1]
    job = at_work[-1] if at_work else None
    starts = [p['started'] for p in out if p['started']] + ([plan['since']] if plan and plan.get('since') else [])
    return dict(name=run, project=project, kind='run', scope='whole run', phase=job['name'] if job else None, done=done, total=total,
                pct=min(100, int(100 * done / total)) if total else None, left=left, finish=now + left if left is not None else None,
                at_least=int(at_least) if left is None and at_least else None, basis=BASES[worst] if todo and any(p['basis'] for p in todo) else None,
                started=min(starts) if starts else now, phases=out,
                job=dict(name=job['name'], done=job['done'], total=job['total'], pct=job['pct'], left=job['left'], finish=job['finish'],
                         started=job['started'] or now) if job and job['total'] else None)


def _median(xs):
    xs = sorted(xs)
    if not xs: return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


def stats(rows, inflight, project, run, started, now=None, window=3600, run_id=None):
    """A run's work lately, from its own requests (the project's X-Run of that name) over the last `window` seconds, or
    since it started when that is sooner: {window, pace (the items finished in each twelfth of it, pace_step seconds each),
    items (finished in it, from the rise of the run's X-Run-Done), items_h,
    s_item (wall-clock seconds an item takes at the run's concurrency), requests (answered), req_item, tok_item and
    tok_in_item (completion and prompt tokens an item), tok_s (completion tokens a second), median_s (an answered request's
    time from its slot to its end) and median_wait (its time in the queue), failed and failed_by (HTTP 4xx and 5xx; a
    client that closed the connection, 499, is not a failure), answering and queued (its requests in flight now), where
    ({'this Mac' or peer: answering})}. Per-item figures are None until an item has finished in the window."""
    import collections, time
    now = now or time.time()
    since = max(started or 0, now - window)
    span_ = max(1.0, now - since)
    def matches(r):
        return r.get('project') == project and r.get('run') == run and (not run_id or r.get('run_id') in (None, run_id))
    mine = [r for r in rows if matches(r) and (r.get('at') or 0) >= (started or 0)]
    recent = [r for r in mine if (r.get('at') or 0) >= since]
    ok = [r for r in recent if r.get('status') == 200]
    failed = [r for r in recent if (r.get('status') or 0) >= 400 and r.get('status') != 499]
    counts = [(r.get('at') or 0, r['run_done']) for r in mine if isinstance(r.get('run_done'), int)]
    inside, before = [d for t, d in counts if t >= since], [d for t, d in counts if t < since]
    items = max(0, max(inside) - (max(before) if before else min(inside))) if inside else 0
    out_t, in_t = sum(r.get('completion_tokens') or 0 for r in ok), sum(r.get('prompt_tokens') or 0 for r in ok)
    marks = [f for f in inflight if matches(f) and (not run_id or f.get('run_id') or (f.get('since') or 0) >= started)]
    where = collections.Counter(str(f.get('copy')).split(' on ', 1)[1] if ' on ' in str(f.get('copy') or '') else 'this Mac'
                                for f in marks if f.get('state') == 'answering')
    per = lambda x: x / items if items else None
    n, step, hi = 12, span_ / 12, (max(before) if before else (min(inside) if inside else 0))
    pace = [0] * n                                # items finished in each twelfth of the window: the rise of the highest count seen
    for t, d in sorted((t, d) for t, d in counts if t >= since):
        i = min(n - 1, int((t - since) // step))
        if d > hi: pace[i] += d - hi; hi = d
    return dict(window=int(span_), pace=pace, pace_step=step, items=items, items_h=items * 3600 / span_, s_item=span_ / items if items else None,
                requests=len(ok), req_item=per(len(ok)), tok_item=per(out_t), tok_in_item=per(in_t), tok_s=out_t / span_,
                median_s=_median(llmshare.answer_seconds(r) for r in ok),
                median_wait=_median(r.get('waited') or 0 for r in ok), failed=len(failed),
                failed_by={str(k): v for k, v in collections.Counter(r.get('status') for r in failed).items()},
                answering=sum(1 for f in marks if f.get('state') == 'answering'), queued=sum(1 for f in marks if f.get('state') == 'queued'),
                where=dict(where))


def _carried_id(key, started, rows, inflight):
    """The ID a run with no plan in use here goes by: the one its requests in flight carry, else its latest request's, since
    it started. None when those in flight carry several: their counts are then no single run's."""
    mine = lambda rs: [r for r in rs if (r.get('project') or '?', r.get('run')) == key and _request_start(r) >= started]
    live = mine(inflight)
    ids = {r.get('run_id') for r in live or sorted(mine(rows), key=_request_start)[-1:]}
    return ids.pop() if len(ids) == 1 else None


def progress(rows, inflight=(), now=None, history=None, plans=None, costs=None):
    """{(project, name): {name, project, kind ('run' or 'phase'), phase, done, total, pct, left, basis, started}} for each
    run going on now, with finish (now plus left, a time) and scope: kind "run" (the program said it with X-Run) covers the
    whole run, kind "phase" (read from its step words) only that phase; a run going on hides a phase of the same name. A
    run also carries job: the phase it is on now, with its own done, total, pct, left, finish and started (_job). A run
    whose requests name their phase (X-Phase), or that declared a plan, is estimated phase by phase instead (phased).
    plans: runs.plans(); costs: runs.costs() over a week of records."""
    import time
    now = now or time.time()
    declared = {(p['project'], p['run']): p for p in plans or []}
    def belongs(r):
        p = declared.get((r.get('project'), r.get('run')))
        if not p: return True
        if p.get('ended'): return False
        if r.get('run_id'): return r['run_id'] == p.get('run_id')
        return _request_start(r) >= (p.get('since') or 0)
    if declared:
        rows, inflight = [r for r in rows if belongs(r)], [r for r in inflight if belongs(r)]
    out = {}
    for key, evs in sorted(_events(rows, inflight).items(), key=lambda kv: kv[0][2] != 'run'):   # runs first
        if key[:2] in out: continue
        ep = _episodes(evs)[-1]
        live = any(e['end'] is None for e in ep)
        last = max(e['end'] or e['start'] for e in ep)
        if not live and now - last > ACTIVE: continue
        started = min(e['start'] for e in ep)
        latest = max(ep, key=lambda e: e['start'])
        total = next((e['total'] for e in sorted(ep, key=lambda e: -e['start']) if e.get('total')), None)
        pts, first = _points(ep)
        done = pts[-1][1] if pts else first
        if total is not None: total = max(total, done)
        step = latest.get('step')
        phase = (parse_step(step) or (step,))[0] if step else None
        left, basis = None, 'estimating after the first one'
        if total is not None:
            pace = _pace(pts, first, started, now)
            seed = (history or {}).get(key)
            if done - first >= FEW and pace: left, basis = (total - done) * pace, 'this run'
            elif seed: left, basis = (total - done) * seed, 'the last run'
            elif pace: left, basis = (total - done) * pace, 'this run so far'
        left = int(left) if left is not None else None
        out[key[:2]] = dict(name=key[1], project=key[0], kind=ep[0]['kind'], phase=phase if ep[0]['kind'] == 'run' else None, done=done,
                        total=total, pct=min(100, int(100 * done / total)) if total else None, left=left,
                        finish=now + left if left is not None else None, basis=basis if total else None, started=started,
                        scope='whole run' if ep[0]['kind'] == 'run' else 'this phase', job=_job(ep, now) if ep[0]['kind'] == 'run' else None)
    by_phase = _phase_events(rows, inflight)                  # a run in phases: its plan and its phases' own counts replace the above
    for key in set(by_phase) | set(declared):
        evs, plan = by_phase.get(key, {}), declared.get(key)
        flat = [e for es in evs.values() for e in es]
        live = any(e['end'] is None for e in flat)
        last = max([e['end'] or e['start'] for e in flat] + ([plan.get('updated') or 0] if plan else []))
        if not live and (now - last > ACTIVE or (plan and plan.get('ended'))): continue
        if evs or (plan and plan['phases']) or key not in out:
            out[key] = phased(key[0], key[1], plan, evs, now, costs)
    for key, g in out.items():
        if g['kind'] != 'run': continue
        rid = declared[key].get('run_id') if key in declared else _carried_id(key, g.get('started') or 0, rows, inflight)
        if rid: g['run_id'] = rid
    return out


def inspect(run_id, project=None):
    """Read the current generation directly, including inactive plans omitted by the dashboard."""
    from . import batches, dash, names
    p = resolve(run_id, project)
    project, run = p['project'], p['run']
    def matches(r):
        return (r.get('project') == project and r.get('run') == run and
                (r['run_id'] == run_id if r.get('run_id') else
                 _request_start(r) >= p['since']))
    rows = [r for r in llmshare.requests_log(24 * 7) if matches(r)]
    marks = [m for m in llmshare.inflight() if matches(m)]
    jobs = list(batches.run_jobs(run_id))
    counts = {}
    for j in jobs:
        count = counts.setdefault(j['phase'], dict(done=0, items=0))
        count['done'] += j['done']
        count['items'] += j['of']
    if counts:
        phases = [dict(phase) for phase in p['phases']]
        for phase in phases:
            phase['durable_counts'] = phase['name'] in counts
            for k, n in counts.get(phase['name'], {}).items():
                phase[k] = max(phase.get(k) or 0, n)
        p = dict(p, phases=phases)
        for row in rows + marks:
            if row.get('phase') in counts: row['phase_total'] = max(row.get('phase_total') or 0, counts[row['phase']]['items'])
    now = time.time()
    progress_at = max([p['updated']] + [r.get('at', 0) for r in rows])
    view = progress(rows, marks, now=now if marks else progress_at, plans=[dict(p, ended=None)])
    g = view.get((project, run)) or phased(project, run, p, {}, now)
    pause_record = paused_for(project, run, run_id)
    paused = names.pause(pause_record) if pause_record else None
    blockers = []
    if paused: blockers.append(dict(reason=paused['why'] or 'paused by operator', since=paused['at'], automatic=False))
    if paused and paused['scope'] == 'run':
        whole = paused_for(project)
        if whole:
            whole = names.pause(whole)
            blockers.append(dict(reason=whole['why'] or 'project paused by operator', since=whole['at'], automatic=False))
    waiting = {}
    for b in names.blockers(project, [dash.request_blocker(m) for m in marks if m.get('state') not in ('answering', 'paused')]):
        reason, since = b['reason'], b['since']
        waiting[reason] = min(since, waiting.get(reason, since))
    for j in jobs:
        if j['state'] not in ('waiting', 'queued') or paused or not j['blocked_since']: continue
        reason = j['reason']
        if reason == 'paused by operator': continue
        if names.presenting() or names.private(project): reason = 'batch ' + j['state']
        waiting[reason] = min(j['blocked_since'], waiting.get(reason, j['blocked_since']))
    blockers.extend(dict(reason=k, since=v, automatic=True) for k, v in sorted(waiting.items()))
    return dict(names.run(g), run_id=run_id, ended=p.get('ended'), paused=paused, blockers=blockers,
                answering=sum(m.get('state') == 'answering' for m in marks))
