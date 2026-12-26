// IguanaXterm as a desktop app.
//
// Two modes, and never a guess between them:
//
//   local    The default, for one person on this computer: start service.py
//            (next to this folder) on a free loopback port, with guacd for
//            RDP. Quitting the window stops both.
//   window   Only when a server is named: open that IguanaXterm, with its
//            accounts, sessions and RDP. Quitting leaves it running, and if
//            it does not answer we say so rather than start an empty local one.
//
// Naming a server: `--url=URL`, else IGUANAXTERM_URL, else "url" in
// <userData>/config.json. `--local` (or the URL "local") overrides them.
//
// Why a window at all, when the browser works: Chromium's File System Access
// dialogs refuse anything under /var, which is all of /home on Fedora Atomic;
// Electron lets us allow those paths (see allowHomePaths). And with no browser
// around the terminal, Ctrl+W/T/N/L reach the shell.
"use strict";

const { app, BrowserWindow, Menu, dialog, session, shell } = require("electron");
const { spawn, spawnSync } = require("node:child_process");
const crypto = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");
const https = require("node:https");
const net = require("node:net");
const os = require("node:os");
const path = require("node:path");

const ROOT = path.resolve(__dirname, "..");
const APP_PATH = "/iguanaxterm";
// 127.0.0.1, not localhost (pytincture answers localhost with 400). The
// launcher's 127.0.0.3 is only about sharing a browser's cookie jar with
// other pytincture apps; this window has a cookie jar of its own.
const LOCAL_HOST = "127.0.0.1";
const LOCAL_LOGIN_HOURS = "720";  // as tools/windows/launcher.py
const PROBE_TIMEOUT_MS = 2_000;
const START_TIMEOUT_MS = 120_000;  // the first start builds pytincture's browser assets

const args = process.argv.slice(app.isPackaged ? 1 : 2);
const forceLocal = args.includes("--local");
const urlArg = (args.find((arg) => arg.startsWith("--url=")) || "").slice("--url=".length);

let server = null;
let serverLog = "";
let win = null;
let quitting = false;
let stopped = false;
let guacd = null;  // { engine, name, child } while ours runs
let guacdLog = "";
let origin = "";  // of the server we started
let updater = null;  // desktop/update.py while it runs
let updating = false;
let cutOff = false;  // an update was interrupted, and this is what it left
// Lets this app, and nobody else, ask our server what quitting would close
// (services/local_control.py).
const LOCAL_TOKEN = crypto.randomBytes(32).toString("base64url");
// Set by the updater's helper, which watches this file and does the talking if
// we don't start: no error box may then wait for a click.
let readyFile = process.env.IGUANAXTERM_READY || "";
delete process.env.IGUANAXTERM_READY;

// ── which server ─────────────────────────────────────────────────────────────

// null: no server named, so run locally.
function configuredUrl() {
  if (forceLocal) return null;
  const pick = (value) => (value.trim() && value.trim() !== "local" ? value.trim() : null);
  if (urlArg) return pick(urlArg);
  if (process.env.IGUANAXTERM_URL) return pick(process.env.IGUANAXTERM_URL);
  try {
    const config = JSON.parse(fs.readFileSync(path.join(app.getPath("userData"), "config.json"), "utf8"));
    if (config && typeof config.url === "string" && config.url.trim()) return pick(config.url);
  } catch { /* no config: local */ }
  return null;
}

// GET <origin>/healthz: 200 means an IguanaXterm is up there.
function healthy(origin, timeout = PROBE_TIMEOUT_MS) {
  return new Promise((resolve) => {
    let target;
    try { target = new URL("/healthz", origin); } catch { resolve(false); return; }
    const client = target.protocol === "https:" ? https : http;
    const request = client.get(target, { timeout }, (response) => {
      response.resume();
      resolve(response.statusCode === 200);
    });
    request.on("error", () => resolve(false));
    request.on("timeout", () => { request.destroy(); resolve(false); });
  });
}

// ── local server ──────────────────────────────────────────────

// Same folders as tools/windows/launcher.py, so a native install and this
// window share one set of sessions.
function dataDir() {
  if (process.env.GANXTERM_DATA_DIR) return process.env.GANXTERM_DATA_DIR;
  const base = process.env.XDG_DATA_HOME || path.join(os.homedir(), ".local", "share");
  return path.join(base, "iguanaxterm");
}

