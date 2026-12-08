# Compute Dashboard for Obsidian

See all your GPU machines in one Obsidian pane: which GPUs are free, which jobs run, the job queue, storage and a usage history. It supports a local computer, machines you reach with ssh, and SLURM clusters.

- Sidebar view, optional left icon bar button and a status bar line such as `Compute: server idle · cluster 8 free`.
- Follows your Obsidian theme. Collapsible sections, a compact view for a narrow sidebar, sortable and filterable tables.
- Plain files: the data is JSON and Markdown in your vault, so people and LLM agents read the same status.
- Read-only probes. The tool never starts jobs on your machines, except the optional local queue you start yourself.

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
| `me` (top level) | your user names on the machines, to mark your own jobs |
| `gpu_specs` (top level) | optional spec table for GPUs you use; see the example |

Check the file with `python Compute/compute.py check`.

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

- Everything stays in your vault. The plugin and the tool send nothing over the internet.
- The tool connects only to the machines in your `machines.json` and uses your own ssh keys.
- `machines.json` and `data/` hold host names, user names and job names. Do not commit them to a public repository (the `.gitignore` of this repository already excludes them).
- The plugin runs `python Compute/compute.py status --quiet` when you click *Refresh*. Read the script before you run it on your machines.

## Troubleshooting

- *Dashboard page is missing*: run `python Compute/compute.py status` once.
- *Machine unreachable*: test `ssh <host> true` in a terminal. The probe needs key based login.
- *Refresh failed*: check the *Python command* in the plugin settings (for example `python3`).
- *Dashboard looks stale*: the status bar line shows `(stale)` when the data is older than 30 minutes.

## License

MIT, see `LICENSE`.
