// thync on the desktop: a cloud that wanders the screen and shows what thync sees (ui/pet.js), a menu bar icon,
// and the usual thync page in its own window. The hub keeps running on its own, so the web page stays available.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::time::Duration;

use tauri::image::Image;
use tauri::menu::{Menu, MenuItem};
use tauri::tray::TrayIconBuilder;
use tauri::{AppHandle, Emitter, Manager, RunEvent, WebviewUrl, WebviewWindowBuilder};
use tauri_plugin_notification::NotificationExt;

/// $THYNC_HOME with a leading ~ expanded, as the hub does, else ~/.thync.
fn state_dir() -> PathBuf {
    let home = PathBuf::from(std::env::var("HOME").unwrap_or_default());
    match std::env::var("THYNC_HOME") {
        Ok(p) if p == "~" => home,
        Ok(p) => p.strip_prefix("~/").map(|rest| home.join(rest)).unwrap_or_else(|| PathBuf::from(p)),
        Err(_) => home.join(".thync"),
    }
}

fn token() -> Option<String> {
    std::fs::read_to_string(state_dir().join("token"))
        .ok()
        .map(|t| t.trim().to_string())
        .filter(|t| !t.is_empty())
}

/// The hub's address: 127.0.0.1 on the `port` the hub reads from config.json, 8765 when unset (or the file is
/// missing or not JSON, as for the hub). A `port` that cannot be read is an error, not 8765: whatever else listens
/// there must not get the token.
fn hub() -> Result<String, String> {
    let config = std::fs::read_to_string(state_dir().join("config.json"))
        .ok()
        .and_then(|s| serde_json::from_str::<serde_json::Value>(&s).ok());
    port_of(config.as_ref())
        .map(|p| format!("http://127.0.0.1:{p}"))
        .ok_or_else(|| "config.json 의 port 를 읽지 못했어요".to_string())
}

/// `port` as the hub reads it (`int(...)`): a number or a numeric string; 8765 when the key is absent. A config the
/// hub cannot start with (`"port": null`, a root that is not an object) gives None.
fn port_of(config: Option<&serde_json::Value>) -> Option<u16> {
    use serde_json::Value;
    let Some(config) = config else { return Some(8765) };
    match config.as_object()?.get("port") {
        None => Some(8765),
        Some(Value::Number(n)) => n.as_u64().and_then(|p| u16::try_from(p).ok()),
        Some(Value::String(s)) => s.trim().parse().ok(),
        Some(_) => None,
    }
}

/// The thync checkout this app was built from; used to start the hub when there is no ~/.thync/run.sh.
fn repo_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../..")
}

/// What the cloud shows: GET /status.json from the hub. Done here, not in the page, so the token stays out of it.
#[tauri::command]
fn status() -> Result<serde_json::Value, String> {
    let token = token().ok_or("thync 토큰이 없어요")?;
    let agent = ureq::AgentBuilder::new().timeout(Duration::from_secs(3)).build();
    agent
        .get(&format!("{}/status.json", hub()?))
        .set("X-Thync-Token", &token)
        .call()
        .map_err(|e| e.to_string())?
        .into_json::<serde_json::Value>()
        .map_err(|e| e.to_string())
}

/// The link that opens one session in the Claude or Codex desktop app (thync/sources/claude_code.py app_links,
/// codex.py). Only these exact shapes, so the hub cannot make an app do anything else, such as import a session.
fn is_session_link(url: &str) -> bool {
    let id = |s: &str, extra: fn(char) -> bool| !s.is_empty() && s.len() <= 64 && s.chars().all(|c| c.is_ascii_hexdigit() || c == '-' || extra(c));
    if let Some(rest) = url.strip_prefix("claude://claude.ai/epitaxy/local_") {
        return id(rest, |c| c.is_ascii_alphanumeric());
    }
    url.strip_prefix("codex://threads/").is_some_and(|rest| id(rest, |_| false))
}

