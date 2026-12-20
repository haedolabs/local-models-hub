"""demand - switch requests: a program with work queued for a model asks the hub to load it (POST /hub/switch-requests,
or llmshare.switch_request), and the instance manager switches to it once nothing uses what the switch would unload.

A request names its project, the model (an id GET /hub/models lists), how many work items wait for it (queued) and why
(a short label the screens show); optionally the context and slots to load it with, which a family does not take (its
settings hold them, as they are at each pass). Its program renews it while the work lasts (llmshare.RENEW); one not
renewed within TTL seconds, or whose process is gone, is dropped, and queued 0 withdraws it, also while it is still being
checked. On each pass of the instance manager (gateway.keeper, after models.keep), step():
- a request whose model is loaded with its options is ready, and keeps that model loaded: no other request unloads it;
- of the others, the one with the most queued work, then the oldest, goes first (one whose model just failed to load
  waits behind the rest): the hub switches to its model the way the dashboard's switch does (models.switch_to, recorded
  in using.json with by=BY), once no run uses what the switch would unload (llmshare.swap_blockers). Never while the
  local models are switched off or in maintenance, while another switch runs or one was recorded since the pass looked,
  while the requests changed since the pass looked, or while a model that is not a family stays loaded after a person's
  switch to it (maint.hand): that holds until a person switches again. While a switch runs, a request that comes or
  changes is told to wait;
- REVERT_AFTER seconds after the last request ends, what was loaded before the first switch loads again, unless a person
  switched since: the first model the way the dashboard's switch does, then the others beside it until the local models
  are switched off, maintenance begins, a model switch is made or a request comes; a family with its settings as they
  are then, any other model under its identifier (less a copy number such as :2), key and options. One that fails to
  load is tried again after FAILED_WAIT seconds; after BACK_TRIES failed tries in a row what is left is given up (waiting
  for a run is not a try, and a later switch for a request starts the count afresh).
A switch that fails loads back what was there at once, before its outcome is recorded (so a switch made after it is
never undone): nothing that failed to load within FAILED_WAIT seconds, and nothing while LM Studio's listing cannot be
read (the load-back takes it up later). A model that failed to load is tried again only after FAILED_WAIT seconds.
The record, switch-requests.json in the shared state, holds metadata only: projects, model ids, counts and words. A
project named in the words is marked (llmshare.mark), and each reader names it as its screens do (names.py)."""
import contextlib, hashlib, json, os, re, time

from . import crashes, llmshare, maint, names

FILE = None                                               # switch-requests.json in the shared state (_state_paths)
TTL = 120                                                 # seconds: a request its program has not renewed for this long is dropped
REVERT_AFTER = 120                                        # seconds after the last request ends before what was there loads again
FAILED_WAIT = 600                                         # seconds before a model whose switch or load-back failed is tried again
BACK_TRIES = 6                                            # failed tries in a row (FAILED_WAIT apart) after which loading back is given up
BY = 'switch requests'                                    # the using.json record's `by` for a switch made here (maint.use_started)
RID = re.compile(r'[A-Za-z0-9._-]{1,64}')
STATES = ('waiting', 'switching', 'ready')


@llmshare.on_state
def _state_paths(root):
    global FILE
    FILE = os.path.join(root, 'switch-requests.json')


def _num(x): return isinstance(x, (int, float)) and not isinstance(x, bool)


def _clock(t): return time.strftime('%H:%M', time.localtime(t))


def _key(project, who):
    """A request's id: its project, as a file-safe prefix and a digest (names that differ only in characters the prefix
    leaves out stay apart), then its own id, else its program's pid."""
    return f"{llmshare._safe(project)[:40]}-{hashlib.sha256(project.encode()).hexdigest()[:8]}/{who}"


def _good(r):
    return (isinstance(r, dict) and all(isinstance(r.get(k), str) for k in ('project', 'model', 'model_key', 'why', 'words'))
            and all(r[k] for k in ('project', 'model', 'model_key')) and all(type(r.get(k)) is int and r[k] >= 1 for k in ('queued', 'context', 'parallel'))
            and type(r.get('pid')) is int and 0 <= r['pid'] < 2**31 and r.get('state') in STATES
            and _num(r.get('at')) and _num(r.get('beat')))


def _switched(sw):
    """The requests' switches, or None when malformed: {model, before, loads: {entry of before: [key, context, parallel]},
    at, wanted, phase ('switched', then 'back' once loading back began), unload (the requests' model is still to unload:
    from when loading back began until LM Studio's listing no longer shows it), left (what is not back yet), words, fails
    (tries of loading back that failed in a row since it last loaded one), unsure (the last try's outcome is not known yet:
    counted as failed until a listing tells), said (entries its loads said loaded, for that listing to confirm), erred (one
    of its loads failed)}."""
    if not (isinstance(sw, dict) and isinstance(sw.get('model'), str) and isinstance(sw.get('before'), list)
            and all(isinstance(b, str) for b in sw['before']) and isinstance(sw.get('loads'), dict)
            and _num(sw.get('at')) and _num(sw.get('wanted'))): return None
    loads = {b: o for b, o in sw['loads'].items() if isinstance(o, list) and len(o) == 3 and isinstance(o[0], str)
             and all(type(x) is int and x > 0 for x in o[1:])}
    if any(b not in loads for b in sw['before']): return None
    left = sw.get('left') if isinstance(sw.get('left'), list) else sw['before']
    return dict(sw, loads=loads, phase='back' if sw.get('phase') == 'back' else 'switched',
                left=[b for b in left if isinstance(b, str) and b in loads], words=sw['words'] if isinstance(sw.get('words'), str) else '',
                fails=sw['fails'] if type(sw.get('fails')) is int and sw['fails'] > 0 else 0, unload=sw.get('unload') is True,
                unsure=sw.get('unsure') is True, erred=sw.get('erred') is True,
                said=[b for b in sw['said'] if isinstance(b, str) and b in loads] if isinstance(sw.get('said'), list) else [])


def _switching(s):
    """The mark of a switch under way (_marked): {model, drop: [families it unloads], pid, at}, or None."""
    return s if (isinstance(s, dict) and isinstance(s.get('model'), str) and isinstance(s.get('drop'), list)
                 and all(isinstance(d, str) for d in s['drop']) and type(s.get('pid')) is int and _num(s.get('at'))) else None


