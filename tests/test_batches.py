#!/usr/bin/env python3
"""Durable batches in a sandbox. --acceptance runs both two-gateway interruption tests at 10,000 items each."""
import collections, http.server, json, os, signal, sqlite3, subprocess, sys, threading, time, unittest
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

CHILD = sys.argv[1:2] in (['--runner'], ['--serve'])
LARGE = '--acceptance' in sys.argv
if LARGE: sys.argv.remove('--acceptance')
if not CHILD:
    import _sandbox
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from localmodels import batches, cli, llmshare, mcp_server

MODEL = 'test/model'
ROW = dict(id=MODEL, key=MODEL, variant=MODEL + '@8bit', bytes=1024, format='test', context=4096, state='IDLE')


def synthetic(spec, path, body, headers):
    text = body['input'] if 'input' in body else body['messages'][-1]['content']
    if os.environ.get('INTERRUPT_BATCH') and int(text) >= 40:
        open(os.path.join(os.environ['BATCH_FIXTURE'], 'interrupt'), 'a').close()
        threading.Event().wait(90)
    if text == 'bad': raise ValueError('invalid test item')
    with open(os.path.join(os.environ['BATCH_FIXTURE'], 'attempts'), 'a') as f: f.write(text + '\n')
    if path.endswith('/embeddings'):
        return dict(data=[dict(index=0, embedding=[int(text), 1])])
    return dict(choices=[dict(message=dict(content=json.dumps(dict(number=int(text)))))])


def item(i, endpoint):
    body = (dict(input=str(i)) if endpoint.endswith('embeddings') else
            dict(messages=[dict(role='user', content=str(i))], response_format=dict(type='json_object')))
    return dict(custom_id='record/' + str(i), method='POST', url=endpoint, body=dict(body, model=MODEL))


