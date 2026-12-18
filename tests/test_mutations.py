#!/usr/bin/env python3
"""Model-mutation failure rules: ambiguous unloads, verified loads, parameter drift, and concurrent off/on."""
import contextlib, http.client, io, json, os, re, shutil, socket, sys, tempfile, threading, time, urllib.error
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _sandbox  # noqa: E402
from localmodels import llmshare, maint, models  # noqa: E402

B = 'test/family'
ok = []


def t(name, good, note=''):
    ok.append(bool(good)); print(f"  {'ok  ' if good else 'FAIL'} {name}" + (f': {note}' if note else ''))


def row(ident=B, context=4096, parallel=4):
    return dict(id=ident, key=llmshare.family(ident), state='IDLE', size='1 GB', context=context, parallel=parallel)


def run(box):
    fams = {B: dict(key=B, copies=1, context=4096, parallel=4, recycle=False)}
    sibling, other = B + ':2', 'test/embedding'
    crashes = models.crashes
    with crashes._state() as st:
        st['stalled'] = {B: dict(why='silent'), other: dict(why='silent')}
    with patch.object(llmshare, 'settings', return_value=dict(families=fams)), \
         patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([row(sibling), row()])), patch.object(llmshare, 'read_ok', return_value=True), \
         patch.object(models, 'downloaded', return_value=[dict(type='llm', modelKey=B, sizeBytes=10 * 2**30)]), \
         patch.object(models, 'gpu', return_value=dict(limit_gb=100)), \
         patch.object(models, 'unload') as unload, patch.object(models, 'load') as load, patch.object(models, 'ensure_server', return_value=True):
        code, words = models.use(B)
        t('use refuses a listed stalled target before touching its older sibling', code == 3 and 'stall' in words
          and not unload.called and not load.called and crashes.stalled_copies() == {B, other}, words)
        with crashes._state() as st: del st['stalled'][B]
        with patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([row()])):
            code, words = models.use(B)
        t('an ordinary swap preserves an unrelated stall', code == 0 and crashes.stalled_copies() == {other}, words)
        def newly_stalled():
            with crashes._state() as st: st['stalled'][B] = dict(why='silent')
            return True
        with patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([row()])), patch.object(models, 'ensure_server', side_effect=newly_stalled):
            code, words = models.use(B)
        t('a stall detected during verification survives the swap, which counts as made and says so',
          code == 0 and 'stalled' in words and crashes.stalled_copies() == {B, other}, words)
        with patch.object(llmshare, 'leases', return_value=[dict(models=[sibling], pid=1, project='lease-holder', kind='batch')]):
            code, words = models.use(B)
        t('a lease on the older sibling refuses the swap without unloading anything',
          code == 3 and 'lease-holder' in words and not unload.called, words)
        with crashes._state() as st: del st['stalled'][B]
        with patch.object(llmshare, 'settings', return_value=dict(families={B: dict(fams[B], copies=2)})), \
             patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([row(sibling), row(context=2048)])):
            code, words = models.use(B)
        t('a parameter change refuses a bare-key unload that would take the healthy sibling',
          code == 3 and sibling in words and not unload.called, words)

    pending = dict(models=[other], state='loading again', crashed=time.time())
    with crashes._state() as st:
        st.update(down={other: pending}, seen={other: dict(key=other, loaded=False), B: dict(loaded=True)})
    prior = crashes._read(fresh=True)
    with patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([])) as listing, patch.object(llmshare, 'read_ok', return_value=True):
        models.end_maintenance()
        t('ending nonexistent maintenance touches neither listing nor recovery state',
          not listing.called and crashes._read(fresh=True) == prior)
        maint.announce(after_batches=True)
        models.end_maintenance()
        t('cancelling scheduled maintenance does not reset the crash watcher', crashes._read(fresh=True) == prior)
        maint.announce()
        models.end_maintenance()
        state = crashes._read(fresh=True)
        t('ending active maintenance forgets intentional unloads but keeps pending reloads and their parameters',
          state.get('down') == {other: pending} and state.get('seen', {}).get(other, {}).get('key') == other
          and not state['seen'].get(B, {}).get('loaded'))
        entered, release = threading.Event(), threading.Event()
        def restoring(*args):
            entered.set()
            release.wait(5)
            return ['restored']
        maint.announce()
        results = []
        with patch.object(models, '_load_back', side_effect=restoring) as restore:
            first = threading.Thread(target=lambda: results.append(models.end_maintenance()))
            second = threading.Thread(target=lambda: results.append(models.end_maintenance()))
            first.start()
            assert entered.wait(5)
            second.start()
            active = maint.on()
            release.set()
            first.join(5)
            second.join(5)
        t('concurrent ends keep the window active through restore and reconcile it once',
          active and restore.call_count == 1 and ['no maintenance was set'] in results)
    with patch.object(llmshare, 'settings', return_value=dict(families=fams)), \
         patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([row()])), patch.object(llmshare, 'read_ok', return_value=True):
        want, drop = models.plan(B, 4096, 8)
        t('a parallel-only change plans a reload of the already loaded instance', want == [B] and drop == [B], (want, drop))

    with patch.object(models, '_lms', return_value=(True, 'ok')), \
         patch.object(llmshare, 'settings', return_value=dict(families=fams)), \
         patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([])), patch.object(llmshare, 'read_ok', return_value=True), \
         patch.object(models.crashes, 'loaded_now') as marked:
        good, words = models.load(B, B, 4096, 4)
        t('exit zero without the exact instance in a fresh listing is failure, not recovery', not good and 'not confirmed' in words and not marked.called, words)

    with patch.object(models, '_lms', return_value=(True, 'ok')), \
         patch.object(llmshare, 'settings', return_value=dict(families=fams)), \
         patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([row(parallel=2)])), patch.object(llmshare, 'read_ok', return_value=True):
        good, words = models.load(B, B, 4096, 4)
        t('exit zero with the wrong slot count is failure with the drift named', not good and '2 slots instead of 4' in words, words)

    for failure in (urllib.error.HTTPError('http://localhost', 500, 'lost', {}, io.BytesIO(b'{}')),
                    urllib.error.URLError(TimeoutError('response timed out'))):
        command = Mock()
        with patch.object(llmshare, 'urlopen', side_effect=failure), patch.object(models, '_lms', command):
            good, words = models.unload(B)
            t('an ambiguous REST unload never falls through to a second unload command',
              not good and 'not retrying' in words and not command.called, words)

    with patch.object(llmshare, 'urlopen', side_effect=urllib.error.URLError(ConnectionRefusedError('refused'))), \
         patch.object(models, '_lms', return_value=(True, 'ok')) as command:
        t('a refused connection is known not to have sent the mutation, so the older CLI path remains available',
          models.unload(B)[0] and command.call_args.args[:2] == ('unload', B))

    maint.OFF = os.path.join(box, 'off.json'); maint.SWITCHING = os.path.join(box, 'switching.json')
    maint._off_cache.update(mtime=None, rec=None); maint._cache.update(mtime=None, rec=None)
    maint.switch_off([B])
    entered, release = threading.Event(), threading.Event()
    calls, active, most = [], [0], [0]
    guard = threading.Lock()

    def restore(*args):
        with guard:
            calls.append(args); active[0] += 1; most[0] = max(most[0], active[0])
        entered.set(); release.wait(5)
        with guard: active[0] -= 1
        return [f'{B} reloaded after switch-off']

    with patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([])), patch.object(models, '_load_back', side_effect=restore):
        first = threading.Thread(target=models.switch_on); first.start()
        assert entered.wait(5)
        second = threading.Thread(target=models.switch_on); second.start()
        time.sleep(0.1); release.set(); first.join(5); second.join(5)
    t('two concurrent switch-on calls produce one restore, never overlapping model loads',
      len(calls) == 1 and most[0] == 1 and maint.switched_off() is None, (len(calls), most[0]))

    off = maint.switch_off([])
    with patch.object(llmshare, 'settings', return_value=dict(families=fams)), patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([])), \
         patch.object(models, 'ensure_server'), patch.object(models, 'load', return_value=(True, 'loaded')) as load:
        models.switch_on()
        t('switch-on preserves an explicitly empty pre-switch listing', not load.called and maint.switched_off() is None)
    with patch.object(models, 'server_up', return_value=True), patch.object(models, '_listed', return_value={B}), \
         patch.object(models, 'unload_exactly', return_value=(True, '', [B])) as unload, patch.object(models.crashes, 'switched_off') as cancel:
        models.off_pass(off)
        t('a delayed off pass cannot unload or cancel recovery after switch-on', not unload.called and not cancel.called)

    with patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([])), patch.object(llmshare, 'read_ok', return_value=False), \
         patch.object(models, 'server_up', return_value=True):
        t('an unreadable listing cannot be saved as an empty pre-switch snapshot',
          models.switch_off()[0] == 503 and maint.switched_off() is None)
    class FinishingBatch:
        def __iter__(self):
            maint.end()
            return iter(())
    maint.announce(after_batches=True)
    t('a maintenance tick cannot restart a window ended while it checked batch activity',
      not maint.tick([], FinishingBatch()) and maint.read() is None)

    maint.switch_off([B])
    with patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([])), patch.object(models, '_load_back', return_value=[f'{B}: reload after switch-off failed: test']):
        words = models.switch_on()
    failure = maint.switching(now=time.time() + maint.SHOWN_FOR + 1000)
    t('a failed restore stays off, says so, and keeps its failure visible for a later retry',
      maint.switched_off() is not None and any('remain switched off' in w for w in words)
      and failure and failure.get('ok') is False and failure.get('phase') == 'done', (words, failure))

    from localmodels import cli
    source = os.path.join(box, 'source')
    for rel, text in (('localmodels/__init__.py', "VERSION = '1.0.0'\n"), ('localmodels/llmshare.py', 'STATE_PROTOCOL = 2\n'),
                      ('localmodels/supervisor.py', 'CHANNEL = 1\n'), ('bin/localmodels', '#!/bin/sh\n'), ('LICENSE', 'test\n')):
        os.makedirs(os.path.dirname(os.path.join(source, rel)), exist_ok=True)
        open(os.path.join(source, rel), 'w').write(text)
    release = cli.build_release(source, shared=box)
    t('an unchanged immutable release is safely reused', cli.build_release(source, shared=box) == release)
    with open(os.path.join(release, 'localmodels', '__init__.py'), 'a') as f: f.write('# changed after the build\n')
    try: cli.build_release(source, shared=box); refused = False
    except RuntimeError as e: refused = 'differs' in str(e)
    t('an existing release whose content changed is rejected before any worker can run it', refused)

    real_open = open
    class Fault:
        def __init__(self, path): self.file = real_open(path, 'a+')
        def write(self, _): raise OSError('injected write failure')
        def __getattr__(self, name): return getattr(self.file, name)
    def faulty_open(path, mode='r', **kwargs):
        return Fault(path) if str(path).endswith('slot-0.lock') else real_open(path, mode, **kwargs)
    with patch('builtins.open', side_effect=faulty_open), patch.object(llmshare, 'parallel_of', return_value=1):
        t('a slot whose context cannot be published is never returned to admission', llmshare._take_slot(B, need=100) is None)

    from localmodels import deploy
    caller = Mock(PY=sys.executable, LABEL='test.label', PLIST=os.path.join(box, 'agent.plist'))
    caller.supervisor_call.return_value = dict(ok=True)
    old = dict(pid=100, digest='old-supervisor', current='previous-release')
    restored = dict(pid=102, digest='old-supervisor', workers=[dict(role='serving', release=old['current'])])
    with patch.object(deploy, 'checks', return_value=None), patch.object(deploy, 'supervisor_state', return_value=old), \
         patch.object(deploy, 'link_hub'), patch.object(deploy, '_detach_marker'), \
         patch.object(deploy, '_new_supervisor', side_effect=[None, restored, None, restored]) as new_supervisor, \
         patch.object(deploy, 'serving', side_effect=[dict(role='serving'), None]) as serving:
        code, words = deploy.upgrade(caller, release, lambda _: None)
        swap = [c[0] if c[0] == '_bootout' else f'{c[0]} {c[1][0]}' for c in caller.method_calls if c[0] in ('_bootout', '_launchctl')]
        t('a failed upgrade explicitly restarts and verifies the previous supervisor and serving release', code == 1 and 'restored' in words
          and new_supervisor.call_args_list[-1].args[:2] == (100, 'old-supervisor') and swap == ['_bootout', '_launchctl bootstrap']
          and serving.call_args.args == (old['current'], deploy.UPGRADE_WAIT, old['digest']), (code, words, swap))
        code, words = deploy.upgrade(caller, release, None)
    t('the old supervisor adopting a different release is not reported as a verified restore',
      code == 1 and 'could not be verified' in words, words)


