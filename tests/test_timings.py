#!/usr/bin/env python3
"""Step timings (localmodels/timings.py), tested in a sandbox: the estimate said before a step (none on this Mac, one
earlier run, the median and range of the last five that ended with exit 0), the step's time and exit status kept after
it, steps kept under the run around them (a heavy run, a step with no run around it, or --run), times a script measured
itself (--took), a run's steps in the order they started, the load named when it is far above the earlier runs', a
signal passed on to the step's command, and what the heavy-run queue says and shows; the git repository a step ran in,
--once (a pass on the same clean tree is skipped, and a skip is never read as a time), nested steps, and step report. Its steps are short commands, its repositories
made in the sandbox; it never touches the hub's real records. `localmodels check` runs it; so can you: python3 tests/test_timings.py
"""
import json, os, signal, subprocess, sys, time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _sandbox  # noqa: E402  (first: the state folder points into a temporary folder)
from localmodels import heavy, llmshare, names, timings

ok = []
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, 'bin', 'localmodels')
os.environ.pop('LOCALMODELS_IN_STEP', None)              # the suite may itself run as a step
ENV = {k: v for k, v in os.environ.items() if k not in ('HEAVY', 'HEAVY_HELD', 'LOCALMODELS_RUN', 'LOCALMODELS_RUN_ID')}
LM = f'"{sys.executable}" "{BIN}"'
RAW, SHOWN = 'rawfolder7', 'Shown Project'                 # a repository's folder, and the name names.json shows it by


def t(name, good, note=''):
    ok.append(bool(good)); print(f"  {'ok  ' if good else 'FAIL'} {name}" + (f': {note}' if note else ''))


def lm(*a, env=None, cwd=None):
    return subprocess.run([sys.executable, BIN, *a], env={**ENV, **(env or {})}, cwd=cwd, capture_output=True, text=True, timeout=60)


def git(cwd, *a):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', '-c', 'core.hooksPath=/dev/null',
                           '-c', 'init.defaultBranch=main', *a], cwd=cwd, env=ENV, capture_output=True, text=True, timeout=30, check=True).stdout.strip()


def rows(step=None, run=None):
    return [r for r in timings.history() if (step is None or r['step'] == step) and (run is None or r['run'] == run)]


