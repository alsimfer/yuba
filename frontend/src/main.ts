import "./styles.css";
import { YubaApp } from "./app";
import type { YubaGraphPayload } from "./types";

declare global {
  interface Window {
    __YUBA_DATA__?: YubaGraphPayload | null;
    __YUBA_MODE__?: "static" | "server";
    /** Set by the hub: `/api/d/<slug>` and the page listing all infras. */
    __YUBA_API_BASE__?: string;
    __YUBA_HUB_URL__?: string | null;
  }
}

async function boot(): Promise<void> {
  const root = document.getElementById("app");
  if (!root) return;

  let payload = window.__YUBA_DATA__ ?? null;
  const mode = window.__YUBA_MODE__ ?? "static";

  const apiBase = window.__YUBA_API_BASE__ ?? "/api";

  if (!payload && mode === "server") {
    const resp = await fetch(`${apiBase}/graph`);
    payload = (await resp.json()) as YubaGraphPayload;
  }

  if (!payload) {
    root.innerHTML = `<div style="padding:32px;font-family:sans-serif;color:var(--muted)">No Yuba graph data embedded. Generate a diagram with <code>yuba diagram &lt;dir&gt;</code> or run <code>yuba serve &lt;dir&gt;</code>.</div>`;
    return;
  }

  new YubaApp(root, payload, mode, { apiBase, hubUrl: window.__YUBA_HUB_URL__ ?? null });
}

void boot();
