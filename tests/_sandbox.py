"""Imported by every suite before localmodels: the hub's state folder, its port, LM Studio's address and logs, and the
lms command all point into a fresh temporary folder or at nothing, so a suite never reads or writes this Mac's live state
(~/Library/Application Support/LocalModels), never reaches the installed gateway, and never runs the real lms, whatever
path or call a test forgets to redirect by hand. stray() names any hub path left pointing into the live state folder."""
import atexit, os, shutil, socket, sys, tempfile, time

LIVE = os.path.expanduser('~/Library/Application Support/LocalModels')
BOX = tempfile.mkdtemp(prefix='localmodels-state-')
atexit.register(shutil.rmtree, BOX, True)


def _free_port():
    if os.environ.get('LOCALMODELS_TEST_OFFLINE') == '1':
        # Pure unit tests on a host that prohibits even loopback listeners.
        # Port zero cannot reach a live service. Network tests still require bind().
        return 0
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0)); return s.getsockname()[1]


os.environ.update(HOME=BOX, OPENCODE_DB=os.path.join(BOX, 'opencode.db'), LOCALMODELS_STATE=BOX, LOCALMODELS_PORT=str(_free_port()), LMSTUDIO_URL=f'http://127.0.0.1:{_free_port()}',
                  LMSTUDIO_LOGS=os.path.join(BOX, 'lmstudio-logs'), LMS='/usr/bin/false')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def until(fn, secs):
    """Wait for an observable state on another thread; return its last value when the deadline passes."""
    end = time.monotonic() + secs
    while True:
        value = fn()
        if value or time.monotonic() >= end: return value
        time.sleep(0.05)


def stray():
    """The hub's module-level paths that point into the live state folder: [module.NAME]."""
    out = []
    for name, mod in sorted(sys.modules.items()):
        if not name.startswith('localmodels'): continue
        for k, v in vars(mod).items():
            vs = v if isinstance(v, (tuple, list)) else (v,)
            if any(isinstance(x, str) and x.startswith(LIVE) for x in vs): out.append(f'{name}.{k}')
    return out


def listing(rows):
    """A stand-in for llmshare.loaded: rows, or rows(fresh=, force=) at each call, and with sure=True whether they read
    whole, as the test has set llmshare.read_ok."""
    def loaded(fresh=False, force=False, sure=False):
        from localmodels import llmshare
        got = rows(fresh=fresh, force=force) if callable(rows) else rows
        return (got, bool(llmshare.read_ok())) if sure else got
    return loaded