def _read():
    """The record, with anything malformed in it left out: {v, seq (the last request's number), requests: {id: request},
    switched, failed: {model: {at, words, opts: [key, context, parallel] it failed to load with}}, withdrawn: {id: at},
    switching}."""
    try:
        with open(FILE) as f: rec = json.load(f)
    except (OSError, ValueError): rec = None
    rec = rec if isinstance(rec, dict) else {}
    reqs, failed, gone = (rec.get(k) if isinstance(rec.get(k), dict) else {} for k in ('requests', 'failed', 'withdrawn'))
    seq = rec.get('seq') if type(rec.get('seq')) is int and rec['seq'] > 0 else 0
    return dict(v=1, seq=seq, requests={k: r for k, r in reqs.items() if _good(r)}, switched=_switched(rec.get('switched')),
                failed={m: f for m, f in failed.items() if isinstance(f, dict) and _num(f.get('at'))},
                withdrawn={k: t for k, t in gone.items() if _num(t)}, switching=_switching(rec.get('switching')))


def _pruned(rec, now):
    """The record less what has ended: requests not renewed within TTL or whose program is gone, failures past FAILED_WAIT,
    withdrawals past TTL (a request still being checked by then has a beat past TTL, so it is dropped on arrival), and a
    switch's mark whose process is gone (while it runs, the mark lasts however long the switch takes)."""
    s = rec['switching']
    return dict(rec, requests={k: r for k, r in rec['requests'].items() if now - r['beat'] < TTL and (r['pid'] <= 0 or llmshare._alive(r['pid']))},
                failed={m: f for m, f in rec['failed'].items() if now - f['at'] < FAILED_WAIT},
                withdrawn={k: t for k, t in rec['withdrawn'].items() if now - t < TTL},
                switching=s if s and llmshare._alive(s['pid']) else None)


@contextlib.contextmanager
def _record(now):
    """The record under its lock, pruned, for the block to change: written back when it differs."""
    with llmshare.flocked(FILE + '.lock'):
        raw = _read()
        rec = json.loads(json.dumps(_pruned(raw, now)))
        yield rec
        if rec != raw:
            os.makedirs(os.path.dirname(FILE), exist_ok=True)
            llmshare._write(FILE, rec)


def _load_opts(model, own, fams):
    """What `model` loads with now: a family's settings as they are (they may have changed since it was asked for or
    recorded), else its own (key, context, parallel)."""
    base = llmshare.family(model)
    f = fams.get(base)
    if isinstance(f, dict) and f.get('kind') != 'embedding':
        return f.get('key') or base, int(f.get('context') or 32768), int(f.get('parallel') or 4)
    return tuple(own)


def _opts(r, fams): return _load_opts(r['model'], (r['model_key'], r['context'], r['parallel']), fams)


def _ident(r):
    """A request as the call that added or replaced it made it: its model, options, start and number (seq: each such call
    gives it a new one, so a change and a change back still differ). A renewal with the work left keeps it."""
    return [r['model'], r.get('asked'), r['at'], r.get('seq', 0)]


def _print(r):
    """A request as the pass decides on it: _ident and the work queued (the request with the most goes first)."""
    return _ident(r) + [r['queued']]


def _prints(rec):
    """What a pass decides on, to tell whether it still holds (_marked): each request (_print), and when the last request
    came or went (the switch record's wanted)."""
    return dict(requests={k: _print(r) for k, r in rec['requests'].items()}, wanted=(rec['switched'] or {}).get('wanted'))


def _target_id(model, fams):
    """Identifier to restore for `model`: its family base id when configured as a chat family, else its own id."""
    base = llmshare.family(model)
    f = fams.get(base)
    return base if isinstance(f, dict) and f.get('kind') != 'embedding' else model


def _as_asked(model, key, context, parallel, chat, fams=None):
    """Whether `model` is loaded with these options (models.load's check, recycle.drift): for a configured chat family, any
    non-loading copy is enough (the instance manager adds the rest), unless another copy is listed under another model key
    (the family is changing model); any unconfigured model matches only its exact instance id; a copy LM Studio still lists
    as loading is not."""
    from . import recycle
    want = dict(key=key, context=context, parallel=parallel)
    base = llmshare.family(model)
    if fams is None: fams = llmshare.settings().get('families') or {}
    f = fams.get(base)
    if not (isinstance(f, dict) and f.get('kind') != 'embedding'):
        return any(x['id'] == model and x.get('state') != 'LOADING' and not recycle.drift(x, want) for x in chat)
    mine = [x for x in chat if llmshare.family(x['id']) == base]
    return (any(x.get('state') != 'LOADING' and not recycle.drift(x, want) for x in mine)
            and not any(recycle.drift(x, dict(key=key)) for x in mine))


def _left(before, loads, fams, rows):
    """How the models differ from before the requests' switches: (the entries of `before` not loaded with their options,
    the models loaded that are not in it)."""
    chat = llmshare.chat_rows(rows, fams)
    missing = [b for b in before if not _as_asked(b, *_load_opts(b, loads[b], fams), chat, fams)]
    cfg_fams = {llmshare.family(b) for b in before
                if isinstance(fams.get(llmshare.family(b)), dict) and fams[llmshare.family(b)].get('kind') != 'embedding'}
    keep_ids = set(before)
    extra = sorted({llmshare.family(x['id']) for x in chat
                    if llmshare.family(x['id']) not in cfg_fams and x['id'] not in keep_ids})
    return missing, extra


def _extra(s, extra):
    """Of the models loaded beside the entries (extra), those the load-back is to unload: any while the requests are switched
    to theirs, then the requests' model until LM Studio's listing no longer shows it (unload); one loaded since is not theirs."""
    return extra if s['phase'] == 'switched' else [e for e in extra if s['unload'] and e == llmshare.family(s['model'])]


def _back_now(s, rows):
    """The entries of the requests' switch (s) that LM Studio's listing (rows, read whole) shows back as they were, so that a
    failed try of theirs no longer holds; the first only once none of the requests' models it unloads is left beside it."""
    if not s: return []
    fams = llmshare.settings().get('families') or {}
    missing, extra = _left(s['before'], s['loads'], fams, rows)
    back = [b for b in s['before'] if b not in missing]
    return back[1:] if back[:1] == s['before'][:1] and _extra(s, extra) else back


