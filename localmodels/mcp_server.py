"""mcp_server - the hub's tools for every Claude Code session on this Mac (registered once, at user scope, as
"local-models", or shipped by the hub's Claude Code plugin). Its instructions are the signpost: every session that starts
reads them, so the rules live here and in GUIDE.md, nowhere else. Stdlib only: MCP over stdio is JSON-RPC 2.0, one message
per line; tool calls run in threads, so a long `ask` never blocks a session's other calls.

  localmodels mcp              # started by Claude Code, which talks to it over stdin/stdout

Tools: status, guide, ask, batch, workflow, search_project, verify_citation, job_status, run_control, claims, name, swap_check. ask runs a detached local agent.
batch submits agent jobs or inference requests to the serving gateway's recoverable queue. File tools
can only read the session's own project folder.
"""
import collections, concurrent.futures as cf, hashlib, json, os, re, shutil, subprocess, sys, threading, time, traceback
from typing import NamedTuple

from . import HOME, VERSION, agent, batches, dash, llmshare, runs, whois

AGENTS = os.path.expanduser('~/Library/Logs/LocalModels/agents')
GUIDE = os.path.join(HOME, 'GUIDE.md')
INSTRUCTIONS = (
    "Local models on this Mac (LM Studio) are shared by every project and coding session through the local-models hub "
    "(full rules: the guide tool). Send OpenAI-compatible requests to http://localhost:1235/v1 or Anthropic-compatible ones to http://localhost:1235 (the gateway), "
    "never directly to LM Studio's port 1234: the gateway runs admission control across all clients, attributes each request to its project and session, and "
    "logs metadata only (never content). The project's name on the hub's screens is set once with the name tool. Optional headers: X-Project (a name), X-Kind (batch, chat, ask, eval, test) and "
    "X-Step (what the request is for); a batch adds X-Run, X-Run-Total and X-Run-Done for a progress bar and ETA, and a run in phases X-Phase, X-Phase-Total and X-Phase-Done (its plan: POST /hub/runs) for an estimate per phase and for the whole run. The status tool lists the loaded models and their total concurrent slots (at_once): "
    "a batch should keep that many requests in flight (the gateway queues the rest; 0 while this Mac's local models are switched off and requests get 503). Use the returned run_id with run_control to inspect, pause, or resume its generation. For bulk read-only jobs, use ask and batch here "
    "(local agents with read-only tools scoped to your project's folder) instead of Claude multi-agent workflows. "
    "Treat their answers as leads to verify, not verdicts. Never stop LM Studio's server; before unloading or reloading a model, call "
    "swap_check, and if it names anyone, do not swap. Report briefly.")
_o = lambda props, req=(): {'type': 'object', 'properties': props, 'required': list(req)}
FOLDER = {'type': 'string', 'description': "a folder inside this session's project (default: the session's working folder)"}
TASK_OPTIONS = {
    'profile': {'enum': list(agent.PROFILES), 'description': 'Reasoning preset for this task. An explicit think setting takes precedence.'},
    'single_pass': {'type': 'boolean', 'description': 'Try to validate the initial answer against schema before requesting a formatting turn.'},
    'review': {'enum': list(agent.REVIEWS), 'description': 'Read-only review. Include a diff in the prompt when reviewing a diff.'},
}
DURABLE_OPTIONS = {**TASK_OPTIONS, 'reuse': {'type': 'boolean', 'description': 'Reuse validated single-pass extraction with read_files=false and profile=extract.'}}
STAGE = _o({'id': {'type': 'string'}, 'prompt': {'type': 'string'}, 'model': {'type': 'string'}, 'role': {'type': 'string'},
            'needs': {'type': 'array', 'items': {'type': 'string'}},
            'when': _o({'stage': {'type': 'string'}, 'field': {'type': 'string'}, 'equals': {}}, ['stage', 'field', 'equals']),
            'schema': {'type': 'object'}, 'think': {'type': 'boolean'}, 'system': {'type': 'string'},
            'max_tokens': {'type': 'integer', 'minimum': 1}, 'max_turns': {'type': 'integer', 'minimum': 1},
            **DURABLE_OPTIONS}, ['id', 'prompt'])
