"""Conversation ownership across host selection, slot changes, and gateway processes."""
import concurrent.futures
import http.client
import http.server
import json
import os
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

import _sandbox
from localmodels import admission, gateway, llmshare, peers, ownership


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.door = gateway.Door.__new__(gateway.Door)
        self.peer = peers.cid('model', 'remote')
        self.use = lambda path, **body: self.door._conversation(path, body)

    def test_native_and_responses(self):
        for route, body, end in [
            ('/api/v1/chat', {'response_id': 'native-one'}, {'type': 'chat.end', 'result': {'response_id': 'native-two'}}),
            ('/v1/responses', {'id': 'openai-one'}, {'type': 'response.completed', 'response': {'id': 'openai-two'}}),
        ]:
            with self.subTest(route=route):
                self.assertIsNone(self.use(route))
                self.door._answer_host = 'remote-host'
                self.door._remember_response(body, self.peer)
                first, second = next(iter(body.values())), end.get('result') or end['response']
                self.assertIsNone(self.use(route, previous_response_id=first))
                with patch.object(llmshare, 'copies', return_value=['model', 'model:2']), \
                        patch.object(peers.LINK, 'replicas', return_value=[self.peer]) as replicas, \
                        patch.object(peers.LINK, 'conversation_host', return_value='remote-host'):
                    self.assertEqual(self.door._candidates('model'), [self.peer])
                    self.assertTrue(replicas.call_args.kwargs['full'])
                    replicas.return_value = []
                    self.assertEqual(self.door._candidates('model'), [])
                self.door._answer_host = 'remote-host'
                self.door._remember_response(end, self.peer)
                self.assertIsNone(self.use(route, previous_response_id=next(iter(second.values()))))
                self.door._link = 'other'
                self.assertEqual(self.use(route, previous_response_id=first)[0], 503)
                self.door._link = None

    def test_history_reservation_after_worker_change(self):
        for route, field, usage in [
                ('/api/v1/chat', 'response_id', dict(stats=dict(input_tokens=48000, total_output_tokens=128))),
                ('/v1/responses', 'id', dict(usage=dict(input_tokens=48000, output_tokens=128)))]:
            with self.subTest(route=route), patch.object(admission, 'window', return_value=65536), \
                    patch.object(admission, 'budget', return_value=65536):
                self.use(route)
                self.door._remember_response(dict(usage, **{field: 'large-history'}), None)
                door = gateway.Door.__new__(gateway.Door)
                j = dict(model='demo', previous_response_id='large-history', max_output_tokens=128)
                self.assertIsNone(door._conversation(route, j))
                body = json.dumps(j).encode()
                need = door._context_need(body, j, 'demo', False)
                self.assertEqual(need, 48128 + admission.estimate(body, j))
                self.assertFalse(admission.fits('demo', 30000, need))
                door._remember_response({field: 'unknown-usage'}, None)
                self.assertIsNone(door._conversation(route, dict(j, previous_response_id='unknown-usage')))
                self.assertEqual(door._context_need(body, j, 'demo', False), 65536)
                self.assertIsNone(door._conversation(route, {}))
                self.assertEqual(door._context_need(body, j, 'demo', False), admission.estimate(body, j))
        self.assertFalse(admission.ratio_sample(dict(status=200, continuation=True, bytes=86, prompt_tokens=48128)))

    def test_store_false_and_unknown(self):
        self.use('/v1/responses', store=False)
        self.door._remember_response({'id': 'no-store'}, None)
        self.assertEqual(self.use('/v1/responses', previous_response_id='no-store')[0], 400)
        self.use('/v1/responses')
        self.door._remember_response({'type': 'response.created', 'response': {'id': 'unfinished'}}, None)
        self.assertEqual(self.use('/v1/responses', previous_response_id='unfinished')[0], 400)
        self.door._remember_response({'id': 'local-id'}, None)
        self.assertIsNone(self.use('/v1/responses', previous_response_id='local-id', store=False))
        self.assertFalse(self.door._store_response)

    def test_sdk_keeps_stored_conversations_at_the_gateway(self):
        with patch.object(llmshare, 'hub_up', return_value=False), \
                patch.object(llmshare, 'urlopen', side_effect=urllib.error.URLError(ConnectionRefusedError())) as send:
            for route in ownership.ROUTES:
                for body in ({'model': 'model'}, {'model': 'model', 'store': False, 'previous_response_id': 'saved'}):
                    with self.assertRaises(urllib.error.URLError): llmshare.post(route, body, 'project')
                    self.assertTrue(send.call_args.args[0].full_url.startswith(llmshare.HUB + '/'))

    def test_retention(self):
        now = time.time() + 2 * ownership.TTL
        with patch.object(ownership, 'LIMIT', 2), patch.object(time, 'time', return_value=now):
            for value in ('oldest', 'middle', 'newest'):
                ownership.remember('native', value, 'host', 900)
            self.assertIsNone(ownership.lookup('native', 'oldest'))
            self.assertEqual(ownership.lookup('native', 'middle'), 'host')
            with ownership._open(ownership.path()) as db, db:
                self.assertEqual(db.execute('SELECT count(*) FROM contexts').fetchone()[0], 2)
                # A worker from before context accounting can update an ID during handoff.
                db.execute('INSERT INTO owners VALUES (?,?,?) ON CONFLICT(digest) DO UPDATE SET expires=excluded.expires',
                           (ownership._digest('native', 'middle'), 'host', now + 5))
            self.assertEqual(ownership.resolve('native', 'middle'), ('host', None))
            self.assertEqual(ownership.resolve('native', 'newest'), ('host', 900))
        with patch.object(time, 'time', return_value=now + ownership.TTL):
            self.assertIsNone(ownership.lookup('native', 'newest'))

    def test_concurrent_processes_and_restart(self):
        def child(n):
            subprocess.run([sys.executable, '-c', 'from localmodels import ownership; import sys; '
                            'ownership.remember("native", sys.argv[1], "host")', f'private-{n}'], check=True)
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            list(pool.map(child, range(8)))
        for n in range(8):
            self.assertEqual(ownership.lookup('native', f'private-{n}'), 'host')
        with open(ownership.path(), 'rb') as db:
            self.assertNotIn(b'private-', db.read())
        self.assertEqual(os.stat(ownership.path()).st_mode & 0o777, 0o600)
        ownership.remember('native', 'private-1', 'another')
        self.assertIsNone(ownership.lookup('native', 'private-1'))

    def test_wire(self):
        """Two HTTP hosts with independent histories; each HTTP request takes a fresh slot."""
        class Studio(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args): pass

            def do_POST(self):
                j = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                previous = j.get('previous_response_id')
                self.server.seen.append(previous)
                self.assert_owner(previous, j.get('store') is not False)
                native = self.path in ('/api/v1/chat', ownership.ROUTES['/api/v1/chat'])
                key = 'response_id' if native else 'id'
                rid = self.server.name + str(len(self.server.seen))
                self.server.ids.add(rid)
                obj = {key: rid, 'output': 'preserved text'}
                if j.get('stream'):
                    typ, field = ('chat.end', 'result') if native else ('response.completed', 'response')
                    data = ('event: ' + typ + '\ndata: ' + json.dumps({field: obj}) + '\n\n').encode()
                else: data = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream' if j.get('stream') else 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def assert_owner(self, previous, store):
                if previous and previous not in self.server.ids: raise AssertionError('wrong host')
                if self.server.name == 'peer' and (store or previous):
                    if self.headers.get('X-Conversation-Host') != 'remote-host' or self.path not in ownership.ROUTES.values():
                        raise AssertionError('unguarded peer forwarding')

        @contextmanager
        def first(eligible, **kwargs):
            yield eligible()[0], 0

        with ExitStack() as stack:
            def serve(cls, handler):
                server = cls(('127.0.0.1', 0), handler)
                threading.Thread(target=server.serve_forever, daemon=True).start()
                stack.callback(server.server_close)
                stack.callback(server.shutdown)
                return server

            origins = []
            for name in ('local', 'peer'):
                server = serve(http.server.ThreadingHTTPServer, Studio)
                server.name, server.ids, server.seen = name, set(), []
                origins.append(server)
            local, remote = origins
            door = serve(gateway.Server, gateway.Door)
            def stub(mod, attr, **kwargs):
                return stack.enter_context(patch.object(mod, attr, **kwargs))
            stub(gateway, 'PORT', new=door.server_port)
            stub(gateway, 'UP', new=f'http://127.0.0.1:{local.server_port}')
            stub(gateway.whois, 'peer_pid', return_value=0)
            stub(llmshare, 'settings', return_value={'families': {'model': {}}})
            copies = stub(llmshare, 'copies', return_value=[])
            candidates = stub(peers.LINK, 'replicas', return_value=[self.peer])
            identity = stub(peers.LINK, 'conversation_host', return_value='remote-host')
            stub(peers.LINK, 'target', return_value=(f'http://127.0.0.1:{remote.server_port}', {}))
            stub(llmshare, 'slot_any', new=first)
            def ask(path, headers=None, **j):
                con = http.client.HTTPConnection('localhost', door.server_port, timeout=5)
                try:
                    con.request('POST', path, json.dumps(dict(model='model', **j)), headers or {})
                    res = con.getresponse()
                    return res.status, res.read()
                finally: con.close()

            for route in ownership.ROUTES:
                copies.return_value = []
                status, first_body = ask(route, stream=True)
                self.assertEqual(status, 200, first_body)
                first_id = f'peer{len(remote.seen)}'
                self.assertIn(first_id.encode(), first_body)
                copies.return_value = ['model']
                status, second = ask(route, previous_response_id=first_id)
                self.assertEqual(status, 200, second)
                self.assertIn(b'preserved text', second)
                self.assertEqual(remote.seen[-1], first_id)
                candidates.return_value = []
                status, third = ask(route, previous_response_id=first_id)
                self.assertEqual(status, 503, third)
                self.assertIn(b'originating LM Studio host', third)
                self.assertEqual(ask(route, previous_response_id='never-issued')[0], 400)
                self.assertEqual(ask(route)[0], 200)
                local_id = f'local{len(local.seen)}'
                candidates.return_value = [self.peer]
                self.assertEqual(ask(route, previous_response_id=local_id)[0], 200)
                self.assertEqual(local.seen[-2:], [None, local_id])
            identity.return_value = None
            copies.return_value = []
            status, message = ask('/v1/responses')
            self.assertEqual(status, 503, message)
            self.assertIn(b'upgrade the peer', message)
            self.assertEqual(ask('/v1/responses', store=False)[0], 200)
            self.assertEqual(ask('/v1/responses', previous_response_id=f'peer{len(remote.seen)}')[0], 400)
            door.link, door.hosts = True, {f'localhost:{door.server_port}'}
            stub(peers, 'token_ok', return_value=True)
            copies.return_value = ['model']
            last = list(local.seen)
            path = ownership.ROUTES['/v1/responses']
            self.assertEqual(ask(path, headers={'X-Conversation-Host': 'replaced-host'}, previous_response_id=local_id)[0], 503)
            self.assertEqual(local.seen, last)
            self.assertEqual(ask(path, headers={'X-Conversation-Host': ownership.host()}, previous_response_id=local_id)[0], 200)


if __name__ == '__main__':
    unittest.main()
