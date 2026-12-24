#!/usr/bin/env python3
"""Operating profiles, optional background work and read-only hardware advice. No live gateway or model calls."""
import json, os, subprocess, sys, tempfile, time
from unittest.mock import patch

import _sandbox
from localmodels import admission, hardware, heavy, llmshare, maint, models, routing

checks = []


def t(name, good):
    checks.append(bool(good))
    print(('  ok   ' if good else '  FAIL ') + name)


def invalid(fn):
    try: fn()
    except ValueError: return True
    return False


def profiles():
    t('balanced until an operator selects a profile', hardware.profile() == 'balanced')
    for name, slots in dict(balanced=4, batch=4, interactive=3, development=2, economy=1).items():
        v = hardware.set_profile(name)
        t(f'{name} limits background concurrency without starving a single slot',
          v['profile'] == v['effective'] == name and hardware.background_slots(4) == slots and hardware.background_slots(1, name) == 1)
    t('a different process observes the selection', subprocess.check_output(
        [sys.executable, '-c', 'from localmodels import hardware; print(hardware.profile())'],
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))), text=True).strip() == 'economy')
    t('invalid selections leave the previous value intact',
      all(invalid(lambda: hardware.set_profile(value)) for value in ('manual', 'unknown', None, [], {})) and hardware.profile() == 'economy')
    with tempfile.TemporaryDirectory(dir=_sandbox.BOX) as other:
        old = llmshare.use_state(other)
        try:
            t('a separate state folder starts with the default', hardware.profile() == 'balanced')
            llmshare._write(hardware.PROFILE, dict(v=1, profile=[]))
            t('malformed profile falls back to balanced', hardware.profile() == 'balanced')
        finally: llmshare.use_state(old)
    t('state selection is reversible', hardware.profile() == 'economy' and not hardware.background())
    maint.manual('private-model', ['engine'], peers=True)
    before = maint.switched_off()
    v = hardware.set_profile('batch')
    t('manual use takes precedence even with peers', v['effective'] == 'manual' and not v['background'] and
      maint.switched_off() == before and 'private-model' not in json.dumps(v))
    maint.switch_on()
    t('the selected profile takes effect after manual use', hardware.view()['effective'] == 'batch')
    for peers in (True, False):
        maint.switch_off([], peers=peers)
        t('peers only and off defer speculative work', hardware.view()['effective'] == ('peers' if peers else 'off') and not hardware.background())
    maint.switch_on()
    maint.announce()
    t('maintenance defers speculative work', hardware.view()['effective'] == 'maintenance' and not hardware.background())
    maint.end()


