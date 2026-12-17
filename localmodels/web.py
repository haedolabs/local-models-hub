"""web - the hub's dashboard: a page at http://localhost:1235 (the door serves it) and the readings behind it.

  /                 the page (dash.html): live state and charts, refreshed every 2 s, laid out to fit one screen
  /hub/snapshot     what is using the models now: LM Studio and each copy's slots (colored by the project holding
                    them) and its work since it was loaded against its recycle band, a copy down or being recycled, the
                    crashes and recycles of the week, every program using a model (with the step it is on), every
                    coding session, the door's queue, the Mac
  /hub/history      the last minutes from the hub's request log and the requests in flight now: answers at once by
                    project, waits, tokens a second (measured from the requests that finished; `inflight`: the requests
                    still answering, estimated at their instance's measured rate, rates()), requests by project, and the
                    memory the door samples every 15 s. The bucket under way holds the average over its elapsed part.
  /hub/efficiency   request costs and latency by stage and host, with the operating profile and capacity recommendations
  /hub/recent       the last requests (project, kind, copy, seconds, waits, tokens, the step; never the content)
  /hub/accent       the Mac's system accent color (System Settings > Appearance), for the page's color setting

Readings are gathered when the page asks (cached 2 s, one computation at a time however many pages ask), so nothing
runs while nobody looks, except the memory sample.
"""
import collections, json, os, re, subprocess, threading, time

from . import HOME, NAME, VERSION, admission, batches, claims, crashes, dash, errors, llmshare, maint, names, peers, recycle, routing, sessions
from . import names as names_mod          # colors() takes a parameter called names

PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'dash.html')
COLORS = MEMORY = None        # colors.json (project -> color slot, first come, kept while the project is seen) and memory.jsonl (a day of samples)


@llmshare.on_state
def _state_paths(root):
    global COLORS, MEMORY
    COLORS, MEMORY = os.path.join(root, 'colors.json'), os.path.join(root, 'memory.jsonl')


SLOTS = 7                                               # categorical slots for projects; the rest share "other"
_lock, _cache = threading.Lock(), {}
_locks = collections.defaultdict(threading.Lock)
_mem = collections.deque(maxlen=24 * 60 * 4)            # (time, GB used here, {peer: [used, total]} or None) every 15 s: a day


# ---------------------------------------------------------------- the Mac's accent color
# AppleAccentColor as System Settings > Appearance writes it, with the sRGB value macOS draws for it (controlAccentColor);
# no key is Multicolor, which draws blue. The page offers it beside Haedo Labs™ Sapphire, its default, and a color of one's own.
ACCENTS = {-1: ('Graphite', '#989898'), 0: ('Red', '#e0383e'), 1: ('Orange', '#f7821b'), 2: ('Yellow', '#ffc726'),
           3: ('Green', '#62ba46'), 4: ('Blue', '#007aff'), 5: ('Purple', '#953d96'), 6: ('Pink', '#f74f9e')}


def accent():
    """-> {name, color}: the Mac's accent now (read on each call; it changes when the person changes it)."""
    try:
        r = subprocess.run(['defaults', 'read', '-g', 'AppleAccentColor'], capture_output=True, text=True, timeout=3)
        n = int(r.stdout.strip()) if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError): n = None
    name, color = ACCENTS.get(n, ('Multicolor', ACCENTS[4][1]))
    return dict(name=name, color=color)


# ---------------------------------------------------------------- colors that follow the project
def colors(names=()):
    """{project: slot 1..7, or 0 for "other"}; a new project takes the next free slot and keeps it while it is seen;
    when every slot is taken, the slot of the project not seen for longest (a week or more) is passed on. Read and written
    under colors.json.lock as well, so two gateways never give one slot to two projects."""
    with _lock, llmshare.flocked(COLORS + '.lock'):
        try: d = json.load(open(COLORS))
        except (OSError, ValueError): d = {}
        if 'slots' not in d: d = dict(slots={k: v for k, v in d.items() if isinstance(v, int)}, seen={})
        slots, seen, now, changed = d['slots'], d.setdefault('seen', {}), time.time(), False
        for old in [p for p in slots if names_mod.project(p) != p]:    # a name the person renamed gives up its slot
            slots.pop(old, None); seen.pop(old, None); changed = True
        for n in names:
            if not n: continue
            if seen.get(n, 0) < now - 3600: seen[n] = now; changed = True
            if n in slots: continue
            used = set(slots.values())
            free = next((i for i in range(1, SLOTS + 1) if i not in used), None)
            if free is None:
                old = min((p for p in slots if slots[p]), key=lambda p: seen.get(p, 0), default=None)
                if old and seen.get(old, 0) < now - 7 * 86400: free = slots.pop(old)
            slots[n] = free or 0; changed = True
        if changed:
            try: os.makedirs(llmshare.SHARED, exist_ok=True); llmshare._write(COLORS, d)
            except OSError: pass
        return {n: slots.get(n, 0) for n in names if n}               # only the names on screen, never the whole history