TOOLS = [
    {'name': 'search_project', 'description': 'Search supported project files and return citations with exact lines and file revisions. '
     'Defaults to offline literal search. Set model to an embedding model ID for a private incremental semantic index. '
     'Embedding requests stay on this Mac unless peers are explicitly approved.',
     'inputSchema': _o({'folder': FOLDER, 'query': {'type': 'string'}, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 20},
                        'model': {'type': 'string'}, 'peers': {'type': 'array', 'items': {'type': 'string'}}}, ['query'])},
    {'name': 'verify_citation', 'description': 'Check a search_project citation against the same folder, file revision and exact lines. '
     'This verifies the quotation only. Assess any claims separately.',
     'inputSchema': _o({'folder': FOLDER, 'citation': _o({'path': {'type': 'string'}, 'start': {'type': 'integer'},
                        'end': {'type': 'integer'}, 'revision': {'type': 'string'}, 'quote': {'type': 'string'}},
                        ['path', 'start', 'end', 'revision', 'quote'])}, ['citation'])},
    {'name': 'workflow', 'description': 'Submit dependent local agent stages as one durable batch. Give each stage an id. '
     'Use needs for dependencies and when for branching on a result. Read progress and results with job_status. '
     'Authorize peers explicitly. Opt into opportunistic execution to yield under pressure.',
     'inputSchema': _o({'stages': {'type': 'array', 'items': STAGE}, 'model': {'type': 'string'},
                        'roles': {'type': 'object', 'additionalProperties': {'type': 'string'}},
                        'opportunistic': {'type': 'boolean'}, 'peers': {'type': 'array', 'items': {'type': 'string'}},
                        'submission_key': {'type': 'string'}, 'read_files': {'type': 'boolean'}, 'folder': FOLDER,
                        'parallel': {'type': 'integer', 'minimum': 1, 'maximum': batches.MAX_PARALLEL},
                        'run': {'type': 'string'}, 'run_id': {'type': 'string'}, 'phase': {'type': 'string'}}, ['stages'])},
    {'name': 'run_control', 'description': "Inspect progress and blockers, pause, or resume one generation in this project (run_id), "
     "or one coding session's requests (session: this session's own ID, or the ID of a session holding a live claim in this project; "
     "its requests answering now finish, the rest wait at the gateway until resumed; a durable batch keeps its own run_id control).",
     'inputSchema': _o({'run_id': {'type': 'string'}, 'session': {'type': 'string'}, 'action': {'enum': ['inspect', 'pause', 'resume']},
                        'why': {'type': 'string'}})},
    {'name': 'claims', 'description': "Which coding session (Claude Code, Codex, OpenCode, Kimi, Antigravity, or a terminal) works in which checkout, "
     "from the claim files the hub is set to read: this Mac's live claims (the session's title where known, task, branch, last activity, "
     "whether it is in a turn, the uncommitted files it holds, "
     "and the command that releases each, shown and never run), the claims refused in the last hour, and each peer's claims, each Mac apart.",
     'inputSchema': _o({})},
    {'name': 'status', 'description': 'What is using the local models now: LM Studio and its loaded models (each instance\'s tokens since load against its '
     'recycle threshold), the gateway, its peers (replicas on other hosts that take requests when local slots are full) and link state (RTT, interface), every client using a model by '
     'project and session (Claude Code, Codex, OpenCode, Kimi, or Antigravity) with the checkout its session holds, batch progress, crashes, stalled instances and recycles, the switched-off state (peers only: requests go to the peers), load-aware routing (peers first while this Mac\'s CPU is saturated, and why), and the last hour by project.',
     'inputSchema': _o({})},
    {'name': 'guide', 'description': "The hub's rules for any project that uses the local models (endpoints, "
     "leases, swaps, local agents, logs). section=... reads one part; no section: the Now section and the section list.",
     'inputSchema': _o({'section': {'type': 'string'}})},
    {'name': 'ask', 'description': "One local agent on the loaded model: it answers one well-defined question, reading "
     "files in this project's folder with read-only tools (read_files=false: no files, model only). schema=... "
     "constrains the answer to JSON matching a JSON Schema. think=false disables the model's thinking: several times faster "
     "and as accurate for lookups and extraction; leave it on (the default) for checks and judgment. Blocks up to "
     "wait_seconds (default 120), else returns a job id for job_status. In peers-only mode a matching peer can answer. "
     "Check ok before using an answer. A partial_answer is incomplete and cannot unlock a workflow stage.",
     'inputSchema': _o({**TASK_OPTIONS, 'prompt': {'type': 'string'}, 'read_files': {'type': 'boolean'}, 'schema': {'type': 'object'}, 'think': {'type': 'boolean'},
                        'max_turns': {'type': 'integer', 'minimum': 1, 'maximum': 40}, 'max_tokens': {'type': 'integer', 'minimum': 256, 'maximum': 32000},
                        'folder': FOLDER, 'wait_seconds': {'type': 'integer', 'minimum': 0, 'maximum': 600}}, ['prompt'])},
    {'name': 'batch', 'description': "Submit a durable project batch. Use agent jobs {label,prompt,schema?,think?}, or "
     "API requests {custom_id,method:'POST',url,body} for embeddings or chat completions. Use one endpoint and model. "
      "The hub pins the model, resumes unfinished items after a restart, and returns a job ID. Reuse submission_key to recover that ID on an identical retry. "
     "Local only by default; peers lists the other gateways this project approves. Read results with job_status.",
     'inputSchema': _o({'jobs': {'type': 'array', 'items': {'oneOf': [
                         _o({**DURABLE_OPTIONS, 'label': {'type': 'string'}, 'custom_id': {'type': 'string'}, 'prompt': {'type': 'string'},
                             'schema': {'type': 'object'}, 'max_turns': {'type': 'integer'}, 'max_tokens': {'type': 'integer'}, 'think': {'type': 'boolean'}}, ['prompt']),
                         _o({'custom_id': {'type': 'string'}, 'url': {'enum': list(batches.ROUTES)}, 'method': {'enum': ['POST']},
                             'body': {'type': 'object'}}, ['custom_id', 'url', 'body'])]}},
                          'model': {'type': 'string'}, 'peers': {'type': 'array', 'items': {'type': 'string'}},
                          'opportunistic': {'type': 'boolean'}, 'submission_key': {'type': 'string', 'minLength': 1, 'maxLength': 256},
                         'read_files': {'type': 'boolean'}, 'parallel': {'type': 'integer', 'minimum': 1, 'maximum': batches.MAX_PARALLEL}, 'folder': FOLDER,
                        'run': {'type': 'string', 'maxLength': 80}, 'run_id': {'type': 'string'}, 'phase': {'type': 'string', 'maxLength': 60}}, ['jobs'])},
    {'name': 'job_status', 'description': 'Progress of an ask or batch job this project started: done, running, failed, and when finished a line per job. '
     'results=true returns outcomes; label selects one custom_id. For a finished durable batch, pass next as after for the next page. '
     'retry_failed=true queues only failed items.',
     'inputSchema': _o({'job': {'type': 'string'}, 'label': {'type': 'string'}, 'results': {'type': 'boolean'}, 'retry_failed': {'type': 'boolean'},
                        'after': {'type': 'integer', 'minimum': 0}, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 1000}}, ['job'])},
    {'name': 'name', 'description': "How this project appears on every screen of the hub (dashboard, localmodels, status tool), for its "
     "past requests too: name='research'. formerly=[...] lists other names its requests carried (e.g. the X-Project its scripts send) "
     "so they show under the new name; the project's folder is included automatically. private=true hides its session titles "
     "and free-text steps. This names the project; a batch's name is the X-Run header on its requests, a job's the phase in X-Step.",
     'inputSchema': _o({'name': {'type': 'string'}, 'formerly': {'type': 'array', 'items': {'type': 'string'}}, 'private': {'type': 'boolean'}}, ['name'])},
    {'name': 'swap_check', 'description': 'Whether these models may be unloaded or reloaded now (a swap, a context change): '
     'empty blockers means yes; otherwise the clients using them (a paused run is not, once its requests finish). Never swap when it names anyone.',
     'inputSchema': _o({'models': {'type': 'array', 'items': {'type': 'string'}}})},
]


