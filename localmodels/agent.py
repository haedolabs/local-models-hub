"""agent - local agents: one well-defined job on the model loaded in LM Studio, with tools that only read, through the hub.

A project gives the engine a job, the tools the agent may use and the folder its logs go to; the engine runs the
conversation (tool calls, context trimming, an answer as JSON matched to a schema), sends every request through the hub,
and leaves one log per job (a batch: one folder, with plan.json, a .running file per job at work, one .json per job done,
and summary.json). Answers are leads that a script or a person checks, never verdicts; the agent never writes. The job
logs hold the prompt and the answer (they are the project's own record of the job); the hub's request records never do.

A job: {"label": "...", "prompt": "...", "schema": {JSON Schema} or null, "max_turns": 16, "max_tokens": 4000,
        "think": true, "think_schema": false, "retry_empty": 1, "nonempty": false, "wait_down": 3600,
        "system": "extra system text", plus whatever the project's own tools read}
Optional profile: lookup or extract defaults thinking off, check or judgment on, auto chooses conservatively. An explicit
think wins. With single_pass and a locally checkable schema the agent asks for JSON in the conversation itself. Tool
turns and reasoning stay free of the strict grammar. A rejected candidate is never evidence for its replacement.
Optional review: documentation, diff, impact, or tests. Reviews use only the job's existing evidence and read tools.
Only pinned durable extractions without tools may request reuse. A private digest points back to a committed result.
"think": false turns the model's thinking off for the whole job: measured on Qwen 3.6, 1.1 to 7 times faster and as right
on lookups and extraction, but it missed a wrong sum in 2 of 3 consistency checks that thinking caught every time. So off
for lookups and extraction, on (the default) for checks and judgment. The last step, the answer as JSON matched to the
schema, runs with thinking off whatever "think" says ("think_schema": true keeps it on): measured, thinking on with a
strict schema gave 9 empty answers out of 16, each in 1.5 s, and put the JSON inside the think block for the rest. An
answer that is empty anyway (every list empty) is asked for once more without the strict format (the schema in the prompt
only), and that answer stands: on real text the strict grammar lets the model close a list at its first token (21 of 32
empty at temperature 0.7, 17 of 32 at 0.3), while without the format 2 of 32 were empty, both rightly. A job whose answer
can never be empty says "nonempty": true and gets minItems: 1 on its lists from the first ask (0 of 32 empty, full
answers). A request that fails because the model is down or LM Studio is not answering is tried again with growing pauses
for up to "wait_down" seconds in all, so a crash in the night costs a job minutes, not its result.
A step cut off at max_tokens (finish_reason "length") is asked once more, from the start, with twice the room: nothing of
the first answer can be kept, so its tokens are spent for nothing. The process remembers it, and the steps of the same kind
that follow (same model, max_tokens, thinking, schema and tools) start with twice the room, never more. Measured on a batch
of support checks at max_tokens 2,500 with thinking on: 9 of its first 12 items were cut off at 2,499 tokens and asked
again, 39% of the tokens it was given.
"""
import concurrent.futures as cf, fnmatch, hashlib, http.client, json, math, os, re, socket, subprocess, sys, threading, time, urllib.error

from . import VERSION, llmshare, runs, sessions

RESULT_CAP, HISTORY_CAP = 8000, 80000                 # characters: one tool result, the whole conversation (~20k tokens)
MAX_TEXT_BYTES = 5_000_000
GREP_TIMEOUT = 20                                      # hard wall clock, enforced by a killable child process
CHARS_PER_TOKEN, CONTEXT_SHARE = 3.5, 0.8             # measured: about 3.6 characters a token (recalibrated from each
                                                      # answer's prompt_tokens); the conversation may use 80% of the loaded context
SAMPLING = dict(temperature=0.7, top_p=0.95, top_k=20, min_p=0)
THINK_OFF = {'reasoning_effort': 'none'}              # LM Studio gives Qwen 3.6 thinking on or off only: 'none' is off;
                                                      # 'low', 'medium' and 'high' all mean on, and 'off' is refused
RETRY_WAITS, WAIT_DOWN = (5, 15, 45, 120, 300), 3600  # pauses between tries when the model is down; the most a job waits in all
TRANSIENT = re.compile(r'crashed|no models? (?:are |is )?loaded|not loaded|model_not_found|unload|not answering|dropped the connection|cut the answer|'
                       r'bringing it back|reloading|no free .*slot|loading it again', re.I)
SYSTEM = ("You are a local helper on this Mac. You do one well-defined job with tools that only read, and report "
          "exactly what you found. Check with the tools; never guess. Give evidence as file paths with line numbers. You "
          "cannot change anything. Use plain words. If something is unclear or missing, say so plainly.")
SKIP = {'.git', '__pycache__', 'node_modules', '.venv', 'venv', 'envs', '.wrangler', '.next', 'dist', 'build'}
TEXT = ('.md', '.json', '.txt', '.py', '.sh', '.csv', '.yaml', '.yml', '.toml', '.log', '.js', '.ts', '.html', '.css', '.swift')
PROFILES = ('lookup', 'extract', 'check', 'judgment', 'auto')
STAGES = ('answer', 'format', 'repair')
REVIEW_TASKS = {
    'documentation': 'Compare documentation against the implementation. Identify stale examples, defaults, and omissions.',
    'diff': 'Review the supplied diff for regressions and missing tests. If no diff is available, say so.',
    'impact': 'Trace the impact of the proposed change through its callers, interfaces, and persisted data.',
    'tests': 'Compare the behavior in scope with existing tests. Identify uncovered cases and the assertions they need.',
}
REVIEWS = tuple(REVIEW_TASKS)
REVIEW_TURNS, REVIEW_CALLS, REVIEW_TOKENS = 8, 16, 4000


def validate_options(job):
    """Validate opt-in controls at submission and again when running a stored job."""
    if 'profile' in job and job['profile'] not in PROFILES:
        raise ValueError('profile must be one of ' + ', '.join(PROFILES))
    if 'review' in job and job['review'] not in REVIEWS:
        raise ValueError('review must be one of ' + ', '.join(REVIEWS))
    if job.get('review'):
        for key in ('max_turns', 'max_tokens'):
            if key in job and (type(job[key]) is not int or job[key] <= 0):
                raise ValueError(f'{key} must be a positive integer for reviews')
    if not isinstance(job.get('single_pass', False), bool):
        raise ValueError('single_pass must be a boolean')
    if job.get('single_pass') and not isinstance(job.get('schema'), (bool, dict)):
        raise ValueError('single_pass requires a schema')
    if job.get('single_pass') and unchecked(job['schema']) == 'invalid schema':
        raise ValueError('single_pass requires a valid JSON schema')
    if not isinstance(job.get('reuse', False), bool):
        raise ValueError('reuse must be a boolean')
    if job.get('reuse') and (job.get('profile') != 'extract' or not job.get('single_pass') or job.get('review')
                             or job.get('think', False) is not False or job.get('think_schema', False) is not False
                             or unchecked(job['schema']) is not None):
        raise ValueError('reuse requires a single-pass extract job with a locally checkable schema, thinking off, and no review')