def main():
    t('the record lives in the state folder', timings._file().startswith(llmshare.SHARED), timings._file())

    # how durations read
    spans = [timings.span(x) for x in (0.2, 40, 89, 95, 360, 3599, 3900)]
    t('an estimate reads in seconds, then minutes, then hours', spans == ['1 s', '40 s', '89 s', '2 min', '6 min', '1 h', '1 h 5 min'], spans)
    ranges = [timings.between(*x) for x in ((300, 540), (40, 120), (60, 60.4), (3900, 4800))]
    t('a range keeps one unit where it can, and reads as one value when both ends do', ranges == ['5 to 9 min', '40 s to 2 min', '60 s', '1 h 5 min to 1 h 20 min'], ranges)
    clocks = [timings.clock(x) for x in (0.04, 3.21, 38, 120, 171, 3900)]
    t('a measured time reads to a tenth under 10 s, then to the second', clocks == ['0.0 s', '3.2 s', '38 s', '2 min', '2 min 51 s', '1 h 5 min'], clocks)

    # the estimate: none, one, then the last five that ended with exit 0
    t('a step never run has no estimate, and says so', timings.estimate('build') is None and timings.words(None) == 'no earlier run on this Mac')
    timings.record('build', 100, 0, load=8)
    one = timings.estimate('build')
    t('one earlier run', one and one['n'] == 1 and timings.words(one, load=8) == 'about 2 min (1 earlier run on this Mac)', timings.words(one, load=8))
    for secs, code in ((200, 1), (120, 0), (140, 0), (160, 0), (180, 0), (300, 0)):
        timings.record('build', secs, code, load=8)
    five = timings.estimate('build')
    t('the median and range of the last five good runs; a failed run is left out',
      five and (five['n'], five['mid'], five['low'], five['high']) == (5, 160, 120, 300), five)
    t('said as a range with its count', timings.words(five, load=8) == 'about 3 min (2 to 5 min, last 5 runs on this Mac)', timings.words(five, load=8))
    high, near = five['load'] * 2 + 9, five['load'] + 3            # the earlier runs' load: the median of each start and end
    t('the load named when far above the earlier runs', timings.words(five, load=high, cpus=18).endswith(
      f"; the load is {high:.0f} now, those ran near {five['load']:.0f}: likely longer"), timings.words(five, load=high, cpus=18))
    t('a load not far above says nothing of it', 'load' not in timings.words(five, load=near, cpus=18), timings.words(five, load=near, cpus=18))
    timings.record('suite', 30, 0, run='run A'); timings.record('suite', 90, 0, run='run B')
    t('the same step in two runs keeps two estimates',
      timings.estimate('suite', 'run A')['mid'] == 30 and timings.estimate('suite', 'run B')['mid'] == 90 and timings.estimate('suite') is None)
    with open(timings._file(), 'a') as f: f.write('{"step": "cut sh\n')
    t('a line cut short is skipped', timings.estimate('build')['mid'] == 160)

    # a step from the command line: its estimate first, its time and exit status after
    first = lm('step', 'fixture step', '--', sys.executable, '-c', 'import sys; print("ran"); sys.exit(3)')
    t("the step's exit status is the command's, and its output passes through", first.returncode == 3 and first.stdout.strip() == 'ran', (first.returncode, first.stdout))
    t('before it: no earlier run; after it: the exit and the time', 'step: fixture step, no earlier run on this Mac' in first.stderr
      and 'step: fixture step stopped with exit 3 after' in first.stderr, first.stderr.strip())
    t('a failed step is kept with its exit status', [r['exit'] for r in rows('fixture step')] == [3], rows('fixture step'))
    lm('step', 'fixture step', '--', sys.executable, '-c', 'pass')
    third = lm('step', 'fixture step', '--', sys.executable, '-c', 'pass')
    t('the next one is estimated from the one that passed', 'step: fixture step, about 1 s (1 earlier run on this Mac)' in third.stderr
      and 'step: fixture step done in' in third.stderr, third.stderr.strip())
    flags = lm('step', 'flags', '--', sys.executable, '-c', 'import sys; print(sys.argv[1:])', '--help', '--run=1', '--estimate')
    t("the command's own flags reach it", "['--help', '--run=1', '--estimate']" in flags.stdout, flags.stdout.strip())
    t('a command that cannot start is exit 127', lm('step', 'nothing', '--', os.path.join(_sandbox.BOX, 'no-such-program')).returncode == 127)

    # steps inside a step: kept under it, with its id, and listed in the order they started
    outer = lm('step', 'outer', '--', 'sh', '-c', f'{LM} step "part one" -- sleep 0.2 && {LM} step "part two" -- true')
    o, p1, p2 = rows('outer', ''), rows('part one', 'outer'), rows('part two', 'outer')
    t('steps inside a step with no run around it are kept under it, with its id',
      outer.returncode == 0 and len(o) == 1 and len(p1) == 1 and len(p2) == 1 and o[0]['id'] and p1[0]['id'] == p2[0]['id'] == o[0]['id'], (o, p1, p2))
    est = lm('step', 'outer', '--estimate')
    t("--estimate says the run's time and its steps in the order they started",
      est.returncode == 0 and est.stdout.startswith('outer: about 1 s (1 earlier run on this Mac)') and 'steps: part one 1 s · part two 1 s' in est.stdout, est.stdout)
    again = lm('step', 'outer', '--', 'true')
    t("a run's steps are said when it starts", 'steps: part one 1 s · part two 1 s' in again.stderr, again.stderr.strip())
    listed = lm('step', '--run', 'outer')
    t('one run listed with each step', listed.returncode == 0 and '  part one: about 1 s' in listed.stdout and '  part two: about 1 s' in listed.stdout, listed.stdout)
    every = lm('step')
    t('every run listed, newest first', every.returncode == 0 and every.stdout.index('outer:') < every.stdout.index('fixture step:'), every.stdout)

    # times a script measured itself, and a run named by hand
    took = lm('step', 'measured', '--took', '12.5', '--run', 'by hand')
    t('--took keeps a time a script measured, under the run it names', took.returncode == 0 and timings.estimate('measured', 'by hand')['mid'] == 12.5, took.stderr)
    inside = lm('step', 'measured', '--took', '4', env={'LOCALMODELS_RUN': 'around', 'LOCALMODELS_RUN_ID': 'r-1'})
    t('--took inside a run keeps it under that run and its id', inside.returncode == 0 and [r['id'] for r in rows('measured', 'around')] == ['r-1'])
    other = lm('step', 'measured', '--took', '5', '--run', 'by hand', env={'LOCALMODELS_RUN': 'around', 'LOCALMODELS_RUN_ID': 'r-1'})
    t("a run named by hand never takes the id of the run around it", other.returncode == 0 and [r['id'] for r in rows('measured', 'by hand')] == ['', ''])
    t('a wrong value or a second name is refused, nothing kept',
      lm('step', 'x', '--took', 'abc').returncode == 2 and lm('step', 'x', 'y', '--estimate').returncode == 2
      and lm('step', 'x', '--wrong').returncode == 2 and lm('step', 'x').returncode == 2 and not rows('x'))

    # a signal to the step reaches its command; a stopped step is kept as stopped, never as a time to estimate from
    pidfile = os.path.join(_sandbox.BOX, 'child.pid')
    w = subprocess.Popen([sys.executable, BIN, 'step', 'sleeper', '--', sys.executable, '-c',
                          f'import os, time; open({pidfile!r}, "w").write(str(os.getpid())); time.sleep(30)'], env=ENV, stderr=subprocess.PIPE, text=True)
    _sandbox.until(lambda: os.path.exists(pidfile) and open(pidfile).read(), 10)
    w.send_signal(signal.SIGTERM); w.wait(20)
    child = int(open(pidfile).read())
    gone = _sandbox.until(lambda: not heavy._alive(child), 5)
    t("SIGTERM to the step reaches its command", gone and w.returncode == 143, w.returncode)
    t('the stopped step is kept with exit 143 and gives no estimate', [r['exit'] for r in rows('sleeper')] == [143] and timings.estimate('sleeper') is None)

    # a heavy run is a timed run: its estimate when the turn comes, its steps, its time, and the screens
    job = 'import time; time.sleep(0.3)'
    h1 = lm('heavy', 'run', '--name', 'timed suite', '--', sys.executable, '-c', job)
    t('a heavy run says it has no earlier run, then its time', h1.returncode == 0 and 'heavy: timed suite, no earlier run on this Mac' in h1.stderr
      and 'heavy: timed suite done in' in h1.stderr, h1.stderr.strip())
    t('its time is kept as a run of its own', len(rows('timed suite', '')) == 1 and rows('timed suite', '')[0]['exit'] == 0)
    h2 = lm('heavy', 'run', '--name', 'timed suite', '--', 'sh', '-c', f'{LM} step "unit tests" -- true && {LM} step "the check" -- true')
    unit, chk, run2 = rows('unit tests', 'timed suite'), rows('the check', 'timed suite'), rows('timed suite', '')
    t("steps inside a heavy run are kept under it and its id", h2.returncode == 0 and len(unit) == len(chk) == 1 and unit[0]['id'] == chk[0]['id'] == run2[-1]['id'],
      (unit, chk, run2[-1:]))
    t('the second heavy run is estimated from the first', 'heavy: timed suite, about 1 s (1 earlier run on this Mac)' in h2.stderr, h2.stderr.strip())
    h3 = lm('heavy', 'run', '--name', 'timed suite', '--', 'true')
    t('the third says the steps the last one had', 'heavy:   steps: unit tests 1 s · the check 1 s' in h3.stderr, h3.stderr.strip())
    t('the turn and its folder are gone after a timed run', heavy.holder() == '' and not os.path.exists(heavy._lock()))
    holder = subprocess.Popen([sys.executable, BIN, 'heavy', 'run', '--name', 'timed suite', '--', sys.executable, '-c', 'import time; time.sleep(3)'],
                              env=ENV, stderr=subprocess.PIPE, text=True)
    _sandbox.until(lambda: (heavy.view(raw=True) or {}).get('expect'), 10)
    v = heavy.view(raw=True)
    t('the turn carries its estimate, and the screens say it', v and v['expect'] and ' of about 1 s' in heavy.words(), heavy.words())
    waiter = subprocess.Popen([sys.executable, BIN, 'heavy', 'run', '--name', 'second', '--', 'true'], env=ENV, stderr=subprocess.PIPE, text=True)
    _, werr = waiter.communicate(timeout=30)
    holder.communicate(timeout=30)
    t("a waiter is told the holder's time of about how long", 'heavy: waiting for the turn: timed suite (process' in werr and 'of about 1 s)' in werr, werr.strip())
    t('the folder is gone again', heavy.holder() == '' and not os.path.exists(heavy._lock()))
    before = len(rows('untimed'))
    lm('heavy', 'run', '--name', 'untimed', '--', 'true', env={'HEAVY': 'off'})
    t('HEAVY=off runs at once and keeps no time', len(rows('untimed')) == before == 0)
    record_and_once()
    nesting()
    review_fixes()
    last_round()
    the_report()
    heavy_once()
    later_failure()
    kept = b''.join(open(p, 'rb').read() for p in (timings._file(), timings._file() + '.1') if os.path.exists(p))
    t("a repository's folder name is in no record", kept.count(SHOWN.encode()) >= 5 and RAW.encode() not in kept)
    t('no hub path points into the live state folder (tests/_sandbox.py)', not _sandbox.stray(), _sandbox.stray())
    print(f'{sum(ok)} of {len(ok)} ok')
    return 0 if all(ok) else 1


