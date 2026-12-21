"""Step timings: how long each named run and step of a build took on this Mac, and the estimate said before the next one.

A build names its steps and the hub keeps their times, labels and seconds only, nothing of a command's output:

    localmodels step NAME [--once [--fresh]] -- COMMAND ...
                                                      run COMMAND as the step NAME: its estimate first, its time recorded after
    localmodels step NAME --estimate                  the estimate alone, for a person or a script that times the step itself
    localmodels step NAME --took SECONDS [--exit N]   record a step a script timed itself
    localmodels step [--run RUN]                      the runs on record with their estimates; with --run, that run's steps
    localmodels step report [--days N] [--json]       where the time went: totals, the costliest steps, late failures,
                                                      steps slower than before, reruns, overlap, and step names

A run groups steps. A heavy run (heavy.py) is one: its estimate is said when its turn comes and its time recorded when it
ends. A step with no run around it is a run of its own. Inside a run, LOCALMODELS_RUN in the environment names it and
every step is recorded under that name; --run RUN names it by hand, for a script that times its own steps, and
--run '' keeps a step a run of its own whatever run is around it.

The estimate is the median and the range of the last 5 times the same step of the same run ended with exit status 0 on
this Mac, said with the load average they ran at when the load now is far above it. A step never seen to finish says so:
there is no guess. Each Mac keeps its own record, timings/steps.jsonl in the state folder, rolled to steps.jsonl.1 past
2 MB, so about the last 20,000 steps are read.

Nothing of a command but its name is kept, and not the folder it ran in. When the working folder is inside a git
repository, a step's row also keeps the commit and its tree id, whether the working tree had changes not committed, and
the project's name as the hub's screens show it (names.py), never the folder's own name when they would not show it.
--once skips the command when the same step with the same command, run and folder in the repository already passed on
the same clean tree in the last 7 days, with no failed or stopped run of it on that tree since; --fresh runs it anyway.
Only a step whose result depends on the committed files alone should use it: never one with outside effects (an
install, a push) or outside inputs (a device, the network).
A skipped step is recorded with skipped and the seconds it saved, and is never read as a time. `localmodels heavy run
--once` (heavy.py) keys a heavy run the same way, by its label with no run.

"""
import hashlib, json, os, re, signal, statistics, subprocess, sys, time

from . import llmshare

KEEP = 5                     # the last this many good times of a step make its estimate
ROLL = 2_000_000             # bytes: steps.jsonl is rolled to steps.jsonl.1 past this
PLAN_STEPS = 8               # a run's plan names at most this many steps
ONCE_DAYS = 7                # --once reuses a pass at most this old
GIT_TIMEOUT = 3              # seconds for each git call that labels a step
NESTED_ENV = 'LOCALMODELS_IN_STEP'  # set for what a step runs: a step recorded inside it is marked nested
NONE = 'no earlier run on this Mac'
_cache = {}                  # path -> (mtime, size, rows): the screens ask often, the files change seldom


def _file(): return os.path.join(llmshare.SHARED, 'timings', 'steps.jsonl')


def _name(s): return llmshare.clean(s, 120)


def _read(path):
    try: st = os.stat(path)
    except OSError: return []
    hit = _cache.get(path)
    if hit and hit[0] == st.st_mtime and hit[1] == st.st_size: return hit[2]
    rows = []
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            for line in f:
                try: r = json.loads(line)
                except ValueError: continue                   # a line cut short by a full disk or a crash
                if isinstance(r, dict) and isinstance(r.get('step'), str) and isinstance(r.get('seconds'), (int, float)): rows.append(r)
    except OSError: return []
    _cache[path] = (st.st_mtime, st.st_size, rows)
    return rows


def history(skipped=False):
    """Every step on record, oldest first; a step --once skipped only with skipped=True, since its 0 s is not a time."""
    rows = _read(_file() + '.1') + _read(_file())
    return rows if skipped else [r for r in rows if not r.get('skipped')]


