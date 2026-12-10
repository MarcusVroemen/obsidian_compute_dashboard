# Compute Dashboard for Obsidian

See all your GPU machines in one Obsidian pane: which GPUs are free, which jobs run, the job queue, storage and a usage history. It supports a local computer, machines you reach with ssh, and SLURM clusters.

- Sidebar view, optional left icon bar button and a status bar line such as `Compute: server idle · cluster 8 free`.
- Sidebar width presets: a header button snaps the sidebar between a narrow and a wide width (set in the plugin settings; uses an internal Obsidian value that can change between versions).
- One top bar: the last refresh time and the sync button sit in the Obsidian view header.
- Follows your Obsidian theme. Collapsible sections, a compact view for a narrow sidebar, sortable and filterable tables.
- Plain files: the data is JSON and Markdown in your vault, so people and LLM agents read the same status.
- The status probes only read (`nvidia-smi`, `ps`, `free`, `sinfo`, `squeue` and similar). The tool starts no jobs on your machines, except the optional queue on your local computer that you start yourself. Some optional commands write: see [Privacy and security](#privacy-and-security).
- Optional: your Claude plan usage (5-hour and weekly limit), off by default.

Desktop only. The tool needs Python 3.8 or newer (standard library only). Tested with a Windows local machine, Linux over ssh and a SLURM cluster.

## Install

### Option A: BRAT (easy updates)

1. Install the community plugin **BRAT**.
2. In BRAT, choose *Add beta plugin* and enter `MarcusVroemen/obsidian_compute_dashboard`.
3. Enable *Compute Dashboard* in *Settings > Community plugins*.

### Option B: manual

1. Download `main.js`, `manifest.json` and `styles.css` from the latest release.
2. Put them in `<your vault>/.obsidian/plugins/compute-dashboard/`.
3. Restart Obsidian and enable the plugin.

### Add the tool (both options)

1. Copy the `tool/` folder of this repository into your vault as `Compute/`.
2. In `Compute/`, copy `machines.example.json` to `machines.json` and edit it (see below).
3. Run `python Compute/compute.py status` once. It writes `Compute/Compute.html` and `Compute/data/`.
4. Open the dashboard with the icon in the left bar, the status bar line, or the command *Compute Dashboard: Open dashboard*.

If your folder has another name or location, change the paths in *Settings > Compute Dashboard*.

## Describe your machines

`machines.json` holds one entry per machine.

| Field | Meaning |
|---|---|
| `id`, `label` | short name and display name |
| `kind` | `local` (this computer), `ssh` (a machine in your ssh config) or `slurm` (a cluster login node) |
| `host` | for `ssh`: the `Host` alias from `~/.ssh/config`; for `slurm`: the login host. Use key based login, no password prompts |
| `use` | policy badge: `free`, `shared`, `permission` (needs a permission file with `allowed: true`) or `never` (monitor only) |
| `rules` | your own text, shown when you hover over the badge |
| `partitions` | `slurm` only: the GPU partitions to show |
| `storage` | folders or disks to report; `du: 0` measures the folder, `du: 1` adds subfolders; no `du` reports the disk only |
| `sampler` | adds a once-per-minute usage history (see below) |
| `mirror`, `mirror_dir` | `ssh` only: copy the status files to `mirror_dir` on that machine after each refresh, so agents there can read them |
| `locate` | optional, for a machine whose address changes: see [Privacy and security](#privacy-and-security) |
| `me` (top level) | your user names on the machines, to mark your own jobs |
| `gpu_specs` (top level) | optional spec table for GPUs you use; see the example |
| `claude_usage` (top level) | optional Claude plan usage; see [Claude plan usage](#claude-plan-usage-optional) |
| `llm_services` (top level) | optional LLM endpoints; see [LLM services](#llm-services-optional) |

Check the file with `python Compute/compute.py check`.

## Claude plan usage (optional)

The dashboard can show how much of your Claude 5-hour and weekly limit you have used. It appears as the card **CLAUDE** in the *LLMs* section. It is off by default. Enable it in `machines.json`:

```json
"claude_usage": { "enabled": true, "ttl_min": 5 }
```

| Field | Meaning |
|---|---|
| `enabled` | `true` to turn it on |
| `ttl_min` | minutes between requests (default 5); the dashboard reuses the last value in between |
| `credentials` | path of the Claude Code login file; default `~/.claude/.credentials.json`, or `$CLAUDE_CONFIG_DIR/.credentials.json` when that variable is set |
| `windows` | list of `{"key", "label"}` blocks to show; default `five_hour` and `seven_day`. Use `"auto"` to show every limit the reply contains, for example a separate limit for one model |

The collapsed card shows one bar per limit, with the percentage used and the date and time of the reset. The bars sit side by side and stack in a narrow sidebar. Click the card to expand it:

- *Weekly use by product*: the share of your weekly use that came from Claude Code, chats and other products.
- *Limits per model*: a separate weekly limit for a model (for example Opus or Sonnet), only when your plan has one.

The usage endpoint gives no token counts per model, so the card cannot show how much each model was used.
Requirements and limits:

- You must be logged in to Claude Code with a Claude subscription (Pro, Max, Team). An API key has no such limits, and the section then shows "no Claude login found".
- The login file exists on Windows and Linux. On macOS, Claude Code keeps the login in the Keychain, and this feature does not read it.
- The tool uses an endpoint that Anthropic does not document. It can change or stop at any time. The section then shows "usage unavailable" and the last known values; nothing else breaks.
- It sends a request to Anthropic. The LLM services section sends requests only to the endpoints you configure.

How your login is handled:

- The access token is read for each request into a local variable. It is never stored, logged, shown or written to a file. `status.json`, `status.md` and `dashboard.json` hold only the percentages and reset times.
- It goes only to `api.anthropic.com` over HTTPS, with redirects off.
- Error messages contain a short status text only, never headers or request data.
- The tool never refreshes the token, because a refresh could replace the login that Claude Code uses. When the login has expired, open Claude Code once.
- If you let the tool copy the status to other machines (`mirror`), the percentages are copied too, and the token is not.

## LLM services (optional)

The dashboard can show an LLM endpoint that you host or use through a gateway, for example vLLM, Ollama, LiteLLM or a university gateway. It needs an OpenAI-compatible API. The panel shows whether the endpoint answers and which models it lists. Add entries to the top-level list `llm_services` in `machines.json`:

```json
"llm_services": [
  {
    "id": "gateway",
    "label": "LLM gateway",
    "via": "gpu-server",
    "env_file": "~/.env",
    "url_var": "LLM_BASE_URL",
    "key_var": "LLM_API_KEY",
    "ttl_min": 10
  }
]
```

| Field | Meaning |
|---|---|
| `id`, `label` | short name and display name |
| `via` | optional ssh alias. The probe then runs on that machine, reads the key there, and only the reply comes back, so the key never reaches this computer. Without `via` the probe runs on this computer |
| `env_file` | file with `NAME=value` lines that holds the base URL and the key (on the `via` machine, or here). Environment variables also work |
| `url_var`, `key_var` | names of the variables for the base URL (with or without `/v1`) and the API key; the key is optional |
| `ttl_min` | minutes between requests (default 10) |
| `headers` | optional extra headers for the model list request, for gateways that need them |
| `commands` | optional chat messages to send; the reply is shown, and tables in it become tables in the dashboard |

Use `commands` only for a gateway that answers special messages (for example `:usage`) itself, without a model. Any other endpoint treats them as a normal prompt, which uses tokens and can cost money. Leave it empty if you are not sure.

The key is read for each request, used only for the request to your own endpoint and never written to a file. `status.json` holds the model names and the reply text only. Check what a reply contains before you share the status files.

## Keep it fresh

- Click *Refresh* in the dashboard, or run the command *Refresh status now*.
- For an automatic refresh, schedule `python Compute/compute.py status --quiet` (Task Scheduler on Windows, cron on Linux or macOS), for example every 10 minutes.
- For usage history, run `python Compute/compute.py install-sampler <id>` for each machine with a `sampler` entry. It installs a once-per-minute sampler (cron on Linux, Task Scheduler on Windows). The sampler records GPU use, memory and the processes on each GPU. It does not read job content.

## Useful commands

```
python Compute/compute.py status           probe all machines and write the files
python Compute/compute.py brief            short text summary, good as context for an LLM agent
python Compute/compute.py pick --vram 24   rank free GPUs for a job
python Compute/compute.py claim ID --job NAME --hours H   reserve a free GPU (local and ssh machines)
python Compute/compute.py release --job NAME              end the reservation
```

Run `python Compute/compute.py --help` for the full list.

## Files

| File | Use |
|---|---|
| `Compute/data/status.json`, `status.md` | current state for people and agents |
| `Compute/data/dashboard.json` | data the page redraws from |
| `Compute/Compute.html` | the dashboard page, built from `dashboard.template.html` |
| `Compute/data/history/`, `samples/` | usage history |

## Privacy and security

- The data stays in your vault. The plugin and the tool send nothing over the internet, except two optional requests that are off by default: the Claude plan usage request, and the requests to the LLM endpoints you list in `llm_services`.
- The tool connects only to the machines in your `machines.json` and uses your own ssh keys.
- Probes only read. These optional commands write: `claim` and `release` (write a claims file in the vault, not on the machines), `mirror` (copies the status files to the machine), `install-sampler` and `install-queue` (create a cron job or a Task Scheduler task) and `locate`.
- `locate` is for a machine whose address changes. It reads a heartbeat file from another host and, when the address differs, rewrites `HostName` in your `~/.ssh/config`. It first saves the old file as `config.bak-compute` next to it. Do not add `locate` if you do not want the tool to edit your ssh configuration.
- On Windows the tool reads the state file of the eduVPN client, when it exists, to show the session expiry. It reads no tokens.
- `machines.json` and `data/` hold host names, user names and job names. Do not commit them to a public repository (the `.gitignore` of this repository already excludes them).
- The plugin runs `python Compute/compute.py status --quiet` when you click *Refresh*. Read the script before you run it on your machines.

## Troubleshooting

- *Dashboard page is missing*: run `python Compute/compute.py status` once.
- *Machine unreachable*: test `ssh <host> true` in a terminal. The probe needs key based login.
- *Refresh failed*: check the *Python command* in the plugin settings (for example `python3`).
- *Dashboard looks stale*: the status bar line shows `(stale)` when the data is older than 30 minutes.

## License

MIT, see `LICENSE`.