def record_and_once():
    """The repository a step ran in, and --once: a pass on a clean tree is not run again; anything else runs."""
    repo, plain, marks, other = (os.path.join(_sandbox.BOX, x) for x in (RAW, 'plain', 'marks', 'unmapped'))
    for d in (repo, plain, marks, other): os.makedirs(d, exist_ok=True)
    names.set_project(RAW, SHOWN)
    git(repo, 'init', '-q')
    with open(os.path.join(repo, 'a.txt'), 'w') as f: f.write('a\n')
    os.makedirs(os.path.join(repo, 'sub'))
    with open(os.path.join(repo, 'sub', 'b.txt'), 'w') as f: f.write('b\n')
    git(repo, 'add', '-A'); git(repo, 'commit', '-q', '-m', 'one')
    head, tree = git(repo, 'rev-parse', 'HEAD'), git(repo, 'rev-parse', 'HEAD^{tree}')

    lm('step', 'labeled', '--', 'true', cwd=repo)
    r = rows('labeled')[-1]
    t("a step in a repository keeps its project's name as the screens show it, its commit, tree, and a clean state",
      (r.get('project'), r.get('head'), r.get('tree'), r.get('dirty')) == (SHOWN, head, tree, False) and 'repo' not in r, r)
    t('and no path: not the folder, not the folder within the repository', _sandbox.BOX not in json.dumps(r) and 'prefix' not in r, r)
    wt = os.path.join(_sandbox.BOX, RAW + '-wt')
    git(repo, 'worktree', 'add', '-q', wt, '-b', 'side')
    lm('step', 'labeled', '--', 'true', cwd=wt)
    t("a linked worktree is its main checkout's project", rows('labeled')[-1].get('project') == SHOWN, rows('labeled')[-1])
    git(other, 'init', '-q'); git(other, 'commit', '-q', '--allow-empty', '-m', 'one')
    lm('step', 'labeled', '--', 'true', cwd=other)
    t('a project with no name set is kept as the screens show it', rows('labeled')[-1].get('project') == 'unmapped', rows('labeled')[-1])
    names.set_present(10, [])
    lm('step', 'labeled', '--', 'true', cwd=repo)
    names.present_off()
    t('in screenshot mode, when the screens would show it as other, no project is kept', 'project' not in rows('labeled')[-1]
      and rows('labeled')[-1].get('tree') == tree, rows('labeled')[-1])
    lm('step', 'labeled', '--', 'true', cwd=plain)
    t('a step outside git keeps no repository fields', not {'project', 'head', 'tree', 'dirty', 'key'} & set(rows('labeled')[-1]), rows('labeled')[-1])
    nogit = lm('step', 'no git', '--once', '--', sys.executable, '-c', 'pass', cwd=repo, env={'PATH': os.path.join(_sandbox.BOX, 'empty')})
    t('git not found: the step runs and is kept, without the fields', nogit.returncode == 0 and 'not in a git repository, or git did not answer' in nogit.stderr
      and rows('no git') and 'tree' not in rows('no git')[-1], nogit.stderr.strip())

    count = os.path.join(marks, 'count')
    bump = [sys.executable, '-c', f'open({count!r}, "a").write("x")']
    ran = lambda: len(open(count).read()) if os.path.exists(count) else 0
    first = lm('step', 'once', '--once', '--', *bump, cwd=repo)
    t('--once with no pass on this tree runs, and says why', first.returncode == 0 and ran() == 1
      and 'step: once runs: no pass on this tree in the last 7 days' in first.stderr, first.stderr.strip())
    before = timings.estimate('once')
    second = lm('step', 'once', '--once', '--', *bump, cwd=repo)
    skip = timings.history(skipped=True)[-1]
    t('the same step on the same clean tree is skipped, exit 0, said in one line', second.returncode == 0 and ran() == 1
      and second.stderr.count('\n') == 1 and 'skipped (--fresh runs it)' in second.stderr, second.stderr.strip())
    t('its row: skipped, 0 s, and the seconds it saved', skip.get('skipped') is True and skip['seconds'] == 0 and skip['step'] == 'once'
      and skip['saved'] == rows('once')[-1]['seconds'], skip)
    t('a skipped row is in no reader: history, estimate, plan, listing', skip not in timings.history() and timings.estimate('once') == before
      and all(not r.get('skipped') for r in timings.history()), timings.estimate('once'))
    t('--fresh runs it anyway', lm('step', 'once', '--once', '--fresh', '--', *bump, cwd=repo).returncode == 0 and ran() == 2)
    lm('step', 'once', '--once', '--', *bump, '--other', cwd=repo)
    t('other command words: runs', ran() == 3)
    lm('step', 'once', '--once', '--', *bump, cwd=os.path.join(repo, 'sub'))
    t('another folder in the repository: runs', ran() == 4)
    lm('step', 'once', '--once', '--run', 'elsewhere', '--', *bump, cwd=repo)
    t('another run: runs', ran() == 5)
    lm('step', 'once', '--once', '--', *bump, cwd=wt)
    t('a linked worktree of the same commit is the same tree: skipped', ran() == 5)

    with open(os.path.join(repo, 'new.txt'), 'w') as f: f.write('n\n')
    dirty = lm('step', 'once', '--once', '--', *bump, cwd=repo)
    again = lm('step', 'once', '--once', '--', *bump, cwd=repo)
    t('a dirty tree never skips, and says why', ran() == 7 and 'the working tree has changes not committed' in dirty.stderr
      and 'skipped' not in again.stderr and rows('once')[-1]['dirty'] is True, dirty.stderr.strip())
    os.remove(os.path.join(repo, 'new.txt'))
    lm('step', 'once', '--once', '--', *bump, cwd=repo)
    t('clean again: the pass on this tree from before is reused', ran() == 7)

    writes = [sys.executable, '-c', f'open({os.path.join(repo, "out.txt")!r}, "w").write("o")']
    lm('step', 'writes', '--once', '--', *writes, cwd=repo)
    os.remove(os.path.join(repo, 'out.txt'))
    w2 = lm('step', 'writes', '--once', '--', *writes, cwd=repo)
    os.remove(os.path.join(repo, 'out.txt'))
    t('a step that leaves the tree dirty is no pass to reuse', 'skipped' not in w2.stderr and rows('writes')[0]['dirty'] is True, w2.stderr.strip())

    fail = [sys.executable, '-c', f'open({count!r}, "a").write("x"); raise SystemExit(1)']
    lm('step', 'fails', '--once', '--', *fail, cwd=repo)
    f2 = lm('step', 'fails', '--once', '--', *fail, cwd=repo)
    t('a failed run is no pass', f2.returncode == 1 and ran() == 9)
    out = lm('step', 'once', '--once', '--', *bump, cwd=plain)
    t('outside git: runs, and says why', ran() == 10 and 'not in a git repository' in out.stderr, out.stderr.strip())
    with open(os.path.join(repo, 'a.txt'), 'w') as f: f.write('changed\n')
    git(repo, 'commit', '-q', '-am', 'two')
    lm('step', 'once', '--once', '--', *bump, cwd=repo)
    t('a new commit is a new tree: runs', ran() == 11)

    key = rows('once')[-1]['key']
    now = time.time()
    pas = dict(step='once', run='', seconds=5, exit=0, key=key, dirty=False)
    t('a pass older than 7 days is not reused', timings.passed(key, [dict(pas, at=now - 8 * 86400)], now) is None
      and timings.passed(key, [dict(pas, at=now - 6 * 86400)], now))
    t('nor a skip, nor a dirty pass, nor one with an unknown state', all(timings.passed(key, [dict(pas, at=now, **x)], now) is None
      for x in ({'skipped': True}, {'dirty': True}, {'dirty': None})))
    fake = [dict(step='fast', run='', seconds=100.0, exit=0, at=now - 10), dict(step='fast', run='', seconds=0, exit=0, at=now, skipped=True, saved=100.0)]
    t('a skipped row never shortens an estimate, a plan, or the listing', timings.estimate('fast', rows=fake)['low'] == 100
      and timings.estimate('fast', rows=fake)['n'] == 1)
    timings.record('fast', 100, 0, run='skips', git={}); timings.record('fast', 0, 0, run='skips', git={}, skipped=True, saved=100)
    timings.record('heavy job', 100, 0, git={}); timings.record('heavy job', 0, 0, git={}, skipped=True, saved=100)
    t('nor the estimate a heavy run or a step reads from the file', timings.estimate('fast', 'skips')['mid'] == 100
      and timings.plan('skips')[0][1]['low'] == 100 and heavy._expect('heavy job') == 100)
    with open(timings._file(), 'a') as f: f.write(json.dumps(dict(at=round(now, 1), run='', step='old row', seconds=3.0, exit=0, load=1, load_end=1, id='')) + '\n')
    t('an old row without the new fields reads as before', timings.estimate('old row')['mid'] == 3
      and any(l.startswith('old row:') for l in timings.listing()))


