// Send a message to any tmux session the WSL harness manages (Grok Bot).
// Runs console/session_send.py beside the backend (same distro and --backend as the bridge), which
// checks the Claude pane is idle and pastes through aug_input under the composer's input lease.
use serde_json::Value;
use std::{io::{Read, Write}, process::{Command, Stdio}, thread, time::{Duration, Instant}};

const MAX_MESSAGE: usize = 64 * 1024;
const MAX_REPLY: usize = 1024 * 1024;

pub(crate) fn valid_session(name: &str) -> bool {
    !name.is_empty() && name.chars().count() <= 128 && !name.starts_with(['-', '=', '%', '$'])
        && !name.chars().any(|c| c.is_control() || c == ':' || c == '.')
}

// Linux path of session_send.py: the directory of the recorded --backend path.
pub(crate) fn helper_path(backend: &str) -> Option<String> {
    let (dir, file) = backend.rsplit_once('/')?;
    (!dir.is_empty() && !file.is_empty()).then(|| format!("{dir}/session_send.py"))
}

pub(crate) fn send_args(session: &str, dry_run: bool, wait_seconds: u32) -> Vec<String> {
    let mut args = vec!["send".to_string(), "--wait".into(), wait_seconds.min(120).to_string()];
    if dry_run { args.push("--dry-run".into()); }
    args.extend(["--json".into(), "--".into(), session.to_string(), "-".into()]);
    args
}

fn run_helper(args: Vec<String>, input: Vec<u8>, timeout: Duration) -> Result<Value, String> {
    let distro = super::argument("--distro").or_else(|| std::env::var("WSL_DISTRO_NAME").ok()).filter(|d| !d.is_empty()).ok_or("no --distro recorded; start the console with launch.ps1")?;
    let backend = super::argument("--backend").ok_or("no --backend recorded; start the console with launch.ps1")?;
    let script = helper_path(&backend).ok_or("backend path has no directory")?;
    let mut command = Command::new("wsl.exe");
    command.args(["-d", &distro, "--exec", "python3", &script]).args(&args)
        .stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null());
    #[cfg(windows)] {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x08000000);
    }
    let mut child = command.spawn().map_err(|e| e.to_string())?;
    let mut stdin = child.stdin.take().ok_or("no stdin")?;
    let writer = thread::spawn(move || { let _ = stdin.write_all(&input); });
    let mut stdout = child.stdout.take().ok_or("no stdout")?;
    let reader = thread::spawn(move || {
        let mut out = Vec::new();
        let _ = (&mut stdout).take(MAX_REPLY as u64 + 1).read_to_end(&mut out);
        out
    });
    let started = Instant::now();
    loop {
        match child.try_wait().map_err(|e| e.to_string())? {
            Some(_) => break,
            None if started.elapsed() > timeout => { let _ = child.kill(); let _ = child.wait(); return Err("session helper timed out".into()); }
            None => thread::sleep(Duration::from_millis(50)),
        }
    }
    let _ = writer.join();
    let out = reader.join().map_err(|_| "reader failed")?;
    if out.len() > MAX_REPLY { return Err("session helper reply too large".into()); }
    let line = String::from_utf8_lossy(&out);
    serde_json::from_str::<Value>(line.trim().lines().last().unwrap_or(""))
        .map_err(|_| format!("session helper gave no JSON: {}", line.chars().take(200).collect::<String>()))
}

async fn blocking(args: Vec<String>, input: Vec<u8>, timeout: Duration) -> Result<Value, String> {
    tauri::async_runtime::spawn_blocking(move || run_helper(args, input, timeout)).await.map_err(|e| e.to_string())?
}

/// `invoke('harness_sessions')` -> `{ok, sessions: [{session, name, path, harness, pane, command, state}]}`
#[tauri::command]
pub async fn harness_sessions() -> Result<Value, String> {
    blocking(vec!["list".into(), "--json".into()], Vec::new(), Duration::from_secs(20)).await
}

/// `invoke('harness_send_message', {session, text, dryRun, waitSeconds})` -> `{ok, ...}` or `{ok:false, reason, error}`.
/// Sends only when the session's Claude pane shows an idle prompt (waiting up to waitSeconds, max 120).
#[tauri::command]
pub async fn harness_send_message(session: String, text: String, dry_run: Option<bool>, wait_seconds: Option<u32>) -> Result<Value, String> {
    if !valid_session(&session) { return Err("invalid session name".into()); }
    if text.trim().is_empty() { return Err("message is empty".into()); }
    if text.len() > MAX_MESSAGE { return Err("message too large".into()); }
    let wait = wait_seconds.unwrap_or(0).min(120);
    blocking(send_args(&session, dry_run.unwrap_or(false), wait), text.into_bytes(), Duration::from_secs(wait as u64 + 30)).await
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn session_names() {
        for good in ["hg", "example-sim-platform", "my proj"] { assert!(valid_session(good), "{good}"); }
        for bad in ["", "-x", "=hg", "%1", "$1", "a:b", "a.b", "a\nb"] { assert!(!valid_session(bad), "{bad:?}"); }
        assert!(!valid_session(&"x".repeat(129)));
    }
    #[test]
    fn helper_beside_backend() {
        assert_eq!(helper_path("/srv/example-project/.claude/harness/console/backend.py").as_deref(),
                   Some("/srv/example-project/.claude/harness/console/session_send.py"));
        assert_eq!(helper_path("backend.py"), None);
    }
    #[test]
    fn send_arguments() {
        assert_eq!(send_args("-evil", true, 500), ["send", "--wait", "120", "--dry-run", "--json", "--", "-evil", "-"]);
        assert_eq!(send_args("hg", false, 0), ["send", "--wait", "0", "--json", "--", "hg", "-"]);
    }
}
