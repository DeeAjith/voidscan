#!/usr/bin/env node
// Launches the Python TUI that ships in this package. macOS only; uses the system python3.
const { spawnSync } = require("child_process");
const path = require("path");

if (process.platform !== "darwin") {
  console.error("voidscan only runs on macOS.");
  process.exit(1);
}

// Ctrl+C goes to the Python app, which restores the terminal itself; dying first here would garble the prompt.
process.on("SIGINT", () => {});

const script = path.join(__dirname, "..", "voidscan.py");
const r = spawnSync("python3", [script, ...process.argv.slice(2)], { stdio: "inherit" });

if (r.error && r.error.code === "ENOENT") {
  console.error("voidscan needs python3. Install it with:  xcode-select --install");
  process.exit(1);
}
process.exit(r.status === null ? 130 : r.status);
