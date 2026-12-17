"""whois - which project, coding session, and program is behind a connection to the hub or to LM Studio.

Nobody has to report: the hub looks at the program on the other end of each connection. Its folder names the project
(the first folder under ~/Documents, ~/Projects or ~/Developer, or the folder itself; in a linked Git worktree, the
main checkout's), and a tool started by a coding harness (Claude Code, Codex, OpenCode, Kimi, Antigravity) inherits its
session ID (llmshare.me). Reads only process facts (folder, program name, the harness and its session ids) and, to find
a worktree's main checkout, Git's own small files (.git, commondir, config); never what a program sends. macOS has the
calls for all of it; elsewhere the hub still runs, naming programs only by what they say in their headers.
"""
import ctypes, os, re, stat, subprocess, threading, time
from functools import lru_cache
from . import llmshare

HOME = os.path.expanduser('~')
ROOTS = [os.path.join(HOME, d) for d in ('Documents', 'Projects', 'Developer', 'Code', 'code', 'src', 'GitHub', 'repos')]
# Sessions can report the logical path; the kernel and Git can report the same folder by its physical path.
ROOTS = list(dict.fromkeys(ROOTS + [os.path.realpath(r) for r in ROOTS]))
LSOF = '/usr/sbin/lsof' if os.path.exists('/usr/sbin/lsof') else 'lsof'
try:
    _libc = ctypes.CDLL(None)
    _libc.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                             ctypes.c_void_p, ctypes.c_size_t]
except (OSError, AttributeError): _libc = None
try:
    _proc = ctypes.CDLL('/usr/lib/libproc.dylib')
    _proc.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
except (OSError, AttributeError): _proc = None
_cache, KEEP = {}, 600                                   # pid -> (when, identity); kept 10 minutes
LOOKUP = 60                                              # seconds a folder's main checkout is remembered
STOP_AT = {'/', HOME, os.path.realpath(HOME)}            # no worktree is looked for here or above
_conns = {'at': 0.0, 'port': None, 'rows': [], 'lock': threading.Lock()}


def _sysctl(mib, size):
    if _libc is None: return None
    arr = (ctypes.c_int * len(mib))(*mib)
    buf, n = ctypes.create_string_buffer(size), ctypes.c_size_t(size)
    if _libc.sysctl(arr, len(mib), buf, ctypes.byref(n), None, 0) != 0: return None
    return buf.raw[:n.value]


def args_env(pid):
    """-> (argv, env dict) of a process of this user, from the kernel (KERN_PROCARGS2), or ([], {})."""
    raw = _sysctl([1, 8], 4)                              # CTL_KERN, KERN_ARGMAX
    argmax = int.from_bytes(raw, 'little') if raw else 1 << 20
    raw = _sysctl([1, 49, int(pid)], argmax)              # CTL_KERN, KERN_PROCARGS2, pid
    if not raw or len(raw) < 8: return [], {}
    argc, rest = int.from_bytes(raw[:4], 'little'), raw[4:]
    i = rest.find(b'\0')
    while 0 <= i < len(rest) and rest[i] == 0: i += 1
    parts = rest[i:].split(b'\0') if i >= 0 else []
    argv = [p.decode('utf-8', 'replace') for p in parts[:argc]]
    env = {}
    for p in parts[argc:]:
        if not p: break
        k, _, v = p.decode('utf-8', 'replace').partition('=')
        env[k] = v
    return argv, env


def parent_of(pid):
    """A process's parent (proc_pidinfo PROC_PIDTBSDINFO: pbi_ppid), or 0."""
    if _proc:
        buf = ctypes.create_string_buffer(136)
        if _proc.proc_pidinfo(int(pid), 3, 0, buf, 136) > 0: return int.from_bytes(buf.raw[16:20], 'little')
    try: return int(subprocess.run(['/bin/ps', '-o', 'ppid=', '-p', str(pid)], capture_output=True, text=True, timeout=5).stdout.strip() or 0)
    except (OSError, ValueError, subprocess.SubprocessError): return 0


