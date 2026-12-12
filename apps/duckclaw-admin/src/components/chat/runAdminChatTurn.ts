/**
 * Turno de chat playground (SSE): tokens, heartbeats, TTS, loop follow-up.
 * Separado de useAdminChat para SoC — el hook solo inyecta estado/refs.
 */
import type { Dispatch, MutableRefObject, SetStateAction } from 'react';
import { writeAutoSeconds } from '@/lib/suggestionsAutoSeconds';

import { adminService } from '@/services/adminService';
import { ACTIVITY_FULL_LIMIT, ACTIVITY_POLL_LIMIT } from '@/services/admin/chatApi';
import { friendlyGatewayError } from '@/lib/adminErrors';
import type { ChatImagePreview, ChatMsg } from '@/components/chat/types';
import {
  historyToChatMessages,
  preserveImagePreviewsFromPrevious,
  userPreviewsFromPayload,
} from '@/lib/chatMessageImages';
import {
  filterEphemeralForWorker,
  mergeEphemeralHeartbeats,
  readEphemeralHeartbeats,
} from '@/lib/chatEphemeralStorage';
import {
  clearPendingDetachedTurn,
  writePendingDetachedTurn,
} from '@/lib/detachedTurnState';
import { requestNotificationPermission } from '@/lib/chatNotifications';
import { playTtsAudio, primeAudioPlayback, type TtsAudioFormat } from '@/lib/playTtsAudio';
import {
  finalizeRunningToolHeartbeats,
  createToolInvocationId,
  findRunningToolHeartbeatIndex,
  mapSseToolPhase,
  parseToolNameFromHeartbeatText,
  toolHeartbeatDisplayText,
} from '@/lib/toolHeartbeat';

import {
  applyLastTurnTokenDisplay,
  artifactImagePreview,
  collectEphemeralMessages,
  coalesceTrailingToolHeartbeats,
  findHeartbeatInsertIndex,
  withAgentReaction,
  withInterimMessage,
  hasToolHeartbeatInCurrentTurn,
  isLoopProgressHeartbeat,
  mergeHistoryWithEphemeral,
  preserveInFlightOptimisticTurn,
  shouldFetchChatSuggestions,
  splitOverlongMessageIntoTxtAttachment,
  suggestionsExchangeKey,
  stripThinkingStatusHeartbeats,
} from './adminChatPure';
import type { UsageTokenBreakdown } from '@/lib/formatTokenCount';
import type { ContextTokenBreakdown } from '@/lib/contextTokenBreakdown';

export type ThinkingIdentity = { workerId: string; swarmSlot: number };

/** Invalida polls detached del turno anterior (si no, pisan el user optimista). */
let detachedPollEpoch = 0;
const detachedPollTimers: number[] = [];
function clearDetachedPollTimers() {
  if (typeof window === 'undefined') return;
  detachedPollTimers.forEach((id) => window.clearTimeout(id));
  detachedPollTimers.length = 0;
}
function beginDetachedPollEpoch(): number {
  clearDetachedPollTimers();
  detachedPollEpoch += 1;
  return detachedPollEpoch;
}


function shouldUsePersistentMobileTurn(params: {
  payloadImages: unknown[];
  payloadDocuments: unknown[];
  voiceResponseMode: boolean;
}): boolean {
  if (params.voiceResponseMode || params.payloadImages.length || params.payloadDocuments.length) {
    return false;
  }
  if (typeof window === 'undefined' || typeof navigator === 'undefined') return false;
  const nav = navigator as Navigator & { standalone?: boolean };
  const standalone =
    nav.standalone === true ||
    window.matchMedia?.('(display-mode: standalone)').matches === true;
  const isiOS = /iPad|iPhone|iPod/.test(navigator.userAgent);
  return standalone && isiOS;
}

function looksLikeMobileDetachError(error: unknown): boolean {
  const msg = error instanceof Error ? error.message : String(error || '');
  return /load failed|network|abort|terminated|failed to fetch/i.test(msg);
}

type ActivityEvent = Awaited<
  ReturnType<typeof adminService.getPlaygroundChatActivity>
>['events'][number];

