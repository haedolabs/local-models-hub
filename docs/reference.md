# Local Models Hub: reference

The full reference. The overview is [README.md](../README.md); the rules for clients are [GUIDE.md](../GUIDE.md).

## Dashboard

Close-ups from an earlier hour-long demo with 12 slots.

<img src="models-dark.png" alt="Loaded models card: qwen/qwen3.6-35b-a3b, two replicas with 4 slots each and 4 slots on the peer m4pro, every slot a memory module in its project's color; replica 1 at 24% and replica 2 at 16% of 150K tokens written; the peer at 41 ms round-trip time via Thunderbolt Bridge">

**Loaded models:** one module per slot, in the color of the project using it. Each local replica's bar is its progress to the recycle threshold, by tokens processed or written since load, whichever is further along (here written: 24% and 16% of 150K, both recycled a few minutes earlier). The peer's row gives its free slots for this gateway, its requests in flight from it and the link's round-trip time.

<img src="concurrency-dark.png" alt="Concurrent requests by project over an hour: research, docs, and evals fill 12 slots against the dashed slots line, with dips at four recycles marked by dotted lines and named in the legend, while the queued line rises from 2 to about 6">

**Concurrent requests, by project,** over the demo hour: 12 in flight, 2 waiting. Dotted lines mark this Mac's four recycles (each replica twice, at 150K to 160K tokens written; the unmarked dips are the peer recycling its own instance): while a replica drains and reloads, 8 run and the rest wait in the gateway's queue (the light line). All 2,424 requests of the hour returned 200, 769 of them served by the peer.

<p>
  <img src="tiles-1-dark.png" width="819" alt="Dashboard tiles: 12 of 12 slots active, evals done at about 00:26; 2 queued, both batch; 179 tokens/s in the last minute; 2,530 requests in the last hour from 4 projects"><br>
  <img src="tiles-2-dark.png" width="675" alt="Dashboard tiles: memory 148 of 176 GB (m5max 105 of 128, m4pro 43 of 48); SoC load GPU 87%, CPU 77%, m4pro GPU 99%, CPU 8%; 1 Claude Code session working, 14 idle">
</p>

