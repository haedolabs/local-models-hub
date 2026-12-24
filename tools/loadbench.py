#!/usr/bin/env python3
"""loadbench - the loaded model under a document-extraction load, through the gateway: long prompts, long strict-JSON answers,
thinking on and off, in both layouts (two replicas, 8 slots; one instance, 4 slots).

  python3 tools/loadbench.py [--n 16] [--max-tokens 10000] [--family qwen/qwen3.6-35b-a3b] [--cells all|two|one]
                             [--smoke] [--anyway]
  python3 tools/loadbench.py --url http://localhost:2234 --model <id> [--at-once 4] [--n 16] [--think both|on|off] [--label name]
                             one LM Studio directly, bypassing the gateway: another Mac's, through an SSH tunnel
  python3 tools/loadbench.py mixed {measure,compare,controls} --help

Each request: a system prompt naming 40 quantities to extract, a made-up memo of about 9,000 characters with some 55 of
them planted (dates and amounts; the generator knows the answers), and a strict JSON schema for the list of items; up to
--max-tokens tokens of answer; the model card's sampling. Four cells, --n requests each: {two replicas, 8 concurrent; one instance,
4 concurrent} x {thinking on; thinking off}. The one-instance cell pins every request to the second replica (<family>:2), so
nothing is unloaded and the first replica idles, which is the same for throughput. Per cell it prints: wall time, completion and
prompt tokens a second in all, seconds a request (median, p90), empty answers, recall of planted quantity/value pairs,
unmatched items, and exact source sentences for the reported pairs. All cells use the same seeded memos. It holds a 'test' lease and refuses to start while a batch is using
the models (--anyway: start regardless). --smoke: two short requests in one cell, to check the tool itself. Report:
~/Library/Logs/LocalModels/loadbench-<time>.json. Run it when the model or the engine changes; GUIDE.md keeps what it found.
--url measures one LM Studio directly (another Mac's, say, through `ssh -L 2234:127.0.0.1:1234 <that Mac>`): the same
requests and scoring, two cells (one instance, --at-once requests at a time, thinking on and off), no lease and no hub,
so the numbers compare with the one-instance cells of a run through the gateway.

  python3 tools/loadbench.py --memory [--copy <id>] [--sizes 16000,32000,48000] [--at-once-list 1,2,4] [--answer 256]
                             [--floor 12] [--max-context 140000] [--direct] [--anyway]
                             the memory an instance takes for the context it holds: for each prompt size and number at
                             once (fresh memos, so no prompt cache serves them; thinking off; a short answer), pinned to
                             one instance (the family's second replica by default), its engine's physical footprint every
                             0.5 s (proc_pid_rusage, which does not stop the process) against its footprint at rest, with
                             the Mac's free memory; cells in order of the context they hold, and none started once free
                             memory has fallen below --floor GiB, nor any holding more than --max-context tokens. --direct
                             sends them to LM Studio itself (each holding one of the hub's slot locks), for a maintenance
                             window, when the gateway refuses new requests and the instance manager recycles nothing.
                             Report: ~/Library/Logs/LocalModels/loadbench-memory-<time>.json.
"""
import argparse, collections, concurrent.futures as cf, contextlib, http.client, json, os, random, re, statistics, subprocess, sys, threading, time, urllib.error, urllib.request

if __name__ == '__main__' and sys.argv[1:2] == ['mixed']:
    from mixed_load import main as mixed_main
    sys.exit(mixed_main(sys.argv[2:]))

HOME = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HOME)
from localmodels import agent, llmshare