def _cached(key, seconds, fn, screens=False):
    """fn()'s value for `seconds`; while one thread computes it, the others wait for that value instead of computing too.
    screens: the value shows what the screens show, so a caller takes it only while that is as it was when it was computed
    (names.screen_key, looked at as the caller takes it), and it is computed while that holds still (names.steady)."""
    look = names.screen_key if screens else lambda: None
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < seconds and hit[2] == look(): return hit[1]
    with _locks[key]:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < seconds and hit[2] == look(): return hit[1]
        val, tag = names.steady(fn) if screens else (fn(), None)
        if screens and tag is None: return val                     # computed with every name hidden: not kept
        _cache[key] = (time.time(), val, tag)
        return val


def extensions():
    """The extensions for the dashboard's launcher (localmodels/extensions.py, GET /hub/extensions), their menus asked at
    most every 5 s; none in screenshot mode, where only the projects kept are named."""
    if names.presenting(): return []
    from . import extensions as ext
    return _cached('extensions', 5, ext.view)


# ---------------------------------------------------------------- now
def about(home=None):
    """The dashboard's corner: {version, license, copyright, copyright_url, source}, read from the hub's own LICENSE and
    plugin manifest (install copies both beside the code), so no name or address is written into the code itself. The
    copyright line links to the manifest author's https address."""
    home = home or HOME
    lic = cr = src = site = None
    try:
        lines = [l.strip() for l in open(os.path.join(home, 'LICENSE')) if l.strip()]
        lic = lines[0] if lines else None
        cr = next((re.sub(r'^Copyright\s*(\(c\)|©)?\s*', '© ', l, flags=re.I) for l in lines if l.lower().startswith('copyright')), None)
    except OSError: pass
    try:
        m = json.load(open(os.path.join(home, '.claude-plugin', 'plugin.json')))
        src = m.get('repository') or m.get('homepage')
        site = m['author'].get('url') if isinstance(m.get('author'), dict) else None
    except (OSError, ValueError): pass
    https = lambda u: u if isinstance(u, str) and u.startswith('https://') else None
    return dict(name=NAME, version=VERSION, license=lic, copyright=cr, copyright_url=https(site), source=https(src))


def snapshot():
    return _cached('snapshot', 2, _snapshot, screens=True)


def pauses_view(marks=None):
    """Every pause in force (runs.pause, runs.pause_session), as screens and clients see it: names.pause() with held (its
    requests waiting at the gateway now) and finishing (its requests still answering). One view for /hub/snapshot and
    /hub/runs. A request counts under the pause the gateway holds it by: its run's or project's, else its session's."""
    from . import runs
    marks = llmshare.inflight() if marks is None else marks
    ps, ss = sorted(runs.pauses(), key=lambda p: not p.get('run')), runs.session_pauses()
    held, finishing = collections.Counter(), collections.Counter()
    for f in marks:
        p = next((p for p in ps if f.get('project') == p['project'] and (not p.get('run') or f.get('run') == p['run'])
                  and (not p.get('run_id') or f.get('run_id') == p['run_id'])), None)
        p = p or next((x for x in ss if x['session'] in (f.get('session'), f.get('host_session'))), None)
        if not p: continue
        k = names.pause_key(p)
        if f.get('state') == 'paused': held[k] += 1
        elif f.get('state') == 'answering': finishing[k] += 1
    quiet = names.private_sessions(marks)
    return [dict(p, held=held[p['key']], finishing=finishing[p['key']]) for p in (names.pause(x, quiet=quiet) for x in ps + ss)]


def screen_pauses(marks=None):
    """pauses_view() as the dashboard lists it: pauses holding or finishing requests, or set within runs.ACTIVE. An older
    one with nothing waiting stays in force and in `localmodels pause`, and shows again once a request meets it."""
    from . import runs
    since = time.time() - runs.ACTIVE
    return [p for p in pauses_view(marks) if p['held'] or p['finishing'] or (p['at'] or 0) >= since]


