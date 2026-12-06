"""Datenbankmodelle (SQLModel). Eine Tabelle pro Klasse.

Sicherheits-Hinweis: MailAccount.secret_enc enthält die VERSCHLÜSSELTEN
Zugangsdaten des fremden Postfachs. Niemals im Klartext speichern oder ausgeben.
"""
from __future__ import annotations

import datetime as dt
import secrets
from enum import Enum
from sqlalchemy import Column, JSON, UniqueConstraint

from sqlmodel import Field, SQLModel

from .core.encrypted_types import EncryptedText


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


# Oeffentlicher Name fuer denselben Zeitstempel: alle DB-Zeitstempel sind UTC.
# Andere Module (api/feeds.py, core/db.py) sollen nicht auf den privaten Namen
# zugreifen muessen.
utc_now = _now


class Role(str, Enum):
    admin = "admin"
    user = "user"


class Protocol(str, Enum):
    imap = "imap"
    pop3 = "pop3"


class DavKind(str, Enum):
    caldav = "caldav"
    carddav = "carddav"
    ics = "ics"          # read-only Abo einer einzelnen iCal-Feed-URL (z. B. Google secret .ics)
    gcal = "gcal"        # Google-Kalender via OAuth (CalDAV mit Bearer-Token)


class User(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    username: str = Field(index=True, unique=True)  # i. d. R. E-Mail
    display_name: str = ""
    password_hash: str
    role: Role = Field(default=Role.user)
    is_active: bool = True
    # Sitzungs-Widerruf (Durchsicht 2026-09-27, Befund 4): die Version wandert
    # als Claim "tv" in jedes JWT und wird bei jedem Request gegen diesen Wert
    # geprueft. Erhoehen = alle bisher ausgegebenen JWTs sind ungueltig
    # (Passwortwechsel, 2FA abschalten, "ueberall abmelden").
    # WICHTIG: Bestands-JWTs haben den Claim nicht und gelten als Version 0 -
    # Altbestände erhalten durch die additive Migration weiterhin Version 0.
    # Neue Konten starten zufällig: ein wiederverwendeter Benutzername darf
    # niemals die alten Tokens eines inzwischen gelöschten Users übernehmen.
    token_version: int = Field(default_factory=lambda: secrets.randbelow(2**62) + 1)
    # 2FA (TOTP). secret ist Fernet-VERSCHLÜSSELT, solange totp_enabled.
    # totp_last_step verhindert Replay (jeder Zeitschritt nur einmal nutzbar).
    totp_secret: str = ""
    totp_enabled: bool = False
    totp_last_step: int = 0
    # Geburtstage-Kalender: in welchen Google-Kalender die Geburtstage aus den
    # Kontakten als jährliche Termine geschrieben werden (leer = aus).
    bday_cal_account_id: int | None = None
    bday_cal_id: str = ""
    # In WebUI/App ausgeblendete Kalender (JSON-Array von Quell-Keys, z. B. Google-
    # Kalender-IDs). Server-seitig, damit WebUI und App denselben Stand teilen.
    hidden_cals: str = ""
    # Geräteübergreifende Oberflächen-Einstellungen (JSON-Objekt), damit WebUI und
    # App denselben Stand teilen — siehe api/settings.py für die erlaubten Schlüssel.
    # Bewusst NUR für Einstellungen, die überall gleich sein sollen; gerätespezifische
    # (Textgröße, Auto-Abruf, Design) bleiben lokal beim Client.
    ui_settings: str = ""
    created_at: dt.datetime = Field(default_factory=_now)


class EntitySequence(SQLModel, table=True):
    """High-water marks überleben Löschungen: keine ID-Wiederverwendung."""

    name: str = Field(primary_key=True)
    last_id: int = 0


class RevokedToken(SQLModel, table=True):
    """Persistenter Widerruf genau einer Sitzung, nur bis zum JWT-Ablauf."""

    token_hash: str = Field(primary_key=True)
    user_id: int = Field(index=True, foreign_key="user.id")
    expires_at: int = Field(index=True)


class BackupCode(SQLModel, table=True):
    """Einmal-Wiederherstellungscode für 2FA (Argon2-gehasht, nie Klartext).

    Wird beim Aktivieren von 2FA erzeugt; ein Code ist nach Nutzung verbraucht
    (used=True). Neugenerieren löscht die alten Codes des Users.
    """

    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(index=True, foreign_key="user.id")
    code_hash: str
    used: bool = False
    created_at: dt.datetime = Field(default_factory=_now)


class MailAccount(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(index=True, foreign_key="user.id")
    label: str = ""                     # Anzeigename des Kontos
    email: str                          # Absender-/Login-Adresse
    protocol: Protocol = Field(default=Protocol.imap)

    imap_host: str = ""
    imap_port: int = 993
    imap_ssl: bool = True
    # Optional: SHA-256 (64 hex, klein) des IMAP-Server-Zertifikats. Leer =
    # normale CA-/Hostname-Pruefung. Gesetzt = NUR genau dieses Zertifikat wird
    # akzeptiert (fuer LAN-Server mit selbstsigniertem Zertifikat). Kein Geheimnis.
    imap_tls_fingerprint: str = ""

    smtp_host: str = ""
    smtp_port: int = 587
    smtp_starttls: bool = True

    auth_user: str = ""                 # falls abweichend von email
    secret_enc: str                     # VERSCHLÜSSELT (Fernet)
    signature: str = ""                 # E-Mail-Signatur (Plaintext, beim Schreiben angehängt)
    # Basis für Push: zuletzt per ntfy gemeldete INBOX-Ungelesen-Zahl. -1 = noch
    # nie beobachtet (erster Lauf setzt nur die Basis, ohne zu pushen).
    last_notified_unseen: int = -1
    # Spam-Ordner automatisch endgültig leeren (Hintergrund-Sync):
    #   -1 = aus | 0 = sofort (jede Mail im Spam löschen) | N>0 = nur Mails älter
    #   als N Tage. Endgültige Löschung (expunge), nicht in den Papierkorb.
    spam_purge_days: int = -1
    # Papierkorb automatisch endgültig leeren (gleiche Semantik wie spam_purge_days).
    #   -1 = aus | 0 = sofort | N>0 = nur Mails älter als N Tage. Wird beim ersten
    #   "Absender blockieren" automatisch auf 7 gesetzt (Reue-Fenster), falls -1.
    trash_purge_days: int = -1
    # Strenger Modus (1.99.0): "off" | "suspect" | "strict" - siehe mail/strict.py.
    strict_mode: str = "off"
    created_at: dt.datetime = Field(default_factory=_now)


class Note(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(index=True, foreign_key="user.id")
    title: str = ""
    body: str = ""
    color: str = ""                     # optionaler Akzent (Brand-Token-Name)
    pinned: bool = False
    created_at: dt.datetime = Field(default_factory=_now)
    updated_at: dt.datetime = Field(default_factory=_now)


class MailTemplate(SQLModel, table=True):
    """Wiederverwendbarer Textbaustein/Vorlage fürs Schreiben (pro User).

    name = Anzeigename in der Auswahl; subject/body werden beim Einfügen in den
    Compose übernommen. Tabelle via create_all (keine Migration nötig)."""
    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(index=True, foreign_key="user.id")
    name: str = ""
    subject: str = ""
    body: str = ""
    created_at: dt.datetime = Field(default_factory=_now)
    updated_at: dt.datetime = Field(default_factory=_now)


class MailIdentity(SQLModel, table=True):
    """Absender-Identität/Alias für ein Konto (z. B. „Sven privat" <sven@…> mit
    eigener Signatur). Beim Schreiben wählbar; setzt From-Header + Signatur.
    Tabelle via create_all (keine Migration nötig)."""
    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(index=True, foreign_key="user.id")
    account_id: int = Field(index=True, foreign_key="mailaccount.id")
    name: str = ""          # Anzeigename im From ("Sven Schmidt")
    email: str = ""         # Absenderadresse (darf ein Alias des Kontos sein)
    signature: str = ""     # HTML-Signatur, wird im Compose angehängt
    is_default: bool = False
    created_at: dt.datetime = Field(default_factory=_now)
    updated_at: dt.datetime = Field(default_factory=_now)


class VacationSetting(SQLModel, table=True):
    """Abwesenheitsnotiz je Konto — bewusst defensiv & standardmäßig AUS.

    ``last_uid``: höchste INBOX-UID, bis zu der schon geprüft wurde. 0 = beim
    nächsten Scheduler-Lauf NUR initialisieren (nichts beantworten) — so werden
    ausschließlich Mails beantwortet, die NACH dem Einschalten ankommen.
    Tabelle via create_all (keine Migration nötig)."""
    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(index=True, foreign_key="user.id")
    account_id: int = Field(index=True, foreign_key="mailaccount.id")
    enabled: bool = False
    subject: str = "Abwesenheitsnotiz"
    body: str = ""
    start_date: str = ""      # "YYYY-MM-DD" oder leer = sofort
    end_date: str = ""        # "YYYY-MM-DD" oder leer = unbegrenzt
    interval_days: int = 7    # je Absender höchstens alle N Tage antworten
    last_uid: int = 0
    updated_at: dt.datetime = Field(default_factory=_now)


class VacationReply(SQLModel, table=True):
    """Protokoll gesendeter Abwesenheitsantworten (je Konto+Absender) — Grundlage
    für „einmal pro Absender je Zeitfenster". Tabelle via create_all."""
    id: int | None = Field(default=None, primary_key=True)
    account_id: int = Field(index=True, foreign_key="mailaccount.id")
    sender: str = Field(index=True)   # Absender-Adresse, kleingeschrieben
    sent_at: dt.datetime = Field(default_factory=_now)


class ScheduledMail(SQLModel, table=True):
    """Zum späteren Versand geparkte Mail (Schedule Send). Der Scheduler versendet
    fällige Einträge per SMTP. ``payload_json`` = vollständige SendRequest, seit
    2026-10 Fernet-verschlüsselt ("enc:v1:…", core/crypto.seal_json); Altbestand
    im Klartext bleibt lesbar und wird beim Start migriert (core/db, v4). Nach
    sent/failed/uncertain ist das Feld leer. Tabelle via create_all."""
    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(index=True, foreign_key="user.id")
    account_id: int = Field(index=True, foreign_key="mailaccount.id")
    subject: str = ""
    to_addrs: str = ""                  # Komma-Liste, nur Anzeige
    payload_json: str = ""              # SendRequest, verschlüsselt (seal_json)
    send_at: dt.datetime = Field(index=True)  # geplanter Zeitpunkt (naive UTC)
    status: str = "pending"            # pending | sending | sent | failed | uncertain | canceled
    error: str = ""
    created_at: dt.datetime = Field(default_factory=_now)
    sent_at: dt.datetime | None = None


class MailLabel(SQLModel, table=True):
    """Farbiges Schlagwort/Label (pro User). Angewendet wird es als IMAP-Keyword
    (``keyword``) direkt auf der Nachricht am Server; name+color sind nur Anzeige.
    Tabelle via create_all (keine Migration nötig)."""
    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(index=True, foreign_key="user.id")
    name: str = ""
    color: str = ""                     # Hex oder Token-Name für die Chip-Farbe
    keyword: str = ""                   # IMAP-Keyword (atom-tauglicher Slug)
    created_at: dt.datetime = Field(default_factory=_now)


class CalendarEvent(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(index=True, foreign_key="user.id")
    title: str = ""
    description: str = ""
    location: str = ""
    start: dt.datetime
    end: dt.datetime
    all_day: bool = False
    # Herkunft: gesetzt, wenn der Termin aus einem externen CalDAV-Konto stammt.
    dav_account_id: int | None = Field(default=None, index=True, foreign_key="davaccount.id")
    external_uid: str = Field(default="", index=True)
    # Quell-Kalender für Farben/Filter pro (Unter-)Kalender:
    #   source_key  = "local" | Google-Kalender-ID | "dav:{accountId}"
    #   source_name = Anzeigename des Kalenders (z. B. "Familie", "Geburtstage")
    #   source_color= Hex-Farbe des Kalenders (von Google), z. B. "#7986cb"
    source_key: str = Field(default="", index=True)
    source_name: str = Field(default="")
    source_color: str = Field(default="")
    created_at: dt.datetime = Field(default_factory=_now)
    updated_at: dt.datetime = Field(default_factory=_now)


class Contact(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(index=True, foreign_key="user.id")
    first_name: str = ""
    last_name: str = ""
    email: str = ""
    extra_emails: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False, server_default="[]"))
    extra_phones: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False, server_default="[]"))
    phone: str = ""                       # Festnetz / privat
    mobile: str = ""                      # Mobil
    work_phone: str = ""                  # Geschäftlich
    organization: str = ""
    title: str = ""                       # Position / Jobtitel
    website: str = ""
    street: str = ""                      # Adresse: Straße + Nr.
    postal_code: str = ""                 # PLZ
    city: str = ""                        # Ort
    country: str = ""                     # Land
    notes: str = ""
    photo: str = ""                       # Avatar als Data-URL (data:image/…;base64,…)
    birthday: dt.date | None = None       # Geburtstag -> jährlicher Kalender-Eintrag
    bday_event_id: str = ""               # Google-Event-ID des Geburtstags (zum Pflegen/Löschen)
    # Herkunft: gesetzt, wenn der Kontakt aus einem externen CardDAV-Konto stammt.
    dav_account_id: int | None = Field(default=None, index=True, foreign_key="davaccount.id")
    external_uid: str = Field(default="", index=True)
    created_at: dt.datetime = Field(default_factory=_now)
    updated_at: dt.datetime = Field(default_factory=_now)


class PhoneContactLink(SQLModel, table=True):
    """Device lookup identity and per-field baselines; None contact is a deletion tombstone."""
    __table_args__ = (UniqueConstraint("user_id", "device_id", "source_key"),)
    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(index=True, foreign_key="user.id")
    device_id: str
    source_key: str
    contact_id: int | None = Field(default=None, index=True, foreign_key="contact.id")
    source_hashes: str = "{}"
    server_hashes: str = "{}"


class Task(SQLModel, table=True):
    """Aufgabe / To-do eines Users (lokal, eigenständig nutzbar).

    Optionales Fälligkeitsdatum (due); erledigte Aufgaben bleiben erhalten
    (done=True), Reihenfolge über position (kleiner = oben).
    """

    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(index=True, foreign_key="user.id")
    title: str = ""
    notes: str = ""
    due: dt.date | None = None
    done: bool = False
    position: int = 0
    created_at: dt.datetime = Field(default_factory=_now)
    updated_at: dt.datetime = Field(default_factory=_now)


class DavAccount(SQLModel, table=True):
    """Externes CalDAV/CardDAV-Konto eines Users (read-only Pull-Quelle).

    secret_enc enthält das VERSCHLÜSSELTE Server-Passwort (Fernet), analog zu
    MailAccount. Niemals im Klartext speichern oder ausgeben.
    """

    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(index=True, foreign_key="user.id")
    kind: DavKind = Field(default=DavKind.caldav)
    label: str = ""
    url: str                              # direkte Collection-URL
    username: str = ""
    secret_enc: str                       # VERSCHLÜSSELT (Fernet); bei gcal ungenutzt
    # OAuth (nur kind=gcal): Google verlangt OAuth statt Passwort. client_secret und
    # refresh_token Fernet-verschlüsselt; aus dem refresh_token wird je Sync ein
    # kurzlebiges access_token gemintet.
    oauth_client_id: str = ""
    oauth_secret_enc: str = ""            # VERSCHLÜSSELT (Fernet) — OAuth client_secret
    oauth_refresh_enc: str = ""           # VERSCHLÜSSELT (Fernet) — OAuth refresh_token
    last_sync: dt.datetime | None = None
    last_status: str = ""                 # "ok" oder Fehlertext
    created_at: dt.datetime = Field(default_factory=_now)


class MailRule(SQLModel, table=True):
    """Filterregel eines Mailkontos: Bedingung (Feld enthält Wert) -> Aktionen.

    Wird beim Abrufen auf den Posteingang angewandt (Modus A). field ist eines von
    "from" | "to" | "subject"; bei Treffer werden die gesetzten Aktionen ausgeführt.
    """

    id: int | None = Field(default=None, primary_key=True)
    account_id: int = Field(index=True, foreign_key="mailaccount.id")
    field: str = "from"                 # from | from_domain | to | subject
    value: str = ""                     # Suchwert (Teilstring, case-insensitiv)
    target_folder: str = ""             # Zielordner für "Verschieben" (leer = nicht verschieben)
    mark_read: bool = False
    star: bool = False
    # Loeschen: getroffene Mail in den Papierkorb verschieben (als gelesen markiert);
    # ist kein Papierkorb vorhanden, hart löschen. Hat Vorrang vor target_folder
    # und mark_read/star. Der Papierkorb wird per trash_purge_days endgültig geleert.
    delete_msg: bool = False
    enabled: bool = True
    position: int = 0                   # Reihenfolge (kleiner = früher geprüft)
    created_at: dt.datetime = Field(default_factory=_now)
    # Wie oft hat die Regel zugeschlagen (seit 1.97.3)? Zeigt, ob eine Sperre wirkt
    # oder der Spammer längst eine andere Adresse benutzt.
    hits: int = 0
    last_hit_at: dt.datetime | None = None


class AttachmentScan(SQLModel, table=True):
    """Virenscan-Befund je Anhang (seit 1.97.3, ClamAV).

    Schlüssel ist die Message-ID (über Ordner hinweg stabil: eine Mail mit Virus
    wird in den Spam-Ordner verschoben und soll dort weiter als infiziert gelten),
    ersatzweise "uid:<ordner>:<uidvalidity>:<uid>". Gespeichert wird nur der
    Befund, nie der Anhang selbst.
    """

    id: int | None = Field(default=None, primary_key=True)
    account_id: int = Field(index=True, foreign_key="mailaccount.id")
    mail_key: str = Field(index=True)
    part_index: int = 0
    filename: str = ""
    status: str = ""                      # clean | infected | error | skipped
    signature: str = ""                   # Name des Schädlings bei infected
    scanned_at: dt.datetime = Field(default_factory=_now)


class CachedMessage(SQLModel, table=True):
    """Lokaler Cache eines Mail-Kopfs (für die schnelle Listenanzeige).

    Pro (account_id, folder, uid) eine Zeile; der Volltext (detail_json) erst,
    wenn die Mail einmal geöffnet wurde. Der Cache ist reine Beschleunigung; bei
    Zweifel wird live geladen.

    Seit 1.97.2 sind subject, from_addr, snippet und detail_json in der DB
    verschlüsselt (EncryptedText, transparent für den Code). Diese Spalten nie
    per SQL durchsuchen oder vergleichen - nur "leer/nicht leer" funktioniert.
    Unverschlüsselt bleiben, was SQL braucht: Sortierdatum, Flags, Keywords,
    Message-IDs (Thread-Suche).
    """

    id: int | None = Field(default=None, primary_key=True)
    account_id: int = Field(index=True, foreign_key="mailaccount.id")
    folder: str = Field(index=True)
    uid: str = ""                         # IMAP-UID (stabil je UIDVALIDITY)
    uidvalidity: int = 0                  # Generation gehört zur Nachrichtenidentität
    subject: str = Field(default="", sa_type=EncryptedText)
    from_addr: str = Field(default="", sa_type=EncryptedText)
    date_str: str = ""                    # Anzeige-Datum (wie vom Server)
    sort_date: dt.datetime | None = Field(default=None, index=True)  # zum Sortieren
    seen: bool = False
    flagged: bool = False
    snippet: str = Field(default="", sa_type=EncryptedText)
    has_attachments: bool = False
    # Gesetzte IMAP-Keywords (Labels) als Space-getrennte Liste — für farbige Chips
    # in der Liste ohne erneuten Fetch. Systemflags (\Seen etc.) NICHT enthalten.
    keywords: str = ""
    # Thread-/Konversations-Header (RFC 5322) für die Gruppierung zusammengehöriger
    # Mails. Werden schon beim Sync des Kopfes mitgeholt, damit die Liste ohne
    # Öffnen threaden kann. Leer bei Altbeständen, bis der Flag-Refresh sie nachträgt
    # (dann greift ersatzweise die Betreff-Heuristik im Frontend).
    message_id: str = ""                  # eigene Message-ID dieser Mail
    in_reply_to: str = ""                 # Message-ID der direkt beantworteten Mail
    refs: str = ""                        # References-Kette (Message-IDs, per Space)
    # Gecachter Volltext der Mail (JSON: text/html/to/message_id/attachments-Meta).
    # Leer, solange die Mail noch nie geöffnet wurde; dann beim ersten Öffnen
    # einmal live geholt und hier abgelegt → jedes weitere Öffnen ohne IMAP.
    detail_json: str = Field(default="", sa_type=EncryptedText)
    # Aufeinanderfolgende Syncs OHNE Server-Treffer. Schützt vor flatternden Cluster-
    # Servern (z. B. web.de): eine Mail wird erst nach mehreren Fehlläufen entfernt,
    # nicht schon, wenn ein einzelner Sync sie kurz nicht sieht.
    miss_count: int = 0
    # Der Nutzer hat den Gelesen-Status SELBST gesetzt (geöffnet / (un)gelesen
    # markiert). Schützt NUR das Rennen zwischen dem Klick und einem gleichzeitig
    # laufenden Sync, der den alten Serverstand mitbringt — deshalb zeitlich
    # begrenzt (_STICKY_SECS), NICHT dauerhaft.
    #
    # Bis 1.85.0 war das ein Dauerschloss, und die Migration setzte es beim Anlegen
    # der Spalte für JEDE damals gelesene Mail. Ergebnis: markierte man so eine Mail
    # später in der Gmail-App als ungelesen, erfuhr SelfMailer das nie — am
    # 03.09.2026 an zwei echten Mails nachgewiesen (Server: ungelesen, Cache:
    # gelesen). Gegen flatternde Server (web.de) schützt das `reliable`-Gate im
    # Sync, dafür braucht es diese Sperre nicht.
    seen_sticky: bool = False
    # Wann die Sperre gesetzt wurde. NULL = abgelaufen. Damit heilen die
    # Altbestands-Zeilen aus der alten Migration von selbst, ohne Daten-Reparatur.
    seen_sticky_at: dt.datetime | None = None
    # Vom Nutzer gelöscht/verschoben → in DIESEM Ordner ausgeblendet, aber NICHT aus
    # dem Cache entfernt. So erkennt der Sync die Mail als bereits bekannt und holt
    # sie nicht wieder rein, wenn ein flatternder Server (web.de) sie noch listet.
    # Wird endgültig entfernt, sobald der Server die UID über mehrere Syncs nicht
    # mehr liefert (miss_count) — also wenn die Löschung wirklich durchgezogen ist.
    #
    # Zeitlich begrenzt (_HIDDEN_SECS), und zwar aus einem konkreten Anlass: Am
    # 03.09.2026 lag uid 2445 dauerhaft unsichtbar im Posteingang eines
    # Gmail-Kontos (Server 104 Mails, Liste 103). SelfMailer hielt sie für
    # gelöscht, Gmail listete sie weiter — und miss_count räumt eine solche Zeile
    # NUR auf, wenn der Server die UID nicht mehr liefert. Er lieferte sie ja.
    # Ein Marker ohne Ablauf also, dieselbe Fehlerklasse wie die frühere
    # Dauersperre bei seen_sticky.
    hidden: bool = False
    # Wann ausgeblendet wurde. NULL = abgelaufen (heilt den Altbestand von selbst).
    hidden_at: dt.datetime | None = None


class FolderSync(SQLModel, table=True):
    """Sync-Zustand eines Ordners: ob/was schon im Cache liegt.

    UIDVALIDITY-Wechsel = Server hat die UID-Nummerierung neu vergeben → Cache des
    Ordners verwerfen und neu aufbauen.
    """

    id: int | None = Field(default=None, primary_key=True)
    account_id: int = Field(index=True, foreign_key="mailaccount.id")
    folder: str = Field(index=True)
    uidvalidity: int = 0
    total: int = 0
    unseen: int = 0
    last_sync: dt.datetime | None = None
    # Stand des CONDSTORE-Zaehlers (RFC 7162) beim letzten Flag-Abgleich. Damit
    # fragt der naechste Sync nur noch "was hat sich seit X geaendert?" statt die
    # Flags aller Mails zu holen. 0 = unbekannt/nicht unterstuetzt -> voller Abgleich.
    highest_modseq: int = 0


class CachedFolder(SQLModel, table=True):
    """Gecachte Ordnerliste eines Kontos inkl. Zähler — für die SOFORTige
    Seitenleiste beim Laden (kein Live-IMAP).

    Pro (account_id, folder) eine Zeile. Wird bei jedem Live-Abruf der Zähler
    komplett ersetzt; `idx` hält die Server-Reihenfolge für eine stabile
    Anzeige. Reine Beschleunigung wie der Nachrichten-Cache.
    """

    id: int | None = Field(default=None, primary_key=True)
    account_id: int = Field(index=True, foreign_key="mailaccount.id")
    folder: str = Field(index=True)
    idx: int = 0                          # Reihenfolge wie vom Server geliefert
    unseen: int = 0
    total: int = 0
    special: str = ""                     # SPECIAL-USE-Typ bzw. '' für normalen Ordner


class PushConfig(SQLModel, table=True):
    """ntfy-Push-Konfiguration eines Users (self-hosted Benachrichtigungen).

    Der Server postet bei neuer Mail an `ntfy_url`/`topic`; die ntfy-App auf dem
    Handy zeigt die Benachrichtigung. Kein Google/FCM nötig. Pro User eine Zeile.
    """

    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(index=True, unique=True, foreign_key="user.id")
    ntfy_url: str = ""                   # Basis-URL des ntfy-Servers (z. B. http://192.168.1.10:8095)
    topic: str = ""                      # geheimes Thema, auf das die App abonniert
    enabled: bool = False
    # Absender + Betreff im ntfy-Push mitschicken? (seit 1.99.2, Durchsicht
    # 2026-12-05 N6). ntfy ueberträgt Klartext; auf einem oeffentlichen Server
    # mit erratbarem Thema koennten Fremde mitlesen. Neue Einrichtungen: aus
    # (nur "Neue E-Mail"), bestehende behalten per Migration ihr Verhalten.
    ntfy_details: bool = False
    created_at: dt.datetime = Field(default_factory=_now)


class FolderNotify(SQLModel, table=True):
    """Pro Konto+Ordner: Benachrichtigung bei neuer Mail an/aus.

    Existiert eine Zeile, wird für diesen Ordner gepusht. `last_unseen` ist die
    zuletzt gemeldete Ungelesen-Zahl (-1 = noch nie beobachtet -> erster Lauf
    setzt nur die Basis, ohne zu pushen).
    """

    id: int | None = Field(default=None, primary_key=True)
    account_id: int = Field(index=True, foreign_key="mailaccount.id")
    folder: str = ""
    last_unseen: int = -1


class DeviceToken(SQLModel, table=True):
    """FCM-Gerätetoken eines Users (für Google-Push an die Android-App)."""

    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(index=True, foreign_key="user.id")
    token: str = Field(index=True)
    platform: str = "android"
    session_id: str = ""
    # Oeffentlicher RSA-Schluessel des Geraets (X.509 DER, base64) fuer die
    # verschluesselte Vorschau im Push (seit 1.98.2). Leer = alte App.
    preview_key: str = ""
    created_at: dt.datetime = Field(default_factory=_now)


class FeedToken(SQLModel, table=True):
    """Geheimer Token für abonnierbare Export-Feeds (ICS/vCard).

    Abo-Clients (Handy-Kalender) können keinen Bearer-Header senden, daher
    authentifiziert ein Token in der URL. Pro User genau ein Token; rotierbar.
    """

    id: int | None = Field(default=None, primary_key=True)
    user_id: int = Field(index=True, unique=True, foreign_key="user.id")
    # Seit 1.96.0 steht hier NUR der SHA-256-Hex-Hash des Tokens, nie der
    # Klartext (Durchsicht 2026-09-27, Befund 3). Ohne Salt, weil der Token
    # 192 Bit Entropie hat - siehe api/feeds.py. Bestehende Klartext-Token
    # werden beim Start gehasht uebernommen (core/db.py, user_version 3) und
    # funktionieren unveraendert weiter.
    token: str = Field(index=True, unique=True)
    # Getrennter SCHREIB-Token: nur er darf schreiben (Termine anlegen/ändern/
    # löschen). Der obige Lese-Token steckt in leck-anfälligen Abo-URLs
    # (.ics?token=…) und darf deshalb NICHT schreiben. None = noch nicht erzeugt.
    # Ebenfalls nur als SHA-256-Hash gespeichert.
    write_token: str | None = Field(default=None, index=True)
    created_at: dt.datetime = Field(default_factory=_now)
    # Ablauf und letzte Nutzung, getrennt fuer Lese- und Schreib-Token.
    # None = kein Ablauf (nur bei sehr alten Zeilen, die die Migration nicht
    # erfasst hat) bzw. noch nie benutzt. last_used_at wird gedrosselt
    # geschrieben (die Kachel pollt oft) - siehe api/feeds.py.
    expires_at: dt.datetime | None = None
    last_used_at: dt.datetime | None = None
    write_expires_at: dt.datetime | None = None
    write_last_used_at: dt.datetime | None = None
