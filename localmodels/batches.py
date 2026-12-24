"""Project-private, recoverable batches. SQLite is the record of accepted inputs and their final outcomes.

One row per custom_id. Only the process holding the run's file lock can execute it or retry errors.
A crash releases the lock. The next runner selects only rows without an outcome; an in-flight model
call can repeat, a committed result cannot. The shared queue contains only project and run IDs.
"""
import base64
import concurrent.futures as cf
import contextlib
import fcntl
import functools
import glob
import hashlib
import http.client
import itertools
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import HOME, agent, llmshare, peers, runs, workflows

DB = 'batch.sqlite3'
JOB_ID = re.compile(r'project-[0-9a-f]{32}/[0-9]{8}-[0-9]{6}-batch5?(?:-[0-9]+)?')
V5_OPTIONS = {'profile', 'single_pass', 'review', 'reuse'}
ROUTES = {'/v1/embeddings': '/hub/infer/embedding', '/v1/chat/completions': '/hub/infer/chat'}
DURABLE_ROUTES = {path: route.replace('/infer/', '/infer/v2/') for path, route in ROUTES.items()}
GENERATION_ROUTES = {path: route.replace('/infer/', '/infer/v3/') for path, route in ROUTES.items()}
INFERENCE_PATHS = {route: path for routes in (ROUTES, DURABLE_ROUTES, GENERATION_ROUTES) for path, route in routes.items()}
MAX_PARALLEL = 64
MAX_RUNNERS = 4                 # process/thread budgets across all projects, not a separate allowance for every batch
MAX_RUNNER_THREADS = 64
RUNNER_BACKOFF = (5, 15, 45, 120, 300)


def pin(fingerprint):
    """Use the same model identity as the peer protocol, including the variant and model definition."""
    if not fingerprint or not fingerprint.get('variant') or not fingerprint.get('bytes'): return None
    return hashlib.sha256(json.dumps(fingerprint, sort_keys=True).encode()).hexdigest()


def model_info(model, allowed):
    rows, ok = llmshare.loaded(sure=True)
    rows = [r for r in rows if r['state'] != 'LOADING'] if ok else []
    if not model:
        choices = llmshare.chat_rows(rows)
        if not choices: raise ValueError('no chat model loaded; specify a model offered by an approved peer')
        model = llmshare.family(choices[0]['id'])
    candidates = []
    for r in sorted(rows, key=lambda r: r['id'] != model):
        if r['id'] != model and llmshare.family(r['id']) != model: continue
        value = pin(peers.fingerprint(r))
        if value: candidates.append((value, int(r.get('context') or 32768)))
    for p in peers.view():
        f = (p.get('families') or {}).get(model) or {}
        if p['name'] in allowed and p['state'] == 'up' and f.get('match') and p.get('batch_inference') == 1:
            value = pin(f.get('fingerprint'))
            contexts = [int(c.get('context') or 32768) for c in f.get('copies') or [] if peers.usable_copy(c)
                        and ('fingerprint' not in c or pin(c['fingerprint']) == value)]
            if value and contexts: candidates.append((value, min(contexts)))
    if not candidates: raise ValueError(f'cannot pin {model}: need its loaded fingerprint here or on an approved batch-capable peer')
    fingerprint = candidates[0][0]
    # Every permitted destination must hold the conversation the runner trims to: use the smallest matching context.
    return model, fingerprint, min(c for value, c in candidates if value == fingerprint)


def normalize(jobs, model=None):
    if not isinstance(jobs, list) or not jobs or not all(isinstance(j, dict) for j in jobs):
        raise ValueError('jobs must be a nonempty list of objects')
    raw = 'url' in jobs[0] or 'body' in jobs[0]
    if not raw:
        jobs = agent.unique_labels([dict(j, label=j.get('label') or f'batch-{i}') for i, j in enumerate(jobs, 1)])
    items, ids, endpoint, dimensions = [], set(), None, None
    for i, j in enumerate(jobs, 1):
        key = j.get('custom_id', None if raw else j.get('label'))
        if not isinstance(key, str) or not key.strip() or len(key) > 256 or key in ids:
            raise ValueError(f'item {i}: custom_id must be a unique nonempty string of at most 256 characters')
        ids.add(key)
        if raw:
            url, body = j.get('url'), j.get('body')
            if url not in ROUTES or j.get('method', 'POST') != 'POST' or not isinstance(body, dict) or body.get('stream'):
                raise ValueError(f'item {i}: use a non-streaming POST to /v1/embeddings or /v1/chat/completions')
            if not isinstance(body.get('model'), str) or not body['model'].strip():
                raise ValueError(f'item {i}: body.model is required')
            if (model and model != body['model']) or (endpoint and endpoint != url):
                raise ValueError('each batch must use one model and one endpoint')
            model, endpoint = body['model'], url
            if endpoint == '/v1/embeddings':
                if not body.get('input'): raise ValueError(f'item {i}: input is required')
                if i > 1 and body.get('dimensions') != dimensions: raise ValueError('embedding dimensions differ within the batch')
                dimensions = body.get('dimensions')
            elif not isinstance(body.get('messages'), list) or not body['messages']:
                raise ValueError(f'item {i}: messages are required')
        elif 'url' in j or 'body' in j or not isinstance(j.get('prompt'), str) or not j['prompt']:
            raise ValueError(f'item {i}: an agent job needs a prompt; submit API requests in a separate batch')
        else:
            agent.validate_options(j)
        items.append((key, j))
    return items, model, endpoint


def marker(d):
    return os.path.join(llmshare.SHARED, 'batch-queue', os.path.basename(os.path.dirname(d)), os.path.basename(d))


def enqueue(d):
    path = marker(d)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    Path(path).touch(mode=0o600)


def dequeue(d):
    try: os.unlink(marker(d))
    except FileNotFoundError: pass