def switching(box):
    """The dashboard's model switch: the catalog it offers, what it refuses before anything is unloaded, and its outcome."""
    maint.OFF, maint.SWITCHING, maint.USING = (os.path.join(box, f) for f in ('off-use.json', 'switching-use.json', 'using.json'))
    maint._off_cache.update(mtime=None, rec=None); maint._cache.update(mtime=None, rec=None)
    G, other, big, small = 2**30, 'test/other', 'test/big', 'test/small'
    disk = [dict(type='llm', modelKey=B, displayName='Family', sizeBytes=10 * G, paramsString='10B', quantization=dict(name='8bit'), maxContextLength=8192),
            dict(type='llm', modelKey=other, displayName='Other', sizeBytes=20 * G, maxContextLength=131072),
            dict(type='llm', modelKey=small, displayName='Small', sizeBytes=2 * G, maxContextLength=4096),
            dict(type='llm', modelKey=big, displayName='Big', sizeBytes=200 * G, maxContextLength=131072),
            dict(type='embedding', modelKey='test/embedding', sizeBytes=G), dict(type='llm', modelKey='--flag', sizeBytes=G), 'noise']
    conf = dict(families={B: dict(key=B, copies=2, context=4096, parallel=4, recycle=False)})
    here = [row(), row(B + ':2')]
    with models.crashes._state() as st: st['stalled'], st['down'] = {}, {}
    with patch.object(llmshare, 'settings', return_value=conf), patch.object(llmshare, 'loaded', side_effect=_sandbox.listing(lambda **k: list(here))), \
         patch.object(llmshare, 'read_ok', return_value=True), patch.object(models, 'downloaded', return_value=disk) as listing, \
         patch.object(models, 'gpu', return_value=dict(limit_gb=100)), patch.object(models, 'free_gb', return_value=60), \
         patch.object(models, '_listed', side_effect=lambda: {r['id'] for r in here}), patch.object(models, 'ensure_server', return_value=True), \
         patch.object(llmshare, 'leases', return_value=[]), patch.object(llmshare, 'busy_slots', return_value={}):
        rows = {m['id']: m for m in models.catalog()['models']}
        t('the catalog offers every downloaded chat model, and no embedding model or unsafe key', set(rows) == {B, other, big, small}, sorted(rows))
        t('a family in the settings keeps its replicas, context and slots; it is current when all of it is loaded',
          (rows[B]['copies'], rows[B]['context'], rows[B]['parallel'], rows[B]['configured'], rows[B]['current']) == (2, 4096, 4, True, True), rows[B])
        t('another model gets 32,768 tokens and 4 slots, never more context than it has',
          (rows[other]['context'], rows[other]['parallel'], rows[small]['context']) == (32768, 4, 4096) and not rows[other]['configured'], (rows[other], rows[small]))
        t('each names what it would unload', rows[other]['unloads'] == [B + ':2', B] or rows[other]['unloads'] == [B, B + ':2'], rows[other]['unloads'])
        t('a model over the GPU limit says so before anything is unloaded', rows[big]['refused'] and 'GPU' in rows[big]['refused'] and not rows[other]['refused'], rows[big]['refused'])
        checks = {k: models.switch_check(*a)[0] for k, a in dict(fits=(other,), big=(big,), unknown=('test/none',), embedding=('test/embedding',),
                  context=(small, 8192), text=(other, '4096'), flag=(other, True), slots=(other, None, 0), family=(B, 2048), chosen=(other, 8192, 2)).items()}
        t('the switch is checked first: unknown 404, what does not fit 409, options out of range or fixed by the settings 400',
          checks == dict(fits=200, big=409, unknown=404, embedding=404, context=400, text=400, flag=400, slots=400, family=400, chosen=200), checks)
        with patch.object(llmshare, 'leases', return_value=[dict(project='busy-project', pid=1, kind='batch', since=1, models=[B])]):
            code, body = models.switch_check(other)
        t('a run using the loaded model refuses the switch and is named', code == 409 and 'busy-project' in body['error'], body)
        maint.announce()
        t('refused during maintenance', models.switch_check(other)[0] == 409)
        maint.end()
        listing.return_value = None
        t('an unreadable list of models is an error, not an empty catalog', models.catalog().get('error') and models.switch_check(other)[0] == 503)
        listing.return_value = disk

        def loading(key, ident, context, parallel):
            here.append(row(ident, context, parallel)); return True, 'ok'
        def unloading(ident):
            here[:] = [r for r in here if r['id'] != ident]; return True, 'ok'
        with patch.object(models, 'load', side_effect=loading) as load, patch.object(models, 'unload', side_effect=unloading), \
             patch.object(models.recycle, 'oldest_first', return_value=None):
            t('one switch at a time', maint.use_started(other) and not maint.use_started(small) and maint.using()['phase'] == 'loading', maint.using())
            models.switch_to(other, other, 8192, 2)
            v = maint.using()
            t('a switch loads the model with the options chosen and records its outcome',
              [r['id'] for r in here] == [other] and load.call_args.args == (other, other, 8192, 2) and v['ok'] and v['phase'] == 'done', (here, v))
            t('a finished switch leaves the screens after a while', maint.using(now=time.time() + maint.SHOWN_FOR + 5) is None)
            maint.switch_off([B]); maint.off_done(maint.switched_off()['at'])
            maint.use_started(B); models.switch_to(B, B)
            t('switched off: the switch loads the model, then turns the local models on', {r['id'] for r in here} == {B, B + ':2'}
              and maint.switched_off() is None and maint.using()['ok'], (here, maint.using()))
            maint.use_started(other, False); models.switch_to(other, other, serve=False)
            off = maint.switched_off() or {}
            t('manual use: the model is loaded, the local models are off, and the family it replaced is kept to restore',
              [r['id'] for r in here] == [other] and off.get('manual') == other and off.get('before') == [B] and off.get('unloaded')
              and 'manual use' in maint.words(maint.read()), (here, off))
            t('...and the instance manager leaves it alone', models.off_pass(off) and [r['id'] for r in here] == [other], here)
            maint.use_started(small, False); models.switch_to(small, small, serve=False)
            off = maint.switched_off() or {}
            t('from one manual model to another: still off, the same family to restore', off.get('manual') == small and off.get('before') == [B], off)
            with patch.dict(conf, peers={'other-mac': {}}):
                maint.use_started(small, False); models.switch_to(small, small, serve=False)
            t("manual use sends projects' requests to the peers, even from off without peers", maint.peers_only() and maint.refusing() is None, maint.switched_off())
            with patch.object(llmshare, 'swap_blockers', return_value=['in use by hand']):
                words = models.switch_on()
            t('turned on while the manual model is in use: refused, nothing unloaded', maint.switched_off() and [r['id'] for r in here] == [small], words)
            models.switch_on()
            t('turned on: the manual model is unloaded before the family is loaded', [r['id'] for r in here] == [B] and maint.switched_off() is None, here)
            with patch.dict(conf, peers={'other-mac': {}}), patch.object(models, 'server_up', return_value=True), patch.object(models.time, 'sleep'), \
                 patch.object(models, 'unload_exactly', side_effect=lambda i, **k: (*unloading(i), [i])), \
                 patch.object(llmshare, 'leases', return_value=[dict(project='busy-project', pid=1, kind='batch', since=1, models=[B])]), \
                 patch.object(maint, 'local_work', side_effect=[[1], [1], []]) as work:
                t('a run here does not refuse manual use when there are peers', models.switch_check(other, serve=False)[0] == 200 and models.switch_check(other)[0] == 409)
                maint.use_started(other, False); models.switch_to(other, other, serve=False)
                t('...its requests finish before anything is unloaded, then new ones go to the peers', work.call_count == 3 and [r['id'] for r in here] == [other]
                  and maint.peers_only() and maint.switched_off().get('manual') == other and maint.using()['ok'], (work.call_count, here, maint.using()))
            with patch.dict(conf, peers={'other-mac': {}}), patch.object(models, '_drain_to_peers', return_value='stop here') as drain:
                maint.switch_on(); maint.use_started(other, False); models.switch_to(other, other, 32768, 4, serve=False)
                same = drain.called
                maint.switch_on(); maint.use_started(other, False); models.switch_to(other, other, 8192, 4, serve=False)
                t('manual use of the model already loaded waits for nothing; with another context it drains first', not same and drain.called, (same, drain.called))
            with patch.object(models, '_load_back', return_value=[]), patch.object(models, 'unload_exactly') as never:
                for name, ident, before in (('the family to restore is the manual model itself', B, [B]), ('only an embedding model is to be restored', other, ['test/embedding'])):
                    here[:] = [row(ident)]
                    with patch.dict(conf['families'], {'test/embedding': dict(key='test/embedding', kind='embedding')}):
                        maint.manual(ident, before); models.switch_on()
                    t(f'turned on when {name}: it stays loaded', not never.called and maint.switched_off() is None, never.call_args)
            here[:] = [row()]
            models.switch_on()
            with patch.dict(conf, peers={'other-mac': {}}), patch.object(models, 'server_up', return_value=True), \
                 patch.object(models, 'unload_exactly', side_effect=lambda i, **k: (*unloading(i), [i])), \
                 patch.object(models, 'load', side_effect=lambda k, i, c, p: loading(k, i, c, p) if k == B else (False, 'engine refused')):
                maint.use_started(other, False); models.switch_to(other, other, serve=False)
                t('manual use that fails to load turns the local models back on', maint.switched_off() is None and [r['id'] for r in here] == [B]
                  and maint.using()['ok'] is False, (here, maint.using()))
        def offered(key):
            m = next(m for m in models.catalog()['models'] if m['key'] == key); return m['context'], m['parallel']
        hand = lambda context, parallel, key=other: dict(row(key, context, parallel), key=key)
        with patch.object(models, 'load', side_effect=lambda k, i, c, p: (here.append(hand(c, p, k)), (True, 'ok'))[1]), \
             patch.object(models, 'unload', side_effect=unloading), patch.object(models.recycle, 'oldest_first', return_value=None), \
             patch.object(models, 'unload_exactly', side_effect=lambda i, **k: (*unloading(i), [i])):
            models.switch_to(other, other, 16384, 2); models.switch_to(B, B)
            t('a model is offered again with the context and slots it was last switched to with', offered(other) == (16384, 2), offered(other))
            here[:] = [hand(65536, 1)]
            models.switch_to(B, B)
            t('...or was loaded with by hand, once a switch replaces it', offered(other) == (65536, 1), offered(other))
            here[:] = [hand(8192, 8)]
            maint.manual(other, [B]); models.switch_on()
            t('...or once turning the local models on replaces it', offered(other) == (8192, 8), offered(other))
            here[:] = [hand(24576, 3)]
            models.switch_off(force=True); here.clear(); maint.switch_on()
            t('...or once they are switched off', offered(other) == (24576, 3), offered(other))
            t("a family keeps its settings, whatever it was loaded with", offered(B) == (4096, 4), offered(B))
            for bad in ('{', '[]', json.dumps({other: 'x', small: dict(context=999999, parallel=2)}), json.dumps({other: dict(context=True, parallel=0)})):
                with open(models.LAST_USED, 'w') as f: f.write(bad)
                if offered(other) != (32768, 4) or offered(small)[0] > 4096: break
            else: bad = None
            t('an unreadable or impossible record falls back to the defaults, never past what the model has', bad is None, bad)
        maint.manual('qwen-style/id', [], peers=True)
        words = maint.words(maint.read()); maint.switch_on()
        t("the words for manual use never start with the model's id, so no screen capitalizes it", not words.startswith('qwen') and 'qwen-style/id' in words, words)
        here[:] = [row()]
        with patch.object(models, 'load', side_effect=lambda k, i, c, p: loading(k, i, c, p) if k == B else (False, 'engine refused')), \
             patch.object(models, 'unload', side_effect=unloading), patch.object(models.recycle, 'oldest_first', return_value=None):
            maint.use_started(other); models.switch_to(other, other)
            v = maint.using()
            t('a failed load puts back the family that was loaded, and says both', B in {r['id'] for r in here} and v['ok'] is False
              and 'engine refused' in v['words'] and 'reloaded' in v['words'], (here, v))
            maint.switch_off([B]); maint.off_done(maint.switched_off()['at'])
            here.clear(); maint.use_started(other); models.switch_to(other, other)
            t('switched off: a failed switch leaves the local models off, with nothing loaded', maint.switched_off() and not here and maint.using()['ok'] is False, here)
            maint.switch_on()


def lister(rows, ok=None):
    """llmshare.loaded as a read of LM Studio's listing answers: rows(**keywords) the rows it gives, ok(**keywords) whether
    it read whole; with sure=True both, as the real one gives them."""
    def loaded(*a, sure=False, **k):
        got = rows(**k)
        return (got, True if ok is None else bool(ok(**k))) if sure else got
    return loaded


@contextlib.contextmanager
def demand_box(box):
    """The instance manager's world for the switch-request checks (demand.py): LM Studio's listing (here), its downloads,
    the leases of runs, and loads and unloads that change the listing."""
    from localmodels import demand
    demand.FILE = os.path.join(box, 'switch-requests.json')
    maint.OFF, maint.SWITCHING, maint.USING = (os.path.join(box, f) for f in ('off-demand.json', 'switching-demand.json', 'using-demand.json'))
    maint._off_cache.update(mtime=None, rec=None); maint._cache.update(mtime=None, rec=None)
    G = 2**30
    h = SimpleNamespace(demand=demand, G=G, other='test/other', big='test/big', small='test/small', me=os.getpid(), leases=[])
    h.disk = [dict(type='llm', modelKey=B, displayName='Family', sizeBytes=10 * G, maxContextLength=8192),
              dict(type='llm', modelKey=h.other, displayName='Other', sizeBytes=20 * G, maxContextLength=131072),
              dict(type='llm', modelKey=h.small, displayName='Small', sizeBytes=2 * G, maxContextLength=4096),
              dict(type='llm', modelKey=h.big, displayName='Big', sizeBytes=200 * G, maxContextLength=131072)]
    h.conf = dict(families={B: dict(key=B, copies=2, context=4096, parallel=4, recycle=False)})
    h.as_loaded = lambda ident, context=4096, parallel=4, key=None, state='IDLE': dict(row(ident, context, parallel), key=key or llmshare.family(ident), state=state)
    h.here = [h.as_loaded(B), h.as_loaded(B + ':2')]
    def loading(key, ident, context, parallel):
        h.here.append(h.as_loaded(ident, context, parallel, key)); return True, 'ok'
    def unloading(ident):
        h.here[:] = [r for r in h.here if r['id'] != ident]; return True, 'ok'
    h.loading = loading
    h.ids = lambda: sorted(r['id'] for r in h.here)
    h.later = lambda s: time.time() + s
    h.busy = lambda *held, project='busy-project': h.leases.append(dict(project=project, pid=1, kind='batch', since=1, models=list(held)))
    h.requests = lambda: {r['project']: r for r in demand.view()['requests']}
    with models.crashes._state() as st: st['stalled'], st['down'] = {}, {}
    with contextlib.ExitStack() as stack:
        p = lambda *a, **k: stack.enter_context(patch.object(*a, **k))
        p(llmshare, 'settings', return_value=h.conf); p(llmshare, 'loaded', side_effect=lister(lambda **k: list(h.here)))
        p(llmshare, 'read_ok', return_value=True); h.listing = p(models, 'downloaded', return_value=h.disk)
        p(models, 'gpu', return_value=dict(limit_gb=100)); p(models, 'free_gb', return_value=60)
        p(models, '_listed', side_effect=lambda: {r['id'] for r in h.here}); p(models, 'ensure_server', return_value=True)
        p(llmshare, 'leases', side_effect=lambda: list(h.leases)); p(llmshare, 'busy_slots', return_value={})
        h.load = p(models, 'load', side_effect=loading); h.unload = p(models, 'unload', side_effect=unloading)
        h.oldest = p(models.recycle, 'oldest_first', return_value=None); h.nudge = p(models.crashes, 'nudge')
        yield h


