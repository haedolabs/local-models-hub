"""routing - the slot order across this Mac's instances and its peers', and the CPU signal that shifts it to the peers.

Why: an engine's work is on the GPU, but each token still needs a few CPU cycles on time (the engine's scheduler, the
server's I/O, the gateway). Measured on an M5 Max (18 cores) with the CPU at 0% idle from another program's work:
qwen/qwen3.6-35b-a3b answered at about 1 token/s (163 tokens in 170 s; a 30-token prompt took 7 s to read), against 63
to 67 tokens/s alone and 156 tokens/s four at once at 72% idle. A peer Mac's CPU is its own, so while this Mac's CPU is
saturated its free slots answer faster than this Mac's.

The signal: the memory sampler (admission.refresh_sample, once a second) reads the host's CPU ticks (mach
host_statistics, HOST_CPU_LOAD_INFO: user, system, idle and nice ticks summed over every core) and publishes the busy
fraction over the last WINDOW seconds in run/admission.json, with the shift's state: saturated once the fraction has
stayed at or above "above" for "seconds", and back to normal once it has stayed below "below" for "seconds"
(hysteresis, so it does not flap; the load average is not used: it lags by minutes). A peer reports its own figure in
GET /hub/peer, so a front passes over a peer whose CPU is saturated too. models.json: "cpu_routing": {"above": 0.9,
"below": 0.75, "seconds": 5} (the defaults), or false to keep the normal order whatever the CPU.

The order (order(), the one place it is built; gateway.Door._candidates gives it the copies):
  normal     a person waiting (chat, ask) takes this Mac's instances first, then the peers'; any other kind takes each
             host's first instance before a second instance on any one host: local instance 1, the peers' first
             instances, local instance 2, the rest of the peers' slots (GUIDE.md, Peers).
  shifted    this Mac's CPU saturated: the peers whose own CPU is not saturated come first for every kind, then the
             normal order of the rest.
  affinity   a conversation's own copy (affinity.py) goes first; while shifted, first among the peers when it is on a
             peer, or first after them when it is on this Mac.
  measured   optional "performance_routing": true ranks comparable copies by recent service time within that CPU
             order, before applying affinity. The estimates live in this worker only.
Admission by context size (admission.fits, peers.Link.ctx_fits) applies to whichever copy the order offers.

Each request's row in requests.jsonl keeps this Mac's CPU busy fraction over the request (`cpu`) and, when the shift put
the peers first, `peers_first: true`.

The same reading sets the patience of a deploy (Patience): every time limit that guards install's path against a hang (a
new worker's self-test and warm-up, a release's own checks, the waits for a new supervisor and for the new release on
both addresses, the check's sandbox suites) runs STRETCH times longer while this Mac's CPU has been SATURATED or more busy
over the wait, and a limit that runs out then proves nothing about the code it waited for. Measured with every core held
by another program's work (0.6% idle): a cold worker's self-test request took more than its 20 s, the release was marked
bad, and the same release deployed in 5.4 s once the CPU was 58% idle. models.json's "cpu_routing" does not change this."""
import collections, ctypes, ctypes.util, math, statistics, threading, time

from . import llmshare

DEFAULT = dict(above=0.9, below=0.75, seconds=5)
WINDOW = 3.0              # seconds the busy fraction is taken over
STALE = 15.0              # seconds after which a published reading no longer shifts anything
SATURATED = DEFAULT['above']   # the busy fraction over a wait at which a deploy's time limits stretch (supervisor.py keeps a copy)
STRETCH = 6               # how much longer they run then (supervisor.py keeps a copy)
HOST_CPU_LOAD_INFO, COUNT = 3, 4
_mach = {}


def ticks():
    """The host's CPU ticks since boot, summed over every core: (user, system, idle, nice), or None where mach does not say."""
    try:
        if 'lib' not in _mach:
            lib = ctypes.CDLL(ctypes.util.find_library('c'))
            lib.mach_host_self.restype = ctypes.c_uint
            lib.host_statistics.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint)]
            lib.host_statistics.restype = ctypes.c_int
            _mach.update(lib=lib, host=lib.mach_host_self())      # one send right, kept: not one per reading
        info, n = (ctypes.c_uint * COUNT)(), ctypes.c_uint(COUNT)
        if _mach['lib'].host_statistics(_mach['host'], HOST_CPU_LOAD_INFO, info, ctypes.byref(n)) != 0: return None
        return tuple(int(x) for x in info)
    except (OSError, AttributeError, TypeError): return None