@contextlib.contextmanager
def database(d, write=False):
    db = Path(d, DB)
    if any(Path(str(db) + suffix).is_symlink() for suffix in ('', '-wal', '-shm', '-journal')):
        raise ValueError('invalid batch database')
    # Apple's SQLite needs a writable handle to open a WAL database before its sidecars exist.
    # mode=rw still refuses a missing database, and query_only prevents readers from changing its contents.
    with contextlib.closing(sqlite3.connect(db.as_uri() + '?mode=rw', uri=True, timeout=10)) as conn:
        if write: conn.execute('PRAGMA synchronous=FULL')
        else: conn.execute('PRAGMA query_only=ON')
        yield conn


@contextlib.contextmanager
def lock(d, name='batch.lock', wait=False):
    fd = os.open(os.path.join(d, name), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+b') as handle:
        try: fcntl.flock(handle, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: yield None
        else: yield handle


class SubmissionConflict(ValueError):
    """A project already accepted different inputs or options under this key."""


def submission_key(options, override=None):
    if 'submission_key' not in options: return override
    key = options['submission_key']
    if key is None: raise ValueError('submission_key must be a string')
    if override is not None and key != override: raise ValueError('conflicting submission keys')
    return key


def _private_json(path):
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW)) as f: return json.load(f)
    except FileNotFoundError: return None