def nesting():
    """nested: a step inside another step's command, at any depth and under any run; a skipped step keeps its place."""
    outer = lm('step', 'nest outer', '--', 'sh', '-c', f'{LM} step "nest mid" -- sh -c \'{LM} step "nest deep" --run "" -- true\'')
    o, m, d = rows('nest outer')[-1], rows('nest mid', 'nest outer')[-1], rows('nest deep', '')[-1]
    t('a step inside a step is nested, at any depth and as a run of its own; the outer one is not',
      outer.returncode == 0 and 'nested' not in o and m.get('nested') is True and d.get('nested') is True, (o, m, d))
    lm('step', 'not nested', '--', 'true')
    t('a step on its own is not nested', 'nested' not in rows('not nested')[-1])
    before = os.environ.get(timings.NESTED_ENV)
    inner = lambda: subprocess.run([sys.executable, BIN, 'step', 'in around', '--run', '', '--', 'true'], capture_output=True, timeout=60).returncode
    timings.around('around run', inner, say=lambda s: None)
    t("what around() runs is nested; around's own row is not, and the environment is put back",
      rows('in around')[-1].get('nested') is True and 'nested' not in rows('around run')[-1] and os.environ.get(timings.NESTED_ENV) == before)

    repo = os.path.join(_sandbox.BOX, RAW)
    script = f'{LM} step "skippable" --once -- true && {LM} step "always" -- true'
    lm('step', 'parent', '--', 'sh', '-c', script, cwd=repo)
    est = timings.estimate('skippable', 'parent')
    second = lm('step', 'parent', '--', 'sh', '-c', script, cwd=repo)
    skip = [r for r in timings.history(skipped=True) if r['step'] == 'skippable'][-1]
    last = rows('parent', '')[-1]
    t('a step skipped inside a run is kept under that run and its id', 'skipped (--fresh runs it)' in second.stderr and skip.get('skipped')
      and skip['run'] == 'parent' and skip['id'] == last['id'] == rows('always', 'parent')[-1]['id'], (skip, last))
    t('the run still lists the skipped step in its place, with its estimate unchanged',
      [s for s, _ in timings.plan('parent')] == ['skippable', 'always'] and timings.plan('parent')[0][1] == est == timings.estimate('skippable', 'parent')
      and '  skippable: about 1 s' in lm('step', '--run', 'parent').stdout, timings.plan('parent'))

    now = time.time()
    with open(timings._file(), 'a') as f:
        f.write(json.dumps(dict(at=round(now, 1), run='', step='odd row', seconds=2.0, exit=0, repo='x', lane='heavy', waited=30.0, future={'a': [1]}, nested='yes')) + '\n')
    t('a row with fields a reader does not know never breaks one', timings.estimate('odd row')['mid'] == 2
      and any(l.startswith('odd row:') for l in timings.listing()) and timings.report(7)['totals']['steps'] > 0)
    R = lambda step, at, **k: dict(run='', step=step, at=at, seconds=200, exit=0, **k)
    two = [R('a', now - 100), R('b', now - 50)]
    d1, d2 = timings.report(7, two, now), timings.report(7, two + [R('c', now - 60, nested=True)], now)
    t('the overlap leaves nested steps out and says how many', d1['overlap'] == dict(long_steps=2, overlapped=2, share=0.75, nested_left_out=0)
      and d2['overlap'] == dict(long_steps=2, overlapped=2, share=0.75, nested_left_out=1)
      and timings.report_lines(d2)[-2].endswith('running for 75% of their summed time; 1 inside another step left out'), (d1['overlap'], d2['overlap']))


