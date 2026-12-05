use std::io::Write;
use std::process::{Child, Command};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

use tauri::Manager;

/// Shared control flags for the embedded FastAPI backend subprocess (Q26).
/// The child itself lives behind a Mutex so the supervisor thread owns the
/// wait/respawn loop while the window handler and `restart_backend` can
/// reach it.
struct BackendShared {
    child: Mutex<Option<Child>>,
    /// Set by the `restart_backend` command: supervisor kills + respawns.
    restart_requested: AtomicBool,
    /// Set on window destroy: supervisor stops respawning and exits.
    shutdown: AtomicBool,
}

fn python_cmd() -> &'static str {
    if cfg!(windows) {
        "python"
    } else {
        "python3"
    }
}

fn has_backend(dir: &std::path::Path) -> bool {
    dir.join("backend").join("main.py").is_file()
}

fn find_backend_cwd(app: &tauri::AppHandle) -> std::path::PathBuf {
    // `tauri dev` runs with cwd = src-tauri/, so check that dir's parent too;
    // packaged builds carry the backend somewhere under the resources dir,
    // but the exact layout depends on the bundler, so scan for it.
    let mut candidates: Vec<std::path::PathBuf> = Vec::new();
    if let Ok(cwd) = std::env::current_dir() {
        candidates.push(cwd);
        if let Some(parent) = candidates[0].parent() {
            candidates.push(parent.to_path_buf());
        }
    }
    if let Ok(res) = app.path().resource_dir() {
        candidates.push(res.clone());
        let mut stack = vec![(res, 0usize)];
        while let Some((dir, depth)) = stack.pop() {
            if depth < 4 {
                if let Ok(entries) = std::fs::read_dir(&dir) {
                    for e in entries.flatten() {
                        if e.path().is_dir() {
                            stack.push((e.path(), depth + 1));
                        }
                    }
                }
            }
            if has_backend(&dir) {
                candidates.push(dir);
                break;
            }
        }
    }
    candidates
        .into_iter()
        .find(|c| has_backend(c))
        .unwrap_or_else(|| std::path::PathBuf::from("."))
}

fn spawn_backend(app: &tauri::AppHandle) -> Option<Child> {
    // The resource dir (marker: backend/main.py) is the cwd for BOTH spawn
    // paths: the sidecar resolves bundled assets relative to it (whisper
    // engine/model live under backend/whisper/), and without it a Start
    // Menu launch inherits something like C:\Windows\System32 and finds
    // nothing.
    let cwd = find_backend_cwd(app);
    // Prefer the bundled PyInstaller sidecar (no Python needed); fall back
    // to system python for dev runs, where no sidecar exists.
    if let Some(sidecar) = find_sidecar() {
        eprintln!(
            "using bundled backend: {} (cwd: {})",
            sidecar.display(),
            cwd.display()
        );
        let mut cmd = Command::new(&sidecar);
        cmd.current_dir(&cwd);
        // #988: the backend resolves the shipped frontend (dist/) relative
        // to this sidecar path when YAAH_BACKEND_EXE is set.
        cmd.env("YAAH_BACKEND_EXE", &sidecar);
        return spawn_with_output(&mut cmd, app);
    }
    // Tee backend output to a log file so startup failures are diagnosable.
    let log_path = std::env::temp_dir().join("yaah-backend.log");
    eprintln!("backend cwd: {} (log: {})", cwd.display(), log_path.display());
    let mut cmd = Command::new(python_cmd());
    // Dev runs stay loopback-bound unless YAAH_BIND_HOST overrides (the
    // packaged sidecar binds 0.0.0.0; non-loopback requests are gated by
    // the backend's passphrase middleware either way).
    let host = std::env::var("YAAH_BIND_HOST").unwrap_or_else(|_| "127.0.0.1".to_string());
    cmd.args(["-m", "uvicorn", "backend.main:app", "--port", "8765", "--host", &host])
        .current_dir(&cwd);
    // #988: the backend uses its own entry path to locate the sidecar
    // layout in mixed runs too.
    let entry = std::env::current_exe().ok();
    if let Some(entry) = entry {
        cmd.env("YAAH_BACKEND_EXE", &entry);
    }
    spawn_with_output(&mut cmd, app)
}