**Tiles:** requests in flight against every slot the gateway can use (local and peer, and where they run), the admission queue, throughput (completion tokens a second over the last minute: from the requests that finished, plus, marked `~`, those still answering at their instance's measured rate, since a non-streaming answer shows nothing until it is whole), requests in the last hour, memory as one pool across both Macs, and GPU and CPU load per Mac.

<img src="clients-dark.png" alt="Clients card: the evals, docs, and research batches, each running for 58 minutes, each with its run on one line: answer grading 768 of 989, summaries 1018 of 1311, and consistency check 636 of 818, each about 18 minutes from done, finishing at about 00:25 to 00:26">

**Runs:** under the tiles, a block per run going on (the one that finishes last first), in three columns. *Who sent it*: the project, the run (`X-Run`) and its kind, the program and its process, its coding session, when it started and how long it has run. *How far it is*: its phases as one bar (a segment per phase, as wide as its items, the running one outlined), items done of its size, when it is done, the time left and the estimated total, and its phases by state: *now* (running: done of its size, time left), *next* (its size and estimate), *later* (the rest together) and *done*; `~` marks an estimate (a size the run declared as approximate, or a time from the tokens per item measured so far). *Its work over the last hour* (`runs.stats`, from its own requests): items an hour, time per item, requests per item, completion tokens per item, its tokens a second, the median request (and its queue time), its requests in flight and queued, where they answer by Mac, its failed requests (HTTP 4xx and 5xx; a client that left is not counted), agents at work, and its pace as bars (items finished in each twelfth of the hour). Below the runs, a line for each submitted batch and each pause with no request now. Then the heavy-run queue (`localmodels heavy`; `heavy` in `/hub/snapshot`, from `heavy.queue()`), when anything holds the turn or waits for it: the run holding the turn (its label, project, start, time so far, and its estimate from the step timings with the time left, or how far it is over; *no earlier run on this Mac* without one), then each waiter in order with how long it has waited and when its turn comes (the holder's time left plus the estimate of each waiter ahead of it; *no estimate* once a run ahead has no earlier run). The snapshot gives the holder `since`, `seconds`, `expect`, and `left`, and each waiter `came`, `seconds`, `expect`, and `turn_in` (seconds, or `null`). The menu-bar app adds one line under its summary while a heavy run holds the turn or waits (its time so far, of about its estimate, and how many wait; a click opens the dashboard), and `localmodels dash` lists the holder and the waiters under its clients. A program using the models with no run (a local agent, `ask`; a connection straight to LM Studio) is a row of **Sessions and clients**, before the coding sessions and busy ones first: its program, project, kind and session, and what it is doing; an idle one stays listed until its lease ends, 2 minutes after its last request. The next row, the taller, holds the instances, the memory chart, and recent requests; the last holds the concurrency, throughput, and requests-by-project charts and **Sessions and clients**. Alerts sit in the header's second row, one line, the rest behind **+N more**. Every box keeps its size across refreshes: the tiles take fixed shares of their row, a legend keeps its one line (a key that does not fit is in its tooltip), and the Runs panel grows at once but gives room back only after a minute of needing less, so a client that comes and goes never moves the rows below.

## Features

### Gateway (`localhost:1235`)
- **API surface.** A compatible proxy for the documented LM Studio APIs: OpenAI (`/v1/chat/completions`, `/v1/completions`, `/v1/embeddings`, `/v1/responses`), Anthropic (`/v1/messages`) and LM Studio's REST API (`/api/v1/*`, `/api/v0/*`). Generation requests require a JSON object and a nonempty model ID; an unloaded or unknown ID is refused rather than sent to just-in-time loading. Safe request-ID, retry, and rate-limit response headers survive; `anthropic-beta`, `openai-beta`, and `openai-project` are recognized. SSE streams pass through line by line. Stream completion is detected per API (`data: [DONE]`, `message_stop`, `response.completed`, `chat.end`), and token usage is read from each API's own fields (`usage`, `message.usage`, `response.usage`, `stats`).
- **Admission control.** One slot per concurrent prediction of each loaded instance, implemented as `flock(2)` lock files shared by every process on the Mac (the gateway, and any project code using `llmshare.slot`). Requests beyond capacity queue in the gateway, not in the engine. The queue is priority-ordered: interactive requests (`X-Kind: chat` or `ask`) ahead of batch, FIFO within a class.
- **Admission by context size.** Slots bound how many requests an instance runs, not how much context it holds, and an MLX engine's memory grows with it (KV cache, attention scores while it reads a prompt, and the buffer cache it keeps; each engine plans against the whole GPU limit, unaware of a sibling's). The gateway estimates each request's context from its body (bytes per token measured on the Mac's own recent requests, plus `max_tokens` up to 4,096) and gives each instance a budget of context in flight: its share of the Mac's memory less other programs (measured from the engines' footprints) and `headroom_gb`, or of Metal's GPU limit, less its weights and the cache its engine keeps, at the model's cost per token (from its `config.json`, calibrated against measured footprints: 118 KiB a token for Qwen3.6-35B-A3B, about 95k tokens per instance on a 128 GiB M5 Max with two instances). A busy instance takes a request while it fits the budget and, beside a sibling, leaves `headroom_gb` free; an idle one takes any. A request that fits nowhere waits while shorter ones backfill, and after 20 s holds its place until it fits (no starvation). Peers report their budget and load, and the front sends only what fits (the KV-cache-aware admission of vLLM's scheduler, or text-generation-inference's `max_batch_total_tokens`).
- **Client deadlines.** `X-Timeout: <seconds>` supplies one admission and recovery deadline across local and peer attempts. At 90% of that budget the gateway returns `503` instead of starting a new attempt. It does not cut an active generation at this deadline.
- **Resource bounds.** Each worker accepts at most 256 live connections and holds at most 512,000,000 decoded request-body bytes. Eight connections and 64 KiB are reserved for loopback operator requests, including status and resume. The worker checks a 30-second header deadline after parsing and uses short-timeout body reads so disconnects abort even a silent response. Large non-SSE responses stream in bounded chunks; model/catalog rewrites have a 256,000,000-byte buffer cap. JSONL writers rotate under stable sidecar locks, and readers take a consistent pair of generations.
- **Replica pooling.** A *family* loaded as N instances (`<key>`, `<key>:2`, …) is addressed by its base id. The gateway routes each request to the first instance with a free slot (fill-first), skips instances that are down or draining, and rewrites the model id in the response to the one requested.
- **Prefix affinity** (`affinity.py`). LM Studio's engines keep a prompt cache per instance (the MLX engine's on disk, in 256-token chunks, for the instance's lifetime), so a prompt that begins like an earlier one on the same instance skips that prefix's prompt processing; sent to another replica, the prefix is processed again and, on MLX, written to that replica's cache too. The gateway keys each request by a digest of its opening (system prompt, instructions, leading system or developer messages, and the first other message, or the first 8,192 characters of a prompt given as one string, with the model) and puts the instance or peer that last answered that conversation first among its candidates. A busy preferred instance costs nothing: the request takes the next free slot as before. Digests and instance names only, in the gateway's memory (4,096 conversations, an hour each); embeddings are not keyed. Measured on one day of agent batches before it: 24% of follow-ups had landed on another instance than their previous turn.
- **Stored responses.** A native chat or Responses `previous_response_id` stays on the LM Studio host that issued it. Other replicas on that host can serve it. An unavailable host returns `503`; an unknown, expired, or ambiguous ID returns `400`. The private registry stores digests for up to 30 days and 65,536 entries. Prefix affinity remains a preference for stateless requests.
- **Crash handling.** The gateway holds replayable inference during recovery (up to ten minutes, within the client deadline), then retries it. Backend-executed tools run locally. When an ambiguous failure follows dispatch, the gateway returns HTTP `422`, `error.code: "outcome_unknown"`, and `x-should-retry: false`. A broken stream gets an error in its own API's format. A family with no loaded instance gets `503`, preventing a just-in-time load with default settings.
- **Attribution.** The gateway finds the project from the client process's working directory (`lsof` and `proc_pidinfo`). For Claude Code and OpenCode tools it reads the inherited session ID from the client or its nearest ancestor (`sysctl KERN_PROCARGS2`). Optional headers override or refine it (see [Configuration](#configuration)).
- **Swap guard.** Every process using an instance holds a lease (implicitly for 2 minutes after its last request, or explicitly via `llmshare.lease`). A load or unload sent through the gateway while another process holds a lease on the instance gets `409`; `localmodels swapcheck` and the `swap_check` tool give the same answer ahead of time.
- **Power.** `caffeinate -i` while any request is in flight, released 10 minutes after the last.
- **Request log.** One JSONL record per request: project, session, kind, model, instance, endpoint, status, latency, queue wait, token counts, optional `first_content`, `embedding_inputs`, agent `stage` and task `profile`, the body's size and estimated context, why it waited for room, step and run, `affinity` (`same`: the conversation's own instance answered; `moved`: it was busy, another did), `cpu` (this Mac's CPU busy fraction over the request) and `peers_first` (load-aware routing sent it to a peer). Never a prompt or a completion.

### Scheduling and measurement

Operating profiles set a per-replica limit on simultaneous background requests. The default `balanced` keeps the existing slot count. Use [the profile table](../GUIDE.md#hardware-and-scheduling) to choose a limit. The sampler checks the power source at most once every 30 seconds. A reading older than 90 seconds is unknown. A batch submitted with `opportunistic:true` checks current capacity before dispatch and can yield its runner with work pending.

The top-level setting `"performance_routing": true` in `models.json` opts into three scheduling changes. It defaults to false.

- Rank comparable replicas by median successful service time for the same request class, context and output size ranges, and concurrent load (zero, one or at least two requests). Embedding input counts are grouped separately (1, 2–8, 9–32, 33–128, over 128 or unknown). A worker keeps up to nine observations per group for ten minutes. It needs at least three to rank a replica. Unknown replicas retain their positions. CPU saturation, prefix affinity, model identity, peer permissions and admission limits still apply.
- Limit background work to half the slots per replica, rounded down with a minimum of one, on a host serving interactive requests and for five seconds afterward. A stricter operating profile takes precedence.
- Give background formatting and repair requests two seconds of priority within the background queue when their requested output is at most 512 tokens and their context estimate at most 8,192. Interactive work retains priority.

`localmodels optimize [--hours 1..168]` defaults to 24 hours. It reports the observed sample span and p95 waits for interactive and background work separately. Log rotation can shorten the available history. It needs at least 20 successful local samples per chat family before suggesting a benchmark. It checks waits for context and slots, concurrent use, memory headroom and the GPU working set. It never starts a benchmark, changes a model setting or unloads an instance.

`localmodels optimize --compare REPORT [REPORT ...]` reads the **memo** reports from `tools/loadbench.py`. Match seeds, planted counts and output caps. Each thinking mode needs two or more cells. A configuration qualifies only if all repeats match every memo exactly, with no failed, truncated or empty answers, invented figures or insufficient work for its concurrency. The comparison favors exact memos per second, then lower p95 latency. A tie across configurations or a single tested configuration yields no recommendation. Run the separate [mixed-load qualification](#mixed-load-qualification) for scheduling changes.

### Instance manager
Runs in the gateway process every 20 s, and within seconds of a failed request.
- **Replica count.** Whenever a family's first instance is loaded, the instance manager loads the missing instances with the family's context length and parallelism (memory permitting, with `headroom_gb` kept free). It never loads a family from nothing, except an embedding family (`"kind": "embedding"`), which it loads whenever it is missing, and never unloads for idleness.
- **Crash recovery.** It tails LM Studio's server logs (`~/.lmstudio/server-logs`) for engine failures and confirms them against `lms ps` and the REST model listing (two reads 20 s apart). The crashed instances are reloaded with their original settings, at most 3 times per instance per hour; after that the family is left down for a person to reload (`localmodels use <model>`), and is retried hourly. The count and the give-up hold for one boot and one set of load settings: a reboot, or a change to the family's `key`, `copies`, `context`, or `parallel`, drops the reloads counted before it and reloads a family that is down at once, with its current settings (`reset` in `localmodels crashes`). Every CLI load must be confirmed in a fresh listing with the exact identifier, context, and slot count; exit zero alone is not success. A reloaded instance serves at once, even while a sibling waits for memory. Each crash is recorded with the tokens the instance had processed since load.
- **Stall watchdog** (`watchdog.py`). LM Studio's engine can stop mid-answer without crashing while LM Studio still lists the instance and keeps taking requests for it (seen on an M5 Max under memory pressure: two instances, the same day; requests routed there waited for their clients' one-hour timeout, four at a time for 8.5 hours). From the per-instance lines LM Studio's log carries (prompt processing about every second, and each reasoning, tool-call, or answer step), an instance is stalled when a request has been answering on it for 120 s with no engine line since it was sent (a time-to-first-token limit, kept per instance because a non-streaming answer shows nothing until it is whole), or when it has had requests in flight and no engine line for 600 s (measured on healthy instances over 7,763 requests: first line within 42 s, never more than 195 s without one). The server's own lines on taking a request do not count, and nothing is judged unless LM Studio's log is being written and has shown an engine step within a day. A stalled instance gets nothing new; each request in flight on it is cut and sent again to another instance or a peer when nothing of its answer has reached the client (a stream under way ends with an error event); it is then reloaded without a drain (its older sibling first, as for a recycle), at most 3 times per family per hour. Passive health checking with outlier ejection, as load balancers do it (Envoy's outlier detection, NGINX's `max_fails`); per family `"watchdog": {"first": 120, "silent": 600}`, or `false`. Each stall goes in the crash record with its reload.
- **Pre-emptive recycling.** The measured Metal resource-limit crashes came after 931k to 1.18M tokens processed by one instance with short completions, and near 205k tokens written with long ones. Before configurable thresholds (default: 300k tokens processed or 150k written since load, whichever comes first, where it drains; 73% of that, where it reloads when idle), each instance is drained (no new requests routed to it, in-flight ones finish), unloaded and reloaded with the family's settings, one instance at a time, so the family stays available throughout: the worker-recycling pattern (compare gunicorn's `max_requests`). LM Studio resolves an unload by identifier to the oldest-loaded instance of that model key, and a family's first replica is named by its key, so an older sibling is recycled first; after each unload the instance manager checks which instance went and reloads a wrong one at once. The processed count includes the context of the requests in flight on the instance, so prompt-heavy work (agent conversations that re-send their history) drains it before the requests in flight carry it past the threshold; an instance past its threshold drains 30 s after its sibling's recycle instead of two minutes, and one that crashes while draining is done (the crash reload is its recycle). A batch can request fresh instances at start (`POST /hub/recycle`; instances past `before_batch` of their threshold go first). An instance loaded with other settings than its family's (from LM Studio's window or a just-in-time load) is recycled the same way.

### Local agents

