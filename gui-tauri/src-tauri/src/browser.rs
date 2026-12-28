//! YouTube / ニコニコ埋め込み WebView（メモリ抑制付き）。

use crate::cookies::{self, google_login_host_ok, nico_domain_ok, yt_domain_ok};
use crate::host_api::main_api;
use crate::state::{AppState, YtLogin};
use serde::Deserialize;
use serde_json::json;
use std::path::PathBuf;
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::Duration;
use tauri::webview::PageLoadEvent;
use tauri::{
    AppHandle, Emitter, LogicalPosition, LogicalSize, Manager, WebviewUrl, WebviewWindowBuilder,
};
use url::Url;

const YOUTUBE: &str = "https://www.youtube.com/";
const NICONICO: &str = "https://www.nicovideo.jp/";
/// yt-dlp wiki 推奨: ログイン後に robots.txt へ寄せてから cookie を取る
const YOUTUBE_ROBOTS: &str = "https://www.youtube.com/robots.txt";
const BROWSER_LABEL: &str = "momoka-browser";

/// フロントから渡す表示領域
#[derive(Clone, Debug, Deserialize)]
pub struct BrowserBounds {
    pub x: f64,
    pub y: f64,
    pub width: f64,
    pub height: f64,
}

/// 非表示 cookie 用ブラウザの仮 bounds
const COOKIE_BROWSER_BOUNDS: BrowserBounds = BrowserBounds {
    x: 0.0,
    y: 0.0,
    width: 960.0,
    height: 720.0,
};

/// Cloudflare challenge などログイン確認ホスト
fn login_challenge_ok(domain: &str) -> bool {
    let host = domain.trim_start_matches('.').to_ascii_lowercase();
    host == "challenges.cloudflare.com" || host.ends_with(".challenges.cloudflare.com")
}

/// Web タブで開いてよい URL か。
pub fn is_allowed_web_url(raw: &str) -> bool {
    let Ok(parsed) = Url::parse(raw) else {
        return false;
    };
    // 非表示待機用。YouTube を載せたままにしない
    if raw == "about:blank" {
        return true;
    }
    if parsed.scheme() != "https" {
        return false;
    }
    let Some(host) = parsed.host_str() else {
        return false;
    };
    yt_domain_ok(host)
        || nico_domain_ok(host)
        || google_login_host_ok(host)
        || login_challenge_ok(host)
}

/// 永続プロファイルディレクトリ。
fn browser_data_dir(app: &AppHandle) -> Result<PathBuf, String> {
    let base = app
        .path()
        .app_data_dir()
        .map_err(|e| e.to_string())?;
    let dir = base.join("momoka-browser-profile");
    std::fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    Ok(dir)
}

/// フロントの viewport 相対 bounds を画面論理座標へ変換する。
fn screen_logic_rect(
    app: &AppHandle,
    bounds: &BrowserBounds,
) -> Result<(f64, f64, f64, f64), String> {
    // メインウィンドウが無いと埋め込み位置を計算できない
    let main = app
        .get_webview_window("main")
        .ok_or_else(|| "main_window_missing".to_string())?;
    // DPI スケール（論理↔物理）
    let scale = main.scale_factor().map_err(|e| e.to_string())? as f64;
    // クライアント領域左上（物理ピクセル）
    let inner = main.inner_position().map_err(|e| e.to_string())?;
    // 画面論理座標の原点
    let origin_x = inner.x as f64 / scale;
    let origin_y = inner.y as f64 / scale;
    // ホスト div の矩形を画面座標へ足す
    Ok((
        origin_x + bounds.x,
        origin_y + bounds.y,
        bounds.width.max(64.0),
        bounds.height.max(64.0),
    ))
}

/// 既存ブラウザ窓の位置・サイズ・表示を更新する。
fn apply_browser_bounds(
    app: &AppHandle,
    state: &AppState,
    bounds: &BrowserBounds,
    visible: bool,
) -> Result<(), String> {
    // 作成済み窓が無ければ呼び出し側で新規作成する
    let Some(win) = app.get_webview_window(BROWSER_LABEL) else {
        return Err("browser_webview_missing".into());
    };
    // 画面座標へ変換してから配置する（viewport 相対のままだとズレる）
    let (x, y, w, h) = screen_logic_rect(app, bounds)?;
    let _ = win.set_position(tauri::Position::Logical(LogicalPosition::new(x, y)));
    let _ = win.set_size(tauri::Size::Logical(LogicalSize::new(w, h)));
    if visible {
        // 前面へ出してフォーカスを当てる
        let _ = win.show();
        let _ = win.set_focus();
        state.browser_visible.store(true, Ordering::SeqCst);
    } else {
        let _ = win.hide();
        state.browser_visible.store(false, Ordering::SeqCst);
    }
    Ok(())
}

