import { useReadingNotifications } from "@/runtime/readingNotificationController";
import {
  computed,
  nextTick,
  onBeforeUnmount,
  onMounted,
  ref,
  watch,
  type Ref,
} from "vue";
import type { UnlistenFn } from "@tauri-apps/api/event";
import { getCurrentWindow } from "@tauri-apps/api/window";
import { invoke, isTauri } from "@tauri-apps/api/core";

import {
  desktopWindowDefaults,
  motionPlaybackTimingDefaults,
  presentationTimingDefaults,
} from "@/config/desktopRuntimeDefaults";
import type {
  DesktopRuntimeSnapshot,
  PetWindowCommand,
} from "@/domain/desktopWindowProtocol";
import { petRuntimeNeedsEmerge } from "@/domain/petRuntimeMachine";
import type { DesktopEvent } from "@/domain/runtime";
import { isGatewayConnectionConfigured } from "@/domain/gatewayConnection";
import { createBuiltinDesktopPlugins } from "@/plugins/builtin";
import { POMODORO_PLUGIN_ID } from "@/plugins/builtin/pomodoro/manifest";
import type { PomodoroDesktopPluginRuntime } from "@/plugins/builtin/pomodoro/runtime";
import { DesktopPluginHost } from "@/plugins/desktopPluginHost";
import { broadcastNotificationQuiet } from "@/runtime/useNotificationQuiet";
import type {
  AudioPlaybackAdapter,
  AudioPlaybackRequest,
} from "@/services/audioPlaybackAdapter";
import { isAudioPlaybackAborted } from "@/services/audioPlaybackAdapter";
import { AudioPlaybackAbortedError } from "@/services/audioPlaybackAdapter";
import { segmentMotionSync, waitForSegmentStart } from "@/services/segmentMotionSync";
import {
  listenForPetCommands,
  publishLipSyncEnergy,
  publishPluginSurfaces,
  publishRuntimeSnapshot,
} from "@/services/desktopWindowBridge";
import { GatewayAudioAdapter } from "@/services/gatewayAudioAdapter";
import {
  completeGatewayPairing,
  pairDevice,
  type PairDeviceResult,
  type PairingCompleteResult,
} from "@/services/gatewayPairing";
import { addPairedActorToRemoteControlPolicy } from "@/services/remoteControlPolicy";
import { SpeechPlaybackCoordinator } from "@/services/speechPlaybackCoordinator";
import { SystemSpeechAdapter } from "@/services/systemSpeechAdapter";
import {
  createDesktopEventSource,
  type DesktopEventSource,
  type DesktopEventSourceOptions,
  type MessageSubmitResult,
} from "@/runtime/desktopEventSource";
import type { useDesktopStore } from "@/stores/desktop";

type DesktopStore = ReturnType<typeof useDesktopStore>;

export interface DesktopRuntimeActions {
  connectMockBackend(): void;
  disconnectMockBackend(): void;
  connectGateway(): void;
  disconnectGateway(): void;
  reconnectGateway(): void;
  exchangePairingToken(token: string): Promise<PairingCompleteResult>;
  pairDevice(
    adminBearerToken?: string,
    actorAccountKey?: string,
  ): Promise<PairDeviceResult>;
  submitUserMessage(text: string): Promise<MessageSubmitResult>;
  submitMockLlmResult(rawOutput: string): void;
  desktopPlugins: DesktopPluginHost;
  lipSyncEnergy: Readonly<Ref<number | null>>;
}

function clearTimer(timer: ReturnType<typeof setTimeout> | null) {
  if (timer !== null) clearTimeout(timer);
}

