#!/usr/bin/env python3
"""Rules about the code itself, checked like any other rule: no exception is swallowed silently (every broad handler records
it in the error record or says why not), the dashboard's script calls nothing it does not define, and the error record
behaves (one record a minute per repeated error, newest first, old and new lines read). Nothing is loaded or served.
`localmodels check` runs it; so can you: python3 tests/test_code.py
"""
import json, os, re, shutil, sys, tempfile, time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _sandbox  # noqa: E402  (first: the state folder, port, LM Studio and lms point into a temporary folder)
from localmodels import errors, llmshare  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ok = []


def t(name, good, note=''):
    ok.append(bool(good)); print(f"  {'ok  ' if good else 'FAIL'} {name}" + (f': {note}' if note and not good else ''))


# ---------------------------------------------------------------- no silent failure
def silent_handlers():
    """Broad handlers (except Exception / bare except) that neither record the error within their first lines nor carry a
    '# not recorded: <why>' comment on the except line. -> ['file:line: text']."""
    out = []
    for path in sorted(os.listdir(os.path.join(ROOT, 'localmodels'))):
        if not path.endswith('.py'): continue
        lines = open(os.path.join(ROOT, 'localmodels', path)).read().split('\n')
        for i, line in enumerate(lines):
            if not re.search(r'\bexcept\s*(Exception\b|:)', line): continue
            window = '\n'.join(lines[i:i + 4])
            if 'errors.record(' in window or '_error(' in window or 'not recorded:' in line: continue
            out.append(f'{path}:{i + 1}: {line.strip()[:100]}')
    return out


# ---------------------------------------------------------------- every sibling module a file uses, it imports
def unimported_siblings():
    """The package's own modules used as `name.attr` where no import of that name is in scope: not at module level, nor
    in the function that uses it or one around it (cli.build_release once used dash, which cli imports only inside other
    functions, and failed with NameError at run time). -> ['file:function: name']."""
    import ast
    pkg = os.path.join(ROOT, 'localmodels')
    mods = {f[:-3] for f in os.listdir(pkg) if f.endswith('.py') and f != '__init__.py'}
    out = []

    def binds(node):
        """Names bound directly in this scope (imports, assignments, arguments), not inside nested functions or classes."""
        got, todo = set(), list(ast.iter_child_nodes(node))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            got |= {a.arg for a in node.args.args + node.args.kwonlyargs + node.args.posonlyargs}
        while todo:
            n = todo.pop()
            if isinstance(n, (ast.Import, ast.ImportFrom)): got |= {(a.asname or a.name).split('.')[0] for a in n.names}
            elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store): got.add(n.id)
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)): got.add(n.name); continue
            if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)): todo.extend(ast.iter_child_nodes(n))
        return got

    def visit(node, scope, where, f):
        for n in ast.iter_child_nodes(node):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                visit(n, scope | binds(n), getattr(n, 'name', 'lambda'), f)
            elif isinstance(n, ast.ClassDef): visit(n, scope | binds(n), n.name, f)
            else:
                if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in mods and n.value.id not in scope and n.value.id != f[:-3]:
                    out.append(f'{f}:{where}: {n.value.id}')
                visit(n, scope, where, f)

    for f in sorted(os.listdir(pkg)):
        if not f.endswith('.py'): continue
        tree = ast.parse(open(os.path.join(pkg, f)).read())
        visit(tree, binds(tree), '<module>', f)
    return sorted(set(out))


SCREENS = {'cli.py:status', 'web.py:_snapshot', 'llmshare.py:main'}   # they show the listing's state and decide nothing


def unsure_reads():
    """read_ok() named outside SCREENS (called, aliased or imported): it is the process's last `lms ps`, in the gateway often another thread's, so a decision
    takes whether its own listing read whole from llmshare.loaded(..., sure=True). -> ['file:function: line']."""
    import ast
    pkg, out = os.path.join(ROOT, 'localmodels'), []

    def visit(node, where, f):
        for n in ast.iter_child_nodes(node):
            w = f'{where}.{n.name}' if where and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else \
                n.name if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else where
            named = getattr(n, 'attr', None) if isinstance(n, ast.Attribute) else getattr(n, 'id', None) if isinstance(n, ast.Name) else \
                'read_ok' if isinstance(n, ast.ImportFrom) and any(a.name == 'read_ok' for a in n.names) else None
            if named == 'read_ok' and f'{f}:{w}' not in SCREENS:
                out.append(f'{f}:{w}: {n.lineno}')
            visit(n, w, f)

    for f in sorted(os.listdir(pkg)):
        if f.endswith('.py'): visit(ast.parse(open(os.path.join(pkg, f)).read()), '', f)
    return out


# ---------------------------------------------------------------- the dashboard's script: nothing called that is not defined
KEYWORDS = {'if', 'for', 'while', 'switch', 'catch', 'function', 'return', 'typeof', 'new', 'await', 'async', 'do', 'else', 'in',
            'of', 'instanceof', 'void', 'delete', 'throw', 'yield', 'super', 'import', 'case'}
GLOBALS = {'Math', 'JSON', 'Date', 'Number', 'String', 'Array', 'Object', 'Promise', 'Set', 'Map', 'WeakMap', 'Error', 'TypeError',
           'RangeError', 'Boolean', 'Symbol', 'Intl', 'URL', 'URLSearchParams', 'AbortController', 'AbortSignal', 'ResizeObserver', 'fetch', 'confirm', 'alert', 'setTimeout', 'setInterval',
           'clearTimeout', 'clearInterval', 'requestAnimationFrame', 'cancelAnimationFrame', 'getComputedStyle', 'matchMedia',
           'encodeURIComponent', 'decodeURIComponent', 'parseInt', 'parseFloat', 'isNaN', 'isFinite', 'console', 'window', 'document',
           'localStorage', 'navigator', 'location', 'performance', 'structuredClone', 'queueMicrotask'}


def strip_js(js):
    """The script without its strings, comments and regular expressions; a template literal keeps its ${...} expressions."""
    out, i, n = [], 0, len(js)

    def string_end(i, q):
        i += 1
        while i < n and js[i] != q and js[i] != '\n':
            i += 2 if js[i] == '\\' else 1
        return i + 1

    def template(i):
        i, kept = i + 1, []
        while i < n and js[i] != '`':
            if js[i] == '\\': i += 2; continue
            if js.startswith('${', i):
                j, depth, start = i + 2, 1, i + 2
                while j < n and depth:
                    c = js[j]
                    if c in '\'"': j = string_end(j, c); continue
                    if c == '`': j, sub = template(j); kept.extend(sub); continue
                    depth += c == '{'; depth -= c == '}'; j += 1
                kept.append(js[start:j - 1]); i = j; continue
            i += 1
        return i + 1, kept

    def regex_end(i):
        i, cls = i + 1, False
        while i < n and js[i] != '\n':
            c = js[i]
            if c == '\\': i += 2; continue
            if c == '[': cls = True
            elif c == ']': cls = False
            elif c == '/' and not cls: i += 1; break
            i += 1
        while i < n and js[i].isalpha(): i += 1
        return i

    while i < n:
        c = js[i]
        if c in '\'"': i = string_end(i, c); out.append(' '); continue
        if c == '`': i, kept = template(i); out.append(' ' + ' ; '.join(strip_js(k) for k in kept) + ' '); continue
        if js.startswith('//', i): j = js.find('\n', i); i = n if j < 0 else j; continue
        if js.startswith('/*', i): j = js.find('*/', i + 2); i = n if j < 0 else j + 2; continue
        if c == '/':
            prev = ''.join(out).rstrip()
            if not prev or prev[-1] in '(,=:[!&|?{};' or re.search(r'\breturn$', prev): i = regex_end(i); out.append(' '); continue
        out.append(c); i += 1
    return ''.join(out)