def review_fixes():
    """The end time is the command's; around() reads the tree at its start; and the report's arithmetic at zero and with
    small values."""
    repo = os.path.join(_sandbox.BOX, RAW)
    real = timings.git_state
    calls = []
    def slow(folder=None):
        calls.append(1)
        if len(calls) == 2: time.sleep(1.5)                    # the probe after the command
        return real(folder)
    here = os.getcwd()
    os.chdir(repo)
    timings.git_state = slow
    try: timings.run_step('end stamp', ['true'], run='', say=lambda s: None)
    finally: timings.git_state = real
    e = rows('end stamp')[-1]
    t("a row's time is the command's end, not after the git probes", time.time() - e['at'] >= 1.2, e)

    clean_tree = git(repo, 'rev-parse', 'HEAD^{tree}')
    def commit():
        with open(os.path.join(repo, 'a.txt'), 'a') as f: f.write('around\n')
        git(repo, 'commit', '-q', '-am', 'in around')
        return 0
    try: timings.around('around commit', commit, say=lambda s: None)
    finally: os.chdir(here)
    a = rows('around commit')[-1]
    t('around() reads the tree at its start: a run that commits is kept dirty', (a.get('tree'), a.get('dirty')) == (clean_tree, True), a)

    now = 1_000_000_000.0
    late = timings.report(7, [dict(run='', step='check', at=now - 300, seconds=0.0, exit=0), dict(run='', step='check', at=now - 100, seconds=150, exit=1)], now)
    t('a passing median of 0 s still finds a late failure', [f['seconds'] for f in late['late_failures']] == [150], late['late_failures'])
    zero = [dict(run='', step='x', at=now - 8 * 86400 + i, seconds=0, exit=0) for i in range(3)] + [dict(run='', step='x', at=now - 100 + i, seconds=0, exit=0) for i in range(3)]
    t('0 s against 0 s is not slower', timings.report(7, zero, now)['slower'] == [])
    quick = timings.report(7, [dict(run='', step='quick', at=now - 100 + i, seconds=0.04, exit=0, key='k', dirty=False) for i in range(11)], now)
    t('repeated passes are summed, then rounded', quick['passed_twice'][0]['seconds'] == 0.4, quick['passed_twice'])
    empty = timings.report(7, [], now)['totals']
    t('an empty report gives every duration as a float', all(isinstance(empty[k], float) for k in ('seconds', 'failed_seconds', 'saved_seconds')), empty)


