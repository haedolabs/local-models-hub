"""Operating profiles, opportunistic work and hardware advice.

The selected profile belongs to this Mac. A profile change never writes the model settings, changes
maintenance or touches an instance. Only work explicitly submitted as opportunistic waits for background().
The sampler probes the power source. Admission and the screens only read published measurements.
"""
import collections, json, math, os, subprocess, time

from . import admission, heavy, llmshare, maint, routing

PROFILES = {
    'balanced': 'Use all slots. Defer opportunistic work at 85% CPU.',
    'interactive': 'Reserve one slot per replica when possible. Defer opportunistic work at 65% CPU.',
    'batch': 'Use all slots. Defer opportunistic work at 90% CPU, and not for a heavy run.',
    'development': 'Use half the slots for background requests, at least one. Defer opportunistic work at 60% CPU.',
    'economy': 'Limit background requests to one per replica. Defer all opportunistic work.',
}
CPU_LIMIT = dict(balanced=.85, interactive=.65, batch=.90, development=.60, economy=0)
HEAVY_WARNING = ('The batch profile does not defer opportunistic work for a heavy run: both share this Mac until the run '
                 'ends or another profile is selected (localmodels profile).')
POWER_INTERVAL = 30
MIN_SAMPLES = 20


@llmshare.on_state
def _state_paths(root):
    global PROFILE, POWER, _selection, _probe
    PROFILE = os.path.join(root, 'profile.json')
    POWER = os.path.join(root, 'run', 'power.json')
    _selection, _probe = (None, 'balanced'), None


def _read(path):
    try:
        with open(path) as f: value = json.load(f)
    except (OSError, ValueError): return {}
    return value if isinstance(value, dict) else {}


def profile():
    """The selected local profile across processes. Writers replace the entire record atomically."""
    global _selection
    try: stat = os.stat(PROFILE)
    except OSError: return 'balanced'
    stamp = stat.st_ino, stat.st_mtime_ns
    cached, name = _selection
    if cached != stamp:
        name = _read(PROFILE).get('profile')
        if not isinstance(name, str) or name not in PROFILES: name = 'balanced'
        _selection = stamp, name
    return name


def set_profile(name):
    if not isinstance(name, str) or name not in PROFILES:
        raise ValueError('profile must be one of ' + ', '.join(PROFILES))
    with llmshare.flocked(PROFILE + '.lock'):
        llmshare._write(PROFILE, dict(v=1, profile=name))
    return view()