def _embeddings(rows):
    """The embedding families in the settings, loaded or not (models.embeddings_view); [] when it cannot be read."""
    from . import models
    try: return models.embeddings_view(rows)
    except Exception as e: errors.record('snapshot: embedding families', e); return []


def _snapshot():
    lm, users = dash.lmstudio(), dash.users()
    cs = dash.recent_sessions(users=users)
    holders = collections.defaultdict(collections.Counter)          # copy -> {project: answering}
    marks = llmshare.inflight()
    for f in marks:
        if f.get('state') == 'answering': holders[f.get('copy') or f.get('model')][names.project(f.get('project'))] += 1
    loads = admission.in_flight(marks)                               # copy -> tokens of context in flight (admission.py)
    room = collections.Counter(f.get('model') for f in marks if f.get('state') == 'queued' and f.get('wait_for'))   # waiting for room
    try: view = _cached('recycle-view', 10, lambda: recycle.view(lm['models']))
    except Exception as e: view = dict(copies={}, job=None, last={}); errors.record('snapshot: recycle view', e)
    job = view.get('job')
    fams = []
    for f in lm['families']:
        cps, downs, stalls = [], crashes.down_copies(f['id']), crashes.stalled_copies(f['id'])
        for c in f['copies']:
            hold = [dict(project=p, n=n) for p, n in holders.get(c['id'], collections.Counter()).most_common()]
            other = max(0, c.get('busy', 0) - sum(h['n'] for h in hold))         # held by a program that went straight in
            if other: hold.append(dict(project='direct to LM Studio', n=other))
            cps.append(dict(id=c['id'], state=c['state'], parallel=c['parallel'], busy=c.get('busy', 0), context=c['context'],
                            size=c.get('size'), holders=hold, served=view['copies'].get(c['id']),
                            recycling=job['state'] if job and job.get('copy') == c['id'] else None, down=c['id'] in downs, stalled=c['id'] in stalls,
                            ctx=dict(load=loads.get(c['id'], 0), budget=admission.budget(c['id']))))
        fams.append(dict(id=f['id'], kind=f.get('kind', 'llm'), at_once=f['at_once'], busy=f['busy'], size=round(f['size'], 1), copies=cps,
                         waiting_room=sum(n for m, n in room.items() if llmshare.family(m) == f['id'])))
    n, secs, refused = _cached('waits7', 30, lambda: llmshare.waits(7))
    out = dict(time=time.time(), clock=time.strftime('%H:%M:%S'),
               door=dict(up=True, port=llmshare.HUB_PORT, queue=llmshare.waiting()),       # every live gateway's queue
               lmstudio=dict(server=lm['server'], families=fams, listing_ok=llmshare.read_ok(), listing_age=round(llmshare.listing_age()),
                             embeddings=_embeddings(lm['models'])),
               settings_error=llmshare.settings_error(), write_problem=llmshare.write_problem(), batches=batches.overview(),
               crashes=dict(down=crashes.down(), recent=_cached('crash-history', 15, lambda: crashes.history(7)), stalled=crashes.stalled()),
               recycle=dict(job=job, words=recycle.words(job) if job else None, recent=_cached('recycles', 15, lambda: recycle.recent(7)[:10]), held=recycle.held_back()),
               users=[{k: v for k, v in u.items() if k not in ('host_session',)} for u in users],
               sessions=cs, claude=sessions.by_source(cs)['Claude Code'],
               mac=dash.mac(), waits7=dict(waits=n, minutes=round(secs / 60, 1), refused=refused), presenting=bool(names.presenting()))
    out['about'] = _cached('about', 3600, about)
    try: out['paused'] = screen_pauses(marks)
    except Exception as e: out['paused'] = []; errors.record('snapshot: pauses', e)
    try: out['claims'] = claims.view()           # which session works in which checkout: here, and each peer's apart
    except Exception as e: out['claims'] = None; errors.record('snapshot: claims', e)
    from . import runs
    out['declared'] = []
    for plan in dash.going_plans():
        project, run, rid = plan['project'], plan['run'], plan['run_id']
        p = runs.paused_for(project, run, rid)
        out['declared'].append(dict(project=names.project(project), name=names.label(project, run), run_id=rid,
                                    paused=names.pause(p) if p else None))
    try:                                          # the heavy-run queue (heavy.py): who holds the turn and who waits, with estimates
        from . import heavy
        out['heavy'] = heavy.queue()
    except Exception as e: out['heavy'] = None; errors.record('snapshot: heavy runs', e)
    try: out['maintenance'] = maint.view()
    except Exception as e: out['maintenance'] = None; errors.record('snapshot: maintenance', e)
    quiet = names_mod.presenting()                       # screenshot mode: a failed switch shows with no error details
    try:
        s = maint.switching()
        out['switching'] = dict(s, words='') if s and quiet else s
    except Exception as e: out['switching'] = None; errors.record('snapshot: switching', e)
    try:
        u = maint.using()
        out['model_switch'] = dict(u, words='' if quiet else llmshare.shown(u.get('words'), names_mod.project)) if u else None
    except Exception as e: out['model_switch'] = None; errors.record('snapshot: model switch', e)
    try:
        from . import demand
        out['switch_requests'] = demand.screen()
    except Exception as e: out['switch_requests'] = None; errors.record('snapshot: switch requests', e)
    try:                                          # this Mac's peers (each one's state, the link, the families it serves) and this Mac as a peer
        out['peers'] = claims.screen_peers(peers.view())
        for p in out['peers']:
            for f in (p.get('families') or {}).values(): f['holders'] = {names.project(k): v for k, v in (f.get('holders') or {}).items()}
            if quiet and p.get('switching'): p['switching'] = dict(p['switching'], words='')
        out['link'] = dict(me=peers.me(), serving=peers.serving(), listening=peers.LISTEN.get('words'), problems=peers.problems())
    except Exception as e: out['peers'], out['link'] = [], dict(problems=[f'could not read the peers: {type(e).__name__}: {e}']); errors.record('snapshot: peers', e)
    try: out['routing'] = routing.view()                               # the CPU shift: peers first while this Mac's CPU is saturated
    except Exception as e: out['routing'] = None; errors.record('snapshot: routing', e)
    out['pool'] = dash.pool(out['mac'], out['peers'])                    # memory across this Mac and its peers
    out['errors'] = errors.summary(10)                                   # anything the error record holds from the last 10 minutes
    if out['errors'] and names.presenting(): out['errors'] = {k: v for k, v in out['errors'].items() if k != 'last'}   # (screenshot mode: a count only)
    try: out['soc'] = dash.every('soc', 1.5, dash.soc)                  # the chip at work: per-core CPU load, GPU utilization
    except Exception as e: out['soc'] = None; errors.record('snapshot: soc', e)
    out['colors'] = colors([u['project'] for u in users] + [h['project'] for f in fams for c in f['copies'] for h in c['holders'] if h['project'] != 'direct to LM Studio']
                           + [k for p in out['peers'] for f in (p.get('families') or {}).values() for k in f['holders']])
    return out