/// Path to the bundled backend sidecar, if this is a packaged build.
/// Tauri's externalBin copies `binaries/backend-<target-triple>[.exe]`
/// next to the main executable; accept the plain name too.
fn find_sidecar() -> Option<std::path::PathBuf> {
    // Env override for testing a locally built sidecar.
    if let Ok(p) = std::env::var("YAAH_BACKEND_EXE") {
        let p = std::path::PathBuf::from(p);
        if p.is_file() {
            return Some(p);
        }
    }
    let dir = std::env::current_exe().ok()?.parent()?.to_path_buf();
    let mut names = vec!["backend".to_string()];
    if let Some(triple) = option_env!("TAURI_ENV_TARGET_TRIPLE") {
        names.push(format!("backend-{}", triple.replace('-', "_")));
        names.push(format!("backend-{}", triple));
    }
    #[cfg(windows)]
    let names: Vec<String> = names.iter().map(|n| format!("{}.exe", n)).collect();
    names.iter().map(|n| dir.join(n)).find(|p| p.is_file())
}

/// Push a backend lifecycle event into the webview so the UI can show a
/// banner and recover (backend-status: down | up | error).
fn emit_backend_status(app: &tauri::AppHandle, status: &str, message: &str) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.eval(&format!(
            "window.dispatchEvent(new CustomEvent('backend-status', {{detail: {}}}))",
            serde_json::json!({ "status": status, "message": message })
        ));
    }
}

/// Spawn the backend command, teeing stdout/stderr to the log file,
/// hiding the console window on Windows, and surfacing spawn failures
/// in the UI.
fn spawn_with_output(cmd: &mut Command, app: &tauri::AppHandle) -> Option<Child> {
    let log_path = std::env::temp_dir().join("yaah-backend.log");
    // Append, not truncate: a respawn sequence is only diagnosable if the
    // previous attempts' output is still there.
    let log_file = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(&log_path)
        .ok();
    let log_file_err = log_file.as_ref().and_then(|f| f.try_clone().ok());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    #[cfg(unix)]
    {
        // Own process group so kill_tree can SIGKILL the whole tree
        // (bootloader + the server it forks) with one killpg.
        use std::os::unix::process::CommandExt;
        cmd.process_group(0);
    }
    if let (Some(out), Some(err)) = (log_file, log_file_err) {
        use std::process::Stdio;
        cmd.stdout(Stdio::from(out)).stderr(Stdio::from(err));
    }
    match cmd.spawn()
    {
        Ok(child) => Some(child),
        Err(e) => {
            eprintln!("failed to spawn backend: {e}");
            // Surface the failure in the UI instead of failing silently.
            emit_backend_status(app, "error", &format!("Failed to start backend: {e}"));
            None
        }
    }
}

/// Kill the backend and its whole process tree. A bare `child.kill()` is
/// not enough for the PyInstaller --onefile sidecar: the spawned exe is a
/// bootloader that runs the real server as a child process, so killing the
/// bootloader orphans the actual backend (which keeps port 8765 busy and
/// turns the next launch into a respawn loop).
fn kill_tree(child: &mut Child) {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        let _ = Command::new("taskkill")
            .args(["/PID", &child.id().to_string(), "/T", "/F"])
            .creation_flags(0x0800_0000)
            .output();
    }
    #[cfg(not(windows))]
    {
        // The sidecar was spawned with process_group(0), so the group id
        // equals the bootloader's pid and the signal reaches the real
        // server it forked too — the POSIX equivalent of taskkill /T.
        // Fall back to a bare kill in case the group is somehow gone.
        let pid = child.id() as i32;
        if unsafe { libc::killpg(pid, libc::SIGKILL) } != 0 {
            let _ = child.kill();
        }
    }
    let _ = child.wait();
}

