<script lang="ts">
  import type { HealthItem } from "$lib/stores/status";

  let {
    items,
  }: {
    items: HealthItem[];
  } = $props();

  let copyLabel = $state("");

  function statusClass(status: string): string {
    if (status === "ok") return "ok";
    if (status === "disabled") return "muted";
    return "bad";
  }

  function statusText(item: HealthItem): string {
    if (item.status === "disabled") return "disabled";
    if (item.http_status != null) return `${item.status} · HTTP ${item.http_status}`;
    if (!item.running) return "down · HTTP unavailable";
    return item.status;
  }

  async function copyUrl(url: string): Promise<void> {
    try {
      await navigator.clipboard.writeText(url);
      copyLabel = "copied";
    } catch {
      copyLabel = "copy failed";
    }
    window.setTimeout(() => {
      copyLabel = "";
    }, 1500);
  }
</script>

<div class="status-grid">
  {#if items.length === 0}
    <section class="card">
      <h3>Health</h3>
      <div class="card-body muted">No bot health data yet</div>
    </section>
  {:else}
    {#each items as item (item.bot_id)}
      <section class="card">
        <h3>
          <span class={item.bot_id === "arona" ? "tag-arona" : item.bot_id === "malkuth" ? "tag-malkuth" : "tag-plana"}>
            {item.service}
          </span>
          <strong class={statusClass(item.status)}>{statusText(item)}</strong>
        </h3>
        <div class="card-body">
          <div class="row">
            <div class="muted">Monitor URL</div>
            {#if item.public_url}
              <div class="url-line">
                <code>{item.public_url}</code>
                <button type="button" class="tool-btn" onclick={() => copyUrl(item.public_url || "")}>
                  Copy
                </button>
              </div>
            {:else}
              <div class="muted">
                Set health_check.public_host in configs/health_check_config.yaml
              </div>
            {/if}
          </div>
          <div class="row">
            <div class="muted">Local URL</div>
            <div class="url-line">
              <code>{item.local_url}</code>
              <button type="button" class="tool-btn" onclick={() => copyUrl(item.local_url)}>
                Copy
              </button>
            </div>
          </div>
          <div class="row muted">
            port {item.port} · server {item.running ? "listening" : "stopped"} · enabled
            {item.enabled ? "yes" : "no"}
          </div>
        </div>
      </section>
    {/each}
  {/if}
  {#if copyLabel}
    <div class="copy-toast">{copyLabel}</div>
  {/if}
</div>

<style>
  .status-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    gap: 10px;
    padding: 10px;
    height: 100%;
    min-height: 0;
    position: relative;
  }
  h3 {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
  }
  .ok {
    color: var(--success);
  }
  .bad {
    color: var(--danger);
  }
  .url-line {
    display: flex;
    align-items: center;
    gap: 8px;
    margin-top: 4px;
  }
  code {
    flex: 1;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    color: var(--text-normal);
  }
  .copy-toast {
    position: absolute;
    right: 16px;
    bottom: 16px;
    background: var(--bg-secondary);
    border: 1px solid #1a1b1e;
    border-radius: 4px;
    padding: 6px 10px;
    font-size: 12px;
  }
</style>
