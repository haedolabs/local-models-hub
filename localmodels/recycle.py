"""recycle - a copy of a model is unloaded and loaded again before it reaches the amount of work at which LM Studio's engine
has crashed, so the crash is less likely to come at all.

Why: LM Studio's MLX engine dies with "[metal::malloc] Resource limit (499000) exceeded" after a large amount of work on a
copy: the engine's count of Metal buffers grows with the work a copy has done and is only freed when the copy is unloaded.
Measured, tokens processed (prompt and answer together) per copy since its load: with short answers (1,700 to 2,300
tokens written per request) three crashes at 931,000 to 1,175,000, and one copy served 1,354,000 without dying; with long
answers (3,100 to 4,300 written per request) four crashes at 374,691 to 478,356 on one Mac and 445,999 on another, one at
244,748, while one copy served 653,132. No single count (tokens processed, tokens written, requests, the sum of squared
answer lengths) separates the crashes from the survivors, so the band is a hazard zone, not a wall: the threshold sits
below the lowest crash under the heaviest load measured, with room for the answers in flight while a copy drains
(4 answers of 10,000 tokens). Recycling is insurance; the hub's reload of a crashed copy with the door holding and
resending requests (crashes.py, gateway.py) stays the safety net.
This is what web servers do with workers that leak (gunicorn's max_requests, Apache's MaxRequestsPerChild): recycle each
worker after a set amount of work, one at a time and staggered, so the service never stops.

How: models.json gives a family "recycle": {"tokens": 300000, "written": 150000, "soft": 220000, "before_batch": 0.5,
"requests": 0}: tokens processed and tokens written (the answers alone) since the copy was loaded, counted from the hub's
request log; a copy is as far along its band as the count furthest along its own threshold ("recycle": false turns it
off; "written": 0 leaves the answers uncounted; "requests" is a backstop for clients that report no usage, 0 = off).
With long answers every crash measured came at 197,524 to 213,269 tokens written (295,340 to 478,356 processed), so the
written count is the tighter one there; with short answers the processed count reaches its threshold first. The door's keeper (models.keep, every 20 s) asks plan(): a copy past
"tokens", counting the context of its requests in flight (each in-flight marker's estimate, admission.py: with prompt-heavy
work, agent conversations of 18,000 to 44,000 tokens that re-send their history, a copy crossed 300,000 within minutes and
its requests in flight carried it to 404,635 before it could drain), is marked DRAINING, the door sends it nothing new
(gateway.generate leaves it out; a lone copy's requests, or
requests that name that copy, are held as after a crash), its requests in flight finish, and when none is left (the slot
locks and LM Studio's own status agree) models.keep unloads it and loads it again with the family's settings, under the
swap lock, and records it in crashes.jsonl (event "recycled"). LM Studio's server resolves an unload by name to the
oldest-loaded instance of that model key, which is a family's first copy's name: so the first copy is recycled only when it
is the oldest, and an older sibling goes first (oldest_first). models._recycle also checks which instance went: when LM
Studio took another one, that one is loaded again at once and the recycle is given up and retried after RETRY. A copy past "soft" that is idle anyway is recycled on the spot, so the hard
drain rarely runs. before_batch: when a batch begins it asks the door (POST /hub/recycle, which
agent.batch does; or `localmodels recycle`), and a copy past that share of its band is recycled first, so a night's work
starts on fresh copies. One copy at a time; never while its family has a copy down or missing; two minutes between two
recycles of a family, except for a copy past its threshold, which drains 30 s after its sibling is back (GAP_HARD: while
one copy drains the other takes every request, so it reaches its own threshold sooner); a crash during a drain ends it
(the reload is the recycle: crashes.loaded); a drain that has not emptied in 10 minutes is given up and that copy is tried again 10
minutes later (its sibling may be recycled meanwhile), and a copy the watchdog finds stalled (watchdog.py) is reloaded first
without a drain (a stall job: its requests were cut and sent again; LM Studio never calls a stalled engine idle). A copy
loaded with other settings than the family's (LM Studio's window, its just-in-time loading) is recycled the same way, so
the family comes back to its settings. A copy listed under another model key than the family's settings name is a model
change: it is reloaded under the new key only while nothing uses its family (llmshare.swap_blockers, checked again under
llmshare.swap_guard just before the unload), the key is a downloaded model and it fits where the copy is (key_wait); then
without GAP, since nothing is under load. Meanwhile a recycle of it reloads the key it has (models._recycle), and a
missing sibling loads that key too (models.keep), so the family serves one model.

State: keeper.json, under "recycle" (the job in progress, each family's last recycle, fresh-start requests), beside the
crash state and under the same lock (crashes._state). The count starts at the copy's load as the hub saw it
(crashes.loaded_now); a reload made outside the hub within one 20-s look is invisible, so the dash shows each count's start.
"""
import time

