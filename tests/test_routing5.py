"""Routing decisions and grants with sandbox slots and synthetic service durations."""
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import _sandbox
from localmodels import gateway, llmshare as L, peers, routing as R

A, B, P, Q = 'sandbox/test', 'sandbox/test:2', 'sandbox/test on fast', 'sandbox/test on busy'


def plan(kind='batch', stage='answer', need=1000, asked=100, embeds=False, profile='balanced', enabled=True):
    return R.Plan(kind, stage, need, asked, embeds, profile, enabled)


def record(request, copy, seconds):
    for _ in range(3): request.observe(copy, seconds)


class Routing(unittest.TestCase):
    def setUp(self):
        for fixture in (patch.object(R, 'SERVICE', R.Service()), patch.object(L, 'parallel_of', return_value=4),
                        patch.object(L, 'listed', return_value=[dict(id=x, parallel=4) for x in (A, B)])):
            fixture.start()
            self.addCleanup(fixture.stop)

    def test_opt_in(self):
        for bad in (None, 1, {}, 'true'):
            with self.assertRaisesRegex(ValueError, 'performance_routing'): L.validate(dict(performance_routing=bad))
        for enabled in (True, False): L.validate(dict(performance_routing=enabled))
        with patch.object(L, 'settings', return_value={}):
            self.assertIsNone(R.request('batch', 'format', 300, 40, False))
        with patch.object(L, 'settings', return_value=dict(performance_routing=True)):
            self.assertTrue(R.request('batch', 'format', 300, 40, False).short)

    def test_embedding_workloads(self):
        # Context can be capped at 2,048 for both a large batch and a single source passage.
        with patch.object(L, 'settings', return_value=dict(performance_routing=True)):
            def embed(n): return R.request('batch', None, 2048, 0, True, embedding_inputs=n)
            record(embed(16), A, 2)
            record(embed(16), P, 1)
            self.assertEqual(R.order([A], [P], 'batch', plan=embed(16)), [P, A])
            for n in (1, None, 128):
                self.assertEqual(R.order([A], [P], 'batch', plan=embed(n)), [A, P])

    def test_minimum_samples_outlier_age_and_size(self):
        p = plan()
        record(p, A, 6)
        p.observe(P, 1)
        p.observe(P, 1)
        self.assertEqual(R.order([A], [P], 'chat', plan=p), [A, P])
        p.observe(P, 50)
        self.assertEqual(R.order([A], [P], 'chat', plan=p), [P, A])
        for other in (None, plan(need=30000), plan(asked=4000), plan(embeds=True), plan(enabled=False)):
            self.assertEqual(R.order([A], [P], 'chat', plan=other), [A, P])
        with patch.object(time, 'monotonic', return_value=time.monotonic() + 601):
            self.assertEqual(R.order([A], [P], 'chat', plan=p), [A, P])

    def test_only_rank_eligible_comparable_instances_within_cpu_tiers(self):
        p = plan()
        for copy, seconds in ((A, 6), (B, 1), (P, 4), (Q, 0.1)): record(p, copy, seconds)
        self.assertEqual(R.order([A, B], [P], 'chat', plan=p), [B, P, A])
        self.assertEqual(R.order([A, 'unmeasured'], [P], 'chat', plan=p), [P, 'unmeasured', A])
        self.assertEqual(R.order([A, B], [P], 'chat', plan=p, prefer=A), [A, B, P])
        self.assertEqual(R.order([A, B], [P, Q], 'chat', plan=p, prefer=A,
                                 shifted=True, busy_peer=lambda c: c == Q), [P, A, B, Q])
        self.assertEqual(R.order([A], [], 'batch', plan=p), [A])

    def test_owner_drain_and_context_constraints_win_over_measurements(self):
        p = plan('chat')
        for c, seconds in ((A, 6), (B, 1), (P, 3)): record(p, c, seconds)
        door = gateway.Door.__new__(gateway.Door)
        with patch.object(L, 'copies', return_value=[A, B]), patch.object(peers.LINK, 'replicas', return_value=[P]), \
                patch.object(peers.LINK, 'conversation_host', return_value='peer'), \
                patch.object(gateway.ownership, 'host', return_value='local'), \
                patch.object(gateway.recycle, 'draining', return_value=set()) as draining:
            self.assertEqual(door._candidates(A, kind='chat', plan=p), [B, P, A])
            door._owner = 'peer'
            self.assertEqual(door._candidates(A, kind='chat', plan=p, prefer=B), [P])
            door._owner = 'local'
            copies = door._candidates(A, kind='chat', plan=p)
            self.assertEqual(copies, [B, A])
            with L.slot_any(copies, kind='chat', plan=p, wait=0, need=1000, fits=lambda c, *_: c == A) as (got, _):
                self.assertEqual(got, A)
            draining.return_value = {B}
            self.assertEqual(door._candidates(A, kind='chat', plan=p, prefer=B), [A])

    def test_profile_slot_limit_applies_to_this_host_only(self):
        with patch.object(R, '_parallel', return_value=4):
            p = plan(profile='economy', enabled=False)
            self.assertEqual(p.available([A, P], [(A, False), (P, False)]), [P])
            self.assertEqual(plan(profile='development', enabled=False).available([A, P], [(A, False)] * 2 + [(P, False)] * 3), [P])

    def test_malformed_or_missing_parallel_does_not_relax_profile(self):
        with patch.object(L, 'listed', return_value=[None, {}, dict(id=A, parallel='4')]):
            self.assertEqual(plan(profile='development').available([A, B], [(A, False)]), [B])

    def test_concurrency_at_grant_and_release_even_after_failure(self):
        p = plan()
        record(p, A, 1)
        record(p, B, 3)
        with self.assertRaisesRegex(ValueError, 'abort'):
            with L.slot_any([A], wait=0, plan=plan()):
                # The request on A means no comparable history for A at this load yet.
                for _ in range(3):
                    q = plan()
                    with L.slot_any([A], wait=0, plan=q): q.observe(A, 8)
                self.assertEqual(R.order([A, B], [], 'batch', plan=p), [B, A])
                raise ValueError('abort')
        self.assertEqual(R.order([A, B], [], 'batch', plan=p), [A, B])

    def test_yield_during_and_briefly_after_interaction(self):
        with L.slot_any([A], kind='ask', plan=plan('ask')):
            with L.slot_any([A], plan=plan()), L.slot_any([A], plan=plan()):
                with L.slot_any([A, B], wait=0, plan=plan()) as (got, _): self.assertEqual(got, B)
                with L.slot_any([A], wait=0, kind='chat', plan=plan('chat')): pass
        with L.slot_any([A], plan=plan()), L.slot_any([A], plan=plan()):
            with self.assertRaises(L.SlotTimeout):
                with L.slot_any([A], wait=0, plan=plan()): self.fail()
            with patch.object(time, 'monotonic', return_value=time.monotonic() + 6):
                with L.slot_any([A], wait=0, plan=plan()): pass

    def test_profile_only_and_failed_grants(self):
        def economy(): return plan(profile='economy', enabled=False)
        def reject(): raise ValueError('paused')
        with self.assertRaisesRegex(ValueError, 'paused'):
            with L.slot_any([A], wait=0, plan=economy(), validate_grant=reject): self.fail()
        with L.slot_any([A], wait=0, plan=economy()):
            with self.assertRaises(L.SlotTimeout):
                with L.slot_any([A], wait=0, plan=economy()): self.fail()
            with L.slot_any([A], wait=0, plan=plan('chat', profile='economy', enabled=False)): pass

    def test_profile_change_respects_existing_grants_and_multiple_copies(self):
        with L.slot_any([A], wait=0):
            with L.slot_any([A, B], plan=plan(profile='economy', enabled=False), wait=0) as (got, _):
                self.assertEqual(got, B)
            with L.slot_any([A], wait=0): pass

    def test_handoff_respects_answering_marks_but_not_stale_or_reused_pids(self):
        pid = os.getpid() + 1
        now = time.time()
        os.makedirs(L.GATEWAYS, exist_ok=True)
        os.makedirs(L.INFLIGHT, exist_ok=True)
        gateway = os.path.join(L.GATEWAYS, f'{pid}.lock')
        row = os.path.join(L.GATEWAYS, f'{pid}.json')
        mark = os.path.join(L.INFLIGHT, f'{pid}-1.json')
        self.addCleanup(L._live.pop, pid, None)
        for f in (mark, row, gateway): self.addCleanup(os.remove, f)
        L._write(row, dict(started=now - 10))
        with L.flocked(gateway):
            def next_copy():
                with L.slot_any([A, B], plan=plan(profile='economy', enabled=False), wait=0,
                                publish=lambda *args: None) as (got, _): return got
            d = dict(hub_pid=pid, kind='batch', state='answering', copy=A, since=now)
            L._write(mark, d)
            self.assertEqual(next_copy(), B)
            os.utime(mark, (now - 400, now - 400))
            self.assertEqual(next_copy(), A)
            for changes in (dict(since=now-100), dict(copy=[]), dict(state='paused'), dict(kind='ask')):
                L._write(mark, dict(d, **changes))
                self.assertEqual(next_copy(), A)

    def test_peer_limit_is_separate_and_uses_cached_offer(self):
        link = peers.Link()
        link.peers['fast'] = SimpleNamespace(cap={A: 4}, state='up')
        with patch.object(peers, 'LINK', link), patch.object(L, 'REMOTE', link):
            with L.slot_any([P], kind='ask', plan=plan('ask')):
                with L.slot_any([P], plan=plan()), L.slot_any([P], plan=plan()):
                    with self.assertRaises(L.SlotTimeout):
                        with L.slot_any([P], wait=0, plan=plan()): self.fail()
                    with L.slot_any([A], plan=plan()), L.slot_any([A], plan=plan()), L.slot_any([A], wait=0, plan=plan()): pass

    def test_short_followups_have_bounded_credit_and_never_overtake_people(self):
        for stage in ('repair', 'format'): self.assertTrue(plan(stage=stage).short)
        for options in ({}, dict(asked=0), dict(asked=513), dict(need=8193), dict(kind='chat'), dict(embeds=True), dict(enabled=False)):
            self.assertFalse(plan(stage='format' if options else 'answer', **options).short)
        def key(t, kind='batch', short=False): return L._mark_key(dict(t0=t, kind=kind, short=short))
        self.assertLess(key(10, short=True), key(9))
        self.assertLess(key(7), key(10, short=True))
        self.assertLess(key(15, 'chat'), key(10, short=True))
        self.assertEqual(key(10, 'chat'), key(10, 'chat', True))


if __name__ == '__main__': unittest.main()