def _clear(rec, s, back):
    """Drop the failures of the entries LM Studio's listing shows back, each only when it failed with the options it is back
    with: a request for that model with others keeps its own."""
    fams = llmshare.settings().get('families') or {}
    for b in back:
        f = rec['failed'].get(b)
        if f and f.get('opts') in (None, list(_load_opts(b, s['loads'][b], fams))): rec['failed'].pop(b)


def _settle(s, rows):
    """The switch's record (s) once LM Studio's listing (rows, read whole) tells what the last try did: the requests' model
    no longer to unload once it is not listed, and an outcome not known yet settled. -> (the record, {entry: why it failed}
    for each entry the try's loads said loaded that the listing does not show)."""
    if not s: return s, {}
    fams = llmshare.settings().get('families') or {}
    s = dict(s)
    missing, extra = _left(s['before'], s['loads'], fams, rows)
    if s['unload'] and llmshare.family(s['model']) not in extra: s['unload'] = False
    if not s['unsure']: return s, {}
    known = _outcome(s['left'], s['before'], s['loads'], fams, rows, True)
    if known is None or _loading(s['said'], llmshare.chat_rows(rows, fams)): return s, {}   # a load under way: a later listing tells
    gone = {b: "loaded, then gone from LM Studio's listing" for b in s['said'] if b in missing}
    s.update(fails=(1 if s['erred'] or gone else 0) if known else s['fails'], unsure=False, said=[], erred=False)
    return s, gone


def _disturbs(first, loads, fams, rows):
    """The families listed as loading that switching to `first` (its every copy, the dashboard's way) would unload or load
    over, `first` included."""
    from . import models
    key, context, parallel = _load_opts(first, loads[first], fams)
    target = _target_id(first, fams)
    drop = set(models.plan(target, context, parallel, rows, key)[1])
    return sorted({llmshare.family(x['id']) for x in llmshare.chat_rows(rows, fams)
                   if x.get('state') == 'LOADING' and (x['id'] in drop or llmshare.family(x['id']) == llmshare.family(first))})


def _loading(entries, chat):
    """The entries whose family has a copy LM Studio lists as loading."""
    busy = {llmshare.family(x['id']) for x in chat if x.get('state') == 'LOADING'}
    return [b for b in entries if llmshare.family(b) in busy]


def _outcome(left, before, loads, fams, rows, ok):
    """What a load-back try did, as LM Studio's listing (rows; ok: read whole) shows it: True when an entry not back before
    the try (left) is loaded now, None when the listing could not be read or lists one of them as loading (the try counts
    as failed until a listing tells), else False."""
    if not ok: return None
    if any(b not in _left(before, loads, fams, rows)[0] for b in left): return True
    return None if _loading(left, llmshare.chat_rows(rows, fams)) else False


def _bump(rec, now):
    """A request came, was renewed or went: what was there loads back REVERT_AFTER seconds after this, at the earliest."""
    if rec['switched']: rec['switched']['wanted'] = max(rec['switched']['wanted'], now)


def _answer(rid, r, fams):
    _, context, parallel = _opts(r, fams)
    return dict(ok=True, id=rid, state=r['state'], words=llmshare.shown(r['words'], names.project), model=r['model'], context=context,
                parallel=parallel, queued=r['queued'])


def _version(rec, key):
    """What changes when a call for this request adds, renews, replaces or withdraws it."""
    r = rec['requests'].get(key)
    return [r and _print(r) + [r['beat']], rec['withdrawn'].get(key)]


def put(project, model, queued, why='', context=None, parallel=None, rid=None, pid=0, now=None):
    """Add, renew or withdraw a switch request. A request is known by its project and `rid`, else by its program's pid;
    a renewal with the same model and options keeps its place and is not checked again; queued 0 withdraws it. A request
    still being checked when another call for it came (its withdrawal, another model) changes nothing, and that call is
    told so (waiting), never that another call's model is ready. While a switch runs, a request that comes or changes is
    told to wait.
    -> (HTTP code, body): 200 {ok, id, state, words, ...}; 400, 404, 409 or 503 {ok: False, error} as models.switch_options."""
    from . import models
    no = lambda code, words: (code, dict(ok=False, error=words))
    now = now or time.time()
    project = llmshare.clean(project, 80) if isinstance(project, str) else ''
    if not project: return no(400, 'a switch request names its project (X-Project)')
    if not isinstance(model, str) or not model.strip(): return no(400, 'model must be a model id, as GET /hub/models lists them')
    if type(queued) is not int or queued < 0: return no(400, 'queued must be a whole number of work items (0 withdraws the request)')
    for name, v in (('context', context), ('parallel', parallel)):
        if v is not None and (type(v) is not int or v < 1): return no(400, f'{name} must be a positive integer')
    if rid is not None and not (isinstance(rid, str) and RID.fullmatch(rid)): return no(400, 'id must be 1 to 64 letters, digits, dots, dashes or underscores')
    if not isinstance(why, str): return no(400, 'why must be text')
    pid = llmshare._int(pid)
    pid = pid if 0 <= pid < 2**31 else 0
    key, why, asked = _key(project, rid or pid), llmshare.clean(why, 120), [context, parallel]
    fams = llmshare.settings().get('families') or {}
    if not queued:
        with _record(now) as rec:
            rec['requests'].pop(key, None)
            rec['withdrawn'][key] = now
            _bump(rec, now)
        return 200, dict(ok=True, id=key, state='withdrawn', words='')
    with _record(now) as rec:
        r = rec['requests'].get(key)
        if r and r['model'] == model and r.get('asked') == asked:
            r.update(queued=queued, why=why, beat=now, pid=pid)
            _bump(rec, now)
            return 200, _answer(key, r, fams)
        was = _version(rec, key)
    code, opts = models.switch_options(model, context, parallel)
    if code != 200: return code, opts
    r = dict(project=project, model=model, model_key=opts['key'], queued=queued, why=why, asked=asked, context=opts['context'],
             parallel=opts['parallel'], pid=pid, at=now, beat=now)
    with _record(now) as rec:
        old = rec['requests'].get(key)
        if _version(rec, key) != was:                    # another call for this request came while it was checked
            if not old: return 200, dict(ok=True, id=key, state='withdrawn', words='')
            if old['model'] == model and old.get('asked') == asked: return 200, _answer(key, old, fams)
            return 200, _answer(key, dict(r, state='waiting', words='another call for this request came while it was checked'), fams)
        s = rec['switching']
        if s: r.update(state='waiting', words=f"a switch to {s['model']} is under way")   # it may fail and load back what was there
        elif _as_asked(model, *_opts(r, fams), llmshare.chat_rows(llmshare.loaded(), fams), fams): r.update(state='ready', words=f'{model} is loaded')
        else: r.update(state='waiting', words='waiting for the instance manager')
        if old and old['model'] == model: r['at'] = old['at']
        rec['seq'] += 1; r['seq'] = rec['seq']
        rec['requests'][key] = r
        _bump(rec, now)
    if r['state'] != 'ready': crashes.nudge()
    return 200, _answer(key, r, fams)