def task_profile(job):
    """Resolve only explicit auto requests. An unfamiliar or mixed task keeps reasoning enabled."""
    profile = job.get('profile', 'judgment' if job.get('review') else None)
    if profile != 'auto': return profile
    prompt = job['prompt'].strip().lower()
    if job.get('review'): return 'judgment'
    if re.search(r'\b(check|verify|validate|compare|audit|reconcile|calculate|sum|consisten\w*)\b', prompt): return 'check'
    if re.search(r'\b(review|evaluate|assess|decide|explain|analy[sz]e|why|recommend|judge|infer|whether|should)\b', prompt):
        return 'judgment'
    if re.match(r'(please\s+)?(extract|transcribe|copy)\b', prompt): return 'extract'
    if re.match(r'(please\s+)?(find|locate|look up|list|where is|where are)\b', prompt): return 'lookup'
    return 'judgment'


# ---------------------------------------------------------------- the model, through the hub
def post(path, body, project, kind='batch', timeout=3600, headers=None):
    return llmshare.post(path, body, project, kind, timeout, headers)


def get(path, timeout=10):
    return llmshare.get(path, timeout)


def loaded_model(want=None, prefer=()):
    """-> (model info, None) or (None, why not). want: this model id, or the first loaded one (those in prefer first)."""
    try: d = get('/api/v0/models')
    except (OSError, ValueError):
        return None, ("LM Studio server unreachable: start it in LM Studio's Developer tab, or run ~/.lmstudio/bin/lms server start")
    ms = [m for m in d.get('data', []) if m.get('state') == 'loaded' and m.get('type') in ('llm', 'vlm') and (not want or m.get('id') == want)]
    prefer = list(prefer or [])
    ms.sort(key=lambda m: prefer.index(m['id']) if m['id'] in prefer else len(prefer))
    return (ms[0], None) if ms else (None, f'{want} is not loaded in LM Studio' if want else 'no model is loaded in LM Studio')


def context_of(model):
    """The loaded context of a model, in tokens (LM Studio's own figure), or None."""
    try:
        for m in get('/api/v0/models').get('data', []):
            if m.get('id') == model and m.get('state') == 'loaded': return m.get('loaded_context_length')
    except (OSError, ValueError): pass
    return None


def err_text(e):
    """An HTTPError's body, read once and kept on the error (a second read would find it gone)."""
    if not hasattr(e, '_text'):
        try: e._text = e.read().decode('utf-8', 'replace')[:400]
        except Exception: e._text = ''                   # not recorded: an error body that cannot be read is just empty
    return e._text


def paused_run(e):
    """Whether the hub answered that this request's run is paused (runs.pause): 503 starting "run paused"."""
    return isinstance(e, urllib.error.HTTPError) and e.code == 503 and runs.PAUSED in err_text(e)


def transient(e):
    """Whether a failed request is worth trying again (the model is down, the door or LM Studio is not answering) ->
    (yes/no, seconds to wait if the door said, words)."""
    if isinstance(e, urllib.error.HTTPError):
        body = err_text(e)
        ra = None
        try: ra = int(e.headers.get('Retry-After')) if e.headers and e.headers.get('Retry-After') else None
        except ValueError: pass
        if e.code in (429, 502, 503, 504): return True, ra, f'HTTP {e.code}: {body or e.reason}'
        if e.code in (400, 404) and TRANSIENT.search(body): return True, ra, f'HTTP {e.code}: {body}'
        return False, None, f'HTTP {e.code}: {body or e.reason}'
    if isinstance(e, (urllib.error.URLError, ConnectionError, TimeoutError, socket.timeout, http.client.HTTPException)): return True, None, f'{type(e).__name__}: {e}'
    return False, None, f'{type(e).__name__}: {e}'


# ---------------------------------------------------------------- tools that only read files
class Files:
    """read_file, list_files and grep inside these folders and nowhere else. where: the folders, in words, for errors."""
    def __init__(self, roots, base=None, where='the project', skip=SKIP, text=TEXT):
        self.roots = [os.path.realpath(os.path.expanduser(r)) for r in roots]
        self.base, self.where, self.skip, self.text = os.path.realpath(base or self.roots[0]), where, set(skip), tuple(text)

    def rel(self, p):
        return os.path.relpath(p, self.base) if p == self.base or p.startswith(self.base + os.sep) else '~/' + os.path.relpath(p, os.path.expanduser('~'))

    def safe(self, path):
        p = os.path.realpath(os.path.join(self.base, os.path.expanduser(str(path or '.'))))
        return p if any(p == r or p.startswith(r + os.sep) for r in self.roots) else None

    @staticmethod
    def is_text(p):
        try: return os.path.getsize(p) <= MAX_TEXT_BYTES and b'\0' not in open(p, 'rb').read(2048)
        except OSError: return False

    def read_file(self, path, start=1, lines=200):
        p = self.safe(path)
        if not p or not os.path.isfile(p): return dict(ok=False, error=f'no file {path!r} inside {self.where}')
        if not self.is_text(p): return dict(ok=False, error=f'{path!r} is not a text file')
        rows = open(p, errors='replace').read().split('\n')
        start, n = max(1, int(start or 1)), max(1, min(int(lines or 200), 400))
        chunk = rows[start - 1:start - 1 + n]
        out = dict(ok=True, path=self.rel(p), lines=f'{start}-{start + len(chunk) - 1} of {len(rows)}',
                   text='\n'.join(f'{start + i}: {l}' for i, l in enumerate(chunk)))
        if start - 1 + n < len(rows): out['next'] = f'start={start + n}'
        return out

    def list_files(self, path='.', pattern='*'):
        p = self.safe(path)
        if not p or not os.path.isdir(p): return dict(ok=False, error=f'no folder {path!r} inside {self.where}')
        names = sorted(n for n in os.listdir(p) if fnmatch.fnmatch(n, pattern or '*') and not n.startswith('.'))
        rows = [n + ('/' if os.path.isdir(os.path.join(p, n)) else '') for n in names]
        return dict(ok=True, path=self.rel(p), count=len(rows), files=rows[:200] + (['...'] if len(rows) > 200 else []))

    def grep(self, pattern, path='.', limit=40):
        p = self.safe(path)
        if not p or not os.path.exists(p): return dict(ok=False, error=f'no file or folder {path!r} inside {self.where}')
        if len(pattern or '') > 200 or re.search(r'\([^()]*[+*}][^()]*\)\s*[+*{]', pattern or ''):
            return dict(ok=False, error='this pattern can run for hours (a repeated group that itself repeats, or 200+ characters): simplify it')
        try: re.compile(pattern, re.I)
        except re.error as e: return dict(ok=False, error=f'bad pattern: {e}')
        # Python's re can spend unbounded time inside one backtracking search, so a timer around that call is not enough.
        # The existing traversal runs unchanged in a child which subprocess.run kills and reaps at the hard deadline.
        spec = dict(roots=self.roots, base=self.base, where=self.where, skip=sorted(self.skip), text=list(self.text), pattern=pattern, path=path, limit=limit)
        try:
            package_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            r = subprocess.run([sys.executable, '-m', 'localmodels.agent'], cwd=package_root,
                               input=json.dumps(spec), capture_output=True, text=True, timeout=GREP_TIMEOUT)
            if r.returncode: return dict(ok=False, error=f'search worker exited {r.returncode}: {r.stderr.strip()[-200:]}')
            return json.loads(r.stdout)
        except subprocess.TimeoutExpired:
            return dict(ok=True, hits=[], more=f'stopped after {GREP_TIMEOUT} s: narrow the path or the pattern')
        except (OSError, ValueError) as e:
            return dict(ok=False, error=f'could not run the search worker: {type(e).__name__}: {e}')

    def _grep_direct(self, pattern, path='.', limit=40):
        """The search itself, called only in the killable child created by grep()."""
        p = self.safe(path)
        if not p or not os.path.exists(p): return dict(ok=False, error=f'no file or folder {path!r} inside {self.where}')
        try: rx = re.compile(pattern, re.I)
        except re.error as e: return dict(ok=False, error=f'bad pattern: {e}')
        files = [p] if os.path.isfile(p) else []
        for d, ds, fs in os.walk(p) if os.path.isdir(p) else ():
            ds[:] = sorted(x for x in ds if x not in self.skip and not x.startswith('.') and not x.endswith('.logicx') and not os.path.islink(os.path.join(d, x)))
            files += [os.path.join(d, f) for f in sorted(fs) if f.endswith(self.text) and not os.path.islink(os.path.join(d, f))]
        hits, cap = [], max(1, min(int(limit or 40), 100))
        for f in files:
            if not self.is_text(f): continue
            for i, line in enumerate(open(f, errors='replace'), 1):
                if rx.search(line[:1000]):
                    hits.append(f'{self.rel(f)}:{i}: {line.strip()[:200]}')
                    if len(hits) >= cap: return dict(ok=True, hits=hits, more='stopped at max: narrow the pattern or the path')
        return dict(ok=True, hits=hits)

    def defs(self):
        o = lambda props, req=(): {'type': 'object', 'properties': props, 'required': list(req)}
        return [
            {'name': 'read_file', 'description': f'Read lines of a text file in {self.where}, numbered. start is the first line '
             '(default 1), lines how many (default 200, at most 400).',
             'inputSchema': o({'path': {'type': 'string'}, 'start': {'type': 'integer'}, 'lines': {'type': 'integer'}}, ['path'])},
            {'name': 'list_files', 'description': f'List a folder in {self.where} (folders end in /); pattern like "*.md".',
             'inputSchema': o({'path': {'type': 'string'}, 'pattern': {'type': 'string'}})},
            {'name': 'grep', 'description': 'Find lines matching a regular expression (case does not matter) in a text file or a '
             'folder of them: "file:line: text".', 'inputSchema': o({'pattern': {'type': 'string'}, 'path': {'type': 'string'},
             'max': {'type': 'integer'}}, ['pattern'])}]

    def call(self, name, a):
        pick = lambda *ks: {k: a[k] for k in ks if k in a}
        if name == 'read_file': return self.read_file(**pick('path', 'start', 'lines'))
        if name == 'list_files': return self.list_files(**pick('path', 'pattern'))
        if name == 'grep': return self.grep(a.get('pattern', ''), a.get('path', '.'), a.get('max', 40))
        return dict(ok=False, error=f'{name} is not a file tool')


