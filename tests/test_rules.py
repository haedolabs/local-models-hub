#!/usr/bin/env python3
"""The sharing and keeping rules, tested in a sandbox (temporary folders, a pretend LM Studio, no model
ever loaded or unloaded): the recycle policy, the door's queue with people first, hold-and-resend across a crash, the
server-start guard, a partial model listing, a client that gives up, the agent engine's retries. `localmodels check` runs it;
so can you: python3 tests/test_rules.py
"""
import json, os, shlex, shutil, socket, stat, subprocess, sys, tempfile, time
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _sandbox  # noqa: E402  (first: the state folder, port, LM Studio and lms point into a temporary folder)
from localmodels import crashes, llmshare, recycle

B, C2 = 'qwen/qwen3.6-35b-a3b', 'qwen/qwen3.6-35b-a3b:2'
ok = []


def t(name, good, note=''):
    ok.append(bool(good)); print(f"  {'ok  ' if good else 'FAIL'} {name}" + (f': {note}' if note else ''))


def sandbox(box):
    llmshare.use_state(box)                                   # every shared path, every module's: never this Mac's live state
    llmshare.api_models = lambda timeout=3: None              # no real LM Studio in the sandbox (a test that needs a listing sets one)
    crashes.LOGS = os.path.join(box, 'logs')                  # (the repo's default settings apply: there is no models.json in the box)
    os.makedirs(os.path.join(crashes.LOGS, '2026-11'))
    crashes._seen_state.update(at=0.0, st={})
    for p in (llmshare.REQUESTS, crashes.STATE, crashes.RECORD):
        if os.path.exists(p): os.remove(p)


def served(copy, n, written_each=2500, prompt_each=4000, since=None, hours=2.0):
    """n request records on a copy, spread over the last `hours`: 6,500 tokens each by default."""
    t0 = since or time.time() - hours * 3600
    with open(llmshare.REQUESTS, 'a') as f:
        for k in range(n):
            f.write(json.dumps(dict(at=round(t0 + 10 + k * (hours * 3600 - 20) / max(1, n), 1), project='proj', kind='batch', model=B, copy=copy, status=200,
                                    seconds=80, waited=0, prompt_tokens=prompt_each, completion_tokens=written_each)) + '\n')
    recycle._counts.update(at=0.0, by={})


def row(i, state='IDLE', context=65536): return dict(id=i, key=B, state=state, size='37.75 GB', context=context, parallel=4)


def big_gpu(): return dict(limit_gb=96.0, set=True, total_gb=128.0, boot=True)


def reset(since):
    if os.path.exists(llmshare.REQUESTS): os.remove(llmshare.REQUESTS)
    recycle._counts.update(at=0.0, by={})
    with crashes._state() as st:
        st['seen'] = {B: dict(loaded=True, since=since), C2: dict(loaded=True, since=since)}
        st['recycle'] = dict(job=None, last={}, fresh={}, retry_after=0); st['down'] = {}


def test_recycle():
    print('the recycle policy (800,000 tokens processed since load: drain; 560,000 and idle: recycle at once)')
    real = llmshare.settings
    fam = {B: dict(key=B, copies=2, context=65536, parallel=4, recycle=dict(tokens=800000, written=0, soft=560000, before_batch=0.5))}
    llmshare.settings = lambda: dict(families=fam, batch_at_once=8, headroom_gb=8)
    since = time.time() - 3 * 3600
    reset(since)
    rows, busy = [row(B), row(C2)], {llmshare._safe(B): 2, llmshare._safe(C2): 1}
    t('settings: off, partial, default', recycle.thresholds(dict(recycle=False)) is None and recycle.thresholds(dict(recycle=dict(tokens=50)))['soft'] == 220000
      and recycle.thresholds({})['tokens'] == 300000 and recycle.thresholds({}).get('requests') == 0)
    served(B, 40); served(C2, 30)                              # 260,000 and 195,000 tokens
    t('below the band: nothing to do', recycle.plan(rows, busy) is None and not recycle.draining())
    v = recycle.view(rows)
    t('the view counts each copy since its load', v['copies'][B]['requests'] == 40 and v['copies'][B]['tokens'] == 260000 and v['copies'][C2]['written'] == 75000
      and v['copies'][B]['band']['tokens'] == 800000 and v['copies'][B]['share'] == 0.33, v['copies'][B])
    served(C2, 100)                                             # copy 2: 130 requests, 845,000 tokens
    w = recycle.plan(rows, busy)
    j = recycle.job()
    t('copy 2 past 800,000 tokens: it drains', j and j['copy'] == C2 and j['state'] == 'draining' and recycle.draining() == {C2}, w)
    served(B, 100)                                              # copy 1 past the band too
    t('one recycle at a time', recycle.plan(rows, busy) is None and recycle.job()['copy'] == C2)
    jj, rdy = recycle.ready(rows, busy)
    t('busy: not ready', jj and not rdy)
    jj, rdy = recycle.ready([row(B), row(C2, 'GENERATING')], {})
    t('LM Studio still generating: not ready', not rdy)
    jj, rdy = recycle.ready(rows, {})
    t('nothing in flight and idle: ready', rdy)
    recycle.reloading(C2)
    t('reloading: the door keeps leaving it out', recycle.job()['state'] == 'reloading' and recycle.draining() == {C2})
    recycle.done(C2, True, 12.5)
    st = crashes._read(fresh=True)
    rec = recycle.recent(1)
    t('back: the job is over, the count starts again, the record says what it had done',
      recycle.job() is None and st['seen'][C2]['since'] > since + 1 and rec and rec[0]['event'] == 'recycled' and rec[0]['requests'] == 130 and rec[0]['tokens'] == 845000, rec and rec[0])
    t('two minutes between two recycles of a family', recycle.plan(rows, busy) is None)
    with crashes._state() as st: st['recycle']['last'][B] = time.time() - 200
    recycle.plan(rows, busy)
    t('then copy 1, which is past the band too', recycle.job() and recycle.job()['copy'] == B)
    recycle.done(B, False, 3.0, 'load failed')
    st = crashes._read(fresh=True)
    t('a recycle whose load fails hands the copy to the crash machinery: the door holds', recycle.job() is None and crashes.reloading(B) and st['down'][B]['models'] == [B])
    reset(since); served(C2, 130, since=time.time() - 60)       # past the band again
    t('a copy missing: the keeper does its other job first', recycle.plan([row(C2)], busy) is None)
    with crashes._state() as st: st['down'] = {B: dict(crashed=time.time(), models=[B], state='loading again')}
    t('the family down after a crash: no recycle', recycle.plan(rows, busy) is None)
    reset(since); served(B, 70); served(C2, 20)                 # copy 1 at 455,000: 57% of its band
    t('57% of the band: not due', recycle.plan(rows, busy) is None)
    t('a batch starts: fresh start asked', recycle.fresh_start(B) == B and recycle.fresh_start('other/model') is None)
    recycle.plan(rows, busy)
    j = recycle.job()
    t('then the copy past half its band is recycled first', j and j['copy'] == B and 'batch starting' in j['why'], j and j['why'])
    with crashes._state() as st: st['recycle']['job']['since'] = time.time() - 700
    w = recycle.give_up_if_stuck()
    t('a drain stuck for 10 minutes is given up and tried later', recycle.job() is None and crashes._read(fresh=True)['recycle']['retry_after'] > time.time() and 'deferred' in (w or ''), w)
    t('meanwhile nothing is planned', recycle.plan(rows, busy) is None)
    reset(since); served(C2, 90)                                # 585,000: past the soft limit
    t('past the soft limit but busy: left alone', recycle.plan(rows, busy) is None)
    recycle.plan(rows, {})
    j = recycle.job()
    t('past the soft limit and idle: recycled now', j and j['copy'] == C2 and 'idle' in j['why'] and recycle.ready(rows, {})[1], j and j['why'])
    reset(since)
    recycle.plan([row(B), row(C2, context=4096)], {})
    j = recycle.job()
    t("a copy loaded with other settings (LM Studio's own loading) is recycled to the family's", j and j['copy'] == C2 and 'settings' in j['why'], j and j['why'])

    print('the written count: long answers reach their threshold by tokens written first')
    fam[B]['recycle'] = dict(tokens=300000, written=150000, soft=220000, before_batch=0.5)
    reset(since); served(C2, 32, written_each=5000, prompt_each=1500)     # 208,000 processed (69%), 160,000 written (107%)
    v = recycle.view(rows)['copies'][C2]
    t('the view says the written count leads, against its own threshold', v['by'] == 'written' and v['share'] == 1.07 and v['band']['written'] == 150000, v)
    w = recycle.plan(rows, busy); j = recycle.job()
    t('past 150,000 written though under 300,000 processed: it drains, and the words say both counts', j and j['copy'] == C2 and '160,000 written' in j['why']
      and 'or 150,000 written' in j['why'], j and j['why'])
    reset(since); served(C2, 23, written_each=5000, prompt_each=1500)     # 115,000 written: 77%, past the soft share (73%)
    recycle.plan(rows, {}); j = recycle.job()
    t('idle past the soft share of the written threshold: recycled now', j and j['copy'] == C2 and 'idle at 76%' in j['why'], j and j['why'])
    t('the default counts tokens written', recycle.thresholds({})['written'] == 150000 and recycle.thresholds(dict(recycle=dict(written=0)))['written'] == 0)

    print('prompt-heavy work: the context in flight counts toward the threshold, so the drain starts before it is crossed')
    reset(since); served(C2, 37, written_each=500, prompt_each=6000)       # 240,500 processed (80%), 18,500 written
    t('80% of the band and busy, nothing in flight counted: not due', recycle.plan(rows, busy, flying={}) is None)
    w = recycle.plan(rows, busy, flying={C2: 70000}); j = recycle.job()
    t('80% plus 70,000 tokens in flight: it drains now, and says the requests in flight carried it there',
      j and j['copy'] == C2 and 'with the requests in flight' in j['why'] and '~70,000 tokens in flight' in j['why'], j and j['why'])
    reset(since); served(C2, 37, written_each=500, prompt_each=6000)
    os.makedirs(llmshare.INFLIGHT, exist_ok=True)
    marks = [os.path.join(llmshare.INFLIGHT, f'{os.getpid()}-t{k}.json') for k in range(3)]
    for p, (state, ctx) in zip(marks, (('answering', 40000), ('answering', 30000), ('queued', 90000))):
        llmshare._write(p, dict(hub_pid=os.getpid(), since=time.time(), state=state, copy=C2, ctx=ctx))
    recycle.plan(rows, busy); j = recycle.job()
    t("...read from the gateway's in-flight markers by default (answering requests only)", j and j['copy'] == C2 and '~70,000 tokens in flight' in j['why'], j and j['why'])
    for p in marks: os.remove(p)
    reset(since); served(C2, 50, written_each=500, prompt_each=6000)       # 325,000: past the threshold
    with crashes._state() as st: st['recycle']['last'][B] = time.time() - 10
    t('a copy past its threshold waits GAP_HARD (30 s) after its sibling\'s recycle', recycle.plan(rows, busy, flying={}) is None)
    with crashes._state() as st: st['recycle']['last'][B] = time.time() - 40
    recycle.plan(rows, busy, flying={}); j = recycle.job()
    t('...then drains, though two minutes have not passed (its sibling took every request while it drained)', j and j['copy'] == C2, j)
    reset(since); served(C2, 36, written_each=500, prompt_each=6000)       # 234,000: 78%, past the soft share, idle
    with crashes._state() as st: st['recycle']['last'][B] = time.time() - 40
    t('a copy only past the soft share still waits the two minutes', recycle.plan(rows, {}, flying={}) is None)
    with crashes._state() as st: st['recycle']['last'][B] = time.time() - 200
    recycle.plan(rows, {}, flying={}); j = recycle.job()
    t('...and is recycled idle after them', j and j['copy'] == C2 and 'idle' in j['why'], j and j['why'])
    llmshare.settings = real


def test_admission(box):
    print("admission by context size: a request's size, an instance's budget, who fits")
    from localmodels import admission, models
    real = llmshare.settings, admission.MODELS_DIR, admission.free_gib
    fam = {B: dict(key=B, copies=2, context=65536, parallel=4, recycle=False)}
    llmshare.settings = lambda: dict(families=fam, batch_at_once=8, headroom_gb=8)
    admission._ratio.update(at=time.time() + 3600, v=3.0)
    t('a request: its prompt from its bytes (3 a token here), and its answer up to 4,096 counted',
      admission.estimate(b'x' * 30000, dict(max_tokens=1000)) == 11000 and admission.estimate(b'x' * 30000, {}) == 14096
      and admission.estimate(b'x' * 30000, dict(max_tokens=20000)) == 14096 and admission.estimate(b'x' * 30000, dict(max_completion_tokens=500)) == 10500,
      [admission.estimate(b'x' * 30000, j) for j in (dict(max_tokens=1000), {}, dict(max_tokens=20000))])
    t('...at most one context window; an embedding writes nothing', admission.estimate(b'x' * 300000, {}, 65536) == 65536
      and admission.estimate(b'x' * 30000, {}, 0, answer=False) == 10000)
    img = b'{"content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,' + b'A' * 500000 + b'"}}]}'
    t('an image sent inline counts what a model reads of it, not its encoding', admission.prompt_bytes(img) < 4200, admission.prompt_bytes(img))
    rows_ = [dict(at=time.time() - 60, status=200, prompt_tokens=10000, bytes=32000)] * 20 + [dict(at=time.time() - 60, status=200, prompt_tokens=10000, bytes=44000)] * 20
    r1, r2 = admission.measured_ratio(rows_), admission.measured_ratio(rows_[:15])
    t("bytes per token from this Mac's own requests: the lower quartile, so estimates err high; 3.0 until 20 are on record", r1 == 3.2 and r2 == 3.0, (r1, r2))
    admission._ratio.update(at=time.time() + 3600, v=3.0)

    qwen = dict(text_config=dict(num_hidden_layers=40, num_attention_heads=16, num_key_value_heads=2, head_dim=256, hidden_size=2048,
                                 layer_types=['linear_attention'] * 3 + ['full_attention'] + ['linear_attention'] * 3 + ['full_attention']
                                 + (['linear_attention'] * 3 + ['full_attention']) * 8))
    dense = dict(num_hidden_layers=80, num_attention_heads=64, num_key_value_heads=8, hidden_size=8192)
    t("a model's memory per token from its config: KV cache in its full-attention layers, attention scores while it reads",
      admission.shape(qwen) == (20480, 65536) and admission.shape(dense) == (327680, 262144) and admission.shape({}) is None,
      (admission.shape(qwen), admission.shape(dense)))
    d = os.path.join(box, 'lms-models', 'lmstudio-community', 'Qwen3.6-35B-A3B-MLX-8bit'); os.makedirs(d)
    json.dump(qwen, open(os.path.join(d, 'config.json'), 'w'))
    admission.MODELS_DIR = os.path.join(box, 'lms-models'); admission._shapes.clear()
    pt, alone = admission.per_token(dict(id=B, key=B, variant=B + '@8bit')), admission.per_token(dict(id=B, key=B, variant=B + '@8bit'), False)
    t('...found by the model and its loaded variant under LM Studio\'s models folder, times the cache share beside a sibling; a model it cannot find counts PER_TOKEN',
      pt == int((20480 + 65536) * admission.CACHE_SHARE) and alone == 20480 + 65536 and admission.per_token(dict(id='x/other', key='x/other')) == admission.PER_TOKEN, (pt, alone))
    two = [dict(row(B), variant=B + '@8bit', size='35.16 GB'), dict(row(C2), variant=B + '@8bit', size='35.16 GB')]
    want = int((((128 - 22.4 - 8) / 2) - 35.16 - admission.KEPT) * 2**30 / pt)
    b2 = admission.default_budget(C2, two, memory=(128.0, 22.4, 107.5))
    t('the M5 Max: each of two instances gets its share of memory less other programs and headroom, less its weights and the cache it keeps',
      b2 == want and 90000 < b2 < 100000, (b2, want))
    fam[B]['copies'] = 1
    llmshare.settings = lambda: dict(families=fam, batch_at_once=4, headroom_gb=4)
    one = two[:1]
    want1 = int((min(48 - 5.4 - 4, 40 - admission.OTHER_GPU) - 35.16) * 2**30 / alone)
    b1 = admission.default_budget(B, one, memory=(48.0, 5.4, 40.0))
    t('the M4 Pro peer: one instance, the lesser of memory and the GPU limit, no sibling\'s cache to count', b1 == want1 and 30000 < b1 < 40000, (b1, want1))
    t('...never below LEAST, never above every slot\'s window', admission.default_budget(B, one, memory=(40.0, 5.4, 36.0)) == admission.LEAST
      and admission.default_budget(B, one, memory=(1024.0, 5.4, 900.0)) == 65536 * 4)
    fam[B]['copies'] = 2
    llmshare.settings = lambda: dict(families=fam, batch_at_once=8, headroom_gb=8)
    fam[B]['admit'] = dict(tokens=50000); admission._budgets.clear()
    t('"admit": {"tokens": N} sets it; "admit": false turns it off; a peer\'s instance has none here',
      admission.budget(C2) == 50000 and (fam[B].update(admit=False) or admission.budget(C2) == 0) and admission.budget(B + ' on macbook') == 0)
    fam[B]['admit'] = dict(tokens=50000)
    free = {'v': 30.0}
    admission.free_gib = lambda: free['v']
    t('an instance with nothing in flight takes any request; a busy one, while its load and the request fit the budget',
      admission.fits(C2, 0, 60000) and admission.fits(C2, 30000, 20000) and not admission.fits(C2, 30001, 20000))
    free['v'] = 12.0
    real_listed, llmshare.listed = llmshare.listed, (lambda: list(two))      # two instances: each counts the sibling-shared cost
    g20, g40 = admission.need_gib(C2, 20000), admission.need_gib(C2, 40000)
    t('a busy instance takes a request while free memory, less what the request takes at its model\'s cost a token, stays above headroom_gb',
      admission.fits(C2, 10000, 20000) and not admission.fits(C2, 10000, 40000) and admission.fits(C2, 0, 40000)
      and 2.2 < g20 < 2.3 and 12 - g40 < 8 < 12 - g20, (round(g20, 2), round(g40, 2)))
    w = admission.why_waiting([C2], {C2: 10000}, 40000)
    t('...and says so', 'memory headroom: 12.0 GiB free' in (w or '') and '~4.5 GiB for this request' in w and 'headroom_gb 8' in w, w)
    llmshare.listed = lambda: list(two[:1]); free['v'] = 2.0                # one instance: its engine reclaims its own cache
    t('an instance alone on its Mac is bounded by its budget alone, whatever free memory says (its engine fills it with cache)',
      admission.fits(B, 10000, 40000) and not admission.fits(B, 10001, 40000) and admission.why_waiting([B], {B: 10000}, 40000) is None)
    llmshare.listed = real_listed
    marks = [dict(copy=C2, state='answering', ctx=7000), dict(copy=C2, state='answering', ctx=3000), dict(copy=C2, state='queued', ctx=9000), dict(copy=B, state='answering')]
    t('the context in flight per instance, from the in-flight markers: answering requests only', admission.in_flight(marks) == {C2: 10000}, admission.in_flight(marks))
    llmshare.settings, admission.MODELS_DIR, admission.free_gib = real
    admission._ratio.update(at=0.0, v=admission.RATIO); admission._budgets.clear(); admission._shapes.clear()


def test_admission_sample(box):
    from unittest.mock import patch
    from localmodels import admission, dash, models, peers
    import subprocess
    rows = [row(B), row(C2)]
    with patch.object(admission, 'SAMPLE', os.path.join(box, 'sample.json')), patch.object(admission, '_sample', {}), \
         patch.object(admission, '_checked', 0), patch.dict(admission._ratio, at=0), patch.dict(admission._others, at=0), \
         patch.object(llmshare, 'listed', return_value=rows), patch.object(llmshare, 'settings', return_value={}):
        with patch.object(models, 'memory', return_value=(64.0, 128.0)), patch.object(models, 'gpu', return_value={'limit_gb': 100}), \
             patch.object(admission, 'engines', return_value={}), patch.object(llmshare, 'recent_requests', return_value=[]):
            sample = admission.refresh_sample()
        admission._sample, admission._checked = {}, 0         # another worker reads the published sample
        with patch.object(subprocess, 'Popen', side_effect=AssertionError('unexpected admission probe')), patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([])), \
             patch.object(models, 'gpu', return_value={}), patch.object(dash, 'soc', return_value={}), patch.object(dash, 'sh', return_value=''):
            # On macOS Python 3.9 the monotonic clock starts with the process. The first disk read can be one tick away.
            t('a busy replica takes a fitting request when the shared sample is read, without a host probe',
              _sandbox.until(lambda: admission.fits(C2, 5000, 5000) and admission.host_sample() == sample, 2))
            peer, mac = peers.report()['memory'], dash.mac()
            t('the dashboard and the peer use admission’s memory reading and timestamp',
              peer == dict(at=mac['memory_at'], total=mac['total'], used=mac['used']) and peer['at'] == sample['at'])
            stale_at = time.time() - 10
            llmshare._write(admission.SAMPLE, dict(sample, at=stale_at)); admission._checked = 0
            t('a stale reading leaves idle replicas usable and busy siblings waiting for memory',
              admission.fits(C2, 0, 5000) and not admission.fits(C2, 5000, 5000)
              and 'current memory sample' in admission.why_waiting([C2], {C2: 5000}, 5000) and peers.report()['memory'] is None)
            t('the dashboard keeps the timestamp of the last reading when the sampler is late', dash.mac()['memory_at'] == stale_at)
    admission._budgets.clear()

def test_shared_headroom(box):
    from concurrent.futures import ThreadPoolExecutor
    from unittest.mock import patch
    from localmodels import admission, llmshare as L
    rows = [row(B), row(C2)]
    sampled = time.time() - 1
    sample = dict(at=sampled, total=32, used=23)
    with patch.object(L, 'SLOTS', os.path.join(box, 'headroom-slots')), patch.object(L, 'listed', return_value=rows), \
            patch.object(L, 'parallel_of', return_value=3), patch.object(admission, 'host_sample', return_value=sample), \
            patch.object(admission, 'budget', return_value=10000), patch.object(admission, 'headroom', return_value=8), \
            patch.object(admission, 'per_token', return_value=2**20):
        first = [L._take_slot(copy, 1) for copy in (B, C2)]
        try:
            with ThreadPoolExecutor(2) as pool:
                takes = list(pool.map(lambda c: L._take_fitting([c], 700, admission.fits), (B, C2)))
            try:
                t('busy replicas share one host reservation against a memory sample', sum(h is not None for h, _ in takes) == 1)
                sample['at'] = time.time() + 1
                t('a subsequent memory measurement does not charge an earlier reservation twice', admission.fits(B, 1, 700))
            finally:
                for h, _ in takes:
                    if h: L._release(h)
            sample['at'] = sampled
            t('returning a slot also returns its outstanding host reservation', admission.fits(C2, 1, 700))
        finally:
            for h in first: L._release(h)


def test_busy_slots(box):
    print('busy slots: readers that test the same locks at once count only the slots requests hold')
    import fcntl, threading
    d = os.path.join(llmshare.SLOTS, 'busy-test'); os.makedirs(d)
    for i in range(12): open(os.path.join(d, f'slot-{i}.lock'), 'a').close()
    held = [open(os.path.join(d, f'slot-{i}.lock'), 'a+') for i in (0, 4, 11)]
    for h in held: fcntl.flock(h, fcntl.LOCK_EX | fcntl.LOCK_NB)
    seen, errors, go = [], [], threading.Barrier(3)
    def read():
        try:
            go.wait()
            for _ in range(400): seen.append(llmshare.busy_slots().get('busy-test', 0))
        except Exception as e: errors.append(repr(e))
    readers = [threading.Thread(target=read) for _ in range(3)]
    for r in readers: r.start()
    for r in readers: r.join()
    t('three readers at once count the 3 held slots and no more', len(seen) == 1200 and set(seen) == {3} and not errors,
      f'counted {sorted(set(seen))} in {len(seen)} reads; errors {errors[:2]}')
    for h in held: h.close()
    t('a slot is free again once its holder lets go', 'busy-test' not in llmshare.busy_slots())
    shutil.rmtree(d)


def test_listing(box):
    print('the model listing: lms ps --json, the text table, a slow or failed read')
    import stat
    from localmodels import llmshare as L
    script, data = os.path.join(box, 'lms'), os.path.join(box, 'ps.out')
    hang, fail = os.path.join(box, 'ps.hang'), os.path.join(box, 'ps.fail')
    open(script, 'w').write(f'#!/bin/sh\n[ -f "{hang}" ] && exec /bin/sleep 30\n[ -f "{fail}" ] && exit 1\nexec /bin/cat "{data}"\n')
    os.chmod(script, stat.S_IRWXU)
    real = L.LMS, L.PS_TIMEOUT, dict(L._ps)
    L.LMS = script
    L._ps.update(at=0.0, rows=[], ok=False, good_at=0.0, tried=0.0)
    js = [dict(identifier=B, modelKey=B, status='processingPrompt', sizeBytes=40 * 2**30, contextLength=65536, parallel=4, queued=1, type='llm'),
          dict(identifier=C2, modelKey=B, status='idle', sizeBytes=40 * 2**30, contextLength=65536, parallel=4, queued=0, type='llm')]
    open(data, 'w').write(json.dumps(js))
    rows = L.loaded(fresh=True, force=True)
    t('JSON: every instance listed whatever its status, with its slots', [r['id'] for r in rows] == [B, C2] and rows[0]['state'] == 'PROCESSINGPROMPT' and rows[0]['parallel'] == 4
      and L.read_ok() and L.copies(B) == [B, C2] and L.at_once(B) == 8, rows)
    from localmodels import dash
    open(data, 'w').write(json.dumps([dict(js[0], queued=0), js[1]]))
    w_pp = L.swap_blockers([B], note=False)
    t('swap_blockers catches processingPrompt (prompt processing outside the gateway)',
      bool(w_pp) and 'processingprompt' in w_pp[0], w_pp)
    fam_pp = dash.families([dict(r, busy=0) for r in L.loaded(fresh=True, force=True)])[0]
    t('dash.family_words treats processingPrompt as active',
      '(generating,' in dash.family_words(fam_pp), dash.family_words(fam_pp))
    t('dash.family_words reports loading and queued-only chat instances accurately',
      '(loading,' in dash.family_words(dict(id=B, kind='llm', busy=0, at_once=4, size=40.0, copies=[dict(id=B, state='LOADING', queued=1, size='40 GB')]))
      and '(queued,' in dash.family_words(dict(id=B, kind='llm', busy=0, at_once=4, size=40.0, copies=[dict(id=B, state='IDLE', queued=2, size='40 GB')])),
      (dash.family_words(dict(id=B, kind='llm', busy=0, at_once=4, size=40.0, copies=[dict(id=B, state='LOADING', queued=1, size='40 GB')])),
       dash.family_words(dict(id=B, kind='llm', busy=0, at_once=4, size=40.0, copies=[dict(id=B, state='IDLE', queued=2, size='40 GB')]))))
    c_load = dict(id=B, kind='llm', state='LOADING', queued=1, busy=0, parallel=4, size='40 GB')
    c_emb = dict(id='embed/test', type='embedding', state='COMPUTING', queued=0, busy=0, parallel=1, size='84 MB')
    snap_base = dict(lmstudio=dict(server='on', models=[c_load, c_emb], families=[
        dict(id=B, kind='llm', busy=0, at_once=4, size=40.0, copies=[c_load]),
        dict(id='embed/test', kind='embedding', busy=0, at_once=0, size=0.1, copies=[c_emb]),
    ]), door=dict(up=True, port=1235, stale=False), users=[], last_hour={}, top=[], time='00:00:00',
       mac=dict(used=40.0, total=128.0, free=88.0, load=[1.0]))
    shown = dash.show(snap_base, 100, 30)
    t('dash.show keeps loading and embedding computing states distinct from generating',
      'loading' in shown and 'computing' in shown and 'generating' not in shown, shown)
    from unittest.mock import patch as _patch
    dash._cache.pop('own', None); dash._cache.pop('direct', None)
    with _patch.object(dash, 'lmstudio', return_value=dict(models=[dict(id='embed/test', type='embedding', state='COMPUTING', queued=0), dict(id=B, type='llm', state='IDLE', queued=2)])), \
         _patch.object(L, 'leases', return_value=[]), _patch.object(L, 'inflight', return_value=[]), \
         _patch.object(dash.whois, 'clients_of', return_value={}), _patch.object(dash.claims, 'current', return_value=[]):
        dash.users(shown=False)
        if 'own' in dash._cache: dash._cache['own'] = (time.time() - 10, None)
        u_none = dash.users(shown=False)
    dash._cache.pop('own', None)
    t('dash.users does not attribute LM Studio chat to embedding activity or queued-only idle models',
      not any(r.get('app') == 'LM Studio' for r in u_none), u_none)
    with _patch.object(dash, 'lmstudio', return_value=dict(models=[dict(id=B, type='llm', state='PROCESSINGPROMPT', queued=0)])), \
         _patch.object(L, 'leases', return_value=[]), _patch.object(L, 'inflight', return_value=[]), \
         _patch.object(dash.whois, 'clients_of', return_value={}), _patch.object(dash.claims, 'current', return_value=[]):
        dash.users(shown=False)
        if 'own' in dash._cache: dash._cache['own'] = (time.time() - 10, None)
        u_pp = dash.users(shown=False)
    dash._cache.pop('own', None); dash._cache.pop('direct', None)
    t('dash.users attributes LM Studio chat when a chat model is processing a prompt outside the gateway',
      any(r.get('app') == 'LM Studio' and r.get('models') == [B] for r in u_pp), u_pp)
    open(data, 'w').write(json.dumps([dict(js[0], status='idle', queued=2), js[1]]))
    w_q = L.swap_blockers([B], note=False)
    t('swap_blockers catches queued work even while status is idle',
      bool(w_q) and 'queued' in w_q[0], w_q)
    open(data, 'w').write(json.dumps([dict(js[0], status='generating', queued=0), js[1]]))
    w_gen = L.swap_blockers([B], note=False)
    t('swap_blockers still names generating when status is generating',
      bool(w_gen) and 'is generating now' in w_gen[0], w_gen)
    open(data, 'w').write(json.dumps([dict(js[0], status='loading', queued=0), js[1]]))
    w_load = L.swap_blockers([B], note=False)
    t('swap_blockers does not treat idle or loading with no queued work as busy',
      w_load == [], w_load)
    open(data, 'w').write(json.dumps([dict(js[0], status='computing', queued=0), js[1]]))
    w_other = L.swap_blockers([B], note=False)
    t('swap_blockers catches any other non-idle/non-loading engine status',
      bool(w_other) and 'busy (computing)' in w_other[0], w_other)
    open(data, 'w').write(json.dumps(js))
    L.loaded(fresh=True, force=True)
    real_api = L.api_models
    try:
        open(data, 'w').write(json.dumps(js[:1]))                      # a partial listing under load: only the first instance
        L.api_models = lambda timeout=3: {B: 65536, C2: 65536}           # ...while LM Studio's server still holds both
        part = L.loaded(fresh=True, force=True)
        t('a partial lms ps never takes slots away: an instance LM Studio still lists keeps its place', [r['id'] for r in part] == [B, C2], part)
        L.api_models = lambda timeout=3: {B: 65536}                      # the server agrees it is gone: it goes at once
        gone = L.loaded(fresh=True, force=True)
        t('an instance the server no longer lists drops at once', [r['id'] for r in gone] == [B], gone)
        open(data, 'w').write(json.dumps(js))
        L.loaded(fresh=True, force=True)
    finally: L.api_models = real_api
    open(data, 'w').write('IDENTIFIER   MODEL   STATUS   SIZE   CONTEXT   PARALLEL   LOAD CONFIG   DEVICE   TTL\n'
                          f'{B}   {B}   PROCESSINGPROMPT   37.75 GB   65536   4   LM Studio   Local\n{C2}   {B}   IDLE   37.75 GB   65536   4   LM Studio   Local\n')
    rows = L.loaded(fresh=True, force=True)
    t('the text table (an older lms): the same, any upper-case status kept', [r['id'] for r in rows] == [B, C2] and rows[0]['parallel'] == 4 and L.read_ok(), rows)
    open(hang, 'w').close()
    L.PS_TIMEOUT = 1
    t0 = time.monotonic(); rows = L.loaded(fresh=True, force=True)
    t('a listing that hangs: the last good one stands, marked unsure', [r['id'] for r in rows] == [B, C2] and not L.read_ok() and L.listing_age() < 60 and time.monotonic() - t0 < 5)
    L.PS_TIMEOUT = real[1]
    os.remove(hang); open(fail, 'w').close()
    rows = L.loaded(fresh=True, force=True)
    t('a listing that fails: the same', [r['id'] for r in rows] == [B, C2] and not L.read_ok())
    os.remove(fail); open(data, 'w').write(json.dumps(js[:1]))
    rows = L.loaded(fresh=True, force=True)
    t('a good listing again: taken', [r['id'] for r in rows] == [B] and L.read_ok())
    from unittest.mock import patch
    with patch.object(L, '_lms_ps', side_effect=AssertionError('unexpected model probe')):
        t('between looks nobody waits: a thread that is not asking for a fresh look gets the cache at once', L.loaded() == rows)
    L.LMS, L.PS_TIMEOUT = real[0], real[1]; L._ps.update(real[2])