def switch_requests(box):
    """Switch requests (demand.py): a program asks for a model for its queued work; the instance manager switches once
    nothing uses what the switch would unload, keeps a ready request's model loaded, and loads back what was there."""
    with demand_box(box) as h:
        demand, conf, disk, here, leases, load, listing, nudge = h.demand, h.conf, h.disk, h.here, h.leases, h.load, h.listing, h.nudge
        G, other, big, small, me, as_loaded, loading = h.G, h.other, h.big, h.small, h.me, h.as_loaded, h.loading
        ids, later, busy, requests = h.ids, h.later, h.busy, h.requests
        code, body = demand.put('proj-a', 'test/none', 3)
        t('a request for a model that is not downloaded: 404, nothing recorded', code == 404 and not demand.view()['requests'], body)
        code, body = demand.put('proj-a', big, 3)
        t('one over the GPU limit: 409, nothing recorded', code == 409 and 'GPU' in body['error'] and not demand.view()['requests'], body)
        bad = dict(negative=dict(queued=-1), fraction=dict(queued=1.5), flag=dict(queued=True), text=dict(queued='3'), missing=dict(queued=None),
                   context=dict(context=0), slots=dict(parallel=True), family=dict(model=B, parallel=2), project=dict(project=''),
                   rid=dict(rid='not an id'), model=dict(model=''), why=dict(why=3))
        codes = {}
        for name, k in bad.items():
            a = dict(dict(project='proj-a', model=other, queued=2), **k)
            codes[name] = demand.put(a.pop('project'), a.pop('model'), a.pop('queued'), **a)[0]
        t('checked before it is recorded: a whole count of queued items, options in range and not fixed by the settings, an id, a project',
          set(codes.values()) == {400} and not demand.view()['requests'], codes)

        busy(B)
        code, body = demand.put('proj-a', other, 5, why='card checks', context=8192, parallel=2, rid='run-1', pid=me)
        t('a request for a model not loaded is taken, waits, and wakes the instance manager', code == 200 and body['state'] == 'waiting' and nudge.called, body)
        demand.step()
        r = requests()['proj-a']
        t('...and waits while a run uses what the switch would unload: nothing is unloaded, the run is named',
          ids() == [B, B + ':2'] and r['state'] == 'waiting' and 'busy-project' in r['words'] and not load.called, r)
        leases.clear()
        did = demand.step()
        v, w = maint.using(), demand.view()
        t('once that run is done, the switch starts, with the options asked for, recorded as the dashboard switch is',
          ids() == [other] and load.call_args.args == (other, other, 8192, 2) and v['ok'] and v['model'] == other and did, (here, v, did))
        t('...the request is ready, and the models it replaced are kept to load again later',
          w['requests'][0]['state'] == 'ready' and w['switched']['model'] == other and w['switched']['before'] == [B], w)
        listing.reset_mock(); nudge.reset_mock()
        code, body = demand.put('proj-a', other, 2, why='card checks', context=8192, parallel=2, rid='run-1', pid=me)
        t('a renewal keeps its place and state, with the work left; nothing is checked again',
          code == 200 and body['state'] == 'ready' and requests()['proj-a']['queued'] == 2 and not listing.called and not nudge.called, body)
        demand.step()
        t('a live request keeps its model loaded', ids() == [other], here)
        code, body = demand.put('proj-a', other, 0, rid='run-1', pid=me)
        t('queued 0 withdraws it', code == 200 and body['state'] == 'withdrawn' and not demand.view()['requests'], body)
        demand.step()
        t('...and the model stays a while', ids() == [other], here)
        busy(other)
        demand.step(now=later(demand.REVERT_AFTER + 1))
        t('loading back what was there waits while a run uses the model, and says so',
          ids() == [other] and 'busy-project' in (demand.view()['switched'] or {}).get('words', ''), demand.view())
        leases.clear()
        demand.step(now=later(demand.REVERT_AFTER + 1))
        t('then it loads again, every replica, and the record ends', ids() == [B, B + ':2'] and demand.view()['switched'] is None, (here, demand.view()))

        code, body = demand.put('proj-a', B, 4, rid='a', pid=me)
        t('a request for a model already loaded is ready at once; nothing loads', code == 200 and body['state'] == 'ready' and ids() == [B, B + ':2'], body)
        demand.put('proj-b', other, 9, rid='b', pid=me)
        demand.step()
        r = requests()
        t("a ready request keeps its model loaded against another project's request, whatever its count",
          ids() == [B, B + ':2'] and r['proj-b']['state'] == 'waiting' and 'proj-a' in r['proj-b']['words'], r)
        demand.put('proj-a', B, 0, rid='a', pid=me)
        demand.put('proj-c', small, 2, rid='c', pid=me)
        demand.step()
        r = requests()
        t('of the requests waiting, the one with the most queued work goes first; the other names it',
          ids() == [other] and r['proj-b']['state'] == 'ready' and r['proj-c']['state'] == 'waiting' and 'proj-b' in r['proj-c']['words'], (here, r))
        demand.put('proj-b', other, 0, rid='b', pid=me)
        demand.step()
        t('the next is served at once, and what loads back later is still what was there first',
          ids() == [small] and demand.view()['switched']['before'] == [B], (here, demand.view()))
        demand.put('proj-d', small, 1, rid='d', pid=2**22 + 12345)
        t('a request whose process is gone is dropped', list(requests()) == ['proj-c'], requests())
        demand.step(now=later(demand.TTL + demand.REVERT_AFTER + 2))
        t('one not renewed within its TTL is dropped too, and then what was there first loads again',
          not demand.view(now=later(demand.TTL + 1))['requests'] and ids() == [B, B + ':2'] and demand.view()['switched'] is None, (here, demand.view()))
        t('with no request and nothing to load back, the status screens show nothing', not demand.lines(), demand.lines())

        demand.put('proj-a', other, 3, rid='a', pid=me)
        demand.step()
        t('the status lines name each request and its model', any('proj-a' in w and other in w for w in demand.lines()), demand.lines())
        demand.put('proj-a', other, 0, rid='a', pid=me)
        maint.use_started(small); models.switch_to(small, small)
        demand.step(); demand.step(now=later(demand.REVERT_AFTER + 1))
        v = demand.view()
        t('a switch by hand ends the record: nothing loads back over it', ids() == [small] and v['switched'] is None and (v['hand'] or {}).get('model') == small, (here, v))
        demand.put('proj-b', other, 5, rid='b', pid=me)
        demand.step()
        r = requests()['proj-b']
        t('...and while a model a person switched to (not a family) stays loaded, requests wait for the next switch',
          ids() == [small] and r['state'] == 'waiting' and 'by hand' in r['words'], r)
        maint.use_started(B); models.switch_to(B, B)
        demand.step()
        t('a switch by hand to a family ends that wait', ids() == [other] and demand.view()['hand'] is None, (here, demand.view()))
        demand.put('proj-b', other, 0, rid='b', pid=me)
        demand.step(now=later(demand.REVERT_AFTER + 1))
        here[:] = [as_loaded(small, 4096, 1)]
        demand.put('proj-a', other, 1, rid='a', pid=me); demand.step()
        demand.put('proj-a', other, 0, rid='a', pid=me); demand.step(now=later(demand.REVERT_AFTER + 1))
        t('a model loaded by hand before a request is what loads back, with its own context and slots',
          ids() == [small] and here[0]['parallel'] == 1 and demand.view()['switched'] is None, here)

        maint.switch_off([B]); maint.off_done(maint.switched_off()['at'])
        demand.put('proj-a', other, 2, rid='a', pid=me); demand.step()
        r = requests()['proj-a']
        t('switched off: requests wait, and say so', ids() == [small] and r['state'] == 'waiting' and 'switched off' in r['words'], r)
        maint.switch_on()
        maint.announce(); demand.step()
        t('...and in maintenance', ids() == [small] and 'maintenance' in requests()['proj-a']['words'], requests())
        maint.end()

        load.side_effect = lambda k, i, c, p: loading(k, i, c, p) if k != other else (False, 'engine refused')
        demand.step()
        r, v = requests()['proj-a'], maint.using()
        t('a failed load: what was there loads again, and the request waits and says why',
          ids() == [small] and v['ok'] is False and r['state'] == 'waiting' and 'engine refused' in r['words'], (here, v, r))
        load.reset_mock(); demand.step()
        t('...that model is not tried again at once', not load.called and 'next try' in requests()['proj-a']['words'], requests())
        load.side_effect = loading
        demand.put('proj-a', other, 2, rid='a', pid=me, now=later(demand.FAILED_WAIT + 1))
        demand.step(now=later(demand.FAILED_WAIT + 1))
        t('...but after a while it is', ids() == [other], here)
        demand.put('proj-a', other, 0, rid='a', pid=me)
        demand.put('proj-c', small, 1, rid='c', pid=me)
        real_use, started = models.use, []
        def run_starts(*a, **k):                         # a run starts on the model between the pass's look and the swap
            if not started: started.append(1); busy(other, project='proj-z')
            return real_use(*a, **k)
        with patch.object(models, 'use', side_effect=run_starts) as use:
            demand.step()
            r, v = requests()['proj-c'], maint.last_use()
            demand.step()
            calls = use.call_count
            leases.clear(); demand.step()
        t('a refused switch (a run started meanwhile) changes nothing, says why, leaves no failure, and is tried again once the run ends',
          calls == 1 and r['state'] == 'waiting' and 'proj-z' in r['words'] and v.get('model') != small and use.call_count == 2 and ids() == [small],
          (calls, use.call_count, r, v, here))
        demand.put('proj-c', small, 0, rid='c', pid=me)

        demand.step(now=later(demand.REVERT_AFTER + 1))
        load.side_effect = lambda k, i, c, p: (False, 'engine refused') if k == other else loading(k, i, c, p)
        demand.put('proj-e', other, 9, rid='e', pid=me)
        demand.put('proj-f', B, 1, rid='f', pid=me)
        demand.step(); demand.step()
        r = requests()
        t('a request whose model just failed to load waits behind the others, which are served meanwhile',
          ids() == [B, B + ':2'] and r['proj-f']['state'] == 'ready' and 'next try' in r['proj-e']['words'], (here, r))
        load.side_effect = loading
        demand.put('proj-e', other, 0, rid='e', pid=me); demand.put('proj-f', B, 0, rid='f', pid=me)
        demand.step(now=later(demand.REVERT_AFTER + 1))

        third = 'test/third'
        disk.append(dict(type='llm', modelKey=third, displayName='Third', sizeBytes=5 * G, maxContextLength=8192))
        conf['families'][small] = dict(key=small, copies=1, context=4096, parallel=1, recycle=False)
        here[:] = [as_loaded(B), as_loaded(B + ':2'), as_loaded(small, 4096, 1)]
        demand.put('proj-g', third, 2, context=4096, parallel=1, rid='g', pid=me); demand.step()
        went = ids()
        demand.put('proj-g', third, 0, rid='g', pid=me)
        demand.put('proj-h', B, 1, rid='h', pid=me); demand.step()
        back = ids()
        demand.put('proj-h', B, 0, rid='h', pid=me)
        demand.step(now=later(demand.REVERT_AFTER + 1))
        t('every family loaded before the switches loads back, also when a request asked for one of them',
          went == [third] and back == [B, B + ':2'] and ids() == [B, B + ':2', small] and demand.view()['switched'] is None,
          (went, back, here, demand.view()))
        alias = 'z-alias/model'
        here[:] = [as_loaded(B), as_loaded(B + ':2'), as_loaded(alias, 4096, 1, key=small), as_loaded(alias + ':2', 4096, 1, key=small)]
        demand.put('proj-r1', third, 2, context=4096, parallel=1, rid='r1', pid=me); demand.step()
        went_r1 = ids()
        demand.put('proj-r1', third, 0, rid='r1', pid=me)
        demand.step(now=later(demand.REVERT_AFTER + 1))
        t('switch-request restore reloads unconfigured numbered replicas under their own ids',
          went_r1 == [third] and ids() == [B, B + ':2', alias, alias + ':2'] and demand.view()['switched'] is None,
          (went_r1, here, demand.view()))
        here[:] = [as_loaded(alias + ':2', 4096, 1, key=small)]
        demand.put('proj-r2', third, 2, context=4096, parallel=1, rid='r2', pid=me); demand.step()
        went_r2 = ids()
        demand.put('proj-r2', third, 0, rid='r2', pid=me)
        demand.step(now=later(demand.REVERT_AFTER + 1))
        t('switch-request restore reloads a lone unconfigured numbered replica under its own id',
          went_r2 == [third] and ids() == [alias + ':2'] and demand.view()['switched'] is None,
          (went_r2, here, demand.view()))
        conf['families'][small] = dict(key=small, copies=2, context=4096, parallel=1, recycle=False)
        t('_load_opts uses a configured family settings even when given a numbered replica id',
          demand._load_opts(small + ':2', ['old/key', 2048, 2], conf['families']) == (small, 4096, 1))
        here[:] = [as_loaded(B), as_loaded(B + ':2'), as_loaded(small, 4096, 1), as_loaded(small + ':2', 4096, 1)]
        demand.put('proj-r3', third, 2, context=4096, parallel=1, rid='r3', pid=me); demand.step()
        demand.put('proj-r3', third, 0, rid='r3', pid=me)
        demand.step(now=later(demand.REVERT_AFTER + 1))
        t('switch-request restore reloads every replica of a secondary configured family',
          ids() == [B, B + ':2', small, small + ':2'] and demand.view()['switched'] is None,
          (here, demand.view()))
        here[:] = []
        tried_c2 = []
        def ok_first_fail_second(key, ident, context, parallel):
            tried_c2.append(ident)
            if ident == B:
                here.append(as_loaded(B))
                return True, 'ok'
            return False, 'engine refused'
        load.side_effect = ok_first_fail_second
        _, bad_c2, done_c2 = demand._load_each([B], {B: [B, 4096, 4]}, conf['families'], 'test', lambda: None)
        load.side_effect = h.loading
        t('_load_each tries secondary replicas and does not mark a configured family failed when only a secondary replica failed',
          tried_c2 == [B, B + ':2'] and B in done_c2 and B not in bad_c2, (tried_c2, done_c2, bad_c2))
        t('_left handles numbered unconfigured replicas and keeps a configured family protected while a numbered replica serves',
          demand._left([alias, alias + ':2'], {alias: [small, 4096, 1], alias + ':2': [small, 4096, 1]}, {},
                       [as_loaded(alias + ':2', 4096, 1, key=small)]) == ([alias], [])
          and demand._left([alias + ':2'], {alias + ':2': [small, 4096, 1]}, {},
                           [as_loaded(alias + ':2', 4096, 1, key=small), as_loaded(alias, 4096, 1, key=other)]) == ([], [alias])
          and demand._as_asked(B, B, 4096, 4, [as_loaded(B + ':2')], conf['families']))
        z_fams1 = {alias: dict(key=small, copies=1, context=4096, parallel=1, recycle=False)}
        z_fams2 = {alias: dict(key=small, copies=2, context=4096, parallel=1, recycle=False)}
        t('_left recognizes a saved numbered replica once its family is configured',
          demand._left([alias + ':2'], {alias + ':2': [small, 4096, 1]}, z_fams1, [as_loaded(alias, 4096, 1, key=small)]) == ([], [])
          and demand._left([alias, alias + ':2'], {alias: [small, 4096, 1], alias + ':2': [small, 4096, 1]}, z_fams1, [as_loaded(alias, 4096, 1, key=small)]) == ([], []))
        here[:] = []; tried_z = []
        load.side_effect = lambda k, i, c, p: (tried_z.append(i), (True, 'ok'))[1]
        _, bad_z1, _ = demand._load_each([alias + ':2'], {alias + ':2': [small, 4096, 1]}, z_fams1, 'test', lambda: None)
        tried_z2 = []
        load.side_effect = lambda k, i, c, p: (tried_z2.append(i), (True, 'ok'))[1]
        _, bad_z2, _ = demand._load_each([alias, alias + ':2'], {alias: [small, 4096, 1], alias + ':2': [small, 4096, 1]}, z_fams2, 'test', lambda: None)
        here[:] = [as_loaded(B + ':2', 2048, 4)]
        load.side_effect = h.loading
        _, bad_dr, done_dr = demand._load_each([B], {B: [B, 4096, 4]}, conf['families'], 'test', lambda: None)
        t('_load_each uses current family copy ids, avoids duplicate loads in one pass, and does not mark a family failed for a drifted secondary replica',
          tried_z == [alias] and not bad_z1 and tried_z2 == [alias, alias + ':2'] and not bad_z2 and B in done_dr and B not in bad_dr,
          (tried_z, bad_z1, tried_z2, bad_z2, done_dr, bad_dr))
        here[:] = [as_loaded(B), as_loaded(B + ':2')]
        demand.put('proj-big', third, 3, context=4096, parallel=1, rid='big', pid=me)
        saved_third_sz = disk[-1]['sizeBytes']
        disk[-1]['sizeBytes'] = 80 * G
        h.unload.reset_mock(); load.reset_mock()
        with patch.object(models, 'gpu', return_value=dict(limit_gb=60.0)):
            demand.step()
        disk[-1]['sizeBytes'] = saved_third_sz
        t('a queued switch request whose target exceeds the GPU limit fails without unloading running replicas',
          ids() == [B, B + ':2'] and not h.unload.called and third in demand._read()['failed'],
          (here, h.unload.call_args_list, demand._read()['failed']))
        demand.put('proj-big', third, 0, rid='big', pid=me)
        here[:] = []
        saved_disk_le = list(disk)
        disk[:] = [dict(type='llm', modelKey=small, displayName='No Size'), dict(type='llm', modelKey=other, displayName='Other', sizeBytes=10 * G)]
        called_le = []
        def load_real_weight(key, ident, context, parallel):
            called_le.append(ident)
            here.append(dict(as_loaded(ident, context, parallel, key=key), size='10 GB'))
            return True, 'ok'
        load.side_effect = load_real_weight
        with patch.object(models, 'gpu', return_value=dict(limit_gb=16.0)):
            _, bad_le, _ = demand._load_each([small, other], {small: [small, 4096, 1], other: [other, 4096, 1]}, {}, 'test', lambda: None)
        load.side_effect = h.loading; disk[:] = saved_disk_le
        t('_load_each enforces _gpu_fit using actual loaded weight when catalog sizeBytes is absent',
          called_le == [small] and other in bad_le, (called_le, bad_le))
        here[:] = []
        called_bl = []
        load.side_effect = lambda k, i, c, p: (called_bl.append(i), (False, 'verification failed'))[1]
        reads_bl = [([], True), ([], False)]
        with patch.object(llmshare, 'loaded', side_effect=lambda *a, **k: reads_bl.pop(0) if k.get('sure') and reads_bl else ([], False) if k.get('sure') else []), \
             patch.object(models, 'gpu', return_value=dict(limit_gb=40.0)):
            _, bad_bl, _ = demand._load_each([small, other], {small: [small, 4096, 1], other: [other, 4096, 1]}, {}, 'test', lambda: None)
        load.side_effect = h.loading
        t('_load_each stops if the post-failure listing is unreadable instead of continuing with stale accounting',
          called_bl == [small] and other not in bad_bl, (called_bl, bad_bl))
        here[:] = []
        srv_up = [False]
        def start_then_ok(*a, **k): srv_up[0] = True; return True
        with patch.object(models, 'ensure_server', side_effect=start_then_ok), \
             patch.object(llmshare, 'loaded', side_effect=lambda *a, **k: (list(here), srv_up[0]) if k.get('sure') else list(here)):
            _, bad_srv, done_srv = demand._load_each([small], {small: [small, 4096, 1]}, {}, 'test', lambda: None)
        t('_load_each starts LM Studio server before failing on an unreadable initial listing',
          srv_up[0] and done_srv == [small] and not bad_srv, (srv_up, done_srv, bad_srv))
        here[:] = []
        with patch.object(models, 'downloaded', return_value=None):
            _, bad_dl, done_dl = demand._load_each([small], {small: [small, 4096, 1]}, {}, 'test', lambda: None)
        t('_load_each defers without marking a model failed when lms ls fails transiently',
          not bad_dl and not done_dl, (bad_dl, done_dl))
        here[:] = []
        stopped_flag = [False]
        def dl_sets_stop(): stopped_flag[0] = True; return list(disk)
        load.reset_mock()
        with patch.object(models, 'downloaded', side_effect=dl_sets_stop):
            _, bad_st, done_st = demand._load_each([small], {small: [small, 4096, 1]}, {}, 'test', lambda: 'maintenance began' if stopped_flag[0] else None)
        t('_load_each rechecks stop() after listing downloaded models before calling models.load',
          stopped_flag[0] and not load.called and not bad_st and not done_st, (stopped_flag, load.call_args_list, bad_st, done_st))
        here[:] = []
        saved_disk_0 = list(disk)
        disk[:] = [dict(type='llm', modelKey=small, sizeBytes=10 * G), dict(type='llm', modelKey=other, sizeBytes=10 * G)]
        called_0 = []
        def load_zero_row(key, ident, context, parallel):
            called_0.append(ident)
            here.append(dict(as_loaded(ident, context, parallel, key=key), size='0 GB'))
            return True, 'ok'
        load.side_effect = load_zero_row
        with patch.object(models, 'gpu', return_value=dict(limit_gb=16.0)):
            _, bad_0, _ = demand._load_each([small, other], {small: [small, 4096, 1], other: [other, 4096, 1]}, {}, 'test', lambda: None)
        load.side_effect = h.loading; disk[:] = saved_disk_0
        t('_load_each retains known catalog weight when the refreshed listing reports 0 GB',
          called_0 == [small] and other in bad_0, (called_0, bad_0))
        del conf['families'][small]; disk.pop()

    for bad in ('[', '[]', json.dumps({'requests': {'x': 'y'}, 'switched': 3, 'hand': [], 'failed': 'z'})):
        with open(demand.FILE, 'w') as f: f.write(bad)
        v = demand.view()
        if v['requests'] or v['switched'] or v['hand'] or demand.step(): break
    else: bad = None
    t('an unreadable record reads as empty, and a pass over it does nothing', bad is None, bad)


