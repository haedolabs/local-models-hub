"""names - what every screen calls a project, its batches and its jobs, set by the person on this Mac.

A project is seen under the name a program gives it (X-Project), or else its folder (a script's working folder, a
coding session's folder). names.json, in the hub's settings folder, maps what is seen to what is shown:

  {"projects": {
     "<as seen>": "<shown>",
     "<shown or as seen>": {"name": "<shown>", "private": true,
                            "labels": {"<batch, job or script as seen>": "<shown>"}}}}

- name: what every screen calls the project. Several names seen can show as one (a folder and a header, say).
- labels: names for its batches (X-Run), its jobs (the phase in X-Step: "extract files 8 of 360") and its scripts.
- private: the screens show only names set here for the project: no session titles (nor the title of a session with a
  claim in it), and no script names, free-text steps or batch names without a label (a count such as "8 of 360" stays).

The names apply when a screen reads, never in the records, so a new name applies to all past history at once.
`localmodels name` sets them.

Screenshot mode (`localmodels present on for 2h`, present.json beside names.json, off by itself at its end): every screen
shows the projects it keeps by their names (the demo's and local-models by default) and every other project as "other",
private; no session title shows anywhere; error details are left out. For pictures of the dashboard that
show the hub at work and nothing personal.
"""
import json, os, threading, time

from . import llmshare, runs

FILE = None                                              # names.json in the shared state (_state_paths)


@llmshare.on_state
def _state_paths(root):
    global FILE
    FILE = os.path.join(root, 'names.json')


_cache = {'rev': None, 'data': {}}                        # names.json as last read
_present = {'rev': None, 'data': {}}                      # present.json likewise ({}: screenshot mode off)
_look_lock = threading.Lock()                            # one look at a time: a slower one never puts back what it read over a newer one
_shut = threading.local()                                # depth: this thread computes with every name hidden (steady)
OTHER = 'other'                                          # what a project not kept is called in screenshot mode


def _present_file(): return os.path.join(os.path.dirname(FILE), 'present.json')


