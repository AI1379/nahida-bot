import { invoke, isTauri } from "@tauri-apps/api/core";

import {
  gatewayWsUrlToHttpBase,
  type GatewayConnectionSettings,
} from "@/domain/gatewayConnection";
import type { ActiveRemotePluginPage } from "@/plugins/desktopPluginContract";

export interface PluginPageDocument {
  plugin_id: string;
  plugin_name: string;
  page_id: string;
  target: "webui.admin" | "desktop.main" | "desktop.popup";
  title: string;
  html: string;
}

export interface DesktopPluginServiceRequest {
  type: "nahida.plugin.service.request";
  session: string;
  id: string;
  service: string;
  operation: string;
  arguments: Record<string, unknown>;
}

export interface SandboxPluginPageOptions {
  session?: string;
  theme?: "light" | "dark";
}

const maximumPluginPageBytes = 1024 * 1024;
const maximumBridgePayloadBytes = 65_536;

export async function fetchDesktopPluginPage(
  connection: GatewayConnectionSettings,
  activePage: ActiveRemotePluginPage,
  signal?: AbortSignal,
): Promise<PluginPageDocument> {
  signal?.throwIfAborted();
  if (isTauri()) {
    const response = await invoke<{
      ok: boolean;
      payload?: unknown;
      error?: { message?: string };
    }>("gateway_node_plugin_page_fetch", {
      payload: {
        plugin_id: activePage.pluginId,
        page_id: activePage.page.id,
      },
    });
    // IPC cannot be cancelled. Discard replies for a page already left.
    signal?.throwIfAborted();
    if (!response.ok) {
      throw new Error(response.error?.message || "无法通过节点通道加载插件页面。");
    }
    return validateDesktopPageDocument(response.payload, activePage);
  }

  const httpBase = gatewayWsUrlToHttpBase(connection.gatewayWsUrl);
  if (!httpBase) throw new Error("Gateway URL is not configured.");

  const headers = new Headers({ Accept: "application/json" });
  const bearer = connection.adminBearerToken.trim();
  if (bearer) headers.set("Authorization", `Bearer ${bearer}`);
  const response = await fetch(
    `${httpBase}/api/plugins/${encodeURIComponent(activePage.pluginId)}/pages/${encodeURIComponent(activePage.page.id)}`,
    { method: "GET", headers, signal },
  );
  const payload: unknown = await response.json().catch(() => null);
  signal?.throwIfAborted();
  if (!response.ok) throw new Error(readApiError(payload, response.status));
  return validateDesktopPageDocument(payload, activePage);
}

function validateDesktopPageDocument(
  payload: unknown,
  activePage: ActiveRemotePluginPage,
): PluginPageDocument {
  const document = parsePluginPageDocument(payload);
  if (!document) throw new Error("Gateway returned an invalid plugin page.");
  if (
    document.plugin_id !== activePage.pluginId ||
    document.page_id !== activePage.page.id ||
    document.target !== "desktop.main"
  ) {
    throw new Error("Gateway returned a plugin page for a different target.");
  }
  if (
    new TextEncoder().encode(document.html).byteLength > maximumPluginPageBytes
  ) {
    throw new Error("Plugin page exceeds the 1 MiB limit.");
  }
  return document;
}

export function parseDesktopPluginServiceRequest(
  value: unknown,
  session: string,
): DesktopPluginServiceRequest | null {
  if (!isRecord(value) || !session) return null;
  if (
    value.type !== "nahida.plugin.service.request" ||
    value.session !== session ||
    typeof value.id !== "string" ||
    !/^[\w-]{1,64}$/.test(value.id) ||
    typeof value.service !== "string" ||
    !/^[A-Za-z0-9_.-]{1,64}$/.test(value.service) ||
    typeof value.operation !== "string" ||
    !/^[A-Za-z][A-Za-z0-9_.-]{0,63}$/.test(value.operation) ||
    !isRecord(value.arguments)
  ) {
    return null;
  }
  try {
    const payload = JSON.stringify(value.arguments);
    if (new TextEncoder().encode(payload).byteLength > maximumBridgePayloadBytes) {
      return null;
    }
  } catch {
    return null;
  }
  return {
    type: "nahida.plugin.service.request",
    session,
    id: value.id,
    service: value.service,
    operation: value.operation,
    arguments: value.arguments,
  };
}