/// page_load / navigation フックを付ける（埋め込み / ポップアップ共通）。
fn attach_page_hooks<'a, R, M>(
    builder: WebviewWindowBuilder<'a, R, M>,
    app_handle: AppHandle,
    state_arc: Arc<AppState>,
) -> WebviewWindowBuilder<'a, R, M>
where
    R: tauri::Runtime,
    M: Manager<R>,
{
    builder
        .on_navigation(|nav_url| is_allowed_web_url(nav_url.as_str()))
        .on_page_load(move |window, payload| {
            if payload.event() != PageLoadEvent::Finished {
                return;
            }
            let page_url = payload.url().to_string();
            let _ = app_handle.emit("momoka:browser-url", json!({ "url": page_url }));
            // 待機ページでは自動入力も cookie 採取もしない
            if page_url == "about:blank" {
                return;
            }
            // 自動入力
            let login = state_arc.yt_login.lock().clone();
            let script = autofill_script(&login, payload.url().as_str());
            if let Some(script) = script {
                let _ = window.eval(&script);
            }
            // cookie エクスポートを予約
            cookies::schedule_site_export(app_handle.clone(), state_arc.clone(), "youtube");
            cookies::schedule_site_export(app_handle.clone(), state_arc.clone(), "niconico");
        })
}

/// YouTube 初期 URL を WebviewUrl にする。
fn youtube_webview_url() -> Result<WebviewUrl, String> {
    Ok(WebviewUrl::External(
        YOUTUBE
            .parse()
            .map_err(|e: url::ParseError| e.to_string())?,
    ))
}

/// 子 WebView を用意する（未作成なら作成、作成済みなら bounds 更新）。
pub fn ensure_browser(
    app: &AppHandle,
    state: &AppState,
    bounds: &BrowserBounds,
    visible: bool,
) -> Result<(), String> {
    // 既存窓があれば位置だけ合わせる
    if app.get_webview_window(BROWSER_LABEL).is_some() {
        return apply_browser_bounds(app, state, bounds, visible);
    }

    let data_dir = browser_data_dir(app)?;
    let (x, y, w, h) = screen_logic_rect(app, bounds)?;
    let app_handle = app.clone();
    let state_arc = app.state::<Arc<AppState>>().inner().clone();

    // まずメイン所有の埋め込み風ウィンドウを試す
    let Some(main) = app.get_webview_window("main") else {
        return ensure_browser_popup(app, state, visible, data_dir);
    };
    let builder = WebviewWindowBuilder::new(app, BROWSER_LABEL, youtube_webview_url()?)
        .title("MOMOKA Web")
        .position(x, y)
        .inner_size(w, h)
        .decorations(false)
        .resizable(false)
        .skip_taskbar(true)
        .visible(visible)
        .data_directory(data_dir.clone());
    let builder = match builder.parent(&main) {
        Ok(b) => b,
        Err(err) => {
            eprintln!("browser parent attach failed: {err}");
            return ensure_browser_popup(app, state, visible, data_dir);
        }
    };
    let builder = attach_page_hooks(builder, app_handle, state_arc);
    match builder.build() {
        Ok(win) => {
            if !visible {
                let _ = win.hide();
            } else {
                let _ = win.set_focus();
            }
            state.browser_ready.store(true, Ordering::SeqCst);
            state.browser_visible.store(visible, Ordering::SeqCst);
            let _ = app.emit(
                "momoka:youtube-cookie-status",
                json!({
                    "ok": true,
                    "message": "埋め込みブラウザを表示しました。YouTube にログインしてください。"
                }),
            );
            Ok(())
        }
        Err(err) => {
            // Windows では作成失敗があるので独立窓へフォールバック
            eprintln!("embedded browser build failed: {err}");
            ensure_browser_popup(app, state, visible, data_dir)
        }
    }
}

