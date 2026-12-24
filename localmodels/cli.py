"""cli - `localmodels`: every hub job as one command that prints a short summary.

  localmodels                    status: gateway, LM Studio instances, peers, clients, admission queue, switch requests;
                                 with peers, whether routing has shifted to them (this Mac's CPU at or above 90% busy
                                 for 5 s: peers' free slots first for every kind until below 75% for 5 s; models.json
                                 "cpu_routing")
  localmodels open               the dashboard in the browser (http://localhost:1235)
  localmodels dash               the live console in a terminal (--once, --json)
  localmodels log [--hours 24]   request log by project: count, tokens, active and queued time
  localmodels swapcheck [model ...]   may these models be unloaded or reloaded now? (exit 0 yes, 3 no)
  localmodels use <model> [--context N] [--parallel N] [--dry]   load a model (all replicas, for a family), unloading the rest
  localmodels keep               one instance-manager pass: crash reloads, missing replicas, due recycles
  localmodels recycle [model] | --status   request fresh instances before a batch (instances past before_batch of
                                 their threshold recycle first) | tokens since load against the recycle threshold
  localmodels maintenance [in 15m | at 20:30 | now | after-batches] [for 30m] [reason ...] | off
                                 announce a maintenance window (X-Hub-Maintenance, dashboard, MCP status, Claude Code
                                 hook); while active, new requests get 503 + Retry-After and the instance manager pauses;
                                 off reloads the families loaded at its start. No arguments: the window and overlapping runs
  localmodels off [--force] [reason ...]   switch the local models off: new requests get 503, every instance is unloaded
                                 once the requests in flight finish, and nothing is loaded, reloaded or started (crash
                                 recovery, load_at_start, LM Studio's server) until `localmodels on`; kept across restarts.
                                 Refused while a run that is not paused holds a lease on a loaded model, unless --force
  localmodels off --peers [reason ...]   the same here, while the gateway keeps admitting requests and sends every one to
                                 its peers' slots (503 with Retry-After when no peer can take it); nothing is cut and no
                                 lease refuses it: this Mac's instances are unloaded once the requests on them finish.
                                 Ask uses matching chat models on peers. Peers can load missing embeddings from disk
  localmodels on                 switch them on again: the families loaded when switched off are loaded (all replicas)
  localmodels pause [<project> [<run>]] [--why reason]   pause a run (the name its requests send as X-Run), or every
                                 request of a project: requests already answering finish; the rest wait at the gateway, out
                                 of the queue, until resumed (a program whose own budget, X-Timeout, runs out first gets
                                 503 "run paused" with Retry-After; the hub's agents wait as long as the pause lasts).
                                 Once its requests finish, its model may be switched; load it again before resuming
                                 No arguments: the pauses in force. The dashboard's Runs panel has the same buttons
  localmodels resume <project> [<run>]   resume it; a project resumes every run of it
  localmodels inspect|pause|resume --run-id ID   inspect progress and blockers or control one generation
  localmodels pause --session ID [--why reason] | resume --session ID   pause or resume one coding session's requests
                                 (the ID its harness sets, as the dashboard's Sessions card shows it), whatever project
                                 they name; a durable batch it submitted keeps its own control (--run-id)
  localmodels claims             which coding session works in which checkout, from the claim files models.json "claims"
                                 names: this Mac's live claims with the command that releases each (never run here), the
                                 claims refused in the last hour, and each peer's claims, each Mac apart
  localmodels heavy run [--once [--fresh]] [--name WHAT] [--nice N] -- COMMAND ...   the heavy-run queue: one CPU-heavy
                                 job at a time on this Mac (a test suite, an app build, a run of checks), first come, first
                                 served; COMMAND runs in its turn at nice 10 or more (--nice 0 keeps its priority), with
                                 HEAVY_HELD=1 (a heavy run inside it runs at once; so does any with HEAVY=off); a timed run:
                                 its estimate and its steps are said when the turn comes, and its time is kept with the tree
                                 it started on; --once skips COMMAND, without waiting for the turn, when the same label,
                                 command and folder passed on this same clean tree in the last 7 days (--fresh runs it
                                 anyway; no effect inside a heavy run or with HEAVY=off)
  localmodels heavy hold --for PID [--name WHAT] | heavy release --for PID   the turn for a shell script's $$: held until
                                 PID ends or releases it; at once when PID holds it already
  localmodels heavy              who holds the turn, for how long of about how long, and who waits
  localmodels step NAME -- COMMAND ...   run COMMAND as a timed step: first how long NAME took on this Mac (the median
                                 and range of its last 5 runs that ended with exit 0, or that none did), then its time is
                                 kept, in a git repository with its commit, tree, clean state and the project's name as the
                                 screens show it; inside a run (a heavy run, or a step with no run around it) it is kept under
                                 that run
  localmodels step NAME --once [--fresh] -- COMMAND ...   skip COMMAND when the same step and command passed on this same
                                 clean tree in the last 7 days (--fresh runs it anyway); only for a step whose result
                                 depends on the committed files alone, never an install, a push, a device or the network
  localmodels step NAME --estimate | step NAME --took SECONDS [--exit N]   the estimate alone | keep the time of a step a
                                 script timed itself (--run RUN names its run, else LOCALMODELS_RUN)
  localmodels step [--run RUN]   the runs on record with their estimates; with --run, that run's steps
  localmodels step report [--days N] [--json]   the last N days (7) of the record: totals, the costliest steps, late
                                 failures, steps slower than before, passes repeated on one tree, overlap, and step names
  localmodels app install | uninstall   the menu-bar app: built here from app/ with the Command Line Tools' swiftc, signed
                                 ad hoc, in ~/Applications (state icon, on/off per host, two notifications, and a section
                                 for each extension)
  localmodels ext [check]        the extensions the menu-bar app draws (a manifest each in the state folder's extensions/,
                                 GUIDE.md "Extensions"): each one's menu answering or not; check: every manifest and the
                                 menu it serves read against the protocol (exit 1 on a problem)
  localmodels name               each project as seen and as shown on every screen, with its batches, jobs and scripts
  localmodels name project <as seen> <shown>            what every screen calls a project (a folder or an X-Project)
  localmodels name batch <project> <as seen> <shown>    a name for one of its batches, jobs or scripts
  localmodels name private <project> | public <project> private: screens show only the names set for it
  localmodels name forget <project> [<as seen>]         drop a name: one label, or the project's whole entry
  localmodels present on [for 2h] [show a,b] | off      screenshot mode: screens show the projects named (the demo's
                                 and local-models by default) and every other one as "other", with no session titles
  localmodels pictures [--out docs] [--dry]   the README's pictures of the dashboard (headless Chrome, 1512 x 900 and
                                 1728 x 1117 at 2x, dark and light, close-ups cut along the page's own boxes); only in
                                 screenshot mode with 5 minutes left
  localmodels demo [--minutes 60] [--dry]   a synthetic workload under generic names (made-up records, three projects,
                                 every slot filled) for screenshots and load tests
  localmodels crashes [--days 7] [--scan]   LM Studio's crashes, the reloads and recycles (--scan: older ones in its logs)
  localmodels errors [--minutes 1440] [--trace]   what the hub recorded as going wrong (endpoints, background loops, the
                                 dashboard's render errors), newest first; --trace adds each traceback
  localmodels peer               peer status: each configured peer (state, RTT, interface, replicas, slots) and the link
                                 listener when this host serves as a peer
  localmodels peer add <name> <address>   add a peer gateway by its Thunderbolt Bridge address (port 1235 by default)
  localmodels peer remove <name>
  localmodels peer serve <address> | off  serve as a peer: bind a link listener on that address (token required)
  localmodels peer off <name> [--force] [reason ...]   switch a peer's local models off from this host (what
                                 `localmodels off` does there: unloaded once its requests in flight finish, 503 until on;
                                 refused while a run there holds a lease, unless --force); no request is routed to it
  localmodels peer on <name>     switch them on again there: the families loaded when switched off are loaded
  localmodels peer log [--hours 24]   each change of a peer's state (up, down, refused, maintenance), with its reason
  localmodels peer token         create peer-token (0600) if missing; print the ssh command that copies it to another host
  localmodels peer gpu-limit     write the boot LaunchDaemon com.local-models.gpu-limit (iogpu.wired_limit_mb = total - 8 GiB)
                                 and print the sudo commands that install it; verify an installed one
  localmodels peer copy-model <model> <user@peer> [--dry]   replicate an LM Studio catalog model to a peer over SSH
                                 (definition, weights, model-data.json records, default load config); LM Studio closed there
  localmodels peer test [name]   force a poll from the gateway and probe from this terminal (separates macOS Local
                                 Network blocking of the gateway from a link failure); print the route
  localmodels ask "<question>" [--dir FOLDER] [--model ID] [--no-files] [--no-think] [--schema FILE|JSON] [--max-turns N]
                  [--profile lookup|extract|check|judgment|auto] [--review documentation|diff|impact|tests] [--single-pass]
                                 --no-think disables reasoning for this task. Use for lookups and extraction.
                                 --single-pass requires --schema and validates the first answer before reformatting
  localmodels search QUERY [--dir FOLDER] [--limit 1..20] [--model EMBEDDING] [--peers NAME,NAME]
                                 read exact source lines and revisions. Offline unless an embedding model is specified
  localmodels index --model EMBEDDING [--dir FOLDER] [--peers NAME,NAME]   refresh this folder's private vector index
  localmodels index --clear [--dir FOLDER]   remove this folder's vector index
  localmodels profile [balanced|interactive|batch|development|economy]   read or set this Mac's operating profile
  localmodels opportunistic [<project> [<run>] [--off]]   list, or classify a project's (or one run's) requests as
                                 opportunistic: those no person waits on run here only while this Mac has spare
                                 capacity for such work under its profile; otherwise they go to a peer that serves the
                                 model, or wait at the gateway; --off: ordinary again
  localmodels efficiency [--hours 1..24]   queue costs and input/output throughput by stage and host, first-content p95
  localmodels optimize [--hours 1..168]   compare interactive and background waits and suggest replica benchmarks
  localmodels optimize --compare REPORT [REPORT ...]   compare loadbench results on matched inputs
  localmodels batch <jobs.json|requests.jsonl> [--dir FOLDER] [--parallel N] [--model ID] [--peers NAME,NAME] [--submission-key KEY]
                                 submit a durable batch or a workflow with stages. An identical keyed retry returns the original ID
                                 [--opportunistic] yields under load. The default permits only this Mac
  localmodels jobs [ID [--results | --retry-failed]]   recent jobs, one job's status, JSONL results, or retry only errors
  localmodels prune [--days 30]  remove old private job folders and logs; keep running jobs and unfinished durable batches
  localmodels check [--fresh]    self-test: sandbox suites, then live checks against the installed gateway, which always
                                 run; a suite that passed on this same code by the same Python is held on its receipt, not
                                 run again (--fresh runs every suite)
  localmodels install [--wait MINUTES] [--force] [--plugin] [--dry] [--no-claude]
                                 set the hub up on this Mac; run it again after changing the hub's code: it builds a
                                 release (releases/<digest>) and hands off to a new gateway worker, nothing refused or
                                 cut. A gateway from before releases is migrated once, at a moment with no request in
                                 flight. A state protocol change waits up to --wait minutes for idle, then returns busy
                                 if connections remain (default 1.5 minutes). On a saturated CPU its time limits
                                 stretch, and a step the CPU kept from finishing is tried again while --wait allows
                                 (nothing marked bad). --force: a release marked bad.
                                 --plugin: installed as a Claude Code plugin, which brings the tools. --dry: the path it
                                 would take, nothing written. --no-claude: no MCP registration, no signpost line.
                                 The first install records its checkout; from then on install, uninstall, commit, and
                                 push run only there. A linked worktree or a clone inside a checkout is always refused
                                 (a plugin install records nothing)
  localmodels uninstall          undo install, from the recorded checkout, which it forgets
  localmodels start               the gateway (a no-op when it runs)
  localmodels restart [--cold]   a handoff to a new worker of the same release (--cold: waits for no request in flight,
                                 then stops and starts the supervisor: a new run, so load_at_start applies)
  localmodels rollback           a handoff back to the last good release
  localmodels stop [--now]       the supervisor and every worker, once no request is in flight (--now: at once)
  localmodels gateway            the supervisor, in the foreground (what launchd runs); --check validates a release's
  localmodels mcp                the MCP server (Claude Code starts it)
  localmodels commit [--version X.Y.Z] [--dry] [--offline]   after committing the changes, stamp and tag the next patch
                                 locally (--version selects a version; --dry shows it), on origin's default branch. It
                                 reads origin's tags and refuses a version tagged there, or below one tagged there
                                 (--offline: not read; push still refuses a version origin has)
  localmodels push [--dry] [--remote URL]   check and push the tagged release at HEAD to origin, without a version bump
  localmodels publish            same as push; --version X.Y.Z verifies the version already committed
  localmodels prepush            git's pre-push hook (install writes it): the privacy and secrets checks on every push,
                                 with sensitive names and excerpts redacted; no rewrite or deletion of a remote branch
                                 (LOCALMODELS_ALLOW_REWRITE=1 on purpose)
  localmodels help | -h | --help anywhere: this text. An option a verb does not take, or a value it cannot use, runs
                                 nothing (exit 2); --name=value is read as --name value, --dry-run as --dry
"""
import contextlib, errno, glob, json, os, plistlib, re, shlex, shutil, signal, subprocess, sys, time, urllib.request

from . import HOME, NAME, VERSION, llmshare

LABEL = os.environ.get('LOCALMODELS_LABEL') or 'com.local-models.hub'
OLD_LABELS = ()                                          # earlier LaunchAgent labels an install retires
PLIST = os.path.expanduser(f'~/Library/LaunchAgents/{LABEL}.plist')
INSTALLED = None                                         # SHARED/hub (_state_paths)
CHECKOUT = None                                          # SHARED/checkout.json: the checkout installs come from


@llmshare.on_state
def _state_paths(root):
    global INSTALLED, PRIVATE_WORDS, CHECKOUT
    INSTALLED = os.path.join(root, 'hub')
    CHECKOUT = os.path.join(root, 'checkout.json')
    PRIVATE_WORDS = os.environ.get('LOCALMODELS_PRIVATE_WORDS') or os.path.join(root, 'private-words.txt')


LOGS = os.path.expanduser('~/Library/Logs/LocalModels')
PY = shutil.which('python3') or sys.executable or '/usr/bin/python3'   # the PATH's python3 (a stable link, e.g. /opt/homebrew/bin/python3), not a versioned Cellar path
BINS = ('/opt/homebrew/bin', '/usr/local/bin', os.path.expanduser('~/.local/bin'))
SIGNPOST_FILE = os.path.expanduser('~/.claude/CLAUDE.md')
_HOME_SHOWN = '~' + HOME[len(os.path.expanduser('~')):] if HOME.startswith(os.path.expanduser('~') + os.sep) else HOME
SIGNPOST = (f"Local models on this Mac (LM Studio) are shared through the local-models hub: its rules live in {_HOME_SHOWN}/GUIDE.md "
            f"(or the local-models tools' guide). Send requests to {llmshare.HUB}/v1, never directly to LM Studio's port 1234. "
            "<!-- local-models hub signpost -->")
TESTS = ('test_crashes.py', 'test_rules.py', 'test_claims.py', 'test_whois.py', 'test_run_admission.py', 'test_mutations.py', 'test_gateway.py', 'test_stateful.py', 'test_agent.py', 'test_batches.py', 'test_peers.py', 'test_extensions.py', 'test_heavy.py', 'test_timings.py',
         'test_hardware.py', 'test_efficiency.py', 'test_routing5.py', 'test_retrieval.py', 'test_workflows.py', 'test_integration5.py',
         'test_code.py', 'test_handoff.py', 'test_supervisor.py')


def ago(t): return time.strftime('%H:%M', time.localtime(t))


def ago_left(s):
    """A stretch of time in the unit that reads best: 40 s, 12 min, 2 h 15 min, 3 d 4 h."""
    s = max(0, int(round(s)))
    if s < 90: return f'{s} s'
    if s < 5400: return f'{round(s / 60)} min'
    if s < 172800: s = round(s / 60) * 60; h, m = s // 3600, s % 3600 // 60; return f'{h} h' + (f' {m} min' if m else '')   # rounded first: never "1 h 60 min"
    s = round(s / 3600) * 3600; d, h = s // 86400, s % 86400 // 3600; return f'{d} d' + (f' {h} h' if h else '')


def finish_words(t):
    """A time ahead in local time, with the day when it is not today."""
    d, today = time.localtime(t), time.localtime()
    day = '' if d.tm_yday == today.tm_yday and d.tm_year == today.tm_year else \
        'tomorrow ' if time.localtime(time.time() + 86400).tm_yday == d.tm_yday else time.strftime('%a ', d)
    return day + time.strftime('%H:%M', d)


def track_words(word, p):
    """'batch nightly: 109 of 150, 47 min left, done about 20:41'."""
    if not p or not p.get('total'): return ''
    when = (f"{ago_left(p['left'])} left" + (f", done about {finish_words(p['finish'])}" if p.get('finish') else '') if p.get('left') else 'finishing') \
        if p.get('left') is not None \
        else 'estimating the time left' if p['done'] < p['total'] else 'done'
    if p.get('left') is None and p.get('at_least'): when = f"at least {ago_left(p['at_least'])} left, still estimating"
    return f" · {word}{' ' + p['name'] if p.get('name') else ''}: {p['done']} of {p['total']}, {when}" + phase_words(p)


BASIS_WORDS = {'this run earlier': 'from this run earlier', 'an earlier run': 'from an earlier run', "this run's other phases": "from this run's other phases"}


def phase_words(p):
    """A run in phases, after its whole: '; phase C 19 of 50 (31 min), then D 40 (about 1 h 20 min, from an earlier run), E 10 (...)'."""
    ps = [dict(x, name=x.get('name') or f'#{i + 1}') for i, x in enumerate(p.get('phases') or [])]   # unnamed: a private project's, numbered
    todo = [x for x in ps if x.get('state') != 'done']
    if not todo: return ''
    def one(x, first):
        size = f"{x['done']} of {x['total']}" if x['state'] == 'running' and x.get('total') else f"{'~' if x.get('approx') else ''}{x['total']}" if x.get('total') is not None else 'size not known'
        est = 'not estimated yet' if x.get('left') is None else ago_left(x['left']) if x.get('basis') == 'measured' else f"about {ago_left(x['left'])}, {BASIS_WORDS.get(x.get('basis'), 'estimated')}"
        return f"{'phase ' if first else ''}{x['name']} {size} ({est})"
    done = [x['name'] for x in ps if x.get('state') == 'done']
    return '; ' + (f"{', '.join(done)} done; " if done else '') + one(todo[0], True) + (', then ' + ', '.join(one(x, False) for x in todo[1:]) if todo[1:] else '')


def num(a, name, default):
    """An option's number, or the default; a word that is not a number is said, not a traceback."""
    if name not in a: return default
    i = a.index(name)
    if i + 1 >= len(a) or a[i + 1].startswith('--'): print(f'{name} needs a number'); return None
    try: return float(a[i + 1])
    except ValueError: print(f'{name}: {a[i + 1]!r} is not a number'); return None


def opt(a, name, default=None):
    return a[a.index(name) + 1] if name in a and a.index(name) + 1 < len(a) and not a[a.index(name) + 1].startswith('--') else default