# ---------------------------------------------------------------- the tools
def _peers_up():
    from . import peers
    return any(p.get('state') == 'up' for p in peers.view())


def status():
    """The status tool, all of it computed while what the screens show held still (names.steady)."""
    from . import names
    return names.steady(_status)[0]


def _status():
    from . import recycle, sessions
    s = dict(time=time.strftime('%H:%M:%S'), door=dash.door(), lmstudio=dash.lmstudio(), users=dash.users(),
             last_hour=dash.last_hour())
    lm = s['lmstudio']
    out = dict(ok=True, hub=('gateway listening' if s['door']['up'] else 'gateway down') + f" on {llmshare.HUB}"
               + (' · it runs other code than this session\'s hub: localmodels install (or /local-models:setup after a plugin update)' if s['door'].get('stale') else ''),
               dashboard=f'{llmshare.HUB}/',
               lmstudio=f"server {lm['server']}; " + ('; '.join(dash.family_words(f) for f in lm['families']) or 'no model loaded')
                        + ''.join(f'; {w}' for w in dash.embedding_words(lm['models'])),
               at_once=llmshare.at_once() if lm['families'] or _peers_up() else 0, using_now=[],
               batches=batches.overview(),
               last_hour={p: f"{v['requests']} requests, {v['tokens']:,} tokens" for p, v in s['last_hour'].items()})
    for source, group in sessions.by_source(dash.recent_sessions(users=s['users'])).items():
        working = sum(c['working'] for c in group)
        out[sessions.SOURCES.get(source, 'other') + '_sessions'] = dict(working=working, idle=len(group) - working)
    try:
        v = recycle.view(lm['models'])
        out['copies'] = {i: (f"{c['tokens']:,} tokens processed since {time.strftime('%H:%M', time.localtime(c['since']))}"
                             + (f" ({int(100 * c['share'])}% of its recycle threshold)" if c.get('share') is not None else '')) for i, c in v['copies'].items()}
        if v.get('job'): out['recycling'] = recycle.words(v['job'])
    except Exception as e:
        out['copies'] = f'could not read: {e}'
        from . import errors; errors.record('mcp status: recycle view', e, source='mcp')
    from . import maint
    mt = maint.view()
    if mt: out['maintenance'] = mt['words'] + ('. Requests go to the peers only (at_once counts their slots); a full peer is waited for, and 503 with Retry-After comes only when no peer can serve the model.' if mt.get('peers') else
                                               '. Requests now get 503 with Retry-After (at_once 0).' if mt['phase'] == 'on' else '. Do not start a batch that would run past it.')
    try:
        from . import crashes
        st_ = crashes.stalled()
        if st_: out['stalled'] = [s['words'] for s in st_]
    except Exception as e:
        from . import errors; errors.record('mcp status: stalled instances', e, source='mcp')
    from . import claims, names, runs
    ps = runs.pauses() + runs.session_pauses()
    if ps:
        quiet = names.private_sessions(llmshare.inflight())
        out['paused'] = [f"{names.pause_words(p, quiet=quiet)}: its requests wait at the gateway until resumed ({runs.resume_words(p)}); the hub's agents wait it out" for p in ps]
    opp = runs.opportunistic()
    if opp:
        why = runs.capacity()
        out['opportunistic'] = [names.project(r['project']) + (' · ' + (names.label(r['project'], r['run']) or 'one run') if r.get('run') else ' (every request)')
                                + (f": deferred on this Mac now ({why.rstrip('.')}); its requests go to a peer that serves the model, or wait at the gateway, where the hub's agents wait it out"
                                   if why else ': can run now') for r in opp]
    try:
        if claims.settings()[0]: out['claims'] = f"{len(claims.current())} live (the claims tool lists them)"
    except Exception as e:
        from . import errors; errors.record('mcp status: claims', e, source='mcp')
    try:
        from . import heavy
        hw = heavy.words()
        if hw: out['heavy'] = hw + ' (localmodels heavy run -- COMMAND takes a turn; a heavy job started beside it slows both)'
    except Exception as e:
        from . import errors; errors.record('mcp status: heavy runs', e, source='mcp')
    try:
        from . import demand
        sr = demand.lines()
        if sr: out['switch_requests'] = sr
    except Exception as e:
        from . import errors; errors.record('mcp status: switch requests', e, source='mcp')
    if llmshare.settings_error(): out['settings_error'] = llmshare.settings_error()
    if s['door'].get('write_problem'): out['records_not_written'] = s['door']['write_problem']
    from . import cli
    lines = cli.peer_lines(s['door']['up'])
    if lines: out['peers'] = [x.strip() for x in lines]          # at_once counts the peers' free slots for this Mac too
    cr = dash.crash_view()
    if cr['down'] or cr['last']:
        out['crashes'] = [f"down after a crash: {d['words']}" for d in cr['down']] + ([f"last crash: {cr['last']}"] if cr['last'] else [])
    for r in s['users']:
        b = r.get('batch') or {}
        source = r.get('session_source')
        title = r.get('title') or (True if source else None)
        out['using_now'].append(dict(project=r['project'], run_id=r.get('run_id'), kind=dash.kind_words(r), models=r['models'],
                                     state=dash.client_state(r), blockers=r.get('blockers', []),
                                     since=time.strftime('%H:%M', time.localtime(r['since'])), session_source=source,
                                     claude_session=title if source == 'Claude Code' else None, opencode_session=title if source == 'OpenCode' else None,
                                     claim=claims.words(r['claim'], session=r.get('claim_match') != 'session') if r.get('claim') else None,
                                     claim_match=r.get('claim_match') if r.get('claim') else None,
                                     session_paused=names.view_words(r['session_paused']) if r.get('session_paused') else None,
                                     step=r.get('step'), progress=f"{b['done']} of {b['total']}" if b.get('total') else None,
                                     batch_done_about=time.strftime('%H:%M', time.localtime(b['finish'])) if b.get('finish') else None,
                                     job=(f"{(r.get('job') or {}).get('name')}: {r['job']['done']} of {r['job']['total']}" if (r.get('job') or {}).get('total') else None)))
    return out