# ---------------------------------------------------------------- over time
RATE_WINDOW, RATE_LAST = 1800, 20     # an instance's rate: its last 20 answers that ended within 30 minutes


def rates(rows, now):
    """Each instance's completion tokens a second per request, measured on its answers lately: {copy: rate}. A request
    answered without streaming shows nothing until it is whole (LM Studio's log writes no line per token), so one still
    answering is counted at this rate: the tokens of the copy's last RATE_LAST answers over the seconds they took from
    their slot to their end (prompt reading included), within RATE_WINDOW seconds. A copy with none has no rate; nothing
    is assumed for it."""
    by = collections.defaultdict(list)
    for r in rows:
        copy, toks, at = r.get('copy'), r.get('completion_tokens') or 0, r.get('at') or 0
        work = llmshare.answer_seconds(r)
        if r.get('status') == 200 and copy and toks > 0 and work > 0 and now - RATE_WINDOW <= at <= now: by[copy].append((at, toks, work))
    return {c: sum(x[1] for x in xs) / sum(x[2] for x in xs) for c, xs in ((c, sorted(xs)[-RATE_LAST:]) for c, xs in by.items())}


def history(minutes=60):
    try: minutes = int(float(minutes or 60))
    except (TypeError, ValueError): minutes = 60
    minutes = max(5, min(minutes, 24 * 60))
    return _cached(f'history-{minutes}', 5, lambda: _history(minutes), screens=True)