from . import crashes, llmshare

DEFAULT = dict(tokens=300_000, written=150_000, soft=220_000, before_batch=0.5, requests=0)
DRAIN_MAX, RETRY, GAP, FRESH_FOR = 600, 600, 120, 1800   # seconds: a drain given up; try that copy again after; between two recycles of a family; a fresh-start request lasts
GAP_HARD = 30             # seconds after a family's last recycle before a copy past its threshold drains (GAP holds the rest)
STALL_GRACE = 30          # seconds a stall job waits for the slots of its cut requests to be let go before it reloads anyway
_counts = {'at': 0.0, 'by': {}}                           # the request log is read at most every 20 s, for every copy at once


def held_back():
    """The families whose recycle waits because a lone copy might not load again, with why: {family: words}."""
    return dict(((crashes._read().get('recycle') or {}).get('held')) or {})


def guardrail_off():
    """Whether LM Studio's model-loading guardrail is Off on this Mac (its settings.json): then it does not refuse the
    hub's loads, so a lone copy unloaded for a recycle can be loaded again."""
    from . import peers
    return peers.guardrail_mode() == 'off'


def thresholds(f):
    """A family's recycle settings (models.json), or None when it is turned off."""
    r = f.get('recycle', True) if isinstance(f, dict) else True
    if r is False or r is None or isinstance(f, dict) and f.get('kind') == 'embedding': return None   # an embedding engine writes nothing
    out = dict(DEFAULT)
    if isinstance(r, dict): out.update({k: v for k, v in r.items() if k in out and isinstance(v, (int, float))})
    return out


def _since(seen, copy):
    return (seen.get(copy) or {}).get('since')


def counts(copy, since):
    """What a copy has answered through the hub since it was loaded: {requests, written, prompt, tokens, since}. since None
    (the hub never saw the load): the last day, which can only count too much and recycle too soon, never too late."""
    t0 = since or time.time() - 86400
    hit = _counts['by'].get(copy)
    if hit and hit['since'] == round(t0) and time.time() - _counts['at'] < 20: return hit
    oldest = min([t0] + [v['since'] for v in _counts['by'].values()])
    rows = llmshare.requests_log((time.time() - oldest) / 3600 + 0.1)
    by = {}
    for r in rows:
        c = r.get('copy') or r.get('model')
        x = by.setdefault(c, dict(requests=0, written=0, prompt=0, tokens=0, rows=[]))
        x['rows'].append(r)
    out = {}
    for c, x in by.items():
        s = hit['since'] if (hit := _counts['by'].get(c)) and c != copy else round(t0)
        mine = [r for r in x['rows'] if r.get('at', 0) >= s]
        w, p = sum(r.get('completion_tokens') or 0 for r in mine), sum(r.get('prompt_tokens') or 0 for r in mine)
        out[c] = dict(requests=len(mine), written=w, prompt=p, tokens=w + p, since=s)
    out.setdefault(copy, dict(requests=0, written=0, prompt=0, tokens=0, since=round(t0)))
    _counts.update(at=time.time(), by=out)
    return out[copy]


def _shares(c, th):
    out = dict(tokens=c['tokens'] / max(1, th['tokens']))
    if th.get('written'): out['written'] = c['written'] / th['written']
    if th.get('requests'): out['requests'] = c['requests'] / th['requests']
    return out


def share(c, th):
    """How far along its band a copy is (1.0: at the hard threshold), by whichever count is furthest along its own
    threshold: tokens processed, tokens written, or requests."""
    return max(_shares(c, th).values())