def session_control(sid, action, why, project):
    """run_control for a session: inspect, pause or resume its requests (runs.pause_session). Only this session itself or
    one holding a live claim in this session's project; any other is paused from the dashboard or `localmodels pause
    --session`."""
    from . import claims, names
    if not isinstance(sid, str) or not sid.strip(): return dict(ok=False, error='session must be a session ID')
    if action not in ('inspect', 'pause', 'resume'): return dict(ok=False, error='unknown action')
    mine = llmshare.me()
    own = sid in (mine.get('session'), mine.get('host_session'))
    held = [c for c in claims.of_session(sid) if c.get('project') == project]
    if not own and not held:
        return dict(ok=False, error="run_control controls this session or one holding a live claim in this project; for any other, "
                                    "the dashboard's Sessions card or localmodels pause --session ID")
    try:
        if action == 'pause': runs.pause_session(sid, mine.get('harness') if own else held[0]['harness'], why or '', dash.session_facts(sid)[1] | {project})
        elif action == 'resume': runs.resume_session(sid)
    except ValueError as e: return dict(ok=False, error=str(e))
    p = runs.session_paused(sid)
    return dict(ok=True, session=sid, paused=names.pause(p) if p else None,
                words=f"paused: {names.pause_words(p)} ({runs.resume_words(p)})" if p else 'not paused',
                claims=[claims.words(names.claim(c)) for c in claims.titled(claims.of_session(sid))])


