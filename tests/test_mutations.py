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


def main():
    box = tempfile.mkdtemp(prefix='localmodels-mutationtest-')
    try: run(box)
    finally: shutil.rmtree(box, ignore_errors=True)
    print(f'{sum(ok)} of {len(ok)} ok')
    return 0 if all(ok) else 1


if __name__ == '__main__':
    sys.exit(main())