def openai_tools(defs):
    return [{'type': 'function', 'function': {'name': t['name'], 'description': t['description'], 'parameters': t['inputSchema']}}
            for t in defs]


# ---------------------------------------------------------------- answers that come back wrong-shaped
TEXT_CALL = re.compile(r'^\s*(?:<\|python_tag\|>)?\s*(?:```(?:json)?\s*)?\{\s*"(?:type|name)"\s*:')


def text_calls(text):
    """Tool calls a model wrote as text: Llama 3.x writes {"type": "function", "name": ..., "parameters": {...}}, and
    LM Studio's MLX engine passes that through as the answer. -> (calls in the OpenAI shape, cut_off): cut_off is
    True when the text starts like a call but does not parse, so the agent can be asked to send it again."""
    s = (text or '').strip()
    if not TEXT_CALL.match(s): return [], False
    s = re.sub(r'^<\|python_tag\|>\s*', '', s)
    s = re.sub(r'^```(?:json)?\s*|\s*```$', '', s).strip()
    calls, dec, i = [], json.JSONDecoder(), 0
    while i < len(s):
        while i < len(s) and s[i] in ' \t\r\n;,': i += 1
        if i >= len(s): break
        try: o, i = dec.raw_decode(s, i)
        except ValueError: return (calls, False) if calls else ([], True)
        if not (isinstance(o, dict) and isinstance(o.get('name'), str) and ('parameters' in o or 'arguments' in o)):
            return (calls, False) if calls else ([], False)     # JSON, but an answer, not a call
        args = o.get('parameters', o.get('arguments'))
        if isinstance(args, str):
            try: args = json.loads(args)
            except ValueError: args = {}
        calls.append({'id': f'text-call-{len(calls) + 1}', 'type': 'function',
                      'function': {'name': o['name'], 'arguments': json.dumps(args if isinstance(args, dict) else {})}})
    return calls, False


def answer(m):
    return re.sub(r'<think>.*?</think>', '', m.get('content') or '', flags=re.S).strip()


def json_from(text, kind=None, missing=None):
    """The JSON in a model's answer: the whole text (a code fence stripped), else the first object or list in it that
    parses, so words before or after it do no harm. kind ('object' or 'array', the schema's): only that kind."""
    t = re.sub(r'^\s*```(?:json)?\s*|\s*```\s*$', '', (text or '').strip())
    want = dict if kind == 'object' else list if kind == 'array' else (dict, list)
    try:
        v = json.loads(t)
        return v if kind not in ('object', 'array') or isinstance(v, want) else missing
    except ValueError: pass
    dec = json.JSONDecoder()
    for m in list(re.finditer(r'[\[{]', t))[:400]:
        try: v = dec.raw_decode(t, m.start())[0]
        except ValueError: continue
        if isinstance(v, want): return v
    return missing


def _invalid_number(token):
    raise ValueError(f'{token} is not a JSON number')


def _finite(token):
    value = float(token)
    if not math.isfinite(value): raise ValueError('JSON number out of range')
    return value


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs): raise ValueError('ambiguous JSON object')
    return obj


def reply_json(message, finish, kind=None, missing=None, *, prose=False):
    """Decode a whole structured answer; a bracket inside malformed JSON cannot start a second answer."""
    if finish not in (None, 'stop') or not isinstance(message, dict): return missing
    text = message.get('content')
    if text is None or (isinstance(text, str) and not text.strip()): text = message.get('reasoning_content')
    if not isinstance(text, str): return missing
    text = text.strip()
    if prose:
        fence = re.fullmatch(r'```(?:json)?\s*(.*?)\s*```', text, re.S)
        if fence: text = fence[1]
    decode = lambda s: json.loads(s, parse_constant=_invalid_number, parse_float=_finite, object_pairs_hook=_unique)
    try: value = decode(text)
    except (ValueError, RecursionError):
        first = re.search(r'[\[{]', text) if prose else None
        if not first or not first.start(): return missing
        try: value = decode(text[first.start():])
        except (ValueError, RecursionError): return missing
    if kind == 'object' and not isinstance(value, dict): return missing
    if kind == 'array' and not isinstance(value, list): return missing
    return value