def last_round():
    """around() starts its clock after its git probe."""
    real, calls = timings.git_state, []
    def slow_first(folder=None):
        calls.append(1)
        if len(calls) == 1: time.sleep(1.5)
        return real(folder)
    timings.git_state = slow_first
    try: timings.around('probe first', lambda: 0, say=lambda s: None)
    finally: timings.git_state = real
    t("around()'s time leaves out its opening git probe", rows('probe first')[-1]['seconds'] < 1, rows('probe first')[-1])


def the_report():
    """step report: the numbers it gives on a made-up record, and a step named report still a step."""
    now, D = 1_000_000_000.0, 86400
    since = now - 7 * D
    R = lambda step, at, seconds, exit=0, **k: dict(dict(run='', step=step, at=at, seconds=seconds, exit=exit, load=1, load_end=1, id=''), **k)
    made = [R('suite', since - 3000, 100), R('suite', since - 2000, 100), R('suite', since - 1000, 100),
            R('suite', now - 5000, 200), R('suite', now - 4000, 200), R('suite', now - 3000, 200),
            R('unit', now - 2050, 50, 1, run='suite', id='r1'), R('suite', now - 2000, 190, 1, id='r1'),
            R('suite', now - 1000, 300, 2, id='r2'),
            R('build', now - 500, 200), R('node', now - 400, 200),
            R('lint', now - 300, 10, key='k1', tree='t', dirty=False), R('lint', now - 200, 10, key='k1', tree='t', dirty=False),
            R('lint', now - 100, 10, key='k1', tree='t', dirty=True), R('docs', now - 150, 20), R('docs', now - 100, 30),
            R('lint', now - 50, 0, key='k1', tree='t', dirty=False, skipped=True, saved=10.0),
            R('Unit Tests', now - 40, 1), R('tests-unit', now - 30, 1)]
    d = timings.report(7, made, now)
    t('totals: whole steps, failures, and time saved by --once', d['totals'] == dict(
      steps=14, seconds=1572.0, failed=2, failed_seconds=490.0, skipped=1, saved_seconds=10.0), d['totals'])
    top = {(g['run'], g['step']): g for g in d['costliest']}
    t('the costliest: runs, failures, passing median, time; a skip is no run', d['costliest'][0]['step'] == 'suite'
      and (top[('', 'suite')]['runs'], top[('', 'suite')]['failed'], top[('', 'suite')]['median']) == (5, 2, 200) and top[('', 'lint')]['runs'] == 3,
      d['costliest'][:3])
    t('late failures, with the failing step inside when there is one', [(f['seconds'], f['failing']) for f in d['late_failures']] == [(190, ['unit']), (300, [])],
      d['late_failures'])
    t('slower than before', [(s['step'], s['before'], s['now']) for s in d['slower']] == [('suite', 100, 200)], d['slower'])
    t('passed twice on one tree, by key (clean only) and by time for rows with none',
      sorted((g['step'], g['rule'], g['times']) for g in d['passed_twice']) == [('docs', 'time', 1), ('lint', 'tree', 1)], d['passed_twice'])
    t('overlap of the steps of 3 min or more', d['overlap'] == dict(long_steps=7, overlapped=2, share=round(200 / 1490, 3), nested_left_out=0), d['overlap'])
    t('names: distinct, used once, bare commands, and names alike', (d['names']['distinct'], d['names']['bare'], d['names']['alike'])
      == (8, {'node': 1}, [['Unit Tests', 'tests-unit']]), d['names'])
    lines = timings.report_lines(d)
    t('plain lines', lines[1] == ('whole steps: 14 in 26 min 12 s; 2 failed, 8 min 10 s of it; 1 skipped by --once, 10 s saved') and any(l.startswith('late failures: 2') for l in lines) and '  build: 3 min 20 s in 1 run, 0 failed, median pass 3 min 20 s' in lines
      and any('no failing step inside it on record' in l for l in lines) and lines[-1] == '  alike: Unit Tests · tests-unit', lines)
    plain, js = lm('step', 'report'), lm('step', 'report', '--json', '--days', '30')
    t('step report and step report --json read the record', plain.returncode == 0 and plain.stdout.startswith('the last 7 days')
      and js.returncode == 0 and json.loads(js.stdout)['days'] == 30 and json.loads(js.stdout)['totals']['skipped'] >= 1, (plain.stdout, js.stdout))
    lm('step', 'report', '--', 'true'); lm('step', 'report', '--took', '4')
    est = lm('step', 'report', '--estimate')
    t('a step named report is still a step: with a command, --took, and --estimate', len(rows('report')) == 2
      and est.stdout.startswith('report: about'), (rows('report'), est.stdout))
    t('--days must be a positive number, and is for the report alone', lm('step', 'report', '--days', 'x').returncode == 2
      and lm('step', 'report', '--days', '0').returncode == 2 and lm('step', 'x', '--json').returncode == 2)