export function useDesktopRuntimeController(
  store: DesktopStore,
  initialEventSource?: DesktopEventSource,
): DesktopRuntimeActions {
  // High-frequency plugin surfaces (e.g. 1s Pomodoro countdown ticks) travel on
  // a dedicated lightweight event channel instead of re-serializing the whole
  // runtime snapshot, conversation history, and config on every tick.
  const runtimeSnapshot = computed<DesktopRuntimeSnapshot>(() => ({
    readingBubble: store.readingBubble,
    readingInbox: store.readingInbox,
    connected: store.connected,
    sessionId: store.sessionId,
    activePlan: store.activePlan,
    activePresentation: store.activePresentation,
    petRuntime: store.petRuntime,
    localConfig: store.localConfig,
    localConfigVersion: store.localConfigVersion,
    expressionMapVersion: store.expressionMapVersion,
    motionMapVersion: store.motionMapVersion,
    turns: store.turns,
    activeMotionFeedbackPlaybackId: store.activeMotionFeedbackPlaybackId,
  }));

  const fullRuntimeSnapshot = (): DesktopRuntimeSnapshot => ({
    ...runtimeSnapshot.value,
    pluginSurfaces: store.pluginSurfaces,
    pluginSurfaceRevision: store.pluginSurfaceRevision,
  });

  const receiveReadingNotification = useReadingNotifications(store);
  const lipSyncEnergy = ref<number | null>(null);

  let transitionTimer: ReturnType<typeof setTimeout> | null = null;
  let autoRetreatTimer: ReturnType<typeof setTimeout> | null = null;
  let subtitleLingerTimer: ReturnType<typeof setTimeout> | null = null;
  let expressionResetTimer: ReturnType<typeof setTimeout> | null = null;
  let unlistenPetCommands: UnlistenFn | null = null;

  function clearPresentationRecoveryTimers() {
    clearTimer(subtitleLingerTimer);
    clearTimer(expressionResetTimer);
    subtitleLingerTimer = null;
    expressionResetTimer = null;
  }

  function schedulePresentationRecovery() {
    clearPresentationRecoveryTimers();
    const { bubbleText, emotion, expressionKey } = store.petRuntime;
    subtitleLingerTimer = setTimeout(() => {
      subtitleLingerTimer = null;
      if (store.petRuntime.bubbleText === bubbleText) store.clearLingeringSubtitle();
    }, presentationTimingDefaults.subtitleLingerMs);
    expressionResetTimer = setTimeout(() => {
      expressionResetTimer = null;
      if (store.petRuntime.emotion === emotion && store.petRuntime.expressionKey === expressionKey) {
        store.resetIdleExpression();
      }
    }, presentationTimingDefaults.expressionResetDelayMs);
  }
  // `eventSource` is the live source the controller is currently bound to.
  // It starts as the injected one (legacy path) or whatever the persisted
  // connection mode requires, and gets swapped whenever the user changes
  // the mode and reconnects.
  let eventSource: DesktopEventSource | null =
    initialEventSource ?? createDesktopEventSource(store.gatewayConnection);

  const systemSpeechAdapter = new SystemSpeechAdapter(
    undefined,
    undefined,
    () => store.localConfig.ttsSettings,
  );

  const gatewayTtsAdapter = new GatewayAudioAdapter(
    () => store.gatewayConnection.adminBearerToken,
    () => store.localConfig.ttsSettings,
    () => store.gatewayConnection.gatewayWsUrl,
    (energy) => {
      lipSyncEnergy.value = energy;
      void publishLipSyncEnergy(energy);
    },
  );

  const speechPlaybackAdapter: AudioPlaybackAdapter = {
    isAvailable(): boolean {
      const source = store.gatewayConnection.ttsSource;
      if (source === "system") return systemSpeechAdapter.isAvailable();
      return gatewayTtsAdapter.isAvailable() || systemSpeechAdapter.isAvailable();
    },
    async play(request: AudioPlaybackRequest, signal: AbortSignal): Promise<void> {
      const handle = await this.fetch(request, signal);
      await handle.play(signal);
    },
    async fetch(request: AudioPlaybackRequest, signal: AbortSignal) {
      const source = store.gatewayConnection.ttsSource;
      if (source === "system") {
        return systemSpeechAdapter.fetch(request, signal);
      }
      if (source === "gateway") {
        return gatewayTtsAdapter.fetch(request, signal);
      }
      if (gatewayTtsAdapter.isAvailable()) {
        try {
          return await gatewayTtsAdapter.fetch(request, signal);
        } catch (error) {
          if (isAudioPlaybackAborted(error)) throw error;
          return systemSpeechAdapter.fetch(request, signal);
        }
      }
      return systemSpeechAdapter.fetch(request, signal);
    },
    stop(): void {
      systemSpeechAdapter.stop();
      gatewayTtsAdapter.stop();
    },
  };

  const speechPlayback = new SpeechPlaybackCoordinator(
    speechPlaybackAdapter,
    {
      onPresentationStart(presentation) {
        clearPresentationRecoveryTimers();
        store.startPresentation(presentation);
      },
      async onSegmentStart(presentation, index, _segment, mode, durationMs, signal) {
        if (signal.aborted) throw new AudioPlaybackAbortedError();
        if (store.activePresentation?.id !== presentation.id) return;
        clearPresentationRecoveryTimers();
        store.setSegment(index, mode === "audio", durationMs);
        store.markPresentationTurn(presentation.id, "playing");
        const requestId = crypto.randomUUID();
        store.syncPetRuntime({ segmentPlayback: { requestId, phase: "preparing" } });
        const ready = isTauri() || segmentMotionSync.hasSurface
          ? segmentMotionSync.wait(requestId, signal).catch(() => false)
          : Promise.resolve(false);
        await publishRuntimeSnapshot(runtimeSnapshot.value).catch(
          () => undefined,
        );
        await nextTick();
        await ready;
        if (signal.aborted) throw new AudioPlaybackAbortedError();
        const startedAtMs = Date.now() + motionPlaybackTimingDefaults.startLeadMs;
        store.syncPetRuntime({ segmentPlayback: { requestId, phase: "playing", startedAtMs } });
        await publishRuntimeSnapshot(runtimeSnapshot.value).catch(() => undefined);
        await nextTick();
        await waitForSegmentStart(startedAtMs, signal);
      },
      onSegmentFallback(presentation, index) {
        if (store.activePresentation?.id !== presentation.id) return;
        store.setSegment(index, false);
      },
      onPresentationComplete(presentation) {
        if (store.activePresentation?.id !== presentation.id) return;
        lipSyncEnergy.value = 0;
        store.markPresentationTurn(presentation.id, "completed");
        store.finishPresentation({ lingerSubtitle: true });
        schedulePresentationRecovery();
      },
      onPresentationInterrupted(presentation) {
        lipSyncEnergy.value = 0;
        clearPresentationRecoveryTimers();
        store.markPresentationTurn(presentation.id, "completed");
        if (store.activePresentation?.id === presentation.id) {
          store.finishPresentation();
        }
      },
      onPresentationError(presentation, error) {
        lipSyncEnergy.value = 0;
        clearPresentationRecoveryTimers();
        store.markPresentationTurn(
          presentation.id,
          "failed",
          `Playback failed: ${error instanceof Error ? error.message : String(error)}`,
        );
        if (store.activePresentation?.id === presentation.id) {
          store.finishPresentation();
        }
      },
    },
  );

  const desktopPlugins = new DesktopPluginHost({
    emitEvent: (event) => store.applyDesktopEvent(event),
    upsertSurface: (surface) => store.upsertLocalPluginSurface(surface),
    removeSurface: (ownerPluginId, surfaceId) =>
      store.removeLocalPluginSurface(ownerPluginId, surfaceId),
  });
  desktopPlugins.activateAll(
    createBuiltinDesktopPlugins({
      getPluginSettings: (pluginId) => store.desktopPluginSettings[pluginId],
      updatePluginSettings: (pluginId, settings) =>
        store.updateDesktopPluginSettings(pluginId, settings),
      getGatewayConnection: () => store.gatewayConnection,
    }),
  );

  function clearPetStateTimers() {
    clearTimer(transitionTimer);
    clearTimer(autoRetreatTimer);
    transitionTimer = null;
    autoRetreatTimer = null;
  }

  async function openMainWindow() {
    try {
      const appWindow = getCurrentWindow();
      await appWindow.unminimize();
      await appWindow.show();
      await appWindow.setFocus();
    } catch {
      // Browser dev mode has no native windows to manage.
    }
  }

  function startEventSource(
    source: DesktopEventSource | null,
    options?: DesktopEventSourceOptions,
  ) {
    if (!source) return;
    source.start(handleDesktopEvent, options);
  }

  function handleDesktopEvent(event: DesktopEvent): unknown {
    if (event.type === "plugin.runtime.sync") {
      return desktopPlugins.reconcile(event.snapshot);
    }
    if (event.type === "capability.invoked") {
      if (event.capability === "desktop.notification.deliver") {
        return receiveReadingNotification(event.arguments);
      }

      const pluginResult = desktopPlugins.executeCapability(
        event.capability,
        event.arguments,
      );
      if (pluginResult) return pluginResult;
    }
    return store.applyDesktopEvent(event);
  }

  function stopEventSource() {
    eventSource?.stop();
  }

  function swapEventSource(next: DesktopEventSource) {
    if (eventSource === next) return;
    stopEventSource();
    eventSource = next;
  }

  function connectMockBackend() {
    store.updateGatewayConnection({ mode: "mock" });
    store.setGatewayConnectionStatus("disconnected");
    store.setGatewayConnectionError(null);
    swapEventSource(createDesktopEventSource(store.gatewayConnection));
    startEventSource(eventSource);
  }

  function disconnectMockBackend() {
    stopEventSource();
    speechPlayback.stop();
    store.clearPresentations();
    store.clearPendingAfterEmerge();
  }

  function connectGateway() {
    const settings = store.gatewayConnection;
    if (settings.mode !== "gateway") {
      store.updateGatewayConnection({ mode: "gateway" });
    }
    swapEventSource(createDesktopEventSource(store.gatewayConnection));
    store.setGatewayConnectionError(null);
    store.setGatewayConnectionStatus("connecting");
    startEventSource(eventSource, { connection: store.gatewayConnection });
  }

  function disconnectGateway() {
    stopEventSource();
    store.setGatewayConnectionStatus("disconnected");
    speechPlayback.stop();
    store.clearPresentations();
    store.clearPendingAfterEmerge();
  }

  function reconnectGateway() {
    stopEventSource();
    swapEventSource(createDesktopEventSource(store.gatewayConnection));
    store.setGatewayConnectionError(null);
    store.setGatewayConnectionStatus("connecting");
    startEventSource(eventSource, { connection: store.gatewayConnection });
  }

  async function exchangePairingToken(token: string): Promise<PairingCompleteResult> {
    const trimmed = token.trim();
    if (!trimmed) {
      const result: PairingCompleteResult = {
        ok: false,
        error: "Pairing token is empty.",
      };
      if (!result.ok) {
        store.setGatewayPairingState({
          status: "error",
          message: result.error,
        });
      }
      return result;
    }

    store.setGatewayPairingState({ status: "exchanging" });
    const result = await completeGatewayPairing(
      store.gatewayConnection.gatewayWsUrl,
      trimmed,
    );
    if (result.ok) {
      store.updateGatewayConnection({
        nodeToken: result.nodeToken,
        mode: "gateway",
        nodeId: result.nodeId || store.gatewayConnection.nodeId,
        defaultSessionId:
          result.conversationId ?? store.gatewayConnection.defaultSessionId,
      });
      const whitelistNote = result.actorAccountKey
        ? await describeWhitelistUpdate(result.actorAccountKey)
        : "";
      store.setGatewayPairingState({
        status: "success",
        message: `已配对为 ${result.nodeId}${whitelistNote}。`,
      });
    } else {
      store.setGatewayPairingState({
        status: "error",
        message: result.error,
      });
    }
    return result;
  }

  /**
   * Best-effort: append the paired actor to the local remote-control
   * whitelist so remote exec works once a mode is enabled. Failures become
   * a message suffix, never a pairing failure.
   */
  async function describeWhitelistUpdate(actorAccountKey: string): Promise<string> {
    const update = await addPairedActorToRemoteControlPolicy(actorAccountKey);
    if (update.added) return "；已将该账号加入远程控制白名单";
    if (update.error) {
      return `；远程控制白名单未更新（${update.error}）`;
    }
    return "";
  }

  async function pairDeviceFromForm(
    adminBearerToken?: string,
    actorAccountKey?: string,
  ): Promise<PairDeviceResult> {
    const settings = store.gatewayConnection;
    store.setGatewayPairingState({ status: "exchanging" });
    const result = await pairDevice({
      gatewayWsUrl: settings.gatewayWsUrl,
      nodeId: settings.nodeId,
      displayName: settings.displayName,
      actorAccountKey,
      // Use any explicit session the user typed; otherwise let pairDevice
      // auto-derive `desktop:private:{nodeId}` so the node gets an
      // independent session lane.
      conversationId: settings.defaultSessionId || undefined,
      adminBearerToken,
    });

    if (result.ok) {
      store.updateGatewayConnection({
        mode: "gateway",
        nodeToken: result.nodeToken,
        nodeId: result.nodeId,
        defaultSessionId:
          result.conversationId ?? settings.defaultSessionId,
        // Keep the admin bearer for ongoing REST calls (e.g. /api/speech/jobs).
        // On no-auth gateways adminBearerInput will be empty; that is fine.
        adminBearerToken: adminBearerToken?.trim() ?? "",
      });
      const authHint = result.usedAdminBearer
        ? "（使用管理员令牌）"
        : "（无需管理员令牌）";
      const boundActor = result.actorAccountKey ?? actorAccountKey?.trim();
      const actorHint = boundActor
        ? `，已绑定账号 ${boundActor}`
        : "，未绑定账号（聊天发送将被拒绝）";
      const whitelistNote = boundActor
        ? await describeWhitelistUpdate(boundActor)
        : "";
      store.setGatewayPairingState({
        status: "success",
        message: `已配对为 ${result.nodeId}${authHint}${actorHint}${whitelistNote}。`,
      });
    } else {
      store.setGatewayPairingState({
        status: "error",
        message: result.error,
      });
    }
    return result;
  }

  async function submitUserMessage(text: string): Promise<MessageSubmitResult> {
    const trimmed = text.trim();
    if (!trimmed) {
      return { ok: false, error: "Message is empty.", retryable: false };
    }
    const at = new Date().toISOString();
    const requestedSessionId =
      store.gatewayConnection.mode === "gateway"
        ? store.gatewayConnection.defaultSessionId || store.sessionId
        : store.sessionId;
    store.sessionId = requestedSessionId;
    const turn = store.beginUserTurn(trimmed, requestedSessionId, at);
    store.applyDesktopEvent({
      type: "user.message.submitted",
      source: "local",
      at,
      sessionId: requestedSessionId,
      text: trimmed,
    });
    if (!eventSource) {
      const result: MessageSubmitResult = {
        ok: false,
        error: "Desktop event source is unavailable.",
        retryable: true,
      };
      store.markTurnFailed(turn.id, result.error);
      return result;
    }
    let result: MessageSubmitResult;
    try {
      result = await eventSource.submitUserMessage(trimmed, requestedSessionId);
    } catch (error) {
      result = {
        ok: false,
        error: `Failed to submit message: ${
          error instanceof Error ? error.message : String(error)
        }`,
        retryable: true,
      };
    }
    if (result.ok) {
      if (result.sessionId !== turn.sessionId) {
        store.updateTurn(turn.id, { sessionId: result.sessionId });
        store.sessionId = result.sessionId;
      }
      store.markTurnAccepted(turn.id);
    } else {
      store.markTurnFailed(turn.id, result.error);
    }
    return result;
  }

  function submitMockLlmResult(rawOutput: string) {
    const trimmed = rawOutput.trim();
    if (!trimmed) return;
    eventSource?.submitMockLlmResult(trimmed);
  }

  function schedulePendingPresentations() {
    if (!store.pendingPresentations.length) return;
    if (petRuntimeNeedsEmerge(store.petRuntime.status)) {
      if (
        store.petRuntime.status === "retreating" ||
        store.petRuntime.status === "error"
      ) {
        speechPlayback.stop();
      }
      return;
    }
    for (const presentation of store.takePendingPresentations()) {
      speechPlayback.play(presentation);
    }
  }

  function schedulePetState(status: typeof store.petRuntime.status) {
    clearPetStateTimers();

    // Fallback only: the pet window normally reports `transition_done`
    // when its slide animation settles; without it (browser dev mode)
    // these timers keep the state machine moving.
    if (status === "emerging") {
      transitionTimer = setTimeout(
        () => store.completePetEmerge(),
        desktopWindowDefaults.transitionFallbackMs,
      );
      return;
    }

    if (status === "retreating") {
      transitionTimer = setTimeout(
        () => store.completePetRetreat(),
        desktopWindowDefaults.transitionFallbackMs,
      );
      return;
    }

    if (store.readingBubble && (status === "emerged" || status === "chat")) return;
    const standing = store.localConfig.windowState.mode === "stand";

    if (status === "emerged") {
      if (standing) return;
      autoRetreatTimer = setTimeout(
        () => store.requestPetRetreat(),
        store.localConfig.petTriggers.autoRetreatMs,
      );
      return;
    }

    if (status === "error") {
      autoRetreatTimer = setTimeout(
        () => standing ? store.wakePet() : store.requestPetRetreat(),
        desktopWindowDefaults.errorRetreatMs,
      );
      return;
    }

    if (status === "chat") {
      autoRetreatTimer = setTimeout(
        () => store.exitPetChat(),
        store.localConfig.petTriggers.chatIdleTimeoutMs,
      );
    }
  }

  function handlePetCommand(command: PetWindowCommand) {
    switch (command.type) {
      case "open_reading":
        store.openReadingBubble(command.notification);
        break;
      case "close_reading":
        store.closeReadingBubble();
        schedulePetState(store.petRuntime.status);
        break;
      case "motion_ready":
        segmentMotionSync.acknowledge(command.requestId);
        break;
      case "request_state":
        void publishRuntimeSnapshot(fullRuntimeSnapshot());
        break;
      case "peek":
        store.requestPetPeek();
        break;
      case "emerge":
        store.requestPetEmerge();
        break;
      case "retreat":
        store.requestPetRetreat();
        break;
      case "hide":
        store.requestPetHide();
        break;
      case "enter_chat":
        store.enterPetChat();
        break;
      case "exit_chat":
        store.exitPetChat();
        break;
      case "submit_message":
        submitUserMessage(command.text);
        break;
      case "pointer_activity":
        schedulePetState(store.petRuntime.status);
        break;
      case "open_main_window":
        void openMainWindow();
        break;
      case "toggle_pomodoro":
        desktopPlugins.invokeAction(POMODORO_PLUGIN_ID, "toggle");
        break;
      case "toggle_pomodoro_pause":
        desktopPlugins.invokeAction(POMODORO_PLUGIN_ID, "togglePause");
        break;
      case "sync_quiet":
        store.setQuietMode(command.quiet);
        broadcastNotificationQuiet(command.quiet);
        break;
      case "set_placement_mode":
        store.updateDesktopWindowState({ mode: command.mode });
        break;
      case "place_pet":
        store.placePet(command.displayId, command.placement, command.bind);
        break;
      case "update_window_anchor":
        store.updateDesktopWindowState({
          ...(command.x !== undefined ? { x: command.x } : {}),
          ...(command.y !== undefined ? { y: command.y } : {}),
          ...(command.edge !== undefined ? { edge: command.edge } : {}),
        });
        break;
      case "transition_done":
        if (command.phase === "emerge") {
          store.completePetEmerge();
        } else {
          store.completePetRetreat();
        }
        break;
    }
  }

  watch(
    () =>
      [
        store.pendingPresentations
          .map((presentation) => presentation.id)
          .join("|"),
        store.petRuntime.status,
      ] as const,
    () => schedulePendingPresentations(),
    { immediate: true },
  );

  // Entering standing mode (including app startup) shows the pet once.
  // An explicit retreat from the tray must still work afterwards.
  watch(
    () => store.localConfig.windowState.mode,
    (mode) => { if (mode === "stand") store.wakePet(); },
    { immediate: true },
  );

  watch(
    // lastEventAt re-arms the timers when activity happens without a status
    // change (e.g. a reply playing inside chat keeps the chat session alive);
    // petTriggers re-arms them when the user edits the trigger settings.
    [
      () => store.petRuntime.status,
      () => store.petRuntime.lastEventAt,
      () => store.readingBubble?.id,
      () => store.localConfig.petTriggers,
      () => store.localConfig.windowState.mode,
    ] as const,
    ([status]) => schedulePetState(status),
    { immediate: true },
  );

  watch(
    runtimeSnapshot,
    (snapshot) => {
      void publishRuntimeSnapshot(snapshot);
    },
    { deep: true, immediate: true },
  );

  watch(
    () => [store.pluginSurfaces, store.pluginSurfaceRevision] as const,
    ([surfaces, revision]) => {
      void publishPluginSurfaces({ surfaces, revision });
    },
    { deep: true, immediate: true },
  );

  watch(
    () => {
      const runtime = desktopPlugins.getRuntime(
        POMODORO_PLUGIN_ID,
      ) as PomodoroDesktopPluginRuntime | null;
      const state = runtime?.state.value;
      return [
        state?.phase ?? "idle",
        Boolean(state?.paused),
        store.quietMode,
      ] as const;
    },
    ([pomodoroPhase, pomodoroPaused, quiet]) => {
      if (!isTauri()) return;
      void invoke("update_tray_state", {
        pomodoroPhase,
        pomodoroPaused,
        quiet,
      }).catch(() => undefined);
    },
    { immediate: true },
  );

  onMounted(async () => {
    unlistenPetCommands = await listenForPetCommands(handlePetCommand);
    if (store.gatewayConnection.mode === "mock") {
      startEventSource(eventSource);
    } else if (isGatewayConnectionConfigured(store.gatewayConnection)) {
      store.setGatewayConnectionStatus("connecting");
      startEventSource(eventSource, { connection: store.gatewayConnection });
    } else {
      store.setGatewayConnectionStatus("auth-required");
      store.setGatewayConnectionError(
        "需要 Gateway 认证：请先配对此桌面端或填写有效的节点令牌。",
      );
    }
  });

  onBeforeUnmount(() => {
    speechPlayback.dispose();
    gatewayTtsAdapter.dispose();
    desktopPlugins.dispose();
    clearPetStateTimers();
    clearPresentationRecoveryTimers();
    unlistenPetCommands?.();
    stopEventSource();
  });

  return {
    connectMockBackend,
    disconnectMockBackend,
    connectGateway,
    disconnectGateway,
    reconnectGateway,
    exchangePairingToken,
    pairDevice: pairDeviceFromForm,
    submitUserMessage,
    submitMockLlmResult,
    desktopPlugins,
    lipSyncEnergy,
  };
}