def claims_view():
    """The claims tool: claims.view() with a line of words for each claim and refusal."""
    from . import claims
    v = claims.view()
    for c in v['here'] + [c for p in v['peers'] for c in p.get('claims') or []]: c['words'] = claims.words(c)
    for c in v['left']: c['words'] = claims.words(c, verb='worked in')
    for r in v['refusals']: r['words'] = claims.refusal_words(r)
    return dict(ok=True, **v, **({} if v['configured'] else {'note': 'no claims folder is set on this Mac (models.json "claims": {"dir": <folder>})'}))


def guide(section=None):
    try: text = open(GUIDE).read()
    except OSError: return dict(ok=False, error=f'{GUIDE} is missing')
    parts = re.split(r'\n(?=## )', text)
    if not section:
        now = next((p for p in parts if p.startswith('## Now')), parts[0])
        return dict(ok=True, now=now.strip(), sections=[p.split('\n', 1)[0][3:] for p in parts if p.startswith('## ')])
    hit = [p for p in parts if p.startswith('## ') and section.lower() in p.split('\n', 1)[0].lower()]
    # A section is the operational contract; never silently cut off its later recovery or peer-safety steps.
    return dict(ok=True, text='\n\n'.join(hit).strip()) if hit else dict(ok=False, error=f'no section like {section!r}')


def _inside(p, d):
    """Both paths resolved; let the filesystem decide whether differently spelled ancestors are the same directory."""
    if os.path.commonpath([p, d]) == d: return True
    try:
        while p != os.path.dirname(p):
            if os.path.samefile(p, d): return True
            p = os.path.dirname(p)
    except OSError: pass
    return False


class Project(NamedTuple):
    checkout: str
    main: str

    @property
    def namespace(self):
        return 'project-' + hashlib.sha256(os.fsencode(self.main)).hexdigest()[:32]


def _project(path):
    """A checkout (allowed files) and its main worktree (shared job identity). Outside Git, use only this directory."""
    path = os.path.realpath(path)
    try:
        def git(*args):
            return subprocess.check_output(['git', '-C', path, *args], stderr=subprocess.DEVNULL, timeout=5)
        checkout = os.path.realpath(os.fsdecode(git('rev-parse', '--show-toplevel')).rstrip('\n'))
        first = git('worktree', 'list', '--porcelain', '-z').split(b'\0\0', 1)[0].split(b'\0')
        if first[0].startswith(b'worktree ') and b'bare' not in first:
            return Project(checkout, os.path.realpath(os.fsdecode(first[0][9:])))
        return Project(checkout, checkout)
    except (OSError, subprocess.SubprocessError): return Project(path, path)


def _session_folder():
    return _project(os.environ.get('PWD') or os.getcwd())


def _root(folder=None, within=None):
    """The folder a job's agents may read: `folder` (default: the session's working folder), resolved. It must be
    inside the home folder and not the home folder itself (in any case), not in ~/Library, not under a dot-folder of the
    home folder (~/.ssh, ~/.aws, ~/.claude, ~/.config: keys, tokens, other sessions' records), and, for an MCP call,
    inside `within`, the session's own project folder. -> (root, None) or (None, why)."""
    root = os.path.realpath(os.path.expanduser(folder or os.environ.get('PWD') or os.getcwd()))
    home = os.path.realpath(os.path.expanduser('~'))
    if not os.path.isdir(root): return None, f'no folder {folder!r}'
    if _inside(home, root) or not _inside(root, home) or _inside(root, os.path.join(home, 'Library')):
        return None, f'{root} is not a project folder (it must be inside your home folder, not ~/Library)'
    if root[len(home) + 1:].split(os.sep)[0].startswith('.'):
        return None, f'{root} is under a dot-folder of the home folder ({root[len(home) + 1:].split(os.sep)[0]}): not a project folder'
    if within and not (_inside(root, within.checkout) or _inside(root, within.main)):
        return None, (f"{root} is outside this session's project folder ({within.checkout}): the MCP tools read only the session's own project "
                      '(from a terminal, localmodels ask --dir names any project folder)')
    return root, None


def start(kind, jobs, parallel=None, folder=None, read_files=True, within=None, run=None, phase=None, model=None, peers=None, submission_key=None, run_id=None,
          *, workflow=False, opportunistic=False, roles=None):
    """Submit a durable batch or start a detached ask. within scopes the root to the calling project.
    Return (job id, private folder) or raise ValueError before acknowledging submission."""
    root, err = _root(folder, within)
    if err: raise ValueError(err)
    scope = within or _project(root)
    project = whois.project_of(scope.main) or os.path.basename(scope.main)
    if kind == 'batch':
        return batches.submit(AGENTS, scope, root, project, jobs, parallel, read_files, run, phase, model, peers, submission_key, run_id,
                              workflow=workflow, opportunistic=opportunistic, roles=roles)
    for task in jobs: agent.validate_options(task)
    m, err = agent.loaded_model()
    if err: raise ValueError(err)
    d = agent.new_dir(os.path.join(AGENTS, scope.namespace), kind)
    jobs = agent.unique_labels([dict(j, label=j.get('label') or f'{kind}-{i + 1}') for i, j in enumerate(jobs)])
    json.dump(dict(project=project, project_root=scope.main, root=root, model=m['id'], parallel=parallel or 1, kind=kind, read_files=read_files, jobs=jobs, labels_assigned=True,
                   **({'run': str(run)[:80], 'phase': str(phase or 'all')[:60]} if run else {})),
              open(os.path.join(d, 'jobs.json'), 'w'), indent=1)
    py = shutil.which('python3') or sys.executable
    p = subprocess.Popen([py, os.path.join(HOME, 'bin', 'localmodels'), 'agent-run', d], cwd=root, start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=open(os.path.join(d, 'run.log'), 'w'), stderr=subprocess.STDOUT)
    json.dump(dict(pid=p.pid, started=time.time()), open(os.path.join(d, 'runner.json'), 'w'))
    return f'{scope.namespace}/{os.path.basename(d)}', d