QUANTITIES = [('order total', 'money'), ('deposit paid', 'money'), ('delivery date', 'date'), ('monthly fee', 'money'),
              ('contract start date', 'date'), ('contract end date', 'date'), ('security deposit', 'money'), ('appraised value', 'money'),
              ('inspection date', 'date'), ('loan amount', 'money'), ('interest reserve', 'money'), ('maturity date', 'date'),
              ('insurance premium', 'money'), ('policy renewal date', 'date'), ('repair estimate', 'money'), ('invoice total', 'money'),
              ('invoice date', 'date'), ('payment received', 'money'), ('payment date', 'date'), ('outstanding balance', 'money'),
              ('late fee', 'money'), ('notice date', 'date'), ('review date', 'date'), ('setup fee', 'money'), ('quoted price', 'money'),
              ('quote date', 'date'), ('consulting retainer', 'money'), ('filing fee', 'money'), ('kickoff date', 'date'),
              ('handover date', 'date'), ('budget approved', 'money'), ('tax assessment', 'money'), ('assessment date', 'date'),
              ('escrow balance', 'money'), ('wire transfer', 'money'), ('transfer date', 'date'), ('commission paid', 'money'),
              ('shipping costs', 'money'), ('final inspection date', 'date'), ('refund issued', 'money')]
MONEY = ['The {q} was recorded as {v}.', 'According to the file, the {q} stands at {v}.', 'Note that the {q} came to {v} in all.',
         'The ledger shows the {q} as {v}, which nobody disputed.', 'Finance confirmed the {q}: {v}.',
         'As of that week the {q} was {v}, up from the earlier figure.', 'The {q} ({v}) appears on page two of the schedule.']
DATES = ['The {q} was {v}.', 'Both teams agreed that the {q} would be {v}.', 'Per the notice, the {q} is {v}.',
         'The {q} was moved to {v} at the request of the supplier.', 'The file lists the {q} as {v}.', 'On the calendar the {q} shows as {v}.']
FILLER = ['The correspondence that followed was routine and added nothing of substance to the record.',
          'Both teams exchanged drafts over the next several days without reaching a final form.',
          'The site manager noted that the contractor had been cooperative throughout the process.',
          'A copy of the signed agreement is kept with the original file in the office.',
          'The inspector described the roof as serviceable and the gutters as in need of cleaning.',
          'Nothing in the later letters changed the position either side had taken at the outset.',
          'The adjuster asked for photographs, which were supplied the same afternoon.',
          'The coordinator acknowledged receipt and said the item would be scheduled in due course.',
          'The accountant reconciled the statements and found no further discrepancies.',
          'Both teams agreed to continue discussions after the holiday.']
MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December']
SCHEMA = {'type': 'object', 'properties': {'items': {'type': 'array', 'items': {'type': 'object', 'properties': {
    'quantity': {'type': 'string'}, 'value': {'type': 'string'}, 'quote': {'type': 'string'}}, 'required': ['quantity', 'value', 'quote']}}},
    'required': ['items']}
SYSTEM = ('You extract named quantities from a memo. The quantities you look for: ' + '; '.join(f'{q} (a {k})' for q, k in QUANTITIES)
          + '. List every mention of any of them, once per mention: the quantity, its value as written, and the sentence it is in. '
            'Report nothing that is not one of these quantities. Answer as JSON matching the schema, and nothing else.')
_tag = {}


# ---------------------------------------------------------------- the memo, with the answers known
def date_forms(y, m, d):
    return [f'{d} {MONTHS[m - 1]} {y}', f'{MONTHS[m - 1]} {d}, {y}', f'{y}-{m:02d}-{d:02d}', f'{m}/{d}/{y}']


