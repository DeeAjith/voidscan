# voidscan

Futuristic storage scanner for macOS, in the terminal. Warp-speed starfield, particle bursts, synthesized sounds.

![voidscan scanning a Mac](media/voidscan.gif)

```
brew install DeeAjith/tap/voidscan
voidscan
```

macOS only. Uses the `python3` that ships with macOS; nothing else to install.

## What it finds

- **SAFE** (deleted for good): user caches, logs, Trash, Xcode DerivedData and DeviceSupport, simulator caches, npm / pnpm / Yarn / Bun / pip / uv / Conda / Gradle / Cargo caches, project build folders (`node_modules`, Rust `target/`, `.venv`, `.next`, `Pods`).
- **TRASH** (moved to `~/.Trash`, recoverable): files over 500 MB, data left by uninstalled apps, apps unused for 6 months (needs Spotlight).
- **LOOK** (never deleted whole): Downloads, iOS backups, Docker, Xcode Archives, simulators, model caches. Press `→` to go inside and pick items.

## Keys

`↑↓` move · `→` open · `←` back · `space` mark · `a` mark all safe · `d` purge · `r` rescan · `m` mute · `q` quit

`voidscan --mute` starts silent. `voidscan --private` masks your file names and folders, for screenshots and streams. Give your terminal Full Disk Access for accurate sizes.
