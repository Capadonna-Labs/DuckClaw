'use client';

import { useEffect, useRef, type Dispatch, type SetStateAction } from 'react';
import { adminService } from '@/services/adminService';
import { ACTIVITY_FULL_LIMIT, ACTIVITY_POLL_LIMIT } from '@/services/admin/chatApi';
import type { ChatMsg } from '@/components/chat/types';
import {
  historyToChatMessages,
  preserveImagePreviewsFromPrevious,
} from '@/lib/chatMessageImages';
import {
  filterEphemeralForWorker,
  mergeEphemeralHeartbeats,
  readEphemeralHeartbeats,
} from '@/lib/chatEphemeralStorage';
import {
  createToolInvocationId,
  finalizeRunningToolHeartbeats,
  mapSseToolPhase,
  toolHeartbeatDisplayText,
} from '@/lib/toolHeartbeat';
import {
  clearPendingDetachedTurn,
  readPendingDetachedTurn,
} from '@/lib/detachedTurnState';
import {
  coalesceTrailingToolHeartbeats,
  collectEphemeralMessages,
  mergeHistoryWithEphemeral,
  preserveInFlightOptimisticTurn,
  stripThinkingStatusHeartbeats,
} from './adminChatPure';

type ResumeConfig = {
  effective_tenant_id?: string;
};

/** Reopen PWA mid-detached-turn: restore loading, poll activity, clear pending when done. */
export function useDetachedTurnResume(opts: {
  enabled: boolean;
  chatId: string;
  config: ResumeConfig | null;
  workerId: string;
  initialWorker: string;
  setMessages: Dispatch<SetStateAction<ChatMsg[]>>;
  setLoading: (v: boolean) => void;
  setThinking: (v: boolean) => void;
}): void {
  const { enabled, chatId, config, workerId, initialWorker, setMessages, setLoading, setThinking } =
    opts;
  const resumedDetachedRef = useRef('');

  useEffect(() => {
    if (!enabled || !chatId || !config) return;
    const pending = readPendingDetachedTurn(chatId);
    if (!pending) return;
    const resumeKey = `${pending.chatId}|${pending.startedAt}`;
    if (resumedDetachedRef.current === resumeKey) return;
    resumedDetachedRef.current = resumeKey;

    let cancelled = false;
    const activeWorker = pending.workerId || workerId || initialWorker || '';
    const tenantId = pending.tenantId || config.effective_tenant_id || 'default';
    const seenActivity = new Set<string>();
    let activityLimit = ACTIVITY_FULL_LIMIT;
    setLoading(true);
    setThinking(false);

    const applyActivity = () => {
      void adminService
        .getPlaygroundChatActivity(chatId, activityLimit)
        .then((data) => {
          if (cancelled) return;
          activityLimit = ACTIVITY_POLL_LIMIT;
          const heartbeats: ChatMsg[] = [];
          const skew = data.server_ts != null ? Date.now() - data.server_ts : 0;
          for (const ev of data.events || []) {
            const toolName = String(ev.tool_name || '').trim();
            if (ev.kind !== 'tool' || !toolName) continue;
            // ts = event identity; content keys dropped identical repeats.
            const key =
              ev.ts != null
                ? `ts:${ev.ts}`
                : [ev.worker_id || '', toolName, ev.tool_phase || '', ev.elapsed_ms ?? '', ev.text || ''].join('|');
            if (seenActivity.has(key)) continue;
            seenActivity.add(key);
            const phase = mapSseToolPhase(ev.tool_phase);
            const elapsedMs =
              ev.elapsed_ms != null && Number.isFinite(Number(ev.elapsed_ms))
                ? Number(ev.elapsed_ms)
                : undefined;
            const eventAt = ev.ts != null ? ev.ts + skew : Date.now();
            const startedAt =
              elapsedMs != null ? eventAt - elapsedMs : ev.ts != null ? eventAt : pending.startedAt;
            heartbeats.push({
              role: 'heartbeat',
              text: toolHeartbeatDisplayText(toolName, phase, elapsedMs),
              heartbeatKind: 'tool',
              workerId: String(ev.worker_id || activeWorker || ''),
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
            });
          }
          if (!heartbeats.length) return;
          setMessages((prev) => {
            const next = [...prev];
            const userIdx = [...next]
              .map((m, i) => ({ m, i }))
              .reverse()
              .find(
                ({ m }) =>
                  m.role === 'user' &&
                  (m.text || '').trim() === pending.text.trim()
              )?.i;
            let insertAt = userIdx == null ? next.length : userIdx + 1;
            while (insertAt < next.length && next[insertAt]?.role === 'heartbeat') {
              insertAt += 1;
            }
            next.splice(insertAt, 0, ...heartbeats);
            return coalesceTrailingToolHeartbeats(next);
          });
        })
        .catch(() => undefined);
    };

    const finishFromHistory = (fromServer: ChatMsg[]) => {
      setMessages((prev) => {
        const ephemeral = mergeEphemeralHeartbeats(
          readEphemeralHeartbeats(chatId, activeWorker),
          filterEphemeralForWorker(collectEphemeralMessages(prev), activeWorker)
        );
        const mergedServer = preserveInFlightOptimisticTurn(
          fromServer,
          prev,
          pending.text
        );
        const withImages = preserveImagePreviewsFromPrevious(mergedServer, prev);
        return stripThinkingStatusHeartbeats(
          finalizeRunningToolHeartbeats(mergeHistoryWithEphemeral(withImages, ephemeral))
        );
      });
      clearPendingDetachedTurn(chatId);
      setLoading(false);
      setThinking(false);
    };

    let finished = false;
    const finishWithHistory = () =>
      adminService.getConversation(chatId, tenantId).then((data) => {
        if (cancelled || finished) return;
        finished = true;
        finishFromHistory(historyToChatMessages(data.messages, tenantId));
      });

    const checkCompletion = () =>
      // Gateway end marker (see runAdminChatTurn): history alone can't tell the
      // in-flight turn from the previous one.
      adminService.getPlaygroundChatActivity(chatId, ACTIVITY_POLL_LIMIT).then((activity) => {
        if (cancelled) return undefined;
        if (!(activity.events || []).some((ev) => ev.kind === 'turn_done')) return undefined;
        return finishWithHistory();
      });

    // Poll until the turn ends: a fixed schedule (last check at 10 min) left
    // long turns (sandbox runs of 15-20 min) stuck "running" forever.
    // ponytail: 2 s polling capped at DETACHED_RESUME_MAX_MS, then a final history
    // reload clears loading so the UI can never stay stuck.
    const DETACHED_RESUME_POLL_MS = 2_000;
    const DETACHED_RESUME_MAX_MS = 4 * 60 * 60_000;
    const resumeStartedAt = Date.now();
    let timer = 0;
    const tick = () => {
      if (cancelled || finished) return;
      applyActivity();
      void checkCompletion()
        .catch(() => undefined)
        .then(() => {
          if (cancelled || finished) return;
          if (Date.now() - resumeStartedAt >= DETACHED_RESUME_MAX_MS) {
            void finishWithHistory().catch(() => undefined);
            return;
          }
          timer = window.setTimeout(tick, DETACHED_RESUME_POLL_MS);
        });
    };
    timer = window.setTimeout(tick, 500);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [
    chatId,
    config,
    enabled,
    initialWorker,
    setLoading,
    setMessages,
    setThinking,
    workerId,
  ]);
}