def _is(v, kind):
    if kind == 'integer': return (isinstance(v, int) or isinstance(v, float) and v.is_integer()) and not isinstance(v, bool)
    if kind == 'number': return isinstance(v, (int, float)) and not isinstance(v, bool)
    t = {'object': dict, 'array': list, 'string': str, 'boolean': bool, 'null': type(None)}.get(kind)
    return isinstance(v, t) if t else False


_SCHEMA_KEYS = set('type required properties additionalProperties items enum const minItems maxItems minimum maximum '
                   'exclusiveMinimum exclusiveMaximum minLength maxLength title description default examples'.split())


def unchecked(schema):
    """First keyword the plain-JSON fallback cannot enforce, including in optional properties."""
    if isinstance(schema, bool): return None
    if not isinstance(schema, dict): return 'invalid schema'
    for key in schema:
        if key not in _SCHEMA_KEYS: return key
    props, required = schema.get('properties', {}), schema.get('required', [])
    if not isinstance(props, dict) or not isinstance(required, list) or not all(isinstance(k, str) for k in required):
        return 'invalid schema'
    if 'type' in schema:
        ty = schema['type']
        types = ty if isinstance(ty, list) else [ty]
        if not types or any(k not in ('array', 'boolean', 'integer', 'null', 'number', 'object', 'string') for k in types):
            return 'invalid schema'
    if 'enum' in schema and (not isinstance(schema['enum'], list) or not schema['enum']): return 'invalid schema'
    for key in ('minLength', 'maxLength', 'minItems', 'maxItems'):
        if key in schema and (type(schema[key]) is not int or schema[key] < 0): return 'invalid schema'
    for key in ('minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum'):
        if key in schema and not _is(schema[key], 'number'): return 'invalid schema'
    subs = list(props.values())
    subs.extend(schema[k] for k in ('items', 'additionalProperties') if k in schema)
    return next((why for sub in subs if (why := unchecked(sub)) is not None), None)


def _equal(a, b):
    """JSON equality: booleans are not numbers, including inside arrays and objects."""
    if isinstance(a, bool) != isinstance(b, bool): return False
    if isinstance(a, dict): return isinstance(b, dict) and a.keys() == b.keys() and all(_equal(v, b[k]) for k, v in a.items())
    if isinstance(a, list): return isinstance(b, list) and len(a) == len(b) and all(_equal(x, y) for x, y in zip(a, b))
    return a == b


def valid(obj, schema):
    """Check types, object fields, array items, enum/const, and numeric and length bounds recursively.
    Plain-JSON callers also check unchecked() before accepting an answer."""
    if not isinstance(schema, dict): return schema is True
    if 'enum' in schema and not any(_equal(obj, x) for x in schema['enum']): return False
    if 'const' in schema and not _equal(obj, schema['const']): return False
    ty = schema.get('type')
    if ty is not None and not any(_is(obj, k) for k in (ty if isinstance(ty, list) else [ty])): return False
    if isinstance(obj, dict):
        if not all(k in obj for k in schema.get('required') or []): return False
        props, extra = schema.get('properties') or {}, schema.get('additionalProperties', True)
        if not all(valid(v, props.get(k, extra)) for k, v in obj.items()): return False
    if isinstance(obj, list):
        if len(obj) < int(schema.get('minItems') or 0) or ('maxItems' in schema and len(obj) > int(schema['maxItems'])): return False
        if 'items' in schema and not all(valid(x, schema['items']) for x in obj): return False
    if _is(obj, 'number'):
        if not schema.get('minimum', obj) <= obj <= schema.get('maximum', obj): return False
        if 'exclusiveMinimum' in schema and obj <= schema['exclusiveMinimum']: return False
        if 'exclusiveMaximum' in schema and obj >= schema['exclusiveMaximum']: return False
    if isinstance(obj, str) and not schema.get('minLength', 0) <= len(obj) <= schema.get('maxLength', len(obj)): return False
    return True


def nonempty(schema):
    """The schema with minItems: 1 on its lists (the root, and each list among an object's properties): the strict JSON
    grammar can then no longer close a list at its first token."""
    s = json.loads(json.dumps(schema))
    if s.get('type') == 'array': s.setdefault('minItems', 1)
    for p in (s.get('properties') or {}).values():
        if isinstance(p, dict) and p.get('type') == 'array': p.setdefault('minItems', 1)
    return s


def empty(obj):
    """An answer with nothing in it (the model's whim on a strict schema: it opens and closes its thinking and lists
    nothing): a list with no items, an object whose lists are all empty (a count or a note beside them changes nothing),
    or an object with no list whose every value is empty."""
    if isinstance(obj, list): return not obj
    if isinstance(obj, dict) and obj:
        lists = [v for v in obj.values() if isinstance(v, list)]
        return all(not v for v in lists) if lists else all(v in ([], {}, None, '') for v in obj.values())
    return False


def strict_format(schema):
    return {'type': 'json_schema', 'json_schema': {'name': 'result', 'strict': True, 'schema': schema}}


def _complete(message, *, allow_omitted=False):
    """Older completions may omit finish_reason. An explicit null is an unfinished turn."""
    return (message.get('_finish', 'stop' if allow_omitted else None) == 'stop'
            and not message.get('tool_calls') and not message.get('refusal'))


def visible_json(message, missing, prose=False):
    """The single-pass contract excludes reasoning, refusals, and incomplete or intermediate tool turns."""
    if not _complete(message): return missing
    return reply_json({'content': message.get('content')}, 'stop', missing=missing, prose=prose)


def trim(msgs, cap=HISTORY_CAP):
    """Keep the conversation inside the model's context: the oldest tool results go first. -> how many were cut."""
    total, cut = sum(len(str(m.get('content') or '')) for m in msgs), 0
    for m in msgs:
        if total <= cap: break
        if m.get('role') == 'tool' and len(m['content']) > 200:
            total -= len(m['content']) - 50; m['content'] = '[an earlier tool result, trimmed to save room]'; cut += 1
    return cut


def label(s): return re.sub(r'[^A-Za-z0-9._-]+', '-', str(s or 'job'))[:80]


JOB_FILES = {'summary', 'plan', 'jobs', 'runner', 'run'}


def unique_labels(jobs):
    """The jobs' labels made safe and distinct (two jobs with the same label would overwrite each other's result)."""
    used = set(JOB_FILES)
    bases = [label(j.get('label')) for j in jobs]
    bases = [b + '-job' if b.lower() in used else b for b in bases]
    reserved = {b.lower() for b in bases}
    out, counts = [], {}
    for j, base in zip(jobs, bases):
        key, name = base.lower(), base
        if key in used:
            n = counts.get(key, 1)
            while True:
                n += 1
                suffix = f'-{n}'
                name = base[:80-len(suffix)] + suffix
                if name.lower() not in used and name.lower() not in reserved: break
            counts[key] = n
        used.add(name.lower())
        out.append(dict(j, label=name))
    return out