def lead(c, th):
    """The count furthest along its threshold: 'tokens', 'written' or 'requests'."""
    s = _shares(c, th)
    return max(s, key=s.get)


def _work(c, th):
    """A copy's work since load against its band, in words."""
    return (f"{c['tokens']:,} tokens processed ({c['written']:,} written, {c['requests']} requests) since load; threshold {th['tokens']:,} processed"
            + (f" or {th['written']:,} written" if th.get('written') else ''))


def drift(row, f):
    """Why a loaded copy does not match its family's settings (or the options of a load: key, context, parallel), in
    words, or None. Only what the settings name is compared."""
    want_k, want_c, want_p = f.get('key'), int(f.get('context') or 0), int(f.get('parallel') or 0)
    bad = []
    if want_k and row.get('key') and not same_key(row['key'], want_k): bad.append(f"model key {row['key']} instead of {want_k}")
    if want_c and row.get('context') and int(row['context']) != want_c: bad.append(f"context {row['context']:,} instead of {want_c:,}")
    if want_p and row.get('parallel') and int(row['parallel']) != want_p: bad.append(f"{row['parallel']} slots instead of {want_p}")
    return ' and '.join(bad) or None


def same_key(have, want):
    """Whether LM Studio's listed model key is the one asked for: exactly, or as lms resolves a name without its publisher."""
    return have == want or have.endswith('/' + want)


def new_key(row, f):
    """The model key a reload of this copy would change it to (its family's, when the settings name another than the one it
    is listed with), or None."""
    k = f.get('key') if isinstance(f, dict) else None
    return k if k and row.get('key') and not same_key(row['key'], k) else None


def key_wait(row, f, rows):
    """Why the model key change of this copy must wait, in words, or None when it may start now: never while a run or a
    request uses its family (llmshare.swap_blockers, as `localmodels swapcheck` says), and never for a key that is not a
    downloaded model or does not fit where the copy is (models.replace_room: an unload is made only for a load that can
    follow)."""
    k, base = f['key'], llmshare.family(row['id'])
    if llmshare.swap_blockers([row['id']], note=False):
        return f'model key change to {k} waits until nothing uses {base} (localmodels swapcheck names what does)'
    why = change_room(row, f, rows)
    return f'model key change to {k} {why}' if why else None


def defer_key_change(base, key, why='', seconds=RETRY):
    """Pause model-key changes to `key` for `base` after a failed load, without blocking recycles under the current key."""
    if not key: return
    with crashes._state() as st:
        _r(st)['key_retry'][base] = dict(key=key, until=time.time() + seconds, why=str(why)[:200])


def key_deferred(base, key, now=None):
    """Words when a recent load of `key` for `base` failed and its retry pause has not elapsed, else None."""
    if not key: return None
    now = now or time.time()
    e = ((crashes._read(fresh=True).get('recycle') or {}).get('key_retry') or {}).get(base)
    if not isinstance(e, dict) or e.get('until', 0) <= now or e.get('key') != key: return None
    left = max(1, round((e['until'] - now) / 60))
    why = f" ({e['why']})" if e.get('why') else ''
    return f"deferred: last load failed{why}; retry in {left} min"


def change_room(row, f, rows):
    """Why this copy cannot be reloaded under its family's model key now (make before break), in words, or None: the key
    must not be in its post-failure retry pause or refused by the guardrail, must be a downloaded model that fits where the
    copy is (models.replace_room), and a lone copy changes model only while LM Studio's loading guardrail is Off (a load of
    the family proves nothing about another model)."""
    from . import models
    base = llmshare.family(row['id'])
    paused = key_deferred(base, f['key'])
    if paused: return paused
    loads = (crashes._read(fresh=True).get('loads') or {}).get(base) or {}
    if loads.get('refused') or (loads.get('refused_keys') or {}).get(f['key']):
        blocked = crashes.load_blocked(base, models.conditions(), key=f['key'])
        if blocked: return f'deferred: {blocked}'
    loaded_here = any(r['id'] == row['id'] for r in rows)
    if loaded_here and sum(llmshare.family(r['id']) == base and r['id'] != row['id'] and r.get('state') != 'LOADING' for r in rows) < 1 and not guardrail_off():
        return ("deferred: a lone instance changes model only while LM Studio's model-loading guardrail is Off; "
                f"or switch it with `localmodels use {base}`")
    why = models.replace_room(f, row, f['key'], float(llmshare.settings().get('headroom_gb', 8)), rows)
    return f'deferred: {why}' if why else None


