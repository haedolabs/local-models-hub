"""claims - which coding session works in which checkout and holds which files, read from the claim files another tool
keeps. Read only.

Where several coding sessions (Claude Code, Codex, OpenCode, Kimi, Antigravity) work in the same repositories, a tool can
give each session a claim on the checkout it writes in, holding the files it changed, so that two sessions never write the
same files at once. The hub shows those claims beside the sessions and the requests they send, each session by its title
where the hub knows it (titled). It never writes, releases or overrides a claim: a claim may name the command that releases it, which the
screens show and never run.

The setting, in models.json: "claims": {"dir": "<folder>"}, unset by default (then no claim is read); optional
"ttl_hours" (4) and "refusals" (a JSON-lines file of the claims the tool refused).

A claim is a JSON object in <folder>/*.json, one per session and checkout (schema 2; schema 1 has no files or turn):
  schema        2; a file without it is read as 1, a later schema as far as these fields go
  harness       claude-code, codex, opencode, kimi, antigravity, or shell (a claim taken from a terminal)
  session       the session's ID: the variable its harness sets for the tools it starts (llmshare.HARNESSES)
  repo, top     the repository's main checkout (its project: whois.project_of), and the checkout held: the same, or a
                linked worktree
  branch        the checkout's branch
  since         when the session took the claim (Unix time)
  task, model   what the session said it is doing (free text, shown where a session title is), the model it runs on
  pid           the harness's process; pid_started, its start time as `ps -o lstart=` prints it
  files         the files the session holds, from the checkout's top: those it changed that are not yet committed (a
                folder for many under it). Absent for a session whose harness does not report each change: it holds
                what changed after it began, which only a reading of the checkout tells
  turn, turn_at 'working' while the session is in a turn, 'idle' between turns, and since when
  superseded    {by, reason, at}: another session went ahead over it; the claim stays live, set aside for that session
  release       a command that releases the claim
The file's modification time is the session's last activity. A claim is live while its file was modified within
ttl_hours and its process runs, started at pid_started (a pid the system reused does not keep a claim live).

A refusal is one line of the refusals file: {at, harness, session, repo, top, why, held_by: [{harness, session}]}.
"""
import json, os, re, subprocess, threading, time

from . import llmshare, names, whois

SCHEMA = 2
TTL_HOURS = 4
FILES_KEPT = 200        # the files of one claim the hub keeps (its count is kept whole)
FILES_READ = 5000       # the entries of one claim's list the hub reads at most
PEER_FILES = 20         # the files of one claim a peer report carries (its count is kept whole)
PEER_BYTES = 262144     # the claims of one peer report, as JSON, at most: a peer's whole answer is read up to 4 MB
LIVE_FOR = 5            # seconds a reading of the claims' processes (ps) is reused
CURRENT_FOR = 2         # seconds the live claims are reused across one screen's readings
REFUSALS_TAIL = 65536   # bytes read from the end of the refusals file
REFUSALS_WITHIN = 3600  # the refusals a screen shows: the last hour's
LEFT_SHOWN = 20         # the claims no longer live that a screen lists, the most recently active first
_files = {}             # path -> ((mtime_ns, size), claim): a file is parsed again only when it changed
_ps = {'at': 0.0, 'pids': None, 'found': {}}
_now = {'at': 0.0, 'key': None, 'claims': []}
_ref = {'key': None, 'rows': []}
_lock = threading.Lock()


def settings():
    """-> (folder, ttl in seconds, refusals file) from models.json; folder None when claims are not set up."""
    c = llmshare.settings().get('claims')
    if not isinstance(c, dict) or not isinstance(c.get('dir'), str) or not c['dir'].strip(): return None, TTL_HOURS * 3600, None
    ttl = c.get('ttl_hours', TTL_HOURS)
    ref = c.get('refusals')
    return (os.path.expanduser(c['dir'].strip()), float(ttl) * 3600,
            os.path.expanduser(ref.strip()) if isinstance(ref, str) and ref.strip() else None)


