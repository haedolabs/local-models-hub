#!/usr/bin/env python3
"""The agent engine (localmodels/agent.py) with a scripted model, no request sent anywhere: tries again when the model is
down, gives up on a genuine error, asks once more for an answer that lists nothing, keeps thinking off for the schema step,
grows the room for an answer cut off (and starts the next job of its kind with it), keeps labels distinct, and never lets one
job take the batch down.
`localmodels check` runs it; so can you: python3 tests/test_agent.py
"""
import contextlib, email.message, io, json, os, shutil, sys, tempfile, time, urllib.error
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _sandbox  # noqa: E402  (first: the state folder, port, LM Studio and lms point into a temporary folder)
from localmodels import agent, llmshare

ok = []


def t(name, good, note=''):
    ok.append(bool(good)); print(f"  {'ok  ' if good else 'FAIL'} {name}" + (f': {note}' if note else ''))


class Script:
    """agent.post stand-in: answers in order; an entry is the message (dict) or an exception to raise; remembers each request."""
    def __init__(self, answers): self.answers, self.calls = list(answers), []

    def __call__(self, path, body, project, kind='batch', timeout=3600, headers=None):
        self.calls.append(dict(body=json.loads(json.dumps(body)), headers=dict(headers or {}), kind=kind))
        a = self.answers.pop(0) if self.answers else dict(content='done')
        if isinstance(a, Exception): raise a
        msg = {k: v for k, v in a.items() if k not in ('finish', 'reasoning')}
        return dict(choices=[dict(message=msg, finish_reason=a.get('finish', 'stop'))],
                    usage=dict(prompt_tokens=100, completion_tokens=10, completion_tokens_details=dict(reasoning_tokens=a.get('reasoning', 0))))


def http_error(code, body, retry_after=None):
    h = email.message.Message()
    if retry_after: h['Retry-After'] = str(retry_after)
    return urllib.error.HTTPError('http://localhost:1235/v1/chat/completions', code, 'x', h, io.BytesIO(body.encode()))


SCHEMA = {'type': 'object', 'properties': {'items': {'type': 'array', 'items': {'type': 'string'}}}, 'required': ['items']}
NO_TOOLS = lambda job: []
NO_CALL = lambda n, a, j: dict(ok=False)


def main():
    box = tempfile.mkdtemp(prefix='localmodels-agenttest-')
    try:
        run(box)
        test_profiles()
        test_ask(box)
        test_review_retry()
        test_reuse(box)
        test_loadbench()
    finally: shutil.rmtree(box, ignore_errors=True)
    t('no hub path points into the live state folder (tests/_sandbox.py)', not _sandbox.stray(), _sandbox.stray())
    print(f'{sum(ok)} of {len(ok)} ok')
    return 0 if all(ok) else 1


