// Schmaler API-Client. Auth läuft im Web über ein httpOnly-Session-Cookie
// (vom Browser automatisch mitgesendet) — KEIN Token im localStorage mehr, damit
// es per XSS nicht ausgelesen werden kann. Die native APK nutzt weiterhin den
// Bearer-Header; das Backend akzeptiert beides.

// Fehler eines API-Aufrufs MIT HTTP-Status. So können Aufrufer zuverlässig auf
// den Status (z. B. 404) prüfen, statt den — lokalisierten — Fehlertext per
// Regex zu erraten.
export class ApiError extends Error {
  readonly status: number;
  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

async function req<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";

  const res = await fetch(`/api/v1${path}`, {
    method,
    headers,
    credentials: "same-origin", // sendet das httpOnly-Session-Cookie mit
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });

  if (res.status === 204) return undefined as T;
  const data = res.headers.get("content-type")?.includes("application/json")
    ? await res.json()
    : await res.text();
  if (!res.ok) {
    const detail = (data as { detail?: string })?.detail ?? String(data);
    throw new ApiError(res.status, detail || `HTTP ${res.status}`);
  }
  return data as T;
}

export const api = {
  get: <T>(p: string) => req<T>("GET", p),
  post: <T>(p: string, b?: unknown) => req<T>("POST", p, b),
  put: <T>(p: string, b?: unknown) => req<T>("PUT", p, b),
  patch: <T>(p: string, b?: unknown) => req<T>("PATCH", p, b),
  del: (p: string) => req<void>("DELETE", p),
};

// Text in die Zwischenablage — mit Fallback für http/LAN (kein Secure Context,
// dort ist navigator.clipboard nicht verfügbar): unsichtbares Textarea + execCommand.
export async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch { /* Fallback unten */ }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    ta.setAttribute("readonly", "");
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  } catch { return false; }
}