# ---------------------------------------------------------------- reading
def status():
    from . import batches, claims, dash, names, recycle, runs, sessions
    d, lm, users = dash.door(), dash.lmstudio(), dash.users()
    cs = dash.recent_sessions(users=users)
    from . import maint
    mt = maint.view()
    if mt: print('⚠ ' + mt['words'][0].upper() + mt['words'][1:] + ('' if mt.get('off') else ' (localmodels maintenance off when done)' if mt['phase'] == 'on' else ''))
    print(f"gateway: {'listening on ' + llmshare.HUB if d['up'] else 'down (localmodels start)'}"
          + (' · stale code: localmodels install' if d['up'] and d['stale'] else ''))
    gw = dash.gateway_words()
    if gw: print('  ' + gw[len('gateway: '):])                          # the workers: serving, and draining with what they finish
    print(f"LM Studio: server {'up' if lm['server'] == 'on' else 'down'} · " + ('; '.join(dash.family_words(f) for f in lm['families']) or 'no model loaded')
          + ('' if llmshare.read_ok() else ' · (lms ps failed: showing the previous listing)'))
    if not (mt and mt.get('off')):
        for w in dash.embedding_words(lm['models']): print('  ' + w)
        if lm['families'] and all(f.get('kind') == 'embedding' for f in lm['families']):
            print('  no local chat model loaded; local chat capacity 0')
    if mt and mt.get('off'):
        n = llmshare.at_once()
        print(f"  requests: sent to peers only, {n} slot{'s' if n != 1 else ''} free for this gateway (at_once)" if mt.get('peers') else
              '  requests: refused (503 with Retry-After) until switched on; at_once 0. To keep work going on the peers: localmodels off --peers')
    try:
        from . import crashes, watchdog
        for s in crashes.stalled(): print('  ' + s['words'])
        w = watchdog.view()
        if w and lm['families']: print('  ' + w)
    except Exception as e: print(f'  (could not read the watchdog: {e})')   # not recorded: shown to the person running the command
    if llmshare.settings_error(): print(f'  SETTINGS NOT READ: {llmshare.settings_error()}')
    if d.get('write_problem'): print(f"  RECORDS NOT WRITTEN: {d['write_problem']}")
    for line in peer_lines(d['up']): print(line)
    try:
        v = recycle.view(lm['models'])
        if v['copies']:
            print('  tokens since load: ' + ' · '.join(f"{dash.short(i)} {c['tokens'] / 1000:.0f}k" + (f" ({int(100 * c['share'])}% of recycle threshold)" if c.get('share') is not None else '')
                                              for i, c in v['copies'].items()))
        if v.get('job'): print('  ' + recycle.words(v['job']))
    except Exception as e: print(f'  (could not read per-instance token counts: {e})')   # not recorded: shown to the person running the command
    try:
        from . import admission
        a = admission.view(lm['models'])
        if any(x['budget'] for x in a.values()):
            print('  context in flight: ' + ' · '.join(f"{dash.short(i)} {x['load'] / 1000:.0f}k of {x['budget'] / 1000:.0f}k" for i, x in a.items() if x['budget'])
                  + ' (admission by context size)')
    except Exception as e: print(f'  (could not read the context in flight: {e})')   # not recorded: shown to the person running the command
    for line in crash_lines(): print(line)
    try:
        from . import heavy
        hw = heavy.words()
        if hw: print(hw)
    except Exception as e: print(f'  (could not read the heavy-run queue: {e})')   # not recorded: shown to the person running the command
    try:
        from . import demand
        for line in demand.lines(): print('  ' + line)
    except Exception as e: print(f'  (could not read the switch requests: {e})')   # not recorded: shown to the person running the command
    print('clients:' if users else 'clients: none')
    for r in users:
        b = r.get('batch') or {}
        state = dash.client_state(r)
        client = r.get('session_source') or r.get('app')
        who = f" · {client}" if client else ''
        if r.get('title'): who += f": {r['title']}"
        if r.get('claim'): who += f" · in {claims.place(r['claim'])}"
        if r.get('session_paused'): who += f" · session paused ({runs.resume_words(r['session_paused'])})"
        print(f"  {r['project']}: {dash.kind_words(r)}{' (opportunistic)' if r.get('opportunistic') else ''} on {', '.join(dash.short(m) for m in r['models']) or '?'} · {state} · {'started' if (r.get('batch') or r.get('job') or {}).get('started') else 'since'} {ago(r['since'])}"
              + (track_words('run', b) if b.get('phases') else (track_words('run', b) if b.get('total') else '') + track_words('phase', r.get('job'))) + (f" · {r['step']}" if r.get('step') and not b.get('total') and not r.get('job') else '') + dash.pause_note(r) + who)
    shown = {(r.get(k) or {}).get('key') for r in users for k in ('paused', 'session_paused')}
    from . import web
    listed = {v['key']: v for v in web.screen_pauses()}
    for p in runs.pauses() + runs.session_pauses():          # pauses with no line above: holding requests, or set lately (all: localmodels pause)
        v = listed.get(names.pause_key(p))
        if v and v['key'] not in shown:
            doing = f"{v['held']} held, {v['finishing']} finishing" if v['held'] or v['finishing'] else 'no request of it now'
            print(f"paused: {names.view_words(v)} · {doing} ({runs.resume_words(p)})")
    for b in batches.overview():
        print(f"batch: {b['project']} · {b['state']} · {b['done']} of {b['total']} done, {b['failed']} failed" + (f" · {b['reason']}" if b['reason'] else ''))
    for source, group in sessions.by_source(cs).items():
        work = [c for c in group if c['working']]
        idle = len(group) - len(work)
        print(f"{source} sessions: {len(work)} working" + (f" ({', '.join(sorted({c['project'] for c in work}))})" if work else '')
              + (f", {idle} idle but active (in the last 15 minutes, paused or holding a claim)" if idle else ''))
    try:
        if claims.settings()[0]:
            held = claims.current()
            print(f"claims: {len(held)} live" + (f" ({', '.join(sorted({names.project(c['project'] or '?') for c in held}))})" if held else '') + ' (localmodels claims)')
    except Exception as e: print(f'  (could not read the claims: {e})')   # not recorded: shown to the person running the command
    lh = dash.last_hour()
    if lh: print('last hour via the gateway: ' + '; '.join(f"{p} {v['requests']} requests, {v['tokens']:,} tokens" for p, v in lh.items()))
    n, secs, refused = llmshare.waits(7)
    print(f"last 7 days: {n} queue wait{'s' if n != 1 else ''} > 2 s ({secs / 60:.1f} min total), {refused} swap{'s' if refused != 1 else ''} refused")
    return 0


def log(hours=24):
    from . import names
    rows = [names.request(r) for r in llmshare.requests_log(hours)]
    if not rows: print(f'no requests through the gateway in the last {hours:g} hours'); return 0
    print(f'the last {hours:g} hours via the gateway: {len(rows)} requests')
    for p, v in sorted(llmshare.by_project(rows).items(), key=lambda x: -x[1]['requests']):
        kinds = {}
        for d in rows:
            if (d.get('project') or '?') == p: kinds[d.get('kind') or 'other'] = kinds.get(d.get('kind') or 'other', 0) + 1
        print(f"  {p}: {v['requests']} requests ({', '.join(f'{n} {k}' for k, n in kinds.items())}), {v['tokens']:,} tokens, "
              f"{v['seconds'] / 60:.1f} min active, {v['waited'] / 60:.1f} min queued")
    bad = [d for d in rows if (d.get('status') or 0) >= 400 and d.get('status') != 499]
    gone = [d for d in rows if d.get('status') == 499]
    resent = [d for d in rows if (d.get('tries') or 1) > 1]
    if bad: print(f"  {len(bad)} returned errors (e.g. {bad[-1].get('status')} for {bad[-1].get('project')}: {bad[-1].get('note') or ''})")
    if resent: print(f"  {len(resent)} retried by the gateway after an instance crash; {sum(1 for d in resent if d.get('status') == 200)} succeeded")
    if gone: print(f"  {len(gone)} dropped: client closed the connection while queued (499)")
    return 0


def crash_lines(hours=24):
    """A line for each model down after a crash now, and for each crash of the last day ('' when there were none)."""
    from . import crashes
    down = crashes.down()
    out = [f'DOWN AFTER A CRASH: {d["words"]}' for d in down]
    recent = [x for x in crashes.history(hours / 24) if not any(d['family'] == x['family'] for d in down)]
    if recent: out.append(f"crashes in the last {hours} hours: {len(recent)} · the last: {crashes.words(recent[0])} (localmodels crashes)")
    return out


def crashes_cmd(days=7, scan=False):
    from . import crashes, recycle
    if scan:
        n = crashes.scan(days)
        print(f"scanned LM Studio's logs for the last {days:g} days: {n} crash{'es' if n != 1 else ''} missing from the crash record, now recorded")
    xs = crashes.history(days)
    print(f"LM Studio crashed {len(xs)} time{'s' if len(xs) != 1 else ''} in the last {days:g} days" + (':' if xs else ''))
    for x in xs:
        print('  ' + crashes.words(x))
        for s in x.get('served') or []:
            print(f"    {s['model']} had served {s['requests']} requests ({s.get('tokens', s['written']):,} tokens processed) since {ago(s['since'])}")
    rs = recycle.recent(days)
    print(f"recycles: {sum(1 for r in rs if r['event'] == 'recycled')}" + (':' if rs else ''))
    for r in rs[:12]:
        when = time.strftime('%d %b %H:%M', time.localtime(r['at']))
        print(f"  {when} {r.get('model')}: " + (f"{r.get('tokens') or 0:,} tokens processed in {r.get('hours') or 0:.1f} h, back in {r.get('seconds') or 0:.0f} s" if r['event'] == 'recycled' else f"given up ({r.get('why')})"))
    down = crashes.down()
    print('down now: ' + '; '.join(d['words'] for d in down) if down else 'down now: none (every crashed instance reloaded or released)')
    return 0


# ---------------------------------------------------------------- peers: other Macs' hubs
def door_link(force=False, timeout=8):
    """The door's look at its peers, and this Mac as a peer (GET /hub/link; force: POST, the door looks now), or None
    when the door does not answer it (closed, or running code from before peers)."""
    try:
        req = urllib.request.Request(llmshare.HUB + '/hub/link', data=b'{}' if force else None, headers={'Content-Type': 'application/json'})
        d = json.load(llmshare.urlopen(req, timeout=timeout))
        return d if isinstance(d, dict) and 'peers' in d else None
    except (OSError, ValueError): return None


def peer_lines(door_up=True):
    """The status's lines about peers: one a peer, one when routing has shifted to the peers (this Mac's CPU saturated,
    routing.py), one when this Mac serves as one ([] when none)."""
    from . import peers, routing
    out, seen = [], set()
    for p in peers.view():
        seen.add(p['name'])
        switch = p.get('switching') or {}
        if switch.get('phase') == 'done' and switch.get('ok') is False:
            out.append(f"  peer {p['name']}: switch-on failed: {switch.get('words') or 'load failed'}")
        out.append('  ' + p['words'])
    for name in peers.configured():
        if name not in seen: out.append(f"  peer {name}: not polled yet" + ('' if door_up else ' (gateway not running)'))
    if seen or peers.configured():
        try: rw = routing.words()
        except Exception as e: rw = f'routing: could not read the CPU reading ({type(e).__name__}: {e})'   # not recorded: shown to the person running the command
        if rw: out.append('  ' + rw)
    for w in peers.problems(): out.append(f'  peer settings error: {w}')
    if peers.serving():
        d = door_link() if door_up else None
        out.append('  link listener: ' + ((d or {}).get('listening') or ('gateway not running' if not door_up else
                                                                       'no status (gateway runs code without peer support: localmodels install)')))
        try: out += [f'  peer report warning: {wn}' for wn in (peers.report().get('keeper') or {}).get('warnings') or []]
        except Exception as e: out.append(f'  peer report error: {type(e).__name__}: {e}')   # not recorded: shown to the person running the command
    return out


def edit_settings(change):
    """One locked read/modify/write transaction; the gateway rereads the completed file."""
    with llmshare.flocked(llmshare.MODELS + '.lock'):
        src = llmshare.MODELS if os.path.exists(llmshare.MODELS) else llmshare.MODELS_DEFAULT
        try: d = json.load(open(src))
        except (OSError, ValueError) as e: return f'settings not readable: {src} ({type(e).__name__}: {e})'
        change(d)
        os.makedirs(os.path.dirname(llmshare.MODELS), exist_ok=True)
        llmshare._write(llmshare.MODELS, d)
        return None


def token_copy(peer_ssh='<user>@<the other Mac>'):
    """The command that copies peer-token to another host over SSH (the token is never printed)."""
    from . import peers
    rel = os.path.relpath(peers.TOKEN_FILE, os.path.expanduser('~'))
    return f"""ssh {shlex.quote(peer_ssh)} 'mkdir -p "{os.path.dirname(rel)}" && umask 077 && cat > "{rel}" && chmod 600 "{rel}"' < "{peers.TOKEN_FILE}\""""


def token_words():
    from . import peers
    made = peers.make_token()
    return f"peer-token: {peers.TOKEN_FILE} ({'created' if made else 'existing'}, mode 0600; must be identical on every host; never printed)"


LOADER_LABEL = 'com.local-models.load-at-login'


def retire_loader(dry=False):
    """A dedicated peer's login loader from before the hub (com.local-models.load-at-login): retired once a family in the
    settings is loaded at start by the keeper ("load_at_start": true), so one loader runs, never two; kept otherwise, as
    the only loader. -> a line in words, or '' when there is none."""
    from . import models
    if not os.path.exists(models.LOADER): return ''
    fams = [b for b, f in (llmshare.settings().get('families') or {}).items() if isinstance(f, dict) and f.get('load_at_start')]
    if not fams: return f'LaunchAgent {LOADER_LABEL} stays: no family has "load_at_start": true, so it remains the only loader'
    if dry: return f"would retire LaunchAgent {LOADER_LABEL}: the instance manager loads {', '.join(fams)} at gateway start"
    _launchctl('bootout', f'gui/{os.getuid()}/{LOADER_LABEL}')
    try: os.remove(models.LOADER)
    except OSError as e: return f'could not remove {models.LOADER} ({e}): LaunchAgent {LOADER_LABEL} may still run alongside the instance manager'
    return f"LaunchAgent {LOADER_LABEL} retired (bootout, plist removed; script and log kept): the instance manager loads {', '.join(fams)} at gateway start"


PEER_CHECK = r"""printf 'home=%s\n' "$HOME"
if [ -d "$HOME/.lmstudio" ]; then echo lmstudio=yes; else echo lmstudio=no; fi
s=$("$HOME/.lmstudio/bin/lms" daemon status 2>&1)
if printf '%s' "$s" | grep -q "is running" && ! printf '%s' "$s" | grep -q "not running"; then echo running=its daemon; fi
if pgrep -x "LM Studio" >/dev/null 2>&1; then echo running=its window; fi
d=$(sed -n 's/.*"downloadsFolder"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$HOME/.lmstudio/settings.json" 2>/dev/null | head -1)
printf 'downloads=%s\n' "$d"
"""


def copy_model_cmd(w, dry=False):
    """localmodels peer copy-model <model> <user@peer> [--dry]: the model the same on a peer as here, as LM Studio keeps
    it (peers.copy_plan), with LM Studio closed there (it reads these files when it starts and writes them as it runs)."""
    from . import peers
    w = [x for x in w if not x.startswith('--')]
    if len(w) != 3: print('localmodels peer copy-model <model> <user@peer> [--dry]   (LM Studio closed on the peer)'); return 2
    want, target = w[1], w[2]
    fam = (llmshare.settings().get('families') or {}).get(want) or {}
    key = fam.get('key') or want
    variant = fam.get('variant') or next((r.get('variant') for r in llmshare.loaded() if llmshare.family(r['id']) == want and r.get('variant')), None)
    try: plan = peers.copy_plan(key, variant)
    except ValueError as e: print(e); return 1
    code, out = peers.remote(target, PEER_CHECK)
    info = {}
    for line in out.split('\n'):
        k, eq, v = line.partition('=')
        if eq and k in ('home', 'lmstudio', 'running', 'downloads'): info.setdefault(k, []).append(v.strip())
    if code != 0 or not info.get('home'):
        print(f"ssh {target} failed ({out.strip()[-200:] or code}): key-based auth without a password prompt is required"); return 1
    if info.get('running'):
        print(f"LM Studio is running on {target} ({' and '.join(info['running'])}): quit it there first (the UI app, and llmster: "
              '`lms daemon down`), then retry. LM Studio reads these files at startup and rewrites them while running.'); return 1
    if (info.get('lmstudio') or ['no'])[0] != 'yes':
        print(f'no ~/.lmstudio on {target}: start LM Studio there once, quit it, then retry'); return 1
    home = info['home'][0]
    downloads = (info.get('downloads') or [''])[0] or home + '/.lmstudio/models'
    dest = dict(definition=f"{home}/.lmstudio/hub/models/{key}", weights=f"{downloads}/{plan['weights_key']}",
                data=f'{home}/.lmstudio/.internal/model-data.json', config=f'{home}/.lmstudio/.internal/user-concrete-model-default-config/{key}.json')
    print(f"{'would copy' if dry else 'copying'} {key} to {target}:")
    print(f"  definition: {plan['definition']}/ -> {dest['definition']}/")
    print(f"  weights ({plan['bytes'] / 2**30:.1f} GiB, {plan['weights_key']}): {plan['weights']}/ -> {dest['weights']}/")
    print(f"  model-data.json records: {', '.join(r[0] for r in plan['records'])} (merged; the peer's file backed up)")
    if plan['config']: print(f"  default load config: {plan['config']} -> {dest['config']}")
    if dry: print('--dry: nothing copied'); return 0
    q = shlex.quote
    for what in ('definition', 'weights'):
        code, out = peers.send(plan[what], target, dest[what])
        if code != 0: print(f'  {what}: rsync failed ({out.strip()[-200:]}); nothing else changed on {target}'); return 1
        print(f'  {what}: copied')
    code, out = peers.remote(target, f'cat {q(dest["data"])} 2>/dev/null; true')
    try: doc = json.loads(out) if out.strip() else None
    except ValueError:
        print(f"  model-data.json on {target} is not valid JSON: left unchanged (definition and weights copied; LM Studio may list the model twice)"); return 1
    merged = json.dumps(peers.merge_records(doc, plan['records'])).encode()
    stamp = time.strftime('%Y%m%d-%H%M%S')
    code, out = peers.remote(target, f'set -e; mkdir -p {q(os.path.dirname(dest["data"]))}; if [ -f {q(dest["data"])} ]; then cp {q(dest["data"])} '
                                     f'{q(dest["data"] + ".bak-" + stamp)}; fi; cat > {q(dest["data"] + ".tmp")}; mv {q(dest["data"] + ".tmp")} {q(dest["data"])}', merged)
    if code != 0: print(f'  model-data.json: write failed ({out.strip()[-200:]})'); return 1
    print(f'  model-data.json: records merged (previous file: model-data.json.bak-{stamp})')
    if plan['config']:
        code, out = peers.remote(target, f'mkdir -p {q(os.path.dirname(dest["config"]))} && cat > {q(dest["config"])}', open(plan['config'], 'rb').read())
        print('  default load config: ' + ('copied' if code == 0 else f'copy failed ({out.strip()[-160:]})'))
    print(f"done. On {target} after LM Studio restarts: `lms ls` lists {key} once; `lms ps --json` reports selectedVariant {variant or '<variant>'} once loaded")
    return 0


def gpu_limit_cmd():
    """localmodels peer gpu-limit: the boot job for this Mac's GPU limit, written beside the settings with the lines a
    person runs to install it (an administrator password); one already installed is checked against it."""
    import plistlib
    from . import models
    want = models.gpu_plist()
    name = os.path.basename(models.GPU_DAEMON)
    system = '/Library/LaunchDaemons/' + name
    mb = want['ProgramArguments'][1].split('=', 1)[1]
    try: cur = int(subprocess.run(['sysctl', '-n', 'iogpu.wired_limit_mb'], capture_output=True, text=True, timeout=5).stdout.strip() or 0)
    except (OSError, subprocess.SubprocessError, ValueError): cur = 0
    have = None
    if os.path.exists(models.GPU_DAEMON):
        try: have = plistlib.load(open(models.GPU_DAEMON, 'rb'))
        except (OSError, ValueError, plistlib.InvalidFileException): have = {}
        if have == want:
            print(f"installed: {name} sets iogpu.wired_limit_mb={mb} at boot (total {models.mem_gb():.0f} GiB - 8 GiB); current value: {cur or 'default (0)'}")
            return 0
        said = ' '.join((have or {}).get('ProgramArguments') or []) or 'something else'
        print(f'installed, but it runs `{said}`; expected iogpu.wired_limit_mb={mb} (total {models.mem_gb():.0f} GiB - 8 GiB)')
    mine = os.path.join(os.path.dirname(llmshare.MODELS), name)
    os.makedirs(os.path.dirname(mine), exist_ok=True)
    with open(mine, 'wb') as f: plistlib.dump(want, f)
    print(f'wrote {mine}: LaunchDaemon setting iogpu.wired_limit_mb={mb} at boot, before login and LM Studio (current value: {cur or "default (0)"})')
    print('install (requires an administrator password):')
    if have is not None: print(f'  sudo launchctl bootout system/{want["Label"]}')
    print(f'  sudo cp "{mine}" /Library/LaunchDaemons/')
    print(f'  sudo chown root:wheel {system}')
    print(f'  sudo chmod 644 {system}')
    print(f'  sudo launchctl bootstrap system {system}')
    return 1 if have is not None else 0