def _by_hand(rows=None, last=False):
    """The model a person switched to (the dashboard's switch, POST /hub/use) while it stays loaded, when it is not a
    family: {model, at}, else None (maint.hand). A person's switch to a family is the usual state, and holds nothing.
    last: the latest switch's record, when the caller has read it."""
    h = maint.hand(maint.last_use() if last is False else last)
    if not h: return None
    fams = llmshare.settings().get('families') or {}
    fam = llmshare.family(h['model'])
    if fam in fams: return None
    chat = llmshare.chat_rows(llmshare.loaded() if rows is None else rows, fams)
    return dict(model=h['model'], at=h['at']) if any(llmshare.family(x['id']) == fam for x in chat) else None


def _hold(now, hand, last):
    """Why no switch may start now, whatever the requests: -> words, or None. last: the latest switch's record, as the pass
    read it before the listing."""
    off = maint.switched_off()
    if off:
        if off.get('manual'): return f"{off['manual']} is in manual use, with the local models switched off"
        return 'the local models are switched off' + (', to peers only' if off.get('peers') else '')
    if maint.on(now): return 'maintenance is on'
    if maint.running(last, now): return f"a switch to {last['model']} is under way"
    if hand: return f"{hand['model']} was switched to by hand at {_clock(hand['at'])}: switch requests wait until a switch back"
    return None


def _failed(rec, model):
    f = rec['failed'].get(model)
    return f and f"the last switch to {model} failed ({f.get('words') or 'no reason given'}); next try at {_clock(f['at'] + FAILED_WAIT)}"


def _assess(rec, rows, last, now):
    """Where each request stands, and what to do now: -> ({id: (state, words)}, action, switched). action: ('switch', id,
    drop) for the request to switch for, ('back',) to load back what was there, ('done', words) when the load-back is
    given up, or None. last: the latest switch's record, read before the listing (rows)."""
    from . import models
    fams = llmshare.settings().get('families') or {}
    chat = llmshare.chat_rows(rows, fams)
    loaded = {llmshare.family(x['id']) for x in chat}
    hold = _hold(now, _by_hand(rows, last), last)
    sw = dict(rec['switched'], words='') if rec['switched'] else None
    if sw:
        if last and not last.get('by') and last.get('ok') and last['at'] > sw['at']: sw = None   # a person switched since
        elif (sw['phase'] == 'switched' and loaded and llmshare.family(sw['model']) not in loaded
              and not (last and last.get('by') and not last.get('done'))):
            sw = None                                    # switched away from it by other means (localmodels use, LM Studio)
    states, protect, pending, action = {}, {}, [], None
    for k, r in sorted(rec['requests'].items(), key=lambda kv: (-kv[1]['queued'], kv[1]['at'])):
        if _as_asked(r['model'], *_opts(r, fams), chat, fams):
            states[k] = ('ready', f"{r['model']} is loaded")
            protect.setdefault(llmshare.family(r['model']), r['project'])
        else: pending.append(k)
    pending.sort(key=lambda k: rec['requests'][k]['model'] in rec['failed'])    # stable: a model that just failed waits behind the rest
    if sw and rec['requests']: sw['wanted'] = max(sw['wanted'], now)
    if pending:
        top = rec['requests'][pending[0]]
        want, fam = (top['model'], *_opts(top, fams)), llmshare.family(top['model'])
        drop = models.plan(want[0], *want[2:], rows, want[1])[1]
        kept = sorted({llmshare.family(d) for d in drop} & set(protect))
        loading = any(llmshare.family(x['id']) == fam and x.get('state') == 'LOADING' for x in chat)
        why = (hold or (f"{top['model']} is loading" if loading else '') or _failed(rec, top['model'])
               or '; '.join(f'{b} is loaded for the switch request in the {llmshare.mark(protect[b])} project' for b in kept)
               or ('; '.join(llmshare.swap_blockers(drop, note=False, project=llmshare.mark)) if drop else ''))
        states[pending[0]] = ('waiting', why) if why else ('switching', f"switching to {top['model']}")
        if not why: action = ('switch', pending[0], drop)
        for k in pending[1:]:
            r = rec['requests'][k]
            same = (r['model'], *_opts(r, fams)) == want
            states[k] = states[pending[0]] if same else ('waiting', f"the switch request in the {llmshare.mark(top['project'])} project goes first")
    elif sw and not rec['requests'] and now - sw['wanted'] >= REVERT_AFTER:
        missing, extra = _left(sw['before'], sw['loads'], fams, rows)
        extra = _extra(sw, extra)
        first = sw['before'][0] if sw['before'] and (sw['before'][0] in missing or extra) else None
        due = [b for b in missing if b != first and b not in rec['failed']]
        busy = sorted(set(_loading(missing, chat)) | set(_disturbs(first, sw['loads'], fams, rows) if first else []))
        if not sw['before'] or not (missing or extra): sw = None   # nothing was loaded before (the model stays), or all of it is back
        elif busy: sw['words'] = f"{', '.join(busy)} {'is' if len(busy) == 1 else 'are'} loading"   # a load under way may yet bring it back
        elif sw['fails'] >= BACK_TRIES:
            action, sw = ('done', f"{', '.join(missing)}: not loaded back after {BACK_TRIES} failed tries; load it with the dashboard's switch or localmodels use"
                          if missing else f"{', '.join(extra)}: not unloaded after {BACK_TRIES} failed tries to switch back to {first}; "
                                          "switch with the dashboard or localmodels use"), None
        else:
            sw['left'] = missing
            why = hold or (_failed(rec, first) if first else '') or ('' if first or due else '; '.join(_failed(rec, b) for b in missing))
            if why: sw['words'] = why
            else: action = ('back',)
    return states, action, sw