def submit(base, scope, root, project, jobs, parallel, read_files, run, phase, model, allowed, submission_key=None, run_id=None,
           workflow=False, opportunistic=False, roles=None):
    namespace = os.path.join(base, scope.namespace)
    if os.path.islink(namespace): raise ValueError('invalid project job directory')
    options = dict(root=root, parallel=parallel, read_files=read_files, run=run, phase=phase, model=model,
                   allowed=[] if allowed is None else allowed)
    if not isinstance(workflow, bool) or not isinstance(opportunistic, bool):
        raise ValueError('workflow and opportunistic must be booleans')
    if roles is not None and not workflow: raise ValueError('roles require workflow stages')
    # Keep old receipt digests intact. Resolve model roles and pins only after checking for a replay.
    if workflow: options['workflow'] = True
    if roles is not None: options['roles'] = roles
    if opportunistic: options['opportunistic'] = True
    if run_id is not None: options['run_id'] = run_id
    if submission_key is None: return _create(namespace, scope, project, jobs, **options)
    if not isinstance(submission_key, str) or not submission_key.strip() or len(submission_key) > 256:
        raise ValueError('submission_key must be a nonempty string of at most 256 characters')
    if not isinstance(jobs, list): raise ValueError('jobs must be a nonempty list of objects')
    key = hashlib.sha256(submission_key.encode()).hexdigest()
    digest = hashlib.sha256()
    for value in itertools.chain((options,), jobs):
        digest.update(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii'))
        digest.update(b'\n')
    signature = dict(key=key, request=digest.hexdigest())
    os.makedirs(namespace, mode=0o700, exist_ok=True)
    with lock(namespace, '.submissions.lock', wait=True):
        job = _private_json(Path(namespace, '.submission-' + key))
        d = locate(base, job, scope)
        if d:
            saved = _private_json(Path(d, '.submission')) or {}
            if saved.get('key') == key:
                if saved != signature: raise SubmissionConflict('submission key already used for different inputs or options')
                return job, d
        return _create(namespace, scope, project, jobs, submission=signature, **options)


def _legacy_plan_marker(body):
    key = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    return Path(runs.PLANS, 'legacy-batch-phases', key)


def _remember_legacy_plan(spec):
    if not spec.get('run') or spec['endpoint'] or spec['total'] < 2: return
    body = dict(project=spec['project'], run=spec['run'], end=False,
                phases=[dict(name=spec['phase'], items=spec['total'])])
    marker = _legacy_plan_marker(body)
    marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    marker.touch(mode=0o600)


@functools.lru_cache(maxsize=1)
def _remember_queued_legacy_plans(state):
    # The incompatible handoff stops the old launcher before a new worker accepts.
    for d in queued():
        try:
            with database(d) as db: spec = json.loads(db.execute('SELECT spec FROM run').fetchone()[0])
        except sqlite3.OperationalError:
            if not os.path.isfile(os.path.join(d, DB)): continue  # pruned after enumeration
            raise
        if not spec.get('run_id'): _remember_legacy_plan(spec)


def legacy_plan(body):
    if set(body) != {'project', 'run', 'phases', 'end'} or body['end'] is not False: return False
    phases = body['phases']
    if not isinstance(phases, list) or len(phases) != 1 or not isinstance(phases[0], dict): return False
    if set(phases[0]) != {'name', 'items'}: return False
    _remember_queued_legacy_plans(llmshare.SHARED)
    return _legacy_plan_marker(body).is_file()


def _bind(spec, run_id=None, legacy=False):
    if legacy: _remember_legacy_plan(spec)  # before migration can replace the original run name
    namespace, default = spec['job'].split('/')
    name = spec.get('run') or (None if run_id else default)
    phases = [dict(name=spec['phase'], items=spec['total'])]
    try:
        p = runs.declare(spec['project'], name, phases, run_id=run_id, namespace=namespace,
                         legacy_started=spec['started'] if legacy else None)
    except runs.NamespaceConflict:
        if legacy or spec.get('run') or run_id is not None: raise
        # Timestamped job names are unique only inside one project's private folder.
        p = runs.declare(spec['project'], default + '-' + uuid.uuid4().hex, phases, namespace=namespace)
    except runs.LegacyGenerationEnded:
        p = runs.current(spec['project'], name)
        if not (p and p.get('ended') and p['since'] <= spec['started']
                and p.get('namespace') in (None, namespace)):
            # The old label has been reused. Keep its job inspectable without reopening either execution.
            p = runs.declare(spec['project'], default + '-' + uuid.uuid4().hex, phases, end=True, namespace=namespace)
    if legacy and spec.get('run') != p['run']:
        # A reserved old runner might first open its database after migration.
        _remember_legacy_plan(dict(spec, run=p['run']))
    spec.update(run=p['run'], run_id=p['run_id'])
    folder = os.path.join(runs.PLANS, 'ids', p['run_id'] + '.jobs')
    os.makedirs(folder, exist_ok=True)
    llmshare._write(os.path.join(folder, hashlib.sha256(spec['job'].encode()).hexdigest()), spec['job'])


def _create(namespace, scope, project, jobs, root, parallel, read_files, run, phase, model, allowed, submission=None, run_id=None,
            workflow=False, opportunistic=False, roles=None):
    configured = peers.configured() if allowed else {}
    if not isinstance(allowed, list) or not all(isinstance(n, str) and n in configured for n in allowed):
        raise ValueError('peers must be a list of configured peer names; [] keeps every request on this Mac')
    if not isinstance(read_files, bool): raise ValueError('read_files must be true or false')
    if any(v is not None and not isinstance(v, str) for v in (model, run, phase)):
        raise ValueError('model, run, and phase must be strings')
    if workflow:
        jobs, targets = workflows.prepare(jobs, model, roles, allowed, model_info)
        model = jobs[0]['model']
    items, model, endpoint = normalize(jobs, model)
    if not endpoint and read_files and any(j.get('reuse') for _, j in items):
        raise ValueError('reuse requires read_files=false')
    if workflow:
        fingerprint, context = targets[model]['pin'], targets[model]['context']
    else:
        model, fingerprint, context = model_info(model, allowed)
    if parallel is None:
        try: configured = int(llmshare.settings().get('batch_at_once') or MAX_PARALLEL)
        except (TypeError, ValueError): configured = MAX_PARALLEL
        parallel = min(MAX_PARALLEL, max(1, configured), llmshare.at_once(model) or 1)
    if type(parallel) is not int or not 1 <= parallel <= MAX_PARALLEL:
        raise ValueError(f'parallel must be an integer between 1 and {MAX_PARALLEL}')
    # A 4.x recovery worker rejects the new ID. Its prune command also skips the hidden directory.
    # Both generations share the same project-scoped submission lock and key index.
    v5 = workflow or opportunistic or (not endpoint and any(V5_OPTIONS.intersection(j) for _, j in items))
    folder = namespace
    if v5:
        base = os.path.join(os.path.dirname(namespace), '.v5')
        folder = os.path.join(base, scope.namespace)
        if os.path.islink(base) or os.path.islink(folder): raise ValueError('invalid project job directory')
        os.makedirs(namespace, mode=0o700, exist_ok=True)
    d = agent.new_dir(folder, 'batch5' if v5 else 'batch')
    job = scope.namespace + '/' + os.path.basename(d)
    spec = dict(job=job, project=project, project_root=scope.main, checkout=scope.checkout, root=root, model=model, pin=fingerprint,
                context=context, endpoint=endpoint, peers=list(dict.fromkeys(allowed)), parallel=parallel,
                read_files=read_files, run=llmshare.clean(run, 80), phase=llmshare.clean(phase, 60) or 'all', started=time.time(), total=len(items))
    if workflow: spec.update(workflow=True, targets=targets)
    if opportunistic: spec['opportunistic'] = True
    _bind(spec, run_id)
    # Recovery requires the queue entry AND the final database. Publish the latter in one rename.
    with lock(d) as acquired:
        if not acquired: raise ValueError('batch folder is in use; submit again')
        staging = os.path.join(d, 'submitting')
        with contextlib.closing(sqlite3.connect(staging)) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=FULL')
            db.executescript('CREATE TABLE run(spec TEXT NOT NULL, state TEXT NOT NULL, reason TEXT, wake REAL NOT NULL, dimensions INTEGER);'
                             'CREATE TABLE item(seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, task TEXT NOT NULL, ok INTEGER, result TEXT);'
                             'CREATE INDEX todo ON item(ok,seq);')
            with db:
                db.execute("INSERT INTO run(spec,state,wake) VALUES (?, 'queued', 0)", (json.dumps(spec),))
                db.executemany('INSERT INTO item(id,task) VALUES (?,?)', ((k, json.dumps(j)) for k, j in items))
        if not endpoint:                                     # file contract for existing agent-batch clients
            llmshare._write(os.path.join(d, 'jobs.json'), dict(spec, jobs=[j for _, j in items], labels_assigned=True, kind='batch'))
            llmshare._write(os.path.join(d, 'plan.json'), dict(spec, jobs=[j['label'] for _, j in items]))
        # A runner cannot see the job until the final rename. A lost reply can therefore always find its receipt.
        if submission:
            llmshare._write(os.path.join(d, '.submission'), submission)
            llmshare._write(os.path.join(namespace, '.submission-' + submission['key']), job)
        enqueue(d)
        os.replace(staging, os.path.join(d, DB))
    return job, d


@contextlib.contextmanager
def prune_lock(d):
    """Exclude submission and execution until both the job and its matching receipt have been removed."""
    namespace = Path(d).parent
    if namespace.parent.name == '.v5': namespace = namespace.parent.parent / namespace.name
    with lock(namespace, '.submissions.lock') as index:
        if not index: yield None; return
        with lock(d) as acquired:
            signature = _private_json(Path(d, '.submission')) if acquired else None
            rid = None
            if acquired and Path(d, DB).is_file():
                try:
                    with database(d) as db: rid = json.loads(db.execute('SELECT spec FROM run').fetchone()[0]).get('run_id')
                except (ValueError, sqlite3.Error): pass
            yield acquired
            if not acquired or os.path.exists(d): return
            dequeue(d)
            if rid and re.fullmatch('[0-9a-f]{32}', rid):
                refs = Path(runs.PLANS, 'ids', rid + '.jobs')
                job = namespace.name + '/' + os.path.basename(d)
                (refs / hashlib.sha256(job.encode()).hexdigest()).unlink(missing_ok=True)
            if isinstance(signature, dict) and re.fullmatch('[0-9a-f]{64}', str(signature.get('key'))):
                receipt = namespace / ('.submission-' + signature['key'])
                if _private_json(receipt) == namespace.name + '/' + os.path.basename(d): receipt.unlink()


def job_id(base, d):
    """Strip the private storage version from a public job ID when walking the agents folder."""
    return os.path.relpath(d, base).removeprefix('.v5' + os.sep)


def locate(base, job, scope=None):
    if not isinstance(job, str) or not JOB_ID.fullmatch(job): return None
    namespace = job.split('/')[0]
    if scope and namespace != scope.namespace: return None
    d = os.path.join(os.path.realpath(base), '.v5', job) if '-batch5' in job else os.path.join(os.path.realpath(base), job)
    if os.path.realpath(d) != d or not os.path.isfile(os.path.join(d, DB)): return None
    return d


def _status(d, db):
    data, state, reason, wake, dimensions = db.execute('SELECT spec,state,reason,wake,dimensions FROM run').fetchone()
    counts = dict(db.execute('SELECT ok,count(*) FROM item GROUP BY ok'))
    spec = json.loads(data)
    failed = counts.get(0, 0)
    if state == 'running' and not llmshare._flock_test(os.path.join(d, 'batch.lock')):
        state, reason = 'queued', 'waiting for the batch runner to restart'
    elif state == 'paused': state, reason = 'queued', 'waiting for the batch runner to resume'
    elif state == 'queued': reason = 'waiting for the gateway to start the batch runner'
    since = None
    if state == 'waiting': since = spec.get('blocked_since')
    if state == 'queued': since = spec['started']
    hold = generation_hold(spec) if state != 'completed' else None
    if hold: state, reason, since = hold.state, str(hold), hold.since
    elif state in ('queued', 'waiting') and wake <= time.time():
        delay = background_hold(spec)
        if delay: state, reason, wake = 'waiting', str(delay), 0
    out = dict(ok=True, job=spec['job'], project=spec['project'], run_id=spec.get('run_id'), phase=spec['phase'],
               blocked_since=since,
               of=spec['total'], done=counts.get(1, 0) + failed,
               failed=failed, finished=state == 'completed', state=state, reason=reason, retry_at=wake or None,
               model=spec['model'], pin=spec['pin'], peers=spec['peers'], dimensions=dimensions)
    if spec.get('workflow'): out.update(workflow=True, targets=spec['targets'])
    if spec.get('opportunistic'): out['opportunistic'] = True
    if state == 'completed' and 'efficiency' in spec: out['efficiency'] = spec['efficiency']
    return out


def status(d):
    identity(d)
    with database(d) as db:
        db.execute('BEGIN')
        return _status(d, db)


def identity(d):
    with database(d) as db:
        spec = json.loads(db.execute('SELECT spec FROM run').fetchone()[0])
        if spec.get('run_id'): return spec['run_id']
    with database(d, True) as db, db:
        db.execute('BEGIN IMMEDIATE')
        spec = json.loads(db.execute('SELECT spec FROM run').fetchone()[0])
        if not spec.get('run_id'):
            _bind(spec, legacy=True)
            db.execute('UPDATE run SET spec=?', (json.dumps(spec),))
        return spec['run_id']


def run_jobs(run_id):
    from . import mcp_server
    folder = os.path.join(runs.PLANS, 'ids', run_id + '.jobs')
    for ref in glob.iglob(os.path.join(folder, '*')):
        try:
            d = locate(mcp_server.AGENTS, _private_json(ref))
            s = status(d) if d else None
        except (OSError, ValueError, sqlite3.Error): continue
        if s and s['run_id'] == run_id: yield s


def _rows(db, after=0, limit=-1, label=None):
    """Yield complete private result rows in submission order; seq is a stable pagination cursor."""
    query = 'SELECT seq,id,result FROM item WHERE ok IS NOT NULL AND seq>?'
    args = [after]
    if label is not None: query += ' AND id=?'; args.append(label)
    for seq, key, value in db.execute(query + ' ORDER BY seq LIMIT ?', args + [limit]):
        yield dict(json.loads(value), seq=seq, custom_id=key)


def results(d, after=0, limit=-1, label=None, finished_only=False):
    with database(d) as db:
        db.execute('BEGIN')
        if finished_only and db.execute('SELECT state FROM run').fetchone()[0] != 'completed':
            raise ValueError('batch is not finished')
        yield from _rows(db, after, limit, label)


class Unfinished(ValueError):
    """Full result pages need a finished run: a later commit could otherwise fall behind the cursor."""


def page(d, label=None, include=False, after=0, limit=100, cap=200000):
    if type(after) is not int or type(limit) is not int or not (0 <= after and 1 <= limit <= 1000):
        raise ValueError('after must be nonnegative and limit between 1 and 1000')
    identity(d)
    with database(d) as db:
        db.execute('BEGIN')
        out = _status(d, db)
        if label is None and not out['finished']:
            if include: raise Unfinished('batch not finished; request one custom_id or read status')
            return out
        rows, size = [], 0
        for r in _rows(db, min(after, out['of']), limit + 1, label):
            if not include and label is None:
                r = {k: r[k] for k in ('seq', 'custom_id', 'label', 'ok', 'skipped', 'seconds', 'error') if k in r}
            n = len(json.dumps(r))
            if len(rows) >= limit or (rows and size + n > cap):
                out['next'] = rows[-1]['seq']; break
            rows.append(r); size += n
    out['results' if include or label is not None else 'jobs'] = rows
    return out


def decode(data, jsonl=False):
    """The CLI and HTTP accept the same JSON envelope, array, or JSONL request file."""
    if jsonl:
        return dict(jobs=[json.loads(line) for line in data.splitlines() if line.strip()])
    spec = json.loads(data)
    if isinstance(spec, list): return dict(jobs=spec)
    if isinstance(spec, dict) and ('jobs' in spec) != ('stages' in spec):
        if isinstance(spec.get('jobs', spec.get('stages')), list): return spec
    raise ValueError('expected a list of jobs or an object containing either jobs or stages')


def api(method, path, data, content_type, cwd, key=None):
    from . import mcp_server
    scope = mcp_server._project(cwd)
    url = urllib.parse.urlsplit(path)
    route = url.path.rstrip('/')
    try:
        if route == '/hub/batches':
            if method != 'POST': return 405, dict(error='use POST to submit a batch')
            options = decode(data, content_type in ('application/x-ndjson', 'application/jsonl'))
            folder = os.path.join(cwd, options.get('folder') or '.')
            job, d = mcp_server.start('batch', options.get('stages', options.get('jobs')), options.get('parallel'), folder, within=scope,
                                      read_files=options.get('read_files', True), model=options.get('model'),
                                      peers=options.get('peers'), run=options.get('run'), phase=options.get('phase'),
                                      submission_key=submission_key(options, key), run_id=options.get('run_id'),
                                      workflow='stages' in options, roles=options.get('roles'), opportunistic=options.get('opportunistic', False))
            return 202, dict(ok=True, job=job, run_id=identity(d))
        job = route[len('/hub/batches/'):]
        parts = job.split('/')
        action = parts.pop() if len(parts) == 3 else ''
        d = locate(mcp_server.AGENTS, '/'.join(parts), scope)
        if not d: return 404, dict(error='no such batch in this project')
        if method == 'GET' and not action: return 200, status(d)
        if method == 'GET' and action == 'results':
            q = urllib.parse.parse_qs(url.query)
            label = q.get('custom_id', [None])[0]
            return 200, page(d, label, True, int(q.get('after', [0])[0]), int(q.get('limit', [100])[0]))
        if method == 'POST' and action == 'retry':
            try: return 200, dict(ok=True, retried=retry(d))
            except ValueError as e: return 409, dict(error=str(e))
        return 405, dict(error='use GET for status or results, POST for retry')
    except (Unfinished, SubmissionConflict) as e: return 409, dict(error=str(e))
    except (TypeError, ValueError, OverflowError) as e: return 400, dict(error=str(e))


def retry(d):
    with lock(d) as acquired:
        if not acquired: raise ValueError('batch is active; retry failed items once it finishes')
        identity(d)
        with database(d, True) as db, db:
            state, raw = db.execute('SELECT state,spec FROM run').fetchone()
            if state != 'completed':
                raise ValueError('batch is not finished')
            n = db.execute('SELECT count(*) FROM item WHERE ok=0').fetchone()[0]
            if n:
                spec = json.loads(raw)
                hold = generation_hold(spec)
                if hold and hold.state == 'ended': raise ValueError(str(hold))
                enqueue(d)                                   # the lock covers the marker and the commit
                Path(d, 'summary.json').unlink(missing_ok=True)
                for (task,) in db.execute('SELECT task FROM item WHERE ok=0'):
                    item = json.loads(task)
                    if 'prompt' in item and 'url' not in item: Path(d, item['label'] + '.json').unlink(missing_ok=True)
                db.execute('UPDATE item SET ok=NULL,result=NULL WHERE ok=0')
                spec.pop('efficiency', None)
                db.execute("UPDATE run SET spec=?,state='queued',reason=NULL,wake=0", (json.dumps(spec),))
            return n


def run_name(spec):
    return spec.get('run') or spec['job'].rsplit('/', 1)[-1]


class BatchHold(agent.Deferred):
    """No stage can proceed until a condition shared by the whole batch clears."""


class GenerationHold(BatchHold):
    def __init__(self, state, since=None):
        self.state, self.since = state, since
        super().__init__('paused by operator' if state == 'paused' else 'run has ended or been superseded', 1)


def generation_hold(spec):
    project, name, rid = llmshare.clean(spec['project'], 80), run_name(spec), spec['run_id']
    try: plan = runs.resolve(rid, project, name, spec['job'].split('/')[0])
    except ValueError: return GenerationHold('ended')
    if plan.get('ended'): return GenerationHold('ended', plan['ended'])
    pause = runs.paused_for(project, name, rid)
    if pause: return GenerationHold('paused', pause['at'])


def request(spec, path, body, headers):
    """Only the pinned inference routes accept these requests; an older gateway cannot silently reroute them."""
    headers = dict(headers, **{'Content-Type': 'application/json', 'X-Project': llmshare.clean(spec['project']), 'X-Kind': 'batch',
                               'X-Batch-Pin': spec['pin'], 'X-Batch-Peers': ','.join(spec['peers'])})
    # The front resolves the canonical name from the generation ID and checks the project independently.
    headers.pop('X-Run', None)
    if not spec['endpoint']: headers['X-Batch-Context'] = str(spec['context'])
    runs.encode_batch_names(headers)
    req = urllib.request.Request(llmshare.HUB + GENERATION_ROUTES[path], data=json.dumps(body).encode(), headers=headers)
    try:
        with llmshare.urlopen(req, timeout=3600) as reply: return json.load(reply)
    except urllib.error.HTTPError as e:
        if e.code == 503 and e.headers and e.headers.get('X-Batch-Paused') == '1':
            e.close()
            raise GenerationHold('paused') from e
        if e.code == 409 and e.headers and e.headers.get('X-Batch-Ended') == '1':
            e.close()
            hold = generation_hold(spec)
            if hold: raise hold from e
            raise BatchHold('gateway rejected the active run identity; check the gateway version and project name', 60) from e
        if e.code in (400, 409):
            hold = generation_hold(spec)
            if hold and hold.state == 'ended':
                e.close()
                raise hold from e
        again, wait, _ = agent.transient(e)
        if again or e.code in (404, 409):
            # Only fixed messages reach shared state. An upstream diagnostic may quote the request.
            reason = 'waiting for a permitted replica of the pinned model'
            maintenance = e.headers.get('X-Hub-Maintenance', '') if e.headers else ''
            if maintenance.startswith('peers-only') and not spec['peers']: reason = 'gateway is in peers-only mode; this batch permits only this Mac'
            elif 'switched-off' in maintenance and 'peers-only' not in maintenance: reason = 'local models are switched off'
            elif maintenance.startswith('on'): reason = 'gateway maintenance is active'
            elif e.code == 404: reason = 'waiting for a gateway that supports generation-bound pinned inference'
            elif e.code == 429 or 'no free LM Studio slot' in agent.err_text(e): reason = 'waiting for model capacity'
            elif e.code == 409 or 'model swap in progress' in agent.err_text(e): reason = 'waiting for the model swap to finish'
            elif e.code in (502, 504): reason = 'waiting for the inference gateway to respond'
            shared = e.code in (404, 409, 502, 504) or maintenance.startswith('on') or (
                'switched-off' in maintenance and ('peers-only' not in maintenance or not spec['peers']))
            error = BatchHold if shared else agent.Deferred
            e.close()
            raise error(f'HTTP {e.code}: {reason}', wait or 5) from e
        raise
    except (OSError, http.client.HTTPException) as e:
        raise BatchHold('waiting for the gateway connection', 5) from e


def embedding_size(vector):
    if isinstance(vector, list) and vector and all(type(x) in (float, int) and math.isfinite(x) for x in vector):
        return len(vector)
    if isinstance(vector, str) and vector:
        size = len(base64.b64decode(vector, validate=True))
        if size and size % 4 == 0: return size // 4           # OpenAI base64 embeddings contain float32 values
    raise ValueError('invalid embedding vector')


def api_item(spec, body, headers):
    path = spec['endpoint']
    try: reply = request(spec, path, body, headers)
    except urllib.error.HTTPError as e: raise ValueError(f'HTTP {e.code}: {agent.err_text(e)}') from e
    if not isinstance(reply, dict) or reply.get('error'): raise ValueError('model returned an error or an invalid response')
    out = dict(ok=True, response=reply)
    if path == '/v1/embeddings':
        data, inputs = reply.get('data'), body['input']
        count = len(inputs) if isinstance(inputs, list) and not isinstance(inputs[0], int) else 1
        if not isinstance(data, list) or len(data) != count or {v['index'] for v in data} != set(range(count)):
            raise ValueError('incomplete embedding response')
        sizes = {embedding_size(v['embedding']) for v in data}
        if len(sizes) != 1 or body.get('dimensions') is not None and body['dimensions'] not in sizes:
            raise ValueError('embedding dimensions differ from the request or between vectors')
        out['dimensions'] = sizes.pop()
    else:
        choices = reply.get('choices')
        if not isinstance(choices, list) or not choices or not all(isinstance(c, dict) and isinstance(c.get('message'), dict) for c in choices):
            raise ValueError('incomplete chat completion')
        fmt = body.get('response_format') or {}
        if fmt.get('type') in ('json_object', 'json_schema'):
            if len(choices) != body.get('n', 1): raise ValueError('incomplete set of structured choices')
            schema = {'type': 'object'} if fmt['type'] == 'json_object' else fmt['json_schema']['schema']
            kind = schema.get('type') if isinstance(schema, dict) else None
            missing = object()
            for choice in choices:
                if choice.get('finish_reason') == 'length': raise ValueError('structured answer reached its output token limit')
                obj = agent.reply_json(choice['message'], choice.get('finish_reason'), kind, missing)
                if obj is missing or not agent.valid(obj, schema): raise ValueError('incomplete or invalid structured answer')
                out.setdefault('result', obj)
    return out


def opportunistic(spec):
    """Submitted as opportunistic, or of a project or run an operator classified so (runs.classify)."""
    return bool(spec.get('opportunistic') or runs.opportunistic_for(llmshare.clean(spec['project'], 80), run_name(spec)))


def background_hold(spec):
    if opportunistic(spec):
        from . import hardware
        if not hardware.background(): return BatchHold('waiting for capacity for opportunistic work', 10)


def perform(spec, task, progress):
    hold = generation_hold(spec)
    if hold: raise hold
    phase_headers = agent.phase_headers(run_name(spec), spec['phase'], spec['total'], progress, spec['run_id'])
    if spec['endpoint']:
        hold = background_hold(spec)
        if hold: raise hold
        return api_item(spec, task['body'], phase_headers)
    if '-batch5' not in spec['job']:
        # Previously accepted jobs treated these keys as opaque metadata. Preserve that behavior on recovery.
        task = {k: v for k, v in task.items() if k not in V5_OPTIONS}
    files = agent.Files([spec['root']], where=f"the {spec['project']} project's folder")
    if spec['read_files'] and files.base != spec['root']: raise BatchHold('waiting for the original project folder', 30)
    def send(path, body, project, kind, headers=None):
        hold = background_hold(spec)
        if hold: raise hold
        safe = dict(phase_headers, **{'X-Step': 'batch item'})
        for key, choices in (('X-Hub-Stage', agent.STAGES), ('X-Hub-Profile', agent.PROFILES[:-1])):
            value = (headers or {}).get(key)
            if value in choices: safe[key] = value
        return request(spec, path, body, safe)
    def once():
        if task.get('reuse'):
            return agent.run_pinned_job(task, spec, transport=send, headers=phase_headers)
        return agent.run_job(task, spec['model'], lambda j: files.defs() if spec['read_files'] else [],
                             lambda n, a, j: files.call(n, a), spec['project'], headers=phase_headers, transport=send,
                             context=spec['context'], persist=False)
    r = once()
    if not r['ok'] and not r.get('error'):
        previous = r.get('usage') or {}
        r = once()
        r['retried'] = True
        usage = r.setdefault('usage', {})
        for k in ('requests', 'answer', 'format', 'repair', 'prompt', 'completion', 'reasoning', 'retries', 'empty'):
            usage[k] = usage.get(k, 0) + previous.get(k, 0)
    if not r['ok'] and not r.get('error'): r['error'] = 'no valid answer'
    return r


def execute_items(db, d, spec):
    done = db.execute('SELECT count(*) FROM item WHERE ok IS NOT NULL').fetchone()[0]
    dimensions = db.execute('SELECT dimensions FROM run').fetchone()[0]
    pending, last, delay = {}, 0, None
    plan = workflows.Plan(db) if spec.get('workflow') else None
    now = time.time()
    waiting = {model: hold for model, hold in spec.pop('model_waits', {}).items() if hold['wake'] > now}
    with cf.ThreadPoolExecutor(max_workers=spec['parallel']) as pool:
        while True:
            if not delay and done < spec['total']: delay = generation_hold(spec)
            if not delay:
                limit = spec['parallel'] - len(pending)
                if plan:
                    while plan.ready and len(pending) < spec['parallel']:
                        seq, task = plan.ready.popleft()
                        future = plan.dispatch(pool, perform, spec, task, done, waiting)
                        if future is not None: pending[future] = (seq, task)
                else:
                    for seq, data in db.execute('SELECT seq,task FROM item WHERE ok IS NULL AND seq>? ORDER BY seq LIMIT ?',
                                                (last, limit)).fetchall():
                        task = json.loads(data)
                        pending[pool.submit(perform, spec, task, done)] = (seq, task)
                        last = seq
            if not pending:
                if done == spec['total']: return None
                if waiting:
                    spec['model_waits'] = waiting
                    if not delay:
                        first = min(waiting.values(), key=lambda hold: hold['wake'])
                        return agent.Deferred(first['reason'], first['wake'] - time.time())
                return delay
            ready, _ = cf.wait(pending, return_when=cf.FIRST_COMPLETED)
            exports, committed = [], []
            with db:
                for fut in ready:
                    seq, task = pending.pop(fut)
                    try: r = fut.result()
                    except agent.Deferred as e:
                        if plan and not isinstance(e, BatchHold):
                            model, wake = task['model'], time.time() + e.seconds
                            if model not in waiting or wake > waiting[model]['wake']:
                                waiting[model] = dict(reason=str(e), wake=wake)
                            continue
                        if delay is None or isinstance(delay, GenerationHold):
                            delay = e
                        elif not isinstance(e, GenerationHold) and e.seconds > delay.seconds:
                            delay = e
                        continue
                    except Exception as e:                   # not recorded: the private item outcome carries the exception
                        r = dict(ok=False, error=str(e) or type(e).__name__)
                    if 'dimensions' in r:
                        if dimensions is None:
                            dimensions = r['dimensions']
                            db.execute('UPDATE run SET dimensions=?', (dimensions,))
                        elif r['dimensions'] != dimensions:
                            r = dict(ok=False, error=f"expected {dimensions} embedding dimensions, received {r['dimensions']}")
                    if not spec['endpoint']:
                        r.update(label=task['label'], log=os.path.join(d, task['label'] + '.json'))
                        exports.append((r['log'], dict(r, job=task)))
                    db.execute('UPDATE item SET ok=?, result=? WHERE seq=? AND ok IS NULL', (int(r['ok']), json.dumps(r), seq))
                    if plan: committed.append(task['id'])
                    done += 1
            if plan: plan.committed(committed)
            for filename, row in exports: llmshare._write(filename, row)


def agent_files(db, d, spec):
    """Existing agent clients consume label.json and summary.json. Rebuild these from committed outcomes after a crash."""
    rows, tokens = [], dict(prompt=0, completion=0, reasoning=0, retries=0, empty=0)
    efficiency = dict(successful=0, schema_validated=0, reused=0, skipped=0, single_pass=0, requests=0, format=0, fallback=0)
    for data, value in db.execute('SELECT task,result FROM item ORDER BY seq'):
        j, r = json.loads(data), json.loads(value)
        r['label'] = j['label']
        filename = os.path.join(d, j['label'] + '.json')
        if not os.path.exists(filename): llmshare._write(filename, dict(r, job=j))
        rows.append({k: r[k] for k in ('label', 'ok', 'skipped', 'seconds', 'turns', 'error') if k in r})
        usage = r.get('usage') or {}
        for k in tokens: tokens[k] += usage.get(k, 0)
        for k in ('requests', 'format', 'fallback'): efficiency[k] += usage.get(k, 0)
        if r.get('skipped'): efficiency['skipped'] += 1
        elif r['ok']:
            efficiency['successful'] += 1
            efficiency['schema_validated'] += usage.get('verified', 0)
            for k in ('reused', 'single_pass'): efficiency[k] += usage.get(k, 0)
    successes = efficiency['successful']
    efficiency.update(prompt=tokens['prompt'], completion=tokens['completion'],
                      tokens_per_success=round((tokens['prompt'] + tokens['completion']) / successes, 1) if successes else None)
    llmshare._write(os.path.join(d, 'summary.json'), dict(model=spec['model'], jobs=len(rows), done=len(rows), tokens=tokens,
                    ok=sum(r['ok'] for r in rows), results=rows, parallel=spec['parallel'], seconds=time.time()-spec['started'],
                    efficiency=efficiency))
    return efficiency


def _pending(db):
    return db.execute('SELECT 1 FROM item WHERE ok IS NULL LIMIT 1').fetchone() is not None


def _complete(db, d, spec):
    if not spec['endpoint']: spec['efficiency'] = agent_files(db, d, spec)
    with db: db.execute("UPDATE run SET spec=?,state='completed',reason=NULL,wake=0", (json.dumps(spec),))
    dequeue(d)


def run(d):
    with lock(d) as acquired:
        if not acquired or not os.path.isfile(marker(d)): return 0
        with database(d, True) as db:
            data, state, wake, previous_reason = db.execute('SELECT spec,state,wake,reason FROM run').fetchone()
            spec = json.loads(data)
            if state == 'completed':
                # A retry may have stopped after removing exports but before committing its transaction.
                if not spec['endpoint'] and not Path(d, 'summary.json').exists(): agent_files(db, d, spec)
                dequeue(d)
                return 0
            if wake > time.time(): return 0
            if not spec.get('run_id'):
                identity(d)
                spec = json.loads(db.execute('SELECT spec FROM run').fetchone()[0])
            # An interrupted export needs no project files, active generation, or model capacity.
            if not _pending(db):
                _complete(db, d, spec)
                return 0
            if generation_hold(spec): return 0
            llmshare._write(os.path.join(d, 'runner.json'), dict(pid=os.getpid(), started=time.time()))
            delay = background_hold(spec)
            if state == 'queued' and not spec['endpoint'] and spec['total'] > 1 and not (spec.get('workflow') or spec.get('opportunistic')):
                llmshare.hub_post('/hub/recycle', dict(model=spec['model']))
            with db: db.execute("UPDATE run SET state='running',reason=NULL,wake=0")
            if not delay and not spec['endpoint'] and spec['read_files']:
                from . import mcp_server
                scope = mcp_server._project(spec['checkout'])
                root, _ = mcp_server._root(spec['root'], within=scope)
                if root != spec['root'] or scope.main != spec['project_root']:
                    delay = agent.Deferred('waiting for the original project folder', 30)
            if not delay:
                models = list(spec['targets']) if spec.get('workflow') else [spec['model']]
                with llmshare.lease(spec['project'], models, 'batch'):
                    delay = execute_items(db, d, spec)
            if delay:
                if previous_reason != str(delay) or not spec.get('blocked_since'):
                    spec['blocked_since'] = time.time()
                state, wake = (delay.state, 0) if isinstance(delay, GenerationHold) else ('waiting', time.time() + delay.seconds)
                with db: db.execute("UPDATE run SET spec=?,state=?,reason=?,wake=?",
                                    (json.dumps(spec), state, str(delay), wake))
                return 0
            _complete(db, d, spec)
    return 0


def queued():
    from . import mcp_server
    root = os.path.join(llmshare.SHARED, 'batch-queue')
    for path in glob.iglob(os.path.join(root, '*', '*')):
        d = locate(mcp_server.AGENTS, os.path.relpath(path, root))
        if d: yield d


def overview():
    """Only counts and state go to the shared dashboard; a project retrieves its own results."""
    from . import names
    if names.presenting(): return []
    out = []
    for d in queued():
        try: s = status(d)
        except (OSError, sqlite3.Error, ValueError): continue
        project, state, reason = s['project'], s['state'], s['reason']
        if reason and names.private(project): reason = 'batch ' + state
        out.append(dict(project=names.project(project), run_id=s['run_id'], done=s['done'], total=s['of'], failed=s['failed'],
                        state=state, reason=reason, blocked_since=s['blocked_since']))
    return out


def _runner_failed(d, code):
    """Record a runner's exit with bounded backoff in the durable run itself, so a worker handoff does not forget it."""
    from . import errors
    try:
        with lock(d) as acquired:
            if not acquired or not os.path.isfile(marker(d)): return
            with database(d, True) as db, db:
                db.execute('BEGIN IMMEDIATE')
                data, state = db.execute('SELECT spec,state FROM run').fetchone()
                if state == 'completed': return
                spec = json.loads(data)
                fails = int(spec.get('runner_fails') or 0) + 1
                spec['runner_fails'] = fails
                spec['blocked_since'] = time.time()
                pause = RUNNER_BACKOFF[min(fails - 1, len(RUNNER_BACKOFF) - 1)]
                reason = f'batch runner exited {code}; retry in {pause} s'
                db.execute("UPDATE run SET spec=?,state='waiting',reason=?,wake=?",
                           (json.dumps(spec), reason, time.time() + pause))
    except (OSError, sqlite3.Error, ValueError, TypeError) as e: errors.record('batch runner: record its exit', e)


def recover(stop=None):
    """Start detached runners within global process/thread budgets. File locks survive handoff and vanish on process exit."""
    from . import errors
    stop = stop or threading.Event()
    children = {}                                      # directory -> {process, parallel}
    while not stop.is_set():
        for d, child in list(children.items()):
            code = child['process'].poll()
            if code is None: continue
            children.pop(d)
            if code: _runner_failed(d, code)
        jobs = list(queued())
        active = set(children)
        background_ok = None
        used = sum(child['parallel'] for child in children.values())
        for d in jobs:
            if d in active: continue
            try:
                if any(llmshare._flock_test(os.path.join(d, name)) for name in ('runner.lock', 'batch.lock')):
                    active.add(d)
                    with database(d) as db: spec = json.loads(db.execute('SELECT spec FROM run').fetchone()[0])
                    used += int(spec.get('parallel') or 1)
            except (OSError, sqlite3.Error, ValueError, TypeError) as e:
                errors.record('batch recovery: runner budget', e)
                used = MAX_RUNNER_THREADS
        for d in jobs:
            if len(active) >= MAX_RUNNERS or used >= MAX_RUNNER_THREADS: break
            try:
                if d in active: continue
                with database(d) as db:
                    wake, raw, state = db.execute('SELECT wake,spec,state FROM run').fetchone()
                    spec = json.loads(raw)
                    pending = _pending(db)
                if wake > time.time(): continue
                if state != 'completed' and pending:
                    if not spec.get('run_id'):
                        identity(d)
                        with database(d) as db: spec = json.loads(db.execute('SELECT spec FROM run').fetchone()[0])
                    if generation_hold(spec): continue
                    if opportunistic(spec):
                        # A held job must not take a runner reservation. Sample once per recovery scan.
                        if background_ok is None: background_ok = background_hold(spec) is None
                        if not background_ok: continue
                parallel = max(1, min(MAX_PARALLEL, int(spec.get('parallel') or 1)))
                if used + parallel > MAX_RUNNER_THREADS: continue
                # The reservation is visible across handoff even before the child opens its database.
                with lock(d, 'runner.lock') as reservation, open(os.path.join(d, 'run.log'), 'ab') as log:
                    if not reservation: continue
                    p = subprocess.Popen([sys.executable, os.path.join(HOME, 'bin', 'localmodels'), 'agent-run', d],
                                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                                         pass_fds=(reservation.fileno(),))
                active.add(d)
                children[d] = dict(process=p, parallel=parallel); used += parallel
            except (OSError, sqlite3.Error, ValueError, TypeError) as e: errors.record('batch recovery', e)
        stop.wait(2)