- **Agent jobs:** `ask` and `batch` support a tool-calling loop on the model with read-only file tools (`read_file`, `list_files`, `grep`). MCP file roots must be inside the session's Git checkout or its main worktree, or inside the session folder outside Git. The home folder, `~/Library`, and the home folder's dot-folders are excluded. Worktrees share job results; independent checkouts with the same display name do not. Paths, file names, search text, and tool arguments stay in the private job record, never shared `X-Step` telemetry. Regex searches run in a child process killed at the 20-second wall-clock deadline, so catastrophic backtracking cannot hang an agent worker. `job_status` returns a full answer by label. Structured output uses strict `response_format: json_schema` first; a plain JSON fallback fails if any constraint cannot be checked locally. Thinking is disabled for the schema step, and an empty structured answer is retried once. The MCP `guide` tool returns whole sections without a silent character cutoff. `ask` retries service interruptions for up to an hour; a durable batch waits for its pinned model to return.
- **Durable batches:** `localmodels batch`, MCP `batch`, and `POST /hub/batches` accept agent jobs, embedding requests, or chat completions. An optional project-scoped submission key returns the original job on identical retries and conflicts with changed inputs or options. A serving worker starts a detached runner under an exclusive per-batch lock, with a global budget of four runners and 64 aggregate item workers; a runner failure is recorded and retried with bounded backoff. Outcomes are committed to the project's SQLite database by `custom_id`. A replacement resumes unfinished items; only an explicit retry clears failures. The allowlist defaults to local execution and each eligible replica must match the run's model fingerprint. Agent context trimming uses the smallest context among matching permitted replicas, including peers. See the [batch contract](../GUIDE.md#durable-batches) for submission, status, results, and retries.
- **Workflows.** Submit a JSON object with `stages` through the batch API or CLI, or use MCP `workflow`. The optional top-level `roles` object in `models.json` maps stage roles to model IDs. The submission can override these mappings. See the [example and retry rules](../GUIDE.md#workflows).
- **Search.** `localmodels search` and MCP `search_project` return quotations from the project. An explicit embedding model enables a private incremental vector index. `localmodels index` builds or clears it. MCP `verify_citation` checks a quotation against its file revision.

### Run progress
Each client row follows the run on its requests. Ambiguous rows have no run control. `POST /hub/runs` returns `run_id`; use it in subsequent plan updates or durable submission envelopes, and as `X-Run-ID` on inference. Updating an active plan retains the generation. Declaring the same project and label again after an explicit end creates a new generation. A bound job cannot start work under its successor.

An older detached batch runner can still have a phase update in transit after a worker upgrade. If a name-only update exactly matches its declaration and the gateway cannot identify an ordinary client, `/hub/runs` returns `409`. Include the intended `run_id` to disambiguate the update.

Work is described in four levels: project, *run*, *phase*, *item*. A client declares a run with request headers (`X-Run`, `X-Run-Total`, `X-Run-Done`); the dashboard shows the run and the phase it is in (parsed from `X-Step: <phase> N of M`), each with a progress bar, remaining time, and a local-time ETA. Remaining time is measured throughput over the last 15 minutes or 20 units, whichever spans further back; before the third unit completes it is seeded from the previous run of the same name. There are no assumed constants, so estimates are per machine. A client that sends only `X-Step: <phase> N of M` gets the phase bar.

A run in phases names each request's phase (`X-Phase`, `X-Phase-Total`, `X-Phase-Done`) and declares the phases to come once (`POST /hub/runs` with `{"run", "phases": [{"name", "items"}]}`), so the whole run has a size and a finish before its later phases start. Each phase is estimated in tokens per item (measured in the phase, else from the same phase in an earlier run, else from the run's other phases) and converted to time by the tokens per second the run is getting now, so the estimate follows the load. The agent engine does this itself: `agent.batch(..., run=, phase=)` and the MCP `batch` tool's `run` and `phase`.

### Peers (other Macs)
Every host runs its own hub; the one the clients use (the front) lists peer gateways in `peers`, and a host that serves replicas sets the address of its link listener in `serve`. Over a Thunderbolt Bridge link with fixed addresses:
- **Replicas across Macs.** The front polls each peer's `GET /hub/peer` every 2 s (families loaded, slots, busy slots, this front's requests, fingerprints, maintenance, and the instance manager's warnings). A peer's instances of a family count as one more replica, with capacity `slots − (busy − this front's)` across its usable instances. Loading, down, draining, and stalled instances contribute no slots or context budget. `at_once` includes the peer's capacity. Batch requests fill each Mac's first instance before a second instance on any one Mac (local first instance, peers' first instances, local second instance, the peers' rest); `chat` and `ask` take local instances first. While this Mac's CPU is saturated, the peers' free slots come first for every kind (*Load-aware routing*, below). Measured on the extraction load of `tools/loadbench.py`: one M5 Max instance ×4 156.4 tokens/s, two ×8 192.6 (+23%), and a MacBook Pro M4 Pro peer ×4 73.3 on top (≈266, +38%; GUIDE.md, *Peers*).
- **Load-aware routing** (`routing.py`). A full CPU slows a local engine although its work is on the GPU (measured on an M5 Max at 0% idle: about 1 token/s, against 63 to 67 alone at 72% idle), while a peer's CPU is its own. The memory sampler reads the host's CPU ticks every second (mach `host_statistics`, `HOST_CPU_LOAD_INFO`) and publishes the busy fraction over the last 3 s in `run/admission.json`; at or above 90% for 5 s, the peers' free slots come first for every kind, and below 75% for 5 s the normal order returns (hysteresis). A peer reports its own reading in `GET /hub/peer`, and one whose CPU is saturated too keeps its normal place. Prefix affinity and admission by context size still apply. `localmodels`, the `status` tool and the dashboard say when routing has shifted and why. `"cpu_routing": {"above": 0.9, "below": 0.75, "seconds": 5}` in `models.json` (the defaults), or `false`.
- **Model identity.** A family matches across Macs only when the family id, the loaded variant (`lms ps --json` `selectedVariant`), the size in bytes, the format, and a digest of the model's definition (`~/.lmstudio/hub/models/<key>/model.yaml`, `manifest.json`) all match; `families.<id>.variant` pins the variant to accept when this Mac has no fingerprint of its own yet.
- **Attribution.** The front forwards `X-Project`, `X-Session`, `X-Kind`, `X-Step`, `X-Run`, `X-Run-ID`, `X-Run-Total`, `X-Run-Done`, `X-Phase`, `X-Phase-Total`, and `X-Phase-Done`, with `X-Hub-From`. The peer accepts the generation ID from the authenticated front and holds a lease under its project. The front logs `copy: "<family> on <peer>"`; only the peer counts those tokens toward recycling.
- **Failure.** A refused connection or `X-Hub-Admission: capacity` or `unavailable` on a peer error lets the front requeue the request. Other HTTP errors pass through. The peer gets at most 5 s of the remaining admission budget. Polling backs off from 2 s to 10 s on a peer that does not answer. The dashboard shows the reason, the time to the next poll, and a **poll now** button. `localmodels peer log` records each state change and its reason. After a token rejection, polling resumes when the token or settings change, or after 5 min. TCP keepalive detects a dead link in about 25 s.
- **The link listener.** With `serve` set, the gateway also listens on that address, bound to its interface (`IP_BOUND_IF`), and accepts only requests with the shared token (`X-Hub-Token`, constant-time compare) and no `Origin`: inference endpoints, the model listing, `/hub/peer`, `/hub/health`, `POST /hub/peer/ensure-embeddings` (request downloaded embeddings), and `POST /hub/off` and `/hub/on` (switch this Mac's local models off and on). Scoped IPv6 is accepted only for link-local addresses on a valid local interface, for listeners and outbound connections alike; a scoped global address is refused before traffic. It is reconciled with the settings every 5 s (no restart).
- **Per host.** Maintenance windows, recycling, crash recovery, and the instance manager stay local to each host. In peers-only mode the front requests its missing embedding families from available peers. The peer loads only locally downloaded embeddings beside its chat models. The front's `/api/v0/models` shows a matched peer embedding as loaded after confirmation. A request received over the link is served locally only. The instance manager recognises LM Studio's loading-guardrail refusal, does not retry until the guardrail setting or `iogpu.wired_limit_mb` changes, and does not recycle a single-instance family before it has loaded it on that Mac once; it reports a model larger than the GPU's wired limit, or one that fits only because the limit was raised by hand. `localmodels peer gpu-limit` writes the boot LaunchDaemon (`com.local-models.gpu-limit`, `sysctl iogpu.wired_limit_mb=<total − 8 GB>` at load) and prints the `sudo` lines that install it.
- **Dedicated peers.** A family with `"load_at_start": true` is loaded by the instance manager when the gateway starts and none of it is loaded (after `lms daemon up` if LM Studio is not running, and once the GPU limit fits it; 3 tries, 30 s apart). On such a host no load waits for free memory: at start, after a crash, or for a missing replica, the instance manager waits only until the GPU wired limit holds the instance beside what is loaded, since macOS compresses or swaps what other programs hold, as at every recycle (on a 48 GiB host with a 35.2 GiB model, free memory never again reached weights plus `headroom_gb` after a crash). A family that crash recovery left down before a reboot is reset and loaded at the first instance-manager pass after it, not at the hourly retry. A login LaunchAgent `com.local-models.load-at-login` from before the hub keeps the job while installed; `install` retires it once a family has `load_at_start`.
- **Copying a model to a peer.** `localmodels peer copy-model <model> <user@peer>` replicates a catalog model to the peer as LM Studio stores it: the definition folder, the variant's weights folder (rsync over SSH), the two `model-data.json` records (merged into the peer's superjson Map, preserving its entries and `undefined` annotations, with a backup) and the default load config. It refuses while LM Studio runs on the peer; `--dry` prints the plan. With the guardrail on and a model above three quarters of the GPU limit, the peer reports that loads will be refused before any is.
- **LM Link** is not used; `lms ps` rows from LM Link devices (`deviceIdentifier` set) are excluded from the local listing.

### Maintenance windows
`localmodels maintenance in 15m | at HH:MM | now | after-batches [for 30m] [reason]`.
- **Announced:** every response carries `X-Hub-Maintenance` (phase, ISO 8601 start and end, reason), and `/hub/health`, the dashboard, the `status` tool, and a Claude Code hook (`SessionStart` and `UserPromptSubmit`, about 50 ms, silent unless a window is set; it exits 0 whatever happens, even with the hub's installed copy gone, so it never refuses a prompt) all report it.
- **Active:** new requests get `503` with `Retry-After` set to the window's end (`overloaded_error` on `/v1/messages`). In-flight requests complete, and queued ones are refused when dequeued. The instance manager performs no loads, reloads, recycles, or server starts.
- **`off`:** the families loaded at the active window's start are restored before admission resumes. Intentional unloads in the window are not crashes. Ending a future or nonexistent window preserves pending recovery.

### Switching the local models off
`localmodels off [--force] [reason]` or the dashboard's **turn models off** (`POST /hub/off`): a standing state with no end, kept in `off.json` across gateway restarts and reboots. New requests get `503` with `Retry-After: 300` and `X-Hub-Maintenance: on; switched-off`; once no request is in flight the instance manager unloads every instance and verifies the listing is empty; until it is switched on nothing is loaded, reloaded, or started (crash recovery, missing replicas, recycles, `load_at_start`, LM Studio's server), and a front skips this Mac as a peer. A model loaded by hand afterwards is left alone. Refused (`409`) while a run holds a lease on a loaded model, unless forced. `localmodels on` or **turn models on** (`POST /hub/on`) reloads the families that were loaded (every family in the settings when none was); their replicas follow. The dashboard's button follows the switch until it is done (waiting for the requests in flight, unloading; loading, with the families and seconds so far) and then says what came of it; `/hub/snapshot` carries the same as `maintenance` and `switching`. The Claude Code hook stays silent while switched off. While switched off, `at_once` (the `status` tool, `localmodels`) is 0 and no slot counts as serving on any screen.

**Peers only:** `localmodels off --peers [reason]`, the dashboard's **peers only** or `POST /hub/off {"peers": true}`: this Mac's local models switched off as above, while the gateway keeps admitting requests and sends every one to its peers' slots. A peer that is up but full is waited for like a slot here: a request it refuses for want of a slot or context room within 5 s goes back in the queue until its next report shows room (up to 12 refusals; the request's log row notes that it was requeued); a request no peer can serve (down, maintenance, another model), on arrival or while it waits, gets `503` with `Retry-After: 30`, and its log row says why. Nothing is cut and no lease refuses it: this Mac's instances are unloaded once the requests on them (and every slot held on them) finish, and nothing is loaded here until `localmodels on` (no crash reload, missing replica, `load_at_start`, or server start). Responses carry `X-Hub-Maintenance: peers-only; switched-off; ...`; `at_once` counts the peers' free slots alone, and `localmodels`, the `status` tool, the dashboard, and the menu-bar app say that requests go to the peers. `localmodels off` and `localmodels off --peers` switch between the two without reloading anything.

