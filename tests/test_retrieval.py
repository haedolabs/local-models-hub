#!/usr/bin/env python3
"""Project search. No real model, gateway, or project files."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import _sandbox
from localmodels import agent, batches, llmshare, peers, retrieval


class Search(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir=_sandbox.BOX)).resolve()
        self.source = self.root / 'routing.py'
        self.source.write_bytes(b'# terrain\r\nauto = "convertible"\r\n')
        self.spec = ('embed', 'f' * 64, 2048)
        self.inputs = []
        self.real_post, self.real_plan, self.real_info = llmshare.post, agent.plan_run, batches.model_info
        self.settings = self.mock(llmshare, 'settings', return_value=dict(families={
            'embed': dict(kind='embedding'), 'nomic-embed-text': dict(kind='embedding')}))
        self.info = self.mock(batches, 'model_info', side_effect=lambda model, allowed: self.spec)
        self.plan = self.mock(agent, 'plan_run', return_value=dict(ok=True, run_id='a' * 32))
        self.transport = self.mock(llmshare, 'post', side_effect=self.post)

    def mock(self, obj, attr, **kwargs):
        mock = patch.object(obj, attr, **kwargs)
        self.addCleanup(mock.stop)
        return mock.start()

    def post(self, path, body, project, kind, timeout, headers):
        self.assertEqual(path, batches.GENERATION_ROUTES['/v1/embeddings'])
        self.assertEqual(headers['X-Batch-Pin'], self.spec[1])
        self.assertEqual(headers['X-Run-ID'], 'a' * 32)
        self.assertIn('X-Batch-Peers', headers)
        self.inputs.extend(body['input'])
        # Intentionally return the embeddings in reverse order.
        return dict(data=[dict(index=i, embedding=[2, 0] if 'auto' in s or 'car' in s else [0, 1])
                          for i, s in reversed(list(enumerate(body['input'])))])

    def test_offline_and_exact_evidence(self):
        result = retrieval.search(self.root, 'CONVERTIBLE')
        self.assertEqual(result['mode'], 'literal')
        self.assertEqual(len(result['hits']), 1)
        hit = result['hits'][0]
        self.assertEqual(hit['revision'], hashlib.sha256(self.source.read_bytes()).hexdigest())
        self.assertEqual(hit['path'], self.source.name)
        self.assertIn('auto = "convertible"', hit['quote'])
        self.assertTrue(retrieval.verify(self.root, hit)['ok'])
        for change in [dict(quote='convertible'), dict(quote=hit['quote'].upper()), dict(start=True),
                       dict(end=100), dict(start=0), dict(revision=''), dict(path='../routing.py')]:
            self.assertFalse(retrieval.verify(self.root, dict(hit, **change))['ok'])
        self.source.write_bytes(self.source.read_bytes() + b'# edit elsewhere')
        self.assertFalse(retrieval.verify(self.root, hit)['ok'])
        self.assertFalse(retrieval.search(self.root, 'car')['hits'])
        self.info.assert_not_called()
        self.plan.assert_not_called()
        self.transport.assert_not_called()

    def test_scope(self):
        outsider = self.root.parent / 'outside.py'
        outsider.write_text('private')
        (self.root / 'link.py').symlink_to(outsider)
        (self.root / 'outer').symlink_to(self.root.parent)
        os.link(outsider, self.root / 'copy.py')
        for name in ('credentials.json', 'secrets.yaml', '.hidden.py', '.env', 'AGENTS.local.md',
                     'node_modules/lib.js', 'build/code.py', 'key.pem', 'data.bin'):
            target = self.root / name
            target.parent.mkdir(exist_ok=True)
            target.write_text('private')
        (self.root / 'raw.py').write_bytes(b'private\0')
        (self.root / 'invalid.md').write_bytes(b'private\xff')
        (self.root / 'big.md').write_bytes(b'private' * 90000)
        os.mkfifo(self.root / 'pipe.txt')
        self.assertFalse(retrieval.search(self.root, 'private')['hits'])
        retrieval.index(self.root, 'embed')
        self.assertNotIn('private', ''.join(self.inputs))
        hit = dict(quote='private', start=1, end=1, revision=hashlib.sha256(b'private').hexdigest())
        for path in ('link.py', 'outer/outside.py', '../outside.py', 'copy.py', str(outsider), '.hidden.py', 'credentials.json'):
            self.assertFalse(retrieval.verify(self.root, dict(hit, path=path))['ok'])

    def test_sensitive_directories(self):
        for component in ('credentials-backup', 'tokens', 'secrets-old', 'private_key', 'data.API-keys'):
            container = self.root / component / 'sub'
            container.mkdir(parents=True)
            (container / 'readme.md').write_text('private')
            hit = dict(path=f'{component}/sub/readme.md', quote='private', start=1, end=1,
                       revision=hashlib.sha256(b'private').hexdigest())
            self.assertFalse(retrieval.verify(self.root, hit)['ok'])
            with self.assertRaises(ValueError):
                retrieval.index(container, 'embed')
        code = self.root / 'local-models'
        code.mkdir()
        (code / 'guide.md').write_text('public')
        self.assertTrue(retrieval.search(code, 'public')['hits'])
        self.assertFalse(retrieval.search(self.root, 'private')['hits'])
        retrieval.index(self.root, 'embed')
        self.assertNotIn('private', ''.join(self.inputs))
        self.assertIn('public', ''.join(self.inputs))

    def test_git_scope(self):
        def git(*args):
            subprocess.run(['git', '-C', str(self.root), *args], capture_output=True, check=True)
        git('init')
        sub = self.root / 'sub'
        sub.mkdir()
        (sub / 'valid.py').write_text('old')
        git('add', '.')
        (sub / 'valid.py').write_text('current')
        (sub / 'untracked.py').write_text('current')
        matches = retrieval.search(sub, 'current')['hits']
        self.assertEqual([x['path'] for x in matches], ['valid.py'])
        self.assertTrue(retrieval.verify(sub, matches[0])['ok'])
        git('rm', '--cached', '-f', 'sub/valid.py')
        self.assertFalse(retrieval.verify(sub, matches[0])['ok'])

    def test_linked_checkout_under_hidden_worktree_container(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        def git(*args):
            subprocess.run(['git', '-C', self.root, '-c', 'user.name=test', '-c', 'user.email=t@example.invalid',
                            '-c', 'commit.gpgsign=false', *args], check=True, env=env, capture_output=True)
        git('init', '--template=')
        git('add', 'routing.py')
        git('commit', '-m', 'fixture')
        for container in ('.worktrees/example', '.claude/worktrees'):
            checkout = self.root / container / 'branch'
            git('worktree', 'add', '--detach', checkout)
            (checkout / 'routing.py').write_text('checkout only')
            (checkout / 'untracked.py').write_text('checkout only')
            hits = retrieval.search(checkout, 'checkout only')['hits']
            self.assertEqual([h['path'] for h in hits], ['routing.py'])
            self.assertTrue(retrieval.verify(checkout, hits[0])['ok'])
            self.assertEqual(retrieval.index(checkout, 'embed')['files'], 1)
            for rel in ('build', '.private', 'credentials', '.worktrees/nested'):
                excluded = checkout / rel
                excluded.mkdir(parents=True)
                with self.assertRaises(ValueError): retrieval.search(excluded, 'test')
            other = checkout.parent / 'other'
            other.mkdir()
            (other / '.git').write_bytes((checkout / '.git').read_bytes())
            with self.assertRaises(ValueError): retrieval.search(other, 'test')
            with self.assertRaises(ValueError): retrieval.search(checkout.parent, 'test')

    def test_plain_folder_does_not_include_nested_git_projects(self):
        nested = self.root / 'nested'
        sub = nested / 'sub'
        sub.mkdir(parents=True)
        (sub / 'draft.txt').write_text('untracked')
        hit = retrieval.search(self.root, 'untracked')['hits'][0]
        subprocess.run(['git', '-C', str(nested), 'init'], capture_output=True, check=True)
        self.assertFalse(retrieval.verify(self.root, hit)['ok'])
        self.assertFalse(retrieval.search(self.root, 'untracked')['hits'])
        retrieval.index(self.root, 'embed')
        self.assertNotIn('untracked', ''.join(self.inputs))
        subprocess.run(['git', '-C', str(nested), 'add', '.'], capture_output=True, check=True)
        self.assertFalse(retrieval.search(self.root, 'untracked')['hits'])
        self.assertTrue(retrieval.search(nested, 'untracked')['hits'])

    def test_reuse_change_delete_and_clear(self):
        second = self.root / 'rail.txt'
        second.write_text('train')
        result = retrieval.search(self.root, 'car', model='embed', project='one')
        self.assertEqual((result['mode'], result['embedded'], result['reused']), ('hybrid', 2, 0))
        self.assertEqual(result['hits'][0]['path'], self.source.name)
        self.assertEqual(self.transport.call_args.kwargs['headers']['X-Batch-Peers'], '')
        self.assertTrue(self.plan.call_args.kwargs['end'])
        self.inputs.clear()
        retrieval.search(self.root, 'car', model='embed')
        self.assertEqual(self.inputs, ['car'])
        second.write_text('tram')
        self.assertEqual(retrieval.index(self.root, 'embed')['embedded'], 1)
        self.assertEqual(self.inputs[-1], 'tram')
        self.source.unlink()
        self.assertEqual(retrieval.search(self.root, 'car', model='embed')['hits'], [])
        self.source.write_text('auto')
        self.assertEqual(retrieval.index(self.root, 'embed')['embedded'], 1)
        self.spec = ('embed', 'b' * 64, 2048)
        self.assertEqual(retrieval.index(self.root, 'embed')['embedded'], 2)
        self.spec = ('embed', 'b' * 64, 4096)
        self.assertEqual(retrieval.index(self.root, 'embed')['embedded'], 2)
        self.assertTrue(retrieval.clear(self.root)['cleared'])
        self.assertFalse(retrieval.clear(self.root)['cleared'])
        self.assertEqual(retrieval.index(self.root, 'embed')['embedded'], 2)

    def test_isolation_and_storage(self):
        other = Path(tempfile.mkdtemp(dir=_sandbox.BOX)).resolve()
        (other / 'routing.py').write_bytes(self.source.read_bytes())
        retrieval.index(self.root, 'embed')
        self.assertEqual(retrieval.search(other, 'verylongquery', model='embed')['embedded'], 1)
        retrieval.clear(other)
        self.assertEqual(retrieval.index(self.root, 'embed')['reused'], 1)
        dbs = list((Path(llmshare.SHARED) / 'retrieval').glob('*.sqlite3'))
        self.assertTrue(dbs)
        for db in dbs:
            self.assertEqual(db.stat().st_mode & 0o077, 0)
            for word in (b'convertible', b'routing.py', b'verylongquery'):
                self.assertNotIn(word, db.read_bytes())

    def test_peers_and_inputs(self):
        self.mock(peers, 'configured', return_value={'lab': {}})
        for kw in [dict(limit=True), dict(limit=21), dict(model=''), dict(model='embed', peers='lab'),
                   dict(model='embed', peers=['unknown']), dict(peers=['lab']), dict(model='embed on lab')]:
            with self.assertRaises(ValueError):
                retrieval.search(self.root, 'car', **kw)
        for q in (' ', None, 'a' * 513):
            with self.assertRaises(ValueError):
                retrieval.search(self.root, q)
        self.transport.assert_not_called()
        retrieval.index(self.root, 'embed', peers=['lab'])
        self.assertEqual(self.transport.call_args.kwargs['headers']['X-Batch-Peers'], 'lab')

    def test_reject_chat_model(self):
        self.settings.return_value = {}
        row = dict(id='chat', type='llm', state='IDLE', bytes=1024, variant='chat@8bit')
        with patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([row])), patch.object(llmshare, 'read_ok', return_value=True), \
                patch.object(batches, 'model_info', self.real_info):
            with self.assertRaisesRegex(ValueError, 'embedding'):
                retrieval.index(self.root, 'chat')
        self.transport.assert_not_called()

    def test_peer_only_embedding(self):
        self.settings.return_value = {}
        fingerprint = dict(variant='embed@8bit', bytes=1024, format='test', definition='abc')
        family = dict(match=True, kind='embedding', fingerprint=fingerprint, copies=[dict(context=2048, state='IDLE')])
        peer = dict(name='lab', state='up', batch_inference=1, families={'embed': family})
        self.spec = ('embed', batches.pin(fingerprint), 2048)
        with patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([])), patch.object(llmshare, 'read_ok', return_value=False), \
                patch.object(peers, 'view', return_value=[peer]), patch.object(peers, 'configured', return_value={'lab': {}}), \
                patch.object(batches, 'model_info', self.real_info):
            with self.assertRaises(ValueError):
                retrieval.index(self.root, 'embed')
            family['match'] = False
            with self.assertRaises(ValueError):
                retrieval.index(self.root, 'embed', peers=['lab'])
            self.transport.assert_not_called()
            family['match'] = True
            result = retrieval.index(self.root, 'embed', peers=['lab'])
            self.assertEqual(result['embedded'], 1)
            self.assertEqual(self.transport.call_args.kwargs['headers']['X-Batch-Peers'], 'lab')

    def test_malformed_and_unavailable(self):
        for value in (None, [], [0.0], [True], [float('nan')], ['bad']):
            self.transport.side_effect = lambda *a, **k: dict(data=[dict(index=0, embedding=value)])
            with self.assertRaises(ValueError):
                retrieval.index(self.root, 'embed')
        self.transport.side_effect = OSError('private details')
        with self.assertRaises(ValueError) as exc:
            retrieval.index(self.root, 'embed')
        self.assertNotIn('private details', str(exc.exception))
        self.assertTrue(self.plan.call_args.kwargs['end'])
        self.transport.side_effect = self.post
        self.assertEqual(retrieval.index(self.root, 'embed')['embedded'], 1)

    def test_stale_during_search(self):
        def changing(*args, **kwargs):
            self.source.write_text('replaced')
            return self.post(*args, **kwargs)
        self.transport.side_effect = changing
        result = retrieval.search(self.root, 'car', model='embed')
        self.assertEqual(result['hits'], [])
        self.assertTrue(result['stale'])

    def test_ancestor_swapped_during_search(self):
        sub = self.root / 'sub'
        sub.mkdir()
        (sub / 'project').mkdir()
        source = sub / 'project' / 'file.md'
        source.write_text('auto')
        outside = self.root.parent / 'elsewhere'
        (outside / 'project').mkdir(parents=True)
        (outside / 'project' / 'file.md').write_text('auto')
        hit = retrieval.search(source.parent, 'auto')['hits'][0]

        def changing(*args, **kwargs):
            sub.rename(self.root / 'original')
            sub.symlink_to(outside)
            return self.post(*args, **kwargs)
        self.transport.side_effect = changing
        self.assertFalse(retrieval.search(source.parent, 'auto', model='embed')['hits'])
        self.assertFalse(retrieval.verify(source.parent, hit)['ok'])
        with self.assertRaises(ValueError):
            retrieval.search(source.parent, 'auto')

    def test_interrupted_embedding_build(self):
        for i in range(20):
            (self.root / f'doc{i}.txt').write_text(f'example {i}')
        def interrupt(*args, **kwargs):
            if self.inputs: raise KeyboardInterrupt
            return self.post(*args, **kwargs)
        self.transport.side_effect = interrupt
        with self.assertRaises(KeyboardInterrupt):
            retrieval.index(self.root, 'embed')
        self.assertTrue(self.plan.call_args.kwargs['end'])
        self.assertEqual(len(self.inputs), 16)
        self.transport.side_effect = self.post
        result = retrieval.index(self.root, 'embed')
        self.assertEqual((result['reused'], result['embedded']), (16, 5))
        self.assertEqual(len(self.inputs), 21)

    def test_through_gateway(self):
        from test_integration5 import http
        from localmodels import gateway, runs
        self.settings.return_value = {}
        row = dict(id='embed', key='embed', variant='embed@8bit', bytes=1024, format='test', context=2048,
                   state='IDLE', type='embedding', parallel=1)
        plan_ids = []

        def infer(door, method, path, data, *args, **kwargs):
            self.assertEqual(path, '/v1/embeddings')
            self.assertFalse(door._batch_peers)
            self.assertEqual(door._batch_pin, batches.pin(peers.fingerprint(row)))
            self.assertIsNone(kwargs.get('peer'))
            plan_ids.append(door._run_id)
            self.assertEqual(runs.resolve(door._run_id)['project'], 'sample')
            self.assertFalse(runs.resolve(door._run_id)['ended'])
            body = dict(data=[dict(index=i, embedding=[1]) for i, _ in enumerate(json.loads(data)['input'])])
            return (*door._send(200, body), None)

        def send(request, timeout):
            self.assertTrue(request.full_url.startswith(llmshare.HUB + '/hub/'))
            headers = ''.join(f'{k}: {v}\r\n' for k, v in request.header_items() if k.lower() != 'content-type')
            code, body = http(request.selector, json.loads(request.data), headers=headers)
            self.assertEqual(code, 200, body)
            return io.BytesIO(body)
        with patch.object(llmshare, 'post', self.real_post), patch.object(agent, 'plan_run', self.real_plan), \
                patch.object(batches, 'model_info', self.real_info), patch.object(llmshare, 'urlopen', side_effect=send), \
                patch.object(llmshare, 'loaded', side_effect=_sandbox.listing([row])), patch.object(llmshare, 'read_ok', return_value=True), \
                patch.object(gateway.whois, 'peer_pid', return_value=0), patch.object(gateway, 'client_gone', return_value=False), \
                patch.object(gateway.Door, 'forward', infer):
            result = retrieval.search(self.root, 'private-query', model='embed', project='sample')
        self.assertEqual(result['embedded'], 1)
        self.assertTrue(runs.resolve(plan_ids[0])['ended'])
        for marker in ('private-query', 'convertible', self.source.name):
            self.assertNotIn(marker, Path(llmshare.REQUESTS).read_text())

    def test_bounds(self):
        (self.root / 'extra.md').write_text('auto')
        with patch.object(retrieval, 'MAX_FILES', 1):
            result = retrieval.search(self.root, 'auto')
            self.assertTrue(result['truncated'])
            self.assertEqual(result['files'], 1)
        with patch.object(retrieval, 'MAX_BYTES', 5):
            self.assertTrue(retrieval.search(self.root, 'auto')['truncated'])

    def test_chunk_reuse_and_line_numbers(self):
        self.source.write_text('filler\n' * 30 + 'auto\n' + 'empty\n' * 7)
        first = retrieval.search(self.root, 'auto', model='embed')
        hit = first['hits'][0]
        self.assertEqual((hit['start'], hit['end']), (30, 32))
        self.assertEqual(hit['quote'], 'filler\nauto\nempty')
        self.assertTrue(retrieval.verify(self.root, hit)['ok'])
        self.source.write_text(self.source.read_text().replace('auto', 'car'))
        result = retrieval.index(self.root, 'embed')
        self.assertEqual((result['reused'], result['embedded']), (1, 1))

    def test_wire_headers_and_privacy(self):
        from urllib.request import Request
        calls = []

        def reply(request, timeout):
            self.assertIsInstance(request, Request)
            self.assertTrue(request.full_url.startswith(llmshare.HUB + '/hub/'))
            calls.append(request)
            if request.full_url.endswith('/hub/runs'):
                return io.BytesIO(json.dumps(dict(ok=True, run_id='1' * 32)).encode())
            return io.BytesIO(json.dumps(dict(data=[dict(index=i, embedding=[1.0]) for i in range(2)])).encode())

        with patch.object(llmshare, 'post', self.real_post), patch.object(agent, 'plan_run', self.real_plan), \
                patch.object(llmshare, 'urlopen', side_effect=reply):
            self.spec = ('nomic-embed-text', 'a' * 64, 2048)
            retrieval.search(self.root, 'private-query', model=self.spec[0], project='sample')
        start, request, end = calls
        for record in (start, end):
            self.assertNotIn(b'convertible', record.data)
            self.assertNotIn(b'private-query', record.data)
        self.assertEqual(request.get_header('X-batch-peers'), '')
        self.assertEqual(request.get_header('X-project'), 'sample')
        self.assertEqual(request.get_header('X-run-id'), '1' * 32)
        self.assertEqual(request.get_header('X-batch-pin'), self.spec[1])
        document, query = json.loads(request.data)['input']
        self.assertTrue(document.startswith('search_document: '))
        self.assertEqual(query, 'search_query: private-query')


if __name__ == '__main__':
    suite = unittest.main(exit=False)
    print(f'{suite.result.testsRun} project search tests')
    raise SystemExit(not suite.result.wasSuccessful())