def memo(seed, chars=13000, planted_share=0.5):
    """-> (text, planted [{quantity, kind, value, forms, quote}]): about chars characters, planted_share of its sentences a fact."""
    rnd, parts, planted, n = random.Random(seed), [], [], 0
    while n < chars:
        if rnd.random() < planted_share:
            q, kind = rnd.choice(QUANTITIES)
            if kind == 'money':
                v = f'${rnd.randrange(500, 2_000_000, 50):,}' + (f'.{rnd.randrange(1, 99):02d}' if rnd.random() < 0.3 else '')
                s, forms = rnd.choice(MONEY).format(q=q, v=v), [v]
            else:
                y, m, d = rnd.randrange(2019, 2027), rnd.randrange(1, 13), rnd.randrange(1, 29)
                forms = date_forms(y, m, d); v = rnd.choice(forms)
                s = rnd.choice(DATES).format(q=q, v=v)
            planted.append(dict(quantity=q, kind=kind, value=v, forms=forms, quote=s))
        else: s = rnd.choice(FILLER)
        parts.append(s); n += len(s) + 1
        if rnd.random() < 0.12: parts.append('\n\n')
    return ' '.join(parts).replace(' \n\n ', '\n\n'), planted


def norm(s):
    value = ' '.join(s.casefold().split())
    if re.fullmatch(r'\$?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?', value):
        value = value.lstrip('$').replace(',', '')
        if '.' in value: value = value.rstrip('0').rstrip('.')
    return value.replace(', ', ' ')


def score(items, planted, *, evidence=False):
    """Count field matches and verbatim sentences independently, once per source occurrence."""
    aliases, fields, sentences = {}, collections.Counter(), collections.Counter()
    for fact in planted:
        name = norm(fact['quantity'])
        forms = frozenset(norm(f) for f in fact['forms'])
        pair = (name, forms)
        for value in forms: aliases[name, value] = pair
        fields[pair] += 1
        if fact.get('quote'): sentences[pair, fact['quote']] += 1
    found = quoted = missing = wrong = duplicate = 0
    for item in items:
        pair = aliases.get((norm(item['quantity']), norm(item['value'])))
        if fields[pair]:
            fields[pair] -= 1
            found += 1
        quote = item.get('quote')
        if not isinstance(quote, str) or not quote.strip(): missing += 1
        elif (pair, quote) not in sentences: wrong += 1
        elif not sentences[pair, quote]: duplicate += 1
        else:
            sentences[pair, quote] -= 1
            quoted += 1
    if not evidence: return found, len(items) - found
    return dict(found=found, invented=len(items) - found, quoted=quoted, missing_quotes=missing,
                wrong_quotes=wrong, duplicate_quotes=duplicate)


# ---------------------------------------------------------------- one request, through the gateway (or --url, direct)
BASE = {'url': llmshare.HUB}


def ask(model, text, think, max_tokens, tag):
    body = dict(model=model, max_tokens=max_tokens, **agent.SAMPLING,
                messages=[{'role': 'system', 'content': SYSTEM}, {'role': 'user', 'content': 'Extract every quantity from this memo as JSON.\n\n' + text}])
    # A strict schema with thinking on answers empty: LM Studio holds the thinking to the schema too, so the model writes
    # {"items": []} as its reasoning and stops (as agent.py measured). With thinking on, the schema goes in the prompt and
    # the answer is read as plain JSON, as the agent does.
    if think: body['messages'][-1]['content'] += '\n\nAnswer with one JSON object matching this schema, and nothing else:\n' + json.dumps(SCHEMA)
    else: body.update(agent.THINK_OFF, response_format={'type': 'json_schema', 'json_schema': {'name': 'items', 'strict': True, 'schema': SCHEMA}})
    req = urllib.request.Request(BASE['url'] + '/v1/chat/completions', data=json.dumps(body).encode(), headers={
        'Content-Type': 'application/json', 'X-Project': 'local-models', 'X-Kind': 'test', 'X-Session': tag})
    t0 = time.time()
    try:
        with llmshare.urlopen(req, timeout=3600) as response: r = json.load(response)
        choice = r['choices'][0]
        m = choice['message']
        if not isinstance(m, dict): raise ValueError('invalid chat message')
        err = None
    except urllib.error.HTTPError as e:
        err = f'HTTP {e.code}'
        e.close()
    except (OSError, http.client.HTTPException) as e: err = f'request failed ({type(e).__name__})'
    except (ValueError, IndexError, KeyError, TypeError) as e: err = f'invalid completion response ({type(e).__name__})'
    if err: r, choice, m = {}, {}, {}
    obj = agent.reply_json(m, choice.get('finish_reason'), 'object', prose=think)
    parsed = agent.valid(obj, SCHEMA)
    if not parsed and not err: err = 'answer did not match the extraction schema'
    items = obj.get('items') if isinstance(obj, dict) else None
    # A missing quotation still counts against fidelity when the other fields can be scored.
    if not isinstance(items, list) or not all(isinstance(item, dict) and isinstance(item.get('quantity'), str)
                                             and isinstance(item.get('value'), str) for item in items):
        items = []
    u = r.get('usage') or {}
    return dict(seconds=round(time.time() - t0, 1), items=items, parsed=parsed, prompt=u.get('prompt_tokens') or 0,
                completion=u.get('completion_tokens') or 0, reasoning=(u.get('completion_tokens_details') or {}).get('reasoning_tokens') or 0,
                finish=choice.get('finish_reason'), error=err)


