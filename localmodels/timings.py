"""Step timings: how long each named run and step of a build took on this Mac, and the estimate said before the next one.

A build names its steps and the hub keeps their times, labels and seconds only, nothing of a command's output:

    localmodels step NAME -- COMMAND ...              run COMMAND as the step NAME: its estimate first, its time recorded after
    localmodels step NAME --estimate                  the estimate alone, for a person or a script that times the step itself
    localmodels step NAME --took SECONDS [--exit N]   record a step a script timed itself
    localmodels step [--run RUN]                      the runs on record with their estimates; with --run, that run's steps

A run groups steps. A heavy run (heavy.py) is one: its estimate is said when its turn comes and its time recorded when it
ends. A step with no run around it is a run of its own. Inside a run, LOCALMODELS_RUN in the environment names it and
every step is recorded under that name; --run RUN names it by hand, for a script that times its own steps, and
--run '' keeps a step a run of its own whatever run is around it.

The estimate is the median and the range of the last 5 times the same step of the same run ended with exit status 0 on
this Mac, said with the load average they ran at when the load now is far above it. A step never seen to finish says so:
there is no guess. Each Mac keeps its own record, timings/steps.jsonl in the state folder, rolled to steps.jsonl.1 past
2 MB, so about the last 20,000 steps are read.
"""
import json, os, signal, statistics, subprocess, sys, time

from . import llmshare

KEEP = 5                     # the last this many good times of a step make its estimate
ROLL = 2_000_000             # bytes: steps.jsonl is rolled to steps.jsonl.1 past this
PLAN_STEPS = 8               # a run's plan names at most this many steps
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


def history():
    """Every step on record, oldest first."""
    return _read(_file() + '.1') + _read(_file())


def record(step, seconds, exit=0, run='', run_id='', load=None):
    """Keep one finished step: its run, its name, how long it took, its exit status, and the load average around it."""
    now = round(os.getloadavg()[0], 1)
    rec = dict(at=round(time.time(), 1), run=_name(run), step=_name(step), seconds=round(max(0.0, float(seconds)), 2),
               exit=int(exit), load=round(load, 1) if load is not None else now, load_end=now, id=llmshare.clean(run_id, 60))
    return llmshare._append(_file(), rec, roll_at=ROLL)


def estimate(step, run='', rows=None):
    """{n, mid, low, high, load} from the last KEEP good times of this step of this run, or None when none finished."""
    step, run = _name(step), _name(run)
    good = [r for r in (history() if rows is None else rows)
            if r.get('step') == step and (r.get('run') or '') == run and r.get('exit') == 0][-KEEP:]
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
    """The steps of the run's last time on record, in the order they started, each with its estimate: [(step, est)]."""
    rows, run = history() if rows is None else rows, _name(run)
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


def run_step(step, cmd, run=None, say=None):
    """Run cmd as a step of run (LOCALMODELS_RUN when None): its estimate said first, its time recorded after. A step with
    no run around it is a run of its own: the steps inside it are recorded under its name. -> cmd's exit status."""
    say = say or _say
    run = os.environ.get('LOCALMODELS_RUN', '') if run is None else run
    env = dict(os.environ)
    if not run: env.update(LOCALMODELS_RUN=step, LOCALMODELS_RUN_ID=new_id())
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
    seconds = time.time() - began
    record(step, seconds, code, run, _run_id(run) if run else env['LOCALMODELS_RUN_ID'], load)
    say(f'step: {step} done in {clock(seconds)}' if code == 0 else f'step: {step} stopped with exit {code} after {clock(seconds)}')
    return code


def new_id(): return f'{os.getpid()}-{int(time.time() * 1000)}'


def _run_id(run):
    """The id of the run around this process when run is that run, else '' (a run named by hand with --run)."""
    return os.environ.get('LOCALMODELS_RUN_ID', '') if run and _name(run) == _name(os.environ.get('LOCALMODELS_RUN', '')) else ''


def around(name, fn, say=None):
    """One of the hub's own long commands (install) as a run: its estimate said, fn() run, its time kept."""
    say = say or (lambda s: print(s, flush=True))
    say(f'{name}: {words(estimate(name))}')
    began, load, done, code = time.time(), os.getloadavg()[0], False, None
    try:
        code = fn()
        done = True
        return code
    finally:
        if done: record(name, time.time() - began, code or 0, load=load)   # not after an exception or a ^C


def listing(run=None, limit=30):
    """The runs on record, newest first, each with its estimate; with run, that run's steps."""
    rows = history()
    if run:
        est = estimate(run, '', rows)
        out = [f'{run}: {words(est)}']
        out += [f'  {s}: {words(e)}' for s, e in plan(run, rows)] or ['  no steps on record']
        return out
    seen, out = set(), []
    for r in reversed(rows):
        key = r.get('run') or r['step']
        if key in seen: continue
        seen.add(key)
        if len(seen) > limit: break
        when = time.strftime('%Y-%m-%d %H:%M', time.localtime(r.get('at') or 0))
        est = estimate(key, '', rows)
        out.append(f'{key}: {words(est) if est else "its steps only"}; last {when}')
        p = plan_words(key, rows)
        if p: out.append(f'  {p}')
    return out or ['no step timings on this Mac yet (localmodels step NAME -- COMMAND records one)']


USAGE = ('localmodels step NAME -- COMMAND ... | step NAME --estimate | step NAME --took SECONDS [--exit N] | step [--run RUN]'
         '   (--run RUN: the run a step belongs to, else LOCALMODELS_RUN)')


def cmd(a):
    """localmodels step ...: the command's entry (a is the words after 'step')."""
    stop = a.index('--') if '--' in a else len(a)
    head, command = a[:stop], a[stop + 1:]
    opts, names, i = {}, [], 0
    while i < len(head):
        x = head[i]
        if x.startswith('--') and '=' in x: x, v = x.split('=', 1); head[i:i + 1] = [x, v]
        if x in ('--run', '--took', '--exit'):
            if i + 1 >= len(head): print(USAGE, file=sys.stderr); return 2
            opts[x] = head[i + 1]; i += 2; continue
        if x == '--estimate': opts[x] = True; i += 1; continue
        if x.startswith('-'): print(f'unknown option {x}\n{USAGE}', file=sys.stderr); return 2
        names.append(x); i += 1
    if len(names) > 1: print(f'one step name, in quotes when it has spaces\n{USAGE}', file=sys.stderr); return 2
    name, run = (names or [''])[0], opts.get('--run')
    if command:
        if not name: print(USAGE, file=sys.stderr); return 2
        return run_step(name, command, run)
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
