#!/usr/bin/env python3
"""Durable stages, pinned models and opportunistic dispatch in the batch sandbox."""
import _sandbox
import contextlib
import glob
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from localmodels import agent, batches, llmshare, mcp_server, workflows

SCHEMA = dict(type='object', properties={'check': dict(type='boolean')}, required=['check'])
DECIDE = dict(id='decide', prompt='private input', schema=SCHEMA, role='fast')
VERIFY = dict(id='verify', needs=['decide'], prompt='verify', model='second',
              when=dict(stage='decide', field='check', equals=True))


class Workflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=_sandbox.BOX)
        self.addCleanup(tmp.cleanup)
        self.scope = mcp_server._project(tmp.name)
        self.root = self.scope.main
        for target, name, options in [
            (batches, 'model_info', dict(side_effect=lambda model, allowed: (model or 'first', (model or 'first') + '-pin', 4096))),
            (llmshare, 'hub_post', dict(return_value={})),
            (llmshare, 'settings', dict(return_value={'roles': {'fast': 'first'}})),
        ]:
            ctx = patch.object(target, name, **options)
            setattr(self, name, ctx.start())
            self.addCleanup(ctx.stop)

    def submit(self, stages, workflow=True, parallel=1, **options):
        return batches.submit(mcp_server.AGENTS, self.scope, self.root, os.path.basename(self.root),
                              stages, parallel, False, None, None, None, [], workflow=workflow, **options)

    def test_graph_and_branch_validation(self):
        cases = [
            [], [DECIDE, DECIDE], [dict(DECIDE, id='../x')], [dict(DECIDE, role='missing')],
            [dict(DECIDE, model='first')], [dict(DECIDE, profile='invalid')], [dict(DECIDE, needs='other')],
            [dict(DECIDE, needs=['decide'])], [dict(DECIDE, needs=['verify']), VERIFY], [VERIFY],
            [DECIDE, dict(VERIFY, needs=[])], [DECIDE, dict(VERIFY, needs=['decide', 'decide'])],
            [dict(DECIDE, schema=None), VERIFY], [dict(DECIDE, schema=dict(SCHEMA, required=[])), VERIFY],
            [DECIDE, dict(VERIFY, when=dict(VERIFY['when'], field='typo'))],
            [DECIDE, dict(VERIFY, when=dict(VERIFY['when'], equals=1))],
            [DECIDE, dict(VERIFY, when=dict(VERIFY['when'], expr='True'))],
            [DECIDE, dict(VERIFY, when=None)], [dict(DECIDE, url='/v1/embeddings')],
            [dict(DECIDE, system={})], [dict(DECIDE, prompt='   ')], [dict(DECIDE, think='false')],
            [dict(DECIDE, think_schema=0)], [dict(DECIDE, nonempty='yes')], [dict(DECIDE, wait_down=-1)],
            [dict(DECIDE, retry_empty=True)], [dict(DECIDE, max_turns=0)], [dict(DECIDE, max_tokens=0.5)],
            [dict(DECIDE, schema=[])], [dict(DECIDE, schema={'required': ['check', 1]})],
            [dict(DECIDE, schema={'properties': 'invalid'})], [dict(DECIDE, schema={'items': {'type': 'decimal'}})],
            [dict(DECIDE, steps=['other'])], [dict(DECIDE, profile=False)],
        ]
        for stages in cases:
            with self.subTest(stages=stages), self.assertRaises(ValueError):
                self.submit(stages)
        with self.assertRaises(ValueError): self.submit([DECIDE], opportunistic='false')
        with self.assertRaises(ValueError): self.submit([dict(prompt='test', single_pass=True)], workflow=False)
        with self.assertRaises(ValueError): batches.decode(json.dumps(dict(jobs=[DECIDE], stages=[VERIFY])))
        self.assertEqual(self.model_info.call_count, 0)
        self.assertFalse(Path(mcp_server.AGENTS, self.scope.namespace).exists())

    def test_roles(self):
        self.assertEqual(workflows.validate_roles({'a-b': 'test/model'}), {'a-b': 'test/model'})
        for bad in (None, [], 'fast', {'fast': None}, {'bad role': 'm'}, {'': 'm'}, {'fast': ' '}, {'x': 'a\nb'}):
            with self.subTest(roles=bad), self.assertRaises(ValueError): workflows.validate_roles(bad)

    def test_pins_branch_and_replay(self):
        skip = dict(VERIFY, id='other', when=dict(VERIFY['when'], equals=False))
        stages = [VERIFY, DECIDE, skip, dict(id='child', prompt='unused', needs=['other'])]
        job, d = self.submit(stages, submission_key='one')
        d = os.path.realpath(d)
        self.assertIn(d, list(batches.queued()))
        self.assertEqual(batches.locate(mcp_server.AGENTS, job, self.scope), d)
        self.assertIsNone(batches.locate(mcp_server.AGENTS, job, mcp_server._project(_sandbox.BOX)))
        self.settings.return_value['roles']['fast'] = 'replacement'
        self.model_info.side_effect = AssertionError('must not repin')
        self.assertEqual(self.submit(stages, submission_key='one'), (job, d))
        with self.assertRaises(batches.SubmissionConflict):
            self.submit(stages, submission_key='one', opportunistic=True)
        calls = []

        def answer(task, model, *args, **kwargs):
            calls.append((task['id'], model, task['prompt']))
            return dict(ok=True, answer='private prose', result={'check': True} if task['id'] == 'decide' else None)

        with patch.object(agent, 'run_job', side_effect=answer): batches.run(d)
        self.assertEqual([(i, m) for i, m, _ in calls], [('decide', 'first'), ('verify', 'second')])
        self.assertIn('"check": true', calls[1][2])
        self.assertNotIn('private prose', calls[1][2])
        self.assertNotIn('private input', calls[1][2])
        rows = list(batches.results(d))
        self.assertEqual([r['custom_id'] for r in rows], [s['id'] for s in stages])
        self.assertTrue(rows[2]['skipped'] and rows[3]['skipped'])
        status = batches.status(d)
        self.assertEqual((status['done'], status['failed'], status['finished']), (4, 0, True))
        self.assertTrue(status['workflow'])
        self.assertEqual(status['efficiency']['skipped'], 2)
        self.assertEqual(status['efficiency']['successful'], 2)
        self.assertNotIn('private', json.dumps(status))
        self.assertEqual(batches.retry(d), 0)

    def test_restart_and_retry(self):
        # A deferred dispatch releases the runner. A later process reuses the committed branch input.
        _, d = self.submit([DECIDE, VERIFY, dict(id='end', prompt='finish', needs=['verify'])])
        calls = []

        def answer(spec, task, progress):
            name = task['id']
            calls.append(name)
            self.assertEqual(spec['pin'], spec['model'] + '-pin')
            if name == 'decide': return dict(ok=True, result={'check': True})
            if name == 'verify':
                if calls.count('verify') == 1: raise agent.Deferred('waiting for capacity', 10)
                if calls.count('verify') == 2: return dict(ok=False, error='test item failure')
                return dict(ok=True, answer='use this')
            self.assertIn('use this', task['prompt'])
            return dict(ok=True, answer='finished')

        with patch.object(batches, 'perform', side_effect=answer):
            batches.run(d)
            self.assertEqual(batches.status(d)['state'], 'waiting')
            self.assertEqual(batches.status(d)['done'], 1)
            with patch.object(batches.time, 'time', return_value=batches.status(d)['retry_at'] + 1):
                batches.run(d)
            self.assertEqual(batches.status(d)['failed'], 2)
            self.assertEqual(calls, ['decide', 'verify', 'verify'])
            self.assertEqual(batches.retry(d), 2)
            self.assertNotIn('efficiency', batches.status(d))
            batches.run(d)
        self.assertEqual(calls, ['decide', 'verify', 'verify', 'verify', 'end'])
        self.assertEqual(batches.status(d)['failed'], 0)

    def test_interrupted_export_and_format_counts(self):
        _, d = self.submit([DECIDE, VERIFY])
        write = llmshare._write
        def interrupt(filename, data):
            if os.path.basename(filename) == 'decide.json': raise OSError('interrupted after commit')
            return write(filename, data)
        saved = dict(ok=True, result={'check': True},
                     usage=dict(verified=1, requests=2, format=1, fallback=1, prompt=20, completion=8))
        with patch.object(batches, 'perform', return_value=saved), patch.object(llmshare, '_write', side_effect=interrupt):
            with self.assertRaises(OSError): batches.run(d)
        self.assertEqual(batches.status(d)['done'], 1)
        with patch.object(batches, 'perform', return_value=dict(ok=True, answer='done')) as dispatch:
            batches.run(d)
        self.assertEqual(dispatch.call_count, 1)
        self.assertEqual(dispatch.call_args.args[1]['id'], 'verify')
        self.assertEqual(json.loads(Path(d, 'decide.json').read_text())['result'], saved['result'])
        efficiency = batches.status(d)['efficiency']
        self.assertEqual((efficiency['format'], efficiency['fallback'], efficiency['tokens_per_success']), (1, 1, 14))

    def test_offline_model_does_not_stop_independent_branches(self):
        stages = [dict(id='a', prompt='a', model='offline'), dict(id='also', prompt='also', model='offline'),
                  dict(id='b', prompt='b'), dict(id='c', prompt='c', needs=['b']),
                  dict(id='join', prompt='join', needs=['a', 'c'])]
        _, d = self.submit(stages, parallel=1)
        calls, offline = [], True
        def send(spec, path, body, headers):
            calls.append(body['messages'][1]['content'].splitlines()[0])
            if offline and spec['model'] == 'offline': raise agent.Deferred('waiting for a permitted replica', 5)
            return dict(choices=[dict(message=dict(content='done'), finish_reason='stop')])
        with patch.object(batches, 'request', side_effect=send):
            batches.run(d)
            self.assertEqual(calls, ['a', 'b', 'c'])
            self.assertEqual([r['custom_id'] for r in batches.results(d)], ['b', 'c'])
            self.assertEqual(batches.status(d)['state'], 'waiting')
            self.assertGreater(batches.status(d)['retry_at'], 0)
            offline = False
            with patch.object(batches.time, 'time', return_value=batches.status(d)['retry_at'] + 1):
                batches.run(d)
        self.assertEqual(calls, ['a', 'b', 'c', 'a', 'also', 'join'])
        self.assertTrue(batches.status(d)['finished'])

    def test_generation_hold_stops_all_models(self):
        _, d = self.submit([dict(id='a', prompt='a'), dict(id='b', prompt='b', model='second')])
        with patch.object(batches, 'perform', side_effect=batches.GenerationHold('paused')) as perform:
            batches.run(d)
            self.assertEqual(perform.call_count, 1)
        self.assertEqual(batches.status(d)['done'], 0)

    def test_models_keep_separate_retry_deadlines(self):
        _, d = self.submit([dict(id='a', prompt='a'), dict(id='b', prompt='b', model='second')])
        calls = []
        def perform(spec, task, progress):
            calls.append(task['id'])
            if calls.count(task['id']) == 1:
                raise agent.Deferred('waiting for a permitted replica', 300 if task['id'] == 'a' else 5)
            return dict(ok=True, answer='done')
        with patch.object(batches, 'perform', side_effect=perform):
            now = batches.time.time()
            with patch.object(batches.time, 'time', return_value=now): batches.run(d)
            self.assertEqual(batches.status(d)['retry_at'], now + 5)
            with patch.object(batches.time, 'time', return_value=now + 6): batches.run(d)
            self.assertEqual(calls, ['a', 'b', 'b'])
            self.assertEqual(batches.status(d)['retry_at'], now + 300)
            with patch.object(batches.time, 'time', return_value=now + 301): batches.run(d)
        self.assertEqual(calls, ['a', 'b', 'b', 'a'])
        self.assertTrue(batches.status(d)['finished'])

    def test_final_commit_can_be_exported_after_run_ends(self):
        from localmodels import hardware, runs
        _, d = self.submit([dict(id='one', prompt='one')], opportunistic=True)
        with patch.object(hardware, 'background', return_value=True), \
             patch.object(batches, 'perform', return_value=dict(ok=True, answer='done')), \
             patch.object(batches, 'agent_files', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError): batches.run(d)
        s = batches.status(d)
        self.assertEqual(s['done'], 1)
        runs.declare(s['project'], None, end=True, run_id=s['run_id'])
        stop = threading.Event()
        with patch.object(hardware, 'background', return_value=False), \
             patch.object(batches, 'queued', return_value=[d]), patch.object(stop, 'wait', side_effect=lambda _: stop.set()), \
             patch.object(batches.subprocess, 'Popen') as spawn:
            batches.recover(stop)
            self.assertEqual([c.args[0][-1] for c in spawn.call_args_list], [d])
        with patch.object(batches, 'perform') as perform, patch.object(hardware, 'background', return_value=False), \
             patch.object(batches, 'agent_files', wraps=batches.agent_files) as export:
            batches.run(d)
            batches.run(d)
            perform.assert_not_called()
            export.assert_called_once()
        self.assertTrue(batches.status(d)['finished'])
        self.assertEqual(batches.page(d, include=True)['results'][0]['answer'], 'done')
        self.assertFalse(Path(batches.marker(d)).exists())
        self.assertTrue(Path(d, 'summary.json').exists())

    def test_join_failure_before_skip(self):
        stages = [DECIDE, dict(VERIFY, id='skip', when=dict(VERIFY['when'], equals=False)),
                  dict(id='fail', prompt='failure'), dict(id='join-a', prompt='a', needs=['skip', 'fail']),
                  dict(id='join-b', prompt='b', needs=['fail', 'skip'])]
        _, d = self.submit(stages)
        def perform(spec, task, progress):
            return dict(ok=task['id'] != 'fail', result={'check': True})
        with patch.object(batches, 'perform', side_effect=perform): batches.run(d)
        self.assertEqual(batches.status(d)['failed'], 3)
        self.assertEqual(batches.retry(d), 3)
        with patch.object(batches, 'perform', return_value=dict(ok=True, answer='ok')) as perform:
            batches.run(d)
        self.assertEqual(perform.call_count, 1)
        self.assertEqual(batches.status(d)['efficiency']['skipped'], 3)

    def test_legacy_extra_keys_do_not_change_inference(self):
        _, d = self.submit([dict(prompt='legacy')], workflow=False)
        with batches.database(d, True) as db, db:
            task = json.loads(db.execute('SELECT task FROM item').fetchone()[0])
            task.update(profile='custom', single_pass=True, reuse=True, review='old metadata')
            db.execute('UPDATE item SET task=?', (json.dumps(task),))
        with patch.object(batches, 'request', return_value=dict(choices=[dict(message=dict(content='ok'))])) as request:
            batches.run(d)
        self.assertEqual(batches.status(d)['failed'], 0)
        self.assertNotIn('X-Hub-Profile', request.call_args.args[-1])

    def test_private_efficiency_and_reuse(self):
        from localmodels import cli
        stages = [dict(DECIDE, single_pass=True, profile='extract', reuse=True), VERIFY]
        data = dict(stages=stages, parallel=1, roles={'fast': 'first'}, read_files=False)
        filename = Path(self.root, 'workflow.json')
        filename.write_text(json.dumps(data))
        out = io.StringIO()
        with patch.dict(os.environ, PWD=self.root), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(['batch', str(filename)]), 0)
        job = batches.JOB_ID.search(out.getvalue())[0]
        d = batches.locate(mcp_server.AGENTS, job, self.scope)
        self.assertNotIn('efficiency', batches.status(d))
        def send(spec, path, body, headers):
            text = '{"check": true}' if spec['model'] == 'first' else 'private answer'
            return dict(choices=[dict(message=dict(content=text), finish_reason='stop')],
                        usage=dict(prompt_tokens=11, completion_tokens=4))
        with patch.object(batches, 'request', side_effect=send) as request:
            batches.run(d)
            first = batches.status(d)['efficiency']
            self.assertEqual(first['requests'], 2)
            self.assertEqual(first['prompt'], 22)
            self.assertEqual(first['completion'], 8)
            self.assertEqual(first['tokens_per_success'], 15)
            self.assertEqual(first['schema_validated'], 1)
            self.assertEqual(first['single_pass'], 1)
            self.assertEqual(first['reused'], 0)
            _, again = self.submit(stages)
            batches.run(again)
        self.assertEqual(request.call_count, 3)
        second = batches.status(again)['efficiency']
        self.assertEqual(second['schema_validated'], 1)
        self.assertEqual(second['reused'], 1)
        self.assertEqual(second['requests'], 1)
        self.assertEqual(second['tokens_per_success'], 7.5)
        self.assertNotIn('private', json.dumps(second))
        self.assertEqual(json.loads(Path(again, 'summary.json').read_text())['efficiency'], second)

    def test_parallel_join(self):
        stages = [dict(id='join', prompt='join', needs=['a', 'b']), dict(id='a', prompt='a'), dict(id='b', prompt='b')]
        _, d = self.submit(stages, parallel=2)
        meet = threading.Barrier(2)

        def perform(spec, task, progress):
            if task['id'] == 'join':
                self.assertIn('"a": "done a"', task['prompt'])
                self.assertIn('"b": "done b"', task['prompt'])
            else: meet.wait(5)
            return dict(ok=True, answer='done ' + task['id'])

        with patch.object(batches, 'perform', side_effect=perform): batches.run(d)
        self.assertEqual(batches.status(d)['failed'], 0, list(batches.results(d)))

    def test_api_compatibility_and_prune(self):
        from localmodels import cli
        options = dict(stages=[dict(DECIDE, single_pass=True, profile='extract'), VERIFY],
                       roles={'fast': 'replacement'}, submission_key='replay', read_files=False, parallel=1)
        def post():
            return batches.api('POST', '/hub/batches', json.dumps(options), 'application/json', self.root)
        code, receipt = post()
        self.assertEqual(code, 202, receipt)
        job = receipt['job']
        d = batches.locate(mcp_server.AGENTS, job)
        self.assertIn('-batch5', job)
        self.assertNotIn(d, glob.glob(os.path.join(os.path.realpath(mcp_server.AGENTS), '*', '*')))
        self.assertEqual(batches.job_id(os.path.realpath(mcp_server.AGENTS), d), job)
        self.assertEqual(post(), (202, receipt))
        self.assertEqual(batches.api('GET', '/hub/batches/' + job, b'', '', _sandbox.BOX)[0], 404)
        os.utime(d, (1, 1))
        self.assertEqual(cli.prune()[0], 0)
        calls = []

        def send(spec, path, body, headers):
            calls.append((body['model'], spec['pin'], headers))
            content = '{"check": true}' if len(calls) == 1 else 'done'
            return dict(choices=[dict(message=dict(content=content), finish_reason='stop')])

        with patch.object(batches, 'request', side_effect=send): batches.run(d)
        self.assertEqual([(m, pin) for m, pin, _ in calls], [('replacement', 'replacement-pin'), ('second', 'second-pin')])
        self.assertTrue(all(h['X-Run-ID'] == receipt['run_id'] for _, _, h in calls))
        self.assertEqual(calls[0][2]['X-Hub-Profile'], 'extract')
        self.assertNotIn('private input', json.dumps(calls))
        self.assertEqual(batches.page(d, include=True)['results'][-1]['answer'], 'done')
        os.utime(d, (1, 1))
        self.assertEqual(cli.prune()[0], 1)
        self.assertFalse(Path(d).exists())
        self.assertFalse(list(Path(mcp_server.AGENTS, self.scope.namespace).glob('.submission-*')))

    def test_yield_at_dispatch_and_recovery_budget(self):
        from localmodels import hardware
        _, d = self.submit([dict(id='a', prompt='a'), dict(id='b', prompt='b', needs=['a'])], opportunistic=True)
        with patch.object(hardware, 'background', return_value=True) as available:
            def send(spec, path, body, headers):
                available.return_value = False
                return dict(choices=[dict(message=dict(content='answer'), finish_reason='stop')])

            with patch.object(batches, 'request', side_effect=send) as request:
                batches.run(d)
            self.assertEqual(request.call_count, 1)
            self.assertEqual(batches.status(d)['done'], 1)
            self.assertNotIn('private input', json.dumps(batches.overview()))
            with batches.database(d, True) as db, db: db.execute('UPDATE run SET wake=0')
            _, waiting = self.submit([dict(id='c', prompt='c')], opportunistic=True)
            stop = threading.Event()
            with patch.object(batches, 'queued', return_value=[d, waiting]), \
                 patch.object(stop, 'wait', side_effect=lambda seconds: stop.set()), \
                 patch.object(batches.subprocess, 'Popen') as launch:
                batches.recover(stop)
                launch.assert_not_called()
            self.assertIn('opportunistic', batches.status(waiting)['reason'])
            available.return_value = True
            with patch.object(batches, 'request', side_effect=send) as request:
                batches.run(d)
            self.assertEqual(request.call_count, 1)
            self.assertEqual(batches.status(d)['done'], 2)

    def test_classified_project_defers_an_ordinary_batch(self):
        from localmodels import hardware, runs
        _, d = self.submit([dict(prompt='test')], workflow=False)
        with batches.database(d) as db: project = json.loads(db.execute('SELECT spec FROM run').fetchone()[0])['project']
        runs.classify(project)
        try:
            with patch.object(hardware, 'background', return_value=False), \
                 patch.object(batches, 'perform', return_value=dict(ok=True, answer='done')) as perform:
                batches.run(d)
                self.assertIn('opportunistic', batches.status(d)['reason'])
                self.assertFalse(perform.called)
                runs.unclassify(project)
                with batches.database(d, True) as db, db: db.execute('UPDATE run SET wake=0')
                batches.run(d)
                self.assertTrue(batches.status(d)['finished'])
        finally: runs.unclassify(project)

    def test_background_yields_without_suppressing_normal_jobs(self):
        from localmodels import hardware
        stage = dict(prompt='test')
        _, d = self.submit([stage, stage], workflow=False, opportunistic=True)
        _, ordinary = self.submit([stage], workflow=False)
        with patch.object(hardware, 'background', return_value=False) as available, \
             patch.object(batches, 'perform', return_value=dict(ok=True, answer='done')) as perform:
            batches.run(d)
            self.assertIn('opportunistic', batches.status(d)['reason'])
            self.assertFalse(perform.called)
            self.assertFalse(self.hub_post.called)
            batches.run(ordinary)
            self.assertTrue(batches.status(ordinary)['finished'])
            available.return_value = True
            with batches.database(d, True) as db, db: db.execute('UPDATE run SET wake=0')
            batches.run(d)
            self.assertTrue(batches.status(d)['finished'])

    def test_agent_header_filter(self):
        _, d = self.submit([dict(prompt='test', profile='check')], workflow=False)

        def ask(task, model, defs, call, project, **kwargs):
            for value in ('answer', 'invalid'):
                kwargs['transport']('/v1/chat/completions', {}, project, 'batch', headers={
                    'X-Step': 'private', 'X-Hub-Stage': value, 'X-Hub-Profile': 'check',
                    'X-Run-ID': 'bad', 'X-Other': 'other'})
            return dict(ok=True, answer='done')

        with patch.object(agent, 'run_job', side_effect=ask), patch.object(batches, 'request', return_value={}) as send:
            batches.run(d)
        first, second = [call.args[-1] for call in send.call_args_list]
        self.assertEqual(first['X-Run-ID'], batches.identity(d))
        self.assertEqual(first['X-Step'], 'batch item')
        self.assertEqual(first['X-Hub-Profile'], 'check')
        self.assertEqual(first['X-Hub-Stage'], 'answer')
        self.assertNotIn('X-Hub-Stage', second)
        self.assertNotIn('X-Other', first)


if __name__ == '__main__':
    suite = unittest.main(exit=False).result
    print(f'{suite.testsRun - len(suite.errors) - len(suite.failures)} of {suite.testsRun} ok')
    sys.exit(not suite.wasSuccessful())