**Switching models:** the dashboard's **switch model** (`GET /hub/models`, `POST /hub/use`) loads a downloaded chat model in place of what is loaded, either to **serve projects** through the gateway or for **manual use**, with this Mac switched off to peers only. A model that does not fit the GPU limit is refused before anything is unloaded, and a failed load puts the earlier families back. Details: [GUIDE.md](../GUIDE.md), *Swaps*.

### Pausing a run
| Operation | CLI | HTTP | MCP `run_control` |
|---|---|---|---|
| Inspect | `localmodels inspect --run-id ID` | `GET /hub/runs?run_id=ID` | `{"run_id":"ID","action":"inspect"}` |
| Pause | `localmodels pause --run-id ID --why review` | `POST /hub/pause` with `{"run_id":"ID","why":"review"}` | `{"run_id":"ID","action":"pause","why":"review"}` |
| Resume | `localmodels resume --run-id ID` | `POST /hub/resume` with `{"run_id":"ID"}` | `{"run_id":"ID","action":"resume"}` |

Inspection lists `blockers`: each has `reason`, `since` (Unix time), and `automatic` (whether it can clear without an operator). Requests already answering finish; paused requests leave admission and durable batches release their runners. An ended generation can still be inspected until its label is redeclared. Pause and resume reject ended or superseded IDs. A project-wide pause survives a run-specific resume. `localmodels pause <project>` and `localmodels resume <project>` control the whole project, and `paused.json` persists pauses across restarts.

A front switches a peer's local models off and on the same way: `localmodels peer off <name> [--force] [reason]` and `localmodels peer on <name>`, or the dashboard's **turn <name> off** / **turn <name> on** (`POST /hub/link/off`, `POST /hub/link/on` with `{"peer": <name>, "force"?, "why"?}`). The front sends `POST /hub/off` or `/hub/on` to the peer over the link with the shared token; the peer applies it as its own `localmodels off` / `on` (its leases refuse an off with `409` unless forced, and the reason names the front), and the front polls it at once and routes nothing there until it is on. Switch-off options must be a JSON object; `force` and `peers` take JSON booleans. `POST /hub/off` also accepts an empty body. Invalid options return `400` before switching or forwarding.

### Menu-bar app (optional)
`localmodels app install` builds `Local Models Hub.app` on this Mac from `app/` with the Command Line Tools' `swiftc` (`xcode-select --install` if missing), signs it ad hoc and puts it in `~/Applications`; a local build carries no quarantine attribute, so it opens without a Gatekeeper prompt and needs no Developer ID. It is a client of the gateway only: it reads `/hub/snapshot` every 5 s (2 s while its menu is open, backing off to 30 s while the gateway does not answer) and calls the endpoints the dashboard uses.
- **Icon:** a monochrome template of the chip mark: the die filled while some slot can take a request, outlined when the local models are off, nothing is loaded, or the gateway does not answer, and a dot at the corner when something needs attention (a crash, a peer unreachable or refusing the token, recorded errors, a settings or write problem). Its accessibility label says the state in words.
- **Menu:** slots active and queued; the alerts (a click opens the dashboard); this Mac and each peer with its state and **Turn … off / on** (`POST /hub/off`, `/hub/on`, `/hub/link/off`, `/hub/link/on`; off asks first, and a `409` names the leases before forcing); **Start gateway** when it does not answer; **Open dashboard**; **Launch at login**.
- **Notifications:** an instance left unloaded after a crash, and a peer unreachable for more than 60 s; each once, none for what was already so at launch.
- **Extensions:** any program on this Mac can add its own section by writing a manifest in `~/Library/Application Support/LocalModels/extensions/` and serving its menu as JSON on localhost. The section sits in the menu itself after the hosts, under its name: **Open** its page first, then its alerts, its summary, and its own lines; its events become notifications, and the app acts for it only with a page or a POST on its own origin or a verb its manifest lists (GUIDE.md, *Extensions*). The dashboard shows each as a chip that opens its page, or starts it when it does not answer. `localmodels ext` lists them, `localmodels ext check` reads each against the protocol.
- **Updates in place:** each poll (every 5 s, every 2 s while the menu is open) changes only the items whose title, action, or state changed, so a submenu open under the pointer stays open and nothing redraws for nothing.
- `localmodels app` says whether it is installed and running; `localmodels app uninstall` removes it and its login item; `localmodels check` runs its tests (`app/tests`) when `swiftc` is present and reports an installed app built from another release.

### Observability

