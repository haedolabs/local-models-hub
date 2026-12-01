#!/usr/bin/env python3
"""The heavy-run queue (localmodels/heavy.py), tested in a sandbox: one turn at a time, first come first served, a turn
taken back from a holder that is gone, a shell script's hold for its own pid, re-entry, HEAVY_HELD and HEAVY=off,
the command's priority and exit status, and what the screens show. It runs short sleeps as its heavy jobs and never
touches the hub's real records. `localmodels check` runs it; so can you: python3 tests/test_heavy.py
"""
import json, os, subprocess, sys, threading, time
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _sandbox  # noqa: E402  (first: the state folder points into a temporary folder)
from localmodels import heavy, llmshare, names

ok = []
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, 'bin', 'localmodels')
ENV = {k: v for k, v in os.environ.items() if k not in ('HEAVY', 'HEAVY_HELD')}


def t(name, good, note=''):
    ok.append(bool(good)); print(f"  {'ok  ' if good else 'FAIL'} {name}" + (f': {note}' if note else ''))


def lm(*a, env=None, **kw):
    return subprocess.Popen([sys.executable, BIN, 'heavy', *a], env={**ENV, **(env or {})}, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, **kw)


def until(fn, secs=10): return _sandbox.until(fn, secs)


def main():
    t('the queue lives in the state folder', heavy._lock().startswith(llmshare.SHARED), heavy._lock())
    t('free at the start', heavy.holder() == '' and heavy.view() is None and heavy.words() == '')

    # one at a time, in the order they came, and what each one ran with
    log = os.path.join(_sandbox.BOX, 'order.log')
    job = ("import os, sys, time; f = open(sys.argv[1], 'a'); f.write(f'start {sys.argv[2]} {os.getpriority(os.PRIO_PROCESS, 0)} '"
           " + os.environ.get('HEAVY_HELD', '') + chr(10)); f.flush(); time.sleep(float(sys.argv[3])); f.write(f'end {sys.argv[2]}' + chr(10))")
    a = lm('run', '--name', 'first', '--', sys.executable, '-c', job, log, 'a', '1.5')
    until(lambda: heavy.holder())
    b = lm('run', '--name', 'second', '--', sys.executable, '-c', job, log, 'b', '0.2')
    until(lambda: len(heavy.waiting(raw=True)) == 1, 5)
    c = lm('run', '--nice', '0', '--name', 'third', '--', sys.executable, '-c', job, log, 'c', '0.2')
    until(lambda: len(heavy.waiting(raw=True)) == 2, 5)
    v = heavy.view(raw=True)
    t('the holder is shown with its label and its waiters in order', v and v['what'] == 'first' and [w['what'] for w in v['waiting']] == ['second', 'third'], v)
    t('the status line names the holder and the next', 'first' in heavy.words() and '2 waiting (next: second)' in heavy.words(), heavy.words())
    for p in (a, b, c): p.wait(20)
    lines = open(log).read().split('\n')
    order = [x.split()[0] + ' ' + x.split()[1] for x in lines if x]
    t('one at a time, first come first served', order == ['start a', 'end a', 'start b', 'end b', 'start c', 'end c'], order)
    starts = {x.split()[1]: x.split()[2:] for x in lines if x.startswith('start')}
    t('a command runs at nice 10 or more, with HEAVY_HELD', int(starts['a'][0]) >= 10 and starts['a'][1:] == ['1'], starts['a'])
    t('--nice 0 keeps its priority', int(starts['c'][0]) == os.getpriority(os.PRIO_PROCESS, 0), starts['c'])
    t('free again when the last ends', heavy.holder() == '')

    # the exit status, and a command's own flags passing untouched
    p = lm('run', '--', sys.executable, '-c', 'import sys; print(sys.argv[1:]); sys.exit(7)', '--help', '--x=1'); out, _ = p.communicate(timeout=20)
    t("the command's exit status is the run's", p.returncode == 7, p.returncode)
    t("the command's own flags reach it", "['--help', '--x=1']" in out, out.strip())

    # a heavy run inside one runs at once; so does any with HEAVY=off
    p = lm('run', '--name', 'outer', '--', sys.executable, BIN, 'heavy', 'run', '--', sys.executable, '-c', 'print("inner ran")')
    out, _ = p.communicate(timeout=20)
    t('a heavy run inside one runs at once', p.returncode == 0 and 'inner ran' in out, out.strip())
    holder = lm('run', '--', sys.executable, '-c', 'import time; time.sleep(3)'); until(lambda: heavy.holder())
    began = time.time(); p = lm('run', '--', sys.executable, '-c', 'print(1)', env={'HEAVY': 'off'}); p.communicate(timeout=20)
    t('HEAVY=off runs at once beside a holder', time.time() - began < 2, f'{time.time() - began:.1f} s')

    # a holder that is gone: its turn is taken back
    holder.kill(); holder.wait()
    p = lm('run', '--', sys.executable, '-c', 'print("after a killed holder")'); out, err = p.communicate(timeout=20)
    t("a killed holder's turn is taken back", p.returncode == 0 and 'after a killed holder' in out, err.strip())

    # a shell script's hold for its own pid ($$), with re-entry and release
    script = os.path.join(_sandbox.BOX, 'hold.sh')
    with open(script, 'w') as f:
        f.write(f'set -e\n"{sys.executable}" "{BIN}" heavy hold --for $$ --name "shell run"\necho held\n'
                f'"{sys.executable}" "{BIN}" heavy hold --for $$\necho again\nsleep 1.5\n')
    sh = subprocess.Popen(['sh', script], env=ENV, stdout=subprocess.PIPE, text=True)
    until(lambda: heavy.holder() == str(sh.pid))
    t("a hold is the script's own pid's", heavy.holder() == str(sh.pid) and heavy.view(raw=True)['what'] == 'shell run', heavy.view(raw=True))
    w = lm('run', '--', sys.executable, '-c', 'print("after the script")')
    until(lambda: heavy.waiting(raw=True), 5)
    t('a run waits behind a held turn', w.poll() is None and heavy.waiting(raw=True))
    out = sh.communicate(timeout=20)[0]
    t('the script took it again at once', out.split() == ['held', 'again'], out.split())
    wo, _ = w.communicate(timeout=20)
    t("the turn comes back once the script's pid ends", w.returncode == 0 and 'after the script' in wo)
    s2 = subprocess.Popen(['sleep', '30'])
    p = lm('hold', '--for', str(s2.pid)); p.wait(10)
    t('release gives the turn back', heavy.holder() == str(s2.pid) and lm('release', '--for', str(s2.pid)).wait(10) == 0 and heavy.holder() == '')
    heavy.take('first', os.getpid())
    waiters = [lm('hold', '--for', str(s2.pid)) for _ in range(2)]
    try:
        assert until(lambda: len(heavy.waiting()) == 2)
        heavy.release(os.getpid())
        t('two queued holds for one parent both return while the parent still owns the turn',
          until(lambda: all(p.poll() == 0 for p in waiters), 5) and heavy.holder() == str(s2.pid))
    finally:
        for p in waiters:
            if p.poll() is None: p.terminate()
            p.wait(5)
        heavy.release(s2.pid)
    t('release by another pid is refused', lm('release', '--for', '1').wait(10) == 1)
    t('a hold for a pid that is gone is refused', lm('hold', '--for', '999999').wait(10) == 1)
    os.mkdir(heavy._lock())
    with open(os.path.join(heavy._lock(), 'pid'), 'w') as f: f.write('999999')
    inspected, resume = threading.Event(), threading.Event()
    alive = heavy._alive
    def inspect(pid):
        if threading.current_thread() is reader and pid == '999999':
            inspected.set(); resume.wait(5)
        return alive(pid)
    reader = threading.Thread(target=heavy.holder)
    with patch.object(heavy, '_alive', inspect):
        reader.start()
        assert inspected.wait(5)
        taker = threading.Thread(target=heavy.take, args=('replacement', s2.pid))
        taker.start(); taker.join(0.3)
        resume.set(); reader.join(5); taker.join(5)
    t('a stale holder observed during takeover cannot remove the new owner', heavy.holder() == str(s2.pid))
    heavy.release(s2.pid)
    s2.kill(); s2.wait()

    # what the screens show: display names, and a private project's label left out
    os.makedirs(heavy._lock())
    for n, v in (('pid', os.getpid()), ('what', 'nightly suite'), ('project', 'proj-x')):
        with open(os.path.join(heavy._lock(), n), 'w') as f: f.write(str(v))
    names.set_project('proj-x', 'Shown X')
    t('screens show the display name', heavy.view()['project'] == 'Shown X' and '(Shown X)' in heavy.words(), heavy.words())
    names.set_private('Shown X', True)
    t("a private project's label is not shown", heavy.view()['what'] == 'a heavy run' and heavy.view(raw=True)['what'] == 'nightly suite', heavy.view())
    heavy.release(os.getpid())
    t('free at the end', heavy.holder() == '' and not os.listdir(heavy._queue()))
    t('no hub path points into the live state folder (tests/_sandbox.py)', not _sandbox.stray(), _sandbox.stray())
    print(f'{sum(ok)} of {len(ok)} ok')
    return 0 if all(ok) else 1


if __name__ == '__main__':
    sys.exit(main())