class Durable(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory(dir=_sandbox.BOX)
        self.addCleanup(self.tmp.cleanup)
        self.project = self.tmp.name
        self.scope = mcp_server._project(self.project)
        self.env = dict(os.environ, BATCH_FIXTURE=self.project)

    def submit(self, items, parallel=4, folder=None):
        with patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([ROW])), patch.object(llmshare, 'read_ok', return_value=True):
            return mcp_server.start('batch', items, parallel=parallel, folder=folder or self.project, within=self.scope)

    def test_recovery(self):
        count = 128
        for endpoint in ('/v1/embeddings', '/v1/chat/completions'):
            with self.subTest(endpoint=endpoint):
                items = [item(i, endpoint) for i in range(count)]
                job, folder = self.submit(items)
                args = [sys.executable, __file__, '--runner', folder]
                with subprocess.Popen(args, env=dict(self.env, INTERRUPT_BATCH='1')) as child:
                    try:
                        mark = os.path.join(self.project, 'interrupt')
                        self.assertTrue(_sandbox.until(lambda: os.path.exists(mark), 30))
                        self.assertGreater(mcp_server.job_status(job, within=self.scope)['done'], 0)
                        self.assertEqual(batches.run(folder), 0, 'a second runner must leave the active one alone')
                    finally:
                        child.kill(); child.wait()
                os.remove(mark)
                saved = {r['custom_id'].split('/')[1] for r in batches.results(folder)}
                self.assertTrue(0 < len(saved) < count)
                subprocess.run(args, check=True, env=self.env, timeout=100)
                state = mcp_server.job_status(job, within=self.scope)
                self.assertTrue(state['finished'])
                self.assertEqual((state['done'], state['failed']), (count, 0))
                results = list(batches.results(folder))
                self.assertEqual([r['custom_id'] for r in results], [r['custom_id'] for r in items])
                for i, r in enumerate(results):
                    body = r['response']
                    n = body['data'][0]['embedding'][0] if 'data' in body else json.loads(body['choices'][0]['message']['content'])['number']
                    self.assertEqual(n, i)
                with open(os.path.join(self.project, 'attempts')) as f: attempts = collections.Counter(f.read().splitlines())
                self.assertTrue(all(attempts[key] == 1 for key in saved))
                os.remove(os.path.join(self.project, 'attempts'))

    def test_failed_only_and_scope(self):
        path = '/v1/embeddings'
        job, folder = self.submit([item(0, path), item('bad', path)])
        with patch.dict(os.environ, self.env), patch.object(batches, 'request', synthetic):
            self.assertEqual(batches.run(folder), 0)
        state = mcp_server.job_status(job, within=self.scope)
        self.assertEqual((state['done'], state['failed']), (2, 1))
        batches._runner_failed(folder, -9)
        self.assertEqual(len(list(batches.results(folder))), 2)
        self.assertEqual(batches.status(folder)['state'], 'completed')
        batches.enqueue(folder)
        batches._runner_failed(folder, -9)
        self.assertEqual(batches.status(folder)['state'], 'completed')
        batches.run(folder)
        self.assertFalse(mcp_server.job_status(job, within=mcp_server._project(_sandbox.BOX))['ok'])
        self.assertEqual(batches.retry(folder), 1)
        self.assertEqual(mcp_server.job_status(job, within=self.scope)['done'], 1)
        with patch.object(batches, 'request', return_value=dict(data=[dict(index=0, embedding=[0, 1])])) as send:
            batches.run(folder)
            self.assertEqual(send.call_count, 1)
        self.assertEqual(batches.retry(folder), 0)
        self.assertEqual(len(list(batches.results(folder))), 2)
        with self.assertRaises(ValueError): self.submit([item(1, path), item(1, path)])
        with self.assertRaises(ValueError): self.submit([dict(item(1, path), url='https://example.org/')])

    def test_cli_jsonl_and_mcp(self):
        from test_peers import lmstudio_home, ps_row
        home = Path(self.project, 'lmstudio')
        self.env.update(LMS=lmstudio_home(str(home), 'model: test/family\n'), PWD=self.project)
        (home / 'ps.json').write_text(json.dumps([ps_row(MODEL)]))
        command = [sys.executable, os.path.join(cli.HOME, 'bin', 'localmodels')]
        def call(*args, data=None):
            return subprocess.run(command + list(args), cwd=self.project, env=self.env, input=data, capture_output=True,
                                  text=True, check=True, timeout=30).stdout
        def mcp(name, args, error=False):
            msg = dict(jsonrpc='2.0', id=1, method='tools/call', params=dict(name=name, arguments=args))
            reply = json.loads(call('mcp', data=json.dumps(msg) + '\n'))['result']
            self.assertEqual(reply['isError'], error, reply)
            return json.loads(reply['content'][0]['text'])
        items = [item(1, '/v1/embeddings'), item('bad', '/v1/embeddings')]
        filename = Path(self.project, 'requests.jsonl')
        filename.write_text(''.join(json.dumps(j) + '\n' for j in items))
        ids = [batches.JOB_ID.search(call('batch', str(filename)))[0], mcp('batch', dict(jobs=items))['job']]
        self.assertNotEqual(*ids)
        args = dict(jobs=items, submission_key='daily-1')
        with ThreadPoolExecutor(2) as pool:
            cli_reply = pool.submit(call, 'batch', str(filename), '--submission-key', 'daily-1')
            mcp_reply = pool.submit(mcp, 'batch', args)
            job = batches.JOB_ID.search(cli_reply.result())[0]
            self.assertEqual(mcp_reply.result()['job'], job)
        with self.assertRaises(subprocess.CalledProcessError) as conflict:
            call('batch', str(filename), '--submission-key', 'daily-1', '--parallel', '2')
        self.assertIn('409', conflict.exception.stderr)
        self.assertEqual(mcp('batch', dict(args, parallel=2), error=True)['status'], 409)
        code, receipt = batches.api('POST', '/hub/batches', filename.read_bytes(), 'application/x-ndjson', self.project, 'daily-1')
        self.assertEqual((code, receipt.get('job')), (202, job))
        code, _ = batches.api('POST', '/hub/batches', json.dumps(dict(args, parallel=2)), 'application/json', self.project)
        self.assertEqual(code, 409)
        for job in ids:
            folder = batches.locate(mcp_server.AGENTS, job, self.scope)
            self.assertEqual(json.loads(call('jobs', job))['peers'], [])
            with patch.dict(os.environ, self.env), patch.object(batches, 'request', synthetic): batches.run(folder)
            exported = [json.loads(line) for line in call('jobs', job, '--results').splitlines()]
            self.assertEqual(exported, mcp('job_status', dict(job=job, results=True))['results'])
            self.assertEqual([r['ok'] for r in exported], [True, False])
            self.assertEqual(mcp('job_status', dict(job=job, retry_failed=True))['retried'], 1)
            self.assertEqual(json.loads(call('jobs', job))['done'], 1)

    def test_submission_key(self):
        spec = dict(jobs=[item(1, '/v1/embeddings')], submission_key='revision/one')
        def post(body, project=None):
            return batches.api('POST', '/hub/batches', json.dumps(body), 'application/json', project or self.project)

        with patch.object(batches, 'model_info', return_value=(MODEL, 'pin', 4096)) as pin:
            with ThreadPoolExecutor(4) as pool:
                receipts = list(pool.map(post, [spec] * 4))
            code, receipt = receipts[0]
            self.assertEqual(code, 202)
            self.assertTrue(receipt['run_id'])
            self.assertEqual(receipts, [(202, receipt)] * 4)
            self.assertEqual(pin.call_count, 1)
            other = Path(self.project, 'independent')
            other.mkdir()
            self.assertNotEqual(post(spec, str(other))[1]['job'], receipt['job'])
        with patch.object(batches, 'model_info', side_effect=AssertionError('replay must not repin')):
            self.assertEqual(post(spec), (202, receipt))
            self.assertEqual(post(dict(spec, jobs=[item(2, '/v1/embeddings')]))[0], 409)
            self.assertEqual(post(dict(spec, peers=['offline']))[0], 409)
        for key in ('', ' ', 1, None, 'x' * 257):
            self.assertEqual(post(dict(spec, submission_key=key))[0], 400)

        folder = batches.locate(mcp_server.AGENTS, receipt['job'], self.scope)
        with patch.dict(os.environ, self.env), patch.object(batches, 'request', synthetic):
            batches.run(folder)
        self.assertEqual(post(spec), (202, receipt))
        self.assertEqual(batches.status(folder)['done'], 1)
        self.assertEqual(batches.status(folder)['run_id'], receipt['run_id'])
        os.utime(folder, (1, 1))
        self.assertEqual(cli.prune()[0], 1)
        self.assertFalse(list(Path(folder).parent.glob('.submission-*')))
        with patch.object(batches, 'model_info', return_value=(MODEL, 'pin', 4096)):
            code, fresh = post(dict(spec, parallel=2))
            self.assertEqual(code, 202)
            self.assertEqual(batches.status(batches.locate(mcp_server.AGENTS, fresh['job']))['done'], 0)

    def test_generation_control(self):
        from localmodels import runs
        scope = self.scope
        project = mcp_server.whois.project_of(scope.main) or os.path.basename(scope.main)
        rid = runs.declare(project, 'shared')['run_id']
        options = dict(jobs=[item(1, '/v1/embeddings')], run_id=rid, submission_key='retry')
        def post():
            return batches.api('POST', '/hub/batches', json.dumps(options), 'application/json', self.project)
        with patch.object(batches, 'model_info', return_value=(MODEL, 'pin', 4096)), patch.object(mcp_server, '_session_folder', return_value=scope):
            code, receipt = post()
            self.assertEqual((code, receipt['run_id']), (202, rid))
            d = batches.locate(mcp_server.AGENTS, receipt['job'], scope)
            def control(action):
                return mcp_server.call('run_control', dict(action=action, run_id=rid, why='review'))
            for verb in ('pause', 'inspect', 'resume'):
                command = [sys.executable, os.path.join(mcp_server.HOME, 'bin', 'localmodels'), verb, '--run-id', rid]
                result = subprocess.run(command, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                state = json.loads(result.stdout)
                self.assertEqual(state['run_id'], rid)
                self.assertEqual(bool(state['paused']), verb != 'resume')
            held = control('pause')
            self.assertEqual(held['blockers'], [dict(automatic=False, reason='review', since=held['paused']['at'])])
            with patch.object(batches, 'perform', side_effect=AssertionError('paused item started')):
                batches.run(d)
            self.assertEqual(batches.status(d)['done'], 0)
            self.assertIsNone(control('resume')['paused'])
            with batches.database(d, True) as db, db: db.execute('UPDATE run SET wake=0')
            with patch.dict(os.environ, self.env), patch.object(batches, 'request', wraps=synthetic) as transport:
                batches.run(d)
            self.assertEqual(transport.call_args.args[-1]['X-Run-ID'], rid)
            self.assertEqual(control('inspect')['done'], 1)
            runs.declare(project, 'shared', end=True, run_id=rid)
            successor = runs.declare(project, 'shared')['run_id']
            self.assertNotEqual(successor, rid)
            self.assertEqual(post(), (202, receipt))
            self.assertFalse(control('pause')['ok'])
            self.assertIsNone(runs.inspect(successor)['paused'])
            # A 3.x job has the same durable job ID and no generation in its saved spec.
            with batches.database(d, True) as db, db:
                spec = json.loads(db.execute('SELECT spec FROM run').fetchone()[0])
                spec.pop('run_id')
                db.execute('UPDATE run SET spec=?', (json.dumps(spec),))
            migrated = batches.status(d)
            self.assertEqual(migrated['job'], receipt['job'])
            self.assertNotIn(migrated['run_id'], (None, successor))
            self.assertEqual(batches.identity(d), migrated['run_id'])

    def test_legacy_receipt_and_pause_migrate_together(self):
        from localmodels import runs
        spec = dict(jobs=[item(1, '/v1/embeddings')], submission_key='before-upgrade')
        def post(): return batches.api('POST', '/hub/batches', json.dumps(spec), 'application/json', self.project)
        with patch.object(batches, '_bind'), patch.object(batches, 'identity', return_value=None), \
             patch.object(batches, 'model_info', return_value=(MODEL, 'pin', 4096)):
            code, receipt = post()
        self.assertEqual(code, 202)
        job = receipt['job']
        folder = batches.locate(mcp_server.AGENTS, job)
        with batches.database(folder) as db:
            old = json.loads(db.execute('SELECT spec FROM run').fetchone()[0])
        project, name = old['project'], job.rsplit('/', 1)[1]
        runs.pause(project, name)
        self.addCleanup(runs.resume, project)
        with ThreadPoolExecutor(3) as pool:
            states = list(pool.map(batches.status, [folder] * 3))
        self.assertEqual(len({s['run_id'] for s in states}), 1)
        rid = states[0]['run_id']
        self.assertTrue(all(s['state'] == 'paused' for s in states))
        self.assertEqual(runs.paused_for(project, name, rid)['run_id'], rid)
        self.assertEqual([s['job'] for s in batches.run_jobs(rid)], [job])
        runs.resume(project, name, run_id=rid)
        with patch.dict(os.environ, self.env), patch.object(batches, 'request', synthetic): batches.run(folder)
        saved = list(batches.results(folder))
        runs.declare(project, name, end=True, run_id=rid)
        runs.declare(project, name)
        self.assertEqual(post(), (202, dict(ok=True, job=job, run_id=rid)))
        self.assertEqual(list(batches.results(folder)), saved)

    def test_ended_generation_preserves_pending_items(self):
        from localmodels import runs
        job, folder = self.submit([item(i, '/v1/embeddings') for i in range(2)], parallel=1)
        state = batches.status(folder)
        rid, project, name = state['run_id'], state['project'], job.rsplit('/', 1)[1]
        def answer(spec, path, body, headers):
            self.assertEqual(headers['X-Run-ID'], rid)
            runs.declare(project, name, end=True, run_id=rid)
            return dict(data=[dict(index=0, embedding=[1])])
        with patch.object(batches, 'request', side_effect=answer) as send:
            batches.run(folder)
        self.assertEqual(send.call_count, 1)
        successor = runs.declare(project, name)['run_id']
        runs.pause(project, name, run_id=successor)
        self.addCleanup(runs.resume, project)
        with patch.object(batches, 'perform') as perform:
            batches.run(folder)
            perform.assert_not_called()
        s = batches.status(folder)
        self.assertEqual((s['run_id'], s['state'], s['done'], s['failed']), (rid, 'ended', 1, 0))
        self.assertEqual([r['custom_id'] for r in batches.results(folder)], ['record/0'])

    def test_partially_committed_legacy_job_after_label_reuse(self):
        from localmodels import runs
        spec = dict(run='shared', parallel=1, jobs=[item(i, '/v1/embeddings') for i in range(2)], submission_key='original')
        def post(): return batches.api('POST', '/hub/batches', json.dumps(spec), 'application/json', self.project)
        with patch.object(batches, '_bind'), patch.object(batches, 'identity', return_value=None), \
             patch.object(batches, 'model_info', return_value=(MODEL, 'pin', 4096)):
            code, receipt = post()
        self.assertEqual(code, 202)
        folder = batches.locate(mcp_server.AGENTS, receipt['job'])
        with batches.database(folder, True) as db, db:
            project = json.loads(db.execute('SELECT spec FROM run').fetchone()[0])['project']
            db.execute('UPDATE item SET ok=1,result=? WHERE seq=1', ('{"ok":true,"response":{"saved":1}}',))
        successor = runs.declare(project, spec['run'])['run_id']
        runs.pause(project, spec['run'], run_id=successor)
        self.addCleanup(runs.resume, project)
        state = batches.status(folder)
        rid = state['run_id']
        self.assertNotEqual(rid, successor)
        self.assertEqual((state['state'], state['done']), ('ended', 1))
        self.assertEqual([s['job'] for s in batches.run_jobs(rid)], [receipt['job']])
        self.assertFalse(list(batches.run_jobs(successor)))
        with patch.object(batches, 'perform') as perform:
            batches.run(folder)
            perform.assert_not_called()
        self.assertEqual(post(), (202, dict(ok=True, job=receipt['job'], run_id=rid)))
        self.assertEqual(list(batches.results(folder))[0]['response'], {'saved': 1})

    def test_interrupted_key_publication(self):
        spec = dict(submission_key='weekly', jobs=[item(1, '/v1/embeddings')])
        def submit(): return batches.api('POST', '/hub/batches', json.dumps(spec), 'application/json', self.project)
        replace = os.replace
        def interrupted(src, dest):
            if os.path.basename(dest) == batches.DB: raise OSError('interrupted submission')
            replace(src, dest)
        with patch.object(batches, 'model_info', return_value=(MODEL, 'pin', 4096)):
            with patch.object(os, 'replace', interrupted), self.assertRaises(OSError): submit()
            orphan = next(Path(mcp_server.AGENTS, self.scope.namespace).glob('*-batch*'))
            self.assertNotIn(str(orphan), batches.queued())
            code, receipt = submit()
            self.assertEqual(code, 202)
            os.utime(orphan, (1, 1))
            self.assertEqual(cli.prune()[0], 1)
            self.assertFalse(Path(batches.marker(str(orphan))).exists())
            self.assertEqual(submit(), (202, receipt))

    def test_embedding_dimensions_and_ids(self):
        path = '/v1/embeddings'
        _, folder = self.submit([item(i, path) for i in range(4)], parallel=1)
        def send(spec, path, body, headers):
            return dict(data=[dict(index=0, embedding=[0] * (1 if body['input'] == '3' else 2))])
        with patch.object(batches, 'request', send): batches.run(folder)
        self.assertEqual((batches.status(folder)['dimensions'], batches.status(folder)['failed']), (2, 1))
        self.assertIn('dimension', list(batches.results(folder, label='record/3'))[0]['error'])
        page = batches.page(folder, include=True, limit=2)
        self.assertEqual(page['next'], 2)
        self.assertEqual(len(batches.page(folder, include=True, after=page['next'])['results']), 2)

    def test_agent_file_contract(self):
        jobs = [dict(label='digest-001', prompt='read the digest', schema={'type': 'object'}, think=False)]
        subdir = Path(self.project, 'digests')
        subdir.mkdir()
        _, folder = self.submit(jobs, folder=str(subdir))
        with patch.object(batches, 'request', return_value=dict(choices=[dict(message=dict(content='{"number": 2}'))])) as send:
            batches.run(folder)
        result = json.loads(Path(folder, 'digest-001.json').read_text())
        self.assertEqual(result['result'], {'number': 2})
        self.assertEqual(result['job']['prompt'], jobs[0]['prompt'])
        self.assertEqual(json.loads(Path(folder, 'summary.json').read_text())['ok'], 1)
        self.assertEqual(list(batches.results(folder))[0]['custom_id'], 'digest-001')
        self.assertTrue(all(c.args[-1]['X-Step'] == 'batch item' for c in send.call_args_list))

        # A retry can be interrupted after removing failed exports but before clearing the committed error.
        _, failed = self.submit(jobs)
        with patch.object(batches, 'request', side_effect=ValueError('invalid test item')): batches.run(failed)
        batches.enqueue(failed)
        for name in ('summary.json', 'digest-001.json'): Path(failed, name).unlink()
        with patch.object(batches, 'request') as send:
            batches.run(failed)
            send.assert_not_called()
        self.assertEqual(json.loads(Path(failed, 'digest-001.json').read_text())['error'], 'ValueError: invalid test item')
        self.assertEqual(json.loads(Path(failed, 'summary.json').read_text())['ok'], 0)

    def test_structured_item_requires_a_complete_answer(self):
        choices = [
            dict(finish_reason='length', message=dict(content='{"records":[{"id":7},')),
            dict(finish_reason='stop', message=dict(content='{"records":[{"id":7},')),
            dict(finish_reason='length', message=dict(content='{"id":7}')),
            dict(finish_reason='stop', message=dict(content='{"id":7} trailing text')),
            dict(finish_reason='stop', message=dict(content='{"id":', reasoning_content='{"id":8}')),
            dict(finish_reason='stop', message=dict(content='{"id":NaN}')),
            dict(finish_reason='stop', message=dict(content='', reasoning_content='{"id":9}')),
        ]
        _, folder = self.submit([item(i, '/v1/chat/completions') for i in range(len(choices))], parallel=1)
        with patch.object(batches, 'request', side_effect=[dict(choices=[c]) for c in choices]):
            batches.run(folder)
        rows = list(batches.results(folder))
        self.assertEqual([r['ok'] for r in rows], [False] * 6 + [True])
        self.assertEqual(rows[-1]['result'], {'id': 9})
        self.assertEqual(batches.retry(folder), 6)
        good = dict(choices=[dict(finish_reason='stop', message=dict(content='{"id":10}'))])
        with patch.object(batches, 'request', return_value=good) as send:
            batches.run(folder)
            self.assertEqual(send.call_count, 6)
        self.assertEqual([r['result']['id'] for r in batches.results(folder)], [10] * 6 + [9])

    def test_structured_item_validates_all_requested_choices(self):
        task = item(1, '/v1/chat/completions')
        task['body']['n'] = 2
        _, folder = self.submit([task])
        first = dict(finish_reason='stop', message=dict(content='{"id":7}'))
        cut = dict(finish_reason='length', message=dict(content='{"id":'))
        for choices in ([first, cut], [first]):
            with patch.object(batches, 'request', return_value=dict(choices=choices)): batches.run(folder)
            self.assertFalse(next(iter(batches.results(folder)))['ok'])
            self.assertEqual(batches.retry(folder), 1)
        with patch.object(batches, 'request', return_value=dict(choices=[first, first])): batches.run(folder)
        self.assertEqual(next(iter(batches.results(folder)))['result'], {'id': 7})

    def test_wait_prune_and_privacy(self):
        job, folder = self.submit([item(2, '/v1/embeddings')])
        with batches.database(folder) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM item').fetchone(), (1,))
            with self.assertRaises(sqlite3.OperationalError): db.execute('DELETE FROM item')
        refusal = HTTPError('http://localhost/', 503, 'unavailable', {'X-Hub-Maintenance': 'peers-only; switched-off', 'Retry-After': '5'},
                            BytesIO(b'private diagnostic about record/2'))
        with patch.object(llmshare, 'urlopen', side_effect=refusal):
            batches.run(folder)
        self.assertTrue(refusal.closed)
        state = batches.status(folder)
        self.assertEqual((state['state'], state['done'], state['failed']), ('waiting', 0, 0))
        self.assertIn('permits only this Mac', state['reason'])
        self.assertNotIn('record/2', json.dumps(batches.overview()))
        os.utime(folder, (1, 1))
        self.assertEqual(cli.prune()[0], 0)
        self.assertEqual(batches.api('GET', '/hub/batches/' + job, b'', '', _sandbox.BOX)[0], 404)
        self.assertEqual(batches.api('GET', '/hub/batches/' + job + '/results', b'', '', self.project)[0], 409)
        with batches.database(folder, True) as db, db: db.execute('UPDATE run SET wake=0')
        with patch.object(batches, 'request', return_value=dict(data=[dict(index=0, embedding=[2])])): batches.run(folder)
        self.assertFalse(Path(folder, 'summary.json').exists())  # a raw batch needs only its committed database
        os.utime(folder, (1, 1))
        with batches.lock(folder) as held:
            self.assertTrue(held)
            self.assertEqual(cli.prune()[0], 0)
        self.assertEqual(cli.prune()[0], 1)
        self.assertFalse(Path(folder).exists())

    def test_runner_budget_and_backoff(self):
        folders = []
        for parallel in (3, 2, 1):
            _, folder = self.submit([item(len(folders), '/v1/embeddings')], parallel=parallel)
            folders.append(folder)
        processes = []

        class Child:
            def poll(self): return None

        def spawn(*args, **kwargs):
            processes.append(args[0][-1]); return Child()

        stop = threading.Event(); threading.Thread(target=lambda: (time.sleep(0.1), stop.set())).start()
        with patch.object(batches, 'queued', side_effect=lambda: iter(folders)), \
             patch.object(batches, 'MAX_RUNNERS', 2), patch.object(batches, 'MAX_RUNNER_THREADS', 4), \
             patch.object(batches.subprocess, 'Popen', side_effect=spawn):
            batches.recover(stop)
        self.assertEqual(processes, [folders[0], folders[2]])   # 3 + 1 threads; the parallel=2 job stays queued
        for lock_name, max_runners, expected in [('batch.lock', 1, []), ('runner.lock', 2, [folders[2]])]:
            processes.clear()
            stop = threading.Event()
            with batches.lock(folders[0], lock_name), patch.object(batches, 'queued', return_value=folders), \
                 patch.object(batches, 'MAX_RUNNERS', max_runners), patch.object(batches, 'MAX_RUNNER_THREADS', 4), \
                 patch.object(stop, 'wait', side_effect=lambda _: stop.set()), patch.object(batches.subprocess, 'Popen', side_effect=spawn):
                batches.recover(stop)
            self.assertEqual(processes, expected)

        batches._runner_failed(folders[0], -9)
        state = batches.status(folders[0])
        self.assertEqual(state['state'], 'waiting')
        self.assertIn('exited -9', state['reason'])
        self.assertGreater(state['retry_at'], time.time())
        first = state['retry_at']; batches._runner_failed(folders[0], -9)
        self.assertGreater(batches.status(folders[0])['retry_at'], first)

        fingerprint = dict(variant=MODEL + '@8bit', bytes=1024, format='test', definition='abc')
        peer = dict(name='peer', state='up', batch_inference=1,
                    families={MODEL: dict(match=True, fingerprint=fingerprint,
                                          copies=[dict(context=65536, state='IDLE'), dict(context=16384, state='IDLE'),
                                                  dict(context=4096, state='IDLE', stalled=True)])})
        with patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([])), patch.object(llmshare, 'read_ok', return_value=False), \
             patch.object(batches.peers, 'view', return_value=[peer]):
            _, _, context = batches.model_info(MODEL, ['peer'])
            self.assertEqual(context, 16384)
            for copy in peer['families'][MODEL]['copies']: copy['stalled'] = True
            with self.assertRaisesRegex(ValueError, 'cannot pin'):
                batches.model_info(MODEL, ['peer'])

    def test_pause_releases_runner_budget(self):
        from localmodels import runs
        folders = []
        for i in range(5):
            project = Path(self.project, str(i))
            project.mkdir()
            spec = dict(run='shared', jobs=[item(i, '/v1/embeddings')], parallel=16, submission_key='daily')
            with patch.object(batches, 'model_info', return_value=(MODEL, 'pin', 4096)):
                code, receipt = batches.api('POST', '/hub/batches', json.dumps(spec), 'application/json', str(project))
            self.assertEqual(code, 202)
            folder = batches.locate(mcp_server.AGENTS, receipt['job'])
            folders.append(folder)
            if i < 4:
                project_name = batches.status(folder)['project']
                runs.pause(project_name, 'shared' if i % 2 else None)
                self.addCleanup(runs.resume, project_name)
        stop = threading.Event()
        with patch.object(batches, 'queued', return_value=folders), patch.object(stop, 'wait', side_effect=lambda _: stop.set()), \
             patch.object(batches.subprocess, 'Popen') as spawn:
            batches.recover(stop)
        self.assertEqual([c.args[0][-1] for c in spawn.call_args_list], folders[-1:])
        with patch.dict(os.environ, self.env), patch.object(batches, 'request', synthetic):
            batches.run(folders[-1])
            self.assertTrue(batches.status(folders[-1])['finished'])
            for folder in folders[:-1]:
                batches.run(folder)
                self.assertEqual(batches.status(folder)['state'], 'paused')
                runs.resume(batches.status(folder)['project'])
                batches.run(folder)
                self.assertTrue(batches.status(folder)['finished'])

    def test_pause_during_admission(self):
        from localmodels import gateway, runs
        job, folder = self.submit([item(i, '/v1/embeddings') for i in range(2)], parallel=1)
        server = gateway.Server(('127.0.0.1', 0), gateway.Door)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        seen, waiting = [], threading.Event()
        def fits(*args):
            if seen: waiting.set()
            return not seen
        def infer(door, method, path, data, *args, **kwargs):
            seen.append(json.loads(data)['input'])
            return (*door._send(200, dict(data=[dict(index=0, embedding=[1])])), None)
        project = batches.status(folder)['project']
        with patch.object(llmshare, 'HUB', 'http://127.0.0.1:%d' % server.server_port), \
             patch.object(gateway, 'PORT', server.server_port), patch.object(gateway.whois, 'peer_pid', return_value=0), \
             patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([dict(ROW, parallel=1)])), patch.object(llmshare, 'read_ok', return_value=True), \
             patch.object(gateway.Door, 'forward', infer):
            with patch.object(gateway.admission, 'fits', side_effect=fits):
                runner = threading.Thread(target=batches.run, args=(folder,), daemon=True)
                runner.start()
                try:
                    self.assertTrue(waiting.wait(5), batches.status(folder))
                    runs.pause(project, job.rsplit('/', 1)[1])
                    runner.join(4)
                    self.assertFalse(runner.is_alive())
                    self.assertEqual((batches.status(folder)['done'], batches.status(folder)['state']), (1, 'paused'))
                finally: runs.resume(project)
            batches.run(folder)
        self.assertEqual(seen, ['0', '1'])
        self.assertTrue(batches.status(folder)['finished'])

    def test_pause_preserves_retry_deadline(self):
        from localmodels import runs
        job, folder = self.submit([item(1, '/v1/embeddings')])
        batches._runner_failed(folder, -9)
        state = batches.status(folder)
        run = job.rsplit('/', 1)[1]
        project = state['project']
        self.addCleanup(runs.resume, project)
        runs.pause(project, run + '-other')
        self.assertEqual(batches.status(folder)['state'], 'waiting')
        runs.pause(project, run)
        self.assertEqual(batches.status(folder)['state'], 'paused')
        runs.resume(project, run)
        with patch.object(batches, 'perform') as perform:
            batches.run(folder)
            perform.assert_not_called()
        self.assertEqual(batches.status(folder), state)

    def test_legacy_agent_plan_after_name_reuse(self):
        from localmodels import gateway, runs
        options = dict(run='shared', phase='old phase', submission_key='original',
                       jobs=[dict(label=str(i), prompt='answer') for i in range(2)])
        def submit():
            return batches.api('POST', '/hub/batches', json.dumps(options), 'application/json', self.project)
        with patch.object(batches, '_bind'), patch.object(batches, 'identity', return_value=None), \
             patch.object(batches, 'model_info', return_value=(MODEL, 'pin', 4096)):
            code, receipt = submit()
        self.assertEqual(code, 202)
        folder = batches.locate(mcp_server.AGENTS, receipt['job'])
        with batches.database(folder) as db: spec = json.loads(db.execute('SELECT spec FROM run').fetchone()[0])
        project = spec['project']
        phase = dict(name=spec['phase'], items=spec['total'])
        old_body = dict(project=project, run='shared', phases=[phase], end=False)
        server = gateway.Server(('127.0.0.1', 0), gateway.Door)
        self.addCleanup(server.server_close)
        # A complete v3 POST can outlive the caller in the shared listener's backlog.
        import http.client
        conn = http.client.HTTPConnection('127.0.0.1', server.server_port)
        with batches.lock(folder, 'runner.lock'):
            conn.request('POST', '/hub/runs', body=json.dumps(old_body))
            conn.close()
            batches._remember_queued_legacy_plans.cache_clear()  # the first worker after the handoff
            self.assertTrue(batches.legacy_plan(old_body))
            rid = batches.identity(folder)
        runs.declare(project, 'shared', end=True, run_id=rid)
        successor = runs.declare(project, 'shared', [dict(name='new phase', items=7)])
        url = f'http://127.0.0.1:{server.server_port}/hub/runs'
        def post(body):
            req = batches.urllib.request.Request(url, data=json.dumps(body).encode())
            with llmshare.urlopen(req, timeout=5) as response: return json.load(response)
        with patch.object(gateway, 'PORT', server.server_port):
            with patch.object(server, 'process_request', server.process_request_thread): server.handle_request()
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.shutdown)
            self.assertEqual(runs.current(project, 'shared'), successor)
            with patch.object(gateway.whois, 'caller_pid', return_value=None), self.assertRaises(HTTPError) as ambiguous:
                post(old_body)
            self.assertEqual(ambiguous.exception.code, 409)
            ambiguous.exception.close()
            with patch.object(gateway.whois, 'caller_pid', return_value=123), \
                 patch.object(gateway.whois, 'args_env', return_value=(['python', 'localmodels', 'agent-run', folder], {})), \
                 self.assertRaises(HTTPError) as runner:
                post(old_body)
            self.assertEqual(runner.exception.code, 409)
            runner.exception.close()
            self.assertEqual(runs.current(project, 'shared'), successor)
            with patch.object(gateway.whois, 'caller_pid', return_value=123), \
                 patch.object(gateway.whois, 'args_env', return_value=(['python', 'client.py'], {})):
                self.assertEqual(post(old_body)['run_id'], successor['run_id'])
            self.assertEqual(post(dict(old_body, phases=[dict(name='another phase', items=2)]))['run_id'], successor['run_id'])
            self.assertEqual(post(dict(old_body, run_id=successor['run_id']))['run_id'], successor['run_id'])
        self.assertEqual(submit(), (202, dict(ok=True, job=receipt['job'], run_id=rid)))

    def test_unbound_pinned_inference_requires_peer_link(self):
        from localmodels import gateway, peers
        local = gateway.Server(('127.0.0.1', 0), gateway.Door)
        peer = gateway.LinkServer(('127.0.0.1', 0), gateway.Door)
        peer.hosts = {f'127.0.0.1:{peer.server_port}'}
        for server in (local, peer):
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        token = Path(self.project, 'peer-token')
        token.write_text('a' * 32); token.chmod(0o600)
        headers = {'X-Run': 'reused', 'X-Project': 'test', 'X-Batch-Pin': '0' * 64,
                   'X-Hub-From': 'old-front', 'X-Hub-Token': token.read_text()}
        def post(server, path):
            return llmshare.urlopen(batches.urllib.request.Request(f'http://127.0.0.1:{server.server_port}' + path,
                                    data=b'{"model":"test/model","input":"hello"}', headers=headers), timeout=5)
        with patch.object(peers, 'TOKEN_FILE', str(token)), patch.object(gateway, 'PORT', local.server_port), \
             patch.object(gateway.Door, 'generate', autospec=True, side_effect=lambda door, *args: door._send(200, {})) as dispatch:
            for routes in (batches.ROUTES, batches.DURABLE_ROUTES):
                route = routes['/v1/embeddings']
                with self.assertRaises(HTTPError) as legacy: post(local, route)
                with legacy.exception as error:
                    self.assertEqual(error.code, 503)
                    self.assertTrue(batches.agent.transient(error)[0])
                dispatch.assert_not_called()
                with post(peer, route) as reply: self.assertEqual(reply.status, 200)
                self.assertEqual(dispatch.call_args.args[0]._link, 'old-front')
                dispatch.reset_mock()
            with post(local, '/v1/embeddings') as reply: self.assertEqual(reply.status, 200)
            dispatch.assert_called_once()

    def test_generation_names_survive_local_and_linked_headers(self):
        from localmodels import gateway, runs
        project, run, phase = 'Review 20% — 東京', 'Audit — draft', 'Résultats ✓'
        with patch.object(batches, 'model_info', return_value=(MODEL, '0' * 64, 4096)):
            _, d = batches.submit(mcp_server.AGENTS, self.scope, self.project, project,
                                  [item(1, '/v1/embeddings')], 1, False, run, phase, MODEL, [])
        seen = []
        def receive(req, **kw):
            headers = dict(req.header_items())
            def read(headers):
                raw = ''.join(f'{k}: {v}\r\n' for k, v in headers.items()) + '\r\n'
                return http.client.parse_headers(BytesIO(raw.encode('latin1')))
            door = object.__new__(gateway.Door)
            door.headers = read(headers)
            door._body = lambda: req.data
            door._link = None
            def dispatch(path, body, payload, actual):
                names = runs.from_headers(door.headers, actual)
                seen.append((actual, names['run'], names['phase']))
                linked = {'X-Project': actual, 'X-Run': names['run'], 'X-Phase': names['phase']}
                runs.encode_batch_names(linked)
                incoming = read(linked)
                runs.decode_batch_names(incoming)
                seen.append(tuple(incoming[k] for k in ('X-Project', 'X-Run', 'X-Phase')))
                return BytesIO(b'{"data":[{"index":0,"embedding":[1]}]}')
            door.generate = dispatch
            return door.batch_inference(batches.GENERATION_ROUTES['/v1/embeddings'])
        with patch.object(llmshare, 'urlopen', side_effect=receive): batches.run(d)
        self.assertEqual(seen, [(project, run, phase)] * 2)
        self.assertEqual(batches.status(d)['failed'], 0)
        self.assertTrue(batches.status(d)['finished'])

    def test_same_second_default_runs_in_distinct_project_folders(self):
        from localmodels import runs
        def submit(folder, **options):
            root = Path(self.project, folder, 'project')
            root.mkdir(parents=True, exist_ok=True)
            return mcp_server.start('batch', [item(0, '/v1/embeddings')], parallel=1, folder=str(root), **options)
        with patch.object(batches, 'model_info', return_value=(MODEL, '0' * 64, 4096)), \
             patch.object(time, 'strftime', return_value='20261125-010203'):
            first, a = submit('one')
            second, b = submit('two', submission_key='key')
            self.assertEqual(submit('two', submission_key='key')[0], second)
            self.assertEqual(first.split('/')[1], second.split('/')[1])
            left, right = runs.resolve(batches.identity(a)), runs.resolve(batches.identity(b))
            self.assertEqual(left['project'], right['project'])
            self.assertEqual(left['run'], first.split('/')[1])
            self.assertNotEqual(left['run'], right['run'])
            self.assertNotEqual(left['namespace'], right['namespace'])
            with self.assertRaisesRegex(ValueError, 'another project folder'): submit('two', run=left['run'])
            with self.assertRaisesRegex(ValueError, 'another project folder'): submit('two', run_id=left['run_id'])

    def test_batch_header_encoding_is_explicit_and_rejects_controls(self):
        from localmodels import runs
        names = {'X-Project': '100%2F', 'X-Run': 'literal %0A'}
        runs.decode_batch_names(names)
        self.assertEqual(names['X-Run'], 'literal %0A')
        runs.encode_batch_names(names)
        self.assertEqual(names, {'X-Project': '100%2F', 'X-Run': 'literal %0A'})
        names['X-Run'] = '判定'
        runs.encode_batch_names(names)
        self.assertEqual(names['X-Project'], '100%2F')
        for bad in ('%0D%0A', '%00', '%FF'):
            with self.assertRaises(ValueError): runs.decode_batch_names(dict(names, **{'X-Run': bad}))
        runs.decode_batch_names(names)
        self.assertEqual(names, {'X-Project': '100%2F', 'X-Run': '判定'})

    def test_active_generation_rejected_by_gateway_backs_off(self):
        _, d = self.submit([item(0, '/v1/embeddings')])
        refusal = HTTPError('http://localhost/', 409, 'inactive', {'X-Batch-Ended': '1'}, BytesIO())
        with patch.object(llmshare, 'urlopen', side_effect=refusal) as send:
            batches.run(d)
            batches.run(d)
        s = batches.status(d)
        self.assertEqual(send.call_count, 1)
        self.assertEqual((s['state'], s['done']), ('waiting', 0))
        self.assertIn('identity', s['reason'])
        self.assertGreater(s['retry_at'], time.time())

    def test_saved_agent_context_on_wire(self):
        from localmodels import gateway
        job = dict(label='one', prompt='answer')
        _, folder = self.submit([job])
        server = gateway.Server(('127.0.0.1', 0), gateway.Door)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        rows = [dict(ROW, context=1024, parallel=1), dict(ROW, id=MODEL + ':2', parallel=1)]
        seen = []
        def infer(door, method, path, data, *args, **kwargs):
            seen.append(json.loads(data)['model'])
            return (*door._send(200, dict(choices=[dict(message=dict(content='done'))])), None)
        with patch.object(llmshare, 'HUB', 'http://127.0.0.1:%d' % server.server_port), \
             patch.object(gateway, 'PORT', server.server_port), patch.object(gateway.whois, 'peer_pid', return_value=0), \
             patch.object(llmshare, 'loaded', side_effect=_sandbox.listing(rows)), patch.object(llmshare, 'read_ok', return_value=True), \
             patch.object(gateway.Door, 'forward', infer):
            batches.run(folder)
            self.assertEqual(seen, [rows[1]['id']])
            request = batches.urllib.request.Request(llmshare.HUB + batches.ROUTES['/v1/chat/completions'],
                        data=json.dumps(dict(model=MODEL, messages=[])).encode(),
                        headers={'X-Batch-Pin': batches.status(folder)['pin'], 'X-Step': 'batch item'})
            with self.assertRaises(HTTPError) as legacy: llmshare.urlopen(request)
            self.assertEqual(legacy.exception.code, 503)
            legacy.exception.close()
        self.assertEqual(batches.status(folder)['failed'], 0)

    def test_agent_context_at_destination(self):
        from localmodels import gateway, peers
        door = object.__new__(gateway.Door)
        door._batch_pin = batches.pin(peers.fingerprint(ROW))
        small = dict(ROW, context=1024)
        large = dict(ROW, id=MODEL + ':2')
        with patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([small, large])), patch.object(llmshare, 'read_ok', return_value=True), \
             patch.object(llmshare, 'copies', return_value=[small['id'], large['id']]), patch.object(peers.LINK, 'replicas', return_value=[]):
            door._batch_context = 4096
            self.assertEqual(door._candidates(MODEL), [large['id']])
            door._batch_context = 0
            self.assertEqual(set(door._candidates(MODEL)), {large['id'], small['id']})

        fingerprint = peers.fingerprint(ROW)
        family = dict(fingerprint=fingerprint, copies=[dict(small, fingerprint=fingerprint)])
        report = dict(batch_inference=1, families={MODEL: family})
        from types import SimpleNamespace
        link = peers.Link()
        link.peers['approved'] = SimpleNamespace(report=report)
        replica = peers.cid(MODEL, 'approved')
        with patch.object(peers, 'LINK', link), patch.object(llmshare, 'copies', return_value=[]), \
             patch.object(link, 'replicas', return_value=[replica]), patch.object(link, 'first_free', return_value=True):
            door._batch_peers = {'approved'}
            self.assertEqual(door._candidates(MODEL), [replica])  # raw batches may use older peers
            door._batch_context = 4096
            self.assertEqual(door._candidates(MODEL), [])
            report['batch_context'] = 1
            self.assertEqual(door._candidates(MODEL), [])
            family['copies'].append(dict(large, fingerprint=dict(fingerprint, bytes=2048)))
            self.assertEqual(door._candidates(MODEL), [])
            family['copies'][-1]['fingerprint'] = fingerprint
            self.assertEqual(door._candidates(MODEL), [replica])
            door._batch_peers = set()
            self.assertEqual(door._candidates(MODEL), [])

    def test_two_gateways(self):
        for endpoint in batches.ROUTES:
            with self.subTest(endpoint=endpoint): self.interrupt(endpoint, 10000 if LARGE else 64)

    def interrupt(self, endpoint, count):
        from test_peers import TOKEN, free_port, lmstudio_home, ps_row
        from contextlib import ExitStack
        import tempfile

        # The peer blocks with item 8 in flight. Later the local engine blocks with item 24 in flight.
        # Each engine records every invocation, including those that returned no response to a killed worker.
        seen = collections.defaultdict(collections.Counter)
        blocked = {name: threading.Event() for name in ('peer', 'front')}
        release = {name: threading.Event() for name in blocked}
        class Engine(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_POST(self):
                length = int(self.headers['Content-Length'])
                data = self.rfile.read(length)
                if len(data) != length: return                # the sandbox gateway was stopped mid-request
                body = json.loads(data)
                text = body['input'] if 'input' in body else body['messages'][0]['content']
                n = int(text.rsplit(' ', 1)[1])
                host = self.server.name
                seen[host][n] += 1
                if n >= (8 if host == 'peer' else 24) and not release[host].is_set():
                    blocked[host].set()
                    release[host].wait(60)
                if self.path == '/v1/embeddings':
                    out = {} if n == count - 1 else dict(data=[dict(index=0, embedding=[n, 1])])
                else:
                    content = json.dumps(dict(number=n))
                    if n == count - 1: content = '{"shipment":' + content
                    out = dict(choices=[dict(message=dict(content=content), finish_reason='stop')])
                data = json.dumps(out).encode()
                try:
                    self.send_response(200); self.send_header('Content-Length', str(len(data))); self.end_headers(); self.wfile.write(data)
                except OSError: pass                      # this request was in flight when its gateway exited

        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=self.project)))
            port, link = free_port(), free_port()
            api = f'http://127.0.0.1:{port}/hub/batches'
            envs, processes = {}, {}
            for name in ('peer', 'front'):
                state = root / name
                state.mkdir()
                engine = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Engine)
                engine.name = name
                threading.Thread(target=engine.serve_forever, daemon=True).start()
                stack.callback(engine.server_close); stack.callback(engine.shutdown)
                lms = lmstudio_home(str(state / 'lmstudio'), 'model: test/family\n')
                (state / 'lmstudio/ps.json').write_text(json.dumps([dict(ps_row(MODEL), modelKey=MODEL, parallel=4)]))
                settings = dict(name=name, families={MODEL: dict(key=MODEL, copies=1, parallel=4, context=4096, recycle=False)})
                if name == 'peer': settings['serve'] = dict(address='127.0.0.1', port=link)
                else:
                    settings['peers'] = dict(peer=dict(url=f'http://127.0.0.1:{link}'))
                    (state / 'off.json').write_text(json.dumps(dict(at=time.time(), before=[MODEL], peers=True)))
                (state / 'models.json').write_text(json.dumps(settings))
                (state / 'peer-token').write_text(TOKEN); (state / 'peer-token').chmod(0o600)
                envs[name] = dict(self.env, PWD=self.project, LOCALMODELS_STATE=str(state), LMS=lms, LOCALMODELS_NO_KEEPER='1',
                                  LOCALMODELS_PORT=str(port if name == 'front' else free_port()), LMSTUDIO_URL=f'http://127.0.0.1:{engine.server_port}')

            def stop(p):
                if p.poll() is None: p.kill()
                p.wait(timeout=10)
            def start(name):
                with (root / (name + '.log')).open('ab') as log:
                    p = subprocess.Popen([sys.executable, __file__, '--serve'], env=envs[name], stdout=log, stderr=log)
                stack.callback(stop, p)
                processes[name] = p
            start('peer'); start('front')
            stack.callback(release['front'].set); stack.callback(release['peer'].set)
            def linked():
                try: return json.loads((root / 'front/link.json').read_text())['peers'][0]['state'] == 'up'
                except (OSError, KeyError, ValueError, IndexError): return False
            self.assertTrue(_sandbox.until(linked, 30), 'the sandbox peer must be eligible')
            items = [item(i, endpoint) for i in range(count)]
            schema = dict(type='object', properties=dict(number=dict(type='integer')), required=['number'], additionalProperties=False)
            for i, task in enumerate(items):
                if endpoint.endswith('embeddings'):
                    task['body']['input'] = f'search_document: Test passage about shipment number {i}'
                else:
                    task['body']['messages'][0]['content'] = f'Extract the shipment number from this note: shipment number {i}'
                    task['body']['response_format'] = dict(type='json_schema', json_schema=dict(name='shipment', strict=True, schema=schema))
            key = 'shipment-' + endpoint.rsplit('/', 1)[-1]
            spec = dict(jobs=items, parallel=2, peers=['peer'])
            filename = root / 'requests.json'
            filename.write_text(json.dumps(spec))
            cli_cmd = [sys.executable, str(Path(cli.HOME, 'bin/localmodels'))]
            if endpoint.endswith('embeddings'):
                cmd = [sys.executable, '-c', 'import json,sys,urllib.request as u; '
                       'r=u.Request(sys.argv[1],data=open(sys.argv[2],"rb").read(),headers={"Content-Type":"application/json","Idempotency-Key":sys.argv[3]}); '
                       'reply=u.urlopen(r); print(reply.status if len(sys.argv)>4 else json.dumps(json.load(reply)))', api, str(filename), key]
                lost = subprocess.run(cmd + ['discard-receipt'], cwd=self.project, env=envs['front'], capture_output=True, text=True, check=True, timeout=30)
                self.assertEqual(lost.stdout.strip(), '202')
            else: cmd = cli_cmd + ['batch', str(filename), '--submission-key', key]
            reply = subprocess.run(cmd, cwd=self.project, env=envs['front'], capture_output=True, text=True, timeout=30)
            self.assertEqual(reply.returncode, 0, reply.stderr + reply.stdout)
            job = batches.JOB_ID.search(reply.stdout)[0]        # the submitter has exited
            folder = batches.locate(mcp_server.AGENTS, job, self.scope)
            def jobs(*args, cwd=self.project, check=True):
                return subprocess.run(cli_cmd + ['jobs', job, *args], cwd=cwd, env=dict(envs['front'], PWD=str(cwd)),
                                      capture_output=True, text=True, timeout=30, check=check)
            def status(): return json.loads(jobs().stdout)
            def wait_state(expected, seconds):
                deadline = time.monotonic() + seconds
                while True:
                    state = status()
                    if state['state'] == expected: return state
                    if time.monotonic() >= deadline: self.fail(f'expected {expected}: {state}')
                    time.sleep(1)
            rid = status()['run_id']
            self.assertTrue(rid)
            if endpoint.endswith('embeddings'):
                self.assertEqual(json.loads(reply.stdout), dict(ok=True, job=job, run_id=rid))
                self.assertEqual(list(Path(folder).parent.glob('*/' + batches.DB)), [Path(folder, batches.DB)])
                filename.write_text(json.dumps(dict(spec, parallel=1)))
                conflict = subprocess.run(cmd, cwd=self.project, env=envs['front'], capture_output=True, text=True, timeout=30)
                self.assertNotEqual(conflict.returncode, 0)
                self.assertIn('HTTP Error 409', conflict.stderr)
                filename.write_text(json.dumps(spec))
            def saved_counts():
                ids = (int(r['custom_id'].split('/')[1]) for r in batches.results(folder))
                return {i: seen['front'][i] + seen['peer'][i] for i in ids}
            self.assertTrue(blocked['peer'].wait(30), status())
            before_loss = saved_counts()
            self.assertTrue(before_loss)
            stop(processes['peer'])
            release['peer'].set()
            self.assertIn('replica', wait_state('waiting', 35)['reason'])
            (root / 'front/off.json').unlink()
            self.assertTrue(blocked['front'].wait(45), status())
            stop(processes['front'])
            runner = json.loads(Path(folder, 'runner.json').read_text())['pid']
            os.kill(runner, signal.SIGKILL)
            self.assertTrue(_sandbox.until(lambda: not llmshare._flock_test(str(Path(folder, 'batch.lock'))), 10))
            before_restart = saved_counts()
            self.assertTrue(len(before_loss) < len(before_restart) < count)
            release['front'].set()
            start('front')                                     # recovery discovers the run with no client present
            final = wait_state('completed', 1200 if LARGE else 60)
            self.assertEqual((final['job'], final['run_id'], final['done'], final['failed']), (job, rid, count, 1))
            replay = subprocess.run(cmd, cwd=self.project, env=envs['front'], capture_output=True, text=True, check=True, timeout=30)
            self.assertEqual(batches.JOB_ID.search(replay.stdout)[0], job)
            if endpoint.endswith('embeddings'):
                self.assertEqual(json.loads(replay.stdout), json.loads(reply.stdout))
            else: self.assertEqual(status()['run_id'], rid)
            denied = jobs('--results', cwd=root, check=False)
            self.assertEqual(denied.returncode, 1)
            self.assertFalse(json.loads(denied.stdout)['ok'])
            outcomes = [json.loads(line) for line in jobs('--results').stdout.splitlines()]
            self.assertEqual([r['custom_id'] for r in outcomes], [j['custom_id'] for j in items])
            for i, r in enumerate(outcomes[:-1]):
                self.assertTrue(r['ok'], r.get('error'))
                response = r['response']
                n = response['data'][0]['embedding'][0] if 'data' in response else r['result']['number']
                self.assertEqual(n, i)
            self.assertFalse(outcomes[-1]['ok'])
            self.assertTrue(outcomes[-1]['error'])
            if endpoint.endswith('completions'):
                self.assertIn('structured answer', outcomes[-1]['error'])
                self.assertNotIn('result', outcomes[-1])
            for saved in (before_loss, before_restart):
                self.assertEqual(saved, {i: seen['front'][i] + seen['peer'][i] for i in saved})
            for path in root.glob('*/requests.jsonl*'):
                shared = path.read_text()
                self.assertNotIn('record/', shared)
                self.assertNotIn('shipment number', shared)
            print(f'{endpoint}: {count - 1} answers, 1 item error; {len(before_loss)} saved at peer loss, '
                  f'{len(before_restart)} at restart, none recomputed', flush=True)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--serve']:
        from localmodels import gateway
        # Avoid a system-wide lsof for every synthetic inference. Project authorization still checks the actual socket.
        with patch.object(gateway.whois, 'peer_pid', return_value=0):
            sys.exit(gateway.main())
    if sys.argv[1:2] == ['--runner']:
        with patch.object(batches, 'request', synthetic):
            sys.exit(batches.run(sys.argv[2]))
    suite = unittest.main(exit=False).result
    print(f'{suite.testsRun - len(suite.errors) - len(suite.failures)} of {suite.testsRun} ok')
    sys.exit(not suite.wasSuccessful())