def cell(name, model, at_once, think, n, max_tokens, run_id):
    memos = [memo(i) for i in range(n)]
    results, t0 = [None] * n, time.time()

    def one(i):
        tag = f'loadbench-{name}-{i}-{run_id}'
        _tag[threading.get_ident()] = tag
        text, planted = memos[i]
        r = ask(model, text, think, max_tokens, tag)
        r.update(score(r['items'], planted, evidence=True))
        r.update(tag=tag, seed=i, planted=len(planted), n_items=len(r['items']),
                 empty=r['parsed'] and not r['items'] and r['finish'] != 'length' and not r['error'])   # a well-formed answer with nothing in it
        r.pop('items')
        results[i] = r
        print(f"    {name} #{i + 1:>2}: {r['seconds']:>6.1f} s · {r['completion']:>5} tokens written ({r['reasoning']} thinking) · "
              f"{r['n_items']:>3} items, {r['found']} of {len(planted)} planted found, {r['invented']} unmatched, "
              f"{r['quoted']} exact quotes" + (f" · {r['error']}" if r['error'] else '')
              + (' · EMPTY' if r['empty'] else ''), flush=True)
    with cf.ThreadPoolExecutor(max_workers=at_once) as ex: list(ex.map(one, range(n)))
    wall = time.time() - t0
    rs = [r for r in results if r]
    secs = sorted(r['seconds'] for r in rs)
    comp, prom = sum(r['completion'] for r in rs), sum(r['prompt'] for r in rs)
    # Token generation has a measured rate even when the resulting extraction is incomplete.
    rates = [r['completion'] / r['seconds'] for r in rs if r['seconds'] > 0 and r['completion'] >= 50]
    busy = round(at_once * sum(rates) / len(rates), 1) if rates else 0.0
    return dict(cell=name, model=model, at_once=at_once, think=think, n=n, wall=round(wall, 1), completion_per_s=round(comp / wall, 1), prompt_per_s=round(prom / wall, 1),
                busy_completion_per_s=busy, per_request_per_s=round(busy / at_once, 1),
                completion=comp, prompt=prom, median_s=secs[len(secs) // 2] if secs else None, p90_s=secs[int(len(secs) * 0.9)] if secs else None,
                empty=sum(r['empty'] for r in rs), errors=sum(1 for r in rs if r['error']), cut_off=sum(1 for r in rs if r['finish'] == 'length'),
                **{k: sum(r[k] for r in rs) for k in ('planted', 'found', 'invented', 'quoted', 'missing_quotes', 'wrong_quotes', 'duplicate_quotes')},
                items=sum(r['n_items'] for r in rs), requests=rs)


# ---------------------------------------------------------------- --memory: what an instance takes for the context it holds
CHARS_PER_TOKEN = 4.0          # the memos read at about 4 characters a token (measured: 13,000 characters and the instructions, ~3,500 tokens)


def engine_of(copy):
    """(pid, footprint bytes) of the LM Studio engine serving this instance: the engine process that started closest
    before the hub saw the instance loaded (keeper.json), or (None, None)."""
    from localmodels import admission, crashes
    since = ((crashes._read(fresh=True).get('seen') or {}).get(copy) or {}).get('since')
    eng = admission.engines()
    if not since or not eng: return None, None
    starts = {}
    for line in subprocess.run(['ps', '-o', 'pid=,etime=', '-p', ','.join(map(str, eng))], capture_output=True, text=True).stdout.splitlines():
        p = line.split()
        if len(p) < 2: continue
        e, d = p[1], 0
        if '-' in e: d, e = e.split('-'); d = int(d)
        parts = [int(x) for x in e.split(':')]
        while len(parts) < 3: parts.insert(0, 0)
        starts[int(p[0])] = time.time() - (d * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2])
    pid = min(starts, key=lambda q: abs(starts[q] - since), default=None)
    return (pid, eng.get(pid)) if pid and abs(starts[pid] - since) < 180 else (None, None)