def peer_cmd(a):
    """localmodels peer [add <name> <address> | remove <name> | serve <address> | serve off | off <name> | on <name> | token | test [name] | gpu-limit | copy-model ...]."""
    from . import peers
    w = list(a)                                          # main() has taken the verb: a peer may be named "peer"
    verb = w[0] if w else ''
    if not verb:
        print(f'gateway name sent to peers: {peers.me()} (settings key "name")')
        lines = peer_lines(llmshare.hub_up(fresh=True))
        if not lines: print('no peers configured and no link listener: localmodels peer add <name> <address> (GUIDE.md, Peers)')
        for line in lines: print(line)
        if (peers.configured() or peers.serving()) and peers.token_problem(): print(f'  peer-token error: {peers.token_problem()}')
        return 0
    if verb == 'add' and len(w) == 3:
        name, u = w[1], peers.parse_url(w[2])
        if not peers.NAME.match(name): print(f'invalid peer name {name!r}: allowed characters are letters, digits, ".", "_", "-"'); return 2
        if not u: print(f'invalid address {w[2]!r}: expected 192.168.213.2 or http://192.168.213.2:1235'); return 2
        err = edit_settings(lambda s: s.setdefault('peers', {}).__setitem__(name, dict(url=u[0])))
        if err: print(err); return 1
        print(f'peer {name} added: {u[0]} ({llmshare.MODELS}; the gateway polls it within seconds)')
        if peers.address_words(u[1]): print(f'  warning: {peers.address_words(u[1])}')
        print('  ' + token_words())
        print('next steps (GUIDE.md, Peers, lists each one and which are manual):')
        print(f'  1. copy peer-token to {name}: {token_copy(f"<user>@{u[1]}")}')
        print(f'  2. on {name}: localmodels peer serve {u[1]}')
        print('  3. here: localmodels peer test')
        return 0
    if verb == 'remove' and len(w) == 2:
        if w[1] not in peers.configured(): print(f'no peer named {w[1]}'); return 2
        err = edit_settings(lambda s: (s.get('peers') or {}).pop(w[1], None) if isinstance(s.get('peers'), dict) else None)
        if err: print(err); return 1
        print(f'peer {w[1]} removed: no new requests are routed to it (in-flight requests complete)'); return 0
    if verb == 'serve' and len(w) == 2:
        if w[1] == 'off':
            err = edit_settings(lambda s: s.pop('serve', None))
            if err: print(err); return 1
            print('link listener disabled: the gateway closes it within 5 s (loopback listeners unaffected)'); return 0
        addr = w[1].strip('[]')
        try: peers.ipaddress.ip_address(addr.split('%')[0])
        except ValueError: print(f'invalid address {addr!r}: expected an IP address of this host (the Thunderbolt Bridge static address, e.g. 192.168.213.2)'); return 2
        err = edit_settings(lambda s: s.__setitem__('serve', dict(address=addr)))
        if err: print(err); return 1
        iface = peers.interface_of(addr)
        port = peers.ports().get(iface) if iface else None
        print(f'link listener configured: {addr}:{llmshare.HUB_PORT}' + (f', interface {iface}' + (f' ({port})' if port else '') if iface else ''))
        if not iface: print('  warning: no interface has that address configured yet; the listener binds once one does (GUIDE.md, Peers: static address)')
        elif not peers.bridge(iface, {iface: port} if port else {}) and not peers.loopback(addr): print(f'  warning: {iface} is not the Thunderbolt Bridge')
        if peers.address_words(addr): print(f'  warning: {peers.address_words(addr)}')
        print('  ' + token_words())
        print('  the gateway binds it within 5 s (X-Hub-Token required); `localmodels peer` shows the listener state')
        return 0
    if verb in ('off', 'on'):                            # a peer's local models off or on, as `localmodels off` / `on` there
        names = [x for x in w[1:] if not x.startswith('--')]
        if not names: print(f'localmodels peer {verb} <name>' + (' [--force] [reason ...]' if verb == 'off' else '')); return 2
        name, why = names[0], ' '.join(names[1:])
        code, j = peers.switch(name, verb == 'on', '--force' in a, why)
        if code == 409 and j.get('blockers'): print(f"peer {name}: nothing switched off: in use: {'; '.join(j['blockers'])} (--force to switch off anyway)"); return 3
        if code >= 300: print(f"peer {name}: nothing switched {verb}: {j.get('error') or f'HTTP {code}'}"); return 3 if code == 409 else 1
        if llmshare.hub_up(fresh=True):                  # the gateway looks at the peer now, so routing follows at once
            try: urllib.request.urlopen(urllib.request.Request(llmshare.HUB + '/hub/link', data=b'{}', headers={'Content-Type': 'application/json'}), timeout=10).read()
            except OSError: pass
        print(f"peer {name}: {j.get('note') or 'done'}" + ('' if verb == 'on' else f'. This gateway routes nothing there until: localmodels peer on {name}'))
        return 0
    if verb == 'gpu-limit' and len(w) == 1: return gpu_limit_cmd()
    if verb == 'copy-model': return copy_model_cmd(w, '--dry' in a)
    if verb == 'log':                                    # each change of a peer's state, with its reason
        hours = num(w, '--hours', 24.0)
        if hours is None: return 2
        evs = peers.link_events(hours)
        if not evs: print(f'no change of a peer state in the last {hours:g} h ({peers.EVENTS})'); return 0
        for e in evs:
            print(f"{time.strftime('%d %b %H:%M:%S', time.localtime(e['at']))}  {e.get('peer')}: {e.get('was')} -> {e.get('state')}" + (f"  ({e['why']})" if e.get('why') else ''))
        return 0
    if verb == 'token' and len(w) == 1:
        print(token_words())
        print(f'copy to another host: {token_copy()}')
        return 0
    if verb == 'test' and len(w) <= 2:
        d = door_link(force=True)
        if d is None: print("gateway did not answer /hub/link: not running (localmodels start), or running code without peer support (localmodels install)"); return 1
        ps = [p for p in d['peers'] if len(w) == 1 or p['name'] == w[1]]
        if not ps: print(f'no peer named {w[1]}' if len(w) == 2 else 'no peers configured: localmodels peer add <name> <address>'); return 2
        bad = 0
        for p in ps:
            tok, here = peers.token(), None
            try:
                code, _ = peers.fetch(p['url'], '/hub/health', {'X-Hub-Token': tok or ''})
                here = 'connected, token accepted' if code == 200 else f"connected, HTTP {code}" + (' (peer-token mismatch)' if code in (401, 403) else '')
            except OSError as e: here = peers.reach_words(e) if e.errno != errno.ENETUNREACH else str(e.strerror or e)
            if p['state'] == 'down' and here.startswith('connected'):    # a process's first connection after the link comes up can
                time.sleep(2)                                            # fail while macOS evaluates its Local Network policy: poll once more
                p = next((q for q in (door_link(force=True) or {}).get('peers') or [] if q['name'] == p['name']), p)
            print('gateway poll: ' + p['words'])
            print(f'  terminal probe: {here}')
            if p['state'] == 'down' and here.startswith('connected'):
                print('  terminal connects but the gateway does not (two polls): macOS Local Network privacy is blocking the gateway (a LaunchAgent). '
                      'System Settings → Privacy & Security → Local Network → enable Python (python3), then: localmodels peer test')
            iface, port = peers.route_of(p['host'])
            print(f"  route: {port or iface or 'none'}" + (f' ({iface})' if iface and port and iface not in port else '')
                  + (f" · {peers.route_words(iface, {iface: port} if port else {})}" if peers.route_words(iface, {iface: port} if port else {}) else ''))
            bad += p['state'] != 'up'
        if d.get('serving'): print(f"link listener: {d.get('listening') or 'not bound yet'}")
        return 1 if bad else 0
    print('localmodels peer [add <name> <address> | remove <name> | serve <address> | serve off | off <name> | on <name> | token | test [name] | gpu-limit | copy-model <model> <user@peer>]')
    return 2


def recycle_cmd(a):
    from . import recycle
    if '--status' in a:
        v = recycle.view(llmshare.loaded(fresh=True))
        for i, c in v['copies'].items():
            band = f" · threshold {c['band']['tokens']:,} (soft {c['band']['soft']:,}): {int(100 * c['share'])}%" if c.get('band') else ' · recycling off (no settings)'
            print(f"{i}: {c['tokens']:,} tokens processed ({c['requests']} requests) since {ago(c['since'])}{band}" + (f" · {c['drift']}" if c.get('drift') else ''))
        print(recycle.words(v['job']) if v.get('job') else 'no recycle in progress')
        return 0
    model = next((x for x in a if not x.startswith('-')), None) or next(iter(llmshare.settings().get('families') or {}), None)
    if not model: print('no family in the settings'); return 1
    r = llmshare.hub_post('/hub/recycle', dict(model=model))
    if r is None: print("gateway down: localmodels start"); return 1
    print(f"{model}: {r.get('note')}" if r.get('ok') else f"{model}: {r.get('note') or r.get('error')}")
    return 0 if r.get('ok') else 1


def swapcheck(models):
    models = models or [r['id'] for r in llmshare.loaded(fresh=True)]
    why = llmshare.swap_blockers(models)
    if why: print('swap refused: ' + '; '.join(why)); return 3
    print(f"safe to unload or reload {', '.join(models) or 'nothing (no model loaded)'}: nothing is using {'it' if len(models) == 1 else 'them'}")
    return 0


def use(a):
    from . import models
    if not a or a[0].startswith('-'): print('localmodels use <model key or id> [--context N] [--parallel N] [--dry]'); return 2
    f = (llmshare.settings().get('families') or {}).get(llmshare.family(a[0]))
    key = (f.get('key') if models._ok_id(f.get('key')) else llmshare.family(a[0])) if isinstance(f, dict) else a[0]   # a family or its replica: its model key
    code, words = models.use(key, a[0] if key != a[0] else None, opt(a, '--context'), opt(a, '--parallel'), dry='--dry' in a)
    print(words)
    return code


def keep():
    from . import models
    did = models.keep()
    print('; '.join(did) if did else 'nothing to do: every family with its first instance loaded has all replicas; no recycle due')
    return 0


def _job_paths(root):
    return glob.glob(os.path.join(root, '*', '*')) + glob.glob(os.path.join(root, '.v5', '*', '*'))


def jobs(n=8, args=()):
    from . import batches, mcp_server
    if args:
        ids = [x for x in args if not x.startswith('-')]
        if len(ids) != 1 or '--results' in args and '--retry-failed' in args: print('localmodels jobs ID [--results | --retry-failed]'); return 2
        scope = mcp_server._session_folder()
        d = batches.locate(mcp_server.AGENTS, ids[0], scope)
        if d:
            try:
                if '--results' in args:
                    for row in batches.results(d, finished_only=True): print(json.dumps(row))
                elif '--retry-failed' in args: print(f'{batches.retry(d)} failed items queued for retry')
                else: print(json.dumps(batches.status(d), indent=2))
                return 0
            except ValueError as e: print(e, file=sys.stderr); return 1
        st = mcp_server.job_status(ids[0], results='--results' in args, retry_failed='--retry-failed' in args, within=scope)
        print(json.dumps(st, indent=2)); return 0 if st['ok'] else 1
    ds = sorted(_job_paths(mcp_server.AGENTS), key=os.path.getmtime)[-n:]
    if not ds: print('no local-agent jobs started through the gateway yet'); return 0
    for d in ds:
        job = batches.job_id(mcp_server.AGENTS, d)
        durable = batches.locate(mcp_server.AGENTS, job)
        st = batches.status(durable) if durable else mcp_server.job_status(job)
        state = st.get('state') or ('finished' if st.get('finished') else 'running')
        why = st.get('reason')
        if st.get('problem'): state, why = 'stopped', 'the runner did not finish'
        print(f"  {job}: {st.get('done')} of {st.get('of')} done · {state}" + (f' · {why[:100]}' if why else ''))
    return 0


