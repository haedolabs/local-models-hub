#!/usr/bin/env python3
"""Claims (localmodels/claims.py), the harness of a coding session (llmshare.me), and session pauses (runs.py), tested in a
sandbox with fake claim files: nothing read while no folder is set; liveness by the TTL, the process and its start time;
torn and odd files; the parse cache; matching a request to a claim; names and screenshot mode; refusals; each peer's
claims kept apart; each session by its title where the hub knows it; and pausing one session's requests from the CLI,
the MCP tool, and the records the gateway reads.
It never reads a claim file of this Mac. `localmodels check` runs it; so can you: python3 tests/test_claims.py
"""
import contextlib, io, json, os, pathlib, sqlite3, subprocess, sys, time
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _sandbox  # noqa: E402  (first: the state folder points into a temporary folder)
from localmodels import claims, cli, dash, llmshare, mcp_server, names, peers, runs, sessions, web, whois

ok = []
BOX = _sandbox.BOX
PROJECTS = os.path.join(BOX, 'Projects')


def folder(*parts):
    path = os.path.join(PROJECTS, *parts)
    os.makedirs(path, exist_ok=True)
    return os.path.realpath(path)


APP, TREE, SECRET = folder('acme', 'app'), folder('.worktrees', 'app', 'feature'), folder('secret')
FOLDER = os.path.join(BOX, 'claims')
REFUSALS = os.path.join(BOX, 'refusals.jsonl')
NOW = time.time()


def t(name, good, note=''):
    ok.append(bool(good)); print(f"  {'ok  ' if good else 'FAIL'} {name}" + (f': {note}' if note else ''))


def configure(**c):
    """models.json: the repo's defaults, with the claims setting given (none: unset)."""
    d = json.load(open(llmshare.MODELS_DEFAULT))
    if c: d['claims'] = c
    llmshare._write(llmshare.MODELS, d)
    llmshare._conf['mtime'] = None                     # read again, however close in time the last write was
    claims.current(fresh=True)


@contextlib.contextmanager
def quiet_mac(marks=()):
    """dash.users without this Mac's own programs: the given inflight marks only, no lease, LM Studio idle."""
    with patch.object(llmshare, 'inflight', return_value=list(marks)), patch.object(llmshare, 'leases', return_value=[]), \
            patch.object(dash, 'gateway_pids', return_value=set()), patch.object(whois, 'clients_of', return_value={}), \
            patch.object(dash, 'lmstudio', return_value=dict(models=[], families=[], server='on')):
        dash._cache.clear()
        yield


