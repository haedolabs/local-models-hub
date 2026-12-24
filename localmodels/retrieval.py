"""Read-only project search. The optional per-folder index stores content digests and unit vectors only."""
from array import array
from contextlib import closing, contextmanager
import fcntl
import hashlib
import http.client
import math
import os
import re
import select
import sqlite3
import stat
import subprocess
import time
import urllib.error
import uuid

from . import agent, batches, llmshare, peers as links, whois

MAX_FILES, MAX_BYTES, MAX_CHUNKS = 2000, 8 << 20, 4096
FILE_BYTES, CHUNK_BYTES, CHUNK_LINES = 512 << 10, 1200, 24
MAX_ENTRIES, MAX_DEPTH = 20000, 24
EMBED_BATCH, REQUEST_SECONDS, BUILD_SECONDS = 16, 30, 300
SKIP = agent.SKIP | {'vendor', 'target', 'coverage', 'deriveddata', 'venv', 'pods'}
TEXT = tuple(x for x in agent.TEXT if x not in ('.csv', '.log')) + (
    '.c', '.h', '.cc', '.cpp', '.hpp', '.m', '.mm', '.rs', '.go', '.rb', '.java', '.kt', '.tsx',
    '.jsx', '.vue', '.svelte', '.scala', '.php', '.lua', '.zsh', '.sql', '.rst', '.mdx', '.dart', '.cs')
SENSITIVE = re.compile(r'(^|[_. -])(secrets?|credentials?|passwords?|tokens?|(?:api|private)[_ -]?keys?|id_rsa|env)([_. -]|$)')


def _skip(name):
    name = name.lower()
    return not name or name.startswith('.') or name in SKIP or not name.isprintable() or SENSITIVE.search(name)


def _allowed(path):
    pieces = path.lower().split('/')
    if len(pieces) > MAX_DEPTH or any(map(_skip, pieces)): return False
    name = pieces[-1]
    return '.local.' not in name and (name.endswith(TEXT) or name in ('makefile', 'dockerfile'))


def _linked_checkout(root, parts, excluded):
    if len(excluded) != 1: return False
    i = excluded[0]
    if parts[i:i + 2] == ['.claude', 'worktrees']: i += 1
    elif parts[i] != '.worktrees': return False
    container = '/' + '/'.join(parts[:i + 1])
    while root != container:
        marker = os.path.join(root, '.git')
        if os.path.lexists(marker):
            if os.path.islink(marker) or not os.path.isfile(marker): return False
            gitdir = whois._pointed(root)
            if not gitdir or not whois._linked_main(root): return False
            # A copied .git file still points at the original checkout.
            back = whois._read(os.path.join(gitdir, 'gitdir')).rstrip('\r\n')
            return bool(back) and os.path.realpath(os.path.join(gitdir, back)) == marker
        root = os.path.dirname(root)
    return False


def _root(folder):
    """The caller already resolved and authorized this folder. Never follow a replacement symlink."""
    root = os.path.abspath(folder)
    if root != os.path.realpath(root) or not os.path.isdir(root) or root == '/':
        raise ValueError('expected a resolved project folder')
    parts = root.split('/')[1:]
    excluded = [i for i, part in enumerate(parts) if _skip(part)]
    if excluded and not _linked_checkout(root, parts, excluded):
        raise ValueError('project search excludes hidden, private, dependency and build folders')
    return root