def background():
    hardware.set_profile('balanced')
    t('failures to read a power source stay unknown', hardware.view()['power'] == 'unknown')
    with patch.object(hardware.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, "Now drawing from 'Battery Power'\nexample")) as command:
        hardware.sample_power()
        hardware.sample_power()
        t('the sampler throttles the probe and the policy observes battery power',
          command.call_count == 1 and hardware.view()['power'] == 'battery' and not hardware.background())
    llmshare._write(hardware.POWER, dict(at=time.time() - 1000, power='battery'))
    t('a stale battery sample expires', hardware.view()['power'] == 'unknown')
    with patch.object(hardware, '_probe', None), patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('pmset', 1)):
        hardware.sample_power()
        t('a power probe timeout cannot stop the host sampler', hardware.view()['power'] == 'unknown')
    with patch.object(hardware, '_probe', None), patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, "Now drawing from 'AC Power'")):
        hardware.sample_power()
        t('AC power restores eligibility', hardware.view()['power'] == 'ac' and hardware.background())
    with patch.object(routing, 'here', return_value=dict(busy=.7)):
        t('balanced allows work at 70% CPU', hardware.background())
        t('development defers it', not hardware.set_profile('development')['background'])
        t('batch allows it', hardware.set_profile('batch')['background'])
    with patch.object(routing, 'here', return_value=dict(busy=.7, saturated=True)):
        t('hysteresis keeps opportunistic work deferred during saturation', not hardware.background())
    with patch.object(routing, 'here', return_value=dict(busy=.9)):
        t('batch defers at the threshold even before hysteresis', not hardware.background())
    with patch.object(llmshare, 'waiting', return_value=dict(people=1, others=0)):
        t('interactive admission takes precedence', not hardware.view()['background'])
    with patch.object(admission, 'free_gib', return_value=1.5):
        t('opportunistic work respects headroom', not hardware.view()['background'])
    from localmodels import dash
    calm = (patch.object(routing, 'here', return_value=dict(busy=.2)), patch.object(admission, 'free_gib', return_value=64),
            patch.object(llmshare, 'waiting', return_value=dict(people=0, others=0)))
    hardware.set_profile('balanced')
    heavy.take('unit test', os.getpid())
    try:
        t('a CPU-heavy job defers speculative work', hardware.view()['heavy'] and not hardware.background())
        t('with no warning: the profile yields to it', not hardware.view()['warning'] and not heavy.view()['warning'])
        hardware.set_profile('batch')
        with calm[0], calm[1], calm[2]:
            v = hardware.view()
            t('the batch profile does not defer for a heavy run, and warns that both share the Mac',
              v['heavy'] and v['background'] and 'heavy run' in (v['warning'] or ''))
            with patch.object(routing, 'here', return_value=dict(busy=.95)):
                t('its CPU threshold still defers', not hardware.background())
        t('the heavy-run queue carries the warning to the screens that draw it',
          'batch profile' in (heavy.view()['warning'] or '') and 'batch profile' in heavy.words()
          and any('batch profile' in line for line in dash.heavy_lines(heavy.queue())))
    finally: heavy.release(os.getpid())
    t('no warning once the turn is free', not hardware.view()['warning'])
    said = []
    heavy.take('unit test', os.getpid(), say=said.append); heavy.release(os.getpid())
    t('a heavy run that takes the turn under the batch profile is told so', any('batch profile' in line for line in said))
    hardware.set_profile('balanced')
    said = []
    heavy.take('unit test', os.getpid(), say=said.append); heavy.release(os.getpid())
    t('and is told nothing under another profile', not said)