def switch_request_review(box):
    """Switch requests against races with other changes, odd records, other projects' names, and what loads back."""
    from localmodels import names
    real_oldest, real_started, real_done, real_options = models.recycle.oldest_first, maint.use_started, maint.use_done, models.switch_options
    with demand_box(box) as h:
        demand, here, other, small, me, ids, later = h.demand, h.here, h.other, h.small, h.me, h.ids, h.later
        state = lambda p: (h.requests().get(p) or {}).get('state')
        words = lambda p: (h.requests().get(p) or {}).get('words', '')
        shape = lambda: [(r['id'], r['context'], r['parallel']) for r in here]
        late = {}

        def fresh(*rows):
            for f in (demand.FILE, maint.USING, maint.OFF):
                try: os.remove(f)
                except OSError: pass
            maint._off_cache.update(mtime=None, rec=None)
            here[:] = list(rows) or [h.as_loaded(B), h.as_loaded(B + ':2')]
            h.leases.clear(); late.clear(); h.load.side_effect = h.loading; h.load.reset_mock()
        refuse = lambda model: (lambda k, i, c, p: (False, 'engine refused') if k == model else h.loading(k, i, c, p))

        fresh()
        demand.put('proj-x', other, 5, rid='x', pid=me)
        def ask_meanwhile(model, serve=True, by=None, **k):
            if by == demand.BY and 'answer' not in late: late['answer'] = demand.put('proj-y', B, 2, rid='y', pid=me)[1]
            return real_started(model, serve, by, **k)
        with patch.object(maint, 'use_started', side_effect=ask_meanwhile): demand.step()
        a = late.get('answer') or {}
        t('a request for the loaded model that comes as a switch starts is never told it is ready while the switch unloads it',
          a.get('state') in ('ready', 'waiting') and not (a['state'] == 'ready' and B not in ids()), (a, here))

        fresh()
        def withdrawn_meanwhile(*a, **k):
            demand.put('proj-w', other, 0, rid='w', pid=me)
            return real_options(*a, **k)
        with patch.object(models, 'switch_options', side_effect=withdrawn_meanwhile):
            code, body = demand.put('proj-w', other, 4, rid='w', pid=me)
        t('a request withdrawn while it was still being checked does not come back', 'proj-w' not in h.requests() and body.get('state') == 'withdrawn',
          (code, body, h.requests()))

        fresh()
        demand.put('proj-x', other, 5, rid='x', pid=me)
        def person_first(model, serve=True, by=None, **k):
            if by == demand.BY and not late.get('person'):
                late['person'] = real_started(small) and models.switch_to(small, small, 4096, 1)
            return real_started(model, serve, by, **k)
        with patch.object(maint, 'use_started', side_effect=person_first): demand.step()
        u = maint.last_use() or {}
        t("a person's switch that ends just before the keeper's would start is kept: the keeper's switch does not start",
          ids() == [small] and u.get('model') == small and not u.get('by'), (here, u))

        fresh()
        demand.put('proj-x', other, 5, rid='x', pid=me)
        h.load.side_effect = refuse(other)
        def done_then_person(ok_, words_='', **k):
            real_done(ok_, words_, **k)
            if not ok_ and not late.get('done'):
                late['done'] = True
                if real_started(small): models.switch_to(small, small, 4096, 1)
        with patch.object(maint, 'use_done', side_effect=done_then_person): demand.step()
        t("a person's switch made as a failed switch ends is not undone by what the failed switch loads back", ids() == [small], (here, maint.last_use()))

        fresh()
        demand.put('proj-x', other, 5, rid='x', pid=me)
        def off_first(model, serve=True, by=None, **k):
            if by == demand.BY and not late.get('off'):
                late['off'] = True; maint.switch_off([B]); maint.off_done(maint.switched_off()['at'])
            return real_started(model, serve, by, **k)
        with patch.object(maint, 'use_started', side_effect=off_first): demand.step()
        t('the local models switched off as a switch for a request starts: they stay off, and nothing loads for it',
          bool(maint.switched_off()) and other not in ids(), (maint.switched_off(), here))
        maint.switch_on()

        fresh(h.as_loaded(small, 4096, 1))
        demand.put('proj-f', B, 3, rid='f', pid=me)
        h.conf['families'][B]['context'] = 8192
        demand.step(); demand.step()
        calls = [c.args for c in h.load.call_args_list]
        t("a family's request loads it with the family's settings as they are now, then is ready: no reloads back and forth",
          calls == [(B, B, 8192, 4), (B, B + ':2', 8192, 4)] and state('proj-f') == 'ready', (calls, h.requests()))
        h.conf['families'][B]['context'] = 4096

        fresh(h.as_loaded(other, 8192, 2, state='LOADING'))
        code, body = demand.put('proj-l', other, 2, context=8192, parallel=2, rid='l', pid=me)
        demand.step()
        t('a model LM Studio lists as still loading is not ready, and nothing is loaded over it meanwhile',
          body.get('state') == 'waiting' and state('proj-l') == 'waiting' and 'loading' in words('proj-l') and not h.load.called, (body, h.requests()))
        here[0]['state'] = 'IDLE'; demand.step()
        t('...it is once loaded', state('proj-l') == 'ready', h.requests())

        fresh(h.as_loaded(small, 4096, 1))
        real_started(other); models.switch_to(other, other, 8192, 2)
        h.busy(other)
        real_started(small); code, _ = models.switch_to(small, small, 4096, 1)
        h.leases.clear()
        demand.put('proj-h', B, 2, rid='h', pid=me); demand.step()
        t("a person's switch that is refused leaves the one before it holding the requests",
          code == 3 and ids() == [other] and state('proj-h') == 'waiting' and 'by hand' in words('proj-h'), (code, here, h.requests()))

        fresh(h.as_loaded(other, 4096, 1))
        demand.put('proj-o', other, 2, context=8192, parallel=4, rid='o', pid=me); demand.step()
        went = shape()
        demand.put('proj-o', other, 0, rid='o', pid=me); demand.step(now=later(demand.REVERT_AFTER + 1))
        t('a request for a loaded model with other options: afterwards it loads back with the options it had',
          went == [(other, 8192, 4)] and shape() == [(other, 4096, 1)], (went, here))

        alias = 'test/alias'
        fresh(h.as_loaded(alias, 4096, 1, key=small))
        demand.put('proj-a', other, 2, rid='a', pid=me); demand.step()
        went = ids()
        demand.put('proj-a', other, 0, rid='a', pid=me); demand.step(now=later(demand.REVERT_AFTER + 1))
        t('a model loaded under an identifier of its own loads back under it, from its key, with its options',
          went == [other] and ids() == [alias] and h.load.call_args.args == (small, alias, 4096, 1), (went, here, h.load.call_args))

        fresh(h.as_loaded(B), h.as_loaded(B + ':2'), h.as_loaded(small, 4096, 1))
        demand.put('proj-s', other, 2, rid='s', pid=me); demand.step()
        demand.put('proj-s', other, 0, rid='s', pid=me)
        h.load.side_effect = refuse(small)
        demand.step(now=later(demand.REVERT_AFTER + 1))
        mid, sw = ids(), demand.view()['switched'] or {}
        h.load.side_effect = h.loading
        demand.step(now=later(demand.REVERT_AFTER + demand.FAILED_WAIT + 2))
        t('a model beside the others that fails to load back is tried again later; the record lasts until it is back',
          mid == [B, B + ':2'] and small in sw.get('before', []) and ids() == [B, B + ':2', small] and demand.view()['switched'] is None,
          (mid, sw, here, demand.view()))

        fresh(h.as_loaded(alias, 4096, 1, key=other), h.as_loaded(small, 4096, 1), h.as_loaded(other, 4096, 1))
        h.oldest.side_effect = real_oldest
        code, said = models.use(other, alias, 4096, 1)
        h.oldest.side_effect = None
        t('a swap that LM Studio would carry out on another copy than the one named is refused before anything is unloaded',
          code == 3 and ids() == sorted([alias, small, other]), (code, said, here))

        fresh()
        demand.put('proj-q', other, 2, rid='q', pid=me); demand.step()
        demand.put('proj-q', other, 0, rid='q', pid=me)
        soon = later(demand.REVERT_AFTER - 5)
        demand.put('proj-r', other, 1, rid='r', pid=me, now=soon); demand.put('proj-r', other, 0, rid='r', pid=me, now=soon)
        demand.step(now=later(demand.REVERT_AFTER + 1))
        first = ids()
        demand.step(now=later(2 * demand.REVERT_AFTER))
        t('a request that came and went between two passes counts: what was there loads back only two minutes after it ended',
          first == [other] and ids() == [B, B + ':2'], (first, here))

        fresh()
        h.load.side_effect = refuse(other)
        demand.put('proj-t', other, 2, rid='t', pid=me)
        demand.step(now=time.time() - demand.FAILED_WAIT - 5)
        h.load.reset_mock(); demand.step()
        t('a failed switch waits its full time from when it ended, however long it took', not any(c.args[0] == other for c in h.load.call_args_list),
          h.load.call_args_list)

        def doctor(**change):
            rec = json.load(open(demand.FILE))
            r = next(iter(rec['requests'].values()))
            for k, v in change.items():
                if v is None: r.pop(k, None)
                else: r[k] = v
            with open(demand.FILE, 'w') as f: json.dump(rec, f)
        fresh()
        demand.put('proj-p', other, 2, rid='p', pid=me); doctor(pid=10**30)
        try: got = (demand.view()['requests'], demand.step(), demand.put('proj-p2', other, 1, rid='p2', pid=me)[0])
        except Exception as e: got = e
        t('a request whose pid is out of range is dropped, and nothing fails over it', isinstance(got, tuple) and not got[0] and got[2] == 200, got)

        fresh()
        with open(maint.USING, 'w') as f: json.dump(dict(at=1, done='yesterday'), f)
        demand.put('proj-u', other, 2, rid='u', pid=me)
        try: got = (demand.step(), maint.using(), maint.use_started(small, True))
        except Exception as e: got = e
        t('a malformed switch record (using.json) reads as none: passes and switches go on', isinstance(got, tuple) and bool(got[2]), got)
        maint.use_done(True)

        fresh()
        demand.put('proj-z', other, 2, rid='z', pid=me); doctor(queued=0)
        demand.step()
        t('a request stored with no work queued is none: nothing switches for it', ids() == [B, B + ':2'] and not h.requests(), (here, h.requests()))
        demand.put('proj-z', other, 2, rid='z', pid=me); doctor(state=None, words=None)
        try: got = demand.put('proj-z', other, 2, rid='z', pid=me)
        except Exception as e: got = e
        t('a request stored without its state is taken again as new on its renewal, without failing', isinstance(got, tuple) and got[0] == 200, got)
        code, _ = demand.put('proj-n', other, 1, rid='abc\n', pid=me)
        t('an id that ends in a line break is refused', code == 400, code)

        fresh()
        demand.put('proj-v', other, 2, why='card check', rid='v', pid=me)
        with patch.object(names, 'presenting', return_value=dict(until=time.time() + 60, keep=[])):
            got = demand.api('proj-v')
        listed, mine = (got.get('requests') or [{}])[0], (got.get('mine') or [{}])[0]
        t('the listing (GET /hub/switch-requests) in screenshot mode names projects as the screens do, with no reasons or words; a program still sees its own',
          listed.get('project') == names.OTHER and not listed.get('why') and not listed.get('words') and mine.get('why') == 'card check', got)

        fresh()
        nm = os.path.join(box, 'names-demand.json')
        with open(nm, 'w') as f: json.dump({'projects': {'secret-folder': {'name': 'Private', 'private': True}}}, f)
        with patch.object(names, 'FILE', nm):
            names._cache['mtime'] = None
            demand.put('secret-folder', B, 2, rid='s1', pid=me)
            demand.put('proj-pub', other, 5, rid='p1', pid=me); demand.step()
            shown = demand.screen()['requests']
            h.busy(B, project='secret-folder'); demand.put('secret-folder', B, 0, rid='s1', pid=me); demand.step()
            shown += demand.screen()['requests'] + demand.api('proj-pub').get('mine', [])
        names._cache['mtime'] = None
        said = ' '.join(r['words'] for r in shown)
        t("another project's name in a request's words is the name the screens give that project", 'Private' in said and 'secret-folder' not in said, shown)

        fresh()
        demand.put('alpha beta', other, 2, why='first', rid='same', pid=me)
        demand.put('alpha_beta', other, 3, why='second', rid='same', pid=me)
        both = h.requests()
        demand.put('alpha_beta', other, 0, rid='same', pid=me)
        t('two projects whose names differ only in punctuation keep requests of their own, and withdraw only their own',
          (both.get('alpha beta') or {}).get('why') == 'first' and (both.get('alpha_beta') or {}).get('why') == 'second' and list(h.requests()) == ['alpha beta'],
          (both, h.requests()))
        fresh()