/// Best-effort clear a stale backend left holding port 8765 by an earlier
/// app instance (see kill_tree: a bare kill used to orphan it). Only safe
/// because `backend.exe` is our own sidecar's image name.
fn clear_stale_port_holder() {
    if !std::net::TcpStream::connect("127.0.0.1:8765").is_ok() {
        return;
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        let _ = Command::new("taskkill")
            .args(["/IM", "backend.exe", "/T", "/F"])
            .creation_flags(0x0800_0000)
            .output();
    }
    // Linux/macOS: the sidecar's process name is "backend". Without this,
    // an orphaned backend from a previous app run (e.g. right after a deb
    // upgrade) keeps serving 8765 forever and every relaunch silently
    // reuses the OLD version — upgrades appeared to do nothing.
    #[cfg(not(windows))]
    {
        let _ = Command::new("pkill").args(["-x", "backend"]).output();
    }
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
    while std::time::Instant::now() < deadline {
        if !std::net::TcpStream::connect("127.0.0.1:8765").is_ok() {
            return;
        }
        std::thread::sleep(std::time::Duration::from_millis(200));
    }
}

/// Block until the embedded backend answers /api/health (or timeout).
fn wait_for_backend(timeout: std::time::Duration) -> bool {
    let deadline = std::time::Instant::now() + timeout;
    while std::time::Instant::now() < deadline {
        if std::net::TcpStream::connect("127.0.0.1:8765").is_ok() {
            return true;
        }
        std::thread::sleep(std::time::Duration::from_millis(100));
    }
    false
}

/// Wait for OUR child to be the thing serving the port. A bare port check
/// is not enough: a foreign/stale backend holding 8765 makes connect()
/// succeed while our freshly spawned child dies with a bind error — that
/// false "up" once flapped the supervisor for a dozen spawns. Returns
/// Ok(true) only while the child is alive AND the port answers; Ok(false)
/// when the child exited (foreign holder) or the deadline passed. Locks are
/// taken per poll so a shutdown during startup is never blocked out.
fn wait_for_own_backend(
    shared: &BackendShared,
    timeout: std::time::Duration,
) -> std::io::Result<bool> {
    let deadline = std::time::Instant::now() + timeout;
    loop {
        if shared.shutdown.load(Ordering::SeqCst) {
            return Ok(false);
        }
        let exited = shared
            .child
            .lock()
            .unwrap()
            .as_mut()
            .and_then(|c| c.try_wait().ok().flatten());
        let port_up = std::net::TcpStream::connect("127.0.0.1:8765").is_ok();
        if port_up {
            return Ok(exited.is_none());
        }
        if exited.is_some() {
            return Ok(false);
        }
        if std::time::Instant::now() >= deadline {
            return Ok(false);
        }
        std::thread::sleep(std::time::Duration::from_millis(100));
    }
}

