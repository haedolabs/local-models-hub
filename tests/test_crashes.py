#!/usr/bin/env python3
"""The crash rules (localmodels/crashes.py, models.keep, the door's hold), tested in a sandbox: LM Studio's own log lines
from an engine crash built in, a pretend LM Studio, the hub's records in a temporary folder. It never loads or unloads a model and
never touches the hub's real records. `localmodels check` runs it; so can you: python3 tests/test_crashes.py
"""
import http.server, json, os, shutil, sys, tempfile, threading, time, urllib.error, urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _sandbox  # noqa: E402  (first: the state folder, port, LM Studio and lms point into a temporary folder)
from localmodels import crashes, gateway, llmshare, models

# LM Studio's log around an engine crash (trimmed), then a load of the model and, from an earlier day, an unload
CRASH_LOG = """[2026-11-07 04:14:59][DEBUG][model_kit][ERROR]: Encountered fatal exception in the backend generation thread: Traceback (most recent call last):
  File "/Users/x/.lmstudio/extensions/backends/vendor/_amphibian/app-mlx-generate-mac26-arm64@41/lib/python3.11/site-packages/mlx_engine/model_kit/batched_vision/batch_generator.py", line 488, in _step
    mx.async_eval(*eval_targets)
RuntimeError: [metal::malloc] Resource limit (499000) exceeded.
[2026-11-07 04:14:59][DEBUG] Fatal Python error: Segmentation fault
""" + """[2026-11-07 04:15:00][ERROR][qwen/qwen3.6-35b-a3b] Error: Channel Error
    at _0x39cfde.chatCompletionSync (/Applications/LM Studio.app/Contents/Resources/app/.webpack/main/index.js:1129:10808)
- Caused By: Error: The model has crashed without additional information. (Exit code: null)
    at _0x4eb4f4.clientPortOnCloseErrorFactory (/Applications/LM Studio.app/Contents/Resources/app/.webpack/main/index.js:273:1711)
""" * 4 + """[2026-11-07 04:15:00][DEBUG] Exception: Encountered fatal exception in the backend generation thread: Traceback (most recent call last):
    mx.async_eval(*eval_targets)
RuntimeError: [metal::malloc] Resource limit (499000) exceeded.
Fatal Python error: Segmentation fault
""" + """[2026-11-07 04:15:01][ERROR][qwen/qwen3.6-35b-a3b:2] Error: Channel Error
    at _0x39cfde.chatCompletionSync (/Applications/LM Studio.app/Contents/Resources/app/.webpack/main/index.js:1129:10808)
- Caused By: Error: The model has crashed without additional information. (Exit code: null)
""" * 4 + """[2026-11-07 09:51:50][INFO][LMSAuthenticator][Client=lms-cli][Endpoint=loadModel] Loading model: qwen/qwen3.6-35b-a3b
[2026-11-07 09:51:58][INFO][LMSAuthenticator][Client=lms-cli][Endpoint=loadModel] Loading model: qwen/qwen3.6-35b-a3b
"""
UNLOAD = """[2026-11-06 00:27:57][INFO][LMSAuthenticator][Client=lms-cli][Endpoint=unloadModel] Unloading model: qwen/qwen3.6-35b-a3b
[2026-11-06 00:27:57][ERROR][qwen/qwen3.6-35b-a3b] Error: Channel Error
- Caused By: ExplicitModelUnloadError: Model unloaded.
"""
# LM Studio's log of the engine out of memory (trimmed, paths shortened): two requests in flight on copy 2
OOM_ERROR = 'RuntimeError: [METAL] Command buffer execution failed: Insufficient Memory (00000008:kIOGPUCommandBufferCallbackErrorOutOfMemory).'
OOM_LOG = """[2026-11-08 17:30:37][DEBUG][model_kit][ERROR]: Encountered fatal exception in the backend generation thread: Traceback (most recent call last):
  File "/Users/x/.lmstudio/extensions/backends/vendor/_amphibian/app-mlx-generate-mac26-arm64@41/lib/python3.11/site-packages/mlx_engine/model_kit/batched_vision/batch_generator.py", line 488, in _step
    mx.async_eval(*eval_targets)
""" + OOM_ERROR + """
[2026-11-08 17:30:37][DEBUG] Fatal Python error: Segmentation fault
[2026-11-08 17:30:37][DEBUG][coordinator][INFO]: Prompt cache restore: cached_tokens=8960 uncached_tokens=1097 lifetime_efficiency=22.00%
""" + """[2026-11-08 17:30:37][ERROR][qwen/qwen3.6-35b-a3b:2] Error: Channel Error
    at _0x39cfde.chatCompletionSync (/Applications/LM Studio.app/Contents/Resources/app/.webpack/main/index.js:1129:10808)
- Caused By: Error: The model has crashed without additional information. (Exit code: null)
""" * 2
B, C2 = 'qwen/qwen3.6-35b-a3b', 'qwen/qwen3.6-35b-a3b:2'
ok = []