def test_paused_swap(box):
    print('a swap while a run is paused: its leases do not hold the model, its answering requests do')
    from localmodels import llmshare as L, maint, models, peers, runs
    client = subprocess.Popen(['/bin/sleep', '60'])
    pid, now = client.pid, time.time()
    for d in (L.LEASES, L.INFLIGHT): shutil.rmtree(d, ignore_errors=True); os.makedirs(d)

    def lease(name, **k):
        L._write(os.path.join(L.LEASES, name + '.json'), dict(dict(v=2, project='survey', pid=pid, models=[B], kind='batch', since=now, beat=time.time()), **k))

    def mark(n, **k):
        L._write(os.path.join(L.INFLIGHT, f'{os.getpid()}-{n}.json'), dict(dict(hub_pid=os.getpid(), pid=pid, project='survey', model=B, kind='batch', run='r1',
                                                                              state='paused', since=now, t0=now), **k))

    def seen(run, at=None, **k): return dict(dict(model=B, run=run, run_id=None, sessions=[], at=at or time.time()), **k)
    blockers = lambda: L.swap_blockers([B], note=False)
    slots = {}
    try:
        with patch.object(L, 'loaded', _sandbox.listing(lambda fresh=False, force=False: [row(B), row(C2)])), patch.object(L, 'busy_slots', lambda: dict(slots)), \
                patch.object(L, 'read_ok', lambda: True):
            lease('own'); lease('hub', via='hub', hub_pid=os.getpid(), lately=[seen('r1')]); mark(1); mark(2)
            t('not paused: the run refuses the swap, whatever its marks say', 'survey' in ' '.join(blockers()), blockers())
            runs.pause('survey', 'r1')
            t('paused, every request held at the gateway: its own lease and the hub lease let the swap go', blockers() == [], blockers())
            mark(1, state='answering', copy=B)
            t('a request of it still answering here holds the swap, and the words say it is paused and finishing',
              len(blockers()) == 1 and 'is paused, with 1 request still finishing on' in blockers()[0], blockers())
            mark(1, state='answering', copy=f'{B} on peer-a')
            t('one answering on a peer does not', blockers() == [], blockers())
            mark(1); slots[L._safe(B)] = 1
            t('a slot in use on the model still holds it, whoever uses it', blockers() and 'slot' in blockers()[0], blockers())
            slots.clear()
            mark(3, run='r2', state='queued')
            t('a request of another run by the same program holds the swap', 'a batch in the survey project' in ' '.join(blockers()) and 'paused' not in ' '.join(blockers()), blockers())
            os.remove(os.path.join(L.INFLIGHT, f'{os.getpid()}-3.json'))
            lease('hub', via='hub', hub_pid=os.getpid(), lately=[seen('r1'), seen('r2')])
            t('...and so does another run between two requests', bool(blockers()), blockers())
            lease('hub', via='hub', hub_pid=os.getpid(), lately=[seen('r1'), seen('r2', at=now - L.STALE - 5)])
            t('...until its last request is as old as a lease may be', blockers() == [], blockers())
            for n in (1, 2): os.remove(os.path.join(L.INFLIGHT, f'{os.getpid()}-{n}.json'))
            t('a paused run whose client waits to ask again (no request now) lets the swap go', blockers() == [], blockers())
            os.remove(os.path.join(L.LEASES, 'hub.json'))
            t('a lease that nothing ties to the paused run holds the swap', bool(blockers()), blockers())
            runs.resume('survey'); runs.pause('survey')
            t('a whole project paused: each of its leases lets the swap go', blockers() == [], blockers())
            lease('other', project='atlas')
            t('another project still holds it', len(blockers()) == 1 and 'atlas' in blockers()[0], blockers())
            os.remove(os.path.join(L.LEASES, 'other.json')); runs.resume('survey')
            t('resumed: it holds the swap again', bool(blockers()), blockers())

            lease('hub', via='hub', hub_pid=os.getpid(), lately=[seen(None, sessions=['ses-1'])]); mark(1, run=None, session='ses-1')
            runs.pause_session('ses-1', 'codex')
            t('a paused coding session lets the swap go', blockers() == [], blockers())
            lease('hub', via='hub', hub_pid=os.getpid(), lately=[seen('durable')])
            t('...but not a durable batch it submitted, which keeps its own control', bool(blockers()), blockers())
            runs.resume_session('ses-1')

            lease('hub', via='hub', hub_pid=os.getpid(), lately=[seen('r1')]); mark(1); runs.pause('survey', 'r1')
            with patch.object(peers, 'view', return_value=[]):
                t('the model unloaded is named, with who needs it back', L.paused_words([B]) == f'paused: a batch in the survey project uses {B}, so resume it after {B} is loaded again', L.paused_words([B]))
            with patch.object(peers, 'view', return_value=[dict(name='peer-a', families={B: dict(match=True)})]):
                t('...and which peer answers it meanwhile', L.paused_words([B]).endswith(f'(resumed before that, only peer-a answers it)'), L.paused_words([B]))
            t('nothing paused on another model: no words', L.paused_words(['other/model']) == '', L.paused_words(['other/model']))
            other_ = 'other/model'
            with patch.object(peers, 'view', return_value=[dict(name='peer-a', families={B: dict(match=True)})]):
                lease('more', since=now + 1, via='hub', hub_pid=os.getpid(), models=[other_], lately=[seen('r1', model=other_)])
                words = L.paused_words([B, other_])
                t('two models of one paused program: both are named, whichever lease holds each, and no peer that has only one of them',
                  f'uses {other_}, {B},' in words and 'peer-a' not in words, words)
                os.remove(os.path.join(L.LEASES, 'more.json'))
            for f in os.listdir(L.INFLIGHT): os.remove(os.path.join(L.INFLIGHT, f))
            lease('hub', via='hub', hub_pid=os.getpid(), models=[other_], lately=[seen('r1', model=other_)])
            t("a paused run on another model does not release the program's own lease on this one", bool(blockers()), blockers())
            t('...nor when both models would go', 'survey' in ' '.join(L.swap_blockers([B, other_], note=False)), L.swap_blockers([B, other_], note=False))
            lease('hub', via='hub', hub_pid=os.getpid(), models=[B, other_], lately=[seen('r1'), seen('r2', model=other_)])
            t('...and a run that is not paused on another model does not hold this one', blockers() == [], blockers())
            lease('hub', project='atlas', pid=os.getppid(), client=0, via='hub', hub_pid=os.getpid(), lately=[]); mark(1, pid=0)
            t("a paused request of a client the gateway cannot name says nothing of a named program's lease",
              any('survey' in w for w in blockers()), blockers())
            os.remove(os.path.join(L.LEASES, 'own.json')); lease('hub', pid=os.getppid(), client=0, via='hub', hub_pid=os.getpid(), lately=[])
            t("...and stands for its own hub lease, held under the gateway's pid", blockers() == [], blockers())

            # A request that ends between the two reads: its mark was there at the first, or its lease names it at the second.
            lease('own'); lease('hub', via='hub', hub_pid=os.getpid(), lately=[seen('r1')]); mark(1); mark(2, run='r2', state='answering', copy=f'{B} on peer-a')
            real_marks, real_leases = L.inflight, L.leases
            def ends():
                lease('hub', via='hub', hub_pid=os.getpid(), lately=[seen('r1'), seen('r2')])
                try: os.remove(os.path.join(L.INFLIGHT, f'{os.getpid()}-2.json'))
                except FileNotFoundError: pass
            def then_ends(read):
                got = read(); ends(); return got
            with patch.object(L, 'inflight', lambda: then_ends(real_marks)), patch.object(L, 'leases', lambda: then_ends(real_leases)):
                t('a request of a run not paused that ends as the swap is checked still holds it', bool(blockers()), blockers())
            lease('hub', via='hub', hub_pid=os.getpid(), lately=[seen('r1')]); mark(1)
            t('switched off: the unload waits for requests answering, never for those a pause holds', maint.in_flight() == []
              and len(maint.in_flight([dict(state='paused'), dict(state='answering'), dict(state='queued')])) == 2, maint.in_flight())

        here, other = [B, C2], 'other/model'
        def load(key, ident, context, parallel): here.append(ident); return True, 'ok'
        with patch.object(L, 'loaded', _sandbox.listing(lambda fresh=False, force=False: [dict(row(i), key=L.family(i)) for i in here])), patch.object(L, 'busy_slots', lambda: {}), patch.object(L, 'read_ok', lambda: True), \
                patch.object(models, 'unload', lambda i: (here.remove(i), (True, ''))[1]), patch.object(models, 'load', load), patch.object(models, '_listed', lambda: set(here)), \
                patch.object(models, 'on_disk', lambda k, disk=None: dict(key=k, size_gb=10)), patch.object(models, '_gpu_fit', lambda *a, **k: ''), \
                patch.object(models, 'ensure_server', lambda *a, **k: True), patch.object(recycle, 'oldest_first', lambda rows, i: None), \
                patch.object(L, 'settings', lambda: dict(families={B: dict(key=B, copies=2, context=65536, parallel=4)})), patch.object(peers, 'view', return_value=[]):
            runs.resume('survey')
            code, words = models.use(other)
            t('a switch while the run is not paused is refused, and the words say a pause would do', code == 3 and here == [B, C2] and words.endswith('Try again when it is done or paused.'), (code, words))
            runs.pause('survey', 'r1')
            code, words = models.use(other)
            t('the same switch once it is paused: made, and the words say what the run needs back', code == 0 and here == [other] and 'loaded' in words and f'resume it after {B}' in words, (code, words, here))
    finally:
        runs.resume('survey'); runs.resume_session('ses-1')
        client.kill(); client.wait()
        for d in (L.LEASES, L.INFLIGHT): shutil.rmtree(d, ignore_errors=True)


def test_unload(box):
    print("unloading one instance: by its exact id through LM Studio's REST API; the command only where that API is missing")
    import http.server, threading
    from localmodels import llmshare as L, models

    class Fake(http.server.BaseHTTPRequestHandler):
        mode, ids, seen = 'exact', [C2, B], []                # LM Studio lists the second replica first (seen on this hardware)

        def log_message(self, *a): pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])) or b'{}')
            Fake.seen.append((self.path, body.get('instance_id')))
            if self.path != '/api/v1/models/unload' or Fake.mode == 'missing':      # an LM Studio without the API answers 200 with an error
                out, code = dict(error=f'Unexpected endpoint or method. (POST {self.path})'), 200
            else:
                i = body.get('instance_id')
                hit = next((x for x in Fake.ids if L.family(x) == i), None) if Fake.mode == 'by key' else (i if i in Fake.ids else None)
                if hit: Fake.ids.remove(hit); out, code = dict(instance_id=i), 200
                else: out, code = dict(error=dict(type='model_not_found', message=f'no instance {i}')), 404
            data = json.dumps(out).encode()
            self.send_response(code); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(data)))
            self.end_headers(); self.wfile.write(data)
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Fake); threading.Thread(target=srv.serve_forever, daemon=True).start()
    real, cmd = (L.LMSTUDIO, L.api_models, models._lms), []
    L.LMSTUDIO = f'http://127.0.0.1:{srv.server_address[1]}'
    L.api_models = lambda timeout=3: {i: 65536 for i in Fake.ids}
    models._lms = lambda *a, **k: (cmd.append(a), (True, 'ok'))[1]
    try:
        ok_, words = models.unload(B)
        t('by its exact id through the REST API: the first replica goes, the second stays, no command run',
          ok_ and Fake.seen[-1] == ('/api/v1/models/unload', B) and Fake.ids == [C2] and not cmd, (Fake.seen, Fake.ids, cmd))
        ok_, words = models.unload(B)
        t('an instance that is not loaded: said so, and the command is not tried', not ok_ and 'not loaded' in words and not cmd, (words, cmd))
        Fake.ids[:] = [C2, B]; Fake.mode = 'by key'
        ok_, words, gone = models.unload_exactly(B, wait=2)
        t('a server that resolves the name by model key takes the first in its list: seen at once (the second replica went)', gone == [C2] and B in Fake.ids, (gone, Fake.ids))
        Fake.ids[:] = [C2, B]; Fake.mode = 'missing'
        ok_, words = models.unload(B)
        t('an LM Studio without the REST API: the command, as before', cmd == [('unload', B)], cmd)
    finally:
        L.LMSTUDIO, L.api_models, models._lms = real; srv.shutdown(); srv.server_close()


def test_server_probe(box):
    print("LM Studio's server is started only when a connection is refused")
    import http.server, threading
    from localmodels import llmshare as L, models
    class Slow(http.server.BaseHTTPRequestHandler):
        delay = 0.0
        def log_message(self, *a): pass
        def do_GET(self):
            time.sleep(Slow.delay); self.send_response(200); self.send_header('Content-Length', '2'); self.end_headers(); self.wfile.write(b'[]')
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Slow); threading.Thread(target=srv.serve_forever, daemon=True).start()
    script, log = os.path.join(box, 'lms-probe'), os.path.join(box, 'lms-probe.log')
    open(script, 'w').write(f'#!/bin/sh\necho "$@" >> {log}\n'); os.chmod(script, stat.S_IRWXU)
    calls = lambda: [x for x in open(log).read().split('\n') if x] if os.path.exists(log) else []
    real = L.LMSTUDIO, L.LMS, time.sleep
    L.LMS, L.LMSTUDIO = script, f'http://127.0.0.1:{srv.server_address[1]}'
    t('the server answers: no start', models.ensure_server() and not calls())
    Slow.delay = 4.0
    t('the server is slow (busy): no start', models.ensure_server() and not calls())
    Slow.delay = 0.0; srv.shutdown(); port = srv.server_address[1]; srv.server_close()
    L.LMSTUDIO = f'http://127.0.0.1:{port}'
    time.sleep = lambda s: None
    try: up = models.ensure_server()
    finally: time.sleep = real[2]
    t('the connection is refused: one start, and the truth that it is still down', not up and calls() == ['server start'], calls())
    L.LMSTUDIO, L.LMS = real[0], real[1]


def test_keep(box):
    print('the keeper in the sandbox: missing copies, the recycle, a crash during a recycle')
    from localmodels import llmshare as L, models
    real = L.loaded, L.api_models, L.busy_slots, L.settings, models.load, models.unload, models._lms, models.free_gb, models.ensure_server, crashes.MISS, L.SWAP_LOCK, L.read_ok, models.gpu
    L.read_ok = lambda: True
    fam = {B: dict(key=B, copies=2, context=65536, parallel=4, recycle=dict(tokens=800000, soft=560000, before_batch=0.5))}
    L.settings = lambda: dict(families=fam, batch_at_once=8, headroom_gb=8)
    L.SWAP_LOCK = os.path.join(box, 'swap.lock'); crashes.MISS = 0.3
    listings, api, busy = [[row(B), row(C2)]], {'ids': {B: 65536, C2: 65536}}, {'held': {}}
    L.loaded = _sandbox.listing(lambda fresh=False, force=False: list(listings[-1] if len(listings) == 1 else listings.pop(0)))
    L.api_models = lambda timeout=3: api['ids']
    L.busy_slots = lambda: dict(busy['held'])
    loads, unloads = [], []
    def fake_load(key, ident, context, parallel):          # a pretend LM Studio: what is loaded and unloaded shows in its listing
        loads.append(ident); crashes.loaded_now([ident]); api['ids'] = dict(api['ids'], **{ident: 65536}); return True, 'ok'

    def fake_unload(ident, takes=None):                    # takes: the instance LM Studio unloads instead (a name resolved by model key)
        unloads.append(ident); api['ids'] = {k: v for k, v in api['ids'].items() if k != (takes or ident)}; return True, ''
    models.load, models.unload = fake_load, fake_unload
    models._lms, models.free_gb, models.gpu, models.ensure_server = (lambda *a, **k: (True, '')), (lambda: 100.0), big_gpu, (lambda *a, **k: True)
    reset(time.time() - 3600)
    t('a whole listing: nothing to do', models.keep() == [] and not loads)
    listings[:] = [[row(B)]]; busy['held'] = {L._safe(C2): 1}
    models.keep(); time.sleep(0.4); models.keep()
    t('copy 2 missing from the listing but a request runs on it: no load', not loads)
    busy['held'] = {}
    models.keep(); time.sleep(0.4); models.keep()
    t("copy 2 missing but LM Studio's own server lists it: no load", not loads)
    api['ids'] = {B: 65536}
    w1 = models.keep(); time.sleep(0.4); w2 = models.keep()
    t('copy 2 gone for sure, two looks apart: loaded once', loads == [C2] and any('loaded' in w for w in w2), (loads, w1, w2))
    listings[:] = [[row(B), row(C2)]]; api['ids'] = {B: 65536, C2: 65536}; loads.clear()
    reset(time.time() - 3 * 3600); served(C2, 130)             # past the band, idle
    with crashes._state() as st:
        st['down'] = {'other/model': dict(crashed=time.time() - 60, models=['other/model'], state='left down', since=time.time())}
        st['seen']['other/model'] = dict(key='other/model', loaded=False, at=time.time())
    words = models.keep()
    t('a copy past its band and idle is recycled even when another family is left down', unloads == [C2] and loads == [C2] and recycle.job() is None and any('recycled' in w for w in words), (unloads, loads, words))
    t('its count starts again', crashes._read(fresh=True)['seen'][C2]['since'] > time.time() - 5)
    unloads.clear(); loads.clear(); reset(time.time() - 3 * 3600); served(C2, 130)
    with crashes._state() as st: st['down'] = {B: dict(crashed=time.time() - 10, models=[B], state='loading again', keeper=True)}
    listings[:] = [[row(C2)]]
    words = models.keep()
    t('a family down after a crash: its reload first, no recycle in the same pass', loads == [B] and not unloads and recycle.job() is None, (loads, unloads, words))

    with crashes._state() as st: st['down'] = {}
    unloads.clear(); loads.clear(); reset(time.time() - 3 * 3600); served(B, 130)          # copy 1 past the band, idle
    listings[:] = [[row(B), row(C2)]]; api['ids'] = {B: 65536, C2: 65536}
    models.unload = lambda ident: fake_unload(ident, takes=C2)                           # LM Studio takes copy 2 instead
    counted = lambda: len([r for r in crashes.records(1) if r.get('event') in ('crash', 'recycled')])
    n0 = counted(); words = models.keep()
    rec = [r for r in crashes.records(1) if r.get('event') == 'recycle given up']
    t('an unload that took the other replica: that one is loaded again at once, the drained one keeps serving, the recycle is tried later',
      unloads == [B] and loads == [C2] and recycle.job() is None and set(api['ids']) == {B, C2} and crashes._read(fresh=True)['recycle']['retry_after'] > time.time()
      and rec and f'unloaded {C2} when asked to unload {B}' in rec[-1].get('why', ''), (unloads, loads, words, rec[-1:]))
    t('...counted neither as a crash nor as a recycle', counted() == n0, (n0, counted()))
    models.unload = fake_unload

    unloads.clear(); loads.clear(); reset(time.time() - 3 * 3600); served(B, 130)          # copy 1 due, but copy 2 is the older instance
    listings[:] = [[row(C2), row(B)]]; api['ids'] = {C2: 65536, B: 65536}
    words = models.keep()
    rec = [r for r in crashes.records(1) if r.get('event') == 'recycled']
    t("copy 1 due while copy 2 is older (LM Studio unloads the oldest by copy 1's name): copy 2 is recycled first, and says why",
      unloads == [C2] and loads == [C2] and rec and rec[-1]['model'] == C2 and 'so that ' + B + ' becomes the oldest' in (rec[-1].get('why') or ''), (unloads, words))
    with crashes._state() as st: st['recycle']['last'][B] = time.time() - 200
    unloads.clear(); loads.clear(); listings[:] = [[row(B), row(C2)]]
    words = models.keep()
    t('then copy 1, now the oldest: its own recycle unloads it', unloads == [B] and loads == [B] and recycle.job() is None, (unloads, words))

    unloads.clear(); loads.clear(); reset(time.time() - 3 * 3600); served(C2, 130)          # copy 2 draining, then it crashes
    with crashes._state() as st:
        st['recycle']['job'] = dict(copy=C2, family=B, state='draining', since=time.time() - 60, why='test', counts={}, share=1.2)
        st['down'] = {B: dict(crashed=time.time() - 10, models=[C2], state='loading again', keeper=True, gone=True)}
    listings[:] = [[row(B)]]; api['ids'] = {B: 65536}
    n0 = len([r for r in crashes.records(1) if r.get('event') == 'recycled'])
    words = models.keep()
    rec = [r for r in crashes.records(1) if r.get('event') == 'recycle given up']
    t('a copy that crashes while it drains: crash recovery reloads it, and that reload ends the drain (it is fresh)',
      loads == [C2] and recycle.job() is None and rec and 'crashed while draining' in rec[-1].get('why', '') and C2 not in recycle.draining(), (loads, words, rec[-1:]))
    listings[:] = [[row(B), row(C2)]]; api['ids'] = {B: 65536, C2: 65536}
    words = models.keep()
    t('...so it is not unloaded again for the old count, and no recycle is recorded for it',
      not unloads and len([r for r in crashes.records(1) if r.get('event') == 'recycled']) == n0, (unloads, words))
    L.loaded, L.api_models, L.busy_slots, L.settings, models.load, models.unload, models._lms, models.free_gb, models.ensure_server, crashes.MISS, L.SWAP_LOCK, L.read_ok, models.gpu = real
    with crashes._state() as st: st['down'] = {}


def test_embedding(box):
    print('an embedding family: kept loaded from nothing, beside the chat family, through a swap; out of slots, budgets and recycles')
    from localmodels import admission, llmshare as L, maint, models, watchdog
    E = 'text-embedding-made-up-v1'
    real = (L.loaded, L.api_models, L.busy_slots, L.settings, models.load, models.unload, models._lms, models.free_gb, models.ensure_server,
            crashes.MISS, L.SWAP_LOCK, L.read_ok, models._size_of, maint.switched_off, L.swap_blockers, models.downloaded, models.gpu)
    fam = {B: dict(key=B, copies=2, context=65536, parallel=4, recycle=False), E: dict(key=E, kind='embedding', context=2048)}
    L.read_ok, L.settings = (lambda: True), (lambda: dict(families=fam, batch_at_once=8, headroom_gb=8))
    models.downloaded = lambda: [dict(type='llm', modelKey=B, sizeBytes=10 * 2**30), dict(type='embedding', modelKey=E, sizeBytes=84 * 2**20),
                                 dict(type='llm', modelKey='other/model', sizeBytes=10 * 2**30)]
    L.SWAP_LOCK = os.path.join(box, 'swap-embed.lock'); crashes.MISS = 0.3
    erow = lambda: dict(id=E, key=E, state='IDLE', size='0.08 GB', context=2048, parallel=None, type='embedding')
    api, loads, unloads, fail = {'ids': {B: 65536, C2: 65536}}, [], [], {'n': 0}
    L.loaded = _sandbox.listing(lambda fresh=False, force=False: [erow() if i == E else dict(row(i, context=ctx), key=L.family(i))
                                                 for i, ctx in api['ids'].items()])
    L.api_models = lambda timeout=3: dict(api['ids'])
    L.busy_slots, L.swap_blockers = (lambda: {}), (lambda ids, **k: [])
    def fake_load(key, ident, context, parallel):
        if fail['n']: fail['n'] -= 1; return False, 'model not found'
        loads.append(ident); crashes.loaded_now([ident]); api['ids'] = dict(api['ids'], **{ident: context or 2048}); return True, 'ok'
    def fake_unload(ident): unloads.append(ident); api['ids'].pop(ident, None); return True, ''
    models.load, models.unload, models._size_of = fake_load, fake_unload, (lambda key: 0.08)
    models._lms, models.free_gb, models.gpu, models.ensure_server = (lambda *a, **k: (True, '')), (lambda: 100.0), big_gpu, (lambda *a, **k: True)
    ps_ok, L._ps['ok'] = L._ps['ok'], True
    try:
        reset(time.time() - 600)
        with crashes._state() as st: st.pop('embed', None)
        w1 = models.keep(); time.sleep(0.4); w2 = models.keep()
        t('missing beside the chat family: loaded once it is missing for sure (two looks), and nothing else', loads == [E] and any('kept loaded' in w for w in w2), (loads, w1, w2))
        t('the screens: loaded', models.embeddings_view(L.loaded()) == [dict(id=E, key=E, loaded=True, down=None, words=None)], models.embeddings_view(L.loaded()))

        api['ids'] = {}; loads.clear(); reset(time.time() - 600)          # a Mac with nothing loaded at all (a gateway start after a reboot)
        with crashes._state() as st: st['seen'] = {}                        # (nothing was seen loaded: no crash to reload)
        models.keep(); time.sleep(0.4); models.keep()
        t('nothing loaded at all: the embedding family is loaded from nothing, the chat family is not', loads == [E], loads)

        api['ids'] = {B: 65536, C2: 65536}; loads.clear(); reset(time.time() - 600); fail['n'] = 1
        models.keep(); time.sleep(0.4); words = models.keep()
        t('a failed load says so, and waits a minute before the next try', not loads and any('next try in 1 min' in w for w in words)
          and 'load failed' in (models.embeddings_view()[0]['words'] or ''), (words, models.embeddings_view()))
        words = models.keep(); time.sleep(0.4); words += models.keep()
        t('...so the next passes do not try again yet', not loads, (loads, words))
        with crashes._state() as st: st['embed'][E]['next'] = 0.0
        models.keep(); time.sleep(0.4); models.keep()
        t('...then it is tried again and loaded, and the failure is cleared', loads == [E] and not models.embed_state(E).get('words'), (loads, models.embed_state(E)))

        api['ids'] = {B: 65536, E: 2048}; loads.clear(); unloads.clear()
        L._ps['ok'] = True
        want, drop = models.plan(B)
        code, words = models.use(B)
        t('`localmodels use` of the chat family leaves the embedding model loaded', E not in drop and E not in unloads and E in api['ids'] and code == 0, (drop, unloads, words))
        api['ids'] = {B: 65536, C2: 65536}; loads.clear(); unloads.clear()
        code, words = models.use(E)
        t('`localmodels use` of the embedding family loads it and unloads nothing', code == 0 and loads == [E] and not unloads, (code, words, loads, unloads))
        O = 'other/model'; api['ids'] = {B: 65536, C2: 65536, E: 2048}; unloads.clear(); loads.clear()
        code, words = models.use(O, context=8192)
        t('a swap to another model unloads the chat family, never the embedding family', code == 0 and set(unloads) == {B, C2} and E in api['ids'], (unloads, api['ids']))
        api['ids'][B] = 65536
        from unittest.mock import patch
        with patch.object(models, 'unload', return_value=(False, 'busy')):
            code, words = models.use(O, context=8192)
        t('a failed removal is reported even if the target is already loaded', code == 1 and B in words, (code, words))
        with patch.object(models, 'ensure_server', return_value=False):
            code, words = models.use(O, context=8192)
        t('a swap cannot succeed if the server did not restart', code == 1 and 'server' in words)

        api['ids'] = {B: 65536, C2: 65536, E: 2048}; loads.clear(); reset(time.time() - 600); models.keep()   # seen loaded
        n0 = len([r for r in crashes.records(1) if r.get('event') == 'crash' and r.get('family') == E])
        api['ids'].pop(E)                                       # ejected in LM Studio's window, or its engine died: no unload line
        models.keep(); time.sleep(0.4); words = models.keep(); time.sleep(0.4); words += models.keep()
        t('ejected or crashed: recorded as a crash of its family and loaded again', loads == [E] and E in api['ids']
          and len([r for r in crashes.records(1) if r.get('event') == 'crash' and r.get('family') == E]) == n0 + 1, (loads, words))
        with crashes._state() as st: st['down'] = {E: dict(crashed=time.time() - 10, models=[E], state='loading again')}
        crashes.swapped(B)
        t('a swap does not cancel the embedding family\'s crash reload', E in (crashes._read(fresh=True).get('down') or {}))
        with crashes._state() as st: st['down'] = {}

        maint.switched_off = lambda: dict(at=time.time(), unloaded=True)
        api['ids'] = {}; loads.clear(); models.keep(); time.sleep(0.4); models.keep()
        t('switched off: it is not loaded', not loads, loads)
        maint.switched_off = real[13]

        api['ids'] = {B: 65536, C2: 65536, E: 2048}
        rows = L.loaded()
        t('at_once counts the chat family only', L.chat_rows(rows) == [row(B), row(C2)] and L.at_once() == 8, (L.chat_rows(rows), L.at_once()))
        mem = (128.0, 22.0, 107.5)
        t('the chat instances\' admission budgets do not shrink beside an embedding model, which has none',
          admission.default_budget(B, rows, mem) == admission.default_budget(B, [row(B), row(C2)], mem) and admission.budget(E) == 0,
          (admission.default_budget(B, rows, mem), admission.default_budget(B, [row(B), row(C2)], mem)))
        t('no recycle and no watchdog for it', recycle.thresholds(fam[E]) is None and watchdog.thresholds(fam[E]) is None)
        models.free_gb = lambda: 0.5
        low = models.room_for(fam[E], 0.08, 8)
        models.free_gb = lambda: 2.0
        t('its load waits for its weights and 1 GiB free, never for headroom_gb', low and 'embedding model needs 1.1 GiB' in low and models.room_for(fam[E], 0.08, 8) is None, low)
        g = models.gpu
        models.gpu = lambda: dict(limit_gb=39.0, total_gb=48.0)
        dedicated = dict(fam[B], load_at_start=True)
        t('on a dedicated Mac the embedding model costs the chat family its weights only, not another KV_ROOM',
          models.room_for(dedicated, 35.2, 4, [dict(row(B), size='0 GB'), erow()]) is None
          and models.room_for(dedicated, 35.2, 4, [dict(row(B), size='0 GB'), dict(row(C2), size='0.08 GB')]) is not None)
        models.gpu = g

        args = []
        models._lms = lambda *a, **k: (args.append(a), (True, 'ok'))[1]
        models.load = real[4]
        models.load(E, E, 32768, 4)
        t('its load passes its own context and no --parallel (not a chat model\'s 32,768 and 4)', args and '-c' in args[0] and args[0][args[0].index('-c') + 1] == '2048'
          and '--parallel' not in args[0], args)
    finally:
        (L.loaded, L.api_models, L.busy_slots, L.settings, models.load, models.unload, models._lms, models.free_gb, models.ensure_server,
         crashes.MISS, L.SWAP_LOCK, L.read_ok, models._size_of, maint.switched_off, L.swap_blockers, models.downloaded, models.gpu) = real
        L._ps['ok'] = ps_ok
        with crashes._state() as st: st['down'] = {}; st.pop('embed', None)


def test_recycle_resumed(box):
    print('a recycle cut between its unload and its load (the gateway stopped): resumed with the load, not another unload')
    from localmodels import llmshare as L, models
    real = L.api_models, L.loaded, L.read_ok, models.load, models.unload, models.ensure_server, L.settings
    api, loads, unloads = {'ids': {B: 65536}}, [], []
    L.api_models = lambda timeout=3: dict(api['ids'])
    L.loaded = _sandbox.listing(lambda fresh=False, force=False: [row(i) for i in api['ids']])
    L.read_ok = lambda: True
    L.settings = lambda: dict(families={B: dict(key=B, copies=2, context=65536, parallel=4)}, batch_at_once=8, headroom_gb=8)
    models.load = lambda key, ident, context, parallel: (loads.append(ident), api['ids'].update({ident: context}), (True, 'ok'))[2]
    models.unload = lambda ident: (unloads.append(ident), api['ids'].pop(B, None), (True, ''))[2]     # a missing copy's name takes the key's instance
    models.ensure_server = lambda *a, **k: True
    try:
        reset(time.time() - 600)
        with crashes._state() as st: st['recycle'] = dict(job=dict(copy=C2, family=B, state='reloading', since=time.time() - 30, why='test', counts={}), last={}, fresh={}, retry_after=0)
        words = models._recycle(dict(copy=C2, family=B, why='test'), L.settings()['families'])
        t('its copy is not listed: it is loaded, and nothing is unloaded (by name, that would take its sibling)', unloads == [] and loads == [C2] and B in api['ids'], (unloads, loads, words))
    finally:
        L.api_models, L.loaded, L.read_ok, models.load, models.unload, models.ensure_server, L.settings = real


def test_recycle_admission():
    from localmodels import models
    reset(time.time() - 600)
    rows = [row(B), row(C2)]
    job = dict(copy=B, family=B, why='threshold', state='draining', since=time.time(), counts={})
    families = {B: dict(key=B, copies=2, context=65536, parallel=4)}
    with patch.object(llmshare, 'loaded', _sandbox.listing(rows)), patch.object(llmshare, 'read_ok', return_value=True), \
         patch.object(models, '_listed', return_value={B, C2}), patch.object(models, 'unload_exactly') as unload, \
         patch.object(models, 'load', return_value=(True, '')), patch.object(models, 'ensure_server'):
        unload.return_value = (True, '', [B])
        def overlap(model):
            with patch.object(llmshare, 'parallel_of', return_value=4):
                with llmshare.slot_any([model, C2], wait=0) as (other, _):
                    t('a concurrent direct grant still takes a free slot on the first replica', other == model)
            return 4
        with patch.object(llmshare, 'parallel_of', side_effect=overlap):
            granted = llmshare._take_slot(B)
            if granted: llmshare._release(granted)
        before = llmshare.busy_slots()
        with llmshare.slot(B, wait=.1):
            with crashes._state() as st: st['recycle']['job'] = job
            if recycle.ready(rows, before)[1]: models._recycle(job, families)
            t('an admission after the first slot check keeps a threshold recycle draining',
              not unload.called and (recycle.job() or {}).get('state') == 'draining')
        with patch.object(recycle, 'job', return_value=None):
            held = llmshare._take_slot(B)
            if held: llmshare._release(held)
            t('a stale candidate cannot take a slot after a drain was published', held is None)
        for state, queued, whole in [('GENERATING', 0, True), ('IDLE', 1, True), ('IDLE', 0, False)]:
            rows[0].update(state=state, queued=queued)
            with patch.object(llmshare, 'read_ok', return_value=whole):
                models._recycle(job, families)
            t(f'an ordinary recycle requires a fresh idle target ({state}, queued {queued}, whole {whole})', not unload.called)
        rows[0].update(state='IDLE', queued=0)
        def during_unload(ident):
            held = llmshare._take_slot(ident)
            if held: llmshare._release(held)
            sibling = llmshare._take_slot(C2)
            if sibling: llmshare._release(sibling)
            t('a stale grant cannot take the unloading copy and the sibling still serves', held is None and sibling is not None)
            return True, '', [ident]
        unload.side_effect = during_unload
        models._recycle(job, families)
        t('an idle replica finishes the drain exactly once', unload.call_count == 1 and not recycle.job())
        rows.reverse()
        with crashes._state() as st: st['recycle']['job'] = job
        models._recycle(job, families)
        t('a changed unload target requires a new drain plan', unload.call_count == 1 and not recycle.job())
    reset(time.time() - 600)