def _keep_running_marker(path, cutoff):
    import stat
    try:
        with open(path, opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mtime >= cutoff: return True
            pid = json.load(f).get('pid')
        return type(pid) is not int or not 0 < pid < 2**31 or llmshare._alive(pid)
    except FileNotFoundError: return False
    except (OSError, ValueError, AttributeError): return True


def prune(days=30, root=None):
    """Remove local-agent job folders and loose job logs older than `days` under ~/Library/Logs/LocalModels/agents (the
    one place the hub keeps prompts and answers, as each project's own record). A folder whose runner is alive, or with
    a job still running, or a durable batch still unfinished, is kept. -> (folders removed, files removed, bytes freed)."""
    from . import batches, mcp_server
    root = os.path.realpath(root or mcp_server.AGENTS)
    cutoff, folders, files, size = time.time() - days * 86400, 0, 0, 0
    for p in _job_paths(root) + glob.glob(os.path.join(root, '*.json')):   # a run_job log can sit at the root
        try: m = os.path.getmtime(p)
        except OSError: continue
        if m >= cutoff or os.path.realpath(p) != p: continue
        if os.path.isdir(p):
            job = batches.job_id(root, p)
            try:
                # Submission holds this same lock before publishing the database. Retry and prune also exclude each other.
                with batches.prune_lock(p) if batches.JOB_ID.fullmatch(job) else contextlib.nullcontext(True) as acquired:
                    if not acquired: continue
                    if batches.locate(root, job):
                        if not batches.status(p)['finished']: continue
                    else:
                        try:
                            with open(os.path.join(p, 'runner.json')) as f: pid = json.load(f).get('pid')
                        except (OSError, ValueError): pid = None
                        if pid and llmshare._alive(pid) and not os.path.exists(os.path.join(p, 'summary.json')): continue
                        if any(_keep_running_marker(mark, cutoff) for mark in glob.glob(os.path.join(p, '*.running'))): continue
                    for d, _, fs in os.walk(p):
                        for f in fs:
                            try: size += os.path.getsize(os.path.join(d, f))
                            except OSError: pass
                    shutil.rmtree(p); folders += 1
            except FileNotFoundError: continue                 # another prune got this directory first
        elif p.endswith('.json'):
            try: size += os.path.getsize(p); os.remove(p); files += 1
            except OSError: pass
    return folders, files, size


# ---------------------------------------------------------------- local agents
def ask(a):
    from . import agent, mcp_server, whois
    root, err = mcp_server._root(a.get('dir'))
    if err: print(err); return 2
    try:
        schema = None
        if a.get('schema'):
            if os.path.isfile(a['schema']):
                with open(a['schema']) as f: schema = json.load(f)
            else: schema = json.loads(a['schema'])
            if not isinstance(schema, (dict, bool)): raise ValueError('--schema requires a JSON schema')
        job = dict(label='ask', prompt=a['prompt'], schema=schema, max_turns=int(a.get('max_turns') or 16),
                   **{k: a[k] for k in ('profile', 'review', 'single_pass') if a.get(k) is not None})
        if a.get('think') is False: job['think'] = False
        agent.validate_options(job)
    except (OSError, ValueError, TypeError, OverflowError) as e: print(e); return 2
    m, err = agent.loaded_model(a.get('model'))
    if err: print(err); return 1
    project = whois.project_of(root) or os.path.basename(root)
    files = agent.Files([root], where=f'the {project} project\'s folder')
    defs = (lambda j: []) if a.get('no_files') else (lambda j: files.defs())
    with llmshare.lease(project, [m['id']], 'ask'):
        r = agent.run_job(job, m['id'], defs, lambda n, x, j: files.call(n, x), project,
                          logs=os.path.join(mcp_server.AGENTS, llmshare._safe(project)), kind='ask')
    if not r['ok']: print(r.get('error') or 'no valid answer')
    elif schema is not None: print(json.dumps(r['result'], indent=1))
    else: print(r['answer'])
    print(f"\n({r['seconds']} s, {r['turns']} turns, {len(r['calls'])} tool calls; log: {r['log']})")
    return 0 if r['ok'] else 1


def batch(a):
    from . import batches, mcp_server
    try:
        with open(a['jobs'], 'rb') as f: spec = batches.decode(f.read(), a['jobs'].lower().endswith(('.jsonl', '.ndjson')))
        allowed = a['peers'].split(',') if a.get('peers') else spec.get('peers')
        parallel = a.get('parallel') if a.get('parallel') is not None else spec.get('parallel')
        items = spec.get('stages', spec.get('jobs'))
        job, d = mcp_server.start('batch', items, parallel, a.get('dir') or spec.get('folder'), spec.get('read_files', True),
                                  within=None if a.get('dir') else mcp_server._session_folder(), run=spec.get('run'), phase=spec.get('phase'),
                                  model=a.get('model') or spec.get('model'), peers=allowed, run_id=spec.get('run_id'),
                                  workflow='stages' in spec, roles=spec.get('roles'),
                                  opportunistic=a.get('opportunistic') or spec.get('opportunistic', False),
                                  submission_key=batches.submission_key(spec, a.get('submission_key')))
    except batches.SubmissionConflict as e: print(f'conflict (409): {e}', file=sys.stderr); return 1
    except (ValueError, TypeError, OSError) as e: print(e); return 1
    unit = 'stages' if 'stages' in spec else 'items'
    print(f"submitted {len(items)} {unit} as {job}. Check localmodels jobs {job}. Results in {d}")
    print(f'run_id: {batches.identity(d)}')
    return 0


# ---------------------------------------------------------------- setting the hub up
def digest(folder):
    from . import dash
    return dash.digest(folder)


def _launchctl(*args):
    return subprocess.run(['launchctl', *args], capture_output=True, text=True)


def _loaded(label=LABEL):
    return _launchctl('print', f'gui/{os.getuid()}/{label}').returncode == 0


def _bootout(label=None, wait=30):
    """launchctl bootout, then the wait until launchd has let the job go: bootout returns while the job is still exiting
    (launchd gives it its ExitTimeOut, 20 s by default, before SIGKILL), and until it has gone a bootstrap of the same label
    fails with "Bootstrap failed: 5: Input/output error". -> bootout's result."""
    label = label or LABEL
    r = _launchctl('bootout', f'gui/{os.getuid()}/{label}')
    end = time.time() + wait
    while _loaded(label) and time.time() < end: time.sleep(0.1)
    return r


def quiet(wait=90, still=3, slots=False):
    """Wait for a moment with no request passing through the door (for `still` seconds in a row), so a restart cuts
    nobody off; slots: no slot held by any process either (the migration). -> whether it came within `wait` seconds."""
    t0, calm = time.time(), None
    while True:
        if llmshare.inflight() or (slots and llmshare.busy_slots()): calm = None
        else:
            calm = calm or time.time()
            if time.time() - calm >= still: return True
        if time.time() - t0 > wait: return False
        time.sleep(0.5)


def _plist():
    env = dict(PATH='/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin')
    for k in ('LOCALMODELS_PORT', 'LMSTUDIO_URL', 'LMSTUDIO_LOGS', 'LOCALMODELS_STATE', 'LMS', 'OPENCODE_DB', 'XDG_DATA_HOME'):
        if os.environ.get(k): env[k] = os.environ[k]
    env['LOCALMODELS_PY'] = PY                               # the stable interpreter path a worker is started with
    # Interactive: with no ProcessType launchd throttles the job to priority 20 (31 for other programs), and the workers and
    # any LM Studio server they start inherit it; on a saturated CPU the engines then answered at about a token a second.
    return dict(Label=LABEL, ProgramArguments=[PY, os.path.join(INSTALLED, 'bin', 'localmodels'), 'gateway'], RunAtLoad=True,
                KeepAlive=True, ThrottleInterval=10, AbandonProcessGroup=True, ProcessType='Interactive',
                StandardOutPath=os.path.join(LOGS, 'gateway.log'),
                StandardErrorPath=os.path.join(LOGS, 'gateway.log'), EnvironmentVariables=env, SoftResourceLimits=dict(NumberOfFiles=8192))


SETTINGS_FILE = os.path.expanduser('~/.claude/settings.json')
HOOK_EVENTS = ('SessionStart', 'UserPromptSubmit')


def hook_command():
    """The command Claude Code runs before each prompt: the installed copy's `localmodels notice` (silent unless
    maintenance). It cannot fail: with the installed copy gone, python's exit 2 would make Claude Code refuse every
    prompt in every session, the one that would repair it included."""
    script = os.path.join(INSTALLED, 'bin', 'localmodels')
    return f'[ -f "{script}" ] && "{PY}" "{script}" notice || true'


def _claude(*args, timeout=60):
    """One `claude` command, bounded in time. -> the finished process, or None when it could not run in time."""
    claude = shutil.which('claude')
    if not claude: return None
    try: return subprocess.run([claude, *args], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError): return None


def with_hook(settings, cmd, add=True):
    """Claude Code's settings with the hub's hook added for SessionStart and UserPromptSubmit (once), or taken out; the
    person's own hooks and settings are left as they are."""
    hooks = settings.setdefault('hooks', {})
    from shlex import split
    def hub_command(h):
        if not isinstance(h, dict) or h.get('type') != 'command': return False
        text = h.get('command')
        if not isinstance(text, str): return False
        if text == cmd: return True
        try: args = split(text)
        except ValueError: return False
        if len(args) == 10 and args[:2] == ['[', '-f'] and args[2] == args[6] and args[3:5] == [']', '&&'] and args[-2:] == ['||', 'true']:
            args = args[5:8]
        return (len(args) == 3 and re.fullmatch(r'python3(?:\.\d+)?', os.path.basename(args[0])) is not None
                and args[1] == os.path.join(INSTALLED, 'bin', 'localmodels') and args[2] == 'notice')
    for ev in HOOK_EVENTS:
        kept = []
        for group in hooks.get(ev, []):
            actions = group.get('hooks', [])
            left = [h for h in actions if not hub_command(h)]
            if left == actions: kept.append(group)
            elif left: kept.append(dict(group, hooks=left))
        if add: kept.append(dict(hooks=[dict(type='command', command=cmd, timeout=5)]))
        if kept: hooks[ev] = kept
        else: hooks.pop(ev, None)
    if not hooks: settings.pop('hooks')
    return settings


def set_hook(add=True):
    """Write the hook into (or out of) ~/.claude/settings.json. -> a line in words."""
    try: cur = json.load(open(SETTINGS_FILE)) if os.path.exists(SETTINGS_FILE) else {}
    except (OSError, ValueError) as e:
        return f'could not read {SETTINGS_FILE} ({type(e).__name__}): the maintenance hook is not ' + ('added' if add else 'taken out')
    new = with_hook(json.loads(json.dumps(cur)), hook_command(), add)
    if new == cur: return f"the maintenance hook is {'already in' if add else 'not in'} {SETTINGS_FILE}"
    os.makedirs(os.path.dirname(SETTINGS_FILE), exist_ok=True)
    tmp = SETTINGS_FILE + '.tmp'
    with open(tmp, 'w') as f: json.dump(new, f, indent=2); f.write('\n')
    os.replace(tmp, SETTINGS_FILE)
    return f"the maintenance hook {'added to' if add else 'taken out of'} {SETTINGS_FILE} (it adds a line to a session only while maintenance is set)"


def lms_found():
    """Whether LM Studio's command-line tool is where the hub looks (LMS, ~/.lmstudio/bin/lms, or on PATH)."""
    return os.path.exists(llmshare.LMS)


def _fitted():
    """The first settings for this Mac: its memory and the models LM Studio has downloaded (models.first_settings)."""
    from . import models
    return models.first_settings(models.downloaded() if lms_found() else None, models.mem_gb())


def _fitted_words(s):
    if not s.get('families'): return 'no model managed yet: ' + s.get('why', '')
    words = []
    for key, f in s['families'].items():
        if f.get('kind') == 'embedding': layout = 'embedding model'
        else: layout = f"{f['copies']} replica{'' if f['copies'] == 1 else 's'} × {f['parallel']} slots"
        words.append(f'{key}: {layout}' + (f", context {f['context']:,}" if f.get('context') else ''))
    return '; '.join(words)


def sandboxed():
    """Words when this shell points the hub at another state folder (LOCALMODELS_STATE) without a LaunchAgent label of
    its own (LOCALMODELS_LABEL): an install, uninstall, start, stop or restart from it would act on this Mac's real
    LaunchAgent and Claude Code settings with that folder written into them. None otherwise."""
    if os.environ.get('LOCALMODELS_STATE') and not os.environ.get('LOCALMODELS_LABEL'):
        return (f"LOCALMODELS_STATE is set ({llmshare.SHARED}) and LOCALMODELS_LABEL is not: this would act on the LaunchAgent {LABEL} "
                'and the Claude Code settings with that state folder. Set LOCALMODELS_LABEL too, or unset LOCALMODELS_STATE')
    return None


def _tilde(path):
    home = os.path.expanduser('~')
    return '~' + path[len(home):] if path == home or path.startswith(home + os.sep) else path


def registered_checkout():
    """The checkout this Mac's hub was installed from (install records it in the state folder), or None."""
    try:
        with open(CHECKOUT) as f: path = json.load(f).get('path')
    except (OSError, ValueError, AttributeError): return None
    return path if isinstance(path, str) and os.path.isabs(path) else None


def register_checkout():
    """Record this hub's folder as the one this Mac installs and releases from. -> True when that changed it."""
    here, mine = os.path.realpath(HOME), registered_checkout()
    if mine and _same(mine, here): return False
    os.makedirs(os.path.dirname(CHECKOUT), exist_ok=True)
    tmp = f'{CHECKOUT}.{os.getpid()}.tmp'
    with open(tmp, 'w') as f: json.dump({'path': here, 'since': int(time.time())}, f); f.write('\n')
    os.replace(tmp, CHECKOUT)
    return True


def _same(a, b):
    try: return os.path.samefile(a, b)
    except OSError: return False


def checkout_refusal(path=None):
    """Why `path` (this hub's folder by default) may not install, uninstall, or release on this Mac, or None. Once an
    install has recorded its checkout, only that one may, while it still holds the hub. Before then any folder may but a
    linked worktree or a clone inside another checkout of this repository: the Mac's MCP registration and signpost would
    point into a folder that is deleted when its work is done."""
    here = os.path.realpath(path or HOME)
    mine = registered_checkout()
    if mine and _same(mine, here): return None
    if mine and os.path.isfile(os.path.join(mine, 'bin', 'localmodels')):
        return (f'this Mac runs the hub from {_tilde(mine)}, not {_tilde(here)}: run it there '
                '(to move the hub, run localmodels uninstall there first)')
    git = lambda cwd, *a: subprocess.run(['git', '-C', cwd, *a], capture_output=True, text=True)
    own, common, top = (git(here, 'rev-parse', flag) for flag in ('--git-dir', '--git-common-dir', '--show-toplevel'))
    if own.returncode or common.returncode or top.returncode: return None
    if os.path.realpath(os.path.join(here, own.stdout.strip())) != os.path.realpath(os.path.join(here, common.stdout.strip())):
        return f"{_tilde(here)} is a linked worktree: install and release from the repository's own checkout"
    roots = lambda p: set(git(p, 'rev-list', '--max-parents=0', 'HEAD').stdout.split())
    inner = os.path.realpath(top.stdout.strip())
    ours = roots(inner)
    while ours and os.path.dirname(inner) != inner:
        outer = git(os.path.dirname(inner), 'rev-parse', '--show-toplevel')
        if outer.returncode: return None
        inner = os.path.realpath(outer.stdout.strip())
        if ours & roots(inner):
            return f'{_tilde(here)} is a clone inside another checkout of this repository ({_tilde(inner)}): use that checkout'
    return None


def install(wait=90, plugin=False, dry=False, no_claude=False, force=False):
    uid = f'gui/{os.getuid()}'
    if not dry and sandboxed(): print(f'nothing installed: {sandboxed()}'); return 2
    refusal = None if plugin else checkout_refusal()
    if refusal: print(f'nothing installed: {refusal}'); return 2
    if dry:
        if os.path.exists(llmshare.MODELS): print(f'would keep the settings: {llmshare.MODELS}')
        else: print(f'would write the settings file {llmshare.MODELS}, fitted to this Mac: {_fitted_words(_fitted())}')
        from . import deploy
        code, words = deploy.install_gateway(sys.modules[__name__], wait=wait, dry=True, say=lambda w: print('would build ' + w))
        print(f"{words}; the gateway runs at login as {LABEL} ({PLIST}) with {PY}, from {INSTALLED} -> releases/<digest>")
        if plugin: print("would leave the hub's MCP tools and the rules to the Claude Code plugin (no registration, no signpost line)")
        elif no_claude: print('would register nothing with Claude Code and add no signpost line (--no-claude)')
        else: print(f"would register the hub's MCP tools for every Claude Code session (claude mcp add --scope user local-models), add one signpost line to {SIGNPOST_FILE}, "
                    f"and add the maintenance hook to {SETTINGS_FILE} (silent unless maintenance is set)")
        print(f"would link the localmodels command into the first writable of {', '.join(BINS)}")
        if retire_loader(dry=True): print(retire_loader(dry=True))
        print(f"would write the pre-push hook in {os.path.join(HOME, '.git', 'hooks')} (the privacy and secrets checks on every push)")
        print('nothing written (--dry)')
        return code
    os.makedirs(LOGS, exist_ok=True)
    if not os.path.exists(llmshare.MODELS):
        os.makedirs(llmshare.SHARED, exist_ok=True); fitted = _fitted()
        with open(llmshare.MODELS, 'w') as f: json.dump(fitted, f, indent=1); f.write('\n')
        print(f'0. the settings file {llmshare.MODELS} written, fitted to this Mac: {_fitted_words(fitted)} (edit it; the gateway reloads it on change)')
    else: print(f'0. the settings: {llmshare.MODELS}')
    for o in OLD_LABELS:
        if _loaded(o):
            _launchctl('bootout', f'{uid}/{o}')
            try: os.remove(os.path.expanduser(f'~/Library/LaunchAgents/{o}.plist'))
            except OSError: pass
            print(f'   (the gateway under its old label {o} is stopped; it restarts as {LABEL})')
    from . import deploy
    plist = _plist()
    try: was = plistlib.load(open(PLIST, 'rb'))
    except (OSError, ValueError): was = {}
    env, before = plist.get('EnvironmentVariables') or {}, was.get('EnvironmentVariables') or {}
    shown = {k: v for k, v in env.items() if k not in ('PATH', 'LOCALMODELS_PY')}
    print('   the LaunchAgent environment: ' + (', '.join(f'{k}={v}' for k, v in shown.items()) if shown else 'the defaults (PATH only)'))
    for k in sorted(set(before) - set(env)): print(f'   note: {k}={before[k]} was in the LaunchAgent and is not any more (it is not set in this shell)')
    code, words = deploy.install_gateway(sys.modules[__name__], wait=wait, force=force, say=lambda w: print('   ' + w))
    up = code == 0
    print(f"1. {words}")
    if code == 3: return 3
    if not plugin and register_checkout():
        print(f'   installs, uninstall, and releases on this Mac come from {_tilde(os.path.realpath(HOME))} from now on')
    print(f"2. gateway starts at login ({PLIST}): {'listening on ' + llmshare.HUB if up else 'NOT serving the new release: see ' + os.path.join(LOGS, 'gateway.log')}")
    if up and retire_loader(dry=True): print('   ' + retire_loader())
    if plugin:
        print("3. the hub's MCP tools come with the Claude Code plugin (its .mcp.json): nothing registered here")
        print("4. no signpost line: the plugin's skill carries the rules into every session")
    elif no_claude:
        print('3. nothing registered with Claude Code (--no-claude)')
        print('4. no signpost line (--no-claude)')
    else:
        claude = shutil.which('claude')
        if claude:
            want = [PY, os.path.join(HOME, 'bin', 'localmodels'), 'mcp']
            cur = _claude('mcp', 'get', 'local-models')
            if cur and cur.returncode == 0 and all(x in cur.stdout for x in want) and 'User' in cur.stdout:
                print('3. the hub\'s MCP tools are already registered for every Claude Code session (local-models)')
            else:
                _claude('mcp', 'remove', '--scope', 'user', 'local-models')
                r = _claude('mcp', 'add', '--scope', 'user', 'local-models', '--', *want)
                print('3. the hub\'s MCP tools registered for every Claude Code session (local-models)' if r and r.returncode == 0 else
                      f"3. could not register the tools: {((r.stderr or r.stdout) if r else 'claude did not answer within 60 s').strip()[:300]}")
        else: print('3. the claude command is not on PATH: register the MCP tools manually (GUIDE.md, setting up)')
        os.makedirs(os.path.dirname(SIGNPOST_FILE), exist_ok=True)
        text = open(SIGNPOST_FILE).read() if os.path.exists(SIGNPOST_FILE) else ''
        lines = text.split('\n')
        mine = [i for i, l in enumerate(lines) if 'local-models hub signpost' in l]
        if len(mine) == 1 and lines[mine[0]] == SIGNPOST: print(f'4. the signpost line is already in {SIGNPOST_FILE}')
        elif mine:                                          # the line install owns: brought to the current wording, once
            lines = [SIGNPOST if i == mine[0] else l for i, l in enumerate(lines) if i == mine[0] or i not in mine]
            tmp = f'{SIGNPOST_FILE}.{os.getpid()}.tmp'
            with open(tmp, 'w') as f: f.write('\n'.join(lines))
            os.replace(tmp, SIGNPOST_FILE)
            print(f'4. the signpost line updated in {SIGNPOST_FILE}')
        else:
            with open(SIGNPOST_FILE, 'a') as f: f.write(('' if not text or text.endswith('\n') else '\n') + SIGNPOST + '\n')
            print(f'4. the signpost line added to {SIGNPOST_FILE}')
        print('   ' + set_hook(True))
    print('   ' + set_prepush_hook())
    src = os.path.join(HOME, 'bin', 'localmodels')
    for d in BINS:
        link = os.path.join(d, 'localmodels')
        if not os.path.isdir(d) or not os.access(d, os.W_OK): continue
        if os.path.islink(link) and os.path.realpath(link) == os.path.realpath(src): print(f'5. {link} already runs this hub'); break
        if not os.path.exists(link): os.symlink(src, link); print(f'5. the localmodels command is on PATH ({link})'); break
        print(f'5. {link} exists and is something else: left as it is'); break
    else: print('5. no folder on PATH to link the command into: use ' + src)
    return 0 if up else 1


def uninstall():
    if sandboxed(): print(f'nothing uninstalled: {sandboxed()}'); return 2
    refusal = checkout_refusal()
    if refusal: print(f'nothing uninstalled: {refusal}'); return 2
    if not quiet():
        print(f'gateway busy ({len(llmshare.inflight())} requests in flight for 90 s): nothing uninstalled; retry when idle')
        return 3
    print('0. ' + set_hook(False))                         # first: a hook left pointing at removed code would refuse every prompt
    uid = f'gui/{os.getuid()}'
    with llmshare.swapping(wait=120) as got:
        if not got: print('a swap or reload is under way: nothing uninstalled; retry in a moment'); return 3
        for label in (LABEL,) + OLD_LABELS:
            if _loaded(label): _launchctl('bootout', f'{uid}/{label}')
            try: os.remove(os.path.expanduser(f'~/Library/LaunchAgents/{label}.plist'))
            except OSError: pass
        n = sweep_workers()                                # adopted workers are not launchd's children
    if os.path.islink(INSTALLED): os.remove(INSTALLED)
    else: shutil.rmtree(INSTALLED, ignore_errors=True)
    for d in ('releases', 'run', 'peer-slots'): shutil.rmtree(os.path.join(llmshare.SHARED, d), ignore_errors=True)
    for path in (llmshare.LISTING, CHECKOUT):
        try: os.remove(path)
        except OSError: pass
    print('1. gateway stopped; it no longer starts at login' + (f' ({n} workers ended)' if n else '') + '; its releases and run state removed')
    _claude('mcp', 'remove', '--scope', 'user', 'local-models')
    print('2. the hub\'s MCP tools are no longer registered')
    if os.path.exists(SIGNPOST_FILE):
        lines = [l for l in open(SIGNPOST_FILE).read().split('\n') if 'local-models hub signpost' not in l]
        tmp = SIGNPOST_FILE + '.tmp'; open(tmp, 'w').write('\n'.join(lines)); os.replace(tmp, SIGNPOST_FILE)
    print(f'3. the signpost line is out of {SIGNPOST_FILE}')
    src = os.path.join(HOME, 'bin', 'localmodels')
    for d in BINS:
        link = os.path.join(d, 'localmodels')
        if os.path.islink(link) and os.path.realpath(link) == os.path.realpath(src): os.remove(link)
    print('4. the localmodels command is off PATH (the repo and the settings file are untouched)')
    return 0


def name_cmd(a):
    """localmodels name [project <seen> <shown> | batch <project> <seen> <shown> | private|public <project> | forget <project> [<seen>]]."""
    from . import dash, names, runs, sessions
    words = [x for x in a if x != 'name']
    try:
        if words[:1] == ['project'] and len(words) == 3:
            names.set_project(words[1], words[2]); print(f'{words[1]} shows as {names.project(words[1])} on every screen'); return 0
        if words[:1] == ['batch'] and len(words) == 4:
            names.set_label(words[1], words[2], words[3]); print(f'in {names.project(words[1])}, {words[2]} shows as {words[3]}'); return 0
        if words[:1] in (['private'], ['public']) and len(words) == 2:
            names.set_private(words[1], words[0] == 'private')
            print(f"{names.project(words[1])} is {'private: screens show only the names set for it (no session titles, no unnamed scripts, steps or batches)' if words[0] == 'private' else 'public: names show as they are seen unless named'}")
            return 0
        if words[:1] == ['forget'] and len(words) in (2, 3):
            names.forget(words[1], words[2] if len(words) == 3 else None); print('forgotten'); return 0
    except OSError as e: print(f'could not write {names.FILE}: {e}'); return 1
    if words:
        print('localmodels name project <as seen> <shown> | batch <project> <as seen> <shown> | private <project> | public <project> | forget <project> [<as seen>]')
        return 2
    seen = {}                                                   # as seen -> {requests, batches, jobs, scripts, sessions}
    def at(p): return seen.setdefault(p or '?', dict(requests=0, batches=set(), jobs=set(), scripts=set(), sessions={}))
    for r in llmshare.requests_log(24 * 7):
        s = at(r.get('project')); s['requests'] += 1
        if r.get('run'): s['batches'].add(r['run'])
        p = runs.parse_step(r.get('step'))
        if p: s['jobs'].add(p[0])
    for c in sessions.recent(72):
        counts = at(c.get('project'))['sessions']
        counts[c['source']] = counts.get(c['source'], 0) + 1
    for u in dash.users(shown=False):
        if u.get('app'): at(u.get('project'))['scripts'].add(u['app'])
    print(f'names are set in {names.FILE}; as seen -> shown, the last 7 days:')
    for p in sorted(seen, key=lambda x: -seen[x]['requests']):
        s, shown = seen[p], names.project(p)
        head = f"  {p}" + (f" -> {shown}" if shown != p else '') + (' (private)' if names.private(p) else '')
        bits = [f"{s['requests']} requests"] if s['requests'] else []
        for source, n in sorted(s['sessions'].items()): bits.append(f"{n} {source} session{'s' if n != 1 else ''}")
        print(head + ': ' + ', '.join(bits))
        for kind in ('batches', 'jobs', 'scripts'):
            if s[kind]:
                print(f"     {kind}: " + ', '.join(x + (f" -> {names.label(p, x)}" if names.label(p, x) != x else '') for x in sorted(s[kind])))
    print('set one: localmodels name project <as seen> <shown> | batch <project> <as seen> <shown> | private <project>')
    return 0


def _minutes(word):
    """'30m', '30', '1h', '1h30m', '90s' -> minutes (at least 1), or None."""
    word = (word or '').strip().lower()
    if word.isdigit(): return max(1, int(word))
    m = re.fullmatch(r'(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?', word)
    if not m or not any(m.groups()): return None
    h, mi, s = (int(x) if x else 0 for x in m.groups())
    return max(1, h * 60 + mi + round(s / 60))


UNITS = dict(s=1 / 60, sec=1 / 60, secs=1 / 60, second=1 / 60, seconds=1 / 60, m=1, min=1, mins=1, minute=1, minutes=1,
             h=60, hr=60, hrs=60, hour=60, hours=60)
WHEN = ('in', 'at', 'for', 'now', 'after', 'after-batches')
MAINT_USAGE = 'localmodels maintenance in 15m | at 20:30 | now | after-batches [for 30m] [reason ...]'


def _duration(words, j):
    """A duration at words[j]: '30m', '1h30m', '1.5h', '90' (minutes), or a number and a unit word ('2 hours').
    -> (minutes, words used), or (None, 0); a bare number followed by a word that is neither a unit nor a time word
    ('2 fortnights') is not read as minutes."""
    if j >= len(words): return None, 0
    w, nxt = words[j].lower(), (words[j + 1].lower() if j + 1 < len(words) else None)
    m = re.fullmatch(r'(\d+(?:\.\d+)?)([a-z]*)', w)
    if m and m.group(2) in UNITS: return max(1, round(float(m.group(1)) * UNITS[m.group(2)])), 1
    if m and not m.group(2):
        if nxt in UNITS: return max(1, round(float(m.group(1)) * UNITS[nxt])), 2
        if nxt is not None and nxt not in WHEN: return None, 0
        return max(1, round(float(m.group(1)))), 1
    mins = _minutes(w)
    return (mins, 1) if mins else (None, 0)


def maintenance_args(words, now=None):
    """The maintenance command's words: the time words first (in, at, now, after-batches, for), then the reason, taken
    verbatim from its first word on, so a reason's own words ("update now available") are never read as times.
    -> (start, after_batches, minutes, reason); ValueError with the usage when a time word's value cannot be read or no
    start is given."""
    now = now or time.time()
    start, after, minutes, i = None, False, 30, 0
    while i < len(words):
        w = words[i].lower()
        if w in ('in', 'for'):
            d, n = _duration(words, i + 1)
            if d is None: raise ValueError(f'{w} needs a duration (15m, 2h, 1.5h, 90 min): {MAINT_USAGE}')
            if w == 'in': start = now + 60 * d
            else: minutes = d
            i += 1 + n; continue
        if w == 'at':
            at = _at(words[i + 1]) if i + 1 < len(words) else None
            if at is None: raise ValueError(f'at needs a time (20:30): {MAINT_USAGE}')
            start, i = at, i + 2; continue
        if w == 'now': start, i = now, i + 1; continue
        if w in ('after-batches', 'after'): after, i = True, i + 1; continue
        break
    if start is None and not after: raise ValueError(f'say when: {MAINT_USAGE}')
    return start, after, minutes, ' '.join(words[i:])


def _at(word):
    """'20:30' -> that time today, or tomorrow when it has passed; None when it is not a time."""
    m = re.fullmatch(r'(\d{1,2}):(\d\d)', word or '')
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59: return None
    t = time.localtime()
    at = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, int(m.group(1)), int(m.group(2)), 0, 0, 0, -1))
    return at + 86400 if at <= time.time() else at


def errors_cmd(minutes=1440, trace=False):
    """localmodels errors: the error record, newest first (a repeat within a minute is counted, not repeated)."""
    from . import errors
    rs = errors.recent(minutes, 200)
    span = f'{minutes / 60:g} hours' if minutes >= 120 else f'{minutes:g} minutes'
    if not rs: print(f'no errors recorded in the last {span} ({errors.FILE})'); return 0
    print(f'{len(rs)} error{"s" if len(rs) != 1 else ""} recorded in the last {span}, newest first ({errors.FILE}):')
    for r in rs:
        print(f"  {time.strftime('%d %b %H:%M:%S', time.localtime(r.get('at', 0)))}  {r.get('source')} · {r.get('where')}: {r.get('error')}"
              + (f"  (+{r['repeats']} repeats)" if r.get('repeats') else ''))
        if trace and r.get('trace'): print('      ' + str(r['trace']).strip().replace('\n', '\n      '))
    return 0