def cwd_of(pid):
    """A process's working folder (proc_pidinfo PROC_PIDVNODEPATHINFO), or None."""
    if _proc:
        buf = ctypes.create_string_buffer(2352)            # two vnode_info_path: 152 bytes of vnode_info + a 1024-byte path
        if _proc.proc_pidinfo(int(pid), 9, 0, buf, 2352) > 0:
            p = buf.raw[152:152 + 1024].split(b'\0')[0].decode('utf-8', 'replace')
            if p: return p
    try:
        out = subprocess.run([LSOF, '-a', '-p', str(pid), '-d', 'cwd', '-Fn'], capture_output=True, text=True, timeout=5).stdout
        return next((l[1:] for l in out.split('\n') if l.startswith('n')), None)
    except (OSError, subprocess.SubprocessError): return None


def _read(path):
    """The start of a small Git file, or ''. Only a regular file is read, and opening a pipe or a device never waits."""
    try: fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError: return ''
    try: return os.fsdecode(os.read(fd, 65536)) if stat.S_ISREG(os.fstat(fd).st_mode) else ''
    finally: os.close(fd)


def _pointed(folder):
    """The Git directory that the folder's .git file names, or None."""
    text = _read(os.path.join(folder, '.git'))
    return os.path.join(folder, text[8:].rstrip('\r\n')) if text.startswith('gitdir: ') else None


def _core(config):
    """The [core] settings in a Git config file, each value unquoted and without any comment."""
    found, core = {}, False
    for line in config.splitlines():
        line = line.strip()
        if line.startswith('['): core = line.lower().startswith('[core]')
        elif core and '=' in line:
            key, rest = line.split('=', 1)
            value, quoted, held = '', False, 0            # held: up to here a space is part of the value
            for part in re.findall(r'\\.|["#;]|[^\\"#;]+', rest.lstrip()):
                if part == '"': quoted = not quoted
                elif part in ('#', ';') and not quoted: break
                else: value += part[1:] if part.startswith('\\') else part
                if quoted: held = len(value)
            found[key.strip().lower()] = value[:held] + value[held:].rstrip()
    return found


def _linked_main(top):
    """The main checkout of the linked worktree whose top folder is `top`, from its .git file and commondir; None when
    `top` is not one (a main checkout, a submodule, a separate Git directory)."""
    gitdir = _pointed(top)
    if not gitdir: return None
    common = _read(os.path.join(gitdir, 'commondir')).rstrip('\r\n')
    if not common: return None                            # only a linked worktree's Git directory has one
    common = os.path.realpath(os.path.join(gitdir, common))
    if os.path.basename(common) == '.git': return os.path.dirname(common)
    core = _core(_read(os.path.join(common, 'config')))   # a submodule's worktree, or a bare repository's
    if core.get('worktree'): return os.path.realpath(os.path.join(common, core['worktree']))
    if core.get('bare', '').lower() != 'true': return None     # a separate Git directory: no record of its checkout
    holder = os.path.dirname(common)                      # a folder whose .git file names the repository is its own
    named = _pointed(holder)
    return holder if named and os.path.realpath(named) == common else common


@lru_cache(maxsize=1024)
def _main_checkout(path, tick):
    """The main checkout of the linked worktree that holds `path` (the nearest one, past any repository or submodule
    inside it), or None. The time tick bounds how long an answer is kept."""
    while path not in STOP_AT:
        try: main = _linked_main(path)
        except (OSError, ValueError): main = None         # unreadable or garbled: not a worktree
        if main: return main
        up = os.path.dirname(path)
        if up == path: break                              # a root under another spelling ('//' is its own parent)
        path = up
    return None