def js_undefined(page):
    """Names the page's script calls, or passes as a callback, that it never defines and the browser does not provide."""
    code = strip_js('\n'.join(re.findall(r'<script>(.*?)</script>', page, re.S)))
    name = r'[A-Za-z_$][\w$]*'
    defined = set(re.findall(rf'\bfunction\s+({name})', code))
    for params in re.findall(r'\bfunction\s*[\w$]*\s*\(([^)]*)\)', code) + re.findall(r'\(([^()]*)\)\s*=>', code):   # parameters
        defined |= set(re.findall(rf'(?:^|[,{{\[])\s*\.{{0,3}}({name})', params))
    defined |= set(re.findall(rf'\b({name})\s*=>', code)) | set(re.findall(rf'\bcatch\s*\(\s*({name})', code))
    for decl in re.findall(r'\b(?:const|let|var)\s+([^;\n]*)', code):                     # declarations, lists, destructuring
        decl = decl.strip()
        defined |= set(re.findall(rf'(?:^|,)\s*({name})\s*=(?!=)', decl)) | set(re.findall(rf'^({name})\b', decl))
        for group in re.findall(r'^[\[{]([^\]}]*)[\]}]', decl):
            defined |= set(re.findall(rf'(?:^|,)\s*(?:[\w$]+\s*:\s*)?\.{{0,3}}({name})', group))
    called = set(re.findall(rf'(?<![\w$.])({name})\s*\(', code))
    passed = set(re.findall(rf'\.(?:map|filter|forEach|flatMap|some|every|find|findIndex|sort|reduce)\(\s*({name})\s*[,)]', code))
    passed |= set(re.findall(rf'\b(?:setTimeout|setInterval|requestAnimationFrame|guard)\(\s*(?:[^,()]*,\s*)?({name})\s*[,)]', code))
    passed |= set(re.findall(rf'addEventListener\(\s*,\s*({name})\s*[,)]', code))
    return sorted((called | passed) - defined - KEYWORDS - GLOBALS)


# ---------------------------------------------------------------- the error record
def test_record(box):
    errors.FILE = os.path.join(box, 'errors.jsonl')
    errors._last.clear(); errors._summary.update(key=None, at=0.0, value=None)
    try: raise KeyError('x')
    except KeyError as e: first = errors.record('test site', e)
    try: raise KeyError('x')
    except KeyError as e: again = errors.record('test site', e)
    t('a caught exception is recorded with where, what and a traceback', first and first['where'] == 'test site'
      and first['error'] == "KeyError: 'x'" and 'Traceback' in first['trace'], first)
    t('the same error from the same place within a minute is counted, not written again', again is None and len(errors.recent(5)) == 1)
    errors._last[('gateway', 'test site', "KeyError: 'x'")][0] -= 61
    try: raise KeyError('x')
    except KeyError as e: later = errors.record('test site', e)
    t('a minute later it is written again, with the repeats it held back', later and later.get('repeats') == 1, later)
    errors.record('dashboard: Clients', words='ReferenceError: short is not defined', trace='at renderUsers', source='dashboard')
    rs = errors.recent(5)
    t('newest first; a dashboard error carries its source', rs[0]['source'] == 'dashboard' and rs[0]['where'] == 'dashboard: Clients', rs[:1])
    s = errors.summary(10)
    t('the summary the dashboard shows: count and the last one', s and s['count'] == 3 and s['last']['where'] == 'dashboard: Clients', s)
    open(errors.FILE, 'a').write('not json\n' + json.dumps(dict(at=time.time() - 7200, source='gateway', where='old', error='E')) + '\n')
    t('a broken line is skipped; an old one falls outside the window', len(errors.recent(5)) == 3 and len(errors.recent(180)) == 4)

    class Full:                                              # a stderr on a full disk
        def write(self, *a): raise OSError(28, 'No space left on device')
        def flush(self): raise OSError(28, 'No space left on device')
    was, sys.stderr = sys.stderr, Full()
    try:
        try: raise KeyError('y')
        except KeyError as e: rec, err = errors.record('loop with a full disk', e), None
    except Exception as e: rec, err = None, e
    finally: sys.stderr = was
    t('the recorder never raises, even when its own output fails (a background loop would end in its error handler)', err is None and rec, repr(err) if err else rec)


def test_mcp_stdout(box):
    import subprocess
    env = dict(os.environ, LOCALMODELS_STATE=os.path.join(box, 'mcp-state'), PYTHONDONTWRITEBYTECODE='1')
    msgs = [dict(jsonrpc='2.0', id=1, method='initialize', params={}),
            dict(jsonrpc='2.0', id=2, method='tools/call', params=dict(name='no-such-tool', arguments={}))]
    r = subprocess.run([sys.executable, os.path.join(ROOT, 'bin', 'localmodels'), 'mcp'], input=''.join(json.dumps(m) + '\n' for m in msgs),
                       capture_output=True, text=True, env=env, timeout=60)
    lines = [x for x in r.stdout.split('\n') if x.strip()]

    def parses(x):
        try: return isinstance(json.loads(x), dict)
        except ValueError: return False
    t("after a tool call that raises, every line the MCP server wrote to stdout is a JSON-RPC message (the error line goes to stderr)",
      len(lines) == 2 and all(parses(x) for x in lines) and 'no-such-tool' in r.stderr, lines)
    t('the error is still recorded, in the state folder the server was given', os.path.exists(os.path.join(box, 'mcp-state', 'errors.jsonl')))


def test_no_proxy(box):
    import http.server, threading, urllib.request
    got = []

    class Proxy(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self): got.append(self.path); self.send_response(502); self.end_headers()
        do_POST = do_GET
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Proxy); threading.Thread(target=srv.serve_forever, daemon=True).start()
    was = {k: os.environ.get(k) for k in ('http_proxy', 'HTTP_PROXY', 'no_proxy', 'NO_PROXY')}
    os.environ.update(http_proxy=f'http://127.0.0.1:{srv.server_address[1]}', HTTP_PROXY=f'http://127.0.0.1:{srv.server_address[1]}')
    for k in ('no_proxy', 'NO_PROXY'): os.environ.pop(k, None)
    try:
        try: urllib.request.build_opener().open(llmshare.HUB + '/hub/health', timeout=5)
        except OSError: pass
        t("(the test's proxy is in use: a default urllib opener sends this Mac's own requests to it)", got, got)
        got.clear()
        up = llmshare.hub_up(fresh=True)
        try: llmshare.post('/v1/chat/completions', dict(model='m', messages=[dict(role='user', content='a prompt')]), 'proj', timeout=5)
        except OSError: pass
        t('with http_proxy set, the hub, LM Studio and the gateway are reached directly: the proxy receives nothing', not got and up is False, (got, up))
    finally:
        for k, v in was.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v
        srv.shutdown()


