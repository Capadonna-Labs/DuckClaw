/** Conversación admin activa (compartida Playground + burbuja). */

const ACTIVE_CONV_KEY = 'duckclaw-admin-active-conv';

function activeConversationKey(tenantId?: string): string {
  const tid = (tenantId || '').trim();
  return tid ? `${ACTIVE_CONV_KEY}:${tid}` : ACTIVE_CONV_KEY;
}

export function readActiveConversationId(tenantId?: string): string | null {
  if (typeof window === 'undefined') return null;
  try {
    const v = localStorage.getItem(activeConversationKey(tenantId));
    if (v?.trim()) return v.trim();
    if (tenantId) {
      return localStorage.getItem(ACTIVE_CONV_KEY)?.trim() || null;
    }
    return v?.trim() || null;
  } catch {
    return null;
  }
}

export function writeActiveConversationId(sessionId: string | null, tenantId?: string): void {
  if (typeof window === 'undefined') return;
  try {
    const key = activeConversationKey(tenantId);
    if (sessionId?.trim()) {
      localStorage.setItem(key, sessionId.trim());
    } else {
      localStorage.removeItem(key);
    }
  } catch {
    /* ignore quota */
  }
}

// Where the user was, so an iOS relaunch (start_url /login) reopens it instead of the
// conversation list. The open chat is kept apart: the playground drops ?conversation= from the URL.
const LAST_PATH_KEY = 'duckclaw-admin-last-path';
const LAST_OPEN_CONV_KEY = 'duckclaw-admin-last-open-conv';

function storeOrClear(key: string, value: string | null): void {
  if (typeof window === 'undefined') return;
  try {
    if (value) localStorage.setItem(key, value);
    else localStorage.removeItem(key);
  } catch {
    /* ignore quota */
  }
}

export function writeLastAdminPath(pathname: string): void {
  if (pathname.startsWith('/')) storeOrClear(LAST_PATH_KEY, pathname);
}

/** The conversation open in the playground chat view, or null on the list. */
export function writeLastOpenConversation(sessionId: string | null): void {
  storeOrClear(LAST_OPEN_CONV_KEY, sessionId?.trim() || null);
}

export function readLastAdminLocation(): string | null {
  if (typeof window === 'undefined') return null;
  try {
    const path = localStorage.getItem(LAST_PATH_KEY) || '';
    if (!path.startsWith('/') || path === '/login') return null;
    const conv = localStorage.getItem(LAST_OPEN_CONV_KEY) || '';
    return path === '/playground' && conv ? `/playground?conversation=${encodeURIComponent(conv)}` : path;
  } catch {
    return null;
  }
}

/** Sección admin para metadatos (filtro inbox). */
export function sectionFromPath(pathname: string): string {
  const slug = pathname.replace(/^\/+|\/+$/g, '').replace(/\//g, '-') || 'root';
  if (!slug || slug === 'root') return 'root';
  if (slug === 'playground' || slug.startsWith('playground')) return 'playground';
  if (slug.startsWith('kanban')) return 'kanban';
  if (slug.startsWith('vnc')) return 'vnc';
  if (slug.startsWith('train')) return 'train';
  if (slug.startsWith('admin-')) {
    const rest = slug.slice('admin-'.length);
    return rest.split('-')[0] || 'admin';
  }
  return slug.split('-')[0] || 'other';
}