def busy_between(a, b):
    """The busy fraction between two readings (user, system and nice over all ticks; 32-bit counters that wrapped
    still count), rounded to 3 places, or None when no tick passed."""
    if not a or not b or len(a) != COUNT or len(b) != COUNT: return None
    d = [(y - x) & 0xffffffff for x, y in zip(a, b)]
    total = sum(d)
    return round((d[0] + d[1] + d[3]) / total, 3) if total > 0 else None


def since(start):
    """This Mac's CPU busy fraction from a reading of ticks() until now (a request's start to its end), or None."""
    return busy_between(start, ticks()) if start else None


class Patience:
    """A time limit that stretches while this Mac's CPU is saturated (the module docstring): over() once `seconds` have
    passed and the CPU busy fraction since the start is below SATURATED (or unknown), or once STRETCH times `seconds`
    have passed. busy: that fraction when last looked at past `seconds`; saturated: whether it was SATURATED or more, so
    a limit that ran out says whether it proves anything."""
    def __init__(self, seconds, stretch=STRETCH):
        self.seconds, self.most, self.t0, self.c0, self.busy = seconds, seconds * stretch, time.time(), ticks(), None

    def waited(self): return time.time() - self.t0

    def over(self):
        w = self.waited()
        if w < self.seconds: return False
        self.busy = since(self.c0)
        return not self.saturated or w >= self.most

    @property
    def saturated(self): return self.busy is not None and self.busy >= SATURATED

    def words(self):
        """'this Mac's CPU 99% busy over the wait' when saturated, else ''."""
        return f"this Mac's CPU {100 * self.busy:.0f}% busy over the wait" if self.saturated else ''


class Meter:
    """The busy fraction over the last `window` seconds, from readings added as they come."""
    def __init__(self, window=WINDOW):
        self.window, self.seen = window, collections.deque()

    def add(self, now, t):
        if not t: return None
        self.seen.append((now, t))
        while len(self.seen) > 2 and self.seen[1][0] <= now - self.window: self.seen.popleft()
        return busy_between(self.seen[0][1], t) if len(self.seen) > 1 else None


class Shift:
    """Saturated once the busy fraction has stayed at or above `above` for `seconds`; normal again once it has stayed
    below `below` for `seconds`. since: when it last changed."""
    def __init__(self):
        self.on, self.since, self.cross = False, None, None

    def step(self, busy, now, c):
        if busy is None or not c:
            self.on, self.cross = False, None
            return False
        crossing = busy < c['below'] if self.on else busy >= c['above']
        if not crossing: self.cross = None
        else:
            if self.cross is None: self.cross = now
            if now - self.cross >= c['seconds']: self.on, self.since, self.cross = not self.on, now, None
        return self.on


METER, SHIFT = Meter(), Shift()


def conf():
    """The thresholds: models.json's "cpu_routing" over DEFAULT, or None when it is false (no shift)."""
    v = llmshare.settings().get('cpu_routing', True)
    if v is False or v is None: return None
    out = dict(DEFAULT)
    if isinstance(v, dict): out.update({k: float(v[k]) for k in DEFAULT if isinstance(v.get(k), (int, float)) and not isinstance(v.get(k), bool)})
    return out


def sample(now=None):
    """One reading for the memory sampler's file: {at, busy, saturated, since, above, below}, or None without mach."""
    from . import hardware
    hardware.sample_power()
    now = time.time() if now is None else now
    busy = METER.add(now, ticks())
    c = conf()
    on = SHIFT.step(busy, now, c)
    if busy is None: return None
    return dict(at=round(now, 3), busy=busy, saturated=bool(on), since=round(SHIFT.since, 1) if SHIFT.since else None,
                **({'above': c['above'], 'below': c['below'], 'seconds': c['seconds']} if c else {}))