def memory(a):
    """--memory: each cell's peak footprint against the context it holds (module docstring)."""
    from localmodels import admission, dash, models
    fams = llmshare.settings().get('families') or {}
    family = a.family or next(iter(fams), None)
    copies = llmshare.copies(family, fresh=True) if family else []
    copy = a.copy or next((c for c in copies if c != family), None) or (copies[0] if copies else None)
    if not copy: sys.exit('no instance loaded')
    pid, foot = engine_of(copy)
    if not pid: sys.exit(f'the engine process of {copy} could not be told apart (keeper.json has no load time for it near any engine\'s start)')
    weights = models.gb(next((r['size'] for r in llmshare.loaded() if r['id'] == copy), '0 GB'))
    sizes = [int(x) for x in a.sizes.split(',') if x.strip()]
    cells = sorted(((s, n) for s in sizes for n in (int(x) for x in a.at_once_list.split(',') if x.strip()) if s * n <= a.max_context),
                   key=lambda c: (c[0] * c[1], c[1]))
    print(f'{copy}: engine pid {pid}, {foot / 2**30:.2f} GiB now ({weights:.2f} GiB of weights); cells {cells}; stop below {a.floor} GiB free')
    out, run_id, seed = [], int(time.time()), 50_000

    def rest():                                            # the instance idle (nothing of the gateway's in flight on it), then its footprint
        for _ in range(240):
            if not [m for m in llmshare.inflight() if m.get('copy') == copy]: break
            time.sleep(0.5)
        time.sleep(2)
        return admission._footprint(pid) or 0

    with llmshare.lease('local-models', [family], 'test'):
        for size, n in cells:
            free = models.free_gb()
            if free < a.floor: print(f'  stop: {free:.1f} GiB free < {a.floor} GiB'); break
            if engine_of(copy)[0] != pid: print(f'  stop: {copy} was reloaded (a recycle or a crash): its engine changed'); break
            them = sorted({d.get('project') or '?' for d in llmshare.leases() if d.get('project') != 'local-models'})
            if them and not a.anyway: print(f"  stop: another run is using the models now ({', '.join(them)})"); break
            idle = rest()
            texts = [memo(seed + k, chars=int(size * CHARS_PER_TOKEN))[0] for k in range(n)]; seed += n
            results, peak, low, gpu_peak, done = [None] * n, idle, free, 0.0, threading.Event()

            def one(k):
                body = dict(model=copy, max_tokens=a.answer, **agent.SAMPLING, **agent.THINK_OFF,
                            messages=[{'role': 'system', 'content': 'Summarize the memo in three sentences.'}, {'role': 'user', 'content': texts[k]}])
                req = urllib.request.Request((llmshare.LMSTUDIO if a.direct else llmshare.HUB) + '/v1/chat/completions', data=json.dumps(body).encode(), headers={
                    'Content-Type': 'application/json', 'X-Project': 'local-models', 'X-Kind': 'test', 'X-Session': f'loadbench-memory-{run_id}'})
                t0 = time.time()
                try:
                    with (llmshare.slot(copy) if a.direct else contextlib.nullcontext()):   # straight to LM Studio: one of the hub's slots
                        r = json.load(llmshare.urlopen(req, timeout=3600))
                    u, err = r.get('usage') or {}, None
                except (OSError, ValueError) as e: u, err = {}, f'{type(e).__name__}: {e}'
                results[k] = dict(prompt=u.get('prompt_tokens') or 0, completion=u.get('completion_tokens') or 0, seconds=round(time.time() - t0, 1), error=err)

            ths = [threading.Thread(target=one, args=(k,)) for k in range(n)]
            t0 = time.time()
            for th in ths: th.start()
            while any(th.is_alive() for th in ths):
                f = admission._footprint(pid) or 0
                peak = max(peak, f)
                try: used, total = dash.memory(); low = min(low, total - used)
                except (OSError, ValueError): pass
                time.sleep(0.5)
            ctx = sum(r['prompt'] + r['completion'] for r in results if r)
            c = dict(size=size, at_once=n, prompt=[r['prompt'] for r in results], context=ctx, seconds=round(time.time() - t0, 1),
                     errors=[r['error'] for r in results if r['error']], idle_gib=round(idle / 2**30, 2), peak_gib=round(peak / 2**30, 2),
                     above_weights=round(peak / 2**30 - weights, 2), above_idle=round((peak - idle) / 2**30, 2), min_free_gib=round(low, 1))
            out.append(c)
            print(f"  {n} x {size:,}: {ctx:,} tokens held at once · {c['seconds']} s · footprint at rest {c['idle_gib']} GiB, peak {c['peak_gib']} "
                  f"(+{c['above_idle']} over rest, +{c['above_weights']} over the weights) · least free {c['min_free_gib']} GiB"
                  + (f" · errors: {c['errors']}" if c['errors'] else ''), flush=True)
    pts = [(c['context'], c['above_idle']) for c in out if c['context'] and not c['errors']]
    if len(pts) >= 2:
        mx, my = sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)
        sxx = sum((p[0] - mx) ** 2 for p in pts)
        k = sum((p[0] - mx) * (p[1] - my) for p in pts) / sxx if sxx else 0
        print(f'\n  peak over rest = {my - k * mx:.2f} GiB + {k * 2**30 / 1024:.0f} KiB per token held (least squares over {len(pts)} cells)')
    os.makedirs(os.path.expanduser('~/Library/Logs/LocalModels'), exist_ok=True)
    path = os.path.expanduser(f"~/Library/Logs/LocalModels/loadbench-memory-{time.strftime('%Y%m%d-%H%M')}.json")
    json.dump(dict(copy=copy, pid=pid, weights_gib=weights, at=run_id, cells=out), open(path, 'w'), indent=1)
    print(f'report: {path}')
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--n', type=int, default=16); ap.add_argument('--max-tokens', type=int, default=10000)
    ap.add_argument('--family'); ap.add_argument('--cells', default='all', choices=['all', 'two', 'one'])
    ap.add_argument('--smoke', action='store_true'); ap.add_argument('--anyway', action='store_true')
    ap.add_argument('--url'); ap.add_argument('--model'); ap.add_argument('--at-once', type=int, default=4); ap.add_argument('--label', default='remote')
    ap.add_argument('--think', default='both', choices=['both', 'on', 'off'], help='with --url: which thinking cells to run')
    ap.add_argument('--memory', action='store_true'); ap.add_argument('--copy'); ap.add_argument('--sizes', default='16000,32000,48000')
    ap.add_argument('--at-once-list', default='1,2,4'); ap.add_argument('--answer', type=int, default=256); ap.add_argument('--floor', type=float, default=12.0)
    ap.add_argument('--max-context', type=int, default=140000); ap.add_argument('--direct', action='store_true')
    a = ap.parse_args()
    if a.url: return straight(a)
    if not llmshare.hub_up(fresh=True): sys.exit("gateway down: localmodels start")
    busy = [d for d in llmshare.leases() if d.get('kind') == 'batch']
    if busy and not a.anyway:
        print('a batch is using the models (' + ', '.join(sorted({d.get('project') or '?' for d in busy})) + '): try later, or --anyway'); return 3
    if a.memory: return memory(a)
    fams = llmshare.settings().get('families') or {}
    family = a.family or next(iter(fams), None) or next((llmshare.family(r['id']) for r in llmshare.loaded(fresh=True)), None)
    if not family: sys.exit('no model loaded')
    loaded = [r['id'] for r in llmshare.loaded(fresh=True) if llmshare.family(r['id']) == family]
    copies = llmshare.copies(family, fresh=True)
    second = next((c for c in copies if c != family), None)
    per_copy = llmshare.parallel_of(copies[0]) if copies else 4
    cells = []
    if a.cells in ('all', 'two') and len(loaded) >= 2:
        cells += [(f'two-copies-x{per_copy * len(loaded)}-on', family, per_copy * len(loaded), True), (f'two-copies-x{per_copy * len(loaded)}-off', family, per_copy * len(loaded), False)]
    elif a.cells == 'two': print(f'{family} is loaded once: no two-copy cell'); return 1
    if a.cells in ('all', 'one'):
        pin = second or family
        cells += [(f'one-copy-x{per_copy}-on', pin, per_copy, True), (f'one-copy-x{per_copy}-off', pin, per_copy, False)]
    n, max_tokens = (2, 600) if a.smoke else (a.n, a.max_tokens)
    if a.smoke: cells = cells[-1:]
    run_id, t0, out = int(time.time()), time.time(), []
    print(f'{family}: {len(loaded)} cop{"y" if len(loaded) == 1 else "ies"} loaded ({", ".join(loaded)}); {len(cells)} cells, {n} requests each, '
          f'up to {max_tokens} tokens an answer' + (' (smoke)' if a.smoke else ''))
    with llmshare.lease('local-models', [family], 'test'):
        for name, model, at_once, think in cells:
            print(f'\n  {name}: {at_once} at once on {model}, thinking {"on" if think else "off"}')
            c = cell(name, model, at_once, think, n, max_tokens, run_id)
            out.append(c)
            print(f"  -> {c['wall']:.0f} s wall · {c['busy_completion_per_s']} tokens/s written while every slot is busy ({c['per_request_per_s']} a request; "
                  f"{c['completion_per_s']} over the wall time) + {c['prompt_per_s']} prompt tokens/s · a request: median {c['median_s']} s, p90 {c['p90_s']} s · "
                  f"{c['empty']} empty, {c['errors']} errors, {c['cut_off']} cut off at max tokens · "
                  f"recall {c['found']}/{c['planted']} ({100 * c['found'] / max(1, c['planted']):.0f}%), {c['invented']} unmatched of {c['items']} items, "
                  f"{c['quoted']} exact quotes", flush=True)
    time.sleep(1)
    rows = {r.get('session'): r for r in llmshare.requests_log((time.time() - t0) / 3600 + 0.1) if str(r.get('session', '')).startswith('loadbench-')}
    for c in out:
        for r in c['requests']:
            d = rows.get(r['tag']) or {}
            r['waited'], r['copy'] = d.get('waited'), d.get('copy')
    print('\nsummary:')
    print(f"  {'cell':<22} {'wall s':>7} {'busy w/s':>9} {'wall w/s':>9} {'prompt/s':>9} {'median s':>9} {'p90 s':>7} {'empty':>6} {'errors':>7} {'cut':>4} {'recall':>7} {'unmatched':>9} {'quotes':>7}")
    for c in out:
        print(f"  {c['cell']:<22} {c['wall']:>7.0f} {c['busy_completion_per_s']:>9.1f} {c['completion_per_s']:>9.1f} {c['prompt_per_s']:>9.1f} {c['median_s'] or 0:>9.1f} "
              f"{c['p90_s'] or 0:>7.1f} {c['empty']:>6} {c['errors']:>7} {c['cut_off']:>4} {100 * c['found'] / max(1, c['planted']):>6.0f}% {c['invented']:>9} {c['quoted']:>7}")
    print('  busy w/s: tokens written a second while every slot is busy (each request\'s own pace x slots); wall w/s: over the whole cell, tail included')
    os.makedirs(os.path.expanduser('~/Library/Logs/LocalModels'), exist_ok=True)
    path = os.path.expanduser(f"~/Library/Logs/LocalModels/loadbench-{time.strftime('%Y%m%d-%H%M')}.json")
    json.dump(dict(family=family, loaded=loaded, at=round(t0), n=n, max_tokens=max_tokens, minutes=round((time.time() - t0) / 60, 1), cells=out), open(path, 'w'), indent=1)
    print(f'\n{(time.time() - t0) / 60:.1f} minutes · report: {path}')
    return 0


