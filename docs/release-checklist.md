# Release checklist (for the maintainer)

1. Update `version` in `manifest.json` and add the same version to `versions.json`.
2. Commit, then create a GitHub release whose tag equals the version (no `v`).
3. Attach `main.js`, `manifest.json` and `styles.css` to the release. BRAT and manual installs read these files.
4. Keep `tool/machines.json` and `tool/data/` out of git (see `.gitignore`).
