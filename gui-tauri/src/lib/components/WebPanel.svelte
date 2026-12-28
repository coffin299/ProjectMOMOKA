<script lang="ts">
  import { onMount, untrack } from "svelte";
  import {
    browserExportCookies,
    browserGetUrl,
    browserGoBack,
    browserGoForward,
    browserNavigate,
    browserReload,
    browserSetVisible,
    isTauriShell,
    onBrowserUrl,
    onYoutubeCookieStatus,
    type BrowserBounds,
  } from "$lib/host";

  let { visible }: { visible: boolean } = $props();

  let hostEl: HTMLDivElement | undefined = $state();
  let url = $state("https://www.youtube.com/");
  let status = $state("YouTube かニコニコにログインすると cookie を保存します");
  // 表示同期の再入防止（$effect からは追跡しない）
  let syncing = false;
  // 同じ表示状態の二重 IPC を避ける
  let lastVisible: boolean | null = null;
  let resizeTimer: number | undefined;

  function measureBounds(): BrowserBounds | null {
    if (!hostEl) return null;
    const rect = hostEl.getBoundingClientRect();
    // レイアウト前の 0 サイズは無効扱い（1px WebView 化を防ぐ）
    if (rect.width < 32 || rect.height < 32) return null;
    return {
      x: rect.left,
      y: rect.top,
      width: rect.width,
      height: rect.height,
    };
  }

  function waitFrames(count: number): Promise<void> {
    return new Promise((resolve) => {
      const step = (left: number) => {
        if (left <= 0) {
          resolve();
          return;
        }
        requestAnimationFrame(() => step(left - 1));
      };
      step(count);
    });
  }

  async function syncVisibility() {
    if (!isTauriShell()) {
      status =
        "Web タブは Host GUI（Tauri）内でのみ動作します。startMOMOKA.bat から起動してください。";
      return;
    }
    // 進行中なら重ねない（完了後の再実行は呼び出し側に任せる）
    if (syncing) return;
    syncing = true;
    try {
      if (visible) {
        // タブ切替直後はレイアウト確定前なので 2 フレーム待つ
        await waitFrames(2);
        let bounds = measureBounds();
        // まだ小さい場合はもう一度待つ
        if (!bounds) {
          await waitFrames(2);
          bounds = measureBounds();
        }
        if (!bounds) {
          status = "ブラウザ表示領域を取得できませんでした。ウィンドウを少し動かして再試行してください。";
          return;
        }
        await browserSetVisible(true, bounds);
        lastVisible = true;
        try {
          url = await browserGetUrl();
        } catch {
          /* 未作成直後 */
        }
        if (status.includes("取得できません") || status.includes("失敗")) {
          status = "YouTube かニコニコにログインすると cookie を保存します";
        }
      } else if (lastVisible !== false) {
        // 未作成なら Rust 側は何もしない。bounds を渡すと隠したまま生成してしまう
        await browserSetVisible(false);
        lastVisible = false;
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      status = `ブラウザ表示に失敗: ${msg}`;
    } finally {
      syncing = false;
    }
  }

  function scheduleVisibleSync() {
    if (!visible) return;
    if (resizeTimer !== undefined) window.clearTimeout(resizeTimer);
    resizeTimer = window.setTimeout(() => {
      resizeTimer = undefined;
      void syncVisibility();
    }, 80);
  }

  async function runNav(action: () => Promise<void>) {
    try {
      await action();
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      status = `操作に失敗: ${msg}`;
    }
  }

  async function saveCookies(site: "youtube" | "niconico") {
    try {
      status = site === "niconico" ? "ニコニコ cookie を保存中…" : "YouTube cookie を保存中…";
      await browserExportCookies(site);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      status = `cookie 保存に失敗: ${msg}`;
    }
  }

  $effect(() => {
    // visible / hostEl の変化だけを見る。syncing や status では再実行しない
    void visible;
    void hostEl;
    untrack(() => {
      void syncVisibility();
    });
  });

  onMount(() => {
    let offs: Array<() => void> = [];
    void (async () => {
      offs.push(
        await onYoutubeCookieStatus((data) => {
          if (data?.message) status = data.message;
        })
      );
      offs.push(
        await onBrowserUrl((next) => {
          url = next;
        })
      );
    })();

    const onResize = () => {
      scheduleVisibleSync();
    };
    window.addEventListener("resize", onResize);
    let resizeObserver: ResizeObserver | undefined;
    if (hostEl && typeof ResizeObserver !== "undefined") {
      resizeObserver = new ResizeObserver(() => {
        scheduleVisibleSync();
      });
      resizeObserver.observe(hostEl);
    }

    return () => {
      window.removeEventListener("resize", onResize);
      resizeObserver?.disconnect();
      if (resizeTimer !== undefined) window.clearTimeout(resizeTimer);
      for (const off of offs) off();
      void browserSetVisible(false);
    };
  });
</script>

<section class={`web-panel${visible ? "" : " hidden"}`} aria-hidden={!visible}>
  <div class="log-toolbar">
    <button
      type="button"
      class="tool-btn"
      onclick={() => void runNav(() => browserGoBack())}
    >
      戻る
    </button>
    <button
      type="button"
      class="tool-btn"
      onclick={() => void runNav(() => browserGoForward())}
    >
      進む
    </button>
    <button
      type="button"
      class="tool-btn"
      onclick={() => void runNav(() => browserReload())}
    >
      再読込
    </button>
    <button
      type="button"
      class="tool-btn"
      onclick={() => void runNav(() => browserNavigate("youtube"))}
    >
      YouTube
    </button>
    <button
      type="button"
      class="tool-btn"
      onclick={() => void runNav(() => browserNavigate("niconico"))}
    >
      ニコニコ
    </button>
    <button
      type="button"
      class="tool-btn"
      onclick={() => void saveCookies("youtube")}
    >
      YT cookie 保存
    </button>
    <button
      type="button"
      class="tool-btn"
      onclick={() => void saveCookies("niconico")}
    >
      ニコ cookie 保存
    </button>
    <span class="muted web-url">{url}</span>
    <span class="muted web-status">{status}</span>
  </div>
  <!-- 実ブラウザ面は Rust 子 WebView。ここは位置合わせ用ホスト -->
  <div class="web-view-host" bind:this={hostEl}></div>
</section>