def lstart(pid):
    return subprocess.run(['/bin/ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()


def put(name, rec, age=0.0, raw=None):
    path = os.path.join(FOLDER, name + '.json')
    with open(path, 'w') as f: f.write(raw if raw is not None else json.dumps(rec))
    os.utime(path, (NOW - age, NOW - age))
    return path


def capture(fn, *a):
    out = io.StringIO()
    with contextlib.redirect_stdout(out): code = fn(*a)
    return code, out.getvalue()


def main():
    me = os.getpid()
    dead = subprocess.Popen([sys.executable, '-c', 'pass']); dead.wait()

    print('the harness of a coding session (llmshare.me), the innermost first')
    t('none: {}', llmshare.me({}) == {})
    t('Claude Code: its session and the desktop app\'s', llmshare.me({'CLAUDE_CODE_SESSION_ID': 'c1', 'CLAUDE_CODE_HOST_SESSION_ID': 'h1'})
      == dict(harness='claude-code', session='c1', host_session='h1'))
    t('the desktop app\'s ID alone is still Claude Code', llmshare.me({'CLAUDE_CODE_HOST_SESSION_ID': 'h1'}) == dict(harness='claude-code', host_session='h1'))
    t('Codex started inside Claude Code is Codex, with no Claude Code host', llmshare.me({'CODEX_THREAD_ID': 'x1', 'CLAUDE_CODE_SESSION_ID': 'c1',
                                                                                         'CLAUDE_CODE_HOST_SESSION_ID': 'h1'}) == dict(harness='codex', session='x1'))
    t('OpenCode', llmshare.me({'OPENCODE_SESSION_ID': 'ses_1'}) == dict(harness='opencode', session='ses_1'))
    t('Kimi: its code session first, then its session', llmshare.me({'KIMI_SESSION_ID': 'k2'}) == dict(harness='kimi', session='k2')
      and llmshare.me({'KIMI_CODE_SESSION_ID': 'k1', 'KIMI_SESSION_ID': 'k2'})['session'] == 'k1')
    t('Antigravity: the root conversation before the conversation', llmshare.me({'ANTIGRAVITY_CONVERSATION_ID': 'a2', 'ANTIGRAVITY_ROOT_CONVERSATION_ID': 'a1'})
      == dict(harness='antigravity', session='a1'))
    t('an empty variable is not a session', llmshare.me({'CODEX_THREAD_ID': '', 'OPENCODE_SESSION_ID': 'ses_2'})['harness'] == 'opencode')
    whois._cache.clear()
    with patch.object(whois, 'args_env', return_value=(['codex'], {'CODEX_THREAD_ID': 'thread-9'})), patch.object(whois, 'cwd_of', return_value=APP):
        who = whois.identity(987001)
    t('whois.identity carries the harness with the session', who.get('harness') == 'codex' and who.get('session') == 'thread-9' and who.get('project') == 'acme', who)
    t('a session is named by its harness, an older record by its ID', sessions.source_of('x', harness='codex') == 'Codex'
      and sessions.source_of('ses_1') == 'OpenCode' and sessions.source_of('c1') == 'Claude Code' and sessions.source_of('pid4', harness='shell') == 'shell')
    by = sessions.by_source([dict(source='Codex'), dict(source='Claude Code')])
    t('by_source keeps Claude Code and OpenCode, empty or not, then any other client', list(by) == ['Claude Code', 'OpenCode', 'Codex'] and not by['OpenCode'], by)
    t('a session whose harness keeps no record the hub reads has no title to look up', sessions.root_title('x1', harness='kimi') == ('x1', None))

    print('claims: nothing read while no folder is set')
    os.makedirs(FOLDER, exist_ok=True)
    put('codex-early', dict(harness='codex', session='early', repo=APP, top=APP, pid=me))
    configure()
    t('no setting: no folder, no claim, nothing shown', claims.settings()[0] is None and claims.current(fresh=True) == [] and claims.load() == []
      and claims.view()['configured'] is False and claims.view()['here'] == [])
    for bad in ('x', {'dir': ''}, {'dir': 3}, {'dir': FOLDER, 'ttl_hours': 0}, {'dir': FOLDER, 'refusals': ''}):
        try: llmshare.validate(dict(json.load(open(llmshare.MODELS_DEFAULT)), claims=bad)); good = False
        except ValueError: good = True
        t('a bad claims setting is refused', good, bad)
    llmshare.validate(dict(json.load(open(llmshare.MODELS_DEFAULT)), claims={'dir': FOLDER, 'ttl_hours': 2.5, 'refusals': REFUSALS}))
    os.remove(os.path.join(FOLDER, 'codex-early.json'))

    print('claims: liveness, torn files, the cache')
    put('codex-live', dict(schema=1, harness='codex', session='thread-1', repo=APP, top=APP, branch='main', since=NOW - 600, task='tidy the parser',
                           model='gpt-5.5', pid=me, pid_started=lstart(me), release='tool end --path ' + APP + ' --harness codex --session thread-1'), age=30)
    put('claude-tree', dict(harness='claude-code', session='claude-1', repo=APP, top=TREE, branch='feature', since=NOW - 300, pid=me, pid_started='',
                            superseded=dict(by='Codex session thread-1', reason='the other session is done', at=NOW - 60)), age=10)
    put('shell-secret', dict(harness='shell', session=f'pid{me}', repo=SECRET, top=SECRET, branch='main', since=NOW - 50, task='private words', pid=me,
                             pid_started=lstart(me), release='tool end --path ' + SECRET), age=5)
    put('dead', dict(harness='opencode', session='ses_dead', repo=APP, top=APP, pid=dead.pid, release='tool end --path ' + APP + ' --session ses_dead'), age=100)
    put('reused', dict(harness='kimi', session='k-old', repo=APP, top=APP, pid=me, pid_started='Mon Jan  1 00:00:00 2001'), age=100)
    put('expired', dict(harness='antigravity', session='ag-1', repo=APP, top=APP, pid=me, pid_started=lstart(me)), age=5 * 3600)
    put('torn', None, raw='{"harness": "codex", "sess')
    put('list', None, raw='[1, 2]')
    put('odd', dict(harness='codex', session='odd-1', repo=APP, top=APP, pid='123', since='yesterday', superseded='x', schema='one', task=['x']))
    configure(dir=FOLDER, refusals=REFUSALS)
    all_ = claims.load()
    ids = {c['id'] for c in all_}
    t('a torn file and one that is not an object are left out; the rest are read', ids == {'codex-live', 'claude-tree', 'shell-secret', 'dead', 'reused', 'expired', 'odd'}, ids)
    odd = next(c for c in all_ if c['id'] == 'odd')
    t('an odd field drops alone: the claim is still read', odd['pid'] is None and odd['since'] is None and odd['superseded'] is None and odd['schema'] == 1
      and odd['task'] is None and odd['session'] == 'odd-1', odd)
    put('huge', None, raw='{"harness": "codex", "session": "huge-1", "repo": %s, "top": %s, "pid": %d, "since": Infinity, "superseded": {"by": "x", "at": NaN}}'
        % (json.dumps(APP), json.dumps(APP), 2 ** 80))
    huge = next((c for c in claims.load() if c['id'] == 'huge'), None)
    t('a pid past any process ID, and a NaN or infinite time, drop alone', huge and huge['pid'] is None and huge['since'] is None
      and huge['superseded']['at'] is None and claims.words(huge, now=NOW).startswith('Codex session huge-1'), huge)
    t('the live claims still read with it on file', {c['id'] for c in claims.current(fresh=True)} == {'codex-live', 'claude-tree', 'shell-secret'})
    os.remove(os.path.join(FOLDER, 'huge.json'))
    live = {c['id'] for c in claims.current(fresh=True)}
    t('live: modified within the TTL, its process running and started when the claim says (none said: running is enough)',
      live == {'codex-live', 'claude-tree', 'shell-secret'}, live)
    c = next(x for x in claims.current() if x['id'] == 'codex-live')
    t('a claim as the hub keeps it: project from its main checkout, the checkout below the projects folder, last activity its mtime',
      c['project'] == 'acme' and c['checkout'] == 'acme/app' and c['worktree'] is None and abs(c['last'] - (NOW - 30)) < 1 and c['client'] == 'Codex', c)
    w = next(x for x in claims.current() if x['id'] == 'claude-tree')
    t('a worktree claim: its project is its repository\'s, its worktree named', w['project'] == 'acme' and w['worktree'] == 'feature' and w['top'] == TREE, w)
    configure(dir=FOLDER, ttl_hours=0.005, refusals=REFUSALS)
    t('the TTL comes from the setting', claims.settings()[1] == 0.005 * 3600)
    t('a shorter ttl_hours: a claim quiet longer is not live', {x['id'] for x in claims.current(fresh=True)} == {'shell-secret', 'claude-tree'},
      {x['id'] for x in claims.current()})
    configure(dir=FOLDER, refusals=REFUSALS)
    parsed = []
    real = claims._claim
    with patch.object(claims, '_claim', side_effect=lambda *a: parsed.append(a[1]) or real(*a)):
        claims.load(); n0 = len(parsed)
        claims.load(); n1 = len(parsed)
        put('codex-live', dict(json.load(open(os.path.join(FOLDER, 'codex-live.json'))), task='tidy the lexer'), age=20)
        claims.load(); n2 = len(parsed)
    t('a file is parsed again only when it changed (mtime and size)', n0 == 0 and n1 == 0 and n2 == 1, (n0, n1, n2))
    before = next(x for x in claims.load() if x['id'] == 'codex-live')
    put('codex-live', None, raw='{"schema": 1, "harness": "codex", "sess', age=5)
    after = next((x for x in claims.load() if x['id'] == 'codex-live'), None)
    t('caught mid-write: the last good reading stays, with the new activity time', after and after['task'] == 'tidy the lexer' and after['last'] > before['last'], after)
    put('codex-live', dict(schema=1, harness='codex', session='thread-1', repo=APP, top=APP, branch='main', since=NOW - 600, task='tidy the parser',
                           model='gpt-5.5', pid=me, pid_started=lstart(me), release='tool end --path ' + APP + ' --harness codex --session thread-1'), age=3)
    t('a later schema is read as far as its fields go', claims._claim(dict(schema=3, harness='codex', session='s', top=APP, extra=1), 'x/y.json', NOW)['schema'] == 3)

    print('claims: the files each session holds, and its turn (schema 2)')
    two = claims._claim(dict(schema=2, harness='claude-code', session='s2', repo=APP, top=APP, files=['a.py', 'src/', 7, '/etc/hosts', '', '../up', 'a/../b'] + [f'f{i}' for i in range(300)],
                             turn='working', turn_at=NOW - 30), 'x/two.json', NOW)
    t('its files: an odd entry drops alone (not text, absolute, empty, reaching above the top); FILES_KEPT kept, all counted',
      two['files'][:3] == ['a.py', 'src/', 'f0'] and len(two['files']) == claims.FILES_KEPT and two['files_count'] == 302
      and two['turn'] == 'working' and two['turn_at'] == NOW - 30, (two['files'][:4], two['files_count']))
    t('more files than kept: the count of all of them', claims.held_words(two) == 'holds 302 files: a.py, src/, f0 and 299 more', claims.held_words(two))
    odd = claims._claim(dict(schema=2, harness='codex', session='s3', top=APP, files=['\ud800x.py'], task='\udfff'), 'x/odd.json', NOW)
    said = claims.words(dict(odd, last=NOW), now=NOW)
    t('half a surrogate pair, in a file name or a task, prints', '\ufffdx.py' in said and said.encode('utf-8') and odd['task'] == '\ufffd', said)
    with patch.object(claims, 'current', return_value=[dict(two, title=None)]), patch.object(claims, 'titled', side_effect=lambda cs: cs), \
            patch.object(names, 'presenting', return_value=False), patch.object(names, 'private', return_value=False):
        sent = claims.for_peer()[0]
    t('a peer report carries PEER_FILES of a claim\'s files and the count of all', len(sent['files']) == claims.PEER_FILES and sent['files_count'] == 302
      and claims.held_words(claims._peer_claim(sent)) == 'holds 302 files: a.py, src/, f0 and 299 more', (len(sent['files']), sent['files_count']))
    old = claims._claim(dict(harness='codex', session='s1', top=APP, files='a.py', turn='busy', turn_at=NOW), 'x/old.json', NOW)
    t('schema 1, or files that are not a list, or a turn it does not know: none of them', old['schema'] == 1 and old['files'] is None and old['turn'] is None
      and old['turn_at'] is None, old)
    line = claims.words(dict(two, files=['a.py', 'b.py'], files_count=2, client='Claude Code', since=NOW - 60, last=NOW, checkout='acme/app'), now=NOW)
    t('in words: in a turn, and the files it holds', ', in a turn; holds 2 files: a.py, b.py' in line, line)
    t('more than three: the first three and how many more; none: holds no files; none listed: nothing said',
      claims.held_words(dict(files=['a', 'b', 'c', 'd', 'e'])) == 'holds 5 files: a, b, c and 2 more' and claims.held_words(dict(files=[])) == 'holds no files'
      and claims.held_words(dict(files=None)) == '' and 'holds' not in claims.words(dict(old, last=NOW), now=NOW))
    t('a claim no longer live is not in a turn and holds nothing, whatever it last said',
      'in a turn' not in claims.words(dict(two, last=NOW), now=NOW, verb='worked in') and 'holds' not in claims.words(dict(two, last=NOW), now=NOW, verb='worked in'))
    t('more entries than read: the count is marked as a floor', claims.held_words(claims._claim(dict(schema=2, harness='codex', session='m', top=APP,
      files=[f'g{i}' for i in range(claims.FILES_READ + 5)]), 'x/m.json', NOW)) == f'holds {claims.FILES_READ}+ files: g0, g1, g2 and {claims.FILES_READ - 3}+ more')
    big = [dict(two, id=f'b{i}', session=f'b{i}', files=['\u00e9' * 1000] * claims.PEER_FILES, files_count=900, title=None) for i in range(40)]
    fit = claims.within(big, claims.PEER_BYTES)
    t('a peer report stays within its byte budget: file names go first, each claim keeps its count',
      len(json.dumps(fit)) <= claims.PEER_BYTES and len(fit) == 40 and any(r['files'] == [] for r in fit)
      and claims.held_words(next(r for r in fit if r['files'] == [])) == 'holds 900 files', len(json.dumps(fit, ensure_ascii=False).encode()))
    shot = {'looks': 0}

    def key():
        shot['looks'] += 1
        return 'before' if shot['looks'] == 1 else 'after'
    with patch.object(claims, 'current', return_value=[dict(two, title='Mine')]), patch.object(claims, 'titled', side_effect=lambda cs: cs), \
            patch.object(names, 'presenting', side_effect=lambda: {'keep': []} if shot['looks'] > 1 else None), \
            patch.object(names, 'private', return_value=False), patch.object(names, 'screen_key', side_effect=key):
        late = claims.for_peer()[0]
    t('screenshot mode turned on while a peer report is built: built again, hidden', late['files'] is None and late['title'] is None, late)
    cut = claims.within([dict(r, task='x' * 200, title='Mine', superseded=dict(by='Codex session a', title='Theirs')) for r in big], 2000)
    t('and past that, the least recently active claims; then no claim keeps a session title', 0 < len(cut) < 40
      and all(r['title'] is None and r['superseded']['title'] is None for r in cut), len(cut))
    t('the budget counts the JSON as the gateway sends it (non-ASCII escaped)', len(json.dumps(fit)) <= claims.PEER_BYTES, len(json.dumps(fit)))
    t('a list whose entries read were all odd, and more past them: not "no files"',
      claims.held_words(dict(files=[], files_count=0, files_more=True)) == 'holds files past what was read')
    rows = claims.attach([], [dict(two, id='c1', session='s9', client='Codex', project='acme', title=None, model=None, last=NOW - 1, turn='idle')], now=NOW)
    t('a session known only from its claims: working while a claim is in a turn, not by its last activity', rows and rows[0]['working'] is False, rows)
    idle, busy = dict(two, id='idle', turn='idle', last=NOW, superseded=None), dict(two, id='busy', turn='working', last=NOW - 100, superseded=None)
    t('two sessions in one checkout: the one in a turn stands for it', claims.holding(APP, [idle, busy])['id'] == 'busy')
    with patch.object(names, 'private', lambda p: p == 'secret'):
        t('a private project\'s files are hidden, as its other free text is', names.claim(dict(two, project='secret'))['files'] is None
          and names.claim(two, hide=True)['files'] is None and names.claim(two)['files'] == two['files'])
    sent = claims._peer_claim(dict(harness='codex', session='p', files=['x.py', 3], files_count=True, turn='idle', turn_at=NOW))
    t('a peer\'s claim keeps its files and turn, each checked', sent['files'] == ['x.py'] and sent['files_count'] == 1 and sent['turn'] == 'idle' and sent['turn_at'] == NOW
      and {'files', 'turn', 'turn_at'} <= set(claims.PEER_FIELDS), sent)

    print('claims: which session and checkout a request belongs to')
    cs = claims.current(fresh=True)
    m, how = claims.match('codex', 'thread-1', None, cs)
    t('by its harness and session first', how == 'session' and m['id'] == 'codex-live', (how, m and m['id']))
    t('the same ID under another harness is not that session', claims.match('kimi', 'thread-1', None, cs) == (None, None))
    m, how = claims.match(None, 'thread-1', None, cs)
    t('a request whose harness is unknown matches on the session', how == 'session' and m['id'] == 'codex-live')
    m, how = claims.match(None, 'unknown', os.path.join(TREE, 'src'), cs)
    t('else by the checkout its folder is in', how == 'checkout' and m['id'] == 'claude-tree', (how, m and m['id']))
    m, how = claims.match(None, None, os.path.join(APP, 'lib'), cs)
    t('in the main checkout: the claim on it', how == 'checkout' and m['id'] == 'codex-live', (how, m and m['id']))
    t('outside every claimed checkout: none', claims.match(None, 'nobody', BOX, cs) == (None, None))
    rows = claims.attach([dict(id='claude-1', host='h1', source='Claude Code', project='acme', title='a title', working=True, last=NOW, subagents=0, workflows=[])], cs, NOW)
    t('a listed session gets its claims; a session listed nowhere gets a row from its claims',
      rows[0]['claims'][0]['id'] == 'claude-tree' and {r['id'] for r in rows} == {'claude-1', 'thread-1', f'pid{me}'}
      and next(r for r in rows if r['id'] == 'thread-1')['source'] == 'Codex' and next(r for r in rows if r['id'] == 'thread-1').get('from_claims'), rows)

    print('claims: names, private projects and screenshot mode')
    names.set_private('secret', True)
    v = claims.view()
    sec = next(c for c in v['here'] if c['session'] == f'pid{me}')
    pub = next(c for c in v['here'] if c['session'] == 'thread-1')
    t("a private project's claim: no task, checkout, branch or release command", sec['task'] is None and sec['checkout'] is None and sec['release'] is None
      and sec['branch'] is None, sec)
    t('another project\'s claim shows them', pub['task'] == 'tidy the parser' and pub['release'].startswith('tool end') and pub['branch'] == 'main', pub)
    t('a claim shown beside a private project hides them too', names.claim(pub, hide=True)['task'] is None)
    names.set_present(5, ['acme'])
    pub = next(c for c in claims.view()['here'] if c['session'] == 'thread-1')
    t('screenshot mode hides every claim\'s free text, as it hides session titles', pub['task'] is None and pub['release'] is None
      and pub['checkout'] is None and next(c for c in claims.view()['here'] if c['session'] == 'claude-1')['superseded']['reason'] is None, pub)
    names.present_off()
    t('a claim\'s line for a terminal', claims.words(next(c for c in claims.current() if c['session'] == 'thread-1'), now=NOW).startswith(
        'Codex session thread-1 (gpt-5.5) works in acme/app (main checkout), branch main, since'), claims.words(next(c for c in claims.current() if c['session'] == 'thread-1')))
    view = claims.view()
    t('the claims no longer live are listed apart, with their release commands', {c['session'] for c in view['left']} >= {'ses_dead', 'k-old', 'ag-1'}
      and not {c['session'] for c in view['left']} & {'thread-1', 'claude-1'} and any(c.get('release') for c in view['left']), [c['session'] for c in view['left']])
    t('a claim no longer live holds nothing in the data either: no files, no turn', all(c['files'] is None and c['turn'] is None for c in view['left']))

    print('claims: refusals')
    with open(REFUSALS, 'w') as f:
        f.write(json.dumps(dict(at=NOW - 7200, harness='codex', session='old', repo=APP, top=APP, why='held')) + '\n')
        f.write(json.dumps(dict(at=NOW - 60, harness='kimi', session='k-9', repo=APP, top=APP, why='held',
                                held_by=[dict(harness='codex', session='thread-1')])) + '\n')
        f.write('{"at": torn\n')
        f.write('{"at": Infinity, "harness": "codex", "session": "inf"}\n')
    r = claims.refusals()
    t('the last hour\'s refusals, newest first; an old, torn, or impossible line is left out', [x['session'] for x in r] == ['k-9'] and r[0]['held_by'][0]['client'] == 'Codex', r)
    t('a refusal in words', 'Kimi session k-9 refused in acme/app (main checkout): held by Codex session thread-1' in claims.refusal_words(r[0]), claims.refusal_words(r[0]))

    print('claims: each Mac apart')
    rep = claims.for_peer()
    t("this Mac's claims for a front: no process IDs; a private project's free text left out",
      rep and all('pid' not in c and 'pid_started' not in c for c in rep) and next(c for c in rep if c['session'] == f'pid{me}')['task'] is None
      and next(c for c in rep if c['session'] == 'thread-1')['task'] == 'tidy the parser', rep)
    names.set_present(5, ['acme'])
    rep = claims.for_peer()
    names.present_off()
    t("in screenshot mode the peer report carries no claim's free text, a kept project's included",
      rep and all(c['task'] is None and c['release'] is None and c['checkout'] is None and c['branch'] is None for c in rep), rep)
    real = llmshare.settings
    conf = dict(json.load(open(llmshare.MODELS_DEFAULT)), claims={'dir': FOLDER, 'refusals': REFUSALS}, peers={'studio': dict(url='http://192.168.213.9:1235'), 'mini': dict(url='http://192.168.213.10:1235')})
    llmshare.settings = lambda: conf
    try:
        L = peers.Link(); L.sync()
        s_, m_ = L.peers['studio'], L.peers['mini']
        s_.state, s_.report = 'up', dict(families={}, claims=[dict(harness='codex', client='Codex', session='far-1', project='acme', checkout='acme/app', branch='main',
                                                                   since=NOW - 30, last=NOW - 5, task='over there', release='tool end --path /x'),
                                                              dict(harness='codex', session='far-2', since='yesterday', last=float('inf'), task=['x'], superseded='x',
                                                                   project=7)])
        m_.state, m_.report = 'up', dict(families={})
        L.write()
        v = claims.view()
        st = next(p for p in v['peers'] if p['name'] == 'studio')
        mi = next(p for p in v['peers'] if p['name'] == 'mini')
        t("a peer's claims stay under that peer, never among this Mac's", st['claims'][0]['session'] == 'far-1' and all(c['session'] != 'far-1' for c in v['here']), v['peers'])
        odd_ = st['claims'][1]
        t("a peer's odd fields drop alone, as a file's do", (odd_['since'], odd_['last'], odd_['task'], odd_['superseded'], odd_['project']) == (None, None, None, None, '?')
          and all(claims.words(c) for c in st['claims']), odd_)
        t('a peer from before claims reports none: None, not an empty list', mi['claims'] is None, mi)
        code, out = capture(cli.claims_cmd)
        t('localmodels claims: here, the release command, the refusals, each peer apart', code == 0 and 'claims here: 3 live' in out and 'release: tool end --path ' + APP in out
          and 'refused in the last hour: 1' in out and 'peer studio: 2 live' in out and 'peer mini: no claims reported' in out and 'no longer live, still on file' in out, out)
    finally: llmshare.settings = real
    t('the peer report carries the claims', 'claims' in peers.report() and isinstance(peers.report()['claims'], list))

    print('claims: the rows of the screens')
    os.chdir(TREE)
    whois._cache.clear()
    marks = [dict(pid=me, project='acme', session='thread-1', harness='codex', state='answering', model='m', since=NOW),
             dict(pid=me, project='elsewhere', session='nobody', state='queued', model='m', since=NOW),
             dict(pid=0, project='acme', session='far-1', harness='codex', state='answering', model='m', since=NOW, **{'from': 'studio'})]
    with quiet_mac(marks):
        us = dash.users()
    by = {u['session']: u for u in us}
    t('a request matches its session\'s claim', (by['thread-1'].get('claim') or {}).get('session') == 'thread-1' and by['thread-1'].get('claim_match') == 'session'
      and by['thread-1'].get('session_source') == 'Codex', by.get('thread-1'))
    t('a request from a claimed checkout with no claim of its own: that checkout\'s claim', (by['nobody'].get('claim') or {}).get('session') == 'claude-1'
      and by['nobody'].get('claim_match') == 'checkout', by.get('nobody'))
    link_row = next((u for u in us if u.get('session') == 'far-1'), None)
    t("a front's request over the link is never matched to this Mac's claims", link_row and not link_row.get('claim'), link_row)
    listed = [dict(id='claude-1', host='h1', source='Claude Code', project='acme', title='t', working=False, last=NOW - 50, subagents=0, workflows=[])]
    with quiet_mac(), patch.object(sessions, 'recent', return_value=listed):
        cs_ = dash.recent_sessions()
        facts = dash.session_facts('claude-1')
    t('the recent sessions: claims attached, claim-only rows added', next(c for c in cs_ if c['id'] == 'claude-1')['claims'][0]['session'] == 'claude-1'
      and any(c['id'] == 'thread-1' and c['source'] == 'Codex' for c in cs_), [(c['id'], c['source']) for c in cs_])
    t('what this Mac knows of a session: its harness and projects', facts == ('claude-code', {'acme'}), facts)
    aged = [dict(listed[0], id=name, host=name, last=NOW - age, working=working) for name, age, working in
            (('stopped', 3600, False), ('lately', 300, False), ('busy', 0, True))]
    with quiet_mac(), patch.object(sessions, 'recent', return_value=aged), patch.dict(dash._cache, clear=True):
        ids = {c['id'] for c in dash.recent_sessions() if not c['claims']}
    t('a screen lists the sessions that are active: one quiet for an hour with no claim is left out', ids == {'lately', 'busy'}, ids)
    with quiet_mac(), patch.object(sessions, 'recent', return_value=aged), patch.dict(dash._cache, clear=True):
        ids = {c['id'] for c in dash.recent_sessions(users=[dict(session='stopped')]) if not c['claims']}
    t('a quiet session with a request on the models is listed', ids == {'stopped', 'lately', 'busy'}, ids)
    with quiet_mac(marks):
        tagged, linked = dash.session_facts('nobody'), dash.session_facts('far-1')
    t("a session's projects come only from requests the gateway attributed itself: not an X-Session tag, not a front's word",
      tagged == (None, set()) and linked == (None, set()), (tagged, linked))

    print('session pauses: their own record, read beside the run pauses')
    rec, new = runs.pause_session('thread-1', 'codex', 'review')
    t('a session pause is recorded in its own file, not in paused.json', new and runs.session_paused('thread-1') == rec and not runs.pauses()
      and json.load(open(runs.SESSION_PAUSES))['paused'][0]['session'] == 'thread-1' and not os.path.exists(runs.PAUSES), rec)
    t('paused again: the same record', runs.pause_session('thread-1')[1] is False)
    t('a request of that session is held, whatever its project', runs.paused_for('anything', sessions=('thread-1',)) == rec
      and runs.paused_for('anything', sessions=('x', 'thread-1')) == rec and runs.paused_for('anything') is None and runs.paused_for('anything', sessions=('x',)) is None)
    prec, _ = runs.pause('acme')
    t("its project's own pause comes first", runs.paused_for('acme', sessions=('thread-1',)) == prec)
    runs.resume('acme')
    p = names.pause(rec)
    t('on a screen: key s:<session>, no project, the harness named', p['key'] == 's:thread-1' and p['scope'] == 'session' and p['project'] is None and p['client'] == 'Codex', p)
    t('in words, with the command that resumes it', names.pause_words(rec).startswith('Codex session thread-1, since') and runs.resume_words(rec) == 'localmodels resume --session thread-1')
    names.set_present(5, [])
    t('screenshot mode hides the reason', names.pause(rec)['why'] is None)
    names.present_off()
    t('the empty session is refused', _raises(lambda: runs.pause_session('')))
    hush, _ = runs.pause_session('quiet-1', 'codex', 'a private reason', {'secret', 'acme'})
    code, out = capture(cli.main, ['pause'])
    t('a session pause seen in a private project keeps its reason off the screens', names.pause(hush)['why'] is None and hush['projects'] == ['acme', 'secret']
      and 'a private reason' not in out and 'Codex session quiet-1' in out, (hush, out))
    runs.resume_session('quiet-1')
    first, _ = runs.pause_session('quiet-2', 'codex', 'a reason', {'acme'})
    shown = names.pause(first)['why']
    again, new = runs.pause_session('quiet-2', 'codex', '', {'secret'})
    t('paused again: the projects seen since are added, and a private one hides the reason from then on',
      shown == 'a reason' and not new and again['projects'] == ['acme', 'secret'] and names.pause(runs.session_paused('quiet-2'))['why'] is None, (shown, again))
    many, _ = runs.pause_session('quiet-3', 'codex', 'a reason', {f'p{i:03}' for i in range(runs.PROJECTS_KEPT + 1)})
    t('past PROJECTS_KEPT projects the record is marked, and the reason stays hidden', len(many['projects']) == runs.PROJECTS_KEPT
      and many.get('projects_more') is True and names.pause(many)['why'] is None, {k: v for k, v in many.items() if k != 'projects'})
    later, _ = runs.pause_session(f'pid{me}', 'shell', 'a reason')
    t('a session that holds a live claim in a private project keeps its reason hidden, whatever the pause recorded',
      'projects' not in later and names.pause(later)['why'] is None, later)
    for x in ('quiet-2', 'quiet-3', f'pid{me}'): runs.resume_session(x)
    runs.pause_session('quiet-4', 'codex', 'a reason', {'acme'})
    rows_ = [dict(pid=me, project='acme', session='quiet-4', harness='codex', state='paused', model='m', since=NOW),
             dict(pid=os.getppid(), project='secret', session='quiet-4', harness='codex', state='paused', model='m', since=NOW)]
    with quiet_mac(rows_):
        us_ = {u['project']: u for u in dash.users(shown=False) if u.get('session') == 'quiet-4'}
    t("beside a private project's request the reason stays hidden, beside another's it shows",
      (us_.get('acme', {}).get('session_paused') or {}).get('why') == 'a reason' and us_.get('secret', {}).get('session_paused')
      and us_['secret']['session_paused']['why'] is None, us_)
    pv_ = lambda marks: next(p for p in web.pauses_view(marks) if p['key'] == 's:quiet-4')
    t("the pause list hides it while the session has a request in a private project", pv_([dict(project='acme', session='quiet-4', state='paused')])['why']
      == 'a reason' and pv_([dict(project='secret', session='quiet-4', state='paused')])['why'] is None, pv_([]))
    with quiet_mac([dict(project='secret', session='quiet-4', state='paused')]):
        code, out = capture(cli.main, ['pause'])
    t('and so does localmodels pause', code == 0 and 'Codex session quiet-4' in out and 'a reason' not in out, out)
    runs.resume_session('quiet-4')
    kept_ = json.load(open(runs.SESSION_PAUSES))['paused']
    with open(runs.SESSION_PAUSES, 'w') as f:
        json.dump(dict(v=1, paused=kept_ + [dict(session='odd-1', harness=[], projects=42, why=7, at='x'),
                                            dict(session='odd-2', projects='secret-repo', why='w', at=float('inf'))]), f)
    runs._session_cache['mtime'] = None
    odd_ = [r for r in runs.session_pauses() if r['session'].startswith('odd-')]
    t('odd fields in a session pause read back are checked: nothing breaks, and the reason stays hidden', [r['session'] for r in odd_] == ['odd-1', 'odd-2']
      and all(r.get('projects_more') is True and 'projects' not in r and names.pause(r)['why'] is None and names.pause_words(r) for r in odd_)
      and 'harness' not in odd_[0] and odd_[0]['why'] == '' and odd_[1]['at'] == 0.0, odd_)
    code, out = capture(cli.main, ['pause'])
    t('and localmodels pause lists them', code == 0 and 'coding session odd-1' in out and 'secret-repo' not in out, out)
    again_, _ = runs.pause_session('odd-2', None, '', {'acme'})
    t('pausing such a session again keeps the mark', again_.get('projects_more') is True and again_['projects'] == ['acme'], again_)
    for x in ('odd-1', 'odd-2'): runs.resume_session(x)
    t('resume: the record goes', runs.resume_session('thread-1') == [rec] and runs.session_paused('thread-1') is None and runs.resume_session('thread-1') == [])

    print('session pauses: the CLI')
    with quiet_mac(): code, out = capture(cli.main, ['pause', '--session', 'claude-1', '--why', 'hold'])
    t('localmodels pause --session: the harness found, the command that resumes it said', code == 0 and 'paused: Claude Code session claude-1' in out
      and 'localmodels resume --session claude-1' in out, out)
    code, out = capture(cli.main, ['pause'])
    t('localmodels pause lists it with the run pauses', code == 0 and 'Claude Code session claude-1' in out and '(hold)' in out, out)
    code, out = capture(cli.main, ['pause', '--session', 'claude-1', 'acme'])
    t('a session pause takes no project', code == 2, out)
    code, out = capture(cli.main, ['inspect', '--session', 'claude-1'])
    t('inspect takes no --session', code == 2, out)
    code, out = capture(cli.main, ['resume', '--session', 'claude-1'])
    t('localmodels resume --session', code == 0 and 'resumed: Claude Code session claude-1' in out and not runs.session_pauses(), out)
    code, out = capture(cli.main, ['resume', '--session', 'claude-1'])
    t('resuming a session not paused: exit 1', code == 1 and 'not paused' in out, out)

    print('session pauses and claims: the MCP tools')
    t('the claims tool is listed', 'claims' in {x['name'] for x in mcp_server.TOOLS})
    got = mcp_server.call('claims', {})
    t('the claims tool: this Mac\'s claims in words, the refusals, the peers', got['ok'] and got['configured'] and any(c['words'].startswith('Codex session thread-1') for c in got['here'])
      and got['refusals'] and 'peers' in got, got)
    scope = mcp_server.Project(APP, APP)
    with quiet_mac(), patch.object(mcp_server, '_session_folder', return_value=scope), patch.object(llmshare, 'me', return_value=dict(harness='claude-code', session='own-1')):
        own = mcp_server.call('run_control', dict(session='own-1', action='pause'))
        claimed = mcp_server.call('run_control', dict(session='thread-1', action='pause', why='mcp'))
        other = mcp_server.call('run_control', dict(session='stranger', action='pause'))
        both = mcp_server.call('run_control', dict(session='own-1', run_id='x' * 32))
        looked = mcp_server.call('run_control', dict(session='thread-1'))
        mcp_server.call('run_control', dict(session='own-1', action='resume')); mcp_server.call('run_control', dict(session='thread-1', action='resume'))
    t('run_control pauses this session itself', own['ok'] and own['paused']['session'] == 'own-1' and own['paused']['client'] == 'Claude Code', own)
    t('and a session holding a live claim in this project', claimed['ok'] and claimed['paused']['client'] == 'Codex' and claimed['claims'], claimed)
    t('never any other session', not other['ok'] and 'localmodels pause --session' in other['error'], other)
    t('run_id or session, not both', not both['ok'], both)
    t('inspect: paused or not, with its claims', looked['ok'] and looked['paused'] and looked['words'].startswith('paused: Codex session'), looked)
    t('resumed by the same tool', not runs.session_pauses(), runs.session_pauses())
    with quiet_mac(marks), patch.object(dash, 'door', return_value=dict(up=True)):
        status = mcp_server.status()
    using = [u for u in status.get('using_now') or [] if u.get('session_source') == 'Codex' and u.get('claim')]
    t("the status tool: a client's request with its session's claim, and the claims counted",
      using and using[0]['claim'].startswith('works in acme/app') and using[0]['claim_match'] == 'session' and status.get('claims') == '3 live (the claims tool lists them)',
      (status.get('using_now'), status.get('claims')))
    print("claims: each session by its title, where the hub knows it")
    def record(session, title, cwd):                        # the desktop app's record of a Claude Code session
        os.makedirs(os.path.join(sessions.DESKTOP, 'a', 'o'), exist_ok=True)
        with open(os.path.join(sessions.DESKTOP, 'a', 'o', f'local_{session}.json'), 'w') as f:
            json.dump(dict(sessionId='local_' + session, cliSessionId=session, title=title, cwd=cwd), f)
        sessions._index['at'] = 0.0
    t('the desktop records read here are the sandbox\'s', sessions.DESKTOP.startswith(BOX), sessions.DESKTOP)
    record('claude-1', 'Fix the rounding', APP)
    record('in-secret', 'Read the letters', SECRET)         # its own folder is in a private project
    record('both-ways', 'Move the letters', APP)            # claims a private project too
    added = dict(release=dict(harness='claude-code', session='claude-1', repo=APP, top=APP, release='tool end --session claude-1'),
                 inside=dict(harness='claude-code', session='in-secret', repo=APP, top=APP),
                 public=dict(harness='claude-code', session='both-ways', repo=APP, top=APP),
                 private=dict(harness='claude-code', session='both-ways', repo=SECRET, top=SECRET),
                 taken=dict(harness='codex', session='thread-2', repo=APP, top=APP, superseded=dict(by='Claude Code session claude-1', reason='done')))
    for name, rec in added.items(): put(name, dict(rec, pid=me), age=1)
    with open(REFUSALS, 'w') as f:
        f.write(json.dumps(dict(at=NOW - 30, harness='claude-code', session='claude-1', repo=APP, top=APP, why='held',
                                held_by=[dict(harness='claude-code', session='both-ways')])) + '\n')
    claims.current(fresh=True)
    v = claims.view()
    by = {c['id']: c for c in v['here']}
    t('a claim carries its session\'s title, its ID kept; a harness with no record has none',
      by['release']['title'] == 'Fix the rounding' and by['release']['session'] == 'claude-1' and by['codex-live']['title'] is None,
      (by['release'], by['codex-live']['title']))
    t('none in a private project, and none for a session whose own folder is in one', by['shell-secret']['title'] is None and by['inside']['title'] is None
      and by['private']['title'] is None, (by['inside']['title'], by['private']['title']))
    t('nor on the public claim of a session that claims a private project', by['public']['title'] is None, by['public'])
    said = claims.words(by['release'])
    t('in words, the title in place of the ID; no title, the start of the ID', said.startswith('Claude Code session "Fix the rounding" works in acme/app')
      and 'claude-1' not in said and claims.words(by['inside']).startswith('Claude Code session in-secre works in'), (said, claims.words(by['inside'])))
    t('a takeover names the session that took over by its title', 'set aside for Claude Code session "Fix the rounding" (done)' in claims.words(by['taken']),
      claims.words(by['taken']))
    line = claims.refusal_words(v['refusals'][0])
    t('a refusal names each session by its title where it has one', 'Claude Code session "Fix the rounding" refused' in line
      and 'held by Claude Code session both-way' in line, line)
    hushed = names.claim(claims.titled([by['taken']])[0], hide=True)
    t('beside a private project: no title, on a claim, a takeover or a refusal\'s holders', hushed['title'] is None and hushed['superseded']['title'] is None
      and names.claim(claims.titled(claims.refusals())[0], hide=True)['held_by'][0]['title'] is None and '"' not in claims.words(hushed), hushed)
    names.set_present(5, ['acme'])
    shot, rep = claims.view(), claims.for_peer()
    names.present_off()
    t('screenshot mode: no title anywhere, the peer report included', not any(c['title'] for c in shot['here'] + shot['left'] + rep)
      and not any(h['title'] for r in shot['refusals'] for h in r['held_by']) and '"' not in ''.join(map(claims.words, shot['here'] + rep)), (shot, rep))
    rep = claims.for_peer()
    sent = {(c['session'], c['project']): c['title'] for c in rep}
    t("the peer report carries a public claim's title, never a private one's", sent[('claude-1', 'acme')] == 'Fix the rounding'
      and sent[('both-ways', 'acme')] is None and sent[('both-ways', 'secret')] is None and sent[(f'pid{me}', 'secret')] is None, sent)
    far = [dict(harness='claude-code', session='far-9', project='acme', title='Over there', superseded=dict(by='Claude Code session abc', title='Its taker')),
           dict(harness='claude-code', session='far-8', project='acme', title=['x']),
           dict(harness='claude-code', session='far-7', project='secret', title='Private there'),
           dict(harness='claude-code', session='far-6', project='acme', title='Spans two'),
           dict(harness='claude-code', session='far-6', project='secret', title='Spans two')]
    with patch.object(peers, 'view', return_value=[dict(name='studio', state='up', claims=far)]):
        there = claims.view()['peers'][0]['claims']
    t("a peer's titles show as sent; an odd one drops, and a project private here hides one", claims.words(there[0]).startswith('Claude Code session "Over there" works in')
      and 'set aside for Claude Code session "Its taker"' in claims.words(there[0]) and there[1]['title'] is None and there[2]['title'] is None, there)
    t('and a peer session that claims one has no title on its other claims', there[3]['title'] is None and there[4]['title'] is None, there[3:])
    kept = {}
    for harness in ('codex', None):                          # the same ID under another harness is another session
        path = put('other', dict(harness=harness, session='claude-1', repo=SECRET, top=SECRET, pid=me), age=1)
        claims.current(fresh=True)
        kept[harness] = claims.titled([by['release']])[0]['title']
        os.remove(path)
    claims.current(fresh=True)
    t("a private claim under another harness keeps a session's title; one with no harness hides it", kept == {'codex': 'Fix the rounding', None: None}, kept)
    code, out = capture(cli.claims_cmd)
    t('localmodels claims: by title, the release command still by ID', code == 0 and 'Claude Code session "Fix the rounding" works in' in out
      and 'release: tool end --session claude-1' in out and 'Read the letters' not in out and 'Move the letters' not in out, out)
    got = mcp_server.call('claims', {})
    mine = next(c for c in got['here'] if c['id'] == 'release')
    t('the claims tool: the ID and the title in the data, the title in the words', (mine['session'], mine['title']) == ('claude-1', 'Fix the rounding')
      and mine['words'].startswith('Claude Code session "Fix the rounding"'), mine)
    with quiet_mac(), patch.object(mcp_server, '_session_folder', return_value=scope), patch.object(llmshare, 'me', return_value=dict(harness='claude-code', session='claude-1')):
        looked = mcp_server.call('run_control', dict(session='claude-1'))
    t("run_control names this session's claims by title", looked['claims'] and all('"Fix the rounding"' in w for w in looked['claims']), looked)
    with quiet_mac(), patch.object(sessions, 'recent', return_value=[]):
        rows_ = {r['id']: r for r in dash.recent_sessions()}
    t('a session listed only by its claims is listed under its title, its claims titled', rows_['claude-1']['title'] == 'Fix the rounding'
      and rows_['claude-1']['claims'][0]['title'] == 'Fix the rounding', rows_['claude-1'])
    asks = dict(pid=me, session='claude-1', harness='claude-code', state='answering', model='m', since=NOW)
    seen = {}
    for project in ('acme', 'secret'):
        with quiet_mac([dict(asks, project=project)]): seen[project] = next(u for u in dash.users() if u['session'] == 'claude-1')['claim']
    t("a request's claim by title, hidden beside a private project's request", seen['acme']['title'] == 'Fix the rounding' and seen['secret']['title'] is None, seen)
    listed = [dict(id=sid, host=None, source='Claude Code', project='acme', title=title, working=True, last=NOW, model=None, subagents=0, workflows=[])
              for sid, title in (('claude-1', 'Fix the rounding'), ('both-ways', 'Move the letters'))]
    with quiet_mac(), patch.object(sessions, 'recent', return_value=listed):
        rows_ = {r['id']: r['title'] for r in dash.recent_sessions()}
    asked = {}
    for sid in ('claude-1', 'both-ways'):
        with quiet_mac([dict(asks, session=sid, project='acme')]): asked[sid] = next(u for u in dash.users() if u['session'] == sid)['title']
    with patch.object(llmshare, 'recent_requests', return_value=[dict(at=NOW, project='acme', session=sid, harness='claude-code') for sid in ('claude-1', 'both-ways')]):
        logged = [r['title'] for r in web.recent()]
    t('a session that claims a private project has its title on no screen: its row, its requests, the recent requests',
      (rows_['claude-1'], rows_['both-ways']) == ('Fix the rounding', 'a Claude Code session')
      and (asked['claude-1'], asked['both-ways']) == ('Fix the rounding', None) and logged == ['Fix the rounding', None]
      and sessions.title_of('both-ways') is None, (rows_, asked, logged))
    record('by-host', 'Sort the post', APP)
    db = os.path.join(BOX, 'opencode.db')
    with contextlib.closing(sqlite3.connect(db)) as con:
        con.execute('CREATE TABLE project (id, worktree)')
        con.execute('CREATE TABLE session_v2 (id, parent_id, project_id, directory, title)')
        con.execute("INSERT INTO project VALUES ('p', ?)", (APP,))
        con.executemany('INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?)',
                        [('oc-root', None, 'p', APP, 'Tidy the shelf'), ('oc-child', 'oc-root', 'p', APP, 'a subagent'),
                         ('oc-other', None, 'p', APP, 'Oil the hinge'), ('oc-bare', 'oc-other', 'p', APP, 'a subagent')])
        con.commit()
    with patch.object(sessions, '_opencode_uri', return_value=pathlib.Path(db).as_uri() + '?mode=ro'):
        def looked_up():
            return (sessions.title_of('by-host', harness='claude-code'), sessions.title_of('oc-root', harness='opencode'),
                    sessions.title_of('oc-other', harness='opencode'))
        before = looked_up()
        for name, rec in (('host', dict(harness='claude-code', session='local_by-host')), ('child', dict(harness='opencode', session='oc-child')),
                          ('bare', dict(session='oc-bare'))):
            added[name] = dict(rec, repo=SECRET, top=SECRET)
            put(name, dict(added[name], pid=me), age=1)
        after = looked_up()
    t("a private claim under a session's other ID hides its title too: a desktop record's, an OpenCode child's, with no harness too",
      before == ('Sort the post', 'Tidy the shelf', 'Oil the hinge') and after == (None, None, None), (before, after))

    print('session pauses: by title')
    record('desk', 'Sweep the steps', APP)
    record('seen-secret', 'Count the stamps', APP)
    held, _ = runs.pause_session('claude-1', 'claude-code', '', {'acme'})
    t('a session pause is named by its title, the command still by ID', names.pause_words(held).startswith('Claude Code session "Fix the rounding", since')
      and names.pause(held)['title'] == 'Fix the rounding' and runs.resume_words(held) == 'localmodels resume --session claude-1', names.pause_words(held))
    by_desk, _ = runs.pause_session('local_desk', None, '', {'acme'})
    t('a pause named by a desktop ID has the title too', names.pause_words(by_desk).startswith('coding session "Sweep the steps", since'), names.pause_words(by_desk))
    unnamed = [runs.pause_session('both-ways', 'claude-code', '', {'acme'})[0], runs.pause_session('seen-secret', 'claude-code', '', {'secret'})[0]]
    said = [names.pause_words(r) for r in unnamed]
    t('no title for a session that claims a private project, or was seen in one', all(names.pause(r)['title'] is None for r in unnamed)
      and said[0].startswith('Claude Code session both-way, since') and said[1].startswith('Claude Code session seen-sec, since'), said)
    t('a view made hidden stays hidden in words', names.view_words(names.pause(held, hide=True)).startswith('Claude Code session claude-1, since'))
    seen = {}
    for project in ('acme', 'secret'):
        mark = dict(asks, project=project, state='paused')
        with quiet_mac([mark]): listed, tools = capture(cli.main, ['pause'])[1], mcp_server.call('status', {})['paused']
        seen[project] = (listed, ' '.join(tools), web.pauses_view([mark]))
    t('the pause lists name it, but not while it has a request in a private project: the CLI, the MCP status, the snapshot',
      all('session "Fix the rounding"' in x for x in seen['acme'][:2]) and not any('Fix the rounding' in str(x) for x in seen['secret'])
      and next(p for p in seen['acme'][2] if p['key'] == 's:claude-1')['title'] == 'Fix the rounding', seen)
    def asked(project, session): return dict(pid=me, project=project, session=session, host_session=None, harness='claude-code', state='paused', model='m', since=NOW)

    with quiet_mac([asked('secret', 'desk')]): shown = names.pause(by_desk)
    t("a private request under either of a session's IDs hides its pause's title", shown['title'] is None, shown)
    planted = dict(held, scope='session', client='Nobody', title='Planted words')     # a record may carry any key
    project_wide = dict(project='acme', run=None, at=NOW, scope='session', title='Planted words')
    t("a record with a screen view's keys is put in words from its own fields",
      names.pause_words(planted).startswith('Claude Code session "Fix the rounding", since')
      and names.pause_words(planted, hide=True).startswith('Claude Code session claude-1, since')
      and names.pause_words(project_wide).startswith('acme (every request), since'), (names.pause_words(planted), names.pause_words(project_wide)))
    record('odd-one', 'Oil the gate', APP)
    newer = dict(held, session='odd-one', harness='a-newer-harness')
    bare = names.pause(newer)['title']
    added['odd'] = dict(harness='claude-code', session='odd-one', repo=SECRET, top=SECRET)
    put('odd', dict(added['odd'], pid=dead.pid), age=100)
    t('a harness this hub does not know hides no less', bare == 'Oil the gate' and names.pause(newer)['title'] is None, (bare, names.pause(newer)['title']))
    row = dict(id='seen-secret', host=None, source='Claude Code', project='acme', title='Count the stamps')
    hidden_row = names.session(row)['title']
    runs.resume_session('seen-secret')
    t('a session whose pause saw it in a private project has no title on its row either',
      (hidden_row, names.session(row)['title']) == ('a Claude Code session', 'Count the stamps'), (hidden_row, names.session(row)['title']))
    with quiet_mac([]), patch.object(runs, 'pauses', return_value=[dict(project='acme', run=None, at=NOW, why='', session=[])]):
        listed = mcp_server.call('status', {}).get('paused') or []
    t('a project pause with a stray field is still listed', any('(every request)' in x for x in listed), listed)
    with patch.object(sessions, '_opencode_uri', return_value=pathlib.Path(db).as_uri() + '?mode=ro'):
        unencodable = names.pause_words(dict(session='ses_0\ud800', harness='opencode', at=NOW))
    t('an ID SQLite cannot encode is put in words, not raised', unencodable.startswith('OpenCode session ses_0'), ascii(unencodable))
    with patch.object(claims, 'session_title', wraps=claims.session_title) as titled_for:
        held_rows = web.pauses_view([asked('acme', 'claude-1')] * 6)
    t('held requests are counted without a title lookup each', titled_for.call_count <= len(held_rows)
      and next(p for p in held_rows if p['key'] == 's:claude-1')['held'] == 6, (titled_for.call_count, held_rows))
    for sid in ('claude-1', 'local_desk', 'both-ways'): runs.resume_session(sid)

    with contextlib.closing(sqlite3.connect(db)) as con:
        con.executemany('INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?)', [('oc-third', None, 'p', APP, 'Patch the roof'), ('oc-third-child', 'oc-third', 'p', APP, 'a subagent')])
        con.commit()
    with patch.object(sessions, '_opencode_uri', return_value=pathlib.Path(db).as_uri() + '?mode=ro'):
        runs.pause_session('oc-third-child', 'opencode', '', {'secret'})
        while_paused = sessions.title_of('oc-third', harness='opencode')
        runs.resume_session('oc-third-child')
        t("a pause that saw an OpenCode child in a private project hides its root's title too",
          (while_paused, sessions.title_of('oc-third', harness='opencode')) == (None, 'Patch the roof'), while_paused)
        added['under'] = dict(harness='opencode', session='oc-third-child', repo=SECRET, top=SECRET)
        put('under', dict(added['under'], pid=me), age=1)
        claims.current(fresh=True)
        root, _ = runs.pause_session('oc-third', 'opencode', 'a plan', {'acme'})
        t("a child's live private claim hides the reason its root is paused for", names.pause(root)['why'] is None, names.pause(root))
        runs.resume_session('oc-third')
    runs._session_write([dict(session='claude-1', harness='claude-code', why='a plan', at=NOW, project='acme')])
    stray = runs.session_paused('claude-1')
    with quiet_mac([asked('secret', 'claude-1')]): shown = names.pause(stray)
    t('a session pause with a stray project field is still a session pause, its reason hidden beside a private request',
      'project' not in stray and shown['scope'] == 'session' and shown['why'] is None, (stray, shown))
    runs.resume_session('claude-1')
    record('both-ids', 'Mend the net', APP)
    added['both-ids'] = dict(harness='claude-code', session='both-ids', repo=SECRET, top=SECRET)
    put('both-ids', dict(added['both-ids'], pid=me), age=1)
    claims.current(fresh=True)
    facts = dash.session_facts('local_both-ids')
    t('what a pause records covers every ID the session goes by', facts[0] == 'claude-code' and 'secret' in facts[1], facts)
    added['odd-path'] = dict(harness='codex', session='odd-path', repo='/tmp/\ud800', top='/tmp/\ud800')
    put('odd-path', dict(added['odd-path'], pid=me), age=1)
    try: listed = claims.load()
    except ValueError as e: listed = e
    t('a claim whose path cannot be encoded breaks no lookup', isinstance(listed, list), ascii(listed)[:200])
    with open(runs.SESSION_PAUSES, 'w') as f: f.write('{"v": 1, "paused": [{"session": "x", "extra": ' + '[' * 200000 + ']' * 200000 + '}]}')
    try: found = claims.private_session('claude-code', 'claude-1')
    except RecursionError as e: found = e
    t('a pause file nested too deep to read breaks no title lookup', isinstance(found, bool), type(found).__name__)
    os.remove(runs.SESSION_PAUSES)

    print('claims: odd desktop records, one transcript under two desktop IDs, and peers\' titles')
    desk = os.path.join(sessions.DESKTOP, 'a', 'o')

    def raw_record(name, text):
        with open(os.path.join(desk, f'local_{name}.json'), 'w') as f: f.write(text)
        sessions._index['at'] = 0.0
    raw_record('list', '[]')
    raw_record('late', json.dumps(dict(sessionId='local_late', cliSessionId='late', title='Odd time', cwd=APP, lastActivityAt='yesterday')))
    record('lone', 'Half\ud800', APP)
    added['lone'] = dict(harness='claude-code', session='lone', repo=APP, top=APP)
    put('lone', dict(added['lone'], pid=me), age=1)
    claims.current(fresh=True)
    try:
        code, out = capture(cli.claims_cmd)
        out.encode('utf-8')
    except Exception as e: code, out = None, ascii(e)
    t('a desktop record of the wrong shape breaks nothing, and a title with half a character pair prints',
      code == 0 and 'Claude Code session "Half" works in' in out, out[-300:])
    raw_record('huge', '{"sessionId": "local_huge", "cliSessionId": "huge", "lastActivityAt": 1' + '0' * 400 + '}')
    raw_record('path', json.dumps(dict(sessionId='local_path', cliSessionId='path', cwd=APP + '/\ud800')))
    try: odd = sessions.desktop(fresh=True)[1]
    except OverflowError as e: odd = {}
    t('a time too big to divide reads as none, and a folder with half a character pair is left out',
      (odd.get('local_huge', {}).get('last'), odd.get('local_path', {}).get('folder', '?')) == (0, None), str(odd.get('local_path'))[:200])

    record('dup', 'Paint the fence', APP)
    raw_record('dup-old', json.dumps(dict(sessionId='local_dup-old', cliSessionId='dup', title='Paint the fence', cwd=APP)))
    unshown = next(h for h in ('local_dup', 'local_dup-old') if h != sessions.desktop(fresh=True)[0]['dup']['host'])
    added['dup-secret'] = dict(harness='claude-code', session=unshown, repo=SECRET, top=SECRET)
    put('dup-secret', dict(added['dup-secret'], pid=me), age=1)
    claims.current(fresh=True)
    t('a private claim under another desktop ID of the same transcript hides its title',
      claims.session_title('claude-code', 'dup') is None and claims.session_title('claude-code', 'local_dup') is None, unshown)
    added['dup-open'] = dict(harness='claude-code', session='dup', repo=APP, top=APP)
    put('dup-open', dict(added['dup-open'], pid=me), age=1)
    claims.current(fresh=True)
    with quiet_mac(), patch.object(sessions, 'recent', return_value=[]):
        shown = {r['id']: r['title'] for r in dash.recent_sessions()}
    t('nor on the row of a session listed only by its claims', shown.get('dup') == 'a Claude Code session', shown.get('dup'))
    runs.pause_session('p-cache', 'claude-code', '', ('acme',))
    before = runs.session_paused('p-cache')
    runs.session_saw(('p-cache',), 'secret')
    t('a held request adds its project without touching the record other threads hold',
      before['projects'] == ['acme'] and runs.session_paused('p-cache')['projects'] == ['acme', 'secret'], (before, runs.session_paused('p-cache')))
    runs.resume_session('p-cache')
    record('two', 'Oil the hinge', APP)
    runs.pause_session('two', 'claude-code', '', ('acme',))
    runs.pause_session('local_two', 'claude-code', '', ('acme',))
    runs.session_saw(('two',), 'secret')
    both = [r['projects'] for r in runs.session_pauses() if r['session'] in ('two', 'local_two')]
    t('a held request marks every pause of its session, whichever of its IDs they name', both == [['acme', 'secret']] * 2, both)
    runs.resume_session('two'); runs.resume_session('local_two')
    raw_record('moved', json.dumps(dict(sessionId='local_moved', cliSessionId='moved', title='Stack the crates', cwd=APP, originCwd=SECRET)))
    t('a session that started in a private folder keeps its title hidden after it moves to another',
      sessions.title_of('moved', harness='claude-code') is None, sessions.desktop(fresh=True)[0].get('moved'))
    record('split', 'Count the bolts', APP)
    raw_record('split-old', json.dumps(dict(sessionId='local_split-old', cliSessionId='split', title='Count the bolts', cwd=APP)))
    other = next(h for h in ('local_split', 'local_split-old') if h != sessions.desktop(fresh=True)[0]['split']['host'])
    raw_record(other[len('local_'):], json.dumps(dict(sessionId=other, cliSessionId='split', title='Count the bolts', cwd=SECRET)))
    read = sessions.desktop(fresh=True)[0]['split']['host']
    t('a desktop record in a private folder hides the title, whichever record the transcript is read from',
      read != other and sessions.title_of('split', harness='claude-code') is None and claims.session_title('claude-code', 'split') is None, (read, other))

    far = [dict(harness='claude-code', session='taker', project='secret', title='Move the boxes'),
           dict(harness='codex', session='held', project='acme', title='Held over there',
                superseded=dict(by='Claude Code session taker', title='Move the boxes', reason='stuck')),
           dict(harness='claude-code', session='local_far', project='secret', title='Under two IDs'),
           dict(harness='claude-code', session='far-cli', project='acme', title='Under two IDs'),
           dict(harness='claude-code', session='far-ok', project='acme', title='Free to show')]
    with quiet_mac(), patch.object(peers, 'view', return_value=[dict(name='studio', state='up', claims=far)]):
        screens = [claims.view()['peers'], dash.snapshot()['peers'], web._snapshot()['peers']]
    got = [[c['title'] for c in p[0]['claims']] + [p[0]['claims'][1]['superseded']['title']] for p in screens]
    t('a peer\'s claims on every screen: no title of a session private here, on its takeover or under another ID',
      got == [[None, 'Held over there', None, None, 'Free to show', None]] * 3, got)

    for name in added: os.remove(os.path.join(FOLDER, name + '.json'))
    claims.current(fresh=True)
    t('no hub path points into the live state folder (tests/_sandbox.py)', not _sandbox.stray(), _sandbox.stray())
    print(f'{sum(ok)} of {len(ok)} ok')
    return 0 if all(ok) else 1


def _raises(fn):
    try: fn(); return False
    except ValueError: return True


if __name__ == '__main__':
    sys.exit(main())