function toolHeartbeatsFromActivity(
  events: ActivityEvent[],
  activeWorker: string
): ChatMsg[] {
  const out: ChatMsg[] = [];
  // Key by worker+tool so nested delegate tools (caller->target) don't collapse
  // onto the parent's same-named tool (e.g. two get_current_time).
  const runningByKey = new Map<string, number>();
  for (const ev of events) {
    const toolName = String(ev.tool_name || '').trim();
    if (ev.kind !== 'tool' || !toolName) continue;
    const phase = mapSseToolPhase(ev.tool_phase);
    const elapsedMs =
      ev.elapsed_ms != null && Number.isFinite(Number(ev.elapsed_ms))
        ? Number(ev.elapsed_ms)
        : undefined;
    const isStart = phase === 'running';
    const workerKey = String(ev.worker_id || activeWorker || '').trim();
    const runKey = `${workerKey}|${toolName}`;
    const runningIdx = runningByKey.get(runKey);
    const startedAt = elapsedMs != null ? Date.now() - elapsedMs : Date.now();
    const base: ChatMsg = {
      role: 'heartbeat',
      text: toolHeartbeatDisplayText(toolName, phase, elapsedMs),
      heartbeatKind: 'tool',
      workerId: workerKey || String(activeWorker || ''),
      swarmSlot:
        ev.swarm_slot != null && Number.isFinite(Number(ev.swarm_slot))
          ? Math.max(1, Math.floor(Number(ev.swarm_slot)))
          : 1,
      toolName,
      toolInvocationId: createToolInvocationId(toolName),
      toolPhase: phase ?? 'done',
      toolStartedAt: startedAt,
      toolElapsedMs: elapsedMs,
      turnUserIndex:
        ev.turn_user_index != null && Number.isFinite(Number(ev.turn_user_index))
          ? Math.max(1, Math.floor(Number(ev.turn_user_index)))
          : undefined,
    };
    if (isStart) {
      runningByKey.set(runKey, out.length);
      out.push(base);
      continue;
    }
    const renamed = String(ev.tool_rename || '').trim();
    if (renamed) {
      base.toolName = renamed;
      base.text = toolHeartbeatDisplayText(renamed, phase, elapsedMs);
    }
    if (runningIdx != null && out[runningIdx]) {
      out[runningIdx] = {
        ...base,
        toolInvocationId: out[runningIdx].toolInvocationId,
        toolStartedAt: out[runningIdx].toolStartedAt,
      };
      runningByKey.delete(runKey);
      continue;
    }
    out.push(base);
  }
  return out;
}

export type RunAdminChatTurnParams = {
  text: string;
  payloadImages?: { mime_type: string; data_base64: string }[];
  payloadDocuments?: { filename: string; mime_type: string; data_base64: string }[];
  userPreviewImages?: ChatImagePreview[];
  documentNames?: string[];
  chatId: string;
  workerId: string;
  projectId: string;
  knowledgeScope: string;
  vaultPath: string;
  voiceResponseMode: boolean;
  effectiveTenantId?: string;
  telegramUserId?: string;
  abortControllerRef: MutableRefObject<AbortController | null>;
  thinkingStartedAt: MutableRefObject<number>;
  setLoading: Dispatch<SetStateAction<boolean>>;
  setThinking: Dispatch<SetStateAction<boolean>>;
  setThinkingIdentity: Dispatch<SetStateAction<ThinkingIdentity>>;
  setError: Dispatch<SetStateAction<string | null>>;
  setMessages: Dispatch<SetStateAction<ChatMsg[]>>;
  setLastTurnUsage: Dispatch<SetStateAction<UsageTokenBreakdown | null>>;
  setContextEstimatedTokens: Dispatch<SetStateAction<number | null>>;
  setContextTokenBreakdown: Dispatch<SetStateAction<ContextTokenBreakdown | null>>;
  setLoopSchedulePolling: Dispatch<SetStateAction<boolean>>;
  setSuggestions: Dispatch<SetStateAction<string[]>>;
  setRecommendedSuggestionIndex?: Dispatch<SetStateAction<number>>;
  setSuggestionsAutoEnabled?: Dispatch<SetStateAction<boolean | null>>;
  /** Ref compartida con el efecto de historial: evita refetch duplicado tras el turno. */
  suggestionsExchangeKeyRef?: MutableRefObject<string>;
  /** Si false, no pide chips al terminar el turno. */
  suggestionsEnabled?: boolean;
  /** Si false, no pide permiso/suscripción de notificaciones al enviar turnos. */
  notificationsEnabled?: boolean;
  finalizeCancelledGeneration: () => void;
  clearLoopHistoryReload: () => void;
  scheduleLoopHistoryReload: (opts?: { extended?: boolean }) => void;
  onConversationActivity?: () => void;
  onSandboxArtifacts?: (payload: {
    sandbox_run_id?: string;
    artifact_ids?: string[];
  }) => void;
};