def background_slots(parallel, name=None):
    """Maximum noninteractive concurrency per replica. A single slot remains usable in every profile."""
    if name is None: name = profile()
    slots = max(1, int(parallel or 1))
    if name == 'interactive': return max(1, slots - 1)
    if name == 'development': return max(1, slots // 2)
    if name == 'economy': return 1
    return slots


def sample_power():
    """Memory-sampler role only. Keep just the source and timestamp, never the battery report."""
    global _probe
    now = time.monotonic()
    if _probe is not None and now - _probe < POWER_INTERVAL: return
    _probe = now
    try:
        r = subprocess.run(['/usr/bin/pmset', '-g', 'batt'], capture_output=True, text=True, timeout=1)
        if r.returncode: return
        source = r.stdout.partition('\n')[0]
        power = 'battery' if "'Battery Power'" in source else 'ac' if "'AC Power'" in source else 'unknown'
        os.makedirs(os.path.dirname(POWER), mode=0o700, exist_ok=True)
        llmshare._write(POWER, dict(at=time.time(), power=power))
    except (OSError, subprocess.SubprocessError, ValueError):
        return


def _power():
    rec = _read(POWER)
    if type(rec.get('at')) in (int, float) and 0 <= time.time() - rec['at'] <= POWER_INTERVAL * 3:
        if rec.get('power') in ('ac', 'battery'): return rec['power']
    return 'unknown'


def _mode(selected):
    record = maint.on()
    if not record: return selected
    if record.get('manual'): return 'manual'
    if record.get('peers'): return 'peers'
    return 'off' if record.get('off') else 'maintenance'


def _defer(v):
    if v['effective'] != v['profile']: return 'Local serving is suspended (' + v['effective'] + ').'
    if v['profile'] == 'economy': return 'Economy defers opportunistic work.'
    if v['power'] == 'battery': return 'This Mac is on battery power.'
    if v['heavy'] and v['profile'] != 'batch': return 'A CPU-heavy job is running.'
    if v['saturated']: return 'The CPU saturation threshold is active.'
    if v['cpu'] is not None and v['cpu'] >= v['cpu_limit']: return f"CPU usage is at or above {v['cpu_limit']:.0%}."
    if v['free_gib'] is not None and v['free_gib'] <= v['headroom_gib']: return 'Free memory is at or below the reserved headroom.'
    if llmshare.waiting()['people']: return 'An interactive request is waiting for admission.'
    return ''


def heavy_warning(name=None, held=None):
    """HEAVY_WARNING while a heavy run holds the turn under the batch profile, the one profile that keeps opportunistic
    work running beside it; else ''. held: whether one holds it, for a caller that knows."""
    name = profile() if name is None else name
    if name != 'batch' or _mode(name) != name: return ''
    return HEAVY_WARNING if (heavy.active() if held is None else held) else ''


def view():
    """The profile, the reason an opportunistic submission would run or defer right now, and warning: heavy_warning() or None."""
    name = profile()
    cpu, sample = routing.here(), admission.host_sample()
    v = dict(profile=name, effective=_mode(name), profiles=list(PROFILES), descriptions=dict(PROFILES),
             cpu=cpu.get('busy'), cpu_limit=CPU_LIMIT[name], saturated=bool(cpu.get('saturated')),
             heavy=heavy.active(), power=_power(), total_gib=sample.get('total'), others_gib=sample.get('others'),
             free_gib=admission.free_gib(), headroom_gib=admission.headroom(), gpu_limit_gib=sample.get('limit') or None)
    reason = _defer(v)
    return dict(v, background=not reason, reason=reason or 'Opportunistic work can run.', warning=heavy_warning(name, v['heavy']) or None)


def background():
    """For opt-in work only. No shell commands, model management or request log reads."""
    return view()['background']


def _number(v):
    return type(v) in (int, float) and 0 <= v < math.inf


def _p95(values):
    return sorted(values)[math.ceil(.95 * len(values)) - 1] if values else None


def _measure(rows):
    """The completed local requests' approximate overlapping service intervals, without queue time."""
    waits, contexts, events, completed = [], [], [], []
    people, background = [], []
    for r in rows:
        waits.append(r['waited'])
        (people if r.get('kind') in llmshare.PEOPLE else background).append(r['waited'])
        if _number(r.get('at')): completed.append(r['at'])
        if _number(r.get('ctx')) and r['ctx']: contexts.append(r['ctx'])
        if _number(r.get('at')) and _number(r.get('seconds')) and r['seconds'] > r['waited']:
            events.extend([(r['at'] - (r['seconds'] - r['waited']), 1), (r['at'], -1)])
    active = peak = 0
    for _, change in sorted(events):
        active += change
        peak = max(peak, active)
    def queue(values):
        return dict(samples=len(values), p95_wait_ms=round(_p95(values) * 1000) if values else None)
    return dict(**queue(waits), interactive=queue(people), background=queue(background),
                sample_span_hours=round((max(completed) - min(completed)) / 3600, 2) if completed else None,
                p95_ctx=_p95(contexts), peak_active=peak, room_waits=sum(bool(r.get('wait_for')) for r in rows))


def _advice(v, f, copies, listing):
    """Estimate a trial under the current measurements. Never predict throughput from slot count."""
    from . import models
    if v['effective'] != v['profile']: return 'Defer changes', 'Local serving is suspended.'
    if not v['listing_current']: return 'Measure again', 'The local instance listing is unavailable or stale.'
    if len(copies) != f['replicas']: return 'Check the instance listing', 'Loaded and configured replica counts differ.'
    if any(r.get('parallel') != f['parallel'] or r.get('context') != f['context'] for r in copies):
        return 'Check the model settings', 'Loaded slots or context differ from the configuration.'
    if f['samples'] < MIN_SAMPLES: return 'Collect more samples', f'At least {MIN_SAMPLES} successful local requests are needed.'
    if f['room_waits'] >= f['samples'] * .05:
        return 'Check context budgets', 'At least 5% of requests waited for context or memory. Test lower concurrency.'
    if f['p95_wait_ms'] < 1000: return 'Keep current replicas', 'The p95 admission wait was under one second.'
    if f['background_slots'] < f['parallel']:
        return 'Review the operating profile', 'The profile limits background concurrency. Compare balanced before adding replicas.'
    if f['peak_active'] < f['parallel'] * f['replicas']:
        return 'Measure slot use', 'The sample does not show all configured slots in use at once.'
    if not v['background']: return 'Defer the benchmark', v['reason']
    if not f['p95_ctx'] or v['free_gib'] is None or v['others_gib'] is None or not v['gpu_limit_gib']:
        return 'Measure again', 'Context, free memory, and the GPU limit are needed for a replica estimate.'
    weights = [models.gb(r.get('size')) for r in listing]
    if not all(weights): return 'Measure again', 'One or more loaded model sizes are unknown.'
    # One additional instance at the observed p95 context in every slot. For the GPU, count all
    # loaded weights plus the same load on existing replicas and a context reserve for other families.
    extra = max(models.gb(r['size']) + admission.KEPT + admission.per_token(r) * f['parallel'] * f['p95_ctx'] / 2**30 for r in copies)
    f['extra_gib'] = round(extra, 2)
    if extra + v['headroom_gib'] > v['free_gib']:
        return 'Keep current replicas', 'An additional replica at the measured p95 context would consume reserved host memory.'
    # The host's "others" already includes the smaller embedding engines. Their weights also count
    # against the GPU limit. Check all replicas together even if the existing ones are idle right now.
    chat = llmshare.chat_rows(listing)
    projected = extra * (len(copies) + 1)
    projected += sum(models.gb(r['size']) + admission.KEPT + admission.per_token(r) *
                     (r.get('context') or 32768) * (r.get('parallel') or 4) / 2**30 for r in chat if r not in copies)
    if projected + v['others_gib'] + v['headroom_gib'] > v['total_gib']:
        return 'Keep current replicas', 'At the measured p95 context, all replicas together would consume reserved host memory.'
    embeddings = sum(models.gb(r['size']) for r in listing if r not in chat)
    if projected + admission.OTHER_GPU + embeddings > v['gpu_limit_gib']:
        return 'Keep current replicas', 'The projected working set would exceed the GPU limit.'
    f['candidate_replicas'] = len(copies) + 1
    return 'Benchmark one additional replica', 'Slots filled and p95 admission reached one second. Compare identical tasks before changing the configuration.'


def plan(hours=24, rows=None):
    """Read the published listing and successful local request metadata. Supplied rows cover the stated window."""
    if not _number(hours) or not hours: raise ValueError('hours must be a finite positive number')
    if rows is None: rows = llmshare.requests_log(hours)
    groups = collections.defaultdict(list)
    for r in rows:
        copy = r.get('copy')
        if (r.get('status') != 200 or not isinstance(copy, str) or ' on ' in copy or r.get('peer') or
                r.get('held') or r.get('paused') or (r.get('tries') or 1) != 1 or not _number(r.get('waited'))): continue
        groups[llmshare.family(copy)].append(r)
    llmshare.seed_listing()
    listing = llmshare.listed()
    v = dict(view(), advisory=True, hours=hours, listing_current=0 <= llmshare.listing_age() <= 120, families=[])
    for model, settings in sorted(llmshare.settings().get('families', {}).items()):
        if settings.get('kind') == 'embedding': continue
        copies = [r for r in listing if llmshare.family(r['id']) == model]
        parallel = int(settings.get('parallel') or 4)
        f = dict(model=model, replicas=int(settings.get('copies') or 1), loaded=len(copies), parallel=parallel,
                 context=int(settings.get('context') or 32768), background_slots=background_slots(parallel, v['profile']),
                 extra_gib=None, candidate_replicas=None, **_measure(groups[model]))
        f['recommendation'], f['reason'] = _advice(v, f, copies, listing)
        v['families'].append(f)
    return v


def _cell(cell):
    """Read only metadata from a loadbench cell. Reject incomplete or ambiguous task sets."""
    def count(x): return type(x) is int and x >= 0

    if not (isinstance(cell, dict) and isinstance(cell.get('model'), str) and cell['model'] and
            isinstance(cell.get('think'), bool) and count(cell.get('at_once')) and cell['at_once'] and
            _number(cell.get('wall')) and cell['wall'] and count(cell.get('n')) and cell['n'] and
            isinstance(cell.get('requests'), list) and len(cell['requests']) == cell['n']):
        raise ValueError('expected a complete loadbench cell with wall time and per-request scores')
    tasks, latencies = {}, []
    found = invented = failed = field_exact = exact = unmeasured = 0
    quotes = dict(quoted=0, missing_quotes=0, wrong_quotes=0, duplicate_quotes=0)
    for r in cell['requests']:
        if not (isinstance(r, dict) and all(count(r.get(k)) for k in ('seed', 'found', 'planted', 'invented')) and
                r['found'] <= r['planted'] and _number(r.get('seconds')) and isinstance(r.get('parsed'), bool)):
            raise ValueError('invalid loadbench request measurements')
        if r['seed'] in tasks: raise ValueError('duplicate loadbench memo seed')
        tasks[r['seed']] = r['planted']
        latencies.append(r['seconds'])
        invented += r['invented']
        if any(k in r for k in quotes):
            if (not all(count(r.get(k)) for k in quotes) or r['quoted'] > r['found'] or
                    sum(r[k] for k in quotes) != r['found'] + r['invented']):
                raise ValueError('invalid loadbench quotation counts')
            for k in quotes: quotes[k] += r[k]
        else:
            unmeasured += 1
        if r.get('error') or not r['parsed'] or r.get('finish') != 'stop' or r.get('empty'):
            failed += 1
            continue
        found += r['found']
        if r['found'] == r['planted'] and not r['invented']:
            field_exact += 1
            if r.get('quoted') == r['planted']: exact += 1
    wall = cell['wall']
    reasons = []
    if failed: reasons.append(f'{failed} failed, truncated, or empty responses')
    if invented: reasons.append(f'{invented} invented figures')
    if unmeasured:
        reasons.append(f'{unmeasured} memos lack quotation measurements')
        quotes = dict.fromkeys(quotes)
    if exact != len(tasks): reasons.append(f'{exact} of {len(tasks)} memos matched exactly')
    if not all(tasks.values()): reasons.append('Some memos had no planted figures')
    if cell['at_once'] > len(tasks): reasons.append('Fewer memos than concurrent requests')
    return tasks, dict(model=cell['model'], at_once=cell['at_once'], wall=wall, p95_s=_p95(latencies),
                       found=found, planted=sum(tasks.values()), invented=invented, failed=failed, field_exact=field_exact,
                       exact=exact, reasons=reasons, **quotes,
                       correct_per_s=round(found / wall, 3), exact_per_s=round(exact / wall, 3))


def _recommend(group):
    """Rank exact results only. All qualifying cells solved the same number of memos, so comparing
    wall time directly avoids ties introduced by rounding exact_per_s for display."""
    cells = group['cells']
    layouts = {(c['model'], c['at_once']) for c in cells}
    rejected = {(c['model'], c['at_once']) for c in cells if c['reasons']}
    for c in cells:
        if not c['reasons'] and (c['model'], c['at_once']) in rejected:
            c['reasons'].append('Another measurement of this model and concurrency failed to qualify')
    eligible = [c for c in cells if not c['reasons']]
    group.update(tested=len(cells), qualified=len(eligible), recommendation=None)
    if not eligible:
        group['reason'] = 'No cell qualified. See the coverage and reasons for each cell.'
    elif len(layouts) < 2:
        group['reason'] = 'Only one model and concurrency combination was tested.'
    else:
        duration = min((c['wall'], c['p95_s']) for c in eligible)
        best = [c for c in eligible if (c['wall'], c['p95_s']) == duration]
        if len({(c['model'], c['at_once']) for c in best}) > 1:
            group['reason'] = 'Several layouts tied on exact memos per second and p95 latency.'
            return
        group['recommendation'] = {k: best[0][k] for k in ('report', 'cell', 'model', 'at_once', 'exact_per_s', 'p95_s')}
        group['reason'] = 'Highest exact memos per second among qualifying cells, then lowest p95 latency. Report and cell numbers start at 1.'


def compare(paths):
    """Compare loadbench reports offline. Same synthetic memo seeds, planted counts and token cap.
    Thinking uses a different schema prompt and is compared separately. No inference or log writes.
    """
    groups, reference = {}, None
    for index, path in enumerate(paths, 1):
        with open(path) as f: report = json.load(f)
        if not (isinstance(report, dict) and type(report.get('max_tokens')) is int and report['max_tokens'] > 0
                and isinstance(report.get('cells'), list) and report['cells']):
            raise ValueError('expected a loadbench report with max_tokens and cells')
        for number, cell in enumerate(report['cells'], 1):
            tasks, summary = _cell(cell)
            key = report['max_tokens'], tasks
            if reference is not None and reference != key:
                raise ValueError('loadbench reports must match on memo seeds, planted counts, and max_tokens')
            reference = key
            group = groups.setdefault(cell['think'], dict(think=cell['think'], max_tokens=key[0], n=len(tasks), cells=[]))
            group['cells'].append(dict(summary, report=index, cell=number))
    if not groups or any(len(group['cells']) < 2 for group in groups.values()):
        raise ValueError('provide at least two loadbench cells for each thinking mode')
    for group in groups.values(): _recommend(group)
    return dict(advisory=True, groups=list(groups.values()))