def step_words(fn, a):
    """Shared telemetry without file names, paths, search text, or other project content; details stay in the private job log."""
    if fn == 'read_file':
        start = a.get('start')
        if type(start) is int and 1 <= start <= MAX_TEXT_BYTES + 1: return f'reading a project file from line {start}'
        return 'reading a project file'
    if fn == 'grep': return 'searching the project'
    if fn == 'list_files': return 'listing a project folder'
    return 'using a tool'


# ---------------------------------------------------------------- the room a step needs
_room, _room_lock = {}, threading.Lock()          # a kind of step -> the max_tokens such steps start with, in this process


def room(kind, n):
    """The max_tokens a step of this kind starts with: its job's own n, or twice n once a step of its kind in this process
    was cut off at n (module docstring). None isolates a deterministic job from this process's history."""
    if kind is None: return n
    with _room_lock: return _room.get(kind, n)


def roomier(kind, n):
    """A step of this kind was cut off at its job's max_tokens n: the ones that follow start with twice n."""
    if kind is None: return
    with _room_lock: _room[kind] = max(_room.get(kind, n), 2 * n)


# ---------------------------------------------------------------- one agent
class Deferred(Exception):
    """The durable runner should keep this item pending until the service can take it."""
    def __init__(self, reason, seconds):
        super().__init__(reason)
        self.seconds = max(1, seconds)


