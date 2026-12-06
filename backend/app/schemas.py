"""Pydantic-Schemas für Requests/Responses.

Wichtig: Response-Schemas geben NIE secret_enc oder Passwörter aus.
"""
from __future__ import annotations

import datetime as dt
from typing import Literal

from pydantic import BaseModel, EmailStr, Field, field_serializer, field_validator

from .core.fingerprint import normalize_fingerprint
from .models import DavKind, Protocol, Role


# ---- Auth ----------------------------------------------------------------
class SetupRequest(BaseModel):
    username: str
    password: str = Field(min_length=8)
    display_name: str = ""
    admin_token: str = ""  # falls per Env gesetzt


class LoginRequest(BaseModel):
    username: str
    password: str


class PasswordChange(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8)


class PasswordReset(BaseModel):
    """Admin setzt das Passwort eines Users zurück. Im Body (NICHT als Query-
    Parameter), damit das Passwort nicht in Server-/Proxy-Logs landet."""
    new_password: str = Field(min_length=8)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class LoginResponse(BaseModel):
    """Login-Antwort: entweder fertiges Token ODER 2FA-Anforderung.

    Bei aktiver 2FA bleibt access_token leer, needs_totp=True und mfa_token trägt
    den kurzlebigen Zwischen-Token für POST /auth/login/totp.
    """
    access_token: str = ""
    token_type: str = "bearer"
    needs_totp: bool = False
    mfa_token: str = ""


class TotpLoginRequest(BaseModel):
    mfa_token: str
    code: str  # 6-stelliger TOTP-Code ODER Backup-Code (XXXX-XXXX)


class TotpStatusOut(BaseModel):
    enabled: bool
    backup_codes_remaining: int = 0


class TotpSetupOut(BaseModel):
    """Antwort auf Einrichtungsstart: Secret (manuell) + otpauth-URI (QR)."""
    secret: str
    otpauth_uri: str


class TotpEnableRequest(BaseModel):
    code: str  # zur Bestätigung, dass die App korrekt eingerichtet ist


class TotpEnableOut(BaseModel):
    backup_codes: list[str]  # nur EINMAL sichtbar – Nutzer muss sie sichern
    access_token: str = ""


class TotpDisableRequest(BaseModel):
    password: str  # zur Sicherheit erneute Passworteingabe


class UserOut(BaseModel):
    created_at: dt.datetime | None = None
    id: int
    username: str
    display_name: str
    role: Role
    is_active: bool


# ---- Admin: User anlegen -------------------------------------------------
class UserCreate(BaseModel):
    username: str
    password: str = Field(min_length=8)
    display_name: str = ""
    role: Role = Role.user


# ---- Mailkonten ----------------------------------------------------------
class AccountCreate(BaseModel):
    label: str = ""
    email: EmailStr
    protocol: Protocol = Protocol.imap
    imap_host: str = ""
    imap_port: int = 993
    imap_ssl: bool = True
    # Leer = normale Zertifikatspruefung; sonst SHA-256 des Server-Zertifikats.
    imap_tls_fingerprint: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_starttls: bool = True
    auth_user: str = ""
    password: str  # Klartext nur im Request; wird verschlüsselt gespeichert

    @field_validator("protocol")
    @classmethod
    def implemented_protocol(cls, value: Protocol) -> Protocol:
        if value != Protocol.imap:
            raise ValueError("POP3 wird derzeit nicht unterstützt; bitte ein IMAP-Konto verwenden")
        return value

    @field_validator("imap_tls_fingerprint")
    @classmethod
    def valid_fingerprint(cls, value: str) -> str:
        return normalize_fingerprint(value)


class AccountOut(BaseModel):
    id: int
    label: str
    email: str
    protocol: Protocol
    imap_host: str
    imap_port: int
    imap_ssl: bool = True
    imap_tls_fingerprint: str = ""
    smtp_host: str
    smtp_port: int
    smtp_starttls: bool = True
    auth_user: str = ""
    signature: str = ""
    spam_purge_days: int = -1
    trash_purge_days: int = -1
    strict_mode: str = "off"