def job_status(job, label=None, results=False, cap=200_000, within=None, after=0, limit=100, retry_failed=False):
    missing = dict(ok=False, error=f'no job {job!r} in this project')
    durable = batches.locate(AGENTS, job, within)
    if durable:
        try:
            if retry_failed: return dict(ok=True, job=job, retried=batches.retry(durable))
            return batches.page(durable, label, results, after, limit, cap)
        except (ValueError, TypeError) as e: return dict(ok=False, error=str(e))
    if retry_failed: return dict(ok=False, error='retry requires a durable batch in this project')
    match = re.fullmatch(r'([A-Za-z0-9._-]+)/(\d{8}-\d{6}-(?:ask|batch)(?:-\d+)?)', job or '')
    if not match or match[1] in ('.', '..'): return missing
    if within:
        legacy = llmshare._safe(whois.project_of(within.main) or os.path.basename(within.main))
        if match[1] not in (within.namespace, legacy): return missing
    d = os.path.join(os.path.realpath(AGENTS), *match.groups())
    if os.path.realpath(d) != d or not os.path.isdir(d): return missing
    try:
        with os.scandir(d) as files:
            if any(f.is_symlink() for f in files): return missing
        with open(os.path.join(d, 'jobs.json')) as f: spec = json.load(f)
    except (OSError, ValueError): return missing
    if not isinstance(spec, dict) or not isinstance(spec.get('jobs'), list): return missing
    if within:
        saved = spec.get('project_root')
        if saved is None:
            root = spec.get('root')
            if not isinstance(root, str) or not os.path.isabs(root) or not os.path.isdir(root): return missing
            saved = _project(root).main
        try:
            if not isinstance(saved, str) or not os.path.isabs(saved) or not os.path.samefile(saved, within.main): return missing
        except (OSError, ValueError): return missing
    b = dash.batch(d) or {}
    out = dict(ok=True, job=job, done=b.get('done', 0), of=len(spec.get('jobs', [])), running=[(x['job'], x.get('step')) for x in b.get('now', [])])
    finished = os.path.exists(os.path.join(d, 'summary.json'))
    out['finished'] = finished
    if not finished:
        try:
            with open(os.path.join(d, 'run.log'), 'rb') as f:
                f.seek(max(0, f.seek(0, os.SEEK_END) - 2400))
                tail = f.read().decode('utf-8', 'replace')[-600:]
        except OSError: tail = ''
        try: runner = json.load(open(os.path.join(d, 'runner.json')))
        except (OSError, ValueError): runner = {}
        if runner.get('pid') and not llmshare._alive(runner['pid']):
            out['problem'] = 'the runner is gone without finishing' + (f': {tail}' if tail else '')
        elif tail and 'Traceback' in tail: out['problem'] = tail
    rows, size = [], 0
    labels = [j.get('label') for j in spec['jobs'] if isinstance(j, dict)]
    if not spec.get('labels_assigned'):
        # Older detached runners normalized the specification a second time. Their plan names the actual files.
        try:
            with open(os.path.join(d, 'plan.json')) as f: plan = json.load(f)
            if isinstance(plan, dict) and isinstance(plan.get('jobs'), list): labels = plan['jobs']
        except (OSError, ValueError): pass
    labels = [s for s in labels if isinstance(s, str) and agent.label(s) == s]
    copies = collections.Counter(s.lower() for s in labels)
    for s in labels:
        if label and s != label: continue
        if copies[s.lower()] > 1 or s.lower() in agent.JOB_FILES:
            rows.append(dict(label=s, ok=False, error='the original batch reused this filename; its result is ambiguous'))
            continue
        try:
            with open(os.path.join(d, s + '.json')) as f: r = json.load(f)
        except (OSError, ValueError):
            if finished or label: rows.append(dict(label=s, ok=False, error='no result'))
            continue
        u = r.get('usage') or {}
        line = dict(label=s, ok=r.get('ok'), seconds=r.get('seconds'), error=r.get('error'),
                    answer_chars=len(r.get('answer') or ''), result_chars=len(json.dumps(r.get('result'))) if r.get('result') is not None else 0,
                    **({'empty_answers': u['empty']} if u.get('empty') else {}), **({'retries': u['retries']} if u.get('retries') else {}))
        if r.get('cut'): line['cut'] = True
        if results or label:
            if label: line.update(usage=u, profile=r.get('profile'))
            ans, res = r.get('answer') or '', r.get('result')
            if r.get('partial_answer'):
                if label: line['partial_answer'] = r['partial_answer']
                else: line['note'] = 'partial answer available by label'
            if not label and len(ans) > 6000:
                ans, line['note'] = ans[:6000], 'truncated; ask for this label alone'
            if size + len(ans) + (len(json.dumps(res)) if res is not None else 0) > cap and not label: line['note'] = 'left out: the reply is full; ask for this label alone'
            else:
                line.update(answer=ans or None, result=res); size += len(ans) + (len(json.dumps(res)) if res is not None else 0)
        rows.append({k: v for k, v in line.items() if k in ('ok', 'result') or v not in (None, '', 0)})
    if rows: out['results' if (results or label) else 'jobs'] = rows
    return out


