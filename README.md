# <img src="docs/icon.png" alt="" width="32" height="32"> <picture><source media="(prefers-color-scheme: dark)" srcset="docs/name-dark.svg"><img src="docs/name-light.svg" alt="Local Models Hub" height="32"></picture>

[By Haedo Labs™.](https://haedolabs.com)

A gateway in front of LM Studio for programs and coding sessions (Claude Code, Codex, OpenCode, Kimi, Antigravity) that share local models on a Mac.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/dashboard-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/dashboard-light.png">
  <img alt="Three example projects use all 18 model slots, 16 on this Mac and 2 on a peer, each run about 92% done with its finish time. Charts show memory, concurrency, throughput, and requests over an hour." src="docs/dashboard-light.png">
</picture>

The dashboard with simulated requests from three projects.

## Why

LM Studio serves one API on `localhost:1234` and treats every client alike. When several share it:

- requests past an instance's limit wait inside the engine until the client times out;
- one client's load or unload takes away a model another client is using;
- a Metal engine crash unloads the model, fails the requests in flight, and leaves it unloaded;
- nothing says which client is using what.

The hub listens on `localhost:1235` and handles these. Point compatible clients at its base URL; the exact API and overload contract is in [GUIDE.md](GUIDE.md).

## What it does

- **Admission.** One slot per concurrent prediction of each instance, shared by every process on the Mac. Extra requests wait in the gateway, interactive ones first.
- **Replicas.** A model can be kept loaded as several instances. The gateway tries free slots in routing order. Optional [measured routing](docs/reference.md#scheduling-and-measurement) uses recent service times for similar requests.
- **Crashes.** The hub reloads a crashed or stalled instance with its settings. It retries replayable requests and reports an unknown outcome if the backend may already have executed a tool.
- **Recycling.** The hub checks slots and engine activity again before reloading a drained instance. It schedules the drain before the token counts at which the engine has been measured to crash.
- **Attribution.** Each request is logged with its project (a linked Git worktree counts as its main checkout) and, when available, its coding session and harness (Claude Code, Codex, OpenCode, Kimi, or Antigravity). The dashboard lists recent Claude Code and OpenCode sessions from their own records. Prompts and completions are never logged.
- **Claims.** Where a tool gives each coding session a claim on the checkout it writes in, the hub reads those claim files and shows which session works in which checkout and the files it holds, beside the sessions and their requests (`localmodels claims`, `GET /hub/claims`). It never writes or releases a claim. [GUIDE.md](GUIDE.md#claims-which-coding-session-works-in-which-checkout) has the setting and the schema.
- **Other Macs.** A second Mac's hub can serve replicas over Thunderbolt Bridge. While this Mac's CPU is saturated, requests go to the peer's free slots first. In peers-only mode, the gateway also asks peers to load matching embedding models they have on disk.
- **Switch requests.** A program with work queued for a model that is not loaded asks the hub for it (`POST /hub/switch-requests`). The hub switches once no run uses what it would unload, keeps the model loaded while the work lasts, and loads back what was there afterwards.
- **Maintenance and off.** A window or a switch refuses new requests with `Retry-After`, lets the ones in flight finish, and loads nothing until it ends.
- **Run control.** `localmodels inspect --run-id ID` shows progress and blockers for one execution. Pause or resume that ID even when the project reuses a run name, or every request of one coding session (`localmodels pause --session ID`). Requests already answering finish; paused durable batches release their runners.
- **Heavy runs.** `localmodels heavy run -- COMMAND` queues CPU-heavy jobs (test suites, builds, checks) from every project so they run one at a time, at a lower priority than the models.
- **Step timings.** `localmodels step NAME -- COMMAND` says how long a step took the last times on this Mac before it runs, then keeps its time. `--once` skips a step that already passed on the same clean git tree, and `localmodels step report` shows where the time went. Heavy runs are timed the same way and take `--once` too.
- **Local agents.** `ask` and `batch` run the loaded model with read-only file tools, confined to the calling project's folder. In peers-only mode, a matching chat model on a peer can answer `ask`.
- **Durable batches.** Submit embeddings or structured extraction, close the client, and collect the results by ID later. The hub pins the model and resumes unfinished items after a restart.
- **Project search.** Search tracked files in the current checkout, including linked worktrees, or use a loaded embedding model to rank results. Check a citation against the current file before relying on it.
- **Workflows.** [Extract structured data](GUIDE.md#workflows) with a small model, then send only flagged results to a second model for review. If a model goes offline, independent stages on other models can finish. A partial answer never unlocks a dependent stage.
- **Hardware use.** The dashboard's **Efficiency** view shows admission delays, first visible text, retries, input and output tokens per second and embedding inputs per second. [Operating profiles](GUIDE.md#hardware-and-scheduling) let you reserve slots for interactive work or defer a batch, or a whole project classified as opportunistic, until the Mac has capacity.
- **Dashboard and status.** At `http://localhost:1235`, in the terminal (`localmodels`), and in an optional menu-bar app.

## Install

Needs a Mac with Apple silicon, [LM Studio](https://lmstudio.ai) with a model downloaded, its `lms` command (`~/.lmstudio/bin/lms bootstrap`), and Python 3.9 or later. No other software.

Turn off **just-in-time model loading** in LM Studio's developer settings.

In Claude Code:

```
/plugin install local-models --marketplace haedolabs/local-models-hub
/local-models:setup
```

In a terminal:

```bash
git clone https://github.com/haedolabs/local-models-hub.git ~/local-models
~/local-models/bin/localmodels install
```

`install` starts the gateway at login, writes settings sized to the Mac, and adds the `localmodels` command. Use `localmodels use <model>`, or **switch model** on the dashboard, to load a chat model. An embedding-only host can serve embeddings without one. `localmodels check` verifies readiness with a request to an available model. `localmodels uninstall` removes the gateway integration; settings, private job records, LM Studio logs, and the separately installed menu-bar app remain.

## Use

Point clients at `http://localhost:1235/v1` (any API key), or at `http://localhost:1235` as an Anthropic SDK client's `base_url`. OpenCode's built-in LM Studio provider connects to port 1234 directly: turn it off, set its address to the gateway, and add the gateway as a provider ([GUIDE.md](GUIDE.md#opencode)). Codex takes the gateway as a custom provider ([GUIDE.md](GUIDE.md#codex)).

Optional headers name the work: `X-Project`, `X-Kind` (`batch`, `chat`, `ask`, `eval`, or `test`), `X-Step`, and `X-Run`, `X-Run-Total`, and `X-Run-Done` for a progress bar and finish time.

In Claude Code, the plugin adds the MCP tools `status`, `guide`, `ask`, `batch`, `workflow`, `search_project`, `verify_citation`, `job_status`, `run_control`, `claims`, `name`, and `swap_check`, and a hook that announces maintenance.

From a project folder, `localmodels batch requests.jsonl` returns a job ID. Use `localmodels jobs ID` for status and `localmodels jobs ID --results` for finished results. Status also identifies the `run_id`: use it to control the run or send it as `X-Run-ID` on related inference. See the [batch format and keyed receipt replay](GUIDE.md#durable-batches).

Try `localmodels search "retry limit"` to find relevant code without spending model tokens. Use `localmodels ask "Check the retry tests" --review tests` to investigate gaps. Run `localmodels optimize` to see whether the recent workload warrants a replica benchmark. It leaves the current models and settings in place.

## Rules for clients

Send every request through the gateway. Hold a lease for a run that pauses more than 2 minutes. Call `swap_check` before loading or unloading a model. Leave LM Studio's server running. Honor `Retry-After` on `503`. The full contract is [GUIDE.md](GUIDE.md).

## Privacy

Requests stay on the Mac, or go over the peer cable when one is set up. Durable batches stay local unless the submitting project names approved peers. Shared records hold metadata and token counts; batch inputs, answers, tool paths, and search text stay in the project's private job folder. Optional semantic search keeps vectors and digests in a private per-folder index. Use `localmodels index --clear` to remove it. The peer link listens on one directly connected address and needs a shared token.

## Reference

Configuration, endpoints, architecture, the trust model, and known limitations: [docs/reference.md](docs/reference.md).

For maintainers: `localmodels commit` versions and tags committed changes locally. `localmodels push` publishes that version to GitHub.

## License

MIT, © 2026 [Haedo Labs™](https://haedolabs.com); see [LICENSE](LICENSE). The dashboard's typeface, Libre Franklin, is under the SIL Open Font License 1.1.