def t(name, good, note=''):
    ok.append(bool(good)); print(f"  {'ok  ' if good else 'FAIL'} {name}" + (f': {note}' if note else ''))


def main():
    box = tempfile.mkdtemp(prefix='localmodels-crashtest-')
    try: run(box)
    finally: shutil.rmtree(box, ignore_errors=True)
    t('no hub path points into the live state folder (tests/_sandbox.py)', not _sandbox.stray(), _sandbox.stray())
    print(f'{sum(ok)} of {len(ok)} ok')
    return 0 if all(ok) else 1


def run(box):
    llmshare.use_state(box)                                   # every shared path, every module's: never this Mac's live state
    crashes.LOGS = os.path.join(box, 'logs')                  # (the repo's default settings apply: there is no models.json in the box)
    os.makedirs(os.path.join(crashes.LOGS, '2026-11'))
    llmshare.api_models, llmshare.read_ok, llmshare.busy_slots = (lambda timeout=3: None), (lambda: True), (lambda: {})   # no real LM Studio in the sandbox
    llmshare.settings = lambda: dict(families={B: dict(key=B, copies=2, context=65536, parallel=4, recycle=False)}, batch_at_once=8, headroom_gb=8)
    models.ensure_server, crashes.MISS = (lambda: True), 0
    at = lambda s: time.mktime(time.strptime('2026-11-07 ' + s, '%Y-%m-%d %H:%M:%S'))
    with open(llmshare.REQUESTS, 'w') as f:                  # the 12 requests that failed at the crash
        for k in range(12): f.write(json.dumps(dict(at=at('04:15:00') + k * 2, project='proj', model=B, copy=C2 if k % 2 else B, status=400)) + '\n')
    YEARS = 3650

    print("LM Studio's log of a crash")
    c, events, fatal = crashes.parse((CRASH_LOG + UNLOAD).split('\n'), {})
    t('both copies crashed, nothing else', sorted({x['model'] for x in c}) == [B, C2] and len(c) == 8, len(c))
    t("the engine's failure class and resource limit are kept", all(x['error'] == 'RuntimeError: Resource limit (499000)' for x in c), c[0]['error'])
    t("LM Studio's words are kept", all(x['cause'] == 'The model has crashed without additional information. (Exit code: null)' for x in c))
    t('an unload is not a crash', not any(x['at'] < at('00:00:00') for x in c))
    t('the loads and unloads are seen', [v for _, v, _ in events] == ['loadModel', 'loadModel', 'unloadModel'], events)
    c2, ev2, _ = crashes.parse(['[2026-11-07 11:53:02][INFO] Server started.'], {})
    t("a restart of LM Studio's server is seen", [v for _, v, _ in ev2] == ['serverStart'] and not c2, ev2)
    c3, _, fatal3 = crashes.parse(OOM_LOG.split('\n'), {})
    t('the engine out of memory under long contexts: both requests in flight recorded as a crash, with Metal\'s own words',
      len(c3) == 2 and {x['model'] for x in c3} == {C2} and all(x['error'] == 'RuntimeError: Insufficient Memory' for x in c3) and fatal3 and fatal3[1] == 'Segmentation fault',
      (len(c3), c3[0]['error'] if c3 else None, fatal3))
    said = {w: crashes.engine_failure(w) for w in (OOM_ERROR, 'RuntimeError: [metal::malloc] Resource limit (499000) exceeded.', 'Error: Channel Error',
                                                     'Encountered fatal exception in the backend generation thread', 'Fatal Python error: Segmentation fault')}
    t('one list of the engine\'s failure words, the most telling named first', list(said.values()) == ['Insufficient Memory', 'Resource limit (499000)', 'Channel Error', 'fatal exception', 'Segmentation fault'], said)
    t("...and none in LM Studio's refused load (its guardrail) or a bad request",
      crashes.engine_failure('Error: Model loading was stopped due to insufficient system resources.') is None
      and crashes.engine_failure("Invalid 'messages': must be an array") is None)

    print('scan: a crash from before the hub looked')
    open(os.path.join(crashes.LOGS, '2026-11', '2026-11-07.3.log'), 'w').write(CRASH_LOG)
    t('recorded once per copy', crashes.scan(YEARS) == 2)
    t('a second scan adds nothing', crashes.scan(YEARS) == 0)
    h = crashes.history(YEARS)
    t('one crash, both copies', len(h) == 1 and h[0]['which'] == 'both replicas', h and h[0]['which'])
    t('back at 09:51:50, 12 requests failed', h and h[0]['back'] == at('09:51:50') and h[0]['failed'] == 12, h and crashes.words(h[0]))

    print('the keeper')
    for f in (crashes.RECORD, crashes.STATE):
        if os.path.exists(f): os.remove(f)
    log = os.path.join(crashes.LOGS, '2026-11', '2026-11-07.4.log'); open(log, 'w').write('')
    row = lambda i: dict(id=i, key=B, state='IDLE', size='37.75 GB', context=65536, parallel=4)
    stamp = lambda dt=0: time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(time.time() + dt))
    def crash(ids, dt=0):                                    # LM Studio stamps the crash now (dt is only kept for the reader); a
        time.sleep(1.1)                                      # second passes first, so a crash after a reload is in a new life
        s = f'RuntimeError: [metal::malloc] Resource limit (499000) exceeded.\n[{stamp()}][DEBUG] Fatal Python error: Segmentation fault\n'
        for i in ids: s += f'[{stamp()}][ERROR][{i}] Error: Channel Error\n- Caused By: Error: The model has crashed without additional information. (Exit code: null)\n' * 2
        open(log, 'a').write(s)
    def hour_passes():
        with crashes._state() as st: st['reloads'] = {}
    done, free = [], [100.0]
    orig_gpu, default_gpu = models.gpu, (lambda: dict(limit_gb=96.0, set=True, total_gb=128.0, boot=True))
    models.load = lambda key, ident, context, parallel: (done.append((ident, context, parallel)), (True, 'ok'))[1]
    models.free_gb, models.gpu, models._lms = lambda: free[0], default_gpu, lambda *a, **k: (True, '')
    real = llmshare.loaded, llmshare.parallel_of
    llmshare.loaded = _sandbox.listing(lambda fresh=False, force=False: [row(i) for i, _, _ in done])
    with crashes._state() as st: st['logctx'] = {}
    fresh = lambda rows: crashes.watch(rows, listed_at=time.time() + 3)   # a listing taken after the crash just written

    t('a first look starts at the end of the log', crashes.watch([row(B), row(C2)]) == [])
    diagnostic = 'fixture text after the diagnostic'
    with open(log, 'a') as f:
        f.write(f'[{stamp()}][DEBUG] Fatal Python error: Segmentation fault {diagnostic}\n'
                f'RuntimeError: Channel Error {diagnostic}\n'
                f'[{stamp()}][ERROR][{B}] Error: Channel Error\n- Caused By: The model has crashed. {diagnostic}\n'
                f'[{stamp()}][ERROR][Server Error] Error: Channel Error\n- Caused By: The model has crashed.\n'
                f'[{stamp()}][ERROR][dispatcher] Error: Channel Error\n- Caused By: The model has crashed.\n')
    fresh([row(B), row(C2)])
    saved = crashes._read(fresh=True)
    t('only model instances are attributed crashes, and only diagnostic words reach persistent state',
      diagnostic not in json.dumps(saved) and diagnostic not in open(crashes.RECORD).read()
      and {r['model'] for r in crashes.records(1) if r['event'] == 'crash'} == {B}
      and not saved.get('down') and saved['logctx'].get('model') is None)
    with crashes._state() as st:
        st['down']['Server Error'] = dict(crashed=time.time(), state='left down', models=['Server Error'])
    fresh([row(B), row(C2)])
    t('an old non-model log tag cannot remain a family left down', 'Server Error' not in crashes._read(fresh=True)['down'])
    crashes._record(dict(event='crash', model=C2, family=B, cause='The model has crashed. ' + diagnostic,
                         error='RuntimeError: Channel Error ' + diagnostic))
    t('reading earlier crash records exposes only the recognized diagnostic', diagnostic not in json.dumps(crashes.history(1)))
    with crashes._state() as st: st['last'].clear()
    os.remove(crashes.RECORD)
    crash([B, C2], 0); jobs = fresh([])
    t('both copies crashed: load both again, as models.json says', jobs and jobs[0]['ids'] == [B, C2] and (jobs[0]['context'], jobs[0]['parallel']) == (65536, 4), jobs)
    t('meanwhile the door holds requests for it', crashes.reloading(B) and crashes.reloading(C2) and not crashes.reloading('other/model')
      and crashes.down_copies(B) == {B, C2})
    models._again(jobs[0], 8)
    t('both loaded again, and the hold ends', done == [(B, 65536, 4), (C2, 65536, 4)] and not crashes.reloading(B), done)
    t('the record says the hub did it', crashes.history(1)[0]['then'].startswith('reloaded by the instance manager'), crashes.history(1)[0]['then'])
    crashes.watch([row(B), row(C2)])

    crash([B, C2], 200); jobs = crashes.watch([row(B), row(C2)], listed_at=time.time() - 60)
    t('a crash newer than the listing in hand is neither closed as back nor acted on: the next listing decides',
      jobs == [] and crashes.reloading(B) and crashes.stale_down(time.time() - 60), jobs)
    jobs = fresh([])
    t('the next listing, without the copies: load them again', jobs and jobs[0]['ids'] == [B, C2], jobs)
    done.clear(); free[0] = 20.0
    models._again(jobs[0], 8)
    t('no room: it waits, and requests still wait', not done and crashes.reloading(B) and crashes._read(fresh=True)['down'][B]['state'] == 'waiting for room')
    free[0] = 100.0; models._again(fresh([])[0], 8); crashes.watch([row(B), row(C2)])
    t('room again: loaded', len(done) == 2 and not crashes.reloading(B))

    crash([C2], 260); jobs = fresh([row(B)])
    t('a second crash within two minutes of a reload is a new crash', jobs and jobs[0]['ids'] == [C2] and crashes.reloading(C2), jobs)
    done.clear(); models._again(jobs[0], 8); crashes.watch([row(B), row(C2)])

    crash([B, C2], 600); jobs = fresh([])
    t('a crash after 3 reloads within the hour: left down, no hold', jobs == [] and crashes._read(fresh=True)['down'][B]['state'] == 'left down' and not crashes.reloading(B)
      and crashes.left_down(B))
    t('the dash says how to load it by hand', 'localmodels use ' + B in crashes.down()[0]['words'], crashes.down()[0]['words'])
    hour_passes()
    with crashes._state() as st: st['down'][B]['retry_at'] = time.time() - 4000
    jobs = fresh([])
    t('an hour later the keeper tries once more', jobs and jobs[0]['ids'] == [B, C2] and crashes.reloading(B), jobs)
    crashes.swapped(B)
    t('localmodels use ends it', not crashes._read(fresh=True).get('down'))
    crashes.watch([row(B), row(C2)]); hour_passes()

    for ids in ([B], [B], [C2], [C2]):                            # the cap is per copy: two crashes of each within the hour
        crash(ids, 0); jobs = fresh([row(i) for i in (B, C2) if i not in ids]); done.clear(); models._again(jobs[0], 8); crashes.watch([row(B), row(C2)])
    st = crashes._read(fresh=True)
    t('two crashes of each copy within the hour: each loaded again (the cap counts one copy, not the family)',
      not st.get('down') and len(st['reloads'].get(C2) or []) == 2 and len(st['reloads'].get(B) or []) == 2, {k: len(v) for k, v in st.get('reloads', {}).items()})
    crash([C2], 0); jobs = fresh([row(B)]); done.clear(); models._again(jobs[0], 8); crashes.watch([row(B), row(C2)])
    crash([C2], 0); jobs = fresh([row(B)])
    t('a fourth crash of the same copy within the hour: left down (copy 1 keeps answering: the door routes to it)',
      jobs == [] and crashes._read(fresh=True)['down'][B]['state'] == 'left down' and 'one instance' in crashes._read(fresh=True)['down'][B]['why'], crashes._read(fresh=True)['down'].get(B, {}).get('why'))
    crashes.swapped(B); crashes.watch([row(B), row(C2)]); hour_passes()

    print('the keeper on a dedicated Mac (a family with load_at_start): a load waits for the GPU wired limit, not for free memory')
    shared = llmshare.settings
    dedicated = lambda: dict(families={B: dict(key=B, copies=2, context=65536, parallel=4, recycle=False, load_at_start=True)}, batch_at_once=8, headroom_gb=4)
    gpu = {'v': dict(limit_gb=96.0, set=True, total_gb=128.0, boot=True)}
    models.gpu = lambda: gpu['v']
    free[0] = 35.0
    t('a family on a shared Mac waits until its weights and headroom_gb are free',
      models.room_for(shared()['families'][B], 35.16, 4, rows=[]) == '35 GiB free, an instance needs 39 GiB incl. headroom', models.room_for(shared()['families'][B], 35.16, 4, rows=[]))
    t('...a dedicated one only until the GPU wired limit holds its weights and KV cache beside what is loaded',
      models.room_for(dedicated()['families'][B], 35.16, 4, rows=[]) is None
      and models.room_for(dedicated()['families'][B], 35.16, 4, rows=[row(B)]) is None, models.room_for(dedicated()['families'][B], 35.16, 4, rows=[row(B)]))
    gpu['v'] = dict(limit_gb=40.0, set=True, total_gb=48.0, boot=True)
    t('...and says so when it does not (a second replica beside the first on a 40 GiB limit)',
      models.room_for(dedicated()['families'][B], 35.16, 4, rows=[]) is None
      and models.room_for(dedicated()['families'][B], 35.16, 4, rows=[row(B)]) == 'GPU wired limit 40 GiB < 35.2 GiB + KV cache beside 37.8 GiB loaded',
      models.room_for(dedicated()['families'][B], 35.16, 4, rows=[row(B)]))
    llmshare.settings, free[0] = dedicated, 20.0                     # measured on the 48 GiB M4 Pro: 35 to 39 GiB free a second after a crash
    gpu['v'] = dict(limit_gb=96.0, set=True, total_gb=128.0, boot=True)
    crash([B, C2], 0); jobs = fresh([]); done.clear(); models._again(jobs[0], 4)
    t('a crash: both copies reloaded at once, with 20 GiB free (macOS compresses or swaps the rest, as at every recycle)',
      done == [(B, 65536, 4), (C2, 65536, 4)] and not crashes.reloading(B), (done, crashes._read(fresh=True).get('down')))
    crashes.watch([row(B), row(C2)]); hour_passes()
    gpu['v'] = dict(limit_gb=40.0, set=True, total_gb=48.0, boot=True)
    crash([B, C2], 0); jobs = fresh([]); done.clear(); models._again(jobs[0], 4)
    d = crashes._read(fresh=True).get('down', {}).get(B, {})
    t('a GPU limit that holds one: the first copy serves at once, the second waits for the limit, and the words say why',
      done == [(B, 65536, 4)] and d.get('state') == 'waiting for room' and 'GPU wired limit 40 GiB' in (d.get('why') or '') and crashes.down_copies(B) == {C2}, (done, d))
    llmshare.settings, models.gpu, free[0] = shared, default_gpu, 100.0
    crashes.swapped(B); crashes.watch([row(B), row(C2)]); hour_passes()

    print('the keeper on a dedicated Mac: a reboot, or new load settings for the family, reset crash recovery (a family left down loads at once)')
    real_boot, listing, boot = getattr(crashes, 'booted', None), llmshare.loaded, {'v': dict(id='boot-1', at=time.time() - 86400)}
    crashes.booted = lambda: dict(boot['v'])
    solo = {B: dict(key=B, copies=1, context=65536, parallel=4, recycle=False, load_at_start=True)}   # the M4 Pro peer's family on 29 Nov
    llmshare.settings, models.gpu = (lambda: dict(families=solo, batch_at_once=4, headroom_gb=4)), (lambda: dict(limit_gb=40.0, set=True, total_gb=48.0, boot=True))
    llmshare.loaded = _sandbox.listing(lambda fresh=False, force=False: [dict(row(i), context=c, parallel=p) for i, c, p in done])   # listed as loaded
    def crashed():                                           # LM Studio's crash lines, stamped 3 s back: the next listing postdates them
        time.sleep(1.1)
        open(log, 'a').write(f'[{stamp(-3)}][DEBUG] Fatal Python error: Segmentation fault\n[{stamp(-3)}][ERROR][{B}] Error: Channel Error\n'
                             '- Caused By: Error: The model has crashed without additional information. (Exit code: null)\n')
        done.clear(); return models.keep()
    def loop():                                              # 3 reloads within the hour, then a crash: crash recovery stops
        with crashes._state() as st: st['reloads'] = {B: [time.time() - 900, time.time() - 600, time.time() - 300]}
        crashed(); models.keep()
        return crashes._read(fresh=True).get('down', {}).get(B) or {}
    with crashes._state() as st: st['down'], st['reloads'] = {}, {}
    models.reset_start(); done[:] = [(B, 65536, 4)]; models.keep()   # loaded at start in this boot
    d = loop()
    t('a crash after 3 reloads within the hour: left down, and no later pass in that boot loads it before the hourly retry',
      d.get('state') == 'left down' and not done and crashes.left_down(B), (d, done))
    boot['v'] = dict(id='boot-2', at=time.time()); models.reset_start()   # the Mac restarted (a new gateway run at login); keeper.json kept
    w = models.keep()
    t('after a reboot: loaded at once, with its settings, no operator needed', done == [(B, 65536, 4)] and not crashes.down(), (done, w, crashes.down()))
    rec = [r for r in crashes.records(1) if r.get('event') == 'reset']
    t('...recorded with why, and the reloads counted before the boot are gone', rec and 'rebooted' in (rec[-1].get('why') or '')
      and len(crashes._read(fresh=True).get('reloads', {}).get(B) or []) == 1, (rec[-1:], crashes._read(fresh=True).get('reloads')))
    t('...and localmodels crashes says why it came back', '(crash recovery reset: host rebooted at' in crashes.history(1)[0]['then'], crashes.history(1)[0]['then'])
    d = loop()
    t('within the new boot a crash loop is capped as before: left down, the hourly retry holds', d.get('state') == 'left down' and not done, (d, done))
    solo[B] = dict(solo[B], context=32768, parallel=2)       # the operator halves context and slots, as on the M4 Pro
    w = models.keep()
    rec = [r for r in crashes.records(1) if r.get('event') == 'reset']
    t('new load settings for the family: loaded at once, with them', done == [(B, 32768, 2)] and not crashes.down(), (done, w, crashes.down()))
    t('...recorded with what changed', rec and 'context 65,536 → 32,768' in (rec[-1].get('why') or '') and 'parallel 4 → 2' in rec[-1]['why'], rec[-1:])
    crashed()
    t('...and its reload count starts again: the next crash is reloaded, not left down', done == [(B, 32768, 2)] and not crashes.down(), (done, crashes.down()))
    llmshare.settings, models.gpu, llmshare.loaded, crashes.booted = shared, default_gpu, listing, real_boot
    done[:] = [(B, 65536, 4)]; models.reset_start()
    crashes.swapped(B); crashes.watch([row(B), row(C2)]); hour_passes()

    open(log, 'a').write(UNLOAD.replace('2026-11-06 00:27:57', stamp(700)).replace(f'model: {B}', f'model: {C2}').replace(f'[{B}]', f'[{C2}]'))
    t('copy 2 unloaded by hand: left alone', crashes.watch([row(B)]) == [] and not crashes._read(fresh=True).get('down'))
    open(log, 'a').write(f'[{stamp(800)}][DEBUG] Fatal Python error: Segmentation fault\n')
    jobs = crashes.watch([])
    t('copy 1 gone as its engine died, nobody unloaded it: a crash', jobs and jobs[0]['ids'] == [B, C2], jobs)
    crashes.swapped('another/model')
    t('a swap to another model ends the wait', not crashes._read(fresh=True).get('down') and crashes.records(1)[-1]['event'] in ('cancelled', 'crash'))
    crashes.watch([row(B), row(C2)]); hour_passes()
    log = os.path.join(crashes.LOGS, '2026-11', '2026-11-07.5.log'); open(log, 'w').write('')
    crash([C2], 900); jobs = fresh([row(B)])
    t('the log rolled to a new file; copy 2 alone: copy 2 again, copy 1 answers meanwhile', jobs and jobs[0]['ids'] == [C2] and crashes.down_copies(B) == {C2}, jobs)
    done.clear(); models._again(jobs[0], 8); crashes.watch([row(B), row(C2)]); hour_passes()
    llmshare.api_models = lambda timeout=3: {B: 65536, C2: 65536}
    t("a listing that lost a copy LM Studio's server still lists: nothing is missing", crashes.watch([row(B)]) == [] and crashes.confirm_missing([C2], [row(B)]) == set()
      and not crashes._read(fresh=True).get('down'))
    llmshare.api_models = lambda timeout=3: None
    open(log, 'a').write(f'[{stamp(1000)}][INFO] Server started.\n')
    jobs = crashes.watch([row(B)])
    t("LM Studio restarted and a copy of a family is not back: loaded again", jobs and jobs[0]['ids'] == [C2], jobs)
    done.clear(); models._again(jobs[0], 8); crashes.watch([row(B), row(C2)]); hour_passes()

    time.sleep(1.1)                                          # a crash whose lines come in two looks, another process in between
    open(log, 'a').write(f'RuntimeError: [metal::malloc] Resource limit (499000) exceeded.\n[{stamp()}][ERROR][{C2}] Error: Channel Error\n')
    first = crashes.watch([row(B), row(C2)])
    crashes._seen_state.update(at=0.0, st={})                # nothing kept in this process's memory
    open(log, 'a').write('- Caused By: Error: The model has crashed without additional information. (Exit code: null)\n')
    jobs = fresh([row(B)])
    t('a crash split across two looks, with nothing kept in memory between them, is still read whole (keeper.json keeps the context)',
      first == [] and jobs and jobs[0]['ids'] == [C2], (first, jobs))
    done.clear(); models._again(jobs[0], 8); crashes.watch([row(B), row(C2)]); hour_passes()

    print('the keeper: a family where only one replica fits')
    crashes.swapped(B); hour_passes()
    with crashes._state() as st: st['seen'].setdefault(C2, {})['loaded'] = False             # copy 2 never fitted beside copy 1
    crash([B]); jobs = fresh([])
    free[0] = 50.0; done.clear(); load_was = models.load
    models.load = lambda key, ident, context, parallel: (done.append((ident, context, parallel)), free.__setitem__(0, free[0] - 46), (True, 'ok'))[2]
    models._again(jobs[0], 8)
    t('the crashed replica is loaded again and serves at once, though the other replica still has no room',
      [x[0] for x in done] == [B] and crashes.down_copies(B) == set() and not crashes.reloading(B), (done, crashes._read(fresh=True).get('down')))
    models.load, free[0] = load_was, 100.0
    crashes.watch([row(B)]); hour_passes()
    crash([B]); jobs = fresh([row(B)])
    t('a crashed replica loaded again by someone else: the crash is closed, though its sibling is not loaded',
      jobs == [] and not crashes._read(fresh=True).get('down') and crashes.records(1)[-1].get('event') == 'back', (jobs, crashes._read(fresh=True).get('down')))

    print('the keeper: a family left down is tried again every hour, and leaves the dash a day after it was first left down')
    hour_passes()
    crash([B]); t0 = time.time(); jobs = fresh([])
    free[0] = 20.0; done.clear(); models._again(jobs[0], 8)                                  # no room: it waits
    jobs = crashes.watch([], now=t0 + 3700)
    first = crashes._read(fresh=True)['down'][B]
    t('not loaded within an hour: left down', jobs == [] and first['state'] == 'left down', first)
    jobs = crashes.watch([], now=t0 + 3700 + 3601)
    t('an hour later it is tried once more: a reload, not left down again in the same look',
      jobs and jobs[0]['ids'] == [B, C2] and crashes._read(fresh=True)['down'][B]['state'] == 'loading again', (jobs, crashes._read(fresh=True)['down'][B].get('state')))
    jobs = crashes.watch([], now=t0 + 3700 + 3601 + 60)
    t('...and that try has its own hour', jobs and crashes._read(fresh=True)['down'][B]['state'] == 'loading again', crashes._read(fresh=True)['down'][B].get('state'))
    jobs = crashes.watch([], now=t0 + 3700 + 3601 + 3700)
    d = crashes._read(fresh=True)['down'][B]
    t('not loaded in that hour either: left down again, its day counted from the first time', d['state'] == 'left down' and d['since'] == first['since'], (d.get('state'), d.get('since'), first['since']))
    crashes.watch([], now=first['since'] + 86401)
    t('a day after it was first left down: off the dash, only in the record', B not in (crashes._read(fresh=True).get('down') or {}))
    free[0] = 100.0
    with crashes._state() as st: st['down'] = {}
    crashes.watch([row(B), row(C2)]); hour_passes()
    llmshare.loaded, llmshare.parallel_of = real
    models.gpu = orig_gpu

    print('nudges reach the instance manager in whichever gateway holds it')
    crashes._seen_state['nudged'] = 0.0; crashes.WAKE.clear()
    n0 = llmshare.nudged('instance-manager'); crashes.nudge(); n1 = llmshare.nudged('instance-manager'); crashes.WAKE.clear(); crashes.nudge()
    t('a failed request touches run/nudge-instance-manager, at most every 5 s', n1 > n0 and llmshare.nudged('instance-manager') == n1 and not crashes.WAKE.is_set())
    got = {}
    threading.Timer(0.3, lambda: (got.update(touched=time.time()), llmshare.nudge('instance-manager'))).start()
    woke = crashes.wait_nudge(20); got['woke'] = time.time()
    t('a touch from any process wakes the wait within 1.5 s', woke and got['woke'] - got['touched'] < 1.5, round(got['woke'] - got['touched'], 2))
    stop = threading.Event(); stop.set()
    t('a stop ends the wait at once', crashes.wait_nudge(20, stop) is True)
    crashes._seen_state['nudged'] = 0.0; crashes.WAKE.clear()       # (the debounce would hold back the next test's nudge)

    print('the crash record rolls over, and its readers read both files')
    open(crashes.RECORD + '.1', 'w').write(json.dumps(dict(at=time.time() - 3 * 86400, event='crash', model=B, family=B, cause='rolled')) + '\n')
    t('a crash in the rolled-over file is still read', any(r.get('cause') == 'rolled' for r in crashes.records(7)), len(crashes.records(7)))
    t('the record rolls over past its size', crashes.ROLL_AT and crashes.ROLL_AT <= 4_000_000, getattr(crashes, 'ROLL_AT', None))
    os.remove(crashes.RECORD + '.1')

    print("the door's hold")
    class Fake(http.server.BaseHTTPRequestHandler):
        status = 200
        def log_message(self, *a): pass
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            out = json.dumps(dict(model=body['model'], choices=[dict(message=dict(content='OK'))], usage=dict(prompt_tokens=3, completion_tokens=1))).encode()
            self.send_response(Fake.status); self.send_header('Content-Type', 'application/json'); self.send_header('Content-Length', str(len(out)))
            self.end_headers(); self.wfile.write(out)
    up = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Fake); threading.Thread(target=up.serve_forever, daemon=True).start()
    door = gateway.Server(('127.0.0.1', 0), gateway.Door); threading.Thread(target=door.serve_forever, daemon=True).start()
    gateway.UP, gateway.PORT = f'http://127.0.0.1:{up.server_address[1]}', door.server_address[1]
    M, rows = 'test/fake-model', []
    llmshare.loaded, llmshare.parallel_of = (_sandbox.listing(lambda fresh=False, force=False: list(rows))), (lambda m: 2)
    def ask():
        req = urllib.request.Request(f'http://localhost:{gateway.PORT}/v1/chat/completions', data=json.dumps(dict(model=M, messages=[])).encode(),
                                     headers={'Content-Type': 'application/json', 'X-Project': 'local-models', 'X-Kind': 'test'})
        try:
            with urllib.request.urlopen(req, timeout=60) as r: r.read(); return r.status
        except urllib.error.HTTPError as e: return e.code
    try:
        with crashes._state() as st: st['down'] = {M: dict(crashed=time.time(), models=[M], state='loading again')}
        got, t0 = {}, time.time()
        th = threading.Thread(target=lambda: got.update(code=ask(), seconds=time.time() - t0)); th.start()
        marks = _sandbox.until(lambda: [m for m in llmshare.inflight() if m.get('model') == M and m.get('state') == 'held: reloading after a crash'], 20)
        t('a request for a model loading again is held', marks, marks)
        time.sleep(2.5)  # the minimum time the gateway must account for, after it has published the hold
        rows.append(dict(id=M, key=M, state='IDLE', size='1 GB', context=4096, parallel=2)); crashes.loaded(M, [M], True, 2.5)
        th.join(30)
        t('then answered once it is back', got.get('code') == 200 and got.get('seconds', 0) >= 2.5, f"{got.get('seconds', 0):.1f} s")
        logged = _sandbox.until(lambda: llmshare.recent_requests(1, 1, lambda r: r.get('model') == M and r.get('status') == 200), 10)
        last = logged[0] if logged else {}
        t('the request log counts the hold as waiting', last.get('held', 0) >= 2.5 and last['waited'] >= last['held'], {k: last.get(k) for k in ('held', 'waited')})
        crashes.WAKE.clear(); Fake.status = 400
        code = ask()
        t('a failed request passes through and wakes the keeper', code == 400 and crashes.WAKE.wait(5))
    finally:
        door.shutdown(); up.shutdown()
        llmshare.loaded, llmshare.parallel_of = real


if __name__ == '__main__':
    sys.exit(main())