def classification():
    from localmodels import runs
    hardware.set_profile('economy')
    t('nothing is opportunistic until an operator classifies it',
      not runs.opportunistic() and not runs.deferred_for('research', 'survey', 'batch'))
    rec, new = runs.classify('research', 'survey')
    again, repeat = runs.classify('research', 'survey')
    t('a run is classified once', new and not repeat and rec == again and [r.get('run') for r in runs.opportunistic()] == ['survey'])
    path = runs.OPPORTUNISTIC
    os.chmod(path, 0); os.utime(path, (1, 1))
    try:
        t('a record that cannot be read keeps the last good reading', [r.get('run') for r in runs.opportunistic()] == ['survey'])
        t('and is never rewritten from a reading that failed', invalid(lambda: runs.classify('docs')) and invalid(lambda: runs.unclassify('research', 'survey')))
    finally: os.chmod(path, 0o600); os.utime(path)
    t('readable again: the classification is intact', [(r['project'], r.get('run')) for r in runs.opportunistic()] == [('research', 'survey')])
    runs.capacity(fresh=True)
    held = runs.deferred_for('research', 'survey', 'batch')
    t('economy defers a classified run and says why', held and held['deferred'] == 'Economy defers opportunistic work.')
    t('a request a person waits on is never deferred',
      not runs.deferred_for('research', 'survey', 'ask') and not runs.deferred_for('research', 'survey', 'chat'))
    t('another run and another project keep running',
      not runs.deferred_for('research', 'other', 'batch') and not runs.deferred_for('unrelated', 'survey', 'batch'))
    runs.classify('research')
    t('a project classification covers every run and a request with none',
      runs.deferred_for('research', 'other', 'batch') and runs.deferred_for('research', None, 'batch'))
    t("a run's own classification answers before its project's", runs.opportunistic_for('research', 'survey').get('run') == 'survey')
    t('held_for reports the deferral when nothing is paused', (runs.held_for('research', 'survey', kind='batch') or {}).get('deferred'))
    runs.pause('research', 'survey')
    t('a pause holds before a deferral', not (runs.held_for('research', 'survey', kind='ask') or {'deferred': 1}).get('deferred')
      and not (runs.held_for('research', 'survey', kind='batch') or {'deferred': 1}).get('deferred'))
    runs.resume('research', 'survey')
    with patch.object(hardware, 'view', return_value=dict(background=True, reason='Opportunistic work can run.')):
        runs.capacity(fresh=True)
        t('with capacity nothing is deferred', not runs.deferred_for('research', 'survey', 'batch'))
    with patch.object(hardware, 'view', side_effect=RuntimeError('unreadable')):
        runs.capacity(fresh=True)
        t('a capacity reading that fails holds nothing', not runs.deferred_for('research', 'survey', 'batch'))
    runs.capacity(fresh=True)
    hardware.set_profile('batch')
    with patch.object(routing, 'here', return_value=dict(busy=.2)), patch.object(admission, 'free_gib', return_value=64), \
            patch.object(llmshare, 'waiting', return_value=dict(people=0, others=0)):
        runs.capacity(fresh=True)
        t('the batch profile runs it', not runs.deferred_for('research', 'survey', 'batch'))
        with patch.object(routing, 'here', return_value=dict(busy=.95)):
            runs.capacity(fresh=True)
            t('and defers it at its CPU threshold', 'CPU' in (runs.deferred_for('research', 'survey', 'batch') or {}).get('deferred', ''))
        runs.capacity(fresh=True)
        hardware.set_profile('economy')
        t('a profile change is read by the next request, not when the cached reading expires', runs.deferred_for('research', 'survey', 'batch'))
        hardware.set_profile('batch')
        t('...in both directions', not runs.deferred_for('research', 'survey', 'batch'))
    hardware.set_profile('balanced')
    seen = iter(['economy', 'batch', 'economy', 'economy'])
    with patch.object(routing, 'here', return_value=dict(busy=.2)), patch.object(admission, 'free_gib', return_value=64), \
            patch.object(llmshare, 'waiting', return_value=dict(people=0, others=0)), patch.object(hardware, 'profile', side_effect=lambda: next(seen)):
        runs.capacity(fresh=True)
        t('a reading is kept under the profile it was made with, so one made across a switch is not reused',
          runs.capacity() == 'Economy defers opportunistic work.')

    class Overwritten(dict):
        def update(self, *a, **k):
            super().update(*a, **k); super().update(why='written by another request')
    kept, runs._capacity = runs._capacity, Overwritten(runs._capacity)
    try:
        hardware.set_profile('economy')
        t('a request gets its own reading, not one written beside it', runs.capacity(fresh=True) == 'Economy defers opportunistic work.')
    finally: runs._capacity = kept
    hardware.set_profile('batch'); runs.capacity(fresh=True)
    runs.classify('late'); runs.opportunistic(); runs.unclassify('late')
    os.chmod(path, 0); os.utime(path, (2, 2))
    try: t('a removal that was written stays removed when the next read fails', 'late' not in [r['project'] for r in runs.opportunistic()])
    finally: os.chmod(path, 0o600); os.utime(path)
    long_name = 'p' * 80
    runs.classify(long_name); runs.classify(long_name, 'survey')
    import contextlib, io
    from localmodels import cli, dash
    out = io.StringIO()
    with contextlib.redirect_stdout(out): code = cli.opportunistic_cmd([long_name + 'x', 'survey', '--off'])
    t('--off looks for what still covers a run under the name as it is stored', code == 1 and 'still opportunistic' in out.getvalue())
    runs.unclassify(long_name)
    b = dash.request_blocker(dict(state='paused', paused_at=100, blocked_at=160, blocker=dict(reason='deferred: Economy defers opportunistic work', since=100, automatic=True)))
    t('a pause that takes over from a deferral starts when it took over', b['since'] == 160 and b['automatic'] is False and b['reason'].startswith('paused'))
    from localmodels import names
    b = dash.request_blocker(dict(state='queued', cands=['m on peer'], away='Economy defers opportunistic work.'), now=50)
    t('a request deferred here that waits for a slot on a peer says both', b['reason'] == 'deferred here: Economy defers opportunistic work; waiting for a slot on a peer'
      and b['automatic'] is True and b['since'] == 50)
    t('...and one that only waits for a slot keeps its words', dash.request_blocker(dict(state='queued', cands=['m']), now=50)['reason'] == 'waiting for a slot')
    with patch.object(names, 'private', return_value=True):
        t('...and the reason is one a private project shows', names.blockers('research', [b])[0]['reason'] == b['reason'])
    t('...and the status line gives it with the counts', dash.client_state(dict(answering=2, waiting=3, blockers=[b]))
      == '2 active · 3 queued · deferred here: Economy defers opportunistic work; waiting for a slot on a peer')
    gone = runs.unclassify('research', 'survey')
    t('a run made ordinary again leaves its project classified',
      len(gone) == 1 and [r.get('run') for r in runs.opportunistic()] == [None])
    out = io.StringIO()
    with contextlib.redirect_stdout(out): code = cli.opportunistic_cmd(['research', 'survey', '--off'])
    t('--off for a run its project still covers says so, not that it is unclassified',
      code == 1 and 'still opportunistic' in out.getvalue() and 'not classified' not in out.getvalue())
    out = io.StringIO()
    with contextlib.redirect_stdout(out): code = cli.opportunistic_cmd(['unrelated', '--off'])
    t('--off for a project never classified says that', code == 1 and 'not classified' in out.getvalue())
    t('the whole project made ordinary again', len(runs.unclassify('research')) == 1 and not runs.opportunistic()
      and not runs.unclassify('research'))
    t('a classification names a project', invalid(lambda: runs.classify('')))
    hardware.set_profile('balanced')
    runs.capacity(fresh=True)