def _r(st):
    r = st.setdefault('recycle', {})
    for k, v in (('job', None), ('last', {}), ('fresh', {}), ('retry_after', 0), ('held', {}), ('retry', {}), ('key_retry', {})):
        r.setdefault(k, v)
    return r


def _retry(r, now=None):
    """The copies whose last recycle was given up, each with the time it may be tried again: {copy: t}. One copy's failed
    drain no longer holds back its sibling's recycle (a copy that never drained kept the other past 3,000,000 tokens)."""
    now = now or time.time()
    return {c: t for c, t in (r.get('retry') or {}).items() if t > now}


def job():
    """The recycle in progress, or None: {copy, family, state: draining|reloading, since, why, counts, share, stall}.
    stall: the copy stalled (watchdog.py), so it is reloaded without waiting for a drain."""
    return ((crashes._read().get('recycle') or {}).get('job')) or None


def draining(fresh=False):
    """The replica excluded from routing. A grant must see drains published by another worker since selection."""
    j = (crashes._read(fresh=True).get('recycle') or {}).get('job') if fresh else job()
    return {j['copy']} if j else set()


def plan(rows, busy=None, flying=None):
    """One look (the keeper's): mark the copy that is due for a recycle, if any. rows: what LM Studio holds now; busy: the
    slots held per copy (llmshare.busy_slots); flying: the context in flight per copy, in tokens (admission.in_flight, from
    the gateway's in-flight markers), which counts toward the processed threshold, so a copy that its requests in flight
    would carry past it drains now, not once they have. A copy the watchdog marked stalled comes first, whatever its count:
    a stall job, which reloads it without a drain (its requests were cut and sent again), its older sibling first when
    LM Studio would resolve its name to that sibling. -> words or None."""
    from . import admission
    busy = busy or {}
    st = crashes._read(fresh=True)
    r = st.get('recycle') or {}
    stalled = st.get('stalled') or {}
    j = r.get('job')
    if j:
        if j['copy'] in stalled and not j.get('stall'):                  # the copy draining stalled: its drain would never empty
            with crashes._state() as st2:
                rr = _r(st2)
                if not rr['job'] or rr['job']['copy'] != j['copy']: return None
                rr['job'].update(stall=True, stall_at=time.time(), why=f"{(stalled[j['copy']] or {}).get('why') or 'stalled'} (it was draining: {j['why']})")
            return f"{j['copy']}: stalled while draining; reloaded without waiting for the drain"
        return None
    now, retry = time.time(), _retry(r)
    seen, down, have = st.get('seen') or {}, st.get('down') or {}, {x['id']: x for x in rows}
    held = {}                                                  # family -> why it is held back; kept in keeper.json, so whichever gateway answers shows it
    w = _stall_job(rows, stalled, seen, down, have, retry, now, held)
    if w:
        _keep_held(r, held); return w
    flying = admission.in_flight() if flying is None else flying
    best = None
    for base, f in (llmshare.settings().get('families') or {}).items():
        th = thresholds(f)
        if not th or base in down: continue
        ids = llmshare.copy_ids(base, f.get('copies', 1))
        if any(i not in have for i in ids): continue                     # a copy is missing: the keeper's other job comes first
        after = time.time() - (r.get('last') or {}).get(base, 0)
        if after < GAP_HARD: continue
        fresh = time.time() - (r.get('fresh') or {}).get(base, 0) < FRESH_FOR
        for i in ids:
            if i in stalled or i in retry: continue                      # its stall job above; its last recycle given up: later
            c = counts(i, _since(seen, i))
            s, ahead = share(c, th), int(flying.get(i) or 0)
            sp = share(dict(c, tokens=c['tokens'] + ahead), th) if ahead else s
            idle = not busy.get(llmshare._safe(i)) and have[i].get('state') == 'IDLE'
            wrong, other, k = drift(have[i], f), drift(have[i], dict(f, key=None)), new_key(have[i], f)
            wait = key_wait(have[i], f, rows) if k and s < 1 and sp < 1 else None
            if wait: held[base] = wait
            if s >= 1: why, rank = f"recycle threshold reached: {_work(c, th)}", 3 + s
            elif sp >= 1: why, rank = f"recycle threshold reached with the requests in flight: {_work(c, th)}, and ~{ahead:,} tokens in flight", 3 + sp
            elif k and not wait: why, rank = f"model key changes to {k} in the family settings ({wrong})", 2.75   # nothing uses the family: no GAP to stagger
            elif after < GAP: continue                                    # two minutes after the family's last recycle: only a copy past its threshold
            elif other and idle: why, rank = f'load parameters differ from the family settings ({other})', 2.5   # a key change only as above
            elif fresh and s >= th['before_batch']: why, rank = f"batch starting at {int(s * 100)}% of its recycle threshold, past {int(th['before_batch'] * 100)}%: {_work(c, th)}", 2 + s
            elif idle and s >= th['soft'] / max(1, th['tokens']): why, rank = f"idle at {int(s * 100)}% of its recycle threshold, past the soft threshold ({int(100 * th['soft'] / max(1, th['tokens']))}%): {_work(c, th)}", 1 + s
            else: continue
            if len(ids) < 2 and not crashes.reload_proven(base) and not guardrail_off():   # make before break: no unload the hub might not undo
                held[base] = (f'recycle deferred ({why}): single instance on this host and reload not yet proven (no successful load by '
                               "the instance manager here, guardrail not Off); set LM Studio's model-loading guardrail to Off, or load it once "
                               'through the instance manager (crash recovery, or `localmodels use` after an unload)')
                continue
            if best is None or rank > best[0]: best = (rank, i, base, c, round(s, 2), why, bool(k) and not wait and s < 1 and sp < 1)
    _keep_held(r, held)
    if not best: return None
    _, copy, base, c, s, why, change = best                  # change: the job is the key change itself (given up under a run, never reloaded as it is)
    older = oldest_first(rows, copy)
    if older:                                                # LM Studio would unload `older` by this name: it goes first
        f = (llmshare.settings().get('families') or {}).get(base)
        th = thresholds(f) or DEFAULT
        why = f'{older} first, so that {copy} becomes the oldest instance of its model key (LM Studio unloads the oldest by that name); {copy} is due: {why}'
        copy, change = older, change and bool(new_key(have[older], f))
        c = counts(copy, _since(seen, copy)); s = round(share(c, th), 2)
    with crashes._state() as st2:
        rr = _r(st2)
        if rr['job']: return None
        rr['job'] = dict(copy=copy, family=base, state='draining', since=time.time(), why=why, counts=c, share=s, **({'change': True} if change else {}))
    return f'{copy}: draining for recycle ({why})'