def test_recent_requests(box):
    from concurrent.futures import ThreadPoolExecutor
    from localmodels import web
    from unittest.mock import patch
    log = os.path.join(box, 'tail.jsonl')
    now = time.time()
    with patch.object(llmshare, 'REQUESTS', log):
        for p, rows in ((log + '.1', range(5)), (log, range(5, 8))):
            with open(p, 'w') as f:
                for n in rows: f.write(json.dumps(dict(at=now, n=n, step=f'item {n}', note='x'*7000)) + '\n')
        with open(log, 'a') as f: f.write('{"at":')
        t('the newest rows cross rotation and block boundaries, skipping an incomplete final record',
          [r['n'] for r in llmshare.recent_requests(4, 1)] == [7, 6, 5, 4])
        t('a filtered tail stops after enough qualifying records', [r['n'] for r in llmshare.recent_requests(3, 1, lambda r: r['n'] % 2)] == [7, 5, 3])
        with ThreadPoolExecutor(4) as pool:
            views = list(pool.map(web.recent, [1, 3, 5, 8]))
        t('concurrent dashboard readers each receive the requested tail across rotation',
          all([r['step'] for r in v] == [f'item {n}' for n in range(7, 7-count, -1)] for v, count in zip(views, [1, 3, 5, 8])))
        rotating = os.path.join(box, 'rotating.jsonl')
        def write_many(writer):
            for n in range(100): llmshare._append(rotating, dict(writer=writer, n=n), roll_at=1000)
        with ThreadPoolExecutor(4) as pool: list(pool.map(write_many, range(4)))
        llmshare._append(rotating, dict(writer='last', n=0), roll_at=1000)
        records = []
        for path in (rotating + '.1', rotating):
            try: records += [json.loads(line) for line in open(path) if line.strip()]
            except OSError: pass
        ids = [(r['writer'], r['n']) for r in records]
        t('concurrent rotation leaves whole, unique retained records and preserves a final post-contention write',
          len(ids) == len(set(ids)) and ('last', 0) in ids, len(records))


def test_agent_roots(box):
    import subprocess
    from unittest.mock import patch
    from localmodels import mcp_server, whois
    home = os.path.realpath(os.path.join(box, 'home'))
    proj, other, ssh, lib = (os.path.join(home, *p) for p in (('Documents', 'proj', 'src'), ('Documents', 'other'), ('.ssh',), ('Library', 'x')))
    tree = os.path.join(home, 'Documents', 'proj', '.claude', 'worktrees', 'w')
    for d in (proj, other, ssh, lib): os.makedirs(d)
    repo = os.path.dirname(proj)
    def git(*args):
        subprocess.run(['git', '-C', repo, *args], check=True, capture_output=True)
    git('init', '--template=')
    git('-c', 'user.name=Test', '-c', 'user.email=test@example.org', '-c', 'commit.gpgSign=false', 'commit', '--allow-empty', '-m', 'fixture')
    git('worktree', 'add', '--detach', tree)
    saved = os.environ.get('HOME'), os.environ.get('PWD'), whois.ROOTS, mcp_server.AGENTS
    os.environ['HOME'], os.environ['PWD'], whois.ROOTS = home, tree, [os.path.join(home, 'Documents')]
    mcp_server.AGENTS = os.path.join(box, 'agents')
    job = '20260101-120000-ask'
    for p, root in (('proj', proj), ('other', other)):
        job_dir = os.path.join(mcp_server.AGENTS, p, job)
        os.makedirs(job_dir)
        llmshare._write(os.path.join(job_dir, 'jobs.json'), dict(root=root, jobs=[dict(label='ask')]))
        llmshare._write(os.path.join(job_dir, 'ask.json'), dict(ok=True, answer='x' * 7200))
    try:
        R = mcp_server._root
        t('the home folder named with other capitals is refused (it would put ~/Library inside the root)',
          R(os.path.join(os.path.dirname(home), 'HOME'))[0] is None and R(home)[0] is None, R(os.path.join(os.path.dirname(home), 'HOME')))
        t('a dot-folder of the home folder (~/.ssh) is refused, from a terminal too', R(ssh)[0] is None and '.ssh' in R(ssh)[1], R(ssh))
        t('a folder in ~/Library is refused', R(lib)[0] is None)
        t("from a worktree session, its project's folder is accepted", R(proj, within=mcp_server._session_folder()) == (proj, None), R(proj, within=mcp_server._session_folder()))
        r = mcp_server.call('ask', dict(prompt='x', folder=other))
        t("through the MCP tools a folder outside the session's project is refused", r.get('ok') is False and 'outside' in (r.get('error') or ''), r)
        r = mcp_server.call('batch', dict(jobs=[dict(prompt='x')], folder=ssh))
        t('and so is a dot-folder', r.get('ok') is False and '.ssh' in (r.get('error') or ''), r)
        t("job_status serves this project's jobs, not another project's",
          mcp_server.call('job_status', dict(job='proj/' + job)).get('ok') is True and mcp_server.call('job_status', dict(job='other/' + job)).get('ok') is False)
        t('a job id must have exactly the two generated components',
          not mcp_server.call('job_status', dict(job='proj/extra/' + job))['ok'])
        linked = os.path.join(mcp_server.AGENTS, 'proj', '20260101-120001-ask')
        os.symlink(os.path.join(mcp_server.AGENTS, 'other', job), linked)
        t('a linked directory is refused before reading results', not mcp_server.call('job_status', dict(job='proj/' + os.path.basename(linked)))['ok'])
        result = mcp_server.call('job_status', dict(job='proj/' + job, label='ask'))
        t('a labeled result includes the whole answer', len(result['results'][0]['answer']) == 7200)
        result = mcp_server.call('job_status', dict(job='proj/' + job, results=True))['results'][0]
        t('a summary still caps the answer and explains how to retrieve the rest', len(result['answer']) == 6000 and 'label' in result['note'])
        old = os.path.join(mcp_server.AGENTS, 'proj', job)
        for invalid_root in ('.', ['not a path']):
            llmshare._write(os.path.join(old, 'jobs.json'), dict(root=invalid_root, jobs=[]))
            t('legacy jobs require an absolute directory to establish ownership', not mcp_server.call('job_status', dict(job='proj/' + job))['ok'])
        llmshare._write(os.path.join(old, 'jobs.json'), dict(root=proj, jobs=[dict(label='item'), dict(label='item')]))
        llmshare._write(os.path.join(old, 'plan.json'), dict(jobs=['item', 'item-2']))
        llmshare._write(os.path.join(old, 'item-2.json'), dict(ok=True, answer='second item', result=False))
        result = mcp_server.call('job_status', dict(job='proj/' + job, label='item-2'))
        t('legacy batches read the result names the runner actually wrote', result['results'][0]['answer'] == 'second item')
        t('a false structured result survives labeled lookup', result['results'][0].get('result') is False)
        sibling = os.path.join(os.path.dirname(repo), 'group', 'repo')
        os.makedirs(sibling)
        os.environ['PWD'] = sibling
        t('a non-Git project under a shared parent is scoped to the session folder', mcp_server._session_folder().main == sibling)
        git('-C', sibling, 'init', '--template=')
        t('a nested repository is its own project', mcp_server._session_folder().main == sibling)
        t('a legacy job named for a shared parent still requires the saved project root',
          not mcp_server.call('job_status', dict(job='proj/' + job))['ok'])
        external = os.path.join(home, 'Documents', 'external-worktree')
        git('worktree', 'add', '--detach', external)
        os.environ['PWD'] = external
        scope = mcp_server._session_folder()
        t('an external worktree can use its own files and shares its main checkout’s job identity',
          scope.checkout == external and scope.main == repo and R(external, within=scope) == (external, None))
        with patch.object(mcp_server.batches, 'model_info', return_value=('test', 'a' * 64, 4096)):
            jid, _ = mcp_server.start('batch', [dict(prompt='x')], folder=external, within=scope)
        os.environ['PWD'] = repo
        t('the main checkout can read a job started in the external worktree', mcp_server.call('job_status', dict(job=jid))['ok'])
        twin = os.path.join(home, 'Documents', 'group2', os.path.basename(repo))
        os.makedirs(twin); git('-C', twin, 'init', '--template=')
        os.environ['PWD'] = twin
        t('independent repositories with the same name cannot read each other’s jobs', not mcp_server.call('job_status', dict(job=jid))['ok'])
        shared = os.path.join(mcp_server.AGENTS, 'group', job)
        os.makedirs(shared)
        llmshare._write(os.path.join(shared, 'jobs.json'), dict(root=sibling, jobs=[]))
        other_repo = os.path.join(os.path.dirname(sibling), 'sibling')
        os.makedirs(other_repo); git('-C', other_repo, 'init', '--template=')
        os.environ['PWD'] = other_repo
        t('sibling Git checkouts under one display name authorize neither legacy results nor files from each other',
          not mcp_server.call('job_status', dict(job='group/' + job))['ok'] and R(sibling, within=mcp_server._session_folder())[0] is None)
    finally:
        for k, v in (('HOME', saved[0]), ('PWD', saved[1])):
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v
        whois.ROOTS, mcp_server.AGENTS = saved[2], saved[3]