def straight(a):
    """--url: one LM Studio measured straight, two cells (thinking on, off), --at-once requests at a time on --model."""
    if not a.model: sys.exit('--url needs --model: the model id that server lists (curl <url>/v1/models)')
    BASE['url'] = a.url.rstrip('/')
    try: ids = [m['id'] for m in json.load(llmshare.urlopen(BASE['url'] + '/v1/models', timeout=10)).get('data', [])]
    except (OSError, ValueError) as e: sys.exit(f"{BASE['url']} does not answer: {e}")
    if a.model not in ids: sys.exit(f"{a.model} is not loaded there; it lists: {', '.join(ids) or 'nothing'}")
    n, max_tokens = (2, 600) if a.smoke else (a.n, a.max_tokens)
    cells = [(f'{a.label}-x{a.at_once}-on', True), (f'{a.label}-x{a.at_once}-off', False)]
    cells = [c for c in cells if a.think == 'both' or (a.think == 'on') == c[1]][-1 if a.smoke else 0:]
    run_id, t0, out = int(time.time()), time.time(), []
    print(f"{a.model} at {BASE['url']}, straight: {len(cells)} cells, {n} requests each, {a.at_once} at once, up to {max_tokens} tokens an answer")
    for name, think in cells:
        print(f"\n  {name}: {a.at_once} at once, thinking {'on' if think else 'off'}")
        c = cell(name, a.model, a.at_once, think, n, max_tokens, run_id)
        out.append(c)
        print(f"  -> {c['wall']:.0f} s wall · {c['busy_completion_per_s']} tokens/s written while every slot is busy · {c['prompt_per_s']} prompt tokens/s · "
              f"median {c['median_s']} s · {c['empty']} empty, {c['errors']} errors · recall {c['found']}/{c['planted']}, "
              f"{c['quoted']} exact quotes", flush=True)
    os.makedirs(os.path.expanduser('~/Library/Logs/LocalModels'), exist_ok=True)
    path = os.path.expanduser(f"~/Library/Logs/LocalModels/loadbench-{a.label}-{time.strftime('%Y%m%d-%H%M')}.json")
    json.dump(dict(url=BASE['url'], model=a.model, at=round(t0), n=n, max_tokens=max_tokens, minutes=round((time.time() - t0) / 60, 1), cells=out), open(path, 'w'), indent=1)
    print(f'\n{(time.time() - t0) / 60:.1f} minutes · report: {path}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
