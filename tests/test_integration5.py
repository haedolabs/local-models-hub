"""Exercise CLI, MCP, HTTP and stream integration in memory, without a listening socket."""
import _sandbox
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from localmodels import batches, cli, gateway, llmshare, mcp_server


class Connection:
    def __init__(self, request):
        self.source = io.BytesIO(request)
        self.sent = bytearray()

    def settimeout(self, timeout): pass
    def makefile(self, mode, *args): return self.source
    def sendall(self, data): self.sent.extend(data)


def http(path, body=None, origin=None, method=None, headers=''):
    data = json.dumps(body).encode() if body is not None else b''
    method = method or ('POST' if data else 'GET')
    origin = f'Origin: {origin}\r\n' if origin else ''
    conn = Connection((f'{method} {path} HTTP/1.0\r\nHost: localhost:{gateway.PORT}\r\n'
                       f'{origin}{headers}Content-Type: application/json\r\nContent-Length: {len(data)}\r\n\r\n').encode()+data)
    gateway.Door(conn, ('127.0.0.1', 12345), SimpleNamespace(link=False))
    head, data = bytes(conn.sent).split(b'\r\n\r\n', 1)
    return int(head.split()[1]), data


def command(*args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = cli.main(list(args))
    return rc, out.getvalue()


class Engine:
    """LM Studio transport substitute. Requests still follow the gateway's normal grant and logging paths."""
    status = 200

    def __init__(self, method, path, data, headers, **options):
        self.request = body = json.loads(data)
        self.stream = body.get('stream')
        if self.stream:
            events = [{'role':'assistant'}, {'reasoning_content':'hidden'}, {'content':'visible'}]
            self.data = b''.join(b'data: ' + json.dumps(dict(choices=[dict(delta=d)])).encode() + b'\n\n' for d in events)
            self.data += b'data: [DONE]\n\n'
        else:
            answer = dict(content=json.dumps({'check': True}))
            self.data = json.dumps(dict(choices=[dict(message=answer, finish_reason='stop')],
                                        usage=dict(prompt_tokens=10, completion_tokens=4))).encode()
        self.read1 = io.BytesIO(self.data).read1

    def wait(self): return self
    def getheaders(self): return []
    def getheader(self, name): return 'text/event-stream' if self.stream else 'application/json'
    def prefix(self, n): return self.data[:n]
    def close(self): pass


@contextlib.contextmanager
def service():
    row = dict(id='test/model', key='test/model', variant='test/model@8bit', bytes=1234, context=8192,
               parallel=2, format='test', state='IDLE')
    settings = dict(families={row['id']:dict(key=row['key'], copies=1, parallel=2, context=8192)}, performance_routing=True)
    with patch.object(gateway, 'Upstream', Engine), patch.object(gateway, 'client_gone', return_value=False), \
            patch.object(gateway.whois, 'peer_pid', return_value=0), patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([row])), \
            patch.object(llmshare, 'listed', return_value=[row]), patch.object(llmshare, 'read_ok', return_value=True), \
            patch.object(llmshare, 'settings', return_value=settings):
        yield