def _keep_held(r, held):
    """Write what is held back to keeper.json when it changed (held_back() reads it in every gateway)."""
    if held != (r.get('held') or {}):
        with crashes._state() as st: _r(st)['held'] = held


def _stall_job(rows, stalled, seen, down, have, retry, now, held):
    """The job for the copy that stalled first, if one may start now: -> words or None (plan's first look)."""
    from . import watchdog
    for copy, s in sorted(stalled.items(), key=lambda kv: (kv[1] or {}).get('at') or 0):
        base = llmshare.family(copy)
        if copy not in have or copy in retry: continue                   # gone (the crash path has it), or its last reload failed: later
        d = down.get(base)
        if d and d.get('state') in ('loading again', 'waiting for room'): continue   # a crash reload in the family first
        n = len(watchdog.recent(base, now))
        if n > watchdog.CAP:
            held[base] = (f'{copy} stalled {n} times within {watchdog.WINDOW // 60} min: left out of routing, not reloaded again '
                           'until its hourly reload budget is available')
            continue
        why, target, stall = (s or {}).get('why') or 'stalled', copy, True
        older = oldest_first(rows, copy)
        if older:                                                        # an unload by its name would take `older`: that one goes first
            target, stall = older, older in stalled
            why = f'{older} first, so that {copy} becomes the oldest instance of its model key (LM Studio unloads the oldest by that name); {copy} {why}'
            if older in retry: continue
        c = counts(target, _since(seen, target))
        th = thresholds((llmshare.settings().get('families') or {}).get(base)) or DEFAULT
        with crashes._state() as st2:
            rr = _r(st2)
            if rr['job']: return None
            rr['job'] = dict(copy=target, family=base, state='draining', since=now, why=why, counts=c, share=round(share(c, th), 2), stall=stall, **({'stall_at': now} if stall else {}))
        return f"{target}: {'reloading, stalled' if stall else 'draining for recycle'} ({why})"
    return None