/// Run the backend for the lifetime of the app, respawning it if it crashes
/// or is restarted on request. Runs on its own thread; emits backend-status
/// events so the UI can show a banner and reload once the backend is back.
fn supervise_backend(app: tauri::AppHandle, shared: Arc<BackendShared>) {
    // A previous app instance may have left an orphaned backend holding
    // the port (onefile bootloader kill bug); clear it before first spawn.
    clear_stale_port_holder();
    // Consecutive exits within 30s of spawn: a backend that dies instantly
    // (port taken, bad config, missing module) would otherwise be respawned
    // forever, flapping the UI. 30s because a cold PyInstaller onefile start
    // (AV scan + extraction) can easily outlive a 5s window and still be a
    // failure. After 3 we park until restart_backend.
    let mut fast_deaths = 0u32;
    loop {
        if shared.shutdown.load(Ordering::SeqCst) {
            return;
        }
        let spawned_at = std::time::Instant::now();
        *shared.child.lock().unwrap() = spawn_backend(&app);
        // Wait for OUR child to serve the port. A bare port check is not
        // enough: a foreign/stale backend on 8765 makes connect() succeed
        // while our child dies with a bind error — that false "up" once
        // flapped this loop for a dozen spawns.
        let ready = wait_for_own_backend(&shared, std::time::Duration::from_secs(15));
        match ready {
            Ok(true) => {
                eprintln!("backend is up on 127.0.0.1:8765");
                emit_backend_status(&app, "up", "Backend is running.");
            }
            Ok(false) if std::net::TcpStream::connect("127.0.0.1:8765").is_ok() => {
                // The port answers but our child is gone: a foreign/stale
                // backend owns 8765. Clear it before respawning, or every
                // respawn dies on the bind error.
                eprintln!("backend died while port 8765 stayed up; clearing stale holder");
                emit_backend_status(&app, "down", "Stale backend found on port — clearing…");
                clear_stale_port_holder();
            }
            _ => {
                eprintln!("backend did not become ready within 15s");
                emit_backend_status(
                    &app,
                    "error",
                    &format!(
                        "Backend did not start within 15s. Check {} for its output.",
                        std::env::temp_dir().join("yaah-backend.log").display()
                    ),
                );
            }
        }
        // Monitor until the process exits, a restart is requested, or the
        // app shuts down. A hung-but-alive backend is caught by the UI,
        // which calls `restart_backend` when /api/health stays unreachable.
        loop {
            if shared.shutdown.load(Ordering::SeqCst) {
                let mut guard = shared.child.lock().unwrap();
                if let Some(c) = guard.as_mut() {
                    kill_tree(c);
                }
                return;
            }
            if shared.restart_requested.swap(false, Ordering::SeqCst) {
                // A poke that arrives while a freshly spawned backend is
                // alive AND serving the port is a stale signal from the UI
                // (its health poll raced a kill it had already requested).
                // Honoring it murders a healthy backend and ping-pongs the
                // banner forever, and poke-kills bypass fast_deaths, so
                // nothing caps it. Ignore pokes against a demonstrably up
                // backend within the grace window; honor them otherwise.
                let young = spawned_at.elapsed() < std::time::Duration::from_secs(30);
                let healthy = young
                    && shared
                        .child
                        .lock()
                        .unwrap()
                        .as_mut()
                        .map(|c| c.try_wait().ok().flatten().is_none())
                        .unwrap_or(false)
                    && std::net::TcpStream::connect("127.0.0.1:8765").is_ok();
                if healthy {
                    eprintln!("restart_backend ignored: backend is up and within grace window");
                    emit_backend_status(&app, "up", "Backend is running.");
                    continue;
                }
                eprintln!("restart_backend requested; killing backend");
                let mut guard = shared.child.lock().unwrap();
                if let Some(c) = guard.as_mut() {
                    kill_tree(c);
                }
                break;
            }
            let exited = shared
                .child
                .lock()
                .unwrap()
                .as_mut()
                .and_then(|c| c.try_wait().ok().flatten());
            if let Some(status) = exited {
                if shared.shutdown.load(Ordering::SeqCst) {
                    return;
                }
                fast_deaths = if spawned_at.elapsed() < std::time::Duration::from_secs(30) {
                    fast_deaths + 1
                } else {
                    0
                };
                emit_backend_status(&app, "down", "Backend crashed — restarting…");
                if fast_deaths >= 3 {
                    // Stop the respawn loop: flapping "crashed/recovered"
                    // reloads is worse than an honest error. Park until the
                    // UI (or a config fix) requests a restart.
                    eprintln!("backend exited instantly {fast_deaths}x ({status}); parking");
                    emit_backend_status(
                        &app,
                        "error",
                        "Backend keeps crashing on startup. Its output is in yaah-backend.log in your TEMP folder.",
                    );
                    loop {
                        if shared.shutdown.load(Ordering::SeqCst) {
                            return;
                        }
                        if shared.restart_requested.swap(false, Ordering::SeqCst) {
                            fast_deaths = 0;
                            // A common cause of instant deaths is a stale
                            // backend from another app instance holding the
                            // port; give it one clear attempt.
                            clear_stale_port_holder();
                            break;
                        }
                        std::thread::sleep(std::time::Duration::from_millis(300));
                    }
                } else {
                    eprintln!("backend exited ({status}); respawning in 1s");
                    std::thread::sleep(std::time::Duration::from_secs(1));
                }
                break;
            }
            std::thread::sleep(std::time::Duration::from_millis(200));
        }
    }
}