def test_name_tool(box):
    from localmodels import mcp_server, names
    names.FILE, names._cache['mtime'] = os.path.join(box, 'names.json'), None
    was = os.environ.get('PWD')
    os.environ['PWD'] = os.path.join(os.path.expanduser('~'), 'Documents', 'zz-folder-123', 'scripts')
    try:
        r = mcp_server.name_project('research', ['lab'], True)
        t("the name tool: the session's project folder and its former names show as the new name, private",
          r['ok'] and names.project('zz-folder-123') == 'research' and names.project('lab') == 'research' and names.private('research'), r)
        t('an empty name is refused, and nothing changes', not mcp_server.name_project('  ')['ok'] and names.project('lab') == 'research')
    finally:
        if was is None: os.environ.pop('PWD', None)
        else: os.environ['PWD'] = was


def test_suite_timeout(box):
    """A suite past its timeout ends with every process it started: subprocess.run's timeout kills the suite alone, and the
    gateways a suite starts lived on after it as orphans."""
    import subprocess
    from localmodels import cli
    pidfile = os.path.join(box, 'child.pid')
    script = ('import subprocess, sys, time\n'
              'c = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])\n'
              f'open({pidfile!r}, "w").write(str(c.pid))\n'
              'time.sleep(120)\n')
    from localmodels import routing
    run, timed_out = getattr(cli, '_suite', None), False
    if run:
        real = routing.ticks; routing.ticks = _ticks(20)       # a calm CPU, whatever this Mac's load: the timeout stands
        try: run([sys.executable, '-c', script], timeout=3)
        except subprocess.TimeoutExpired: timed_out = True
        finally: routing.ticks = real
    pid = int(open(pidfile).read()) if os.path.exists(pidfile) else None

    def alive():
        try: os.kill(pid, 0); return True
        except OSError: return False
    gone = bool(pid) and _sandbox.until(lambda: not alive(), 5)
    t('a suite past its timeout is stopped with the processes it started (cli._suite: a process group of its own)',
      bool(run) and timed_out and gone, (bool(run), timed_out, pid))
    if pid and alive(): os.kill(pid, 9)


def _ticks(busy):
    """CPU readings that say `busy` of every 100 ticks are busy (routing.ticks' shape)."""
    n = [0]
    def ticks():
        n[0] += 100; return (busy * n[0], 0, (100 - busy) * n[0], 0)
    return ticks


def test_suite_patience():
    """A suite still running at its timeout while this Mac's CPU is saturated is given longer (routing.Patience, the rule
    every deploy limit follows): with every core held by another program's work, the supervisor suite took 523 s against
    its 300 and was killed."""
    import subprocess
    from localmodels import cli, routing
    real, out = routing.ticks, None
    routing.ticks = _ticks(99)
    try:
        try: out = cli._suite([sys.executable, '-c', 'import time; time.sleep(2.5); print("finished")'], timeout=1).stdout.strip()
        except subprocess.TimeoutExpired: out = 'killed at its timeout'
    finally: routing.ticks = real
    t('a suite still running at its timeout on a saturated CPU is given longer, and finishes', out == 'finished', out)