def present_cmd(a):
    """localmodels present on [for 2h] [show a,b] | off: screenshot mode (names.py)."""
    from . import demo, names
    words = [x for x in a if x != 'present']
    if words[:1] == ['off']:
        names.present_off(); print('screenshot mode off: every screen shows names as set'); return 0
    if words[:1] == ['on']:
        minutes, keep, i = 120, demo.names() + ['local-models'], 1
        while i < len(words):
            if words[i] == 'for' and i + 1 < len(words) and _minutes(words[i + 1]): minutes = _minutes(words[i + 1]); i += 2; continue
            if words[i] == 'show' and i + 1 < len(words): keep = [x for x in words[i + 1].split(',') if x]; i += 2; continue
            print(f'not understood: {words[i]} (localmodels present on [for 2h] [show a,b])'); return 2
        d = names.set_present(minutes, keep)
        print(f"screenshot mode on until {time.strftime('%H:%M', time.localtime(d['until']))}: screens show {', '.join(d['keep'])} by name, "
              'every other project as "other", no session titles, no error details (localmodels present off ends it)')
        return 0
    d = names.presenting()
    print('screenshot mode on: present.json cannot be read, so every project shows as "other" until it can' if d and d.get('unread')
          else f"screenshot mode on until {time.strftime('%H:%M', time.localtime(d['until']))}, showing {', '.join(d['keep'])}" if d else 'screenshot mode off')
    return 0


def demo_cmd(a):
    """localmodels demo [--minutes 60] [--dry]: a synthetic workload under generic names (demo.py)."""
    from . import demo
    minutes = 60.0
    if '--minutes' in a:
        try: minutes = float(a[a.index('--minutes') + 1])
        except (IndexError, ValueError): print('localmodels demo [--minutes 60] [--dry]'); return 2
    if '--dry' in a:
        model, n, share = demo.plan(minutes)
        print(f"would send {n} requests at once on {model or '(no model loaded)'} for {minutes:g} min, through {llmshare.HUB}: "
              + ', '.join(f'{p[0]} ({share[p[0]]} at once: {p[1]}, {p[2]})' for p in demo.PROJECTS))
        return 0
    if not llmshare.hub_up(fresh=True): print(f'gateway down at {llmshare.HUB}: localmodels start'); return 1
    if '--project' in a:                                  # one project's program, started by the demo itself
        opt = lambda k, d=None: a[a.index(k) + 1] if k in a and a.index(k) + 1 < len(a) else d
        out = demo.run(minutes=minutes, workers=int(opt('--workers', 1)), model=opt('--model'), seed=int(opt('--seed', 0)), only=opt('--project'))
        return 0 if all(v['done'] for v in out.values()) else 1
    return demo.spawn(minutes)


def maintenance_cmd(a):
    """localmodels maintenance [in 15m | at 20:30 | now | after-batches] [for 30m] [reason ...] | off."""
    from . import dash, maint, models
    words = list(a)
    if words[:1] == ['off']:
        for line in models.end_maintenance(): print(line)
        print('maintenance ended: requests are admitted again and the instance manager resumes')
        return 0
    if not words:
        mt = maint.view()
        print('maintenance: ' + (mt['words'] if mt else 'none set'))
        from . import names
        for g in sorted(dash.live_runs().values(), key=lambda g: g['started']):
            p = g
            clash = mt and mt.get('start') and p.get('finish') and p['finish'] > mt['start']
            print(f"  {names.project(g['project'])} · {names.label(g['project'], g['name']) or 'a batch'}: {p['done']} of {p['total'] or '?'}"
                  + (f", done about {finish_words(p['finish'])}" if p.get('finish') else ', no estimate yet')
                  + (' · ends after maintenance starts' if clash else ''))
        return 0
    try: start, after, minutes, why = maintenance_args(words)
    except ValueError as e: print(f'nothing set: {e}'); return 2
    m = maint.announce(start=start, minutes=minutes, why=why, after_batches=after)
    print('set: ' + maint.words(m))
    print('  every gateway response now carries X-Hub-Maintenance; the dashboard, `localmodels`, the status tool and the')
    print('  Claude Code hook report it; once active, new requests get 503 + Retry-After and the instance manager pauses')
    from . import names
    for g in sorted(dash.live_runs().values(), key=lambda g: g['started']):
        if m.get('start') and g.get('finish') and g['finish'] > m['start']:
            print(f"  note: {names.project(g['project'])} · {names.label(g['project'], g['name']) or 'a batch'} is due to finish about {finish_words(g['finish'])}, after it starts")
    if m['phase'] != 'on': return 0
    rows, ok = llmshare.loaded(fresh=True, sure=True)
    if ok: maint.freeze(llmshare.family(r['id']) for r in rows)
    n = len(llmshare.inflight())
    if n: print(f'waiting for {n} active requests to complete (up to 10 min) ...')
    if quiet(wait=600, still=3): print('quiet: nothing is being answered. Go ahead. When done: localmodels maintenance off')
    else: print(f'{len(llmshare.inflight())} requests are still being answered after 10 min; they finish on their own. When done: localmodels maintenance off')
    return 0


# ---------------------------------------------------------------- releases and the supervisor
def release_sound(dest, digest):
    """Whether an existing release still has exactly the deployed content and metadata its digest names."""
    from . import dash, supervisor
    if os.path.islink(dest): return False
    try:
        info = json.load(open(os.path.join(dest, 'RELEASE.json')))
        if info.get('digest') != digest or dash.deploy_digest(dest) != digest: return False
        if info.get('supervisor') != supervisor.supervisor_digest(dest): return False
        for rel, field, default in (('localmodels/llmshare.py', 'STATE_PROTOCOL', llmshare.STATE_PROTOCOL),
                                    ('localmodels/supervisor.py', 'CHANNEL', supervisor.CHANNEL)):
            m = re.search(rf'^{field}\s*=\s*(\d+)', open(os.path.join(dest, rel)).read(), re.M)
            if info.get(field.lower()) != (int(m.group(1)) if m else default): return False
        return not any(os.path.islink(os.path.join(dest, rel)) for rel in dash.deploy_files(dest))
    except (OSError, ValueError, TypeError, AttributeError): return False


def build_release(root=None, shared=None):
    """releases/<D>: an immutable copy of the files a gateway runs (dash.deploy_files) and its RELEASE.json {digest,
    version, state_protocol, channel, supervisor, built}, built in releases/.tmp-<D>-<pid>/ and renamed into place; an
    existing D is reused. -> its folder."""
    from . import dash, supervisor
    root, shared = root or HOME, shared or llmshare.SHARED
    d = dash.deploy_digest(root)
    dest = os.path.join(shared, 'releases', d)
    if os.path.isfile(os.path.join(dest, 'RELEASE.json')):
        if not release_sound(dest, d):
            raise RuntimeError(f'existing release {d} differs from its contents or metadata; move it aside and install again')
        return dest
    tmp = os.path.join(shared, 'releases', f'.tmp-{d}-{os.getpid()}')
    shutil.rmtree(tmp, ignore_errors=True)
    for rel in dash.deploy_files(root):
        os.makedirs(os.path.dirname(os.path.join(tmp, rel)), exist_ok=True)
        shutil.copy2(os.path.join(root, rel), os.path.join(tmp, rel))
    if dash.deploy_digest(tmp) != d:
        shutil.rmtree(tmp, ignore_errors=True)
        raise RuntimeError(f'the copy differs from {root} (a file changed while it was copied): run install again')
    def stated(rel, name, default):                          # the release's own value, read from its files (not this process's)
        m = re.search(rf'^{name}\s*=\s*(\d+)', open(os.path.join(tmp, rel)).read(), re.M) if os.path.exists(os.path.join(tmp, rel)) else None
        return int(m.group(1)) if m else default
    version = re.search(r"^VERSION\s*=\s*['\"]([^'\"]+)", open(os.path.join(tmp, 'localmodels', '__init__.py')).read(), re.M)
    with open(os.path.join(tmp, 'RELEASE.json'), 'w') as f:
        json.dump(dict(digest=d, version=version.group(1) if version else VERSION, state_protocol=stated('localmodels/llmshare.py', 'STATE_PROTOCOL', llmshare.STATE_PROTOCOL),
                       channel=stated('localmodels/supervisor.py', 'CHANNEL', supervisor.CHANNEL), supervisor=supervisor.supervisor_digest(tmp),
                       built=round(time.time(), 1)), f)
    try: os.rename(tmp, dest)
    except OSError:
        shutil.rmtree(tmp, ignore_errors=True)
        if not os.path.isfile(os.path.join(dest, 'RELEASE.json')): raise          # else another install built it meanwhile
    if not release_sound(dest, d): raise RuntimeError(f'release {d} failed its final content and metadata check')
    return dest


def supervisor_call(op, timeout=300, say=None, **fields):
    """One operation on the running supervisor's control socket (status, deploy, restart, rollback, upgrade). Its progress
    lines go to say(words). -> its final reply {done, ok, ...}, or None when no supervisor answers."""
    import socket
    path = (llmshare.supervisor() or {}).get('sock')
    if not path: return None
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(timeout)
    try:
        s.connect(path)
        s.sendall((json.dumps(dict(op=op, **fields)) + '\n').encode())
        buf = b''
        while True:
            x = s.recv(65536)
            if not x: return None
            buf += x
            while b'\n' in buf:
                line, buf = buf.split(b'\n', 1)
                try: m = json.loads(line)
                except ValueError: continue
                if m.get('done'): return m
                if say and m.get('progress'): say(m['progress'])
    except OSError: return None
    finally: s.close()


def sweep_workers(grace=5.0):
    """After a bootout: SIGTERM every registered gateway whose lock is still held (an adopted worker is not launchd's
    child), SIGKILL what is left after `grace` seconds. -> how many were signalled."""
    import signal as _signal
    pids = [r['pid'] for r in llmshare.live_gateways() if r['pid'] != os.getpid()]
    for pid in pids:
        try: os.kill(pid, _signal.SIGTERM)
        except OSError: pass
    end = time.time() + grace
    while time.time() < end and [r for r in llmshare.live_gateways() if r['pid'] in pids]:
        time.sleep(0.2); llmshare._live.clear(); llmshare._gw['at'] = 0.0
    for r in llmshare.live_gateways():
        if r['pid'] in pids:
            try: os.kill(r['pid'], _signal.SIGKILL)
            except OSError: pass
    return len(pids)


def off_cmd(a):
    """localmodels off [--peers] [--force] [reason ...]: switch off (to peers only), then wait (up to 10 min) for the
    instance manager's unload."""
    from . import maint, models
    code, body = models.switch_off('--force' in a, ' '.join(x for x in a if not x.startswith('--')), peers_only='--peers' in a)
    if code != 200: print(f"nothing switched off: {body.get('error')}"); return 3
    print(maint.words(maint.read()))
    if body.get('note') and ('peer' in body['note'] or body['note'].startswith('requests now')): print('  ' + body['note'])
    end, last = time.time() + 600, None
    while time.time() < end:
        off = maint.switched_off()
        if not off: print('switched on again meanwhile'); return 0
        if off.get('unloaded'): break
        did = models.off_pass(off)                           # the gateway's instance manager does the same; the swap lock keeps one at a time
        if did and did != last: print('  ' + '; '.join(did)); last = did
        if (maint.switched_off() or {}).get('unloaded'): break
        time.sleep(2)
    off = maint.switched_off() or {}
    rows = llmshare.loaded(fresh=True, force=True)
    print('switched off: ' + (f"still listed: {', '.join(r['id'] for r in rows)}" if rows else 'no instance loaded')
          + ('' if off.get('unloaded') else ' (the unload is still pending: the instance manager keeps trying)') + '. Turn on: localmodels on')
    return 0 if off.get('unloaded') and not rows else 1


def opportunistic_cmd(a):
    """localmodels opportunistic [<project> [<run>] [--off]]: the record the gateway reads (runs.classify), written here, so
    it works with the gateway down too."""
    from . import names, runs
    words = [x for x in a if not x.startswith('--')]
    shown = lambda r: names.project(r['project']) + (' · ' + (names.label(r['project'], r['run']) or 'one run') if r.get('run') else ' (every request)')
    if not words:
        if '--off' in a: print('localmodels opportunistic <project> [<run>] --off'); return 2
        why = runs.capacity(fresh=True)
        now = f'deferred on this Mac now: {why}' if why else 'can run here now'
        recs = runs.opportunistic()
        if not recs: print(f"nothing is classified as opportunistic (such work {'is ' + now if why else now})"); return 0
        for r in recs: print(f"opportunistic: {shown(r)} · {now}")
        return 0
    if len(words) > 2: print('localmodels opportunistic <project> [<run>] [--off]: a run name with spaces goes in quotes'); return 2
    project, run = llmshare.clean(words[0], 80), (llmshare.clean(words[1], 80) or None) if len(words) > 1 else None   # as the record stores them
    if '--off' in a:
        try: gone = runs.unclassify(project, run)
        except ValueError as e: print(e); return 2
        still = runs.opportunistic_for(project, run)
        if gone: print('ordinary again: ' + '; '.join(shown(r) for r in gone))
        if still: print(f"still opportunistic: {shown(still)} (localmodels opportunistic {project} --off)"); return 1
        if not gone: print(f"not classified: {project}{' · ' + run if run else ''}"); return 1
        return 0
    try: rec, new = runs.classify(project, run)
    except ValueError as e: print(e); return 2
    why = runs.capacity(fresh=True)
    print(('opportunistic: ' if new else 'already opportunistic: ') + shown(rec) + '. Requests no person waits on run here while this Mac has '
          'spare capacity for such work (localmodels profile); otherwise they go to a peer that serves the model, or wait at the gateway. '
          'Those answering finish. ' + (f'Deferred on this Mac now: {why}' if why else 'It can run here now.'))
    return 0


def pause_cmd(verb, a):
    """localmodels pause [<project> [<run>]] [--why reason] | resume <project> [<run>], or either with --session ID: the
    record the gateway reads (runs.py), written here, so it works with the gateway down too."""
    from . import dash, names, runs
    why = a[a.index('--why') + 1] if '--why' in a and a.index('--why') + 1 < len(a) else ''
    if '--session' in a:
        sid = a[a.index('--session') + 1]
        if '--run-id' in a or positional(verb, a): print(f'localmodels {verb} --session ID takes no project, run or --run-id'); return 2
        if verb == 'resume':
            gone = runs.resume_session(sid)
            if not gone: print(f'not paused: session {sid}'); return 1
            print('resumed: ' + '; '.join(names.pause_words(p) for p in gone)); return 0
        harness, seen = dash.session_facts(sid)
        try: rec, new = runs.pause_session(sid, harness, why, seen)
        except ValueError as e: print(e); return 2
        print(('paused: ' if new else 'already paused: ') + names.pause_words(rec)
              + '. Requests answering now finish; the rest wait at the gateway until: ' + runs.resume_words(rec))
        return 0
    if '--run-id' in a or verb == 'inspect':
        import argparse
        parser = argparse.ArgumentParser(prog='localmodels ' + verb)
        parser.add_argument('--run-id', required=True)
        if verb == 'pause': parser.add_argument('--why', default='')
        args = parser.parse_args(a)
        try:
            if verb == 'pause': runs.pause(None, why=args.why, run_id=args.run_id)
            if verb == 'resume': runs.resume(None, run_id=args.run_id)
            print(json.dumps(runs.inspect(args.run_id), indent=2))
            return 0
        except ValueError as e: print(e); return 2
    words = [x for i, x in enumerate(a) if not x.startswith('--') and not (i and a[i - 1] == '--why')]
    if not words:
        if verb == 'resume': print('localmodels resume <project> [<run>] | --session ID  (localmodels pause lists the pauses)'); return 2
        ps = runs.pauses() + runs.session_pauses()
        if not ps: print('nothing is paused'); return 0
        quiet = names.private_sessions(llmshare.inflight())
        for p in ps:
            shown = names.pause(p, quiet=quiet)
            print(f"paused: {names.view_words(shown)}" + (f" ({shown['why']})" if shown['why'] else '') + f" · {runs.resume_words(p)}")
        return 0
    if len(words) > 2: print(f'localmodels {verb} <project> [<run>]: a run name with spaces goes in quotes'); return 2
    project, run = words[0], words[1] if len(words) > 1 else None
    if verb == 'pause':
        try: rec, new = runs.pause(project, run, why)
        except ValueError as e: print(e); return 2
        print(('paused: ' if new else 'already paused: ') + names.pause_words(rec)
              + '. Requests answering now finish; the rest wait at the gateway until: localmodels resume ' + project + (f' {run}' if run else ''))
        return 0
    gone = runs.resume(project, run)
    still = runs.paused_for(project, run)
    if gone: print('resumed: ' + '; '.join(names.pause_words(p) for p in gone))
    if still: print(f'still paused: {names.pause_words(still)} (localmodels resume {project})'); return 1
    if not gone: print(f"not paused: {project}{' · ' + run if run else ''}"); return 1
    return 0


def claims_cmd():
    """localmodels claims: which coding session works in which checkout and the files it holds (claims.view, the same as GET /hub/claims), read here,
    so it works with the gateway down too."""
    from . import claims
    v = claims.view()
    if not v['configured']: print('claims: no claims folder is set (models.json "claims": {"dir": <folder>}; GUIDE.md, "Claims")')
    else:
        print(f"claims here: {len(v['here'])} live" if v['here'] else 'claims here: none live')
        for c in v['here']:
            print('  ' + claims.words(c))
            if c.get('release'): print(f"    release: {c['release']}")
        if v['left']: print(f"no longer live, still on file: {len(v['left'])} (each holds nothing; its release command tidies it up)")
        for c in v['left']:
            print('  ' + claims.words(c, verb='worked in'))
            if c.get('release'): print(f"    release: {c['release']}")
        if v['refusals']: print(f"refused in the last hour: {len(v['refusals'])}")
        for r in v['refusals']: print('  ' + claims.refusal_words(r))
    for p in v['peers']:
        cs = p.get('claims')
        if cs is None: print(f"peer {p['name']}: {'no claims reported (a hub from before claims, or none set up there)' if p.get('state') in ('up', 'maintenance') else 'state ' + str(p.get('state'))}"); continue
        print(f"peer {p['name']}: {len(cs)} live" if cs else f"peer {p['name']}: none live")
        for c in cs:
            print('  ' + claims.words(c))
            if c.get('release'): print(f"    release there: {c['release']}")
    return 0


def on_cmd():
    from . import maint, models
    for line in models.switch_on(): print(line)
    rows = llmshare.loaded(fresh=True, force=True)
    print('loaded now: ' + (', '.join(r['id'] for r in rows) or 'nothing') + ' (the instance manager adds the other replicas within 20 s)')
    return 1 if maint.switched_off() else 0


def door(verb, a=()):
    uid = f'gui/{os.getuid()}'
    if sandboxed(): print(f'nothing done: {sandboxed()}'); return 2
    if verb == 'start' and _loaded() and llmshare.hub_up(fresh=True): print(f'gateway already listening on {llmshare.HUB}'); return 0
    sup = llmshare.supervisor()
    if verb in ('restart', 'rollback') and sup and '--cold' not in a:   # a handoff: no quiet gate, nothing refused or cut
        from . import deploy, routing                             # its warm-up may take STRETCH times longer on a saturated CPU
        r = supervisor_call(verb, timeout=deploy.READY_MAX * routing.STRETCH + 120, say=lambda w: print('  ' + w))
        if verb == 'rollback' and r and r.get('ok'):
            target = r.get('release') or sup.get('last_good')
            if not deploy.serving(target, deploy.UPGRADE_WAIT, r.get('supervisor')):
                print(f'rollback to {target} could not be verified: localmodels check'); return 1
        print((r or {}).get('words') or (r or {}).get('why') or 'no answer from the supervisor')
        return 0 if r and r.get('ok') else 3 if r and r.get('saturated') is not None else 1
    if verb == 'rollback': print('rollback needs the supervisor (an install with releases)'); return 1
    if verb in ('stop', 'restart') and _loaded() and '--now' not in a and not quiet():
        print(f'gateway busy ({len(llmshare.inflight())} requests in flight for 90 s): left running; retry when idle, or --now')
        return 3
    if verb in ('stop', 'restart') and (_loaded() or sup):   # never under a load or a recycle half done (install does the same)
        with llmshare.swapping(wait=120) as got:
            if not got: print('a swap or a reload is under way: gateway left running; retry in a moment'); return 3
            if verb == 'stop' or sup:                        # restart --cold: a new run (load_at_start applies)
                r = _bootout() if _loaded() else None
                n = sweep_workers()                          # an adopted worker is not launchd's child
                if verb == 'stop':
                    print(('gateway stopped until the next login (localmodels start)' if r is None or r.returncode == 0 else r.stderr.strip()) + (f'; {n} workers ended' if n else ''))
                    return r.returncode if r is not None else 0
            if not os.path.exists(PLIST): print('not installed: localmodels install'); return 1
            r = _launchctl('kickstart', '-k', f'{uid}/{LABEL}') if _loaded() else _launchctl('bootstrap', uid, PLIST)
    elif verb == 'stop': print('gateway not running'); return 0
    elif not os.path.exists(PLIST): print('not installed: localmodels install'); return 1
    elif verb == 'start': r = _launchctl('kickstart', f'{uid}/{LABEL}') if _loaded() else _launchctl('bootstrap', uid, PLIST)   # never -k: a running door is left alone
    else: r = _launchctl('bootstrap', uid, PLIST)
    up = any(llmshare.hub_up(fresh=True) or time.sleep(0.5) for _ in range(30))
    print(f"gateway {'listening on ' + llmshare.HUB if up else 'not responding: see ' + os.path.join(LOGS, 'gateway.log')}")
    return 0 if up else 1