def plans():
    llmshare._write(llmshare.MODELS, dict(families=dict(engine=dict(copies=1, context=8192, parallel=2),
                                                         index=dict(kind='embedding')), headroom_gb=8))
    listing = [dict(id='engine', key='engine', size='5 GB', context=8192, parallel=2)]
    sample = dict(total=64, used=20, others=12, limit=48, at=time.time())
    rows = [dict(copy='engine', status=200, seconds=3, waited=2, at=time.time(), ctx=1024, project='private') for _ in range(30)]
    rows += [dict(rows[0], copy='engine on remote'), dict(rows[0], status=503), dict(rows[0], held=10, waited=10)]
    with patch.object(llmshare, 'loaded', side_effect=AssertionError), patch.object(models, 'load', side_effect=AssertionError), \
            patch.object(models, 'unload', side_effect=AssertionError), patch.object(llmshare, 'listed', return_value=listing), \
            patch.object(llmshare, 'listing_age', return_value=1), patch.object(admission, 'host_sample', return_value=sample):
        result = hardware.plan(rows=rows)
        f, = result['families']
        t('reports local successful requests without projects or crisis holds', result['advisory'] and 'private' not in json.dumps(result)
          and f['model'] == 'engine' and f['samples'] == 30 and f['p95_wait_ms'] == 2000 and f['p95_ctx'] == 1024)
        mix = [dict(rows[0], kind='chat', waited=0, at=time.time()-7200),
               dict(rows[0], kind='ask', waited=.01), dict(rows[0], kind='batch', waited=2)]
        split, = hardware.plan(hours=168, rows=mix)['families']
        t('distinguish the interactive and background queues over the requested history',
          split['interactive'] == dict(samples=2, p95_wait_ms=10) and
          split['background'] == dict(samples=1, p95_wait_ms=2000) and
          1.99 <= split['sample_span_hours'] <= 2.01 and f['interactive']['p95_wait_ms'] is None)
        t('a measured slot queue and sufficient RAM and GPU capacity justify a replica benchmark',
          f['candidate_replicas'] == 2 and f['replicas'] == f['loaded'] == 1 and f['extra_gib'] > 5)
        sample['limit'] = 10
        t('the GPU limit can rule out a replica even with free RAM', hardware.plan(rows=rows)['families'][0]['candidate_replicas'] is None)
        sample.update(limit=48, used=54)
        t('a replica must leave memory headroom', hardware.plan(rows=rows)['families'][0]['candidate_replicas'] is None)
        sample.update(total=36, used=19, others=12)
        t('project all replicas under load even if the current ones are idle',
          hardware.plan(rows=rows)['families'][0]['candidate_replicas'] is None)
        sample.update(total=64, used=20, others=12)
        with patch.object(hardware, 'profile', return_value='interactive'):
            t('a background slot limit is reported before adding replicas',
              hardware.plan(rows=rows)['families'][0]['recommendation'] == 'Review the operating profile')
        with patch.object(admission, 'host_sample', return_value={}):
            t('unavailable memory measurements prevent a capacity estimate',
              hardware.plan(rows=rows)['families'][0]['candidate_replicas'] is None)
        t('p95 wait alone cannot establish slot contention',
          hardware.plan(rows=[dict(r, at=i*10) for i, r in enumerate(rows)])['families'][0]['candidate_replicas'] is None)
        delayed = hardware.plan(rows=[dict(r, wait_for='context budget') for r in rows])['families'][0]
        t('context waits are distinguished from slot delays', delayed['room_waits'] == 30 and delayed['candidate_replicas'] is None)
        t('a small sample does not support a change', hardware.plan(rows=rows[:2])['families'][0]['candidate_replicas'] is None)
        with patch.object(llmshare, 'listing_age', return_value=999):
            t('stale listings cannot justify another replica', hardware.plan(rows=rows)['families'][0]['candidate_replicas'] is None)
        t('the period must be finite and positive', all(invalid(lambda: hardware.plan(h, rows=[])) for h in (0, -1, float('nan'), True)))
        t('plan uses no engine commands and preserves the selected operating mode', hardware.profile() == 'balanced')