function downloadsDir() {
  return process.env.GANXTERM_DOWNLOAD_DIR || path.join(app.getPath("downloads"), "IguanaXterm");
}

function freePort() {
  return new Promise((resolve, reject) => {
    const probe = net.createServer();
    probe.unref();
    probe.on("error", reject);
    probe.listen(0, LOCAL_HOST, () => {
      const { port } = probe.address();
      probe.close(() => resolve(port));
    });
  });
}

// The project's own venv first: signals reach Python directly. A desktop
// launcher has a short PATH, so look for uv where brew and the installer put it.
function pythonCommand() {
  const venv = path.join(ROOT, ".venv", "bin", "python");
  if (fs.existsSync(venv)) return [venv, []];
  const candidates = [
    ...(process.env.PATH || "").split(path.delimiter).map((dir) => path.join(dir, "uv")),
    "/home/linuxbrew/.linuxbrew/bin/uv",
    path.join(os.homedir(), ".local", "bin", "uv"),
    path.join(os.homedir(), ".cargo", "bin", "uv"),
  ];
  const uv = candidates.find((candidate) => fs.existsSync(candidate));
  if (!uv) throw new Error("Neither .venv/bin/python nor uv was found. Run `uv sync` in " + ROOT);
  return [uv, ["run", "python"]];
}

// ── guacd, for RDP ───────────────────────────────────────────────────────────

// Keep in step with compose.yaml (tests/test_local_install.py checks).
const GUACD_IMAGE = "docker.io/guacamole/guacd:1.6.0@sha256:8974eaa9ba32f713daf311e7cc8cd7e4cdfba1edea39eed75524e78ef4b08f4f";

// A container of our own, separate from a server install's, on a free port of
// 127.0.0.1 (guacd has no authentication). The name carries the data folder, so
// another copy with other data never replaces this one's. Returns what the
// server needs to know, or {} for no RDP. Not waited for: the server only
// connects when someone opens an RDP site.
async function startGuacd(data) {
  if (process.env.GANXTERM_GUACD !== undefined) return {};  // the user's own (or "" for off)
  if (process.platform !== "linux") return {};
  const engine = "podman";
  if (spawnSync(engine, ["--version"], { stdio: "ignore" }).status !== 0) {
    console.error("podman not found: RDP is off (INSTALL.md, section 13)");
    return {};
  }
  const port = await freePort();
  const drives = path.join(data, "drives");
  fs.mkdirSync(drives, { recursive: true, mode: 0o700 });
  const tag = crypto.createHash("sha256").update(path.resolve(data)).digest("hex").slice(0, 8);
  const name = `iguanaxterm-desktop-guacd-${tag}`;
  // Attached, not -d, so conmon lives exactly as long as this app does. Host
  // networking, so an RDP site behind this computer's own loopback works.
  // keep-id makes guacd's user you, so both sides can change drive files.
  const child = spawn(engine, [
    "run", "--rm", "--replace", "--name", name, "--label", "app=IguanaXterm",
    "--network", "host", "--userns=keep-id:uid=10001,gid=999", "--user", "10001:999",
    "-e", "HOME=/tmp", "-v", `${drives}:/drives:z`,
    "--entrypoint", "/opt/guacamole/sbin/guacd", GUACD_IMAGE,
    "-f", "-b", LOCAL_HOST, "-l", String(port), "-L", "info",
  ], { stdio: ["ignore", "pipe", "pipe"] });
  guacd = { engine, name, child };
  const keep = (chunk) => { guacdLog = (guacdLog + chunk).slice(-4000); };
  child.stdout.on("data", keep);
  child.stderr.on("data", keep);
  child.on("error", (error) => keep(String(error)));
  child.on("exit", (code) => {
    if (!quitting) console.error(`guacd stopped (code ${code}): RDP is off.\n${guacdLog.slice(-1500)}`);
  });
  return {
    GANXTERM_GUACD: `${LOCAL_HOST}:${port}`,
    GANXTERM_DRIVE_DIR: drives,
    GANXTERM_GUACD_DRIVE_DIR: "/drives",
  };
}