# ---------------------------------------------------------------- the self-test
def _suite(argv, timeout=300):
    """One sandbox suite, run in a process group of its own: past its timeout the whole group is killed, so the gateways
    and helpers it started end with it (subprocess.run's timeout kills the suite alone, and they lived on as orphans).
    The timeout runs STRETCH times longer while this Mac's CPU is saturated (routing.Patience): with every core held by
    another program's work, the supervisor suite took 523 s against its 300. -> a CompletedProcess; raises
    subprocess.TimeoutExpired."""
    from . import routing
    p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    patience = routing.Patience(timeout)
    while True:
        try: out, err = p.communicate(timeout=1); break
        except subprocess.TimeoutExpired:
            if not patience.over(): continue
            try: os.killpg(p.pid, signal.SIGKILL)
            except OSError: pass                              # not recorded: the group has already gone
            try: p.communicate(timeout=10)
            except subprocess.TimeoutExpired: pass            # not recorded: a process outside the group holds its output open
            raise subprocess.TimeoutExpired(argv, round(patience.waited()))
    return subprocess.CompletedProcess(argv, p.returncode, out, err)


# Receipts: a suite that passed on this code, by this Python, need not run again before a push. The code is the checkout
# as git would commit it (tracked and new files, ignored ones left out), with the release's version stamp read as one
# value, so a check run before `localmodels commit` holds for the tagged release. Kept in receipts/ in the state folder.
UNSTAMP = (('localmodels/__init__.py', r"^VERSION = '[^']*'$", "VERSION = ''"), ('.claude-plugin/plugin.json', r'^  "version": "[^"]*",$', '  "version": "",'))


def code_digest(root=None):
    """A digest of the checkout's contents as git would commit them, the version stamp left out; None outside git."""
    import hashlib, tempfile
    root = root or HOME
    try:
        with tempfile.TemporaryDirectory(prefix='localmodels-receipt-') as d:
            env = {**os.environ, 'GIT_INDEX_FILE': os.path.join(d, 'index')}
            run = lambda *a: subprocess.run(['git', '-C', root, *a], env=env, capture_output=True, text=True, timeout=60, check=True).stdout
            run('read-tree', 'HEAD'); run('add', '-A')
            listing = run('ls-files', '-s')
        stamped = {p for p, _, _ in UNSTAMP}
        h = hashlib.sha256('\n'.join(l for l in listing.split('\n') if l.split('\t')[-1] not in stamped).encode())
        for path, pattern, value in UNSTAMP:                  # the stamped files by their contents, the version left out
            try:
                with open(os.path.join(root, path)) as f: h.update(re.sub(pattern, value, f.read(), flags=re.M).encode())
            except OSError: h.update(b'-')
        return h.hexdigest()
    except (OSError, subprocess.SubprocessError): return None


def _interp(exe):
    try: return exe + ' ' + subprocess.run([exe, '-c', 'import sys; print(sys.version)'], capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError): return None


def _receipt_path(digest, name, interp):
    import hashlib
    return os.path.join(llmshare.SHARED, 'receipts', hashlib.sha256(f'{digest}\n{name}\n{interp}'.encode()).hexdigest()[:32] + '.json')


def receipt(digest, name, interp):
    """The receipt of a pass of this suite on this code by this Python, or None; one that cannot be read whole is none."""
    if not (digest and interp): return None
    try:
        with open(_receipt_path(digest, name, interp)) as f: r = json.load(f)
    except (OSError, ValueError, RecursionError): return None
    if not (isinstance(r, dict) and r.get('digest') == digest and r.get('name') == name and r.get('interp') == interp): return None
    at = r.get('at')
    if isinstance(at, bool) or not isinstance(at, (int, float)) or not isinstance(r.get('note'), str): return None
    try: time.localtime(at)
    except (OverflowError, OSError, ValueError): return None
    return r


def drop_receipt(digest, name, interp):
    """Remove the receipt of this suite on this code by this Python, after a run of it that did not pass."""
    if not (digest and interp): return
    try: os.unlink(_receipt_path(digest, name, interp))
    except FileNotFoundError: pass
    except OSError as e: print(f'  (could not remove the receipt of {name}: {e})')   # not recorded: shown to the person running the command


def keep_receipt(digest, name, interp, note):
    if not (digest and interp): return
    d = os.path.join(llmshare.SHARED, 'receipts')
    try:
        os.makedirs(d, exist_ok=True)
        llmshare._write(_receipt_path(digest, name, interp), dict(digest=digest, name=name, interp=interp, note=note, at=time.time()))
        old = sorted((os.path.join(d, f) for f in os.listdir(d)), key=os.path.getmtime)[:-500]   # the newest 500 are kept
        for f in old: os.unlink(f)
    except OSError: pass                                      # not recorded: a receipt only saves time


def _held_at(at, now=None):
    """When a receipt's pass was: its time today, its date and time before; a receipt has no age limit."""
    when = time.localtime(at)
    return time.strftime('%H:%M' if when[:3] == time.localtime(now)[:3] else '%Y-%m-%d %H:%M', when)


SUITES = "the hub's sandbox tests"                       # the run each suite's time is kept under (timings.py)


def run_tests(quiet=False, reuse=False):
    """The sandbox tests (no model touched): -> [(name, ok, last line or the failures)]. Each pass leaves a receipt;
    with reuse (the check and the push), a suite with a receipt for this code and this Python is not run again. Each
    suite's estimate is said before it runs (unless quiet) and its time kept after; the whole pass's time is kept when
    every suite ran."""
    from . import timings
    out, began, every = [], time.time(), [True]
    digest = code_digest()
    interp = _interp(PY)
    def held(name, interp):
        r = receipt(digest, name, interp) if reuse else None
        if r: out.append((name, True, f"{r['note']} (held: passed on this code at {_held_at(r['at'])})"))
        if r: every[0] = False
        return bool(r)
    def suite(name, argv):
        if not quiet: print(f'  step: {name}, {timings.words(timings.estimate(name, SUITES))}', flush=True)
        t0, load = time.time(), os.getloadavg()[0]
        p = _suite(argv)
        timings.record(name, time.time() - t0, p.returncode, SUITES, load=load)
        return p
    if not (quiet or reuse): print(f'  {SUITES}: {timings.words(timings.estimate(SUITES))}', flush=True)
    for name in TESTS:
        path = os.path.join(HOME, 'tests', name)
        if not os.path.exists(path):                          # a listed suite that is gone fails the gate; a copy with no tests/ has none to run
            if os.path.isdir(os.path.join(HOME, 'tests')): out.append((name, False, 'listed in cli.TESTS but missing from tests/'))
            continue
        if held(name, interp): continue
        try: p = suite(name, [PY, path])
        except subprocess.SubprocessError as e: out.append((name, False, str(e))); drop_receipt(digest, name, interp); continue
        fails = [l.strip()[5:] for l in p.stdout.split('\n') if l.strip().startswith('FAIL')]
        last = (p.stdout.strip().split('\n') or [''])[-1]
        out.append((name, p.returncode == 0, last if not fails else '; '.join(fails)[:300] if p.returncode else last))
        if p.returncode and not fails: out[-1] = (name, False, (p.stderr.strip().split('\n') or ['?'])[-1][:300])
        if p.returncode == 0: keep_receipt(digest, name, interp, last)
        else: drop_receipt(digest, name, interp)
    old = '/usr/bin/python3'                                  # also check handoffs and SQLite batch recovery on the system Python
    if os.path.exists(old) and os.path.realpath(old) != os.path.realpath(PY):
        try: ok39 = subprocess.run([old, '-c', 'import sys; sys.exit(sys.version_info < (3, 9))'], capture_output=True, timeout=30).returncode == 0
        except (OSError, subprocess.SubprocessError): ok39 = False
        interp39 = _interp(old) if ok39 else None
        for name in (n for n in TESTS if n in ('test_batches.py', 'test_handoff.py', 'test_supervisor.py')) if ok39 else ():
            path = os.path.join(HOME, 'tests', name)
            if not os.path.exists(path): continue
            if held(name[:-3] + ' under 3.9.py', interp39): continue
            try: p = suite(name[:-3] + ' under 3.9.py', [old, path])
            except subprocess.SubprocessError as e:
                out.append((name[:-3] + ' under 3.9.py', False, str(e))); drop_receipt(digest, name[:-3] + ' under 3.9.py', interp39); continue
            fails = [l.strip()[5:] for l in p.stdout.split('\n') if l.strip().startswith('FAIL')]
            last = (p.stdout.strip().split('\n') or [''])[-1]
            out.append((name[:-3] + ' under 3.9.py', p.returncode == 0, '; '.join(fails)[:300] if fails else last))
            if p.returncode == 0: keep_receipt(digest, name[:-3] + ' under 3.9.py', interp39, last)
            else: drop_receipt(digest, name[:-3] + ' under 3.9.py', interp39)
    if swiftc() and os.path.exists(os.path.join(HOME, 'app', 'tests', 'main.swift')):
        swift = _interp_swift()
        if not held('test_menubar.swift', swift):
            if not quiet: print(f"  step: test_menubar.swift, {timings.words(timings.estimate('test_menubar.swift', SUITES))}", flush=True)
            t0, load = time.time(), os.getloadavg()[0]
            out.append(app_tests())
            timings.record('test_menubar.swift', time.time() - t0, 0 if out[-1][1] else 1, SUITES, load=load)
            if out[-1][1]: keep_receipt(digest, 'test_menubar.swift', swift, out[-1][2])
            else: drop_receipt(digest, 'test_menubar.swift', swift)
    if every[0] and out: timings.record(SUITES, time.time() - began, 0 if all(x[1] for x in out) else 1)
    return out


def _interp_swift():
    try: return 'swiftc ' + subprocess.run([swiftc(), '--version'], capture_output=True, text=True, timeout=60).stdout.strip().split('\n')[0]
    except (OSError, subprocess.SubprocessError): return None


# ---------------------------------------------------------------- the menu-bar app (app/)
APP_ID = 'com.haedolabs.localmodels'
APP_BUNDLE = os.path.expanduser('~/Applications/Local Models Hub.app')
APP_EXE = 'LocalModelsHub'


def swiftc():
    """The Command Line Tools' Swift compiler, or None when they are not installed."""
    w = shutil.which('swiftc')
    if w: return w
    try: p = subprocess.run(['xcrun', '-f', 'swiftc'], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError): return None
    return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else None


def app_tests():
    """The app's state logic (app/Glance.swift) against its fixture snapshots, and its menu kept in place (app/Menu.swift)
    with real menu items. -> (name, ok, last line or the failures)."""
    import tempfile
    name = 'test_menubar.swift'
    with tempfile.TemporaryDirectory(prefix='localmodels-app-') as d:
        exe = os.path.join(d, 'tests')
        try:
            b = subprocess.run([swiftc(), '-swift-version', '5', *(os.path.join(HOME, 'app', f) for f in ('Glance.swift', 'Menu.swift', 'ExtensionIO.swift', 'tests/main.swift')), '-o', exe],
                               capture_output=True, text=True, timeout=300)
            if b.returncode: return (name, False, 'build failed: ' + (b.stderr.strip().split('\n') or ['?'])[0][:300])
            p = subprocess.run([exe], capture_output=True, text=True, timeout=60)
        except subprocess.SubprocessError as e: return (name, False, str(e))
    fails = [l.strip()[5:] for l in p.stdout.split('\n') if l.strip().startswith('FAIL')]
    return (name, p.returncode == 0, '; '.join(fails)[:300] if fails else (p.stdout.strip().split('\n') or [''])[-1])


def app_installed():
    """The installed app's version, or None when it is not installed."""
    try:
        with open(os.path.join(APP_BUNDLE, 'Contents', 'Info.plist'), 'rb') as f: return plistlib.load(f).get('CFBundleShortVersionString') or '?'
    except (OSError, ValueError, plistlib.InvalidFileException): return None


def app_quit():
    subprocess.run(['pkill', '-x', APP_EXE], capture_output=True)
    for _ in range(30):
        if subprocess.run(['pgrep', '-x', APP_EXE], capture_output=True).returncode: return
        time.sleep(0.2)


def app_cmd(a):
    """localmodels app install | uninstall: the menu-bar app, built on this Mac from app/ (no signing needed: a local
    build carries no quarantine attribute), in ~/Applications."""
    w = [x for x in a if not x.startswith('--')]
    verb = w[0] if w else ''
    if verb not in ('install', 'uninstall'):
        v = app_installed()
        print(f'menu-bar app: ' + (f'{v} installed at {APP_BUNDLE}' + (' (running)' if not subprocess.run(['pgrep', '-x', APP_EXE], capture_output=True).returncode else ' (not running)')
                                    if v else 'not installed') + '\n  localmodels app install | uninstall')
        return 0 if verb == '' else 2
    if sandboxed(): print(f'nothing done: {sandboxed()}'); return 2
    if verb == 'uninstall':
        if not app_installed(): print('menu-bar app: not installed'); return 0
        subprocess.run([os.path.join(APP_BUNDLE, 'Contents', 'MacOS', APP_EXE), '--unregister-login'], capture_output=True, timeout=30)
        app_quit(); shutil.rmtree(APP_BUNDLE, ignore_errors=True)
        print(f'menu-bar app removed ({APP_BUNDLE}), with its login item'); return 0
    sc = swiftc()
    if not sc: print('menu-bar app: needs the Command Line Tools (swiftc): xcode-select --install'); return 2
    name, good, note = app_tests()
    if not good: print(f'menu-bar app not installed: its tests fail: {note}'); return 1
    import tempfile
    os.makedirs(os.path.dirname(APP_BUNDLE), exist_ok=True)
    stage = tempfile.mkdtemp(prefix='.localmodels-app-', dir=os.path.dirname(APP_BUNDLE))
    try:
        app = os.path.join(stage, 'Local Models Hub.app'); macos, res = os.path.join(app, 'Contents', 'MacOS'), os.path.join(app, 'Contents', 'Resources')
        os.makedirs(macos); os.makedirs(res)
        b = subprocess.run([sc, '-O', '-swift-version', '5', '-target', f'{os.uname().machine}-apple-macos13.0',
                            *(os.path.join(HOME, 'app', f) for f in ('Glance.swift', 'Menu.swift', 'ExtensionIO.swift', 'main.swift')), '-o', os.path.join(macos, APP_EXE)],
                           capture_output=True, text=True, timeout=600)
        if b.returncode: print('menu-bar app: build failed:\n' + b.stderr.strip()[-1500:]); return 1
        icon = subprocess.run(['sips', '-s', 'format', 'icns', os.path.join(HOME, 'brand', 'logo-1024.png'), '--out', os.path.join(res, 'AppIcon.icns')],
                              capture_output=True, text=True, timeout=60)
        cli = os.path.realpath(sys.argv[0]) if os.path.basename(sys.argv[0]) == 'localmodels' else os.path.join(HOME, 'bin', 'localmodels')
        with open(os.path.join(app, 'Contents', 'Info.plist'), 'wb') as f:
            plistlib.dump(dict(CFBundleIdentifier=APP_ID, CFBundleName='Local Models Hub', CFBundleDisplayName='Local Models Hub', CFBundleExecutable=APP_EXE,
                               CFBundlePackageType='APPL', CFBundleShortVersionString=VERSION, CFBundleVersion=VERSION, LSMinimumSystemVersion='13.0',
                               LSUIElement=True, NSHighResolutionCapable=True, LMHubURL=llmshare.HUB, LMHubCLI=cli, LMHubState=llmshare.SHARED,
                               **({'CFBundleIconFile': 'AppIcon'} if icon.returncode == 0 else {})), f)
        s = subprocess.run(['codesign', '--force', '--sign', '-', app], capture_output=True, text=True, timeout=120)
        if s.returncode: print('menu-bar app: ad-hoc signing failed: ' + s.stderr.strip()[-300:]); return 1
        was = app_installed()
        app_quit()
        if os.path.exists(APP_BUNDLE): shutil.rmtree(APP_BUNDLE)
        os.rename(app, APP_BUNDLE)
    finally: shutil.rmtree(stage, ignore_errors=True)
    subprocess.run(['open', APP_BUNDLE], capture_output=True)
    print(f"menu-bar app {VERSION} {'replaced ' + was if was else 'installed'}: {APP_BUNDLE} (built here, signed ad hoc; its tests: {note})")
    print('  running in the menu bar; Launch at login is in its menu')
    return 0


def ext_cmd(a):
    """localmodels ext [check]: the extensions the menu-bar app draws, each one's menu answering or not; check reads every
    manifest and the menu it serves against the protocol (localmodels/extensions.py)."""
    from . import extensions as ex
    w = [x for x in a if not x.startswith('--')]
    verb = w[0] if w else ''
    if verb not in ('', 'check'): print('localmodels ext [check]'); return 2
    found = ex.load()
    if not found:
        print(f'no extensions ({ex.DIR}): a program joins the menu-bar app by writing a manifest there (GUIDE.md, "Extensions")'); return 0
    bad = 0
    for x in found:
        m = x['manifest'] if isinstance(x['manifest'], dict) else {}
        label = (m.get('name') or x['file']) + (f" — {m['title']}" if m.get('title') else '') + (f" {m['version']}" if m.get('version') else '')
        probs = list(x['problems'])
        menu, why = (ex.fetch_menu(m) if not probs else (None, 'manifest not sound'))
        if verb == 'check' and menu is not None: probs += [f'menu: {p}' for p in ex.validate_menu(menu, m)]
        state = 'answering' if menu is not None else f'not answering ({why})'
        print(f"  {label}: {state}" + (f" · {m.get('menu')}" if m.get('menu') else '') + (f" · {len(probs)} problem{'s' if len(probs) != 1 else ''}" if probs else ''))
        for p in probs[:12]: print(f'      {p}')
        bad += bool(probs) or (verb == 'check' and menu is None)
    if verb == 'check': print(f"extensions: {len(found)}, {bad} with a problem" if bad else f'extensions: {len(found)}, all sound')
    return 1 if (verb == 'check' and bad) else 0


def lmstudio_up():
    from . import models
    try: return models.server_up()
    except Exception: return False                         # not recorded: the check prints what it finds


def readiness_probe(rows):
    ready = [r for r in rows if r['state'] != 'LOADING']
    chat = llmshare.chat_rows(ready)
    if chat:
        return 'chat/completions', dict(model=chat[0]['id'], messages=[{'role': 'user', 'content': 'Say OK.'}], max_tokens=5), 'choices'
    if ready: return 'embeddings', dict(model=ready[0]['id'], input='OK'), 'data'
    return None


