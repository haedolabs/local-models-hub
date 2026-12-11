"""Mixed-load qualification: measure a checkout, then compare the two independent reports."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import hashlib
import json
import math
from pathlib import Path
import platform
import random
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = dict(type='object', properties=dict(invoice=dict(type='string')), required=['invoice'], additionalProperties=False)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def wait(fn, reason, timeout=30):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = fn()
        if value:
            return value
        time.sleep(.025)
    raise TimeoutError(reason)


def request(url, path, body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    return urllib.request.urlopen(urllib.request.Request(url + path, data=data, headers={
        'Content-Type': 'application/json', **(headers or {})}), timeout=120)


def api(ctx, path, body=None):
    with request(ctx['url'], path, body) as response:
        return json.load(response)


def events(response):
    parts = []
    for line in response:
        line = line.rstrip(b'\r\n')
        if not line and parts:
            yield b'\n'.join(parts)
            parts.clear()
        elif line.startswith(b'data:'):
            parts.append(line[5:].lstrip(b' '))


def infer(ctx, key, number=None, project='extraction', run='mixed'):
    interactive = number is None
    text = 'Reply with the single word OK.' if interactive else (
        f'Extract the invoice number as JSON. Dispatch reference: {int(number) + 19}. '
        f'Invoice number: {number}. The dispatch reference is unrelated.')
    body = dict(model=ctx['model'], stream=interactive, max_tokens=128, temperature=0,
                messages=[dict(role='user', content=f'{key}\n{text}')])
    if not interactive:
        body['response_format'] = dict(type='json_schema', json_schema=dict(name='invoice', strict=True, schema=SCHEMA))
    headers = {'X-Project': project, 'X-Run': run, 'X-Kind': 'chat' if interactive else 'batch',
               'X-Session': ctx['prefix'] + key, 'X-Timeout': '110'}
    start = time.monotonic()
    with request(ctx['url'], '/v1/chat/completions', body, headers) as response:
        if not interactive:
            choice = json.load(response)['choices'][0]
            require(choice.get('finish_reason') == 'stop' and json.loads(choice['message']['content']) == {'invoice': number},
                    f'{key}: incomplete or incorrect extraction')
            return time.monotonic()
        require(response.headers.get_content_type() == 'text/event-stream', f'{key}: expected SSE')
        first, done, finish, answer = None, False, None, ''
        for payload in events(response):
            if payload == b'[DONE]':
                done = True
                break
            event = json.loads(payload)
            require('error' not in event, f'{key}: stream error')
            for choice in event['choices']:
                require(choice.get('index', 0) == 0 and finish is None, f'{key}: unexpected choice after finish or wrong index')
                content = choice['delta'].get('content') or ''
                answer += content
                if first is None and content.strip():
                    first = time.monotonic() - start
                finish = choice.get('finish_reason') or finish
        require(done and finish == 'stop' and first is not None and answer.strip() == 'OK', f'{key}: incomplete or wrong stream')
    row = dict(session=headers['X-Session'], first_content_s=first)
    if 'arrived' in ctx:
        row['client_to_engine_s'] = ctx['arrived'][key] - start
    return row


def controls(ctx, pool):
    scope = dict(project='qualification-held', run='control')
    rid = api(ctx, '/hub/runs', scope)['run_id']
    control = dict(scope, run_id=rid)
    def cli(verb):
        proc = subprocess.run([sys.executable, ctx['cli'], verb, '--run-id', rid],
                              env=ctx['env'], capture_output=True, text=True, timeout=20)
        require(proc.returncode == 0, f'{verb} --run-id failed: {proc.stderr or proc.stdout}')
        return json.loads(proc.stdout)
    api(ctx, '/hub/pause', control)
    held = pool.submit(infer, ctx, 'paused', '11', scope['project'], scope['run'])
    try:
        wait(lambda: any(m.get('state') == 'paused' and m.get('run') == 'control' for m in ctx['inflight']()), 'pause not observed')
        ctx['deploy']()
        status = cli('inspect')
        require(status['run_id'] == rid and status['paused'] and status['blockers'], 'lost run identity or pause at handoff')
        independent_batch(ctx)
        require(not held.done() and 'paused' not in ctx['arrived'], 'pause did not remain effective')
        cli('resume')
    except Exception:
        api(ctx, '/hub/resume', control)
        raise
    held.result()
    require('paused' in ctx['arrived'], 'resumed request never reached engine')
    api(ctx, '/hub/runs', dict(control, end=True))
    successor = api(ctx, '/hub/runs', scope)['run_id']
    require(successor != rid, 'successor reused ended run identity')
    try:
        api(ctx, '/hub/pause', control)
    except urllib.error.HTTPError as e:
        require(e.code in (404, 409), f'unexpected stale control status: {e.code}')
        e.close()
    else:
        raise ValueError('stale pause accepted for successor')
    require(not api(ctx, '/hub/runs?run_id=' + successor)['paused'], 'stale pause affected successor')


def independent_batch(ctx):
    project = Path(ctx['env']['HOME']) / 'qualification-independent'
    project.mkdir()
    def mcp(name, **args):
        msg = dict(jsonrpc='2.0', id=1, method='tools/call', params=dict(name=name, arguments=args))
        proc = subprocess.run([sys.executable, ctx['cli'], 'mcp'], cwd=project,
                              env=dict(ctx['env'], PWD=str(project)), input=json.dumps(msg)+'\n', text=True,
                              capture_output=True, check=True, timeout=30)
        result = json.loads(proc.stdout)['result']
        reply = json.loads(result['content'][0]['text'])
        require(not result['isError'], f'{name}: {reply}')
        return reply
    body = dict(model=ctx['model'], messages=[dict(role='user', content='independent\nInvoice number: 12')],
                response_format=dict(type='json_object'))
    args = dict(jobs=[dict(custom_id='one', method='POST', url='/v1/chat/completions', body=body)],
                run='control', submission_key='independent-invoice')
    receipt = mcp('batch', **args)
    def finished():
        status = mcp('job_status', job=receipt['job'])
        if not status.get('finished'):
            time.sleep(.2)
            return None
        return mcp('job_status', job=receipt['job'], results=True)['results']
    results = wait(finished, 'independent durable batch did not finish', 60)
    require(len(results) == 1 and results[0]['ok'] and results[0]['result'] == {'invoice': '12'},
            f'incorrect independent batch outcome: {results}')
    replay = mcp('batch', **args)
    require(replay['job'] == receipt['job'] and replay['run_id'] == receipt['run_id'], 'lost submission identity')


def priority(ctx, pool):
    def queued(key):
        return wait(lambda: next((m for m in ctx['inflight']() if m.get('session') == ctx['prefix'] + key
                                  and m.get('state') == 'queued' and m.get('cands')), None), f'{key}: never queued')
    hold = pool.submit(infer, ctx, 'hold', '1')
    try:
        wait(lambda: 'hold' in ctx['arrived'], 'slot was never occupied')
        batch = pool.submit(infer, ctx, 'older', '2')
        old = queued('older')
        ctx['deploy']()
        chat = pool.submit(infer, ctx, 'newer')
        new = queued('newer')
        require(old['hub_pid'] != new['hub_pid'], 'both waiters landed on the same worker')
    finally:
        ctx['gate'].set()
    hold.result()
    chat.result()
    batch.result()
    require(ctx['arrived']['newer'] < ctx['arrived']['older'], 'older batch overtook interactive waiter across generations')


def traffic(ctx, settings):
    n, count, workers = (settings[k] for k in ('items', 'chats', 'parallel'))
    rng = random.Random(417)
    numbers = [str(rng.randrange(100000000, 999999999)) for _ in range(n)]
    completed = []
    lock = threading.Lock()
    def batch(i):
        end = infer(ctx, f'batch-{i}', numbers[i])
        with lock:
            completed.append(end)

    chats = []
    start = time.monotonic()
    with ThreadPoolExecutor(workers) as pool, ThreadPoolExecutor(1) as operations:
        futures = [pool.submit(batch, i) for i in range(n)]
        handoff = None
        for i in range(count):
            threshold = (i + 1) * n // (count + 1)
            wait(lambda: len(completed) >= threshold or any(f.done() and f.exception() for f in futures), 'batch stalled', 120)
            for f in futures:
                if f.done():
                    f.result()
            require(n - len(completed) > workers, 'interactive probe arrived after batch backlog drained')
            if i == count // 2 and 'redeploy' in ctx:
                handoff = operations.submit(ctx['redeploy'])
            chats.append(infer(ctx, f'chat-{i}'))
            require(len(completed) < n, 'batch drained during interactive traffic')
        for f in futures:
            f.result()
        if handoff:
            handoff.result()
    end = max(completed)
    require(not handoff or ctx['handoff_end']() < end, 'worker handoff did not finish under load')
    from localmodels import llmshare
    tags = {r['session'] for r in chats}
    def records():
        rows = [r for r in llmshare.requests_log(1) if r.get('session') in tags]
        return rows if len(rows) >= count else None
    rows = wait(records, 'missing interactive admission records')
    require(len(rows) == count and {r['session'] for r in rows} == tags, 'ambiguous admission records')
    by_session = {r['session']: r for r in rows}
    for sample in chats:
        row = by_session[sample['session']]
        require(row['status'] == 200 and row['kind'] == 'chat', 'incorrect attribution or unsuccessful client')
        sample['admission_wait_s'] = row['waited']
    return dict(successes=len(completed), batch_wall_s=end-start, interactive=chats)


def summary(result):
    samples = result['interactive']
    def p95(field):
        values = sorted(r[field] for r in samples)
        require(all(math.isfinite(x) and x >= 0 for x in values), 'invalid latency')
        return values[math.ceil(.95 * len(values))-1]
    out = dict(items_per_s=result['successes']/result['batch_wall_s'], p95_admission_s=p95('admission_wait_s'),
               p95_first_content_s=p95('first_content_s'))
    if 'client_to_engine_s' in samples[0]:
        out['p95_client_to_engine_s'] = p95('client_to_engine_s')
    return out


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='mode', required=True)
    measure = sub.add_parser('measure')
    measure.add_argument('--checkout', type=Path, required=True)
    measure.add_argument('--out', type=Path, required=True)
    measure.add_argument('--smoke', action='store_true')
    measure.add_argument('--live-model', help='measure only the local running gateway with this already-loaded model')
    compare = sub.add_parser('compare')
    for arg in ('baseline', 'candidate'):
        compare.add_argument('--' + arg, required=True, type=Path)
    compare.add_argument('--queue-limit', type=float, help='maximum p95 client-to-engine seconds (default: baseline p95)')
    compare.add_argument('--ttft-limit', type=float, help='maximum p95 first-content seconds (default: baseline p95)')
    control = sub.add_parser('controls', help='pause isolation plus existing CLI/MCP and two-gateway interruption tests')
    control.add_argument('--checkout', required=True, type=Path)
    control.add_argument('--smoke', action='store_true', help='run only pause, handoff, CLI, and stale-generation checks')
    a = parser.parse_args(argv)
    if a.mode == 'compare':
        reports = [json.loads(f.read_text()) for f in (a.baseline, a.candidate)]
        b, c = reports
        require(b['version'].startswith('3.') and b['code'] != c['code'], 'select a separate patched 3.x baseline')
        require(b['settings'] == c['settings'] and b['settings']['mode'] == 'sandbox' and not b['settings']['smoke'],
                'qualification requires comparable full sandbox measurements')
        for r in reports:
            require(r['priority'] and r['loaded_handoff'] and r['result']['successes'] == r['settings']['items'] and
                    len(r['result']['interactive']) == r['settings']['chats'], 'incomplete report')
        base, candidate = [summary(r['result']) for r in reports]
        ratio = candidate['items_per_s'] / base['items_per_s']
        print(json.dumps(dict(throughput_ratio=ratio, baseline=base, candidate=candidate), indent=2))
        queue_limit = base['p95_client_to_engine_s'] if a.queue_limit is None else a.queue_limit
        admission_limit = base['p95_admission_s'] if a.queue_limit is None else a.queue_limit
        ttft_limit = base['p95_first_content_s'] if a.ttft_limit is None else a.ttft_limit
        require(ratio >= .95 and candidate['p95_client_to_engine_s'] <= queue_limit and candidate['p95_admission_s'] <= admission_limit and
                candidate['p95_first_content_s'] <= ttft_limit, 'mixed-load qualification failed')
        return 0
    checkout = a.checkout.resolve()
    require((checkout / 'tests/test_batches.py').is_file(), 'expected a hub checkout with durable batch tests')
    sys.path.insert(0, str(ROOT / 'tests'))
    live = getattr(a, 'live_model', None)
    if a.mode == 'measure':
        require(not a.out.exists() and a.out.parent.is_dir(), 'report needs a new filename in an existing directory')
    if live:
        sys.path.insert(0, str(checkout))
        from localmodels import dash, llmshare
        health = dash.health(fresh=True) or {}
        require(llmshare.HUB == 'http://localhost:1235' or llmshare.HUB == 'http://127.0.0.1:1235', 'local hub port 1235 required')
        require(health.get('code') == dash.deploy_digest(str(checkout)), 'gateway does not match selected checkout')
        require(not llmshare.inflight() and not llmshare.leases(), 'live gateway is in use')
        require(live in [r['id'] for r in llmshare.loaded(fresh=True)], 'model not loaded')
        fixture = nullcontext(dict(url=llmshare.HUB, code=health['code'], model=live))
    else:
        from mixed_fixture import sandbox
        fixture = sandbox(checkout)
    with fixture as ctx:
        ctx['prefix'] = 'mixed-' + uuid.uuid4().hex[:8] + '-'
        with ThreadPoolExecutor(3) as pool:
            if a.mode == 'controls':
                controls(ctx, pool)
            elif not live:
                priority(ctx, pool)
        if a.mode == 'measure':
            from localmodels import VERSION
            settings = dict(mode='local-gateway' if live else 'sandbox', model=ctx['model'], smoke=a.smoke,
                            items=32 if a.smoke else 192, parallel=4, chats=2 if a.smoke else 24,
                            host=platform.node(), python=platform.python_version(),
                            harness=hashlib.sha256(Path(__file__).read_bytes() + (ROOT/'tests/mixed_fixture.py').read_bytes()).hexdigest())
            result = traffic(ctx, settings)
            report = dict(version=VERSION, code=ctx['code'], settings=settings, priority=not live, loaded_handoff=not live,
                          result=result, summary=summary(result))
            with a.out.open('x') as f:
                json.dump(report, f, indent=2)
            print(json.dumps(report['summary'], indent=2))
    if a.mode == 'controls' and not a.smoke:
        for suite in (['tests/test_stateful.py'], ['tests/test_gateway.py', '--transport-only'],
                      ['tests/test_batches.py', 'Durable.test_cli_jsonl_and_mcp', 'Durable.test_two_gateways']):
            subprocess.run([sys.executable, *suite], cwd=checkout, check=True)
    if a.mode == 'controls':
        print('Control smoke passed.' if a.smoke else 'Control and interruption gate passed.')
    return 0
