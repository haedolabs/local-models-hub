#!/usr/bin/env python3
"""Dashboard efficiency, from synthetic gateway records in the sandbox."""
import json, time, unittest
from unittest.mock import patch

import _sandbox  # noqa: F401
from localmodels import efficiency, llmshare, names, web


def request(**fields):
    return dict(dict(at=time.time(), stage='answer', status=200, seconds=5, waited=1, prompt_tokens=90,
                     completion_tokens=20, stream=True, first_content=2), **fields)


def embedding(**fields):
    return request(endpoint='embeddings', stream=False, prompt_tokens=0, completion_tokens=0, **fields)


class Efficiency(unittest.TestCase):
    def test_dashboard(self):
        page = web.page().decode()
        self.assertIn('aria-controls="efficiency"', page)
        self.assertIn('aria-labelledby="eff-title"', page)
        self.assertIn("if (!$('efficiency').open", page)
        self.assertIn("get('/hub/efficiency?hours='", page)
        self.assertIn("$('eff-apply').addEventListener('click'", page)
        self.assertIn("fetch('/hub/profile', {method: 'POST'", page)
        self.assertEqual(page.count("fetch('/hub/profile'"), 1)
        self.assertIn("'aria-label': 'Embedding performance by host and workload'", page)
        self.assertIn("No output tokens reported", page)
        self.assertIn("'Input tok/s', 'Output tok/s'", page)
        # At phone widths the single-column rules must come after the default row templates.
        self.assertGreater(page.index('.row.a, .row.b'), page.index('.row.b { grid-template-columns: repeat('))

    def test_embedding_service(self):
        rows = [embedding(embedding_inputs=1, seconds=5, waited=2, paused=2),
                embedding(embedding_inputs=5, seconds=5, waited=2, held=1),
                embedding(embedding_inputs=7, seconds=2, waited=1, peer='peer-a'),
                embedding(embedding_inputs=9, seconds=0, waited=0, peer='peer-a'),
                embedding(seconds=11, peer='peer-a'), embedding(embedding_inputs=25, status=503),
                request(embedding_inputs=99)]
        groups = efficiency.summary(rows)['embeddings']
        self.assertEqual(groups['total'], dict(successful=5, service_p95=10, known_inputs=22, inputs_per_second=2.6))
        self.assertEqual(groups['workloads']['bulk']['inputs_per_second'], 3)
        self.assertEqual(groups['hosts']['This Mac']['total']['service_p95'], 3)
        self.assertEqual(groups['hosts']['This Mac']['workloads']['single']['service_p95'], 1)
        self.assertEqual(groups['hosts']['peer-a']['workloads']['bulk']['inputs_per_second'], 7)
        self.assertEqual(groups['hosts']['peer-a']['workloads']['unknown']['successful'], 1)
        self.assertNotIn('single', groups['hosts']['peer-a']['workloads'])
        self.assertEqual(efficiency.summary([request(), embedding(status=503)])['embeddings']['hosts'], {})

    def test_embedding_missing_counts(self):
        rows = [embedding(seconds=i + 1, peer='sensitive') for i in range(20)]
        for i, invalid in enumerate([0, -1, True, 1.5, '1', [], None]): rows[i]['embedding_inputs'] = invalid
        with patch.object(names, 'presenting', return_value={'until': time.time() + 60}):
            groups = efficiency.summary(rows)['embeddings']
        self.assertNotIn('sensitive', json.dumps(groups))
        self.assertEqual(list(groups['workloads']), ['unknown'])
        self.assertEqual(groups['total'], dict(successful=20, service_p95=18, known_inputs=None, inputs_per_second=None))
        sample = efficiency.summary([embedding(embedding_inputs=1, seconds=1)])['embeddings']['total']
        self.assertEqual((sample['service_p95'], sample['known_inputs'], sample['inputs_per_second']), (0, 1, None))

    def test_accounting(self):
        view = efficiency.summary([request(seconds=14, waited=6, held=2, paused=4, tries=3, first_content=11),
                                   request(stage='format', peer='small', seconds=3, stream=False),
                                   request(stage='repair', peer='small', first_content=0, completion_tokens=0),
                                   request(stage='repair', status=503, seconds=10, waited=10, tries=2)])
        total = view['total']
        self.assertEqual((total['requests'], total['failed'], total['retries']), (4, 1, 3))
        self.assertEqual((total['queue_seconds'], total['generation_seconds']), (16, 10))
        self.assertEqual((total['prompt_tokens'], total['completion_tokens']), (270, 40))
        self.assertEqual(total['tokens_per_second'], 6.67)   # only requests reporting output and answering time
        self.assertEqual(total['prompt_tokens_per_second'], 27)  # matching prompt counts and generation time
        self.assertEqual(view['stages']['format']['prompt_tokens_per_second'], 45)
        self.assertEqual((total['first_content_samples'], total['first_content_p95']), (2, 11))
        self.assertEqual(view['stages']['repair']['first_content_p95'], 0)
        self.assertIsNone(view['stages']['format']['first_content_p95'])
        self.assertEqual(view['hosts']['small']['tokens_per_second'], 10)
        self.assertEqual(view['hosts']['small']['prompt_tokens_per_second'], 30)
        self.assertEqual(view['hosts']['This Mac']['requests'], 1)  # a refusal need not have reached a model
        self.assertEqual(view['stages']['answer']['queue_seconds'], 4)
        self.assertEqual(view['stages']['answer']['generation_seconds'], 4)

    def test_latency(self):
        rows = [request(waited=i, seconds=30, first_content=i + 1) for i in range(20)]
        total = efficiency.summary(rows)['total']
        self.assertEqual((total['queue_p95'], total['first_content_p95']), (18, 19))
        self.assertIsNone(efficiency.summary([])['total']['queue_p95'])
        self.assertIsNone(efficiency.summary([request(first_content=None)])['total']['first_content_p95'])

    def test_privacy_and_legacy(self):
        rows = [request(stage=None, profile='private', step='private', project='private', note='private', session='private'),
                request(stage='private', endpoint='embeddings', peer='private', completion_tokens=0, stream=False),
                request(stage='private', peer='not a peer private')]
        with patch.object(names, 'presenting', return_value={'until': time.time() + 60}):
            view = efficiency.summary(rows)
        self.assertNotIn('private', json.dumps(view))
        self.assertEqual(view['stages']['unclassified']['requests'], 2)
        self.assertEqual(view['stages']['embedding']['requests'], 1)
        self.assertIsNone(view['stages']['embedding']['tokens_per_second'])

    def test_window(self):
        from localmodels import hardware
        web._cache.clear()
        with open(llmshare.REQUESTS, 'w') as f:
            for age in [10, 7200, 90000]:
                f.write(json.dumps(request(at=time.time() - age)) + '\n')
        with patch.object(hardware, 'view', return_value=dict(profile='balanced', effective='balanced')) as active, \
                patch.object(hardware, 'plan', return_value=dict(families=[])) as plan:
            self.assertEqual(web.efficiency('1')['total']['requests'], 1)
            self.assertEqual(len(plan.call_args.kwargs['rows']), 1)
            self.assertEqual(web.efficiency('1')['operating']['profile'], 'balanced')
            self.assertEqual(plan.call_count, 1)
            active.return_value = dict(profile='batch', effective='batch')
            self.assertEqual(web.efficiency(1)['operating']['profile'], 'batch')
            self.assertEqual(web.efficiency('NaN')['total']['requests'], 2)
            self.assertEqual(web.efficiency('99999')['hours'], 24)
        self.assertFalse(_sandbox.stray())


if __name__ == '__main__':
    unittest.main()