def oldest_first(rows, copy):
    """When this copy's identifier is also its model key (a family's first copy), LM Studio's server resolves an unload by
    that name to the oldest-loaded instance of the key, whichever its identifier (measured: its REST API and `lms unload`
    alike, with its listing oldest first). -> the older sibling an unload would take instead, or None when this copy is
    the oldest (or its name is unambiguous)."""
    row = next((x for x in rows if x['id'] == copy), None)
    if not row or row.get('key') != copy: return None
    same = [x['id'] for x in rows if x.get('key') == copy]
    return same[0] if same and same[0] != copy else None


def ready(rows, busy):
    """Whether the draining copy has nothing in flight: no slot held on it, and LM Studio calls it idle. A stall job does
    not wait for LM Studio's word (a stalled engine never reads as idle): the slots of its cut requests let go, or
    STALL_GRACE seconds. -> (job, True/False)."""
    j = job()
    if not j: return None, False
    row = next((x for x in rows if x['id'] == j['copy']), None)
    held = busy.get(llmshare._safe(j['copy']), 0)
    if j.get('stall'): return j, held == 0 or time.time() - (j.get('stall_at') or j.get('since') or 0) >= STALL_GRACE
    return j, held == 0 and (row is None or (row['state'] == 'IDLE' and not llmshare.model_busy(row)))


def given_up(copy, why, states=('draining', 'reloading'), retry=True):
    """The recycle of this copy ends without a reload (recorded as 'recycle given up', with why); that copy is tried again
    after RETRY seconds (retry False: as soon as plan picks it again), and meanwhile it serves as before (a stalled one stays
    out of routing). -> whether a job ended."""
    with crashes._state() as st:
        r = _r(st)
        j = r['job']
        if not j or j['copy'] != copy or j['state'] not in states: return False
        crashes._record(dict(event='recycle given up', family=j['family'], model=copy, why=str(why)[:300]))
        r['job'] = None
        if retry: r['retry_after'], r['retry'] = time.time() + RETRY, dict(_retry(r), **{copy: time.time() + RETRY})
    return True


def give_up_if_stuck():
    """A drain that has not emptied in DRAIN_MAX seconds is let go; the copy is tried again after RETRY seconds. -> words or None."""
    j = job()
    if not j or j['state'] != 'draining' or j.get('stall') or time.time() - j['since'] < DRAIN_MAX: return None
    given_up(j['copy'], f'still active after {DRAIN_MAX // 60} min of draining', states=('draining',))
    return f"{j['copy']}: still active after {DRAIN_MAX // 60} min of draining; recycle deferred {RETRY // 60} min"


def reloading(copy, key=None, prev_key=None):
    """The keeper is about to unload and load this copy (under `key`, from `prev_key`, kept so that a reload cut after its
    unload reloads safely): the door keeps leaving it out."""
    with crashes._state() as st:
        r = _r(st)
        if r['job'] and r['job']['copy'] == copy:
            extra = {k: v for k, v in (('key', key), ('prev_key', prev_key)) if v}
            r['job'].update(state='reloading', at=time.time(), **extra)


