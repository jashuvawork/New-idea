// Control password for the server's change requests (owner, Dec 27).
//
// The backend locks POST/PUT/PATCH/DELETE under /api/ when ADMIN_API_KEY is set. This wraps
// window.fetch once: change requests to /api/ carry X-Admin-Key from this browser's storage;
// on a 401 "admin_password_required" it asks for the password once, saves it and retries.
// Reads (GET) and the live stream are untouched. With the lock off nothing changes.

const STORAGE_KEY = 'nq-admin-key';
const HEADER = 'X-Admin-Key';
const LOCK_DETAIL = 'admin_password_required';
const WRITE_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

function readKey(): string {
  try {
    return window.localStorage.getItem(STORAGE_KEY) || '';
  } catch {
    return '';
  }
}

function saveKey(value: string): void {
  try {
    if (value) window.localStorage.setItem(STORAGE_KEY, value);
    else window.localStorage.removeItem(STORAGE_KEY);
  } catch {
    /* private mode: the key lives only for this request */
  }
}

export function clearAdminKey(): void {
  saveKey('');
}

function requestUrl(input: RequestInfo | URL): string {
  if (typeof input === 'string') return input;
  if (input instanceof URL) return input.href;
  return input.url;
}

// Only our own backend gets the password: this site, or the configured API host.
function ownOrigins(): Set<string> {
  const origins = new Set<string>([window.location.origin]);
  const apiBase = import.meta.env.VITE_API_URL;
  if (apiBase) {
    try {
      origins.add(new URL(apiBase, window.location.href).origin);
    } catch {
      /* ignore a malformed VITE_API_URL */
    }
  }
  return origins;
}

function isLockedRequest(input: RequestInfo | URL, init?: RequestInit): boolean {
  const method = String(init?.method || (input instanceof Request ? input.method : 'GET')).toUpperCase();
  if (!WRITE_METHODS.has(method)) return false;
  try {
    const url = new URL(requestUrl(input), window.location.href);
    return ownOrigins().has(url.origin) && url.pathname.startsWith('/api/');
  } catch {
    return false;
  }
}

function withKey(input: RequestInfo | URL, init: RequestInit | undefined, key: string): RequestInit {
  const headers = new Headers(init?.headers ?? (input instanceof Request ? input.headers : undefined));
  if (key) headers.set(HEADER, key);
  return { ...init, headers };
}

async function isPasswordRefusal(res: Response): Promise<boolean> {
  if (res.status !== 401) return false;
  try {
    const body = await res.clone().json();
    return body?.detail === LOCK_DETAIL;
  } catch {
    return false;
  }
}

let installed = false;

export function installAdminKeyFetch(): void {
  if (installed || typeof window === 'undefined' || typeof window.fetch !== 'function') return;
  installed = true;
  const originalFetch = window.fetch.bind(window);

  window.fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    if (!isLockedRequest(input, init)) return originalFetch(input, init);
    // Keep an unread copy of a Request so a retry can resend its body.
    const retryInput = input instanceof Request ? input.clone() : input;
    const res = await originalFetch(input, withKey(input, init, readKey()));
    if (!(await isPasswordRefusal(res))) return res;

    const entered = window.prompt(
      readKey() ? 'Control password was not accepted. Enter it again:' : 'Enter the control password:',
    );
    if (!entered || !entered.trim()) return res;
    saveKey(entered.trim());
    const retry = await originalFetch(retryInput, withKey(retryInput, init, entered.trim()));
    if (await isPasswordRefusal(retry)) clearAdminKey();
    return retry;
  };
}