def test_key_drift(box):
    print("a family's model key changed in its settings: its replicas are reloaded under the new key, never under a run")
    from localmodels import llmshare as L, models
    K2 = 'lmstudio-community/qwen3.6-35b-a3b-mlx'
    real = (L.loaded, L.api_models, L.busy_slots, L.settings, models.load, models.unload, models._lms, models.free_gb, models.ensure_server,
            crashes.MISS, L.SWAP_LOCK, L.read_ok, L.swap_blockers, models.downloaded, recycle.guardrail_off, models.gpu)
    fam = {B: dict(key=K2, copies=2, context=65536, parallel=4, recycle=dict(tokens=800000, soft=560000, before_batch=0.5))}
    L.read_ok = lambda: True
    L.settings = lambda: dict(families=fam, batch_at_once=8, headroom_gb=8)
    L.SWAP_LOCK = os.path.join(box, 'key-swap.lock'); crashes.MISS = 0.3
    held = {B: B, C2: B}                                       # what LM Studio holds: identifier -> model key, oldest first
    krow = lambda i: dict(row(i), key=held[i])
    L.loaded = lambda fresh=False, force=False, sure=False: ([krow(i) for i in held], True) if sure else [krow(i) for i in held]
    L.api_models = lambda timeout=3: {i: 65536 for i in held}
    L.busy_slots = lambda: {}
    using = {'why': []}
    L.swap_blockers = lambda models_, note=True, project=None: list(using['why'])
    disk = [dict(type='llm', modelKey=B, sizeBytes=int(35.2 * 2**30)), dict(type='llm', modelKey=K2, sizeBytes=int(35.2 * 2**30))]
    models.downloaded = lambda: [dict(m) for m in disk]
    recycle.guardrail_off = lambda: False
    loads, unloads = [], []

    def fake_load(key, ident, context, parallel):
        loads.append((ident, key)); held[ident] = key; crashes.loaded_now([ident]); return True, 'ok'

    def fake_unload(ident):
        unloads.append(ident); held.pop(ident, None); return True, f'{ident} unloaded'
    models.load, models.unload = fake_load, fake_unload
    models._lms, models.free_gb, models.gpu, models.ensure_server = (lambda *a, **k: (True, '')), (lambda: 100.0), big_gpu, (lambda *a, **k: True)
    ps_ok, L._ps['ok'] = L._ps['ok'], True
    try:
        t('a replica listed under another model key drifts, and the words say which', 'model key' in (recycle.drift(krow(B), fam[B]) or '')
          and K2 in recycle.drift(krow(B), fam[B]), recycle.drift(krow(B), fam[B]))
        t('settings that name no key compare none (as with context and slots)', recycle.drift(krow(B), dict(context=65536, parallel=4)) is None)
        want, drop = models.plan(B, 65536, 4, [krow(B), krow(C2)], key=K2)
        t('a swap to the new key unloads the replicas held under the old one', want == [B, C2] and sorted(drop) == sorted([B, C2]), drop)
        t('...and one to the key they hold unloads nothing', models.plan(B, 65536, 4, [krow(B), krow(C2)], key=B)[1] == [])
        t('a name lms resolves by its publisher is the same model (no reload loop for a key without one)',
          not recycle.drift(dict(krow(B), key='qwen/' + 'q'), dict(key='q')) and recycle.drift(dict(krow(B), key='other/x'), dict(key='q')))
        from localmodels import demand
        t('a switch request for the family is not ready while its replicas hold the old key', not demand._as_asked(B, K2, 65536, 4, [krow(B)])
          and demand._as_asked(B, B, 65536, 4, [krow(B)]))
        t('...nor while one of them still does (the family half way through its change)',
          not demand._as_asked(B, K2, 65536, 4, [dict(krow(B), key=K2), krow(C2)]) and demand._as_asked(B, K2, 65536, 4, [dict(krow(B), key=K2), dict(krow(C2), key=K2)]))
        import contextlib, io
        from localmodels import cli
        said = io.StringIO()
        with contextlib.redirect_stdout(said): code = cli.use([B, '--dry'])
        words = said.getvalue()
        t('`localmodels use` with the family id loads the key its settings name: both replicas would be reloaded',
          code == 0 and (f'would unload {B}, {C2}' in words or f'would unload {C2}, {B}' in words), words)
        t('...while a switch that names the old key keeps it (the dashboard\'s entry for the model loaded)', models.use(B, B, dry=True)[1].startswith('would unload nothing'),
          models.use(B, B, dry=True))
        said = io.StringIO(); fam[B]['key'] = B
        with contextlib.redirect_stdout(said): cli.use([C2, '--dry'])
        fam[B]['key'] = K2
        t('`localmodels use` with a replica id keeps that replica and loads no model named by it', 'would load nothing' in said.getvalue() and C2 not in said.getvalue(), said.getvalue())
        disk[1]['modelKey'] = K2 + '-typo'
        code, words = models.use(K2, B)
        t('a switch to a key that is not downloaded unloads nothing (a failure, so a switch request backs off)', code == 1 and 'not among the downloaded' in words and not unloads, (code, words, unloads))
        disk[1]['modelKey'] = K2
        saved_gpu = models.gpu
        models.gpu = lambda: dict(limit_gb=60.0, total_gb=96.0)
        code_big, words_big = models.use(K2, B)
        t('models.use refuses a swap that exceeds the GPU limit before unloading anything',
          code_big == 1 and 'GPU limit' in words_big and not unloads, (code_big, words_big, unloads))
        models.gpu = lambda: dict(limit_gb=48.0, total_gb=128.0); models.free_gb = lambda: 100.0
        why_rr = models.replace_room(fam[B], dict(id=B, key=B, size='20 GB', state='IDLE'), K2, 8,
                                     [dict(id=B, key=B, size='20 GB', state='IDLE'), dict(id='other/a', key='other/a', size='20 GB', state='IDLE')])
        t('replace_room enforces the GPU limit on a non-dedicated host even when free RAM is ample',
          bool(why_rr) and 'GPU limit' in why_rr, why_rr)
        why_rf = models.room_for(fam[B], 30.0, 8, [dict(id='other/a', key='other/a', size='30 GB', state='IDLE')])
        why_rf0 = models.room_for({}, 0, 8, [dict(id='other/a', key='other/a', size='46 GB', state='IDLE')])
        why_rfn = models.room_for({}, None, 8, [])
        t('room_for enforces the GPU limit on a non-dedicated host, including when candidate size is unknown or None',
          bool(why_rf) and 'GPU wired limit' in why_rf and bool(why_rf0) and 'GPU wired limit' in why_rf0 and why_rfn is None, (why_rf, why_rf0, why_rfn))
        models.gpu = lambda: dict(limit_gb=23.0 + 2 * models.KV_ROOM, total_gb=64.0)
        why_obs = models._gpu_fit(dict(modelKey=B, sizeBytes=10 * 2**30), 2, [dict(id=B, key=B, state='IDLE', size='12 GB')], [], [B, C2], False)
        t('_gpu_fit uses the larger observed sibling footprint for missing replicas too',
          bool(why_obs) and 'GPU limit' in why_obs, why_obs)
        models.gpu = lambda: dict(limit_gb=60.0, total_gb=96.0)
        saved_k2_sz = disk[1]['sizeBytes']
        disk[1].pop('sizeBytes')
        code_nosz, words_nosz = models.use(K2, B, dry=True)
        disk[1]['sizeBytes'] = '10737418240'
        code_strsz, words_strsz = models.use(K2, B, dry=True)
        disk[1]['sizeBytes'] = saved_k2_sz
        t('models.use refuses destructive swaps when target sizeBytes is missing or malformed instead of crashing or unloading',
          code_nosz == 1 and 'no reported size' in words_nosz and code_strsz == 1 and 'no reported size' in words_strsz,
          (code_nosz, words_nosz, code_strsz, words_strsz))
        models.gpu = saved_gpu; models.free_gb = lambda: 100.0
        disk.append(dict(type='embedding', modelKey='nomic/embed', sizeBytes=2**27))
        t('an embedding model is on disk too, and a name without its publisher finds the one model it names',
          models.on_disk('nomic/embed')['modelKey'] == 'nomic/embed' and models.on_disk('embed')['modelKey'] == 'nomic/embed')
        disk.append(dict(type='llm', modelKey='other/embed', sizeBytes=2**27))
        t('...but not when it names several', 'names 2' in models.on_disk('embed'), models.on_disk('embed'))
        del disk[2:]
        fam[B].pop('key'); held.clear(); held.update({B: K2, C2: K2})
        t('a family that names no key reloads the model each replica has', recycle.new_key(krow(B), fam[B]) is None
          and models._recycle(dict(copy=C2, family=B, why='test'), fam) is not None and loads[-1:] == [(C2, K2)], loads)
        fam[B]['key'] = K2; held.clear(); held.update({B: B, C2: B}); unloads.clear(); loads.clear()

        reset(time.time() - 600)
        using['why'] = ['a batch in the proj project (since 12:00) is using ' + C2]
        words = models.keep()
        hb = recycle.held_back().get(B) or ''
        t('a run uses the family: nothing is unloaded, and the change is said to wait', not unloads and not loads and recycle.job() is None
          and K2 in hb and 'wait' in hb, (unloads, words, hb))
        using['why'] = []
        disk[1]['modelKey'] = K2 + '-typo'
        words = models.keep()
        hb = recycle.held_back().get(B) or ''
        t('the new key is not a downloaded model: nothing is unloaded, and the words say so', not unloads and recycle.job() is None
          and 'downloaded' in hb, (unloads, words, hb))
        disk[1]['modelKey'] = K2
        disk[1]['sizeBytes'] = int(160 * 2**30); models.free_gb = lambda: 20.0
        words = models.keep()
        hb = recycle.held_back().get(B) or ''
        t('the new model does not fit where the old one was: nothing is unloaded', not unloads and recycle.job() is None and 'GiB' in hb, (unloads, words, hb))
        disk[1]['sizeBytes'] = int(35.2 * 2**30); models.free_gb = lambda: 100.0
        fam[B]['copies'] = 1; held.pop(C2); crashes.load_ok(B)
        hb = (models.keep(), recycle.held_back().get(B) or '')[1]
        t('a lone replica changes model only while the guardrail is Off (a load of the old model proves nothing)', not unloads and 'lone instance' in hb, hb)
        fam[B]['copies'] = 2; held[C2] = B
        disk[1]['modelKey'] = K2 + '-typo'; reset(time.time() - 3 * 3600); served(C2, 90, written_each=0, prompt_each=6500)   # 585,000 read, none written: past the soft limit only
        words = models.keep()
        t('an idle recycle while the new key cannot load reloads the key the replica has', unloads == [C2] and loads == [(C2, B)], (unloads, loads, words))
        disk[1]['modelKey'] = K2; unloads.clear(); loads.clear(); reset(time.time() - 600)

        words = models.keep()
        t('nothing uses the family: one replica is unloaded and loaded under the new key, checked in the listing',
          unloads == [B] and loads == [(B, K2)] and held.get(B) == K2 and recycle.job() is None and not recycle.held_back(), (unloads, loads, words))
        rec = [r for r in crashes.records(1) if r.get('event') == 'recycled']
        t('...recorded as a recycle that says the key changed', rec and K2 in (rec[-1].get('why') or ''), rec[-1:])
        with crashes._state() as st: st['recycle']['last'][B] = time.time() - recycle.GAP_HARD - 1
        unloads.clear(); loads.clear()
        words = models.keep()
        t('the other replica follows once GAP_HARD has passed (the family is unused: nothing to stagger)',
          unloads == [C2] and loads == [(C2, K2)] and set(held.values()) == {K2}, (unloads, loads, words))
        unloads.clear(); loads.clear()
        t('then nothing drifts and nothing is done', models.keep() == [] and not unloads and not loads)

        held.clear(); held.update({B: K2, C2: B}); reset(time.time() - 3 * 3600); served(C2, 130)   # copy 2 past its band, old key
        using['why'] = ['a batch in the proj project (since 12:00) is using ' + B]
        words = models.keep()
        t('a recycle due under a run keeps the model it has (the key change waits for the family to be unused)',
          unloads == [C2] and loads == [(C2, B)] and held[C2] == B, (unloads, loads, words))
        held.clear(); held.update({B: B}); unloads.clear(); loads.clear(); reset(time.time() - 600); crashes.unloaded_now([C2])   # unloaded, not crashed
        models.keep(); time.sleep(0.4); words = models.keep()
        t('a missing replica loads under the key its sibling has while the change waits (the family serves one model)',
          loads == [(C2, B)] and not unloads, (loads, unloads, words))
        using['why'] = []

        held.clear(); held.update({B: K2, C2: K2})
        models.load = real[4]
        models._lms = lambda *a, **k: (held.__setitem__(a[3], 'something/else') if a[:1] == ('load',) else None, (True, 'ok'))[1]
        ok_, out = models.load(K2, C2, 65536, 4)
        t('a load that LM Studio lists under another model key is not a success', not ok_ and 'model key' in out, out)
    finally:
        (L.loaded, L.api_models, L.busy_slots, L.settings, models.load, models.unload, models._lms, models.free_gb, models.ensure_server,
         crashes.MISS, L.SWAP_LOCK, L.read_ok, L.swap_blockers, models.downloaded, recycle.guardrail_off, models.gpu) = real
        L._ps['ok'] = ps_ok
        with crashes._state() as st: st['down'] = {}; st.get('recycle', {})['held'] = {}


def test_crash_key_safety(box):
    print('crash recovery, failed key changes, and cut recycles keep the family consistent under runs and failures')
    from localmodels import llmshare as L, models
    K2 = 'lmstudio-community/qwen3.6-35b-a3b-mlx'
    K3 = 'lmstudio-community/qwen3.6-35b-a3b-v2'
    real = (L.loaded, L.api_models, L.busy_slots, L.settings, models.load, models.unload, models._lms, models.free_gb, models.ensure_server,
            crashes.MISS, L.SWAP_LOCK, L.read_ok, L.swap_blockers, models.downloaded, recycle.guardrail_off, models.gpu)
    fam = {B: dict(key=K2, copies=2, context=65536, parallel=4, recycle=dict(tokens=800000, soft=560000, before_batch=0.5))}
    L.read_ok = lambda: True
    L.settings = lambda: dict(families=fam, batch_at_once=8, headroom_gb=8)
    L.SWAP_LOCK = os.path.join(box, 'crash-key-swap.lock'); crashes.MISS = 0.3
    held = {B: B, C2: B}
    listing_ok = {'v': True}
    krow = lambda i: dict(row(i), key=held[i])
    L.loaded = lambda fresh=False, force=False, sure=False: (([krow(i) for i in held] if listing_ok['v'] else []), listing_ok['v']) if sure else ([krow(i) for i in held] if listing_ok['v'] else [])
    L.api_models = lambda timeout=3: {i: 65536 for i in held}
    L.busy_slots = lambda: {}
    using = {'why': []}
    L.swap_blockers = lambda models_, note=True, project=None: list(using['why'])
    disk = [dict(type='llm', modelKey=B, sizeBytes=int(35.2 * 2**30)),
            dict(type='llm', modelKey=K2, sizeBytes=int(35.2 * 2**30)),
            dict(type='llm', modelKey=K3, sizeBytes=int(35.2 * 2**30))]
    models.downloaded = lambda: [dict(m) for m in disk]
    recycle.guardrail_off = lambda: False
    loads, unloads, fail_keys = [], [], {}

    def fake_load(key, ident, context, parallel):
        loads.append((ident, key))
        if fail_keys.get(key):
            err = fail_keys[key]
            if callable(err): err = err(key, ident)
            if err:
                if models.refused(err): crashes.load_refused(L.family(ident), models.refused(err), models.conditions(), key=key)
                return False, err
        held[ident] = key
        crashes.loaded_now([ident], key=key)
        crashes.load_ok(L.family(ident), key=key)
        return True, 'ok'

    def fake_unload(ident):
        unloads.append(ident); held.pop(ident, None); return True, f'{ident} unloaded'

    models.load, models.unload = fake_load, fake_unload
    models._lms, models.free_gb, models.gpu, models.ensure_server = (lambda *a, **k: (True, '')), (lambda: 100.0), big_gpu, (lambda *a, **k: True)
    ps_ok, L._ps['ok'] = L._ps['ok'], True

    def clear_state():
        loads.clear(); unloads.clear(); fail_keys.clear(); listing_ok['v'] = True
        if os.path.exists(llmshare.REQUESTS): os.remove(llmshare.REQUESTS)
        recycle._counts.update(at=0.0, by={})
        with crashes._state() as st:
            st['down'], st['reloads'], st['stalled'], st['missing'], st['loads'] = {}, {}, {}, {}, {}
            st['recycle'] = dict(job=None, last={}, fresh={}, retry_after=0, held={}, retry={})
            st['seen'] = {i: dict(key=k, context=65536, parallel=4, size='37.75 GB', loaded=True, since=time.time() - 3 * 3600, at=time.time())
                          for i, k in held.items()}

    def mark_crashed(ids, prev=None):
        prev = prev or {}
        with crashes._state() as st:
            for i in ids:
                if i in prev: st.setdefault('seen', {}).setdefault(i, {})['key'] = prev[i]
                st.setdefault('seen', {}).setdefault(i, {})['loaded'] = False
            st['down'][B] = dict(crashed=time.time() - 10, models=list(ids), state='loading again', gone=True)

    try:
        # 1. Failed threshold recycle under a run hands C2 to crash recovery; recovery must keep K1, not switch to K2
        held.clear(); held.update({B: B, C2: B}); clear_state()
        using['why'] = ['a batch in the proj project (since 12:00) is using ' + B]
        served(C2, 130)
        attempts = {'n': 0}
        fail_keys[B] = lambda k, i: (attempts.__setitem__('n', attempts['n'] + 1), 'transient load error' if attempts['n'] == 1 else '')[1]
        models.keep()
        t('failed threshold recycle under a run hands C2 to crash recovery after reloading K1',
          unloads == [C2] and loads == [(C2, B)] and C2 not in held and B in (crashes._read(fresh=True).get('down') or {}),
          (unloads, loads, held, crashes._read(fresh=True).get('down')))
        with crashes._state() as st:
            st['down'][B]['crashed'] = time.time() - 10
            st['down'][B]['gone'] = True
        loads.clear(); unloads.clear()
        models.keep()
        t('crash recovery under the same run reloads C2 under K1, keeping the family on one model',
          loads == [(C2, B)] and held == {B: B, C2: B} and not crashes._read(fresh=True).get('down'),
          (loads, held, crashes._read(fresh=True).get('down')))

        # 2. Both replicas crash under a run (no sibling loaded): prev_keys keeps both on K1
        held.clear(); held.update({B: B, C2: B}); clear_state()
        held.clear(); mark_crashed([B, C2], {B: B, C2: B})
        models.keep()
        t('both replicas crashed under a run (no sibling loaded): both reload under K1 from prev_keys',
          loads == [(B, B), (C2, B)] and held == {B: B, C2: B}, (loads, held))

        # 3. Unused and K2 fits: crash recovery may load C2 under K2
        using['why'] = []
        held.clear(); held.update({B: B, C2: B}); clear_state()
        held.pop(C2); mark_crashed([C2], {C2: B})
        models.keep()
        t('unused family where K2 fits: crash recovery loads C2 under K2',
          loads == [(C2, K2)] and held == {B: B, C2: K2} and not crashes._read(fresh=True).get('down'),
          (loads, held, crashes._read(fresh=True).get('down')))

        # 4. Unused, K2 fails in crash recovery -> fallback to K1 + key_retry prevents unload loop
        held.clear(); held.update({B: B, C2: B}); clear_state()
        held.pop(C2); mark_crashed([C2], {C2: B})
        fail_keys[K2] = 'load refused by LM Studio\'s model-loading guardrail (insufficient system resources)'
        models.keep()
        t('failed K2 load in crash recovery falls back to K1 and clears down',
          loads == [(C2, K2), (C2, B)] and held == {B: B, C2: B} and not crashes._read(fresh=True).get('down'),
          (loads, held, crashes._read(fresh=True).get('down')))
        loads.clear(); unloads.clear()
        models.keep()
        hb = recycle.held_back().get(B) or ''
        t('after K2 crash-recovery fallback, subsequent passes do not unload healthy K1 replicas to retry K2',
          not unloads and not loads and K2 in hb and 'retry' in hb, (unloads, loads, hb))

        # 5. Failed key-change recycle in _reload falls back to K1 and backs off instead of looping to left down
        held.clear(); held.update({B: B, C2: B}); clear_state()
        fail_keys[K2] = 'broken weights'
        models.keep()
        t('failed key-change recycle immediately reloads K1 and leaves neither replica down',
          unloads == [B] and loads == [(B, K2), (B, B)] and held == {B: B, C2: B}
          and not crashes._read(fresh=True).get('down'), (unloads, loads, held, crashes._read(fresh=True).get('down')))
        loads.clear(); unloads.clear()
        for _ in range(4): models.keep()
        hb = recycle.held_back().get(B) or ''
        t('repeated passes after a failed key-change recycle do not loop unloads or leave the family down',
          not unloads and not loads and not crashes._read(fresh=True).get('down') and K2 in hb,
          (unloads, loads, crashes._read(fresh=True).get('down'), hb))
        # Direct recycle.done(ok=False) on a change job also backs off and preserves prev_keys
        clear_state()
        with crashes._state() as st:
            st['recycle']['job'] = dict(copy=B, family=B, state='reloading', since=time.time() - 5, why='key change', counts={}, change=True, key=K2, prev_key=B)
        recycle.done(B, False, 1.0, 'load failed')
        st = crashes._read(fresh=True)
        t('recycle.done(ok=False) on a key-change job records prev_keys and defers K2',
          (st.get('down', {}).get(B, {}).get('prev_keys') or {}).get(B) == B and bool(recycle.key_deferred(B, K2)),
          (st.get('down'), st.get('recycle', {}).get('key_retry')))
        # Changing models.json to a working key K3 clears the backoff immediately
        clear_state()
        fail_keys[K2] = 'broken weights'
        models.keep()
        loads.clear(); unloads.clear()
        fam[B]['key'] = K3
        models.keep()
        t('changing models.json to another key clears the failed-key backoff immediately',
          unloads == [B] and loads == [(B, K3)] and held.get(B) == K3, (unloads, loads, held))
        fam[B]['key'] = K2

        # 6. recycle: False family with a loaded sibling on K1 must not split on crash recovery or stall reload
        fam[B]['recycle'] = False
        held.clear(); held.update({B: B, C2: B}); clear_state()
        held.pop(C2); mark_crashed([C2], {C2: B})
        models.keep()
        t('recycle: false with a sibling on K1 reloads crashed C2 under K1 instead of splitting the family',
          loads == [(C2, B)] and held == {B: B, C2: B}, (loads, held))
        held.clear(); held.update({B: B, C2: B}); clear_state()
        crashes.stall(C2, 'no engine output')
        models.keep()
        t('recycle: false with a sibling on K1 reloads stalled C2 under K1 instead of splitting the family',
          unloads == [C2] and loads == [(C2, B)] and held == {B: B, C2: B}, (unloads, loads, held))
        fam[B]['recycle'] = dict(tokens=800000, soft=560000, before_batch=0.5)

        # 7. Prior key deleted from disk while run holds lease: defer cleanly via crashes.waiting (0 fails)
        held.clear(); held.update({B: B, C2: B}); clear_state()
        using['why'] = ['a batch in the proj project (since 12:00) is using ' + B]
        held.pop(C2); mark_crashed([C2], {C2: B})
        saved_b = disk.pop(0)
        models.keep()
        d = (crashes._read(fresh=True).get('down') or {}).get(B) or {}
        t('missing prior key under a run defers via waiting without burning a crash-recovery strike',
          not loads and d.get('state') == 'waiting for room' and not d.get('fails') and not d.get('next_try'),
          (loads, d))
        using['why'] = []
        models.keep()
        t('once the run finishes, crash recovery loads C2 under K2 immediately',
          loads == [(C2, K2)] and held == {B: B, C2: K2} and not crashes._read(fresh=True).get('down'),
          (loads, held, crashes._read(fresh=True).get('down')))
        disk.insert(0, saved_b)

        # 8. Unreadable lms ps (whole=False) inside _again defers cleanly without loading blind
        held.clear(); held.update({B: B}); clear_state()
        mark_crashed([C2], {C2: B})
        job = dict(base=B, ids=[C2], key=K2, context=65536, parallel=4, size='37.75 GB', prev_keys={C2: B})
        listing_ok['v'] = False
        models._again(job, 8)
        d = (crashes._read(fresh=True).get('down') or {}).get(B) or {}
        t('unreadable listing inside _again defers via waiting without loading',
          not loads and d.get('state') == 'waiting for room' and not d.get('fails'), (loads, d))
        listing_ok['v'] = True

        # 9. Resumed cut recycle of lone replica under a run keeps prev_key and checks room_for
        held.clear(); clear_state()
        using['why'] = ['a batch in the proj project (since 12:00) is using ' + B]
        job = dict(copy=B, family=B, state='reloading', since=time.time() - 30, why='key change', counts={}, change=True, key=K2, prev_key=B)
        with crashes._state() as st: st['recycle']['job'] = dict(job)
        models._recycle(job, fam)
        t('resumed cut key-change recycle of a lone replica under a run reloads prev_key, not K2',
          loads == [(B, B)] and held == {B: B}, (loads, held))
        held.clear(); clear_state()
        models.free_gb = lambda: 10.0
        with crashes._state() as st: st['recycle']['job'] = dict(job)
        models._recycle(job, fam)
        d = (crashes._read(fresh=True).get('down') or {}).get(B) or {}
        t('resumed cut recycle fallback checks room_for and hands off to crash recovery without key_retry when busy',
          not loads and d.get('models') == [B] and (d.get('prev_keys') or {}).get(B) == B and not recycle.key_deferred(B, K2),
          (loads, d, recycle.key_deferred(B, K2)))
        models.free_gb = lambda: 100.0
        using['why'] = []

        # 10. Family naming no key reloads crashed copy under its prev_key
        fam[B].pop('key')
        held.clear(); held.update({B: K2, C2: K2}); clear_state()
        held.pop(C2); mark_crashed([C2], {C2: K2})
        models.keep()
        t('a family naming no key reloads a crashed replica under the key it had, not the family id',
          loads == [(C2, K2)] and held == {B: K2, C2: K2}, (loads, held))
        fam[B]['key'] = K2

        # 11. Transient verification listing failure after a good load does not unload the healthy instance
        held.clear(); held.update({B: B}); clear_state()
        mark_crashed([C2], {C2: B})
        models.load = real[4]
        models._lms = lambda *a, **k: (held.__setitem__(a[3], a[1]) if a[:1] == ('load',) else None, (True, 'ok'))[1]
        calls_l = {'n': 0}
        def flaky_loaded(fresh=False, force=False, sure=False):
            calls_l['n'] += 1
            rows_ = [krow(i) for i in held]
            if not sure: return rows_
            # 1st call: _again start (whole); 2nd call: inside models.load (not whole); 3rd call: _again recheck (whole)
            return ([], False) if calls_l['n'] == 2 else (rows_, True)
        orig_loaded = L.loaded
        L.loaded = flaky_loaded
        models._again(dict(base=B, ids=[C2], key=K2, context=65536, parallel=4, size='37.75 GB', prev_keys={C2: B}), 8)
        t('transient whole=False inside load() never unloads the healthy K2 instance or falls back on top of it',
          held.get(C2) == K2 and not unloads, (held, unloads))
        L.loaded, models.load, models._lms = orig_loaded, fake_load, (lambda *a, **k: (True, ''))

        # 12. Deliberately unloaded replica's stale seen key does not split a family recovering under a run
        held.clear(); held.update({B: B, C2: K2}); clear_state()
        held.pop(C2); crashes.unloaded_now([C2])
        using['why'] = ['a batch in the proj project (since 12:00) is using ' + B]
        held.pop(B); mark_crashed([B], {B: B})
        models.keep()
        t('deliberately unloaded replica does not load stale K2 under a run when its K1 sibling crashes',
          loads == [(B, B), (C2, B)] and held == {B: B, C2: B}, (loads, held))
        using['why'] = []

        # 13. Resumed recycle does not install an obsolete key removed from models.json
        held.clear(); held.update({B: B}); clear_state()
        fam[B]['key'] = B; fam[B]['recycle'] = False
        job = dict(copy=C2, family=B, state='reloading', since=time.time() - 30, why='key change', counts={}, change=True, key=K2, prev_key=B)
        with crashes._state() as st: st['recycle']['job'] = dict(job)
        models._recycle(job, fam)
        t('resumed recycle follows current family settings instead of installing an obsolete target key',
          loads == [(C2, B)] and held == {B: B, C2: B}, (loads, held))
        fam[B]['key'] = K2; fam[B]['recycle'] = dict(tokens=800000, soft=560000, before_batch=0.5)

        # 14. Resumed recycle where surviving sibling already serves K2 loads C2 as K2 even under a run
        held.clear(); held.update({B: K2}); clear_state()
        using['why'] = ['a batch in the proj project (since 12:00) is using ' + B]
        job = dict(copy=C2, family=B, state='reloading', since=time.time() - 30, why='key change', counts={}, change=True, key=K2, prev_key=B)
        with crashes._state() as st: st['recycle']['job'] = dict(job)
        models._recycle(job, fam)
        t('resumed recycle loads C2 under K2 when surviving sibling already serves K2 under a run',
          loads == [(C2, K2)] and held == {B: K2, C2: K2}, (loads, held))
        # Interrupted ordinary recycle (key=prev_key=B) also follows surviving sibling on K2
        held.clear(); held.update({B: K2}); clear_state()
        job = dict(copy=C2, family=B, state='reloading', since=time.time() - 30, why='token threshold', counts={}, key=B, prev_key=B)
        with crashes._state() as st: st['recycle']['job'] = dict(job)
        models._recycle(job, fam)
        t('interrupted ordinary recycle follows surviving sibling already serving K2 instead of reintroducing K1',
          loads == [(C2, K2)] and held == {B: K2, C2: K2}, (loads, held))
        using['why'] = []

        # 15. Resumed recycle reloading prior key during key_retry does not erase K2's retry pause,
        # and failing a new target K3 records key_retry against K3, not obsolete job['key'] K2
        held.clear(); held.update({B: B}); clear_state()
        job = dict(copy=C2, family=B, state='reloading', since=time.time() - 30, why='key change', counts={}, change=True, key=K2, prev_key=B)
        with crashes._state() as st: st['recycle']['job'] = dict(job)
        recycle.defer_key_change(B, K2, 'broken weights')
        models._recycle(job, fam)
        t('resumed recycle fallback loading prior key preserves K2 key_retry pause',
          loads == [(C2, B)] and held == {B: B, C2: B} and bool(recycle.key_deferred(B, K2)),
          (loads, held, recycle.key_deferred(B, K2)))
        held.clear(); held.update({B: B}); clear_state()
        fam[B]['key'] = K3; fail_keys[K3] = 'broken weights'
        saved_b = disk.pop(0)
        with crashes._state() as st: st['recycle']['job'] = dict(job)
        models._recycle(job, fam)
        t('failed resumed recycle targeting updated K3 keeps K3 deferred, not obsolete K2',
          bool(recycle.key_deferred(B, K3)) and recycle.key_deferred(B, K2) is None,
          (recycle.key_deferred(B, K3), recycle.key_deferred(B, K2)))
        disk.insert(0, saved_b); fam[B]['key'] = K2

        # 16. Guardrail refusal for K2 survives successful fallback load of K1 until conditions change
        held.clear(); held.update({B: B, C2: B}); clear_state()
        cond = models.conditions()
        fail_keys[K2] = 'load refused by LM Studio\'s model-loading guardrail (insufficient system resources)'
        models.keep()
        with crashes._state() as st:
            st['recycle']['key_retry'][B]['until'] = time.time() - 10
        loads.clear(); unloads.clear()
        models.keep()
        t('guardrail refusal for K2 remains blocked after K1 fallback and key_retry expiry under unchanged conditions',
          not unloads and not loads and bool(crashes.load_blocked(B, cond, key=K2)) and crashes.load_blocked(B, cond, key=B) is None
          and crashes.reload_proven(B), (unloads, loads, crashes.load_blocked(B, cond, key=K2), crashes.reload_proven(B)))
        crashes.load_ok(B)
        t('unkeyed load_ok(B) does not erase a keyed guardrail refusal for K2',
          bool(crashes.load_blocked(B, cond, key=K2)), crashes.load_blocked(B, cond, key=K2))
        with crashes._state() as st:
            st['loads'][B] = dict(refused=time.time() - 10, key=K2, words='guardrail refusal', cond=list(cond))
        crashes.load_ok(B, key=B)
        t('legacy keyed refusal without refused_keys survives load_ok for another key',
          bool(crashes.load_blocked(B, cond, key=K2)), crashes.load_blocked(B, cond, key=K2))

        # 17. Down lone instance (or all replicas crashed) is not blocked by lone-instance guardrail rule
        fam[B]['copies'] = 1
        held.clear(); clear_state()
        mark_crashed([B], {B: B})
        models.keep()
        t('crashed lone instance with guardrail on still tries newly configured K2 (no working copy to protect)',
          loads == [(B, K2)] and held == {B: K2} and not crashes._read(fresh=True).get('down'),
          (loads, held, crashes._read(fresh=True).get('down')))
        held.clear(); clear_state()
        mark_crashed([B], {B: B})
        saved_b = disk.pop(0)
        models.keep()
        t('crashed lone instance with prior key deleted from disk loads newly configured K2',
          loads == [(B, K2)] and held == {B: K2}, (loads, held))
        disk.insert(0, saved_b)
        fam[B]['copies'] = 2

        # 18. Crash log observation prefers fresher have[i]['key'] over stale seen[i]['key'],
        # but never lets an older listing overwrite a newer loaded_now observation
        held.clear(); held.update({B: B, C2: B}); clear_state()
        log_path = os.path.join(crashes.LOGS, '2026-11', '2026-11-08.1.log')
        open(log_path, 'w').write('')
        t_crash = time.time()
        with crashes._state() as st:
            st['log'] = dict(file=log_path, pos=0, at=t_crash - 60)
            st['logctx'] = {}
            st['last'] = {}
            st['seen'][C2]['at'] = t_crash - 60
        stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t_crash))
        open(log_path, 'a').write(f'[{stamp}][ERROR][{C2}] Error: Channel Error\n- Caused By: Error: The model has crashed.\n')
        crashes.watch([krow(B), dict(row(C2), key=K2)], listed_at=t_crash - 1, now=t_crash)
        jobs = crashes.watch([krow(B)], listed_at=t_crash + 10, now=t_crash + 10)
        t('crash recorded while C2 was listed with fresher K2 preserves K2 in prev_keys, not stale K1',
          jobs and (jobs[0].get('prev_keys') or {}).get(C2) == K2, jobs)
        clear_state()
        t0 = time.time()
        open(log_path, 'w').write('')
        with crashes._state() as st:
            st['log'] = dict(file=log_path, pos=0, at=t0)
            st['logctx'] = {}
            st['last'] = {}
        crashes.loaded_now([C2], key=K2)
        t_now = time.time() + 1
        stamp2 = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t_now))
        open(log_path, 'a').write(f'[{stamp2}][ERROR][{C2}] Error: Channel Error\n- Caused By: Error: The model has crashed.\n')
        crashes.watch([krow(B), dict(row(C2), key=B)], listed_at=t0 - 5, now=t_now)
        jobs = crashes.watch([krow(B)], listed_at=t_now + 10, now=t_now + 10)
        t('older listing predating loaded_now does not overwrite newer prev_keys K2 with stale K1',
          jobs and (jobs[0].get('prev_keys') or {}).get(C2) == K2, jobs)
        os.remove(log_path)

        # 19. Same-key crash reload only borrows a sibling's size when the sibling runs the same key
        held.clear(); held.update({B: B}); clear_state()
        models.free_gb = lambda: 25.0
        orig_loaded = L.loaded
        L.loaded = lambda fresh=False, force=False, sure=False: (([dict(row(B), key=B, size='10 GB')], True) if sure else [dict(row(B), key=B, size='10 GB')])
        mark_crashed([C2], {C2: K2})
        models._again(dict(base=B, ids=[C2], key=K2, context=65536, parallel=4, size='60 GB', prev_keys={C2: K2}), 8)
        t('crash reload of 60 GB K2 does not borrow 10 GB size from a K1 sibling',
          not loads and (crashes._read(fresh=True).get('down') or {}).get(B, {}).get('state') == 'waiting for room',
          (loads, crashes._read(fresh=True).get('down')))
        L.loaded, models.free_gb = orig_loaded, (lambda: 100.0)
    finally:
        (L.loaded, L.api_models, L.busy_slots, L.settings, models.load, models.unload, models._lms, models.free_gb, models.ensure_server,
         crashes.MISS, L.SWAP_LOCK, L.read_ok, L.swap_blockers, models.downloaded, recycle.guardrail_off, models.gpu) = real
        L._ps['ok'] = ps_ok
        with crashes._state() as st:
            st['down'] = {}
            st.get('recycle', {}).update(job=None, held={}, retry={}, key_retry={})