def done(copy, ok, seconds, words='', key_failed=None, loaded_key=None, failed_key=None):
    """The recycle's outcome: back (the count starts again) or not (the crash machinery takes over and loads it again)."""
    with crashes._state() as st:
        r, j = _r(st), None
        if r['job'] and r['job']['copy'] == copy: j = r['job']
        base = (j or {}).get('family') or llmshare.family(copy)
        c = (j or {}).get('counts') or {}
        if ok and (j or {}).get('stall'):                                # a stalled copy back: the end of that incident, not a recycle
            crashes._record(dict(event='loaded again', family=base, models=[copy], seconds=round(seconds, 1), by='the hub', after='stall'))
        elif ok:
            crashes._record(dict(event='recycled', family=base, model=copy, requests=c.get('requests'), written=c.get('written'), prompt=c.get('prompt'),
                                 tokens=c.get('tokens'), hours=round((time.time() - c['since']) / 3600, 2) if c.get('since') else None,
                                 seconds=round(seconds, 1), why=(j or {}).get('why')))
        if ok:
            st.setdefault('seen', {}).setdefault(copy, {}).update(loaded=True, since=time.time(), at=time.time())
            (st.get('stalled') or {}).pop(copy, None)
            (r.get('retry') or {}).pop(copy, None)
            kr = r.get('key_retry') or {}
            actual = loaded_key or (j or {}).get('key')
            if base in kr and actual and kr[base].get('key') == actual: kr.pop(base, None)
            r['last'][base] = time.time()
            r['fresh'].pop(base, None)
        else:
            crashes._record(dict(event='could not load', family=base, models=[copy], words=str(words)[-200:], why='after a recycle'))
            prev = (j or {}).get('prev_key') or ((st.get('seen') or {}).get(copy) or {}).get('key')
            cur = (st.get('down') or {}).get(base)
            models_down = list(cur.get('models') or []) if isinstance(cur, dict) else []
            if copy not in models_down: models_down.append(copy)
            pks = dict(cur.get('prev_keys') or {}) if isinstance(cur, dict) else {}
            if prev: pks[copy] = prev
            d = dict(crashed=time.time(), models=models_down, state='loading again', keeper=True, why='its recycle did not load it back')
            if pks: d['prev_keys'] = pks
            st.setdefault('down', {})[base] = d
            changed = bool(j and (j.get('change') or (prev and j.get('key') and not same_key(prev, j['key']))))
            if changed if key_failed is None else key_failed:
                target = failed_key or (j or {}).get('key') or ((llmshare.settings().get('families') or {}).get(base) or {}).get('key')
                if target: r['key_retry'][base] = dict(key=target, until=time.time() + RETRY, why=str(words)[:200])
        r['job'] = None
    _counts['by'].pop(copy, None)


def fresh_start(model):
    """A batch is beginning on this model: copies past before_batch of their band are recycled first. -> the family, or None."""
    base = llmshare.family(model)
    f = (llmshare.settings().get('families') or {}).get(base)
    if f is None or not thresholds(f): return None
    with crashes._state() as st:
        _r(st)['fresh'][base] = time.time()
    return base


def view(rows):
    """For the dash and the status: each loaded copy's work since load against its band, and the recycle in progress.
    -> {copies: {id: {requests, written, prompt, tokens, since, share, band, drift}}, job, last: {family: t}}"""
    st = crashes._read(fresh=True)
    seen, out = st.get('seen') or {}, {}
    fams = llmshare.settings().get('families') or {}
    for x in rows:
        base = llmshare.family(x['id'])
        f = fams.get(base)
        th = thresholds(f) if f else None
        c = counts(x['id'], _since(seen, x['id']))
        out[x['id']] = dict(c, share=round(share(c, th), 2) if th else None, by=lead(c, th) if th else None, drift=drift(x, f) if f else None,
                            band=dict(tokens=th['tokens'], written=th.get('written') or 0, soft=th['soft'], requests=th.get('requests') or 0) if th else None)
    r = st.get('recycle') or {}
    return dict(copies=out, job=r.get('job'), last=r.get('last') or {})


def recent(days=7):
    """The recycles of the last days, newest first: [{at, model, family, requests, written, tokens, hours, seconds, why}]."""
    return [x for x in reversed(crashes.records(days)) if x.get('event') in ('recycled', 'recycle given up')]


def words(j):
    """A recycle in progress, in a line."""
    if not j: return ''
    if j.get('stall'): return f"{j['copy']}: reloading after a stall ({'unload and reload in progress' if j['state'] == 'reloading' else 'its cut requests letting go of their slots'}; {j['why']})"
    state = 'draining: no new requests routed to it until in-flight requests complete' if j['state'] == 'draining' else 'unload and reload in progress'
    return f"{j['copy']}: recycling ({state}; {j['why']})"
