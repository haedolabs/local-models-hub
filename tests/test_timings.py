#!/usr/bin/env python3
"""Step timings (localmodels/timings.py), tested in a sandbox: the estimate said before a step (none on this Mac, one
earlier run, the median and range of the last five that ended with exit 0), the step's time and exit status kept after
it, steps kept under the run around them (a heavy run, a step with no run around it, or --run), times a script measured
itself (--took), a run's steps in the order they started, the load named when it is far above the earlier runs', a
signal passed on to the step's command, and what the heavy-run queue says and shows. Its steps are short commands; it
never touches the hub's real records. `localmodels check` runs it; so can you: python3 tests/test_timings.py
"""
import os, signal, subprocess, sys, time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _sandbox  # noqa: E402  (first: the state folder points into a temporary folder)
from localmodels import heavy, llmshare, timings

ok = []
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, 'bin', 'localmodels')
ENV = {k: v for k, v in os.environ.items() if k not in ('HEAVY', 'HEAVY_HELD', 'LOCALMODELS_RUN', 'LOCALMODELS_RUN_ID')}
LM = f'"{sys.executable}" "{BIN}"'


def t(name, good, note=''):
    ok.append(bool(good)); print(f"  {'ok  ' if good else 'FAIL'} {name}" + (f': {note}' if note else ''))


def lm(*a, env=None):
    return subprocess.run([sys.executable, BIN, *a], env={**ENV, **(env or {})}, capture_output=True, text=True, timeout=60)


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
    t('no hub path points into the live state folder (tests/_sandbox.py)', not _sandbox.stray(), _sandbox.stray())
    print(f'{sum(ok)} of {len(ok)} ok')
    return 0 if all(ok) else 1


if __name__ == '__main__':
    sys.exit(main())
