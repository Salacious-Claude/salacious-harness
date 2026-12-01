#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]
use std::{io::{Read, Write}, process::{Command, Stdio}, sync::{atomic::{AtomicUsize, Ordering}, mpsc, Arc, Mutex}, thread, time::Duration};
use tauri::{Emitter, Manager};
use serde_json::{json, Value};
mod session_send;
const MAX_SEND: usize = 12 * 1024 * 1024;
const MAX_READ: usize = 44 * 1024 * 1024;
// Up to 64 queued frames (typing and paste bursts while the backend handles a
// slow request), capped at 24 MiB in all. Never hold the bridge lock during
// pipe I/O: synchronous commands run on the UI thread.
const INPUT_QUEUE: usize = 64;
const QUEUE_BYTES: usize = 24 * 1024 * 1024;
type Input = (u64, mpsc::SyncSender<Vec<u8>>, Arc<AtomicUsize>);
struct Bridge { input: Mutex<Option<Input>> }
#[tauri::command]
fn send_frame(message: Value, bridge: tauri::State<'_, Arc<Bridge>>) -> Result<(), String> {
    let data = serde_json::to_vec(&message).map_err(|e| e.to_string())?;
    if data.len() > MAX_SEND { return Err("frame too large".into()); }
    // Every holder of this lock does no I/O, so a plain lock never waits long.
    let guard = bridge.input.lock().map_err(|e| e.to_string())?;
    let (generation, input, queued) = guard.as_ref().ok_or("offline; input discarded")?;
    if message["generation"].as_u64() != Some(*generation) { return Err("stale generation".into()); }
    let size = data.len();
    if queued.fetch_add(size, Ordering::SeqCst) + size > QUEUE_BYTES {
        queued.fetch_sub(size, Ordering::SeqCst);
        return Err("backend busy; input discarded".into());
    }
    input.try_send(data).map_err(|error| {
        queued.fetch_sub(size, Ordering::SeqCst);
        match error {
            mpsc::TrySendError::Full(_) => "backend busy; input discarded".into(),
            mpsc::TrySendError::Disconnected(_) => "offline; input discarded".into(),
        }
    })
}
#[tauri::command]
fn bridge_info(bridge: tauri::State<'_, Arc<Bridge>>) -> Value {
    let generation = bridge.input.lock().ok().and_then(|g| g.as_ref().map(|p| p.0));
    json!({"generation": generation, "session": argument("--session").unwrap_or_default()})
}
#[tauri::command]
async fn open_url(url: String) -> Result<(), String> {
    if url.len() > 2048 || url.chars().any(|c| c.is_control()) {
        return Err("invalid URL".into());
    }
    if url.split_once(':').map(|(_, rest)| rest.trim_start_matches(['/', '\\']).split(['/', '\\', '?', '#']).next().unwrap_or("").contains('@')).unwrap_or(false) {
        return Err("invalid URL".into());
    }
    let url = tauri::Url::parse(&url).map_err(|e| e.to_string())?;
    if !matches!(url.scheme(), "http" | "https") || url.host_str().is_none()
        || !url.username().is_empty() || url.password().is_some() {
        return Err("invalid URL".into());
    }
    // Firefox when installed (owner choice), else the Windows default browser.
    let firefox = ["ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"].iter()
        .filter_map(|v| std::env::var_os(v))
        .map(|base| std::path::PathBuf::from(base).join("Mozilla Firefox").join("firefox.exe"))
        .find(|p| p.is_file());
    let mut command = match firefox {
        Some(exe) => { let mut c = Command::new(exe); c.arg("-new-tab").arg(url.as_str()); c }
        None => { let mut c = Command::new("rundll32.exe"); c.arg("url.dll,FileProtocolHandler").arg(url.as_str()); c }
    };
    command
        .stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null());
    #[cfg(windows)] {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x08000000);
    }
    let mut child = command.spawn().map_err(|e| e.to_string())?;
    thread::spawn(move || { let _ = child.wait(); });
    Ok(())
}
fn argument(flag: &str) -> Option<String> {
    let args: Vec<String> = std::env::args().collect();
    args.windows(2).find(|p| p[0] == flag).map(|p| p[1].clone()).or_else(|| last_launch(flag))
}
// A shortcut or a double-click starts the exe with no arguments, and then no backend started and no sessions
// showed (owner). launch.ps1 writes its arguments to last-launch.txt ("--flag value" per line);
// those are the fallback.
fn last_launch(flag: &str) -> Option<String> {
    let path = std::path::PathBuf::from(std::env::var_os("LOCALAPPDATA")?).join("HarnessConsole").join("last-launch.txt");
    let text = std::fs::read_to_string(path).ok()?;
    text.lines().find_map(|line| line.trim_start_matches('\u{feff}').strip_prefix(flag)?.strip_prefix(' ').map(|v| v.trim().to_string()))
        .filter(|v| !v.is_empty())
}
// Decode before validation so encoded traversal and separators are rejected too.
fn web_path(uri: &str) -> Option<String> {
    let raw = uri.strip_prefix('/').unwrap_or(uri);
    let mut bytes = Vec::new();
    let mut chars = raw.bytes();
    while let Some(c) = chars.next() {
        if c == b'%' {
            let hi = (chars.next()? as char).to_digit(16)?;
            let lo = (chars.next()? as char).to_digit(16)?;
            bytes.push((hi * 16 + lo) as u8);
        } else { bytes.push(c); }
    }
    let path = String::from_utf8(bytes).ok()?;
    if path.contains("..") || path.contains('\\') || path.contains(':') || path.contains('\0')
        || std::path::Path::new(&path).is_absolute() { return None; }
    Some(if path.is_empty() { "index.html".into() } else { path })
}
fn external_web() -> Option<std::path::PathBuf> {
    let root = std::path::PathBuf::from(std::env::var_os("LOCALAPPDATA")?).join("HarnessConsole").join("web");
    if root.is_dir() && root.join("index.html").is_file() { root.canonicalize().ok() } else { None }
}
fn web_mime(path: &str) -> &'static str {
    match std::path::Path::new(path).extension().and_then(|s| s.to_str()).unwrap_or("") {
        "html" => "text/html; charset=utf-8", "js" => "text/javascript; charset=utf-8",
        "css" => "text/css; charset=utf-8", "png" => "image/png", "svg" => "image/svg+xml",
        "woff2" => "font/woff2", "json" => "application/json", _ => "application/octet-stream",
    }
}
fn notify(app: &tauri::AppHandle, message: &Value) {
    let Some(window) = app.get_webview_window("main") else { return; };
    if window.is_focused().unwrap_or(false) { return; }
    let clean = |key: &str, limit| message[key].as_str().unwrap_or_default()
        .chars().filter(|c| !c.is_control()).take(limit).collect::<String>();
    let helper = std::env::current_exe().ok().and_then(|p| p.parent().map(|p| p.join("toast.ps1")));
    if let Some(helper) = helper.filter(|p| p.is_file()) {
        let mut command = Command::new("powershell.exe");
        command.args(["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File"])
            .arg(helper).arg("-Title").arg(clean("title", 80)).arg("-Body").arg(clean("body", 200))
            .stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null());
        #[cfg(windows)] {
            use std::os::windows::process::CommandExt;
            command.creation_flags(0x08000000);
        }
        if let Ok(mut child) = command.spawn() {
            thread::spawn(move || { let _ = child.wait(); });
            if message["kind"] != "permission" { return; }
        }
    }
    let attention = if message["kind"] == "permission" { tauri::UserAttentionType::Critical }
        else { tauri::UserAttentionType::Informational };
    let _ = window.request_user_attention(Some(attention));
}
// Owner 2026-11-21: "restore windows size and position on launch". Saved on each move or resize (no close event
// fires when an update stops the exe), restored in setup only when the saved title bar is on a monitor now.
fn window_state_path() -> Option<std::path::PathBuf> {
    Some(std::path::PathBuf::from(std::env::var_os("LOCALAPPDATA")?).join("HarnessConsole").join("window-state.json"))
}
fn save_window_state(window: &tauri::Window) {
    if window.label() != "main" || window.is_minimized().unwrap_or(true) { return; }
    let Some(path) = window_state_path() else { return; };
    let mut state = std::fs::read(&path).ok().and_then(|b| serde_json::from_slice::<Value>(&b).ok())
        .filter(|v| v.is_object()).unwrap_or_else(|| json!({}));
    let maximized = window.is_maximized().unwrap_or(false);
    state["maximized"] = json!(maximized);
    if !maximized {
        let (Ok(p), Ok(s)) = (window.outer_position(), window.inner_size()) else { return; };
        if p.x <= -30000 || p.y <= -30000 { return; }  // Windows parks a minimized window at -32000
        state["x"] = json!(p.x); state["y"] = json!(p.y); state["width"] = json!(s.width); state["height"] = json!(s.height);
    }
    let tmp = path.with_extension("json.tmp");
    if std::fs::write(&tmp, state.to_string()).is_ok() { let _ = std::fs::rename(&tmp, &path); }
}
fn restore_window_state(window: &tauri::WebviewWindow) {
    let Some(state) = window_state_path().and_then(|p| std::fs::read(p).ok())
        .and_then(|b| serde_json::from_slice::<Value>(&b).ok()) else { return; };
    let num = |k: &str| state[k].as_i64();
    if let (Some(x), Some(y), Some(w), Some(h)) = (num("x"), num("y"), num("width"), num("height")) {
        let (x, y) = (x.clamp(-30000, 30000) as i32, y.clamp(-30000, 30000) as i32);
        let (w, h) = (w.clamp(480, 16384) as u32, h.clamp(320, 16384) as u32);
        // The title bar must land on a monitor that is attached now, or the window could open off screen.
        let (tx, ty) = (x + (w as i32).min(200) / 2, y + 16);
        let visible = window.available_monitors().unwrap_or_default().iter().any(|m| {
            let (p, s) = (m.position(), m.size());
            tx >= p.x && tx < p.x + s.width as i32 && ty >= p.y && ty < p.y + s.height as i32
        });
        if visible {
            let _ = window.set_position(tauri::PhysicalPosition::new(x, y));
            let _ = window.set_size(tauri::PhysicalSize::new(w, h));
        }
    }
    if state["maximized"] == true { let _ = window.maximize(); }
}
fn main() {
    let bridge = Arc::new(Bridge { input: Mutex::new(None) });
    let web = external_web();
    let use_external = web.is_some();
    tauri::Builder::default().manage(bridge.clone())
        .register_uri_scheme_protocol("harness", move |context, request| {
            let response = |status, mime: &str, body: Vec<u8>| tauri::http::Response::builder()
                .status(status).header("Content-Type", mime).header("Cache-Control", "no-store")
                .body(body).unwrap();
            let Some(path) = web_path(request.uri().path()) else {
                return response(403, "text/plain", b"Forbidden".to_vec());
            };
            if let Some(root) = &web {
                if let Ok(file) = root.join(&path).canonicalize() {
                    if file.starts_with(root) && file.is_file() {
                        if let Ok(body) = std::fs::read(file) { return response(200, web_mime(&path), body); }
                    }
                }
                return response(404, "text/plain", b"Not found".to_vec());
            }
            if let Some(asset) = context.app_handle().asset_resolver().get(path) {
                return response(200, &asset.mime_type, asset.bytes);
            }
            response(404, "text/plain", b"Not found".to_vec())
        })
        .invoke_handler(tauri::generate_handler![send_frame, bridge_info, open_url, session_send::harness_sessions, session_send::harness_send_message])
        .on_window_event(|window, event| {
            if matches!(event, tauri::WindowEvent::Moved(_) | tauri::WindowEvent::Resized(_)) { save_window_state(window); }
        })
        .setup(move |app| {
            if let Some(window) = app.get_webview_window("main") { restore_window_state(&window); }
            if use_external {
                if let Some(window) = app.get_webview_window("main") {
                    window.navigate(tauri::Url::parse("http://harness.localhost/index.html")?)?;
                }
            }
            let app = app.handle().clone();
            thread::spawn(move || {
                let distro = argument("--distro").or_else(|| std::env::var("WSL_DISTRO_NAME").ok()).unwrap_or_default();
                let backend = argument("--backend").unwrap_or_default();
                let mut seen = std::collections::VecDeque::<String>::new();
                let mut generation = 0u64;
                let mut delay = 1u64;
                loop {
                    generation += 1;
                    let mut command = Command::new("wsl.exe");
                    command.args(["-d", &distro, "--exec", "python3", "-u", &backend]);
                    command.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::piped());
                    #[cfg(windows)] {
                        use std::os::windows::process::CommandExt;
                        command.creation_flags(0x08000000);
                    }
                    let mut restart = false;
                    if let Ok(mut child) = command.spawn() {
                        let started = std::time::Instant::now();
                        let mut output = child.stdout.take().unwrap();
                        let mut errors = child.stderr.take().unwrap();
                        // Drain independently, without retaining unbounded diagnostics.
                        thread::spawn(move || { let mut b = [0u8; 1024]; while let Ok(n) = errors.read(&mut b) { if n == 0 { break; } } });
                        let mut pipe = child.stdin.take().unwrap();
                        let (input, pending) = mpsc::sync_channel::<Vec<u8>>(INPUT_QUEUE);
                        let queued = Arc::new(AtomicUsize::new(0));
                        let drained = queued.clone();
                        // Each generation owns its pipe and queue. A blocked write
                        // cannot delay UI commands or hold up bridge replacement.
                        thread::spawn(move || {
                            for data in pending {
                                let failed = pipe.write_all(&(data.len() as u32).to_be_bytes())
                                    .and_then(|_| pipe.write_all(&data))
                                    .and_then(|_| pipe.flush()).is_err();
                                drained.fetch_sub(data.len(), Ordering::SeqCst);
                                if failed { break; }
                            }
                        });
                        *bridge.input.lock().unwrap() = Some((generation, input, queued));
                        let _ = app.emit("bridge-status", json!({"generation":generation,"online":true}));
                        loop {
                            let mut header = [0u8; 4];
                            if output.read_exact(&mut header).is_err() { break; }
                            let size = u32::from_be_bytes(header) as usize;
                            if size == 0 || size > MAX_READ { break; }
                            let mut data = vec![0u8; size];
                            if output.read_exact(&mut data).is_err() { break; }
                            let Ok(message) = serde_json::from_slice::<Value>(&data) else { break; };
                            if message["v"] != 1 || message["generation"].as_u64() != Some(generation) { break; }
                            if message["type"] == "notify" {
                                if let Some(id) = message["id"].as_str() {
                                    if !seen.iter().any(|old| old == id) {
                                        seen.push_back(id.to_owned());
                                        if seen.len() > 500 { seen.pop_front(); }
                                        notify(&app, &message);
                                    }
                                }
                            }
                            restart = message["type"] == "restart";
                            // Emit may wait for the event loop for a large frame.
                            // Keep one MAX_READ-bounded frame in flight rather than
                            // an unbounded dispatch queue. Backpressure is safe now:
                            // the UI never waits for either backend pipe to drain.
                            if app.emit("backend-frame", message).is_err() { break; }
                            if restart { break; }
                        }
                        *bridge.input.lock().unwrap() = None;
                        // Let the writer flush and the backend detach cleanly on reload.
                        if restart { let _ = std::io::copy(&mut output, &mut std::io::sink()); }
                        else { let _ = child.kill(); }
                        let _ = child.wait();
                        if started.elapsed().as_secs() > 10 { delay = 1; }
                    }
                    let _ = app.emit("bridge-status", json!({"generation":generation,"online":false}));
                    if restart { delay = 1; continue; }
                    thread::sleep(Duration::from_secs(delay));
                    delay = (delay * 2).min(15);
                }
            });
            Ok(())
        }).run(tauri::generate_context!()).expect("Salacious Harness failed to start");
}