export async function runAdminChatTurn(params: RunAdminChatTurnParams): Promise<void> {
  const {
    text,
    payloadImages = [],
    payloadDocuments = [],
    userPreviewImages = [],
    documentNames = [],
    chatId,
    workerId,
    projectId,
    knowledgeScope,
    vaultPath,
    voiceResponseMode,
    effectiveTenantId,
    telegramUserId,
    abortControllerRef,
    thinkingStartedAt,
    setLoading,
    setThinking,
    setThinkingIdentity,
    setError,
    setMessages,
    setLastTurnUsage,
    setContextEstimatedTokens,
    setContextTokenBreakdown,
    setLoopSchedulePolling,
    setSuggestions,
    setRecommendedSuggestionIndex,
    setSuggestionsAutoEnabled,
    suggestionsExchangeKeyRef,
    suggestionsEnabled = true,
    notificationsEnabled = true,
    finalizeCancelledGeneration,
    clearLoopHistoryReload,
    scheduleLoopHistoryReload,
    onConversationActivity,
    onSandboxArtifacts,
  } = params;


if (!text && payloadImages.length === 0 && payloadDocuments.length === 0) return;
if (notificationsEnabled) void requestNotificationPermission();
abortControllerRef.current?.abort();
const abortController = new AbortController();
abortControllerRef.current = abortController;

const userPreviews =
  userPreviewImages.length > 0
    ? userPreviewImages
    : payloadImages.length > 0
      ? userPreviewsFromPayload(payloadImages)
      : undefined;
const docLabels =
  documentNames.length > 0
    ? documentNames
    : payloadDocuments.map((d) => d.filename).filter(Boolean);
const userLabel = text;
let loopFollowUp = /^\/(loop|meditate)\b/i.test(text.trim());

// Gateway rejects message > 16000 chars with a 422 before any turn logic runs —
// send it as a .txt attachment instead once over that limit. userLabel/docLabels
// above already captured the original text/names for the sent-bubble UI.
const { message: wireMessage, extraDocument } = splitOverlongMessageIntoTxtAttachment(text);
const wirePayloadDocuments = extraDocument ? [...payloadDocuments, extraDocument] : payloadDocuments;

setLoading(true);
beginDetachedPollEpoch();
thinkingStartedAt.current = Date.now();
setThinkingIdentity({ workerId, swarmSlot: 1 });
setThinking(true);
setError(null);
setSuggestions([]);
setRecommendedSuggestionIndex?.(0);
if (suggestionsExchangeKeyRef) suggestionsExchangeKeyRef.current = '';
setMessages((m) => [
  ...m,
  {
    role: 'user',
    text: userLabel,
    ts: new Date().toISOString(),
    imagePreviews: userPreviews?.length ? userPreviews : undefined,
    documentNames: docLabels.length ? docLabels : undefined,
  },
  { role: 'assistant', text: '', streaming: true },
]);

const appendAssistant = (chunk: string) => {
  if (chunk) setThinking(false);
  setMessages((m) => {
    if (m.length === 0) return m;
    const next = [...m];
    const last = next[next.length - 1];
    if (last?.role !== 'assistant') return m;
    next[next.length - 1] = { ...last, text: last.text + chunk, streaming: true };
    return next;
  });
};

const attachArtifactToStreamingAssistant = (
  artifactId: string,
  tenantId: string
) => {
  const previews = artifactImagePreview(tenantId, artifactId);
  setThinking(false);
  setMessages((m) => {
    const idx = m.findIndex(
      (x, i) => x.role === 'assistant' && x.streaming && i === m.length - 1
    );
    if (idx < 0) return m;
    const next = [...m];
    next[idx] = { ...next[idx], imagePreviews: previews };
    return next;
  });
};

const appendHeartbeat = (payload: {
  text: string;
  kind?: 'plan' | 'tool' | 'status' | 'visual' | 'loop_tick' | 'message' | 'reaction';
  worker_id?: string;
  swarm_slot?: number;
  artifact_id?: string;
  artifact_tenant_id?: string;
  sandbox_run_id?: string;
  artifact_ids?: string[];
  tool_name?: string;
  tool_phase?: 'start' | 'done' | 'error';
  tool_detail?: string;
  tool_rename?: string;
  elapsed_ms?: number;
  turn_user_index?: number;
  /** Detached polling: real event time on the client clock (else "now"). */
  started_at_ms?: number;
}) => {
  const kind = payload.kind ?? 'status';
  if (kind === 'message' || kind === 'reaction') {
    // Agent talking mid-turn: a short message before the final answer, or an emoji on the user's message.
    setMessages((m) => (kind === 'message' ? withInterimMessage(m, payload.text) : withAgentReaction(m, payload.text)));
    return;
  }
  if (
    kind === 'visual' &&
    (payload.sandbox_run_id?.trim() || (payload.artifact_ids?.length ?? 0) > 0)
  ) {
    onSandboxArtifacts?.({
      sandbox_run_id: payload.sandbox_run_id,
      artifact_ids: payload.artifact_ids,
    });
  }
  const hbWorker = (payload.worker_id || workerId || '').trim();
  const hbSlot =
    payload.swarm_slot != null && Number.isFinite(payload.swarm_slot)
      ? Math.max(1, Math.floor(payload.swarm_slot))
      : 1;
  if (hbWorker || hbSlot > 1) {
    setThinkingIdentity((prev) => ({
      workerId: hbWorker || prev.workerId || workerId,
      swarmSlot: hbSlot,
    }));
  }
  const aid = (payload.artifact_id || '').trim();
  if (aid) {
    const tid =
      (payload.artifact_tenant_id || effectiveTenantId || 'default').trim() ||
      'default';
    void attachArtifactToStreamingAssistant(aid, tid);
  }
  const toolName =
    (payload.tool_name || '').trim() ||
    parseToolNameFromHeartbeatText(payload.text) ||
    undefined;
  let effectiveKind = kind;
  if (effectiveKind === 'tool' && !toolName) {
    // Heartbeat legacy (p. ej. noVNC) sin tool_name: no crear bloque "Usando: tool".
    effectiveKind = 'status';
  }
  const uiPhase = mapSseToolPhase(payload.tool_phase);
  const isToolHb = effectiveKind === 'tool' && Boolean(toolName);
  const payloadTurnUserIndex =
    payload.turn_user_index != null && Number.isFinite(Number(payload.turn_user_index))
      ? Math.max(1, Math.floor(Number(payload.turn_user_index)))
      : undefined;
  if (kind === 'tool') {
    setThinking(false);
  }
  setMessages((m) => {
    const insertAt = findHeartbeatInsertIndex(m);
    const elapsedMs =
      payload.tool_phase === 'done' || payload.tool_phase === 'error'
        ? payload.elapsed_ms
        : undefined;

    if (isToolHb && toolName) {
      const isStart = payload.tool_phase === 'start' || uiPhase === 'running';
      const runningIdx = findRunningToolHeartbeatIndex(m, toolName, insertAt);
      const running = runningIdx >= 0 ? m[runningIdx] : null;

      if (isStart) {
        if (running) {
          const merged: ChatMsg = {
            ...running,
            text: toolHeartbeatDisplayText(toolName, 'running', undefined),
            toolPhase: 'running',
            workerId: hbWorker || running.workerId,
            swarmSlot: hbSlot,
          };
          const next = [...m];
          next[runningIdx] = merged;
          return coalesceTrailingToolHeartbeats(next);
        }
        const startedAt = payload.started_at_ms ?? Date.now();
        const merged: ChatMsg = {
          role: 'heartbeat',
          text: toolHeartbeatDisplayText(toolName, 'running', undefined),
          heartbeatKind: 'tool',
          workerId: hbWorker || undefined,
          swarmSlot: hbSlot,
          toolName,
          toolInvocationId: createToolInvocationId(toolName),
          toolPhase: 'running',
          toolStartedAt: startedAt,
          turnUserIndex: payloadTurnUserIndex,
        };
        const next = [...m];
        next.splice(insertAt, 0, merged);
        return coalesceTrailingToolHeartbeats(next);
      }

      const targetIdx = runningIdx;
      const existing = targetIdx >= 0 ? m[targetIdx] : null;
      const startedAt =
        existing?.toolStartedAt ??
        (payload.started_at_ms != null ? payload.started_at_ms - (elapsedMs ?? 0) : Date.now());
      // done may relabel the running row (model "Pensando" → "Escribiendo respuesta").
      const finalName = (payload.tool_rename || '').trim() || toolName;
      const merged: ChatMsg = {
        role: 'heartbeat',
        text: toolHeartbeatDisplayText(finalName, uiPhase, elapsedMs),
        heartbeatKind: 'tool',
        workerId: hbWorker || existing?.workerId,
        swarmSlot: hbSlot,
        toolName: finalName,
        toolInvocationId: existing?.toolInvocationId ?? createToolInvocationId(toolName),
        toolPhase: uiPhase ?? 'done',
        toolStartedAt: startedAt,
        toolElapsedMs:
          elapsedMs != null && Number.isFinite(elapsedMs) ? elapsedMs : undefined,
        toolDetail:
          payload.tool_phase === 'error' ? (payload.tool_detail || '').trim() || undefined : undefined,
        turnUserIndex: payloadTurnUserIndex,
      };
      if (targetIdx >= 0) {
        const next = [...m];
        next[targetIdx] = merged;
        return coalesceTrailingToolHeartbeats(next);
      }
      const next = [...m];
      next.splice(insertAt, 0, merged);
      return coalesceTrailingToolHeartbeats(next);
    }

    // Sandbox charts: show the run's artifacts inline (preview streams images;
    // non-image artifacts fail to load and ChatBubble hides them).
    const sandboxImages =
      kind === 'visual' && payload.artifact_ids?.length
        ? payload.artifact_ids.map((aid) => ({
            url: `/api/admin/sandbox-artifacts/${encodeURIComponent(aid)}/preview?chat_id=${encodeURIComponent(chatId)}`,
            name: aid,
            artifactId: aid,
          }))
        : undefined;
    const hb: ChatMsg = {
      role: 'heartbeat',
      text: payload.text,
      heartbeatKind: effectiveKind,
      workerId: hbWorker || undefined,
      swarmSlot: hbSlot,
      ...(sandboxImages ? { imagePreviews: sandboxImages } : {}),
    };
    const next = [...m];
    next.splice(insertAt, 0, hb);
    return coalesceTrailingToolHeartbeats(next);
  });
  if (
    (effectiveKind === 'status' || payload.kind === 'loop_tick') &&
    (isLoopProgressHeartbeat(payload.text) || payload.kind === 'loop_tick')
  ) {
    setLoopSchedulePolling(true);
    scheduleLoopHistoryReload();
  }
};

// Detached (iOS PWA) turns have no SSE: poll the per-turn backlog often enough to
// look live. ponytail: fixed-interval polling (one Redis LRANGE each), stops at
// turn end / 15 min; a long-poll endpoint if request volume ever matters.
const DETACHED_ACTIVITY_POLL_MS = 1_500;
const DETACHED_COMPLETION_POLL_MS = 3_000;
// Sandbox-heavy turns run 15-20+ min; a 15-min cap left them stuck "running".
const DETACHED_POLL_MAX_MS = 4 * 60 * 60_000; // long-running agents (training, backtests)

const scheduleDetachedPoll = (epoch: number, everyMs: number, tick: () => Promise<boolean>) => {
  const startedAt = Date.now();
  const loop = () => {
    const id = window.setTimeout(() => {
      if (epoch !== detachedPollEpoch) return;
      void tick()
        .catch(() => false)
        .then((stop) => {
          if (!stop && epoch === detachedPollEpoch && Date.now() - startedAt < DETACHED_POLL_MAX_MS) {
            loop();
          }
        });
    }, everyMs);
    detachedPollTimers.push(id);
  };
  loop();
};

const pollDetachedActivity = (epoch: number) => {
  const seenKeys = new Set<string>();
  let activityLimit = ACTIVITY_FULL_LIMIT;
  scheduleDetachedPoll(epoch, DETACHED_ACTIVITY_POLL_MS, async () => {
    const data = await adminService.getPlaygroundChatActivity(chatId, activityLimit);
    if (epoch !== detachedPollEpoch) return true;
    activityLimit = ACTIVITY_POLL_LIMIT;
    // Map server event times onto this device's clock (phone/server skew).
    const skew = data.server_ts != null ? Date.now() - data.server_ts : 0;
    for (const ev of data.events || []) {
      if (ev.kind === 'turn_done') continue; // end marker, handled by the completion poll
      // ts identifies each event; content keys collapsed identical repeats
      // (every "Pensando"/read_sql start), so rows never showed as running.
      const key =
        ev.ts != null
          ? `ts:${ev.ts}`
          : [
              ev.kind || '',
              ev.worker_id || '',
              ev.tool_name || '',
              ev.tool_phase || '',
              ev.text || '',
              ev.elapsed_ms ?? '',
            ].join('|');
      if (!key || seenKeys.has(key)) continue;
      seenKeys.add(key);
      appendHeartbeat({
        text: ev.text,
        kind: ev.kind,
        worker_id: ev.worker_id,
        swarm_slot: ev.swarm_slot,
        artifact_id: ev.artifact_id,
        artifact_tenant_id: ev.artifact_tenant_id,
        tool_name: ev.tool_name,
        tool_phase: ev.tool_phase,
        tool_detail: ev.tool_detail,
        tool_rename: ev.tool_rename,
        elapsed_ms: ev.elapsed_ms,
        turn_user_index: ev.turn_user_index,
        artifact_ids: ev.artifact_ids,
        sandbox_run_id: ev.sandbox_run_id,
        started_at_ms: ev.ts != null ? ev.ts + skew : undefined,
      });
    }
    return false;
  });
};

const pollDetachedCompletion = (epoch: number) => {
  const completionStartedAt = Date.now();
  scheduleDetachedPoll(epoch, DETACHED_COMPLETION_POLL_MS, async () => {
    // Activity FIRST, history only after turn_done: the gateway persists the reply
    // before publishing turn_done, so this order can't pair a pre-reply history
    // with the end marker (history-then-activity did, dropping the final answer).
    let activity = await adminService.getPlaygroundChatActivity(chatId, ACTIVITY_POLL_LIMIT);
    if (epoch !== detachedPollEpoch) return true;
    // The gateway marks the end of a detached turn with a turn_done event (its
    // backlog is emptied when the turn is accepted). History can't tell: the new
    // user message is persisted together with the reply, so "last user has a
    // reply" matched the *previous* turn and stopped polling after ~3 s.
    // Last round before the poll cap: finalize from history anyway so the turn
    // can't stay "running" forever (e.g. gateway restarted mid-turn, no marker).
    const lastRound =
      Date.now() - completionStartedAt >= DETACHED_POLL_MAX_MS - DETACHED_COMPLETION_POLL_MS;
    if (!lastRound && !(activity.events || []).some((ev) => ev.kind === 'turn_done')) return false;
    activity = await adminService.getPlaygroundChatActivity(chatId, ACTIVITY_FULL_LIMIT);
    const data = await adminService.getConversation(chatId, effectiveTenantId || 'default');
    if (epoch !== detachedPollEpoch) return true;
    const fromServer = historyToChatMessages(data.messages, effectiveTenantId || 'default');
    const activeWorker = workerId || '';
    const activityEphemeral = toolHeartbeatsFromActivity(activity.events || [], activeWorker);
    setMessages((prev) => {
      // The activity poll already put this turn's rows in `prev`; re-adding the
      // backlog (fresh start times → different dedupe keys) duplicated them.
      const ephemeral = mergeEphemeralHeartbeats(
        mergeEphemeralHeartbeats(
          readEphemeralHeartbeats(chatId, activeWorker),
          filterEphemeralForWorker(collectEphemeralMessages(prev), activeWorker)
        ),
        hasToolHeartbeatInCurrentTurn(prev) ? [] : activityEphemeral
      );
      const base = preserveInFlightOptimisticTurn(fromServer.length ? fromServer : prev, prev, text);
      const withImages = preserveImagePreviewsFromPrevious(base, prev);
      const out = stripThinkingStatusHeartbeats(
        finalizeRunningToolHeartbeats(mergeHistoryWithEphemeral(withImages, ephemeral))
      );
      // Turn ended without a persisted reply (failure): don't leave the kept
      // placeholder bubble empty/hidden — same notice as the SSE path.
      const last = out[out.length - 1];
      if (last?.role === 'assistant' && last.streaming && !(last.text || '').trim()) {
        out[out.length - 1] = {
          role: 'assistant',
          text: 'No hubo respuesta del agente en este turno (timeout, fallo de inferencia o interrupción). Reintenta.',
          streaming: false,
        };
      }
      return out;
    });
    setLoading(false);
    setThinking(false);
    clearPendingDetachedTurn(chatId);
    onConversationActivity?.();
    // Stops the activity poll too (same epoch).
    beginDetachedPollEpoch();
    return true;
  });
};

// Solo desbloquear audio si este turno pedirá TTS. Un play() silencioso en
// cada Enter interrumpe Spotify/Apple Music en iOS (toma la sesión de audio).
if (voiceResponseMode) {
  primeAudioPlayback();
}
let authoritativeResponse = '';
let streamedFull = '';
let detachedRunning = false;
try {
  const persistentMobileTurn = shouldUsePersistentMobileTurn({
    payloadImages,
    payloadDocuments: wirePayloadDocuments,
    voiceResponseMode,
  });
  if (persistentMobileTurn) {
    try {
      const result = await adminService.playgroundChat({
        worker_id: workerId,
        project_id: projectId || undefined,
        knowledge_scope: knowledgeScope || undefined,
        message: wireMessage,
        chat_id: chatId,
        tenant_id: effectiveTenantId ?? 'default',
        telegram_user_id: telegramUserId,
        vault_db_path: vaultPath || undefined,
        stream: false,
        detached: true,
      });
      if (result.accepted) {
        writePendingDetachedTurn({
          chatId,
          tenantId: effectiveTenantId || 'default',
          workerId,
          text,
          startedAt: Date.now(),
        });
        detachedRunning = true;
        // Keep the empty streaming bubble + thinking: they render the Tool Usage
        // "Pensando" placeholder until the first polled rows arrive (dropping them
        // left the turn blank for seconds on iOS).
        setMessages((m) => coalesceTrailingToolHeartbeats(stripThinkingStatusHeartbeats(m)));
        {
          const epoch = beginDetachedPollEpoch();
          pollDetachedActivity(epoch);
          pollDetachedCompletion(epoch);
        }
        return;
      }
      authoritativeResponse = (result.response || '').trim();
      applyLastTurnTokenDisplay(
        setLastTurnUsage,
        setContextEstimatedTokens,
        result,
        setContextTokenBreakdown
      );
      setMessages((m) => {
        if (m.length === 0) return m;
        const next = [...m];
        const last = next[next.length - 1];
        if (last?.role === 'assistant') {
          const workerSuffix =
            result.assigned_worker_id && result.assigned_worker_id !== workerId
              ? ` (worker: ${result.assigned_worker_id})`
              : '';
          next[next.length - 1] = {
            role: 'assistant',
            text:
              (authoritativeResponse ||
                'Turno completado. Recarga el historial si no ves la respuesta completa.') +
              workerSuffix,
            streaming: false,
          };
        }
        return coalesceTrailingToolHeartbeats(
          finalizeRunningToolHeartbeats(stripThinkingStatusHeartbeats(next))
        );
      });
      return;
    } catch (error) {
      if (!looksLikeMobileDetachError(error)) throw error;
      writePendingDetachedTurn({
        chatId,
        tenantId: effectiveTenantId || 'default',
        workerId,
        text,
        startedAt: Date.now(),
      });
      detachedRunning = true;
      // Same as the accepted path: keep the placeholder bubble while polling.
      setMessages((m) => coalesceTrailingToolHeartbeats(stripThinkingStatusHeartbeats(m)));
      {
        const epoch = beginDetachedPollEpoch();
        pollDetachedActivity(epoch);
        pollDetachedCompletion(epoch);
      }
      window.setTimeout(() => scheduleLoopHistoryReload({ extended: true }), 1000);
      return;
    }
  }
  let assignedSuffix = '';
  let elapsedFooter = '';
  const streamAudioRef: {
    current: {
      audioBase64?: string;
      audioFormat?: TtsAudioFormat;
      audioUnavailable?: boolean;
    } | null;
  } = { current: null };
  const streamVisual: {
    figure_base64?: string;
    fly_charts_b64?: string[];
    fly_chart_artifact_ids?: string[];
    fly_chart_names?: string[];
    artifact_id?: string;
    artifact_tenant_id?: string;
  } = {};
  streamedFull = await adminService.playgroundChatStream(
    {
      worker_id: workerId,
      project_id: projectId || undefined,
      knowledge_scope: knowledgeScope || undefined,
      message: wireMessage,
      chat_id: chatId,
          tenant_id: effectiveTenantId ?? 'default',
          telegram_user_id: telegramUserId,
      vault_db_path: vaultPath || undefined,
      images: payloadImages.length ? payloadImages : undefined,
      documents: wirePayloadDocuments.length ? wirePayloadDocuments : undefined,
      voice_response: voiceResponseMode,
    },
    {
      onToken: appendAssistant,
      onHeartbeat: appendHeartbeat,
      onAudio: (payload) => {
        streamAudioRef.current = {
          audioBase64: payload.audio_base64,
          audioFormat: payload.audio_format,
          audioUnavailable: Boolean(payload.audio_unavailable),
        };
      },
      onDone: (meta) => {
        applyLastTurnTokenDisplay(
          setLastTurnUsage,
          setContextEstimatedTokens,
          meta,
          setContextTokenBreakdown
        );
        if ((meta.response || '').trim()) {
          authoritativeResponse = meta.response.trim();
        }
        if (
          authoritativeResponse.includes('Ciclo loop iniciado') ||
          authoritativeResponse.includes('Ciclo meditate iniciado') ||
          authoritativeResponse.includes('Modo /loop activo') ||
          authoritativeResponse.includes('Modo /aware activo') ||
          authoritativeResponse.includes('Modo /meditate activo') ||
          /^Loop c\d+ creado/.test(authoritativeResponse)
        ) {
          loopFollowUp = true;
          setLoopSchedulePolling(true);
        }
        const respLower = authoritativeResponse.toLowerCase();
        if (
          (respLower.includes('modo /loop') || respLower.includes('modo /aware')) &&
          (respLower.includes('inactivo') || respLower.includes('detenido'))
        ) {
          setLoopSchedulePolling(false);
          clearLoopHistoryReload();
        }
        if (meta.assigned_worker_id && meta.assigned_worker_id !== workerId) {
          assignedSuffix = ` (worker: ${meta.assigned_worker_id})`;
        }
        if (meta.elapsed_ms != null && Number.isFinite(meta.elapsed_ms)) {
          elapsedFooter = `\n\nTiempo: ${(meta.elapsed_ms / 1000).toFixed(2)}s`;
        }
        if (
          meta.figure_base64 ||
          meta.fly_charts_b64?.length ||
          meta.fly_chart_artifact_ids?.length ||
          meta.artifact_id
        ) {
          streamVisual.figure_base64 = meta.figure_base64;
          streamVisual.fly_charts_b64 = meta.fly_charts_b64;
          streamVisual.fly_chart_artifact_ids = meta.fly_chart_artifact_ids;
          streamVisual.fly_chart_names = meta.fly_chart_names;
          streamVisual.artifact_id = meta.artifact_id;
          streamVisual.artifact_tenant_id = meta.artifact_tenant_id;
        }
      },
    },
    { signal: abortController.signal }
  );
  if (abortController.signal.aborted) {
    finalizeCancelledGeneration();
    return;
  }
  const capturedStreamAudio = streamAudioRef.current;
  const tenantForArtifact =
    (streamVisual.artifact_tenant_id || effectiveTenantId || 'default').trim() ||
    'default';
  let assistantPreviews: ChatMsg['imagePreviews'] | undefined;
  const chartNamesFromStream = (streamVisual.fly_chart_names ?? []).filter((n) => n?.trim());
  const defaultChartNames = ['metrics-overview.png', 'participation-pie.png'];
  const chartNameAt = (index: number) =>
    chartNamesFromStream[index] ?? defaultChartNames[index] ?? `chart-${index + 1}.png`;
  const artifactIdsFromFly = (streamVisual.fly_chart_artifact_ids ?? []).filter((id) =>
    id?.trim()
  );
  const chartsFromFly = (streamVisual.fly_charts_b64 ?? []).filter((b) => b?.trim());
  if (artifactIdsFromFly.length > 0) {
    assistantPreviews = artifactIdsFromFly.flatMap((aid, i) =>
      artifactImagePreview(tenantForArtifact, aid).map((p) => ({
        ...p,
        name: chartNameAt(i),
      }))
    );
  } else if (chartsFromFly.length > 0) {
    assistantPreviews = chartsFromFly.map((b64, i) => {
      const raw = b64.trim();
      const src = raw.startsWith('data:') ? raw : `data:image/png;base64,${raw}`;
      return { url: src, name: chartNameAt(i) };
    });
  } else if (streamVisual.figure_base64?.trim()) {
    const raw = streamVisual.figure_base64.trim();
    const src = raw.startsWith('data:') ? raw : `data:image/png;base64,${raw}`;
    assistantPreviews = [{ url: src, name: 'imagen-generada.png' }];
  } else if (streamVisual.artifact_id) {
    assistantPreviews = artifactImagePreview(tenantForArtifact, streamVisual.artifact_id);
  }
  setMessages((m) => {
    if (m.length === 0) return m;
    const next = [...m];
    const last = next[next.length - 1];
    if (last?.role === 'assistant') {
      const streamed = (last.text || '').trim();
      const emptyFallback =
        'No hubo respuesta del agente en este turno (timeout, fallo de inferencia o interrupción). Reintenta.';
      const base =
        authoritativeResponse.length > streamed.length
          ? authoritativeResponse
          : streamed || emptyFallback;
      next[next.length - 1] = {
        role: 'assistant',
        text: base + assignedSuffix + elapsedFooter,
        streaming: false,
        imagePreviews: assistantPreviews ?? last.imagePreviews,
        audioBase64: capturedStreamAudio?.audioBase64,
        audioFormat: capturedStreamAudio?.audioFormat,
        audioUnavailable: capturedStreamAudio?.audioUnavailable,
      };
    }
    return coalesceTrailingToolHeartbeats(
      finalizeRunningToolHeartbeats(stripThinkingStatusHeartbeats(next))
    );
  });
  if (capturedStreamAudio?.audioBase64) {
    const playResult = await playTtsAudio(capturedStreamAudio.audioBase64, {
      format: capturedStreamAudio.audioFormat,
      source: 'chat-sse',
    });
    if (!playResult.ok) {
      setMessages((m) => {
        if (m.length === 0) return m;
        const next = [...m];
        const last = next[next.length - 1];
        if (last?.role === 'assistant') {
          next[next.length - 1] = {
            ...last,
            audioPlayError: playResult.reason,
          };
        }
        return next;
      });
    }
  }
} catch (e) {
  if (abortController.signal.aborted) {
    finalizeCancelledGeneration();
    return;
  }
  // Same network-drop recovery as the persistentMobileTurn branch above, but
  // this one covers the SSE path — which is what runs whenever there's an
  // image/document attachment (shouldUsePersistentMobileTurn excludes those).
  // Without this, an attached-file turn had zero resilience to a flaky mobile
  // connection: "Load failed" mid-stream just surfaced as a dead-end error
  // even though the backend turn kept running and would have completed fine.
  if (looksLikeMobileDetachError(e)) {
    writePendingDetachedTurn({
      chatId,
      tenantId: effectiveTenantId || 'default',
      workerId,
      text,
      startedAt: Date.now(),
    });
    detachedRunning = true;
    setThinking(false);
    setMessages((m) => {
      if (m.length === 0) return m;
      const next = m[m.length - 1]?.role === 'assistant' ? m.slice(0, -1) : [...m];
      return coalesceTrailingToolHeartbeats(stripThinkingStatusHeartbeats(next));
    });
    {
      const epoch = beginDetachedPollEpoch();
      pollDetachedActivity(epoch);
      pollDetachedCompletion(epoch);
    }
    return;
  }
  const msg = friendlyGatewayError(e instanceof Error ? e.message : 'Error');
  setMessages((m) => {
    const trimmed =
      m.length > 0 && m[m.length - 1]?.role === 'assistant' && m[m.length - 1]?.streaming
        ? m.slice(0, -1)
        : m;
    return coalesceTrailingToolHeartbeats(finalizeRunningToolHeartbeats(stripThinkingStatusHeartbeats([...trimmed, { role: 'error', text: msg }])));
  });
  setError(msg);
} finally {
  if (abortControllerRef.current === abortController) {
    abortControllerRef.current = null;
  }
  if (detachedRunning) {
    return;
  }
  setLoading(false);
  setThinking(false);
  if (loopFollowUp && !abortController.signal.aborted) {
    scheduleLoopHistoryReload();
  }
  // Si el evento `done` no trae `response`, usar el texto streameado.
  const assistantForSuggestions = (
    authoritativeResponse ||
    (typeof streamedFull === 'string' ? streamedFull : '') ||
    ''
  ).trim();
  if (
    suggestionsEnabled &&
    shouldFetchChatSuggestions(text, assistantForSuggestions, abortController.signal.aborted)
  ) {
    void adminService
      .getChatSuggestions({
        chat_id: chatId,
        tenant_id: effectiveTenantId,
        // ChatSuggestionsBody.last_user_message caps at 8000 chars (Pydantic
        // max_length) — an excerpt is enough context for suggestion chips.
        last_user_message: text.slice(0, 8000),
        last_assistant_message: assistantForSuggestions,
        vault_db_path: vaultPath || undefined,
      })
      .then((r) => {
        const next = (r.suggestions ?? []).map((s) => s.trim()).filter(Boolean);
        // Siempre reemplazar: chips nuevas alineadas al turno, o vacío si el LLM falló.
        setSuggestions(next);
        const rawIdx = Number(r.recommended_index ?? 0);
        const idx =
          next.length === 0
            ? 0
            : Number.isFinite(rawIdx)
              ? Math.min(Math.max(0, Math.floor(rawIdx)), next.length - 1)
              : 0;
        setRecommendedSuggestionIndex?.(idx);
        if (typeof r.suggestions_auto_enabled === 'boolean') {
          setSuggestionsAutoEnabled?.(r.suggestions_auto_enabled);
        }
        if (typeof r.suggestions_auto_seconds === 'number') writeAutoSeconds(r.suggestions_auto_seconds);
        if (suggestionsExchangeKeyRef) {
          suggestionsExchangeKeyRef.current = next.length > 0
            ? suggestionsExchangeKey(chatId, text, assistantForSuggestions)
            : '';
        }
      })
      .catch(() => {
        // Keep any chips already shown; a BFF/gateway timeout must not erase them.
        if (suggestionsExchangeKeyRef) suggestionsExchangeKeyRef.current = '';
      });
  }
  onConversationActivity?.();
}
}
