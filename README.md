# Compute Dashboard for Obsidian

See all your GPU machines in one Obsidian pane: which GPUs are free, which jobs run, the job queue, storage and a usage history. It supports your local computer, machines you reach with ssh, and SLURM clusters.

- Sidebar view, optional left icon bar button and a status bar line such as `Compute: server idle · cluster 8 free`.
- Follows your Obsidian theme. Collapsible sections, a compact view for a narrow sidebar, a header button that snaps the sidebar to a narrow or wide width (uses an internal Obsidian value that can change between versions).
- Plain files: the data is JSON and Markdown in your vault, so people and LLM agents read the same status.
- Status probes only read (`nvidia-smi`, `ps`, `free`, `sinfo`, `squeue` and similar). Some optional commands write: see [Privacy and security](#privacy-and-security).
- Optional: your Claude plan usage and generic LLM endpoints, both off by default.

Desktop only. The tool needs Python 3.8 or newer (standard library only). Tested with a Windows local machine, Linux over ssh and a SLURM cluster.

## Install

1. Download this repository (*Code > Download ZIP*) or run `git clone`.
2. Copy `main.js`, `manifest.json` and `styles.css` to `<your vault>/.obsidian/plugins/compute-dashboard/`, and enable *Compute Dashboard* in *Settings > Community plugins*.
3. Copy the `tool/` folder into your vault as `Compute/`. In it, copy `machines.example.json` to `machines.json` and edit it (see below).
4. Run `python Compute/compute.py status` once. It writes `Compute/Compute.html` and `Compute/data/`.
5. Open the dashboard with the left bar icon, the status bar line, or the command *Compute Dashboard: Open dashboard*.

If your folder has another name, change the paths in *Settings > Compute Dashboard*.

## Describe your machines

`machines.json` holds one entry per machine. Check it with `python Compute/compute.py check`.

| Field | Meaning |
|---|---|
| `id`, `label` | short name and display name |
| `kind` | `local` (this computer), `ssh` (a machine in your ssh config) or `slurm` (a cluster login node) |
| `host` | `ssh`: the `Host` alias from `~/.ssh/config`; `slurm`: the login host. Use key based login |
| `use` | policy badge: `free`, `shared`, `permission` (needs a permission file with `allowed: true`) or `never` (monitor only) |
| `rules` | your own text, shown when you hover over the badge |
| `partitions` | `slurm` only: the GPU partitions to show |
| `storage` | folders or disks to report; `du: 0` measures the folder, `du: 1` adds subfolders; no `du` reports the disk only |
| `sampler` | adds a once-per-minute usage history (see below) |
| `mirror`, `mirror_dir` | `ssh` only: copy the status files to `mirror_dir` on that machine after each refresh |
| `locate` | optional, for a machine whose address changes: see [Privacy and security](#privacy-and-security) |

Top-level fields: `me` (your user names, to mark your own jobs), `gpu_specs` (optional spec table), `claude_usage` and `llm_services` (below).

## Claude plan usage (optional)

The card **CLAUDE** in the *LLMs* section shows how much of your 5-hour and weekly limit you have used, with the reset time. Click it to expand the share per product (Claude Code, chats) and, when your plan has one, a separate limit per model. Enable it in `machines.json`:

```json
"claude_usage": { "enabled": true, "ttl_min": 5 }
```

Optional fields: `credentials` (path of the Claude Code login file; default `~/.claude/.credentials.json` or `$CLAUDE_CONFIG_DIR/.credentials.json`) and `windows` (list of `{"key", "label"}` blocks; `"auto"` shows every limit in the reply).

Limits:

- You need a Claude subscription login in Claude Code (Pro, Max, Team). With an API key the card shows "no Claude login found".
- The login file exists on Windows and Linux. On macOS it sits in the Keychain, which this tool does not read.
- The endpoint is not documented by Anthropic and can change. The card then shows "usage unavailable" and the last values.
- The endpoint gives no token counts per model.

Your login:

- The access token is read for each request into a local variable and is never stored, logged or written. `status.json`, `status.md` and `dashboard.json` hold only percentages and reset times.
- It goes only to `api.anthropic.com` over HTTPS, with redirects off. Error messages hold a short status text only.
- The tool never refreshes the token, because that could replace the login that Claude Code uses. When it has expired, open Claude Code once.

## LLM services (optional)

Shows an OpenAI-compatible endpoint that you host or reach through a gateway (vLLM, Ollama, LiteLLM and similar): whether it answers and which models it lists. Add entries to `llm_services` in `machines.json`:

```json
"llm_services": [
  { "id": "gateway", "label": "LLM gateway", "via": "gpu-server",
    "env_file": "~/.env", "url_var": "LLM_BASE_URL", "key_var": "LLM_API_KEY", "ttl_min": 10 }
]
```

| Field | Meaning |
|---|---|
| `id`, `label` | short name and display name |
| `via` | optional ssh alias. The probe runs on that machine and reads the key there, so the key never reaches this computer |
| `env_file` | file with `NAME=value` lines holding the base URL and key (on the `via` machine, or here). Environment variables also work |
| `url_var`, `key_var` | variable names for the base URL (with or without `/v1`) and the optional API key |
| `ttl_min` | minutes between requests (default 10) |
| `headers` | optional extra headers for the model list request |
| `commands` | optional chat messages to send; tables in the reply are shown. Use only for a gateway that answers special messages (for example `:usage`) itself. Any other endpoint treats them as a prompt, which uses tokens |

The key is used only for requests to your endpoint and is never written to a file. `status.json` holds model names and reply text, so check it before you share it.

## Keep it fresh

- Click the sync button in the view header, or run the command *Refresh status now*.
- For an automatic refresh, schedule `python Compute/compute.py status --quiet` (Task Scheduler, cron), for example every 10 minutes.
- For usage history, run `python Compute/compute.py install-sampler <id>` for each machine with a `sampler` entry. It records GPU use, memory and the processes on each GPU, not job content.

Other commands (`python Compute/compute.py --help` lists all):

```
brief                              short text summary, good as context for an LLM agent
pick --vram 24                     rank free GPUs for a job
claim ID --job NAME --hours H      reserve a free GPU (local and ssh machines)
release --job NAME                 end the reservation
```

## Privacy and security

- The data stays in your vault. Nothing goes over the internet except two optional requests that are off by default: the Claude usage request and the requests to the endpoints in `llm_services`.
- The tool connects only to the machines in your `machines.json`, with your own ssh keys.
- Probes only read. These optional commands write: `claim` and `release` (a claims file in the vault), `mirror` (copies the status files to the machine), `install-sampler` and `install-queue` (a cron job or Task Scheduler task) and `locate`.
- `locate` reads a heartbeat file from another host and, when the address differs, rewrites `HostName` in your `~/.ssh/config`, after saving the old file as `config.bak-compute`. Leave it out if you do not want that.
- On Windows the tool reads the state file of the eduVPN client, when it exists, to show the session expiry. It reads no tokens.
- `machines.json` and `data/` hold host names, user names and job names. Do not commit them to a public repository (the `.gitignore` here excludes them).
- The plugin runs `python Compute/compute.py status --quiet` when you refresh. Read the script before you run it on your machines.

## Troubleshooting

- *Dashboard page is missing*: run `python Compute/compute.py status` once.
- *Machine unreachable*: test `ssh <host> true`. The probe needs key based login.
- *Refresh failed*: check the *Python command* in the plugin settings (for example `python3`).
- *Dashboard looks stale*: the status bar line shows `(stale)` when the data is older than 30 minutes.

## License

MIT, see `LICENSE`.
