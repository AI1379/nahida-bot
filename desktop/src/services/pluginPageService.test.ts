import { beforeEach, describe, expect, it, vi } from "vitest";
import { invoke, isTauri } from "@tauri-apps/api/core";

import { defaultGatewayConnectionSettings } from "@/domain/gatewayConnection";
import type { ActiveRemotePluginPage } from "@/plugins/desktopPluginContract";
import {
  fetchDesktopPluginPage,
  parseDesktopPluginServiceRequest,
  sandboxPluginPageDocument,
} from "./pluginPageService";

vi.mock("@tauri-apps/api/core", () => ({
  isTauri: vi.fn(() => false),
  invoke: vi.fn(),
}));

const activePage: ActiveRemotePluginPage = {
  pluginId: "demo.plugin",
  pluginName: "Demo",
  page: {
    id: "settings",
    target: "desktop.main",
    entry: "dist/settings.html",
    title: "Demo settings",
  },
};

describe("desktop plugin page service", () => {
  beforeEach(() => vi.restoreAllMocks());

  it("discards a native page reply after switching plugins", async () => {
    vi.mocked(isTauri).mockReturnValueOnce(true);
    vi.mocked(invoke).mockResolvedValueOnce({
      ok: true,
      payload: {
        plugin_id: activePage.pluginId,
        page_id: activePage.page.id,
        plugin_name: "Demo",
        title: "Demo",
        target: "desktop.main",
        html: "<main>old</main>",
      },
    });
    const controller = new AbortController();
    const pending = fetchDesktopPluginPage(
      defaultGatewayConnectionSettings,
      activePage,
      controller.signal,
    );
    controller.abort();
    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
    expect(invoke).toHaveBeenCalledWith("gateway_node_plugin_page_fetch", {
      payload: { plugin_id: activePage.pluginId, page_id: activePage.page.id },
    });
  });

  it("fetches a declared Desktop page with admin authentication", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        JSON.stringify({
          plugin_id: "demo.plugin",
          plugin_name: "Demo",
          page_id: "settings",
          target: "desktop.main",
          title: "Demo settings",
          html: "<main>hello</main>",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );

    const result = await fetchDesktopPluginPage(
      {
        ...defaultGatewayConnectionSettings,
        adminBearerToken: "admin-secret",
      },
      activePage,
    );

    expect(result.html).toBe("<main>hello</main>");
    expect(fetchMock).toHaveBeenCalledWith(
      "http://127.0.0.1:6185/api/plugins/demo.plugin/pages/settings",
      expect.objectContaining({
        method: "GET",
        headers: expect.any(Headers),
      }),
    );
    const request = fetchMock.mock.calls[0]?.[1] as RequestInit;
    expect((request.headers as Headers).get("Authorization")).toBe(
      "Bearer admin-secret",
    );
  });

  it("rejects a response for another host target", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        JSON.stringify({
          plugin_id: "demo.plugin",
          plugin_name: "Demo",
          page_id: "settings",
          target: "webui.admin",
          title: "Demo settings",
          html: "<main>hello</main>",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );

    await expect(
      fetchDesktopPluginPage(defaultGatewayConnectionSettings, activePage),
    ).rejects.toThrow("different target");
  });

  it("injects a locked-down CSP, theme tokens, bridge, and read-only page context", () => {
    const html = sandboxPluginPageDocument(
      {
        plugin_id: "demo.plugin",
        plugin_name: "Demo",
        page_id: "settings",
        target: "desktop.main",
        title: "Demo settings",
        html: "<head><title>Demo</title></head><body>hello</body>",
      },
      { session: "session-42", theme: "dark" },
    );

    expect(html).toContain("default-src 'none'");
    expect(html).toContain("connect-src 'none'");
    expect(html).toContain("window.__NAHIDA_PLUGIN_CONTEXT__");
    expect(html).toContain("Object.freeze(value)");
    expect(html).toContain("<title>Demo</title>");
    expect(html).toContain("window.nahidaPlugin=Object.freeze");
    expect(html).toContain("nahida.plugin.theme");
    expect(html).toContain('dataset.theme="dark"');
  });

  it("validates bridged plugin service requests and blocks cross-plugin escapes", () => {
    expect(
      parseDesktopPluginServiceRequest(
        {
          type: "nahida.plugin.service.request",
          session: "sess-1",
          id: "req-1",
          service: "items.v1",
          operation: "list",
          arguments: { limit: 10 },
        },
        "sess-1",
      ),
    ).toEqual({
      type: "nahida.plugin.service.request",
      session: "sess-1",
      id: "req-1",
      service: "items.v1",
      operation: "list",
      arguments: { limit: 10 },
    });

    // Wrong session rejected
    expect(
      parseDesktopPluginServiceRequest(
        {
          type: "nahida.plugin.service.request",
          session: "wrong",
          id: "req-1",
          service: "items.v1",
          operation: "list",
          arguments: {},
        },
        "sess-1",
      ),
    ).toBeNull();

    // Colon in service name (attempt to call another plugin's service) rejected
    expect(
      parseDesktopPluginServiceRequest(
        {
          type: "nahida.plugin.service.request",
          session: "sess-1",
          id: "req-1",
          service: "todo:tasks.v1",
          operation: "list",
          arguments: {},
        },
        "sess-1",
      ),
    ).toBeNull();

    // The limit is on UTF-8 bytes, not the number of UTF-16 code units.
    expect(
      parseDesktopPluginServiceRequest(
        {
          type: "nahida.plugin.service.request",
          session: "sess-1",
          id: "req-1",
          service: "items.v1",
          operation: "create",
          arguments: { blob: "字".repeat(24_000) },
        },
        "sess-1",
      ),
    ).toBeNull();
  });
});
