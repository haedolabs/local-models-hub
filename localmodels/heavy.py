"""The heavy-run queue: one CPU-heavy job at a time on this Mac (a test suite, an app build, a run of checks), across
every project, in the order they came.

Two heavy runs side by side keep every core busy at a load of several times their number, where each takes two to nine
times as long, timed tests fail, and a local engine beside them answers at a fraction of its speed (an engine's work
is on the GPU, but each token needs CPU time on schedule: GUIDE.md, Load-aware routing). One after another is faster
for both, and the local models keep their speed.

    localmodels heavy run [--once [--fresh]] [--name WHAT] [--nice N] -- COMMAND ...
                                                                   wait for the turn, run COMMAND, give the turn back
    localmodels heavy hold --for PID [--name WHAT]                 wait for the turn and hold it for PID (a shell script's
                                                                   $$) until PID ends or gives it back; at once if PID holds it
    localmodels heavy release --for PID                            give PID's turn back
    localmodels heavy                                              who holds the turn, since when, and who waits

The turn is a folder, heavy/lock in the state folder, with the holder's pid: a turn whose holder is gone is taken back.
Waiters take a ticket in heavy/queue (the waiting process's pid) and go first come, first served. COMMAND runs at nice
10 or more by default (--nice 0 keeps its priority) and gets HEAVY_HELD=1: a heavy run inside it runs at once, as does
any run with HEAVY=off.

A heavy run is a timed run (timings.py): when its turn comes it says how long it took the last times on this Mac, with
the steps it had, and when it ends its time is kept. COMMAND gets LOCALMODELS_RUN (the label) and LOCALMODELS_RUN_ID,
so the steps it names with `localmodels step` are kept under the run. Its row keeps the git tree COMMAND started on,
read once the turn is taken, and the --once key of the label with no run (timings.step_key). With --once, a run whose
key passed on this clean tree in the last timings.ONCE_DAYS days is skipped before it joins the queue, as
`localmodels step --once` skips a step; --fresh runs it anyway. Under HEAVY_HELD or HEAVY=off, --once has no effect.
Options run does not know are ignored, so a caller's --once is harmless on a hub without it.
"""
import ctypes, json, os, signal, subprocess, sys, time

from . import llmshare, timings


def _dir(): return os.path.join(llmshare.SHARED, 'heavy')
def _lock(): return os.path.join(_dir(), 'lock')
def _queue(): return os.path.join(_dir(), 'queue')
def _guard(): return llmshare.flocked(os.path.join(_dir(), 'owner.lock'))


def _alive(pid):
    return llmshare._alive(pid)


def _owner_alive(pid, path):
    if not _alive(pid): return False
    from . import whois
    if whois._proc:
        # Darwin's PROC_PIDTBSDINFO includes process state and the start timeval.
        info = ctypes.create_string_buffer(136)
        if whois._proc.proc_pidinfo(int(pid), 3, 0, info, 136) == 136:
            state = int.from_bytes(info.raw[4:8], 'little')
            seconds = int.from_bytes(info.raw[120:128], 'little')
            micros = int.from_bytes(info.raw[128:136], 'little')
            return state != 5 and seconds * 10**9 + micros * 1000 <= os.stat(path).st_ctime_ns
    return True


def _read(path):
    try:
        with open(path) as f: return f.read().strip()
    except OSError: return ''


def _rm_lock():
    lock = _lock()
    for n in ('pid', 'what', 'project', 'expect'):
        try: os.unlink(os.path.join(lock, n))
        except FileNotFoundError: pass
    try: os.rmdir(lock)
    except OSError: pass


def holder():
    """The holder's pid as a string, '' when the turn is free. A turn whose holder is gone is taken back."""
    with _guard(): return _holder_locked()


def active():
    """Read the current turn for a capacity report without reclaiming a stale holder."""
    if not os.path.isdir(_lock()): return False
    with llmshare.reader_lock(os.path.join(_dir(), 'owner.lock')):
        return bool(_holder_locked(reclaim=False))


def _holder_locked(reclaim=True):
    lock = _lock()
    if not os.path.isdir(lock): return ''
    path = os.path.join(lock, 'pid')
    pid = _read(path)
    if pid and _owner_alive(pid, path): return pid
    try: young = time.time() - os.stat(lock).st_mtime < 10
    except OSError: return ''
    if not pid and young: return 'starting'              # taken a moment ago, its pid not written yet
    if reclaim: _rm_lock()
    return ''