class TlsCertificateOut(BaseModel):
    """Vom IMAP-Server gelieferte Zertifikatsdaten (ohne dass ein Login lief)."""
    fingerprint: str      # SHA-256, 64 hex, klein
    subject: str
    issuer: str
    not_after: str        # ISO-8601, UTC
    ca_valid: bool        # wuerde die normale CA-/Hostname-Pruefung bestehen?
    ca_error: str = ""


class AccountUpdate(BaseModel):
    """Änderbare Felder eines Kontos. Alles optional (Patch-Semantik).

    password: nur setzen, wenn die Zugangsdaten geändert werden sollen –
    wird dann verschlüsselt in secret_enc abgelegt (kein direktes Feld).
    """
    label: str | None = None
    email: EmailStr | None = None
    protocol: Protocol | None = None
    imap_host: str | None = None
    imap_port: int | None = None
    imap_ssl: bool | None = None
    # "" = Pinning entfernen (zurueck zur normalen Pruefung).
    imap_tls_fingerprint: str | None = None
    smtp_host: str | None = None
    smtp_port: int | None = None
    smtp_starttls: bool | None = None
    auth_user: str | None = None
    signature: str | None = None
    password: str | None = None
    # -1 = aus | 0 = sofort | N>0 = Mails älter als N Tage endgültig löschen
    spam_purge_days: int | None = Field(default=None, ge=-1, le=3650)
    trash_purge_days: int | None = Field(default=None, ge=-1, le=3650)
    # Strenger Modus: "off" | "suspect" (Mittelweg) | "strict"
    strict_mode: Literal["off", "suspect", "strict"] | None = None

    @field_validator("protocol")
    @classmethod
    def implemented_protocol(cls, value: Protocol | None) -> Protocol | None:
        if value != Protocol.imap:
            raise ValueError("Nur IMAP wird unterstützt")
        return value

    @field_validator("imap_tls_fingerprint")
    @classmethod
    def valid_fingerprint(cls, value: str | None) -> str | None:
        return None if value is None else normalize_fingerprint(value)


# ---- Mail ----------------------------------------------------------------
class MessageHeader(BaseModel):
    uid: str
    uidvalidity: int = 0
    folder: str = ""
    subject: str
    from_: str = Field(alias="from")
    date: str
    seen: bool
    flagged: bool
    snippet: str = ""
    has_attachments: bool = False
    # Thread-Header für die Konversations-Ansicht (leer, wenn der Server sie nicht
    # liefert oder ein Altbestand sie noch nicht nachgetragen hat).
    message_id: str = ""
    in_reply_to: str = ""
    references: str = ""
    # Gesetzte IMAP-Keywords (Labels) der Nachricht.
    labels: list[str] = []

    model_config = {"populate_by_name": True}


class UnifiedHeader(MessageHeader):
    """Kopfzeile im Unified-Inbox-Aggregat: wie MessageHeader, aber mit Konto-Zuordnung,
    damit das Frontend die Mail dem richtigen Konto zum Öffnen/Antworten zuweisen kann."""
    account_id: int
    account_label: str = ""


class AttachmentMeta(BaseModel):
    """Metadaten eines empfangenen Anhangs (ohne Bytes; Download separat)."""
    index: int
    filename: str
    content_type: str = ""
    size: int = 0


class AuthInfo(BaseModel):
    """Echtheits-/Spoofing-Check aus den Authentifizierungs-Headern."""
    spf: str | None = None
    dkim: str | None = None
    dmarc: str | None = None
    verdict: str = "unknown"        # pass | fail | unknown
    self_spoof: bool = False        # gibt vor, vom eigenen Konto zu kommen, ist es aber nicht
    from_domain: str = ""
    reasons: list[str] = []
    analysis_version: int = 2


class UnsubscribeInfo(BaseModel):
    """Ein-Klick-Abmeldung (RFC 8058) - nur, wenn die Mail sie anbietet."""
    available: bool = False
    verified: bool = False          # Echtheit des Absenders bestätigt (DMARC pass)
    host: str = ""                  # Ziel des Abmelde-Aufrufs, zur Anzeige


class VirusFinding(BaseModel):
    """Ergebnis des Virenscans für einen Anhang (nur Auffälliges)."""
    index: int
    filename: str = ""
    status: str = ""                # infected | error | skipped
    signature: str = ""             # z. B. "Win.Test.EICAR_HDB-1"