def test_swap_away(box):
    print('a swap to another model: the family it unloads is not read as crashed, and is not loaded back')
    from localmodels import llmshare as L, models
    real = L.loaded, L.api_models, L.busy_slots, L.settings, models.load, models.unload, models._lms, models.free_gb, models.ensure_server, crashes.MISS, L.SWAP_LOCK, L.read_ok, models.downloaded, models.gpu
    O = 'other/model'
    L.read_ok = lambda: True
    L.settings = lambda: dict(families={B: dict(key=B, copies=2, context=65536, parallel=4, recycle=False)}, batch_at_once=8, headroom_gb=8)
    models.downloaded = lambda: [dict(type='llm', modelKey=B, sizeBytes=10 * 2**30), dict(type='llm', modelKey=O, sizeBytes=10 * 2**30)]
    L.SWAP_LOCK = os.path.join(box, 'swap-away.lock'); crashes.MISS = 0.3
    api = {'ids': {B: 65536, C2: 65536}}
    L.api_models = lambda timeout=3: dict(api['ids'])
    L.loaded = _sandbox.listing(lambda fresh=False, force=False: [dict(row(i), key=B if L.family(i) == B else i) for i in api['ids']])
    L.busy_slots = lambda: {}
    loads = []
    models.load = lambda key, ident, context, parallel: (loads.append(ident), crashes.loaded_now([ident]), api['ids'].update({ident: context}), (True, 'ok'))[3]
    models.unload = lambda ident: (api['ids'].pop(ident, None), (True, f'{ident} unloaded'))[1]   # the REST API: LM Studio's log says only "Received request"
    models._lms, models.free_gb, models.gpu, models.ensure_server = (lambda *a, **k: (True, '')), (lambda: 100.0), big_gpu, (lambda *a, **k: True)
    ps_ok, L._ps['ok'] = L._ps['ok'], True                    # the listing above stands for a good `lms ps`
    try:
        reset(time.time() - 600)
        n0 = len([r for r in crashes.records(1) if r.get('event') == 'crash'])
        code, words = models.use(O, context=8192)
        did = models.keep(); time.sleep(0.4); did += models.keep(); time.sleep(0.4); did += models.keep()
        st = crashes._read(fresh=True)
        t('after `localmodels use other/model` no crash is recorded for the family it unloaded, and nothing loads it back',
          code == 0 and loads == [O] and len([r for r in crashes.records(1) if r.get('event') == 'crash']) == n0 and not st.get('down')
          and not st['seen'].get(B, {}).get('loaded') and not st['seen'].get(C2, {}).get('loaded'), (code, words, loads, did, st.get('down')))
    finally:
        L.loaded, L.api_models, L.busy_slots, L.settings, models.load, models.unload, models._lms, models.free_gb, models.ensure_server, crashes.MISS, L.SWAP_LOCK, L.read_ok, models.downloaded, models.gpu = real
        L._ps['ok'] = ps_ok


def test_prune(box):
    print('localmodels prune: old job folders and logs go, a running batch and recent work stay')
    from localmodels import cli
    root = os.path.join(box, 'agents'); proj = os.path.join(root, 'proj')
    old, new, live = (os.path.join(proj, n) for n in ('20261001-010101-batch', '20261106-010101-batch', '20261001-020202-batch'))
    for d in (old, new, live):
        os.makedirs(d); open(os.path.join(d, 'a.json'), 'w').write('{"answer": "x" }')
    json.dump(dict(pid=os.getpid()), open(os.path.join(live, 'runner.json'), 'w'))      # its runner (this process) is alive, no summary yet
    open(os.path.join(proj, 'old-ask.json'), 'w').write('{}'); open(os.path.join(proj, 'new-ask.json'), 'w').write('{}')
    ago40, ago2 = time.time() - 40 * 86400, time.time() - 2 * 86400
    for p in (old, live, os.path.join(proj, 'old-ask.json')): os.utime(p, (ago40, ago40))
    for p in (new, os.path.join(proj, 'new-ask.json')): os.utime(p, (ago2, ago2))
    f, n, b = cli.prune(30, root)
    t('one old folder and one old log removed, their bytes counted', (f, n) == (1, 1) and b > 0, (f, n, b))
    t('the recent folder, the recent log and the running batch kept', os.path.isdir(new) and os.path.isdir(live) and os.path.exists(os.path.join(proj, 'new-ask.json')) and not os.path.exists(old))
    for n, age in (('20261001-010101-1-ask.json', ago40), ('20261106-010101-1-ask.json', ago2)):    # job logs written straight under the root
        open(os.path.join(root, n), 'w').write('{}'); os.utime(os.path.join(root, n), (age, age))
    f, n, b = cli.prune(30, root)
    t('a job log written straight under the root is pruned by age too', n == 1 and not os.path.exists(os.path.join(root, '20261001-010101-1-ask.json'))
      and os.path.exists(os.path.join(root, '20261106-010101-1-ask.json')), (f, n))
    for name, pid, stamp in [('interrupted', 99999999, ago40), ('executing', os.getpid(), ago40), ('recent', 99999999, ago2)]:
        folder = os.path.join(proj, name)
        os.mkdir(folder)
        marker = os.path.join(folder, 'ask.running')
        with open(marker, 'w') as stream: json.dump(dict(pid=pid), stream)
        os.utime(marker, (stamp, stamp)); os.utime(folder, (ago40, ago40))
    f, _, _ = cli.prune(30, root)
    t('only an expired running marker with a dead worker is reclaimed', f == 1 and not os.path.exists(os.path.join(proj, 'interrupted'))
      and all(os.path.isdir(os.path.join(proj, name)) for name in ('executing', 'recent')))


def test_settings(box):
    print('the settings file: a bad one leaves the last good settings standing, and is said')
    from localmodels import llmshare as L
    real = L.MODELS, dict(L._conf)
    L.MODELS = os.path.join(box, 'models.json')
    open(L.MODELS, 'w').write(json.dumps(dict(families={}, batch_at_once=3, headroom_gb=8)))
    t('a good file is read', L.settings().get('batch_at_once') == 3 and L.settings_error() is None)
    open(L.MODELS, 'w').write('{"families": nonsense'); os.utime(L.MODELS, (time.time() + 2, time.time() + 2))
    t('a bad file: the last good settings stand and the error names the file', L.settings().get('batch_at_once') == 3 and L.settings_error() and 'models.json' in L.settings_error(), L.settings_error())
    open(L.MODELS, 'w').write(json.dumps(dict(families={}, batch_at_once=4, headroom_gb=8))); os.utime(L.MODELS, (time.time() + 4, time.time() + 4))
    t('fixed: read again, the error gone', L.settings().get('batch_at_once') == 4 and L.settings_error() is None)
    k = [6]
    def bad(d, key):
        open(L.MODELS, 'w').write(json.dumps(d)); k[0] += 2; os.utime(L.MODELS, (time.time() + k[0], time.time() + k[0]))
        return L.settings().get('batch_at_once') == 4 and key in (L.settings_error() or ''), L.settings_error()
    for d, key in ((dict(families={}, batch_at_once=5, headroom_gb='8GB'), 'headroom_gb'), (dict(families=[], batch_at_once=5), 'families'),
                   (dict(families={B: dict(key=B, copies='2')}, batch_at_once=5), 'copies'), (dict(families={B: dict(key=B, copies=0)}, batch_at_once=5), 'copies'),
                   (dict(families={B: dict(key=B, recycle='off')}, batch_at_once=5), 'recycle'), (dict(families={B: 'qwen'}, batch_at_once=5), B),
                   (dict(families={B: dict(key=B, kind='vector')}, batch_at_once=5), 'kind')):
        good, words = bad(d, key)
        t(f'a file of the wrong shape ({key}) is not taken: the last good settings stand, and the error names the key', good, words)
    print('the settings file: the last good copy carries a restart over a file that does not parse')
    open(L.MODELS, 'w').write(json.dumps(dict(families={}, batch_at_once=7, headroom_gb=8))); k[0] += 2; os.utime(L.MODELS, (time.time() + k[0], time.time() + k[0]))
    keep_was, L.KEEP_GOOD = L.KEEP_GOOD, True                      # the gateway's process keeps the last good copy
    t('the gateway reads a good file and keeps a copy of it', L.settings().get('batch_at_once') == 7 and os.path.exists(L.MODELS_GOOD), L.MODELS_GOOD)
    L.KEEP_GOOD = keep_was
    open(L.MODELS, 'w').write('{"families": nonsense'); k[0] += 2; os.utime(L.MODELS, (time.time() + k[0], time.time() + k[0]))
    L._conf.update(path=None, mtime=None, data={}, error=None)     # a new process: nothing read yet
    t('a new process whose first read fails runs on the last good copy, and says so', L.settings().get('batch_at_once') == 7 and 'last good copy' in (L.settings_error() or ''), L.settings_error())
    os.remove(L.MODELS_GOOD); L._conf.update(path=None, mtime=None, data={}, error=None)
    t('with no good copy either, it says it runs with none', L.settings() == {} and 'no valid settings' in (L.settings_error() or ''), L.settings_error())
    L.MODELS = real[0]; L._conf.update(real[1])


def test_write_problem(box):
    print("a record the hub cannot write is said everywhere, not dropped in silence (recycle counts would freeze)")
    blocked = os.path.join(box, 'not-a-folder'); open(blocked, 'w').write('a file where a folder should be')
    path = os.path.join(blocked, 'requests.jsonl')
    ok = llmshare._append(path, dict(at=1))
    words = llmshare.write_problem()
    t('a failed append returns False, and the words name the file and what is frozen', ok is False and words and 'requests.jsonl' in words and 'recycle' in words, (ok, words))
    good = llmshare._append(os.path.join(box, 'requests-ok.jsonl'), dict(at=1))
    t('a different file that works does not clear the failed path', good is True and llmshare.write_problem() is not None, llmshare.write_problem())
    os.remove(blocked); os.makedirs(blocked)
    good = llmshare._append(path, dict(at=1))
    t('the same path writing again clears its recorded problem', good is True and llmshare.write_problem() is None, llmshare.write_problem())


def test_cli_args():
    print('the command line: an unknown option, a help flag or a bad value runs nothing')
    import contextlib, io
    from localmodels import cli
    ran = []
    names = ('publish', 'uninstall', 'install', 'prune', 'door', 'demo_cmd', 'status')
    real = {n: getattr(cli, n) for n in names}
    for n in names: setattr(cli, n, lambda *a, n=n, **k: ran.append((n, a, k)) or 0)
    try:
        def run(*argv):
            ran.clear(); out = io.StringIO()
            with contextlib.redirect_stdout(out): code = cli.main(list(argv))
            return code, list(ran), out.getvalue()
        code, did, out = run('publish', '--dry-run')
        t('publish --dry-run is the dry run (the checks only), not a release', code == 0 and did and '--dry' in did[0][1][0], (code, did))
        for argv in (('publish', '--help'), ('uninstall', '--help'), ('install', '-h'), ('--help',), ('-h',)):
            code, did, out = run(*argv)
            t(f'{" ".join(argv)}: the help, nothing run', code == 0 and not did and 'localmodels publish' in out, (argv, code, did))
        for argv in (('install', '--bogus'), ('publish', '--version'), ('prune', '--days', '-1'), ('uninstall', '--force'), ('start', '--now')):
            code, did, out = run(*argv)
            t(f'{" ".join(argv)}: refused with exit 2, nothing run', code == 2 and not did, (argv, code, did, out[-120:]))
        code, did, out = run('install', '--wait=480')
        t('--wait=480 is read as --wait 480', code == 0 and did and did[0][1][0] == 480 * 60, did)
        from localmodels import demo                       # the demo starts one program per project: each one's command line is taken
        kids, real_popen, real_plan = [], demo.subprocess.Popen, demo.plan
        class Kid:
            returncode = 0
            def wait(self): return 0
        demo.subprocess.Popen = lambda argv, **k: kids.append(argv) or Kid()
        demo.plan = lambda minutes: ('test/family', 3, {p[0]: 1 for p in demo.PROJECTS})
        try: demo.spawn(minutes=1, say=lambda *a: None, seed=1)
        finally: demo.subprocess.Popen, demo.plan = real_popen, real_plan
        took = [run(*argv[argv.index('demo'):]) for argv in kids]
        t("the demo's own programs: the options it starts them with are taken (each runs, none refused)",
          kids and all(code == 0 and did and did[0][0] == 'demo_cmd' for code, did, out in took), [(c, d[:1], o[-100:]) for c, d, o in took])
    finally:
        for n, f in real.items(): setattr(cli, n, f)


def test_install_dry(box):
    print('install --dry says what it would do and writes nothing; check notices a missing lms')
    import contextlib, io
    from localmodels import cli, llmshare as L
    real = cli.PLIST, L.MODELS, L.LMS
    cli.PLIST, L.MODELS = os.path.join(box, 'agent.plist'), os.path.join(box, 'settings.json')
    real_refusal, cli.checkout_refusal = cli.checkout_refusal, (lambda path=None: None)     # the suite may run from any folder
    out = io.StringIO()
    from unittest.mock import patch
    from localmodels import deploy, models
    catalog = [dict(type='embedding', modelKey='embedding/one')]
    for listing in (catalog, catalog + [dict(type='llm', modelKey='chat/one', sizeBytes=2**30)]):
        with patch.object(cli, '_fitted', return_value=models.first_settings(listing, 32)), patch.object(cli, '_loaded', return_value=False):
            before = sorted(os.path.relpath(os.path.join(d, f), box) for d, ds, fs in os.walk(box) for f in ds + fs)
            with contextlib.redirect_stdout(out): code = cli.install(dry=True)
            after = sorted(os.path.relpath(os.path.join(d, f), box) for d, ds, fs in os.walk(box) for f in ds + fs)
            t('the embedding install plan writes no files or directories', code == 0 and before == after and 'embedding/one' in out.getvalue())
            with patch.object(cli, 'sandboxed', return_value=None), patch.object(cli, 'LOGS', box), \
                 patch.object(deploy, 'install_gateway', return_value=(3, 'sandbox stop')) as start, contextlib.redirect_stdout(out):
                code = cli.install()
            t('a fresh embedding install writes usable settings and reaches gateway setup', start.called and code == 3
              and 'embedding/one' in json.load(open(L.MODELS))['families'])
            os.remove(L.MODELS)
    with contextlib.redirect_stdout(out), patch.object(cli, '_loaded', return_value=False): code = cli.install(dry=True)
    with L.flocked(os.path.join(L.RUN, 'install.lock')), patch.object(cli, '_loaded', return_value=False), contextlib.redirect_stdout(out):
        busy = cli.install(dry=True)
    t('dry install reports the held install lock and propagates the planning failure', busy == 3 and 'another install is in progress' in out.getvalue(), busy)
    words = out.getvalue()
    t('a dry run: the plan in words, exit 0, nothing written', code == 0 and words.count('would') >= 4 and 'nothing written' in words and not os.path.exists(cli.PLIST) and not os.path.exists(L.MODELS), words[:120])
    out = io.StringIO()
    with contextlib.redirect_stdout(out): cli.install(dry=True, no_claude=True)
    t('--no-claude: no registration and no signpost line in the plan', 'register nothing' in out.getvalue())
    t('the plan names the Claude Code hook', 'hook' in words, words[-300:])
    cmd = f'python3 "{os.path.join(cli.INSTALLED, "bin", "localmodels")}" notice'
    other = dict(hooks=dict(UserPromptSubmit=[dict(hooks=[dict(type='command', command='echo mine')])]), model='opus')
    once = cli.with_hook(json.loads(json.dumps(other)), cmd)
    twice = cli.with_hook(json.loads(json.dumps(once)), cmd)
    t("the hook is added to Claude Code's settings for SessionStart and UserPromptSubmit, beside the person's own, once",
      once == twice and once['model'] == 'opus' and any(h['command'] == 'echo mine' for e in once['hooks']['UserPromptSubmit'] for h in e['hooks'])
      and all(any(h['command'] == cmd for e in once['hooks'][ev] for h in e['hooks']) for ev in ('SessionStart', 'UserPromptSubmit')), once)
    gone = cli.with_hook(json.loads(json.dumps(once)), cmd, add=False)
    t('uninstall takes out only the hub\'s hook', gone['hooks'].get('UserPromptSubmit') == other['hooks']['UserPromptSubmit'] and 'SessionStart' not in gone['hooks'], gone)
    companion = dict(type='command', command='echo localmodels notice')
    mixed = dict(hooks=dict(SessionStart=[dict(matcher='startup', hooks=[dict(type='command', command=cmd), companion])]))
    for add in (False, True):
        kept = cli.with_hook(json.loads(json.dumps(mixed)), cmd, add)['hooks']['SessionStart']
        t('a companion command keeps its matcher through install and uninstall', kept[0] == dict(matcher='startup', hooks=[companion]))
    import subprocess
    real_inst, cli.INSTALLED = cli.INSTALLED, os.path.join(box, 'no-installed-copy')
    r = subprocess.run(['/bin/sh', '-c', cli.hook_command()], capture_output=True, text=True)
    cli.INSTALLED = real_inst
    t('the hook command exits 0 when the installed copy is missing (exit 2 would refuse every prompt in every session)', r.returncode == 0, (r.returncode, r.stderr[-200:]))
    new = cli.with_hook(json.loads(json.dumps(once)), cli.hook_command())
    t("an install replaces a hook written in the old form, beside the person's own",
      [h['command'] for e in new['hooks']['UserPromptSubmit'] for h in e['hooks']] == ['echo mine', cli.hook_command()], new['hooks']['UserPromptSubmit'])
    t("the plugin's hook command cannot fail either", all('|| true' in h['command'] for ev in json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'hooks', 'hooks.json')))['hooks'].values()
                                                       for e in ev for h in e['hooks']))
    import inspect                                           # never run for real here: install and uninstall act on this Mac's LaunchAgent and Claude Code settings
    w = cli.sandboxed()
    t('a shell with LOCALMODELS_STATE set and no LOCALMODELS_LABEL (this sandbox) is named: install, uninstall, stop and restart would act on the real LaunchAgent',
      w and 'LOCALMODELS_LABEL' in w and 'LOCALMODELS_STATE' in w, w)
    first = {f.__name__: [l.strip() for l in inspect.getsource(f).split('\n')[1:] if l.strip() and not l.strip().startswith(('"""', '#'))][:2] for f in (cli.install, cli.uninstall, cli.door)}
    t('install, uninstall and door check it before they do anything', all(any('sandboxed()' in l for l in ls) for ls in first.values()), first)
    L.LMS = os.path.join(box, 'no-such-lms')
    t('a missing lms is noticed', cli.lms_found() is False)
    cli.PLIST, L.MODELS, L.LMS = real
    cli.checkout_refusal = real_refusal
    if os.path.exists(cli.CHECKOUT): os.remove(cli.CHECKOUT)


def test_checkout_guard(box):
    print("install, uninstall, commit and push run only from the recorded checkout; a release reads origin's tags")
    import contextlib, io
    from localmodels import cli, deploy, models, llmshare as L
    env = dict(GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1', GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@example.invalid',
               GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.invalid')
    saved_env, saved_home = {k: os.environ.get(k) for k in env}, cli.HOME
    os.environ.update(env)
    g = lambda cwd, *a: subprocess.run(['git', '-C', cwd, *a], capture_output=True, text=True, check=True).stdout.strip()

    def hub(path):
        for d in ('localmodels', '.claude-plugin', 'bin'): os.makedirs(os.path.join(path, d))
        for rel, text in (('localmodels/__init__.py', "VERSION = '1.0.0'\n"), ('.claude-plugin/plugin.json', '{\n  "name": "x",\n  "version": "1.0.0"\n}\n'),
                          ('bin/localmodels', ''), ('NAME', path + '\n')):
            with open(os.path.join(path, rel), 'w') as f: f.write(text)
        g(path, 'init', '-q', '--template=', '-b', 'main'); g(path, 'add', '-A'); g(path, 'commit', '-q', '-m', 'one')
        return os.path.realpath(path)

    def files(*tops):
        return sorted((path, os.lstat(path).st_size, os.lstat(path).st_mtime_ns) for top in tops
                      for folder, dirs, names in os.walk(top) for path in [folder, *(os.path.join(folder, n) for n in names)])

    def said(f, *a, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out): code = f(*a, **kw)
        return code, out.getvalue()

    try:
        if os.path.exists(cli.CHECKOUT): os.remove(cli.CHECKOUT)
        origin = os.path.join(box, 'guard-origin.git'); g(box, 'init', '-q', '--bare', '--template=', '-b', 'main', origin)
        main = hub(os.path.join(box, 'guard-main'))
        g(main, 'remote', 'add', 'origin', origin); g(main, 'tag', '-a', 'v1.0.0', '-m', 'Release 1.0.0'); g(main, 'push', '-q', 'origin', 'main', 'v1.0.0')
        g(main, 'commit', '-q', '--allow-empty', '-m', 'two')
        t('before any install, a checkout of its own may install and release', cli.checkout_refusal(main) is None, cli.checkout_refusal(main))
        tree = os.path.join(box, 'guard-tree'); g(main, 'worktree', 'add', '-q', '-b', 'side', tree)
        t('a linked worktree never may', 'linked worktree' in (cli.checkout_refusal(tree) or ''), cli.checkout_refusal(tree))
        outer = os.path.join(box, 'guard-outer'); g(box, 'clone', '-q', main, outer); g(box, 'clone', '-q', main, os.path.join(outer, 'inner'))
        inner = cli.checkout_refusal(os.path.join(outer, 'inner'))
        t('nor a clone inside another checkout of this repository', 'clone inside another checkout' in (inner or ''), inner)
        between = hub(os.path.join(outer, 'between')); g(box, 'clone', '-q', main, os.path.join(between, 'deep'))
        deep = cli.checkout_refusal(os.path.join(between, 'deep'))
        t('nor one with an unrelated repository between it and that checkout', 'clone inside another checkout' in (deep or ''), deep)
        other = hub(os.path.join(box, 'guard-other')); g(box, 'clone', '-q', main, os.path.join(other, 'hub'))
        t("a checkout inside another repository's checkout may (the hub's own place)", cli.checkout_refusal(os.path.join(other, 'hub')) is None)
        vendored = os.path.join(other, 'vendored'); os.makedirs(os.path.join(vendored, 'bin'))
        open(os.path.join(vendored, 'bin', 'localmodels'), 'w').close(); g(other, 'add', '-A'); g(other, 'commit', '-q', '-m', 'vendored')
        t("a hub folder that is part of another repository's own tree may (no clone of the hub there)", cli.checkout_refusal(vendored) is None,
          cli.checkout_refusal(vendored))

        cli.HOME = main
        t('an install records its checkout once', cli.register_checkout() and not cli.register_checkout() and cli.registered_checkout() == main)
        sibling = os.path.join(box, 'guard-sibling'); g(box, 'clone', '-q', main, sibling)
        refused = cli.checkout_refusal(sibling) or ''
        t('then any other checkout is refused, with the way to move the hub', main.replace(os.path.expanduser('~'), '~') in refused and 'uninstall there first' in refused, refused)
        with open(cli.CHECKOUT, 'w') as f: json.dump({'path': os.path.join(box, 'gone')}, f)
        t('a recorded checkout that no longer holds the hub refuses nothing', cli.checkout_refusal(sibling) is None)
        cli.register_checkout()
        variant = os.path.join(os.path.dirname(main), os.path.basename(main).upper())
        if os.path.exists(variant):
            t('on a disk that ignores case, the recorded checkout named in other case is still it', cli.checkout_refusal(variant) is None,
              cli.checkout_refusal(variant))

        cli.HOME = sibling
        before = files(box, L.SHARED)
        code, words = said(cli.install, dry=True)
        t('install --dry from another checkout: refused, exit 2', code == 2 and 'nothing installed' in words, words)
        with patch.object(cli, 'sandboxed', return_value=None), patch.object(cli, 'LOGS', os.path.join(box, 'guard-logs')):
            code, words = said(cli.install)
        t('install from another checkout: refused, exit 2, nothing written in the state folder or anywhere here',
          code == 2 and 'nothing installed' in words and files(box, L.SHARED) == before, words)
        with patch.object(cli, 'sandboxed', return_value=None):
            code, words = said(cli.uninstall)
        t('uninstall from another checkout: refused, nothing removed', code == 2 and 'nothing uninstalled' in words
          and files(box, L.SHARED) == before, words)
        real = cli.PLIST, L.MODELS
        cli.PLIST, L.MODELS = os.path.join(box, 'guard-agent.plist'), os.path.join(box, 'guard-settings.json')
        try:
            with patch.object(cli, 'sandboxed', return_value=None), patch.object(cli, 'LOGS', box), patch.object(cli, '_loaded', return_value=False), \
                 patch.object(cli, '_fitted', return_value=models.first_settings([dict(type='embedding', modelKey='embedding/one')], 32)), \
                 patch.object(deploy, 'install_gateway', return_value=(3, 'sandbox stop')) as start:
                code, words = said(cli.install, plugin=True)
        finally: cli.PLIST, L.MODELS = real
        t('a plugin install is not refused and records nothing (Claude Code keeps the plugin where it will)',
          start.called and code == 3 and cli.registered_checkout() == main, (code, words[-200:]))
        os.remove(cli.CHECKOUT)
        cli.PLIST, L.MODELS = os.path.join(box, 'guard-agent.plist'), os.path.join(box, 'guard-settings.json')
        try:
            with patch.object(cli, 'sandboxed', return_value=None), patch.object(cli, 'LOGS', box), patch.object(cli, '_loaded', return_value=False), \
                 patch.object(cli, '_fitted', return_value=models.first_settings([dict(type='embedding', modelKey='embedding/one')], 32)), \
                 patch.object(deploy, 'install_gateway', return_value=(3, 'another install is in progress')) as start:
                code, words = said(cli.install)
        finally: cli.PLIST, L.MODELS = real
        t('a first install whose deploy is refused (busy) records no checkout', start.called and code == 3 and cli.registered_checkout() is None,
          (code, words[-200:]))
        with open(cli.CHECKOUT, 'w') as f: json.dump({'path': main}, f)
        code, words = said(cli.publish, [])
        t('push from another checkout: refused', code == 1 and 'nothing published' in words and 'runs the hub from' in words, words)

        cli.HOME = main
        g(main, 'checkout', '-q', '-b', 'feature')
        code, words = said(cli.commit_release, [])
        t('a release off the default branch: refused', code == 2 and 'releases are made on main, not feature' in words, words)
        g(main, 'checkout', '-q', 'main')
        g(origin, 'branch', 'trunk', 'main'); g(origin, 'symbolic-ref', 'HEAD', 'refs/heads/trunk')
        code, words = said(cli.commit_release, ['--dry'])
        t("the default branch is origin's own, not a local guess", code == 2 and 'releases are made on trunk, not main' in words, words)
        g(origin, 'symbolic-ref', 'HEAD', 'refs/heads/main')
        elsewhere = os.path.join(box, 'guard-elsewhere'); g(box, 'clone', '-q', origin, elsewhere)
        g(elsewhere, 'tag', '-a', 'v1.0.5', '-m', 'Release 1.0.5'); g(elsewhere, 'push', '-q', 'origin', 'v1.0.5')
        code, words = said(cli.commit_release, ['--dry'])
        t('a version below one tagged on origin: refused', code == 2 and 'origin has v1.0.5, above v1.0.1' in words, words)
        code, words = said(cli.commit_release, ['--version', '1.0.5'])
        t('a version already tagged on origin: refused, nothing stamped', code == 2 and 'already tagged on origin' in words
          and g(main, 'tag', '--list', 'v1.0.5') == '' and g(main, 'log', '-1', '--format=%s') == 'two', words)
        g(main, 'remote', 'set-url', 'origin', os.path.join(box, 'no-such-origin.git'))
        code, words = said(cli.commit_release, ['--version', '1.0.6'])
        t("origin's tags unreadable: refused", code == 2 and 'could not be read' in words, words)
        code, words = said(cli.commit_release, ['--version', '1.0.6', '--offline', '--dry'])
        t('--offline: not read, so not refused', code == 0 and 'would tag v1.0.6' in words, words)
        g(main, 'remote', 'set-url', 'origin', origin)
        code, words = said(cli.commit_release, ['--version', '1.0.6'])
        t('a free version above every tag on origin: stamped and tagged locally, origin untouched',
          code == 0 and g(main, 'tag', '--list', 'v1.0.6') == 'v1.0.6' and 'v1.0.6' not in g(main, 'ls-remote', '--tags', 'origin'), words)
    finally:
        cli.HOME = saved_home
        for k, v in saved_env.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v
        if os.path.exists(cli.CHECKOUT): os.remove(cli.CHECKOUT)


def test_first_settings():
    print("the first settings fit this Mac: its memory and the models it has downloaded")
    from localmodels import models
    G = 2**30
    llm = lambda key, gb, ctx=131072: dict(type='llm', modelKey=key, sizeBytes=int(gb * G), maxContextLength=ctx)
    have = [llm(B, 37.75, 262144), llm('big-70b', 75), dict(type='embedding', modelKey='embed', sizeBytes=int(0.08 * G), maxContextLength=2048)]
    s = models.first_settings(have, 128)
    f = s['families'].get(B, {})
    t('128 GB with the measured model: the measured default stands (2 copies, 65,536, recycling)',
      list(s['families']) == [B, 'embed'] and (f.get('copies'), f.get('context'), f.get('parallel')) == (2, 65536, 4) and f.get('recycle'), f)
    e = s['families'].get('embed', {})
    t('an embedding model downloaded: an embedding family beside it, with its own context', (e.get('kind'), e.get('key'), e.get('context')) == ('embedding', 'embed', 2048), e)
    s = models.first_settings(have + [dict(type='embedding', modelKey='text-embedding-nomic-embed-text-v1.5', sizeBytes=int(0.08 * G), maxContextLength=2048)], 128)
    t('nomic-embed-text is preferred among several', [k for k, f in s['families'].items() if f.get('kind') == 'embedding'] == ['text-embedding-nomic-embed-text-v1.5'], list(s['families']))
    s = models.first_settings(have, 64)
    f = s['families'].get(B, {})
    t('64 GB: one copy of it, since two do not fit', f.get('copies') == 1 and s['batch_at_once'] == f.get('parallel'), f)
    s = models.first_settings([llm('small-8b', 8.5, 32768), llm('mid-14b', 15)], 32)
    f = s['families'].get('mid-14b', {})
    t('32 GB without the measured model: the largest model that fits, with a context it allows',
      list(s['families']) == ['mid-14b'] and f.get('copies') == 1 and f.get('context') == 32768 and f.get('key') == 'mid-14b', s['families'])
    s = models.first_settings([llm('small-8b', 8.5, 16384)], 64)
    f = s['families'].get('small-8b', {})
    t("a model's own context limit is never passed", f.get('context') == 16384 and f.get('copies') == 2, f)
    s = models.first_settings([llm('big-70b', 75)], 16)
    t('nothing fits: no family, and the reason is said', s['families'] == {} and 'why' in s, s.get('why'))
    s = models.first_settings(None, 128)
    t('no list of models (no lms): no family, and the reason is said', s['families'] == {} and 'lms' in s.get('why', ''), s.get('why'))
    t('every first settings file reads back as JSON', all(json.loads(json.dumps(models.first_settings(h, m))) for h, m in ((have, 128), (None, 8))))


def test_runs():
    print("runs: a whole run's progress and time left, from what the program says and the speed measured on this Mac")
    from localmodels import runs
    now = 1_000_000.0

    def rec(at, seconds=60, status=200, project='proj', **kw):
        return dict(at=at, seconds=seconds, status=status, project=project, kind='batch', **kw)
    t('the step words "extract files 8 of 360" read as a phase, its item and its size', runs.parse_step('extract files 8 of 360') == ('extract files', 8, 360)
      and runs.parse_step('reading chapter 3') is None and runs.parse_step(None) is None)
    t('the run headers read whole, and nonsense is dropped', runs.from_headers({'X-Run': 'report', 'X-Run-Total': '420', 'X-Run-Done': '17'}) == dict(run='report', run_total=420, run_done=17)
      and runs.from_headers({'X-Run': 'report', 'X-Run-Total': 'lots', 'X-Run-Done': '-3'}) == dict(run='report') and runs.from_headers({}) == {})

    # a run that says its size: 100 units, 1 unit finished every 30 s for the last 20 minutes (40 done)
    rows = [rec(now - 1200 + 30 * k + 30, run='report', run_total=100, run_done=k, step=f'extract {k + 1} of 100') for k in range(40)]
    g = runs.progress(rows, now=now)
    r = g.get(('proj', 'report'), {})
    t('a run with headers: done and total as the program said, the percent', (r.get('done'), r.get('total'), r.get('pct')) == (39, 100, 39), r)
    t('its time left comes from the speed measured in this run: 61 units at 30 s each, about 30 min', r.get('left') and 1650 <= r['left'] <= 2000, r.get('left'))
    t("it starts when the run's first request began, not when the model was loaded", abs(r.get('started', 0) - (now - 1200 + 30 - 60)) < 1, r.get('started'))
    t('the phase it is in now comes from the step', r.get('phase') == 'extract', r.get('phase'))
    t('the finish time is now plus the time left (the dash shows it in local time)', r.get('finish') == now + r.get('left', -1), (r.get('finish'), r.get('left')))
    t('a run that names itself is the whole batch; a phase from step words is only that phase', r.get('scope') == 'whole run', r.get('scope'))

    # the batch and the job inside it: 150 units in all, the 100-item extract phase done, now 10 of 50 checks done
    two = [rec(now - 4000 + 30 * k, run='report', run_total=150, run_done=k, step=f'extract {k + 1} of 100') for k in range(100)] + \
          [rec(now - 600 + 60 * k, run='report', run_total=150, run_done=100 + k, step=f'check {k + 1} of 50') for k in range(10)]
    r = runs.progress(two, now=now)[('proj', 'report')]
    j = r.get('job') or {}
    t('a batch carries the job it is on now: its name, done and size', (j.get('name'), j.get('done'), j.get('total')) == ('check', 10, 50), j)
    t('the job has its own bar, time left and finish, from its own pace (40 checks at ~60 s, about 40 min)',
      j.get('pct') == 20 and j.get('left') and 2000 <= j['left'] <= 3000 and j.get('finish') == now + j['left'], j)
    t("the batch still runs to its own end: its time left is at least the job's",r.get('left') and r['left'] >= j['left'], (r.get('left'), j.get('left')))

    # twice as fast lately: the estimate follows the recent speed, not the run's average
    fast = [rec(now - 3600 + 60 * k + 60, run='r2', run_total=200, run_done=k) for k in range(40)] + \
           [rec(now - 1200 + 15 * k + 15, run='r2', run_total=200, run_done=40 + k) for k in range(80)]
    r = runs.progress(fast, now=now)[('proj', 'r2')]
    t('after a speed-up the estimate follows the recent speed (81 left at ~15 s, about 20 min, not 40)', 1000 <= r['left'] <= 1500, r['left'])

    # the same run name came earlier today and took 10 s a unit; a new run has just begun
    before = [rec(now - 7200 + 10 * k + 10, run='nightly', run_total=50, run_done=k) for k in range(50)]
    hist = runs.history(before)
    begun = [rec(now - 5, seconds=5, run='nightly', run_total=60, run_done=0)]
    r = runs.progress(before + begun, now=now, history=hist)[('proj', 'nightly')]
    t("a new run of the same name: a fresh start, not the old one's count", (r.get('done'), r.get('total')) == (0, 60), r)
    t('before its first unit is done, the estimate comes from the last run of that name on this Mac (60 x 10 s)', r.get('left') and 500 <= r['left'] <= 700 and r.get('basis') == 'the last run', r)
    again = [rec(now - 400 + 5 * k, seconds=5, run='nightly', run_total=60, run_done=k) for k in range(60)] + \
            [rec(now - 50 + 5 * k, seconds=5, run='nightly', run_total=60, run_done=k) for k in range(4)]
    r = runs.progress(again, now=now)[('proj', 'nightly')]
    t('the same run started again two minutes after it ended: its count drops back, so it is a new run (3 done, not 59)', r['done'] == 3, r['done'])
    r = runs.progress(begun, now=now, history={})[('proj', 'nightly')]
    t('no earlier run and nothing done yet: no made-up number, it says it is estimating', r.get('left') is None and r.get('finish') is None and r.get('basis') == 'estimating after the first one', r)

    # the same work on a slower Mac: the estimate is that Mac's own, nothing assumed
    slow = [rec(now - 1200 + 120 * k + 120, run='report', run_total=100, run_done=k) for k in range(10)]
    r = runs.progress(slow, now=now)[('proj', 'report')]
    t('a Mac four times slower gets an estimate four times longer, from its own measurements', r['left'] >= 4 * 1650, r['left'])

    # a run's work lately (runs.stats): per item and per request, where its requests answer now, and what failed
    work = [rec(now - 3000 + 120 * k, seconds=260, paused=60, waited=20 if k % 2 else 0, run='report', run_total=100, run_done=k, completion_tokens=1000,
                prompt_tokens=3000, copy='fam on m4' if k % 5 == 0 else 'fam') for k in range(25)]
    work += [rec(now - 60, seconds=5, status=503, run='report', run_total=100, run_done=24), rec(now - 30, seconds=5, status=499, run='report', run_total=100, run_done=24),
             rec(now - 50, seconds=100, run='other run', run_total=10, run_done=3, completion_tokens=999)]
    marks = [dict(project='proj', run='report', state='answering', copy='fam'), dict(project='proj', run='report', state='answering', copy='fam on m4'),
             dict(project='proj', run='report', state='queued'), dict(project='proj', run='report', state='paused'),
             dict(project='else', run='report', state='answering', copy='fam')]
    s = getattr(runs, 'stats', lambda *a, **k: {})(work, marks, 'proj', 'report', started=now - 3200, now=now)
    t('a run lately, from its own requests only: 24 items in 3,200 s (27 an hour, 133 s an item), 25 answered requests (1.04 an item), 1,000 tokens written each',
      s.get('window') == 3200 and s.get('items') == 24 and round(s.get('items_h') or 0) == 27 and round(s.get('s_item') or 0) == 133
      and s.get('requests') == 25 and round(s.get('req_item') or 0, 2) == 1.04 and round(s.get('tok_item') or 0) == 1042 and round(s.get('tok_s') or 0, 1) == 7.8, s)
    t('its requests: the median time answering (less the queue) and in the queue; a refusal counted as failed, a client that left is not',
      s.get('median_s') == 200 and s.get('median_wait') == 0 and s.get('failed') == 1 and s.get('failed_by') == {'503': 1}, s)
    t('where it is answering now, by Mac, and how many of its requests wait; another project\'s run of the same name is not counted',
      s.get('answering') == 2 and s.get('queued') == 1 and s.get('where') == {'this Mac': 1, 'm4': 1}, s)
    pace = s.get('pace') or []
    t('its pace: the items it finished in each twelfth of the window, which add up to its items; none before its first request',
      len(pace) == 12 and sum(pace) == 24 and pace[0] == 0 and s.get('pace_step') == 3200 / 12 and max(pace) <= 3, (pace, s.get('pace_step')))

    # no headers: a step that says "N of M" still gives the phase's progress (8 at once, items finishing out of order)
    ph = []
    for k in range(24):
        n = k + 1
        ph.append(rec(now - 600 + 25 * k, seconds=200, step=f'extract files {n} of 360'))
    ph.append(rec(now - 30, seconds=30, status=503, step='extract files 25 of 360'))
    r = runs.progress(ph, now=now).get(('proj', 'extract files'), {})
    t('a phase from the step words alone: items answered count as done, a failed one does not', (r.get('done'), r.get('total'), r.get('kind')) == (24, 360, 'phase'), r)
    t('and it too gets a time left, from its own pace', r.get('left') and r['left'] > 0, r.get('left'))
    t('a phase says its estimate covers that phase only', r.get('scope') == 'this phase' and r.get('finish') == now + r['left'], (r.get('scope'), r.get('finish')))
    inf = [dict(project='proj', since=now - 3, run='report', run_total=100, run_done=41, step='extract 42 of 100')]
    r = runs.progress(rows, inflight=inf, now=now)[('proj', 'report')]
    t('a request still in flight moves the count on at once', r['done'] == 41, r['done'])
    old = [rec(now - 5 * 3600, run='gone', run_total=10, run_done=3)]
    t('a run nobody has touched for an hour is not shown as running', ('proj', 'gone') not in runs.progress(old, now=now))
    mixed = [rec(now - 900 + 30 * k, step=f'extract {k + 1} of 9') for k in range(3)] + \
            [rec(now - 600 + 30 * k, run='extract', run_total=9, run_done=3 + k) for k in range(3)]
    try: g, h, err = runs.progress(mixed, now=now), runs.history(mixed), None
    except Exception as e: g, h, err = {}, {}, e
    r = g.get(('proj', 'extract'), {})
    t('a phase from step words and a run (X-Run) of the same name are kept apart: no error, and the run is the one shown',
      err is None and r.get('kind') == 'run' and (r.get('done'), r.get('total')) == (5, 9), repr(err) if err else r)

    from localmodels import dash
    marks = [dict(state=state, since=10, **extra) for state, extra in (
        ('queued', {'cands': ['a']}), ('queued', {'wait_for': 'context budget'}), ('held: reloading after a crash', {}),
        ('paused', {'paused_at': 12}), ('answering', {}))]
    records = [dash.request_blocker(m) for m in marks]
    t('admission, recovery, and pauses carry distinct reasons and a resume requirement',
      [b['reason'] if b else None for b in records] == ['waiting for a slot', 'context budget', 'reloading after a crash', 'paused; resume required', None]
      and records[3]['automatic'] is False and records[3]['since'] == 12)
    from localmodels import gateway
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, 'mark.json')
        mark = dict(state='queued', since=1)
        gateway.mark_write(path, mark)
        first = mark.get('blocker', {}).copy()
        gateway.mark_write(path, mark)
        t('admission timestamps persist across writes until the reason changes',
          first.get('reason') == 'waiting for admission' and first == mark.get('blocker'))
        mark.update(state='held: instance being recycled')
        gateway.mark_write(path, mark)
        t('recovery is timed independently of admission', mark.get('blocker', {}).get('since', 0) > first.get('since', 0))
        mark.update(state='answering')
        gateway.mark_write(path, mark)
        t('an answering request carries no blocker', 'blocker' not in mark)
        gateway.mark_done(path)
    real = dash.live_runs
    dash.live_runs = lambda: {('lab', 'survey'): dict(kind='run', project='lab', name='survey', done=153, total=842, pct=18, started=100.0,
                                                         job=dict(name='extract files', done=105, total=360))}
    try:
        rows = [dict(project='lab', lease=True, batch=dict(name='', done=105, total=360, pct=29, left=None, now=[]), job=None, since=200.0)]
        dash.attach_runs(rows)
        live = dash.live_runs()
        live['lab', 'second'] = dict(live['lab', 'survey'], name='second')
        dash.live_runs = lambda: live
        processes = [dict(project='lab', runs=xs, lease=True) for xs in
                     (['second'], ['survey'], ['second', None], [None], ['survey', 'second'], [], ['missing'])]
        dash.attach_runs(processes)
        t('each process gets only its named run; ambiguous, unnamed, and unmatched processes get none',
          [(p.get('batch') or {}).get('name') for p in processes] == ['second', 'survey', None, None, None, None, None])
    finally: dash.live_runs = real
    from unittest.mock import patch
    from contextlib import ExitStack
    from localmodels import cli
    probe = cli.readiness_probe([dict(id='embed', state='IDLE', type='embedding')])
    t('an embedding-only check probes embeddings instead of sending a chat completion',
      probe == ('embeddings', dict(model='embed', input='OK'), 'data')
      and cli.readiness_probe([dict(id='embed', state='LOADING', type='embedding')]) is None)
    marks = [dict(project='lab', pid=4, state='queued', run='survey'), dict(project='lab', pid=4, state='paused'),
             dict(project='lab', pid=5, state='held: instance being recycled', run='second'),
             dict(project='other', pid=4, state='queued', run='other')]
    with ExitStack() as stack:
        for owner, name, value in [(dash, 'live_runs', live), (dash, 'lmstudio', dict(models=[])),
                                   (dash, 'every', {}), (dash, 'gateway_pids', set()), (dash.sessions, 'root_title', (None, None)),
                                   (llmshare, 'inflight', marks), (llmshare, 'leases', [])]:
            stack.enter_context(patch.object(owner, name, return_value=value))
        clients = {(c['project'], c['pid']): c for c in dash.users(shown=False)}
    mixed, one = clients['lab', 4], clients['lab', 5]
    t('mixed named and unnamed work on one process gets no pause control', mixed['batch'] is None and mixed['pause_key'] is None)
    t('a blocked run is not queued and the key targets exactly that project and run',
      (one['blocked'], one['waiting'], one['pause_key'], one['pause_scope']) == (1, 0, runs.pause_key('lab', 'second'), 'run')
      and 'instance being recycled' in dash.client_state(one) and 'queued' not in dash.client_state(one))
    t('one pid can submit for separate projects', clients['other', 4]['pause_key'] == runs.pause_key('other', 'other'))
    with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
        with open(os.path.join(folder, 'plan.json'), 'w') as f: json.dump(dict(jobs=['a', 'b']), f)
        with open(os.path.join(folder, 'a.json'), 'w') as f: json.dump(dict(seconds=5), f)
        lease = dict(project='lab', pid=9, kind='ask', models=[], since=1.0, log_dir=folder)
        for owner, name, value in [(dash, 'live_runs', {}), (dash, 'lmstudio', dict(models=[])), (dash, 'every', {}), (dash, 'gateway_pids', set()),
                                   (dash.sessions, 'root_title', (None, None)), (llmshare, 'inflight', []), (llmshare, 'leases', [lease])]:
            stack.enter_context(patch.object(owner, name, return_value=value))
        told = next(c for c in dash.users(shown=False) if c['pid'] == 9)['batch'] or {}
    t("a client's log folder shows its progress on its row", (told.get('done'), told.get('total')) == (1, 2), told)
    b, j = rows[0]['batch'], rows[0]['job']
    t("a step's own lease counts never hide the named run: the run (X-Run) is the batch, the step's phase the job",
      b['name'] == 'survey' and (b['done'], b['total']) == (153, 842) and (j['name'], j['total']) == ('extract files', 360) and rows[0]['since'] == 100.0, rows[0])
    from localmodels import errors
    dash.live_runs = lambda: 1 / 0
    rows = [dict(project='lab', batch=None, job=None, since=200.0)]
    try: dash.attach_runs(rows); err = None
    except Exception as e: err = e
    finally: dash.live_runs = real
    t('progress that cannot be read leaves the client rows as they are, and the error is recorded',
      err is None and rows[0]['since'] == 200.0 and any('run progress' in x['where'] for x in errors.recent(5)), repr(err) if err else errors.recent(5))