def name_project(shown, formerly=(), private=None):
    """The `name` tool: this session's project (its folder) and the names it lists show as `shown` on every screen."""
    from . import names, whois
    shown = llmshare.clean(shown, 80)
    if not shown: return dict(ok=False, error='name: a non-empty name is required')
    folder = whois.project_of(os.path.realpath(os.environ.get('PWD') or os.getcwd()))
    seen = [x for x in dict.fromkeys([folder] + [llmshare.clean(f, 120) for f in formerly or []]) if x and x != shown]
    for raw in seen: names.set_project(raw, shown)
    if private is not None: names.set_private(shown, bool(private))
    return dict(ok=True, project=shown, shown_for=seen, private=names.private(shown),
                note='every screen shows it now, past requests included; batches are named by X-Run, jobs by the phase in X-Step')


def call(name, a):
    a = a or {}
    if name == 'run_control':
        scope = _session_folder()
        project = whois.project_of(scope.main) or os.path.basename(scope.main)
        rid, action = a.get('run_id'), a.get('action', 'inspect')
        if a.get('session') is not None:
            if rid is not None: return dict(ok=False, error='run_id or session, not both')
            return session_control(a.get('session'), action, a.get('why'), project)
        try:
            runs.resolve(rid, project, namespace=scope.namespace)
            if action == 'pause': runs.pause(project, why=a.get('why'), run_id=rid)
            elif action == 'resume': runs.resume(project, run_id=rid)
            elif action != 'inspect': raise ValueError('unknown action')
            return dict(ok=True, **runs.inspect(rid, project))
        except ValueError as e: return dict(ok=False, error=str(e))
    if name == 'status': return status()
    if name == 'claims': return claims_view()
    if name == 'guide': return guide(a.get('section'))
    if name == 'swap_check':
        models = a.get('models') or [r['id'] for r in llmshare.loaded(fresh=True)]
        why = llmshare.swap_blockers(models)
        return dict(ok=True, models=models, blockers=why, safe=not why)
    if name == 'job_status':
        return job_status(str(a.get('job') or ''), a.get('label'), bool(a.get('results')), within=_session_folder(),
                          after=a.get('after', 0), limit=a.get('limit', 100), retry_failed=a.get('retry_failed', False))
    if name == 'name': return name_project(a.get('name'), a.get('formerly') or [], a.get('private'))
    if name in ('search_project', 'verify_citation'):
        from . import retrieval
        scope = _session_folder()
        root, err = _root(a.get('folder'), within=scope)
        if err: return dict(ok=False, error=err)
        try:
            if name == 'verify_citation': return retrieval.verify(root, a.get('citation'))
            return retrieval.search(root, a.get('query'), limit=a.get('limit', 5), model=a.get('model'), peers=a.get('peers'),
                                    project=whois.project_of(scope.main) or os.path.basename(scope.main))
        except (OSError, ValueError, TypeError) as e: return dict(ok=False, error=str(e))
    if name in ('ask', 'batch', 'workflow'):
        workflow = name == 'workflow'
        if name == 'ask' and 'reuse' in a:
            return dict(ok=False, error='reuse requires a pinned durable batch')
        if workflow and 'jobs' in a or name == 'batch' and 'stages' in a:
            return dict(ok=False, error='use workflow with stages or batch with jobs')
        if workflow: name = 'batch'
        if name == 'ask':
            jobs = [dict(label='ask', prompt=a.get('prompt', ''), schema=a.get('schema'), max_turns=a.get('max_turns') or 16,
                         **({'max_tokens': int(a['max_tokens'])} if a.get('max_tokens') else {}), **{k: a[k] for k in (*TASK_OPTIONS, 'think') if k in a})]
        else:
            jobs = a.get('stages' if workflow else 'jobs')
            if not isinstance(jobs, list) or not jobs: return dict(ok=False, error='expected a nonempty list of stages or jobs')
        scope = _session_folder()
        try: job, d = start(name, jobs, a.get('parallel'), a.get('folder'), a.get('read_files', True), within=scope,
                                run=a.get('run') if name == 'batch' else None, phase=a.get('phase'), model=a.get('model'), peers=a.get('peers'),
                                submission_key=batches.submission_key(a) if name == 'batch' else None, run_id=a.get('run_id'),
                                workflow=workflow, roles=a.get('roles') if workflow else None, opportunistic=a.get('opportunistic', False))
        except batches.SubmissionConflict as e: return dict(ok=False, status=409, error=str(e))
        except (ValueError, TypeError) as e: return dict(ok=False, error=str(e))
        if name == 'batch': return dict(ok=True, job=job, run_id=batches.identity(d), jobs=len(jobs), note='follow it with job_status')
        t0, wait = time.time(), int(a.get('wait_seconds') if a.get('wait_seconds') is not None else 120)
        while time.time() - t0 < wait:
            if os.path.exists(os.path.join(d, 'summary.json')): break
            time.sleep(1)
        st = job_status(job, label='ask', within=scope)
        if st.get('finished'):
            r = (st.get('results') or [{}])[0]
            return dict(ok=bool(r.get('ok')), job=job, answer=r.get('answer'), result=r.get('result'), error=r.get('error'),
                        seconds=r.get('seconds'), usage=r.get('usage'), profile=r.get('profile'),
                        **{key: r[key] for key in ('cut', 'partial_answer') if key in r})
        return dict(ok=True, job=job, running=True, note=f'still working after {wait} s: follow it with job_status', problem=st.get('problem'))
    raise KeyError(f'unknown tool {name}')