def _good(d):
    return isinstance(d, dict) and isinstance(d.get('busy'), (int, float)) and isinstance(d.get('at'), (int, float)) and time.time() - d['at'] <= STALE


def here():
    """This Mac's published CPU reading (run/admission.json), or {} when it is missing or older than STALE seconds."""
    from . import admission
    d = admission.host_sample(max_age=None).get('cpu')
    return d if _good(d) else {}


def saturated():
    """Whether routing is shifted to the peers now: this Mac's CPU judged saturated by the sampler."""
    return bool(here().get('saturated'))


def peer_cpu(copy):
    """A peer's own CPU reading, from its last report ({} for an older hub or none)."""
    from . import peers
    try: return peers.LINK.cpu(copy) or {}
    except Exception as e: llmshare._error('routing: a peer\'s CPU reading', e); return {}


def peer_saturated(copy):
    return bool(peer_cpu(copy).get('saturated'))


class Service:
    """A worker's recent service durations and interactive use. No prompts, project IDs, queue time or failed attempts."""
    def __init__(self):
        self.lock = threading.Lock()
        self.times = collections.OrderedDict()
        self.recent = {}

    def record(self, key, seconds):
        if not (seconds > 0 and math.isfinite(seconds)): return
        with self.lock:
            samples = self.times.setdefault(key, collections.deque(maxlen=9))
            samples.append((time.monotonic(), seconds))
            self.times.move_to_end(key)
            if len(self.times) > 2048: self.times.popitem(last=False)

    def rank(self, copies, size):
        """Sort only positions with enough comparable observations. Keep unknown copies and ties in normal order."""
        if len(copies) < 2: return copies
        active = collections.Counter(c for c, _ in llmshare.answering_here())
        measured, cutoff = {}, time.monotonic() - 600
        with self.lock:
            for c in copies:
                key = c, size, min(2, active[c])
                recent = [s for t, s in self.times.get(key, ()) if t >= cutoff]
                if len(recent) >= 3: measured[c] = statistics.median(recent)
        ranked = iter(sorted((c for c in copies if c in measured), key=measured.get))
        return [next(ranked) if c in measured else c for c in copies]


SERVICE = Service()


def _parallel(copy):
    """A soft limit from the listing or the peer's last offer, both already in memory. The slot take checks again."""
    from . import peers
    model, name = peers.split(copy)
    if not name:
        value = next((r.get('parallel') for r in llmshare.listed() if isinstance(r, dict) and r.get('id') == copy), None)
    else:
        with peers.LINK.lock:
            peer = peers.LINK.peers.get(name)
            value = peer.cap.get(model) if peer and isinstance(peer.cap, dict) else None
    return value if type(value) is int and value > 0 else 1