def test_maintenance(box):
    print('maintenance: announced, on, the keeper standing down, the models put back after, the notice for every session')
    from localmodels import llmshare as L, maint, models
    maint.FILE = os.path.join(box, 'maintenance.json')
    now = time.time()
    t('nothing announced: nothing said', maint.read() is None and maint.notice() == '' and maint.header(None) is None)
    maint.announce(start=now + 600, minutes=30, why='updating LM Studio')
    m = maint.read(now=now)
    t('announced for 10 minutes from now: the phase, its end, plain words with the local time',
      m['phase'] == 'announced' and m['end'] == m['start'] + 1800 and time.strftime('%H:%M', time.localtime(now + 600)) in maint.words(m, now=now)
      and 'updating LM Studio' in maint.words(m, now=now), maint.words(m, now=now))
    t('the header says the same for programs', maint.header(m, now=now).startswith('announced; starts=') and 'why=updating LM Studio' in maint.header(m, now=now), maint.header(m, now=now))
    t('the notice for Claude sessions names the time and what to do', 'maintenance' in maint.notice(now=now) and 'Retry-After' in maint.notice(now=now), maint.notice(now=now))
    m = maint.read(now=now + 700)
    t('at its start it is on, and Retry-After runs to its end', m['phase'] == 'on' and abs(maint.retry_after(m, now=now + 700) - 1700) <= 1, maint.retry_after(m, now=now + 700))
    t('running past its end: Retry-After a minute, and the words say it runs over', maint.retry_after(maint.read(now=now + 3000), now=now + 3000) == 60
      and 'over' in maint.words(maint.read(now=now + 3000), now=now + 3000), maint.words(maint.read(now=now + 3000), now=now + 3000))
    t('a reason with odd characters is cleaned for the header', '\n' not in maint.header(maint.announce(start=now, minutes=5, why='a\nb;c'), now=now))
    prev = maint.end()
    t('off: the record comes back (with what was loaded before), nothing is announced after', prev and maint.read() is None, prev)

    print('maintenance: the command line, read as a person means it')
    from localmodels import cli
    P = lambda s: cli.maintenance_args(s.split(), now=now)
    t('"in 2 hours" starts in 120 minutes; "now for 1.5h" lasts 90; units in words or letters',
      P('in 2 hours')[0] == now + 7200 and P('now for 1.5h')[2] == 90 and P('in 90 min for 2h')[0:3:2] == (now + 5400, 120), (P('in 2 hours'), P('now for 1.5h')))
    t('words of the reason are never read as times: "update now available", "restart after update"',
      P('at 23:59 for 30m update now available')[0] == cli._at('23:59') and P('at 23:59 for 30m update now available')[3] == 'update now available'
      and P('in 15m for 30m restart after update')[1] is False and P('in 15m for 30m restart after update')[3] == 'restart after update', P('in 15m for 30m restart after update'))
    t('"scheduled maintenance" keeps both words', P('now scheduled maintenance')[3] == 'scheduled maintenance', P('now scheduled maintenance'))
    bad = []
    for s in ('in soon', 'for ever now', 'in 2 fortnights', 'at 25:00'):
        try: P(s); bad.append(s)
        except ValueError: pass
    t('a time word whose value cannot be read is refused, nothing set', not bad, bad)

    print('maintenance after the batches: it starts when no batch has sent a request for 2 minutes')
    maint.announce(after_batches=True, minutes=20, why='reboot')
    t('waiting for the batches: phase says so, nothing refused yet', maint.read()['phase'] == 'waiting' and 'batch traffic drains' in maint.words(maint.read()))
    busy = [dict(kind='batch', since=now - 5)]
    t('a batch request in flight: it waits', maint.tick(busy, [], now=now) is False and maint.read()['phase'] == 'waiting')
    t('a batch answered a minute ago: it still waits', maint.tick([], [dict(kind='batch', at=now - 60)], now=now) is False)
    t('no batch for 2 minutes (a chat does not count): it starts, and runs its 20 minutes from then',
      maint.tick([dict(kind='chat', since=now - 1)], [dict(kind='batch', at=now - 130)], now=now) is True and maint.read(now=now)['phase'] == 'on'
      and abs(maint.read(now=now)['end'] - (now + 1200)) < 2, maint.read(now=now))
    maint.end()

    print('maintenance and the keeper: it stands down while on, and puts the models back after')
    real = L.loaded, L.api_models, L.busy_slots, L.settings, models.load, models.unload, models._lms, models.free_gb, models.ensure_server, crashes.MISS, L.SWAP_LOCK, L.read_ok, models.gpu
    L.read_ok = lambda: True
    fam = {B: dict(key=B, copies=2, context=65536, parallel=4, recycle=False)}
    L.settings = lambda: dict(families=fam, batch_at_once=8, headroom_gb=8)
    L.SWAP_LOCK = os.path.join(box, 'swap2.lock'); crashes.MISS = 0.3
    listing = [[row(B), row(C2)]]
    L.loaded = _sandbox.listing(lambda fresh=False, force=False: list(listing[0]))
    L.api_models = lambda timeout=3: {r['id']: 65536 for r in listing[0]}
    L.busy_slots = lambda: {}
    loads, starts = [], []
    models.load = lambda key, ident, context, parallel: (loads.append(ident), crashes.loaded_now([ident]), (True, 'ok'))[2]
    models.unload = lambda ident: (True, '')
    models._lms, models.free_gb, models.gpu = (lambda *a, **k: (True, '')), (lambda: 100.0), big_gpu
    models.ensure_server = lambda *a, **k: starts.append(1) or True
    reset(time.time() - 600)
    crashes_before = sum(1 for l in open(crashes.RECORD) if '"crash"' in l) if os.path.exists(crashes.RECORD) else 0
    maint.announce(start=time.time() - 1, minutes=30, why='updating LM Studio')
    words = models.keep()
    t('on: the keeper notes what is loaded and stands down', maint.read()['before'] == [B] and any('maintenance' in w for w in words), (maint.read().get('before'), words))
    listing[0] = [row(B)]
    models.keep(); time.sleep(0.4); words = models.keep()
    t('on: a copy gone (LM Studio restarting) is not loaded again, and no server is started', not loads and not starts, (loads, words))
    listing[0] = []                                            # LM Studio came back with nothing loaded
    words = models.end_maintenance()
    t('off: the families loaded before are loaded again (first copy; the keeper adds the rest), the server started first',
      loads == [B] and starts and any('reloaded after maintenance' in w for w in words), (loads, words))
    crashes_after = sum(1 for l in open(crashes.RECORD) if '"crash"' in l) if os.path.exists(crashes.RECORD) else 0
    t('nothing that went away during maintenance is recorded as a crash', crashes_after == crashes_before, (crashes_before, crashes_after))
    L.loaded, L.api_models, L.busy_slots, L.settings, models.load, models.unload, models._lms, models.free_gb, models.ensure_server, crashes.MISS, L.SWAP_LOCK, L.read_ok, models.gpu = real


def test_switch_off(box):
    print('switched off: requests refused, every instance unloaded once idle, nothing loaded or started, then on again')
    from localmodels import llmshare as L, maint, models
    maint.OFF, maint.SWITCHING = os.path.join(box, 'off.json'), os.path.join(box, 'switching.json')
    real = (L.loaded, L.api_models, L.busy_slots, L.settings, models.load, models.unload, models._lms, models.free_gb, models.ensure_server,
            models.server_up, crashes.MISS, L.SWAP_LOCK, L.read_ok, L.inflight, L.swap_blockers, models.gpu)
    L.read_ok = lambda: True
    fam = {B: dict(key=B, copies=2, context=65536, parallel=4, recycle=False)}
    L.settings = lambda: dict(families=fam, batch_at_once=8, headroom_gb=8)
    L.SWAP_LOCK = os.path.join(box, 'swap3.lock'); crashes.MISS = 0.3
    api = {'ids': {B: 65536, C2: 65536}}
    L.loaded = _sandbox.listing(lambda fresh=False, force=False: [row(i) for i in api['ids']])
    L.api_models = lambda timeout=3: dict(api['ids'])
    L.busy_slots = lambda: {}
    flight, held = [dict(kind='batch', since=time.time())], {'by': []}
    L.inflight = lambda: list(flight)
    L.swap_blockers = lambda ids, **k: list(held['by'])
    loads, unloads, starts = [], [], []
    def fake_load(key, ident, context, parallel):
        loads.append(ident); crashes.loaded_now([ident]); api['ids'] = dict(api['ids'], **{ident: 65536}); return True, 'ok'
    def fake_unload(ident):                                   # LM Studio resolves a bare model key to its oldest instance
        unloads.append(ident); took = C2 if ident == B and C2 in api['ids'] else ident
        api['ids'] = {k: v for k, v in api['ids'].items() if k != took}; return True, ''
    models.load, models.unload = fake_load, fake_unload
    models._lms, models.free_gb, models.gpu, models.server_up = (lambda *a, **k: (True, '')), (lambda: 100.0), big_gpu, (lambda *a, **k: True)
    models.ensure_server = lambda *a, **k: starts.append(1) or True
    reset(time.time() - 600)
    crashes_before = sum(1 for l in open(crashes.RECORD) if '"crash"' in l) if os.path.exists(crashes.RECORD) else 0

    held['by'] = ['analysis holds a lease on qwen/qwen3.6-35b-a3b']
    code, body = models.switch_off()
    t('a run holds a lease: refused (409) and nothing changes', code == 409 and 'analysis' in body['error'] and maint.switched_off() is None, (code, body))
    code, body = models.switch_off(force=True)
    m = maint.read()
    t('forced: switched off, read as maintenance on with no end, 503 for 5 minutes, the header a front reads as maintenance',
      code == 200 and m['off'] and m['phase'] == 'on' and maint.on() and maint.retry_after(m) == maint.OFF_RETRY
      and maint.header(m).startswith('on') and 'switched off' in maint.words(m) and maint.read()['before'] == [B], (code, m))
    t('the Claude Code hook stays silent while switched off', maint.notice() == '')
    t('the screens see the switch-off under way, with the requests it waits for', maint.view()['inflight'] == 1 and not maint.view()['unloaded'], maint.view())
    words = models.keep()
    t('a request in flight: nothing unloaded yet, and it says so', not unloads and any('waiting for 1 request' in w for w in words), words)
    flight.clear()
    words = models.keep()
    t('idle: every instance unloaded (replica 2 first), seen gone from the listing, recorded done',
      unloads[0] == C2 and not api['ids'] and maint.switched_off().get('unloaded') and any('no instance listed' in w for w in words), (unloads, words))
    api['ids'] = {B: 65536}                                     # a person loads one by hand while switched off
    unloads.clear(); words = models.keep(); time.sleep(0.4); words = models.keep()
    t('then: a model loaded by hand is left alone, no replica is added, nothing started', not unloads and not loads and not starts, (unloads, loads, words))
    api['ids'] = {}
    models.keep(); time.sleep(0.4); words = models.keep()
    t('an instance that goes away while off is not reloaded as a crash', not loads and not starts, (loads, words))
    t('switching off twice keeps the first record', models.switch_off()[1].get('note') == 'already switched off')
    seen = {}
    def watch_load(key, ident, context, parallel):
        seen['during'] = maint.switching(); return fake_load(key, ident, context, parallel)
    models.load = watch_load
    words = models.switch_on()
    models.load = fake_load
    sw = maint.switching()
    t('the screens see the switch-on: loading (with its families) while it loads, then done and ok with what came of it',
      (seen.get('during') or {}).get('phase') == 'loading' and seen['during']['families'] == [B] and sw and sw['phase'] == 'done' and sw['ok'] and 'loaded' in sw['words'], (seen, sw))
    t('the outcome is shown for a while, then no more', maint.switching(now=time.time() + maint.SHOWN_FOR + 1) is None)
    t('on: the record goes, the families loaded before are loaded (first replica), the server started first',
      maint.switched_off() is None and maint.read() is None and loads == [B] and starts and any('switched on' in w for w in words), (loads, words))
    crashes_after = sum(1 for l in open(crashes.RECORD) if '"crash"' in l) if os.path.exists(crashes.RECORD) else 0
    t('nothing unloaded while off is recorded as a crash', crashes_after == crashes_before, (crashes_before, crashes_after))
    t('on when not off: says so, loads nothing', models.switch_on() == ['the local models were not switched off'] and loads == [B])
    (L.loaded, L.api_models, L.busy_slots, L.settings, models.load, models.unload, models._lms, models.free_gb, models.ensure_server,
     models.server_up, crashes.MISS, L.SWAP_LOCK, L.read_ok, L.inflight, L.swap_blockers, models.gpu) = real

def test_watchdog():
    print("the watchdog: an instance still listed whose engine stopped (LM Studio's log), read per instance")
    from localmodels import watchdog
    log = ['[2026-11-13 03:38:30][INFO][qwen/qwen3.6-35b-a3b] Prompt processing progress: 99.3%',
           '[2026-11-13 03:38:37][INFO][qwen/qwen3.6-35b-a3b] Done reasoning. Reasoned for 0.2 seconds.',
           '[2026-11-13 03:38:40][INFO][qwen/qwen3.6-35b-a3b:2] Generated prediction: {',
           '  "id": "chatcmpl-x",',
           '[2026-11-13 03:38:53][INFO][qwen/qwen3.6-35b-a3b] Running chat completion on conversation with 2 messages.',
           '[2026-11-13 03:38:54][WARN][qwen/qwen3.6-35b-a3b] Reasoning setting \'low\' is not supported by model',
           '[2026-11-13 03:38:55][INFO][qwen/qwen3.6-35b-a3b] Running Anthropic messages API on conversation with 3 messages.',
           '[2026-11-13 03:38:56][INFO][qwen/qwen3.6-35b-a3b] Generating synchronous v1/responses response',
           '[2026-11-13 03:39:02][INFO][LMSAuthenticator][Client=lms-cli][Endpoint=listLoaded] Listing loaded models',
           '[2026-11-13 03:39:05][DEBUG] Received request: GET to /api/v0/models']
    ctx = {}
    crashes.parse(log, ctx)
    T = lambda s: time.mktime(time.strptime('2026-11-13 ' + s, '%Y-%m-%d %H:%M:%S'))
    t("each instance's last engine line; the server's lines on taking a request (any API) and its WARN lines do not count",
      ctx.get('engine', {}).get(B) == T('03:38:37') and ctx['engine'].get(C2) == T('03:38:40'), ctx.get('engine'))
    t('the last engine step and the last line of any kind', ctx.get('step') == T('03:38:30') and ctx.get('line') == T('03:39:05'), (ctx.get('step'), ctx.get('line')))
    fams, listed = {B: {}}, {B, C2}
    now = T('03:41:00')
    eng = {B: T('03:38:37'), C2: T('03:40:59')}
    mark = lambda c, s, ep='completions', answer=3000: dict(state='answering', copy=c, answering_since=s, ep=ep, answer=answer)
    hung = [mark(B, T('03:37:58')), mark(B, T('03:38:03')), mark(B, T('03:38:22')), mark(B, T('03:38:53'))]
    got = watchdog.look(hung + [mark(C2, T('03:40:30'))], eng, T('03:41:00'), T('03:41:00'), fams, listed, now=now)
    t('a request sent 127 s ago and no engine line since (the first-token rule): stalled, in words; its busy sibling is not',
      list(got) == [B] and 'after a request was sent' in got[B][0] and got[B][1] == 4, got)
    got = watchdog.look(hung, eng, T('03:40:40'), T('03:40:40'), fams, listed, now=now)
    t('...measured against the newest line LM Studio wrote, not the clock: 107 s of log is not yet a stall', got == {}, got)
    t("...and nothing at all while LM Studio's log has shown no engine step within a day", watchdog.look(hung, eng, now, now - 90000, fams, listed, now=now) == {})
    eng2 = dict(eng, **{B: T('03:38:54')})
    t('an engine line after the newest request: not the first-token rule', watchdog.look(hung, eng2, now, now, fams, listed, now=now) == {})
    four = [mark(B, T('03:28:00'))] * 4
    got = watchdog.look(four, {B: T('03:31:00')}, T('03:41:01'), T('03:41:01'), fams, listed, now=now)
    t('every slot busy and no engine line for 601 s (the silence rule): stalled', list(got) == [B] and 'with 4 requests in flight' in got[B][0], got)
    t('...600 s of silence is within the limit at 599', watchdog.look(four, {B: T('03:31:02')}, T('03:41:01'), T('03:41:01'), fams, listed, now=now) == {})
    long8k = [mark(B, T('03:28:00'), answer=8000)] + [mark(B, T('03:28:00'))] * 3
    t('an answer of 8,000 tokens in flight: the silence limit is the time it takes at 8 tokens a second (1,000 s), not 600',
      watchdog.look(long8k, {B: T('03:31:00')}, T('03:41:01'), T('03:41:01'), fams, listed, now=now) == {}
      and list(watchdog.look(long8k, {B: T('03:31:00')}, T('03:47:41'), T('03:47:41'), fams, listed, now=now)) == [B])
    unset = [mark(B, T('03:00:00'), answer=0)] * 4
    t('an answer with no max_tokens: 30 min at most, not less', watchdog.look(unset, {B: T('03:01:00')}, T('03:30:59'), T('03:30:59'), fams, listed, now=now) == {}
      and list(watchdog.look(unset, {B: T('03:01:00')}, T('03:31:01'), T('03:31:01'), fams, listed, now=now)) == [B])
    t('an embedding, a copy on a peer, an instance no longer listed, a request still queued: never judged',
      watchdog.look([mark(B, T('03:30:00'), 'embeddings'), mark(f'{B} on m4pro', T('03:30:00')), mark('gone/model', T('03:30:00')),
                     dict(state='queued', copy=None, since=T('03:30:00'))], {}, now, now, {B: {}, 'gone/model': {}}, listed, now=now) == {})
    t('a family with "watchdog": false is not judged; its own limits are taken',
      watchdog.look(hung, eng, now, now, {B: dict(watchdog=False)}, listed, now=now) == {}
      and list(watchdog.look(hung, eng, T('03:39:30'), T('03:39:30'), {B: dict(watchdog=dict(first=30))}, listed, now=now)) == [B])
    t('the defaults: 120 s to a first engine line, 600 s of silence', watchdog.thresholds({}) == dict(first=120, silent=600) and watchdog.thresholds(dict(watchdog=False)) is None)


def test_stalls(box):
    print('a stalled instance: out of routing, reloaded without a drain (its older sibling first), at most 3 an hour; a failed drain holds back no sibling')
    from localmodels import llmshare as L, models, watchdog
    real = L.loaded, L.api_models, L.busy_slots, L.settings, models.load, models.unload, models._lms, models.free_gb, models.ensure_server, L.SWAP_LOCK, L.read_ok, L.inflight, models.gpu
    L.read_ok = lambda: True
    fam = {B: dict(key=B, copies=2, context=65536, parallel=4, recycle=dict(tokens=800000, soft=560000, before_batch=0.5))}
    L.settings = lambda: dict(families=fam, batch_at_once=8, headroom_gb=8)
    L.SWAP_LOCK = os.path.join(box, 'swap4.lock')
    order, busy, flight, stuck = [B, C2], {'held': {}}, [], set()     # stuck: what LM Studio still calls GENERATING (a stalled engine)
    L.loaded = _sandbox.listing(lambda fresh=False, force=False: [row(i, state='GENERATING' if i in stuck else 'IDLE') for i in order])
    L.api_models = lambda timeout=3: {i: 65536 for i in order}
    L.busy_slots = lambda: dict(busy['held'])
    L.inflight = lambda: list(flight)
    loads, unloads = [], []
    def fake_load(key, ident, context, parallel):
        loads.append(ident); crashes.loaded_now([ident])
        if ident not in order: order.append(ident)              # loaded last: the newest instance
        return True, 'ok'
    def fake_unload(ident):                                    # LM Studio resolves a bare model key to its oldest instance
        took = order[0] if ident == B else ident
        unloads.append(took); order.remove(took); return True, ''
    models.load, models.unload = fake_load, fake_unload
    models._lms, models.free_gb, models.gpu, models.ensure_server = (lambda *a, **k: (True, '')), (lambda: 100.0), big_gpu, (lambda *a, **k: True)
    crashes.after_maintenance([row(B), row(C2)])               # a fresh picture: both loaded, nothing down, the log read from its end
    reset(time.time() - 600)
    now = time.time()
    with crashes._state() as st:                              # LM Studio's log as crashes.watch leaves it: copy 1 silent since a request was sent
        st.update(engine={B: now - 300, C2: now - 2}, log_line=now - 1, log_step=now - 1)
    flight[:] = [dict(state='answering', copy=B, answering_since=now - 250, ep='completions')] * 4
    n0 = len([r for r in crashes.records(1) if r.get('event') == 'stall'])
    stuck.add(B)
    t('the first-token rule finds copy 1 stalled: marked, recorded once', watchdog.check([row(B), row(C2)], fam) and crashes.stalled_copies() == {B}
      and len([r for r in crashes.records(1) if r.get('event') == 'stall']) == n0 + 1 and not watchdog.check([row(B), row(C2)], fam), crashes.stalled_copies())
    busy['held'] = {L._safe(B): 4}                             # its requests not yet let go: the job waits for them
    words = models.keep()
    j = recycle.job()
    t('copy 1 is the oldest, so its own stall job: not reloaded while its cut requests still hold their slots', j and j['copy'] == B and j.get('stall') and not unloads, (j, words))
    t('...the screens say it is reloading after a stall', 'reloading after a stall' in recycle.words(j) and crashes.stalled()[0]['copy'] == B, recycle.words(j))
    busy['held'] = {}; flight.clear()
    words = models.keep()
    rec = [r for r in crashes.records(1) if r.get('event') == 'loaded again' and r.get('after') == 'stall']
    t('the slots let go: unloaded and loaded again at once (LM Studio still says GENERATING), the stall over, recorded as back, not as a recycle',
      unloads == [B] and loads == [B] and recycle.job() is None and not crashes.stalled_copies() and rec, (unloads, loads, words))
    hist = [x for x in crashes.history(1) if x.get('stall')]
    t('the crash history shows the stall and its reload', hist and hist[0]['back'] and 'reloaded by the instance manager' in hist[0]['then'] and 'stalled' in crashes.brief(hist[0]), hist[:1])

    unloads.clear(); loads.clear(); order[:] = [C2, B]           # copy 1 stalls while copy 2 is the older instance
    with crashes._state() as st: st['recycle']['last'] = {}
    crashes.stall(B, 'stalled: test')
    busy['held'] = {L._safe(C2): 1}                            # copy 2 has a request of its own to finish first
    words = models.keep()
    j = recycle.job()
    busy['held'] = {}
    t("copy 1 stalled while copy 2 is older (LM Studio unloads the oldest by copy 1's name): copy 2 drains first, copy 1 stays out of routing",
      j and j['copy'] == C2 and not j.get('stall') and 'so that ' + B + ' becomes the oldest' in j['why'] and B in crashes.stalled_copies() and not unloads, (j, words))
    for _ in range(3): models.keep()
    t('then copy 2 recycled, and copy 1, now the oldest, reloaded after its stall', unloads == [C2, B] and loads == [C2, B] and not crashes.stalled_copies(), (unloads, loads))

    unloads.clear(); loads.clear(); order[:] = [B, C2]
    with crashes._state() as st:                              # copy 2 draining for a recycle, its drain never emptying
        st['recycle']['job'] = dict(copy=C2, family=B, state='draining', since=time.time() - 60, why='test', counts={}, share=1.2)
    busy['held'] = {L._safe(C2): 4}
    crashes.stall(C2, 'stalled: test')
    words = models.keep()
    t('the copy draining stalls: its job becomes a stall job, which waits STALL_GRACE at most for the slots', recycle.job().get('stall') and any('stalled while draining' in w for w in words), words)
    t('...not before', not unloads, unloads)
    with crashes._state() as st: st['recycle']['job']['stall_at'] = time.time() - recycle.STALL_GRACE - 1
    words = models.keep(); busy['held'] = {}
    t('...then reloaded although slots are still held (a program of its own can hold one on a stalled engine)', unloads == [C2] and loads == [C2] and recycle.job() is None, (unloads, words))

    unloads.clear(); loads.clear()
    for k in range(3): crashes._record(dict(at=time.time() - 60 * (k + 1), event='stall', model=B, family=B, cause='test'))
    crashes.stall(B, 'stalled: again')
    words = models.keep()
    t('a fourth stall of a family within an hour: left out of routing, not reloaded, in words for a person', not unloads and B in crashes.stalled_copies()
      and 'times within 60 min' in (recycle.held_back().get(B) or '') and 'hourly reload budget' in recycle.held_back()[B], (unloads, recycle.held_back()))
    crashes.loaded_now([B])
    t('a load of it by anyone ends the stall', not crashes.stalled_copies())

    unloads.clear(); loads.clear(); reset(time.time() - 3 * 3600); order[:] = [B, C2]
    with crashes._state() as st:                              # copy 1's drain was given up a minute ago; copy 2 is past its threshold
        st['recycle']['retry'] = {B: time.time() + 540}; st['recycle']['retry_after'] = time.time() + 540
    served(C2, 130)
    words = models.keep()
    t("one copy's given-up drain holds back no sibling: copy 2, past its threshold, is recycled meanwhile", unloads == [C2] and loads == [C2], (unloads, loads, words))
    served(B, 130); unloads.clear(); loads.clear()
    with crashes._state() as st: st['recycle']['last'] = {}
    words = models.keep()
    t('...and copy 1 waits out its own pause', not unloads, (unloads, words))
    L.loaded, L.api_models, L.busy_slots, L.settings, models.load, models.unload, models._lms, models.free_gb, models.ensure_server, L.SWAP_LOCK, L.read_ok, L.inflight, models.gpu = real
    with crashes._state() as st: st['down'], st['stalled'], st['recycle'] = {}, {}, dict(job=None, last={}, fresh={}, retry_after=0, retry={})