def test_receipts(box):
    """A suite that passed on this very code by the same Python is held at the push, not run again; the version stamp of
    a release does not change the code, and any other change does."""
    import subprocess
    from localmodels import cli
    repo = os.path.join(box, 'receipts-repo')
    os.makedirs(os.path.join(repo, 'tests')); os.makedirs(os.path.join(repo, 'localmodels')); os.makedirs(os.path.join(repo, '.claude-plugin'))
    runs = os.path.join(box, 'receipts-runs')
    files = {'localmodels/__init__.py': "VERSION = '1.0.0'\n", '.claude-plugin/plugin.json': '{\n  "version": "1.0.0",\n  "name": "x"\n}\n',
             'tests/test_one.py': f"open({runs!r}, 'a').write('run\\n'); print('1 of 1 ok')\n", 'GUIDE.md': 'guide\n'}
    for path, text in files.items():
        with open(os.path.join(repo, path), 'w') as f: f.write(text)
    git = lambda *a: subprocess.run(['git', '-C', repo, *a], capture_output=True, text=True, check=True, env={**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_TEMPLATE_DIR': ''})
    git('init', '-q', '--template='); git('add', '-A'); git('-c', 'user.name=t', '-c', 'user.email=t@example.invalid', '-c', 'commit.gpgsign=false', 'commit', '-q', '-m', 'one')
    saved = cli.HOME, cli.TESTS, cli.swiftc
    cli.HOME, cli.TESTS, cli.swiftc = repo, ('test_one.py',), (lambda: None)
    count = lambda: len(open(runs).read().split()) if os.path.exists(runs) else 0
    try:
        first = cli.run_tests()
        t('the check runs a suite and passes it', count() == 1 and first and first[0][1], first)
        from localmodels import timings
        passes = lambda: [r for r in timings.history() if r['step'] == cli.SUITES and not r['run']]
        t("each suite's time is kept under the sandbox tests, and the whole pass's (timings.py)",
          timings.estimate('test_one.py', cli.SUITES) is not None and len(passes()) == 1, timings.history()[-2:])
        held = cli.run_tests(reuse=True)
        t('the push holds a suite that passed on this very code', count() == 1 and held[0][1] and 'held' in held[0][2], held)
        t('a pass with a suite held is not a time for the whole pass', len(passes()) == 1, passes())
        for path, old, new in (('localmodels/__init__.py', "'1.0.0'", "'1.0.1'"), ('.claude-plugin/plugin.json', '"1.0.0"', '"1.0.1"')):
            with open(os.path.join(repo, path)) as f: text = f.read()
            with open(os.path.join(repo, path), 'w') as f: f.write(text.replace(old, new))
        again = cli.run_tests(reuse=True)
        t("a release's version stamp leaves the receipt good", count() == 1 and 'held' in again[0][2], again)
        with open(os.path.join(repo, 'GUIDE.md'), 'a') as f: f.write('more\n')
        changed = cli.run_tests(reuse=True)
        t('any other change runs the suite again', count() == 2 and changed[0][1] and 'held' not in changed[0][2], changed)
        with open(os.path.join(repo, 'new_file.py'), 'w') as f: f.write('x = 1\n')
        cli.run_tests(reuse=True)
        t('a new file counts as a change', count() == 3)
        with open(os.path.join(repo, 'tests/test_one.py'), 'w') as f: f.write(f"open({runs!r}, 'a').write('run\\n'); print('FAIL  one'); raise SystemExit(1)\n")
        bad = cli.run_tests(); worse = cli.run_tests(reuse=True)
        t('a failing suite leaves no receipt', count() == 5 and not bad[0][1] and not worse[0][1], worse)
        import contextlib, io
        said = io.StringIO()
        with contextlib.redirect_stdout(said): code = cli.release_checks(None)
        line = next((l for l in said.getvalue().split('\n') if l.strip().startswith('FAIL')), '')
        t('the push names a failed suite\'s failing checks', code == 1 and 'test_one.py' in line and line.rstrip().endswith('one'), said.getvalue())
        t('the receipts live in the state folder', os.path.isdir(os.path.join(llmshare.SHARED, 'receipts')))
        with open(os.path.join(repo, 'tests/test_one.py'), 'w') as f: f.write(f"open({runs!r}, 'a').write('run\\n'); print('1 of 1 ok')\n")
        cli.run_tests(reuse=True)
        today, ran = cli.run_tests(reuse=True)[0][2], count()
        t('a held suite says when it passed', re.search(r'held: passed on this code at (\d{4}-\d\d-\d\d )?\d\d:\d\d\)$', today), today)
        noon = time.mktime((2026, 6, 10, 12, 0, 0, 0, 0, -1))
        t('a receipt from today gives the time alone, an older one the date too',
          cli._held_at(noon, noon + 3600) == '12:00' and cli._held_at(noon, noon + 2 * 86400) == '2026-06-10 12:00',
          (cli._held_at(noon, noon + 3600), cli._held_at(noon, noon + 2 * 86400)))
        path = cli._receipt_path(cli.code_digest(), 'test_one.py', cli._interp(cli.PY))
        with open(path) as f: kept = json.load(f)
        kept['at'] -= 3 * 86400
        with open(path, 'w') as f: json.dump(kept, f)
        older = cli.run_tests(reuse=True)[0][2]
        t('an older receipt has no age limit, and says the day too', count() == ran and re.search(r'held: passed on this code at \d{4}-\d\d-\d\d \d\d:\d\d\)$', older), older)
    finally: cli.HOME, cli.TESTS, cli.swiftc = saved


def test_receipt_failures(box):
    """A suite run again on the same code that fails, or runs past its timeout, loses its receipt, on either Python and
    for the app's tests; a receipt that cannot be read whole is no receipt, and the suite runs."""
    import subprocess
    from localmodels import cli
    repo = os.path.join(box, 'receipts-fail-repo')
    os.makedirs(os.path.join(repo, 'tests')); os.makedirs(os.path.join(repo, 'app', 'tests'))
    flag, runs = os.path.join(box, 'receipts-fail-flag'), os.path.join(box, 'receipts-fail-runs')
    suite = (f"import os; open({runs!r}, 'a').write('run\\n'); print('1 of 1 ok'); "
             f"raise SystemExit(1 if os.path.exists({flag!r}) else 0)\n")
    for name in ('test_one.py', 'test_batches.py'):
        with open(os.path.join(repo, 'tests', name), 'w') as f: f.write(suite)
    with open(os.path.join(repo, 'app', 'tests', 'main.swift'), 'w') as f: f.write('\n')
    git = lambda *a: subprocess.run(['git', '-C', repo, *a], capture_output=True, text=True, check=True, env={**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_TEMPLATE_DIR': ''})
    git('init', '-q', '--template='); git('add', '-A'); git('-c', 'user.name=t', '-c', 'user.email=t@example.invalid', '-c', 'commit.gpgsign=false', 'commit', '-q', '-m', 'one')
    names = ['test_one.py', 'test_batches.py', 'test_menubar.swift']
    saved = cli.HOME, cli.TESTS, cli.swiftc, cli._interp_swift, cli.app_tests, cli._suite
    cli.HOME, cli.TESTS = repo, ('test_one.py', 'test_batches.py')
    cli.swiftc, cli._interp_swift = (lambda: '/usr/bin/true'), (lambda: 'swiftc for the test')
    cli.app_tests = lambda: ('test_menubar.swift', not os.path.exists(flag), 'app ok')
    count = lambda: len(open(runs).read().split()) if os.path.exists(runs) else 0
    try:
        digest, interp = cli.code_digest(), cli._interp(cli.PY)
        old = '/usr/bin/python3'
        ok39 = (os.path.exists(old) and os.path.realpath(old) != os.path.realpath(cli.PY)     # as run_tests picks it
                and subprocess.run([old, '-c', 'import sys; sys.exit(sys.version_info < (3, 9))'], capture_output=True, timeout=30).returncode == 0)
        interp39 = cli._interp(old) if ok39 else None
        if interp39: names.append('test_batches under 3.9.py')
        interps = {'test_menubar.swift': 'swiftc for the test', 'test_batches under 3.9.py': interp39}
        have = lambda: {n for n in names if cli.receipt(digest, n, interps.get(n, interp))}
        first = cli.run_tests()
        t('every suite that passed has a receipt', all(x[1] for x in first) and have() == set(names), (first, have()))
        open(flag, 'w').close()
        failed = cli.run_tests()
        t('a suite run again on the same code that fails loses its receipt: each Python, and the app', not any(x[1] for x in failed)
          and have() == set(), (failed, have()))
        os.remove(flag)
        cli.run_tests()
        cli._suite = lambda argv, timeout=300: (_ for _ in ()).throw(subprocess.TimeoutExpired(argv, timeout))
        timed = cli.run_tests()
        cli._suite = saved[5]
        t('a suite past its timeout loses its receipt', have() == {'test_menubar.swift'}, (timed, have()))
        t('removing a receipt that is not there is no error', cli.drop_receipt(digest, 'test_one.py', interp) is None)
        cli.run_tests()
        path = cli._receipt_path(digest, 'test_one.py', interp)
        good = dict(digest=digest, name='test_one.py', interp=interp, note='1 of 1 ok', at=time.time())
        nested = '[' * 100000 + ']' * 100000              # deeper than the parser goes
        for bad in ([], 'text', dict(good, at='invalid'), dict(good, at=None), dict(good, note=7), dict(good, at=True), nested):
            with open(path, 'w') as f: f.write(bad if bad is nested else json.dumps(bad))
            before = count()
            try: out, err = cli.run_tests(reuse=True), None
            except Exception as e: out, err = None, e
            t(f'an unusable receipt ({json.dumps(bad)[:40]}) is no receipt: the suite runs', err is None and cli.receipt(digest, 'test_one.py', interp) is not None
              and count() > before and out[0][1] and 'held' not in out[0][2], err or out)
    finally:
        cli.HOME, cli.TESTS, cli.swiftc, cli._interp_swift, cli.app_tests, cli._suite = saved


def test_check_holds():
    """localmodels check holds each sandbox suite on its receipt, as the push does; --fresh runs every suite."""
    from localmodels import cli
    class Stop(Exception): pass
    seen = []
    def suites(quiet=False, reuse=False):
        seen.append(reuse); raise Stop
    import contextlib, io
    real = cli.run_tests
    cli.run_tests = suites
    try:
        for fresh in (False, True):
            try:
                with contextlib.redirect_stdout(io.StringIO()): cli.check(fresh=fresh) if fresh else cli.check()
            except Stop: pass
    finally: cli.run_tests = real
    t('the check holds a suite that passed on this code (reuse), and --fresh runs them all', seen == [True, False], seen)
    got = []
    real = cli.check
    cli.check = lambda fresh=False: got.append(fresh) or 0
    try: codes = [cli.main(['check']), cli.main(['check', '--fresh']), cli.main(['check', '--other'])]
    finally: cli.check = real
    t('localmodels check --fresh reaches the check, and no other option does', got == [False, True] and codes[:2] == [0, 0] and codes[2] == 2, (got, codes))


def dashboard_generations():
    from contextlib import ExitStack
    from unittest.mock import patch
    from localmodels import dash, runs
    old, current = '1' * 32, '2' * 32
    marks = [dict(project='lab', run='nightly', run_id=rid, pid=pid, state='queued')
             for pid, rid in [(1, old), (2, current), (3, old), (3, current), (4, None), (5, current), (5, None)]]
    plan = dict(project='lab', name='nightly', kind='run', started=100, run_id=current)
    with ExitStack() as stack:
        for owner, name, result in [(dash, 'live_runs', {('lab', 'nightly'): plan}), (dash, 'lmstudio', dict(models=[])),
                                    (dash, 'every', {}), (dash, 'gateway_pids', set()), (dash.sessions, 'root_title', (None, None)),
                                    (llmshare, 'inflight', marks), (llmshare, 'leases', []), (runs, 'current', plan), (runs, 'pauses', [])]:
            stack.enter_context(patch.object(owner, name, return_value=result))
        rows = {u['pid']: u for u in dash.users(shown=False)}
    t('only the process with the exact current generation gets its progress and run control',
      rows[2]['batch']['run_id'] == rows[2]['pause_key'] == current and rows[2]['pause_scope'] == 'run'
      and all(rows[i]['batch'] is None and rows[i]['pause_key'] is None for i in (1, 3, 4, 5)))


def main():
    box = tempfile.mkdtemp(prefix='localmodels-codetest-')
    try:
        print('no exception is swallowed silently')
        bad = silent_handlers()
        t('every broad handler records the error in the error record, or says why not (# not recorded: ...)', not bad, '; '.join(bad))
        bad = unimported_siblings()
        t("every sibling module a function uses (name.attr) is imported where that function can see it", not bad, '; '.join(bad))
        bad = unsure_reads()
        t("a decision on LM Studio's listing takes its own read's outcome (loaded(..., sure=True)); read_ok() only on the screens", not bad, '; '.join(bad))
        reuse = [f for f in os.listdir(os.path.join(ROOT, 'localmodels')) if f.endswith('.py') and 'SO_REUSEPORT' in open(os.path.join(ROOT, 'localmodels', f)).read()]
        t('no SO_REUSEPORT anywhere: one listening socket per address, shared by inheritance', not reuse, reuse)
        py39 = '/usr/bin/python3'
        if os.path.exists(py39):
            import subprocess
            r = subprocess.run([py39, '-c', 'import sys, py_compile, glob; [py_compile.compile(f, doraise=True, cfile=None, optimize=-1) or None for f in glob.glob(sys.argv[1] + "/*.py")]; print(sys.version_info[:2])',
                                os.path.join(ROOT, 'localmodels')], capture_output=True, text=True, env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONPYCACHEPREFIX=os.path.join(box, 'pyc')))
            t(f'every module compiles under {py39} (the oldest Python the hub supports)', r.returncode == 0, (r.stdout + r.stderr)[-300:])
        print("the dashboard's script")
        dashboard_generations()
        page = open(os.path.join(ROOT, 'localmodels', 'dash.html')).read()
        missing = js_undefined(page)
        t('every name it calls or passes as a callback is defined in the page or by the browser', not missing, ', '.join(missing))
        t("a peer that is not up: the peers chip says why, since when and when the next poll comes, and a poll-now button posts /hub/link",
          'id="poll-now"' in page and "fetch('/hub/link', {method: 'POST'})" in page and 'next poll in' in page and 'p.since' in page and 'p.why' in page)
        t("the color setting: Haedo Labs™ Sapphire is the default, with the system accent (/hub/accent) and one's own color, kept per browser",
          '<option value="sapphire">color: Haedo Labs™ Sapphire</option>' in page and "fetch('/hub/accent')" in page and 'type="color" id="accent-own"' in page
          and "localStorage.setItem('lm-accent'" in page and 'style="fill: var(--brand)"' in page)
        t('opportunistic work on the page: the classification beside the kind, deferred requests counted apart from paused ones with the reason, '
          'said once in a run block, and the batch profile named on a heavy run it does not defer for',
          'function deferralWords(u)' in page and "[u.deferred, 'deferred']" in page and "' · opportunistic'" in page
          and "'batch profile: no deferral for heavy runs'" in page and 'deferredTag ? counts' in page and "!(tagged && u.deferred && w.startsWith('deferred: '))" in page)
        t('a run is a block of the Runs panel, under the tiles: who sent it (its program and process, its session), when it started and how long it has run, '
          'its items by phase and when it is done, and its work over the last hour (per item, per request, where it answers, failures, its pace)',
          'id="runs-card"' in page and "guard('Runs', renderRuns)" in page and 'function runBlock(u, batches)' in page and "'sent by'" in page and "'session'" in page
          and 'started ${dayClock(b.started)} · running ${span(elapsed)}' in page and "stat('items/h'" in page and "stat('time/item'" in page and "stat('req/item'" in page
          and "stat('tok/item'" in page and "stat('in flight'" in page and '[where, agents.length ?' in page and "stat('failed'" in page and 'function paceSpark(s)' in page
          and "phaseBar(b, 'segbar')" in page and 'id="users"' not in page and 'id="run-tile"' not in page)
        t('the dashboard switches models: a button on Loaded models, a dialog that says what is unloaded and loaded, and its outcome',
          'id="use-open"' in page and '<dialog id="use"' in page and "get('/hub/models')" in page and "fetch('/hub/use'" in page
          and 'S.model_switch' in page and 'Model switch failed' in page)
        t('switch requests show on Loaded models: a row for each model asked for and not loaded yet (its project, the work queued, why it waits), '
          'the request that keeps a loaded model, and what loads back when',
          'function demandRows(' in page and 'S.switch_requests' in page and "demandRows(fams)" in page and 'queued' in page[page.find('function demandRows('):]
          and 'loads back' in page[page.find('function demandRows('):] and 'kept for' in page[page.find('function demandRows('):])
        head = page[page.find('<header>'):page.find('</header>')]
        t("no row of its own for the alerts: they sit in the header's second row, between the window and the actions, the banner with them",
          'class="hrow two"' in head and 'id="alerts"' in head and 'id="banner"' in head and head.find('id="range"') < head.find('id="alerts"') < head.find('id="power"')
          and '.wrap { height: 100vh; display: grid; grid-template-rows: auto auto auto minmax(0, 3fr) minmax(0, 2fr) auto;' in page)
        one, two = head[:head.find('class="hrow two"')], head[head.find('class="hrow two"'):]
        t("the header's first row holds the hub's own status chips at their full width (the subtitle yields to them); the extensions sit in the second row, "
          'between the alerts and the actions, and give way to an alert',
          'id="ext-chips"' not in one and two.find('id="alerts"') < two.find('id="ext-chips"') < two.find('id="power"')
          and '.hrow.one { display: flex;' in page and '.h-status { flex: 0 1 auto;' in page and 'minmax(0, 62%)' not in page
          and '.hrow.two { display: grid; grid-template-columns: auto minmax(0, 1fr) minmax(0, max-content) auto;' in page
          and '.hrow.two:has(#alerts > .alert, #banner.on) { grid-template-columns: auto minmax(30%, 1fr) minmax(0, max-content) auto; }' in page)
        figures = re.search(r"const FIGURES = \[([^\]]*)\]", page)
        figures = re.findall(r"'([^']+)'", figures.group(1)) if figures else []
        drawn = re.findall(r"\n    stat\('([^']+)'", page)
        t("a run's figures are named once, in the Runs panel's head, on the run's own grid: each figure sits in the column of its name, and keeps the name for a screen reader",
          figures and drawn == figures and 'grid-column:${FIGURES.indexOf(k) + 1}' in page and '.runrow, #runs-head { display: grid; grid-template-columns:' in page
          and '<div class="rstats" id="runs-cols"' in page and "FIGURES.map(k => el('span', {}, k))" in page and "el('span', {class: 'k'}, k)" in page, (figures, drawn))
        t('a SoC tile too narrow for the peers\' GPU and CPU shows each peer\'s GPU alone, the whole line on hover',
          "if (c && away.length && f.scrollWidth > f.clientWidth + 1)" in page and "f.title = away.join(' · ')" in page
          and "delete f.dataset.cut; f.removeAttribute('title');" in page)
        t('the Runs panel takes at most its share of the height under the tiles, so the models, the lists and the charts keep theirs: paused runs fold to one line, '
          'then the others from the last, then what is left out is counted and named in words; a page that scrolls folds nothing',
          'const RUNS_SHARE = 0.45;' in page and 'function fitRuns(card, box)' in page and "steady($('runs-card'), 'runs', fitRuns($('runs-card'), box));" in page
          and 'Math.min(h.px, most)' in page and '.runrow.fold .rsub' in page and 'more not shown`' in page and "overflowY !== 'hidden') return Infinity" in page)
        t("a short window hides each card's description, which its title's tooltip keeps, and gives the line to the content",
          '@media (max-height: 900px) and (min-height: 701px) and (min-width: 1101px) { .row .hint { display: none; } }' in page and "guard('card descriptions', hintTips)" in page)
        t("Loaded models puts a model's details beside its name before it drops a replica's state, and never scales the modules into the state beside them",
          "['tight', 'inline', 'compact', 'dense', 'cols']" in page and "box.querySelectorAll('.slots')].some(e => e.scrollWidth > e.clientWidth + 1)" in page)
        kp = page[page.find('<section class="kpis">'):page.find('</section>', page.find('<section class="kpis">'))]
        t("a tile is two lines: its label, then its value with its detail beside it (the memory meter a hairline along its foot, the SoC chip beside both)",
          kp.count('class="vrow"') == 6 and '<div class="foot" id="k-ans-f">' in kp and kp.find('id="k-ans"') < kp.find('id="k-ans-f"') < kp.find('Queued')
          and 'class="meter edge"' in kp and kp.find('class="pkg"') < kp.find('SoC load'))
        ra, rb = page.find('<section class="row a">'), page.find('<section class="row b">')
        t('the models and memory up top, in the taller row (3fr) beside recent requests; the trend charts and the sessions in the shorter row (2fr) below',
          '.wrap { height: 100vh; display: grid; grid-template-rows: auto auto auto minmax(0, 3fr) minmax(0, 2fr) auto;' in page and '.wrap.peers {' not in page
          and '.row.a { grid-template-columns: minmax(0, 5fr) minmax(0, 4fr) minmax(0, 5fr); }' in page and '.row.b { grid-template-columns: repeat(3, minmax(0, 3fr)) minmax(0, 4fr); }' in page
          and '<section class="row c">' not in page
          and ra < page.find('id="models"') < page.find('<h2>Memory used</h2>') < page.find('<h2>Recent requests</h2>') < rb
          < page.find('<h2>Concurrent requests</h2>') < page.find('<h2>Throughput</h2>') < page.find('<h2>Requests by project</h2>') < page.find('<h2>Sessions and clients</h2>'))
        t('the boxes hold still across refreshes: tiles take fixed shares of the row (never their text\'s width), each header row is one line '
          '(the chips shrink, a second alert waits behind "+N more"), a legend stays on one line, and the Runs panel\'s height is held (it grows at once, '
          'and shrinks only after a minute of needing less)',
          '.kpis > .card { flex: 1 1 0; min-width: 0; }' in page and '.h-status, .h-ext { flex-wrap: nowrap;' in page and 'id="alerts-more"' in page
          and '.legend { display: flex; flex-wrap: nowrap;' in page and 'function steady(box, key, most = Infinity)' in page and "steady($('runs-card'), 'runs'," in page
          and 'STEADY_FOR = 60000' in page)
        t('a run is paused and resumed from its block in the Runs panel (and a project from its client line, a coding session from its row, a pause with no request '
          'now from its own line): POST /hub/pause or /hub/resume with the opaque key (a session\'s ID for a session), the button busy until the snapshot shows the change, '
          'the run marked paused with its requests finishing and held; a session row\'s narrow last column holds its control alone, its state on the line below',
          'function pauseButton(key, paused, what)' in page and "fetch('/hub/' + want" in page and "key.startsWith('s:') ? {session: key.slice(2)} : {key}" in page
          and "pauseButton('s:' + c.id, c.paused, 'session')" in page and 'const state = control || (' in page
          and page.count("pauseButton(u.pause_key, u.paused, u.pause_scope)") == 2 and '(S.paused || [])' in page
          and "el('span', {class: 'ptag'}, 'paused')" in page and '${u.held} held`' in page and "'runrow paused'" in page)
        t("the Runs panel holds runs only (and submitted batches, and pauses with no request now); a client with no run is a row of Sessions and clients, "
          "bottom right: its program, project, the kind in words (an ask is a local agent) with its session, and what it is doing (an idle one: listed until "
          "its lease ends); it offers \"pause project\" only while it has requests answering or queued, and a press that spans a redraw still counts",
          '<h2>Sessions and clients</h2>' in page and 'function clientRow(u)' in page and '...clients.map(clientRow)' in page and 'rest.map(line)' not in page
          and "ask: 'local agent (ask)'" in page and 'const active = u.answering || u.waiting || u.held || u.blocked;' in page
          and "...(u.paused || active ? [' ', pauseButton(u.pause_key, u.paused, u.pause_scope)] : [])" in page
          and "what === 'project' ? 'pause project' : 'pause'" in page and 'listed until its lease ends, 2 min after its last request' in page
          and "'idle (lease held)'" not in page and 'function keepButtons(box, draw)' in page and "keepButtons($('sessions')" in page
          and "for (const id of ['runs', 'sessions']) $(id).addEventListener('click', pauseClick);" in page)
        t('an empty Runs panel says nothing is going on only when no program is at work: programs sending requests with no run are counted, '
          'and so is work screenshot mode hides',
          "const busy = u => u.answering || u.waiting || u.held || u.blocked || u.direct, n = rest.filter(busy).length;" in page
          and "'No run is going on.'" in page and 'with no named run (X-Run): Sessions and clients, below.`' in page
          and "S.presenting && [...(S.users || []).filter(u => busy(u) || u.batch), ...(S.declared || [])].some(x => unlisted(x.project)) ? 'No run of the projects screenshot mode shows.'" in page)
        t("the heavy-run queue (the snapshot's heavy, heavy.queue) is drawn in the Runs panel: the run holding the turn with its project, start, "
          "time so far and estimate (or over it, or no earlier run), then each waiter in order with how long it has waited and when its turn comes; "
          "nothing when the queue is empty",
          'function heavyLines(q)' in page and 'if (!q) return null;' in page and 'const hq = heavyLines(S.heavy);' in page and 'if (hq) out.push(hq);' in page
          and "el('span', {class: 'ptag'}, 'heavy run')" in page and '`waiting ${i + 1}`' in page and 'started ${dayClock(q.since' in page
          and 'running ${span(q.seconds)}' in page and 'expected, ~${span(q.left)} left' in page and 'over its ~${span(q.expect)}' in page
          and 'no earlier run on this Mac' in page and 'waiting ${span(w.seconds)} for the heavy-run turn' in page and '; no estimate: a run ahead has no earlier run on this Mac' in page and 'turn ~${finishAt(now + w.turn_in)}' in page
          and '.lines { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));' in page and "{class: 'lines heavyq'}" in page and '.ptag.q {' in page)
        t("each phase leads with its state in words (now, next, later, done), in a run's block",
          "const STATE = {running: 'now', waiting: 'next', later: 'later', done: 'done'}" in page and "el('i', {class: 'state'}, STATE[s])" in page
          and 'function phaseStates(ps)' in page and "tag('later'," in page and 'phaseWords(b)' in page)
        t("the Queued tile's parts come from the reading its number does, so they add up",
          "`${waiting - people} batch · ${people} interactive`" in page and 'q.others' not in page)
        t('the throughput tile reads at least one bucket of the chart in every window, and says how long a span',
          'per = Math.max(1, Math.round(60 / H.step))' in page and "tokens/s, last ${per * H.step > 90 ? span(per * H.step) : 'minute'}" in page)
        t('routine upkeep (a recycle) is one line naming the replica, with the gateway\'s whole account on hover',
          'function recycleWords(r)' in page and "title: S.recycle.words" in page and 'function copyWords(id)' in page)
        t('the check catches the kind of slip it is for (a helper removed while still passed as a callback)',
          js_undefined('<script>function a(xs) { return xs.map(short).join(", "); }</script>') == ['short'])
        print('the inventories kept by hand')
        import glob
        from localmodels import cli, mcp_server
        suites = sorted(os.path.basename(f) for f in glob.glob(os.path.join(ROOT, 'tests', 'test_*.py')))
        t('every suite in tests/ is one that check and publish run (cli.TESTS)', suites == sorted(cli.TESTS), (suites, cli.TESTS))
        tools = [x['name'] for x in mcp_server.TOOLS]
        lists = {f: open(os.path.join(ROOT, f)).read() for f in ('localmodels/mcp_server.py', 'README.md', '.claude-plugin/plugin.json', 'commands/setup.md')}
        rows = {f: [l for l in text.split('\n') if 'job_status' in l and 'swap_check' in l and 'tools' in l.lower()] for f, text in lists.items()}
        missing = {f: [n for n in tools if not ls or not all(re.search(rf'\b{n}\b', l) for l in ls)] for f, ls in rows.items()}
        t('every MCP tool is named where the tools are listed (module docstring, README, plugin manifest, setup command)', not any(missing.values()), missing)
        print("what a client sent stays out of the hub's records")
        from localmodels import gateway, whois
        apps = [whois._app(a) for a in (['node', '-e', 'fetch("a secret prompt")'], ['python3', '-X', 'dev', '-c', 'print("secret")'],
                                         ['/usr/bin/perl', '-p', '-e', 's/x/secret/'], ['python3', 'tools/run.py', '--x'], ['python3', '-m', 'pkg.mod'])]
        t("inline code (-c, -e, -p, --eval) is never a client's name, only its interpreter's", apps == ['node', 'python', 'perl', 'run.py', 'pkg.mod'], apps)
        w = [gateway.peer_words(x) for x in ('Error rendering prompt: "the text of a prompt"', 'RuntimeError: [METAL] Command buffer execution failed: Insufficient Memory', None)]
        t("a peer's error text is recorded only as the engine's failure words, never as it came (it can quote a prompt)", w == ['', 'Insufficient Memory', ''], w)
        print('the error record')
        test_record(box)
        test_mcp_stdout(box)
        peers_guide = mcp_server.guide('Peers')
        t('the MCP guide returns a whole operational section, with no silent 12,000-character cutoff',
          peers_guide.get('ok') and len(peers_guide.get('text', '')) > 12000 and 'FileVault' in peers_guide['text']
          and 'peer remove' in peers_guide['text'], len(peers_guide.get('text', '')))
        print("a project names itself (the name tool)")
        test_name_tool(box)
        print("the local agents read only the session's own project")
        test_recent_requests(box)
        test_agent_roots(box)
        print('requests to this Mac never go through a proxy')
        test_no_proxy(box)
        print('localmodels check stops a suite past its timeout with what it started')
        test_suite_timeout(box)
        test_suite_patience()
        print('the push holds what the check passed on the same code')
        test_receipts(box)
        test_receipt_failures(box)
        test_check_holds()
    finally: shutil.rmtree(box, ignore_errors=True)
    t('no hub path points into the live state folder (tests/_sandbox.py)', not _sandbox.stray(), _sandbox.stray())
    print(f'{sum(ok)} of {len(ok)} ok')
    return 0 if all(ok) else 1


if __name__ == '__main__':
    sys.exit(main())