- **Efficiency.** `GET /hub/efficiency?hours=6` and `localmodels efficiency --hours 6` return totals, stages, hosts, the current operating profile and recommendations. Integer windows range from 1 to 24 hours (default 24). The dashboard offers 1, 6 and 24 hours. Queue measurements omit hold time. The first visible streamed text measurement includes admission time and excludes reasoning deltas. Successful generation time includes prompt processing. Input and output rates each use requests with both matching token counts and timing. Extra attempts include failed requests. Host totals count only successful responses.
- **Embeddings.** The `embeddings` section groups successful calls by host and workload (`single`, `bulk`, `unknown`). Service p95 excludes queue time, recovery holds and run pauses. A string or flat token array counts as one input. Each entry in an array of strings or token arrays counts separately. The total includes known counts even when service time rounded to zero. Inputs per second divides known inputs by summed service time for calls with positive time and known counts. Older records still contribute to latency.
- **Operating profile.** `POST /hub/profile` with `{"profile":"balanced"}` or `localmodels profile balanced` sets this Mac's profile. Use `localmodels profile` to inspect it. Both HTTP endpoints are local to the gateway.
- **Dashboard** at `http://localhost:1235` ([pictures](#dashboard)): one page, no build step, fits one screen. It shows:
  - per-instance slot occupancy by project (one module per slot), and tokens processed against the recycle threshold; the card's layout scales to its space for any number of models, folding detail as models are added;
  - active clients with batch and job progress;
  - Claude Code and OpenCode sessions active in the last three hours, newest first, with the client, project, title, and working or idle state. Claude Code activity follows transcript modification times; OpenCode reports busy and idle times in its local V2 session table. The hub opens that database read-only (`~/.local/share/opencode/opencode.db` by default, or `OPENCODE_DB`); it counts working child agents under their parent and reads no messages;
  - memory as one pool across this Mac and its peers, with a per-host breakdown;
  - GPU and CPU load for this Mac and each peer (the SoC tile);
  - 15-minute to 24-hour series of concurrency, throughput, requests, and memory (stacked by host);
  - crashes and recycles marked on the time series (the full record: `localmodels crashes`);
  - a line while the hub has recorded an error in the last 10 minutes (the full record: `localmodels errors`).
  - one color, Haedo Labs™ Sapphire (`#0f52ba`) by default; the footer's color setting takes the Mac's system accent (System Settings > Appearance) or a color of one's own instead, and every series step is drawn again from it (same OKLab lightness, its hue and chroma). The choice is kept per browser.
- **Screenshot mode and a demo workload.** `localmodels present on [for 2h] [show a,b]` shows the named projects (by default the demo's and the hub's own) by name and every other project as "other" on every screen until it ends: no script names, batch names, session titles, or error details. `localmodels demo [--minutes 60]` runs three generic projects' batches over records it makes up (no file is read), with enough requests at once to fill every slot, this Mac's and its peers', plus two waiting. `localmodels pictures [--out docs] [--dry]` then makes the README's pictures: headless Chrome with a profile of its own draws the dashboard at 1512 × 900 and 1728 × 1117, at 2x, dark and light, and cuts the close-ups along boxes the page measures itself (`?rects`); it runs only in screenshot mode with at least 5 minutes left. The pictures above were made with all three.
- **JSON endpoints:** `/hub/health`, `/hub/status`, `/hub/snapshot`, `/hub/history`, `/hub/recent`, `/hub/efficiency`, `POST /hub/profile`, `/hub/accent` (the Mac's system accent color), `/hub/errors`, `/hub/runs` (the runs going on, every phase estimated, each with the pause that holds it; `POST` declares a run's plan), `/hub/peer` (this Mac's report as a peer), `/hub/link` (this Mac's view of its peers; `POST` polls them now) and `/hub/extensions` (the extensions, each menu answering or not, with its summary and alerts); `/hub/models` lists the downloaded chat models and what a switch to each would do, and `POST /hub/use` (`{"model", "context"?, "parallel"?, "serve"?}`) switches to one; `POST /hub/off` and `POST /hub/on` switch the local models off and on; `POST /hub/pause` and `POST /hub/resume` (`{"project", "run"?}` or `{"key"}`) pause and resume a run or a project; `POST /hub/link/off` and `POST /hub/link/on` (`{"peer": <name>}`) switch a peer's; `POST /hub/extensions/run` (`{"id", "verb"}`) runs one of the verbs an extension's manifest lists (the dashboard's **start**).
- `/hub/snapshot` and `localmodels dash --json` list both clients in `sessions`. Each row's `source` is `Claude Code` or `OpenCode`; the existing `claude` list contains only Claude Code rows. MCP `status` reports `working` and `idle` counts under `claude_sessions` and `opencode_sessions`.
- **CLI:** `localmodels` (status), `open` (the dashboard in the browser), `dash` (live TUI), `log`, `crashes`, `errors`, `maintenance`, `pause` and `resume`, `heavy` (the heavy-run queue: `run`, `hold`, `release`), `step` (step timings and estimates), `name`, `present`, `demo`, `peer`, `swapcheck`, `use`, `keep`, `recycle`, `ask`, `batch`, `jobs`, `prune`, `search`, `index`, `profile`, `efficiency`, `optimize`, `check` (self-test), `start`, `stop` and `restart` (the gateway), `install`, `uninstall`, `commit` (local release), and `push` / `publish` (GitHub).

`localmodels` prints the same state in a terminal, during the run pictured above:

```text
gateway: listening on http://localhost:1235
LM Studio: server up · qwen/qwen3.6-35b-a3b: 2 replicas, 8 slots (generating, 8 active, 70.3 GB)
  peer m4pro: reachable, 38.9 ms RTT via Thunderbolt Bridge (bridge0) · qwen/qwen3.6-35b-a3b: 1 instance, 0/4 slots free for this gateway (3 busy, 4 from this gateway)
  tokens since load: qwen3.6-35b-a3b:2 203k (91% of recycle threshold) · qwen3.6-35b-a3b 160k (73% of recycle threshold)
crashes in the last 24 hours: 5 · the last: 08 Nov 06:30 qwen/qwen3.6-35b-a3b, replica 2: RuntimeError: [metal::malloc] Resource limit (499000) exceeded. · reloaded by the instance manager after 13 s (localmodels crashes)
clients:
  docs: batch on qwen3.6-35b-a3b · 2 active, 1 queued · started 12:36 · batch summaries: 1256 of 1304, 2 min left, done about 13:36 · job notes: 1256 of 1304, 2 min left, done about 13:36 · Claude Code
  research: batch on qwen3.6-35b-a3b · 5 active, 1 queued · started 12:36 · batch consistency check: 782 of 812, 2 min left, done about 13:36 · job records: 782 of 812, 2 min left, done about 13:36 · Claude Code
  evals: batch on qwen3.6-35b-a3b · 5 active · started 12:36 · batch answer grading: 960 of 997, 2 min left, done about 13:36 · job answers: 960 of 997, 2 min left, done about 13:36 · Claude Code
Claude Code sessions: 1 active (local-models), 2 idle in the last 3 hours
OpenCode sessions: 0 active, 0 idle in the last 3 hours
last hour via the gateway: evals 960 requests, 585,280 tokens; docs 1256 requests, 393,769 tokens; research 782 requests, 720,990 tokens
last 7 days: 2123 queue waits > 2 s (302.3 min total), 1 swap refused
```

Since admission by context size, the status also prints each instance's context in flight against its budget (`context in flight: qwen3.6-35b-a3b:2 41k of 95k · …`).

## Install

**Requirements:**
- a Mac with Apple silicon;
- [LM Studio](https://lmstudio.ai) with at least one model downloaded;
- its CLI, `lms` (open LM Studio once, then run `~/.lmstudio/bin/lms bootstrap`);
- `python3` 3.9 or later.

Also disable **just-in-time model loading** in LM Studio's developer settings; the gateway never needs it.

**The short way:** in Claude Code, say *"Set up the local-models hub from github.com/haedolabs/local-models-hub."* Claude reads the next section and does the rest.

**If you are Claude Code setting this up for someone:**
1. Check the requirements: `uname -m` prints `arm64`; `~/.lmstudio/bin/lms ls` lists at least one model (if `lms` is missing, ask the person to open LM Studio once and run `~/.lmstudio/bin/lms bootstrap`); `python3 --version` is 3.9 or later. Stop and report anything missing rather than working around it.
2. Slash commands are the person's to type. Ask them to type the two plugin lines below; if they would rather not use the plugin, clone the repo and run `bin/localmodels install` yourself (the terminal install below).
3. Run `localmodels check` and show its output verbatim. If anything fails, read `~/Library/Logs/LocalModels/gateway.log` and report what it says.
4. Show the settings the install wrote (`~/Library/Application Support/LocalModels/models.json`, sized to this Mac's memory and downloaded models) and confirm the family is the model they want kept loaded.
5. Ask the person to disable just-in-time model loading in LM Studio's developer settings.
6. Tell them: point clients at `http://localhost:1235/v1` instead of port 1234 (any API key); the dashboard is at http://localhost:1235; the MCP tools appear in Claude Code from the next session on.
7. Never stop LM Studio's server, and never load or unload a model the person did not ask you to.

**With Claude Code** (the repo is a Claude Code plugin and its own marketplace), in any session:

```
/plugin install local-models --marketplace haedolabs/local-models-hub
/local-models:setup
```

The first line installs the plugin (the MCP server, a skill with the client contract, and the maintenance hook); the second has Claude install the gateway on this Mac and run the self-test. On Claude Code before 2.1.275: `/plugin marketplace add haedolabs/local-models-hub`, then `/plugin install local-models@local-models-hub`.

**Without Claude Code**, in a terminal:

```bash
git clone https://github.com/haedolabs/local-models-hub.git ~/local-models
~/local-models/bin/localmodels install
```

`install` does the following:
- builds an immutable release of the code, `~/Library/Application Support/LocalModels/releases/<digest>/`, points `hub` there and starts the gateway's supervisor from it as a LaunchAgent (`KeepAlive`, `AbandonProcessGroup`, `ProcessType` `Interactive`, started at login). With no `ProcessType`, launchd throttles a job to priority 20 against 31 for other programs, and its workers and any LM Studio server they start inherit that: on a saturated CPU the engines then answered at about one token a second;
- writes the settings file if there is none, sized to this Mac: the measured default when its model is downloaded and two instances fit, else the largest downloaded model that fits, as two instances when two fit;
- registers the MCP server at user scope (when `claude` is on `PATH`), adds the maintenance hook to `~/.claude/settings.json`, and adds one signpost line to `~/.claude/CLAUDE.md` (`--plugin` leaves all three to the plugin; `--no-claude` skips them);
- links `localmodels` onto `PATH`.

Options and related commands:
- `--dry` prints the plan and writes nothing.
- Rerun `install` after changing the code. Workers with the same shared-state protocol overlap during the handoff. A protocol change waits up to `--wait` for idle before draining workers; if still busy it exits 3 with the previous worker accepting. A missed health response is checked against the supervisor and retried; ambiguous liveness stops installation. An existing release is reused only after its deployed bytes and `RELEASE.json` metadata match its digest; corruption is rejected before a worker runs it. A failed supervisor upgrade explicitly restarts and verifies the old supervisor, not only the hub symlink. On a saturated CPU (90% busy or more over a wait), worker startup and verification can take 6 times longer. A CPU timeout marks nothing bad: `install` tries again while `--wait` allows. `--dry` reports the proposed release and path without writing the release or its lock, and returns an unsuccessful plan's exit code (GUIDE.md, *Deploys*).
- `localmodels restart` is the same handoff for the same release. `rollback` hands back to the last good release and verifies it on both loopback addresses. If the supervisor changed on the same control-channel version, the previous supervisor adopts the restored worker. `restart --cold` and `stop` wait for no request in flight (`--now` does not).
- Run-ID controls use shared-state protocol 3. A transition to or from protocol 2 waits for an idle handoff so a worker with name-only controls cannot handle an ID-based pause or resume.
- `localmodels check` runs the sandbox suites and live checks of the installed gateway. It probes an embedding model on an embedding-only host. With no model available it reports **installed but not serving**. `localmodels uninstall` waits for quiet and an idle swap lock, then removes the gateway integration and release/run state. Settings, names, request/crash records, private jobs, extensions, LM Studio logs, and the menu-bar app remain; remove the app with `localmodels app uninstall`.

Then point clients at `http://localhost:1235/v1` (any API key), or `http://localhost:1235` as the `base_url` of an Anthropic SDK client.

**Releases** (maintainer):
- **Commit locally:** commit the intended edits, then run `localmodels commit` from the clean checkout. It increments the patch number, stamps `localmodels/__init__.py` and `.claude-plugin/plugin.json`, commits those two files, and creates an annotated `vX.Y.Z` tag. An explicit `--version X.Y.Z` must be higher than the current version for a new release. It runs only from the checkout the first `localmodels install` recorded, on origin's default branch, and reads origin's tags first: a version tagged there, or below one tagged there, is refused, as is a release while origin cannot be read (`--offline` skips the read; push still refuses a version origin has). `--dry` previews it. `localmodels install` installs the local release.
- **Push to GitHub:** `localmodels push` (alias `publish`) requires that tag at HEAD, in the recorded checkout, on origin's default branch. It runs the sandbox tests (holding each suite that passed on the same code by the same Python: `localmodels check` leaves a receipt per suite in `receipts/`, keyed by the checkout's contents with the version stamp left out), `claude plugin validate`, and the privacy and secrets checks before pushing the branch and its exact tag atomically. `--version X.Y.Z` verifies the existing version. A non-fast-forward branch or conflicting remote tag stops both updates. `--dry` checks without updating GitHub.
- The privacy check reads each outgoing commit's added lines, file names, message, and annotated tags against a word list outside the repo (`~/Library/Application Support/LocalModels/private-words.txt`: one regex per line, plus `allow: <regex>` exceptions). A later commit does not clear an earlier hit. The secrets check reads the same commits for credential formats, key files, and files that run code on GitHub or on install. The release and pre-push checks report commit IDs and line numbers where available. File names, tag names, and matching text are redacted.
- **Every push**, not only a release: `localmodels install` writes a pre-push hook into the checkout (`localmodels prepush`) that runs the privacy and secrets checks on whatever a plain `git push` sends, and refuses a push that would rewrite or delete a branch on the remote, or overwrite a commit there this checkout has not seen (`LOCALMODELS_ALLOW_REWRITE=1` lets a rewrite or deletion through on purpose; the checks have no bypass). Another tool's hook that runs it first from `pre-push.chained` counts as in place.
- Plugin users pick up a pushed release with `/plugin update`, then `/local-models:setup`. `/hub/health` reports the version and code digest the gateway is serving.

### Mixed-load qualification

From the candidate checkout, use the same harness, Mac, and Python interpreter for both sandbox measurements. Set `BASELINE` to a clean checkout of the patched 3.x release tag and `REPORTS` to an existing directory with unused report filenames.

```sh
python3 tools/loadbench.py mixed controls --checkout . --smoke
python3 tools/loadbench.py mixed measure --checkout "$BASELINE" --out "$REPORTS/baseline.json"
python3 tools/loadbench.py mixed measure --checkout . --out "$REPORTS/candidate.json"
python3 tools/loadbench.py mixed compare --baseline "$REPORTS/baseline.json" --candidate "$REPORTS/candidate.json"
python3 tools/loadbench.py mixed controls --checkout .
```

Smoke checks do not qualify a release. Run the two 10,000-item interruption tests separately, one for embeddings and one for chat:

```sh
python3 tests/test_batches.py --acceptance Durable.test_two_gateways
```

## Configuration

`~/Library/Application Support/LocalModels/models.json` (written by the first install; the repo's `localmodels/models.json` is the measured default it starts from):

```json
{
 "families": {
  "qwen/qwen3.6-35b-a3b": {"key": "qwen/qwen3.6-35b-a3b", "copies": 2, "context": 65536, "parallel": 4,
                           "recycle": {"tokens": 300000, "written": 150000, "soft": 220000, "before_batch": 0.5}}
 },
 "batch_at_once": 8,
 "headroom_gb": 8
}
```

| field | meaning |
|---|---|
| `families.<id>.key` | the model key `lms load` takes |
| `copies` | replica count: instances kept loaded while the first is loaded |
| `context` | context length per instance, in tokens |
| `parallel` | max concurrent predictions per instance (its slot count) |
| `recycle.tokens` | hard threshold: tokens processed (prompt and completion) since load at which an instance is drained and reloaded |
| `recycle.written` | hard threshold on tokens written (completions) since load; an instance is recycled at whichever threshold it reaches first (`0`: tokens processed only) |
| `recycle.soft` | soft threshold, in tokens processed: past it, an idle instance is reloaded (as a share of `recycle.tokens`, it applies to the written count too) |
| `recycle.before_batch` | the fraction of the threshold past which an instance is recycled when a batch requests fresh instances |
| `"recycle": false` | disables recycling for the family |
| `families.<id>.watchdog` | `{"first": 120, "silent": 600}`: seconds a request may answer on an instance with no engine line in LM Studio's log since it was sent, and seconds an instance with requests in flight may write none, before it counts as stalled (taken out of routing, its requests resent, reloaded); `false` turns the watchdog off |
| `families.<id>.admit` | `{"tokens": N}`: the context, in tokens, an instance may hold in flight (default: sized from its model's cost per token and the Mac's memory); `false` turns admission by context size off |
| `families.<id>.variant` | optional: the variant (`<key>@<quantization>`) a peer's instances must have, when this Mac has not loaded the family itself |
| `families.<id>.kind` | `"embedding"`: an embedding model kept loaded beside the chat families (loaded whenever missing, left loaded by `localmodels use`, out of the slot counts, admission budgets, recycles, and watchdog; GUIDE.md, *Embedding models*); default `"llm"` |
| `families.<id>.load_at_start` | dedicated peer: the instance manager loads the family at gateway start if no instance of it is loaded, and every load of it waits only for the GPU wired limit, not for free memory |
| `batch_at_once` | default upper bound on a durable batch's item workers, also bounded by current `at_once` capacity; an explicit `parallel` overrides it |
| `headroom_gb` | free memory kept when loading an instance (except a `load_at_start` family's), and when admitting requests on busy replicas; all local slots taken since the memory sample share one reservation budget |
| `name` | this Mac's name as its peers show it (default: the short host name) |
| `peers.<name>.url` | a peer's gateway, `http://<address>:1235` (the front's side; `localmodels peer add <name> <address>`) |
| `serve.address`, `serve.port` | this Mac as a peer: the address (and port, default the gateway's) its link listener binds (`localmodels peer serve <address>`) |

The shared token for peers lives in `~/Library/Application Support/LocalModels/peer-token` (mode 0600), identical on every host of the set, never in `models.json`; `localmodels peer token` creates it and prints an `ssh` command that copies it without displaying it. GUIDE.md, *Peers*, has the setup steps (fixed Thunderbolt Bridge addresses, the GPU wired limit, LM Studio's loading guardrail, macOS's Local Network permission).

The file is re-read when its modification time changes. A file that fails to parse, or has the wrong shape (`families` not an object of objects, `copies`, `context`, or `parallel` not a whole number above 0, `recycle` neither a boolean nor an object of numbers, `headroom_gb` not a number), leaves the last valid configuration in force and is reported on the status line, the dashboard and the `status` tool, naming the key. The gateway keeps the last file it read well as `models.last-good.json`, so a restart over a file that does not parse runs on that copy, and says so.

**Display names:** `~/Library/Application Support/LocalModels/names.json`, set with `localmodels name`, maps what a project is seen as (its `X-Project`, else its folder) to what every screen shows, at read time, so renames apply to past history too:
- `localmodels name project <as seen> <shown>`: one project shown under one name; a folder and a header can show as one.
- `localmodels name batch <project> <as seen> <shown>`: a label for one of its runs (`X-Run`), phases (`X-Phase`, or the phase in `X-Step`) or scripts.
- `localmodels name private <project>`: show only the labels set for it, with no session titles and no unlabelled scripts, steps, or batch names; `localmodels name public <project>` undoes it.
- `localmodels name forget <project> [<as seen>]`: drop one label, or the project's whole entry.

**Environment:**

| variable | meaning |
|---|---|
| `LOCALMODELS_PORT` | gateway port (default `1235`) |
| `LMSTUDIO_URL` | LM Studio's server (default `http://localhost:1234`) |
| `LMSTUDIO_LOGS` | LM Studio's server logs, for crash detection |
| `LOCALMODELS_STATE` | shared state directory (with it set, `install`, `uninstall`, `start`, `stop`, and `restart` refuse unless `LOCALMODELS_LABEL` is set too, so a sandbox shell never acts on the real LaunchAgent) |
| `LOCALMODELS_LABEL` | the LaunchAgent label (a second instance of the hub needs its own) |
| `LMS` | the `lms` binary, when it is not at `~/.lmstudio/bin/lms` |
| `OPENCODE_DB` | OpenCode's local session database; relative paths are under `$XDG_DATA_HOME/opencode` (default `~/.local/share/opencode`) |
| `LOCALMODELS_PRIVATE_WORDS` | the privacy-check word list for `publish` |
| `LOCALMODELS_HOME` | where project code that imports `llmshare` finds the repo |

**Request headers** (all optional):

| header | meaning |
|---|---|
| `X-Project` | overrides the attributed project (also `/p/<project>/v1/...`, for clients that only take a base URL) |
| `X-Kind` | `batch`, `chat`, `ask`, `eval`, `test`, or `other`; `chat` and `ask` are dequeued first |
| `X-Step` | free text shown on the dashboard; `<phase> N of M` drives the phase bar |
| `X-Run`, `X-Run-Total`, `X-Run-Done` | run name, total units, and completed units, for run progress |
| `X-Run-ID` | binds inference to one generation in the attributed project; if supplied, `X-Run` must match |
| `X-Phase`, `X-Phase-Total`, `X-Phase-Done` | the run's phase this request is for, its items and those done, for an estimate per phase |
| `X-Timeout` | the client's own timeout, in seconds; the gateway answers `503` at 90% of it |
| `X-Session` | a tag for the request log |

**Response headers:** `X-Run-ID` on inference attributed to a generation; `X-Hub-Maintenance` while a maintenance window is announced or active.

## Architecture

| module | role |
|---|---|
| `localmodels/gateway.py` | the gateway: attribution, admission, routing, proxying (streaming included), per-API completion and usage parsing, hold-and-retry across crashes, the request log, maintenance refusals |
| `localmodels/llmshare.py` | shared state: slot locks, leases, the swap lock, the model listing (`lms ps` and REST), settings, readers of the logs |
| `localmodels/models.py` | the instance manager: replica counts, crash reloads, recycles, swaps, restoring after maintenance, switching off and on |
| `localmodels/crashes.py` | LM Studio log tailing and crash classification; the instance manager's state and crash record |
| `localmodels/recycle.py` | recycle policy: tokens since load (and in flight) against the recycle threshold, draining, fresh starts; the reload of a stalled instance |
| `localmodels/watchdog.py` | the stall watchdog: each instance's engine activity in LM Studio's log against the requests in flight on it (a first-token limit and a silence limit) |
| `localmodels/supervisor.py` | the launchd job: holds the listening sockets, runs gateway workers from immutable releases, hands off between them, adopts them after its own restart; standard library only |
| `localmodels/worker.py` | one gateway worker under the supervisor: warm-up and self-test before it accepts, the singleton roles, the drain |
| `localmodels/deploy.py` | `install`'s paths: a fresh start, the one-time migration, a LaunchAgent change, a supervisor upgrade, a deploy |
| `localmodels/affinity.py` | prefix affinity: a digest of each request's opening, the instance that last answered that conversation, which goes first among the candidates |
| `localmodels/routing.py` | the slot order across this Mac and its peers, in one place, and load-aware routing: the CPU busy fraction (mach tick deltas), the shift to the peers with hysteresis; `Patience`, the deploy time limits that stretch on a saturated CPU |
| `localmodels/admission.py` | admission by context size: each request's estimated context, each instance's budget from its model's cost per token and the Mac's memory, the engines' footprints |
| `localmodels/runs.py` | run and phase progress, run plans (`/hub/runs`), and each phase's estimate in tokens per item at the run's throughput, from the request log |
| `localmodels/maint.py` | maintenance windows and the switched-off state (peers only included): state, header, notice |
| `localmodels/errors.py` | the error recorder: every caught exception in the gateway's endpoints, its background loops, and the dashboard's rendering, at most once a minute per place (`localmodels errors`, `/hub/errors`) |
| `localmodels/names.py` | display names (`names.json`) and screenshot mode (`present.json`), applied when a screen reads the records |
| `localmodels/demo.py` | the synthetic workload of `localmodels demo` |
| `localmodels/pictures.py` | the README's pictures (`localmodels pictures`): headless Chrome, the page's own crop boxes, screenshot mode required |
| `localmodels/peers.py` | peers: the shared token, the peer's report, the front's link (polling, backoff, capacity, model fingerprints), network checks (`ifconfig`, `route`, `networksetup`) |
| `localmodels/agent.py` | local agents: the tool loop, sandboxed read-only file tools, structured output, retries |
| `localmodels/batches.py` | private input and result storage, model pinning, batch recovery, and the `/hub/batches` API |
| `localmodels/workflows.py` | graph validation and conditional agent stages |
| `localmodels/retrieval.py` | working-tree search, vector index and exact citation checks |
| `localmodels/hardware.py` | power source, operating profile, opportunistic capacity and benchmark advice |
| `localmodels/efficiency.py` | request and token totals, matched input/output throughput, admission and first-text percentiles |
| `localmodels/mcp_server.py` | the MCP server (stdio) and the detached job runner |
| `localmodels/whois.py`, `sessions.py` | peer-process attribution; discovery of Claude Code and OpenCode sessions |
| `localmodels/web.py`, `dash.html`, `dash.py` | the dashboard and its JSON endpoints, with its typeface (`libre-franklin-400.woff2`, `-500.woff2`) and background (`pcb.svg`), served beside the page; the terminal UI |
| `localmodels/icon.py` | the icon as PNG (`/favicon.png`, `/apple-touch-icon.png`) and SVG; `python3 -m localmodels.icon` writes `brand/` and `docs/icon.png` |
| `localmodels/extensions.py` | the extension protocol: manifests in the state folder's `extensions/`, the menus they serve, the actions the menu-bar app may take for them (`localmodels ext`), and the dashboard's launcher (`/hub/extensions`, its start) |
| `localmodels/cli.py`, `bin/localmodels` | the CLI |
| `app/` | the optional menu-bar app (Swift, AppKit): `Glance.swift`, the snapshot and the extensions' menus read into icon, menu, and notifications; `Menu.swift`, the menu kept in place across polls; `main.swift`, the app; `tests/`, its checks |
| `hooks/hooks.json` | the plugin's maintenance hook |
| `tests/` | sandbox tests against a fake LM Studio on an ephemeral port (no model is ever loaded or unloaded), and two gateways with a fake LM Studio each for peers; each suite first imports `tests/_sandbox.py`, which points the state folder, the gateway port, LM Studio's address and logs, and `lms` into a temporary folder or at nothing, so no suite touches the live state; run by `localmodels check` and `publish` |
| `tools/` | `thinkbench.py` (thinking on versus off), `loadbench.py` (long prompts and long structured completions, one instance versus two; `--memory`: an instance's footprint against the context it holds) |

## Data, privacy, and trust model

The optional semantic index holds vectors and digests in a private database under `retrieval/` in the state folder. Use `localmodels index --clear` in the same project folder to remove it. Retrieval sends passages to a model only when an embedding model is explicitly selected. An approved peer may see these passages. Reuse stores private digests and a reference to a saved extraction. Removing the source job makes that reference unusable. See [records and privacy](../GUIDE.md#records-and-privacy) for model server logging.

**Reads:**
- peer-process metadata, for attribution: `lsof` for the socket's peer, `proc_pidinfo` for its working directory and parent, `KERN_PROCARGS2` for its arguments and environment;
- for coding sessions, Claude Code's session files and transcript metadata, and OpenCode's local session and project tables (read-only). Subagents are counts; a request from an OpenCode subagent is attributed to its root session without reading child titles, messages, or tool output;
- `ps` and `ioreg` for the Mac's load;
- LM Studio's server logs, for crash detection. LM Studio writes them, not the hub: with its "log prompts and responses" setting on they hold every completion whole and the start of each prompt string, on each Mac that answers a request (peers included); the hub neither writes nor prunes them.

**Writes** (in `~/Library/Application Support/LocalModels/`): `models.last-good.json` (the last settings the gateway read well), `link-events.jsonl` (each change of a peer's state: time, peer, states, reason; rolled at 1 MB), `profile.json` (operating profile), `run/power.json` (power source and sample time), `requests.jsonl` (rotated at 20 MB), `waits.jsonl` and `crashes.jsonl` (rotated at 2 MB), `keeper.json`, `maintenance.json`, `off.json` (switched off: since when, the families to reload, the model loaded for manual use), `switching.json` (a switch-on under way, then its outcome for two minutes), `using.json` (a model switch under way, then its outcome: two minutes, or 30 after a failure), `last-used.json` (the context and slots each model outside `models.json` was last loaded with), `link.json` (the front's view of its peers), `peer-token`, `errors.jsonl` (exception types, messages and code locations; rolled over at 1 MB), `names.json` and `present.json` (display names and screenshot mode), `runs/` (one plan per declared run: its phase names and sizes), and the `leases/`, `slots/`, and `inflight/` directories. These hold metadata and token counts, never a prompt or a completion. The hub keeps prompts and answers in private project job records under `~/Library/Logs/LocalModels/agents/`. Use `localmodels prune` to delete old jobs. Clear the optional retrieval index separately.

**Trust boundary:**
- **HTTP input.** The gateway accepts at most 64,000,000 body bytes and applies separate header and upload idle deadlines (30 and 60 seconds). Disconnected waiters release their queue positions before a slot has to become free.
- **Loopback only.** A request must carry a loopback `Host` header and, if it has an `Origin`, the gateway's own origin. A browser request whose `Sec-Fetch-Site` is not `same-origin` or `none` (another site or another local port) is refused too, since browsers send no `Origin` on an `<img>`, `<script>`, `<iframe>`, or link; the one exception is a top-level navigation to the dashboard page, so a link to it still opens it. Programs send neither header. This blocks DNS rebinding and requests from other web pages. The hub's own requests (`llmshare`, the local agents, the CLI, and the dashboard) reach the gateway and LM Studio with no proxy, whatever `http_proxy` or the system's web proxy says.
- **Presentation mode.** Every rendered screen hides titles and free text; `/hub/errors` returns no raw error records and `/hub/status` filters project, session, path, and free-text fields. JSON responses are `no-store`, and the dashboard has a same-origin CSP with framing denied.
- **The link listener (peers).** Only with `serve` set: one address (never `0.0.0.0` or `::`), bound to its interface; the front connects to a peer only through the interface whose subnet holds the peer's address (`IP_BOUND_IF`, no redirects), so with the cable out nothing is sent by another route. The shared token and no `Origin` are required for inference, model listings, the peer report and health, requests for downloaded embeddings, and switching local models off and on. The token and the requests cross the Thunderbolt cable as plain HTTP: the link assumes a direct cable between trusted Macs, not a shared network. Forwarded attribution headers are trusted from a peer that holds the token. A client's own credentials (`Authorization`, `x-api-key`, `OpenAI-Organization`) go to this Mac's LM Studio only, never across the link.
- **Every local process is trusted.** `X-Project` and `X-Session` are not authenticated, and the dashboard shows project names and session titles to any local client. That suits a single-user Mac; a multi-user host would need authentication in front of `/hub/*`.
- **Batch records.** `batch-queue/` identifies jobs by project namespace and job directory. Inputs, vectors, extracted answers, and item errors stay in the project's job folder under `~/Library/Logs/LocalModels/agents/`. The batch HTTP API checks the local socket client's working directory; a display name or job ID alone grants no access. This is project scoping on a single-user Mac, not isolation from other processes with the same filesystem permissions.
- **Extension clients.** Menu GETs and action POSTs stay on the extension's own origin across redirects. A filename/ID mismatch or a duplicate ID makes the manifest unavailable for display and launch.

Tested on macOS 26 (Apple silicon) with LM Studio 0.4 (`lms ps --json`) and Python 3.12–3.14; the code targets Python 3.9.

## Known limitations

- **The admission budget's constants were measured on one model and one LM Studio engine** (3 GiB an engine keeps, its cache at 1.4 times the KV cache and attention scores); another model's cost per token is computed from its `config.json` and should be measured once. Request sizes are estimated from body bytes before LM Studio tokenizes them, conservatively (the lower quartile of the measured bytes per token).
- **The recycle thresholds rest on few data points,** all from one model: no single per-instance count separates every crash from every survivor (one instance survived 286k tokens written), but with long completions the crashes cluster within 8% of 205k tokens written. `localmodels crashes` reports each instance's tokens at crash time, and hold-and-retry still covers a crash below the threshold.
- **Recovery starts at submission.** An ordinary loop of `/v1` calls, including `agent.batch` with in-process tools, still depends on its client. Submit through the batch API for recovery. A model call interrupted before its result commits may execute again. A saved result is never recomputed during recovery.
- **The stall watchdog reads LM Studio's log:** its limits rest on two instances of one model under one workload (agent conversations), and a log level that writes no engine steps turns it idle (the status says so). An instance that stalls with no request on it is found only when one is sent to it.
- **`lms ps` takes tens of seconds under heavy load;** the instance manager keeps the last valid listing rather than act on a partial one.
- **Attribution costs one shared `lsof` call per second;** at hundreds of requests a minute it is the first thing to cache harder.
- **Peers:** this Mac's maintenance window refuses requests even when a peer could serve them. In peers-only mode, a durable batch can run on an approved peer that verifies the pinned model; `ask` needs a model loaded here. A peer's link has one shared token for the set of Macs. A LaunchAgent needs macOS's Local Network permission, which only a person can grant (`localmodels peer test` distinguishes it from a disconnected link).
- **Fail-open scope:** after three minutes with no viable worker, the gateway closes its listeners. On a refused connection `llmshare.post` can send ordinary inference to LM Studio with its slot lock. Requests carrying `X-Run` or `X-Run-ID`, stored responses, and continuations require the gateway. A health `503` keeps inference on the gateway. A generic SDK configured only for port 1235 gets a connection failure when the listeners close.
- **Bounded scale:** per-worker connection/body budgets and global batch-runner budgets deliberately reject or defer excess work rather than allowing unbounded thread, process, and memory growth.
- **Clients that find LM Studio on their own bypass the gateway.** OpenCode's built-in `lmstudio` provider connects to port 1234 and lists every downloaded model; disabled, it still polls that port unless the config gives it another address. The dashboard shows such connections as *direct to LM Studio*, but the gateway can't route them. [GUIDE.md](../GUIDE.md#opencode) has the OpenCode config.
- **macOS only.** A Linux port would replace `whois.py`, the memory accounting, and the LaunchAgent with `/proc` and a systemd unit.

## Client contract

Send every request through the gateway, never to port 1234. Hold a lease for a run that pauses for more than 2 minutes between requests. Call `swap_check` before loading or unloading a model. Never stop LM Studio's server. Honour `Retry-After` on `503`. [GUIDE.md](../GUIDE.md) is the full contract; the MCP `guide` tool serves it to every session.

## License

MIT, © 2026 [Haedo Labs™](https://haedolabs.com); see [LICENSE](../LICENSE). The dashboard's typeface, Libre Franklin, is under the SIL Open Font License 1.1 ([localmodels/libre-franklin-OFL.txt](../localmodels/libre-franklin-OFL.txt)).