@contextlib.contextmanager
def _marked(now, model, drop, expect):
    """The mark of a switch under way (switching) for the length of the block: a request that comes or changes meanwhile is
    told to wait (put). Set only if the requests are still as the pass saw them (expect: the parts of _prints that its
    decision rests on), so no request told its model is ready since then loses it. -> whether it was set."""
    with _record(now) as rec:
        seen = _prints(rec)
        ok = all(seen[k] == v for k, v in expect.items())
        if ok: rec['switching'] = dict(model=model, drop=sorted({llmshare.family(d) for d in drop}), pid=os.getpid(), at=now)
    try: yield ok
    finally:
        if ok:
            with _record(now) as rec: rec['switching'] = None


def _phase(now, phase, unload):
    with _record(now) as rec:
        if rec['switched']: rec['switched'].update(phase=phase, unload=unload)


def _refusal(words):
    """A refused switch's words as a request shows them: what held it, without use()'s advice to a person."""
    m = re.fullmatch(r'not now: (.*)\. Try again when it is done or paused\.', words, re.S)
    return m.group(1) if m else words


def _interrupted(now, stamp, wanted=None):
    """Why loading back must stop before its next load, or None: the local models were switched off or maintenance began,
    a model switch was recorded since `stamp` (maint.stamp of the record the loading follows), or, given `wanted` (when
    the last request had ended, as the load-back was decided), a request came since."""
    if maint.switched_off(): return 'the local models were switched off'
    if maint.on(): return 'maintenance began'
    if maint.stamp(maint.last_use()) != stamp: return 'a model switch was made meanwhile'
    if wanted is not None:
        rec = _pruned(_read(), now)
        if rec['requests'] or (rec['switched'] or {}).get('wanted') != wanted: return 'a switch request came'
    return None


def _load_each(todo, loads, fams, after, stop, locked=False):
    """Load each entry beside what is loaded (every replica of a configured family, or the entry's own replica id), each
    only while stop() gives no reason to stop, holding the model switch's lock (unless the caller holds it: locked) and the
    swap lock. -> (words, {entry: why it failed to load}, [entries loaded])."""
    from . import models, recycle
    did, bad, done = [], {}, []
    if not todo: return did, bad, done
    with contextlib.ExitStack() as held:
        if not locked: held.enter_context(llmshare.flocked(os.path.join(llmshare.RUN, 'switch-on.lock')))
        if not held.enter_context(llmshare.swapping(wait=120)):
            return [f"{', '.join(todo)}: not loaded back after {after} (another model swap was under way)"], bad, done
        why = stop()
        if why: return [f"{', '.join(todo)}: not loaded back after {after} ({why})"], bad, done
        models.ensure_server(f'after {after}')
        why = stop()                                     # starting LM Studio's server can take a while
        if why: return [f"{', '.join(todo)}: not loaded back after {after} ({why})"], bad, done
        rows_now, whole_now = llmshare.loaded(fresh=True, force=True, sure=True)
        if not whole_now:
            return [f"{', '.join(todo)}: not loaded back after {after} (LM Studio's listing could not be read)"], bad, done
        disk = models.downloaded()
        why = stop()                                     # listing downloaded models can take up to 60 s
        if why: return [f"{', '.join(todo)}: not loaded back after {after} ({why})"], bad, done
        if disk is None:
            return [f"{', '.join(todo)}: not loaded back after {after} (lms could not list the downloaded models)"], bad, done
        cur_rows = list(rows_now)
        existing = {r['id']: r for r in cur_rows}
        loaded_here = {}
        stopped = False
        for n, b in enumerate(todo):
            key, context, parallel = _load_opts(b, loads[b], fams)
            target = _target_id(b, fams)
            f = fams.get(target)
            copies = (llmshare.copy_ids(target, f.get('copies', 1))
                      if isinstance(f, dict) and llmshare.family(target) == target and f.get('kind') != 'embedding' else [target])
            want_opt = dict(key=key, context=context, parallel=parallel)
            for ci, c in enumerate(copies):
                if c in existing:
                    row_c = existing[c]
                    if row_c.get('state') == 'LOADING':
                        did.append(f'{c}: already loading; skipped load-back after {after}')
                        break
                    d = recycle.drift(row_c, want_opt)
                    if not d: continue
                    msg = f'{c} is already loaded with {d}'
                    if ci == 0: bad[b] = msg
                    did.append(f'loading {c} back after {after} failed: {msg}')
                    break
                why = stop()
                if why:
                    rest = copies[ci:] + todo[n + 1:] if ci else todo[n:]
                    did.append(f"{', '.join(rest)}: not loaded back after {after} ({why})")
                    stopped = True
                    break
                m = models.on_disk(key, disk=disk)
                if isinstance(m, str):
                    if ci == 0: bad[b] = m
                    did.append(f'loading {c} back after {after} failed: {m}')
                    break
                why_fit = models._gpu_fit(m, 1, cur_rows, [], [c], False)
                if why_fit:
                    msg = f'{key} {why_fit}'
                    if ci == 0: bad[b] = msg
                    did.append(f'loading {c} back after {after} failed: {msg}')
                    break
                ok, out = models.load(key, c, context, parallel)
                r_after, ok_after = llmshare.loaded(fresh=True, force=True, sure=True)
                if ok:
                    if ok_after: cur_rows = list(r_after)
                    size_gb = models._size_gb(m)
                    row_c = next((r for r in cur_rows if r['id'] == c), None)
                    if row_c is None:
                        row_c = dict(id=c, key=key, state='IDLE', size=f'{size_gb:.3f} GB' if size_gb else '0 GB',
                                     context=context, parallel=parallel)
                        cur_rows.append(row_c)
                    elif size_gb and not models.gb(row_c.get('size')):
                        row_c = dict(row_c, size=f'{size_gb:.3f} GB')
                        cur_rows = [row_c if r['id'] == c else r for r in cur_rows]
                    loaded_here[c] = row_c
                    have_ids = {r['id'] for r in cur_rows}
                    for lc, lr in loaded_here.items():
                        if lc not in have_ids: cur_rows.append(lr)
                    existing = {r['id']: r for r in cur_rows}
                    if b not in done: done.append(b)
                    did.append(f'{c} loaded back after {after}')
                    if not ok_after and (ci + 1 < len(copies) or n + 1 < len(todo)):
                        rest = copies[ci + 1:] + todo[n + 1:]
                        did.append(f"{', '.join(rest)}: not loaded back after {after} (LM Studio's listing could not be read)")
                        stopped = True
                        break
                else:
                    msg = str(out)[-200:]
                    if ci == 0: bad[b] = msg
                    did.append(f'loading {c} back after {after} failed: {msg}')
                    if ok_after:
                        cur_rows = list(r_after)
                        have_ids = {r['id'] for r in cur_rows}
                        for lc, lr in loaded_here.items():
                            if lc not in have_ids: cur_rows.append(lr)
                        existing = {r['id']: r for r in cur_rows}
                    else:
                        if n + 1 < len(todo):
                            did.append(f"{', '.join(todo[n + 1:])}: not loaded back after {after} (LM Studio's listing could not be read)")
                        stopped = True
                    break
            if stopped: break
    llmshare.loaded(fresh=True)
    return did, bad, done