def _rev(st):
    """A settings file's revision: a write through a new file (os.replace) gives it another inode, and any write its change
    time, which a copy that keeps the old timestamps cannot set back."""
    return [st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def _look(path, seen, empty):
    """Look at a settings file now; it is read again only when its revision changed (seen: the last look that read it).
    -> {rev, data} as this one look saw them: data is `empty` when the file is missing, and None when it is there but could
    not be read or holds no JSON object. A read that failed is not kept, so the next look reads it again."""
    with _look_lock:
        try:
            rev = _rev(os.stat(path))
            if rev != seen['rev']:
                with open(path) as f:
                    rev = _rev(os.fstat(f.fileno()))
                    try: d = json.load(f)
                    except ValueError: d = None
                seen.update(rev=rev, data=d if isinstance(d, dict) else None)
        except FileNotFoundError: seen.update(rev=None, data=empty)
        except OSError: return dict(rev='unread', data=None)
        return dict(seen)


def _hidden(): return getattr(_shut, 'depth', 0) > 0


def _shot(d):
    """Screenshot mode as present.json's data says it is now (presenting); data None, the file there but not read, or a
    computation that hides every name (steady): on, with no project kept."""
    if d is None or _hidden(): return dict(until=time.time() + 60, keep=[], unread=True)
    return d if float(d.get('until') or 0) > time.time() else None


def presenting():
    """Screenshot mode while it is on: {until, keep: [project names shown as they are]}, else None. Looked at on every call
    (a stat), since another process can turn it on at any moment."""
    return _shot(_look(_present_file(), _present, {})['data'])


def screen_key():
    """What the screens show, looked at now, as a key for the views cached for them: the display settings as last written
    (names.json) and screenshot mode while it is on. It changes with every write of either, since another process can make
    a project private, or turn the mode on, at any moment."""
    shown, shot = _look(FILE, _cache, {}), _look(_present_file(), _present, {})
    return json.dumps([shown['rev'], [shot['rev'], shot['data']] if _shot(shot['data']) else 'off'], sort_keys=True)


def steady(fn, tries=4):
    """fn()'s value for the screens, computed while what they show held still: screen_key, looked at before and after, and
    fn computed again when it changed meanwhile. When it kept changing `tries` times, fn is computed once more with every
    name hidden, as screenshot mode hides a project it does not keep. -> (value, the key it was computed under, or None for
    a value computed with every name hidden, which no cache keeps)."""
    key = screen_key()
    for _ in range(tries):
        val, was = fn(), key
        key = screen_key()
        if key == was: return val, was
    _shut.depth = getattr(_shut, 'depth', 0) + 1
    try: return fn(), None
    finally: _shut.depth -= 1


def set_present(minutes, keep):
    """Screenshot mode on for `minutes`, showing the projects in `keep` by name. -> the state."""
    d = dict(until=round(time.time() + float(minutes) * 60), keep=sorted({str(k) for k in keep if k}), set_at=round(time.time()))
    os.makedirs(os.path.dirname(_present_file()), exist_ok=True)
    tmp = f'{_present_file()}.{os.getpid()}.tmp'
    with open(tmp, 'w') as f: json.dump(d, f); f.write('\n')
    os.replace(tmp, _present_file())
    return d


def present_off():
    try: os.remove(_present_file())
    except OSError: pass


def _load():
    """names.json's data: {} when it is missing, None when it is there but could not be read."""
    return _look(FILE, _cache, {})['data']


def _entry(d, key):
    v = (d.get('projects') or {}).get(key)
    if isinstance(v, str): return dict(name=v, private=False, labels={})
    if isinstance(v, dict):
        return dict(name=v.get('name') if isinstance(v.get('name'), str) else None, private=bool(v.get('private')),
                    labels={k: x for k, x in (v.get('labels') or {}).items() if isinstance(x, str)})
    return dict(name=None, private=False, labels={})


def _resolve(raw):
    """-> (shown name, private, labels): the entry for what is seen, then the one for the name it shows as; while names.json
    is there but cannot be read, no project's name, as screenshot mode shows a project it does not keep."""
    raw, d = raw or '?', _load()                         # one read for every entry it takes
    if d is None or _hidden(): return OTHER, True, {}
    a = _entry(d, raw)
    shown = a['name'] or raw
    b = _entry(d, shown) if shown != raw else dict(name=None, private=False, labels={})
    pm = presenting()
    if pm and shown not in pm.get('keep', ()) and raw not in pm.get('keep', ()): return OTHER, True, {}   # screenshot mode
    return shown, a['private'] or b['private'], {**b['labels'], **a['labels']}


def project(raw):
    """What every screen calls this project."""
    return _resolve(raw)[0]


def private(raw):
    return _resolve(raw)[1]


def private_sessions(marks):
    """The session IDs with a request now (llmshare.inflight marks) in a private project, under every ID each session goes
    by: a session pause shown beside them keeps its reason and title hidden."""
    from . import sessions
    return {i for f in marks if isinstance(f, dict) and private(f.get('project') or '?')
            for s in (f.get('session'), f.get('host_session')) if isinstance(s, str) and s for i in sessions.aliases(s)}


def label(raw_project, as_seen):
    """A batch, job or script name as the screens show it: its label, else as seen, else None when the project is private."""
    if not as_seen: return as_seen
    _, priv, labels = _resolve(raw_project)
    return labels.get(as_seen) or (None if priv else as_seen)


def step(raw_project, words):
    """A request's step as the screens show it: "<job> N of M" with the job's label; for a private project, without a
    label, only "N of M"; free words only when the project is not private (or they have a label)."""
    if not words: return words
    p = runs.parse_step(words)
    if p:
        name = label(raw_project, p[0])
        return f'{name} {p[1]} of {p[2]}' if name else f'{p[1]} of {p[2]}'
    return label(raw_project, words)


def request(rec):
    """A request record for a screen: the project as shown, the step as shown."""
    raw = rec.get('project') or '?'
    out = dict(rec, project=project(raw), step=step(raw, rec.get('step')))
    for key in ('run', 'phase'):
        if key in out: out[key] = label(raw, out[key])
    return out


def generic_session(source):
    """What a screen calls a session whose title it hides: 'a Claude Code session', 'an OpenCode session'."""
    source = source or 'Claude Code'
    return f"{'an' if source[0] in 'AEIOU' else 'a'} {source} session"


def session(c):
    """A coding session for a screen: the project as shown; its title only while the project is not private, screenshot
    mode is off and no claim of the session is in a private project (titles are free text), else the same plain words, so
    every screen has a string to print. Its claims (claims.attach), as claim() shows them."""
    from . import claims
    raw = c.get('project') or '?'
    harness = next((h for h, name in llmshare.HARNESS_NAMES.items() if name == (c.get('source') or 'Claude Code')), None)
    hide = presenting() or private(raw) or claims.private_session(harness, c.get('id'), c.get('host'))
    out = dict(c, project=project(raw), title=generic_session(c.get('source')) if hide else c.get('title'))
    if c.get('claims'): out['claims'] = [claim(x, hide=private(raw)) for x in c['claims']]
    return out


def claim(c, hide=False):
    """A claim or a refused claim (claims.py) for a screen: the project as shown; its session titles (claims.titled),
    checkout, branch, files, task, reason and release command only while its project is not private and screenshot mode
    is off (free text). hide: shown beside something of a private project, so those stay hidden too."""
    raw = c.get('project') or '?'
    out = dict(c, project=project(raw))
    if hide or presenting() or private(raw):
        out.update({k: None for k in ('title', 'task', 'checkout', 'worktree', 'branch', 'repo', 'top', 'release', 'why', 'files', 'files_count', 'files_more') if k in out})
        if out.get('superseded'): out['superseded'] = dict(out['superseded'], reason=None, title=None)
        if out.get('held_by'): out['held_by'] = [dict(h, title=None) for h in out['held_by']]
    return out


def user(r):
    """A program using the models, for a screen: the project, script, step, batch and job as shown."""
    raw = r.get('project') or '?'
    out = dict(r, project=project(raw), app=label(raw, r.get('app')), step=step(raw, r.get('step')))
    if 'runs' in r: out['runs'] = [label(raw, name) if name else None for name in r['runs']]
    if private(raw) or presenting():
        out['title'] = None
    if r.get('blockers'): out['blockers'] = blockers(raw, r['blockers'])
    if isinstance(r.get('pid'), tuple): out['pid'] = None
    if r.get('claim'): out['claim'] = claim(r['claim'], hide=private(raw))
    if isinstance(r.get('batch'), dict):
        b = dict(r['batch'], name=label(raw, r['batch'].get('name')), phase=label(raw, r['batch'].get('phase')))
        if isinstance(b.get('job'), dict): b['job'] = dict(b['job'], name=label(raw, b['job'].get('name')))
        if 'project' in b: b['project'] = out['project']
        if b.get('now'): b['now'] = [dict(j, job=label(raw, j.get('job')) or 'job', step=step(raw, j.get('step'))) for j in b['now']]
        if b.get('phases'): b['phases'] = phases(raw, b['phases'])
        out['batch'] = b
    if isinstance(r.get('job'), dict):
        out['job'] = dict(r['job'], name=label(raw, r['job'].get('name')))
        if 'project' in out['job']: out['job']['project'] = out['project']
    return out


def blockers(raw_project, records):
    if not records or not (private(raw_project) or presenting()): return records
    safe = {'waiting for admission', 'waiting for a slot', 'paused; resume required', 'reloading after a crash',
            'instance being recycled', 'instance stalled, being reloaded', 'waiting for the first model listing'}
    return [b if b['reason'] in safe or b['reason'].startswith(('deferred: ', 'deferred here: ')) else dict(b, reason='waiting for capacity') for b in records]


def phases(raw_project, ps):
    """A run's phases as the screens show them: each name by its label; for a private project or in screenshot mode,
    without a label, no name (the screens number it)."""
    return [dict(p, name=label(raw_project, p.get('name'))) for p in ps if isinstance(p, dict)]


def pause_key(rec):
    """The key that resumes a pause: 's:' and the session ID for a session, else its run ID or an opaque name."""
    from . import runs
    if rec.get('session') and not rec.get('project'): return 's:' + rec['session']
    return rec.get('run_id') or runs.pause_key(rec.get('project') or '?', rec.get('run'))


def pause(rec, hide=False, quiet=None):
    """A pause record (runs.pause, runs.pause_session) for a screen: the project and run as shown, or the session with its
    title where known, when, why, and the key that resumes it. hide: shown beside something of a private project, so its
    reason and title stay hidden too. quiet: private_sessions() of the requests now, for a caller that has them."""
    if rec.get('session') and not rec.get('project'):
        from . import claims, sessions
        h = rec.get('harness') if isinstance(rec.get('harness'), str) else None
        ps = rec.get('projects')
        odd = ps is not None and not (isinstance(ps, list) and all(isinstance(p, str) for p in ps))
        ids = sessions.aliases(rec['session'])
        mine = [c for c in claims.current() if isinstance(c['session'], str) and ids & sessions.aliases(c['session'])]   # an OpenCode child's too
        seen = ([] if odd else list(ps or [])) + [c.get('project') or '?' for c in mine]                                   # at the pause, and its claims since
        hide = (hide or presenting() or odd or rec.get('projects_more') or any(private(p) for p in seen)
                or ids.intersection(private_sessions(llmshare.inflight()) if quiet is None else quiet))
        return dict(key=pause_key(rec), run_id=None, project=None, run=None, scope='session', session=rec['session'], harness=h,
                    client=llmshare.HARNESS_NAMES.get(h) or ('shell' if h == 'shell' else None), at=rec.get('at'), why=None if hide else rec.get('why') or None,
                    title=None if hide else claims.session_title(h, rec['session']))
    raw = rec.get('project') or '?'
    return dict(key=pause_key(rec), run_id=rec.get('run_id'), project=project(raw), run=label(raw, rec.get('run')) if rec.get('run') else None,
                scope='run' if rec.get('run') else 'project', at=rec.get('at'), why=None if hide or private(raw) or presenting() else rec.get('why') or None)


def pause_words(rec, hide=False, quiet=None):
    """runs.pause_words with the names as every screen shows them, a session by its title where known. rec: a pause record;
    hide, quiet: as for pause()."""
    return view_words(pause(rec, hide, quiet))


def view_words(p):
    """pause_words() of a view pause() made."""
    import time
    since = f", since {time.strftime('%H:%M', time.localtime(p['at'] or 0))}"
    if p['scope'] == 'session':
        from . import claims
        return claims.named(p['client'] or 'coding', p['session'], p.get('title')) + since
    return f"{p['project']}{' · ' + p['run'] if p['run'] else ' (every request)'}{since}"


def run(g):
    """A run (runs.progress) for a screen: the project, the run, its phases and the phase at work as shown."""
    raw = g.get('project') or '?'
    out = dict(g, project=project(raw), name=label(raw, g.get('name')), phase=label(raw, g.get('phase')))
    if g.get('phases'): out['phases'] = phases(raw, g['phases'])
    if isinstance(g.get('job'), dict): out['job'] = dict(g['job'], name=label(raw, g['job'].get('name')))
    return out


# ---------------------------------------------------------------- setting them (localmodels name)
def _save(d):
    os.makedirs(os.path.dirname(FILE), exist_ok=True)
    llmshare._write(FILE, d)
    _cache['rev'] = None


def _settings():
    """names.json's data to change: refused while it is there but cannot be read, so that no change writes over what it holds."""
    d = _load()
    if d is None: raise OSError(f'{FILE} is there but cannot be read: nothing changed')
    return json.loads(json.dumps(d))


def _edit(key, change):
    with llmshare.flocked(FILE + '.lock'):
        d = _settings()
        ps = d.setdefault('projects', {})
        v = ps.get(key)
        e = dict(name=v) if isinstance(v, str) else dict(v) if isinstance(v, dict) else {}
        change(e)
        e = {k: x for k, x in e.items() if x not in (None, False, {}, '')}
        if not e: ps.pop(key, None)
        elif list(e) == ['name']: ps[key] = e['name']               # a plain rename stays a plain string
        else: ps[key] = e
        _save(d)


def set_project(as_seen, shown):
    _edit(llmshare.clean(as_seen, 120), lambda e: e.__setitem__('name', llmshare.clean(shown, 80) or None))


def set_private(project_name, on):
    _edit(llmshare.clean(project_name, 120), lambda e: e.__setitem__('private', bool(on)))


def set_label(project_name, as_seen, shown):
    def change(e):
        labels = dict(e.get('labels') or {})
        labels[llmshare.clean(as_seen, 120)] = llmshare.clean(shown, 80)
        e['labels'] = labels
    _edit(llmshare.clean(project_name, 120), change)


def forget(project_name, as_seen=None):
    """Drop a label (as_seen), or the project's whole entry."""
    key = llmshare.clean(project_name, 120)
    if as_seen is None:
        with llmshare.flocked(FILE + '.lock'):
            d = _settings()
            (d.get('projects') or {}).pop(key, None); _save(d)
        return

    def change(e):
        labels = dict(e.get('labels') or {})
        labels.pop(as_seen, None)
        e['labels'] = labels
    _edit(key, change)