/// 埋め込み失敗時の独立ログイン窓（必ず見える／タスクバーあり）。
fn ensure_browser_popup(
    app: &AppHandle,
    state: &AppState,
    visible: bool,
    data_dir: PathBuf,
) -> Result<(), String> {
    // 既に別経路で作られていれば再利用
    if let Some(win) = app.get_webview_window(BROWSER_LABEL) {
        if visible {
            let _ = win.show();
            let _ = win.set_focus();
        }
        state.browser_ready.store(true, Ordering::SeqCst);
        state.browser_visible.store(visible, Ordering::SeqCst);
        return Ok(());
    }
    let app_handle = app.clone();
    let state_arc = app.state::<Arc<AppState>>().inner().clone();
    let builder = WebviewWindowBuilder::new(app, BROWSER_LABEL, youtube_webview_url()?)
        .title("MOMOKA Web - YouTube / ニコニコ ログイン")
        .inner_size(1100.0, 760.0)
        .center()
        .decorations(true)
        .resizable(true)
        .skip_taskbar(false)
        .visible(visible)
        .data_directory(data_dir);
    let builder = attach_page_hooks(builder, app_handle, state_arc);
    let win = builder.build().map_err(|e| format!("browser_popup_build: {e}"))?;
    if !visible {
        let _ = win.hide();
    } else {
        let _ = win.set_focus();
    }
    state.browser_ready.store(true, Ordering::SeqCst);
    state.browser_visible.store(visible, Ordering::SeqCst);
    let _ = app.emit(
        "momoka:youtube-cookie-status",
        json!({
            "ok": true,
            "message": "別ウィンドウでブラウザを開きました。ログイン後に「YT cookie 保存」を押してください。"
        }),
    );
    Ok(())
}

/// 表示 / 非表示を切り替える（非表示時は hide でメモリ抑制）。
pub fn set_browser_visible(
    app: &AppHandle,
    state: &AppState,
    visible: bool,
    bounds: Option<BrowserBounds>,
) -> Result<(), String> {
    if visible {
        let bounds = bounds.ok_or_else(|| "bounds_required".to_string())?;
        ensure_browser(app, state, &bounds, true)?;
        // 採取後の about:blank から Web タブを開いたら YouTube に戻す
        if let Some(win) = app.get_webview_window(BROWSER_LABEL) {
            if let Ok(current) = win.url() {
                if current.as_str() == "about:blank" {
                    if let Ok(parsed) = YOUTUBE.parse::<Url>() {
                        let _ = win.navigate(parsed);
                    }
                }
            }
        }
    } else if let Some(win) = app.get_webview_window(BROWSER_LABEL) {
        let _ = win.hide();
        state.browser_visible.store(false, Ordering::SeqCst);
        // YouTube を載せたまま隠すと WebView2 がメイン窓ごと固まりやすい
        idle_browser_if_hidden(app, state);
    }
    // 非表示かつ未作成なら生成しない（Overview 表示中の常駐 YouTube を防ぐ）
    Ok(())
}

/// 非表示中は about:blank へ寄せて YouTube の常駐を止める。
pub fn idle_browser_if_hidden(app: &AppHandle, state: &AppState) {
    if state.browser_visible.load(Ordering::SeqCst) {
        return;
    }
    let Some(win) = app.get_webview_window(BROWSER_LABEL) else {
        return;
    };
    if let Ok(current) = win.url() {
        if current.as_str() == "about:blank" {
            return;
        }
    }
    if let Ok(parsed) = "about:blank".parse::<Url>() {
        let _ = win.navigate(parsed);
    }
}

/// ブラウザ操作。
pub fn browser_navigate(app: &AppHandle, target: &str) -> Result<(), String> {
    let url = match target {
        "youtube" => YOUTUBE.to_string(),
        "niconico" => NICONICO.to_string(),
        other if is_allowed_web_url(other) => other.to_string(),
        _ => return Err("url_not_allowed".into()),
    };
    let win = app
        .get_webview_window(BROWSER_LABEL)
        .ok_or_else(|| "browser_webview_missing".to_string())?;
    let parsed: Url = url.parse().map_err(|e: url::ParseError| e.to_string())?;
    win.navigate(parsed).map_err(|e| e.to_string())
}

pub fn browser_reload(app: &AppHandle) -> Result<(), String> {
    let win = app
        .get_webview_window(BROWSER_LABEL)
        .ok_or_else(|| "browser_webview_missing".to_string())?;
    // 簡易 reload
    let url = win.url().map_err(|e| e.to_string())?;
    win.navigate(url).map_err(|e| e.to_string())
}