def _tickets():
    """The living tickets, oldest first, as (path, pid, came); a ticket whose waiter is gone is removed."""
    q, out = _queue(), []
    try: names = sorted(os.listdir(q))
    except FileNotFoundError: return out
    for n in names:
        came, _, pid = n.rpartition('.')
        if _alive(pid): out.append((os.path.join(q, n), pid, float(came or 0)))
        else:
            try: os.unlink(os.path.join(q, n))
            except FileNotFoundError: pass
    return out


def _clock(s): return f'{int(s) // 60}:{int(s) % 60:02d}'


def _of(v): return f" of about {timings.span(v['expect'])}" if v and v.get('expect') else ''


def _project(): return os.path.basename(os.getcwd()) or '/'


def _warning():
    """hardware.heavy_warning() for a turn that is held: the batch profile keeps opportunistic work running beside it."""
    try:
        from . import hardware
        return hardware.heavy_warning(held=True)
    except Exception as e:
        from . import errors
        errors.record('heavy: profile warning', e, source='heavy')
        return ''


def take(what, for_pid, project=None, say=None):
    """Wait for the turn and take it for for_pid (a pid); at once when for_pid holds it. Returns the seconds waited."""
    say = say or (lambda s: print(s, file=sys.stderr, flush=True))
    with _guard():
        if _holder_locked() == str(for_pid): return 0.0
        os.makedirs(_queue(), exist_ok=True)
        ticket = os.path.join(_queue(), f'{time.time():.9f}.{os.getpid()}')
        with open(ticket, 'w') as f: json.dump(dict(what=what, project=project or _project()), f)
    began, said = time.time(), None
    try:
        while True:
            with _guard():
                h = _holder_locked()
                if h == str(for_pid): break
                tickets = [] if h else _tickets()
                if not h and (not tickets or tickets[0][0] == ticket):
                    try: os.mkdir(_lock())
                    except FileExistsError: pass
                    else:
                        try:
                            for n, v in (('what', what), ('project', project or _project()), ('pid', for_pid)):
                                with open(os.path.join(_lock(), n), 'w') as f: f.write(str(v))
                        except BaseException:
                            _rm_lock()
                            raise
                        break
            waited = time.time() - began
            if said is None or waited - said >= 300:
                said = waited
                v = view(raw=True)
                say(f"heavy: waiting for the turn: {v['what'] if v else 'another run'}"
                    + (f" (process {v['pid']}, for {_clock(v['seconds'])}{_of(v)})" if v else ''))
            time.sleep(1)
    finally:
        try: os.unlink(ticket)
        except FileNotFoundError: pass
    waited = time.time() - began
    if waited >= 2: say(f'heavy: the turn is this run\'s, after {_clock(waited)}')
    warning = _warning()
    if warning: say('heavy: warning: ' + warning)
    return waited


def release(for_pid):
    """Give for_pid's turn back. True when it held it."""
    with _guard():
        if _read(os.path.join(_lock(), 'pid')) != str(for_pid): return False
        _rm_lock()
        return True


def _shown(project, what, raw):
    """A run's project and label as the screens show them (names.py: display names, private projects, screenshot mode)."""
    if raw or not project: return project, what
    from . import names
    return names.project(project), names.label(project, what) or 'a heavy run'


def _ticket(path):
    try:
        with open(path) as f: d = json.load(f)
        return d.get('what') or 'a run', d.get('project') or ''
    except (OSError, ValueError, AttributeError): return 'a run', ''


def _expect(what):
    """The estimate in seconds a heavy run labeled what has from its earlier runs on this Mac (timings.py), or None."""
    est = timings.estimate(what)
    return round(est['mid'], 1) if est else None


def waiting(raw=False):
    """The waiters, oldest first: what, project, came (when its ticket was taken), seconds, expect (the run's estimate in
    seconds from its earlier runs, or None)."""
    out, now = [], time.time()
    for p, _, came in _tickets():
        what, project = _ticket(p)
        expect = _expect(what)
        project, what = _shown(project, what, raw)
        out.append(dict(what=what, project=project, came=round(came, 1), seconds=round(now - came), expect=expect))
    return out


