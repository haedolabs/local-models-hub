#!/usr/bin/env python3
"""Model-mutation failure rules: ambiguous unloads, verified loads, parameter drift, and concurrent off/on."""
import io, json, os, shutil, sys, tempfile, threading, time, urllib.error
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _sandbox  # noqa: E402
from localmodels import llmshare, maint, models  # noqa: E402

B = 'test/family'
ok = []


def t(name, good, note=''):
    ok.append(bool(good)); print(f"  {'ok  ' if good else 'FAIL'} {name}" + (f': {note}' if note else ''))


def row(ident=B, context=4096, parallel=4):
    return dict(id=ident, key=B, state='IDLE', size='1 GB', context=context, parallel=parallel)


def run(box):
    fams = {B: dict(key=B, copies=1, context=4096, parallel=4, recycle=False)}
    sibling, other = B + ':2', 'test/embedding'
    crashes = models.crashes
    with crashes._state() as st:
        st['stalled'] = {B: dict(why='silent'), other: dict(why='silent')}
    with patch.object(llmshare, 'settings', return_value=dict(families=fams)), \
         patch.object(llmshare, 'loaded', return_value=[row(sibling), row()]), patch.object(llmshare, 'read_ok', return_value=True), \
         patch.object(models, 'unload') as unload, patch.object(models, 'load') as load, patch.object(models, 'ensure_server', return_value=True):
        code, words = models.use(B)
        t('use refuses a listed stalled target before touching its older sibling', code == 3 and 'stall' in words
          and not unload.called and not load.called and crashes.stalled_copies() == {B, other}, words)
        with crashes._state() as st: del st['stalled'][B]
        with patch.object(llmshare, 'loaded', return_value=[row()]):
            code, words = models.use(B)
        t('an ordinary swap preserves an unrelated stall', code == 0 and crashes.stalled_copies() == {other}, words)
        def newly_stalled():
            with crashes._state() as st: st['stalled'][B] = dict(why='silent')
            return True
        with patch.object(llmshare, 'loaded', return_value=[row()]), patch.object(models, 'ensure_server', side_effect=newly_stalled):
            code, words = models.use(B)
        t('a stall detected during verification survives the swap', code == 3 and crashes.stalled_copies() == {B, other}, words)
        with patch.object(llmshare, 'leases', return_value=[dict(models=[sibling], pid=1, project='lease-holder', kind='batch')]):
            code, words = models.use(B)
        t('a lease on the older sibling refuses the swap without unloading anything',
          code == 3 and 'lease-holder' in words and not unload.called, words)
        with crashes._state() as st: del st['stalled'][B]
        with patch.object(llmshare, 'settings', return_value=dict(families={B: dict(fams[B], copies=2)})), \
             patch.object(llmshare, 'loaded', return_value=[row(sibling), row(context=2048)]):
            code, words = models.use(B)
        t('a parameter change refuses a bare-key unload that would take the healthy sibling',
          code == 3 and sibling in words and not unload.called, words)

    pending = dict(models=[other], state='loading again', crashed=time.time())
    with crashes._state() as st:
        st.update(down={other: pending}, seen={other: dict(key=other, loaded=False), B: dict(loaded=True)})
    prior = crashes._read(fresh=True)
    with patch.object(llmshare, 'loaded', return_value=[]) as listing, patch.object(llmshare, 'read_ok', return_value=True):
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
         patch.object(llmshare, 'loaded', return_value=[row()]), patch.object(llmshare, 'read_ok', return_value=True):
        want, drop = models.plan(B, 4096, 8)
        t('a parallel-only change plans a reload of the already loaded instance', want == [B] and drop == [B], (want, drop))

    with patch.object(models, '_lms', return_value=(True, 'ok')), \
         patch.object(llmshare, 'settings', return_value=dict(families=fams)), \
         patch.object(llmshare, 'loaded', return_value=[]), patch.object(llmshare, 'read_ok', return_value=True), \
         patch.object(models.crashes, 'loaded_now') as marked:
        good, words = models.load(B, B, 4096, 4)
        t('exit zero without the exact instance in a fresh listing is failure, not recovery', not good and 'not confirmed' in words and not marked.called, words)

    with patch.object(models, '_lms', return_value=(True, 'ok')), \
         patch.object(llmshare, 'settings', return_value=dict(families=fams)), \
         patch.object(llmshare, 'loaded', return_value=[row(parallel=2)]), patch.object(llmshare, 'read_ok', return_value=True):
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

    with patch.object(llmshare, 'loaded', return_value=[]), patch.object(models, '_load_back', side_effect=restore):
        first = threading.Thread(target=models.switch_on); first.start()
        assert entered.wait(5)
        second = threading.Thread(target=models.switch_on); second.start()
        time.sleep(0.1); release.set(); first.join(5); second.join(5)
    t('two concurrent switch-on calls produce one restore, never overlapping model loads',
      len(calls) == 1 and most[0] == 1 and maint.switched_off() is None, (len(calls), most[0]))

    off = maint.switch_off([])
    with patch.object(llmshare, 'settings', return_value=dict(families=fams)), patch.object(llmshare, 'loaded', return_value=[]), \
         patch.object(models, 'ensure_server'), patch.object(models, 'load', return_value=(True, 'loaded')) as load:
        models.switch_on()
        t('switch-on preserves an explicitly empty pre-switch listing', not load.called and maint.switched_off() is None)
    with patch.object(models, 'server_up', return_value=True), patch.object(models, '_listed', return_value={B}), \
         patch.object(models, 'unload_exactly', return_value=(True, '', [B])) as unload, patch.object(models.crashes, 'switched_off') as cancel:
        models.off_pass(off)
        t('a delayed off pass cannot unload or cancel recovery after switch-on', not unload.called and not cancel.called)

    with patch.object(llmshare, 'loaded', return_value=[]), patch.object(llmshare, 'read_ok', return_value=False), \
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
    with patch.object(llmshare, 'loaded', return_value=[]), patch.object(models, '_load_back', return_value=[f'{B}: reload after switch-off failed: test']):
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
    with patch.object(llmshare, 'settings', return_value=conf), patch.object(llmshare, 'loaded', side_effect=lambda *a, **k: list(here)), \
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


def main():
    box = tempfile.mkdtemp(prefix='localmodels-mutationtest-')
    try: run(box); switching(box)
    finally: shutil.rmtree(box, ignore_errors=True)
    print(f'{sum(ok)} of {len(ok)} ok')
    return 0 if all(ok) else 1


if __name__ == '__main__':
    sys.exit(main())