def comparison():
    with tempfile.TemporaryDirectory(dir=_sandbox.BOX) as folder:
        path = os.path.join(folder, 'benchmark.json')
        legacy = [dict(seed=i, found=4, invented=0, planted=4, seconds=i+1, finish='stop', parsed=True, error=None) for i in range(2)]
        requests = [dict(r, quoted=4, wrong_quotes=0, missing_quotes=0, duplicate_quotes=0) for r in legacy]
        cell = dict(model='engine', at_once=1, think=False, n=2, wall=3, requests=requests)
        faster = dict(cell, at_once=2, wall=2, requests=list(reversed(requests)))
        mismatch = dict(cell, requests=[requests[0], dict(requests[1], planted=5)])
        llmshare._write(path, dict(max_tokens=500, cells=[cell, mismatch]))
        t('different synthetic tasks cannot be compared', invalid(lambda: hardware.compare([path])))
        fail = dict(faster, requests=[requests[0], dict(requests[1], error='secret')])
        llmshare._write(path, dict(max_tokens=500, cells=[cell, faster, fail]))
        c = hardware.compare([path])
        group, = c['groups']
        a, b, d = group['cells']
        t('matched tasks compare useful work per second and p95 latency', a['correct_per_s'] < b['correct_per_s'] == 4 and b['p95_s'] == 2)
        t('failed requests earn no credit and no error text escapes', d['failed'] == 1 and d['correct_per_s'] == 2 and 'secret' not in json.dumps(c))
        llmshare._write(path, dict(max_tokens=500, cells=[cell, dict(cell, requests=requests[:1]*2)]))
        t('duplicate seeds are rejected', invalid(lambda: hardware.compare([path])))
        second = os.path.join(folder, 'other.json')
        llmshare._write(path, dict(max_tokens=500, cells=[cell]))
        llmshare._write(second, dict(max_tokens=600, cells=[faster]))
        t('different response limits are rejected', invalid(lambda: hardware.compare([path, second])))
        llmshare._write(second, dict(max_tokens=500, cells=[dict(faster, think=True)]))
        t('a thinking cell cannot serve as a control for a nonthinking cell', invalid(lambda: hardware.compare([path, second])))
        llmshare._write(second, dict(max_tokens=500, cells=[faster]))
        t('two separate reports retain their order without recording their paths',
          [r['report'] for r in hardware.compare([path, second])['groups'][0]['cells']] == [1, 2])
        group, = hardware.compare([path, second])['groups']
        t('the fastest exact layout is identified by report and cell',
          group['qualified'] == group['tested'] == 2 and group['recommendation'] ==
          dict(report=2, cell=1, model='engine', at_once=2, exact_per_s=1, p95_s=2))

        def compare(*cells):
            llmshare._write(path, dict(max_tokens=500, cells=cells))
            return hardware.compare([path])['groups'][0]

        def damaged(**change):
            if 'found' in change: change.setdefault('quoted', change['found'])
            if 'invented' in change: change.setdefault('wrong_quotes', change['invented'])
            return dict(faster, requests=[requests[0], dict(requests[1], **change)])

        group = compare(dict(cell, requests=legacy), dict(faster, requests=legacy))
        t('older reports retain field recall without qualifying as verified quotations',
          not group['qualified'] and not group['recommendation'] and group['cells'][0].get('field_exact') == 2
          and not group['cells'][0]['exact'] and group['cells'][0].get('quoted') is None)
        for error in ('wrong_quotes', 'missing_quotes', 'duplicate_quotes'):
            group = compare(cell, damaged(quoted=3, **{error: 1}))
            rejected = group['cells'][1]
            t('a field match without its own source sentence cannot qualify',
              group['qualified'] == 1 and rejected['exact'] == 1 and rejected['field_exact'] == 2
              and rejected['quoted'] == 7 and rejected[error] == 1)
        for wrong in (dict(quoted=5), dict(quoted=3), dict(wrong_quotes=-1), dict(missing_quotes=True)):
            t('invalid quote counts invalidate a comparison', invalid(lambda: compare(cell, damaged(**wrong))))
        for change in (dict(invented=1), dict(found=3), dict(finish='length'), dict(empty=True), dict(parsed=False), dict(error='failed')):
            group = compare(cell, damaged(**change))
            t('a faster cell cannot qualify with ' + next(iter(change)), group['qualified'] == 1 and
              group['recommendation']['cell'] == 1 and group['cells'][1]['reasons'])
        group = compare(dict(fail, at_once=1), damaged(found=3))
        t('no qualifying layout is reported with reasons and coverage', group['recommendation'] is None and
          group['qualified'] == 0 and group['tested'] == 2 and group['reason'] and all(c['reasons'] for c in group['cells']))
        brisk = dict(faster, wall=3, requests=[dict(r, seconds=1.5) for r in requests])
        t('p95 resolves equal exact memo throughput', compare(cell, brisk)['recommendation']['cell'] == 2)
        t('unrounded throughput takes precedence over p95', compare(dict(cell, wall=2.9999), brisk)['recommendation']['cell'] == 1)
        t('a tie on both measures cannot select a winner', compare(cell, dict(faster, wall=3))['recommendation'] is None)
        t('repeated measurements of a single layout cannot choose between layouts',
          compare(cell, dict(cell, wall=4))['recommendation'] is None)
        repeated = compare(cell, faster, damaged(found=2))
        t('a successful repeat cannot conceal an inaccurate measurement of the same layout',
          repeated['qualified'] == 1 and repeated['recommendation']['cell'] == 1 and repeated['cells'][1]['reasons'])
        llmshare._write(path, dict(max_tokens=500, cells=[cell, dict(cell, think=True), faster, dict(fail, think=True)]))
        off, on = hardware.compare([path])['groups']
        t('thinking modes qualify independently and retain the original cell numbers',
          off['recommendation']['cell'] == 3 and on['recommendation']['cell'] == 2)
        blank = [dict(r, found=0, planted=0, quoted=0) for r in requests]
        t('empty task sets cannot qualify on vacuous exact matches',
          compare(dict(cell, requests=blank), dict(faster, requests=blank))['recommendation'] is None)
        t('a cell cannot demonstrate more concurrency than the number of memos',
          compare(dict(cell, at_once=3), dict(faster, at_once=4))['recommendation'] is None)


if __name__ == '__main__':
    profiles()
    background()
    classification()
    plans()
    comparison()
    t('no path points at the live state', not _sandbox.stray())
    print(f'{sum(checks)} of {len(checks)} ok')
    sys.exit(0 if all(checks) else 1)