def test_peers_only(box):
    print('switched off to peers only: requests admitted for the peers, nothing loaded here, this Mac unloaded once its own requests end, at_once the peers alone')
    from localmodels import llmshare as L, maint, models, peers
    maint.OFF, maint.SWITCHING = os.path.join(box, 'off-p.json'), os.path.join(box, 'switching-p.json')
    real = (L.loaded, L.api_models, L.busy_slots, L.settings, models.load, models.unload, models._lms, models.free_gb, models.ensure_server,
            models.server_up, L.SWAP_LOCK, L.read_ok, L.inflight, L.swap_blockers, peers.view, peers.capacity, L.parallel_of, models.gpu)
    L.read_ok = lambda: True
    fam = {B: dict(key=B, copies=2, context=65536, parallel=4, recycle=False, load_at_start=True)}
    L.settings = lambda: dict(families=fam, batch_at_once=8, headroom_gb=8)
    L.SWAP_LOCK = os.path.join(box, 'swap5.lock')
    api = {'ids': {B: 65536, C2: 65536}}
    L.loaded = _sandbox.listing(lambda fresh=False, force=False: [row(i) for i in api['ids']])
    L.api_models = lambda timeout=3: dict(api['ids'])
    L.parallel_of = lambda m: 4
    held, flight = {'slots': {}}, []
    L.busy_slots = lambda: dict(held['slots'])
    L.inflight = lambda: list(flight)
    L.swap_blockers = lambda ids, **k: ['analysis holds a lease on qwen/qwen3.6-35b-a3b']
    peer_up = [dict(name='m4pro', state='up', families={B: dict(match=True, cap=4, slots=4)})]
    peers.view, peers.capacity = (lambda max_age=30: [dict(p) for p in peer_up]), (lambda model: 4 if peer_up and peer_up[0]['state'] == 'up' else 0)
    loads, unloads = [], []
    def fake_load(key, ident, context, parallel):
        loads.append(ident); api['ids'] = dict(api['ids'], **{ident: 65536}); return True, 'ok'
    def fake_unload(ident):
        unloads.append(ident); api['ids'] = {k: v for k, v in api['ids'].items() if k != ident}; return True, ''
    models.load, models.unload = fake_load, fake_unload
    models._lms, models.free_gb, models.gpu, models.server_up, models.ensure_server = (lambda *a, **k: (True, '')), (lambda: 100.0), big_gpu, (lambda *a, **k: True), (lambda *a, **k: True)
    reset(time.time() - 600)
    t('on: at_once counts this Mac and the peer', L.at_once(B) == 12, L.at_once(B))
    code, body = models.switch_off(peers_only=True)
    m = maint.read()
    t('peers only: switched off even with a run holding a lease (nothing is cut, nothing refused)', code == 200 and m['off'] and m['peers'] and 'peers' in body['note'], (code, body))
    t('...the instance manager pauses (maintenance on), the gateway does not refuse, the header says peers-only',
      maint.on() and not maint.refusing() and maint.peers_only() and maint.header(m).startswith('peers-only') and 'peers only' in maint.words(m), (maint.header(m), maint.words(m)))
    t('at_once: the peer alone (4), never this Mac\'s instances, still listed', L.at_once(B) == 4 and L.at_once() == 4, (L.at_once(B), L.at_once()))
    flight[:] = [dict(state='answering', copy=f'{B} on m4pro', answering_since=time.time()), dict(state='answering', copy=B, answering_since=time.time())]
    words = models.keep()
    t('a request still answering on this Mac: nothing unloaded yet, and it says so', not unloads and any('on this Mac' in w for w in words), words)
    flight[:] = [dict(state='answering', copy=f'{B} on m4pro', answering_since=time.time()), dict(state='queued', copy=None)]
    held['slots'] = {L._safe(B): 1}
    words = models.keep()
    t('...nor while a slot is held here (a program of its own)', not unloads, words)
    held['slots'] = {}
    words = models.keep()
    t('only requests on the peer: every instance here unloaded (they never end, so they are not waited for)',
      unloads and not api['ids'] and maint.switched_off().get('unloaded') and any('peers only' in w for w in words + [maint.words(maint.read())]), (unloads, words))
    with crashes._state() as st: st['down'] = {B: dict(crashed=time.time() - 4000, models=[C2], state='left down', why='test', since=time.time() - 4000, retry_at=time.time() - 4000)}
    api['ids'] = {B: 65536}                                    # one loaded by hand: no replica added
    loads.clear(); words = models.keep(); models.keep()
    t('nothing loads here: no crash reload (a family left down), no missing replica, no load_at_start', not loads, loads)
    rec = [r for r in crashes.records(1) if r.get('event') == 'cancelled']
    t('...and the family left down is cancelled, recorded, off the screens (switching on starts afresh)', not crashes.down() and rec and rec[-1].get('why') == 'local models switched off'
      and any('cancelled' in w for w in words), (crashes.down(), rec[-1:], words))
    api['ids'] = {}
    code, body = models.switch_off()
    t('off without peers: the same record, now refusing (at_once 0)', code == 200 and maint.refusing() and not maint.peers_only() and L.at_once(B) == 0 and L.at_once() == 0, (code, body))
    code, body = models.switch_off(peers_only=True)
    t('and back to peers only', code == 200 and maint.peers_only() and maint.read()['unloaded'], (code, body))
    peer_up[0]['state'] = 'down'
    t('peers only with the peer down: at_once 0, and switching to it says requests get 503', L.at_once(B) == 0 and 'no peer is reachable' in models._peer_words(), models._peer_words())
    peer_up[0]['state'] = 'up'
    t('the screens say where requests go, and count only this Mac\'s requests for the unload', maint.view()['peers'] is True)
    words = models.switch_on()
    t('on: the record goes and the families loaded before are loaded again', maint.switched_off() is None and loads == [B], (loads, words))
    with crashes._state() as st: st['down'] = {}
    (L.loaded, L.api_models, L.busy_slots, L.settings, models.load, models.unload, models._lms, models.free_gb, models.ensure_server,
     models.server_up, L.SWAP_LOCK, L.read_ok, L.inflight, L.swap_blockers, peers.view, peers.capacity, L.parallel_of, models.gpu) = real


def test_privacy_check(box):
    print('publish: the privacy check reads every commit the push sends against a word list kept outside the repo')
    import subprocess
    from localmodels import cli
    repo, origin = os.path.join(box, 'repo'), os.path.join(box, 'origin.git'); os.makedirs(repo)
    g = lambda *a: subprocess.run(['git', '-C', repo, *a], capture_output=True, text=True, check=True).stdout
    subprocess.run(['git', 'init', '-q', '--template=', '--bare', origin], check=True)
    g('init', '-q', '--template=', '-b', 'main'); g('config', 'user.email', 't@example.org'); g('config', 'user.name', 'T'); g('config', 'commit.gpgsign', 'false'); g('config', 'tag.gpgsign', 'false')
    open(os.path.join(repo, 'a.txt'), 'w').write('old line written by Pat Sample\n')
    g('add', '.'); g('commit', '-q', '-m', 'first')
    words = os.path.join(box, 'words.txt')
    open(words, 'w').write('# a comment\npat\nsample\n\\bzephyr\\b\nproject-x\nallow: zephyr-free\nallow: sample\\.org/pat\n')
    r = cli.private_check(repo, words)
    t('before the first push every commit is read (the push sends them all)', r['status'] == 'hits' and r['since'] is None
      and any('old line' in h[1] for h in r['hits']), {k: r[k] for k in ('status', 'since', 'hits')})
    g('remote', 'add', 'origin', origin); g('push', '-q', 'origin', 'main'); g('tag', '-a', 'v1.0.0', '-m', 'release')
    with open(os.path.join(repo, 'a.txt'), 'a') as f: f.write('this is zephyr-free and fine\nthe zephyr notes\nsee sample.org/pat for more\n')
    open(os.path.join(repo, 'project-x-notes.md'), 'w').write('nothing here\n')
    g('add', '.'); g('commit', '-q', '-m', 'notes for Pat')
    r = cli.private_check(repo, words)
    where, texts = [h[0] for h in r['hits']], [h[1] for h in r['hits']]
    t('a line already on origin is not read again', not any('old line' in x for x in texts), r['hits'])
    t('a new line holding a word is caught', any('the zephyr notes' in x for x in texts), r['hits'])
    t('an allowed phrase and an allowed address pass', not any('zephyr-free' in x or 'sample.org/pat' in x for x in texts), r['hits'])
    t('a new file whose name holds a word is caught', any('project-x-notes.md' in w for w in where), where)
    t('a commit message is read too (it goes public with the history)', any(w.startswith('commit ') for w in where), where)
    t('it says what it read: the commits not on origin, so many lines, files and messages',
      r['status'] == 'hits' and r['since'] == 'origin' and r['lines'] == 4 and r['files'] == 1 and r['commits'] == 1, {k: r[k] for k in ('status', 'since', 'lines', 'files', 'commits')})
    t('no word list: it says the check was skipped, never a silent pass', cli.private_check(repo, os.path.join(box, 'none.txt'))['status'] == 'skipped')
    print('publish: a word stays in the commit that added it; a later commit does not clear it')
    g('reset', '-q', '--hard', 'origin/main')
    open(os.path.join(repo, 'b.txt'), 'w').write('zephyr in one commit\n')
    g('add', '.'); g('commit', '-q', '-m', 'add')
    first = g('rev-parse', '--short=7', 'HEAD').strip()
    open(os.path.join(repo, 'b.txt'), 'w').write('replaced in the next\n')
    g('commit', '-q', '-am', 'replace')
    r = cli.private_check(repo, words)
    t('a word added in one commit and replaced in the next is still a hit, named by the commit that holds it',
      any(h[0].startswith(first) and 'b.txt:1' in h[0] for h in r['hits']), r['hits'])
    open(os.path.join(repo, 'project-x.md'), 'w').write('a\n')
    g('add', '.'); g('commit', '-q', '-m', 'file'); g('mv', 'project-x.md', 'plain.md'); g('commit', '-q', '-m', 'rename')
    r = cli.private_check(repo, words)
    t('a file added under a listed name and renamed later is still a hit', any('project-x.md' in h[0] for h in r['hits']), r['hits'])
    g('tag', 'handmade')
    t('a tag at HEAD does not empty what is read', cli.private_check(repo, words)['hits'] == r['hits'], cli.private_check(repo, words)['hits'])

    print('publish: what the diff parser must not skip')
    g('reset', '-q', '--hard', 'origin/main')
    open(os.path.join(repo, 'résumé "q".txt'), 'w').write('zephyr in a quoted name\n')
    open(os.path.join(repo, 'p.txt'), 'w').write('++ a line that looks like a header\nzephyr after it\n')
    g('add', '.'); g('commit', '-q', '-m', 'names')
    r = cli.private_check(repo, words)
    texts = [h[1] for h in r['hits']]
    t('a file whose name git quotes is read', 'zephyr in a quoted name' in texts, r['hits'])
    t("an added line that begins '++ ' does not hide the lines after it", 'zephyr after it' in texts, r['hits'])
    g('checkout', '-q', '-b', 'side', 'origin/main'); open(os.path.join(repo, 's.txt'), 'w').write('one\n'); g('add', '.'); g('commit', '-q', '-m', 'side')
    g('checkout', '-q', 'main'); g('merge', '-q', '--no-ff', '--no-commit', 'side')
    open(os.path.join(repo, 'merged.txt'), 'w').write('zephyr written in the merge\n'); g('add', '.'); g('commit', '-q', '-m', 'merge')
    r = cli.private_check(repo, words)
    t('a line added in a merge commit itself is read', 'zephyr written in the merge' in [h[1] for h in r['hits']], r['hits'])
    g('tag', '-a', 'v9', '-m', 'release for Pat')
    t("an annotated tag's message is read (the push sends it with --follow-tags)", any(h[0] == 'tag v9' for h in cli.private_check(repo, words)['hits']),
      cli.private_check(repo, words)['hits'])
    os.makedirs(os.path.join(box, 'not-a-repo'), exist_ok=True)
    try: bad = cli.private_check(os.path.join(box, 'not-a-repo'), words)['status']
    except RuntimeError: bad = 'refused'
    t('a git command that fails is never a clean check', bad == 'refused', bad)
    open(words, 'w').write('nothing-matches-this\n[unclosed\n')
    t('nothing new holds a word: clean (a line that is not a valid pattern is read as plain text)', cli.private_check(repo, words)['status'] == 'clean')

    print('publish: the release commit holds the version stamp alone, on the commit the checks read')
    os.makedirs(os.path.join(repo, 'localmodels'), exist_ok=True); os.makedirs(os.path.join(repo, '.claude-plugin'), exist_ok=True)
    open(os.path.join(repo, 'localmodels', '__init__.py'), 'w').write("VERSION = '1.0.0'\n")
    open(os.path.join(repo, '.claude-plugin', 'plugin.json'), 'w').write(json.dumps(dict(name='x', version='1.0.0')) + '\n')
    g('add', '.'); g('commit', '-q', '-m', 'code')
    head = g('rev-parse', 'HEAD').strip()
    open(os.path.join(repo, 'other.txt'), 'w').write('staged by someone else\n'); g('add', 'other.txt')
    try: sha = cli.stamp(repo, '1.0.1', head)
    except RuntimeError as e: sha = f'refused: {e}'
    t('something else staged after the checks: refused, nothing stamped', str(sha).startswith('refused') and g('rev-parse', 'HEAD').strip() == head
      and "'1.0.0'" in open(os.path.join(repo, 'localmodels', '__init__.py')).read(), sha)
    g('reset', '-q', 'other.txt'); os.remove(os.path.join(repo, 'other.txt'))
    try: sha = cli.stamp(repo, '1.0.1', head)
    except RuntimeError as e: sha = f'refused: {e}'
    files = g('show', '--name-only', '--format=', 'HEAD').split()
    t('the release commit holds the two stamped files and nothing else', sha == g('rev-parse', 'HEAD').strip()
      and sorted(files) == ['.claude-plugin/plugin.json', 'localmodels/__init__.py'], (sha, files))
    try: moved = cli.stamp(repo, '1.0.2', head)
    except RuntimeError as e: moved = f'refused: {e}'
    t('HEAD moved since the checks: refused', str(moved).startswith('refused'), moved)

    test_release_commands(repo, origin, words)


def test_release_commands(repo, origin, words):
    """Both repositories are temporary. HEAD is a version stamp whose tag has not been written yet."""
    import contextlib, io
    from unittest.mock import patch
    from localmodels import cli
    def git(folder, *args):
        return subprocess.run(['git', '-C', folder, *args], check=True, capture_output=True, text=True).stdout.strip()
    def run(*args):
        with contextlib.redirect_stdout(io.StringIO()):
            return cli.main(args)
    base, stamped = git(origin, 'rev-parse', 'main'), git(repo, 'rev-parse', 'HEAD')
    git(repo, 'remote', 'set-url', 'origin', origin + '-offline')
    with patch.object(cli, 'HOME', repo), patch.object(cli, 'PRIVATE_WORDS', words):
        t("with origin's tags unreadable, commit refuses and tags nothing", run('commit') != 0 and not git(repo, 'tag', '-l', 'v1.0.1'))
        t('commit --offline finishes an interrupted local tag without a second bump', run('commit', '--offline') == 0
          and git(repo, 'rev-parse', 'v1.0.1^{commit}') == stamped and git(repo, 'rev-parse', 'HEAD') == stamped)
        git(repo, 'commit', '--allow-empty', '-qm', 'Next change')
        change = git(repo, 'rev-parse', 'HEAD')
        t('commit --dry previews without stamping', run('commit', '--dry', '--offline') == 0 and git(repo, 'rev-parse', 'HEAD') == change)
        t('commit refuses lower, unchanged, or nonnumeric versions', all(run('commit', '--offline', '--version', v) for v in ('0.9.9', '1.0.1', '1.0', '1.0.1-2')))
        git(repo, 'tag', '-a', 'v1.0.4', '-m', 'Reserved version')
        t('an existing local tag cannot be reused', run('commit', '--offline', '--version', '1.0.4') != 0)
        t('commit --offline stamps and tags locally with origin unreachable', run('commit', '--offline') == 0)
        release = git(repo, 'rev-parse', 'HEAD')
        tag = git(repo, 'rev-parse', 'refs/tags/v1.0.2')
        t('one patch increment in both files; annotated tag at HEAD and remote unchanged',
          git(repo, 'rev-parse', 'v1.0.2^{commit}') == release and git(repo, 'cat-file', '-t', tag) == 'tag'
          and "'1.0.2'" in git(repo, 'show', 'HEAD:' + cli.STAMPED[0]) and json.loads(git(repo, 'show', 'HEAD:' + cli.STAMPED[1]))['version'] == '1.0.2'
          and git(origin, 'rev-parse', 'main') == base and not git(origin, 'tag', '-l', 'v1.0.2'))
        t('repeating commit does not bump a tagged checkout again', run('commit') == 0 and git(repo, 'rev-parse', 'HEAD') == release)
        git(repo, 'remote', 'set-url', 'origin', origin)
        git(repo, 'config', 'push.followTags', 'true')
        suites = [(name, True, 'passed') for name in cli.TESTS]
        with patch.object(cli, 'run_tests', return_value=suites), patch.object(cli.shutil, 'which', return_value='/usr/bin/true'):
            with patch.object(cli.shutil, 'which', return_value=None):
                t('no plugin validator: push stops', run('push') != 0)
            with patch.object(cli, 'PRIVATE_WORDS', words + '-absent'):
                t('no private word list: push stops', run('push') != 0)
            t('a different requested version is refused', run('publish', '--version', '1.0.3') != 0)
            t('push --dry leaves both remote refs alone', run('push', '--dry') == 0 and git(origin, 'rev-parse', 'main') == base
              and not git(origin, 'tag', '-l', 'v1.0.2'))
            t('push sends the exact commit and tag object, without following other tags', run('push') == 0
              and git(origin, 'rev-parse', 'main') == release and git(origin, 'rev-parse', 'v1.0.2') == tag and not git(origin, 'tag', '-l', 'v1.0.4'))
            t('publish retries the same release without another stamp', run('publish') == 0 and git(repo, 'rev-parse', 'HEAD') == release)
            git(repo, 'tag', '-a', 'later-note', '-m', 'nothing-matches-this', release)
            t('an explicit tag on a commit already on origin is still checked', cli.private_check(repo, words, tip=git(repo, 'rev-parse', 'later-note'))['status'] == 'hits')
            git(repo, 'commit', '--allow-empty', '-qm', 'Another change')
            t('push refuses untagged changes at HEAD', run('push') != 0 and git(origin, 'rev-parse', 'main') == release)
            git(origin, 'update-ref', 'refs/tags/v1.0.3', base)
            t('commit refuses a version origin has already tagged', run('commit') != 0 and not git(repo, 'tag', '-l', 'v1.0.3'))
            t('a conflicting remote tag leaves the remote branch intact', run('commit', '--offline') == 0 and run('push') != 0
              and git(origin, 'rev-parse', 'main') == release and git(origin, 'rev-parse', 'v1.0.3') == base)
            # Advance origin/main separately; a rejected branch must not publish its accompanying tag either.
            foreign = git(repo, 'commit-tree', release + '^{tree}', '-p', release, '-m', 'Other checkout')
            git(repo, '-c', 'push.followTags=false', 'push', 'origin', f'{foreign}:refs/heads/main')
            git(repo, 'commit', '--allow-empty', '-qm', 'Prepare another version')
            t('a divergent origin stops the branch and tag together', run('commit', '--version', '1.1.0') == 0 and run('push') != 0
              and git(origin, 'rev-parse', 'main') == foreign and not git(origin, 'tag', '-l', 'v1.1.0'))


def test_push_diagnostics(box):
    import contextlib, io
    from pathlib import Path
    from unittest.mock import patch
    from localmodels import cli
    repo, remote = Path(box, 'diagnostics'), Path(box, 'diagnostics.git')
    subprocess.run(['git', 'init', '-q', '--template=', '-b', 'main', repo], check=True)
    def git(*args):
        return subprocess.run(['git', '-C', repo, *args], capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run(['git', 'init', '-q', '--bare', '--template=', remote], check=True)
    for key, value in [('user.name', 'Tester'), ('user.email', 't@example.org'), ('commit.gpgsign', 'false'), ('tag.gpgsign', 'false')]:
        git('config', key, value)
    git('remote', 'add', 'origin', str(remote))
    for folder in ('localmodels', '.claude-plugin'): (repo / folder).mkdir()
    (repo / 'localmodels/__init__.py').write_text("VERSION = '1.0.0'\n")
    (repo / '.claude-plugin/plugin.json').write_text('{"name":"example","version":"1.0.0"}')
    private_name, private_tag = 'sample file name listing.txt', 'sample-private-tag'
    private_text = 'shorebird fixture'
    token = 'gh' + 'p_' + 'A1b2C3d4' * 5
    words = Path(box, 'diagnostic-rules')
    words.write_text('^sample file name listing\\.txt$\n^sample-private-tag$\nshorebird fixture\n')
    (repo / private_name).write_text(private_text + '\n' + token + '\n')
    (repo / 'ordinary file name notes.txt').write_text(token + '\n')
    git('add', '.'); git('commit', '-qm', 'First release')
    git('tag', '-a', private_tag, '-m', private_text)
    git('tag', '-a', 'v1.0.0', '-m', 'Release')
    tip = git('rev-parse', 'HEAD')
    suites = [(name, True, f'passed: {private_name}') for name in cli.TESTS]
    with patch.object(cli, 'HOME', str(repo)), patch.object(cli, 'PRIVATE_WORDS', str(words)), \
            patch.object(cli, 'run_tests', return_value=suites), patch.object(cli.shutil, 'which', return_value='/usr/bin/true'):
        here = os.getcwd()
        os.chdir(repo)
        try:
            for name, check in [('push', lambda: cli.main(['push'])),
                                ('pre-push', lambda: cli.prepush(['origin'], f'refs/heads/main {tip} refs/heads/main {cli.ZERO}\n'))]:
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err): rc = check()
                report = out.getvalue() + err.getvalue()
                t(f'{name} holds the release and names the commit without printing private paths, tags, or excerpts',
                  rc == 1 and tip[:7] in report and '[redacted]' in report and not git('ls-remote', '--refs', 'origin')
                  and all(s not in report for s in (private_name, private_tag, private_text, token)))
            out, err = io.StringIO(), io.StringIO()
            with patch.object(cli, 'run_tests', side_effect=OSError(2, 'file unavailable', private_name)), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main(['push'])
            t('a release check that cannot read a file stops without printing its name',
              rc == 1 and private_name not in out.getvalue() + err.getvalue())
        finally:
            os.chdir(here)


def test_secret_check(box):
    print('publish and every push: the secrets check reads what the push sends for credentials, key files and code that runs on GitHub')
    import subprocess
    from localmodels import cli
    box = os.path.join(box, 'secrets'); os.makedirs(box)
    repo, origin = os.path.join(box, 'repo'), os.path.join(box, 'origin.git'); os.makedirs(repo)
    g = lambda *a: subprocess.run(['git', '-C', repo, *a], capture_output=True, text=True, check=True).stdout
    subprocess.run(['git', 'init', '-q', '--template=', '--bare', origin], check=True)
    g('init', '-q', '--template=', '-b', 'main'); g('config', 'user.email', 't@example.org'); g('config', 'user.name', 'T')
    g('config', 'commit.gpgsign', 'false'); g('config', 'tag.gpgsign', 'false')
    def commit(files, msg='c'):
        for name, text in files.items():
            os.makedirs(os.path.dirname(os.path.join(repo, name)) or repo, exist_ok=True)
            open(os.path.join(repo, name), 'w').write(text)
        g('add', '-A'); g('commit', '-q', '-m', msg)
    commit({'a.txt': 'plain text, a password field named in prose, sk-short\n', '.env.example': 'KEY=\n'})
    r = cli.secret_check(repo)
    t('plain text and an example env file: clean, every commit read before the first push', r['status'] == 'clean' and r['since'] is None and r['commits'] == 1, r)
    g('remote', 'add', 'origin', origin); g('push', '-q', 'origin', 'main')
    token = 'gh' + 'p_' + 'A1b2C3d4' * 5                     # built here, so this file holds no token itself
    commit({'conf.py': f'TOKEN = "{token}"\n'})
    hits = cli.secret_check(repo)['hits']
    t('a GitHub token in an added line is caught, named by its commit and line', any('conf.py:1' in w for w, _ in hits), hits)
    report = '\n'.join(cli.secret_words(dict(hits=hits)))
    t('the report names the location but never prints the credential into a terminal or session transcript',
      'conf.py:1' in report and token not in report and 'redacted' in report, report)
    g('reset', '-q', '--hard', 'origin/main')
    commit({'notes.md': '-----BEGIN ' + 'OPENSSH PRIVATE KEY-----\nabc\n'})
    t('a private key block is caught', any('notes.md' in w for w, _ in cli.secret_check(repo)['hits']))
    g('reset', '-q', '--hard', 'origin/main')
    commit({'keys/id_ed25519': 'x\n', 'prod.env': 'x\n', '.env': 'x\n', 'cert.pem': 'x\n'})
    names = [w for w, _ in cli.secret_check(repo)['hits']]
    t('key files by name: id_ed25519, .env and *.pem caught', all(any(n in w for w in names) for n in ('id_ed25519', '.env', 'cert.pem')), names)
    g('reset', '-q', '--hard', 'origin/main')
    commit({'.github/workflows/ci.yml': 'on: push\n'}, 'ci: refresh build cache')
    hits = cli.secret_check(repo)['hits']
    t('a workflow file is caught (this repository runs nothing on GitHub)', any('.github/workflows/ci.yml' in w for w, _ in hits), hits)
    g('reset', '-q', '--hard', 'origin/main')
    commit({'package.json': '{}\n'})
    t('a package manifest (install scripts run on npm install) is caught', any('package.json' in w for w, _ in cli.secret_check(repo)['hits']))
    g('reset', '-q', '--hard', 'origin/main')
    commit({'b.txt': 'nothing\n'}, f'key {token}')
    t('a token in a commit message is caught (it goes public with the history)', any(w.startswith('commit ') for w, _ in cli.secret_check(repo)['hits']))

    print('every push: the pre-push hook runs the checks and refuses a rewrite of the remote branch')
    words = os.path.join(box, 'words.txt'); open(words, 'w').write('zephyr\n')
    real, here = cli.PRIVATE_WORDS, os.getcwd()
    cli.PRIVATE_WORDS = words
    os.chdir(repo)
    try:
        g('reset', '-q', '--hard', 'origin/main')
        base = g('rev-parse', 'origin/main').strip()
        commit({'c.txt': 'fine\n'})
        tip = g('rev-parse', 'HEAD').strip()
        line = lambda lsha, rsha: f'refs/heads/main {lsha} refs/heads/main {rsha}\n'
        t('a clean fast-forward push goes', cli.prepush(['origin'], line(tip, base)) == 0)
        cli.PRIVATE_WORDS = os.path.join(box, 'absent-list')
        try: t('a missing private word list stops a push', cli.prepush(['origin'], line(tip, base)) == 1)
        finally: cli.PRIVATE_WORDS = words
        commit({'d.txt': 'the zephyr notes\n'})
        t('a private word in the push stops it', cli.prepush(['origin'], line(g('rev-parse', 'HEAD').strip(), base)) == 1)
        g('reset', '-q', '--hard', 'origin/main'); commit({'e.txt': f'{token}\n'})
        t('a credential in the push stops it', cli.prepush(['origin'], line(g('rev-parse', 'HEAD').strip(), base)) == 1)
        g('reset', '-q', '--hard', 'origin/main'); commit({'f.txt': 'x\n'})
        g('push', '-q', 'origin', 'main'); g('fetch', '-q', 'origin')
        pushed = g('rev-parse', 'HEAD').strip()
        g('reset', '-q', '--hard', 'HEAD~1'); commit({'g.txt': 'y\n'})
        other = g('rev-parse', 'HEAD').strip()
        t('a force push that rewrites the remote branch is refused', cli.prepush(['origin'], line(other, pushed)) == 1)
        os.environ['LOCALMODELS_ALLOW_REWRITE'] = '1'
        try: t('...and goes with LOCALMODELS_ALLOW_REWRITE=1, on purpose', cli.prepush(['origin'], line(other, pushed)) == 0)
        finally: os.environ.pop('LOCALMODELS_ALLOW_REWRITE')
        t('a commit on the remote this checkout has never seen: refused (fetch and look first)', cli.prepush(['origin'], line(other, 'ab' * 20)) == 1)
        t('deleting the remote branch is refused', cli.prepush(['origin'], f'(delete) {cli.ZERO} refs/heads/main {pushed}\n') == 1)
        g('reset', '-q', '--hard', pushed)
        hook = os.path.join(repo, '.git', 'hooks', 'pre-push')
        words1 = cli.set_prepush_hook(repo)
        t('install writes the hook, calling this checkout\'s command', 'written' in words1 and cli.HOOK_MARK in open(hook).read() and os.access(hook, os.X_OK), words1)
        t('a second install leaves it as it is', 'in place' in cli.set_prepush_hook(repo))
        env = dict(os.environ, LOCALMODELS_PRIVATE_WORDS=words)
        commit({'h.txt': f'{token}\n'})
        r = subprocess.run(['git', '-C', repo, 'push', '-q', 'origin', 'main'], capture_output=True, text=True, env=env)
        t('a plain git push with a credential is stopped by the hook, and nothing reaches the remote', r.returncode != 0 and 'push stopped' in r.stderr
          and subprocess.run(['git', '--git-dir', origin, 'rev-parse', 'main'], capture_output=True, text=True).stdout.strip() == pushed, (r.returncode, r.stderr[-300:]))
        g('reset', '-q', '--hard', pushed); commit({'i.txt': 'ok\n'})
        r = subprocess.run(['git', '-C', repo, 'push', '-q', 'origin', 'main'], capture_output=True, text=True, env=env)
        t('a clean plain git push goes through the hook', r.returncode == 0, r.stderr[-300:])
        ours, chained = open(hook).read(), hook + '.chained'
        os.rename(hook, chained)
        other = '#!/bin/sh\n# another tool: runs the hook it replaced first\n"$(dirname "$0")/pre-push.chained" "$@" || exit 1\nexit 0\n'
        open(hook, 'w').write(other); os.chmod(hook, 0o755)
        words2 = cli.set_prepush_hook(repo)
        t("another tool's hook that runs this one first, from pre-push.chained: named as in place, both left as they are",
          'in place, run first' in words2 and open(hook).read() == other and open(chained).read() == ours, words2)
        open(chained, 'w').write(ours.replace('prepush', 'prepush --old'))
        words3 = cli.set_prepush_hook(repo)
        t('...an older copy of this hook there is brought up to date, and the other hook is left as it is',
          'updated, run first' in words3 and open(chained).read() == ours and open(hook).read() == other, words3)
        clean = g('rev-parse', 'HEAD').strip()
        commit({'j.txt': f'{token}\n'})
        r = subprocess.run(['git', '-C', repo, 'push', '-q', 'origin', 'main'], capture_output=True, text=True, env=env)
        t('...and a push with a credential is still stopped, by this hook run first', r.returncode != 0 and 'push stopped' in r.stderr, (r.returncode, r.stderr[-300:]))
        g('reset', '-q', '--hard', clean); os.remove(chained)
        open(hook, 'w').write('#!/bin/sh\nexit 0\n')
        t('a hook of another tool is left in place and named', 'left as it is' in cli.set_prepush_hook(repo) and 'exit 0' in open(hook).read())
        open(hook, 'w').write(other); open(chained, 'w').write('#!/bin/sh\nexit 0\n')
        t('...and so is one that runs a hook not this one first: pushes are not checked, said so', 'not checked' in cli.set_prepush_hook(repo) and open(chained).read() == '#!/bin/sh\nexit 0\n')
    finally:
        cli.PRIVATE_WORDS = real; os.chdir(here)


def test_about(box):
    print("the dashboard's corner: the version, the license and the source, read from the hub's own files at run time")
    from localmodels import NAME, VERSION, web
    home = os.path.join(box, 'about'); os.makedirs(os.path.join(home, '.claude-plugin'))
    open(os.path.join(home, 'LICENSE'), 'w').write('MIT License\n\nCopyright (c) 2026 Pat Sample\n\nPermission is hereby granted...\n')
    manifest = lambda **kw: open(os.path.join(home, '.claude-plugin', 'plugin.json'), 'w').write(json.dumps(dict(name='x', **kw)))
    manifest(repository='https://example.org/pat/hub', author=dict(name='Pat Sample', url='https://pat.example'))
    a = web.about(home)
    t('version, license, copyright, its link and source, as the files say', a == dict(name=NAME, version=VERSION, license='MIT License', copyright='© 2026 Pat Sample',
      copyright_url='https://pat.example', source='https://example.org/pat/hub'), a)
    manifest(author=dict(name='Pat Sample', url='http://pat.example'))
    t('an author address that is not https: no link', web.about(home)['copyright_url'] is None)
    manifest(author='Pat Sample')
    t('an author given as plain text: no link', web.about(home)['copyright_url'] is None)
    t('with neither file (an old install), the version alone', web.about(os.path.join(box, 'nowhere')) == dict(name=NAME, version=VERSION, license=None, copyright=None, copyright_url=None, source=None))


def test_progress(box):
    print("progress words: a batch folder's time left and finish; the status line never needs a key a progress may lack")
    from localmodels import cli, dash
    d = os.path.join(box, 'progress-batch'); os.makedirs(d)
    open(os.path.join(d, 'plan.json'), 'w').write(json.dumps(dict(jobs=[dict(id=i) for i in range(6)], parallel=2)))
    for i in range(2): open(os.path.join(d, f'job{i}.json'), 'w').write(json.dumps(dict(seconds=60)))
    b = dash.batch(d)
    t('a batch folder: done, total and time left', b['done'] == 2 and b['total'] == 6 and b['left'] == 120, b)
    t('a batch folder: the finish time is now plus the time left', bool(b.get('finish')) and abs(b['finish'] - (time.time() + 120)) < 5, b)
    try: words = cli.track_words('batch', dict(name='x', done=2, total=6, left=120))
    except KeyError as e: words = f'KeyError: {e}'
    t('the status line for a progress without a finish time: the time left, no crash', 'left' in words and 'done about' not in words and 'KeyError' not in words, words)
    t('the status line for one with it: done about a time', 'done about' in cli.track_words('batch', b), cli.track_words('batch', b))
    open(os.path.join(d, 'plan.json'), 'w').write(json.dumps(dict(jobs=[dict(id=i) for i in range(6)], parallel='hub slots')))
    for i in range(2): open(os.path.join(d, f'job{i + 2}.running'), 'w').write(json.dumps(dict(since=time.time())))
    try: b = dash.batch(d)
    except Exception as e: b = f'{type(e).__name__}: {e}'
    t("a plan whose parallel is a word: no exception; the jobs running now stand for it", isinstance(b, dict) and b['total'] == 6 and b['left'] == 120, b)
    for bad in ('[1, 2]', '{"jobs": 3, "parallel": null}', 'not json'):
        open(os.path.join(d, 'plan.json'), 'w').write(bad)
        try: b = dash.batch(d)
        except Exception as e: b = f'{type(e).__name__}: {e}'
        t(f'a plan.json of the wrong shape ({bad}): no exception, no total', isinstance(b, dict) and b['total'] is None, b)