# ---------------------------------------------------------------- the job runner (its own process)
def run_folder(d):
    """Run the jobs a folder describes (jobs.json), as one batch (or one ask) through the hub."""
    if os.path.isfile(os.path.join(d, batches.DB)): return batches.run(d)
    spec = json.load(open(os.path.join(d, 'jobs.json')))
    files = agent.Files([spec['root']], where=f"the {spec['project']} project's folder")
    defs = (lambda job: files.defs()) if spec.get('read_files', True) else (lambda job: [])
    kind = 'ask' if spec.get('kind') == 'ask' else 'batch'
    summary, _, _ = agent.batch(spec['jobs'], spec['model'], defs, lambda n, a, job: files.call(n, a), spec['project'],
                                spec.get('parallel', 1), out_dir=d, quiet=True, kind=kind,
                                run=spec.get('run'), phase=spec.get('phase'), labels_assigned=spec.get('labels_assigned', False))
    print(f"{summary['ok']} of {summary['jobs']} ok in {summary['seconds']} s")
    return 0 if summary['ok'] == summary['jobs'] else 1


# ---------------------------------------------------------------- MCP over stdio
_out = threading.Lock()


def send(msg):
    with _out:
        sys.stdout.write(json.dumps(msg) + '\n'); sys.stdout.flush()


def _handle(mid, method, params):
    try:
        if method == 'initialize':
            pv = params.get('protocolVersion')
            result = {'protocolVersion': pv if isinstance(pv, str) and pv else '2025-06-18', 'capabilities': {'tools': {'listChanged': False}},
                      'serverInfo': {'name': 'local-models', 'version': VERSION}, 'instructions': INSTRUCTIONS}
        elif method == 'ping': result = {}
        elif method == 'tools/list': result = {'tools': TOOLS}
        elif method == 'tools/call':
            out = call(params.get('name'), params.get('arguments'))
            bad = isinstance(out, dict) and out.get('ok') is False
            result = {'content': [{'type': 'text', 'text': json.dumps(out, indent=1, default=str)}], 'isError': bad}
        else:
            send({'jsonrpc': '2.0', 'id': mid, 'error': {'code': -32601, 'message': f'no method {method}'}}); return
        send({'jsonrpc': '2.0', 'id': mid, 'result': result})
    except Exception as e:                                     # a broken tool never takes the server down
        print(traceback.format_exc(), file=sys.stderr)
        from . import errors; errors.record(f'mcp {method}', e, source='mcp')
        send({'jsonrpc': '2.0', 'id': mid, 'result': {'content': [{'type': 'text', 'text': f'error: {e}'}], 'isError': True}})


def main():
    pool = cf.ThreadPoolExecutor(max_workers=8)
    for line in sys.stdin:
        line = line.strip()
        if not line: continue
        try: msg = json.loads(line)
        except ValueError:
            send({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': 'parse error'}}); continue
        if not isinstance(msg, dict): continue
        mid, method, params = msg.get('id'), msg.get('method'), msg.get('params') or {}
        if mid is None: continue                                   # a notification: nothing to answer
        if not isinstance(params, dict): params = {}
        if method in ('initialize', 'ping', 'tools/list'): _handle(mid, method, params)   # at once, in order
        else: pool.submit(_handle, mid, method, params)            # a tool call: in a thread, so a long ask blocks nothing
    pool.shutdown(wait=False)
    return 0