function stopGuacd() {
  if (!guacd) return Promise.resolve();
  const { engine, name, child } = guacd;
  guacd = null;
  return new Promise((resolve) => {
    const stop = spawn(engine, ["stop", "--ignore", "-t", "3", name], { stdio: "ignore" });
    // A podman still pulling the image has no container to stop: end it too.
    const done = () => { child.kill("SIGTERM"); resolve(); };
    stop.on("exit", done);
    stop.on("error", done);
    setTimeout(resolve, 12_000).unref();
  });
}

function startServer(port, data, extra) {
  const [command, prefix] = pythonCommand();
  const env = {
    ...process.env,
    GANXTERM_DATA_DIR: data,
    GANXTERM_BIND: LOCAL_HOST,
    PORT: String(port),
    GANXTERM_CANONICAL_ORIGIN: `http://${LOCAL_HOST}:${port}`,
    GANXTERM_ALLOWED_HOSTS: LOCAL_HOST,
    GANXTERM_DOWNLOAD_DIR: downloadsDir(),
    // One person on their own computer: stay signed in for 30 days.
    GANXTERM_LOGIN_IDLE_HOURS: process.env.GANXTERM_LOGIN_IDLE_HOURS || LOCAL_LOGIN_HOURS,
    PYTHONUNBUFFERED: "1",
    GANXTERM_INSTALL: updatable() ? "linux" : "",
    GANXTERM_LOCAL_TOKEN: LOCAL_TOKEN,
    ...extra,
  };
  // As the launcher: the first account is admin / change_me, not one left in
  // this environment by something else. Set to values rather than deleted:
  // service.py fills unset variables from a checkout's .env (a developer's
  // has its own admin), and an empty GANXTERM_ADMIN_PASS means the default.
  env.GANXTERM_ADMIN_USER = "admin";
  env.GANXTERM_ADMIN_PASS = "";
  delete env.GANXTERM_DOWNLOAD_HOST_DIR;
  server = spawn(command, [...prefix, "service.py"], {
    cwd: ROOT, env, stdio: ["ignore", "pipe", "pipe"],
  });
  const keep = (chunk) => { serverLog = (serverLog + chunk).slice(-8000); };
  server.stdout.on("data", keep);
  server.stderr.on("data", keep);
  server.on("exit", (code, signal) => {
    server = null;
    if (!quitting) {
      quitting = true;
      if (readyFile) { console.error(serverLog.slice(-3000)); app.exit(1); return; }
      if (cutOff) { undoUpdate(serverLog); return; }
      dialog.showErrorBox("IguanaXterm stopped",
        `The local IguanaXterm server exited (${signal || `code ${code}`}).\n\n${serverLog.slice(-3000)}`);
      app.quit();
    }
  });
}

async function waitForServer(origin) {
  const deadline = Date.now() + START_TIMEOUT_MS;
  while (Date.now() < deadline) {
    if (!server) throw new Error("The server exited while starting.");
    if (await healthy(origin, 1000)) return;
    await new Promise((resolve) => setTimeout(resolve, 200));
  }
  throw new Error(`The server did not answer within ${START_TIMEOUT_MS / 1000} s.`);
}

// Resolves when it has exited: uvicorn closes the live SSH/RDP connections.
function stopServer() {
  if (!server) return Promise.resolve();
  const child = server;
  return new Promise((resolve) => {
    child.once("exit", resolve);
    child.kill("SIGTERM");
    setTimeout(() => { child.kill("SIGKILL"); resolve(); }, 10_000).unref();
  });
}

async function startLocal() {
  const data = dataDir();
  cutOff = !readyFile && pendingUpdate() === "cut off";
  const firstRun = !fs.existsSync(path.join(data, "iguanaxterm.db"));
  const port = await freePort();
  origin = `http://${LOCAL_HOST}:${port}`;
  fs.mkdirSync(data, { recursive: true, mode: 0o700 });
  startServer(port, data, await startGuacd(data));
  await waitForServer(origin);
  if (cutOff) {
    cutOff = false;
    runUpdater("settle").catch((error) => console.error(error));
  }
  return { url: `${origin}${APP_PATH}`, firstRun };
}

// ── updating ─────────────────────────────────────────────────────────────────

// An install (not a checkout) whose server we run, unless turned off along with
// the check for new versions.
function updatable() {
  const off = ["off", "0", "false", "no"].includes((process.env.GANXTERM_UPDATE_CHECK || "").trim().toLowerCase());
  return process.platform === "linux" && process.arch === "x64" && !off
    && fs.existsSync(path.join(ROOT, ".iguanaxterm-install"));
}