def switch_request_races(box):
    """Switch requests against what changes while the instance manager decides and acts: a person's switch, a request told
    it is ready, replaced or withdrawn, a load-back cut short, a swap cut short by an error, and odd records."""
    from localmodels import names
    real_started, real_done, real_options, real_using = maint.use_started, maint.use_done, models.switch_options, maint.using
    with demand_box(box) as h:
        demand, here, other, small, me, ids, later = h.demand, h.here, h.other, h.small, h.me, h.ids, h.later
        real_marked, unloading = demand._marked, h.unload.side_effect
        late = {}

        def fresh(*rows):
            for f in (demand.FILE, maint.USING, maint.OFF):
                try: os.remove(f)
                except OSError: pass
            maint._off_cache.update(mtime=None, rec=None)
            here[:] = list(rows) or [h.as_loaded(B), h.as_loaded(B + ':2')]
            h.leases.clear(); late.clear(); h.load.side_effect = h.loading; h.load.reset_mock(); h.unload.side_effect = unloading
            with models.crashes._state() as st: st['stalled'] = {}
        fails = lambda *which: (lambda k, i, c, p: (False, 'engine refused') if k in which or i in which else h.loading(k, i, c, p))

        def doctor(**change):
            rec = json.load(open(demand.FILE))
            r = next(iter(rec['requests'].values()))
            r.update(change)
            with open(demand.FILE, 'w') as f: json.dump(rec, f)

        def after_keeper_loads(model, then):
            def done(ok_, words_='', **k):
                rec = maint.last_use() or {}
                real_done(ok_, words_, **k)
                if rec.get('by') == demand.BY and rec.get('model') == model and ok_ and not late.get('then'):
                    late['then'] = True; then()
            return done

        fresh()
        demand.put('proj-x', other, 5, rid='x', pid=me)
        armed = [1]
        def read_then_person(*a, **k):
            rows = list(here)
            if armed and k.get('fresh'):
                armed.clear()
                if real_started(small): models.switch_to(small, small, 4096, 1)
            return rows
        with patch.object(llmshare, 'loaded', side_effect=lister(read_then_person)): demand.step()
        u = maint.last_use() or {}
        t("a person's switch that ends while the instance manager reads the listing is kept: no switch for a request follows it",
          ids() == [small] and u.get('model') == small and not u.get('by'), (here, u))

        fresh()
        demand.put('proj-x', other, 5, rid='x', pid=me)
        real_started(small)
        def ends_meanwhile(*a, **k):
            if not late.get('ended'):
                late['ended'] = True; models.switch_to(small, small, 4096, 1)
            return real_using(*a, **k)
        with patch.object(maint, 'using', side_effect=ends_meanwhile): demand.step()
        if not late.get('ended'): models.switch_to(small, small, 4096, 1)
        u = maint.last_use() or {}
        t("a person's switch under way when the instance manager looks is waited for, also when it ends before the manager's would start",
          ids() == [small] and u.get('model') == small and not u.get('by'), (here, u))

        fresh(h.as_loaded(other, 4096, 1, state='LOADING'))
        demand.put('proj-l', other, 1, context=4096, parallel=1, rid='l', pid=me)
        demand.put('proj-s', small, 5, rid='s', pid=me)
        def ready_meanwhile(*a, **k):
            if 'told' not in late:
                here[0] = dict(here[0], state='IDLE')
                late['told'] = demand.put('proj-m', other, 1, context=4096, parallel=1, rid='m', pid=me)[1]
            return real_marked(*a, **k)
        with patch.object(demand, '_marked', side_effect=ready_meanwhile): demand.step()
        a = late.get('told') or {}
        t('a request told its model is ready just as a switch is decided keeps that model: the switch waits for the next pass',
          a.get('state') == 'ready' and other in ids(), (a, here))

        fresh(h.as_loaded(small, 4096, 1))
        demand.put('proj-b', B, 3, rid='b', pid=me)
        def first_copy_then_fail(k, i, c, p):
            if i == B + ':2': return False, 'engine refused'
            out = h.loading(k, i, c, p)
            if i == B and 'told' not in late: late['told'] = demand.put('proj-n', B, 1, rid='n', pid=me)[1]
            return out
        h.load.side_effect = first_copy_then_fail
        demand.step()
        a = late.get('told') or {}
        t('a request that comes while a switch runs is told to wait, not that its model is ready: the switch may still fail and load back what was there',
          a.get('state') == 'waiting' and ids() == [small], (a, here))

        fresh(h.as_loaded(B), h.as_loaded(B + ':2'), h.as_loaded(small, 4096, 1))
        demand.put('proj-c', other, 2, rid='c', pid=me); demand.step()
        demand.put('proj-c', other, 0, rid='c', pid=me)
        def person(): real_started(other) and models.switch_to(other, other, 4096, 1)
        with patch.object(maint, 'use_done', side_effect=after_keeper_loads(B, person)): demand.step(now=later(demand.REVERT_AFTER + 1))
        t("a person's switch made between loading back the first model and those beside it is kept: nothing more loads beside it",
          late.get('then') and ids() == [other], (here, maint.last_use()))

        fresh(h.as_loaded(B), h.as_loaded(B + ':2'), h.as_loaded(small, 4096, 1))
        demand.put('proj-c', other, 2, rid='c', pid=me); demand.step()
        demand.put('proj-c', other, 0, rid='c', pid=me)
        def off(): maint.switch_off([B]); maint.off_done(maint.switched_off()['at'])
        with patch.object(maint, 'use_done', side_effect=after_keeper_loads(B, off)): demand.step(now=later(demand.REVERT_AFTER + 1))
        t('the local models switched off between loading back the first model and those beside it: nothing more loads',
          late.get('then') and small not in ids(), (here, maint.switched_off()))
        maint.switch_on()

        fresh(h.as_loaded(small, 4096, 1))
        nm = os.path.join(box, 'names-races.json')
        with open(nm, 'w') as f: json.dump({'projects': {'secret-folder': {'name': 'Private', 'private': True}}}, f)
        with patch.object(names, 'FILE', nm):
            names._cache['mtime'] = None
            demand.put('proj-pv', B, 3, rid='pv', pid=me)
            def copy_fails_as_a_run_starts(k, i, c, p):
                if i == B + ':2': h.busy(B, project='secret-folder'); return False, 'engine refused'
                return h.loading(k, i, c, p)
            h.load.side_effect = copy_fails_as_a_run_starts
            demand.step()
            words = (real_using() or {}).get('words', '')
            kept = (demand._read()['failed'].get(B) or {}).get('words', '')
            shown = llmshare.shown(words, names.project)
        names._cache['mtime'] = None
        bare = re.sub('\x1f[^\x1f]*\x1f', '', words)
        t("a failed switch's words keep another project's name marked, in its record and the switch requests', for each screen to name it",
          'secret-folder' in words and 'secret-folder' not in bare and '\x1fsecret-folder\x1f' in kept and 'Private' in shown, (words, kept))

        fresh(h.as_loaded(B), h.as_loaded(B + ':2'), h.as_loaded(small, 4096, 1))
        demand.put('proj-p', other, 2, rid='p', pid=me); demand.step()
        demand.put('proj-p', other, 0, rid='p', pid=me)
        h.load.side_effect = fails(B + ':2')
        demand.step(now=later(demand.REVERT_AFTER + 1))
        mid = demand.view()['switched']
        h.load.side_effect = h.loading
        demand.step(now=later(demand.REVERT_AFTER + demand.FAILED_WAIT + 2))
        t('a load-back that fails part-way keeps what is still to load, and loads it on a later pass', mid is not None and small in ids(), (mid, here))

        fresh(h.as_loaded(small, 4096, 1), h.as_loaded(other, 4096, 1))
        demand.put('proj-e', B, 2, rid='e', pid=me)
        def cut_short(ident):
            if ident == other: raise http.client.IncompleteRead(b'')
            return unloading(ident)
        h.unload.side_effect = cut_short
        demand.step()
        t('a switch cut short by an error among its unloads loads back what it unloaded, before its outcome is recorded',
          ids() == sorted([small, other]) and (real_using() or {}).get('ok') is False, (here, real_using()))

        fresh()
        def replaced_while_checked(*a, **k):
            if not late.get('again'):
                late['again'] = True
                demand.put('proj-w', other, 0, rid='w', pid=me)
                demand.put('proj-w', small, 2, rid='w', pid=me, now=time.time() + 1)
            return real_options(*a, **k)
        with patch.object(models, 'switch_options', side_effect=replaced_while_checked):
            demand.put('proj-w', other, 4, rid='w', pid=me)
        t('a request still being checked when its program withdrew it and asked for another model does not replace the newer one',
          (h.requests().get('proj-w') or {}).get('model') == small, h.requests())

        fresh()
        demand.put('proj-r', other, 5, rid='r', pid=me)
        def replaced_meanwhile(*a, **k):
            if not late.get('r'):
                late['r'] = True; demand.put('proj-r', small, 5, rid='r', pid=me)
            return real_marked(*a, **k)
        with patch.object(demand, '_marked', side_effect=replaced_meanwhile): demand.step()
        t('a request replaced after the pass looked is not switched for: nothing loads for the model it no longer asks for',
          other not in ids() and not h.load.called, (here, h.requests()))

        fresh()
        demand.put('proj-q', other, 2, rid='q', pid=me); demand.step()
        demand.put('proj-q', other, 0, rid='q', pid=me)
        at = later(demand.REVERT_AFTER + 1)
        def came_and_went(*a, **k):
            if not late.get('q'):
                late['q'] = True
                demand.put('proj-q2', small, 1, rid='q2', pid=me, now=at); demand.put('proj-q2', small, 0, rid='q2', pid=me, now=at)
            return real_marked(*a, **k)
        with patch.object(demand, '_marked', side_effect=came_and_went): demand.step(now=at)
        first = ids()
        demand.step(now=at + demand.REVERT_AFTER + 1)
        t('a request that comes and goes as a load-back is decided defers it: what was there loads back two minutes after that request ended',
          first == [other] and ids() == [B, B + ':2'], (first, here))

        fresh(h.as_loaded(other, 4096, 1), h.as_loaded(small, 4096, 1))
        demand.put('proj-k', B, 2, rid='k', pid=me)
        h.load.side_effect = fails(B, small)
        demand.step()
        demand.put('proj-k', B, 0, rid='k', pid=me)
        h.load.side_effect = h.loading; h.load.reset_mock()
        demand.step(now=later(demand.REVERT_AFTER + 1))
        t('a model that failed to load back as a failed switch was undone is tried again only after its full wait',
          not any(c.args[1] == small for c in h.load.call_args_list), h.load.call_args_list)

        fresh()
        demand.put('proj-st', other, 2, rid='st', pid=me)
        def stalls(k, i, c, p):
            out = h.loading(k, i, c, p)
            if i == other:
                with models.crashes._state() as st: st.setdefault('stalled', {})[other] = dict(at=time.time())
            return out
        h.load.side_effect = stalls
        demand.step()
        sw = demand.view()['switched'] or {}
        with models.crashes._state() as st: st['stalled'] = {}
        t('a switch whose new copy stalls as it loads still counts as made: what was there is kept to load back',
          ids() == [other] and sw.get('before') == [B], (here, sw))

        fresh()
        with open(maint.USING, 'w') as f: json.dump(dict(v=1, at=time.time(), pid=me, done=None), f)
        demand.put('proj-m2', other, 2, rid='m2', pid=me)
        try: demand.step(); err = None
        except Exception as e: err = e
        t('a switch record (using.json) without its model reads as none: the passes go on', err is None and other in ids(), (err, here))

        fresh()
        demand.put('proj-e2', other, 2, rid='e2', pid=me); doctor(model='', model_key=small)
        demand.step()
        t('a request stored with an empty model is none: nothing switches for it', small not in ids() and not h.requests(), (here, h.requests()))

        fresh()
        demand.put('proj-g', other, 2, rid='g', pid=me); demand.step()
        demand.put('proj-g', other, 0, rid='g', pid=me)
        h.busy(other)
        demand.step(now=later(demand.REVERT_AFTER + 2 * 3600))
        held = demand.view()['switched']
        h.leases.clear()
        demand.step(now=later(demand.REVERT_AFTER + 2 * 3600 + 60))
        t('a load-back held up by a run for over an hour waits for it, then loads back: waiting on a run is not failing',
          held is not None and ids() == [B, B + ':2'], (held, here))
        fresh()


def switch_request_hazards(box):
    """Switch requests against a listing older than the last switch's record, one that cannot be read, a switch that runs
    long, maintenance and a switch-off while a switch waits, models that fail to load, and requests that change or go."""
    real_started, real_done, real_options, real_swapping = maint.use_started, maint.use_done, models.switch_options, llmshare.swapping
    with demand_box(box) as h:
        demand, here, other, small, me, ids, later = h.demand, h.here, h.other, h.small, h.me, h.ids, h.later
        real_marked, unloading = demand._marked, h.unload.side_effect
        late = {}

        def fresh(*rows):
            for f in (demand.FILE, maint.USING, maint.OFF):
                try: os.remove(f)
                except OSError: pass
            maint._off_cache.update(mtime=None, rec=None)
            here[:] = list(rows) or [h.as_loaded(B), h.as_loaded(B + ':2')]
            h.leases.clear(); late.clear(); h.load.side_effect = h.loading; h.load.reset_mock(); h.unload.side_effect = unloading
            with models.crashes._state() as st: st['stalled'] = {}
        fails = lambda *which: (lambda k, i, c, p: (False, 'engine refused') if k in which or i in which else h.loading(k, i, c, p))

        @contextlib.contextmanager
        def as_swap_waits(meanwhile):
            def swapping(wait=120):
                if not late.get('swap'): late['swap'] = True; meanwhile()
                return real_swapping(wait=wait)
            with patch.object(llmshare, 'swapping', side_effect=swapping): yield

        fresh()
        stale = list(here)
        real_started(small); models.switch_to(small, small, 4096, 1)
        demand.put('proj-sl', other, 3, rid='sl', pid=me)
        with patch.object(llmshare, 'loaded', side_effect=lister(lambda **k: list(here) if k.get('force') else list(stale))): demand.step()
        t("a switch is decided on a listing read after the last switch's record, never a cached one from before it: a person's model stays",
          ids() == [small], (here, maint.last_use()))

        fresh()
        def same_id_meanwhile(*a, **k):
            if not late.get('b'):
                late['b'] = True; late['first'] = demand.put('proj-id', B, 2, rid='same', pid=me)[1]
            return real_options(*a, **k)
        with patch.object(models, 'switch_options', side_effect=same_id_meanwhile):
            got = demand.put('proj-id', other, 4, rid='same', pid=me)[1]
        t('a call whose request another call for the same id replaced while it was checked is not told the other model is ready',
          (late.get('first') or {}).get('state') == 'ready' and got.get('state') != 'ready', (got, late.get('first')))

        fresh(h.as_loaded(other, 4096, 1, state='LOADING'))
        demand.put('proj-l', other, 1, context=4096, parallel=1, rid='l', pid=me)
        demand.put('proj-s', small, 5, rid='s', pid=me)
        def changed_and_back(*a, **k):
            if 'told' not in late:
                here[0] = dict(here[0], state='IDLE')
                demand.put('proj-l', other, 1, context=2048, parallel=1, rid='l', pid=me)
                late['told'] = demand.put('proj-l', other, 1, context=4096, parallel=1, rid='l', pid=me)[1]
            return real_marked(*a, **k)
        with patch.object(demand, '_marked', side_effect=changed_and_back): demand.step()
        a = late.get('told') or {}
        t('a request changed and changed back after the pass looked, then told its model is ready, keeps that model',
          a.get('state') == 'ready' and other in ids(), (a, here))

        fresh(h.as_loaded(small, 4096, 1))
        stale = list(here)
        demand.put('proj-f', B, 2, rid='f', pid=me)
        def second_copy_fails_unseen(k, i, c, p):
            if i == B + ':2': late['blind'] = True; return False, 'engine refused'
            return h.loading(k, i, c, p)
        h.load.side_effect = second_copy_fails_unseen
        with patch.object(llmshare, 'loaded', side_effect=lister(lambda **k: list(stale) if late.get('blind') else list(here),
                                                                  lambda **k: not late.get('blind'))), \
             patch.object(llmshare, 'read_ok', side_effect=lambda: not late.get('blind')):
            demand.step()
        h.load.side_effect = h.loading
        demand.put('proj-f', B, 0, rid='f', pid=me)
        demand.step(now=later(demand.REVERT_AFTER + 1))
        t('a failed switch whose listing cannot be read afterwards keeps what is to load back, and loads it once the listing reads again',
          small in ids(), (here, demand.view()['switched']))

        fresh()
        now0 = time.time()
        def record(**k):
            with open(maint.USING, 'w') as f:
                json.dump(dict(dict(v=1, at=now0 - 7200, pid=me, model=other, serve=True, by=None, done=None, ok=None, words=''), **k), f)
        record(beat=now0 - 30); live = maint.running(maint.last_use())
        record(beat=now0 - 1200); dead = maint.running(maint.last_use())
        t('a switch whose process still reports in counts as under way however long it runs; one that stopped reporting does not',
          live and not dead, (live, dead))

        fresh(h.as_loaded(small, 4096, 1))
        real_started(B)
        def newer_reservation(k, i, c, p):
            if not late.get('r2'):
                late['r2'] = True; os.remove(maint.USING); real_started(other)
            return h.loading(k, i, c, p)
        h.load.side_effect = newer_reservation
        models.switch_to(B, B, 4096, 4)
        u = maint.last_use() or {}
        t('a switch records its outcome on its own reservation only, never on one made after it', u.get('model') == other and not u.get('done'), u)

        fresh(h.as_loaded(small, 4096, 1))
        real_started(B)
        h.load.side_effect = lambda k, i, c, p: (time.sleep(0.15), h.loading(k, i, c, p))[1]
        with patch.object(maint, 'BEAT', 0.05, create=True): models.switch_to(B, B, 4096, 4)
        u = maint.last_use() or {}
        t('a switch under way reports in while it runs', u.get('ok') and (u.get('beat') or 0) > u.get('at', 0), u)

        fresh()
        with demand._record(time.time()) as rec: rec['switching'] = dict(model=other, drop=[B], pid=me, at=time.time() - 4000)
        told = demand.put('proj-mk', B, 1, rid='mk', pid=me)[1]
        t("a switch's mark lasts while its process runs, however long the switch takes: a request that comes then is told to wait",
          told.get('state') == 'waiting', told)

        fresh(h.as_loaded(small, 4096, 1))
        demand.put('proj-mt', B, 2, rid='mt', pid=me)
        with as_swap_waits(lambda: maint.announce(start=time.time(), minutes=10, why='deploy')): demand.step()
        maint.end()
        t('maintenance that begins while a switch waits for the swap lock stops it before anything is unloaded', ids() == [small], here)

        fresh(h.as_loaded(B), h.as_loaded(B + ':2'), h.as_loaded(small, 4096, 1))
        demand.put('proj-es', other, 2, rid='es', pid=me); demand.step()
        demand.put('proj-es', other, 0, rid='es', pid=me)
        started_while_off = []
        def off_after_first(ok_, words_='', **k):
            rec = maint.last_use() or {}
            real_done(ok_, words_, **k)
            if rec.get('by') == demand.BY and rec.get('model') == B and ok_ and not late.get('off'):
                late['off'] = True; maint.switch_off([B]); maint.off_done(maint.switched_off()['at'])
        models.ensure_server.side_effect = lambda *a, **k: started_while_off.append(bool(maint.switched_off())) or True
        with patch.object(maint, 'use_done', side_effect=off_after_first): demand.step(now=later(demand.REVERT_AFTER + 1))
        models.ensure_server.side_effect = None
        maint.switch_on()
        t("loading back stops for a switch-off before it would start LM Studio's server", late.get('off') and True not in started_while_off,
          started_while_off)

        fresh(h.as_loaded(B), h.as_loaded(B + ':2'), h.as_loaded(small, 4096, 1))
        demand.put('proj-h', other, 2, rid='h', pid=me); demand.step()
        demand.put('proj-h', other, 0, rid='h', pid=me)
        t1 = later(demand.REVERT_AFTER + 1)
        h.load.side_effect = fails(small)
        demand.step(now=t1)
        h.load.side_effect = h.loading
        demand.put('proj-h2', other, 2, rid='h2', pid=me, now=t1 + 30); demand.step(now=t1 + 30)
        demand.put('proj-h2', other, 0, rid='h2', pid=me, now=t1 + 3700)
        demand.step(now=t1 + 3700 + demand.REVERT_AFTER + 1)
        t('a later switch starts loading back afresh: a failure before it does not count once its request ran for an hour',
          ids() == sorted([B, B + ':2', small]), (here, demand.view()['switched']))

        fresh()
        demand.put('proj-g2', other, 2, rid='g2', pid=me); demand.step()
        demand.put('proj-g2', other, 0, rid='g2', pid=me)
        t1 = later(demand.REVERT_AFTER + 1)
        h.unload.side_effect = lambda ident: (True, 'ok')
        demand.step(now=t1)
        h.unload.side_effect = unloading
        h.busy(other)
        for dt in (demand.FAILED_WAIT + 1, 3600, 2 * 3600): demand.step(now=t1 + dt)
        h.leases.clear()
        demand.step(now=t1 + 2 * 3600 + 60)
        t('a load-back held up by a run after a failed try is tried again once the run ends: waiting on a run is not failing',
          ids() == [B, B + ':2'], (here, demand.view()['switched']))

        fresh()
        demand.put('proj-o', other, 2, rid='o', pid=me); demand.step()
        t0 = time.time()
        demand.put('proj-o', other, 0, rid='o', pid=me, now=t0)
        demand.put('proj-o2', small, 2, rid='o2', pid=me, now=t0 + 10)
        def withdrawn_then_refused():
            demand.put('proj-o2', small, 0, rid='o2', pid=me, now=t0 + 100); h.busy(other)
        with as_swap_waits(withdrawn_then_refused): demand.step(now=t0 + 10)
        h.leases.clear()
        demand.step(now=t0 + 10 + demand.REVERT_AFTER + 1)
        t('a switch refused after its request was withdrawn keeps the withdrawal: what was there loads back two minutes after it, not before',
          ids() == [other], (here, demand.view()['switched']))

        fresh(h.as_loaded(small, 4096, 1))
        demand.put('proj-9', B, 3, rid='9', pid=me)
        h.load.side_effect = fails(B, small)
        demand.step()
        demand.put('proj-9c', other, 2, rid='9c', pid=me)
        h.load.side_effect = fails(B, small, other); h.load.reset_mock()
        demand.step(now=time.time() + 30)
        t('a model that failed to load back is not tried again by the next failed switch before its wait is over',
          h.load.called and not any(c.args[1] == small for c in h.load.call_args_list), h.load.call_args_list)
        fresh()