def client(harness):
    """A harness as the screens name it: Claude Code, Codex, OpenCode, Kimi, Antigravity, shell."""
    return 'shell' if harness == 'shell' else llmshare.HARNESS_NAMES.get(harness) or (llmshare.clean(harness, 40) or 'unknown')


def _text(v, n):
    """A claim's text field as one line of at most n characters; None for none. Half a surrogate pair, which JSON can
    carry and a terminal cannot print, becomes U+FFFD."""
    if not isinstance(v, str): return None
    return llmshare.clean(re.sub('[\ud800-\udfff]', '\ufffd', v), n) or None


def _num(v):
    """A time in Unix seconds, or None: NaN, infinities, and times the clock functions cannot show are dropped."""
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 2 ** 34 else None


def _path(v):
    v = _text(v, 1024)
    try: return os.path.realpath(v) if v and v.startswith('/') else None
    except ValueError: return None                          # a path this Mac cannot encode


def repo_name(repo):
    """A repository as the screens name it: its folder below ~/Projects (or another projects folder), else its own name."""
    if not repo: return None
    for r in whois.ROOTS:
        if repo.startswith(r + '/'): return repo[len(r) + 1:]
    return os.path.basename(repo.rstrip('/')) or repo


def _who(d):
    """{harness, client, session} from a record's own fields."""
    h = _text(d.get('harness'), 40) if isinstance(d, dict) else None
    return dict(harness=h, client=client(h), session=_text(d.get('session'), 200) if isinstance(d, dict) else None)


def _claim(d, path, mtime):
    """A claim file's record as the hub keeps it: the schema's fields, checked one by one, so an odd field drops alone."""
    repo, top = _path(d.get('repo')), _path(d.get('top'))
    repo, top = repo or top, top or repo
    pid = d.get('pid')
    sup = d.get('superseded') if isinstance(d.get('superseded'), dict) else None
    schema = d.get('schema', 1)
    return dict(_who(d), id=os.path.basename(path)[:-5], schema=schema if isinstance(schema, int) and not isinstance(schema, bool) else 1,
                project=whois.project_of(repo), repo=repo, top=top, checkout=repo_name(repo),
                worktree=os.path.basename(top) if top and repo and top != repo else None, branch=_text(d.get('branch'), 200),
                since=_num(d.get('since')), last=mtime, task=_text(d.get('task'), 200), model=_text(d.get('model'), 80),
                pid=pid if isinstance(pid, int) and not isinstance(pid, bool) and 0 < pid < 2 ** 31 else None,
                pid_started=d.get('pid_started') if isinstance(d.get('pid_started'), str) else '',
                superseded=dict(by=_text(sup.get('by'), 120), reason=_text(sup.get('reason'), 200), at=_num(sup.get('at'))) if sup else None,
                release=_text(d.get('release'), 400), **_state(d))


def _file_list(v):
    """A claim's files, each a path from its checkout's top, how many there are, and whether there are more than were
    read: (None, None, False) where the claim lists none (schema 1, or a harness that does not report each change), else
    at most FILES_KEPT of them, the count of the first FILES_READ entries, an odd one (not text, absolute, or reaching
    above the top) dropped alone, and whether the list went on past them."""
    if not isinstance(v, list): return None, None, False
    good = [f for f in (_text(x, 1024) for x in v[:FILES_READ])
            if f and not f.startswith('/') and '..' not in f.split('/')]
    return good[:FILES_KEPT], len(good), len(v) > FILES_READ