def _restore(before, loads, fams, bad, said, stop, skip):
    """What loads back what was there when a switch fails (models.switch_to runs it, holding the model switch's lock, before
    it records the outcome): the first entry with every copy, the others' first copies beside it, each only while stop()
    gives no reason to stop, and none that failed to load within FAILED_WAIT seconds (skip). A load that fails is added
    to `bad` ({entry: words}), one its load says loaded to `said`; a refusal (a run, a stalled copy) is not a failure.
    Nothing loads while LM Studio's listing cannot be read, or while it lists as loading a model that loading the first
    would unload: the load-back takes it up on a later pass. -> words."""
    from . import models
    if not before: return []
    rows, ok = llmshare.loaded(fresh=True, force=True, sure=True)
    if not ok: return ["LM Studio's listing could not be read: what was there loads back on a later pass"]
    missing, extra = _left(before, loads, fams, rows)
    first, out, busy = before[0], [], _loading(missing, llmshare.chat_rows(rows, fams))   # a load under way: none loads over it
    held = _disturbs(first, loads, fams, rows) if first in missing or extra else []
    if first in busy or held:
        return [f"{', '.join(held or [first])} {'is' if len(held) < 2 else 'are'} loading: what was there loads back on a later pass"]
    if first in missing or extra:
        if first in skip: return [f"{', '.join(missing or [first])}: not loaded again yet ({first} failed to load within {FAILED_WAIT // 60} min)"]
        why = stop()
        if why: return [f"{', '.join(missing or [first])}: not loaded again ({why})"]
        key, context, parallel = _load_opts(first, loads[first], fams)
        code, words = models.use(key, _target_id(first, fams), context, parallel, project=llmshare.mark, hold=stop)
        if code:
            if code == 1: bad[first] = words
            return [f'could not load {first} again: {words}']
        out.append(f'{first} loaded again'); said.append(first)
        rows, ok = llmshare.loaded(fresh=True, force=True, sure=True)
        if not ok: return out + ["LM Studio's listing could not be read: the rest loads back on a later pass"]
        missing = _left(before, loads, fams, rows)[0]
        busy = _loading(missing, llmshare.chat_rows(rows, fams))
    did, failed, done = _load_each([b for b in missing if b != first and b not in skip and b not in busy], loads, fams, 'the failed switch',
                                   stop, locked=True)
    bad.update(failed); said.extend(done)
    return out + did


def _failures(rec, bad, now, opts):
    """Record each failed load (bad: {model: words}); opts(model): the [key, context, parallel] it failed with."""
    at = max(now, time.time())
    for b, why in bad.items(): rec['failed'][b] = dict(at=at, words=llmshare.tidy(why, 200), opts=list(opts(b)))


def _switch(k, r, sw, rows, drop, seen, now, expect):
    """Switch to a request's model, recorded as the dashboard's switch is. -> what it did, in words."""
    from . import models
    fams = llmshare.settings().get('families') or {}
    model, project = r['model'], r['project']
    key, context, parallel = _opts(r, fams)
    if sw: before, loads = sw['before'], sw['loads']
    else:
        before, loads = [], {}
        for x in llmshare.chat_rows(rows, fams):
            fam = llmshare.family(x['id'])
            b = fam if isinstance(fams.get(fam), dict) and fams[fam].get('kind') != 'embedding' else x['id']
            if b not in loads: before.append(b); loads[b] = [x.get('key') or fam, int(x.get('context') or 32768), int(x.get('parallel') or 4)]
        before.sort(key=lambda b: (llmshare.family(b) not in fams, llmshare.family(b), b != llmshare.family(b), len(b), b))
    bad, said = {}, []
    with _marked(now, model, drop, expect) as ok:
        if not ok: return _unswitched(now, model, 'the switch requests changed as the instance manager chose this one: it chooses again')
        prev = maint.last_use()
        at = maint.use_started(model, True, by=BY, seen=seen)
        if not at: return _unswitched(now, model, 'a model switch was recorded as the instance manager chose this request: it chooses again')
        mine = [at, None]
        with _record(now) as rec:                        # a new switch: loading back starts afresh once its requests end
            came = [(rec['switched'] or {}).get('wanted', 0), *rec['withdrawn'].values()]   # a request that came or went as it started
            rec['switched'] = dict(model=model, before=before, loads=loads, at=now, wanted=max(now, sw['wanted'] if sw else now, *came),
                                   phase='switched', left=list(before), words='', fails=0)
            skip = set(rec['failed'])
        code, words = models.switch_to(key, model, context, parallel, serve=True, auto=True, at=at,
                                       restore=lambda: _restore(before, loads, fams, bad, said, lambda: _interrupted(now, mine), skip))
    if code == 3:                                        # refused before anything changed: no failure on the screens; next pass
        maint.use_withdrawn(at, prev)
        words = _refusal(words)
        with _record(now) as rec:                        # as it was, but for a request that came or went meanwhile
            cur = (rec['switched'] or {}).get('wanted', 0)
            rec['switched'] = dict(sw, wanted=max(sw['wanted'], cur)) if sw else None
            for x in rec['requests'].values():
                if x['model'] == model: x.update(state='waiting', words=words)
        return []
    rows, sure = llmshare.loaded(fresh=True, force=True, sure=True)   # unread, it may still show what was there: assume none of it is
    missing, extra = _left(before, loads, fams, rows) if sure else (list(before), [])
    if sure:
        busy = _loading(said, llmshare.chat_rows(rows, fams))
        bad.update((b, "loaded, then gone from LM Studio's listing") for b in said if b in missing and b not in busy)
    with _record(now) as rec:
        _failures(rec, {**bad, model: words} if code else bad, now,
                  lambda b: (key, context, parallel) if b == model else _load_opts(b, loads[b], fams))
        s = rec['switched']
        if s and sure and (not before or not (missing or extra)): rec['switched'] = None   # as it was before: nothing to load back
        elif s and code:                                 # loading back began; the requests' model is theirs to unload until it is not listed
            pending = not sure and bool(said or bad)
            s.update(phase='back', unload=not sure or llmshare.family(model) in extra, left=missing,
                     fails=s['fails'] + 1 if bad or pending else s['fails'], unsure=pending, said=said if pending else [], erred=bool(bad))
    if code: return [f'the switch to {model} for the switch request in the {project} project failed: {words}']
    return [f'{words} for the switch request in the {project} project']