pub fn browser_eval_nav(app: &AppHandle, kind: &str) -> Result<(), String> {
    let win = app
        .get_webview_window(BROWSER_LABEL)
        .ok_or_else(|| "browser_webview_missing".to_string())?;
    let script = match kind {
        "back" => "history.back();",
        "forward" => "history.forward();",
        _ => return Err("unknown_nav".into()),
    };
    win.eval(script).map_err(|e| e.to_string())
}

pub fn browser_current_url(app: &AppHandle) -> Result<String, String> {
    let win = app
        .get_webview_window(BROWSER_LABEL)
        .ok_or_else(|| "browser_webview_missing".to_string())?;
    win.url()
        .map(|u| u.to_string())
        .map_err(|e| e.to_string())
}

/// /youtube-browser-login から設定を読む。
pub async fn load_yt_login(state: &AppState) {
    match main_api(
        &state.client,
        &state.cfg,
        "GET",
        "/youtube-browser-login",
        None,
    )
    .await
    {
        Ok(res) if res.ok => {
            let email = res
                .data
                .get("email")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let password = res
                .data
                .get("password")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let reload_minutes = res
                .data
                .get("reload_minutes")
                .and_then(|v| v.as_u64())
                .unwrap_or(60)
                .max(15);
            let niconico_email = res
                .data
                .get("niconico_email")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let niconico_password = res
                .data
                .get("niconico_password")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            *state.yt_login.lock() = YtLogin {
                email,
                password,
                reload_minutes,
                niconico_email,
                niconico_password,
            };
        }
        Ok(_) => eprintln!("YouTube login config unavailable: bad status"),
        Err(err) => eprintln!("YouTube login config unavailable: {err}"),
    }
}

/// cookie 採取用にブラウザ WebView を（未作成なら非表示で）用意する。
pub fn ensure_cookie_browser(app: &AppHandle, state: &AppState) -> Result<(), String> {
    // 既存ならそのまま使う（表示状態は変えない）
    if app.get_webview_window(BROWSER_LABEL).is_some() {
        state.browser_ready.store(true, Ordering::SeqCst);
        return Ok(());
    }
    // Web タブ未使用でもプロファイルから定期採取できるよう隠して作成する
    ensure_browser(app, state, &COOKIE_BROWSER_BOUNDS, false)
}

/// yt-dlp 推奨どおり robots.txt へ寄せてから cookie を Host API へ送る。
pub async fn harvest_cookies_now(
    app: &AppHandle,
    state: &Arc<AppState>,
    quiet_if_logged_out: bool,
) {
    // 設定を最新化（間隔変更をループへ反映する入口でも使う）
    load_yt_login(state).await;
    // ブラウザが無ければ非表示で起こす
    if let Err(err) = ensure_cookie_browser(app, state) {
        eprintln!("cookie browser ensure failed: {err}");
        let _ = app.emit(
            "momoka:youtube-cookie-status",
            json!({
                "ok": false,
                "message": format!("cookie 用ブラウザを起動できません: {err}")
            }),
        );
        return;
    }
    let visible = state.browser_visible.load(Ordering::SeqCst);
    // ユーザーが Web タブ操作中なら URL を奪わず、いまのセッションから送る
    if !visible {
        if let Some(win) = app.get_webview_window(BROWSER_LABEL) {
            // robots.txt は JS が少なくセッション回転を抑えやすい（yt-dlp wiki）
            if let Ok(parsed) = YOUTUBE_ROBOTS.parse::<Url>() {
                let _ = win.navigate(parsed);
            }
            // page_load → schedule_site_export を待つ
            tokio::time::sleep(Duration::from_secs(4)).await;
        }
    }
    let _ = app.emit("momoka:youtube-reload", ());
    // 明示 export（page_load と二重でも debounce 世代で後勝ち）
    if let Err(err) =
        cookies::export_site_cookies(app, state, "youtube", quiet_if_logged_out).await
    {
        eprintln!("periodic youtube cookie export failed: {err}");
    }
    if let Err(err) =
        cookies::export_site_cookies(app, state, "niconico", quiet_if_logged_out).await
    {
        eprintln!("periodic niconico cookie export failed: {err}");
    }
    // Web タブ非表示なら YouTube を下ろす（メイン GUI の WebView2 ハング防止）
    idle_browser_if_hidden(app, state);
    if !quiet_if_logged_out {
        let _ = app.emit(
            "momoka:youtube-cookie-status",
            json!({
                "ok": true,
                "message": "定期 cookie 採取を実行しました（未ログイン時は保存されません）"
            }),
        );
    }
}