def _count(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 2 ** 31 else None


def _state(d, sent=False):
    """{files, files_count, files_more, turn, turn_at} from a claim, or (sent) a peer's report of one, which carries its
    count."""
    turn = d.get('turn') if d.get('turn') in ('working', 'idle') else None
    files, count, more = _file_list(d.get('files'))
    if sent and files is not None:
        count, more = max(len(files), _count(d.get('files_count')) or 0), d.get('files_more') is True
    return dict(files=files, files_count=count, files_more=more, turn=turn, turn_at=_num(d.get('turn_at')) if turn else None)


def _read(path):
    """One claim file, parsed again only when it changed. A file caught mid-write (a writer that does not replace it
    whole) keeps its last good reading until it parses again; one that never parsed is left out."""
    try: st = os.stat(path)
    except OSError: return None
    key, hit = (st.st_mtime_ns, st.st_size), _files.get(path)
    if hit and hit[0] == key: return hit[1]
    try:
        with open(path, encoding='utf-8') as f: d = json.load(f)
        if not isinstance(d, dict): raise ValueError('a claim is a JSON object')
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return dict(hit[1], last=st.st_mtime) if hit else None
    rec = _claim(d, path, st.st_mtime)
    _files[path] = (key, rec)
    return rec


def load():
    """Every claim file in the folder, live or not: [claim], the most recently active first; [] when none is set up."""
    folder = settings()[0]
    if not folder: return []
    try: paths = {os.path.join(folder, n) for n in os.listdir(folder) if n.endswith('.json') and not n.startswith('.')}
    except OSError: paths = set()
    with _lock:
        for p in [p for p in _files if p not in paths]: _files.pop(p, None)
        out = [c for c in map(_read, sorted(paths)) if c]
    return sorted(out, key=lambda c: -c['last'])


def started(pids):
    """Each running pid's start time as `ps -o lstart=` prints it, the reading the claim tool takes; '' for a process ps
    did not list that still answers signal 0 (a sandbox may deny ps). Reused for LIVE_FOR seconds."""
    pids = sorted({p for p in pids if p})
    if not pids: return {}
    with _lock:
        if _ps['pids'] == pids and time.time() - _ps['at'] < LIVE_FOR: return dict(_ps['found'])
    found = {}
    try:
        out = subprocess.run(['/bin/ps', '-o', 'pid=,lstart=', '-p', ','.join(map(str, pids))], capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2 and parts[0].isdigit(): found[int(parts[0])] = parts[1].strip()
    except (OSError, subprocess.SubprocessError): pass
    for pid in pids:
        if pid in found: continue
        try: os.kill(pid, 0)
        except PermissionError: pass
        except OSError: continue
        found[pid] = ''
    with _lock: _ps.update(at=time.time(), pids=pids, found=found)
    return dict(found)


def live(claims, now=None):
    """The claims still live: modified within the TTL, their process running and started when the claim says."""
    now, ttl = now or time.time(), settings()[1]
    fresh = [c for c in claims if now - c['last'] <= ttl]
    running = started(c['pid'] for c in fresh)
    return [c for c in fresh if c['pid'] in running
            and (not c['pid_started'] or not running[c['pid']] or c['pid_started'] == running[c['pid']])]


def current(fresh=False):
    """This Mac's live claims, as recorded (no names applied), reused for CURRENT_FOR seconds."""
    key = settings()
    with _lock:
        if not fresh and _now['key'] == key and time.time() - _now['at'] < CURRENT_FOR: return list(_now['claims'])
    cs = live(load()) if key[0] else []
    with _lock: _now.update(at=time.time(), key=key, claims=cs)
    return list(cs)


def _within(folder, top):
    return bool(folder and top) and (folder == top or folder.startswith(top.rstrip('/') + '/'))


def of_session(session, harness=None, claims=None):
    """A session's live claims, one per checkout, the most recently active first."""
    if not session: return []
    cs = current() if claims is None else claims
    return [c for c in cs if c['session'] == session and (not harness or not c['harness'] or c['harness'] == harness)]


def holding(folder, claims=None):
    """A live claim on the checkout this folder is in (the innermost: a worktree's over its repository's). Where several
    sessions work in it: one not set aside, then one in a turn, then the most recently active; None when no claim is
    on it."""
    if not folder: return None
    folder = os.path.realpath(folder)
    cs = [c for c in (current() if claims is None else claims) if _within(folder, c['top'])]
    return max(cs, key=lambda c: (len(c['top']), not c['superseded'], c.get('turn') == 'working', c['last'])) if cs else None


def match(harness=None, session=None, folder=None, claims=None):
    """The claim behind a request or a program: (claim, 'session') when its session has one (the one whose checkout
    holds its folder, else its latest), (claim, 'checkout') when it only runs in a claimed checkout, else (None, None)."""
    cs = current() if claims is None else claims
    mine = of_session(session, harness, cs)
    if mine:
        inside = [c for c in mine if _within(os.path.realpath(folder) if folder else None, c['top'])]
        return (max(inside, key=lambda c: len(c['top'])) if inside else mine[0]), 'session'
    held = holding(folder, cs)
    return (held, 'checkout') if held else (None, None)


def attach(rows, claims=None, now=None):
    """Session rows (sessions.recent) with the live claims of each session (claims: [], so every screen can read them),
    and a row for each session that holds a claim and is not listed: one whose harness keeps no record the hub reads
    (Codex, Kimi, Antigravity, a terminal) or one quieter than the listing's window, under its title where known."""
    from . import sessions
    cs = titled(current() if claims is None else claims)
    now = now or time.time()
    out, seen = [], set()
    for r in rows:
        mine = [c for c in cs if c['session'] and c['session'] in (r.get('id'), r.get('host'))]
        seen.update(c['id'] for c in mine)
        out.append(dict(r, claims=mine))
    by = {}
    for c in cs:
        if c['id'] not in seen and c['session']: by.setdefault((c['harness'], c['session']), []).append(c)
    for (harness, sid), mine in by.items():
        last = max(c['last'] for c in mine)
        turns = [c['turn'] for c in mine if c.get('turn')]
        out.append(dict(id=sid, host=None, source=mine[0]['client'], project=mine[0]['project'] or '?', title=mine[0]['title'] or '',
                        working='working' in turns if turns else now - last < sessions.WORKING, last=last, model=mine[0]['model'], subagents=0, workflows=[], claims=mine,
                        from_claims=True))
    return sorted(out, key=lambda s: -s['last'])


def _known(harness):
    return isinstance(harness, str) and harness in llmshare.HARNESS_NAMES


def _private(claims, harness, *ids):
    """Whether one of these claims puts a session known by one of these IDs in a private project: its title is free text,
    so it then stays hidden. No harness, or one this hub does not know, on either side counts as the same."""
    ids = {i for i in ids if i}
    return any(names.private(c['project'] or '?') for c in claims
               if c['session'] in ids and (c['harness'] == harness or not _known(c['harness']) or not _known(harness)))


def private_session(harness, *ids):
    """Whether this session's title shows on no screen: a claim file of this Mac, live or not, a session pause in force,
    or a desktop record's folder puts it in a private project. A claim under an OpenCode child session counts for its root
    too."""
    from . import runs, sessions
    ids = {j for i in ids if i for j in sessions.aliases(i)}                    # every desktop ID of the same transcript too
    paused = [r['session'] for r in runs.session_pauses() if r.get('projects_more') or any(names.private(p) for p in r.get('projects') or [])]
    if any(sessions.aliases(s).intersection(ids) for s in paused): return True
    if any(names.private(p) for p in map(whois.project_of, sessions.folders(ids)) if p): return True
    on_file = load()
    roots = [dict(c, session=sessions.root_of(c['session'])) for c in on_file
             if (c['harness'] == 'opencode' or not _known(c['harness'])) and c['session'] and names.private(c['project'] or '?')]
    return _private(on_file + roots, harness, *ids)


def session_title(harness, session):
    """A coding session's title as one line, where the hub knows it and may show it (sessions.title_of), else None.
    session: the harness's ID, or a Claude Code session's desktop ID (a session pause can name either)."""
    from . import sessions
    return _text(sessions.title_of(session, session, harness=harness), 200)


def titled(records):
    """Claims or refused claims with 'title' on each session they name where the hub knows it (sessions.title_of: Claude
    Code's and OpenCode's records hold titles), else None: on the record, on a takeover ('Codex session 0199c3a1', matched
    to the claim file of that session) and on each holder of a refusal. title_of leaves out the title of a session in a
    private project, by its folder or by a claim on file; names.claim hides the rest beside a private project and in
    screenshot mode."""
    if not records: return []
    on_file = load()

    def taker(by):
        name, _, start = (by or '').partition(' session ')
        found = {(c['harness'], c['session']) for c in on_file if start and c['client'] == name and (c['session'] or '').startswith(start)}
        return session_title(*found.pop()) if len(found) == 1 else None

    out = []
    for r in records:
        d = dict(r, title=session_title(r.get('harness'), r.get('session')))
        if d.get('superseded'): d['superseded'] = dict(d['superseded'], title=taker(d['superseded'].get('by')))
        if d.get('held_by'): d['held_by'] = [dict(h, title=session_title(h.get('harness'), h.get('session'))) for h in d['held_by']]
        out.append(d)
    return out


def _ago(seconds):
    m = int(max(0, seconds) // 60)
    return 'just now' if m < 1 else f'{m} min ago' if m < 90 else f'{m // 60} h ago'


def named(name, session, title):
    """'Claude Code session "Fix the rounding"'; by the start of its ID where no title is known or shown."""
    return f'{name} session "{title}"' if title else f"{name} session {(session or '')[:8]}"


def place(c):
    """'haedolabs/local-models (worktree claims-link), branch claims-link'; for a claim shown without its checkout (a private
    project, screenshot mode), its project alone."""
    if not c.get('checkout'): return c.get('project') or '?'
    return (f"{c['checkout']} ({'worktree ' + c['worktree'] if c.get('worktree') else 'main checkout'})"
            + (f", branch {c['branch']}" if c.get('branch') else ''))


def held_words(c, shown=3):
    """'holds 2 files: a.py, b.py', 'holds no files', or '' for a claim that lists none (schema 1, a harness that does not
    report each change, or files hidden from this screen)."""
    files = c.get('files')
    if files is None: return ''
    total = max(len(files), _count(c.get('files_count')) or 0)
    if not total: return 'holds files past what was read' if c.get('files_more') else 'holds no files'
    more, plus = total - min(shown, len(files)), '+' if c.get('files_more') else ''
    head = f"holds {total}{plus} file{'' if total == 1 and not plus else 's'}"
    if not files: return head
    return head + ': ' + ', '.join(files[:shown]) + (f' and {more}{plus} more' if more > 0 else '')


def words(c, now=None, session=True, verb='works in'):
    """One line for a terminal: 'Codex session 0199c3a1 (gpt-5.5) works in haedolabs/local-models (main checkout), branch
    main, since 19:31, active 2 min ago, in a turn; holds 2 files: a.py, b.py; task: ...', with a session's title in
    place of its ID where the screen has one (titled). session=False leaves out the session (its own row); verb 'worked
    in' for a claim no longer live."""
    now = now or time.time()
    who = named(c.get('client') or client(c.get('harness')), c.get('session'), c.get('title')) + (f" ({c['model']})" if c.get('model') else '')
    since = time.strftime('%H:%M', time.localtime(c['since'])) if c.get('since') else '?'
    sup = c.get('superseded')
    by = (named(sup['by'].partition(' session ')[0], None, sup['title']) if sup.get('title') and sup.get('by') else sup.get('by')) if sup else None
    held = held_words(c) if verb == 'works in' else ''
    return ((f'{who} {verb} ' if session else f'{verb} ') + place(c) + f", since {since}, active {_ago(now - (c.get('last') or now))}"
            + (', in a turn' if c.get('turn') == 'working' and verb == 'works in' else '')
            + (f'; {held}' if held else '')
            + (f"; task: {c['task']}" if c.get('task') else '')
            + (f"; set aside for {by or 'another session'}" + (f" ({sup['reason']})" if sup.get('reason') else '') if sup else ''))


PEER_FIELDS = ('harness', 'client', 'session', 'title', 'project', 'checkout', 'worktree', 'branch', 'since', 'last', 'task', 'model', 'superseded', 'release',
               'files', 'files_count', 'files_more', 'turn', 'turn_at')


def for_peer():
    """This Mac's live claims for a front's poll (GET /hub/peer): as recorded, with each session's title (only this Mac
    can look it up: titled), without what means nothing on another Mac (process ids). A private project's claims, and
    every claim while this Mac is in screenshot mode, go without their free text, the title included, and under the
    names this Mac shows (names.claim); the front applies its own names to the rest."""
    def build():
        hide = names.presenting()
        rows = [names.claim(d, hide=True) if hide or names.private(d.get('project') or '?') else d
                for d in (dict({k: c.get(k) for k in PEER_FIELDS}, files=c['files'][:PEER_FILES] if c.get('files') is not None else None)
                          for c in titled(current()))]
        return within(rows, PEER_BYTES)
    try:
        return names.steady(build)[0]
    except Exception as e:
        from . import errors
        errors.record('peer report: claims', e)
        return []


def within(rows, budget):
    """Claims whose JSON, as the gateway sends it, fits in BUDGET bytes: their files' names go first (each keeps its
    count), from the claim with the most; then the least recently active claims. Once a claim is left out, no claim
    keeps a session title: the Mac that reads the report hides a title by every claim of its session, the missing one
    included."""
    rows = [dict(r) for r in rows]
    sizes = [len(json.dumps(r)) for r in rows]
    total = lambda: sum(sizes) + max(1, 2 * len(sizes))          # the brackets, and a comma and a space between claims
    if total() <= budget: return rows
    for i in sorted((i for i, r in enumerate(rows) if r.get('files')), key=lambda i: -len(json.dumps(rows[i]['files']))):
        rows[i]['files'] = []
        sizes[i] = len(json.dumps(rows[i]))
        if total() <= budget: return rows
    while rows and total() > budget: rows.pop(); sizes.pop()
    for r in rows:
        r['title'] = None
        if isinstance(r.get('superseded'), dict): r['superseded'] = dict(r['superseded'], title=None)
    return rows


def _peer_claim(d):
    """A claim from a peer's report, each field checked as a claim file's are: the peer may run another version."""
    sup = d.get('superseded') if isinstance(d.get('superseded'), dict) else None
    return dict(_who(d), title=_text(d.get('title'), 200), project=_text(d.get('project'), 200), checkout=_text(d.get('checkout'), 300),
                worktree=_text(d.get('worktree'), 200), branch=_text(d.get('branch'), 200), since=_num(d.get('since')), last=_num(d.get('last')),
                task=_text(d.get('task'), 200), model=_text(d.get('model'), 80), release=_text(d.get('release'), 400),
                superseded=dict(by=_text(sup.get('by'), 120), reason=_text(sup.get('reason'), 200), at=_num(sup.get('at')),
                                title=_text(sup.get('title'), 200)) if sup else None, **_state(d, sent=True))


def _refusal(r):
    repo, top = _path(r.get('repo')), _path(r.get('top'))
    repo, top = repo or top, top or repo
    held = r.get('held_by') if isinstance(r.get('held_by'), list) else []
    return dict(_who(r), at=_num(r.get('at')), project=whois.project_of(repo), checkout=repo_name(repo), repo=repo, top=top,
                worktree=os.path.basename(top) if top and repo and top != repo else None, why=_text(r.get('why'), 200),
                held_by=[_who(h) for h in held[:8] if isinstance(h, dict)])


def refusals(within=REFUSALS_WITHIN, now=None):
    """The claims refused within the last hour, from the refusals file's end: [refusal], newest first; [] when none is set."""
    path = settings()[2]
    if not path: return []
    try: st = os.stat(path)
    except OSError: return []
    key = (path, st.st_mtime_ns, st.st_size)
    with _lock:
        if _ref['key'] != key:
            rows = []
            try:
                with open(path, 'rb') as f:
                    f.seek(max(0, st.st_size - REFUSALS_TAIL))
                    lines = f.read().decode('utf-8', 'replace').splitlines()
                for line in lines[1:] if st.st_size > REFUSALS_TAIL else lines:   # the first line of a tail may be cut
                    try: r = json.loads(line)
                    except ValueError: continue
                    if isinstance(r, dict) and _num(r.get('at')): rows.append(_refusal(r))
            except OSError: pass
            _ref.update(key=key, rows=rows)
        rows = list(_ref['rows'])
    now = now or time.time()
    return sorted((r for r in rows if now - r['at'] <= within), key=lambda r: -r['at'])


def refusal_words(r):
    """'19:42 Codex session 0199c3a1 refused in haedolabs/local-models (main checkout): held by Claude Code session
    "Fix the rounding"': each session by its title where the screen has one (titled), else the start of its ID."""
    held = ', '.join(named(h['client'], h.get('session'), h.get('title')) for h in r.get('held_by') or [])
    return (f"{time.strftime('%H:%M', time.localtime(r['at']))} {named(r.get('client'), r.get('session'), r.get('title'))} refused in {place(r)}"
            + (f": held by {held}" if held else '') + (f" ({r['why']})" if r.get('why') else ''))


def view():
    """GET /hub/claims, `localmodels claims` and the claims tool: this Mac's live claims, each with the files it holds and
    whether its session is in a turn, the claims left on file that are no longer live (their session ended or went quiet
    past the TTL: they hold nothing, and their release commands tidy them up), the refusals of the last hour, and each
    peer's live claims as its last poll reported them (each Mac apart: a pid or a checkout means nothing across Macs).
    Names applied as every screen applies them (names.claim), computed while the display settings held still."""
    return names.steady(_view)[0]


def _view():
    from . import peers
    folder = settings()[0]
    here = current()
    ids = {c['id'] for c in here}
    left = [dict(c, files=None, files_count=None, files_more=False, turn=None, turn_at=None)       # no longer live: it holds nothing
            for c in (load() if folder else []) if c['id'] not in ids][:LEFT_SHOWN]
    out = dict(configured=bool(folder), here=[names.claim(c) for c in titled(here)], left=[names.claim(c) for c in titled(left)],
               refusals=[names.claim(r) for r in titled(refusals())], peers=[])
    for p in screen_peers(peers.view()):
        cs = p.get('claims')
        out['peers'].append(dict(name=p.get('name'), state=p.get('state'), claims=cs if isinstance(cs, list) else None))
    return out


def screen_peers(ps):
    """peers.view() with each peer's claims as this Mac's screens show them."""
    return [dict(p, claims=_screened(p['claims'])) if isinstance(p.get('claims'), list) else p for p in ps]


def _screened(rows):
    """A peer report's claims for this Mac's screens: each field checked, names applied, and no title of a session with a
    claim in a project private here, on its own claims or on a takeover of another's. The peer's IDs mean nothing here,
    so claims of one session under two of them are matched by their title."""
    got = [_peer_claim(c) for c in rows if isinstance(c, dict)]
    hidden = {c['title'] for c in got if c['title'] and names.private(c['project'] or '?')}
    out = []
    for c in got:
        if c['title'] in hidden or _private(got, c['harness'], c['session']): c = dict(c, title=None)
        if c['superseded'] and c['superseded']['title'] in hidden: c = dict(c, superseded=dict(c['superseded'], title=None))
        out.append(names.claim(c))
    return out