def switch_request_fences(box):
    """A forced listing while a read is under way or as another process's is taken in, a switch whose reservation a later
    one took (also as it drains or switches the local models on), maintenance that begins once a switch holds the swap
    lock, listings that fail as a switch ends, load-backs that half succeed, and requests that shrink, go or renew as a
    switch starts or a pass reads."""
    class Waited:
        """llmshare._ps_lock, telling when a caller waits for it."""
        def __init__(self): self.lock, self.waiting = threading.Lock(), threading.Event()
        def acquire(self, blocking=True, timeout=-1):
            if blocking and self.lock.locked(): self.waiting.set()
            return self.lock.acquire(blocking, timeout)
        def release(self): self.lock.release()
    saved, entered, release, calls, got, lock = dict(llmshare._ps), threading.Event(), threading.Event(), [], {}, Waited()
    def ps():
        calls.append(1)
        if len(calls) == 1: entered.set(); release.wait(5); return [row('test/old')], True
        return [row('test/new')], True
    with patch.object(llmshare, '_lms_ps', side_effect=ps), patch.object(llmshare, '_publish_listing'), patch.object(llmshare, '_ps_lock', lock), \
         patch.object(llmshare, '_adopt'), patch.object(llmshare, 'api_models', return_value=None):
        first = threading.Thread(target=lambda: llmshare.loaded(fresh=True, force=True)); first.start(); entered.wait(5)
        second = threading.Thread(target=lambda: got.update(rows=llmshare.loaded(fresh=True, force=True))); second.start()
        lock.waiting.wait(5); release.set(); first.join(5); second.join(5)   # the second call began while the first read ran
    llmshare._ps.clear(); llmshare._ps.update(saved)
    t('a forced listing comes from a read begun after the call, never from one already under way',
      lock.waiting.is_set() and [r['id'] for r in got.get('rows') or []] == ['test/new'], (got, len(calls)))

    class Adopting(dict):
        """llmshare._ps, with another process's listing taken in (_adopt) just as this thread's failed read is recorded."""
        def update(self, *a, **k):
            super().update(*a, **k)
            if k.get('ok') is False and not self.get('adopted'):
                super().update(rows=[row('test/adopted')], at=self['adopt_at'], good_at=self['adopt_at'], ok=True, adopted=True)
    t0 = time.time()
    with patch.object(llmshare, '_ps', Adopting(saved, rows=[row('test/old')], ok=True, good_at=t0 - 100, at=t0 - 100, tried=0.0, adopt_at=t0 - 0.5)), \
         patch.object(llmshare, '_lms_ps', return_value=([], False)), patch.object(llmshare, '_publish_listing'), patch.object(llmshare, '_adopt'):
        read = llmshare.loaded(fresh=True, force=True, sure=True)
    t("a forced read that fails says so, also when another process's older listing is taken in as it is recorded", read[1] is False, read)

    real_started, real_swapping = maint.use_started, llmshare.swapping
    with demand_box(box) as h:
        demand, here, other, small, me, ids, later = h.demand, h.here, h.other, h.small, h.me, h.ids, h.later
        real_marked, real_use, unloading = demand._marked, models.use, h.unload.side_effect
        late = {}

        def fresh(*rows):
            for f in (demand.FILE, maint.USING, maint.OFF):
                try: os.remove(f)
                except OSError: pass
            maint._off_cache.update(mtime=None, rec=None); maint._cache.update(mtime=None, rec=None)
            here[:] = list(rows) or [h.as_loaded(B), h.as_loaded(B + ':2')]
            h.leases.clear(); late.clear(); h.load.side_effect = h.loading; h.load.reset_mock(); h.unload.side_effect = unloading
            with models.crashes._state() as st: st['stalled'] = {}
        fails = lambda *which: (lambda k, i, c, p: (False, 'engine refused') if k in which or i in which else h.loading(k, i, c, p))

        def taken_since(lapsed, model):
            """A later switch (a person's, to `model`) reserved and ended after the one reserved at `lapsed`."""
            with open(maint.USING) as f: rec = json.load(f)
            with open(maint.USING, 'w') as f:
                json.dump(dict(rec, at=lapsed + 1, beat=lapsed + 1, model=model, by=None, done=lapsed + 2, ok=True, words=f'{model} loaded'), f)
            maint._cache.update(mtime=None, rec=None)

        @contextlib.contextmanager
        def as_swap_waits(meanwhile):
            def swapping(wait=120):
                if not late.get('swap'): late['swap'] = True; meanwhile()
                return real_swapping(wait=wait)
            with patch.object(llmshare, 'swapping', side_effect=swapping): yield

        fresh(h.as_loaded(small, 4096, 1))
        lapsed = real_started(other)
        taken_since(lapsed, small)
        code, words = models.switch_to(other, other, 8192, 2, at=lapsed)
        u = maint.last_use() or {}
        t('a switch whose reservation a later switch took changes nothing: what that switch loaded stays, and so does its record',
          code == 3 and ids() == [small] and u.get('at') == lapsed + 1 and u.get('ok') is True, (code, words, here, u))

        fresh(h.as_loaded(small, 4096, 1))
        lapsed = real_started(other, False)
        taken_since(lapsed, small)
        with patch.dict(h.conf, peers=[dict(name='peer', url='http://127.0.0.1:9')]), \
             patch.object(models, '_drain_to_peers', return_value=None) as drain, patch.object(models, 'catalog', return_value=dict(models=[])):
            code, words = models.switch_to(other, other, 8192, 2, serve=False, at=lapsed)
        t('a manual-use switch whose reservation a later switch took neither switches the local models off nor on again',
          code == 3 and not drain.called and not maint.switched_off() and ids() == [small], (code, words, drain.call_args_list, here))

        fresh()
        demand.put('proj-ml', other, 3, rid='ml', pid=me)
        def maintenance_on_listing(**k):
            if k.get('force') and late.get('swap') and not late.get('maint'):
                late['maint'] = True; maint.announce(start=time.time(), minutes=10, why='deploy')
            return list(here)
        try:
            with as_swap_waits(lambda: None), patch.object(llmshare, 'loaded', side_effect=lister(maintenance_on_listing)): demand.step()
        finally: maint.end()
        t("maintenance that begins while a switch reads LM Studio's listing stops it before anything is unloaded",
          late.get('maint') and ids() == [B, B + ':2'], (here, maint.last_use()))

        fresh(h.as_loaded(B), h.as_loaded(B + ':2'), h.as_loaded(small, 4096, 1))
        demand.put('proj-es', other, 3, rid='es', pid=me); demand.step()
        demand.put('proj-es', other, 0, rid='es', pid=me)
        def server_starts(why='after a load'):
            if 'switch requests' in why: maint.announce(start=time.time(), minutes=10, why='deploy')
            return True
        try:
            with patch.object(models, 'ensure_server', side_effect=server_starts): demand.step(now=later(demand.REVERT_AFTER + 1))
        finally: maint.end()
        t("loading back stops for maintenance that begins while LM Studio's server starts: nothing more is loaded",
          B in ids() and small not in ids(), (here, demand.view()['switched']))

        fresh()
        demand.put('proj-rk', other, 3, rid='rk', pid=me)
        def other_fails(k, i, c, p):
            if i == other: late['failed'] = True; return False, 'engine refused'
            return h.loading(k, i, c, p)
        h.load.side_effect = other_fails
        stale = [h.as_loaded(B), h.as_loaded(B + ':2')]
        with patch.object(llmshare, 'loaded', side_effect=lister(lambda **k: list(stale) if late.get('failed') else list(here),
                                                                  lambda **k: not late.get('failed'))), \
             patch.object(llmshare, 'read_ok', return_value=True):
            demand.step()
        h.load.side_effect = h.loading
        demand.put('proj-rk', other, 0, rid='rk', pid=me)
        demand.step(now=later(demand.REVERT_AFTER + 1))
        t('a switch whose own last listing failed, while another read answered, keeps what is to load back: it decides on its own read',
          B in ids(), (here, demand.view()['switched']))

        fresh(h.as_loaded(B), h.as_loaded(B + ':2'), h.as_loaded(small, 4096, 1))
        demand.put('proj-r7', other, 3, rid='r7', pid=me)
        def first_back_then_blind(*a, **k):
            out = real_use(*a, **k)
            if (a[1] if len(a) > 1 else k.get('ident')) == B: late.update(blind=True, stale=list(here))
            return out
        h.load.side_effect = fails(other)
        with patch.object(models, 'use', side_effect=first_back_then_blind), \
             patch.object(llmshare, 'loaded', side_effect=lister(lambda **k: list(late['stale']) if late.get('blind') else list(here),
                                                                  lambda **k: not late.get('blind'))), \
             patch.object(llmshare, 'read_ok', side_effect=lambda: not late.get('blind')):
            demand.step()
        kept = small not in ids()
        h.load.side_effect = h.loading; late['blind'] = False
        demand.put('proj-r7', other, 0, rid='r7', pid=me)
        demand.step(now=later(demand.REVERT_AFTER + 1))
        t("a failed switch loads nothing more once LM Studio's listing cannot be read: the rest loads back once it reads again",
          kept and B in ids() and small in ids(), (kept, here, demand.view()['switched']))

        now0 = time.time()
        def back_due(before, fails_):
            fresh(h.as_loaded(other, 8192, 2))
            with demand._record(now0) as rec:
                rec['switched'] = dict(model=other, before=before, loads={b: [b, 4096, 4 if b == B else 1] for b in before}, at=now0 - 600,
                                       wanted=now0 - 600, phase='back', left=list(before), words='', fails=fails_)
        back_due([B, small], demand.BACK_TRIES - 1)
        h.load.side_effect = fails(small)
        demand.step(now=now0)
        sw = demand._read()['switched'] or {}
        t('a load-back try that loads one model and fails another is one failed try since it loaded one: the other is tried again',
          B in ids() and sw.get('fails') == 1 and sw.get('left') == [small], (here, sw))

        back_due([B], demand.BACK_TRIES - 1)
        h.load.side_effect = fails(B)
        out = demand.step(now=now0)
        t('the failed try that ends a load-back says so among what its pass did',
          demand._read()['switched'] is None and any('not loaded back after' in w for w in out), out)

        fresh()
        demand.put('proj-w8', other, 3, rid='w8', pid=me)
        def withdrawn_as_it_starts(*a, **k):
            if not late.get('w'): late['w'] = True; demand.put('proj-w8', other, 0, rid='w8', pid=me, now=now0 + 30)
            return real_started(*a, **k)
        with patch.object(maint, 'use_started', side_effect=withdrawn_as_it_starts): demand.step(now=now0)
        sw = demand._read()['switched'] or {}
        t('a request withdrawn as its switch starts keeps its time: what was there loads back two minutes after the withdrawal',
          other in ids() and sw.get('wanted', 0) >= now0 + 30, (here, sw))

        fresh()
        demand.put('proj-q9', other, 9, rid='q9', pid=me)
        demand.put('proj-q8', small, 8, rid='q8', pid=me)
        def fewer_meanwhile(*a, **k):
            if not late.get('q'): late['q'] = True; demand.put('proj-q9', other, 1, rid='q9', pid=me)
            return real_marked(*a, **k)
        with patch.object(demand, '_marked', side_effect=fewer_meanwhile): demand.step()
        first_, told = ids(), h.requests()['proj-q9']['state']
        demand.step()
        t('a request whose queued work drops after the pass looked does not go first on its old count, and once that switch does not start it is told it waits: the next pass decides on the new one',
          first_ == [B, B + ':2'] and told == 'waiting' and small in ids() and other not in ids(), (first_, told, here))

        peers = [dict(name='peer', url='http://127.0.0.1:9')]
        def off_writes(force, why, peers_only):
            maint.switch_off([B], why, peers=peers_only); return 200, dict(ok=True)
        drains = lambda: (patch.dict(h.conf, peers=peers), patch.object(models, '_switch_off', side_effect=off_writes),
                          patch.object(models, 'off_pass', side_effect=lambda off: maint.off_done(off['at'])))
        fresh(h.as_loaded(small, 4096, 1))
        lapsed = real_started(other, False)
        def models_then_taken():
            taken_since(lapsed, small); return dict(models=[])
        a, b, c = drains()
        with a, b as off_, c, patch.object(models, 'catalog', side_effect=models_then_taken):
            code, words = models.switch_to(other, other, 8192, 2, serve=False, at=lapsed)
        t('a manual-use switch whose reservation a later switch took as it read the models does not switch the local models off',
          code == 3 and not off_.called and not maint.switched_off() and ids() == [small], (code, words, off_.call_args_list, here))

        fresh()
        lapsed = real_started(other, False)
        h.load.side_effect = fails(other)
        real_on = models.switch_on
        def taken_first(*a_, **k_):
            late['taken'] = True; taken_since(lapsed, small); return real_on(*a_, **k_)
        a, b, c = drains()
        with a, b, c, patch.object(models, 'catalog', return_value=dict(models=[])), patch.object(models, 'switch_on', side_effect=taken_first):
            code, words = models.switch_to(other, other, 8192, 2, serve=False, at=lapsed)
        h.load.side_effect = h.loading
        t('a failed manual-use switch whose reservation a later switch took as it went to switch the local models on does not: they stay as the later one left them',
          code == 1 and late.get('taken') and 'later model switch' in words and maint.switched_off() and B not in ids(), (code, words, here, maint.switched_off()))

        fresh()
        demand.put('proj-m2', other, 3, rid='m2', pid=me)
        planned = []
        def order_checked(rows, i):
            planned.append(i); return None
        def maintenance_after_planning(**k):
            if k.get('force') and len(planned) == 2 and not late.get('m2'):   # both unloads planned: the read just before the first
                late['m2'] = True; maint.announce(start=time.time(), minutes=10, why='deploy')
            return list(here)
        try:
            with patch.object(models.recycle, 'oldest_first', side_effect=order_checked), \
                 patch.object(llmshare, 'loaded', side_effect=lister(maintenance_after_planning)): demand.step()
        finally: maint.end()
        t("maintenance that begins as a switch checks LM Studio's listing just before its first unload stops it: nothing is unloaded",
          late.get('m2') and ids() == [B, B + ':2'], (planned, here, maint.last_use()))

        fresh(); here.clear()
        demand.put('proj-m3', other, 3, rid='m3', pid=me)
        def listed_as_maintenance_begins():
            if late.get('swap') and not late.get('m3'): late['m3'] = True; maint.announce(start=time.time(), minutes=10, why='deploy')
            return {r['id'] for r in here}
        try:
            with as_swap_waits(lambda: None), patch.object(models, '_listed', side_effect=listed_as_maintenance_begins): demand.step()
        finally: maint.end()
        t('...and, with nothing to unload, maintenance that begins as it lists the models just before its first load: nothing is loaded',
          late.get('m3') and here == [], (here, maint.last_use()))

        back_due([B, small], demand.BACK_TRIES - 1)
        h.load.side_effect = fails(B + ':2')
        demand.step(now=now0)
        sw = demand._read()['switched'] or {}
        h.load.side_effect = h.loading
        demand.step(now=now0 + 30)
        t("a load-back try whose family's first copy loads before its second fails made progress: the count starts again, and the rest loads",
          B in ids() and sw.get('fails') == 1 and small in ids(), (sw, here))

        fresh(h.as_loaded(other, 8192, 2))
        demand.put('proj-r6', other, 5, context=8192, parallel=2, rid='r6', pid=me)
        ready = h.requests()['proj-r6']['state']
        here[:] = [h.as_loaded(B), h.as_loaded(B + ':2')]
        def renewed_as_read(**k):
            if k.get('force') and not late.get('r6'):
                late['r6'] = True; demand.put('proj-r6', other, 4, context=8192, parallel=2, rid='r6', pid=me)
            return list(here)
        with patch.object(llmshare, 'loaded', side_effect=lister(renewed_as_read)): demand.step()
        r = h.requests()['proj-r6']
        t("a ready request whose model was unloaded is no longer told it is ready, also when a renewal changed its count as the pass read the listing",
          ready == 'ready' and late.get('r6') and r['state'] in ('waiting', 'switching') and r['queued'] == 4, (ready, r))

        fresh()
        demand.put('proj-n2', other, 3, context=8192, parallel=2, rid='n2', pid=me)
        def loaded_meanwhile():                          # as the switch waits for the swap lock
            here[:] = [h.as_loaded(other, 8192, 2)]; maint.announce(start=time.time(), minutes=10, why='deploy')
        try:
            with as_swap_waits(loaded_meanwhile), patch.object(models, 'ensure_server', return_value=True) as server: demand.step()
        finally: maint.end()
        u, r = maint.last_use(), h.requests()['proj-n2']
        t('a switch whose model another caller loaded while it waited, as maintenance began, is refused: no server start, no success recorded',
          late.get('swap') and not server.called and not (u and u.get('ok')) and 'maintenance' in (r.get('words') or '')
          and other not in demand._read()['failed'], (server.call_args_list, u, r))

        fresh()
        demand.put('proj-n4', other, 3, rid='n4', pid=me)
        planned.clear()
        def maintenance_then_blind(**k):
            if k.get('force') and late.get('swap'):
                if not late.get('m4'): late['m4'] = True; maint.announce(start=time.time(), minutes=10, why='deploy')
                elif len(planned) == 2: late['blind'] = True   # LM Studio's listing fails at the check just before the first unload
            return list(here)
        try:
            with as_swap_waits(lambda: None), patch.object(models.recycle, 'oldest_first', side_effect=order_checked), \
                 patch.object(llmshare, 'loaded', side_effect=lister(maintenance_then_blind, lambda **k: not late.get('blind'))), \
                 patch.object(llmshare, 'read_ok', side_effect=lambda: not late.get('blind')):
                demand.step()
        finally: maint.end()
        u, r4 = maint.last_use(), h.requests()['proj-n4']
        t('a switch that cannot read the listing again once maintenance began is refused, not failed: its model gets no ten-minute wait',
          late.get('blind') and 'maintenance' in (r4.get('words') or '') and not (u and u.get('ok')) and other not in demand._read()['failed']
          and ids() == [B, B + ':2'], (r4, u, demand._read()['failed'], here))

        fresh()
        demand.put('proj-n7', other, 3, rid='n7', pid=me)
        def omitted_after_maintenance(**k):
            if k.get('force') and late.get('swap'):
                if not late.get('m7'): late['m7'] = True; maint.announce(start=time.time(), minutes=10, why='deploy'); return list(here)
                late['omitted'] = late.get('omitted', 0) + 1
                return [r for r in here if r['id'] not in (B, B + ':2')]     # `lms ps` leaves out what LM Studio's API still lists
            return list(here)
        h.unload.reset_mock()
        try:
            with as_swap_waits(lambda: None), patch.object(llmshare, 'loaded', side_effect=lister(omitted_after_maintenance, lambda **k: True)), \
                 patch.object(llmshare, 'read_ok', return_value=True):
                demand.step()
        finally: maint.end()
        u, r7 = maint.last_use(), h.requests()['proj-n7']
        t("a switch whose two listings disagree, so it unloads nothing, is refused, not failed, once maintenance began: its model gets no ten-minute wait",
          late.get('omitted', 0) >= 4 and 'maintenance' in (r7.get('words') or '') and not (u and u.get('ok')) and other not in demand._read()['failed']
          and ids() == [B, B + ':2'] and not h.unload.called, (late.get('omitted'), r7, u, demand._read()['failed'], here))

        back_due([B, small], demand.BACK_TRIES - 1)
        def second_fails_then_blind(k, i, c, p):
            if i == B + ':2': late['blind'] = True; return False, 'engine refused'
            return h.loading(k, i, c, p)
        h.load.side_effect = second_fails_then_blind
        with patch.object(llmshare, 'loaded', side_effect=lister(lambda **k: list(here), lambda **k: not late.get('blind'))):
            demand.step(now=now0)
        sw = demand._read()['switched'] or {}
        h.load.side_effect = h.loading; late['blind'] = False
        demand.step(now=now0 + 30)
        t("a load-back try whose outcome LM Studio's listing could not tell counts until a listing tells: the next pass finds the family back, so it loads the rest",
          sw.get('unsure') is True and B in ids() and small in ids() and not demand._read()['switched'], (sw, here, demand._read()['switched']))

        back_due([B, small], demand.BACK_TRIES - 1)
        def first_fails_then_blind(k, i, c, p):
            late['blind'] = True; return False, 'engine refused'
        h.load.side_effect = first_fails_then_blind
        with patch.object(llmshare, 'loaded', side_effect=lister(lambda **k: list(here), lambda **k: not late.get('blind'))):
            demand.step(now=now0)
        h.load.side_effect = h.loading; late['blind'] = False
        out = demand.step(now=now0 + 30)
        t("...and one that loaded nothing keeps its count: after the last try loading back is given up",
          B not in ids() and small not in ids() and not demand._read()['switched'] and any('not loaded back' in w for w in out), (out, here))

        back_due([B, small], demand.BACK_TRIES - 1)
        h.load.side_effect = second_fails_then_blind
        with patch.object(llmshare, 'loaded', side_effect=lister(lambda **k: list(here), lambda **k: not late.get('blind'))):
            demand.step(now=now0)
        h.load.side_effect = h.loading; late['blind'] = False
        demand.put('proj-b6', B, 2, rid='b6', pid=me)
        demand.step(now=now0 + 30)
        sw6, r6 = demand._read()['switched'] or {}, h.requests()['proj-b6']
        t("...also when a request for that family came meanwhile: the first listing that shows the family back starts the count again",
          r6['state'] == 'ready' and sw6.get('unsure') is False and sw6.get('fails') == 1, (r6, sw6))

        back_due([B, small], demand.BACK_TRIES - 1)
        h.load.side_effect = second_fails_then_blind
        with patch.object(llmshare, 'loaded', side_effect=lister(lambda **k: list(here), lambda **k: not late.get('blind'))):
            demand.step(now=now0)
        h.load.side_effect = h.loading; late['blind'] = False
        demand.put('proj-b8', B, 2, rid='b8', pid=me)
        here[:] = [dict(x, state='LOADING') if x['id'] == B else x for x in here]   # LM Studio still lists the copy as loading
        demand.step(now=now0 + 30)
        still = dict(demand._read()['switched'] or {})
        here[:] = [dict(x, state='IDLE') if x['id'] == B else x for x in here]
        demand.step(now=now0 + 60)
        settled = dict(demand._read()['switched'] or {})
        demand.put('proj-b8', B, 0, rid='b8', pid=me)
        out = demand.step(now=now0 + 60 + demand.REVERT_AFTER + 5)
        t("...and a listing that shows the family still loading settles nothing: once it is loaded the count starts again, and the rest loads back",
          still.get('unsure') is True and still.get('fails') == demand.BACK_TRIES and settled.get('unsure') is False and settled.get('fails') == 1
          and small in ids(), (still, settled, out, here))

        as_loading = lambda: here.__setitem__(slice(None), [dict(x, state='LOADING') if x['id'] == B else x for x in here])
        as_loaded = lambda: here.__setitem__(slice(None), [dict(x, state='IDLE') if x['id'] == B else x for x in here])
        back_due([B, small], demand.BACK_TRIES - 1)
        h.load.side_effect = second_fails_then_blind
        with patch.object(llmshare, 'loaded', side_effect=lister(lambda **k: list(here), lambda **k: not late.get('blind'))):
            demand.step(now=now0)
        h.load.side_effect = h.loading; late['blind'] = False
        as_loading()                                     # no request for the family: the load-back decides on its own
        out1 = demand.step(now=now0 + 30)
        mid = dict(demand._read()['switched'] or {})
        as_loaded()
        demand.step(now=now0 + 60)
        t("a load-back whose last try LM Studio's listing could not tell, while it lists the family as loading, is not given up: once the family is loaded the rest loads back",
          mid.get('unsure') is True and mid.get('fails') == demand.BACK_TRIES and 'loading' in (mid.get('words') or '')
          and not any('not loaded back' in w for w in out1) and small in ids() and not demand._read()['switched'], (mid, out1, here))

        back_due([B, small], 2)
        h.load.side_effect = second_fails_then_blind
        with patch.object(llmshare, 'loaded', side_effect=lister(lambda **k: list(here), lambda **k: not late.get('blind'))):
            demand.step(now=now0)
        h.load.side_effect = h.loading; late['blind'] = False; h.load.reset_mock(); h.unload.reset_mock()
        as_loading()
        demand.step(now=now0 + demand.FAILED_WAIT + 30)  # past the ten-minute wait of the family's failed try
        mid = dict(demand._read()['switched'] or {})
        t("...nor tried again once its ten-minute wait is over while LM Studio still lists the family as loading",
          not h.load.called and not h.unload.called and mid.get('unsure') is True and 'loading' in (mid.get('words') or ''),
          (h.load.call_args_list, h.unload.call_args_list, mid, here))

        back_due([B, small], demand.BACK_TRIES - 1)
        def fails_while_loading(k, i, c, p):
            here.append(h.as_loaded(i, c, p, k, state='LOADING')); return False, 'timed out waiting for the load'
        h.load.side_effect = fails_while_loading
        demand.step(now=now0)
        sw = dict(demand._read()['switched'] or {})
        h.load.side_effect = h.loading
        as_loaded()
        demand.step(now=now0 + 30)
        t("a load-back try whose load failed while LM Studio's listing, read right after, shows the family still loading counts until a listing tells: once it is loaded the rest loads back",
          sw.get('unsure') is True and sw.get('fails') == demand.BACK_TRIES and small in ids() and not demand._read()['switched'], (sw, here))

        back_due([B, small, h.big], demand.BACK_TRIES - 1)
        here[:] = [h.as_loaded(B), h.as_loaded(B + ':2')]                          # the family is back: the others load beside it
        def said_failed_but_loaded(k, i, c, p):
            if i == small: h.loading(k, i, c, p); return False, 'timed out waiting for the load'
            return False, 'engine refused'
        h.load.side_effect = said_failed_but_loaded
        demand.step(now=now0)
        sw, failed = dict(demand._read()['switched'] or {}), dict(demand._read()['failed'])
        h.load.side_effect = h.loading
        demand.step(now=now0 + 30)
        t("a load-back try that LM Studio's listing shows loaded one model, though its load said it failed, and failed another starts the count again: "
          "the other waits for its next try, and the loaded one is not recorded as a failure",
          sw.get('fails') == 1 and sw.get('left') == [h.big] and small not in failed and h.big in failed
          and (demand._read()['switched'] or {}).get('left') == [h.big], (sw, failed, demand._read()['switched'], here))

        def switched_due(fails_):
            """Two minutes and more after the requests' switch ended: B loaded again, the requests' model still beside it."""
            fresh(h.as_loaded(B), h.as_loaded(B + ':2'), h.as_loaded(other, 8192, 2))
            with demand._record(now0) as rec:
                rec['switched'] = dict(model=other, before=[B], loads={B: [B, 4096, 4]}, at=now0 - 600, wanted=now0 - 600,
                                       phase='switched', left=[], words='', fails=fails_)
        unloads_of = lambda model: sum(1 for c in h.unload.call_args_list if llmshare.family(c.args[0]) == model)
        stays = lambda ident: (False, 'unload refused') if llmshare.family(ident) == other else unloading(ident)
        families = lambda: [llmshare.family(i) for i in ids()]
        switched_due(0)
        h.unload.reset_mock(); h.unload.side_effect = stays
        demand.step(now=now0)
        sw, tried = dict(demand._read()['switched'] or {}), unloads_of(other)
        demand.step(now=now0 + demand.FAILED_WAIT + 30)
        t("a switch back that leaves the requests' model loaded is a failed try: once its ten-minute wait is over it is tried again",
          tried >= 1 and unloads_of(other) > tried and sw.get('unload') is True and sw.get('fails') == 1 and other in families(),
          (h.unload.call_args_list, sw, here))

        switched_due(demand.BACK_TRIES - 1)
        h.unload.side_effect = stays
        out = demand.step(now=now0)
        t("...and after the last such try loading back is given up, saying which model stays loaded",
          not demand._read()['switched'] and any('not unloaded' in w and other in w for w in out), (out, demand._read()['switched']))

        fresh()
        demand.put('proj-x6', other, 3, rid='x6', pid=me)
        def loaded_then_failed(*a, **k):
            ident = a[1] if len(a) > 1 else k.get('ident')
            if ident == other: real_use(*a, **k); return 1, 'not answering after the load'
            if ident == B: h.loading(B, B, 4096, 4); h.loading(B, B + ':2', 4096, 4); return 1, f'could not unload {other}'
            return real_use(*a, **k)
        with patch.object(models, 'use', side_effect=loaded_then_failed): demand.step()
        sw = dict(demand._read()['switched'] or {})
        demand.put('proj-x6', other, 0, rid='x6', pid=me)
        demand.step(now=later(demand.REVERT_AFTER + demand.FAILED_WAIT + 5))
        t("a failed switch that leaves the requests' model loaded beside what it loaded back keeps it to unload: once the requests end, the switch back unloads it",
          sw.get('unload') is True and other not in families() and B in ids(), (sw, here))

        back_due([B, small], 0)
        here[:] = [h.as_loaded(B), h.as_loaded(B + ':2')]
        h.load.side_effect = lambda k, i, c, p: (True, 'ok') if i == small else h.loading(k, i, c, p)   # said loaded, gone from the listing
        demand.step(now=now0)
        sw, failed = dict(demand._read()['switched'] or {}), dict(demand._read()['failed'])
        h.load.side_effect = h.loading; h.load.reset_mock()
        demand.step(now=now0 + 30)
        t("a load-back try whose load said it loaded a model LM Studio's listing then does not show is a failed try: it waits its ten minutes, not a pass",
          sw.get('fails') == 1 and small in failed and not h.load.called, (sw, failed, h.load.call_args_list))

        back_due([B, small, h.big], 0)
        here[:] = [h.as_loaded(B), h.as_loaded(B + ':2')]
        def small_loading_big_fails(k, i, c, p):
            if i == small: here.append(h.as_loaded(i, c, p, k, state='LOADING')); return False, 'timed out waiting for the load'
            return False, 'engine refused'
        h.load.side_effect = small_loading_big_fails
        demand.step(now=now0)
        h.load.side_effect = h.loading
        here[:] = [dict(x, state='IDLE') if x['id'] == small else x for x in here]   # it finished loading
        demand.step(now=now0 + 30)
        cleared = small not in demand._read()['failed']
        here[:] = [x for x in here if x['id'] != small]                              # and is gone again
        demand.step(now=now0 + 60)
        t("a model a failed load-back try left loading is no longer a failure once LM Studio lists it loaded: gone again, it loads back at once",
          cleared and small in ids(), (demand._read(), here))

        back_due([B, small], 0)
        here[:] = []
        def back_but_failed(*a, **k):
            out = real_use(*a, **k)
            return (1, 'the listing disagreed') if (a[1] if len(a) > 1 else k.get('ident')) == B else out
        with patch.object(models, 'use', side_effect=back_but_failed): demand.step(now=now0)
        cleared = B not in demand._read()['failed']
        here[:] = [x for x in here if llmshare.family(x['id']) != B]                # the family is gone again
        demand.step(now=now0 + 30)
        t("...and so is the first model, when LM Studio lists it back though its switch said it failed",
          cleared and B in ids(), (demand._read(), here))

        fresh(h.as_loaded(B), h.as_loaded(B + ':2'), h.as_loaded(small, 4096, 1))
        demand.put('proj-g9', other, 3, rid='g9', pid=me)
        h.load.side_effect = fails(other)
        def back_then_small_loading(*a, **k):
            out = real_use(*a, **k)
            if (a[1] if len(a) > 1 else k.get('ident')) == B and not late.get('g9'):
                late['g9'] = True; here.append(h.as_loaded(small, 4096, 1, state='LOADING'))   # a load of it began meanwhile
            return out
        with patch.object(models, 'use', side_effect=back_then_small_loading): demand.step()
        t("a failed switch loads back nothing LM Studio lists as loading: the load under way is left to finish",
          late.get('g9') and not [c for c in h.load.call_args_list if small in c.args[:2]], (h.load.call_args_list, here))

        real_switch = models.switch_to
        blind = lambda: (patch.object(llmshare, 'loaded', side_effect=lister(lambda **k: [] if late.get('blind') else list(here),
                                                                             lambda **k: not late.get('blind'))),
                         patch.object(llmshare, 'read_ok', side_effect=lambda: not late.get('blind')))
        switched_due(0)
        h.unload.reset_mock(); h.unload.side_effect = stays
        def switch_then_blind(*a, **k):
            out = real_switch(*a, **k); late['blind'] = True; return out
        l1, l2 = blind()
        with patch.object(models, 'switch_to', side_effect=switch_then_blind), l1, l2: demand.step(now=now0)
        late['blind'] = False; tried = unloads_of(other)
        demand.step(now=now0 + demand.FAILED_WAIT + 30)
        sw = dict(demand._read()['switched'] or {})
        t("a switch back whose unload failed while LM Studio's listing could not be read keeps the requests' model to unload: "
          "once its ten-minute wait is over it is tried again",
          tried >= 1 and unloads_of(other) > tried and sw.get('unload') is True and other in families(), (h.unload.call_args_list, sw, here))

        fresh(h.as_loaded(B), h.as_loaded(B + ':2'), h.as_loaded(other, 8192, 2))
        with demand._record(now0) as rec:
            rec['switched'] = dict(model=other, before=[B, small], loads={B: [B, 4096, 4], small: [small, 4096, 1]}, at=now0 - 600,
                                   wanted=now0 - 600, phase='switched', left=[small], words='', fails=0)
        h.unload.side_effect = stays
        demand.step(now=now0)
        h.unload.side_effect = unloading
        here[:] = [x for x in here if llmshare.family(x['id']) != other]           # its unload finished late
        demand.step(now=now0 + 30)
        t("a switch back whose unload of the requests' model finishes after it failed still loads back the rest: "
          "the model gone is not read as a switch made by other means",
          small in ids(), (demand._read(), here))

        back_due([B, small], 0)
        def back_then_gone(*a, **k):
            out = real_switch(*a, **k)
            here[:] = [x for x in here if llmshare.family(x['id']) != B]
            return out
        with patch.object(models, 'switch_to', side_effect=back_then_gone): demand.step(now=now0)
        h.load.reset_mock()
        demand.step(now=now0 + 30)
        failed = dict(demand._read()['failed'])
        t("a load-back whose switch said it loaded the first model that LM Studio's listing then does not show is a failed try: "
          "it waits its ten minutes, not a pass",
          B in failed and not [c for c in h.load.call_args_list if llmshare.family(c.args[1]) == B], (failed, h.load.call_args_list))

        back_due([B, small], 0)
        here[:] = [h.as_loaded(B), h.as_loaded(B + ':2')]
        def said_then_blind(k, i, c, p):
            late['blind'] = True; return True, 'ok'                                # said loaded; LM Studio never lists it
        h.load.side_effect = said_then_blind
        l1, l2 = blind()
        with l1, l2: demand.step(now=now0)
        late['blind'] = False; h.load.side_effect = h.loading; h.load.reset_mock()
        demand.step(now=now0 + 30)
        failed = dict(demand._read()['failed'])
        t("...and so is a model its load said loaded while the listing right after could not be read: the next listing settles it",
          small in failed and not h.load.called, (failed, h.load.call_args_list))

        back_due([B, small], 0)
        here[:] = [h.as_loaded(B), h.as_loaded(B + ':2'), h.as_loaded(small, 4096, 1)]
        with demand._record(now0) as rec:
            rec['failed'][small] = dict(at=now0, words='engine refused', opts=[small, 2048, 1])   # a request's, with other options
        demand.step(now=now0)
        t("a model back with the options it had before keeps the failure of a request for it with other options",
          small in demand._read()['failed'], demand._read())

        fresh(h.as_loaded(B), h.as_loaded(B + ':2'))
        demand.put('proj-l9', other, 3, rid='l9', pid=me)
        def other_fails_small_loading(k, i, c, p):
            if i == other: here.append(h.as_loaded(small, 4096, 1, state='LOADING')); return False, 'engine refused'
            return h.loading(k, i, c, p)
        h.load.side_effect = other_fails_small_loading
        h.unload.reset_mock()
        demand.step()
        t("a failed switch loads back nothing over a model LM Studio lists as loading: what was there loads back on a later pass",
          not [c for c in h.unload.call_args_list if llmshare.family(c.args[0]) == small], (h.unload.call_args_list, here))
        demand.put('proj-l9', other, 0, rid='l9', pid=me)

        fresh()
        demand.put('proj-u5', other, 2, why='queued \ud800 work', rid='u5', pid=me)
        why = h.requests()['proj-u5'].get('why') or ''
        t("a switch request's words keep no lone surrogate, so every screen can print them",
          'queued' in why and '\ud800' not in why and llmshare.clean('a\ud800b\udfffc') == 'a�b�c'
          and llmshare.tidy('a\udfffb', 9) == 'a�b' and bool(why.encode('utf-8')), ascii(why))