def test_run_plans(box):
    print("run plans: a run's phases declared once, each phase's progress from its headers, an estimate for every phase and the whole run")
    from localmodels import cli, dash, runs
    runs.PLANS = os.path.join(box, 'runs')
    now = 1_000_000.0
    os.makedirs(runs.PLANS, exist_ok=True)
    legacy = dict(v=1, project='build', run='nightly build', phases=[dict(name='prepare')], since=now, updated=now)
    llmshare._write(os.path.join(runs.PLANS, 'build--nightly_build.json'), legacy)
    migrated = next(p for p in runs.plans(now) if p['project'] == 'build')
    t('a legacy plan receives a durable current generation', runs.resolve(migrated['run_id'])['since'] == now)
    runs.declare('build', 'nightly_build', [dict(name='publish')], now=now)
    runs.declare('build', 'nightly build', [dict(name='compile')], now=now)
    phases = {p['run']: [v['name'] for v in p['phases']] for p in runs.plans(now) if p['project'] == 'build'}
    t('a legacy plan and a new run with the same filename spelling keep separate phase histories',
      phases == {'nightly build': ['prepare', 'compile'], 'nightly_build': ['publish']}, phases)
    for project in ('a b', 'a_b'):
        runs.declare(project, 'job', [dict(name=project)], now=now)
    t('two projects with the same filename spelling own separate plans for a run of the same name',
      {p['project']: p['phases'] for p in runs.plans(now) if p['run'] == 'job'} == {name: [dict(name=name)] for name in ('a b', 'a_b')})
    t('the phase headers read whole with the run, and nonsense is dropped',
      runs.from_headers({'X-Run': 'survey', 'X-Phase': 'D', 'X-Phase-Done': '75', 'X-Phase-Total': '247'}) == dict(run='survey', phase='D', phase_done=75, phase_total=247)
      and runs.from_headers({'X-Run': 'survey', 'X-Phase': 'D', 'X-Phase-Done': 'many'}) == dict(run='survey', phase='D')
      and runs.from_headers({'X-Phase': 'D', 'X-Phase-Done': '3'}) == {})

    # the plan: declared once, merged by phase name, order kept, new phases appended
    p = runs.declare('proj', 'survey', [dict(name='B', items=30), dict(name='C', items=50), dict(name='D', items=40), dict(name='E', items=8, approx=True)], now=now - 9000)
    p = runs.declare('proj', 'survey', [dict(name='E', items=10, approx=False), dict(name='F')], now=now - 9000)
    t('a plan: phases in the order first declared, a later declaration updates by name and appends new phases',
      [(x['name'], x.get('items'), x.get('approx', False)) for x in p['phases']] == [('B', 30, False), ('C', 50, False), ('D', 40, False), ('E', 10, False), ('F', None, False)], p['phases'])
    p = runs.declare('proj', 'survey', [dict(name='F', items=None)], now=now - 9000)
    p['phases'] = [x for x in p['phases'] if x['name'] != 'F']
    llmshare._write(os.path.join(runs.PLANS, 'proj--survey.json'), p)
    for bad in (dict(run='', phases=[]), dict(run='x', phases='B'), dict(run='x', phases=[dict(items=3)]), dict(run='x', phases=[dict(name='B', items='lots')])):
        try: runs.declare('proj', bad['run'], bad['phases'], now=now); err = None
        except ValueError as e: err = e
        t(f'a plan the hub cannot take is refused with the reason ({bad})', err is not None and str(err), err)
    t('the plan is on disk, one file per project and run', [x['run'] for x in runs.plans(now=now - 8000) if x['project'] == 'proj'] == ['survey'])

    def rec(at, phase, done, total, tokens, seconds=60, run='survey', project='proj'):
        return dict(at=at, seconds=seconds, status=200, project=project, kind='batch', run=run, phase=phase, phase_done=done, phase_total=total,
                    prompt_tokens=int(tokens * 0.8), completion_tokens=tokens - int(tokens * 0.8), step=f'item {done}')
    earlier = [rec(now - 86400 + 60 * k + 60, 'D', k, 10, 10_000, run='survey-yesterday') for k in range(10)]   # D took 10,000 tokens an item before
    b = [rec(now - 7200 + 60 * k + 60, 'B', k, 30, 4_000) for k in range(30)]        # B: 30 items at 4,000 tokens, two hours ago
    c = [rec(now - 1200 + 60 * k + 60, 'C', k, 50, 5_000) for k in range(20)]        # C: now, one item a minute at 5,000 tokens
    costs = runs.costs(earlier + b + c)
    renewed = dict(p, since=now - 1200, updated=now)
    fresh = runs.progress(b + c, now=now, plans=[renewed], costs=costs)['proj', 'survey']
    t('a redeclared run ignores earlier phase requests but retains historical phase costs',
      fresh['phases'][0]['tokens_per_item'] == costs['proj', 'B'] and fresh['phases'][0]['started'] is None)
    boundary = now - 1.002
    before = dict(rec(boundary + 0.004, 'B', 20, 30, 100, seconds=0.0), since=boundary - 0.0001)
    after = dict(rec(boundary + 0.006, 'B', 1, 30, 100, seconds=0.01), since=boundary + 0.0001)
    fresh = runs.progress([before, after], plans=[dict(p, since=boundary, updated=now)], now=now)['proj', 'survey']
    t('requests straddling redeclaration use their recorded start, even when rounded durations put them on the other side',
      fresh['phases'][0]['done'] == 1 and fresh['phases'][0]['started'] == after['since'], fresh['phases'][0])
    t('the cost of a phase from the records: tokens per item, by project and phase name', abs(costs.get(('proj', 'D'), 0) - 10_000) < 1, costs)
    g = runs.progress(b + c, now=now, plans=runs.plans(now=now), costs=costs)
    r = g.get(('proj', 'survey'), {})
    ph = {x['name']: x for x in r.get('phases') or []}
    t('a planned run: every phase listed in plan order', list(ph) == ['B', 'C', 'D', 'E'], list(ph))
    t('a phase a later one has begun after is done, counted whole', ph.get('B', {}).get('state') == 'done' and ph['B'].get('done') == 30, ph.get('B'))
    t('the phase at work: running, its count from its headers', (ph.get('C', {}).get('state'), ph['C'].get('done'), ph['C'].get('total')) == ('running', 19, 50), ph.get('C'))
    t("the phase at work: time left from its own tokens per item and the run's throughput (31 items x 5,000 tokens at ~83 tokens/s, ~31 min)",
      ph['C'].get('left') and 1700 <= ph['C']['left'] <= 2000 and ph['C'].get('basis') == 'measured', ph.get('C'))
    t('a phase not begun, done before in an earlier run: 40 items x 10,000 tokens at the same throughput (~80 min)',
      ph.get('D', {}).get('state') == 'waiting' and ph['D'].get('left') and 4500 <= ph['D']['left'] <= 5100 and ph['D'].get('basis') == 'an earlier run', ph.get('D'))
    t("a phase never measured anywhere: this run's other phases stand for it, and it says so",
      ph.get('E', {}).get('left') and 400 <= ph['E']['left'] <= 700 and ph['E'].get('basis') == "this run's other phases", ph.get('E'))
    t('each phase finishes after the ones before it', ph['C'].get('finish') < ph['D'].get('finish') < ph['E'].get('finish')
      and abs(ph['E']['finish'] - (now + ph['C']['left'] + ph['D']['left'] + ph['E']['left'])) < 2, [ph[k].get('finish') for k in 'CDE'])
    t('the whole run: items of every phase, its time left the sum of the phases left, its finish the last phase\'s',
      (r.get('done'), r.get('total')) == (49, 130) and r.get('left') == ph['C']['left'] + ph['D']['left'] + ph['E']['left'] and abs(r.get('finish', 0) - ph['E']['finish']) < 2
      and r.get('scope') == 'whole run' and r.get('kind') == 'run', {k: r.get(k) for k in ('done', 'total', 'left', 'finish', 'scope')})
    t("the whole run's basis is its least certain phase's", r.get('basis') == "this run's other phases", r.get('basis'))
    t('the job is the phase at work, as the dashboard reads it', (r.get('job') or {}).get('name') == 'C' and r['job'].get('left') == ph['C']['left'], r.get('job'))

    slow = [rec(now - 1200 + 120 * k + 120, 'C', k, 50, 5_000) for k in range(10)]
    r2 = runs.progress(b + slow, now=now, plans=runs.plans(now=now), costs=costs)[('proj', 'survey')]
    d2 = {x['name']: x for x in r2['phases']}['D']
    t("half the throughput (another project took the other half): the same work's estimate doubles", d2.get('left') and 1.8 <= d2['left'] / ph['D']['left'] <= 2.2, (d2.get('left'), ph['D']['left']))

    r3 = runs.progress(b + c, now=now, plans=[], costs={}).get(('proj', 'survey'), {})
    t('no plan declared: the phases the headers name, in the order they began', [x['name'] for x in r3.get('phases') or []] == ['B', 'C'] and r3.get('total') == 80, r3.get('phases'))
    runs.declare('proj', 'fresh', [dict(name='one', items=12), dict(name='two', items=5)], now=now - 30)
    r4 = runs.progress([], now=now, plans=runs.plans(now=now), costs={}).get(('proj', 'fresh'), {})
    t('a plan just declared, nothing measured yet: shown, no made-up number', r4.get('total') == 17 and r4.get('left') is None and r4.get('finish') is None
      and all(x['left'] is None and x['state'] == 'waiting' for x in r4.get('phases') or [None]), r4)
    runs.declare('proj', 'fresh', end=True, now=now - 20)
    t('a run its client ended is no longer shown once idle', ('proj', 'fresh') not in runs.progress([], now=now + runs.ACTIVE + 60, plans=runs.plans(now=now + runs.ACTIVE + 60), costs={}))
    from unittest.mock import patch
    from localmodels import web
    runs.declare('proj', 'left open', [dict(name='one', items=3)], now=time.time() - runs.ACTIVE - 60)
    runs.declare('proj', 'just declared', [dict(name='one', items=3)])
    with patch.dict(dash._cache, clear=True), patch.object(llmshare, 'requests_log', return_value=[]), patch.object(llmshare, 'inflight', return_value=[]):
        going = {p['run'] for p in dash.going_plans()}
    t('a screen lists the plans whose run is going on: one left without an end for 15 minutes drops out',
      'just declared' in going and 'left open' not in going, going)
    words = [dict(at=time.time() - 5, project='proj', kind='batch', status=200, seconds=3, waited=0, step='left open 1 of 10')]
    with patch.dict(dash._cache, clear=True), patch.object(llmshare, 'requests_log', return_value=words), patch.object(llmshare, 'inflight', return_value=[]):
        phase, going = dash.live_runs().get(('proj', 'left open'), {}).get('kind'), {p['run'] for p in dash.going_plans()}
    t("step words that match a left-over plan's name do not bring the plan back", phase == 'phase' and 'left open' not in going, (phase, going))
    rows = [dict(key=key, held=held, finishing=finishing, at=time.time() - age)
            for key, held, finishing, age in (('old', 0, 0, 3600), ('holding', 2, 0, 3600), ('ending', 0, 1, 3600), ('new', 0, 0, 30))]
    with patch.object(web, 'pauses_view', return_value=rows):
        kept = [p['key'] for p in web.screen_pauses()]
    t('a screen lists a pause while it holds or finishes requests, or was just set', kept == ['holding', 'ending', 'new'], kept)
    t0 = time.time()
    def going_row(rid, name):                              # a program with one request answered and one in flight, as the gateway records them
        rec = dict(at=t0 - 5, since=t0 - 9, project='proj', kind='batch', status=200, seconds=4, waited=0, run=name, run_id=rid, run_total=40, run_done=3)
        mark = dict(since=t0 - 4, project='proj', kind='batch', state='answering', run=name, run_id=rid, run_total=40, run_done=4)
        rows = [dict(project='proj', pid=1, runs=[name], run_ids=[rid], batch=None, since=t0 - 4)]
        with patch.dict(dash._cache, clear=True), patch.object(llmshare, 'requests_log', return_value=[rec]), patch.object(llmshare, 'inflight', return_value=[mark]):
            dash.attach_runs(rows)
        return rows[0].get('batch') or {}
    old = runs.declare('proj', 'used again', now=t0 - 2 * runs.KEEP)['run_id']
    again = runs.from_headers({'X-Run': 'used again', 'X-Run-Total': '40'}, 'proj')
    b = going_row(again['run_id'], 'used again')
    t('a run whose name was last used longer ago than plans are read: shown, under the ID its requests carry',
      again['run_id'] == old and (b.get('total'), b.get('run_id')) == (40, old), b)
    b = going_row('ab' * 16, 'from a front')
    t('a run with no plan on this host (a peer answering for a front): shown, under the ID its requests carry', (b.get('total'), b.get('run_id')) == (40, 'ab' * 16), b)
    for how, headers in (('its name', lambda rid: {'X-Run': 'days long'}), ('its ID', lambda rid: {'X-Run-ID': rid})):
        rid = runs.declare('proj', 'days long', [dict(name='one', items=3), dict(name='two', items=5)], now=t0 - 0.75 * runs.KEEP)['run_id']
        got = runs.from_headers(headers(rid), 'proj')
        kept = next((p for p in runs.plans(t0 + 0.5 * runs.KEEP) if p['run'] == 'days long'), {})
        t(f'a run still sending requests by {how} keeps its plan past the age at which unused ones are dropped',
          got['run_id'] == rid == kept.get('run_id') and [x['name'] for x in kept.get('phases') or []] == ['one', 'two'], kept)
    rid = runs.declare('proj', 'idle a day', [dict(name='one', items=3)], now=t0 - 23 * 3600)['run_id']
    runs.from_headers({'X-Run-ID': rid}, 'proj')
    t("a plan lasts from its run's last request, not from its declaration: idle for a day after one, it is still read",
      rid in [p['run_id'] for p in runs.plans(t0 + 26 * 3600)])
    rid = runs.declare('proj', 'over', now=t0 - 0.75 * runs.KEEP)['run_id']
    runs.declare('proj', 'over', end=True, now=t0 - 0.75 * runs.KEEP + 1)
    try: got = runs.from_headers({'X-Run-ID': rid}, 'proj')
    except runs.InactiveRun as e: got = str(e)
    t('a late request under the ID of a run that ended is refused; its plan stays ended', got == 'run has ended' and runs.resolve(rid)['ended'], got)
    ask = lambda since, done, **kw: dict(project='proj', run='scan', since=since, kind='batch', run_total=40, run_done=done, **kw)
    two = runs.progress([], [ask(t0 - 10, 5, run_id='aa' * 16, state='answering'), ask(t0 - 5, 6, run_id='bb' * 16, state='answering')], now=t0, plans=[], costs={})
    t('two runs of one name at work with no plan here: their shared progress is given to neither', not two['proj', 'scan'].get('run_id'), two)
    later = runs.progress([ask(t0 - 3604, 39, at=t0 - 3600, seconds=4, status=200, run_id='aa' * 16)], [ask(t0 - 5, 1, state='answering')], now=t0, plans=[], costs={})
    t("a new run whose requests carry no ID does not take an earlier run's", not later['proj', 'scan'].get('run_id'), later)
    again = runs.progress([ask(t0 - 60, 39, at=t0 - 50, seconds=10, status=200, run_id='aa' * 16)], [ask(t0 - 5, 1, state='answering', run_id='bb' * 16)], now=t0, plans=[], costs={})
    t('a run started again right after one of its name: the ID of the requests at work now', again['proj', 'scan'].get('run_id') == 'bb' * 16, again)
    open(os.path.join(runs.PLANS, 'junk.json'), 'w').write('[1, 2]')
    try: n, err = len(runs.plans(now=now)), None
    except Exception as e: n, err = 0, e
    t('a plan file of the wrong shape is skipped, never an exception', err is None and n >= 1, err)

    words = cli.track_words('run', r)
    t('the status line: the whole run, then the phase at work and the ones to come, each with its time',
      'run survey: 49 of 130' in words and 'phase C 19 of 50' in words and 'then D 40' in words and 'E 10' in words, words)
    real = dash.live_runs
    dash.live_runs = lambda: {('proj', 'survey'): r}
    try:
        rows = [dict(project='proj', pid=1, runs=['survey'], batch=None, since=now - 60)]
        dash.attach_runs(rows)
    finally: dash.live_runs = real
    t('the dashboard row: the whole run with its phases, and the phase at work as its job',
      len((rows[0].get('batch') or {}).get('phases') or []) == 4 and (rows[0].get('job') or {}).get('name') == 'C', rows[0])
    from localmodels import names
    names.set_private('proj', True); names.set_label('proj', 'D', 'deep check')
    try: shown, g2 = names.user(rows[0]), names.run(r)
    finally: names.set_private('proj', False); names.forget('proj')
    t('a private project: its phase and run names hidden on every screen unless labelled, the counts kept',
      [x['name'] for x in shown['batch']['phases']] == [None, None, 'deep check', None] and shown['batch']['name'] is None and shown['job']['name'] is None
      and [x['name'] for x in g2['phases']] == [None, None, 'deep check', None] and g2['phases'][1]['done'] == 19, shown['batch']['phases'])
    t('the status line numbers a phase with no name to show', 'phase #2 19 of 50' in cli.track_words('run', shown['batch']), cli.track_words('run', shown['batch']))


def test_sessions(box):
    print('Claude Code and OpenCode: session activity, attribution, subagent counts, and title privacy')
    from localmodels import sessions
    real = sessions.CLAUDE, sessions.DESKTOP
    sessions.CLAUDE, sessions.DESKTOP = os.path.join(box, 'claude-projects'), os.path.join(box, 'claude-desktop')
    sdir = os.path.join(sessions.CLAUDE, '-Users-x-Documents-proj', 'sid1')
    os.makedirs(os.path.join(sdir, 'subagents', 'workflows', 'wf'))
    open(sdir + '.jsonl', 'w').write(json.dumps(dict(cwd='/Users/x/Documents/proj')) + '\n')
    open(os.path.join(sdir, 'subagents', 'agent-1.meta.json'), 'w').write(json.dumps(dict(description='a secret description')))
    open(os.path.join(sdir, 'subagents', 'agent-1.jsonl'), 'w').write('{}\n')
    open(os.path.join(sdir, 'subagents', 'workflows', 'wf', 'journal.jsonl'), 'w').write(
        '\n'.join(json.dumps(e) for e in (dict(type='started', agentId='a', label='secret label one'), dict(type='started', agentId='b', label='secret label two'),
                                             dict(type='result', agentId='a'))) + '\n')
    try: r = sessions.recent()
    finally: sessions.CLAUDE, sessions.DESKTOP = real
    t('a session with one subagent and a workflow of two agents, one done: the counts, and no free text',
      r and r[0]['subagents'] == 1 and r[0]['workflows'][0]['running'] == 1 and r[0]['workflows'][0]['agents'] == 2 and 'secret' not in json.dumps(r), r)

    import sqlite3
    from contextlib import closing
    from unittest.mock import patch
    from localmodels import cli, dash, mcp_server, names, web, whois
    path = os.path.join(box, 'OpenCode #1.db')
    now = int(time.time() * 1000)
    def stamp(age): return None if age is None else now - age * 1000
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('create table project (id text primary key, worktree text)')
        db.execute("insert into project values ('repo', '/projects/demo')")
        db.execute('create table session_v2 (id text primary key, parent_id text, directory text, title text, model text, '
                   'time_updated integer, time_busy integer, time_idle integer, time_archived integer, project_id text)')
        for key, parent, updated, busy, idle, archived in (
                ('busy', None, 0, 300, 400, None), ('idle', None, 1, 20, 2, None),
                ('child', 'ses_busy', 1, 20, None, None), ('finished-child', 'ses_busy', 1, 20, 1, None),
                ('archived', None, 1, 2, 1, now), ('yesterday', None, 1, 86410, 86400, None)):
            db.execute('insert into session_v2 values (?,?,?,?,?,?,?,?,?,?)', ('ses_' + key, parent, '/projects/demo', 'title ' + key,
                       '{"id":"model"}', stamp(updated), stamp(busy), stamp(idle), archived, None))
        db.execute("update session_v2 set directory = '/worktrees/feature-copy', project_id = 'repo' where id = 'ses_busy'")
    with patch.object(sessions, 'CLAUDE', os.path.dirname(os.path.dirname(sdir))), patch.dict(os.environ, OPENCODE_DB=path), patch.dict(dash._cache, clear=True):
        cs = sessions.recent()
        t('Claude Code and OpenCode share a newest-first list; archived, old, and child sessions are not separate rows',
          {(c['id'], c.get('source')) for c in cs} == {('sid1', 'Claude Code'), ('ses_busy', 'OpenCode'), ('ses_idle', 'OpenCode')}
          and [c['last'] for c in cs] == sorted((c['last'] for c in cs), reverse=True))
        oc = {c['id']: c for c in cs if c.get('source') == 'OpenCode'}
        t('OpenCode uses its busy and idle times, groups worktrees by project, counts working subagents, and reads no child titles',
          oc and oc['ses_busy']['working'] and oc['ses_busy']['subagents'] == 1 and not oc['ses_idle']['working']
          and oc['ses_busy']['project'] == oc['ses_idle']['project'] == 'demo' and oc['ses_busy']['model'] == 'model' and 'title child' not in json.dumps(cs))
        t('a longer session window includes older OpenCode sessions', 'ses_yesterday' in {c['id'] for c in sessions.recent(72)})
        t('the old Claude-only reader and new running rows distinguish the clients',
          [c['id'] for c in dash.claude()] == ['sid1'] and
          {r['kind'] for r in dash.running(dict(sessions=cs, users=[])) if not r.get('idle')} == {'claude', 'opencode'})
        t('an OpenCode request resolves its session title', sessions.title_of('ses_busy') == 'title busy')
        t('the gateway at login inherits the same OpenCode database location', cli._plist()['EnvironmentVariables']['OPENCODE_DB'] == path)
        with patch.object(whois, 'args_env', return_value=(['tool'], {'OPENCODE_SESSION_ID': 'ses_busy'})), \
             patch.object(whois, 'cwd_of', return_value='/projects/demo'), patch.dict(os.environ, {'OPENCODE_SESSION_ID': 'ses_busy'}, clear=True):
            t('OpenCode tools and leases carry the same session ID', whois.identity(987654)['session'] == llmshare.me().get('session') == 'ses_busy')
        with patch.dict(os.environ, OPENCODE_SESSION_ID='ses_child', CLAUDE_CODE_SESSION_ID='', CLAUDE_CODE_HOST_SESSION_ID=''), llmshare.lease('demo', [B], 'ask'):
            snap, mcp = web._snapshot(), mcp_server.status()
            t("a subagent using a model marks its parent's dashboard row and preserves the Claude-only field",
              [c['id'] for c in snap['sessions'] if c['uses']] == ['ses_busy'] and [c['id'] for c in snap['claude']] == ['sid1'])
            t('MCP reports both session counts and attributes an OpenCode lease to OpenCode alone',
              mcp['opencode_sessions'] == dict(working=1, idle=1) and mcp['claude_sessions'] == dict(working=1, idle=0)
              and any(r.get('opencode_session') == 'title busy' and not r.get('claude_session') for r in mcp['using_now']))
        record = dict(project='another-project', session='ses_child', at=time.time())
        with patch.object(llmshare, 'recent_requests', return_value=[record]):
            row = web.recent(1)[0]
            t('a recent request from a subagent identifies its client and root session', row.get('session_source') == 'OpenCode' and row['title'] == 'title busy')
        with patch.object(names, 'private', side_effect=lambda project: project == 'demo'), patch.object(llmshare, 'recent_requests', return_value=[record]):
            t('private OpenCode projects hide session titles on both session and client rows',
              names.session(oc['ses_busy'])['title'] == 'an OpenCode session' and sessions.title_of('ses_busy') is None and web.recent(1)[0]['title'] is None)
        with patch.object(names, 'presenting', return_value={'keep': ['demo']}):
            t('screenshot mode also hides OpenCode titles for kept projects',
              names.session(oc['ses_busy'])['title'] == 'an OpenCode session' and sessions.title_of('ses_busy') is None)
        with patch.dict(os.environ, OPENCODE_DB=path + '.absent'):
            t('a Mac without OpenCode still lists Claude and creates no database',
              [c['id'] for c in sessions.recent()] == ['sid1'] and not os.path.exists(path + '.absent'))


def test_names(box):
    print('names: what every screen calls a project, its batches and jobs, set by the person; private shows only those')
    from localmodels import llmshare as L, names
    names.FILE = os.path.join(box, 'names.json')
    t('nothing set: every name shows as it is seen', names.project('folder-123') == 'folder-123' and names.step('proj', 'extract files 8 of 360') == 'extract files 8 of 360')
    names.set_project('folder-123', 'casework')
    t("a project's folder name shows as the name set", names.project('folder-123') == 'casework')
    s = names.session(dict(id='s1', project='folder-123', title='Secret title'))
    t('a Claude session in that folder shows under the name; its title stays while the project is not private', s['project'] == 'casework' and s['title'] == 'Secret title', s)
    rows = [dict(project='folder-123', kind='batch', seconds=10, waited=0, prompt_tokens=5, completion_tokens=5, step='notes'),
            dict(project='casework', kind='batch', seconds=10, waited=0, prompt_tokens=5, completion_tokens=5, step='extract files 3 of 9')]
    by = L.by_project([names.request(r) for r in rows])
    t('two names seen (a folder and a header) show as one project, their counts together', list(by) == ['casework'] and by['casework']['requests'] == 2, by)
    names.set_private('casework', True)
    s = names.session(dict(id='s1', project='folder-123', title='Secret title'))
    t('private: no Claude session title, only the words every screen can print', s['project'] == 'casework' and s['title'] == 'a Claude Code session', s)
    from localmodels import dash
    sess = dict(s, id='s1', working=True, last=time.time(), subagents=0, workflows=[])
    try: rows = dash.running(dict(claude=[sess], users=[], extra={})); err = None
    except Exception as e: rows, err = [], e
    t("the terminal dash's rows render a private project's session", err is None and any('a Claude Code session' in r['what'] for r in rows), repr(err) if err else rows)
    t('private: a step in free words is hidden; one that counts keeps only its count', names.step('folder-123', 'reading notes.pdf') is None
      and names.step('casework', 'extract files 8 of 360') == '8 of 360', (names.step('folder-123', 'reading notes.pdf'), names.step('casework', 'extract files 8 of 360')))
    names.set_label('casework', 'extract files', 'Exhibit text')
    names.set_label('casework', 'nightly_run.py', 'Nightly check')
    names.set_label('casework', 'night run', 'Nightly batch')
    t('a job named: its label shows, with its count', names.step('casework', 'extract files 8 of 360') == 'Exhibit text 8 of 360')
    u = names.user(dict(project='casework', app='nightly_run.py', title='Secret title', step='extract files 8 of 360',
                        batch=dict(name='night run', phase='extract files', total=9, done=3), job=dict(name='extract files', total=360, done=8)))
    t('a program on the dash: project, script, batch and job show their labels; the title is hidden',
      (u['project'], u['app'], u['title'], u['batch']['name'], u['batch']['phase'], u['job']['name'], u['step'])
      == ('casework', 'Nightly check', None, 'Nightly batch', 'Exhibit text', 'Exhibit text', 'Exhibit text 8 of 360'), u)
    u = names.user(dict(project='casework', app='other.py', title='t', step=None, batch=dict(name='unnamed run', total=4, done=1), job=None))
    t('private: a script or batch with no label shows no name of its own', u['app'] is None and u['batch']['name'] is None, u)
    names.set_private('casework', False)
    u = names.user(dict(project='casework', app='other.py', title='t', step=None, batch=dict(name='unnamed run', total=4, done=1), job=None))
    t('public again: unlabelled names show as they are', u['app'] == 'other.py' and u['batch']['name'] == 'unnamed run' and u['title'] == 't', u)
    from localmodels import web
    real_colors, web.COLORS = web.COLORS, os.path.join(box, 'colors.json')
    now_ = time.time()
    with open(L.REQUESTS, 'a') as f:
        for k in range(3): f.write(json.dumps(dict(at=now_ - 60 * k - 5, project='folder-123', kind='batch', status=200, seconds=4, waited=0, completion_tokens=10)) + '\n')
        f.write(json.dumps(dict(at=now_ - 1200, project='quiet-one', kind='batch', status=200, seconds=4, waited=0, completion_tokens=10)) + '\n')
    h = web._history(60)
    t('the charts count as active a project with a request in the last 15 minutes, not one from 20 minutes ago',
      'casework' in h['active'] and 'quiet-one' in h['answering'] and 'quiet-one' not in h['active'], h['active'])
    rec = web.recent(5)
    t('the charts and the last requests show the name set, never the folder name',
      'folder-123' not in h['answering'] and 'casework' in h['answering'] and 'folder-123' not in h['requests']['by']
      and all(r['project'] != 'folder-123' for r in rec), (list(h['answering']), list(h['requests']['by']), [r['project'] for r in rec]))
    t('the colors sent to the page cover only the names shown; a renamed name gives up its slot',
      'folder-123' not in web.colors(['casework']) and 'folder-123' not in json.load(open(web.COLORS))['slots'], json.load(open(web.COLORS)))
    web.COLORS = real_colors
    names.forget('casework', 'night run'); names.forget('folder-123')
    t('forget a label, then a project name: back to as seen', names.project('folder-123') == 'folder-123' and names.label('casework', 'night run') == 'night run')
    t('the names file stays a plain JSON object', isinstance(json.load(open(names.FILE)), dict))

    print('the throughput chart: requests still answering count at the rate their instance was measured at; the bucket under way is its own average')
    real_colors, web.COLORS = web.COLORS, os.path.join(box, 'colors.json')
    now_, rated, unrated = time.time(), 'fam/rate on m4', 'fam/rate:2'
    with open(L.REQUESTS, 'a') as f:           # three answers on the peer's copy, 7 to 17 minutes ago: 2,000 tokens in 200 s of answering each
        for k in range(3): f.write(json.dumps(dict(at=now_ - 420 - 300 * k, project='rate-test', kind='batch', status=200, copy=rated,
                                                   seconds=290, paused=60, waited=30, completion_tokens=2000)) + '\n')
        f.write(json.dumps(dict(at=now_ - 120, project='paused-rate', status=200, copy='test/paused',
                                seconds=70, paused=60, completion_tokens=50)) + '\n')
    os.makedirs(L.INFLIGHT, exist_ok=True)
    marks, base = [os.path.join(L.INFLIGHT, f'{os.getpid()}-rate{k}.json') for k in range(4)], dict(hub_pid=os.getpid(), project='rate-test', kind='batch',
                                                                                                  since=now_ - 130, t0=now_ - 130, ep='completions', answer=5000)
    for path, more in zip(marks, (dict(state='answering', answering_since=now_ - 120, copy=rated), dict(state='answering', answering_since=now_ - 120, copy=rated),
                                  dict(state='queued', copy=None), dict(state='answering', answering_since=now_ - 120, copy=unrated))):
        with open(path, 'w') as f: json.dump(dict(base, **more), f)
    try: h = web._history(60)
    finally:
        for path in marks: os.remove(path)
        web.COLORS = real_colors
    n, per = h['n'], 60 // h['step']
    t('one minute paused and ten seconds generating occupies ten seconds on the chart',
      abs(sum(h['answering']['paused-rate']) * h['step'] - 10) < 0.2)
    inflight = h.get('inflight') or [0.0] * n
    minute = lambda xs: sum(xs[n - per:]) / per
    t("in flight: the two answering on the measured copy count 10 tokens a second each (its answers' tokens over their answering time), to the present;"
      " the queued one and the copy never measured add nothing", abs(minute(inflight) - 20) < 0.5 and h.get('estimated') == 2 and h.get('unmeasured') == 1,
      (minute(inflight), h.get('estimated'), h.get('unmeasured')))
    t('the bucket under way reads the average over its elapsed part, not over the whole step: the right edge does not dip',
      abs(inflight[-1] - 20) < 0.5 and abs(h['answering'].get('rate-test', [0])[-1] - 3) < 0.05, (inflight[-1], {p: v[-1] for p, v in h['answering'].items()}))

    print('screenshot mode: the projects kept show by name; every other one as "other", private; no session title anywhere')
    from localmodels import web
    names.set_present(5, ['research', 'local-models'])
    t('a kept project shows as it is, any other as "other"', names.project('research') == 'research' and names.project('folder-123') == 'other'
      and names.project('casework') == 'other', (names.project('research'), names.project('folder-123')))
    u = names.user(dict(project='folder-123', app='private-script.py', step='extract files 3 of 9', title='Secret title',
                        batch=dict(name='filings', phase='extract files', now=[dict(step='notes on a person')])))
    t('a client of another project: "other", no script, no title, no batch or job names, a count only',
      u['project'] == 'other' and u['app'] is None and u['title'] is None and u['step'] == '3 of 9' and u['batch']['name'] is None
      and u['batch']['now'][0]['step'] is None, u)
    k = names.user(dict(project='research', app='demo', step='records 4 of 40', title='a title', batch=dict(name='consistency check')))
    t("a kept project's steps and batch show, but never a session title", k['step'] == 'records 4 of 40' and k['batch']['name'] == 'consistency check' and k['title'] is None, k)
    c = names.session(dict(id='s2', project='local-models', title='Email to someone'))
    t('a Claude Code session: its kept project shows, its title is replaced', c['project'] == 'local-models' and c['title'] == 'a Claude Code session', c)
    real = web.errors.summary
    web.errors.summary = lambda minutes=10: dict(count=2, minutes=10, last=dict(at=1, source='gateway', where='GET /x', error='a path /Users/someone'))
    try: snap = web.snapshot()
    except Exception as e: snap = {'error': repr(e)}
    web.errors.summary = real
    t('the error banner keeps its count, never the details', snap.get('errors') == dict(count=2, minutes=10), snap.get('errors'))
    t("the dashboard's data carries no list of this Mac's busiest programs (the page never drew it)", 'top' not in snap, sorted(snap))
    t('the data says screenshot mode is on, so the page lists only the kept projects', snap.get('presenting') is True, snap.get('presenting'))
    with open(names._present_file(), 'w') as f: json.dump(dict(until=time.time() - 1, keep=['research']), f)
    names._present['checked'] = 0.0
    t('at its end it is off by itself: names as set again', names.project('folder-123') == 'folder-123' and names.presenting() is None)
    names.present_off()
    t('off: names as set', names.project('folder-123') == 'folder-123' and names.presenting() is None)