class MessageDetail(MessageHeader):
    to: list[str] = []
    message_id: str = ""
    text: str = ""
    html: str = ""
    attachments: list[AttachmentMeta] = []
    auth: AuthInfo | None = None
    mdn_request: str = ""           # Adresse aus "Disposition-Notification-To" (Lesebestätigung angefordert)
    # Ein-Klick-Abmeldung (RFC 8058), nur bei eingeschaltetem sec_unsubscribe.
    unsubscribe: UnsubscribeInfo | None = None
    # Virenscan der Anhänge (sec_virus_scan): Befund je Anhang-Index.
    virus: list[VirusFinding] = []


# Server-seitige Obergrenze für die Anhang-Gesamtgröße (Summe der base64-Längen).
# Spiegelt die 20-MB-Rohdaten-Regel des Frontends mit Puffer für den ~33 %-base64-
# Overhead. Durchgesetzt in api/mail.py (send/draft) mit HTTP 413; ein größeres
# rohes Request wird schon von der Middleware in main.py abgewiesen.
MAX_ATTACHMENTS_B64_BYTES = 25 * 1024 * 1024  # ~25 MB


class AttachmentIn(BaseModel):
    """Anhang im Sende-Request: Inhalt als base64 (ggf. mit data:-Präfix)."""
    filename: str
    content_type: str = "application/octet-stream"
    content_b64: str


class SendRequest(BaseModel):
    to: list[EmailStr]
    subject: str = ""
    body: str = ""                 # Plaintext-Teil (immer)
    html: str = ""                 # optionaler HTML-Teil (Rich-Text)
    cc: list[EmailStr] = []
    bcc: list[EmailStr] = []
    in_reply_to: str = ""
    read_receipt: bool = False     # Lesebestätigung anfordern
    delivery_receipt: bool = False  # Empfangsbestätigung anfordern
    from_addr: str = ""            # optional: Absender-Alias (muss zu einer Identität passen)
    from_name: str = ""            # optional: Anzeigename für den From-Header
    attachments: list[AttachmentIn] = []


# ---- Filterregeln --------------------------------------------------------
# reply_to / list_id (seit 1.97.3): Merkmale, die Spammer seltener wechseln als die
# Absenderadresse - Antwort-Adresse und Newsletter-Kennung (List-Id-Header).
RuleField = Literal["from", "from_domain", "to", "subject", "reply_to", "list_id"]


class RuleCreate(BaseModel):
    field: RuleField = "from"
    value: str
    target_folder: str = ""
    mark_read: bool = False
    star: bool = False
    delete_msg: bool = False


class MigrateRequest(BaseModel):
    """Postfach-Migration: komplettes Quellkonto (alle Ordner) → Zielkonto."""
    dest_account_id: int
    target_prefix: str = ""              # optionaler Ziel-Elternordner (z. B. "Synology")
    dry_run: bool = True
    limit: int = Field(default=5000, ge=1, le=50000)  # max. Mails pro Ordner/Lauf


class TransferRequest(BaseModel):
    """Einzelne Mails (uids) oder ganzen Ordner (uids=None) in ein ANDERES Konto
    kopieren/verschieben."""
    source_folder: str = "INBOX"
    uids: list[str] | None = None        # None = ganzer Ordner
    uidvalidity: int | None = Field(default=None, ge=1, le=4294967295)
    dest_account_id: int
    dest_folder: str
    move: bool = False                   # True = nach Kopie aus Quelle löschen
    limit: int = Field(default=2000, ge=1, le=50000)


class BatchRequest(BaseModel):
    """Mehrere Mails desselben Ordners in einem Rutsch löschen/verschieben."""
    folder: str = "INBOX"
    uids: list[str]
    uidvalidity: int | None = Field(default=None, ge=1, le=4294967295)
    dest: str | None = None              # Zielordner (nur beim Verschieben)


class RuleUpdate(BaseModel):
    """Teil-Update einer Regel (Bearbeiten). Nur gesetzte Felder werden geändert."""
    field: RuleField | None = None
    value: str | None = None
    target_folder: str | None = None
    mark_read: bool | None = None
    star: bool | None = None
    delete_msg: bool | None = None
    enabled: bool | None = None


class RuleOut(BaseModel):
    id: int
    field: str
    value: str
    target_folder: str
    mark_read: bool
    star: bool
    delete_msg: bool
    enabled: bool
    position: int
    hits: int = 0
    last_hit_at: dt.datetime | None = None


