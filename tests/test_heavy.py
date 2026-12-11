#!/usr/bin/env python3
"""The heavy-run queue (localmodels/heavy.py), tested in a sandbox: one turn at a time, first come first served, a turn
taken back from a holder that is gone, a shell script's hold for its own pid, re-entry, HEAVY_HELD and HEAVY=off,
the command's priority and exit status, and what the screens show. It runs short sleeps as its heavy jobs and never
touches the hub's real records. `localmodels check` runs it; so can you: python3 tests/test_heavy.py
"""
import json, os, signal, subprocess, sys, threading, time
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

    from localmodels import timings
    marker = os.path.join(_sandbox.BOX, 'child-finished')
    action = ("import os, sys, time; print(os.environ['LOCALMODELS_RUN'], flush=True); "
              "time.sleep(2); open(sys.argv[1], 'w').close()")
    p = lm('run', '--', sys.executable, '-c', action, marker)
    label = p.stdout.readline().strip()
    t('default label in the environment and holder is the executable basename',
      label == os.path.basename(sys.executable) and heavy.view(raw=True)['what'] == label)
    p.kill(); p.wait()
    after = lm('run', '--', sys.executable, '-c', 'import os,sys; sys.exit(not os.path.exists(sys.argv[1]))', marker)
    t('another heavy job cannot start while a killed wrapper’s command still executes', after.wait(10) == 0)
    t('default timing labels contain no command arguments', timings.history()[-1]['step'] == os.path.basename(sys.executable))

    heavy.take('occupied', os.getpid())
    try:
        queued = lm('run', '--', sys.executable, '-c', 'print("queue argument")')
        t('default waiter label omits inline arguments', until(lambda: heavy.waiting(raw=True))[0]['what'] == os.path.basename(sys.executable))
    finally:
        heavy.release(os.getpid())
    queued.communicate(timeout=10)
    named = lm('run', '--name', 'intentional name', '--', sys.executable, '-c', 'import os; print(os.environ["LOCALMODELS_RUN"])')
    out, _ = named.communicate(timeout=10)
    t('explicit name reaches both the environment and timing history', out.strip() == timings.history()[-1]['step'] == 'intentional name')

    # Stop the wrapper after fork, before Popen returns the pid to its caller.
    race = """
import os, sys, time
from localmodels import heavy
spawn = heavy.subprocess.Popen
def pause(*args, **kwargs):
    child = spawn(*args, **kwargs)
    print(child.pid, flush=True)
    time.sleep(30)
    return child
heavy.subprocess.Popen = pause
heavy.run([sys.executable, '-c', 'print("executed")'])
"""
    wrapper = subprocess.Popen([sys.executable, '-c', race], env=ENV, cwd=ROOT, stdout=subprocess.PIPE, text=True)
    try:
        assert wrapper.stdout.readline().strip().isdigit()
    finally:
        wrapper.kill()
    out, _ = wrapper.communicate(timeout=10)
    t('wrapper death during spawn cancels the unadmitted child', 'executed' not in out and not heavy.holder())

    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        action = ("import signal,sys,time; signal.signal(int(sys.argv[1]), lambda *_: sys.exit(77)); "
                  "print('ready',flush=True); time.sleep(30)")
        wrapper = lm('run', '--', sys.executable, '-c', action, str(int(sig)))
        assert wrapper.stdout.readline().strip() == 'ready'
        wrapper.send_signal(sig)
        t(f'{sig.name} reaches the command and the turn is reclaimed',
          wrapper.wait(5) == (77 if sig == signal.SIGINT else 128 + sig) and not heavy.holder())

    script = f'"{sys.executable}" "{BIN}" heavy hold --for $$ && "{sys.executable}" "{BIN}" heavy release --for $$; echo ready; read x'
    wrapper = lm('run', '--', '/bin/sh', '-c', script, stdin=subprocess.PIPE)
    try:
        assert wrapper.stdout.readline().strip() == 'ready'
        t('a nested shell’s cooperating hold/release leaves the enclosing run held', bool(heavy.holder()))
    finally:
        wrapper.communicate('done\n', timeout=5)

    # Stamp the pid file before this process exists, as with a recycled pid.
    os.mkdir(heavy._lock())
    pid_file = os.path.join(heavy._lock(), 'pid')
    with open(pid_file, 'w') as f: f.write(str(os.getpid()))
    from types import SimpleNamespace
    if sys.platform == 'darwin':
        with patch.object(heavy.os, 'stat', return_value=SimpleNamespace(st_ctime_ns=0)):
            t('a reused pid cannot keep a stale turn', not heavy._owner_alive(str(os.getpid()), pid_file))
    heavy.release(os.getpid())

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
    names.set_private('Shown X', False)
    heavy.release(os.getpid())

    # the dashboard's queue (heavy.queue, the snapshot's "heavy"): the holder's time left and each waiter's turn from the timings
    from localmodels import timings, web
    t('an empty queue is None', heavy.queue() is None)
    for _ in range(3): timings.record('nightly suite', 600, 0)
    timings.record('app build', 120, 0)
    heavy.take('nightly suite', os.getpid(), project='proj-x')
    ws = []
    for what in ('app build', 'never ran', 'app build'):
        ws.append(lm('run', '--name', what, '--', sys.executable, '-c', 'pass')); until(lambda n=len(ws): len(heavy.waiting(raw=True)) == n, 5)
    q = heavy.queue(raw=True)
    turns = [w['turn_in'] for w in q['waiting']]
    t('the holder: its label, project, start, time so far, estimate and time left',
      q['what'] == 'nightly suite' and q['project'] == 'proj-x' and abs(q['since'] - (time.time() - q['seconds'])) < 3 and q['expect'] == 600
      and 595 <= q['left'] <= 600, q)
    t("each waiter in order, with its own estimate and when its turn comes: the holder's time left, plus each estimate ahead; "
      "none after a run with no earlier one", [w['what'] for w in q['waiting']] == ['app build', 'never ran', 'app build']
      and [w['expect'] for w in q['waiting']] == [120, None, 120] and 595 <= turns[0] <= 600 and 715 <= turns[1] <= 720 and turns[2] is None, q['waiting'])
    from localmodels import dash
    lines = dash.heavy_lines(q)
    t('the terminal dash: the holder of about its estimate, then each waiter with its turn',
      len(lines) == 4 and lines[0].startswith('heavy run  proj-x · nightly suite') and 'of about 10 min' in lines[0]
      and 'turn in about 10 min' in lines[1] and 'turn in about 12 min' in lines[2] and 'turn' not in lines[3].split('·')[-1], lines)
    t('the snapshot carries it', web._snapshot().get('heavy', {}).get('what') == 'nightly suite')
    took = time.time() - 60
    os.utime(os.path.join(heavy._lock(), 'pid'), (took, took))
    with open(os.path.join(heavy._lock(), 'expect'), 'w') as f: f.write('30')
    q = heavy.queue(raw=True)
    t('a holder past its estimate: its start stays when the estimate is written, left goes negative, and the next turn is now',
      59 <= q['seconds'] <= 62 and q['left'] < 0 and q['waiting'][0]['turn_in'] == 0, q)
    os.unlink(os.path.join(heavy._lock(), 'expect'))
    for w in ws: w.kill(); w.wait()
    until(lambda: not heavy.waiting(raw=True), 5)
    heavy.release(os.getpid())
    t('free at the end', heavy.holder() == '' and not os.listdir(heavy._queue()))
    t('no hub path points into the live state folder (tests/_sandbox.py)', not _sandbox.stray(), _sandbox.stray())
    print(f'{sum(ok)} of {len(ok)} ok')
    return 0 if all(ok) else 1


if __name__ == '__main__':
    sys.exit(main())