def project_of(path):
    """A folder's project name: the first folder under ~/Documents (or ~/Projects, ...), or the folder's own name. A
    folder in a linked Git worktree, wherever the worktree is, has its main checkout's name, never the worktree's."""
    if path and os.path.isabs(path): path = _main_checkout(path, int(time.monotonic() // LOOKUP)) or path
    if not path or path in ('/', HOME): return None
    path = re.split(r'/\.claude/worktrees/|/\.worktrees/', path)[0]
    for r in ROOTS:
        if path.startswith(r + '/'): return path[len(r) + 1:].split('/')[0]
    return os.path.basename(path.rstrip('/')) or None


def _app(argv, exe=''):
    """The program in plain words: a script's file name, an app's name, or the program's own name."""
    first = argv[0] if argv else exe or ''
    name = os.path.basename(first)
    if re.match(r'(?i)(python[\d.]*|node|ruby|perl)$', name):
        if len(argv) > 2 and argv[1] == '-m': return argv[2][:80]
        inline = any(a in ('-c', '-e', '-p', '--eval', '--print') for a in argv[1:])   # code on the command line: never a name
        script = '' if inline else next((a for a in argv[1:] if not a.startswith('-')), '')
        if script: return os.path.basename(script)[:80]
        return 'python' if name.lower().startswith('python') else name
    if re.match(r'(ba|z|fi)?sh$', name): return name
    m = re.search(r'/([^/]+)\.app/', first)
    return m.group(1) if m else name or '?'


def identity(pid):
    """{pid, project, folder, app, harness, session, host_session, claude} for a process; cached ten minutes."""
    pid = int(pid or 0)
    hit = _cache.get(pid)
    if hit and time.time() - hit[0] < KEEP: return hit[1]
    argv, env = args_env(pid) if pid else ([], {})
    folder = cwd_of(pid) if pid else None
    ids = llmshare.me(env)
    me = dict(pid=pid, folder=folder, project=project_of(folder), app=_app(argv), harness=ids.get('harness'), session=ids.get('session'),
              host_session=ids.get('host_session'), claude=env.get('CLAUDECODE') == '1' or bool(env.get('CLAUDE_CODE_HOST_SESSION_ID')))
    up = pid
    for _ in range(12):                                   # Apple's own programs (curl, zsh) hide their environment from
        if (me['session'] or me['host_session']) and me['project']: break     # others: ask their parents instead
        up = parent_of(up) if up else 0
        if up <= 1: break
        a2, e2 = args_env(up)
        if not (me['session'] or me['host_session']): me.update(llmshare.me(e2))
        me['claude'] = me['claude'] or bool(e2.get('CLAUDE_CODE_HOST_SESSION_ID')) or os.path.basename(a2[0] if a2 else '') == 'claude'
        if not me['project']: me['project'] = project_of(cwd_of(up))
    if not me['project']: me['project'] = me['app'] if me['app'] != '?' else None
    _cache[pid] = (time.time(), me)
    if len(_cache) > 500:
        for k in sorted(_cache, key=lambda k: _cache[k][0])[:250]: _cache.pop(k, None)
    return me


def _lsof_tcp(spec):
    """[(pid, local, remote)] for established TCP connections matching an lsof -i spec."""
    try:
        out = subprocess.run([LSOF, '-nP', f'-iTCP{spec}', '-sTCP:ESTABLISHED', '-Fpn'], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError): return []
    rows, pid = [], None
    for line in out.split('\n'):
        if line.startswith('p'): pid = int(line[1:])
        elif line.startswith('n') and '->' in line and pid:
            local, _, remote = line[1:].partition('->')
            rows.append((pid, local, remote))
    return rows


def _connections(port):
    """Every established connection to or from this local port, from one lsof shared by the requests of the same second."""
    with _conns['lock']:
        if _conns['port'] != port or time.time() - _conns['at'] > 1:
            _conns.update(at=time.time(), port=port, rows=_lsof_tcp(f':{port}'))
        return list(_conns['rows'])


def peer_pid(peer_port, server_port, host='127.0.0.1'):
    """The process on the client end of a local connection: the one whose own end is peer_port. A burst of requests
    shares one lsof; a connection too new for it gets one more look."""
    for _ in range(2):
        for pid, local, remote in _connections(server_port):
            if local.endswith(f':{peer_port}') and remote.endswith(f':{server_port}') and pid != os.getpid(): return pid
        with _conns['lock']: _conns['at'] = 0.0                # not there yet: look once more, fresh
    return None


def caller_pid(connection):
    """The current client of this exact socket, without cached attribution."""
    def endpoint(addr):
        host, port = addr[:2]
        return f'[{host}]:{port}' if ':' in host else f'{host}:{port}'
    server, client = connection.getsockname(), connection.getpeername()
    match = endpoint(client), endpoint(server)
    pids = {pid for pid, local, remote in _lsof_tcp(f':{server[1]}') if (local, remote) == match}
    return pids.pop() if len(pids) == 1 else None


def caller_folder(connection):
    """Private batch reads need the current client of this exact socket."""
    pid = caller_pid(connection)
    return cwd_of(pid) if pid else None


def clients_of(port, skip=()):
    """{pid: connections} of every program connected to this local port right now (the server itself left out)."""
    out = {}
    for pid, local, remote in _lsof_tcp(f':{port}'):
        if remote.endswith(f':{port}') and not local.endswith(f':{port}') and pid not in skip:
            out[pid] = out.get(pid, 0) + 1
    return out