def switch_request_client(box):
    """The client (llmshare.SwitchRequest) against a gateway that takes a connection and never answers, or answers in part."""
    def server(answer):
        srv = socket.socket(); srv.bind(('127.0.0.1', 0)); srv.listen(8)
        def serve():
            while True:
                try: c, _ = srv.accept()
                except OSError: return
                threading.Thread(target=answer, args=(c,), daemon=True).start()
        threading.Thread(target=serve, daemon=True).start()
        return srv, f'http://127.0.0.1:{srv.getsockname()[1]}'
    def read_request(c):
        data = b''
        while b'\r\n\r\n' not in data:
            got = c.recv(65536)
            if not got: return
            data += got
        head, _, body = data.partition(b'\r\n\r\n')
        n = re.search(rb'(?i)content-length:\s*(\d+)', head)
        while n and len(body) < int(n.group(1)):
            got = c.recv(65536)
            if not got: return
            body += got
    held = []
    srv, url = server(held.append)
    with patch.object(llmshare, 'HUB', url):
        sr = llmshare.SwitchRequest('music', 'test/other', 2); sr.state = 'waiting'
        began = time.time(); got = sr.wait(timeout=1, poll=0.2); took = time.time() - began
    srv.close()
    for c in held: c.close()
    t('a wait ends near its timeout when the gateway takes the connection and never answers; the state stays as last answered',
      got is False and took < 3 and sr.state == 'waiting', (got, round(took, 1), sr.state))
    for status, want in (('200 OK', 'unanswered'), ('404 Not Found', 'refused')):
        def cut(c, status=status):
            read_request(c)
            c.sendall(f'HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{{"state": "re'.encode())
            c.shutdown(socket.SHUT_WR); c.close()
        srv, url = server(cut)
        with patch.object(llmshare, 'HUB', url):
            try: got = llmshare.SwitchRequest('music', 'test/other', 2).send()
            except Exception as e: got = e
        srv.close()
        t(f'an answer cut short ({status}) raises nothing: {want}', got == want, got)
    def answers_late(c):
        read_request(c); time.sleep(0.4)
        body = b'{"state": "ready", "words": ""}'
        try: c.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n' % len(body) + body)
        except OSError: pass
        c.close()
    srv, url = server(answers_late)
    with patch.object(llmshare, 'HUB', url):
        sr = llmshare.SwitchRequest('music', 'test/other', 2); sr.state = 'waiting'
        got = sr.wait(timeout=0.3, poll=0.1)
    srv.close()
    t('a wait never runs past its timeout: an answer that comes after it is not waited for', got is False, got)
    bodies = []
    def slow_and_noted(c):
        data = b''
        while b'\r\n\r\n' not in data:
            got = c.recv(65536)
            if not got: return
            data += got
        head, _, body = data.partition(b'\r\n\r\n')
        n = int(re.search(rb'(?i)content-length:\s*(\d+)', head).group(1))
        while len(body) < n: body += c.recv(65536)
        bodies.append(json.loads(body)); time.sleep(0.3)
        out = b'{"state": "waiting", "words": ""}'
        try: c.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n' % len(out) + out)
        except OSError: pass
        c.close()
    srv, url = server(slow_and_noted)
    with patch.object(llmshare, 'HUB', url):
        sr = llmshare.SwitchRequest('music', 'test/other', 2)
        asking = threading.Thread(target=sr.send); asking.start(); time.sleep(0.1)
        sr.send(0, timeout=0); asking.join()
    srv.close()
    t('a withdrawal goes out also when an ask is under way and no time is given: once that ask ends',
      any(b.get('queued') == 0 for b in bodies), bodies)
    said = iter([b'waiting'] + [b'ready'] * 20)
    def answers_in_turn(c):
        read_request(c)
        body = b'{"state": "%s", "words": ""}' % next(said)
        c.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n' % len(body) + body); c.close()
    srv, url = server(answers_in_turn)
    with patch.object(llmshare, 'HUB', url):
        sr = llmshare.SwitchRequest('music', 'test/other', 2); sr.send()
        got = [sr.wait(timeout=0.3, poll=0.3) for _ in range(4)]
    srv.close()
    t('waits no longer than their poll still ask, once the last ask is that old: the model is seen loaded', got[-1] is True, got)
    bodies.clear()
    srv, url = server(slow_and_noted)
    with patch.object(llmshare, 'HUB', url), patch.object(llmshare, 'WITHDRAW_WAIT', 0.05, create=True):
        sr = llmshare.SwitchRequest('music', 'test/other', 2)
        sr._lock.acquire()                               # an ask under way that outlasts a withdrawal's wait
        sr.send(0, timeout=0)
        sr._lock.release()
        sr.send()                                        # the next renewal
    srv.close()
    t('a withdrawal that cannot wait out an ask under way is not lost: the next renewal withdraws the request, never renews it',
      [b.get('queued') for b in bodies] == [0] and sr.queued == 0, (bodies, sr.queued))