function appVersion(root = ROOT) {
  const about = fs.readFileSync(path.join(root, "appcode", "services", "about.py"), "utf8");
  return about.match(/^VERSION = "(.+)"/m)[1];
}

// desktop/update.py's answer: one line of JSON, or a thrown Error.
function runUpdater(...command) {
  return runUpdaterOf(ROOT, ...command);
}

function runUpdaterOf(root, ...command) {
  return new Promise((resolve, reject) => {
    let output = "";
    let errors = "";
    updater = spawn(path.join(root, ".venv", "bin", "python"), [path.join(root, "desktop", "update.py"), ...command],
      { env: { ...process.env, GANXTERM_DATA_DIR: dataDir(), IGUANAXTERM_PREFIX: ROOT }, stdio: ["ignore", "pipe", "pipe"] });
    updater.stdout.on("data", (chunk) => { output += chunk; });
    updater.stderr.on("data", (chunk) => { errors = (errors + chunk).slice(-2000); });
    updater.on("error", reject);
    updater.on("close", () => {
      updater = null;
      let answer = null;
      try { answer = JSON.parse(output.trim().split("\n").pop()); } catch { /* it crashed */ }
      if (answer && !answer.error) resolve(answer);
      else reject(new Error(answer ? answer.error : errors || "The updater stopped."));
    });
  });
}

// null when the server didn't say.
function openConnections() {
  return new Promise((resolve) => {
    const request = http.get(`${origin}/local/status`,
      { timeout: 5000, headers: { "X-IguanaXterm-Local": LOCAL_TOKEN } }, (response) => {
        let body = "";
        response.on("data", (chunk) => { body += chunk; });
        response.on("end", () => {
          try { resolve(JSON.parse(body).connections ?? null); } catch { resolve(null); }
        });
      });
    request.on("error", () => resolve(null));
    request.on("timeout", () => { request.destroy(); resolve(null); });
  });
}

// What data/updates/pending.json says: null, "running", or "cut off" when the
// helper that wrote it is gone.
function pendingUpdate() {
  if (!updatable()) return null;
  let pid;
  try {
    ({ pid } = JSON.parse(fs.readFileSync(path.join(dataDir(), "updates", "pending.json"), "utf8")));
  } catch { return null; }
  try {
    if (fs.readFileSync(`/proc/${pid}/cmdline`, "utf8").includes("update.py")) return "running";
  } catch { /* no such process */ }
  return "cut off";
}

// The new version doesn't start, and the helper that would have gone back is
// gone too: start another.
async function undoUpdate(why) {
  quitting = true;
  try {
    await stopServer();
    const { backup, old_version: old, new_version: now } = JSON.parse(
      fs.readFileSync(path.join(dataDir(), "updates", "pending.json"), "utf8"));
    const root = [".previous", ".next", ".swap"]
      .map((what) => path.join(path.dirname(ROOT), `.${path.basename(ROOT)}${what}`))
      .find((folder) => { try { return appVersion(folder) === old; } catch { return false; } });
    if (!backup || !root) throw new Error("The server stopped while starting.");
    const { response } = args.includes("--update-yes") ? { response: 0 } : await dialog.showMessageBox({
      type: "warning",
      title: "IguanaXterm",
      message: `The update to ${now} was interrupted, and IguanaXterm doesn't start.`,
      detail: `Go back to ${old}, with your data as it was on ${fs.statSync(backup).mtime.toLocaleString()}? `
        + "Anything saved since then is replaced; a copy of it is kept.",
      buttons: ["Go back", "Quit"],
      defaultId: 1,
      cancelId: 1,
    });
    if (response === 0) await runUpdaterOf(root, "go-back", String(process.pid), ...args);
  } catch (error) {
    dialog.showErrorBox("IguanaXterm could not start", `${error.message}\n\n${why.slice(-3000)}`);
  }
  app.quit();
}