def run(box):
    for name in ('SLOTS', 'LEASES', 'INFLIGHT'): setattr(llmshare, name, os.path.join(box, name.lower()))
    from localmodels import names as _names, peers as _peers           # never this Mac's live settings, names or peers
    llmshare.MODELS, _names.FILE = os.path.join(box, 'models.json'), os.path.join(box, 'names.json')   # (the repo's defaults apply)
    _peers.STATE, _peers.TOKEN_FILE = os.path.join(box, 'link.json'), os.path.join(box, 'peer-token')
    llmshare.hub_post = lambda *a, **k: None                   # never the real door from a test
    agent.context_of = lambda m: 32768
    agent.RETRY_WAITS = (1, 1, 1)
    logs = os.path.join(box, 'agents')

    print('the agent engine: when the model is down')
    s = Script([http_error(503, 'the model did not answer (crashed); the hub is bringing it back', retry_after=1), dict(content='fine')]); agent.post = s
    t0 = time.time()
    r = agent.run_job(dict(label='a', prompt='say fine'), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('a 503 with Retry-After: waits that long and asks again', r['ok'] and r['answer'] == 'fine' and r['usage']['retries'] == 1 and len(s.calls) == 2 and time.time() - t0 >= 1, (r.get('error'), len(s.calls)))
    t('every request names its step for the dash (X-Step)', s.calls[0]['headers'].get('X-Step', '').startswith('a: '), s.calls[0]['headers'])
    t('a retry step includes the status but no upstream diagnostic', '503' in s.calls[1]['headers']['X-Step'] and 'did not answer' not in s.calls[1]['headers']['X-Step'])
    posted = []
    llmshare.hub_post = lambda path, body=None, timeout=5: posted.append((path, body))
    s = Script([dict(content='one'), dict(content='two')]); agent.post = s
    agent.batch([dict(label='p1', prompt='x'), dict(label='p2', prompt='y')], 'm', NO_TOOLS, NO_CALL, 'test', parallel=1, out_dir=os.path.join(box, 'phased'),
                quiet=True, run='survey', phase='D')
    llmshare.hub_post = lambda *a, **k: None
    hs = [c['headers'] for c in s.calls]
    t('a batch in a run\'s phase: each request names the run and phase, its size, and the items done before it',
      [(h.get('X-Run'), h.get('X-Phase'), h.get('X-Phase-Total'), h.get('X-Phase-Done')) for h in hs] == [('survey', 'D', '2', '0'), ('survey', 'D', '2', '1')], hs)
    t('and declares its phase and size to the hub (POST /hub/runs)', ('/hub/runs', dict(run='survey', phases=[dict(name='D', items=2)], project='test', end=False)) in posted, posted)
    t('each request still names its own step (X-Step)', all(h.get('X-Step', '').startswith(('p1: ', 'p2: ')) for h in hs), hs)
    s = Script([http_error(400, '{"error": "Error: The model has crashed without additional information."}'), dict(content='fine')]); agent.post = s
    r = agent.run_job(dict(label='b', prompt='x'), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t("LM Studio's 400 'the model has crashed': asked again", r['ok'] and r['usage']['retries'] == 1, r.get('error'))
    s = Script([http_error(400, '{"error": {"message": "Invalid messages"}}'), dict(content='never')]); agent.post = s
    r = agent.run_job(dict(label='c', prompt='x'), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('a genuine 400: no retry, the error kept', not r['ok'] and 'HTTP 400' in r['error'] and len(s.calls) == 1 and r['usage']['retries'] == 0, r.get('error'))
    s = Script([urllib.error.URLError(ConnectionRefusedError('refused')), http_error(502, "LM Studio's server is not answering"), dict(content='fine')]); agent.post = s
    r = agent.run_job(dict(label='d', prompt='x'), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('a refused connection, then a 502: two retries, then the answer', r['ok'] and r['usage']['retries'] == 2, r.get('error'))
    s = Script([http_error(503, 'down'), dict(content='never')]); agent.post = s
    r = agent.run_job(dict(label='e', prompt='x', wait_down=0), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('wait_down 0: gives up at once with the error', not r['ok'] and 'HTTP 503' in r['error'] and len(s.calls) == 1, r.get('error'))
    paused = '{"error": "run paused: local-models · survey, since 21:10 (localmodels resume); the client X-Timeout budget expired while it waited; retry in 1 s"}'
    s = Script([http_error(503, paused, retry_after=1), http_error(503, paused, retry_after=1), dict(content='fine')]); agent.post = s
    r = agent.run_job(dict(label='g', prompt='x', wait_down=0), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('a run paused at the hub (503 "run paused"): the job waits as long as the pause lasts, whatever its wait_down, then goes on',
      r['ok'] and r['answer'] == 'fine' and len(s.calls) == 3, (r.get('error'), len(s.calls)))
    t('and its step says the run is paused, for the dash', 'paused' in s.calls[1]['headers'].get('X-Step', ''), s.calls[1]['headers'].get('X-Step'))

    print('the agent engine: the answer as JSON')
    s = Script([dict(content='I found two things.'), dict(content='{"items": []}', reasoning=5), dict(content='{"items": ["x", "y"]}')]); agent.post = s
    r = agent.run_job(dict(label='f', prompt='list', schema=SCHEMA), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('an answer that lists nothing is asked for once more without the strict format, with a nudge, and that answer stands', r['ok'] and r['result'] == {'items': ['x', 'y']}
      and r['usage']['empty'] == 1 and 'response_format' in s.calls[1]['body'] and 'response_format' not in s.calls[2]['body']
      and 'lists nothing' in s.calls[2]['body']['messages'][-1]['content'], (r.get('result'), r['usage'].get('empty')))
    s = Script([dict(content='found'), dict(content='{"items": []}'), dict(content='I found nothing to list.')]); agent.post = s
    r = agent.run_job(dict(label='f3', prompt='list', schema=SCHEMA), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('the plain ask gives no JSON: the empty answer stands as the answer', r['ok'] and r['result'] == {'items': []} and len(s.calls) == 3, (r.get('ok'), r.get('result')))
    t('the schema step runs with thinking off; the conversation with thinking on', s.calls[0]['body'].get('reasoning_effort') is None
      and s.calls[1]['body'].get('reasoning_effort') == 'none' and s.calls[2]['body'].get('reasoning_effort') == 'none', [c['body'].get('reasoning_effort') for c in s.calls])
    s = Script([dict(content='found'), dict(content='{"items": ["a"]}')]); agent.post = s
    r = agent.run_job(dict(label='f2', prompt='list', schema=SCHEMA, nonempty=True), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('a job that says its answer cannot be empty gets minItems 1 from the first ask', r['ok'] and s.calls[1]['body']['response_format']['json_schema']['schema']['properties']['items'].get('minItems') == 1)
    s = Script([dict(content='found'), dict(content='{"items": []}'), dict(content='{"items": []}')]); agent.post = s
    r = agent.run_job(dict(label='g', prompt='list', schema=SCHEMA), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('empty twice (strict, then plain): the empty answer stands, counted', r['ok'] and r['result'] == {'items': []} and r['usage']['empty'] == 1 and len(s.calls) == 3, (r.get('result'), len(s.calls)))
    s = Script([dict(content='found'), dict(content='{"items": ["z"]}')]); agent.post = s
    r = agent.run_job(dict(label='h', prompt='list', schema=SCHEMA, think_schema=True), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('think_schema keeps thinking on for the schema step', s.calls[1]['body'].get('reasoning_effort') is None and r['result'] == {'items': ['z']})
    s = Script([dict(content='found'), dict(content='{"items": ["cut', finish='length'), dict(content='{"items": ["whole"]}')]); agent.post = s
    r = agent.run_job(dict(label='i', prompt='list', schema=SCHEMA, max_tokens=1000), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('an answer cut off at max tokens is asked again with twice the room', r['result'] == {'items': ['whole']} and s.calls[2]['body']['max_tokens'] == 2000 and r['usage'].get('cut') == 1, (r.get('result'), s.calls[-1]['body'].get('max_tokens')))
    s = Script([dict(content='found'), dict(content='{"records":[{"id":7},', finish='length'),
                dict(content='{"records":[{"id":7},{"id":8}]}')]); agent.post = s
    r = agent.run_job(dict(label='nested', prompt='list', schema={'type': 'object'}, max_tokens=200),
                      'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('a complete child object in a truncated structured answer is never the result',
      r['result'] == {'records': [{'id': 7}, {'id': 8}]} and s.calls[-1]['body']['max_tokens'] == 400)
    s = Script([dict(content='found'), http_error(400, 'format unavailable'),
                dict(content='The result:\n{"records":[{"id":7},')]); agent.post = s
    r = agent.run_job(dict(label='partial', prompt='list', schema={'type': 'object'}), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('plain JSON fallback does not search inside an incomplete outer value', not r['ok'] and r['result'] is None)
    s = Script([dict(content='found'), dict(content='', reasoning_content='{"items": ["in the think block"]}')]); agent.post = s
    r = agent.run_job(dict(label='j', prompt='list', schema=SCHEMA), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('JSON that landed in reasoning_content is read', r['result'] == {'items': ['in the think block']}, r.get('result'))
    counted = {'type': 'object', 'properties': {'items': {'type': 'array', 'items': {'type': 'string'}}, 'count': {'type': 'integer'}}, 'required': ['items', 'count']}
    s = Script([dict(content='found'), dict(content='{"items": [], "count": 0}'), dict(content='{"items": ["a.py"], "count": 1}')]); agent.post = s
    r = agent.run_job(dict(label='p', prompt='list', schema=counted), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('every list empty beside a number: asked once more, as for an answer that lists nothing', r['result'] == {'items': ['a.py'], 'count': 1} and r['usage']['empty'] == 1,
      (r.get('result'), r['usage'].get('empty')))
    s = Script([dict(content='found'), dict(content='{"items": []}'), dict(content='{"items": "a.py line 3"}')]); agent.post = s
    r = agent.run_job(dict(label='q', prompt='list', schema=SCHEMA), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('a plain answer that does not match the schema (text where a list goes) gives way to the empty one, and is counted',
      r['result'] == {'items': []} and r['usage'].get('invalid') == 1, (r.get('result'), r['usage'].get('invalid')))
    s = Script([dict(content='found'), dict(content='[]'), dict(content='Here is the list, as asked:\n["a.py", "b.py"]')]); agent.post = s
    r = agent.run_job(dict(label='r', prompt='list', schema={'type': 'array', 'items': {'type': 'string'}}), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('a list written after a line of words is read', r['result'] == ['a.py', 'b.py'], r.get('result'))
    t('the schema check reads nested types, enums and minItems', agent.valid({'a': [{'k': 'x'}]}, {'type': 'object', 'required': ['a'], 'properties': {'a': {'type': 'array', 'minItems': 1,
      'items': {'type': 'object', 'required': ['k'], 'properties': {'k': {'enum': ['x', 'y']}}}}}}) and not agent.valid({'a': [{'k': 'z'}]}, {'type': 'object', 'properties': {'a': {'type': 'array',
      'items': {'type': 'object', 'properties': {'k': {'enum': ['x', 'y']}}}}}}) and not agent.valid({'n': True}, {'type': 'object', 'properties': {'n': {'type': 'integer'}}}))

    print('the agent engine: a batch')
    labels = agent.unique_labels([dict(label=x) for x in ('doc', 'doc', 'doc-2', 'DOC', 'SUMMARY', 'q'*80, 'q'*80)])
    names = [j['label'].lower() for j in labels]
    t('final job filenames are unique on macOS, bounded and stable when read from a saved batch',
      len(set(names)) == len(names) and 'summary' not in names and max(map(len, names)) <= 80 and agent.unique_labels(labels) == labels)
    for schema, value in [({'type': 'integer', 'maximum': 10}, '11'),
                          ({'type': 'object', 'additionalProperties': False}, '{"extra":1}'),
                          ({'type': 'object'}, '[{"nested": true}]'),
                          ({'type': 'object', 'dependentRequired': {'a': ['b']}}, '{"a":1}')]:
        agent.post = Script([dict(content='found'), http_error(400, 'format unavailable'), dict(content=value)])
        r = agent.run_job(dict(label='bounded', prompt='extract', schema=schema), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
        t('plain JSON cannot succeed with violated or unchecked constraints', not r['ok'] and r.get('result') is None)
    agent.post = Script([dict(content='found'), http_error(400, 'format unavailable'), dict(content='null')])
    r = agent.run_job(dict(label='nullable', prompt='extract', schema={'type': ['string', 'null']}), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('a nullable schema accepts a literal JSON null on fallback', r['ok'] and r['result'] is None)
    t('labels are made distinct', [j['label'] for j in agent.unique_labels([dict(label='a'), dict(label='a'), dict(label='b/c')])] == ['a', 'a-2', 'b-c'])
    s = Script([dict(content='one'), dict(content='two'), dict(content='three')]); agent.post = s
    boom = lambda job: (_ for _ in ()).throw(RuntimeError('boom')) if job['label'] == 'bad' else []
    harness = {key: '' for _, keys in llmshare.HARNESSES for key in keys}
    harness.update(OPENCODE_SESSION_ID='ses_batch', CLAUDE_CODE_HOST_SESSION_ID='')
    with patch.dict(os.environ, harness):
        summary, d, results = agent.batch([dict(label='good', prompt='x'), dict(label='bad', prompt='y')], 'm', boom, NO_CALL, 'test', parallel=2, logs=logs, quiet=True)
    t('one job that raises never takes the batch down: summary.json written, the other job fine', summary['jobs'] == 2 and summary['done'] == 2 and summary['ok'] == 1
      and os.path.exists(os.path.join(d, 'summary.json')) and any('boom' in (r.get('error') or '') for r in results), summary)
    plan = json.load(open(os.path.join(d, 'plan.json')))
    t("the batch's plan records the runner's pid", plan.get('pid') == os.getpid())
    t('an agent batch started by OpenCode records that client', plan.get('by') == 'opencode')

    print('the agent engine: cut answers, context errors, settings that must hold')
    s = Script([dict(content='', finish='length', reasoning=3999), dict(content='the whole answer')]); agent.post = s
    r = agent.run_job(dict(label='k', prompt='x', max_tokens=1000), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('a final answer cut off at max tokens is asked once more with twice the room, not rerun', r['ok'] and r['answer'] == 'the whole answer'
      and s.calls[1]['body']['max_tokens'] == 2000 and r['usage'].get('cut') == 1 and len(s.calls) == 2, (r.get('answer'), [c['body']['max_tokens'] for c in s.calls]))
    caps = lambda s: [c['body']['max_tokens'] for c in s.calls]
    s = Script([dict(content='', finish='length', reasoning=1499), dict(content='first, whole')]); agent.post = s
    r1 = agent.run_job(dict(label='r1', prompt='x', max_tokens=1500), 'm-room', NO_TOOLS, NO_CALL, 'test', logs=logs)
    s2 = Script([dict(content='second')]); agent.post = s2
    r2 = agent.run_job(dict(label='r2', prompt='y', max_tokens=1500), 'm-room', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('once a step is cut off at its max_tokens, the next job of its kind starts with twice the room: no prompt is answered twice',
      r1['ok'] and r2['ok'] and caps(s2) == [3000] and r2['usage'].get('room') == 3000 and not r2['usage'].get('cut'), (caps(s), caps(s2), r2['usage'].get('room')))
    s3 = Script([dict(content='', finish='length')]); agent.post = s3
    r3 = agent.run_job(dict(label='r3', prompt='z', max_tokens=1500), 'm-room', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('a step that starts with that room and is cut off again is not grown further: twice its cap at most, as before',
      caps(s3) == [3000] and r3.get('cut') is True, caps(s3))
    s4, s5 = Script([dict(content='other cap')]), Script([dict(content='other model')])
    agent.post = s4; agent.run_job(dict(label='r4', prompt='x', max_tokens=1200), 'm-room', NO_TOOLS, NO_CALL, 'test', logs=logs)
    agent.post = s5; agent.run_job(dict(label='r5', prompt='x', max_tokens=1500), 'm-other', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('a job of another kind (another max_tokens, another model) keeps its own cap', caps(s4) == [1200] and caps(s5) == [1500], (caps(s4), caps(s5)))
    s6 = Script([dict(content='found'), dict(content='{"items": ["cu', finish='length'), dict(content='{"items": ["whole"]}')]); agent.post = s6
    agent.run_job(dict(label='r6', prompt='list', schema=SCHEMA, max_tokens=900), 'm-room', NO_TOOLS, NO_CALL, 'test', logs=logs)
    s7 = Script([dict(content='found'), dict(content='{"items": ["next"]}')]); agent.post = s7
    r7 = agent.run_job(dict(label='r7', prompt='list', schema=SCHEMA, max_tokens=900), 'm-room', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('the same for the answer as JSON: the next job of its kind writes it with the room the last one needed, its conversation at its own cap',
      caps(s6) == [900, 900, 1800] and r7['result'] == {'items': ['next']} and caps(s7) == [900, 1800], (caps(s6), caps(s7)))
    s = Script([dict(content='found'), http_error(400, 'Context length exceeded: the prompt is too long'), http_error(400, 'Context length exceeded')]); agent.post = s
    r = agent.run_job(dict(label='l', prompt='list', schema=SCHEMA), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('a schema step that fails on the context ends the job with the diagnosis, no silent rerun', not r['ok'] and 'outgrew' in (r.get('error') or '') and len(s.calls) == 3, (r.get('error'), len(s.calls)))
    s = Script([dict(content='found'), dict(content='{"items": ["q"]}')]); agent.post = s
    r = agent.run_job(dict(label='n', prompt='list', schema=SCHEMA), 'm', NO_TOOLS, NO_CALL, 'test', extra={'reasoning_effort': 'low'}, logs=logs)
    t("a project's extra cannot turn thinking back on for the schema step", s.calls[0]['body'].get('reasoning_effort') == 'low' and s.calls[1]['body'].get('reasoning_effort') == 'none',
      [c['body'].get('reasoning_effort') for c in s.calls])
    s = Script([dict(content='found'), dict(content='[]'), dict(content='[]')]); agent.post = s
    r = agent.run_job(dict(label='o', prompt='list', schema={'type': 'array', 'items': {'type': 'string'}}), 'm', NO_TOOLS, NO_CALL, 'test', logs=logs)
    t('an empty list that is the true answer stands (asked once more first)', r['ok'] and r['result'] == [] and r['usage']['empty'] == 1, (r.get('ok'), r.get('result')))
    t("labels never take the batch's own file names", [j['label'] for j in agent.unique_labels([dict(label='summary'), dict(label='plan'), dict(label='jobs')])] == ['summary-job', 'plan-job', 'jobs-job'])
    files = agent.Files([box]); open(os.path.join(box, 'aaa.txt'), 'w').write('a' * 40 + '\n')
    t0 = time.time(); g = files.grep('(a+)+b', '.')
    t('a pattern that could run for hours is refused at once', not g['ok'] and 'hours' in g['error'] and time.time() - t0 < 2, g)
    t('a plain pattern still searches', bool(files.grep('aaa', '.')['hits']))
    open(os.path.join(box, 'aaa.txt'), 'w').write('a' * 999 + '!\n')
    agent.GREP_TIMEOUT = 1; t0 = time.time(); g = files.grep('(a|a)*$', '.')
    t('catastrophic backtracking is stopped by a real process deadline, not an in-process timer',
      g.get('ok') and 'stopped after' in g.get('more', '') and 0.8 <= time.time() - t0 < 5, g)
    agent.GREP_TIMEOUT = 20
    words = agent.step_words('grep', dict(pattern='private text', path='secret/folder')) + ' ' + agent.step_words('read_file', dict(path='secret/name.txt'))
    t('shared agent steps contain neither a path nor search text', all(x not in words for x in ('private text', 'secret', 'name.txt')), words)
    t('file reads retain a valid line number in shared steps',
      agent.step_words('read_file', dict(start=42)) == 'reading a project file from line 42')
    t('invalid line numbers cannot place model text in shared steps',
      all(agent.step_words('read_file', dict(start=v)) == 'reading a project file'
          for v in ('private text', '42', {'path': 'private'}, [1], True, -1, 0, 1.5, 10**100)))
    t('unknown tool names stay out of shared steps', agent.step_words('private text', {}) == 'using a tool')


def test_profiles():
    print('the agent engine: task profiles and single-pass answers')
    def job(script, tools=NO_TOOLS, call=NO_CALL, **options):
        model = Script(script)
        options.setdefault('prompt', 'Find the private marker.')
        result = agent.run_job(options, 'm-profiles', tools, call, 'test', transport=model, context=8192, persist=False)
        return result, model.calls

    for profile, prompt, chosen, think in [
        ('lookup', 'x', 'lookup', False), ('extract', 'x', 'extract', False),
        ('check', 'x', 'check', True), ('judgment', 'x', 'judgment', True),
        ('auto', 'Find the definition of x', 'lookup', False), ('auto', 'Extract every date.', 'extract', False),
        ('auto', 'List invoices and check their totals.', 'check', True), ('auto', 'What next?', 'judgment', True)
    ]:
        r, calls = job([dict(content='ok')], profile=profile, prompt=prompt)
        t(f'{profile} resolves to {chosen}, thinking {think}', r.get('profile') == chosen
          and calls[0]['headers'].get('X-Hub-Profile') == chosen and r['usage'].get('think') == int(think)
          and (calls[0]['body'].get('reasoning_effort') != 'none') == think)
    for profile, think in [('lookup', True), ('judgment', False)]:
        r, calls = job([dict(content='ok')], profile=profile, think=think)
        t('explicit think takes precedence', (calls[0]['body'].get('reasoning_effort') != 'none') == think)
    for bad in [dict(profile='guess'), dict(single_pass='yes', schema=SCHEMA), dict(single_pass=True),
                dict(single_pass=True, schema='schema'), dict(review='tests', max_tokens=-1), dict(review='tests', max_turns=-1)]:
        r, calls = job([], **bad)
        t('invalid task options fail before inference', not r['ok'] and r.get('error') and not calls)

    found = dict(content='{"items":["found"]}')
    task = dict(profile='extract', schema=SCHEMA, single_pass=True)
    r = agent.run_job(dict(task, prompt='Find'), 'm', NO_TOOLS, NO_CALL, 'test', context=8192, persist=False,
                      transport=lambda *a, **kw: dict(choices=[dict(message=found)]))
    t('single-pass extraction still requires an explicit stop', not r['ok'] and not r['usage']['verified'])
    stages = lambda calls: [c['headers'].get('X-Hub-Stage') for c in calls]
    r, calls = job([found], nonempty=True, **task)
    t('a validated extraction uses one strict request and carries only bounded metadata', r['ok']
      and r['result'] == {'items': ['found']} and stages(calls) == ['answer']
      and 'private marker' not in str(calls[0]['headers'])
      and calls[0]['body']['response_format']['json_schema']['schema']['properties']['items'].get('minItems') == 1
      and 'minItems' not in SCHEMA['properties']['items']
      and all(r['usage'].get(k) == v for k, v in dict(single_pass=1, verified=1, requests=1, answer=1, format=0,
                                                       repair=0, fallback=0, completion=10).items()), r)
    r, calls = job([found], profile='check', schema=SCHEMA, single_pass=True)
    t('a reasoning task can answer once without forcing a grammar during reasoning',
      r['ok'] and len(calls) == 1 and 'response_format' not in calls[0]['body']
      and 'reasoning_effort' not in calls[0]['body'] and 'items' in str(calls[0]['body']['messages']))
    r, calls = job([dict(content='bad evidence'), found], profile='check', schema=SCHEMA, single_pass=True)
    t('a failed check gets a fresh reasoning turn without contaminated evidence',
      r['ok'] and stages(calls) == ['answer', 'repair'] and 'reasoning_effort' not in calls[-1]['body']
      and 'bad evidence' not in str(calls[-1]['body']['messages']))
    for value, expected in [('null', None), ('0', 0), ('false', False)]:
        r, calls = job([dict(content=value)], single_pass=True, schema={'enum': [expected]})
        t('a valid scalar survives single-pass validation', r['ok'] and len(calls) == 1 and r['result'] is expected)
    r, calls = job([dict(content='1e400'), dict(content='5')], single_pass=True, profile='extract', schema={'type': 'number'})
    t('an overflowing number is rejected', r['ok'] and r['result'] == 5 and len(calls) == 2)
    r, calls = job([dict(content='found'), found], schema=SCHEMA)
    t('without opt-in, the ordinary two requests and original prompt remain intact',
      stages(calls) == ['answer', 'format'] and 'response_format' not in calls[0]['body']
      and calls[0]['body']['messages'][1]['content'] == 'Find the private marker.' and r['usage'].get('single_pass') == 0)
    for bad in [dict(content='{"items":["partial"]', finish='stop'), dict(content='{"items":[1]}'),
                dict(content='{"items":[]}'), dict(content=''), dict(content='{"items":["blocked"]}', finish='content_filter'),
                dict(content='{"items":["a"],"items":["b"]}'), dict(content='', reasoning_content=found['content'])]:
        r, calls = job([bad, found, found], **task)
        t('a malformed, empty, or incomplete candidate requires a fresh answer', r['ok'] and r['result'] == {'items': ['found']}
          and r['usage'].get('fallback') == 1 and r['usage'].get('single_pass') == 0 and len(calls) > 1, (bad, r))
    r, calls = job([dict(content='{"items":["partial"]}', finish='length'), found], max_tokens=202, **task)
    t('a cut candidate is never accepted, even if it parses', r['ok'] and r['result'] == {'items': ['found']}
      and stages(calls) == ['answer', 'repair'] and calls[-1]['body']['max_tokens'] == 404 and r['usage'].get('cut') == 1)
    r, calls = job([http_error(400, 'unsupported response_format'), dict(content='found'), found], **task)
    t('a model rejecting the grammar can still answer with locally checked JSON',
      r['ok'] and r['result'] == {'items': ['found']} and r['usage'].get('fallback') == 1
      and r['usage'].get('requests') == len(calls) and 'response_format' not in calls[1]['body'])
    r, calls = job([http_error(403, 'denied'), found], **task)
    t('an authorization failure never triggers an alternative request', not r['ok'] and len(calls) == 1)
    r, calls = job([dict(content='found'), http_error(400, 'format unavailable'), found],
                   schema=dict(SCHEMA, dependentRequired={'items': ['other']}), single_pass=True)
    t('unsupported constraints bypass the fast path and preclude plain fallback',
      not r['ok'] and len(calls) == 2 and 'response_format' not in calls[0]['body'] and 'dependentRequired' in r.get('error', ''))
    r, calls = job([dict(content='bad')] * 6, **task)
    t('repeatedly malformed answers fail within a bounded number of requests',
      not r['ok'] and r.get('result') is None and 1 < len(calls) <= 4 and r['usage'].get('verified') == 0)
    r, calls = job([dict(content='', reasoning_content=found['content'])] * 4, **task)
    t('single-pass repairs cannot use hidden reasoning as an answer', not r['ok'] and r.get('result') is None)
    r, calls = job([dict(content='{"items":[]}'), dict(content='{"items":[]}')], **task)
    t('a genuinely empty extraction gets a plain second request', r['ok'] and r['usage']['empty'] == 1
      and r['result'] == {'items': []} and 'response_format' not in calls[-1]['body'] and stages(calls) == ['answer', 'repair'])

    tools = lambda j: [dict(name='read_file', description='read', inputSchema={'type': 'object'})]
    read = dict(tool_calls=[dict(id='1', function=dict(name='read_file', arguments='{}'))], finish='tool_calls')
    for before in ([], [read]):
        last = dict(content='partial', finish='length')
        r, calls = job(before + [last, last], max_turns=1, max_tokens=81, review='diff', tools=tools)
        t('an incomplete review fails after the length retry, including after the last tool turn',
          not r['ok'] and not r.get('answer') and r.get('cut') and r.get('partial_answer') == 'partial'
          and r.get('error') and calls[-1]['body']['max_tokens'] == 162)
        r, _ = job(before + [dict(content='whole')], max_turns=1, max_tokens=81, review='diff', tools=tools)
        t('a new review can finish with the larger budget', r['ok'] and r['answer'] == 'whole' and not r.get('cut'))
    for incomplete in (dict(finish='content_filter'), dict(finish=None), dict(refusal='declined'), dict(finish='tool_calls')):
        r, _ = job([dict(content='partial', **incomplete)])
        t('nonterminal or refused prose cannot be a final answer', not r['ok'] and r.get('error') and not r.get('answer'))
        r, _ = job([dict(content='draft')] + [dict(found, **incomplete)] * 2, schema=SCHEMA)
        t('nonterminal or refused formatted output cannot be a final answer', not r['ok'] and r.get('error') and not r.get('answer'))
    r, _ = job([dict(content='draft')] + [dict(found, finish='length')] * 3, schema=SCHEMA, max_tokens=43)
    t('a cut formatting step keeps the partial text out of the answer',
      not r['ok'] and r.get('cut') and r.get('partial_answer') == found['content'] and not r.get('answer'))
    r, calls = job([read, found], tools=tools, call=lambda *a: 'evidence', **task)
    t('tool turns remain free to read before the final validated answer', r['ok'] and len(r['calls']) == 1
      and stages(calls) == ['answer', 'answer'] and all('response_format' not in c['body'] for c in calls)
      and r['usage'].get('single_pass') == 1 and 'evidence' in str(calls[-1]['body']['messages']))
    shaped = {'name': 'read_file', 'arguments': {'path': 'example.txt'}}
    r, calls = job([dict(content=json.dumps(shaped))], tools=tools, single_pass=True,
                   schema={'type': 'object', 'required': ['name', 'arguments']})
    t('a matching final answer takes precedence over the textual tool-call heuristic',
      r.get('result') == shaped and not r['calls'] and len(calls) == 1)
    for review in ('documentation', 'diff', 'impact', 'tests'):
        r, calls = job([dict(content='ok')], review=review, max_tokens=8000)
        t(f'{review} review adds a rubric, no tools or extra permissions', r['ok'] and 'tools' not in calls[0]['body']
          and calls[0]['body']['max_tokens'] == 4000 and review in calls[0]['body']['messages'][0]['content'].lower()
          and r.get('profile') == 'judgment')
    executed = []
    r, calls = job([read] * 9, review='tests', max_turns=100, tools=tools, call=lambda *a: executed.append(a))
    t('a review has at most eight tool turns', len(executed) == 8 and len(calls) == 9 and 'tools' not in calls[-1]['body'])
    r, calls = job([dict(read, tool_calls=read['tool_calls'] * 17)], review='tests', tools=tools, call=lambda *a: executed.append(a))
    t('a review refuses an over-budget group of calls', not r['ok'] and '16' in r.get('error', '') and len(executed) == 8)
    r, calls = job([], review='unknown')
    t('unknown reviews fail before inference', not r['ok'] and not calls)


def test_ask(box):
    from localmodels import cli, mcp_server
    for value, expected, status in [('null', 'null', 0), ('invalid', 'incomplete or invalid structured answer', 1)]:
        source = Script([dict(content='unvalidated prose'), dict(content=value), dict(content=value)])
        output = io.StringIO()
        with patch.object(agent, 'loaded_model', return_value=({'id': 'demo'}, None)), patch.object(agent, 'post', source), \
             patch.object(mcp_server, '_root', return_value=(box, None)), contextlib.redirect_stdout(output):
            code = cli.ask(dict(prompt='lookup', schema='{"type":"null"}', no_files=True))
        t('ask prints the validated value or a formatting error', code == status and output.getvalue().splitlines()[0] == expected)

    scope = mcp_server.Project(box, box)
    job = scope.namespace + '/20260101-000000-ask'
    folder = os.path.join(box, job)
    os.makedirs(folder)
    for name, row in [('jobs', dict(project_root=box, jobs=[dict(label='ask')])), ('summary', {}),
                      ('ask', dict(label='ask', ok=False, cut=True, error='limit', partial_answer='part'))]:
        llmshare._write(os.path.join(folder, name + '.json'), row)
    with patch.object(mcp_server, 'AGENTS', box), patch.object(mcp_server, '_session_folder', return_value=scope), \
         patch.object(mcp_server, 'start', return_value=(job, folder)):
        r = mcp_server.call('ask', dict(prompt='review', wait_seconds=0))
        t('an incomplete ask reports its error and partial text separately',
          not r['ok'] and r.get('cut') and r.get('error') == 'limit' and not r.get('answer') and r.get('partial_answer') == 'part')
        status = mcp_server.job_status(job, within=scope)
        t('summary rows contain no partial text', 'partial_answer' not in status['jobs'][0])


def test_review_retry():
    from localmodels import batches, mcp_server
    stages = [dict(id='review', prompt='Read', review='diff', max_tokens=25), dict(id='check', prompt='Check', needs=['review'])]
    with tempfile.TemporaryDirectory(dir=_sandbox.BOX) as root, patch.object(batches, 'model_info', return_value=('m', 'a' * 64, 4096)):
        _, d = batches.submit(mcp_server.AGENTS, mcp_server._project(root), root, 'review-test', stages,
                              1, False, None, None, None, [], workflow=True)
        with patch.object(batches, 'request', return_value=dict(choices=[dict(finish_reason='length', message=dict(content='part'))])) as send:
            batches.run(d)
            t('a partial review blocks downstream inference', send.call_count == 2 and batches.status(d)['failed'] == 2)
        t('the failed review and its dependency are retryable', batches.retry(d) == 2)
        with patch.object(batches, 'request', return_value=dict(choices=[dict(finish_reason='stop', message=dict(content='whole'))])) as send:
            batches.run(d)
            t('only a complete review reaches the next stage', send.call_count == 2 and not batches.status(d)['failed']
              and 'whole' in send.call_args.args[2]['messages'][1]['content'])


def test_reuse(box):
    import sqlite3
    from localmodels import batches, mcp_server
    from pathlib import Path
    print('the agent engine: private reuse of deterministic pinned extractions')
    task = dict(label='source', custom_id='private-id', prompt='private input', schema=SCHEMA,
                profile='extract', single_pass=True, reuse=True)
    for change in [dict(profile='lookup'), dict(think=True), dict(think_schema=True), dict(single_pass=False),
                   dict(reuse=1), dict(review='diff'), dict(schema={'pattern': 'a'}), dict(schema={'properties': 'bad'}),
                   dict(schema={'type': [1]}), dict(schema={'required': 'a'}), dict(schema={'minItems': -1}),
                   dict(schema={'items': {'minimum': True}})]:
        try: agent.validate_options(dict(task, **change))
        except ValueError: t('ineligible jobs cannot opt into reuse', True)
        else: t('ineligible jobs cannot opt into reuse', False, change)
    model = Script([dict(content='{"items":["private result"]}')] * 20)
    name = 'project-' + 'a' * 32
    folder = Path(box, '.v5', name)
    first = name + '/20261103-120000-batch5'
    second = first + '-2'
    for job in (first, second):
        d = Path(box, '.v5', job)
        d.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(d / batches.DB)) as db, db:
            db.execute('CREATE TABLE item(seq INTEGER PRIMARY KEY, id TEXT, ok INTEGER, result TEXT)')
            db.execute('INSERT INTO item(seq,id) VALUES(1,?)', (task['custom_id'] if job == first else 'item-two',))
    spec = dict(model='m', project='p', root=box, checkout=box, project_root=box, pin='a' * 64, context=4096,
                peers=[], read_files=False, job=first)
    def run(task, **options):
        return agent.run_pinned_job(task, dict(spec, **options), headers={}, transport=model)
    with patch.object(mcp_server, 'AGENTS', box):
        r = run(task)
        t('deterministic extraction fixes sampling on a miss', r['ok'] and len(model.calls) == 1
          and model.calls[0]['body']['temperature'] == 0 and model.calls[0]['body']['seed'] == 0)
        refs = list(folder.glob('.reuse-*'))
        t('the private index uses row numbers and contains no prompt, custom ID, or result',
          len(refs) == 1 and b'private' not in refs[0].read_bytes() and json.loads(refs[0].read_text()).get('seq') == 1)
        db_path = Path(box, '.v5', first, batches.DB)
        with contextlib.closing(sqlite3.connect(db_path)) as db, db:
            db.execute('UPDATE item SET ok=1,result=? WHERE seq=1', (json.dumps(r),))
        duplicate = dict(task, label='new', custom_id='item-two')
        hit = run(duplicate, job=second)
        t('a committed validated result can serve a new item with no inference', hit.get('result') == r['result']
          and hit['label'] == 'new' and len(model.calls) == 1 and hit['usage']['reused'] == 1
          and all(hit['usage'][k] == 0 for k in ('requests', 'prompt', 'completion', 'reasoning')))
        for changed, opts in [(dict(prompt='new dependency'), {}), (dict(system='different'), {}),
                              (dict(schema=dict(SCHEMA, title='other')), {}), ({}, dict(pin='b' * 64)),
                              ({}, dict(root=box + '/other')), ({}, dict(peers=['peer']))]:
            n = len(model.calls)
            fresh = run(dict(duplicate, **changed), job=second, **opts)
            t('changed request, model, or scope prevents reuse', len(model.calls) == n + 1 and fresh['ok'])
        n = len(model.calls)
        with contextlib.closing(sqlite3.connect(db_path)) as db, db:
            db.execute('UPDATE item SET result=?', (json.dumps(dict(r, result={'items':['changed']})),))
        t('tampered source never supplies an answer', run(duplicate, job=second)['result'] == r['result'] and len(model.calls) == n + 1)
        run(task)
        db_path.unlink()
        n = len(model.calls)
        t('pruning the source forces new inference', run(duplicate, job=second)['ok'] and len(model.calls) == n + 1)
        t('a stale reference contains no private ID', all(b'private' not in p.read_bytes() for p in folder.glob('.reuse-*')))

        good = dict(content='{"items":["x"]}')
        cut = dict(content='', finish='length')
        ordinary = dict(duplicate, max_tokens=32, reuse=False)
        warm = Script([cut, good, good])
        for _ in range(2):
            agent.run_job(ordinary, 'm', NO_TOOLS, NO_CALL, 'test', transport=warm, context=4096, persist=False)
        t('ordinary single-pass jobs learn from a cut answer', [c['body']['max_tokens'] for c in warm.calls] == [32, 64, 64])
        model = Script([cut, good, good])
        for prompt in ('one', 'two'):
            run(dict(duplicate, prompt=prompt, max_tokens=32), job=second)
        t('reuse always starts with the declared budget and still retries a cut answer',
          [c['body']['max_tokens'] for c in model.calls] == [32, 64, 32])

    with tempfile.TemporaryDirectory(dir=_sandbox.BOX) as root, patch.object(batches, 'model_info', return_value=('m', 'a' * 64, 4096)), \
            patch.object(batches, 'request', return_value={'choices': [dict(finish_reason='stop', message=dict(content='{"items":["x"]}'))]}) as send:
        scope = mcp_server._project(root)
        for label in ('one', 'two'):
            _, d = batches.submit(mcp_server.AGENTS, scope, root, 'project', [dict(task, label=label)],
                                  1, False, None, None, None, [])
            batches.run(d)
            saved = next(batches.results(d))
            t('a pinned durable batch commits its own item on a miss or hit', saved.get('ok') and saved['label'] == label
              and saved['usage'].get('reused') == int(label == 'two') and send.call_count == 1)


def test_loadbench():
    from tools import loadbench
    def extraction(content):
        payload = dict(choices=[dict(message=dict(content=json.dumps(content)), finish_reason='stop')])
        with patch.object(llmshare, 'urlopen', return_value=io.BytesIO(json.dumps(payload).encode())):
            return loadbench.ask('m', 'memo', True, 100, 'test')
    for obj in ({'items': 3}, {'count': 3}, {'items': [dict(value='1')]}):
        answer = extraction(obj)
        t('an extraction outside the schema is a benchmark error', not answer['parsed'] and answer['error'] and not answer['items'])
    empty = extraction(dict(items=[]))
    t('a schema-valid empty extraction is distinct from an invalid answer', empty['parsed'] and not empty['error'] and empty['items'] == [])
    planted = [dict(quantity=q, forms=['$5,000']) for q in ('deposit paid', 'order total')]
    result = dict(quantity='shipping costs', value='$5,000', quote='The order total was $5,000.')
    t('recall matches a quantity and value once per planted mention',
      loadbench.score([result], planted) == (0, 1)
      and loadbench.score([dict(result, quantity='order total', value='5000.00')] * 2, planted) == (1, 1))
    _, facts = loadbench.memo(0)
    answers = [dict(quantity=p['quantity'], value=p['value'], quote=p.get('quote')) for p in facts]
    def measured_quotes(items):
        with patch.object(loadbench, 'ask', return_value=dict(empty, items=items)), contextlib.redirect_stdout(io.StringIO()):
            return loadbench.cell('quotes', 'm', 1, True, 1, 100, 1)
    correct = measured_quotes(answers)
    t('each accurate quote earns credit', correct.get('quoted') == correct['found'] == len(facts))
    changed = [dict(a) for a in answers]
    changed[0]['quote'], changed[1]['quote'] = changed[1]['quote'], changed[0]['quote']
    changed[2]['quote'], changed[3]['quote'] = 'Fabricated.', ''
    changed.append(changed[-1])
    measured = measured_quotes(changed)
    t('quantity and value recall is independent of missing, misattributed, invented and duplicate quotes',
      measured['found'] == len(facts) and measured['invented'] == 1 and measured.get('quoted') == len(facts) - 4
      and measured.get('missing_quotes') == measured.get('duplicate_quotes') == 1 and measured.get('wrong_quotes') == 3)
    t('only quote counts are saved', 'Fabricated.' not in json.dumps(measured) and 'quantity' not in json.dumps(measured))
    incomplete = extraction(dict(items=[dict(quantity=answers[0]['quantity'], value=answers[0]['value'])]))
    t('a missing quote key is counted even when the schema fails',
      not incomplete['parsed'] and loadbench.score(incomplete['items'], facts, evidence=True)['missing_quotes'] == 1)
    copies = [dict(facts[0], quote=q) for q in ('First sentence.', 'Other sentence.')]
    repeated = [dict(answers[0], quote='Other sentence.')] * 2
    counts = loadbench.score(repeated, copies, evidence=True)
    t('matching quantities in two sentences cannot share one quote',
      counts['found'] == 2 and counts['quoted'] == counts['duplicate_quotes'] == 1)
    with patch.object(loadbench, 'ask', side_effect=lambda *args: dict(empty)) as ask, contextlib.redirect_stdout(io.StringIO()):
        loadbench.cell('on', 'm', 1, True, 2, 100, 1)
        loadbench.cell('off', 'm:2', 1, False, 2, 100, 1)
    memos = [call.args[1] for call in ask.call_args_list]
    t('different benchmark cells send the same memo for each request index', memos[:2] == memos[2:] and memos[0] != memos[1])
    cut = dict(empty, parsed=False, error='answer did not match the extraction schema', finish='length', seconds=3, completion=120)
    with patch.object(loadbench, 'ask', return_value=cut), contextlib.redirect_stdout(io.StringIO()):
        measured = loadbench.cell('capped', 'm', 1, False, 1, 120, 1)
    t('a response cut at the token limit counts toward throughput and fails extraction',
      measured['busy_completion_per_s'] == 40 and measured['cut_off'] == measured['errors'] == 1 and measured['found'] == 0)


if __name__ == '__main__':
    sys.exit(main())