def run_job(job, model, defs, call, project, log_dir=None, logs=None, extra=None, system=SYSTEM, words=step_words, kind='batch', headers=None,
            transport=None, context=None, persist=True, learn_room=True):
    """One job, start to answer. defs(job) -> the tools it may use (MCP-style dicts); call(name, args, job) -> a result.
    headers: more for the hub on each request (a dict, or a function returning one, read at each request): the run and
    phase it belongs to, e.g. agent.phase_headers(run, phase, total, done).
    -> {label, ok, model, answer, result, seconds, turns, calls, usage, log}."""
    t0, lab = time.time(), label(job.get('label'))
    mark = os.path.join(log_dir, lab + '.running') if log_dir else None   # the dash shows jobs in progress
    now_step = ['starting']

    def step(w):
        now_step[0] = w
        if mark:
            try: open(mark, 'w').write(json.dumps(dict(since=t0, step=w, at=time.time(), pid=os.getpid())))
            except OSError: pass
    step('starting')
    tools = openai_tools(defs(job))
    msgs = [{'role': 'system', 'content': system + ('\n' + job['system'] if job.get('system') else '')},
            {'role': 'user', 'content': job['prompt']}]
    calls, usage, final, turns = [], dict(prompt=0, completion=0, reasoning=0, peak_prompt=0, trimmed=0, retries=0, empty=0), '', 0
    ctx = context or context_of(model) or 32768
    cpt = [CHARS_PER_TOKEN]
    cap = lambda: int(ctx * cpt[0] * CONTEXT_SHARE)
    n_out = int(job.get('max_tokens') or 4000)
    shape = (hashlib.sha256(json.dumps(job.get('schema'), sort_keys=True, default=str).encode()).hexdigest()[:16] if job.get('schema') is not None else None,
             tuple(sorted(t['function']['name'] for t in tools)))
    kind_of = lambda where, think: (model, where, n_out, bool(think), shape) if learn_room else None
    usage.update(requests=0, answer=0, format=0, repair=0, single_pass=0, fallback=0, verified=0, reused=0)

    def ask(body, think=None, stage='answer'):
        req = dict(model=model, **SAMPLING)
        req.update(body)
        req.update(extra or {})                           # the project's own fields win, except that thinking off is off
        if (not thinking and think is None) or think is False: req.update(THINK_OFF)
        if review: req['max_tokens'] = body['max_tokens']
        t_first, k = time.time(), 0
        wait_down = WAIT_DOWN if job.get('wait_down') is None else float(job['wait_down'])
        while True:
            more = (headers() if callable(headers) else headers) or {}
            metadata = {**more, 'X-Step': f'{lab}: {now_step[0]}'[:120], 'X-Hub-Stage': stage}
            if profile: metadata['X-Hub-Profile'] = profile
            usage[stage] += 1
            usage['requests'] += 1
            try: r = (transport or post)('/v1/chat/completions', req, project, kind, headers=metadata); break
            except Deferred: raise
            except Exception as e:                       # not recorded: a failed request is retried or raised to the job, whose log holds it
                again, pause, _ = transient(e)
                held = paused_run(e)                     # its run paused at the hub: it waits as long as the pause lasts
                if held: t_first = time.time()
                if not again or (not held and time.time() - t_first >= wait_down): raise   # after a pause, wait_down starts afresh
                pause = pause or RETRY_WAITS[min(k, len(RETRY_WAITS) - 1)]; k += 1
                usage['retries'] += 1
                status = f'HTTP {e.code}' if isinstance(e, urllib.error.HTTPError) else 'connection failed'
                step(f'run paused at the hub: asking again in {pause} s' if held else f'{status}: retry {k} in {pause} s')
                time.sleep(pause)
        u = r.get('usage') or {}
        usage['prompt'] += u.get('prompt_tokens') or 0; usage['completion'] += u.get('completion_tokens') or 0
        usage['reasoning'] += (u.get('completion_tokens_details') or {}).get('reasoning_tokens') or 0
        usage['peak_prompt'] = max(usage['peak_prompt'], u.get('prompt_tokens') or 0)   # the biggest request, against the context
        chars = sum(len(str(m.get('content') or '')) for m in body.get('messages', []))
        if (u.get('prompt_tokens') or 0) > 500 and chars: cpt[0] = max(1.5, min(5.0, chars / u['prompt_tokens']))   # this model's own ratio
        c = (r.get('choices') or [{}])[0]
        if not isinstance(c, dict) or not isinstance(c.get('message'), dict): return {}
        m = dict(c['message'])
        if 'finish_reason' in c: m['_finish'] = c['finish_reason']
        else: m.pop('_finish', None)
        return m

    def turn(body, stage='answer'):
        """Ask for the final shape without constraining tool calls or the model's reasoning."""
        nonlocal direct, rejected_format
        if not direct: return ask(body, stage=stage)
        candidate = dict(body, messages=[msgs[0], dict(msgs[1], content=msgs[1]['content'] + instruction)] + msgs[2:])
        if not thinking and not tools: candidate['response_format'] = strict_format(schema)
        try: return ask(candidate, stage=stage)
        except urllib.error.HTTPError as e:
            if 'response_format' not in candidate or e.code not in (400, 422, 501): raise
            if not re.search(r'format|schema|grammar|structured output', err_text(e), re.I): raise
            # The server declined the grammar. Return to the original prompt and locally validate plain JSON.
            direct, rejected_format = False, True
            usage['fallback'] = 1
            return ask(body, stage='repair')

    out = dict(label=lab, ok=False, model=model)
    try:
        validate_options(job)
        if job.get('reuse'): raise ValueError('reuse requires a pinned durable batch with read_files=false')
        profile, review = task_profile(job), job.get('review')
        if profile: out['profile'] = profile
        thinking = job.get('think', profile not in ('lookup', 'extract')) is not False
        usage['think'] = int(thinking)
        max_turns = int(job.get('max_turns') or 16)
        if review:
            msgs[0]['content'] += '\n' + REVIEW_TASKS[review] + ' Cite evidence for each finding and identify gaps in the available evidence.'
            max_turns, n_out = min(max_turns, REVIEW_TURNS), min(n_out, REVIEW_TOKENS)
        schema = job.get('schema')
        if job.get('nonempty') and isinstance(schema, dict): schema = nonempty(schema)
        direct, rejected_format = bool(job.get('single_pass')), False
        if direct and unchecked(schema) is not None:
            direct = False
            usage['fallback'] = 1
        if direct:
            instruction = '\nGive the final answer as one JSON value matching this schema, and nothing else:\n' + json.dumps(schema)
        turn_kind = kind_of('structured' if direct else 'turn', thinking)
        for turns in range(1, max_turns + 1):
            usage['trimmed'] += trim(msgs, cap())
            step(f'thinking (step {turns})')
            start = room(turn_kind, n_out)                   # its own cap, or twice it once a step of its kind was cut off
            if start != n_out: usage['room'] = start
            body = dict(messages=msgs, max_tokens=start)
            if tools: body['tools'] = tools
            m = turn(body)
            if m.get('_finish') == 'length' and start == n_out and not usage.get('cut'):
                roomier(turn_kind, n_out); usage['cut'] = 1; body['max_tokens'] = 2 * n_out; m = turn(body, 'repair')
            if m.get('_finish') == 'length':
                final = answer(m)
                break
            tcs = m.get('tool_calls') or []
            if direct and not tools and tcs: break          # unsolicited tool calls cannot be structured answers
            if direct and not isinstance(m.get('content'), str): m['content'] = ''
            if not tcs and tools:                            # a call written as text (Llama 3.x in LM Studio's MLX engine)
                tcs, cut = text_calls(m.get('content'))
                if tcs and direct and isinstance(schema, dict) and 'name' in schema.get('required', []):
                    # A user may be extracting the calls themselves. Explicit tool_calls remain unambiguous.
                    obj = visible_json(m, None)
                    if isinstance(obj, dict) and valid(obj, schema): tcs = []
                if tcs: m['content'] = ''; usage['text_calls'] = usage.get('text_calls', 0) + len(tcs)
                elif cut and usage.get('cut_calls', 0) < 2:
                    usage['cut_calls'] = usage.get('cut_calls', 0) + 1
                    msgs += [{'role': 'assistant', 'content': m.get('content') or ''},
                             {'role': 'user', 'content': 'That tool call came through cut off. Send it again, whole.'}]
                    continue
            msgs.append(dict({'role': 'assistant', 'content': m.get('content') or ''}, **({'tool_calls': tcs} if tcs else {})))
            if not tcs: final = answer(m); break
            if review and len(calls) + len(tcs) > REVIEW_CALLS:
                raise ValueError(f'a review permits at most {REVIEW_CALLS} tool calls')
            for tc in tcs:
                fn, raw = tc['function']['name'], tc['function'].get('arguments') or '{}'
                try: a = json.loads(raw) if isinstance(raw, str) else (raw or {})
                except ValueError: a = {}
                a = a if isinstance(a, dict) else {}
                step(words(fn, a))
                names = {d['name'] for d in defs(job)}
                try: res = call(fn, a, job) if fn in names else dict(ok=False, error=f'{fn} is not one of your tools: {", ".join(sorted(names))}')
                except Exception as e: res = dict(ok=False, error=f'{type(e).__name__}: {e}')   # not recorded: a tool's error is its result, for the model
                text = json.dumps(res, default=str)
                if len(text) > RESULT_CAP: text = text[:RESULT_CAP] + ' ... [cut: ask for less, e.g. one section or fewer lines]'
                calls.append(dict(tool=fn, args=a, chars=len(text)))
                msgs.append({'role': 'tool', 'tool_call_id': tc.get('id') or '', 'content': text})
        else:
            msgs.append({'role': 'user', 'content': 'That was the last tool turn. Give your final answer now, from what you found.'})
            usage['trimmed'] += trim(msgs, cap())
            start = room(turn_kind, n_out)
            if start != n_out: usage['room'] = start
            m = turn(dict(messages=msgs, max_tokens=start))
            if m.get('_finish') == 'length' and start == n_out and not usage.get('cut'):
                roomier(turn_kind, n_out); usage['cut'] = 1; m = turn(dict(messages=msgs, max_tokens=2 * n_out), 'repair')
            final = answer(m)
            msgs.append({'role': 'assistant', 'content': final})
        if not direct and not _complete(m, allow_omitted=True):
            if final: out['partial_answer'] = final
            if m.get('_finish') == 'length':
                out['cut'] = True
                raise ValueError('answer reached its output token limit')
            raise ValueError('model returned no complete final answer')
        missing = object()                                 # JSON null is a result; a parse failure is not
        result = missing
        retry_empty = False
        if direct:
            # Trust only the entire visible answer. Never salvage a nested value or an intermediate thought.
            obj = visible_json(m, missing)
            if obj is not missing and valid(obj, schema):
                retry_empty = empty(obj) or obj == {} or isinstance(obj, str) and not obj.strip()
                if not retry_empty: result = obj
            if result is missing:
                usage['fallback'] = 1
                if retry_empty: usage['empty'] += 1
                else: usage['invalid'] = 1
                if msgs[-1]['role'] == 'assistant': msgs.pop()
                final = ''
            else:
                usage['single_pass'] = usage['verified'] = 1
                final = m['content'].strip()
        if schema is not None and result is missing:
            step('writing its answer')
            if direct:
                prompt = 'Review the evidence again and list every applicable item.' if retry_empty else 'Answer the original request.'
                prompt += instruction
            else:
                prompt = 'Now give that answer as one JSON object matching this schema, and nothing else:\n' + json.dumps(schema)
            if msgs[-1]['role'] == 'user':
                ask_json = msgs[:-1] + [dict(msgs[-1], content=msgs[-1]['content'] + '\n' + prompt)]
            else:
                ask_json = msgs + [{'role': 'user', 'content': prompt}]
            think = thinking if direct else bool(job.get('think_schema'))
            answer_kind = kind_of('answer', think)
            modes = ['plain'] if retry_empty or rejected_format or (direct and thinking) else ['schema', 'plain']
            tokens, empties = room(answer_kind, n_out), int(retry_empty)
            grown = tokens != n_out                                      # it starts with the room the last of its kind needed
            if grown: usage['answer_room'] = tokens
            last_err, strict, kept = None, True, missing
            usage['trimmed'] += trim(ask_json, cap())
            while modes and len(ask_json) < len(msgs) + 8:
                mode = modes[0]
                body = dict(messages=ask_json, max_tokens=tokens)
                if mode == 'schema' and strict: body['response_format'] = strict_format(schema)
                else:
                    unsupported = unchecked(schema)
                    if unsupported is not None:
                        if kept is not missing: result = kept; break
                        raise ValueError(f'plain JSON cannot validate the schema keyword {unsupported!r}')
                stage = 'repair' if direct or rejected_format or usage['format'] else 'format'
                try: m = ask(body, think=think, stage=stage)
                except urllib.error.HTTPError as e:
                    last_err = (e.code, err_text(e)); modes.pop(0); continue
                root_type = schema.get('type') if isinstance(schema, dict) else None
                plain = 'response_format' not in body
                if job.get('single_pass'): obj = visible_json(m, missing, prose=plain)
                elif _complete(m, allow_omitted=True): obj = reply_json(m, m.get('_finish'), root_type, missing, prose=plain)
                else: obj = missing
                if obj is missing and m.get('_finish') == 'length' and not grown:             # cut off: once more with room,
                    roomier(answer_kind, n_out)                                               # and the next of its kind starts there
                    grown, tokens = True, 2 * n_out; usage['cut'] = usage.get('cut', 0) + 1; continue
                if obj is not missing and valid(obj, schema):
                    if empty(obj) and empties < int(job.get('retry_empty', 1)):
                        empties += 1; usage['empty'] += 1; kept, strict = obj, False         # once more without the grammar: that answer stands
                        ask_json = ask_json + [{'role': 'assistant', 'content': json.dumps(obj)},
                                               {'role': 'user', 'content': 'That answer lists nothing. Look again at what you found and list every item, as the schema asks.'}]
                        continue
                    result = obj; break
                if obj is not missing: usage['invalid'] = usage.get('invalid', 0) + 1        # JSON, but not the schema's shape
                if kept is not missing: result = kept; break                                  # the plain ask gave nothing usable: the empty answer stands
                modes.pop(0)
            if result is missing and last_err:
                code_, body_ = last_err
                big = re.search(r'context|token|length|exceed', body_, re.I) or usage['peak_prompt'] > 0.8 * ctx
                out['error'] = (f"the conversation outgrew the model's {ctx:,}-token context (load it with more, or ask for less): {body_}" if big
                                else f'HTTP {code_} from LM Studio on the answer as JSON: {body_}')
            elif result is missing: out['error'] = 'incomplete or invalid structured answer'
            if result is not missing:
                if unchecked(schema) is None: usage['verified'] = 1
                if direct: final = json.dumps(result, ensure_ascii=False)
        if schema is not None and result is missing:
            final = ''
            if m.get('_finish') == 'length':
                out['cut'] = True
                partial = answer(m)
                if partial: out['partial_answer'] = partial
        out.update(ok=bool(final) if schema is None else result is not missing, answer=final, result=None if result is missing else result)
    except Deferred: raise
    except urllib.error.HTTPError as e:
        body = err_text(e)
        big = re.search(r'context|token|length|exceed', body, re.I) or usage['peak_prompt'] > 0.8 * ctx
        out['error'] = (f"the conversation outgrew the model's {ctx:,}-token context (load it with more, or ask for less): {body}" if big
                        else f'HTTP {e.code} from LM Studio: {body or e.reason}')
    except (urllib.error.URLError, OSError, KeyError, IndexError, ValueError, TypeError) as e:
        out['error'] = f'{type(e).__name__}: {e}'
    except Exception as e:                                # never a job that takes the batch down with it (not recorded: the job's own log holds it)
        out['error'] = f'{type(e).__name__}: {e}'
    usage['context'] = ctx
    if usage['peak_prompt'] > 0.85 * ctx:
        out['context_warning'] = f"its biggest request used {usage['peak_prompt']:,} of {ctx:,} tokens: near the limit"
    out.update(seconds=round(time.time() - t0, 1), turns=turns, calls=calls, usage=usage)
    if not persist: return out                             # the durable batch commits this outcome with its item ID
    d = log_dir or logs or os.path.expanduser('~/Library/Logs/LocalModels/agents')
    try:
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, (lab if log_dir else f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}-{lab}") + '.json')
        with open(path, 'w') as f: json.dump(dict(out, job=job), f, indent=1, default=str)
        out['log'] = path
    except OSError as e: out['log'] = None; out.setdefault('error', f'could not write the log: {e}')
    if mark and os.path.exists(mark):
        try: os.remove(mark)
        except OSError: pass
    return out