/// Hands a link the webview cannot open by itself to its app: obsidian:// (a note, the Kanban board) to Obsidian,
/// a session link to the Claude or Codex app. Returns whether it was one.
fn open_in_app(url: &str) -> bool {
    if !url.starts_with("obsidian:") && !is_session_link(url) {
        return false;
    }
    open_url(url);
    true
}

fn open_url(url: &str) {
    let _ = Command::new("/usr/bin/open").arg(url).stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null()).spawn();
}

/// Whether `url` is on the hub's origin, the only page the thync window keeps.
fn same_origin(url: &tauri::Url, hub: &tauri::Url) -> bool {
    url.origin() == hub.origin()
}

fn show_main(app: &AppHandle) -> Result<(), String> {
    if let Some(w) = app.get_webview_window("main") {
        return w.show().and_then(|_| w.unminimize()).and_then(|_| w.set_focus()).map_err(|e| e.to_string());
    }
    let url: tauri::Url = format!("{}/#t={}", hub()?, token().unwrap_or_default()).parse().map_err(|e| format!("{e}"))?;
    let hub_url = url.clone();
    let w = WebviewWindowBuilder::new(app, "main", WebviewUrl::External(url))
        .title("thync")
        .inner_size(1400.0, 900.0)
        // Tauri's own file-drop handler swallows the page's drag and drop (a review row dropped on the brain).
        .disable_drag_drop_handler()
        // An obsidian:// or session link navigates this window (a note's link, a card's app button); keep the page.
        // Dropping a file or link on the page (the drop handler is off) must not replace the hub page either:
        // an http(s) url goes to the browser, anything else off the hub is refused.
        .on_navigation(move |url| {
            if same_origin(url, &hub_url) {
                return true;
            }
            if !open_in_app(url.as_str()) && matches!(url.scheme(), "http" | "https") {
                open_url(url.as_str());
            }
            false
        })
        // window.open (the globe button, a detail link) opens nothing in a webview by itself: hand an http(s) url to the browser.
        .on_new_window(|url, _| {
            if matches!(url.scheme(), "http" | "https") {
                open_url(url.as_str());
            }
            tauri::webview::NewWindowResponse::Deny
        })
        .build()
        .map_err(|e| e.to_string())?;
    w.set_focus().map_err(|e| e.to_string())
}

#[tauri::command]
fn open_thync(app: AppHandle) -> Result<(), String> {
    show_main(&app)
}

/// The cloud's click on a finished run or a question: the session in its desktop app.
#[tauri::command]
fn open_session(url: String) -> Result<(), String> {
    if is_session_link(&url) && open_in_app(&url) {
        Ok(())
    } else {
        Err("세션 링크가 아니에요".into())
    }
}

/// A macOS notification and a short sound, for a question waiting on me or a long run that just ended.
#[tauri::command]
fn notify(app: AppHandle, title: String, body: String) {
    let _ = app.notification().builder().title(title).body(body).show();
    let _ = Command::new("/usr/bin/afplay")
        .arg("/System/Library/Sounds/Glass.aiff")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn();
}

/// Start the hub in the background, through a login shell so it finds the same python3 and gh as the terminal.
/// ~/.thync/run.sh wins when it exists (it may pick a GitHub account); the hub outlives this app either way.
#[tauri::command]
fn start_hub() -> Result<(), String> {
    let run = state_dir().join("run.sh");
    let mut cmd = Command::new("/bin/zsh");
    if run.exists() {
        cmd.arg("-lc").arg("sh \"$0\"").arg(run);
    } else {
        let log = state_dir().join("server.log");
        cmd.arg("-lc")
            .arg("nohup python3 -u -m thync >> \"$0\" 2>&1 < /dev/null &")
            .arg(log)
            .current_dir(repo_dir());
    }
    cmd.stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map(|_| ())
        .map_err(|e| e.to_string())
}