def own_listing():
    """A decision on LM Studio's listing goes by whether its own read answered whole, whatever another thread's read
    leaves behind as the caller looks (read_ok() is the process's last read: in the gateway, often another thread's)."""
    from localmodels import batches
    saved, real, me, reads, landed = dict(llmshare._ps), llmshare.loaded, threading.current_thread(), {}, []
    listed = dict(row(), variant='test-q4', bytes=2**30)
    def ps(): return reads['own' if threading.current_thread() is me else 'other']
    def loaded(*a, **k):
        """The real listing, and another thread's forced read landing just after it, before its caller decides."""
        got = real(*a, **k)
        other = threading.Thread(target=real, kwargs=dict(fresh=True, force=True)); other.start(); other.join(5)
        landed.append(not other.is_alive() and llmshare._ps['ok'] is reads['other'][1])
        return got
    def reset(own_ok):
        llmshare._ps.clear(); llmshare._ps.update(at=0.0, rows=[dict(listed)], ok=True, good_at=time.time() - 100, tried=0.0)
        whole, failed = ([dict(listed)], True), ([], False)
        reads.update(own=whole if own_ok else failed, other=failed if own_ok else whole)
    def outcome(fn):
        try: return fn()
        except ValueError as e: return f'ValueError: {e}'
    cases = [('a swap check (rule 3)', lambda: llmshare.swap_blockers([B]), lambda g: any('lms ps failed' in w for w in g), lambda g: g == []),
             ('a load confirmed in the listing', lambda: models.load(B, B, 4096, 4), lambda g: g[0] is False and 'not confirmed' in g[1],
              lambda g: g == (True, 'loaded')),
             ('the instances an unload is checked against', models._listed, lambda g: g is None, lambda g: g == {B}),
             ('the switch catalog', models.catalog, lambda g: 'error' in g, lambda g: g == dict(models=[], off=False, peers=[])),
             ('a batch pinned to a loaded model', lambda: batches.model_info(None, set()), lambda g: 'no chat model loaded' in str(g),
              lambda g: isinstance(g, tuple) and g[0] == B and g[2] == 4096),
             ('a model switch', lambda: models.use(B, context=4096, parallel=4, wait=0), lambda g: g[0] == 3 and 'did not say' in g[1], None)]
    fams = {B: dict(key=B, copies=1, context=4096, parallel=4, recycle=False)}
    with patch.object(llmshare, 'loaded', side_effect=loaded), patch.object(llmshare, '_lms_ps', side_effect=ps), \
         patch.object(llmshare, '_publish_listing'), patch.object(llmshare, '_adopt'), patch.object(llmshare, 'api_models', return_value=None), \
         patch.object(llmshare, 'settings', return_value=dict(families=fams)), patch.object(llmshare, 'leases', return_value=[]), \
         patch.object(llmshare, 'busy_slots', return_value={}), patch.object(models, '_lms', return_value=(True, 'loaded')), \
         patch.object(models, 'downloaded', return_value=[]), patch.object(models, 'unload', return_value=(False, 'test')), \
         patch.object(models.crashes, 'loaded_now'), patch.object(models.crashes, 'load_ok'), patch.object(batches.peers, 'view', return_value=[]):
        for name, call, refused, went in cases:
            reset(own_ok=False); landed.clear(); unread = outcome(call)
            t(f"{name}: its own listing read failed, so it does not decide on the last one, though another thread's read answered whole just after",
              refused(unread) and landed and all(landed), (unread, landed))
            if went is None: continue
            reset(own_ok=True); landed.clear(); whole = outcome(call)
            t(f"{name}: its own listing read whole, so it goes ahead, though another thread's read failed just after",
              went(whole) and landed and all(landed), (whole, landed))
    llmshare._ps.clear(); llmshare._ps.update(saved)


def main():
    box = tempfile.mkdtemp(prefix='localmodels-mutationtest-')
    try:
        run(box); switching(box); switch_requests(box); switch_request_review(box); switch_request_races(box)
        switch_request_hazards(box); switch_request_fences(box); switch_request_client(box); own_listing()
    finally: shutil.rmtree(box, ignore_errors=True)
    print(f'{sum(ok)} of {len(ok)} ok')
    return 0 if all(ok) else 1


if __name__ == '__main__':
    sys.exit(main())