def run_pinned_job(task, spec, *, transport, headers):
    """Reuse only an exact, deterministic, tool-free extraction. Never store another copy of the result.

    The bounded private index is a hint. A slot collision, interrupted commit, deleted job, or damaged
    reference costs a new request. Only a validated, committed outcome in this same namespace can hit.
    """
    import sqlite3
    import tempfile
    from . import batches, mcp_server

    validate_options(task)
    if not task.get('reuse') or spec['read_files'] or not spec.get('pin'):
        raise ValueError('reuse requires a pinned durable batch with read_files=false')
    current = batches.locate(mcp_server.AGENTS, spec['job'])
    if not current: raise ValueError('missing private batch directory')
    folder = os.path.dirname(current)
    options = {k: task[k] for k in sorted(task) if k not in ('label', 'custom_id', 'reuse')}
    scope = [spec.get(k) for k in ('project_root', 'checkout', 'root', 'project', 'model', 'pin', 'context', 'peers')]
    sampling = dict(SAMPLING, temperature=0, seed=0)
    def digest(value):
        return hashlib.sha256(json.dumps(value, allow_nan=False, separators=(',', ':')).encode()).hexdigest()
    key = digest([VERSION, SYSTEM, sampling, folder, scope, options])
    path = os.path.join(folder, '.reuse-' + key[:3])       # at most 4096 pointers per project
    schema = task['schema']
    if task.get('nonempty') and isinstance(schema, dict): schema = nonempty(schema)
    try:
        ref = batches._private_json(path)
        if isinstance(ref, dict) and ref.get('key') == key and type(ref.get('seq')) is int and 0 < ref['seq'] < 2**63:
            source = batches.locate(mcp_server.AGENTS, ref.get('job'))
            if source and os.path.dirname(source) == folder:
                with batches.database(source) as db:
                    record = db.execute('SELECT result FROM item WHERE seq=? AND ok=1', (ref['seq'],)).fetchone()
                row = json.loads(record[0]) if record else {}
                if not isinstance(row, dict): raise ValueError('invalid private result')
                value = row.get('result')
                counters = row.get('usage')
                if (isinstance(counters, dict) and counters.get('single_pass') == counters.get('verified') == 1
                        and row.get('ok') and 'result' in row
                        and ref.get('proof') == digest([key, ref['job'], ref['seq'], value]) and valid(value, schema)):
                    usage = dict(requests=0, answer=0, format=0, repair=0, single_pass=0, fallback=0, verified=1,
                                 reused=1, prompt=0, completion=0, reasoning=0, peak_prompt=0, think=0,
                                 trimmed=0, retries=0, empty=0, context=spec['context'])
                    return dict(ok=True, label=task['label'], profile='extract', model=spec['model'], result=value,
                                answer=json.dumps(value), seconds=0, turns=0, calls=[], usage=usage)
    except (OSError, ValueError, TypeError, sqlite3.Error, RecursionError):
        pass                                              # Pruned or corrupt reference. Run normally.
    result = run_job(options, spec['model'], lambda j: [], None, spec['project'], extra=sampling, headers=headers,
                     transport=transport, context=spec['context'], persist=False, learn_room=False)
    result['label'] = task['label']
    if result['ok'] and result['usage']['single_pass'] and result['usage']['requests'] == 1:
        try:
            # Only the private batch owns custom IDs. A pointer may remain after that batch is pruned.
            with batches.database(current) as db:
                item = db.execute('SELECT seq FROM item WHERE id=?', (task.get('custom_id', task['label']),)).fetchone()
            if item is None: return result
            ref = dict(key=key, job=spec['job'], seq=item[0], proof=digest([key, spec['job'], item[0], result['result']]))
            with tempfile.NamedTemporaryFile(mode='w', dir=folder, delete=False) as f:
                json.dump(ref, f)
            os.replace(f.name, path)
        except (OSError, ValueError, sqlite3.Error):
            result['usage']['reuse_index_error'] = 1
    return result


