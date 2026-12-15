"""Metadata-only efficiency readings for one window of completed gateway requests."""
import collections, math

from . import agent, llmshare, names, peers


def _p95(values):
    """Nearest rank. A measured zero and a missing sample are different."""
    return sorted(values)[math.ceil(.95 * len(values)) - 1] if values else None


def _metrics(rows):
    """Queue and extra attempts include unsuccessful requests. Only successful responses contribute
    usage and service time. Input and output rates use matching counts and durations, including prompt processing."""
    waits, first = [], []
    successful = retries = inputs = outputs = rated = input_rated = 0
    generation = rated_time = input_rated_time = 0.0
    for row in rows:
        retries += max(0, (row.get('tries') or 1) - 1)
        if row.get('waited') is not None:
            waits.append(round(max(0, row['waited'] - (row.get('held') or 0)), 2))
        if row.get('status') != 200: continue
        successful += 1
        inputs += row.get('prompt_tokens') or 0
        if row.get('endpoint') == 'embeddings': continue
        count = row.get('completion_tokens') or 0
        seconds = llmshare.answer_seconds(row)
        outputs += count
        generation += seconds
        prompt = row.get('prompt_tokens') or 0
        if prompt and seconds:
            input_rated += prompt
            input_rated_time += seconds
        if count and seconds:
            rated += count
            rated_time += seconds
        latency = row.get('first_content')
        if row.get('stream') and isinstance(latency, (int, float)) and 0 <= latency < math.inf:
            first.append(latency)
    return dict(requests=len(rows), successful=successful, failed=len(rows) - successful, retries=retries,
                queue_seconds=round(sum(waits), 2) if waits else None, queue_p95=_p95(waits),
                prompt_tokens=inputs, completion_tokens=outputs, generation_seconds=round(generation, 2),
                prompt_tokens_per_second=round(input_rated / input_rated_time, 2) if input_rated_time else None,
                tokens_per_second=round(rated / rated_time, 2) if rated_time else None,
                first_content_samples=len(first), first_content_p95=_p95(first))


def _embedding_metrics(samples):
    """A rounded zero is a service-time observation but cannot support a rate. Match both sides
    of the rate to the same successful requests, even when older rows have no input count."""
    times = [s for _, s in samples if s is not None]
    inputs = sum(n for n, _ in samples if n)
    seconds = sum(s for n, s in samples if n and s)
    rated = sum(n for n, s in samples if n and s)
    return dict(successful=len(samples), service_p95=_p95(times), known_inputs=inputs or None,
                inputs_per_second=round(rated / seconds, 2) if seconds else None)


def _embedding_groups(samples):
    groups = collections.defaultdict(list)
    for n, s in samples:
        groups['unknown' if n is None else 'single' if n == 1 else 'bulk'].append((n, s))
    return dict(total=_embedding_metrics(samples),
                workloads={k: _embedding_metrics(groups[k]) for k in ('single', 'bulk', 'unknown') if k in groups})


def _embeddings(hosts):
    """Group after host masking. Only counts and elapsed times enter these aggregates."""
    all_samples, by_host = [], {}
    for host, rows in hosts.items():
        samples = []
        for row in rows:
            if row.get('endpoint') != 'embeddings': continue
            n = row.get('embedding_inputs')
            s = round(llmshare.answer_seconds(row), 2) if row.get('seconds') is not None else None
            samples.append((n if type(n) is int and n > 0 else None, s))
        if samples:
            by_host[host] = _embedding_groups(samples)
            all_samples.extend(samples)
    return dict(_embedding_groups(all_samples), hosts=by_host)


def summary(rows):
    """Group only by known stages and the final answering host. A rejection may have reached no model.
    No project, session, task text, arbitrary stage or model-supplied value is used as a label."""
    stages, hosts = collections.defaultdict(list), collections.defaultdict(list)
    presenting = names.presenting()
    for row in rows:
        stage = row.get('stage')
        if row.get('endpoint') == 'embeddings': stage = 'embedding'
        elif stage not in agent.STAGES: stage = 'unclassified'
        stages[stage].append(row)
        if row.get('status') != 200: continue
        peer = row.get('peer')
        if not peer: host = 'This Mac'
        elif not presenting and isinstance(peer, str) and peers.NAME.fullmatch(peer): host = peer
        else: host = 'Other peers'
        hosts[host].append(row)
    ordered = {h: hosts[h] for h in sorted(hosts, key=lambda h: (h != 'This Mac', h))}
    return dict(total=_metrics(rows), stages={k: _metrics(stages[k]) for k in (*agent.STAGES, 'embedding', 'unclassified') if k in stages},
                hosts={h: _metrics(group) for h, group in ordered.items()}, embeddings=_embeddings(ordered))