class Plan:
    """One request, possibly retried. Capture load when a grant succeeds, before dispatch, not at completion."""
    def __init__(self, kind, stage, need, asked, embeds, profile, enabled, embedding_inputs=None):
        self.person = kind in llmshare.PEOPLE
        self.profile, self.enabled = profile, enabled
        self.short = (enabled and not self.person and not embeds and stage in ('format', 'repair')
                      and 0 < asked <= 512 and 0 < need <= 8192)
        context = sum(need > n for n in (2048, 8192, 32768))
        output = sum(asked > n for n in (128, 512, 2048)) if asked else None
        # An embedding model's context limit can conceal large differences in batch size.
        if embeds: output = sum(embedding_inputs > n for n in (1, 8, 32, 128)) if embedding_inputs else None
        self.size = (embeds, context, output)
        self.load = 0

    def available(self, candidates, active):
        """Under the grant lock. Limit background grants on hosts serving people and briefly after they finish."""
        if self.person: return candidates
        from . import hardware, peers
        background = collections.Counter(c for c, person in active if not person)
        interactive = {peers.split(c)[1] for c, person in active if person}
        now = time.monotonic()
        with SERVICE.lock:
            interactive.update(k for k, until in SERVICE.recent.items() if until > now)

        def allowed(copy):
            if not background[copy]: return True
            adaptive = self.enabled and peers.split(copy)[1] in interactive
            if not adaptive and self.profile in ('balanced', 'batch'): return True
            parallel = _parallel(copy)
            limit = hardware.background_slots(parallel, self.profile) if peers.split(copy)[1] is None else parallel   # the profile is this Mac's
            if adaptive: limit = min(limit, max(1, parallel // 2))
            return background[copy] < limit

        return [c for c in candidates if allowed(c)]

    def released(self, copy):
        if not self.person or not self.enabled: return
        from . import peers
        now = time.monotonic()
        with SERVICE.lock:
            SERVICE.recent = {k: until for k, until in SERVICE.recent.items() if until > now}
            SERVICE.recent[peers.split(copy)[1]] = now + 5

    def observe(self, copy, seconds):
        if self.enabled: SERVICE.record((copy, self.size, self.load), seconds)


def request(kind, stage, need, asked, embeds, embedding_inputs=None):
    """Read settings once per request, outside the queue and grant loops."""
    from . import hardware
    enabled = llmshare.settings().get('performance_routing', False)
    profile = hardware.profile()
    if not enabled and profile in ('balanced', 'batch'): return None
    return Plan(kind, stage, need, asked, embeds, profile, enabled, embedding_inputs)


def order(local, there, kind, first_free=lambda c: True, prefer=None, shifted=False, busy_peer=lambda c: False, plan=None):
    """The copies in the order a request takes them (module docstring). local: this Mac's usable copies, first instance
    first; there: the peers' copies; first_free(copy): a peer's first instance still has room for this Mac; prefer: the
    conversation's own copy; shifted: this Mac's CPU saturated; busy_peer(copy): that peer's CPU saturated."""
    local, there = list(local), list(there)
    if there and len(local) > 1 and kind not in llmshare.PEOPLE:
        first = [c for c in there if first_free(c)]
        normal = local[:1] + first + local[1:] + [c for c in there if c not in first]
    else: normal = local + there
    calm = [c for c in there if not busy_peer(c)] if shifted else []
    rest = [c for c in normal if c not in calm]
    if plan and plan.enabled:
        if shifted:
            calm = SERVICE.rank(calm, plan.size)
            # Never promote a saturated peer on the basis of a duration measured before saturation.
            ranked = iter(SERVICE.rank(local, plan.size))
            rest = [next(ranked) if c in local else c for c in rest]
        else: rest = SERVICE.rank(rest, plan.size)
    out = calm + rest
    if prefer in out and out[0] != prefer:
        at = 0 if prefer in calm or not calm else len(calm)
        out.remove(prefer); out.insert(at, prefer)
    return out


def view():
    """For the screens: {shifted, busy, since, above, below, passed: [peers passed over], words} (words None while the
    order is normal)."""
    d, out = here(), dict(shifted=False, words=None)
    if not d: return out
    out.update(busy=d.get('busy'), since=d.get('since'), above=d.get('above'), below=d.get('below'), shifted=bool(d.get('saturated')))
    if not out['shifted']: return out
    from . import peers
    try: ps = [p for p in peers.view() if p.get('state') == 'up']
    except Exception as e: ps = []; llmshare._error('routing: the peers\' view', e)
    out['passed'] = [p['name'] for p in ps if (p.get('cpu') or {}).get('saturated')]
    calm = [p['name'] for p in ps if p['name'] not in out['passed']]
    why = (f"this Mac's CPU {100 * d['busy']:.0f}% busy" + (f" since {time.strftime('%H:%M:%S', time.localtime(d['since']))}" if d.get('since') else '')
           + (f" (at or above {100 * d['above']:.0f}% for {d.get('seconds', DEFAULT['seconds']):g} s; local instances first again below {100 * d['below']:.0f}%)" if d.get('above') else ''))
    passed = (f"; passed over: {', '.join(f'peer {n} (its CPU saturated too)' for n in out['passed'])}" if out['passed'] else '')
    out['words'] = (f"routing: peers first ({', '.join(calm)}) for every kind: {why}{passed}" if calm else
                    f"routing: no peer can take requests first: {why}{passed or '; no peer up'}")
    return out


def words():
    return view().get('words')