def _unswitched(now, model, words):
    """Tell the requests for `model` that the pass told it switches for them that it does not: the next pass decides. -> []"""
    with _record(now) as rec:
        for r in rec['requests'].values():
            if r['model'] == model and r.get('state') == 'switching': r.update(state='waiting', words=words)
    return []


def _back(sw, rows, now, seen, expect):
    """Load back what was loaded before the requests' switches: the first entry the way the dashboard's switch does
    (recorded, and unloading the requests' model), unless it is back already, then the others beside it while nothing
    stops it (_interrupted). One that fails to load is tried again after FAILED_WAIT. -> what it did, in words."""
    from . import models
    fams = llmshare.settings().get('families') or {}
    before, loads, first, mine = sw['before'], sw['loads'], sw['before'][0], llmshare.family(sw['model'])
    missing, extra = _left(before, loads, fams, rows)
    start, extra = list(missing), _extra(sw, extra)
    did, stamp, said = [], seen, []
    opts = lambda b: _load_opts(b, loads[b], fams)

    def note(words, bad=None, loaded=False):
        """loaded: whether the try loaded one (_outcome); None, not known yet: counted as not, until a listing tells."""
        with _record(now) as rec:
            _failures(rec, bad or {}, now, opts)
            if rec['switched']:
                s = rec['switched']
                s['words'] = words
                if bad: s.update(fails=1 if loaded else s['fails'] + 1, unsure=loaded is None, said=[], erred=True)   # in a row since it last loaded one
    if first in missing or extra:
        key, context, parallel = _load_opts(first, loads[first], fams)
        target = _target_id(first, fams)
        drop = models.plan(target, context, parallel, rows, key)[1]
        why = llmshare.swap_blockers(drop, note=False, project=llmshare.mark) if drop else []
        if why: note('; '.join(why)); return []
        with _marked(now, target, drop, expect) as ok:
            if not ok: return []
            prev = maint.last_use()
            at = maint.use_started(target, True, by=BY, seen=seen)
            if not at: return []
            _phase(now, 'back', mine in extra)           # from here only the requests' model, while listed, is theirs to unload
            code, words = models.switch_to(key, target, context, parallel, serve=True, auto=True, at=at, restore=lambda: [])
        if code == 3:
            maint.use_withdrawn(at, prev); _phase(now, sw['phase'], sw['unload']); note(_refusal(words)); return []
        if code:
            rows, ok = llmshare.loaded(fresh=True, force=True, sure=True)   # a family's first copy can load before another fails
            note(words, {first: words}, loaded=_outcome(missing, before, loads, fams, rows, ok))
            return [f'loading {first} back after the switch requests failed: {words}']
        did.append(f'{words}, back after the switch requests')
        if first in missing: said.append(first)
        cur = maint.stamp(maint.last_use())
        stamp = cur if cur and cur[0] == at else False   # a switch recorded since stops the rest
        rows, ok = llmshare.loaded(fresh=True, force=True, sure=True)
        missing = _left(before, loads, fams, rows)[0] if ok else []   # unread: the rest waits for a later pass
    with _record(now) as rec: failed = set(rec['failed'])
    tried = [b for b in missing if b != first and b not in failed]
    more, bad, done = _load_each(tried, loads, fams, 'the switch requests', lambda: _interrupted(now, stamp, sw['wanted']))
    said += done
    rows, sure = llmshare.loaded(fresh=True, force=True, sure=True)
    missing, now_extra = _left(before, loads, fams, rows) if sure else (None, [])
    late = []                                            # entries its loads said loaded that are still loading: a later listing tells
    if sure:
        busy = _loading(said, llmshare.chat_rows(rows, fams))
        bad = {b: w for b, w in bad.items() if b in missing}         # one the listing shows loaded did not fail, whatever its load said,
        bad.update((b, "loaded, then gone from LM Studio's listing") for b in said if b in missing and b not in busy)   # and one it said loaded that is gone did
        late = [b for b in said if b in busy]
        known = _outcome(start, before, loads, fams, rows, True) if start else None
    with _record(now) as rec:
        _failures(rec, bad, now, opts)
        s = rec['switched']
        unload = s and s['unload'] and not (sure and mine not in now_extra)
        if s and sure and not missing and not unload: rec['switched'] = None
        elif s:
            if not sure: fails, unsure, said_ = (s['fails'] + 1, True, said) if said or bad else (s['fails'], False, [])   # counted as failed until a listing tells
            elif known: fails, unsure, said_ = (1 if bad else 0), False, []   # in a row since it last loaded one
            elif bad or late: fails, unsure, said_ = s['fails'] + 1, known is None or bool(late), late
            else: fails, unsure, said_ = s['fails'], False, []
            rec['switched'] = dict(s, phase='back', unload=unload, left=s['left'] if missing is None else missing, words='', fails=fails,
                                   unsure=unsure, said=said_, erred=bool(bad))
    return did + more