function desktopPageThemeStyle(): string {
  return `<style>
    :root{color-scheme:light;--bg:#f4f7f3;--surface:#ffffff;--surface-muted:#edf2ec;--line:#d7e0d6;--text:#17231d;--text-muted:#5c6c62;--accent:#2f7d54;--accent-soft:#e6f5eb;--danger-text:#7d2c36;--danger-bg:#faecef;font-family:Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;}
    :root[data-theme="dark"]{color-scheme:dark;--bg:#111815;--surface:#18221d;--surface-muted:#202d26;--line:#2a3a32;--text:#e7f0ea;--text-muted:#8ea396;--accent:#52b780;--accent-soft:rgb(82 183 128 / 15%);--danger-text:#f3a4ad;--danger-bg:rgb(227 123 135 / 14%);}
    body{margin:0;background:var(--bg);color:var(--text);}
  </style>`;
}

function desktopPageBridgeScript(session: string): string {
  const encoded = JSON.stringify(session).replaceAll("<", "\\u003c");
  return `(()=>{
    const session=${encoded};
    const pending=new Map();
    let seq=0;
    window.addEventListener("message",event=>{
      const msg=event.data;
      if(event.source!==window.parent||!msg||msg.session!==session)return;
      if(msg.type==="nahida.plugin.theme"&&(msg.theme==="light"||msg.theme==="dark")){
        document.documentElement.dataset.theme=msg.theme;
        return;
      }
      if(msg.type!=="nahida.plugin.service.response")return;
      const req=pending.get(msg.id);
      if(!req)return;
      pending.delete(msg.id);clearTimeout(req.timer);
      if(msg.error)req.reject(new Error(msg.error));
      else req.resolve(msg.result);
    });
    window.nahidaPlugin=Object.freeze({
      callService(service,operation,args={}){
        if(pending.size>=8)return Promise.reject(new Error("Too many pending plugin requests"));
        const id=String(++seq);
        return new Promise((resolve,reject)=>{
          const timer=setTimeout(()=>{pending.delete(id);reject(new Error("Plugin service request timed out"));},20000);
          pending.set(id,{resolve,reject,timer});
          window.parent.postMessage({type:"nahida.plugin.service.request",session,id,service,operation,arguments:args},"*");
        });
      }
    });
  })();`;
}

export function sandboxPluginPageDocument(
  page: PluginPageDocument,
  options: SandboxPluginPageOptions = {},
): string {
  const theme = options.theme === "dark" ? "dark" : "light";
  const session = options.session ?? "";
  const context = JSON.stringify({
    version: 1,
    plugin: { id: page.plugin_id, name: page.plugin_name },
    page: { id: page.page_id, target: page.target, title: page.title },
    theme,
  }).replaceAll("<", "\\u003c");
  const encodedTheme = JSON.stringify(theme);
  const bridge = session ? `<script>${desktopPageBridgeScript(session)}<\/script>` : "";
  const head = `
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'none'; font-src data:; media-src data:; object-src 'none'; base-uri 'none'; form-action 'none'">
    <meta name="referrer" content="no-referrer">
    ${desktopPageThemeStyle()}
    <script>(()=>{const value=${context};Object.freeze(value.plugin);Object.freeze(value.page);window.__NAHIDA_PLUGIN_CONTEXT__=Object.freeze(value);document.documentElement.dataset.theme=${encodedTheme};})()<\/script>
    ${bridge}
  `;
  if (/<head(?:\s[^>]*)?>/i.test(page.html)) {
    return page.html.replace(/<head(?:\s[^>]*)?>/i, (match) => `${match}${head}`);
  }
  return `<!doctype html><html><head>${head}</head><body>${page.html}</body></html>`;
}

function parsePluginPageDocument(value: unknown): PluginPageDocument | null {
  if (!isRecord(value)) return null;
  const pluginId = readString(value.plugin_id, 128);
  const pluginName = readString(value.plugin_name, 128);
  const pageId = readString(value.page_id, 64);
  const title = readString(value.title, 128, true);
  const html = typeof value.html === "string" ? value.html : null;
  const target = value.target;
  if (
    !pluginId ||
    !pluginName ||
    !pageId ||
    title === null ||
    html === null ||
    (target !== "webui.admin" &&
      target !== "desktop.main" &&
      target !== "desktop.popup")
  ) {
    return null;
  }
  return {
    plugin_id: pluginId,
    plugin_name: pluginName,
    page_id: pageId,
    target,
    title,
    html,
  };
}

function readApiError(value: unknown, status: number): string {
  if (isRecord(value) && typeof value.detail === "string" && value.detail.trim()) {
    return value.detail.trim();
  }
  return `Plugin page request failed (${status}).`;
}

function readString(
  value: unknown,
  maximum: number,
  allowEmpty = false,
): string | null {
  if (typeof value !== "string" || value.length > maximum) return null;
  const normalized = value.trim();
  return normalized || (allowEmpty ? "" : null);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}