/// 定期 cookie 採取ループ（music.youtube_account.reload_minutes）。
pub fn start_yt_reload_loop(app: AppHandle, state: Arc<AppState>) {
    tauri::async_runtime::spawn(async move {
        loop {
            // 毎回設定を読み、下限 15 分を守る
            let minutes = state.yt_login.lock().reload_minutes.max(15);
            tokio::time::sleep(Duration::from_secs(minutes * 60)).await;
            // robots.txt 経由で採取（表示中は URL 維持）
            harvest_cookies_now(&app, &state, true).await;
        }
    });
}

/// 起動時キャッシュクリア（メインウィンドウ）。
pub fn clear_main_cache(app: &AppHandle) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.eval(
            r#"try {
              if (window.caches) {
                caches.keys().then(keys => keys.forEach(k => caches.delete(k)));
              }
            } catch (e) {}"#,
        );
    }
}

fn autofill_script(login: &YtLogin, url: &str) -> Option<String> {
    if url.contains("account.nicovideo.jp") {
        if login.niconico_email.is_empty() || login.niconico_password.is_empty() {
            return None;
        }
        let email = serde_json::to_string(&login.niconico_email).ok()?;
        let password = serde_json::to_string(&login.niconico_password).ok()?;
        return Some(format!(
            r##"(() => {{
    if (window.__momokaNicoWatch) return "watching";
    window.__momokaNicoWatch = 1;
    const setValue = (el, value) => {{
      const proto = HTMLInputElement.prototype;
      const desc = Object.getOwnPropertyDescriptor(proto, "value");
      if (el._valueTracker) el._valueTracker.setValue("");
      if (desc && desc.set) desc.set.call(el, value);
      else el.value = value;
      el.dispatchEvent(new Event("input", {{ bubbles: true }}));
      el.dispatchEvent(new Event("change", {{ bubbles: true }}));
    }};
    const tryFill = () => {{
      const mail = document.querySelector('input[name="mailOrTel"], input[autocomplete="username"]');
      const pass = document.querySelector('input[name="password"], input[autocomplete="current-password"]');
      if (!mail || !pass) return false;
      if (!pass.dataset.momokaFilled) {{
        pass.dataset.momokaFilled = "1";
        setValue(mail, {email});
        setValue(pass, {password});
      }}
      const form = pass.closest("form");
      const button = form && form.querySelector('button[type="submit"]');
      if (!button || button.disabled || button.dataset.momokaClicked) return false;
      button.dataset.momokaClicked = "1";
      button.click();
      return true;
    }};
    if (tryFill()) return "submit";
    const obs = new MutationObserver(() => {{
      if (tryFill()) obs.disconnect();
    }});
    obs.observe(document.documentElement, {{
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["disabled"],
    }});
    setTimeout(() => obs.disconnect(), 20000);
    return "wait";
  }})()"##
        ));
    }
    if !url.contains("accounts.google.com") {
        return None;
    }
    if login.email.is_empty() || login.password.is_empty() {
        return None;
    }
    let email = serde_json::to_string(&login.email).ok()?;
    let password = serde_json::to_string(&login.password).ok()?;
    Some(format!(
        r##"(() => {{
    const setValue = (el, value) => {{
      const proto = Object.getPrototypeOf(el);
      const desc = Object.getOwnPropertyDescriptor(proto, "value");
      if (desc && desc.set) desc.set.call(el, value);
      else el.value = value;
      el.dispatchEvent(new Event("input", {{ bubbles: true }}));
      el.dispatchEvent(new Event("change", {{ bubbles: true }}));
    }};
    const emailBox = document.querySelector("#identifierId");
    if (emailBox && !emailBox.dataset.momokaFilled) {{
      emailBox.dataset.momokaFilled = "1";
      setValue(emailBox, {email});
      const next = document.querySelector("#identifierNext button, #identifierNext");
      if (next) next.click();
      return "email";
    }}
    const pass = document.querySelector('input[name="Passwd"]');
    if (pass && !pass.dataset.momokaFilled) {{
      pass.dataset.momokaFilled = "1";
      setValue(pass, {password});
      const next = document.querySelector("#passwordNext button, #passwordNext");
      if (next) next.click();
      return "password";
    }}
    return "none";
  }})()"##
    ))
}