def _pass(now, act):
    snap = _read()
    rec = _pruned(snap, now)
    if not rec['requests'] and not rec['switched']:
        if rec != snap:
            with _record(now): pass                      # write the pruning
        return []
    last = maint.last_use()                              # before the listing: a switch recorded after it refuses the action
    rows, ok = llmshare.loaded(fresh=True, force=True, sure=True)   # read after `last`, never a listing from before it
    if not ok: return []
    rec['switched'], gone = _settle(rec['switched'], rows)
    fams = llmshare.settings().get('families') or {}
    opts = lambda b: _load_opts(b, rec['switched']['loads'][b], fams)
    back = _back_now(rec['switched'], rows)
    _clear(rec, rec['switched'], back); _failures(rec, gone, now, opts)
    states, action, sw = _assess(rec, rows, last, now)
    with _record(now) as cur:
        _clear(cur, rec['switched'], back); _failures(cur, gone, now, opts)
        for k, (state, words) in states.items():
            r = cur['requests'].get(k)
            if r and _ident(r) == _ident(rec['requests'][k]): r.update(state=state, words=words)   # not one a later call told; a renewal's count keeps it
        cur['switched'] = dict(sw, wanted=max(sw['wanted'], (cur['switched'] or {}).get('wanted', 0))) if sw else None
    if not action: return []
    if not act: return [action[1]] if action[0] == 'done' else []   # a give-up is made by the write above
    seen, prints = maint.stamp(last), _prints(rec)
    if action[0] == 'switch':
        return _switch(action[1], rec['requests'][action[1]], sw, rows, action[2], seen, now, dict(requests=prints['requests']))
    if action[0] == 'back': return _back(sw, rows, now, seen, prints)
    return [action[1]]


def step(now=None):
    """One pass over the switch requests (gateway.keeper, after models.keep): drop the ended ones, say where each stands,
    switch for the first one waiting when nothing stops it, and load back what was there once none is left. A switch
    runs here, as a load in models.keep does. -> what it did, in words (for this Mac's log: projects as seen)."""
    now = now or time.time()
    did = _pass(now, act=True)
    if did: did += _pass(now, act=False)                 # where each request stands after it
    return [llmshare.shown(w, str) for w in did]

def _listing(now=None):
    now = now or time.time()
    rec = _pruned(_read(), now)
    fams = llmshare.settings().get('families') or {}
    reqs = sorted(rec['requests'].values(), key=lambda r: (-r['queued'], r['at']))
    sw = rec['switched']
    out = []
    for r in reqs:
        _, context, parallel = _opts(r, fams)
        out.append(dict(project=r['project'], model=r['model'], queued=r['queued'], why=r['why'], state=r['state'], words=r['words'],
                        context=context, parallel=parallel, at=r['at'], beat=r['beat']))
    back_at = max(now, sw['wanted'] + REVERT_AFTER) if sw and not reqs and sw['before'] and sw['phase'] == 'switched' else None
    return dict(requests=out, hand=_by_hand(),
                switched=dict(model=sw['model'], before=sw['before'], left=sw['left'], phase=sw['phase'], at=sw['at'],
                              words=sw['words'], back_at=back_at) if sw else None)


def view(now=None):
    """The switch requests, projects named as seen: {requests: [{project, model, queued, why, state, words, context,
    parallel, at, beat}], the most queued first; switched: {model, before, left, phase, at, back_at, words} while what was
    there before the requests' switches is to load again (phase 'switched': `model` is loaded for them and `before` loads
    back at back_at, once no request is left; phase 'back': `left` is still to load); hand: {model, at} while a model a
    person switched to holds the requests}."""
    v = _listing(now)
    for r in v['requests']: r['words'] = llmshare.shown(r['words'], str)
    if v['switched']: v['switched']['words'] = llmshare.shown(v['switched']['words'], str)
    return v


def screen(now=None):
    """view() as the screens show it: projects by their display names, also in the words; in screenshot mode, and for a
    private project, no reasons; in screenshot mode no words either."""
    v, quiet = _listing(now), names.presenting()
    for r in v['requests']:
        hide = quiet or names.private(r['project'])
        r.update(project=names.project(r['project']), why='' if hide else r['why'], words='' if quiet else llmshare.shown(r['words'], names.project))
    if v['switched']: v['switched']['words'] = '' if quiet else llmshare.shown(v['switched']['words'], names.project)
    return v


def api(project=None, now=None):
    """GET /hub/switch-requests: screen(), and with the caller's project (X-Project), its own requests as it made them
    (mine: with their reasons and words; another project in the words by the name the screens give it)."""
    v = screen(now)
    project = llmshare.clean(project, 80) if isinstance(project, str) else ''
    if project:
        v['mine'] = [dict(r, words=llmshare.shown(r['words'], names.project)) for r in _listing(now)['requests'] if r['project'] == project]
    return v


def lines(now=None):
    """The switch requests in a terminal's words (localmodels status): one line a request, and what loads back when."""
    v, out = screen(now), []
    for r in v['requests']:
        n = r['queued']
        words = '' if r['state'] == 'ready' or not r['words'] else f": {r['words']}"
        out.append(f"switch request: {r['project']} asks for {r['model']} ({n} item{'s' if n != 1 else ''} queued{', ' + r['why'] if r['why'] else ''}), {r['state']}{words}")
    sw = v['switched']
    if sw and sw['phase'] == 'back':
        out.append(f"loading back after switch requests: {', '.join(sw['left'])}" + (f" ({sw['words']})" if sw['words'] else ''))
    elif sw and sw['before']:
        when = f"at {_clock(sw['back_at'])}" if sw['back_at'] else 'once no request is left'
        out.append(f"{sw['model']} loaded for switch requests: {', '.join(sw['before'])} loads back {when}" + (f" ({sw['words']})" if sw['words'] else ''))
    return out