def view(raw=False):
    """The turn: None when free, else pid, what, project, since, seconds, expect (the run's estimate in seconds, or None),
    and the waiters; as the screens show them unless raw. A turn held with `hold` has no estimate written in the lock, so
    its label's earlier runs give one."""
    with _guard():
        h = _holder_locked()
        if not h: return None
        lock = _lock()
        try: since = os.stat(os.path.join(lock, 'pid')).st_mtime     # written once when the turn is taken; the folder's own
        except OSError:                                                # time moves when the run's estimate is written into it
            try: since = os.stat(lock).st_mtime
            except OSError: return None
        project, what = _read(os.path.join(lock, 'project')), _read(os.path.join(lock, 'what')) or 'a run'
        try: expect = float(_read(os.path.join(lock, 'expect'))) or None
        except ValueError: expect = None
    if expect is None: expect = _expect(what)
    project, what = _shown(project, what, raw)
    return dict(pid=h, what=what, project=project, since=round(since, 1), seconds=round(time.time() - since), expect=expect, waiting=waiting(raw),
                warning=_warning() or None)


def queue(raw=False):
    """The queue as the dashboard draws it: None when nothing holds the turn and nothing waits, else view()'s fields (pid
    None when the turn is free) and, for the holder, left (its estimate less its time so far; negative once over) and,
    for each waiter, turn_in: the seconds until its turn comes, the holder's time left (none once over) plus the
    estimate of each waiter ahead of it, or None as soon as one of those has no estimate."""
    v = view(raw)
    if v is None:
        w = waiting(raw)
        if not w: return None
        v = dict(pid=None, waiting=w)
    ahead = None if v['pid'] is None else v.get('expect')
    if v['pid'] is not None and ahead is not None:
        v['left'] = round(ahead - v['seconds'])
        ahead = max(0.0, ahead - v['seconds'])
    elif v['pid'] is None: ahead = 0.0
    for w in v['waiting']:
        w['turn_in'] = None if ahead is None else round(ahead)
        ahead = None if ahead is None or w.get('expect') is None else ahead + w['expect']
    return v


def words(v=None):
    """One line for the status screens, or '' when nothing holds the turn and nothing waits."""
    v = v if v is not None else view()
    if not v:
        w = waiting()
        return f"heavy runs: none now, {len(w)} waiting" if w else ''
    who = v['what'] + (f" ({v['project']})" if v.get('project') else '')
    n = len(v['waiting'])
    return (f"heavy runs: {who} for {_clock(v['seconds'])}{_of(v)}" + (f", {n} waiting (next: {v['waiting'][0]['what']})" if n else '')
            + (f"\n  warning: {v['warning']}" if v.get('warning') else ''))


def _bypass(): return os.environ.get('HEAVY') == 'off' or bool(os.environ.get('HEAVY_HELD'))


# EOF means the wrapper died before publishing this process as the owner.
_START = """\
import os, signal, sys
fd, nice = map(int, sys.argv[1:3])
with os.fdopen(fd, 'rb') as gate:
    if gate.read(1) != b'1': sys.exit(1)
if nice:
    try: os.setpriority(os.PRIO_PROCESS, 0, max(nice, os.getpriority(os.PRIO_PROCESS, 0)))
    except OSError: pass
for name in ('SIGPIPE', 'SIGXFZ', 'SIGXFSZ'):
    if hasattr(signal, name): signal.signal(getattr(signal, name), signal.SIG_DFL)
os.execvp(sys.argv[3], sys.argv[3:])
"""