// The page can only ask for this (a link in About); nothing happens without a
// Yes in this dialog, which the page can't reach.
async function offerUpdate() {
  if (updating || !origin || !updatable()) return;
  updating = true;
  try {
    const { version, current } = await runUpdater("check");
    if (!version) {
      dialog.showMessageBox(win, { type: "info", title: "IguanaXterm", message: `IguanaXterm ${current} is the latest version.` });
      return;
    }
    const count = await openConnections();
    const closes = count === null ? "Open connections will close."
      : count === 0 ? "Nothing is connected right now."
        : `${count} open connection${count === 1 ? "" : "s"} will close.`;
    let choice = args.includes("--update-yes") ? 0 : 1;  // for scripts and tests
    while (choice === 1) {
      ({ response: choice } = await dialog.showMessageBox(win, {
        type: "question",
        title: "IguanaXterm",
        message: `IguanaXterm ${version} is out. This is ${current}.`,
        detail: `${closes} The download can take a few minutes; then IguanaXterm restarts by itself.\n\n`
          + "If the new version doesn't start, this one comes back with your data.",
        buttons: ["Update now", "What's new", "Later"],
        defaultId: 2,
        cancelId: 2,
      }));
      if (choice === 1) shell.openExternal(`https://github.com/El-Iguana/iguanaxterm_wapyt/releases/tag/v${version}`);
    }
    if (choice !== 0) return;
    if (win) win.setProgressBar(2);  // busy, for an unknown time
    if (win) win.setTitle(`IguanaXterm: downloading ${version}…`);
    await runUpdater("prepare");
    await runUpdater("hand-over", String(process.pid), ...args);
    app.quit();
  } catch (error) {
    if (!quitting) dialog.showErrorBox("IguanaXterm wasn't updated", error.message);
  } finally {
    updating = false;
    if (win && !quitting) { win.setProgressBar(-1); win.setTitle("IguanaXterm"); }
  }
}

// Started by the helper: say that we are up, then show how the update went.
async function reportReady() {
  const file = readyFile;
  readyFile = "";
  fs.writeFileSync(`${file}.part`, JSON.stringify({ version: appVersion() }));
  fs.renameSync(`${file}.part`, file);
  const result = path.join(path.dirname(file), "result.json");
  while (!quitting) {
    const state = pendingUpdate();  // before looking for the result, which is written first
    if (fs.existsSync(result)) {
      const { updated, message } = JSON.parse(fs.readFileSync(result, "utf8"));
      dialog.showMessageBox(win, { type: updated ? "info" : "warning", title: "IguanaXterm", message });
      return;
    }
    // The helper was ended first. We are up, so the update worked: leave
    // nothing that would offer to undo it at some later start.
    if (state !== "running") { await runUpdater("settle"); return; }
    await new Promise((resolve) => setTimeout(resolve, 200));
  }
}

// ── the window ───────────────────────────────────────────────────────────────

// Chromium's save and folder dialogs refuse "system" paths, and /var is one:
// on Fedora Atomic every home folder is under /var/home. Allow what is under
// the user's home (either spelling) for our own page; ask about the rest.
function allowHomePaths(origin) {
  const homes = new Set([os.homedir()]);
  try { homes.add(fs.realpathSync(os.homedir())); } catch { /* keep the one */ }
  const inHome = (target) => [...homes].some((home) => target === home || target.startsWith(home + path.sep));
  session.defaultSession.on("file-system-access-restricted", async (_event, details, callback) => {
    if (details.origin !== origin) { callback("deny"); return; }
    if (inHome(details.path)) { callback("allow"); return; }
    const { response } = await dialog.showMessageBox(win, {
      type: "question",
      title: "IguanaXterm",
      message: `Use ${details.path}?`,
      detail: "Your system treats this folder as a system folder.",
      buttons: ["Use it", "Choose another", "Cancel"],
      defaultId: 1,
      cancelId: 2,
    });
    callback(["allow", "tryAgain", "deny"][response]);
  });
}