def _history(minutes):
    now = time.time()
    step = 10 if minutes <= 60 else 30 if minutes <= 180 else 60 if minutes <= 360 else 240
    t0 = now - minutes * 60
    t0 -= t0 % step
    n = int((now - t0) // step) + 1
    rows = llmshare.requests_log(minutes / 60 + 0.5)
    answering, waiting, tokens, inflight = collections.defaultdict(lambda: [0.0] * n), [0.0] * n, [0.0] * n, [0.0] * n

    def spread(a, b, add):
        """add(bucket, share of the bucket covered) for the interval [a, b]."""
        a, b = max(a, t0), min(b, t0 + n * step)
        if b <= a: return
        i = int((a - t0) // step)
        while i < n and t0 + i * step < b:
            lo, hi = t0 + i * step, t0 + (i + 1) * step
            add(i, (min(b, hi) - max(a, lo)) / step); i += 1
    for r in rows:
        end, work, wait = r.get('at', 0), llmshare.answer_seconds(r), r.get('waited') or 0
        began = end - work
        p = names.project(r.get('project'))
        spread(began - wait, began, lambda i, s: waiting.__setitem__(i, waiting[i] + s))
        spread(began, end, lambda i, s, p=p: answering[p].__setitem__(i, answering[p][i] + s))
        toks = r.get('completion_tokens') or 0
        if toks and work: spread(began, end, lambda i, s, k=toks / work: tokens.__setitem__(i, tokens[i] + s * k))
    live, rate, estimated, unmeasured = 0, rates(rows, now), 0, 0
    marks = llmshare.inflight()
    for f in marks:                                     # the requests in flight now: the chart's right edge is the present, not the last finished request
        p, since = names.project(f.get('project')), (f.get('since') or now) + (f.get('paused') or 0)
        if f.get('state') == 'answering':
            a0 = f.get('answering_since') or since
            spread(f.get('queued_since') or since, a0, lambda i, s: waiting.__setitem__(i, waiting[i] + s))
            spread(a0, now, lambda i, s, p=p: answering[p].__setitem__(i, answering[p][i] + s)); live += 1
            if f.get('ep') == 'embeddings': continue    # no completion tokens
            k = rate.get(f.get('copy'))                 # its copy's measured rate (rates()): an estimate until it finishes
            if not k: unmeasured += 1; continue
            asked = f.get('answer') or 0                # its max_tokens: never counted past what it may write
            spread(a0, min(now, a0 + asked / k) if asked else now, lambda i, s, k=k: inflight.__setitem__(i, inflight[i] + s * k)); estimated += 1
        elif f.get('state') == 'queued':
            spread(f.get('queued_since') or since, now, lambda i, s: waiting.__setitem__(i, waiting[i] + s))
    under_way = (now - (t0 + (n - 1) * step)) / step    # the last bucket has only begun: its average over the part elapsed,
    if 0 < under_way < 1:                               # so the right edge reads the present instead of dipping
        for xs in (*answering.values(), waiting, tokens, inflight): xs[-1] /= under_way
    # requests by project, in coarser bars
    bar = max(step, 60 if minutes <= 60 else 300 if minutes <= 360 else 1800)
    b0 = now - minutes * 60; b0 -= b0 % bar
    nb = int((now - b0) // bar) + 1
    req = collections.defaultdict(lambda: [0] * nb)
    for r in rows:
        i = int((r.get('at', 0) - b0) // bar)
        if 0 <= i < nb: req[names.project(r.get('project'))][i] += 1
    mem = [x for x in list(_mem) if x[0] >= now - minutes * 60]
    there = sorted({k for x in mem if x[2] for k in x[2]})                     # peers sampled in the window, stacked over this Mac
    local = round(dash.memory()[1])
    rnd = lambda xs: [round(x, 2) for x in xs]
    shown = sorted(set(answering) | set(req))
    from . import runs
    active = {names.project(r.get('project')) for r in rows if r.get('at', 0) >= now - runs.ACTIVE} | {names.project(f.get('project')) for f in marks}
    return dict(start=t0, step=step, n=n, now=now, active=sorted(p for p in active if p), answering={p: rnd(v) for p, v in answering.items()}, waiting=rnd(waiting),
                tokens=rnd(tokens), inflight=rnd(inflight), estimated=estimated, unmeasured=unmeasured, at_once=llmshare.at_once(), live=live,
                requests=dict(start=b0, step=bar, n=nb, by=dict(req)),
                memory=dict(t=[round(x[0]) for x in mem], used=[round(x[1], 1) for x in mem], total=local, name=peers.me(),
                            hosts={k: [((x[2] or {}).get(k) or [None])[0] for x in mem] for k in there},
                            cap=[round(local + sum(v[1] for v in (x[2] or {}).values())) for x in mem]),
                colors=colors(shown))


def efficiency(hours=24):
    """Read the log once per window and profile. Keep the active operating state fresh across a switch."""
    from . import efficiency as metrics, hardware
    try: hours = max(1, min(24, int(hours)))
    except (ValueError, TypeError, OverflowError): hours = 24
    active = hardware.view()

    def measure():
        rows = llmshare.requests_log(hours)
        plan = hardware.plan(hours=hours, rows=rows)
        return dict(metrics.summary(rows), hours=hours, recommendations=plan['families'])

    key = ('efficiency', hours, active['profile'], active['effective'])
    return dict(_cached(key, 10, measure, screens=True), operating=active)


def recent(n=25):
    try: n = max(1, min(int(float(n or 25)), 200))
    except (TypeError, ValueError, OverflowError): n = 25
    out = []
    for raw in llmshare.recent_requests(n, 24):
        r = names.request(raw)                                   # the project and the step as the person named them
        out.append(dict(at=r.get('at'), project=r.get('project'), run_id=r.get('run_id'), kind=r.get('kind'), model=r.get('model'), copy=r.get('copy'),
                        seconds=r.get('seconds'), waited=r.get('waited'), tokens=(r.get('prompt_tokens') or 0) + (r.get('completion_tokens') or 0),
                        out_tokens=r.get('completion_tokens') or 0, status=r.get('status'), step=r.get('step'), note=r.get('note'), tries=r.get('tries'),
                        session_source=sessions.source_of(r.get('session'), r.get('host_session'), r.get('harness')),
                        title=None if names.presenting() or names.private(raw.get('project')) else sessions.title_of(r.get('session'), r.get('host_session'), r.get('harness'))))
    return out


# ---------------------------------------------------------------- the memory sample (the door runs it)
def _mem_row(line):
    """A line of memory.jsonl -> (time, GB used here, {peer: [used, total]} or None), or None. Lines written before peers
    report memory hold [time, GB used here]."""
    try:
        row = json.loads(line)
        return float(row[0]), float(row[1]), (row[2] if len(row) > 2 and isinstance(row[2], dict) else None)
    except (ValueError, TypeError, IndexError, KeyError): return None


def load_tail():
    """Take into this process's samples the rows of memory.jsonl newer than its last one (a day at most): at a gateway's
    warm-up, and when it takes the memory-sampler role from another gateway."""
    last = _mem[-1][0] if _mem else time.time() - 86400
    try:
        for line in open(MEMORY):
            x = _mem_row(line)
            if x and x[0] > last: _mem.append(x)
    except OSError: pass


def sampler(stop=None):
    """Publish admission's memory reading each second; keep a day of chart samples at 15-second intervals. Only
    the memory-sampler role writes either. stop: return between samples when set."""
    load_tail()
    written, next_chart = 0, 0.0
    while stop is None or not stop.is_set():
        try:
            sample = admission.refresh_sample()
            if time.monotonic() >= next_chart and sample:
                next_chart = time.monotonic() + 15
                t, pl = sample['at'], dash.pool(sample)
                u, o = pl['hosts'][0]['used'], {h['name']: [h['used'], h['total']] for h in pl['hosts'][1:]} or None
                _mem.append((t, u, o))
                with open(MEMORY, 'a') as f: f.write(json.dumps([round(t), round(u, 1)] + ([o] if o else [])) + '\n')
                written += 1
                if written % 240 == 0 and os.path.getsize(MEMORY) > 400_000:      # an hour of samples: keep only the last day
                    keep = [json.dumps([round(a), round(b, 1)] + ([o] if o else [])) for a, b, o in list(_mem)]
                    tmp = f'{MEMORY}.{os.getpid()}.tmp'; open(tmp, 'w').write('\n'.join(keep) + '\n'); os.replace(tmp, MEMORY)
        except Exception as e: errors.record('memory sampler', e)
        if stop is None: time.sleep(1)
        elif stop.wait(1): return


def asset(name):
    """A file shipped beside the page, as bytes: the typeface (Libre Franklin, SIL OFL: libre-franklin-OFL.txt) or the board behind it."""
    return open(os.path.join(os.path.dirname(PAGE), name), 'rb').read()


def page():
    try:
        with open(PAGE, 'rb') as f: return f.read().replace(b'__HUB_NAME__', NAME.encode())     # one name, from the package
    except OSError: return b'<p>dash.html is missing from the installed code (localmodels install)</p>'