// Binaer-Download — Auth über das Session-Cookie (ein <a href> kann keinen
// Bearer setzen, das Cookie wird aber automatisch mitgesendet).
export async function download(path: string): Promise<void> {
  const res = await fetch(`/api/v1${path}`, { credentials: "same-origin" });
  if (!res.ok) {
    // Begründung des Servers weitergeben (z. B. „Virus gefunden … Download gesperrt").
    let detail = "";
    try { detail = ((await res.json()) as { detail?: string })?.detail ?? ""; } catch { /* kein JSON */ }
    throw new ApiError(res.status, detail || `HTTP ${res.status}`);
  }
  const blob = await res.blob();
  const cd = res.headers.get("content-disposition") || "";
  const m = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(cd);
  const name = m ? decodeURIComponent(m[1]) : "download";
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

// Anhang laden mit Virenscan (Einstellungen → Sicherheit): ist der Scanner gerade
// nicht erreichbar (503), nur nach ausdrücklicher Rückfrage ungeprüft laden.
// Ein gefundener Virus (403) lässt sich nicht übergehen.
export async function downloadAttachment(path: string, confirmUnchecked: (reason: string) => boolean): Promise<void> {
  try {
    await download(path);
  } catch (e) {
    if (e instanceof ApiError && e.status === 503 && confirmUnchecked(e.message)) {
      await download(path + (path.includes("?") ? "&" : "?") + "ungeprueft=true");
      return;
    }
    throw e;
  }
}

// ---- Typen ----
export type User = { id: number; username: string; display_name: string; role: string; is_active: boolean };
export type LoginResponse = {
  token_type: string; needs_totp: boolean; mfa_token: string;
};
export type TotpStatus = { enabled: boolean; backup_codes_remaining: number };
export type TotpSetup = { secret: string; otpauth_uri: string };
export type Note = {
  id: number; title: string; body: string; color: string; pinned: boolean;
  created_at: string; updated_at: string;
};
export type Account = {
  id: number; label: string; email: string; protocol: string;
  imap_host: string; imap_port: number; imap_ssl: boolean;
  // Leer = normale Zertifikatsprüfung; sonst SHA-256 des vertrauten Server-Zertifikats.
  imap_tls_fingerprint: string;
  smtp_host: string; smtp_port: number; smtp_starttls: boolean;
  auth_user: string; signature: string;
  // -1 = aus | 0 = sofort | N>0 = Mails älter als N Tage endgültig löschen
  spam_purge_days: number;
  trash_purge_days: number;
  strict_mode?: string;
};
/** Zertifikat des IMAP-Servers (POST /accounts/{id}/tls-certificate, ohne Login). */
export type TlsCertificate = {
  fingerprint: string; subject: string; issuer: string; not_after: string;
  ca_valid: boolean; ca_error: string;
};
/** Server-Version und Build-Kennung.
 *  Eigener Aufruf statt über `api.get`, weil /api/health bewusst OHNE /v1-Präfix
 *  und ohne Anmeldung erreichbar ist (Container-Healthcheck). */
export async function fetchHealth(): Promise<{ app: string; version: string; build: string }> {
  const r = await fetch("/api/health");
  if (!r.ok) throw new Error(`health ${r.status}`);
  return r.json();
}

export type MsgHeader = {
  uid: string; subject: string; from: string; date: string; seen: boolean; flagged: boolean;
  account_id?: number;
  uidvalidity?: number;
  snippet: string; has_attachments: boolean;
  /** Nur bei Volltext-Treffern gesetzt: Ordner, in dem die Mail liegt. Treffer
   *  können aus einem anderen Ordner stammen als dem gerade geöffneten. */
  folder?: string;
  /** Thread-Header für die Konversations-Gruppierung. Leer, wenn der Server sie
   *  (noch) nicht liefert — dann greift die Betreff-Heuristik. */
  message_id?: string; in_reply_to?: string; references?: string;
  /** Gesetzte IMAP-Keywords (Labels) der Nachricht. */
  labels?: string[];
};
/** Antwort der Volltextsuche (GET /mail/{id}/search). */
export type SearchResult = {
  items: MsgHeader[];
  folders_searched: number; folders_total: number;
  timed_out: boolean; truncated: boolean;
  total_count?: number; complete?: boolean; errors?: number; offset?: number;
};
export type Attachment = { index: number; filename: string; content_type: string; size: number };
export type AuthInfo = {
  spf: string | null; dkim: string | null; dmarc: string | null;
  verdict: string; self_spoof: boolean; from_domain: string; reasons: string[];
};
export type MsgDetail = MsgHeader & {
  to: string[]; message_id: string; text: string; html: string; attachments: Attachment[];
  auth?: AuthInfo | null;
  mdn_request?: string;   // Absender bittet um Lesebestätigung (Adresse), sonst leer
  /** Ein-Klick-Abmeldung (nur mit Schalter „Abmelden-Knopf"). */
  unsubscribe?: { available: boolean; verified: boolean; host: string } | null;
  /** Virenscan: auffällige Anhänge (nur mit Schalter „Virenscan"). */
  virus?: VirusFinding[];
};
export type VirusFinding = { index: number; filename: string; status: "infected" | "error" | "skipped" | string; signature: string };
/** Einstellungen → Sicherheit: sind Virenscanner/Spamfilter eingerichtet? */
export type SecurityStatus = {
  clamav: { configured: boolean; reachable: boolean; version: string };
  rspamd: { configured: boolean; reachable: boolean; learning: boolean };
};

export type CalEvent = {
  id: number; title: string; description: string; location: string;
  start: string; end: string; all_day: boolean;
  dav_account_id?: number | null;
  source_key?: string; source_name?: string; source_color?: string;
};
export type GcalCalendar = { id: string; name: string; primary: boolean; color?: string; writable?: boolean };
export type Contact = {
  id: number; first_name: string; last_name: string; email: string;
  phone: string; mobile: string; work_phone: string;
  organization: string; title: string; website: string;
  street: string; postal_code: string; city: string; country: string;
  notes: string; birthday: string | null; photo?: string;
};
/** Leichte E-Mail→Foto-Zuordnung für die Mail-Avatare. */
export type ContactAvatar = { email: string; photo: string };
export type Task = {
  id: number; title: string; notes: string; due: string | null;
  done: boolean; position: number;
};
export type MailTemplate = {
  id: number; name: string; subject: string; body: string;
  created_at: string; updated_at: string;
};
export type MailLabel = {
  id: number; name: string; color: string; keyword: string; created_at: string;
};
export type Identity = {
  id: number; account_id: number; name: string; email: string;
  signature: string; is_default: boolean;
};
export type ScheduledMail = {
  id: number; account_id: number; subject: string; to: string[];
  send_at: string; status: string; error: string; created_at: string;
};

export type DavKind = "caldav" | "carddav" | "ics" | "gcal";
export type DavAccount = {
  id: number; kind: DavKind; label: string; url: string;
  username: string; last_sync: string | null; last_status: string;
};
// Seit 1.96.0 liegt in der Datenbank nur noch der Hash des Feed-Tokens.
// Klartext (token) und die fertigen Abo-URLs kommen deshalb NUR in der Antwort
// direkt nach dem Erzeugen oder Rotieren. Danach sind sie leer und nur noch
// has_token/expires_at/last_used_at sind gefüllt — die UI muss damit umgehen
// können und dem Nutzer das Rotieren anbieten.
export type FeedToken = {
  token: string; calendar_url: string; contacts_url: string; dashboard_url: string;
  has_token: boolean; expires_at: string | null; last_used_at: string | null;
};
export type WriteToken = {
  write_token: string; has_write_token: boolean;
  expires_at: string | null; last_used_at: string | null;
};
export type Rule = {
  id: number; field: string; value: string; target_folder: string;
  mark_read: boolean; star: boolean; delete_msg: boolean; enabled: boolean; position: number;
  /** Wie oft die Regel zugeschlagen hat (seit 1.97.3). */
  hits?: number; last_hit_at?: string | null;
};
export type SyncResult = {
  ok: boolean; imported: number; updated: number; removed: number; error: string;
};
// Ordnerzähler je IMAP-Ordner. `special` markiert provider-einheitlich die Art
// des Sonderordners (SPECIAL-USE bzw. Backend-Heuristik):
//   "inbox"|"drafts"|"sent"|"spam"|"trash"|"archive" = einheitliche Sondergruppe (oben),
//   "all"     = Gmail „Alle Nachrichten" (als normaler Ordner führen, NICHT oben),
//   "noselect"= nicht-selektierbarer Container (z. B. Gmail „[Gmail]") -> auflösen,
//   ""        = normaler Ordner (dann greift die Namens-Heuristik im Frontend).
export type FolderCount = { name: string; unseen: number; total: number; special?: string };
export type MigrateFolder = { source: string; dest: string; count: number; copied: number; skipped: number; remaining?: number };
export type MigrateResult = { folders: MigrateFolder[]; errors: string[]; dry_run: boolean; complete?: boolean };
export type TransferResult = { copied: number; skipped: number; deleted: number; errors: string[] };