def project_name(folder):
    """The name the hub's screens show for the project of folder (whois.project_of, then names.json), or '' when they
    would show it as no project or as other (screenshot mode, names.json unreadable)."""
    from . import names, whois
    try:
        raw = whois.project_of(folder)
        shown = names.project(raw) if raw else ''
    except (OSError, ValueError):
        return ''
    return '' if not shown or (shown == names.OTHER and raw != names.OTHER) else _name(shown)


def git_state(folder=None):
    """{project, head, tree, dirty, prefix} for the git repository around folder (the working folder by default), or {}
    when there is none or git does not answer in time. prefix (the folder within the repository) is for the --once key
    only and is never recorded; project is left out when the screens show none."""
    try: folder = folder or os.getcwd()
    except OSError: return {}                                 # the working folder was removed
    env = {**os.environ, 'GIT_OPTIONAL_LOCKS': '0', 'LC_ALL': 'C'}     # status must not take the index lock from a commit
    def git(*a):
        p = subprocess.run(['git', *a], cwd=folder, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=GIT_TIMEOUT)
        if p.returncode: raise OSError(p.returncode, 'git')
        return p.stdout
    try:
        top, prefix, head, tree = git('rev-parse', '--show-toplevel', '--show-prefix', 'HEAD', 'HEAD^{tree}').split('\n')[:4]
        dirty = bool(git('status', '--porcelain').strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    if not (top and re.fullmatch(r'[0-9a-f]{40,64}', head) and re.fullmatch(r'[0-9a-f]{40,64}', tree)): return {}
    out = dict(head=head, tree=tree, dirty=dirty, prefix=prefix)
    project = project_name(folder)
    if project: out['project'] = project
    return out


GIT_FIELDS = ('project', 'head', 'tree', 'dirty')


def step_key(step, run, cmd, state):
    """What makes two steps the same for --once: name, run, command words, folder in the repository, and tree."""
    words = json.dumps([_name(step), _name(run), list(cmd), state.get('prefix', ''), state.get('tree', '')])
    return hashlib.sha256(words.encode('utf-8', 'surrogatepass')).hexdigest()[:24]


def record(step, seconds, exit=0, run='', run_id='', load=None, git=None, at=None, **more):
    """Keep one finished step: its run, its name, how long it took, its exit status, the load average around it, and the
    git repository it ran in (git_state() of the working folder unless git is given; {} keeps none). more adds the fields
    of a step run here: key, skipped, saved. A step recorded inside another step is marked nested. at: when
    the step ended, if not now."""
    now = round(os.getloadavg()[0], 1)
    rec = dict(at=round(time.time() if at is None else at, 1), run=_name(run), step=_name(step), seconds=round(max(0.0, float(seconds)), 2),
               exit=int(exit), load=round(load, 1) if load is not None else now, load_end=now, id=llmshare.clean(run_id, 60))
    state = git_state() if git is None else git
    rec.update((k, state[k]) for k in GIT_FIELDS if k in state)
    rec.update((k, v) for k, v in more.items() if v not in (None, ''))
    if os.environ.get(NESTED_ENV): rec['nested'] = True
    return llmshare._append(_file(), rec, roll_at=ROLL)


def _good(r): return r.get('exit') == 0 and not r.get('skipped')


def estimate(step, run='', rows=None):
    """{n, mid, low, high, load} from the last KEEP good times of this step of this run, or None when none finished."""
    step, run = _name(step), _name(run)
    good = [r for r in (history() if rows is None else rows)
            if r.get('step') == step and (r.get('run') or '') == run and _good(r)][-KEEP:]
    if not good: return None
    secs = sorted(float(r['seconds']) for r in good)
    loads = [x for r in good for x in (r.get('load'), r.get('load_end')) if isinstance(x, (int, float))]
    return dict(n=len(good), mid=statistics.median(secs), low=secs[0], high=secs[-1], load=statistics.median(loads) if loads else None)


def span(s):
    """A duration as an estimate says it: '40 s', '6 min', '1 h 5 min'."""
    s = max(0.0, float(s))
    if s < 90: return f'{max(1, round(s))} s'
    m = round(s / 60)
    if m < 60: return f'{m} min'
    h, m = divmod(m, 60)
    return f'{h} h {m} min' if m else f'{h} h'


def between(low, high):
    """A range of durations: '5 to 9 min', '40 s to 2 min'; one value when both read the same."""
    a, b = span(low), span(high)
    if a == b: return a
    if ' h' not in a + b and a.split()[-1] == b.split()[-1]: return f'{a.split()[0]} to {b}'
    return f'{a} to {b}'


def clock(s):
    """A measured duration: '0.4 s', '38 s', '2 min 51 s', '1 h 5 min'."""
    if float(s) < 9.95: return f'{max(0.0, float(s)):.1f} s'
    s = round(float(s))
    if s < 60: return f'{s} s'
    m, s = divmod(s, 60)
    if m < 60: return f'{m} min {s} s' if s else f'{m} min'
    h, m = divmod(m, 60)
    return f'{h} h {m} min'


def words(est, load=None, cpus=None):
    """'about 6 min (5 to 9 min, last 5 runs on this Mac)', or NONE. With the load now far above the one the earlier runs
    had (twice theirs and more by half the cores), it says so: a build beside another runs several times slower."""
    if not est: return NONE
    runs = f"last {est['n']} runs on this Mac" if est['n'] > 1 else '1 earlier run on this Mac'
    rng = between(est['low'], est['high'])
    out = f"about {span(est['mid'])} ({rng + ', ' if rng != span(est['mid']) else ''}{runs})"
    now = os.getloadavg()[0] if load is None else load
    then = est.get('load')
    if then is not None and now > 2 * max(then, 1.0) and now - then >= (cpus or os.cpu_count() or 8) / 2:
        out += f"; the load is {now:.0f} now, those ran near {then:.0f}: likely longer"
    return out


def plan(run, rows=None):
    """The steps of the run's last time on record, in the order they started, each with its estimate: [(step, est)]. A
    step --once skipped still has its place in the run; its estimate comes from the times it ran."""
    rows, run = history(skipped=True) if rows is None else rows, _name(run)
    mine = [r for r in rows if run and (r.get('run') or '') == run]
    if not mine: return []
    last = mine[-1].get('id')
    if last: mine = [r for r in mine if r.get('id') == last]
    else:                                                   # steps timed by a script outside any run: its latest pass, by time
        end = mine[-1].get('at') or 0
        mine = [r for r in mine if end - (r.get('at') or 0) < 6 * 3600]
    first = {}
    for r in mine: first.setdefault(r['step'], (r.get('at') or 0) - float(r['seconds']))
    return [(s, estimate(s, run, rows)) for s in sorted(first, key=first.get)]


def plan_words(run, rows=None):
    """One line naming the run's steps with their estimates, or '' when none is on record."""
    steps = [f'{s} {span(e["mid"])}' if e else f'{s} (no successful run yet)' for s, e in plan(run, rows)]
    if not steps: return ''
    more = len(steps) - PLAN_STEPS
    return 'steps: ' + ' · '.join(steps[:PLAN_STEPS]) + (f' · and {more} more' if more > 0 else '')


def _say(s): print(s, file=sys.stderr, flush=True)


def _when(at): return time.strftime('%Y-%m-%d %H:%M', time.localtime(at or 0))


def passed(key, rows=None, now=None):
    """The pass --once reuses for this key, or None: the newest pass on a clean tree, in the last ONCE_DAYS days, with
    no failed or stopped run of the key after it. A failure counts whatever the tree was by its end, since a run that
    starts clean can leave files behind. A skip ran nothing, and a pass on a dirty tree tested other files: neither
    decides."""
    since = (time.time() if now is None else now) - ONCE_DAYS * 86400
    for r in reversed(history() if rows is None else rows):
        if r.get('key') != key or r.get('skipped'): continue
        if not _good(r): return None
        if r.get('dirty') is False: return r if (r.get('at') or 0) >= since else None
    return None


def skip_pass(step, run, rid, key, state, say, who):
    """--once: when a pass with key is on record for this clean tree, say so, record the skip and return True; else say
    why the command runs and return False. who prefixes each line ('step', 'heavy')."""
    why = ('not in a git repository, or git did not answer' if not state else
           'the working tree has changes not committed' if state['dirty'] else '')
    prev = None if why else passed(key)
    if prev:
        saved = float(prev['seconds'])
        say(f"{who}: {step} passed on this tree at {_when(prev.get('at'))} in {clock(saved)}: skipped (--fresh runs it)")
        record(step, 0, 0, run, rid, git=state, key=key, skipped=True, saved=round(saved, 2))
        return True
    say(f"{who}: {step} runs: {why or f'no pass on this tree in the last {ONCE_DAYS} days'}")
    return False


# ---------------------------------------------------------------- a step

def run_step(step, cmd, run=None, say=None, once=False, fresh=False):
    """Run cmd as a step of run (LOCALMODELS_RUN when None): its estimate said first, its time recorded after. A step with
    no run around it is a run of its own: the steps inside it are recorded under its name. once: skip cmd when it passed on
    this clean tree (fresh: run it anyway). -> cmd's exit status."""
    say = say or _say
    run = os.environ.get('LOCALMODELS_RUN', '') if run is None else run
    env = dict(os.environ)
    if not run: env.update(LOCALMODELS_RUN=step, LOCALMODELS_RUN_ID=new_id())
    env[NESTED_ENV] = '1'
    rid = _run_id(run) if run else env['LOCALMODELS_RUN_ID']
    state = git_state()
    key = step_key(step, run, cmd, state) if state else ''
    if once and not fresh and skip_pass(step, run, rid, key, state, say, 'step'): return 0
    say(f'step: {step}, {words(estimate(step, run))}')
    if not run:
        p = plan_words(step)
        if p: say(f'  {p}')
    began, load, code, child = time.time(), os.getloadavg()[0], None, None
    try:
        child = subprocess.Popen(cmd, env=env)
    except OSError as e:
        say(f'step: {step} could not start: {e.strerror or e}')
        return 127
    forward = lambda signum, frame: child.send_signal(signum)
    old = {s: signal.signal(s, forward) for s in (signal.SIGTERM, signal.SIGHUP)}
    try:
        while code is None:
            try: code = child.wait()
            except KeyboardInterrupt: child.send_signal(signal.SIGINT)
    finally:
        for s, h in old.items(): signal.signal(s, h)
    code = 128 - code if code < 0 else code                 # killed by a signal: the shell's number for it
    ended = time.time()
    seconds = ended - began
    record(step, seconds, code, run, rid, load, git=_ended(state), at=ended, key=key)
    say(f'step: {step} done in {clock(seconds)}' if code == 0 else f'step: {step} stopped with exit {code} after {clock(seconds)}')
    return code


def _ended(state):
    """state, marked dirty when the tree is dirty now or is not the one it started on: not the tree it was tested on."""
    if not state: return state
    end = git_state()
    return dict(state, dirty=True) if not end or end['dirty'] or end['tree'] != state['tree'] else state


def new_id(): return f'{os.getpid()}-{int(time.time() * 1000)}'


def _run_id(run):
    """The id of the run around this process when run is that run, else '' (a run named by hand with --run)."""
    return os.environ.get('LOCALMODELS_RUN_ID', '') if run and _name(run) == _name(os.environ.get('LOCALMODELS_RUN', '')) else ''


def around(name, fn, say=None):
    """One of the hub's own long commands (install) as a run: its estimate said, fn() run, its time kept."""
    say = say or (lambda s: print(s, flush=True))
    say(f'{name}: {words(estimate(name))}')
    state = git_state()
    began, load, done, code = time.time(), os.getloadavg()[0], False, None
    outer = os.environ.get(NESTED_ENV)
    os.environ[NESTED_ENV] = '1'                            # for what fn starts; this run's own row is nested only if outer is
    try:
        code = fn()
        done = True
        return code
    finally:
        if outer is None: os.environ.pop(NESTED_ENV, None)
        else: os.environ[NESTED_ENV] = outer
        if done:                                            # not after an exception or a ^C
            ended = time.time()
            record(name, ended - began, code or 0, load=load, git=_ended(state), at=ended)


def listing(run=None, limit=30):
    """The runs on record, newest first, each with its estimate; with run, that run's steps."""
    rows, every = history(), history(skipped=True)
    if run:
        est = estimate(run, '', rows)
        out = [f'{run}: {words(est)}']
        out += [f'  {s}: {words(e)}' for s, e in plan(run, every)] or ['  no steps on record']
        return out
    seen, out = set(), []
    for r in reversed(rows):
        key = r.get('run') or r['step']
        if key in seen: continue
        seen.add(key)
        if len(seen) > limit: break
        est = estimate(key, '', rows)
        out.append(f'{key}: {words(est) if est else "its steps only"}; last {_when(r.get("at"))}')
        p = plan_words(key, every)
        if p: out.append(f'  {p}')
    return out or ['no step timings on this Mac yet (localmodels step NAME -- COMMAND records one)']


# ---------------------------------------------------------------- the report

LONG = 180                   # seconds: a step this long or longer counts in the overlap
LATE = 0.8                   # a failure this far into the step's passing median counts as late...
LATE_MIN = 120               # ...when it also ran at least this many seconds
SLOWER = 1.5                 # a passing median this many times the one before the window counts as slower
SLOWER_N = 3                 # passing runs needed on each side of the window's start
RERUN_GAP = 600              # seconds: a pass this soon after the last one ended counts as a rerun, for rows with no key
TOP = 15                     # the costliest steps listed
BARE = ('node', 'sh', 'bash', 'zsh', 'python3', 'make', 'npm')


def _label(run, step): return f'{step} (in {run})' if run else step


def _median(xs): return statistics.median(xs) if xs else None


def report(days=7, rows=None, now=None):
    """Where the time went in the last days, from the record: one dict (the same as `step report --json`)."""
    now = time.time() if now is None else now
    every = history(skipped=True) if rows is None else rows
    since = now - days * 86400
    ran = [r for r in every if not r.get('skipped')]
    win = [r for r in ran if (r.get('at') or 0) >= since]
    skips = [r for r in every if r.get('skipped') and (r.get('at') or 0) >= since]
    sec = lambda r: float(r['seconds'])
    who = lambda r: (r.get('run') or '', r['step'])

    whole = [r for r in win if not r.get('run')]
    failed = [r for r in whole if r.get('exit') != 0]
    totals = dict(steps=len(whole), seconds=round(sum(map(sec, whole), 0.0), 1), failed=len(failed),
                  failed_seconds=round(sum(map(sec, failed), 0.0), 1), skipped=len(skips),
                  saved_seconds=round(sum((float(r.get('saved') or 0) for r in skips), 0.0), 1))

    groups = {}
    for r in win: groups.setdefault(who(r), []).append(r)
    costly = sorted(({'run': k[0], 'step': k[1], 'runs': len(v), 'failed': sum(r.get('exit') != 0 for r in v),
                      'median': _median([sec(r) for r in v if _good(r)]), 'seconds': round(sum(map(sec, v)), 1)}
                     for k, v in groups.items()), key=lambda g: -g['seconds'])[:TOP]

    passes = {}
    for r in ran:
        if _good(r): passes.setdefault(who(r), []).append(r)
    med = {k: _median([sec(r) for r in v]) for k, v in passes.items()}
    late = []
    for r in win:
        m = med.get(who(r))
        if r.get('exit') == 0 or m is None or sec(r) < max(LATE * m, LATE_MIN): continue
        sub = sorted({x['step'] for x in ran if r.get('id') and x.get('id') == r['id'] and x.get('run') == r['step']
                      and x.get('exit') != 0 and x is not r})
        late.append(dict(run=r.get('run') or '', step=r['step'], at=r.get('at'), seconds=sec(r), exit=r.get('exit'),
                         median=m, failing=sub))

    slower = []
    for k, v in passes.items():
        before = [sec(r) for r in v if (r.get('at') or 0) < since]
        inside = [sec(r) for r in v if (r.get('at') or 0) >= since]
        if len(before) >= SLOWER_N and len(inside) >= SLOWER_N and _median(before) > 0 and _median(inside) >= SLOWER * _median(before):
            slower.append(dict(run=k[0], step=k[1], before=_median(before), now=_median(inside), runs_before=len(before), runs_now=len(inside)))
    slower.sort(key=lambda s: -s['now'] / max(s['before'], 0.01))

    twice, last_key, last_pass = {}, {}, {}
    for r in ran:
        if r.get('key') and not _good(r): last_key.pop(r['key'], None)   # as passed()
        if not _good(r): continue
        k, rule = who(r), None
        if r.get('key'):
            if r.get('dirty') is False and r['key'] in last_key: rule = 'tree'
            if r.get('dirty') is False: last_key[r['key']] = r
        else:
            prev = last_pass.get(k)
            if prev and not (r.get('id') and r.get('id') == prev.get('id')):
                gap = (r.get('at') or 0) - sec(r) - (prev.get('at') or 0)
                if 0 <= gap <= RERUN_GAP: rule = 'time'
            last_pass[k] = r
        if rule and (r.get('at') or 0) >= since:
            g = twice.setdefault((k, rule), dict(run=k[0], step=k[1], rule=rule, times=0, seconds=0.0))
            g['times'] += 1; g['seconds'] += sec(r)
    for g in twice.values(): g['seconds'] = round(g['seconds'], 1)
    twice = sorted(twice.values(), key=lambda g: -g['seconds'])

    longs = [r for r in whole if sec(r) >= LONG and r.get('at')]
    inner = sum(bool(r.get('nested')) for r in longs)     # inside another step: overlapping it is not contention
    longs = sorted((float(r['at']) - sec(r), float(r['at'])) for r in longs if not r.get('nested'))
    hit, shared, total = 0, 0.0, 0.0
    for i, (b, e) in enumerate(longs):
        spans = sorted((max(b, b2), min(e, e2)) for j, (b2, e2) in enumerate(longs) if j != i and b2 < e and e2 > b)
        cover, edge = 0.0, b
        for s, t in spans:
            s = max(s, edge)
            if t > s: cover += t - s; edge = t
        hit += bool(spans); shared += cover; total += e - b
    # share: of the long steps' summed seconds, the part during which at least one other long step was running.
    overlap = dict(long_steps=len(longs), overlapped=hit, share=round(shared / total, 3) if total else 0.0, nested_left_out=inner)

    counts = {}
    for r in win: counts[r['step']] = counts.get(r['step'], 0) + 1
    norm = {}
    for n in counts: norm.setdefault(' '.join(sorted(re.findall(r'[a-z0-9]+', n.lower()))), []).append(n)
    names = dict(distinct=len(counts), once=sum(c == 1 for c in counts.values()),
                 bare={b: counts[b] for b in BARE if b in counts},
                 alike=sorted((sorted(v) for k, v in norm.items() if k and len(v) > 1), key=lambda v: (-len(v), v)))

    return dict(days=days, since=round(since, 1), totals=totals, costliest=costly, late_failures=late, slower=slower,
                passed_twice=twice, overlap=overlap, names=names)


def report_lines(d):
    """The report as short lines, in the style of the listing."""
    t, o, n = d['totals'], d['overlap'], d['names']
    out = [f"the last {d['days']} days, from {_when(d['since'])}",
           f"whole steps: {t['steps']} in {clock(t['seconds'])}; {t['failed']} failed, {clock(t['failed_seconds'])} of it"
           + (f"; {t['skipped']} skipped by --once, {clock(t['saved_seconds'])} saved" if t['skipped'] else '')]
    if d['costliest']:
        out.append('costliest:')
        out += [f"  {_label(g['run'], g['step'])}: {clock(g['seconds'])} in {g['runs']} run{'s' if g['runs'] != 1 else ''}, {g['failed']} failed"
                + (f", median pass {clock(g['median'])}" if g['median'] is not None else ', no pass') for g in d['costliest']]
    if d['late_failures']:
        out.append(f"late failures: {len(d['late_failures'])}")
        out += [f"  {_label(f['run'], f['step'])} at {_when(f['at'])}: exit {f['exit']} after {clock(f['seconds'])} "
                f"(median pass {clock(f['median'])}); " + (f"failing: {', '.join(f['failing'])}" if f['failing'] else 'no failing step inside it on record')
                for f in d['late_failures'][-TOP:]]
    if d['slower']:
        out.append('slower than before:')
        out += [f"  {_label(s['run'], s['step'])}: median pass {clock(s['now'])}, was {clock(s['before'])}" for s in d['slower'][:TOP]]
    if d['passed_twice']:
        out.append('passed twice on one tree (tree: same --once key; time: began within 10 min of the last pass):')
        out += [f"  {_label(g['run'], g['step'])}: {g['times']} more by {g['rule']}, {clock(g['seconds'])}" for g in d['passed_twice'][:TOP]]
    if o['long_steps']:
        out.append(f"overlap: {o['overlapped']} of {o['long_steps']} steps of 3 min or more ran beside another, which was running for {round(o['share'] * 100)}% of their summed time"
                   + (f"; {o['nested_left_out']} inside another step left out" if o['nested_left_out'] else ''))
    out.append(f"names: {n['distinct']}, {n['once']} used once"
               + (f"; bare commands: {', '.join(f'{k} {v}' for k, v in n['bare'].items())}" if n['bare'] else ''))
    out += [f"  alike: {' · '.join(g)}" for g in n['alike'][:TOP]]
    return out


USAGE = ('localmodels step NAME [--once [--fresh]] -- COMMAND ... | step NAME --estimate | '
         'step NAME --took SECONDS [--exit N] | step [--run RUN] | step report [--days N] [--json]'
         '   (--run RUN: the run a step belongs to, else LOCALMODELS_RUN)')


def cmd(a):
    """localmodels step ...: the command's entry (a is the words after 'step')."""
    stop = a.index('--') if '--' in a else len(a)
    head, command = a[:stop], a[stop + 1:]
    opts, names, i = {}, [], 0
    while i < len(head):
        x = head[i]
        if x.startswith('--') and '=' in x: x, v = x.split('=', 1); head[i:i + 1] = [x, v]
        if x in ('--run', '--took', '--exit', '--days'):
            if i + 1 >= len(head): print(USAGE, file=sys.stderr); return 2
            opts[x] = head[i + 1]; i += 2; continue
        if x in ('--estimate', '--once', '--fresh', '--json'): opts[x] = True; i += 1; continue
        if x.startswith('-'): print(f'unknown option {x}\n{USAGE}', file=sys.stderr); return 2
        names.append(x); i += 1
    if len(names) > 1: print(f'one step name, in quotes when it has spaces\n{USAGE}', file=sys.stderr); return 2
    name, run = (names or [''])[0], opts.get('--run')
    if name == 'report' and not command and set(opts) <= {'--days', '--json'}:
        try: days = float(opts.get('--days', 7))
        except ValueError: days = -1
        if not 0 < days <= 3650: print(f'--days takes a number of days\n{USAGE}', file=sys.stderr); return 2
        d = report(int(days) if days == int(days) else days)
        if opts.get('--json'): print(json.dumps(d))
        else:
            for line in report_lines(d): print(line)
        return 0
    if {'--days', '--json'} & set(opts): print(f'--days and --json are for step report\n{USAGE}', file=sys.stderr); return 2
    if {'--once', '--fresh'} & set(opts) and not command:
        print(f'--once and --fresh go with a command\n{USAGE}', file=sys.stderr); return 2
    if command:
        if not name: print(USAGE, file=sys.stderr); return 2
        return run_step(name, command, run, once=bool(opts.get('--once')), fresh=bool(opts.get('--fresh')))
    if '--took' in opts:
        try: secs, code = float(opts['--took']), int(opts.get('--exit', 0))
        except ValueError: print(f'--took takes seconds and --exit a number\n{USAGE}', file=sys.stderr); return 2
        if not name or secs < 0: print(USAGE, file=sys.stderr); return 2
        if run is None: run = os.environ.get('LOCALMODELS_RUN', '')
        return 0 if record(name, secs, code, run, _run_id(run)) else 1
    if opts.get('--estimate'):
        if not name: print(USAGE, file=sys.stderr); return 2
        if run is None: run = os.environ.get('LOCALMODELS_RUN', '')
        print(f'{name}: {words(estimate(name, run))}')
        if not run:
            p = plan_words(name)
            if p: print(f'  {p}')
        return 0
    if name: print(USAGE, file=sys.stderr); return 2
    for line in listing(run): print(line)
    return 0