class Integration(unittest.TestCase):
    def setUp(self):
        jobs = tempfile.TemporaryDirectory(dir=_sandbox.BOX)
        self.addCleanup(jobs.cleanup)
        base = patch.object(mcp_server, 'AGENTS', jobs.name)
        base.start()
        self.addCleanup(base.stop)

    def test_embedding_metadata(self):
        for value, expected in [('private input', 1), (['first passage', 'second passage'], 2), ([11, 22], 1),
                                ([[1, 2], [3, 4], [5]], 3), ([], None), ([True], None), ([1, 'mixed'], None),
                                ([[], [1]], None), (None, None)]:
            self.assertEqual(gateway.embedding_count(value), expected)
        with service():
            rc, data = http('/v1/embeddings', dict(model='test/model', input=['first passage', 'second passage']))
        self.assertEqual(rc, 200, data)
        row = llmshare.requests_log(1)[-1]
        self.assertEqual(row.get('embedding_inputs'), 2)
        self.assertNotIn('passage', json.dumps(row))
        with service():
            rc, data = http('/v1/responses', dict(model='test/model', input='private input', store=False))
        self.assertEqual(rc, 200, data)
        self.assertNotIn('embedding_inputs', llmshare.requests_log(1)[-1])

    def test_read_only_reports(self):
        from localmodels import heavy
        gateway.log(dict(at=gateway.time.time(), status=200, endpoint='embeddings', seconds=1, waited=0))
        owner = Path(heavy._dir(), 'owner.lock')
        owner.parent.mkdir(exist_ok=True)
        owner.touch()
        # Reading a report must neither open a sidecar for writing nor reclaim a stale turn.
        lock = Path(heavy._lock())
        lock.mkdir(exist_ok=True)
        self.addCleanup(lock.rmdir)
        marker = lock / 'pid'
        marker.write_text('99999999')
        self.addCleanup(marker.unlink, missing_ok=True)
        with patch.object(llmshare, 'flocked', side_effect=AssertionError('exclusive lock in a reader')):
            for verb in ('profile', 'efficiency', 'optimize'):
                rc, output = command(verb)
                self.assertEqual(rc, 0, output)
        self.assertTrue(marker.exists())

    def test_stream_metrics(self):
        with service():
            rc, data = http('/v1/chat/completions', dict(model='test/model', messages=[], stream=True),
                            headers='X-Kind: chat\r\nX-Hub-Stage: answer\r\nX-Hub-Profile: check\r\n')
        self.assertEqual(rc, 200, data)
        self.assertTrue(data.endswith(b'data: [DONE]\n\n'))
        row = llmshare.requests_log(1)[-1]
        self.assertTrue(0 <= row['first_content'] <= row['seconds'] + .01)
        self.assertEqual((row['stage'],row['profile']), ('answer','check'))
        self.assertNotIn('visible', json.dumps(row))
        self.assertNotIn('hidden', json.dumps(row))
        self.assertEqual(llmshare.slot_load('test/model'), 0)

    def test_failed_stream_is_reported_once_without_replay(self):
        from localmodels import efficiency
        for data in (b'data: {"choices":[]}\n\n', b'data: {"error":"failed"}\n\ndata: [DONE]\n\n'):
            class BrokenStream(Engine):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)
                    self.read1 = io.BytesIO(data).read1
            with self.subTest(data=data), service(), patch.object(gateway, 'Upstream', side_effect=BrokenStream) as send, \
                    patch.object(gateway.affinity, 'remember') as remember, patch.object(gateway.crashes, 'nudge'):
                rc, wire = http('/v1/chat/completions', dict(model='test/model', messages=[], stream=True))
                self.assertEqual(rc, 200)
                self.assertIn(b'error', wire)
                row = llmshare.requests_log(1)[-1]
                self.assertEqual(row['status'], 502)
                self.assertEqual(efficiency.summary([row])['total']['failed'], 1)
                self.assertEqual(send.call_count, 1)
                remember.assert_not_called()

    def test_automatic_lease_expires_each_idle_model_independently(self):
        now = gateway.time.time()
        with patch.object(gateway, '_live', {}), patch.object(gateway.time, 'time', return_value=now) as clock:
            def begin(model):
                return gateway.begin_lease(os.getpid(), 'indexer', 'batch', model, {})
            first, second = begin('chat'), begin('chat')
            gateway.end_lease(first)
            clock.return_value += llmshare.STALE + 1
            gateway.end_lease(begin('embed'))
            self.assertTrue(llmshare._lease_users({'chat'}))
            gateway.end_lease(second)
            clock.return_value += llmshare.STALE - 1
            gateway.end_lease(begin('embed'))
            self.assertTrue(llmshare._lease_users({'chat'}))
            clock.return_value += 2
            gateway.end_lease(begin('embed'))
            self.assertFalse(llmshare._lease_users({'chat'}))
            self.assertTrue(llmshare._lease_users({'embed'}))

    def test_workflow_round_trip(self):
        """MCP -> private SQLite -> pinned inference -> gateway -> validated result -> next stage -> reuse."""
        def route(req, timeout):
            self.assertTrue(req.full_url.startswith(llmshare.HUB + '/hub/infer/v3/'))
            headers = ''.join(f'{k}: {v}\r\n' for k, v in req.header_items() if k.lower() != 'content-type')
            rc, data = http(req.selector, json.loads(req.data), headers=headers)
            self.assertEqual(rc, 200, data)
            return io.BytesIO(data)

        with tempfile.TemporaryDirectory(dir=_sandbox.BOX) as path, patch.dict(os.environ, PWD=path), service(), \
                patch.object(llmshare, 'urlopen', side_effect=route) as wire:
            shape = dict(type='object', properties={'check': dict(type='boolean')}, required=['check'])
            first = dict(id='start', prompt='sensitive sample', profile='extract', role='fast', schema=shape,
                         single_pass=True, reuse=True)
            second = dict(id='next', prompt='Review evidence', needs=['start'], profile='check',
                          when={'stage':'start', 'field':'check', 'equals':True})
            args = dict(stages=[first,second], model='test/model', roles={'fast':'test/model'}, read_files=False)
            for n in (0, 1):
                receipt = mcp_server.call('workflow', args)
                self.assertTrue(receipt['ok'], receipt)
                job = receipt['job']
                folder = batches.locate(mcp_server.AGENTS, job)
                self.assertTrue(folder)
                self.assertEqual(cli.prune(0)[0], n)  # keeps pending work, and removes only the previous completed job
                self.assertTrue(os.path.exists(folder))
                self.assertEqual(batches.run(folder), 0)
                report = mcp_server.call('job_status', dict(job=job, results=True))
                self.assertEqual(report['failed'], 0, report)
                self.assertEqual(len(report['results']), 2)
                self.assertEqual(report['results'][0]['result'], {'check':True})
                self.assertEqual(report['results'][0]['usage']['requests'], 1)
                self.assertEqual(wire.call_count, (n+1)*2)
            receipt = mcp_server.call('workflow', args)
            batches.run(batches.locate(mcp_server.AGENTS, receipt['job']))
            report = mcp_server.call('job_status', dict(job=receipt['job'], results=True))
            self.assertEqual(report['results'][0]['usage']['reused'], 1, report)
            self.assertEqual(wire.call_count, 5)
            self.assertNotIn('sensitive sample', json.dumps(llmshare.requests_log(1)))
            self.assertEqual(llmshare.requests_log(1)[-1]['profile'], 'check')

    def test_role_and_task_inputs(self):
        llmshare.validate({'families': {}, 'roles': {'fast': 'test/model'}})
        for roles in (['fast'], {'fast': ''}, {'bad role': 'test/model'}):
            with self.assertRaises(ValueError): llmshare.validate({'families': {}, 'roles': roles})
        tools = {tool['name']: tool['inputSchema']['properties'] for tool in mcp_server.TOOLS}
        self.assertNotIn('reuse', tools['ask'])
        self.assertIn('reuse', tools['workflow']['stages']['items']['properties'])
        self.assertIn('reuse', tools['batch']['jobs']['items']['oneOf'][0]['properties'])
        with patch.object(mcp_server, 'start', side_effect=AssertionError('unexpected launch')):
            self.assertFalse(mcp_server.call('ask', {'prompt':'test', 'reuse':True})['ok'])
            self.assertFalse(mcp_server.call('workflow', {'jobs':[{}]})['ok'])
            self.assertFalse(mcp_server.call('batch', {'jobs':[{}], 'stages':[{}]})['ok'])
        with patch.object(llmshare, 'loaded', side_effect=AssertionError('unexpected model lookup')):
            self.assertEqual(command('ask', 'test', '--single-pass')[0], 2)

    def test_visible_stream_text(self):
        for api, event in [('openai', dict(choices=[dict(delta=dict(content='yes'))])),
                           ('openai', dict(choices=[dict(text='1')])),
                           ('responses', dict(type='response.output_text.delta', delta='y')),
                           ('anthropic', dict(type='content_block_delta', delta=dict(type='text_delta', text='X'))),
                           ('native', dict(type='message.delta', content='Z'))]:
            self.assertTrue(gateway.visible_text(api, event), api)
        for api in ('openai', 'responses', 'native', 'anthropic'):
            for ev in (None, {}, True, dict(choices=[None, dict(delta='invalid')]),
                       dict(choices=[dict(delta=dict(content=' ', reasoning_content='thinking'))]),
                       dict(type='response.reasoning_summary_text.delta', delta='thought'),
                       dict(type='reasoning.delta', content='thought'), dict(delta=dict(type='thinking_delta', text='x'))):
                self.assertFalse(gateway.visible_text(api, ev), (api, ev))

    def test_profile_and_efficiency(self):
        from localmodels import hardware
        self.addCleanup(hardware.set_profile, 'balanced')
        self.assertEqual(http('/hub/profile', {'profile':'batch'}, 'https://example.org')[0], 403)
        for body in ({}, [], {'profile':'fast'}, {'profile':True}, {'profile':'batch', 'unexpected':1}):
            self.assertEqual(http('/hub/profile', body)[0], 400)
        self.assertEqual(hardware.profile(), 'balanced')
        self.assertEqual(http('/hub/profile', {'profile':'interactive'})[0], 200)
        self.assertEqual(hardware.profile(), 'interactive')
        self.assertEqual(command('profile','economy')[0], 0)
        self.assertEqual(hardware.profile(), 'economy')
        self.assertNotEqual(command('profile','wrong')[0], 0)
        for hours in ('0','-1','inf','nan','1.5','25','1&hours=24',''):
            self.assertEqual(http('/hub/efficiency?hours='+hours)[0], 400, hours)
        self.assertEqual(http('/hub/efficiency', origin='https://example.org')[0], 403)
        rc, data = http('/hub/efficiency?hours=6')
        self.assertEqual(rc, 200, data)
        self.assertEqual(json.loads(data)['hours'], 6)
        self.assertEqual(command('efficiency', '--hours', '1')[0], 0)
        self.assertEqual(command('optimize')[0], 0)
        self.assertEqual(command('optimize', '--hours', 'nan')[0], 2)
        self.assertEqual(command('optimize', '--hours', '168')[0], 0)
        self.assertEqual(command('optimize', '--hours', '169')[0], 2)
        self.assertEqual(command('efficiency', '--hours', '25')[0], 2)

    def test_agent_tags(self):
        self.assertEqual(gateway.agent_tags({'X-Hub-Profile':'not metadata', 'X-Hub-Stage':'file contents'}), {})
        self.assertEqual(gateway.agent_tags({'X-Hub-Profile':'check', 'X-Hub-Stage':'format'}),
                         dict(stage='format', profile='check'))

    def test_search_scope(self):
        with tempfile.TemporaryDirectory(dir=_sandbox.BOX) as path, patch.dict(os.environ, PWD=path):
            root = Path(path)
            file = root/'guide.md'
            file.write_text('An unusual blue prism.\n')
            result = mcp_server.call('search_project', dict(query='prism'))
            self.assertTrue(result['ok'], result)
            self.assertEqual(result['mode'], 'literal')
            self.assertFalse(mcp_server.call('search_project', dict(query='prism', folder=_sandbox.BOX))['ok'])
            citation = result['hits'][0]
            self.assertTrue(mcp_server.call('verify_citation', dict(citation=citation))['ok'])
            rc, data = command('search', 'prism', '--dir', path)
            self.assertEqual(rc, 0, data)
            self.assertEqual(json.loads(data)['hits'][0]['path'], 'guide.md')
            file.write_text('Changed.\n')
            self.assertFalse(mcp_server.call('verify_citation', dict(citation=citation))['ok'])
            self.assertEqual(command('search','prism','--limit','0')[0], 2)
            self.assertEqual(command('index','--dir',path)[0], 2)

    def test_detached_usage(self):
        with tempfile.TemporaryDirectory(dir=_sandbox.BOX) as path, patch.dict(os.environ, PWD=path):
            scope = mcp_server._session_folder()
            job = scope.namespace + '/20260101-120001-ask'
            d = Path(mcp_server.AGENTS, job)
            d.mkdir(parents=True)
            (d/'jobs.json').write_text(json.dumps(dict(project_root=scope.main, jobs=[{'label':'ask'}])))
            (d/'ask.json').write_text(json.dumps(dict(ok=True, usage=dict(requests=1), profile='check')))
            (d/'summary.json').write_text('{}')
            with patch.object(mcp_server, 'start', return_value=(job, str(d))):
                reply = mcp_server.call('ask', dict(prompt='review'))
            self.assertEqual(reply['usage']['requests'], 1)
            self.assertEqual(reply['profile'], 'check')

    def test_task_options(self):
        with patch.object(cli, 'ask', return_value=0) as ask:
            self.assertEqual(command('ask','check','--profile','check','--review','tests','--schema','{}','--single-pass')[0], 0)
            opts = ask.call_args.args[0]
            self.assertEqual(opts['review'], 'tests')
            self.assertEqual(opts['profile'], 'check')
            self.assertTrue(opts['single_pass'])
        with patch.object(mcp_server, 'start', side_effect=ValueError('done')) as start:
            mcp_server.call('ask', dict(prompt='test', profile='extract', schema={}, single_pass=True, think=True))
            job = start.call_args.args[1][0]
            self.assertTrue(job['think'])
            self.assertTrue(job['single_pass'])
            self.assertEqual(job['profile'], 'extract')

    def test_batch_flag_takes_no_value(self):
        with patch.object(cli, 'batch', return_value=0) as launch:
            for options in (['--opportunistic=false'], ['--opportunistic', 'false']):
                self.assertEqual(command('batch', 'jobs.json', *options)[0], 2)
            launch.assert_not_called()
            self.assertEqual(command('batch', 'jobs.json', '--opportunistic')[0], 0)
            self.assertTrue(launch.call_args.args[0]['opportunistic'])

    def test_workflow_submission(self):
        stages = [dict(id='first', prompt='look up a date', role='fast')]
        with tempfile.TemporaryDirectory(dir=_sandbox.BOX) as path, patch.dict(os.environ, PWD=path):
            spec = dict(stages=stages, roles={'fast':'test-model'}, opportunistic=True)
            filename = Path(path)/'workflow.json'
            filename.write_text(json.dumps(spec))
            with patch.object(mcp_server, 'start', return_value=('test', path)) as start, \
                    patch.object(mcp_server.batches, 'identity', return_value='run'):
                self.assertTrue(mcp_server.call('workflow', spec)['ok'])
                self.assertEqual(command('batch',str(filename))[0], 0)
                self.assertEqual(start.call_count, 2)
                for args, kwargs in start.call_args_list:
                    self.assertEqual(args[:2], ('batch',stages))
                    self.assertTrue(kwargs['workflow'] and kwargs['opportunistic'])
                    self.assertEqual(kwargs['roles'], spec['roles'])


if __name__ == '__main__':
    unittest.main()