def phase_headers(run, phase, total=None, done=None, run_id=None):
    """The headers that put a request in a run's phase (X-Run, X-Phase, X-Phase-Total, X-Phase-Done), for run_job's headers."""
    h = {'X-Run': str(run)[:80], 'X-Phase': str(phase)[:60]}
    if run_id: h['X-Run-ID'] = run_id
    if total is not None: h['X-Phase-Total'] = str(int(total))
    if done is not None: h['X-Phase-Done'] = str(int(done))
    return h


def plan_run(run, phases, project, end=False, run_id=None):
    """Declare a run's phases to the hub, in order: [{"name", "items", "approx"}] (POST /hub/runs); again to update them,
    end=True when the run is over. -> the hub's answer, or None when the hub does not answer."""
    body = dict(run=run, phases=phases, project=project, end=end)
    if run_id: body['run_id'] = run_id
    return llmshare.hub_post('/hub/runs', body)


def new_dir(logs, kind):
    """A fresh folder for a batch, never one another session is writing: the time, then -2, -3... if taken."""
    os.makedirs(logs, mode=0o700, exist_ok=True)
    base, n = os.path.join(logs, time.strftime('%Y%m%d-%H%M%S') + '-' + kind), 1
    while True:
        d = base if n == 1 else f'{base}-{n}'
        try: os.mkdir(d, mode=0o700); return d
        except FileExistsError: n += 1


def batch(jobs, model, defs, call, project, parallel=1, out_dir=None, logs=None, extra=None, quiet=False, system=SYSTEM,
          words=step_words, by=None, kind='batch', run=None, phase=None, labels_assigned=False):
    """Run jobs side by side (as many as LM Studio answers at once), holding a lease the dash reads its progress from.
    Asks the hub for fresh copies first (a copy far along its band is recycled before the work starts). run and phase:
    this batch is that phase of that run (its size declared to the hub, each request counted in it; plan_run declares
    the phases still to come). -> (summary, folder, results)."""
    logs = logs or os.path.expanduser('~/Library/Logs/LocalModels/agents')
    out_dir = out_dir or new_dir(logs, 'batch')
    os.makedirs(out_dir, exist_ok=True)
    if not labels_assigned: jobs = unique_labels(jobs)    # a detached runner already has the final labels in jobs.json
    source = sessions.source_of(**llmshare.me())
    json.dump(dict(model=model, parallel=parallel, started=time.time(), jobs=[j['label'] for j in jobs], project=project, pid=os.getpid(),
                   by=by or sessions.SOURCES.get(source) or ('claude' if os.environ.get('CLAUDECODE') == '1' else 'you'), **({'run': run, 'phase': phase or 'all'} if run else {})),
              open(os.path.join(out_dir, 'plan.json'), 'w'))
    if kind == 'batch' and len(jobs) > 1: llmshare.hub_post('/hub/recycle', dict(model=model))
    t0, results = time.time(), []
    declared = plan_run(run, [dict(name=phase or 'all', items=len(jobs))], project) if run else None
    run_id = (declared or {}).get('run_id')
    finished, flock = [0], threading.Lock()             # counted in the worker, before it takes its next job: the
    more = (lambda: phase_headers(run, phase or 'all', len(jobs), finished[0], run_id)) if run else None
    try:
        with llmshare.lease(project, [model], kind, log_dir=out_dir), cf.ThreadPoolExecutor(max_workers=max(1, int(parallel))) as ex:
            def once_more(j):                                   # a local model sometimes ends with no answer: one retry
                try:
                    r = run_job(j, model, defs, call, project, out_dir, logs, extra, system, words, kind, more)
                    if not r['ok'] and not r.get('error'): r = run_job(j, model, defs, call, project, out_dir, logs, extra, system, words, kind, more); r['retried'] = True
                except Exception as e: r = dict(label=label(j.get('label')), ok=False, error=f'{type(e).__name__}: {e}', seconds=0, turns=0, calls=[], usage={})   # not recorded: the job's result
                with flock: finished[0] += 1
                return r
            for f in cf.as_completed([ex.submit(once_more, j) for j in jobs]):
                r = f.result(); results.append(r)
                if not quiet:
                    u = r.get('usage') or {}
                    print(f"  {'ok  ' if r['ok'] else 'FAIL'} {r['label']:<44} {r.get('seconds', 0):>7} s  {r.get('turns', 0):>2} turns  "
                          f"{len(r.get('calls', [])):>2} tool calls  biggest {u.get('peak_prompt', 0):,} of {u.get('context', 0):,} tokens"
                          + (f", {u['trimmed']} trimmed" if u.get('trimmed') else '') + (f", {u['retries']} retries" if u.get('retries') else '')
                          + (f", {u['empty']} empty answer{'s' if u['empty'] != 1 else ''}" if u.get('empty') else '')
                          + (f"  {r['error']}" if r.get('error') else '') + (f"  ({r['context_warning']})" if r.get('context_warning') else ''), flush=True)
    finally:
        tok = {k: sum((r.get('usage') or {}).get(k, 0) for r in results) for k in ('prompt', 'completion', 'reasoning', 'retries', 'empty')}
        summary = dict(model=model, jobs=len(jobs), ok=sum(r['ok'] for r in results), done=len(results), seconds=round(time.time() - t0, 1),
                       parallel=parallel, tokens=tok, results=[{k: r.get(k) for k in ('label', 'ok', 'seconds', 'turns', 'error')} for r in results])
        try: json.dump(summary, open(os.path.join(out_dir, 'summary.json'), 'w'), indent=1)
        except OSError: pass
    return summary, out_dir, results


def _grep_child():
    """Isolated entry point for Files.grep's hard-timeout worker; one JSON specification and one JSON result on stdout."""
    spec = json.load(sys.stdin)
    files = Files(spec['roots'], base=spec['base'], where=spec.get('where') or 'the project', skip=set(spec.get('skip') or SKIP),
                  text=tuple(spec.get('text') or TEXT))
    out = files._grep_direct(spec['pattern'], spec.get('path') or '.', spec.get('limit') or 40)
    sys.stdout.write(json.dumps(out))


if __name__ == '__main__':
    _grep_child()