# ---------------------------------------------------------------- the shared layer, across processes
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HELPER = r"""
import os, sys, time
sys.path.insert(0, sys.argv[1])
from localmodels import llmshare as L
what, arg = sys.argv[2], (sys.argv[3] if len(sys.argv) > 3 else '')
if what == 'gateway':
    r = L.register(dict(gen=1))
    if arg: r.update(started=round(time.time() - float(arg), 2))
    out = 'registered'
elif what == 'role': out = 'took' if L.Role(arg).try_take() else 'busy'
elif what == 'slot': out = 'took' if L.Counted('peer', 'family').take(int(arg)) is not None else 'full'
elif what == 'start': out = 'up' if L.start_server('test', 60) else 'down'
elif what == 'ctx':                                       # a gateway's request of `arg` tokens holding a slot (admission by context size)
    L.parallel_of = lambda m: 4
    with L.slot_any(['test/ctx'], wait=5, need=int(arg), fits=lambda m, load, need: load <= 0 or load + need <= 100) as (m, w):
        print('took', flush=True); sys.stdin.read()
    sys.exit(0)
elif what == 'interactive':
    reg = L.register(dict(gen=1))
    print('registered', flush=True); sys.stdin.readline()
    path = os.path.join(L.INFLIGHT, f'{os.getpid()}-1.json')
    def publish(cands, until):
        L._write(path, dict(hub_pid=os.getpid(), kind='chat', state='queued', cands=cands, until=until))
    def waiting(unfit):
        print('queued', flush=True); sys.stdin.readline()
    L.parallel_of = lambda m: 1
    with L.slot_any([arg], kind='chat', publish=publish, waiting=waiting):
        print('granted', flush=True)
    sys.exit(0)
print(out, flush=True)
if what != 'start': sys.stdin.read()                      # hold what it took until the test lets go
"""


def helper(state, *args, env=None):
    """A separate process on the shared state: -> (the process, what it said)."""
    p = subprocess.Popen([sys.executable, '-c', HELPER, REPO, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                         env=dict(os.environ, LOCALMODELS_STATE=state, **(env or {})))
    return p, p.stdout.readline().strip()


def stop(p, kill=False):
    if kill: p.kill()
    else:
        try: p.stdin.close()
        except OSError: pass
    try: p.wait(10)
    except subprocess.TimeoutExpired: p.kill(); p.wait()


def fresh():
    """Forget what llmshare cached about the registry (it keeps each answer for a second)."""
    llmshare._live.clear(); llmshare._gw['at'] = 0.0


def test_shared(box):
    print('the shared layer: the registry, roles, the admission order across gateways, marks, leases, peer slots, one server start, the listing')
    from localmodels import errors, llmshare as L
    state = os.path.join(box, 'shared'); os.makedirs(state)
    old, procs = L.use_state(state), []
    real = L.parallel_of, L.LMS, L.api_models, dict(L._ps)
    try:
        print('  admission by context size across gateways: the context a slot holds is written in its lock file')
        L.parallel_of = lambda m: 4
        fit = lambda m, load, need: load <= 0 or load + need <= 100          # a budget of 100 tokens
        g, said = helper(state, 'ctx', '60'); procs.append(g)
        t('another gateway holds 60 of the instance\'s 100 tokens: every process reads it', said == 'took' and L.slot_load('test/ctx') == 60, (said, L.slot_load('test/ctx')))
        try:
            with L.slot_any(['test/ctx'], wait=1, need=60, fits=fit): took = True
        except TimeoutError: took = False
        t('a request of 60 more in this process waits (a handoff never admits twice against one budget)', not took)
        with L.slot_any(['test/ctx'], wait=2, need=30, fits=fit) as (m, w):
            t('one of 30 fits beside it, and the load counts both', m == 'test/ctx' and L.slot_load('test/ctx') == 90, L.slot_load('test/ctx'))
        t('released: its slot no longer counts', L.slot_load('test/ctx') == 60, L.slot_load('test/ctx'))
        stop(g, kill=True); procs.remove(g)
        t('a gateway killed with its slot held: the kernel frees the lock, and what its file says no longer counts', L.slot_load('test/ctx') == 0, L.slot_load('test/ctx'))
        L.parallel_of = real[0]
        t("use_state: every shared path moves, every module's too", L.SHARED == state and L.GATEWAYS == os.path.join(state, 'run', 'gateways')
          and L.LISTING == os.path.join(state, 'listing.json') and errors.FILE == os.path.join(state, 'errors.jsonl') and crashes.STATE.startswith(state))

        a, said = helper(state, 'gateway', str(4 * 3600)); procs.append(a)          # registered "four hours ago"
        b, _ = helper(state, 'gateway', '3600'); procs.append(b)                      # (a mark never predates its gateway)
        fresh(); rows = L.live_gateways()
        t('the registry: two live gateways, each by the lock it holds, with its row', said == 'registered'
          and sorted(r['pid'] for r in rows) == sorted([a.pid, b.pid]) and all(r.get('state_protocol') == L.STATE_PROTOCOL for r in rows), rows)
        t('gateway_live: True for a registered gateway, None for a pid that never registered', L.gateway_live(a.pid) is True and L.gateway_live(os.getpid()) is None)

        os.makedirs(L.INFLIGHT, exist_ok=True)
        def mark(name, **d):
            path = os.path.join(L.INFLIGHT, name); L._write(path, d); return path
        now = time.time()
        long_ = mark(f'{a.pid}-1.json', hub_pid=a.pid, since=now - 3 * 3600, state='answering', kind='batch')
        stale = mark(f'{a.pid}-2.json', hub_pid=a.pid, since=now - 60, state='answering', kind='batch'); os.utime(stale, (now - 400, now - 400))
        reused = mark(f'{a.pid}-3.json', hub_pid=a.pid, since=now - 5 * 3600, state='answering', kind='batch')
        legacy = mark(f'{os.getpid()}-1.json', hub_pid=os.getpid(), since=now - 3600, state='answering', kind='batch')
        legacy_old = mark(f'{os.getpid()}-2.json', hub_pid=os.getpid(), since=now - 3 * 3600, state='answering', kind='batch')
        fresh(); L.inflight()
        there = lambda f: os.path.exists(f)
        t("marks: a live registered gateway's mark lives past 2 h while touched", there(long_))
        t('marks: one untouched for MARK_STALE is removed, and one older than its gateway (a reused pid)', not there(stale) and not there(reused))
        t('marks: a gateway older than the registry keeps its rule: its pid alive, 2 h at most', there(legacy) and not there(legacy_old))
        os.remove(legacy)

        L.parallel_of = lambda m: 1
        M = 'test/one'
        chat, _ = helper(state, 'interactive', M); procs.append(chat)
        with L.slot(M):                                   # let the other worker publish before a slot becomes free
            with patch.object(time, 'time', return_value=now):
                assert not L._ahead_elsewhere((1, now, os.getpid(), 0))
                chat.stdin.write('\n'); chat.stdin.flush()
                assert chat.stdout.readline().strip() == 'queued'
        with patch.object(time, 'time', return_value=now + 0.01):
            try:
                with L.slot_any([M], wait=-1, kind='batch', publish=lambda *args: None): overtook = True
            except TimeoutError: overtook = False
        chat.stdin.write('\n'); chat.stdin.flush()
        t('a published interactive ticket wins the grant even just after another worker read the queue',
          not overtook and chat.stdout.readline().strip() == 'granted')
        stop(chat); procs.remove(chat)
        mark(f'{a.pid}-10.json', hub_pid=a.pid, state='queued', prio=1, t0=now - 10, cands=[M], until=now + 60, n=10)
        mark(f'{b.pid}-11.json', hub_pid=b.pid, state='queued', prio=0, t0=now - 5, cands=[M], until=now + 60, n=11)
        def turn(kind, since=None, wait=0.6):
            seen = []
            try:
                with L.slot_any([M], wait=wait, kind=kind, since=since, publish=lambda c, u: seen.append((c, u))) as (got, w): return got, seen
            except TimeoutError: return None, seen
        fresh()
        got, seen = turn('batch')
        t('admission across gateways: a batch waits behind earlier waiters in other gateways', got is None and seen and seen[0][0] == [M]
          and abs(seen[0][1] - (time.time() + 0.6)) < 1.5, seen)
        t('people first: a chat waits only behind an earlier chat', turn('chat')[0] is None and turn('chat', since=now - 20)[0] == M)
        t('people first: a batch queued earliest still waits behind a chat', turn('batch', since=now - 20)[0] is None)
        L._write(os.path.join(L.INFLIGHT, f'{b.pid}-11.json'), dict(hub_pid=b.pid, state='queued', prio=1, t0=now - 10, cands=[M], until=now + 60, n=11))
        fresh(); first = min(a.pid, b.pid, os.getpid())
        t('equal since: the lower pid goes first', (turn('batch', since=now - 10)[0] == M) == (first == os.getpid()))
        for f in (f'{a.pid}-10.json', f'{b.pid}-11.json'):
            d = json.load(open(os.path.join(L.INFLIGHT, f))); d['until'] = now - 10; L._write(os.path.join(L.INFLIGHT, f), d)
        fresh()
        t('a queued mark whose until passed (by 5 s) is ignored', turn('batch')[0] == M)
        t('waiting(): every live gateway\'s queued marks, by kind', L.waiting() == dict(people=0, others=2), L.waiting())

        os.makedirs(L.LEASES, exist_ok=True)
        path = L.hub_lease_path('proj', 4242, 'peer')
        t('the hub lease is per gateway: <project>-<holder>-<front>-hub-<gateway pid>.json; holder 0 is never written',
          os.path.basename(path) == f'proj-4242-peer-hub-{os.getpid()}.json' and L.hub_lease_path('proj', 0) is None, path)
        me = os.getpid()
        for n in (f'proj-{me}-1.json', f'proj-{me}-hub.json', f'proj-{me}-hub-77.json'): open(os.path.join(L.LEASES, n), 'w').write('{}')
        t("a client's own leases leave the hub's out, in both name forms", [os.path.basename(f) for f in L.run_leases(me)] == [f'proj-{me}-1.json'])
        for n in (f'proj-{me}-1.json', f'proj-{me}-hub.json', f'proj-{me}-hub-77.json'): os.remove(os.path.join(L.LEASES, n))
        gone = subprocess.Popen([sys.executable, '-c', 'pass']); gone.wait()
        L._write(os.path.join(L.LEASES, f'proj-{gone.pid}-hub-{b.pid}.json'), dict(v=2, project='proj', pid=gone.pid, models=[M], kind='batch', since=now, via='hub', hub_pid=b.pid, beat=time.time()))
        L._write(os.path.join(L.LEASES, f'proj-{gone.pid}-9.json'), dict(v=2, project='proj', pid=gone.pid, models=[M], kind='batch', since=now, beat=time.time()))
        fresh(); ls = L.leases()
        t("a hub lease lives while its gateway does, though its client left; a run lease dies with its process",
          [d.get('via') for d in ls] == ['hub'] and not os.path.exists(os.path.join(L.LEASES, f'proj-{gone.pid}-9.json')), ls)
        stop(b, kill=True); fresh()
        t('its gateway gone, the hub lease goes too, and the registry forgets that gateway', L.leases() == [] and L.gateway_live(b.pid) is False
          and L.gateway_live(b.pid) is False and [r['pid'] for r in (fresh() or L.live_gateways())] == [a.pid])
        stop(a, kill=True); fresh(); L.inflight()
        t("a gateway gone: its marks go at once", not there(long_) and L.gateway_live(a.pid) is not True)

        role = L.Role('instance-manager')
        r1, said = helper(state, 'role', 'instance-manager'); procs.append(r1)
        t('a role has one holder: another process holds it and this one cannot take it', said == 'took' and role.holder() == r1.pid and not role.try_take())
        stop(r1, kill=True)
        t('its holder gone, the role is free and taken here', role.holder() is None and role.try_take() and role.holder() == os.getpid()
          and L.roles().get('instance-manager') == os.getpid())
        r2, said = helper(state, 'role', 'instance-manager'); procs.append(r2)
        t('while held here, another process is refused', said == 'busy')
        role.release(); stop(r2)
        t('released: nobody holds it', role.holder() is None and 'instance-manager' not in L.roles())

        took = [helper(state, 'slot', '2') for _ in range(3)]; procs += [p for p, _ in took]
        t('peer slots: three processes, cap 2: two hold one, the third is refused', sorted(w for _, w in took) == ['full', 'took', 'took'], [w for _, w in took])
        holders = [p for p, w in took if w == 'took']
        stop(holders[0], kill=True)
        c = L.Counted('peer', 'family'); fd = c.take(2)
        t('a killed holder frees its slot', fd is not None and c.held() == 2)
        p3, w3 = helper(state, 'slot', '1'); procs.append(p3)
        t('a smaller cap is respected: 2 held, cap 1: refused', w3 == 'full')
        c.give(fd)
        t('still one held, cap 1: refused', c.take(1) is None and c.held() == 1)
        stop(holders[1], kill=True)
        fd = c.take(1)
        t('none held: taken', fd is not None and c.held() == 1); c.give(fd)

        s = socket.socket(); s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]; s.close()
        fake, log, pidf = os.path.join(box, 'lms-start'), os.path.join(box, 'lms-start.log'), os.path.join(box, 'server.pid')
        open(fake, 'w').write(f'#!/bin/sh\necho "$@" >> {log}\nsleep 1\n{shlex.quote(sys.executable)} -c "import http.server as h; '
                              f"h.HTTPServer(('127.0.0.1', {port}), h.BaseHTTPRequestHandler).serve_forever()\" >/dev/null 2>&1 &\necho $! > {pidf}\nsleep 0.5\n")
        os.chmod(fake, stat.S_IRWXU)
        env = dict(LMS=fake, LMSTUDIO_URL=f'http://127.0.0.1:{port}')
        starts = [subprocess.Popen([sys.executable, '-c', HELPER, REPO, 'start'], stdout=subprocess.PIPE, text=True,
                                   env=dict(os.environ, LOCALMODELS_STATE=state, **env)) for _ in range(2)]
        said = [p.communicate(timeout=60)[0].strip().split('\n')[-1] for p in starts]   # (the one that starts it logs a line first)
        lines = open(log).read().split('\n') if os.path.exists(log) else []
        t("LM Studio's server down in two processes at once: one 'lms server start', and both see it up",
          said == ['up', 'up'] and [l for l in lines if l] == ['server start'], (said, lines))
        try: os.kill(int(open(pidf).read()), 9)
        except (OSError, ValueError): pass

        rows2 = [dict(id=B, key=B, state='IDLE', size='1 GB', context=4096, parallel=4), dict(id=C2, key=B, state='IDLE', size='1 GB', context=4096, parallel=4)]
        L._write(L.LISTING, dict(v=1, rows=rows2, at=time.time(), good_at=time.time(), by=1))
        L._ps.update(at=0.0, rows=[], ok=False, good_at=0.0, tried=0.0); L._listing.update(checked=0.0, mtime=None)
        t('warm-up: the newest listing.json stands until the first lms ps', L.seed_listing() and [r['id'] for r in L._ps['rows']] == [B, C2] and L.read_ok())
        ps = os.path.join(box, 'lms-ps')
        open(ps, 'w').write("#!/bin/sh\necho '" + json.dumps([dict(identifier=B, modelKey=B, status='idle', sizeBytes=2**30, contextLength=4096, parallel=4)]) + "'\n")
        os.chmod(ps, stat.S_IRWXU)
        L.LMS, L.api_models = ps, (lambda timeout=3: {B: 4096, C2: 4096})
        got = L.loaded(fresh=True, force=True)
        t('a seeded listing keeps the carry-forward: an instance the server still lists stays', [r['id'] for r in got] == [B, C2], got)
        d = json.load(open(L.LISTING))
        t('each good listing is written for the other gateways', d.get('by') == os.getpid() and [r['id'] for r in d.get('rows', [])] == [B, C2], d.get('by'))
        later = time.time() + 1
        L._write(L.LISTING, dict(v=1, rows=rows2[:1], at=later, good_at=later, by=1)); L._listing.update(checked=0.0, mtime=None)
        t("a newer listing from another gateway is taken by a plain look", [r['id'] for r in L.loaded()] == [B])

        L.nudge('instance-manager'); n1 = L.nudged('instance-manager')
        t('a nudge is a touched file the role holder watches', n1 > 0 and L.nudged('peer-poller') == 0.0)
    finally:
        for p in procs:
            if p.poll() is None: stop(p, kill=True)
        L.parallel_of, L.LMS, L.api_models = real[0], real[1], real[2]; L._ps.clear(); L._ps.update(real[3])
        L.use_state(old); fresh()


def test_registry_views(box):
    print('the screens and the registry: gateway pids, the code a gateway runs, error records')
    from localmodels import dash, errors, llmshare as L
    state = os.path.join(box, 'views'); os.makedirs(state)
    old, procs = L.use_state(state), []
    try:
        g, _ = helper(state, 'gateway', '60'); procs.append(g)
        os.makedirs(L.INFLIGHT, exist_ok=True)
        L._write(os.path.join(L.INFLIGHT, f'{os.getpid()}-1.json'), dict(hub_pid=os.getpid(), since=time.time(), state='answering', kind='batch'))
        fresh(); real = dash._hub_pid
        dash._hub_pid = lambda: 999999
        pids = dash.gateway_pids()
        t('gateway pids: the registry, and a gateway older than it by its marks (never counted as a client)', g.pid in pids and os.getpid() in pids and 999999 not in pids, pids)
        stop(g, kill=True); os.remove(os.path.join(L.INFLIGHT, f'{os.getpid()}-1.json')); fresh()
        t('no gateway registered: /hub/health names it', dash.gateway_pids() == {999999})
        dash._hub_pid = real
    finally:
        for p in procs:
            if p.poll() is None: stop(p, kill=True)
        L.use_state(old); fresh()
    tree = os.path.join(box, 'release'); os.makedirs(os.path.join(tree, 'localmodels', '__pycache__')); os.makedirs(os.path.join(tree, 'bin'))
    open(os.path.join(tree, 'localmodels', 'a.py'), 'w').write('x = 1\n'); open(os.path.join(tree, 'bin', 'localmodels'), 'w').write('#!/bin/sh\n')
    d1 = dash.deploy_digest(tree)
    open(os.path.join(tree, 'localmodels', '__pycache__', 'a.cpython-39.pyc'), 'wb').write(b'cache'); open(os.path.join(tree, 'localmodels', '.DS_Store'), 'w').write('x')
    d2 = dash.deploy_digest(tree)
    open(os.path.join(tree, 'localmodels', 'a.py'), 'w').write('x = 2\n')
    t('the deploy digest: 16 hex characters, blind to __pycache__ and dotfiles, changed by any code change', len(d1) == 16 and d1 == d2 != dash.deploy_digest(tree)
      and dash.deploy_files(tree) == [os.path.join('bin', 'localmodels'), os.path.join('localmodels', 'a.py')], dash.deploy_files(tree))
    rec = errors.record('test: the record says which process', ValueError('x'), source='test')
    t('an error record says which process wrote it', rec and rec.get('pid') == os.getpid(), rec and {k: rec.get(k) for k in ('pid', 'gen')})


def test_web_state(box):
    print("the dashboard's shared files: colors.json under its lock, memory.jsonl from one sampler at a time")
    import fcntl, threading
    from localmodels import web
    hold = threading.Event()
    def holder():
        with open(web.COLORS + '.lock', 'a+') as h:
            fcntl.flock(h, fcntl.LOCK_EX); hold.set(); time.sleep(0.6)
    th = threading.Thread(target=holder); th.start(); hold.wait(5)
    t0 = time.time(); got = web.colors(['lab']); waited = time.time() - t0; th.join()
    t('colors.json: a second writer waits for the lock another process holds', waited >= 0.4 and got.get('lab'), round(waited, 2))
    web._mem.clear()
    now = time.time()
    open(web.MEMORY, 'w').write('\n'.join(json.dumps([round(now - k * 15), 50.0]) for k in (40, 30, 20)) + '\n')
    web.load_tail(); n1 = len(web._mem)
    open(web.MEMORY, 'a').write(json.dumps([round(now - 5), 51.0]) + '\n')
    web.load_tail()
    t('memory.jsonl: a gateway taking the sampler role adds only the rows newer than its own last one', n1 == 3 and len(web._mem) == 4, (n1, len(web._mem)))
    from unittest.mock import patch
    stop, sampled = threading.Event(), threading.Event()
    def pool(sample):
        sampled.set()
        return dict(hosts=[sample])
    with patch.object(web.admission, 'refresh_sample', return_value=dict(at=time.time(), used=40.0, total=128.0)), patch.object(web.dash, 'pool', pool):
        th = threading.Thread(target=web.sampler, args=(stop,)); th.start(); sampled.wait(2)
        t0 = time.time(); stop.set(); th.join(5)
    t('the sampler samples at once, then returns as soon as it is stopped (not 15 s later)', not th.is_alive() and time.time() - t0 < 1 and web._mem[-1][1] == 40.0, web._mem[-1])
    web._mem.clear()


def test_pictures(box):
    print('localmodels pictures: only in screenshot mode; crop boxes from the page, at the size the shot ends at; never the person\'s Chrome profile')
    from localmodels import pictures, names
    rects = dict(vw=1512, vh=900, tile0=[16, 82, 194, 90], tile3=[629, 82, 194, 90], models=[16, 182, 703, 370])
    b = pictures.crop_box(rects, ('tile0', 'tile3'), (3024, 1800))
    t('a crop is the union of its boxes, a margin around it, at 2x: x 10..829, y 76..178 in the page',
      b == (20, 152, 1638, 204), b)
    b = pictures.crop_box(dict(rects, edge=[0, 0, 100, 50]), ('edge',), (3024, 1800))
    t('a crop at the page edge stays inside the picture and never starts at 0 (sips centres a crop offset of 0)', b[0] >= 1 and b[1] >= 1 and b[0] + b[2] <= 3024, b)
    t('a box the page did not measure: no crop, said so', pictures.crop_box(rects, ('gone',), (3024, 1800)) is None)
    args = pictures.chrome_args('/x/chrome', '/tmp/p', 1512, 900, 'light', shot='/tmp/a.png')
    t("Chrome runs headless with its own profile, never the person's", '--headless=new' in args and '--user-data-dir=/tmp/p' in args, args)
    t('light and dark are forced, not taken from the Mac',
      any('preferredColorScheme=1' in a for a in args) and '--force-dark-mode' in pictures.chrome_args('/x', '/p', 1, 1, 'dark', shot='/a.png'))
    t('every picture the README shows is made', {s[0] for s in pictures.SHOTS} | {c[0] for c in pictures.CROPS}
      == {'dashboard-dark', 'dashboard-light', 'dashboard-large-dark', 'dashboard-large-light', 'tiles-1-dark', 'tiles-2-dark', 'models-dark', 'concurrency-dark', 'clients-dark'})
    with open(os.path.join(os.path.dirname(pictures.__file__), 'dash.html'), encoding='utf-8') as f: page = f.read()
    tiles = page.split('<section class="kpis">', 1)[1].split('</section>', 1)[0].count('class="card ')
    wanted = sorted({k for c in pictures.CROPS for k in c[2] if k.startswith('tile')})
    t('every tile a close-up is cut around is on the page', set(wanted) <= {f'tile{i}' for i in range(tiles)}, (wanted, tiles))
    real = names.presenting
    out = os.path.join(box, 'pics'); said = []
    try:
        names.presenting = lambda: None
        code = pictures.take(out, say=said.append)
        t('screenshot mode off: refused (exit 2), nothing written, and the words say how to turn it on',
          code == 2 and not os.path.exists(out) and any('localmodels present on' in w for w in said), said)
        names.presenting = lambda: dict(until=time.time() + 60, keep=['research'])
        said.clear(); code = pictures.take(out, say=said.append)
        t('screenshot mode ending within 5 minutes: refused too (it would end mid-capture)', code == 2 and not os.path.exists(out), said)
    finally: names.presenting = real


def test_affinity():
    print("prefix affinity: a conversation's key from its opening, in every API's shape; the copy that served it first, if it is a candidate")
    from localmodels import affinity
    affinity._seen.clear()
    sys_, u1, u2 = {'role': 'system', 'content': 'S'}, {'role': 'user', 'content': 'task 1'}, {'role': 'user', 'content': 'task 2'}
    more = [{'role': 'assistant', 'content': 'a'}, {'role': 'user', 'content': 'b'}]
    k = affinity.key(dict(model=B, messages=[sys_, u1]))
    t('chat: every turn of one conversation has its key', k and affinity.key(dict(model=B, messages=[sys_, u1] + more)) == k)
    t('chat: another task under the same system prompt, or another model, has another key',
      affinity.key(dict(model=B, messages=[sys_, u2])) != k and affinity.key(dict(model='other/model', messages=[sys_, u1])) != k)
    t('chat: leading system and developer messages are all part of the opening',
      affinity.key(dict(model=B, messages=[sys_, {'role': 'developer', 'content': 'D'}, u1])) != k)
    a = affinity.key(dict(model=B, system='S', messages=[u1])); a2 = affinity.key(dict(model=B, system='S', messages=[u1] + more))
    t('Anthropic messages: the system field and the first message', a and a == a2 and affinity.key(dict(model=B, system='T', messages=[u1])) != a)
    r = affinity.key(dict(model=B, instructions='S', input=[u1])); r2 = affinity.key(dict(model=B, instructions='S', input=[u1] + more))
    t('Responses: instructions and the first input item', r and r == r2)
    long_ = 'x' * affinity.PREFIX_CHARS
    t('a prompt as one string: its first PREFIX_CHARS characters', affinity.key(dict(model=B, prompt=long_ + 'tail one')) == affinity.key(dict(model=B, prompt=long_ + 'tail two'))
      and affinity.key(dict(model=B, input='hello')) != affinity.key(dict(model=B, input='hullo')))
    t('nothing to key on: None', affinity.key(dict(model=B, messages=[])) is None and affinity.key(dict(model=B)) is None and affinity.key('x') is None
      and affinity.key(dict(model=B, messages=[{'role': 'user', 'content': ''}])) is None)
    t('the key is a digest: no prompt text in it', len(k) == 24 and 'task' not in k)
    t('nothing remembered: the order is kept', affinity.order(k, [B, C2]) == [B, C2])
    affinity.remember(k, C2)
    t('remembered: its copy first, the rest in their order', affinity.order(k, [B, C2, 'm on peer']) == [C2, B, 'm on peer'])
    t('its copy not a candidate (down, draining, stalled, skipped): the order is kept', affinity.order(k, [B, 'm on peer']) == [B, 'm on peer'])
    affinity._seen[k] = (C2, time.time() - affinity.TTL - 1)
    t('after TTL it is forgotten', affinity.preferred(k) is None and k not in affinity._seen)
    size = affinity.SIZE; affinity.SIZE = 3
    for i in range(5): affinity.remember(f'k{i}', B)
    t('at most SIZE conversations, the least recently used dropped first', list(affinity._seen) == ['k2', 'k3', 'k4'])
    affinity.SIZE = size; affinity._seen.clear()


def test_routing(box):
    print("load-aware routing: this Mac's CPU busy fraction (mach tick deltas), a shift to the peers with hysteresis, and the slot order in one place")
    from unittest.mock import patch
    from localmodels import admission, routing
    P, Q = 'qwen/qwen3.6-35b-a3b on m4pro', 'qwen/qwen3.6-35b-a3b on other'
    t('the mach CPU ticks: four counters (user, system, idle, nice) that only grow',
      (lambda a, b: a and b and len(a) == 4 and all(y >= x for x, y in zip(a, b)))(routing.ticks(), (time.sleep(0.05), routing.ticks())[1]), routing.ticks())
    t('the busy fraction between two readings: user, system and nice over all ticks; a counter that wrapped at 2**32 still counts',
      routing.busy_between((100, 50, 800, 50), (180, 70, 900, 50)) == 0.5 and routing.busy_between((2**32 - 10, 0, 0, 0), (30, 0, 40, 0)) == 0.5
      and routing.busy_between((1, 1, 1, 1), (1, 1, 1, 1)) is None)
    m = routing.Meter(window=3)
    seq = [m.add(0, (0, 0, 0, 0)), m.add(1, (90, 0, 10, 0)), m.add(2, (180, 0, 20, 0)), m.add(3, (190, 0, 110, 0)), m.add(4, (200, 0, 200, 0))]
    t('the meter: none from one reading, then the busy fraction over the last WINDOW seconds, not since the start',
      seq[0] is None and seq[1] == 0.9 and seq[2] == 0.9 and seq[3] == round(190 / 300, 3) and seq[4] == round(110 / 300, 3), seq)
    c = dict(above=0.9, below=0.75, seconds=5)
    s = routing.Shift()
    states = [s.step(b, k, c) for k, b in enumerate([0.95] * 5)]
    t('above the threshold for less than its seconds: no shift yet', not any(states), states)
    t('above it for its seconds: shifted, since then', s.step(0.95, 5, c) and s.since == 5)
    t('between the two thresholds: still shifted (hysteresis)', s.step(0.8, 6, c) and s.step(0.76, 20, c))
    t('below the lower threshold for less than its seconds: still shifted', all(s.step(0.5, 21 + k, c) for k in range(5)))
    t('below it for its seconds: the normal order again', not s.step(0.5, 26, c))
    s = routing.Shift()
    flaps = [s.step(b, k, c) for k, b in enumerate([0.95, 0.95, 0.95, 0.8, 0.95, 0.95, 0.95, 0.95])]
    t('a dip below the threshold starts the count again: no shift from a few busy seconds at a time', not any(flaps), flaps)
    t('no reading: no shift', not routing.Shift().step(None, 0, c))
    with patch.object(llmshare, 'settings', return_value=dict(families={})):
        t('the default thresholds: 90% busy for 5 s shifts, below 75% for 5 s returns', routing.conf() == dict(above=0.9, below=0.75, seconds=5), routing.conf())
    with patch.object(llmshare, 'settings', return_value=dict(families={}, cpu_routing=dict(above=0.8))):
        t('"cpu_routing" in models.json sets them, the rest default', routing.conf() == dict(above=0.8, below=0.75, seconds=5), routing.conf())
    with patch.object(llmshare, 'settings', return_value=dict(families={}, cpu_routing=False)):
        t('"cpu_routing": false turns the shift off (the busy fraction is still measured)', routing.conf() is None)
    for bad in ('on', dict(above='90%')):
        try: llmshare.validate(dict(families={}, cpu_routing=bad)); rejected = False
        except ValueError as e: rejected = 'cpu_routing' in str(e)
        t(f'a "cpu_routing" of the wrong shape ({bad!r}) is not taken', rejected)

    print('load-aware routing: the slot order')
    o = routing.order
    t('normal: a batch takes this Mac\'s first instance, the peers\' first instances, then the second instance here', o([B, C2], [P], 'batch') == [B, P, C2])
    t('normal: a person waiting (chat, ask) takes this Mac\'s instances first', o([B, C2], [P], 'chat') == [B, C2, P] and o([B, C2], [P], 'ask') == [B, C2, P])
    t('normal: a peer whose first instance is full comes after this Mac\'s', o([B, C2], [P], 'batch', first_free=lambda x: False) == [B, C2, P])
    t('shifted: the peers come first for every kind', all(o([B, C2], [P], k, shifted=True) == [P, B, C2] for k in ('batch', 'chat', 'ask', 'other')))
    t('shifted: a peer whose own CPU is saturated keeps its normal place; one that is not goes first',
      o([B, C2], [P, Q], 'batch', shifted=True, busy_peer=lambda x: x == P) == [Q, B, P, C2]
      and o([B, C2], [P], 'chat', shifted=True, busy_peer=lambda x: True) == [B, C2, P])
    t('shifted with no peer up: this Mac\'s order', o([B, C2], [], 'batch', shifted=True) == [B, C2])
    t('prefix affinity, normal: the conversation\'s own copy first', o([B, C2], [P], 'batch', prefer=C2) == [C2, B, P] and o([B, C2], [P], 'chat', prefer=P) == [P, B, C2])
    t('prefix affinity, shifted: its own copy first among the peers, or first after them when it is on this Mac',
      o([B, C2], [P, Q], 'batch', shifted=True, prefer=Q) == [Q, P, B, C2] and o([B, C2], [P], 'batch', shifted=True, prefer=C2) == [P, C2, B])
    t('prefix affinity: a copy that is not a candidate changes nothing', o([B], [P], 'batch', prefer=C2) == [B, P])

    print("load-aware routing: the sampler publishes the figure; every gateway reads it")
    fake = [(0, 0, 0, 0)]
    def ticking():                                   # every reading: 97 ticks busy, 3 idle
        u, s_, i, n = fake[0]; fake[0] = (u + 90, s_ + 5, i + 3, n + 2); return fake[0]
    with patch.object(admission, 'SAMPLE', os.path.join(box, 'routing-sample.json')), patch.object(admission, '_sample', {}), patch.object(admission, '_checked', 0), \
         patch.object(routing, 'ticks', ticking), patch.object(routing, 'METER', routing.Meter()), patch.object(routing, 'SHIFT', routing.Shift()), \
         patch.object(llmshare, 'settings', return_value=dict(families={}, cpu_routing=dict(above=0.9, below=0.75, seconds=0))), \
         patch.object(admission, 'engines', return_value={}), patch.object(llmshare, 'recent_requests', return_value=[]):
        from localmodels import models
        with patch.object(models, 'memory', return_value=(64.0, 128.0)), patch.object(models, 'gpu', return_value={'limit_gb': 100}):
            admission.refresh_sample(); time.sleep(0.02); sample = admission.refresh_sample()
        cpu = sample.get('cpu') or {}
        t('run/admission.json carries this Mac\'s CPU busy fraction and whether routing is shifted', cpu.get('busy') == 0.97 and cpu.get('saturated') is True and cpu.get('at'), sample)
        admission._sample, admission._checked = {}, float('-inf')   # another gateway reads the published sample (3.9's monotonic clock starts with the process)
        t('another gateway reads the shift from the shared sample', routing.saturated() and routing.here().get('busy') == 0.97, routing.here())
        v = routing.view()
        t('the view says why: the busy fraction, since when, and the thresholds',
          v.get('shifted') and '97%' in (v.get('words') or '') and '90%' in v['words'] and '75%' in v['words'], v)
        llmshare._write(admission.SAMPLE, dict(sample, cpu=dict(cpu, at=time.time() - 60))); admission._checked = float('-inf')
        t('a CPU reading a minute old: no shift (the normal order)', not routing.saturated() and not routing.view().get('shifted'))
    a = routing.ticks()
    t('a request\'s CPU: the busy fraction between its start and its end', 0 <= (routing.since(a) or 0) <= 1 and routing.since(None) is None, routing.since(a))


def main():
    box = tempfile.mkdtemp(prefix='localmodels-rulestest-')
    try:
        sandbox(box)
        test_recycle()
        test_recycle_admission()
        test_affinity()
        test_routing(box)
        test_admission(box)
        test_admission_sample(box)
        test_shared_headroom(box)
        test_busy_slots(box)
        test_listing(box)
        test_server_probe(box)
        test_unload(box)
        test_paused_swap(box)
        test_keep(box)
        test_swap_away(box)
        test_embedding(box)
        test_recycle_resumed(box)
        test_key_drift(box)
        test_crash_key_safety(box)
        test_prune(box)
        test_settings(box)
        test_write_problem(box)
        test_cli_args()
        test_install_dry(box)
        test_checkout_guard(box)
        test_first_settings()
        test_runs()
        test_maintenance(box)
        test_switch_off(box)
        test_watchdog()
        test_stalls(box)
        test_peers_only(box)
        test_privacy_check(box)
        test_push_diagnostics(box)
        test_secret_check(box)
        test_about(box)
        test_progress(box)
        test_run_plans(box)
        test_sessions(box)
        test_names(box)
        test_shared(box)
        test_web_state(box)
        test_registry_views(box)
        test_pictures(box)
    finally: shutil.rmtree(box, ignore_errors=True)
    t('no hub path points into the live state folder (tests/_sandbox.py)', not _sandbox.stray(), _sandbox.stray())
    print(f'{sum(ok)} of {len(ok)} ok')
    return 0 if all(ok) else 1


if __name__ == '__main__':
    sys.exit(main())