def run(cmd, name=None, nice=10, once=False, fresh=False):
    """Run cmd in its turn, with its estimate said first and its time kept after; its exit status. once: skip cmd, before
    the queue, when it passed on this clean tree (timings.py, --once; fresh: run it anyway). HEAVY_HELD or HEAVY=off run
    it at once, untimed."""
    if _bypass(): os.execvp(cmd[0], cmd)
    what = name or os.path.basename(cmd[0])
    say = lambda s: print(s, file=sys.stderr, flush=True)
    rid = timings.new_id()
    if once and not fresh:
        state = timings.git_state()
        key = timings.step_key(what, '', cmd, state) if state else ''
        if timings.skip_pass(what, '', rid, key, state, say, 'heavy'): return 0
    stop_signal = signal.SIGTERM
    def stop(signum, frame):
        nonlocal stop_signal
        stop_signal = signum
        sys.exit(128 + signum)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    me, child = os.getpid(), None
    try:
        try: take(what, me)
        except KeyboardInterrupt: return 130
        est = timings.estimate(what)
        say(f'heavy: {what}, {timings.words(est)}')
        steps = timings.plan_words(what)
        if steps: say(f'heavy:   {steps}')
        if est:
            try:
                with _guard():
                    if _holder_locked() == str(me):
                        with open(os.path.join(_lock(), 'expect'), 'w') as f: f.write(f"{est['mid']:.1f}")
            except OSError: pass                              # the screens then show no estimate for this run
        state = timings.git_state()                         # now, not before the wait: the tree may change in the queue
        key = timings.step_key(what, '', cmd, state) if state else ''
        began, load = time.time(), os.getloadavg()[0]
        reader, writer = os.pipe()
        try:
            child = subprocess.Popen([sys.executable, '-I', '-S', '-c', _START, str(reader), str(nice), *cmd],
                                     pass_fds=(reader,), env={**os.environ, 'HEAVY_HELD': '1', 'LOCALMODELS_RUN': what,
                                                              'LOCALMODELS_RUN_ID': rid})
            with _guard():
                if _holder_locked() != str(me): return 1
                with open(os.path.join(_lock(), 'pid'), 'w') as f: f.write(str(child.pid))
                os.write(writer, b'1')
        finally:
            os.close(reader)
            os.close(writer)
        while True:
            try: code = child.wait(); break
            except KeyboardInterrupt: child.send_signal(signal.SIGINT)
        ended = time.time()
        took, status = ended - began, 128 - code if code < 0 else code
        timings.record(what, took, status, run_id=rid, load=load, git=timings._ended(state), at=ended, key=key)
        say(f'heavy: {what} done in {timings.clock(took)}' if code == 0 else f'heavy: {what} stopped with exit {status} after {timings.clock(took)}')
        return status
    finally:
        if child and child.poll() is None:
            child.send_signal(stop_signal)
            try: child.wait(10)
            except subprocess.TimeoutExpired: child.kill(); child.wait()
        with _guard():
            if _holder_locked() == str(me): _rm_lock()


USAGE = ('localmodels heavy run [--once [--fresh]] [--name WHAT] [--nice N] -- COMMAND ... | heavy hold --for PID [--name WHAT] | '
         'heavy release --for PID | heavy')


def cmd(a):
    """localmodels heavy ...: the command's entry (a is the words after 'heavy')."""
    def opt(flag, default=None):
        if flag in a[:stop]:
            i = a.index(flag)
            if i + 1 < len(a): return a[i + 1]
        return default
    stop = a.index('--') if '--' in a else len(a)
    verb = a[0] if a and a[0] in ('run', 'hold', 'release', 'status') else 'status' if not a else ''
    if verb == 'status':
        v = view(raw=True)
        if not v:
            w = waiting(raw=True)
            print('heavy: the turn is free' + (f', {len(w)} waiting' if w else ''))
            return 0
        print(f"heavy: held by process {v['pid']} for {_clock(v['seconds'])}{_of(v)}: {v['what']}" + (f" (in {v['project']})" if v['project'] else ''))
        for w in v['waiting']: print(f"  waiting {_clock(w['seconds'])}: {w['what']}")
        if v.get('warning'): print(f"  warning: {v['warning']}")
        return 0
    if verb == 'run':
        command = a[stop + 1:]
        try: nice = int(opt('--nice', '10'))
        except ValueError: nice = -1
        if not command or nice < 0: print(USAGE, file=sys.stderr); return 2
        return run(command, name=opt('--name'), nice=nice, once='--once' in a[:stop], fresh='--fresh' in a[:stop])
    if verb in ('hold', 'release'):
        pid = opt('--for')
        if not (pid or '').isdigit(): print(USAGE, file=sys.stderr); return 2
        if verb == 'release':
            if os.environ.get('HEAVY_HELD'): return 0
            return 0 if release(pid) else 1
        if _bypass(): return 0
        if not _alive(pid): print(f'heavy: no process {pid}', file=sys.stderr); return 1
        try: take(opt('--name') or f'process {pid}', pid)
        except KeyboardInterrupt: return 130
        return 0
    print(USAGE, file=sys.stderr)
    return 2