/// Kill and respawn the backend (used by the UI when it finds the backend
/// unreachable but wants recovery without an app restart).
#[tauri::command]
fn restart_backend(shared: tauri::State<'_, Arc<BackendShared>>) -> Result<(), String> {
    shared.restart_requested.store(true, Ordering::SeqCst);
    Ok(())
}

/// Native folder picker used by the UI to set the workspace (Q28).
#[tauri::command]
async fn pick_workspace(app: tauri::AppHandle) -> Result<String, String> {
    use tauri_plugin_dialog::DialogExt;
    let (tx, rx) = std::sync::mpsc::channel::<Option<String>>();
    app.dialog()
        .file()
        .pick_folder(move |path| {
            let _ = tx.send(path.map(|p| p.to_string()));
        });
    rx.recv()
        .ok()
        .flatten()
        .ok_or_else(|| "no folder selected".to_string())
}

// ---------------------------------------------------------------- update (#16)

/// Download size cap for the installer. The desktop setup exe is ~110-240MB
/// today; the cap exists so a bad CDN response can't fill the disk.
const MAX_INSTALLER_BYTES: u64 = 700 * 1024 * 1024;

/// Progress event piped into the webview as the `update-progress`
/// CustomEvent, emitted from the download thread (mirrors
/// emit_backend_status's eval dispatch).
///   state: "downloading" (received/total bytes) | "done" (path) | "error" (message)
fn emit_update_progress(app: &tauri::AppHandle, payload: serde_json::Value) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.eval(&format!(
            "window.dispatchEvent(new CustomEvent('update-progress', {{detail: {}}}))",
            payload
        ));
    }
}

/// In-app update (#16): download the latest desktop installer to a temp dir
/// with progress events. The actual handoff is `prepare_update` — this only
/// fetches the file so the download can happen while the UI stays up.
#[tauri::command]
async fn download_installer(app: tauri::AppHandle, url: String) -> Result<String, String> {
    // Filenames are sanitized: we only ever pass our own release asset URLs,
    // but a hostile value here must not escape the temp dir on write.
    let fname = url
        .rsplit('/')
        .next()
        .unwrap_or("yaah-desktop-setup.exe")
        .split(['?', '#'])
        .next()
        .unwrap_or("yaah-desktop-setup.exe")
        .to_string();
    let safe = fname
        .chars()
        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '-' | '_'));
    if !safe || fname.contains("..") {
        return Err(format!("unusable installer filename: {fname}"));
    }
    let dest_dir = std::env::temp_dir().join("yaah-update");
    std::fs::create_dir_all(&dest_dir).map_err(|e| e.to_string())?;
    let dest = dest_dir.join(&fname);
    let dest_str = dest.display().to_string();
    // The thread reports completion with the path; the command returns it
    // too, so the closure gets its own copy.
    let dest_for_thread = dest_str.clone();

    // Blocking download on its own thread, progress via events. Returns the
    // destination immediately; completion/failure arrives as an
    // update-progress event ("done" / "error") so the chip can animate
    // without holding the invoke open for minutes.
    let url2 = url.clone();
    std::thread::spawn(move || {
        let emit = |received: u64, total: u64| {
            emit_update_progress(
                &app,
                serde_json::json!({ "state": "downloading", "received": received, "total": total }),
            );
        };
        match run_download(&url2, &dest, emit) {
            Ok(()) => emit_update_progress(
                &app,
                serde_json::json!({ "state": "done", "path": dest_for_thread }),
            ),
            Err(e) => {
                emit_update_progress(
                    &app,
                    serde_json::json!({ "state": "error", "message": e }),
                );
            }
        }
    });
    Ok(dest_str)
}