class BlockSenderRequest(BaseModel):
    """Absender blockieren: legt eine Lösch-Regel an und räumt optional die schon
    vorhandenen Mails dieses Absenders sofort weg."""
    sender: str                          # E-Mail-Adresse oder Anzeigename (Teilstring)
    by_domain: bool = False              # True = ganze Absender-Domain blockieren
    delete_existing: bool = True         # vorhandene Mails sofort endgültig löschen


class BlockSenderResult(BaseModel):
    rule: RuleOut
    deleted: int                         # sofort entfernte vorhandene Mails


# ---- Notizen -------------------------------------------------------------
class NoteCreate(BaseModel):
    title: str = ""
    body: str = ""
    color: str = ""
    pinned: bool = False


class NoteUpdate(BaseModel):
    title: str | None = None
    body: str | None = None
    color: str | None = None
    pinned: bool | None = None


class NoteSummary(BaseModel):
    id: int
    title: str
    color: str
    pinned: bool
    created_at: dt.datetime
    updated_at: dt.datetime


class NoteOut(NoteSummary):
    body: str


# ---- Vorlagen / Textbausteine -------------------------------------------
class TemplateCreate(BaseModel):
    name: str = ""
    subject: str = ""
    body: str = ""


class TemplateUpdate(BaseModel):
    name: str | None = None
    subject: str | None = None
    body: str | None = None


class TemplateOut(BaseModel):
    id: int
    name: str
    subject: str
    body: str
    created_at: dt.datetime
    updated_at: dt.datetime


# ---- Absender-Identitäten / Aliase --------------------------------------
class IdentityCreate(BaseModel):
    account_id: int
    name: str = ""
    email: EmailStr
    signature: str = ""
    is_default: bool = False


class IdentityUpdate(BaseModel):
    name: str | None = None
    email: EmailStr | None = None
    signature: str | None = None
    is_default: bool | None = None


class IdentityOut(BaseModel):
    id: int
    account_id: int
    name: str
    email: str
    signature: str
    is_default: bool


# ---- Abwesenheitsnotiz ----------------------------------------------------
class VacationOut(BaseModel):
    account_id: int
    enabled: bool
    subject: str
    body: str
    start_date: str
    end_date: str
    interval_days: int


class VacationUpdate(BaseModel):
    enabled: bool | None = None
    subject: str | None = Field(default=None, max_length=200)
    body: str | None = Field(default=None, max_length=5000)
    start_date: str | None = Field(default=None, max_length=10)
    end_date: str | None = Field(default=None, max_length=10)
    interval_days: int | None = Field(default=None, ge=1, le=90)


# ---- Labels / Schlagworte -----------------------------------------------
class LabelCreate(BaseModel):
    name: str = ""
    color: str = ""


class LabelUpdate(BaseModel):
    name: str | None = None
    color: str | None = None


class LabelOut(BaseModel):
    id: int
    name: str
    color: str
    keyword: str
    created_at: dt.datetime


# ---- Später senden / Schedule Send --------------------------------------
class ScheduleCreate(SendRequest):
    send_at: dt.datetime            # ISO 8601 (mit oder ohne Zeitzone)


class ScheduledOut(BaseModel):
    id: int
    account_id: int
    subject: str
    to: list[str]
    send_at: dt.datetime
    status: str
    error: str
    created_at: dt.datetime


# ---- Kalender -----------------------------------------------------------
class EventCreate(BaseModel):
    title: str = ""
    description: str = ""
    location: str = ""
    start: dt.datetime
    end: dt.datetime
    all_day: bool = False
    # Optionales Ziel: in welches externe Konto (nur Google/gcal) der Termin
    # zurückgeschrieben wird. None = rein lokaler Termin (altes Verhalten).
    dav_account_id: int | None = None
    gcal_calendar_id: str = ""   # leer = Hauptkalender (primary)


class EventUpdate(BaseModel):
    title: str | None = None
    description: str | None = None
    location: str | None = None
    start: dt.datetime | None = None
    end: dt.datetime | None = None
    all_day: bool | None = None
    # Ziel-Kalender wechseln (nur wenn mitgeschickt). dav_account_id=None → lokal,
    # sonst Google-Konto + (optional) Kalender-ID. Leer = Hauptkalender.
    dav_account_id: int | None = None
    gcal_calendar_id: str | None = None