function createWindow(url, title) {
  const origin = new URL(url).origin;
  allowHomePaths(origin);
  win = new BrowserWindow({
    width: 1400,
    height: 900,
    minWidth: 640,
    minHeight: 420,
    title,
    icon: path.join(__dirname, "icon.png"),
    backgroundColor: "#0f172a",
    show: false,
    webPreferences: { contextIsolation: true, sandbox: true },
  });
  win.once("ready-to-show", () => win.show());
  // The title says which server this window is on.
  win.on("page-title-updated", (event) => event.preventDefault());

  // Links (About, release notes) open in the real browser; the window itself
  // never leaves IguanaXterm.
  win.webContents.setWindowOpenHandler(({ url: target }) => {
    if (target.startsWith("iguanaxterm-app://update")) { offerUpdate(); return { action: "deny" }; }
    if (/^https?:\/\//.test(target) && !target.startsWith(origin)) shell.openExternal(target);
    return { action: "deny" };
  });
  win.webContents.on("will-navigate", (event, target) => {
    if (!target.startsWith(origin)) {
      event.preventDefault();
      if (/^https?:\/\//.test(target)) shell.openExternal(target);
    }
  });
  // No menu bar, so every other key reaches the page (and the terminal: Ctrl+R
  // is bash's history search, so reload is F5 only).
  win.webContents.on("before-input-event", (event, input) => {
    if (input.type !== "keyDown") return;
    if (input.key === "F12" || (input.control && input.shift && input.key.toLowerCase() === "i")) {
      win.webContents.toggleDevTools();
      event.preventDefault();
    } else if (input.key === "F5") {
      win.webContents.reload();
      event.preventDefault();
    }
  });
  win.on("closed", () => { win = null; });
  win.loadURL(url);
}

// ── start ────────────────────────────────────────────────────────────────────

// The updater's helper starts us and takes our going away for a version that
// doesn't work. Someone who opened IguanaXterm at that moment has the lock
// until their copy has seen that an update is running, so wait for it.
async function onlyInstance() {
  for (let tries = readyFile ? 100 : 1; !app.requestSingleInstanceLock({ updater: Boolean(readyFile) }); tries--) {
    if (tries <= 1) return false;
    await new Promise((resolve) => setTimeout(resolve, 300));
  }
  return true;
}

onlyInstance().then((only) => {
  if (!only) {
    app.quit();
    return;
  }
  app.on("second-instance", (_event, _argv, _folder, from) => {
    if (win && !from?.updater) {
      if (win.isMinimized()) win.restore();
      win.focus();
    }
  });

  app.whenReady().then(async () => {
    Menu.setApplicationMenu(null);
    try {
      if (!readyFile && pendingUpdate() === "running") {   // also when opening a server's address
        const message = "IguanaXterm is being updated. It opens by itself when that is done.";
        console.error(message);
        app.releaseSingleInstanceLock();  // the new version is about to need it
        await dialog.showMessageBox({ type: "info", title: "IguanaXterm", message });
        app.quit();
        return;
      }
      const wanted = configuredUrl();
      if (wanted) {
        const { origin, host } = new URL(wanted);
        while (!await healthy(origin)) {
          const { response } = await dialog.showMessageBox({
            type: "error",
            title: "IguanaXterm",
            message: `No IguanaXterm answers at ${origin}`,
            detail: "Check the address and that the server is running.",
            buttons: ["Try again", "Quit"],
            defaultId: 0,
            cancelId: 1,
          });
          if (response === 1) { app.quit(); return; }
        }
        createWindow(wanted, `IguanaXterm (${host})`);
        return;
      }
      const { url, firstRun } = await startLocal();
      createWindow(url, "IguanaXterm");
      if (readyFile) reportReady().catch((error) => console.error(error));
      if (firstRun) {
        dialog.showMessageBox(win, {
          type: "info",
          title: "IguanaXterm — first run",
          message: "Sign in with admin / change_me",
          detail: `Your sites and accounts are kept in ${dataDir()}, on this computer only. `
            + "IguanaXterm will ask you to choose your own password until you do.",
        });
      }
    } catch (error) {
      if (quitting) return;  // already said why, or the user quit while it started
      console.error(`IguanaXterm could not start: ${error.stack || error}\n${serverLog.slice(-3000)}`);
      quitting = true;
      if (readyFile) { await Promise.all([stopServer(), stopGuacd()]); app.exit(1); return; }
      if (cutOff) { undoUpdate(serverLog); return; }
      dialog.showErrorBox("IguanaXterm could not start", `${error.message}\n\n${serverLog.slice(-3000)}`);
      app.quit();
    }
  });

  app.on("window-all-closed", () => app.quit());
  // Wait for the server and guacd: whatever started us (a systemd scope, a
  // session logging out) may kill what is still running once we are gone.
  app.on("before-quit", (event) => {
    if (stopped) return;
    event.preventDefault();
    if (quitting === "stopping") return;
    quitting = "stopping";
    if (updater) updater.kill();
    Promise.all([stopServer(), stopGuacd()]).finally(() => { stopped = true; app.quit(); });
  });
});
