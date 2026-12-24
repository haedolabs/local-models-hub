"""Sandbox checks for local slot wakeups and run validation at grant."""
import io
import threading
import unittest
from urllib.error import HTTPError, URLError
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import _sandbox
from localmodels import llmshare as L, runs


MODEL = 'test/run-admission'


class RunAdmission(unittest.TestCase):
    def setUp(self):
        parallel = patch.object(L, 'parallel_of', return_value=1)
        parallel.start()
        self.addCleanup(parallel.stop)

    def test_release_before_wait_is_remembered(self):
        checked, proceed = threading.Event(), threading.Event()

        def waiting(_):
            checked.set()
            self.assertTrue(proceed.wait(3))

        def request():
            with L.slot_any([MODEL], waiting=waiting, wait=2):
                return MODEL

        with ThreadPoolExecutor(1) as pool, patch.object(L._q_changed, 'wait', side_effect=AssertionError('lost wakeup')):
            try:
                with L.slot(MODEL):
                    result = pool.submit(request)
                    self.assertTrue(checked.wait(3))
            finally: proceed.set()
            self.assertEqual(result.result(3), MODEL)

    def test_release_wakes_sleepers_in_ticket_order(self):
        order = []
        asleep = threading.Event()
        wait = L._q_changed.wait

        def long_wait(timeout):
            asleep.set()
            return wait(5)

        def request(name, kind):
            with L.slot_any([MODEL], kind=kind, wait=2):
                order.append(name)

        with ThreadPoolExecutor(3) as pool, patch.object(L._q_changed, 'wait', side_effect=long_wait):
            with L.slot(MODEL):
                jobs = []
                for name, kind in [('first', 'batch'), ('second', 'batch'), ('interactive', 'chat')]:
                    asleep.clear()
                    jobs.append(pool.submit(request, name, kind))
                    self.assertTrue(asleep.wait(2))
            for job in jobs: job.result(2)
        self.assertEqual(order, ['interactive', 'first', 'second'])

    def test_grant_rechecks_generation_after_reservation(self):
        generation = [1]
        observed = []

        class RunChanged(Exception):
            pass

        def candidates():
            generation[0] = 2
            return [MODEL]

        def check():
            observed.append(L.slot_load(MODEL))
            if generation[0] != 1: raise RunChanged

        with self.assertRaises(RunChanged):
            with L.slot_any(candidates, need=12, fits=lambda *args: True, validate_grant=check):
                self.fail('dispatched under a different generation')
        self.assertEqual(observed, [12])
        self.assertEqual(L.slot_load(MODEL), 0)
        with L.slot(MODEL, wait=0): pass
        self.assertEqual(L.waiting_here(), dict(people=0, others=0))

    def test_name_only_requests_share_an_identity_until_end(self):
        headers = {'X-Run': 'extract'}
        with ThreadPoolExecutor(4) as pool:
            ids = {r['run_id'] for r in pool.map(lambda _: runs.from_headers(headers, 'legacy'), range(8))}
        self.assertEqual(len(ids), 1)
        rid = ids.pop()
        runs.declare('legacy', 'extract', end=True, run_id=rid)
        successor = runs.from_headers(headers, 'legacy')['run_id']
        self.assertNotEqual(rid, successor)
        with self.assertRaises(ValueError):
            runs.from_headers(dict(headers, **{'X-Run-ID': rid}), 'legacy')

    def test_health_errors_never_authorize_direct_inference(self):
        path = '/v1/chat/completions'
        for status in [429, 500, 503, b'{"ok":false}', b'[]', b'broken']:
            health = (HTTPError(L.HUB, status, 'busy', {}, io.BytesIO())
                      if isinstance(status, int) else io.BytesIO(status))
            with self.subTest(status=status), patch.dict(L._hub, at=0), \
                    patch.object(L, 'urlopen', side_effect=[health, io.BytesIO(b'{}')]) as send:
                L.post(path, {'model': MODEL}, 'test')
                self.assertEqual(send.call_args.args[0].full_url, L.HUB + path)
                self.assertTrue(L.hub_up())

    def test_gateway_recovers_before_the_next_request(self):
        with patch.dict(L._hub, at=0), patch.object(L, 'urlopen', side_effect=[
                URLError(ConnectionRefusedError()), io.BytesIO(b'{}')]):
            self.assertFalse(L.hub_up())
            self.assertTrue(L.hub_up())

    def test_sdk_keeps_controlled_requests_at_the_gateway(self):
        refused = URLError(ConnectionRefusedError())
        for header in ('X-Run', 'x-run-id'):
            with self.subTest(header=header), patch.object(L, 'hub_up', return_value=False), \
                    patch.object(L, 'urlopen', side_effect=refused) as send:
                with self.assertRaises(URLError):
                    L.post('/v1/chat/completions', {'model': MODEL}, 'test', headers={header: 'run'})
                self.assertEqual([c.args[0].full_url for c in send.call_args_list], [L.HUB + '/v1/chat/completions'])

    def test_context_backfill_stops_at_reservation(self):
        def fits(copy, load, need):
            return load + need <= 100

        for reserve in (20, 0):
            queued = threading.Event()
            with patch.object(L, 'RESERVE', reserve), patch.object(L, 'parallel_of', return_value=2):
                def large():
                    with L.slot_any([MODEL], need=80, fits=fits, waiting=lambda _: queued.set(), wait=3):
                        return L.slot_load(MODEL)

                with ThreadPoolExecutor(1) as pool:
                    with L.slot_any([MODEL], need=60, fits=fits):
                        job = pool.submit(large)
                        self.assertTrue(queued.wait(2))
                        small = L.slot_any([MODEL], need=30, fits=fits, wait=0)
                        if reserve:
                            with small: self.assertEqual(L.slot_load(MODEL), 90)
                        else:
                            with self.assertRaises(L.SlotTimeout), small: pass
                    self.assertEqual(job.result(2), 80)

    def test_external_capacity_changes_still_rechecked(self):
        # This descriptor has no local notification, as with a slot held by a different process.
        external = L._take_slot(MODEL)
        with L.slot_any([MODEL], wait=2, waiting=lambda _: external.close()) as (copy, _):
            self.assertEqual(copy, MODEL)


if __name__ == '__main__':
    unittest.main()