@contextmanager
def _directory(root, pieces):
    """Resolve each component relative to an opened directory, never through a symlink."""
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open('/', flags)
    try:
        ancestors = root.split('/')[1:]
        for i, part in enumerate(ancestors + pieces):
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if i >= len(ancestors):
                # A nested repository has its own tracking rules. Scan and verify it only as a separate root.
                try: os.stat('.git', dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError: pass
                else: raise OSError('nested Git checkout')
        yield fd
    finally:
        os.close(fd)


def _read(root, path, budget=None):
    pieces = path.split('/')
    try:
        with _directory(root, pieces[:-1]) as parent:
            fd = os.open(pieces[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
            with os.fdopen(fd, 'rb', buffering=0) as handle:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > FILE_BYTES: return None
                if budget is not None:
                    # Binary and undecodable files also count toward the scan limit.
                    if info.st_size > budget['remaining']:
                        budget.update(remaining=0, truncated=True)
                        return None
                    budget['remaining'] -= info.st_size
                data = handle.read(info.st_size + 1)
                if len(data) != info.st_size or b'\0' in data or os.fstat(fd).st_mtime_ns != info.st_mtime_ns: return None
        text = data.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')
        return hashlib.sha256(data).hexdigest(), text.removesuffix('\n').split('\n'), len(data)
    except (OSError, UnicodeError):
        return None


def _tracked(root, stats):
    """Git checkouts use the index for membership only. Bound both time and output of the listing."""
    parent = root
    while not os.path.lexists(os.path.join(parent, '.git')):
        if parent == os.path.dirname(parent):
            if any(map(_skip, root.split('/')[1:])): raise ValueError('linked checkout disappeared')
            return None
        parent = os.path.dirname(parent)
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    cmd = ['git', '-C', root, '-c', 'core.fsmonitor=false', 'ls-files', '--cached', '-z', '--', '.']
    data, deadline = bytearray(), time.monotonic() + 5
    try:
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env) as proc:
            try:
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0 or not select.select([proc.stdout], [], [], left)[0]:
                        raise ValueError('Git file listing timed out')
                    block = os.read(proc.stdout.fileno(), 65536)
                    if not block: break
                    data.extend(block)
                    if len(data) > 4 << 20:
                        stats['truncated'] = True
                        break
                if not stats['truncated'] and proc.wait(timeout=5) != 0: raise ValueError('cannot list tracked files')
            finally:
                if proc.poll() is None: proc.kill()
    except (OSError, subprocess.SubprocessError) as e:
        raise ValueError('cannot list tracked files') from e
    names = data.split(b'\0', MAX_ENTRIES + 1)
    if len(names) > MAX_ENTRIES + 1: stats['truncated'] = True
    return {os.fsdecode(bytes(p)) for p in names[:-1][:MAX_ENTRIES]}


def _paths(root, stats):
    tracked = _tracked(root, stats)
    if tracked is not None: return sorted(p for p in tracked if _allowed(p))
    paths, pending, seen = [], [[]], 0
    while pending:
        parts = pending.pop()
        try:
            with _directory(root, parts) as fd, os.scandir(fd) as entries:
                for entry in entries:
                    seen += 1
                    if seen > MAX_ENTRIES:
                        stats['truncated'] = True
                        return sorted(paths)
                    name = entry.name
                    if _skip(name): continue
                    if entry.is_dir(follow_symlinks=False):
                        if len(parts) + 1 >= MAX_DEPTH: stats['truncated'] = True
                        else: pending.append(parts + [name])
                    elif entry.is_file(follow_symlinks=False):
                        path = '/'.join(parts + [name])
                        if _allowed(path): paths.append(path)
        except OSError:
            stats['skipped'] += 1
    return sorted(paths)


def _chunks(lines, stats):
    start, size = 0, 0
    for i, line in enumerate(lines):
        width = len(line.encode())
        if i > start and (i - start >= CHUNK_LINES or size + width > CHUNK_BYTES):
            yield start + 1, i
            start, size = i, 0
        if width > CHUNK_BYTES:
            stats['truncated'] = True
            start, size = i + 1, 0
        else: size += width + 1
    if start < len(lines): yield start + 1, len(lines)


def _scan(root, stats):
    stats['remaining'] = MAX_BYTES
    chunks = []
    for path in _paths(root, stats):
        if stats['files'] + stats['skipped'] >= MAX_FILES or not stats['remaining']:
            stats['truncated'] = True
            break
        source = _read(root, path, stats)
        if not source:
            stats['skipped'] += 1
            continue
        revision, lines, _ = source
        stats['files'] += 1
        for start, end in _chunks(lines, stats):
            text = '\n'.join(lines[start - 1:end])
            if not text.strip(): continue
            if len(chunks) >= MAX_CHUNKS:
                stats['truncated'] = True
                return chunks
            chunks.append(dict(path=path, revision=revision, start=start, end=end, quote=text))
    return chunks


def _matches(hit, source):
    start, end = hit.get('start'), hit.get('end')
    return bool(source and source[0] == hit.get('revision') and type(start) is int and type(end) is int
                and 1 <= start <= end <= len(source[1]) and end - start < CHUNK_LINES
                and isinstance(hit.get('quote'), str) and hit['quote'].strip()
                and hit['quote'] == '\n'.join(source[1][start - 1:end]))


def verify(root, citation):
    """Check the current file revision and all lines of the quote, including case and whitespace."""
    try: root = _root(root)
    except ValueError: return dict(ok=False, error='citation folder is unavailable or outside the search scope')
    path = citation.get('path') if isinstance(citation, dict) else None
    if isinstance(path, str) and _allowed(path):
        tracked = _tracked(root, dict(truncated=False))
        if (tracked is None or path in tracked) and _matches(citation, _read(root, path)): return dict(ok=True)
    return dict(ok=False, error='citation does not match a current project file, revision and exact line range')


@contextmanager
def _private(root):
    folder = os.path.join(llmshare.SHARED, 'retrieval')
    base = os.path.join(folder, hashlib.sha256(os.fsencode(root)).hexdigest())
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        with open(base + '.lock', 'a') as lock:
            try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError: raise ValueError('another search is updating this folder’s index') from None
            yield base + '.sqlite3'
    except (OSError, sqlite3.Error) as e:
        raise ValueError('cannot access the private project index') from e


def clear(root):
    """Drop this folder's saved vectors, even if the model or gateway is offline."""
    with _private(_root(root)) as path:
        removed = False
        for suffix in ('', '-journal', '-wal', '-shm'):
            try:
                os.unlink(path + suffix)
                removed = True
            except FileNotFoundError: pass
    return dict(ok=True, cleared=removed)


def _vectors(reply, count):
    data = reply.get('data') if isinstance(reply, dict) and not reply.get('error') else None
    if not isinstance(data, list) or len(data) != count: raise ValueError('incomplete embedding response')
    out = [None] * count
    for item in data:
        i = item.get('index') if isinstance(item, dict) else None
        if type(i) is not int or not 0 <= i < count or out[i] is not None: raise ValueError('invalid embedding index')
        vector = item.get('embedding')
        if not isinstance(vector, list) or not 0 < len(vector) <= 8192 or any(type(x) not in (int, float) for x in vector):
            raise ValueError('invalid embedding vector')
        try: norm = math.hypot(*vector)
        except OverflowError: norm = math.inf
        if not norm or not math.isfinite(norm): raise ValueError('invalid embedding vector norm')
        out[i] = array('f', (x / norm for x in vector))
    return out


def _embed(inputs, project, model, pin, allowed, checkpoint, deadline):
    """Use generation-bound pinned inference only, with no fallback to a direct or unpinned request."""
    if not inputs: return
    run, phase = 'Project search ' + uuid.uuid4().hex[:12], 'Embeddings'
    project = llmshare.clean(project, 80).encode('latin1', 'replace').decode('latin1')
    plan = agent.plan_run(run, [dict(name=phase, items=len(inputs))], project)
    if not isinstance(plan, dict) or not plan.get('ok') or not plan.get('run_id'):
        raise ValueError('cannot start project search on the gateway')
    done = 0
    try:
        for i in range(0, len(inputs), EMBED_BATCH):
            headers = agent.phase_headers(run, phase, len(inputs), i, plan['run_id'])
            headers.update({'X-Batch-Pin': pin, 'X-Batch-Peers': ','.join(allowed)})
            body = dict(model=model, input=inputs[i:i + EMBED_BATCH], encoding_format='float')
            timeout = min(REQUEST_SECONDS, int(deadline - time.monotonic()))
            if timeout < 1: raise ValueError('embedding deadline reached, narrow the search folder')
            try:
                reply = llmshare.post(batches.GENERATION_ROUTES['/v1/embeddings'], body, project, 'batch',
                                      timeout=timeout, headers=headers)
            except urllib.error.HTTPError as e:
                e.close()
                raise ValueError(f'pinned embedding request failed (HTTP {e.code})') from None
            except (OSError, ValueError, http.client.HTTPException):
                raise ValueError('pinned embedding request failed') from None
            vectors = _vectors(reply, len(body['input']))
            checkpoint(i, vectors)
            done += len(vectors)
    finally:
        agent.plan_run(run, [dict(name=phase, done=done)], project, end=True, run_id=plan['run_id'])


def _embedding(model, pin, allowed):
    """model_info also supports chat. Require an embedding family before sending any source text."""
    if llmshare.embedding(model): return True
    for row in llmshare.loaded():
        if (row.get('type') in ('embedding', 'embeddings') and model in (row['id'], llmshare.family(row['id']))
                and batches.pin(links.fingerprint(row)) == pin): return True
    if allowed:
        for peer in links.view():
            family = (peer.get('families') or {}).get(model) or {}
            if (peer['name'] in allowed and peer.get('state') == 'up' and peer.get('batch_inference') == 1
                    and family.get('match') and family.get('kind') == 'embedding'
                    and batches.pin(family.get('fingerprint')) == pin): return True
    return False


def _semantic(root, chunks, query, model, allowed, project, stats, deadline):
    model, pin, context = batches.model_info(model, allowed)
    if not _embedding(model, pin, allowed): raise ValueError('project search requires a loaded embedding model')
    prefix = 'nomic-embed' in model.lower()
    config = f'1\0{model}\0{pin}\0{context}\0'.encode()
    keys = [hashlib.sha256(config + chunk['quote'].encode()).digest() for chunk in chunks]
    documents = {k: ('search_document: ' if prefix else '') + c['quote'] for k, c in zip(keys, chunks)}
    with _private(root) as filename:
        os.close(os.open(filename, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600))
        with closing(sqlite3.connect(filename)) as db:
            db.execute('CREATE TABLE IF NOT EXISTS vectors (digest BLOB PRIMARY KEY, vector BLOB NOT NULL)')
            saved, obsolete = {}, []
            for key, blob in db.execute('SELECT digest, vector FROM vectors'):
                if key in documents: saved[key] = array('f', blob)
                else: obsolete.append((key,))
            missing = [k for k in documents if k not in saved]
            inputs = [documents[k] for k in missing]
            if query is not None: inputs.append(('search_query: ' if prefix else '') + query)
            dimensions, target = {len(v) for v in saved.values()}, None

            def checkpoint(start, vectors):
                """Commit each validated batch. A retry uses prior batches, never a saved query."""
                nonlocal target
                dimensions.update(len(v) for v in vectors)
                if len(dimensions) > 1: raise ValueError('embedding dimensions changed, clear the project index')
                new = dict(zip(missing[start:start + len(vectors)], vectors))
                if len(new) < len(vectors): target = vectors[-1]
                with db:
                    if not start: db.executemany('DELETE FROM vectors WHERE digest=?', obsolete)
                    db.executemany('INSERT INTO vectors VALUES (?, ?)', ((k, v.tobytes()) for k, v in new.items()))
                saved.update(new)

            if inputs: _embed(inputs, project or os.path.basename(root), model, pin, allowed, checkpoint, deadline)
            else: checkpoint(0, [])
            stats.update(model=model, embedded=len(missing), reused=len(keys) - len(missing))
    if target is not None:
        for key, chunk in zip(keys, chunks):
            chunk['similarity'] = round(sum(x * y for x, y in zip(saved[key], target)), 6)


def _hits(root, chunks, query, limit, stats):
    needle = query.casefold()
    terms = set(re.findall(r'\w+', needle))
    ranked = []
    for hit in chunks:
        text = hit['quote'].casefold()
        literal = needle in text
        overlap = len(terms.intersection(re.findall(r'\w+', text))) / max(1, len(terms))
        score = (2 if literal else 0) + overlap + max(0, hit.get('similarity', 0))
        if literal:
            # Cite the actual match and one line of context on either side.
            line = text.count('\n', 0, text.index(needle))
            begin, stop = max(0, line - 1), line + needle.count('\n') + 2
            lines = hit['quote'].split('\n')[begin:stop]
            hit['start'] += begin
            hit.update(end=hit['start'] + len(lines) - 1, quote='\n'.join(lines))
        if score > 0: ranked.append(dict(hit, literal=literal, score=round(score, 6)))
    ranked.sort(key=lambda h: -h['score'])
    hits, stale = [], set()
    # Re-read after inference so an edit cannot silently produce a stale quotation.
    tracked = _tracked(root, dict(truncated=False)) if ranked else None
    for hit in ranked:
        path = hit['path']
        if path in stale: continue
        if (tracked is None or path in tracked) and _matches(hit, _read(root, path)):
            hits.append(hit)
            if len(hits) == limit: break
        else: stale.add(path)
    stats['stale'] = len(stale)
    return hits


def _run(root, query, limit, model, peers, project):
    root = _root(root)
    if model is not None and (not isinstance(model, str) or not model or llmshare.clean(model, 200) != model
                              or any(c.isspace() for c in model)):
        raise ValueError('expected an embedding model ID')
    allowed = [] if peers is None else peers
    if not isinstance(allowed, list) or (allowed and not model): raise ValueError('peers require an embedding model and a list of names')
    if allowed:
        configured = links.configured()
        if any(not isinstance(n, str) or not n or ',' in n or n not in configured for n in allowed):
            raise ValueError('peers must be configured peer names')
    stats = dict(ok=True, mode='hybrid' if model else 'literal', files=0, skipped=0, truncated=False, embedded=0, reused=0, stale=0)
    deadline = time.monotonic() + BUILD_SECONDS
    chunks = _scan(root, stats)
    del stats['remaining']
    stats['chunks'] = len(chunks)
    if model: _semantic(root, chunks, query, model, allowed, project, stats, deadline)
    if query is not None: stats['hits'] = _hits(root, chunks, query, limit, stats)
    return stats


def index(root, model, *, peers=None, project=None):
    """Refresh the vector index of exactly this folder."""
    if not model: raise ValueError('indexing requires an embedding model ID')
    return _run(root, None, 0, model, peers, project)


def search(root, query, *, limit=5, model=None, peers=None, project=None):
    """Offline literal and term search, plus semantic similarity when explicitly given a model ID."""
    if not isinstance(query, str) or not query.strip() or len(query.encode()) > 512:
        raise ValueError('query must be nonempty and at most 512 UTF-8 bytes')
    if type(limit) is not int or not 1 <= limit <= 20: raise ValueError('limit must be an integer from 1 to 20')
    return _run(root, query, limit, model, peers, project)