def check(fresh=False):
    """The self-test: the sandbox suites (each held on its receipt for this code and this Python unless fresh), then
    live checks against the installed gateway, which always run."""
    from . import crashes, dash, mcp_server, whois
    ok = []
    def t(name, good, note=''): ok.append(good); print(f"  {'ok  ' if good else 'FAIL'} {name}" + (f': {note}' if note else ''))
    t('gateway responds', llmshare.hub_up(fresh=True), llmshare.HUB)
    try:
        page = llmshare.urlopen(llmshare.HUB + '/', timeout=5).read()
        snap = json.load(llmshare.urlopen(llmshare.HUB + '/hub/snapshot', timeout=30))
        t('the dashboard answers', NAME.encode() in page and b'__HUB_NAME__' not in page and 'lmstudio' in snap, f'{llmshare.HUB}/ (localmodels open)')
    except (OSError, ValueError) as e: t('the dashboard answers', False, str(e))
    from . import maint as _maint
    if _maint.switched_off() and not lmstudio_up():     # switched off: the gateway starts no LM Studio server, by design
        print("  skip LM Studio check (local models switched off: its server is not started until localmodels on)")
    else:
        try: models = json.load(llmshare.urlopen(llmshare.HUB + '/v1/models', timeout=5)).get('data', []); t('LM Studio reachable via the gateway', True, f'{len(models)} models listed')
        except OSError as e: t('LM Studio reachable via the gateway', False, str(e))
    t('the lms command is found', lms_found(), llmshare.LMS if lms_found() else f"not at {llmshare.LMS} and not on PATH: open LM Studio once and run ~/.lmstudio/bin/lms bootstrap, or set LMS; without it the instance manager cannot load, reload or recycle instances")
    rows, whole = llmshare.loaded(fresh=True, sure=True)
    ids = {r['id'] for r in rows}
    t('the model listing reads whole', whole, f"{len(rows)} loaded" if whole else 'lms ps failed or partial: the instance manager waits for a complete listing')
    for base, f in (llmshare.settings().get('families') or {}).items():
        if base not in ids: continue                       # the keeper loads copies only while the first one is loaded
        want = llmshare.copy_ids(base, f.get('copies', 1))
        have = [c for c in want if c in ids]
        t(f'{base}: all replicas loaded', len(have) == len(want), f'{len(have)}/{len(want)} loaded, {llmshare.at_once(base)} slots')
    from . import peers
    for p in peers.view():
        t(f"peer {p['name']}: reachable over the link", p['state'] == 'up', p['words'])
    if peers.serving():
        dl = door_link()
        t('link listener bound', bool(dl and (dl.get('listening') or '').startswith('listening')),
          (dl or {}).get('listening') or 'no status (gateway runs code without peer support: localmodels install)')
    for name, good, note in run_tests(reuse=not fresh):
        t(f'{os.path.splitext(name)[0][5:]}: the sandbox tests pass', good, note)
    down = crashes.down()
    t('no model is down after a crash', not down, '; '.join(d['words'] for d in down) or 'localmodels crashes for the record')
    from . import errors as _errors
    errs = _errors.recent(60, 200)
    t('no errors recorded in the last hour', not errs,
      f"{len(errs)} recorded; last: {errs[0].get('source')} · {errs[0].get('where')}: {errs[0].get('error')} (localmodels errors --trace)" if errs else 'localmodels errors for the record')
    from . import maint
    if dash.door()['stale']: print("  skip instance-manager check (the gateway runs stale code until localmodels install)")
    elif maint.switched_off() or maint.on():            # paused: it skips the crash watch, which records each look
        print(f"  skip instance-manager check (paused: {'local models switched off' if maint.switched_off() else 'maintenance window active'})")
    else:
        seen = time.time() - (crashes._read(fresh=True).get('at') or 0)
        t("instance manager polls every 20 s (crashes, replicas, recycles)", seen < 90, f'last look {seen:.0f} s ago')
    me = whois.identity(os.getpid())
    t('whois identifies the client process', me.get('project') is not None, f"{me.get('project')} · {me.get('app')}")
    # A model may have been swapped or switched off while the sandbox suites ran.
    probe = readiness_probe(llmshare.loaded(fresh=True))
    busy = sum(llmshare.busy_slots().values())
    if probe and probe[0] == 'embeddings' and not maint.on():
        t('embedding service loaded', True, 'embedding requests only; no local chat capacity')
    elif not probe and not maint.on():
        t('a model is loaded for client traffic', False,
          'installed but not serving: choose the configured model and load it with localmodels use <model>, then run check again')
    if probe and not maint.on() and llmshare.hub_up() and busy < llmshare.at_once(probe[1]['model']):
        step = f'gateway check {os.getpid()}-{time.monotonic_ns()}'
        endpoint, body, result_key = probe
        req = urllib.request.Request(llmshare.HUB + '/v1/' + endpoint, data=json.dumps(body).encode(),
                                     headers={'Content-Type': 'application/json', 'X-Project': 'local-models', 'X-Kind': 'test', 'X-Step': step, 'X-Timeout': '300'})
        try:
            with llmshare.urlopen(req, timeout=300) as reply: got = bool(json.load(reply).get(result_key))
            note = f'response had no {result_key}' if not got else 'request completed but no matching log record appeared'
        except (OSError, ValueError) as e: got, note = False, str(e)
        mine = []
        end = time.monotonic() + 10
        while got and not mine:
            mine = llmshare.recent_requests(1, 0.5, lambda d: d.get('step') == step and d.get('project') == 'local-models' and d.get('kind') == 'test')
            if mine or time.monotonic() >= end: break
            time.sleep(0.1)
        if mine:
            row = mine[0]
            note = f"{row['project']} · {row['kind']} · {row.get('seconds')} s" + (f" (queued {row['waited']} s)" if (row.get('waited') or 0) > 2 else '')
        t('test request through the gateway completed and logged', got and bool(mine), note)
    else: print('  skip test request (no loaded model, maintenance, gateway down, or slots busy)')
    p = subprocess.run([PY, os.path.join(HOME, 'bin', 'localmodels'), 'mcp'], input='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n'
                       '{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n', capture_output=True, text=True, timeout=30)
    names = []
    for line in p.stdout.split('\n'):
        try: names += [x['name'] for x in json.loads(line).get('result', {}).get('tools', [])]
        except (ValueError, AttributeError): pass
    t('the tools answer (MCP)', set(names) == {x['name'] for x in mcp_server.TOOLS}, ', '.join(names))
    t('gateway runs this code', not dash.door()['stale'], 'localmodels install refreshes it' if dash.door()['stale'] else digest(HOME))
    for name, good, note in supervisor_checks(dash.health(fresh=True)): t(name, good, note)
    av = app_installed()
    if av:                                                 # the menu-bar app, when installed: running, and built from this release
        running = not subprocess.run(['pgrep', '-x', APP_EXE], capture_output=True).returncode
        t('menu-bar app runs this release', running and av == VERSION,
          f'{av}' + ('' if running else ', not running') + ('' if av == VERSION else f'; this release is {VERSION}: localmodels app install'))
    print(f"{sum(ok)} of {len(ok)} ok")
    return 0 if all(ok) else 1


def supervisor_checks(h, sup=None):
    """The supervisor's items for `localmodels check`, from the serving worker's /hub/health h (and supervisor.json sup):
    -> [(name, ok, note)]; none for a gateway from before releases."""
    if not h or 'handoff' not in h: return []
    from . import deploy, supervisor
    sup = sup if sup is not None else deploy.supervisor_state()
    rows = h.get('gateways') or []
    srv = [r for r in rows if r.get('role') == 'serving']
    drain = [r for r in rows if r.get('role') == 'draining']
    out = [('exactly one serving worker', len(srv) == 1, ', '.join(f"gen {r.get('gen')} (pid {r['pid']})" for r in srv) or 'none')]
    roles, pids = h.get('roles') or {}, {r['pid'] for r in srv}
    out.append(('each role held by the serving worker', bool(roles) and all(p in pids for p in roles.values()),
                ', '.join(f'{k}: {v}' for k, v in sorted(roles.items())) or 'no role held'))
    rel = os.path.join(llmshare.SHARED, 'releases', str(h.get('release') or ''))
    want = (supervisor.release_info(rel) or {}).get('supervisor')
    out.append(('the supervisor is alive, with its release\'s digest', bool(sup) and (want is None or sup.get('digest') == want),
                f"pid {sup.get('pid')}, {sup.get('digest')}" if sup else 'no supervisor holds run/supervisor.lock: workers serve unsupervised'))
    lst = h.get('listeners') or {}
    out.append(('both main listeners bound (127.0.0.1 and [::1])', 'v4' in lst and 'v6' in lst,
                ', '.join(sorted(lst)) + ('' if 'v6' in lst else f"; [::1]: {(sup or {}).get('v6_error') or 'not bound'}")))
    if drain: out.append(('workers draining', True, '; '.join(f"gen {r.get('gen')} (pid {r['pid']}): {r.get('open', '?')} connections" for r in drain)))
    return out


# ---------------------------------------------------------------- publishing
def _git(*args, check=True):
    r = subprocess.run(['git', '-C', HOME, *args], capture_output=True, text=True)
    if check and r.returncode: raise RuntimeError(f'git {args[0]} failed (exit {r.returncode})')
    return r.stdout.strip()


STAMPED = ('localmodels/__init__.py', '.claude-plugin/plugin.json')   # the files a release commit changes, and nothing else


def read_words(path):
    """A private word list: one pattern a line (a regular expression, case does not matter; a line that is not a valid
    one is read as plain text), `allow: <pattern>` for text that may appear though it holds a word, # for comments.
    -> (words, allows), or None when there is no such file."""
    try:
        with open(path, encoding='utf-8-sig') as f: text = f.read()
    except (OSError, UnicodeError): return None
    if '\0' in text: return None
    lines = text.split('\n')
    def rx(p):
        try: return re.compile(p, re.I)
        except re.error: return re.compile(re.escape(p), re.I)
    words, allows = [], []
    for line in lines:
        line = line.strip()
        if not line or line.startswith('#'): continue
        if line.lower().startswith('allow:'): allows.append(rx(line[6:].strip()))
        else: words.append(rx(line))
    return words, allows


def _unquote(path):
    """A file name as git prints it: in double quotes, with C escapes, when it holds a quote, a backslash or a control
    character (core.quotePath=false leaves other characters as they are)."""
    if not (path.startswith('"') and path.endswith('"')): return path
    esc = dict(n='\n', t='\t', a='\a', b='\b', f='\f', r='\r', v='\v')
    return re.sub(r'\\([0-7]{3}|.)', lambda m: chr(int(m.group(1), 8)) if len(m.group(1)) == 3 else esc.get(m.group(1), m.group(1)), path[1:-1])


_SHA = re.compile(r'[0-9a-f]{40}(?:[0-9a-f]{24})?$')
_HUNK = re.compile(r'@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@')


def private_check(repo, words_file, tip='HEAD', remote='origin', *, redact=False):
    """What the next push to origin makes public, read against the private word list: every commit on `tip` that no
    origin ref holds (all of them before the first push), each on its own: the lines it adds (a merge against each
    parent), the names of the files it adds or renames, its message, and the message of each annotated tag on it
    (`--follow-tags` sends those). A word a later commit replaced is still in the commit that added it. ->
    {status ('skipped', 'clean' or 'hits'), since ('origin', or None before the first push), lines, files, commits,
    hits: [(where, text)]}; RuntimeError when a git command fails, so a failure never reads as clean."""
    wl = read_words(words_file)
    if wl is None: return dict(status='skipped', since=None, lines=0, files=0, commits=0, hits=[])
    words, allows = wl

    def held(text):
        for a in allows: text = a.sub(' ', text)
        return any(w.search(text) for w in words)
    return _scan_push(repo, tip, held, held, remote, redact)


SECRETS = [re.compile(p) for p in (                      # credential formats with a fixed prefix: few false alarms
    r'\bgh[pousr]_[A-Za-z0-9]{36,}', r'\bgithub_pat_[A-Za-z0-9_]{60,}',               # GitHub tokens
    r'\b(?:AKIA|ASIA)[0-9A-Z]{16}\b',                                                  # AWS access key ids
    r'-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----',                                        # PEM and OpenSSH private keys
    r'\bxox[abposr]-[A-Za-z0-9-]{10,}', r'https://hooks\.slack\.com/services/T[A-Za-z0-9/]+',   # Slack
    r'\bsk-ant-[A-Za-z0-9_-]{20,}', r'\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}',            # Anthropic, OpenAI
    r'\bAIza[0-9A-Za-z_-]{35}\b',                                                      # Google API keys
    r'\b[rs]k_live_[0-9A-Za-z]{24,}', r'\bnpm_[A-Za-z0-9]{36}\b', r'\bhf_[A-Za-z0-9]{34,}\b',   # Stripe, npm, Hugging Face
    r'\b(?:password|passwd|secret|api[_-]?key|token)\s*[:=]\s*["\'][^"\'\s]{12,}["\']',   # a literal assigned to such a name
)]
SECRET_FILES = re.compile(r'(?:^|/)(?:\.env(?:\.[^/]*)?|id_(?:rsa|dsa|ecdsa|ed25519)|credentials(?:\.json)?|\.netrc|\.pypirc|'
                          r'[^/]*\.(?:pem|p12|pfx|key|keystore|jks|mobileprovision))$', re.I)
RUNS_CODE = re.compile(r'(?:^|/)(?:\.github/(?:workflows|actions)/.*|action\.ya?ml|package\.json|\.npmrc|setup\.py|'
                       r'setup\.cfg|pyproject\.toml|Makefile|\.gitlab-ci\.yml|\.circleci/.*)$')
SECRET_OK = re.compile(r'\.env\.(?:example|sample|template)$')


def secret_check(repo, tip='HEAD', remote='origin', *, redact=False):
    """What the next push sends, read for credentials (SECRETS: tokens and keys by their fixed formats), files that hold
    them by name (SECRET_FILES), and files that make code run on GitHub or on install (RUNS_CODE: workflows, package
    manifests and their install scripts; this repository runs nothing there, so a new one is a change to look at, the way
    a planted CI step is the usual route to a repository's secrets). Same commits and same answer as private_check."""
    names = lambda n: bool(SECRET_FILES.search(n) and not SECRET_OK.search(n)) or bool(RUNS_CODE.search(n))
    return _scan_push(repo, tip, lambda text: any(p.search(text) for p in SECRETS), names, remote, redact)


def _scan_push(repo, tip, held, held_name, remote, redact):
    """The commits on `tip` that no ref of `remote` holds, each read on its own: the lines it adds, the names of the files
    it adds or renames, its message, and the annotated tags on it; `held(text)` and `held_name(name)` say what is a hit."""
    out = dict(status='clean', since=None, lines=0, files=0, commits=0, hits=[])

    def git(*a, stdin=None):
        r = subprocess.run(['git', '-C', repo, '-c', 'core.quotePath=false', *a], input=stdin, capture_output=True,
                           encoding='utf-8', errors='replace')
        if r.returncode: raise RuntimeError(f'git {a[0]} failed (exit {r.returncode})')
        return r.stdout

    seen = set()

    def label(name):
        return '[redacted]' if redact else name

    def hit(where, text, key):                         # once, under the oldest commit that has it (a merge repeats its parents' lines)
        if key not in seen: seen.add(key); out['hits'].append((where, label(text)))
    out['since'] = remote if git('for-each-ref', '--count=1', f'refs/remotes/{remote}').strip() else None
    shas = git('rev-list', '--reverse', tip, '--not', f'--remotes={remote}').split()
    sha, path, n, old, new, names = '', '', 0, 0, 0, set()
    patch = git('diff-tree', '--stdin', '--patch-with-raw', '-m', '-r', '--root', '-M', '--unified=0', '--no-color', '--no-ext-diff',
                '--no-textconv', '--src-prefix=a/', '--dst-prefix=b/', stdin=''.join(s + '\n' for s in shas)) if shas else ''
    for line in patch.split('\n'):
        if old > 0 or new > 0:                         # inside a hunk, whose header counts its lines: nothing in it is a header
            if line.startswith('+'):
                new -= 1; out['lines'] += 1
                if held(line[1:]): hit(f'{sha[:7]} {label(path)}:{n}', line[1:].strip()[:160], (path, line[1:]))
                n += 1
            elif line.startswith('-'): old -= 1
            elif line.startswith(' '): old, new, n = old - 1, new - 1, n + 1
            continue
        if _SHA.match(line): sha = line; continue      # the commit whose diff follows (a merge's comes once per parent)
        if line.startswith(':') and '\t' in line:     # a raw line: the status and the file names
            f = line.split('\t')
            if f[0].split()[-1][:1] in ('A', 'R'):
                name = _unquote(f[-1])
                if name not in names: names.add(name); out['files'] += 1
                if held_name(name): hit(f'{sha[:7]} file name {label(name)}', name, ('name', name))
        elif line.startswith('+++ '):
            p = _unquote(line[4:].rstrip('\t'))
            path = p[2:] if p.startswith('b/') else p
        else:
            m = _HUNK.match(line)
            if m: old, n, new = int(m.group(1) or 1), int(m.group(2)), int(m.group(3) or 1)
    if shas:
        for rec in git('log', '--stdin', '--no-walk=unsorted', '--no-show-signature', '--format=%h%x00%B%x1e', stdin=''.join(s + '\n' for s in shas)).split('\x1e'):
            if '\x00' not in rec: continue
            short, body = rec.strip().split('\x00', 1)
            if not re.fullmatch(r'[0-9a-f]{4,64}', short): raise RuntimeError('could not read a commit message')
            out['commits'] += 1
            for line in body.split('\n'):
                if held(line): hit(f'commit {short}', line.strip()[:160], ('commit', short, line))
        sent = set(shas)
        for rec in git('for-each-ref', '--format=%(objecttype)%00%(*objectname)%00%(refname:short)%00%(contents)%1e', 'refs/tags').split('\x1e'):
            kind, target, name, body = (rec.lstrip('\n').split('\x00', 3) + ['', '', '', ''])[:4]
            if kind != 'tag' or target not in sent: continue
            for line in body.split('\n'):
                if held(line): hit(f'tag on {target[:7]}' if redact else f'tag {name}', line.strip()[:160], ('tag', name, line))
    # An explicit tag can be new even when its commit is already on the remote.
    if git('cat-file', '-t', tip).strip() == 'tag':
        headers, _, body = git('cat-file', 'tag', tip).partition('\n\n')
        name = next(line[4:] for line in headers.splitlines() if line.startswith('tag '))
        for line in body.splitlines():
            if held(line): hit(f'tag {label(name)}', line.strip()[:160], ('tag', name, line))
    out['status'] = 'hits' if out['hits'] else 'clean'
    return out


def secret_words(sc):
    """Actionable locations without copying a detected credential into a terminal, build log, or AI transcript."""
    out = [f'{where}: [sensitive text redacted]' for where, _ in sc['hits'][:30]]
    if len(sc['hits']) > 30: out.append(f"... and {len(sc['hits']) - 30} more")
    return out + ['a credential stays in the commit that added it, so amend, squash or rebase that commit before it leaves this Mac,',
                  'and revoke the credential if it was ever pushed; a file that runs code on GitHub or on install (RUNS_CODE in',
                  'localmodels/cli.py) is a change to that rule: add its path there on purpose, in its own commit']


ZERO = '0' * 40
HOOK_MARK = 'localmodels pre-push hook'


def prepush(a, stdin=None):
    """git's pre-push hook (written by `localmodels install`): every push from this checkout, plain `git push` included,
    gets the privacy and secrets checks publish runs, and a push that would rewrite or delete the branch on the remote is
    refused (LOCALMODELS_ALLOW_REWRITE=1 for one done on purpose). git passes the remote's name and URL as arguments and
    one line a ref on stdin: <local ref> <local sha> <remote ref> <remote sha>. -> 0 to let the push go, 1 to stop it."""
    remote = a[0] if a else 'origin'
    git = lambda *x: subprocess.run(['git', *x], capture_output=True, text=True)
    repo = git('rev-parse', '--show-toplevel').stdout.strip() or os.getcwd()
    why, tips = [], []
    for line in (stdin if stdin is not None else sys.stdin.read()).split('\n'):
        f = line.split()
        if len(f) != 4: continue
        lref, lsha, rref, rsha = f
        if lsha == ZERO:
            if rref.startswith('refs/heads/') and os.environ.get('LOCALMODELS_ALLOW_REWRITE') != '1':
                why.append('the push deletes a remote branch')
            continue
        if rsha != ZERO and os.environ.get('LOCALMODELS_ALLOW_REWRITE') != '1':
            if git('-C', repo, 'cat-file', '-e', rsha).returncode:
                why.append('the remote commit is missing from this checkout: fetch and compare the commits first')
            elif rref.startswith('refs/heads/') and git('-C', repo, 'merge-base', '--is-ancestor', rsha, lsha).returncode:
                why.append('the push rewrites a remote branch (a force push)')
        tips.append(lsha)
    for tip in tips:
        try:
            pc = private_check(repo, PRIVATE_WORDS, tip=tip, remote=remote, redact=True)
            sc = secret_check(repo, tip=tip, remote=remote, redact=True)
        except RuntimeError as e: why.append(f'could not read what the push sends: {e}'); continue
        if pc['status'] == 'skipped': why.append('private word list unavailable: privacy check skipped')
        why += [f'private word: {w}: [private text redacted]' for w, _ in pc['hits'][:20]]
        if sc['hits']: why += secret_words(sc)
    if why:
        print('localmodels pre-push: push stopped', file=sys.stderr)
        for w in why: print(f'  {w}', file=sys.stderr)
        print('  (LOCALMODELS_ALLOW_REWRITE=1 lets a rewrite or a deletion through on purpose; the checks themselves have no bypass)', file=sys.stderr)
        return 1
    return 0


def set_prepush_hook(repo=None):
    """The pre-push hook in this checkout's .git/hooks (worktrees share it), calling this hub's command, so a push
    from any session gets the checks. A hook that is not this one is left in place and named. -> words."""
    repo = repo or HOME
    gitdir = os.path.join(repo, '.git')
    if not os.path.isdir(gitdir): return f'no pre-push hook: {repo} is not a git checkout'
    path = os.path.join(gitdir, 'hooks', 'pre-push')
    body = (f'#!/bin/sh\n# {HOOK_MARK} (written by localmodels install): the privacy and secrets checks on every push\n'
            f'exec "{PY}" "{os.path.join(HOME, "bin", "localmodels")}" prepush "$@"\n')
    try: cur = open(path).read()
    except OSError: cur = None
    if cur == body: return f'the pre-push hook is in place ({path})'
    chained = path + '.chained'                         # another tool's hook that runs the one it replaced first, from beside it
    if cur is not None and HOOK_MARK not in cur and os.path.basename(chained) in cur and os.path.isfile(chained):
        try: was = open(chained).read()
        except OSError: was = ''
        if was == body: return f'the pre-push hook is in place, run first by the hook at {path} ({chained})'
        if HOOK_MARK in was:
            with open(chained, 'w') as f: f.write(body)
            os.chmod(chained, 0o755)
            return f'the pre-push hook updated, run first by the hook at {path} ({chained})'
    if cur is not None and HOOK_MARK not in cur: return f'a pre-push hook of its own is at {path}: left as it is, so pushes are not checked'
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f: f.write(body)
    os.chmod(path, 0o755)
    return f'the pre-push hook {"updated" if cur else "written"}: every push from this checkout gets the privacy and secrets checks ({path})'


RELEASE_VERSION = re.compile(r'(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}')


def release_checkout():
    """The clean checkout being released. Both committed version files must agree."""
    if _git('status', '--porcelain'):
        raise ValueError('the working tree has changes: commit the intended changes first (git status)')
    branch, head = _git('rev-parse', '--abbrev-ref', 'HEAD'), _git('rev-parse', 'HEAD')
    if branch == 'HEAD': raise ValueError('HEAD is detached: check out the release branch first')
    match = re.search(r"^VERSION = '([^']+)'$", _git('show', f'{head}:{STAMPED[0]}'), re.M)
    plugin = json.loads(_git('show', f'{head}:{STAMPED[1]}'))
    if not match or not RELEASE_VERSION.fullmatch(match[1]) or not isinstance(plugin, dict) or plugin.get('version') != match[1]:
        raise ValueError('the hub and plugin must have the same X.Y.Z version')
    return branch, head, match[1]