fn main() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_notification::init())
        .invoke_handler(tauri::generate_handler![status, open_thync, open_session, notify, start_hub])
        .setup(|app| {
            // Lives in the menu bar, not the Dock.
            #[cfg(target_os = "macos")]
            app.set_activation_policy(tauri::ActivationPolicy::Accessory);
            let open = MenuItem::with_id(app, "open", "thync 열기", true, None::<&str>)?;
            let toggle = MenuItem::with_id(app, "toggle", "캐릭터 숨기기 / 보이기", true, None::<&str>)?;
            let appearance = MenuItem::with_id(app, "appearance", "캐릭터 이미지…", true, None::<&str>)?;
            let hub = MenuItem::with_id(app, "hub", "허브 켜기", true, None::<&str>)?;
            let quit = MenuItem::with_id(app, "quit", "종료", true, None::<&str>)?;
            let menu = Menu::with_items(app, &[&open, &toggle, &appearance, &hub, &quit])?;
            TrayIconBuilder::with_id("tray")
                .icon(Image::from_bytes(include_bytes!("../icons/tray.png"))?)
                .icon_as_template(true)
                .tooltip("thync")
                .menu(&menu)
                .show_menu_on_left_click(true)
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "open" => {
                        let _ = show_main(app);
                    }
                    "toggle" => {
                        if let Some(w) = app.get_webview_window("pet") {
                            let _ = if w.is_visible().unwrap_or(true) { w.hide() } else { w.show() };
                        }
                    }
                    "appearance" => {
                        if let Some(w) = app.get_webview_window("pet") {
                            let _ = w.show();
                            let _ = w.set_focus();
                            let _ = app.emit_to("pet", "choose-pet-image", ());
                        }
                    }
                    "hub" => {
                        let _ = start_hub();
                    }
                    "quit" => app.exit(0),
                    _ => {}
                })
                .build(app)?;
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("thync desktop failed to start");
    app.run(|_, event| {
        // Closing the thync window or hiding the cloud keeps the app in the menu bar; only 종료 quits.
        if let RunEvent::ExitRequested { code: None, api, .. } = event {
            api.prevent_exit();
        }
    });
}

#[cfg(test)]
mod tests {
    use super::{is_session_link, port_of, same_origin};
    use serde_json::json;

    #[test]
    fn port_matches_the_hub() {
        assert_eq!(port_of(None), Some(8765));
        assert_eq!(port_of(Some(&json!({}))), Some(8765));
        assert_eq!(port_of(Some(&json!({"port": 8766}))), Some(8766));
        assert_eq!(port_of(Some(&json!({"port": " 8766 "}))), Some(8766));
        assert_eq!(port_of(Some(&json!({"port": 70000}))), None);
        assert_eq!(port_of(Some(&json!({"port": "abc"}))), None);
        assert_eq!(port_of(Some(&json!({"port": [8766]}))), None);
        assert_eq!(port_of(Some(&json!({"port": null}))), None);
        assert_eq!(port_of(Some(&json!([]))), None);
    }

    #[test]
    fn only_the_hub_origin_keeps_the_window() {
        let hub: tauri::Url = "http://127.0.0.1:8765/#t=x".parse().unwrap();
        let on = |u: &str| same_origin(&u.parse().unwrap(), &hub);
        assert!(on("http://127.0.0.1:8765/status.json"));
        assert!(!on("file:///etc/passwd"));
        assert!(!on("https://example.com/"));
        assert!(!on("http://127.0.0.1:9999/"));
    }

    #[test]
    fn only_session_links_open_an_app() {
        assert!(is_session_link("claude://claude.ai/epitaxy/local_5e3ac12e-73cb-42ab-95a3-46b66077e992"));
        assert!(!is_session_link("claude://resume?session=52d04f3e-af3f-4277-b3ee-366ce2e30eeb"));
        assert!(is_session_link("codex://threads/01a1a896-b8b6-7a73-a3b8-0cc8e38e7278"));
        assert!(!is_session_link("claude://claude.ai/epitaxy/local_"));
        assert!(!is_session_link("claude://claude.ai/epitaxy/local_x?q=rm"));
        assert!(!is_session_link("codex://threads/new?prompt=rm"));
        assert!(!is_session_link("claude://code/new?q=hi"));
        assert!(!is_session_link("file:///etc/passwd"));
    }
}