/// Streaming GET to `dest` with periodic progress. Uses a 64KB buffer and
/// reports every ~5% (or 5MB, whichever first) to keep events cheap.
fn run_download(
    url: &str,
    dest: &std::path::Path,
    notify: impl Fn(u64, u64),
) -> Result<(), String> {
    let agent = ureq::AgentBuilder::new()
        .timeout(std::time::Duration::from_secs(300))
        .build();
    let res = agent
        .get(url)
        .call()
        .map_err(|e| format!("download failed: {e}"))?;
    if res.status() != 200 {
        return Err(format!("download failed: HTTP {}", res.status()));
    }
    let total: u64 = res
        .header("content-length")
        .and_then(|v| v.parse().ok())
        .unwrap_or(0);
    let mut reader = res.into_reader();
    let mut file = std::fs::File::create(dest)
        .map_err(|e| format!("cannot create {}: {e}", dest.display()))?;
    let mut buf = [0u8; 64 * 1024];
    let mut received: u64 = 0;
    let mut last_sent: u64 = 0;
    loop {
        let n = reader
            .read(&mut buf)
            .map_err(|e| format!("download interrupted: {e}"))?;
        if n == 0 {
            break;
        }
        received += n as u64;
        if received > MAX_INSTALLER_BYTES {
            let _ = std::fs::remove_file(dest);
            return Err("download exceeded size cap".to_string());
        }
        file.write_all(&buf[..n])
            .map_err(|e| format!("write failed: {e}"))?;
        // First event immediately (total may be 0 until headers land), then
        // at most every 5MB or 5% of total.
        let step = if total > 0 { total / 20 } else { 5 * 1024 * 1024 };
        if received - last_sent >= step.max(1) {
            last_sent = received;
            notify(received, total);
        }
    }
    if total > 0 && received != total {
        let _ = std::fs::remove_file(dest);
        return Err(format!("incomplete download: {received}/{total} bytes"));
    }
    notify(received, total);
    Ok(())
}

/// Prepare the handoff: copy the update shim out of the install dir into a
/// temp dir (so the installer can replace it), then spawn it detached with
/// the app's PID. The caller destroys the window right after this returns —
/// the shim waits for that exit before running the installer.
#[tauri::command]
fn prepare_update(_app: tauri::AppHandle, installer_path: String) -> Result<(), String> {
    if !std::path::Path::new(&installer_path).is_file() {
        return Err(format!("installer not found: {installer_path}"));
    }
    let exe = std::env::current_exe().map_err(|e| e.to_string())?;
    let dir = exe.parent().ok_or("no exe dir")?.to_path_buf();
    // The shim rides externalBin next to the app exe (staged by
    // build_sidecar.sh for both dev and packaged builds). Missing = the
    // build script was never run; block cleanly so the UI can say so.
    let names = ["yaah-update-shim.exe", "yaah-update-shim"];
    let Some(src) = names.iter().map(|n| dir.join(n)).find(|p| p.is_file()) else {
        return Err("update shim not installed (dev build?)".to_string());
    };
    let stage = std::env::temp_dir().join("yaah-update");
    std::fs::create_dir_all(&stage).map_err(|e| e.to_string())?;
    let staged = stage.join("yaah-update-shim.exe");
    std::fs::copy(&src, &staged).map_err(|e| format!("shim stage failed: {e}"))?;

    // Detached + windowless: the shim must outlive the app and never flash
    // a console during the handoff.
    let mut cmd = std::process::Command::new(&staged);
    cmd.args([
        "--pid",
        &std::process::id().to_string(),
        "--installer",
        &installer_path,
    ]);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        const DETACHED_PROCESS: u32 = 0x0000_0008;
        cmd.creation_flags(CREATE_NO_WINDOW | DETACHED_PROCESS);
    }
    #[cfg(not(windows))]
    {
        use std::os::unix::process::CommandExt;
        unsafe {
            cmd.pre_exec(|| {
                libc::setsid();
                Ok(())
            });
        }
    }
    cmd.spawn().map_err(|e| format!("shim spawn failed: {e}"))?;
    Ok(())
}