def origin_facts():
    """(branch, versions) as origin reports them in one ls-remote, which changes no local ref: the branch its HEAD
    names (None if it names none) and X.Y.Z of every vX.Y.Z tag. (None, set()) with no origin; ValueError when origin
    cannot be read."""
    if 'origin' not in _git('remote').splitlines(): return None, set()
    try: r = subprocess.run(['git', '-C', HOME, 'ls-remote', '--symref', 'origin', 'HEAD', 'refs/tags/v*'],
                            capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired: raise ValueError("origin's tags could not be read within 60 s")
    if r.returncode: raise ValueError(f"origin's tags could not be read (git ls-remote, exit {r.returncode})")
    branch, versions = None, set()
    for line in r.stdout.splitlines():
        left, _, name = line.partition('\t')
        if name == 'HEAD' and left.startswith('ref: refs/heads/'): branch = left[len('ref: refs/heads/'):]
        elif name.startswith('refs/tags/v') and RELEASE_VERSION.fullmatch(name[len('refs/tags/v'):]):
            versions.add(name[len('refs/tags/v'):])
    return branch, versions


def release_origin(branch, offline=False):
    """The versions tagged on origin; ValueError unless `branch` is origin's default branch as origin reports it.
    Offline, origin is not read: the default branch is the local origin/HEAD, else main."""
    default, versions = (None, set()) if offline else origin_facts()
    if not default:
        ref = _git('symbolic-ref', '-q', '--short', 'refs/remotes/origin/HEAD', check=False)
        default = ref.split('/', 1)[1] if ref.startswith('origin/') else 'main'
    if branch != default: raise ValueError(f'releases are made on {default}, not {branch}: check out {default} first')
    return versions


def _vkey(version): return tuple(map(int, version.split('.')))


def release_tag(version, head):
    """The exact annotated tag object for this version at head, or None."""
    tag = _git('rev-parse', '-q', '--verify', f'refs/tags/v{version}^{{tag}}', check=False)
    if tag and _git('rev-parse', f'{tag}^{{commit}}') == head: return tag
    return None


def stamp(repo, want, head):
    """The version `want` stamped into the code and the plugin manifest and committed on its own, on `head`, the commit
    the checks read. -> the release commit's sha; RuntimeError when HEAD has moved since the checks or anything is
    staged or changed, so nothing goes into the release that was not read."""
    git = lambda *a: subprocess.run(['git', '-C', repo, *a], capture_output=True, text=True)
    now = git('rev-parse', 'HEAD').stdout.strip()
    if now != head: raise RuntimeError(f'HEAD moved since the checks ({head[:7]} to {now[:7]}): run localmodels commit again')
    if git('status', '--porcelain').stdout.strip(): raise RuntimeError('the working tree or the index changed: run localmodels commit again')
    init = os.path.join(repo, 'localmodels', '__init__.py')
    text = open(init).read()
    new = re.sub(r"VERSION = '[^']*'", f"VERSION = '{want}'", text, count=1)
    if new == text: raise RuntimeError('could not find VERSION in localmodels/__init__.py')
    p = os.path.join(repo, STAMPED[1])
    manifest = open(p).read()
    d = json.loads(manifest); d['version'] = want
    updates = [(init, text, new), (p, manifest, json.dumps(d, indent=2) + '\n')]
    try:
        for path, _, after in updates:
            with open(path, 'w') as f: f.write(after)
        r = git('commit', '-q', '-m', f'Release {want}', '--', *STAMPED)
        if r.returncode: raise RuntimeError((r.stderr or r.stdout).strip())
    except (OSError, RuntimeError):
        for path, before, after in updates:
            if os.path.isfile(path) and open(path).read() == after:
                with open(path, 'w') as f: f.write(before)
        raise
    release = git('rev-parse', 'HEAD').stdout.strip()
    if git('rev-parse', release + '^').stdout.strip() != head:
        raise RuntimeError('HEAD moved during the release commit; check the branch before tagging')
    return release


def commit_release(a):
    """Stamp and tag committed changes locally. Retrying after a tag failure finishes the same version."""
    try:
        branch, head, current = release_checkout()
        refusal = checkout_refusal()
        if refusal: raise ValueError(refusal)
        want = opt(a, '--version')
        tagged = release_tag(current, head)
        if tagged and (want is None or want == current):
            print(f'v{current} is already committed locally at {head[:7]}'); return 0
        taken = release_origin(branch, offline='--offline' in a)
        pending = (not tagged and _git('log', '-1', '--format=%s', head) == f'Release {current}'
                   and set(_git('diff-tree', '--no-commit-id', '--name-only', '-r', head).splitlines()) == set(STAMPED))
        if pending:
            if want is not None and want != current: raise ValueError(f'finish the untagged release {current} first')
            want = current
        else:
            major, minor, patch = map(int, current.split('.'))
            if want is None: want = f'{major}.{minor}.{patch + 1}'
            if not RELEASE_VERSION.fullmatch(want): raise ValueError(f'{want!r} is not a version like 1.2.3')
            if tuple(map(int, want.split('.'))) <= (major, minor, patch): raise ValueError(f'{want} is not above {current}')
        if _git('tag', '--list', f'v{want}'): raise ValueError(f'tag v{want} already exists')
        if want in taken: raise ValueError(f'v{want} is already tagged on origin: fetch its tag and compare before releasing')
        top = max(taken, key=_vkey, default=None)
        if top and _vkey(top) > _vkey(want):
            raise ValueError(f'origin has v{top}, above v{want}: this checkout is behind origin; fetch and compare first')
        if '--dry' in a:
            print(f'would tag v{want} locally on {branch}' + (' (already stamped)' if pending else ' after stamping the version')); return 0
        lock = os.path.join(HOME, _git('rev-parse', '--git-common-dir'), 'localmodels-release.lock')
        with llmshare.flocked(lock):
            if release_checkout() != (branch, head, current) or _git('tag', '--list', f'v{want}'):
                raise ValueError('the checkout or tag changed: run localmodels commit again')
            release = head if pending else stamp(HOME, want, head)
            _git('tag', '-a', f'v{want}', '-m', f'Release {want}', release)
        print(f'v{want} committed locally at {release[:7]} on {branch}'); return 0
    except (OSError, RuntimeError, ValueError) as e:
        print(f'local release incomplete: {e}'); return 2


def release_checks(head):
    """The gates for publishing the tagged checkout, including all commits the push would send."""
    print('1. the sandbox tests (a suite that passed on this very code by the same Python is held, not run again):')
    suites = run_tests(reuse=True)
    missing = set(TESTS) - {name for name, _, _ in suites}
    if missing: print('   not run: ' + ', '.join(sorted(missing)) + '; nothing published'); return 1
    bad = False
    for name, good, note in suites:
        print(f"   {'ok  ' if good else 'FAIL'} {name}" + ('' if good or not note else f': {note}')); bad = bad or not good
    if bad: print('   inspect the failed suite locally; nothing published'); return 1
    print('2. the plugin check:')
    claude = shutil.which('claude')
    if claude:
        try: r = subprocess.run([claude, 'plugin', 'validate', HOME], capture_output=True, text=True, timeout=180)
        except (OSError, subprocess.SubprocessError): print('   could not run claude plugin validate; nothing published'); return 1
        if r.returncode != 0:
            print('   plugin validation failed; inspect the plugin locally before publishing'); return 1
        print('   claude plugin validate: passed' + (' with warnings' if 'warning' in (r.stdout + r.stderr).lower() else ''))
    else: print('   the claude command is not on PATH: plugin not checked; nothing published'); return 1
    print('3. the privacy check:')
    try: pc = private_check(HOME, PRIVATE_WORDS, tip=head, redact=True)
    except RuntimeError as e: print(f'   could not read what the push sends ({e}); nothing published'); return 1
    if pc['status'] == 'skipped':
        print('   private word list unavailable; nothing published'); return 1
    elif pc['status'] == 'hits':
        for where, _ in pc['hits'][:30]: print(f'   {where}: [private text redacted]')
        if len(pc['hits']) > 30: print(f"   ... and {len(pc['hits']) - 30} more")
        print('   nothing published. A hit stays in the commit named before it: a later commit does not remove it, so amend,')
        print('   squash or rebase that commit, or add an `allow:` line to the private word list for text approved for release'); return 1
    else:
        print(f"   clean: {pc['lines']} added lines, {pc['files']} new file names and {pc['commits']} commit messages, in "
              + ('the commits not yet on origin' if pc['since'] else 'every commit (nothing is on origin yet)'))
    print('   the secrets check:')
    try: sc = secret_check(HOME, tip=head, redact=True)
    except RuntimeError as e: print(f'   could not read what the push sends ({e}); nothing published'); return 1
    if sc['hits']:
        for line in secret_words(sc): print('   ' + line)
        print('   nothing published'); return 1
    print('   clean: no credential, no key file, no file that runs code on GitHub or on install')
    return 0


def publish(a):
    """Publish the existing local tag and its commit atomically. A retry never creates a release."""
    try:
        branch, head, version = release_checkout()
        refusal = checkout_refusal()
        if refusal: raise ValueError(refusal)
        release_origin(branch)
        want = opt(a, '--version')
        if want is not None and want != version: raise ValueError(f'the requested version differs from the checkout (v{version})')
        tag = release_tag(version, head)
        if not tag: raise ValueError(f'HEAD is not tagged v{version}; prepare the local release with localmodels commit')
        url = opt(a, '--remote')
        has_origin = 'origin' in _git('remote').splitlines()
        if has_origin:
            if url and url != _git('remote', 'get-url', '--push', 'origin'): raise ValueError('--remote differs from the configured origin')
            _git('fetch', '--no-tags', '--prune', 'origin')
        elif not url: raise ValueError('no origin configured: supply --remote URL for the first push')
        elif _git('ls-remote', '--refs', url): raise ValueError('the first remote is not empty: configure it as origin first')
        if release_checks(tag): return 1
        if release_checkout() != (branch, head, version) or release_tag(version, head) != tag:
            raise ValueError('the checked release changed: run localmodels push again')
        dry = '--dry' in a
        if not has_origin and not dry: _git('remote', 'add', 'origin', url)
        dest = url if dry and not has_origin else 'origin'
        _git('push', '--atomic', '--no-follow-tags', *(['--dry-run'] if dry else []), dest,
             f'{head}:refs/heads/{branch}', f'{tag}:refs/tags/v{version}')
        print(f'{"would push" if dry else "pushed"} v{version} ({head[:7]}) and {branch} to origin')
        return 0
    except OSError as error:
        print(f'nothing published: could not complete the release check ({type(error).__name__})'); return 1
    except (RuntimeError, ValueError) as e:
        print(f'nothing published: {e}'); return 1


FLAGS = {   # verb: (options that take a value, options that stand alone); a verb not listed reads its own words
            # demo's --project, --workers, --model and --seed: one project's program, started by the demo itself
    'status': ((), ()), 'st': ((), ()), 'open': ((), ()), 'log': (('--hours',), ()), 'swapcheck': ((), ()),
    'use': (('--context', '--parallel'), ('--dry',)), 'keep': ((), ()), 'recycle': ((), ('--status',)),
    'demo': (('--minutes', '--project', '--workers', '--model', '--seed'), ('--dry',)), 'pictures': (('--out',), ('--dry',)), 'peer': (('--hours',), ('--dry', '--force')), 'peers': (('--hours',), ('--dry', '--force')), 'crashes': (('--days',), ('--scan',)),
    'errors': (('--minutes',), ('--trace',)), 'ask': (('--dir', '--schema', '--max-turns', '--model', '--profile', '--review'), ('--no-files', '--no-think', '--single-pass')),
    'search': (('--dir', '--limit', '--model', '--peers'), ()), 'index': (('--dir', '--model', '--peers'), ('--clear',)),
    'efficiency': (('--hours',), ()), 'optimize': (('--hours',), ('--compare',)), 'profile': ((), ()),
    'batch': (('--dir', '--parallel', '--model', '--peers', '--submission-key'), ('--opportunistic',)), 'jobs': ((), ('--results', '--retry-failed')), 'prune': (('--days',), ()), 'check': ((), ('--fresh',)),
    'install': (('--wait',), ('--plugin', '--dry', '--no-claude', '--force')), 'uninstall': ((), ()), 'start': ((), ()), 'stop': ((), ('--now',)),
    'restart': ((), ('--cold', '--now')), 'rollback': ((), ()), 'mcp': ((), ()), 'on': ((), ()), 'off': ((), ('--force', '--peers')),
    'opportunistic': ((), ('--off',)), 'pause': (('--why', '--run-id', '--session'), ()), 'resume': (('--run-id', '--session'), ()), 'inspect': (('--run-id',), ()), 'claims': ((), ()),
    'app': ((), ()), 'ext': ((), ()), 'version': ((), ()),
    'commit': (('--version',), ('--dry', '--offline')), 'push': (('--version', '--remote'), ('--dry',)), 'publish': (('--version', '--remote'), ('--dry',)),
}
LEAST = {'--hours': 0, '--days': 0, '--wait': 0, '--minutes': 0, '--max-turns': 1, '--parallel': 0, '--context': 1}


def checked_args(verb, a):
    """The options after a verb, checked before anything runs: one it does not take, one that needs a value and has
    none, or a number below what it allows -> words for a person (exit 2); None when all is well."""
    values, alone = FLAGS[verb]
    i = 0
    while i < len(a):
        x = a[i]
        if x in values:
            if i + 1 >= len(a) or a[i + 1].startswith('--'): return f'{x} needs a value (localmodels help)'
            if x in LEAST:
                try: bad = float(a[i + 1]) < LEAST[x]
                except ValueError: return f'{x}: {a[i + 1]!r} is not a number'
                if bad: return f'{x}: {a[i + 1]} is below {LEAST[x]}'
            i += 2; continue
        if x in alone or not x.startswith('-'): i += 1; continue
        return f'unknown option {x} for {verb} (localmodels help)'
    return None


def positional(verb, args):
    """Positionals left after checked_args has validated all option values."""
    words = []
    it = iter(args)
    for word in it:
        if word in FLAGS[verb][0]: next(it)
        elif word not in FLAGS[verb][1]: words.append(word)
    return words


def reports(verb, args):
    from . import hardware, web
    words = positional(verb, args)
    try:
        if verb == 'profile':
            if len(words) > 1: raise ValueError('expected at most one operating profile')
            result = hardware.set_profile(words[0]) if words else hardware.view()
        elif '--compare' in args:
            if not words or '--hours' in args: raise ValueError('localmodels optimize --compare REPORT [REPORT ...]')
            result = hardware.compare(words)
        else:
            hours = opt(args, '--hours', '24')
            maximum = 168 if verb == 'optimize' else 24
            if words or not re.fullmatch(r'[1-9][0-9]{0,2}', hours) or int(hours) > maximum:
                raise ValueError(f'localmodels {verb} [--hours 1..{maximum}]')
            result = web.efficiency(int(hours)) if verb == 'efficiency' else hardware.plan(int(hours))
    except ValueError as e: print(e); return 2
    except OSError as e: print(e); return 1
    print(json.dumps(result, indent=2))
    return 0


def project_search(verb, args):
    from . import mcp_server, retrieval, whois
    root, err = mcp_server._root(opt(args, '--dir'))
    if err: print(err); return 2
    words, model, peers = positional(verb, args), opt(args, '--model'), opt(args, '--peers')
    options = dict(model=model, peers=peers.split(',') if peers else None,
                   project=whois.project_of(root) or os.path.basename(root))
    try:
        if verb == 'search':
            if len(words) != 1: raise ValueError('localmodels search "query" [--model EMBEDDING]')
            result = retrieval.search(root, words[0], limit=int(opt(args, '--limit', '5')), **options)
        elif words: raise ValueError('localmodels index --model EMBEDDING | --clear')
        elif '--clear' in args:
            if model is not None or peers is not None: raise ValueError('--clear cannot be combined with --model or --peers')
            result = retrieval.clear(root)
        else: result = retrieval.index(root, **options)
    except ValueError as e: print(e); return 2
    except OSError as e: print(e); return 1
    print(json.dumps(result, indent=2))
    return 0


def main(argv):
    if argv[:1] == ['heavy']:                            # before the flag rewriting: COMMAND's own flags pass untouched
        from . import heavy
        return heavy.cmd(argv[1:])
    if argv[:1] == ['step']:                             # the same: a step's COMMAND keeps its own flags
        from . import timings
        return timings.cmd(argv[1:])
    a = []
    for x in argv:                                       # --flag=value is --flag value; --dry-run is --dry
        if x.startswith('--') and '=' in x: a += x.split('=', 1)
        else: a.append('--dry' if x == '--dry-run' else x)
    if '-h' in a or '--help' in a: print(__doc__.strip()); return 0   # anywhere: a help flag never runs a verb
    verb = a.pop(0) if a and not a[0].startswith('-') else 'status'
    if verb in FLAGS:
        why = checked_args(verb, a)
        if why: print(why); return 2
    if verb in ('status', 'st'): return status()
    if verb == 'dash':
        from . import dash
        return dash.main(a)
    if verb == 'open':
        subprocess.run(['open', llmshare.HUB + '/']); print(f'the dashboard: {llmshare.HUB}/'); return 0
    if verb == 'log':
        h = num(a, '--hours', 24.0); return log(h) if h is not None else 2
    if verb == 'swapcheck': return swapcheck([x for x in a if not x.startswith('-')])
    if verb == 'jobs': return jobs(args=a)
    if verb == 'prune':
        d = num(a, '--days', 30.0)
        if d is None: return 2
        from . import mcp_server
        f, n, b = prune(d)
        print(f'removed {f} job folder{"s" if f != 1 else ""} and {n} job log{"s" if n != 1 else ""} older than {d:g} days from {mcp_server.AGENTS} ({b / 1e6:.1f} MB freed)')
        return 0
    if verb == 'use': return use(a)
    if verb == 'keep': return keep()
    if verb == 'recycle': return recycle_cmd(a)
    if verb == 'maintenance': return maintenance_cmd(a)
    if verb == 'off': return off_cmd(a)
    if verb == 'app': return app_cmd(a)
    if verb == 'ext': return ext_cmd(a)
    if verb == 'on': return on_cmd()
    if verb in ('pause', 'resume', 'inspect'): return pause_cmd(verb, a)
    if verb == 'opportunistic': return opportunistic_cmd(a)
    if verb == 'claims': return claims_cmd()
    if verb == 'present': return present_cmd(a)
    if verb == 'demo': return demo_cmd(a)
    if verb == 'pictures':
        from . import pictures
        out = a[a.index('--out') + 1] if '--out' in a else None
        return pictures.take(os.path.abspath(os.path.expanduser(out)) if out else None, dry='--dry' in a)
    if verb == 'name': return name_cmd(a[1:] if a[:1] == ['name'] else a)
    if verb in ('peer', 'peers'): return peer_cmd(a)
    if verb == 'notice':
        from . import maint; return maint.notice_main()
    if verb == 'crashes':
        d = num(a, '--days', 7.0); return crashes_cmd(d, '--scan' in a) if d is not None else 2
    if verb == 'errors':
        m = num(a, '--minutes', 1440.0); return errors_cmd(m, '--trace' in a) if m is not None else 2
    if verb in ('efficiency', 'profile', 'optimize'): return reports(verb, a)
    if verb in ('search', 'index'): return project_search(verb, a)
    if verb == 'ask':
        words = positional(verb, a)
        q = words[0] if len(words) == 1 else None
        if not q: print('localmodels ask "<question>"'); return 2
        mt = num(a, '--max-turns', 16)
        if mt is None: return 2
        if not 1 <= mt or not float(mt).is_integer(): print('--max-turns requires a positive integer'); return 2
        return ask(dict(prompt=q, profile=opt(a, '--profile'), review=opt(a, '--review'), single_pass='--single-pass' in a,
                        dir=opt(a, '--dir'), schema=opt(a, '--schema'), max_turns=int(mt), model=opt(a, '--model'), no_files='--no-files' in a, think='--no-think' not in a))
    if verb == 'batch':
        if not a or a[0].startswith('-') or positional(verb, a) != [a[0]]:
            print('localmodels batch <jobs.json|requests.jsonl> [--opportunistic]'); return 2
        par = opt(a, '--parallel')
        if par is not None and not par.isdecimal(): print('--parallel needs a positive integer'); return 2
        return batch(dict(jobs=a[0], dir=opt(a, '--dir'), parallel=int(par) if par is not None else None, model=opt(a, '--model'),
                          peers=opt(a, '--peers'), submission_key=opt(a, '--submission-key'), opportunistic='--opportunistic' in a))
    if verb == 'check': return check(fresh='--fresh' in a)
    if verb == 'install':
        w = num(a, '--wait', 1.5)
        if w is None: return 2
        go = lambda: install(w * 60, plugin='--plugin' in a, dry='--dry' in a, no_claude='--no-claude' in a, force='--force' in a)
        if '--dry' in a: return go()
        from . import timings
        return timings.around('localmodels install', go)
    if verb == 'uninstall': return uninstall()
    if verb in ('start', 'stop', 'restart', 'rollback'): return door(verb, a)
    if verb == 'gateway':
        if '--worker' in a:                                  # a worker, started by the supervisor (worker.py)
            from . import worker
            return worker.main(a)
        from . import gateway
        return gateway.main(a)
    if verb == 'mcp':
        from . import mcp_server
        return mcp_server.main()
    if verb == 'agent-run':
        from . import mcp_server
        if not a: print('localmodels agent-run <folder>'); return 2
        return mcp_server.run_folder(a[0])
    if verb == 'commit': return commit_release(a)
    if verb in ('push', 'publish'): return publish(a)
    if verb == 'prepush': return prepush(a)
    if verb == 'help': print(__doc__.strip()); return 0
    if verb == 'version': print(VERSION); return 0
    print(f'unknown: {verb} (localmodels help)'); return 2