class EventOut(BaseModel):
    created_at: dt.datetime | None = None
    id: int
    title: str
    description: str
    location: str
    start: dt.datetime
    end: dt.datetime
    all_day: bool
    # Herkunft: gesetzt, wenn der Termin zu einem externen Konto gehört
    # (Google). Das Frontend markiert solche Termine und schreibt Änderungen
    # zurück.
    dav_account_id: int | None = None
    # Quell-Kalender (für Farben/Filter pro Unterkalender):
    source_key: str = ""
    source_name: str = ""
    source_color: str = ""

    @field_serializer("start", "end")
    def _serialize_utc(self, value: dt.datetime) -> str:
        """Store hält naive UTC → explizit mit ``Z`` ausgeben, damit das
        Frontend (new Date(...)) die Zeit korrekt als UTC liest und lokal anzeigt."""
        base = value.replace(tzinfo=None) if value.tzinfo else value
        return base.isoformat(timespec="seconds") + "Z"


class GcalCalendarOut(BaseModel):
    """Ein Google-Kalender (für Filter + Ziel-Auswahl). ``writable`` = beschreibbar
    (owner/writer) → nur solche taugen als Ziel beim Anlegen."""
    id: str
    name: str
    primary: bool = False
    color: str = ""
    writable: bool = False


# ---- Kontakte -----------------------------------------------------------
class ContactCreate(BaseModel):
    extra_emails: list[str] = Field(default_factory=list, max_length=200)
    extra_phones: list[str] = Field(default_factory=list, max_length=200)
    first_name: str = ""
    last_name: str = ""
    email: str = ""
    phone: str = ""
    mobile: str = ""
    work_phone: str = ""
    organization: str = ""
    title: str = ""
    website: str = ""
    street: str = ""
    postal_code: str = ""
    city: str = ""
    country: str = ""
    notes: str = ""
    photo: str = ""
    birthday: dt.date | None = None


class ContactUpdate(BaseModel):
    expected_updated_at: dt.datetime | None = None
    extra_emails: list[str] | None = Field(default=None, max_length=200)
    extra_phones: list[str] | None = Field(default=None, max_length=200)
    first_name: str | None = None
    last_name: str | None = None
    email: str | None = None
    phone: str | None = None
    mobile: str | None = None
    work_phone: str | None = None
    organization: str | None = None
    title: str | None = None
    website: str | None = None
    street: str | None = None
    postal_code: str | None = None
    city: str | None = None
    country: str | None = None
    notes: str | None = None
    photo: str | None = None
    birthday: dt.date | None = None


class ContactOut(BaseModel):
    extra_emails: list[str] = []
    extra_phones: list[str] = []
    updated_at: dt.datetime
    dav_account_id: int | None = None
    id: int
    first_name: str
    last_name: str
    email: str
    phone: str
    mobile: str = ""
    work_phone: str = ""
    organization: str
    title: str = ""
    website: str = ""
    street: str = ""
    postal_code: str = ""
    city: str = ""
    country: str = ""
    notes: str
    photo: str = ""
    birthday: dt.date | None = None


class ContactAvatarOut(BaseModel):
    """Leichte E-Mail→Foto-Zuordnung für die Avatare in der Mailliste."""
    email: str
    photo: str


# ---- Aufgaben / Tasks ----------------------------------------------------
class TaskCreate(BaseModel):
    title: str = ""
    notes: str = ""
    due: dt.date | None = None


class TaskUpdate(BaseModel):
    title: str | None = None
    notes: str | None = None
    due: dt.date | None = None
    done: bool | None = None
    position: int | None = None


class TaskOut(BaseModel):
    id: int
    title: str
    notes: str
    due: dt.date | None
    done: bool
    position: int


# ---- DAV-Konten (externe CalDAV/CardDAV-Quellen) ------------------------
class DavAccountCreate(BaseModel):
    kind: DavKind = DavKind.caldav
    label: str = ""
    url: str
    username: str = ""
    password: str  # Klartext nur im Request; wird verschlüsselt gespeichert