def heavy_once():
    """heavy run --once: a pass on the same clean tree is skipped before the queue; every timed heavy run keeps its key
    and the tree it started on, read once its turn comes."""
    repo, marks = os.path.join(_sandbox.BOX, 'queued'), os.path.join(_sandbox.BOX, 'heavy-marks')
    for d in (repo, marks): os.makedirs(d, exist_ok=True)
    git(repo, 'init', '-q')
    with open(os.path.join(repo, 'a.txt'), 'w') as f: f.write('a\n')
    git(repo, 'add', '-A'); git(repo, 'commit', '-q', '-m', 'one')
    tree = git(repo, 'rev-parse', 'HEAD^{tree}')
    count = os.path.join(marks, 'count')
    bump = [sys.executable, '-c', f'open({count!r}, "a").write("x")']
    ran = lambda: len(open(count).read()) if os.path.exists(count) else 0
    hv = lambda name, *a, env=None, cwd=repo: lm('heavy', 'run', *a, '--name', name, '--', *bump, env=env, cwd=cwd)
    last = lambda name: [r for r in timings.history(skipped=True) if r['step'] == name][-1]

    first = hv('suite here', '--once')
    r = last('suite here')
    t('heavy run --once with no pass on this tree runs, and says why', first.returncode == 0 and ran() == 1
      and 'heavy: suite here runs: no pass on this tree in the last 7 days' in first.stderr, first.stderr.strip())
    t("its row keeps the key of the label, no run, the command and the folder, and the tree it ran on",
      r.get('key') == timings.step_key('suite here', '', bump, timings.git_state(repo)) and r.get('tree') == tree
      and r.get('dirty') is False and not r.get('skipped'), r)
    heavy.take('another project', os.getpid())
    try:
        began = time.time()
        second = hv('suite here', '--once')
        waited = time.time() - began
    finally: heavy.release(os.getpid())
    skip = last('suite here')
    t('the same run on the same clean tree is skipped with exit 0, at once, without waiting for the turn',
      second.returncode == 0 and ran() == 1 and waited < 10 and 'waiting' not in second.stderr
      and 'heavy: suite here passed on this tree at' in second.stderr and 'skipped (--fresh runs it)' in second.stderr, second.stderr.strip())
    t('its row: skipped, 0 s, the seconds it saved, the key', skip.get('skipped') is True and skip['seconds'] == 0
      and skip['saved'] == r['seconds'] and skip.get('key') == r['key'] and skip.get('tree') == tree, skip)
    t('a skipped heavy run is no time for the queue, the estimate or the listing', heavy._expect('suite here') == round(timings.estimate('suite here')['mid'], 1)
      and timings.estimate('suite here')['n'] == 1 and skip not in timings.history())
    t('--fresh runs it anyway', hv('suite here', '--once', '--fresh').returncode == 0 and ran() == 2)
    with open(os.path.join(repo, 'new.txt'), 'w') as f: f.write('n\n')
    dirty = hv('suite here', '--once')
    t('uncommitted changes run it, and say so', ran() == 3 and 'heavy: suite here runs: the working tree has changes not committed' in dirty.stderr
      and last('suite here')['dirty'] is True, dirty.stderr.strip())
    os.remove(os.path.join(repo, 'new.txt'))
    outside = hv('suite here', '--once', cwd=marks)
    t('outside a repository it runs, and says so', ran() == 4 and 'not in a git repository' in outside.stderr, outside.stderr.strip())

    fail = [sys.executable, '-c', f'open({count!r}, "a").write("x"); raise SystemExit(3)']
    for _ in range(2): f2 = lm('heavy', 'run', '--once', '--name', 'fails here', '--', *fail, cwd=repo)
    t('a failed heavy run is never a pass', f2.returncode == 3 and ran() == 6 and 'skipped' not in f2.stderr, f2.stderr.strip())

    hv('plain run')
    plain = last('plain run')
    later = hv('plain run', '--once')
    t('a pass without --once keeps its key, and a later --once skips on it', plain.get('key') and ran() == 7
      and 'skipped' in later.stderr and last('plain run').get('skipped') is True, later.stderr.strip())

    held = hv('plain run', '--once', env={'HEAVY_HELD': '1'})
    t('inside a heavy run, --once has no effect: the command runs at once, untimed', held.returncode == 0 and ran() == 8
      and last('plain run').get('skipped') is True and 'skipped' not in held.stderr, held.stderr.strip())
    old = lm('heavy', 'run', '--name', 'plain run', '--some-later-option', '--', *bump, cwd=repo)
    t('an option heavy run does not know is ignored, as an older hub ignores --once', old.returncode == 0 and ran() == 9)

    heavy.take('another project', os.getpid())
    try:
        waiter = subprocess.Popen([sys.executable, BIN, 'heavy', 'run', '--once', '--name', 'moved on', '--', *bump], cwd=repo,
                                  env=ENV, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        _sandbox.until(lambda: heavy.waiting(raw=True), 10)
        with open(os.path.join(repo, 'a.txt'), 'w') as f: f.write('changed while it waited\n')
        git(repo, 'commit', '-q', '-am', 'two')
    finally: heavy.release(os.getpid())
    waiter.communicate(timeout=30)
    moved = last('moved on')
    t('the tree a heavy run keeps is the one when its turn came, not when it joined the queue',
      moved.get('tree') == git(repo, 'rev-parse', 'HEAD^{tree}') != tree and moved.get('dirty') is False, moved)
    t('step report counts a skipped heavy run as skipped, not as a whole step', timings.report()['totals']['skipped'] >= 2
      and all(g['step'] != 'suite here' or g['runs'] == 4 for g in timings.report()['costliest']))


def later_failure():
    """--once: a later failure or stop of the key beats an earlier pass, whatever the tree was by its end; a skip or a
    pass on a dirty tree neither decides nor hides the pass behind it. step report counts a repeated pass the same way."""
    now, key = time.time(), 'k1'
    R = lambda ago, exit=0, **k: dict(dict(step='s', run='', at=now - ago, seconds=5, exit=exit, key=key, dirty=False), **k)
    p = lambda *rs: timings.passed(key, list(rs), now)
    t('a failure after a pass: no pass', p(R(30), R(20, 1)) is None)
    t('a stop after a pass (a signal\'s exit status): no pass', p(R(30), R(20, 143)) is None)
    t('a pass on a dirty tree after a pass tested other files: the pass stands', p(R(30), R(20, dirty=True)) == R(30))
    t('a failure that left the tree dirty after a pass: no pass', p(R(30), R(20, 1, dirty=True)) is None)
    t('a pass on a dirty tree alone is no pass', p(R(20, dirty=True)) is None)
    t('a pass after a failure: the pass', p(R(30, 1), R(20)) is not None)
    t('pass, skip, skip: still the pass', p(R(30), R(20, seconds=0, skipped=True), R(10, seconds=0, skipped=True)) == R(30))
    t('pass, failure, skip: no pass', p(R(30), R(20, 1), R(10, seconds=0, skipped=True)) is None)
    t('another key between them does not count', p(R(30), R(20, 1, key='k2')) == R(30))

    repo, marks = os.path.join(_sandbox.BOX, 'refails'), os.path.join(_sandbox.BOX, 'refails-marks')
    for d in (repo, marks): os.makedirs(d, exist_ok=True)
    git(repo, 'init', '-q')
    with open(os.path.join(repo, 'a.txt'), 'w') as f: f.write('a\n')
    git(repo, 'add', '-A'); git(repo, 'commit', '-q', '-m', 'one')
    flag, count = os.path.join(marks, 'fail'), os.path.join(marks, 'count')
    cmd = [sys.executable, '-c', f'import os; open({count!r}, "a").write("x"); raise SystemExit(1 if os.path.exists({flag!r}) else 0)']
    ran = lambda: len(open(count).read()) if os.path.exists(count) else 0
    for verb in (('step', 'probe'), ('heavy', 'run', '--name', 'probe run')):
        before = ran()
        lm(*verb, '--once', '--', *cmd, cwd=repo)
        open(flag, 'w').close()
        lm(*verb, '--once', '--fresh', '--', *cmd, cwd=repo)
        os.remove(flag)
        third = lm(*verb, '--once', '--', *cmd, cwd=repo)
        t(f'{verb[0]}: a pass, then a failure with --fresh on the same tree: the next --once runs', ran() == before + 3
          and 'skipped' not in third.stderr and 'no pass on this tree' in third.stderr, third.stderr.strip())

    S = lambda ago, exit=0, **k: dict(R(ago, exit, **k), at=now - ago)
    d = timings.report(rows=[S(300), S(200, 1), S(100)], now=now)
    t('step report: a pass after a failure on the same tree is no repeated pass', d['passed_twice'] == [], d['passed_twice'])
    d = timings.report(rows=[S(300), S(200), S(100, seconds=0, skipped=True), S(50)], now=now)
    t('step report: pass, pass, skip, pass on one tree is two repeated passes', [g['times'] for g in d['passed_twice']] == [2], d['passed_twice'])


if __name__ == '__main__':
    sys.exit(main())