/// Open a URL in the OS default browser from Rust (#59). The opener
/// plugin's JS binding used to fail in the packaged app (the #59 toast
/// proved the failure is in the JS->plugin IPC layer), so this bypasses the
/// plugin entirely: ShellExecuteW directly — no cmd.exe, no metacharacter
/// surface — with a scheme allowlist, because chat links are
/// model-generated and, unlike open_releases_page's github-only gate,
/// cannot be trusted.
#[tauri::command]
fn open_external(url: String) -> Result<(), String> {
    let allowed = url.starts_with("https://")
        || url.starts_with("http://")
        || url.starts_with("mailto:");
    if !allowed {
        return Err(format!("refusing to open non-allowlisted url: {url}"));
    }
    #[cfg(windows)]
    {
        use windows_sys::Win32::UI::WindowsAndMessaging::SHOW_WINDOW_CMD;
        const SW_SHOWNORMAL: SHOW_WINDOW_CMD = 1;
        let mut url_w: Vec<u16> = url.encode_utf16().collect();
        url_w.push(0);
        let verb_w: Vec<u16> = "open\0".encode_utf16().collect();
        let result = unsafe {
            windows_sys::Win32::UI::Shell::ShellExecuteW(
                std::ptr::null_mut(),
                verb_w.as_ptr(),
                url_w.as_ptr(),
                std::ptr::null(),
                std::ptr::null(),
                SW_SHOWNORMAL,
            )
        };
        if result as isize <= 32 {
            return Err(format!("ShellExecuteW failed (code {})", result as isize));
        }
    }
    #[cfg(not(windows))]
    {
        std::process::Command::new("xdg-open")
            .arg(&url)
            .spawn()
            .map_err(|e| e.to_string())?;
    }
    Ok(())
}

/// Linux (and any non-Windows OS) has no interactive-installer handoff in
/// this iteration: the chip opens the releases page instead.
#[tauri::command]
fn open_releases_page(_app: tauri::AppHandle, url: String) -> Result<(), String> {
    // Only our own releases URL is ever passed, but hard-gate the scheme.
    if !url.starts_with("https://github.com/") {
        return Err("refusing to open non-github url".to_string());
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        let mut cmd = std::process::Command::new("cmd");
        cmd.args(["/C", "start", "", &url])
            .creation_flags(0x0800_0000)
            .spawn()
            .map_err(|e| e.to_string())?;
    }
    #[cfg(not(windows))]
    {
        std::process::Command::new("xdg-open")
            .arg(&url)
            .spawn()
            .map_err(|e| e.to_string())?;
    }
    Ok(())
}

#[cfg(target_os = "linux")]
mod linux_media;

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_global_shortcut::Builder::new().build())
        .manage(Arc::new(BackendShared {
            child: Mutex::new(None),
            restart_requested: AtomicBool::new(false),
            shutdown: AtomicBool::new(false),
        }))
        .setup(|app| {
            // Surface the version (from tauri.conf.json via package_info)
            // in the title bar so every screenshot/bug report identifies
            // the build (#14).
            if let Some(win) = app.get_webview_window("main") {
                let _ = win.set_title(&format!("YAAH v{}", app.package_info().version));
            }
            let handle = app.handle().clone();
            let shared = app.state::<Arc<BackendShared>>().inner().clone();
            std::thread::spawn(move || supervise_backend(handle, shared));
            // Wait for the backend to accept connections before showing the
            // webview, so early API calls don't race server startup. The
            // supervisor emits backend-status events either way.
            wait_for_backend(std::time::Duration::from_secs(15));
            // WebKitGTK denies mic capture by default; grant it to our own
            // webview so getUserMedia dictation works (no-op elsewhere).
            #[cfg(target_os = "linux")]
            linux_media::enable_microphone_access(app.handle());
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            pick_workspace,
            restart_backend,
            download_installer,
            prepare_update,
            open_releases_page,
            open_external
        ])
        .on_window_event(|window, event| {
            if let tauri::WindowEvent::Destroyed = event {
                let shared = window.app_handle().state::<Arc<BackendShared>>();
                shared.shutdown.store(true, Ordering::SeqCst);
                // kill_tree, not child.kill(): the PyInstaller onefile
                // bootloader runs the real server as a child, and a bare
                // kill orphans it — the next launch then starts with a
                // stale port holder and a respawn cascade.
                let mut guard = shared.child.lock().unwrap();
                if let Some(child) = guard.as_mut() {
                    kill_tree(child);
                }
            }
        })
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}