class DavAccountUpdate(BaseModel):
    """Änderbare Felder eines DAV-Kontos (Patch-Semantik, alles optional).

    password: nur setzen, wenn die Zugangsdaten geändert werden sollen –
    leer/weggelassen lässt das gespeicherte Passwort unverändert.
    """
    label: str | None = None
    url: str | None = None
    username: str | None = None
    password: str | None = None


class DavAccountOut(BaseModel):
    id: int
    kind: DavKind
    label: str
    url: str
    username: str
    last_sync: dt.datetime | None
    last_status: str


class DavDiscoverRequest(BaseModel):
    """Auto-Erkennung: Server-Basis-URL + Zugang → Liste der Collections."""
    kind: DavKind = DavKind.caldav
    url: str               # Server-Basis (z. B. https://caldav.web.de)
    username: str = ""
    password: str          # Klartext nur im Request, wird NICHT gespeichert


class DiscoveredCollection(BaseModel):
    url: str
    name: str


class BirthdayCalIn(BaseModel):
    """Welcher Google-Kalender bekommt die Geburtstage (leer/None = aus)."""
    dav_account_id: int | None = None
    gcal_calendar_id: str = ""


class BirthdayCalOut(BaseModel):
    dav_account_id: int | None = None
    gcal_calendar_id: str = ""


class TranslateRequest(BaseModel):
    text: str
    target: str = "de"
    source: str = "auto"


class TranslateResponse(BaseModel):
    translated: str
    source: str = ""          # erkannte Ausgangssprache


class GoogleCalCreate(BaseModel):
    """Google-Kalender via OAuth (refresh_token-Verfahren). Klartext nur im
    Request; client_secret + refresh_token werden verschlüsselt gespeichert."""
    email: str
    client_id: str
    client_secret: str
    refresh_token: str
    label: str = ""


class SyncResult(BaseModel):
    ok: bool
    imported: int = 0      # neu angelegt
    updated: int = 0       # aktualisiert
    removed: int = 0       # lokal entfernt, weil in Quelle verschwunden
    error: str = ""


# ---- Push (ntfy) --------------------------------------------------------
class PushConfigIn(BaseModel):
    ntfy_url: str = ""
    topic: str = ""
    enabled: bool = True
    # None = unveraendert lassen (aeltere App/WebUI schicken das Feld nicht).
    ntfy_details: bool | None = None


class PushConfigOut(BaseModel):
    enabled: bool
    ntfy_url: str
    topic: str
    ntfy_details: bool = False


class FolderNotifyIn(BaseModel):
    account_id: int
    # vollständige Liste der zu benachrichtigenden Ordner
    folders: list[str] = Field(default=[], max_length=500)

    @field_validator("folders")
    @classmethod
    def _ordnernamen(cls, v: list[str]) -> list[str]:
        # Die Namen gehen später als IMAP-Argumente über den Socket - Steuerzeichen
        # (CR/LF) gar nicht erst speichern, nicht erst beim Poll scheitern.
        for name in v:
            if len(name) > 1000 or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name):
                raise ValueError("Ordnername enthält ungültige Zeichen")
        return v


class DeviceTokenIn(BaseModel):
    token: str = Field(max_length=4096)
    platform: str = "android"
    session_id: str = Field(default="", max_length=128)
    # Oeffentlicher Geraete-Schluessel fuer die verschluesselte Push-Vorschau.
    preview_key: str = Field(default="", max_length=1024)


# ---- Export-Feed-Token --------------------------------------------------
class FeedTokenOut(BaseModel):
    # Klartext-Token und Abo-URLs gibt es seit 1.96.0 NUR unmittelbar nach dem
    # Erzeugen/Rotieren (in der DB liegt nur der Hash). Sonst sind sie leer und
    # has_token sagt der UI: Token existiert, kann aber nur noch rotiert werden.
    token: str = ""
    calendar_url: str = ""
    contacts_url: str = ""
    dashboard_url: str = ""   # gebündelte Mail-Übersicht für ein externes Dashboard
    has_token: bool = False
    expires_at: dt.datetime | None = None
    last_used_at: dt.datetime | None = None


class WriteTokenOut(BaseModel):
    write_token: str = ""   # Schreib-Token fürs Dashboard/Kalender-Widget (nicht in Abo-URLs)
    has_write_token: bool = False
    expires_at: dt.datetime | None = None
    last_used_at: dt.datetime | None = None
