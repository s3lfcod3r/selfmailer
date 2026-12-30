"""Synchroner IMAP-Zugriff mit wiederverwendeten, einzeln gesperrten Verbindungen."""
from __future__ import annotations

import base64
import hashlib
import hmac
import imaplib
import logging
import socket
import ssl
import os
import queue
import re
from html import unescape
from urllib.parse import unquote
import threading
import time
from contextlib import contextmanager
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.message import EmailMessage

from fastapi import HTTPException, status
from imap_tools import MailBox, MailBoxStartTls, AND
from imap_tools.utils import encode_folder

from ..models import MailAccount
from ..core.config import get_settings
from ..core.fingerprint import normalize_fingerprint
from ..core.lan_policy import private_blocked_for
from ..dav.client import DavUrlError, resolve_pinned_host
from . import timing

logger = logging.getLogger(__name__)

# Durchsicht 2026-09-27, Befund 15: In 24 Stunden standen 42 Tracebacks im Log,
# praktisch alle nur abgerissene IMAP-Verbindungen (ConnectionResetError 104,
# BrokenPipeError, EOF, Read-Timeout). Das Verhalten ist richtig - wir bauen die
# Verbindung neu auf -, aber echte Fehler gehen in dem Rauschen unter. Deshalb:
# erwartbare Netzfehler als WARNING mit kurzem Grund OHNE Traceback, alles
# Unerwartete weiterhin mit vollem Traceback.
_ERWARTBARE_NETZFEHLER: tuple[type[BaseException], ...] = (
    ConnectionError,          # deckt ConnectionReset/Aborted/Refused/BrokenPipe ab
    TimeoutError,             # ab Python 3.10 auch socket.timeout
    socket.gaierror,
    socket.herror,
    ssl.SSLEOFError,
    ssl.SSLZeroReturnError,
    imaplib.IMAP4.abort,      # Server hat die Sitzung einseitig beendet
    EOFError,
    # Falsches/abgelaufenes Zertifikat: der Hintergrund-Sync trifft das alle
    # paar Minuten erneut - der Grund steht in der Logzeile, ein Traceback
    # je Lauf hilft niemandem.
    ssl.SSLCertVerificationError,
)

# Textmuster fuer Faelle, die als generisches imaplib.IMAP4.error oder OSError
# ankommen (imap_tools verpackt manches). Bewusst klein gehalten.
_NETZFEHLER_MUSTER = (
    "connection reset",
    "broken pipe",
    "socket error: eof",
    "eof occurred",
    "timed out",
    "connection closed",
    "connection aborted",
    "terminating connection",
)


def _ist_netzfehler(exc: BaseException) -> bool:
    """True, wenn die Ausnahme ein erwartbarer Verbindungsabbruch ist."""
    if isinstance(exc, _ERWARTBARE_NETZFEHLER):
        return True
    text = str(exc).lower()
    return any(m in text for m in _NETZFEHLER_MUSTER)


def _log_imap_problem(msg: str, *args: object, exc: BaseException) -> None:
    """WARNING loggen - mit Traceback nur, wenn der Fehler nicht erwartbar ist.

    Der Grund steht in beiden Faellen in der Zeile, damit man beim Suchen nach
    "ConnectionResetError" trotzdem etwas findet.
    """
    grund = f"{type(exc).__name__}: {str(exc)[:200]}"
    if _ist_netzfehler(exc):
        logger.warning(msg + " [%s]", *args, grund)
    else:
        logger.warning(msg + " [%s]", *args, grund, exc_info=True)


class ImapBusyError(HTTPException):
    """Die Verbindung dieses Kontos ist gerade belegt (Lock-Timeout).

    Statt einen Worker-Thread unbegrenzt an einer laufenden schweren Operation
    (Migration/Transfer/Regeln/Purge) warten zu lassen, brechen wir nach
    ``_LOCK_TIMEOUT`` sauber mit HTTP 503 ab. Als ``HTTPException`` liefert
    FastAPI direkt die 503 aus, wenn der Endpunkt sie nicht selbst abfängt."""

    def __init__(self) -> None:
        super().__init__(status.HTTP_503_SERVICE_UNAVAILABLE, "Konto gerade beschäftigt")


@timing.measured("uidvalidity")
def mailbox_generation(box: MailBox, folder: str, expected: int | None = None) -> int:
    """Prüfung AUF DERSELBEN Verbindung wie FETCH/STORE/MOVE, nicht davor.

    Eine fehlende/ungültige Serverantwort ist bei erwarteter Generation nicht
    sicher genug für eine UID-basierte Aktion. Nie nach einem Fehler weiterschreiben.
    """
    # One-shot evidence from a SELECT in THIS checkout, on THIS connection.
    # Reused connections without a fresh SELECT still perform the STATUS check.
    selected = getattr(box, "_sm_selected_generation", None)
    setattr(box, "_sm_selected_generation", None)
    if (selected and selected[0] == folder and
            getattr(box.client, "state", None) == "SELECTED" and box.folder.get() == folder):
        actual = selected[1]
        timing.mark("generation_source", "select")
    else:
        timing.mark("generation_source", "status")
        try:
            actual = int(box.folder.status(folder, ["UIDVALIDITY"]).get("UIDVALIDITY", 0) or 0)
        except Exception:
            actual = 0
    if expected is not None and (expected <= 0 or actual != expected):
        raise HTTPException(409, "Postfach hat sich geändert oder konnte nicht verifiziert werden. Ordner neu laden.")
    return actual

# IMAP-System-Flags (Backslash literal -> Raw-Strings).
SEEN = r"\Seen"
FLAGGED = r"\Flagged"

# Flag-/Keyword-Namen: IMAP-Atom (optional mit fuehrendem Backslash). Keine
# Leerzeichen, Klammern, Anfuehrungszeichen oder Steuerzeichen - sonst liesse sich
# die STORE-Zeile aufbrechen.
_FLAG_RE = re.compile(r"\\?[\x21\x23\x24\x26\x27\x2b-\x5b\x5e-\x7a\x7c\x7e]{1,200}")
_STORE_CHUNK = 200


def _store_flags(box: MailBox, uids, flag: str, value: bool) -> None:
    """Flag setzen/entfernen per UID STORE - OHNE EXPUNGE (seit 1.99.1).

    imap_tools' MailBox.flag() schickt nach jedem STORE ein EXPUNGE. Das loescht
    ENDGUELTIG alle Mails des Ordners, die ein anderes Programm (Outlook,
    Thunderbird, Apple Mail) nur "zum Loeschen markiert" hat - schon beim
    Als-gelesen-Markieren in SelfMailer (Befund Code-Durchsicht 26.11.2026)."""
    liste = [str(u).strip() for u in ([uids] if isinstance(uids, (str, int)) else uids)]
    liste = [u for u in liste if u]
    if not liste:
        return
    if not _FLAG_RE.fullmatch(flag or ""):
        raise ValueError("Ungueltiger Flag-Name")
    for i in range(0, len(liste), _STORE_CHUNK):
        teil = liste[i:i + _STORE_CHUNK]
        if not all(u.isdigit() for u in teil):
            raise ValueError("Ungueltige UID")
        typ, data = box.client.uid("STORE", ",".join(teil), ("+" if value else "-") + "FLAGS", f"({flag})")
        if typ != "OK":
            raise RuntimeError(f"STORE fehlgeschlagen: {typ} {data!r}"[:200])

# Steuerzeichen (inkl. CR/LF) in Ordnernamen/Zielordnern ablehnen — die imap_tools-
# Quoting-Funktion escaped nur \ und ", NICHT CR/LF. Ein Ordnername mit \r\n könnte
# sonst die IMAP-Quoted-String-Syntax brechen und eine zweite Befehlszeile in die
# (eigene) Verbindung einschleusen. Zentrale Absicherung an den Chokepoints (_mailbox
# für Ordnerauswahl, move/append für Ziele), damit KEIN Endpunkt sie vergessen kann.
_FOLDER_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _reject_folder_ctrl(*names: str | None) -> None:
    for n in names:
        if n and _FOLDER_CTRL_RE.search(n):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Ordnername enthält ungültige Zeichen")

# --- Verbindungs-Pool -------------------------------------------------------
# IMAP-LOGIN (TCP+TLS+AUTH) kostet je Provider 0,5-3 s. Früher wurde pro
# Aktion neu eingeloggt -> Ordnerwechsel/Mail-Öffnen fühlten sich zäh an.
# Mehrere Verbindungen pro Konto; imap_tools/imaplib sind NICHT thread-safe,
# deshalb sperrt jede Ausleihe genau ihre Verbindung. Kein NOOP pro Zugriff.
# Leerlauf-Verbindungen werden begrenzt im Hintergrund geschlossen; eine gerade
# ausgeliehene, abgelaufene Verbindung erneuert _ensure_box selbst.
# Per Env SELFMAILER_IMAP_POOL=0 komplett abschaltbar.
_POOL_ENABLED = os.getenv("SELFMAILER_IMAP_POOL", "1").strip().lower() not in {"0", "false", "no"}
_IDLE_TTL = 240.0  # Sekunden Leerlauf, danach Verbindung schließen
# Socket-Timeout je IMAP-Operation. OHNE das blockiert ein totes/langsames
# Postfach (z. B. ein Provider, der die Verbindung still fallen lässt) den
# Worker-Thread UNENDLICH -> "alles hängt". Mit Timeout schlägt es sauber fehl.
_IMAP_TIMEOUT = float(os.getenv("SELFMAILER_IMAP_TIMEOUT", "15") or 15)
# Max. Wartezeit auf das Konto-Lock. Hält eine schwere Operation die Verbindung
# lange, sollen konkurrierende Anfragen nicht ewig hängen, sondern nach dieser
# Zeit mit 503 abbrechen (ImapBusyError).
_LOCK_TIMEOUT = float(os.getenv("SELFMAILER_IMAP_LOCK_TIMEOUT", "20") or 20)
# Ab wann gilt ein Sperr-Inhaber als HAENGEND und die Verbindung als verloren?
# Am 02.09.2026 an einem echten Gmail-Konto beobachtet: die Konto-Verbindung war
# DAUERHAFT belegt - drei Sync-Versuche im Abstand von 15 s liefen alle in den
# Lock-Timeout. Ursache ist ein Thread, der in einem IMAP-Lesevorgang haengt, den
# der Socket-Timeout nicht aufloest (TLS-Verbindung bleibt offen, es kommen nur
# nie Daten). Ohne Gegenmittel ist das Konto bis zum Container-Neustart tot:
# kein Sync, kein Loeschen, keine neuen Mails.
# Grosszuegig ueber _IMAP_TIMEOUT: eine ECHT langsame, aber lebende Operation
# soll nicht abgeraeumt werden.
_STUCK_AFTER = float(os.getenv("SELFMAILER_IMAP_STUCK_AFTER", "0") or 0) or max(90.0, _IMAP_TIMEOUT * 4)
# Mehrere Verbindungen je Konto - genau wie Thunderbird & Co. (dort Standard 5).
# VORHER hielt SelfMailer nur EINE, und alles serialisierte sich darauf: Sync,
# Loeschen, Ordnerzaehler, Aufraeumen. Bei schnellen Servern faellt das nie auf;
# bei einem Konto mit 8-10 s Verbindungsaufbau wurde daraus am 02.09.2026 eine
# Dauerblockade (25 Sync-Versuche in Folge im Lock-Timeout, "Loeschen
# fehlgeschlagen"). Mehrere WIEDERVERWENDETE Verbindungen loesen beides: kein
# Warten in der Schlange und kein teurer Neuaufbau je Aktion.
_POOL_SIZE = max(1, int(os.getenv("SELFMAILER_IMAP_POOL_SIZE", "3") or 3))
# Nutzer-Aktionen (read_fallback=True) duerfen dieses Kontingent ueberziehen:
# Loeschen oder eine Mail oeffnen soll nie warten, nur weil im Hintergrund
# synchronisiert wird. Gmail erlaubt ~15 gleichzeitige Verbindungen je Konto -
# 3+2 bleibt mit Abstand darunter.
_POOL_EXTRA = max(0, int(os.getenv("SELFMAILER_IMAP_POOL_EXTRA", "2") or 2))
# Takt, in dem auf eine frei werdende Verbindung geprueft wird.
# Ordnerzaehler parallel: wie viele Verbindungen sich das Zaehlen teilen duerfen
# (inklusive der des Aufrufers). Am 03.09.2026 gemessen: die Live-Zaehler eines
# Gmail-Kontos brauchten 18,7 s - laenger als der komplette Sync -, weil je Ordner
# EIN STATUS nacheinander lief. Solange es nur eine Verbindung je Konto gab, war
# das gar nicht anders moeglich.
# Leave one normal slot available for the active folder's sync. Interactive
# reads/writes also retain their separate extra slots.
_COUNT_WORKERS = max(1, min(int(os.getenv("SELFMAILER_COUNT_WORKERS", "2") or 2), max(1, _POOL_SIZE - 1)))
# Helfer sind Zugabe, kein Muss: bekommen sie nicht schnell eine Verbindung,
# zaehlt der Aufrufer allein weiter - langsamer, aber nie unvollstaendig.
_HELPER_WAIT = 2.0

_WAIT_TICK = 0.05

_POOL: dict[str, list["_Conn"]] = {}
_POOL_LOCK = threading.Lock()
# Ein Aufraeumer pro Prozess, keine Warteschlange und kein Thread pro Anfrage.
# Er wird nur bei Aktivitaet angestossen; ein haengendes LOGOUT darf weder weitere
# Aufraeumer erzeugen noch die Rueckgabe einer fertigen Mail-Aktion aufhalten.
_REAPER_INTERVAL = 30.0
_REAPER_LOCK = threading.Lock()
_REAPER_THREAD: threading.Thread | None = None
_REAPER_NEXT = 0.0


class _Conn:
    """EINE IMAP-Verbindung im Pool eines Kontos."""

    __slots__ = ("box", "lock", "last_used", "folder", "holder", "binding")

    def __init__(self) -> None:
        self.box: MailBox | None = None
        self.binding: tuple | None = None
        # Lock, NICHT RLock: ein RLock ist wiedereintrittsfaehig, derselbe Thread
        # bekaeme dieselbe Verbindung also ein zweites Mal - zwei Operationen
        # wuerden sich eine Verbindung teilen und sich gegenseitig den
        # ausgewaehlten Ordner wegziehen. Das faellt im Betrieb nicht auf, es
        # liefert einfach falsche Mails. Verschachtelte _mailbox-Aufrufe gibt es
        # nicht (per AST geprueft); traete je einer auf, bekaeme er ueber
        # _greife_zu eine ZWEITE Verbindung statt eines Deadlocks.
        self.lock = threading.Lock()
        self.last_used = 0.0
        self.folder: str | None = None
        # (Operation, Ordner, Startzeit) des aktuellen Nutzers - nur fuer die
        # Diagnose ueber pool_status(). Ohne das stand bei einem blockierten Konto
        # nirgends, WAS es blockiert.
        self.holder: tuple[str, str, float] | None = None


# Ab dieser Wartezeit ist das Warten selbst eine Meldung wert (Sekunden).
_WAIT_LOG_S = 1.0


def _log_wait(account: MailAccount, op: str, folder: str, waited: float) -> None:
    if waited >= _WAIT_LOG_S:
        logger.info(
            "IMAP-Verbindung nach %.1fs frei (account_id=%s, op=%s, folder=%s)",
            waited, account.id, op, folder,
        )


def _log_busy(account: MailAccount, op: str, folder: str, conns: list["_Conn"], waited: float) -> None:
    belegt = [f"{c.holder[0]}/{c.holder[1]} seit {time.monotonic() - c.holder[2]:.0f}s"
              for c in conns if c.holder]
    logger.warning(
        "Alle %d IMAP-Verbindungen belegt, Timeout nach %.1fs (account_id=%s, op=%s, "
        "folder=%s) - in Benutzung: %s",
        len(conns), waited, account.id, op, folder, ", ".join(belegt) or "unbekannt",
    )


def _is_stuck(conn: "_Conn") -> bool:
    """Haelt jemand diese Verbindung laenger, als jede gesunde Operation braucht?"""
    h = conn.holder
    return bool(h) and (time.monotonic() - h[2]) > _STUCK_AFTER


def _pool_key(account: MailAccount, login: str) -> str:
    return f"{account.id}:{login}@{account.imap_host}:{account.imap_port}"


def _parse_capabilities(data) -> tuple[str, ...] | None:
    """Validate a CAPABILITY response, never infer extensions from the host."""
    if not isinstance(data, (list, tuple)) or not data:
        return None
    raw = data[-1]
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("ascii")
        except UnicodeDecodeError:
            return None
    if not isinstance(raw, str) or any(ord(c) < 32 or ord(c) > 126 or c in '(){%*"\\]' for c in raw):
        return None
    caps = tuple(raw.upper().split())
    return caps if "IMAP4REV1" in caps or "IMAP4REV2" in caps else None


def _refresh_capabilities(box: MailBox) -> None:
    """Use authenticated capabilities before ENABLE/SELECT and library MOVE.

    imaplib parses LOGIN's tagged [CAPABILITY ...] and untagged CAPABILITY
    responses, but neither it nor imap_tools updates client.capabilities.
    The pre-login response was cleared by _connect, so this data is fresh.
    A server-provided login response saves a network round trip.
    """
    client = box.client
    caps = _parse_capabilities(client.untagged_responses.pop("CAPABILITY", None))
    # Pre-login extensions may disappear after authentication. On a rejected
    # or malformed refresh, keep only the protocol baseline, not stale MOVE.
    client.capabilities = tuple(c for c in client.capabilities if c in {"IMAP4REV1", "IMAP4REV2"})
    if caps is None:
        try:
            with timing.phase("capability"):
                typ, data = client.capability()
                caps = _parse_capabilities(data) if typ == "OK" else None
                if caps is None:
                    raise ValueError("No valid authenticated capabilities")
        except imaplib.IMAP4.abort:
            raise  # Connection lost/out of sync: never continue into a write.
        except (imaplib.IMAP4.error, ValueError):
            logger.debug("Authenticated IMAP capabilities unavailable; extensions disabled")
            return
    client.capabilities = caps


# --- Befund 10/11: geprüfte IP festhalten, imap_ssl wirklich benutzen ---------
# Befund 10: _check_mail_host (api/accounts.py) loest den Hostnamen auf und
# blockiert Loopback/Link-Local - verbunden wurde danach aber wieder PER NAMEN.
# Ein Host, der bei der Pruefung oeffentlich aufloest und beim Verbinden auf
# 127.0.0.1 oder 169.254.169.254 zeigt, umging den Schutz (DNS-Rebinding).
# Wie beim DAV-Client (dav/client.py _pinned_request) wird deshalb genau EINMAL
# aufgeloest und zu DIESER IP verbunden; TLS-SNI und Zertifikatspruefung laufen
# weiter gegen den Hostnamen (server_hostname=self.host).
# Befund 11: das Feld imap_ssl wurde nie gelesen - MailBox machte immer
# implizites TLS. Jetzt: True (Default, wie bisher) = implizites TLS auf 993,
# False = Klartext-Verbindung mit STARTTLS (MailBoxStartTls, z. B. Port 143).


# --- Zertifikatspruefung (Durchsicht 2026-10-24) ------------------------------
# Bis 1.96.9 bekam imaplib nie einen ssl_context. imaplib nimmt dann
# ssl._create_stdlib_context() - das ist in CPython der UNGEPRUEFTE Kontext
# (kein Zertifikat, kein Hostname). Jeder, der sich zwischen SelfMailer und den
# Mailserver setzen konnte, haette sich als Server ausgeben und das Postfach-
# Passwort beim LOGIN mitlesen koennen. Das galt fuer implizites TLS UND STARTTLS.
#
# Jetzt gibt es genau zwei Modi:
#  - Standard: Zertifikatskette gegen die System-CAs, Hostname muss passen.
#  - Fingerprint gesetzt (MailAccount.imap_tls_fingerprint): fuer LAN-Server mit
#    selbstsigniertem Zertifikat. Akzeptiert wird dann GENAU dieses Zertifikat
#    (SHA-256 ueber das DER des Server-Zertifikats) und kein anderes - auch kein
#    CA-signiertes. Die Pruefung laeuft direkt nach dem Handshake, also bevor
#    LOGIN das Passwort sendet.
# Einen Schalter "Pruefung aus" gibt es bewusst nicht.

class TlsZertifikatFehler(ssl.SSLCertVerificationError):
    """Server-Zertifikat passt nicht zum hinterlegten Fingerprint."""


def zertifikat_fingerprint(sock: ssl.SSLSocket) -> str:
    """SHA-256 (hex, klein) des Server-Zertifikats einer TLS-Verbindung."""
    der = sock.getpeercert(binary_form=True)
    if not der:
        raise TlsZertifikatFehler("Server hat kein Zertifikat geliefert")
    return hashlib.sha256(der).hexdigest()


def _standard_kontext() -> ssl.SSLContext:
    """Strikte Pruefung: System-CAs, Hostname, mindestens TLS 1.2."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _pin_kontext() -> ssl.SSLContext:
    """Kontext fuer Fingerprint-Pinning. Die Kette wird hier NICHT geprueft -
    das uebernimmt _pruefe_pin direkt nach dem Handshake. Nur zusammen mit
    _pruefe_pin verwenden (oder fuer den reinen Abruf in zertifikat_abrufen)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _tls_kontext(fingerprint: str) -> ssl.SSLContext:
    return _pin_kontext() if fingerprint else _standard_kontext()


def _pruefe_pin(sock: ssl.SSLSocket, fingerprint: str, host: str) -> None:
    """Bei gesetztem Fingerprint: Zertifikat muss exakt passen, sonst Abbruch."""
    if not fingerprint:
        return
    ist = zertifikat_fingerprint(sock)
    if not hmac.compare_digest(ist, fingerprint):
        raise TlsZertifikatFehler(
            f"Zertifikat von {host} passt nicht zum hinterlegten Fingerprint "
            f"(Server liefert {ist[:16]}…)"
        )


class _GepinntesIMAP4SSL(imaplib.IMAP4_SSL):
    """IMAP4_SSL, das zur vorab geprueften IP verbindet (Zertifikat: Hostname)."""

    def __init__(self, host: str, port: int, *, pinned_ip: str, timeout: float | None = None,
                 fingerprint: str = "") -> None:
        self._pinned_ip = pinned_ip
        self._fingerprint = fingerprint
        super().__init__(host, port, ssl_context=_tls_kontext(fingerprint), timeout=timeout)

    def _create_socket(self, timeout: float | None = None) -> "ssl.SSLSocket":  # type: ignore[override]
        sock = socket.create_connection((self._pinned_ip, self.port), timeout)
        try:
            tls = self.ssl_context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise
        try:
            _pruefe_pin(tls, self._fingerprint, self.host)
        except BaseException:
            tls.close()
            raise
        return tls


class _GepinntesIMAP4(imaplib.IMAP4):
    """IMAP4 (Klartext + spaeteres STARTTLS) zur vorab geprueften IP."""

    def __init__(self, host: str, port: int, *, pinned_ip: str, timeout: float | None = None) -> None:
        self._pinned_ip = pinned_ip
        super().__init__(host, port, timeout=timeout)

    def _create_socket(self, timeout: float | None = None) -> socket.socket:  # type: ignore[override]
        return socket.create_connection((self._pinned_ip, self.port), timeout)


def _starttls(client: imaplib.IMAP4, fingerprint: str, host: str) -> None:
    """STARTTLS mit Pruefung. Ohne STARTTLS-Faehigkeit wirft imaplib selbst -
    ein Rueckfall auf Klartext findet nicht statt."""
    try:
        client.starttls(ssl_context=_tls_kontext(fingerprint))
        _pruefe_pin(client.sock, fingerprint, host)
    except BaseException:
        try:
            client.shutdown()
        except Exception:  # noqa: BLE001 - urspruenglichen Fehler behalten
            pass
        raise


class _GepinnteMailBox(MailBox):
    """imap_tools-MailBox mit implizitem TLS auf die gepinnte IP."""

    def __init__(self, host: str, port: int, *, pinned_ip: str, timeout: float | None = None,
                 fingerprint: str = "") -> None:
        self._pinned_ip = pinned_ip
        self._fingerprint = fingerprint
        super().__init__(host=host, port=port, timeout=timeout)

    def _get_mailbox_client(self) -> imaplib.IMAP4:
        return _GepinntesIMAP4SSL(self._host, self._port, pinned_ip=self._pinned_ip, timeout=self._timeout,
                                  fingerprint=self._fingerprint)


class _GepinnteMailBoxStartTls(MailBoxStartTls):
    """imap_tools-MailBox mit STARTTLS auf die gepinnte IP (imap_ssl=False)."""

    def __init__(self, host: str, port: int, *, pinned_ip: str, timeout: float | None = None,
                 fingerprint: str = "") -> None:
        self._pinned_ip = pinned_ip
        self._fingerprint = fingerprint
        super().__init__(host=host, port=port, timeout=timeout)

    def _get_mailbox_client(self) -> imaplib.IMAP4:
        client = _GepinntesIMAP4(self._host, self._port, pinned_ip=self._pinned_ip, timeout=self._timeout)
        _starttls(client, self._fingerprint, self._host)
        return client


def _konto_fingerprint(account: MailAccount) -> str:
    """Gespeicherten Fingerprint lesen. Ein kaputter Wert (sollte die API nie
    durchlassen) faellt NICHT auf "alles erlauben" zurueck, sondern bricht ab."""
    try:
        return normalize_fingerprint(getattr(account, "imap_tls_fingerprint", "") or "")
    except ValueError as exc:
        raise TlsZertifikatFehler(f"Hinterlegter Fingerprint ungueltig: {exc}") from exc


def _pinned_ip_fuer(account: MailAccount) -> str:
    """Geprueste IP fuer den IMAP-Host holen; DavUrlError -> HTTP 400 mit Grund."""
    try:
        return resolve_pinned_host(
            account.imap_host, account.imap_port,
            block_private=private_blocked_for(account.user_id),  # 1.99.2, M2
        )
    except DavUrlError as exc:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"IMAP-Server nicht erlaubt: {exc}"
        ) from exc


def _implizites_tls(account: MailAccount) -> bool:
    """Soll implizites TLS benutzt werden? (Befund 11)

    Wichtig fuer Bestandskonten: das Feld imap_ssl wurde bisher NIE gelesen,
    alle Verbindungen liefen mit implizitem TLS. Es gibt also Konten, bei denen
    der Schalter aus ist und die trotzdem funktionieren - typischerweise auf
    Port 993. Port 993 ist per Definition implizites TLS, deshalb hat der Port
    hier Vorrang vor dem Schalter. Nur bei einem anderen Port (z. B. 143) und
    ausgeschaltetem Schalter wird wirklich STARTTLS benutzt.
    """
    if account.imap_port == 993:
        return True
    return bool(getattr(account, "imap_ssl", True))


def _neue_mailbox(account: MailAccount) -> MailBox:
    """MailBox passend zu imap_ssl bauen - immer zur gepinnten IP (Befund 10/11)."""
    ip = _pinned_ip_fuer(account)
    fingerprint = _konto_fingerprint(account)
    klasse = _GepinnteMailBox if _implizites_tls(account) else _GepinnteMailBoxStartTls
    try:
        return klasse(account.imap_host, account.imap_port, pinned_ip=ip, timeout=_IMAP_TIMEOUT,
                      fingerprint=fingerprint)
    except TypeError:  # pragma: no cover - imap_tools ohne timeout-Param
        return klasse(account.imap_host, account.imap_port, pinned_ip=ip, fingerprint=fingerprint)


def zertifikat_abrufen(account: MailAccount) -> dict:
    """Server-Zertifikat holen, OHNE Zugangsdaten zu senden.

    Fuer die Konto-Einstellungen: zeigt Fingerprint, Inhaber, Aussteller,
    Ablauf und ob die normale (CA-)Pruefung bestehen wuerde. Der Nutzer
    vergleicht den Fingerprint und uebernimmt ihn bewusst - automatisch
    gespeichert wird hier nichts (kein "trust on first use" im Hintergrund).
    Gleiche gepinnte IP und gleicher TLS-Modus wie beim echten Verbinden.
    """
    from cryptography import x509

    ip = _pinned_ip_fuer(account)
    host, port = account.imap_host, account.imap_port

    def _handshake(ctx: ssl.SSLContext) -> tuple[ssl.SSLSocket, imaplib.IMAP4 | None]:
        if _implizites_tls(account):
            sock = socket.create_connection((ip, port), _IMAP_TIMEOUT)
            try:
                return ctx.wrap_socket(sock, server_hostname=host), None
            except BaseException:
                sock.close()
                raise
        client = _GepinntesIMAP4(host, port, pinned_ip=ip, timeout=_IMAP_TIMEOUT)
        try:
            client.starttls(ssl_context=ctx)
        except BaseException:
            try:
                client.shutdown()
            except Exception:  # noqa: BLE001
                pass
            raise
        return client.sock, client

    def _schliessen(tls: ssl.SSLSocket, client: imaplib.IMAP4 | None) -> None:
        try:
            if client is not None:
                client.shutdown()
            else:
                tls.close()
        except Exception:  # noqa: BLE001 - nur Aufraeumen
            pass

    tls, client = _handshake(_pin_kontext())
    try:
        der = tls.getpeercert(binary_form=True) or b""
    finally:
        _schliessen(tls, client)
    if not der:
        raise TlsZertifikatFehler("Server hat kein Zertifikat geliefert")

    ca_gueltig, ca_fehler = True, ""
    try:
        tls, client = _handshake(_standard_kontext())
        _schliessen(tls, client)
    except ssl.SSLCertVerificationError as exc:
        ca_gueltig, ca_fehler = False, (getattr(exc, "verify_message", "") or str(exc))[:200]

    cert = x509.load_der_x509_certificate(der)
    return {
        "fingerprint": hashlib.sha256(der).hexdigest(),
        "subject": cert.subject.rfc4514_string(),
        "issuer": cert.issuer.rfc4514_string(),
        "not_after": cert.not_valid_after_utc.isoformat(),
        "ca_valid": ca_gueltig,
        "ca_error": ca_fehler,
    }


def _connect(account: MailAccount, login: str, password: str, folder: str) -> MailBox:
    # timeout bei der Konstruktion bindet schon den TCP-Connect; fällt die
    # imap_tools-Version ohne timeout-Param zurück, setzen wir es danach am Socket.
    with timing.phase("connect"):
        box = _neue_mailbox(account)
    try:
        # No initial SELECT: authenticated capabilities and CONDSTORE must be
        # ready first. Discard any pre-login CAPABILITY response before LOGIN.
        box.client.untagged_responses.pop("CAPABILITY", None)
        with timing.phase("login"):
            box.login(login, password, initial_folder=None)
        try:
            box.client.sock.settimeout(_IMAP_TIMEOUT)
        except Exception:  # noqa: BLE001 - best effort, falls Socket anders heißt
            pass
        _refresh_capabilities(box)
        _select(box, folder or "INBOX")
    except Exception:
        # The pool does not own this box yet. Release a failed setup locally,
        # without sending LOGOUT over a potentially desynchronised connection.
        try:
            box.client.shutdown()
        except Exception:  # noqa: BLE001 - preserve the original setup failure
            pass
        raise
    return box


def open_idle_connection(account: MailAccount, password: str) -> MailBox:
    """EIGENE Verbindung fuer den IDLE-Waechter (mail/idle_watch.py).

    Bewusst NICHT aus dem Pool: eine Verbindung im IDLE ist dauerhaft belegt und
    wuerde dort einen Platz fuer Sync/Loeschen blockieren. Gleicher Aufbau wie
    jede andere Verbindung (gepinnte IP, TLS-Pruefung, Fingerprint), Posteingang
    ausgewaehlt."""
    return _connect(account, account.auth_user or account.email, password, "INBOX")


def supports_idle(box: MailBox) -> bool:
    """Kann der Server IDLE (RFC 2177)? Nach dem Login gelesene Faehigkeiten."""
    return "IDLE" in tuple(getattr(box.client, "capabilities", ()) or ())


def close_idle_connection(box: MailBox | None) -> None:
    _close(box)


def _close(box: MailBox | None) -> None:
    if box is None:
        return
    try:
        with timing.phase("logout"):
            box.logout()
    except Exception:  # pragma: no cover - best effort
        pass


def pool_status() -> list[dict]:
    """Wer belegt gerade welche Verbindung, und seit wann?

    Damit waren am 02.09.2026 drei Blockade-Ursachen ueberhaupt erst auffindbar
    (Block-Sweep, Ordnerzaehler, Papierkorb-Aufraeumen). Nur Metadaten, keine
    Zugangsdaten - der Pool-Schluessel enthaelt Login und Mailserver.
    """
    jetzt = time.monotonic()
    out: list[dict] = []
    with _POOL_LOCK:
        eintraege = [(k, list(v)) for k, v in _POOL.items()]
    for key, conns in eintraege:
        konto = key.split(":", 1)[0]
        for nr, c in enumerate(conns, 1):
            h = c.holder
            out.append({
                "account_id": int(konto) if konto.isdigit() else None,
                "verbindung": nr,
                "von": len(conns),
                "belegt": h is not None,
                "operation": h[0] if h else None,
                "ordner": h[1] if h else None,
                "haelt_seit_s": round(jetzt - h[2], 1) if h else None,
                "gilt_als_haengend": _is_stuck(c),
                "verbindung_offen": c.box is not None,
                "leerlauf_s": round(jetzt - c.last_used, 1) if c.last_used else None,
            })
    return out


def _reap_idle() -> None:
    """Schliesst Verbindungen, die laenger als _IDLE_TTL ungenutzt sind.

    Nur im Hintergrund aufrufen: LOGOUT kann auf das Netzwerk warten. Die
    Verbindung bleibt bis zum Schliessen gesperrt UND im Kontingent gezaehlt.
    Danach nur dieses Objekt entfernen, niemals einen alten Snapshot zurueck-
    schreiben: waehrend LOGOUT koennen neue Verbindungen hinzugekommen sein.
    """
    now = time.monotonic()
    with _POOL_LOCK:
        keys = list(_POOL)
    for key in keys:
        with _POOL_LOCK:
            conns = list(_POOL.get(key, ()))
        for c in conns:
            if now - c.last_used <= _IDLE_TTL:
                continue
            if not c.lock.acquire(blocking=False):
                continue
            try:
                # Eine Ausleihe kann zwischen erster Alterspruefung und Sperre
                # fertig geworden sein. Dann ist die Verbindung wieder frisch.
                if now - c.last_used <= _IDLE_TTL:
                    continue
                _close(c.box)  # niemals unter der globalen Pool-Sperre
                c.box = None
                c.folder = None
                with _POOL_LOCK:
                    current = _POOL.get(key)
                    if current is not None and c in current:
                        current.remove(c)
                        if not current:
                            _POOL.pop(key, None)
            finally:
                c.lock.release()


def _run_idle_reaper() -> None:
    try:
        _reap_idle()
    except Exception:  # noqa: BLE001 - Pflege darf keine Mail-Aktion kippen
        # Keine Provider-Antwort/Zugangsdaten in diese Hintergrund-Fehlermeldung.
        logger.warning("IMAP-Pool-Aufraeumen fehlgeschlagen; spaeter erneut versuchen")


def _schedule_reap_idle() -> None:
    """Best-effort, non-blocking: maximal ein Sweep je Intervall und Prozess."""
    global _REAPER_THREAD, _REAPER_NEXT
    if not _REAPER_LOCK.acquire(blocking=False):
        return
    try:
        now = time.monotonic()
        if now < _REAPER_NEXT or (_REAPER_THREAD is not None and _REAPER_THREAD.is_alive()):
            return
        _REAPER_NEXT = now + _REAPER_INTERVAL
        worker = threading.Thread(target=_run_idle_reaper, name="selfmailer-imap-reaper", daemon=True)
        try:
            worker.start()
        except RuntimeError:
            # Thread-Limit/Shutdown: beim naechsten Intervall erneut probieren,
            # aber nie die schon abgeschlossene Mail-Aktion als Fehler melden.
            logger.warning("IMAP-Pool-Aufraeumer konnte nicht gestartet werden")
        else:
            _REAPER_THREAD = worker
    finally:
        _REAPER_LOCK.release()


def _ensure_box(conn: _Conn, account: MailAccount, login: str, password: str, folder: str) -> MailBox:
    """Die Verbindung einer Pool-Stelle nutzbar machen - ohne NOOP-Rundreise.

    Hier stand bis 1.85.0 ein ``box.client.noop()`` als Lebenszeichen-Pruefung
    bei JEDER Wiederverwendung. Das kostete eine komplette IMAP-Rundreise: auf
    einem normalen Konto ~170 ms, auf einem langsamen Gmail-Konto am
    03.09.2026 gemessene ~2,8 s - und zwar bei jeder einzelnen Operation.

    Die Pruefung war den Preis nicht wert:
    - Sie garantiert nichts. Die Verbindung kann zwischen NOOP und echtem
      Kommando genauso sterben.
    - Was wirklich schuetzt, ist _IDLE_TTL: alles, was laenger als 240 s
      ungenutzt war, wird ohnehin geschlossen und neu aufgebaut. Server halten
      IMAP-Verbindungen laut RFC 3501 mindestens 30 min - eine Verbindung, die
      vor weniger als vier Minuten noch geantwortet hat, lebt praktisch immer.
    - Stirbt sie doch (Serverneustart, Netzaussetzer), scheitert das echte
      Kommando. ``_mailbox`` verwirft die Verbindung dann und gibt den Fehler
      weiter; der naechste Versuch baut neu auf. Eine Operation schlaegt also
      einmal fehl statt jede Operation langsam zu sein.

    Das SELECT unten ist der eine Fall, den wir GRATIS abfangen koennen: es ist
    ein echtes Kommando, das hier sowieso laeuft, also noch vor dem ``yield``
    in ``_mailbox``. Scheitert es, bauen wir einmal neu auf und machen weiter -
    der Aufrufer merkt nichts.
    """
    box = conn.box
    binding = (getattr(account, "secret_enc", None), getattr(account, "imap_ssl", True),
               getattr(account, "imap_tls_fingerprint", ""))
    if box is not None:
        setattr(box, "_sm_selected_generation", None)
    if box is not None and (time.monotonic() - conn.last_used > _IDLE_TTL or
                            (conn.binding is not None and conn.binding != binding)):
        _close(box)
        box = conn.box = None
    if box is None:
        box = _connect(account, login, password, folder)
        conn.box = box
        conn.binding = binding
        conn.folder = folder
        return box
    if folder and conn.folder != folder:
        try:
            _select(box, folder)
        except Exception:  # noqa: BLE001 - Verbindung tot -> einmal neu aufbauen
            _close(box)
            conn.box = None
            box = _connect(account, login, password, folder)
            conn.box = box
            conn.binding = binding
        conn.folder = folder
    return box


def _greife_zu(key: str, folder: str, limit: int) -> "_Conn | None":
    """Eine freie Verbindung belegen - oder eine neue anlegen, wenn Platz ist.

    Bevorzugt eine Verbindung, die den gewuenschten Ordner schon ausgewaehlt hat:
    das spart ein SELECT, und bei einem langsamen Konto ist jede eingesparte
    Runde spuerbar. Gibt die BELEGTE Verbindung zurueck (Sperre gehalten) oder
    None, wenn gerade alle in Benutzung sind.
    """
    with _POOL_LOCK:
        conns = _POOL.setdefault(key, [])

        # Haengende Verbindungen aussortieren: der haengende Thread haelt seine
        # eigene Sperre weiter und raeumt sein Objekt selbst ab. Wir nehmen sie
        # nur aus dem Pool, damit sie niemanden mehr aufhaelt.
        haenger = [c for c in conns if _is_stuck(c)]
        if haenger:
            for c in haenger:
                h = c.holder
                logger.warning(
                    "IMAP-Verbindung haengt seit %.0fs (op=%s, folder=%s) - aus dem Pool entfernt",
                    time.monotonic() - h[2], h[0], h[1],
                )
                conns.remove(c)

        # 1) Freie mit passendem Ordner, 2) irgendeine freie
        for passend in (True, False):
            for c in conns[:limit]:
                if passend and c.folder != folder:
                    continue
                if c.lock.acquire(blocking=False):
                    return c

        # 3) Platz im Kontingent -> neue Verbindung anlegen. Der Aufbau selbst
        #    passiert BEWUSST ausserhalb dieser Sperre (er kann Sekunden dauern).
        if len(conns) < limit:
            c = _Conn()
            c.lock.acquire()
            conns.append(c)
            return c
    return None


# Hintergrund-Ablaeufe, die NEUE Mails finden sollen. Bleibt der Ordner auf einer
# Pool-Verbindung ausgewaehlt, zeigt der Server dort neue Mails erst nach einem
# Kommando, das den Stand auffrischt: Dovecot beantwortet UID SEARCH noch mit dem
# alten Stand. Der IDLE-Durchlauf fand die gemeldete Mail dann nicht, Push kam eine
# Mail zu spaet. Nur hier eine Runde NOOP - Nutzer-Aktionen bleiben ohne.
_AUFFRISCHEN_OPS = frozenset({"sync-idle", "sync-hintergrund", "apply_rules", "apply_rules-neu"})


@contextmanager
def _mailbox(
    account: MailAccount, password: str, folder: str = "INBOX", *, read_fallback: bool = False,
    lock_timeout: float | None = None, op: str = "?",
) -> Iterator[MailBox]:
    """Eine IMAP-Verbindung des Kontos ausleihen.

    ``read_fallback``: Nutzer-Aktionen (Mail oeffnen, loeschen, Flags) duerfen das
    normale Kontingent um _POOL_EXTRA ueberziehen - sie sollen nie warten, nur
    weil im Hintergrund synchronisiert wird.
    ``lock_timeout``: eigene Wartezeit (Default _LOCK_TIMEOUT). Interaktive
    Aufrufe setzen das kurz und melden lieber schnell "gerade beschaeftigt".
    ``op``: Kurzname der Operation, erscheint in pool_status() und im Log.
    """
    login = account.auth_user or account.email
    _reject_folder_ctrl(folder)  # CRLF-/Steuerzeichen-Schutz für JEDE Ordnerauswahl

    # Pool aus (oder Konto ohne id) -> oeffnen, nutzen, schliessen.
    if not _POOL_ENABLED or account.id is None:
        box = _connect(account, login, password, folder)
        try:
            yield box
        finally:
            _close(box)
        return

    key = _pool_key(account, login)
    limit = _POOL_SIZE + (_POOL_EXTRA if read_fallback else 0)
    frist = lock_timeout if lock_timeout is not None else _LOCK_TIMEOUT

    with timing.phase("pool_wait"):
        wait0 = time.monotonic()
        conn = _greife_zu(key, folder, limit)
        while conn is None:
            if time.monotonic() - wait0 >= frist:
                with _POOL_LOCK:
                    belegte = list(_POOL.get(key, ()))
                _log_busy(account, op, folder, belegte, time.monotonic() - wait0)
                raise ImapBusyError()
            time.sleep(_WAIT_TICK)
            conn = _greife_zu(key, folder, limit)
    _log_wait(account, op, folder, time.monotonic() - wait0)

    conn.holder = (op, folder, time.monotonic())
    try:
        # _ensure_box MUSS im try stehen: scheitert es, nachdem conn.box gesetzt
        # wurde (z. B. folder.set wirft), liefe sonst kein Cleanup.
        vorher = conn.box if conn.folder == folder else None
        box = _ensure_box(conn, account, login, password, folder)
        if vorher is not None and box is vorher and op in _AUFFRISCHEN_OPS:
            box.client.noop()
        yield box
        conn.last_used = time.monotonic()
    except Exception:
        # Verbindung koennte nach einem Fehler in unklarem Zustand sein -> verwerfen.
        _close(conn.box)
        conn.box = None
        conn.folder = None
        raise
    finally:
        conn.holder = None
        conn.lock.release()
        _schedule_reap_idle()


def quota(account: MailAccount, password: str) -> dict | None:
    """Speicherbelegung des Kontos (IMAP QUOTA, RFC 2087) — {used, limit} in Bytes.
    None, wenn der Server keine QUOTA-Extension anbietet (z. B. web.de/Courier)."""
    try:
        with _mailbox(account, password, folder="INBOX", op="quota") as box:
            client = box.client
            caps = tuple(str(c).upper() for c in (getattr(client, "capabilities", ()) or ()))
            if "QUOTA" not in caps:
                return None
            typ, data = client.getquotaroot("INBOX")
            if typ != "OK":
                return None
            # data enthält u. a. eine Zeile wie: b'"" (STORAGE 512000 1024000)'
            # STORAGE ist in 1024-Byte-Einheiten (RFC 2087).
            for line in data or []:
                s = line.decode("utf-8", "replace") if isinstance(line, (bytes, bytearray)) else str(line)
                m = re.search(r"STORAGE\s+(\d+)\s+(\d+)", s)
                if m:
                    return {"used": int(m.group(1)) * 1024, "limit": int(m.group(2)) * 1024}
    except Exception:  # noqa: BLE001 - Quota ist Komfort, nie hart scheitern
        return None
    return None


def _liste_ordner(account: MailAccount, password: str, box: MailBox) -> dict[str, tuple]:
    """Ordnernamen -> LIST-Flags, robust ueber mehrere LIST-Varianten.

    Viele Server (z. B. web.de/Courier) zeigen INBOX-Unterordner beim einfachen
    LIST "" "*" nicht - daher die zweite Variante. Beide sind voneinander
    unabhaengig und laufen deshalb NEBENEINANDER: auf einem Konto, das je
    IMAP-Kommando rund zwei Sekunden braucht, halbiert das die Wartezeit. Am
    03.09.2026 gemessen: die reine Ordnerliste eines Gmail-Kontos brauchte
    5,9 s - mehr als die Haelfte der kompletten Zaehler-Abfrage.

    Die dritte Variante (nur abonnierte) ist Notnagel fuer Server, bei denen
    beide nichts liefern. Sie ist eine Teilmenge der ersten und lief bisher
    trotzdem jedes Mal mit - eine ganze Runde umsonst.

    Reihenfolge zaehlt: die ZUERST gesehenen Flags gewinnen, spaetere Varianten
    ueberschreiben sie nicht.
    """
    roh: dict[int, list[tuple[str, tuple]]] = {}

    def hole(nr: int, bx: MailBox, *args, **kw) -> None:
        try:
            roh[nr] = [
                (f.name, tuple(getattr(f, "flags", ()) or ()))
                for f in bx.folder.list(*args, **kw) if f.name
            ]
        except Exception:  # noqa: BLE001 - einzelne LIST-Variante darf scheitern
            roh[nr] = []

    def helfer() -> None:
        try:
            with _mailbox(
                account, password,
                lock_timeout=_HELPER_WAIT, op="list_folders-helfer",
            ) as b:
                hole(2, b, "INBOX", "*")
        except Exception:  # noqa: BLE001 - keine Verbindung frei
            roh.pop(2, None)

    t = None
    if _POOL_ENABLED and account.id is not None:
        t = threading.Thread(target=helfer, daemon=True)
        t.start()

    hole(1, box, "", "*")
    if t is not None:
        t.join(timeout=_LOCK_TIMEOUT)
    # Kam der Helfer nicht durch (keine freie Verbindung), holt der Aufrufer die
    # Variante selbst nach - langsamer, aber nie mit fehlenden Ordnern.
    if 2 not in roh:
        hole(2, box, "INBOX", "*")

    out: dict[str, tuple] = {}
    for nr in (1, 2):
        for name, flags in roh.get(nr, ()):
            out.setdefault(name, flags)
    if not out:
        hole(3, box, "", "*", subscribed_only=True)
        for name, flags in roh.get(3, ()):
            out.setdefault(name, flags)
    return out


def _sortiere_ordner(namen) -> list[str]:
    """INBOX immer zuerst, Rest alphabetisch (case-insensitiv)."""
    return sorted(namen, key=lambda n: (n.upper() != "INBOX", n.lower()))


def list_folders(account: MailAccount, password: str) -> list[str]:
    """Listet Ordner robust ueber mehrere LIST-Varianten (siehe _liste_ordner)."""
    with _mailbox(account, password, op="list_folders") as box:
        namen = _liste_ordner(account, password, box)
    return _sortiere_ordner(namen) or ["INBOX"]


def list_uids(account: MailAccount, password: str, folder: str = "INBOX", *, uidvalidity: int | None = None) -> list[str]:
    """Alle UIDs eines Ordners (neueste zuerst). Live-Fallback für "Alle
    auswählen", wenn der Cache nicht greift. Nur UIDs, kein Body."""
    with _mailbox(account, password, folder=folder, read_fallback=True, op="list_uids") as box:
        if uidvalidity is not None:
            mailbox_generation(box, folder, uidvalidity)
        return list(reversed([u for u in box.uids() if u]))


def _status_of(box: MailBox, name: str, special: str) -> tuple[int, int] | None:
    """(ungelesen, gesamt) eines Ordners - None, wenn STATUS scheitert.

    Seit 1.99.1 None statt (0, 0): eine Null wurde gespeichert und loeste beim
    naechsten guten Lauf einen falschen "N neue Mails"-Push fuer alte Mails aus.

    KEIN teures STATUS fuer:
     - Noselect-Container (Backslash-Flag) (z. B. Gmail "[Gmail]") - nicht selektierbar.
     - virtuelle Gmail-Label-Ordner (Alle Nachrichten/Wichtig/Markiert): reine
       Sichten auf schon gezaehlte Mails -> kein Badge noetig; ihr STATUS ist bei
       Gmail zudem langsam/riesig. Ordner bleibt gelistet und ueber die Liste
       selbst oeffenbar (dann Live-Load).
    """
    if special == "noselect" or special in _VIRTUAL_GMAIL_KINDS:
        return 0, 0
    try:
        st = box.folder.status(name, ["MESSAGES", "UNSEEN"])
        return int(st.get("UNSEEN", 0) or 0), int(st.get("MESSAGES", 0) or 0)
    except Exception:  # noqa: BLE001 - einzelner STATUS darf scheitern
        return None


def _zaehl_ab(box: MailBox, aufgaben: "queue.Queue", ergebnis: dict, lock: threading.Lock) -> None:
    """Ordner aus der Warteschlange zaehlen, bis sie leer ist."""
    while True:
        try:
            name, special = aufgaben.get_nowait()
        except queue.Empty:
            return
        werte = _status_of(box, name, special)
        with lock:
            ergebnis[name] = werte


def _count_helfer(
    account: MailAccount, password: str, aufgaben: "queue.Queue",
    ergebnis: dict, lock: threading.Lock,
) -> None:
    """Helfer-Thread mit EIGENER Verbindung aus dem Pool.

    Bekommt er innerhalb von _HELPER_WAIT keine, gibt er auf - der
    Aufrufer zaehlt dann eben alles selbst. Ein Helfer darf nie dazu fuehren,
    dass ein Zaehler fehlt.
    """
    try:
        with _mailbox(
            account, password,
            lock_timeout=_HELPER_WAIT, op="folder_counts-helfer",
        ) as box:
            _zaehl_ab(box, aufgaben, ergebnis, lock)
    except Exception:  # noqa: BLE001 - keine Verbindung frei / Verbindung tot
        return


def folder_counts(account: MailAccount, password: str) -> list[dict]:
    """Wie list_folders, aber mit Ungelesen-/Gesamt-Zaehlern je Ordner (IMAP STATUS).

    Pro Ordner ein STATUS - die verteilen sich auf bis zu _COUNT_WORKERS
    Verbindungen des Kontos. Der Aufrufer zaehlt auf seiner eigenen immer mit,
    damit die Liste auch dann vollstaendig wird, wenn kein Helfer zum Zug kommt.
    """
    with _mailbox(account, password, op="folder_counts") as box:
        # Flags je Ordner fuer die SPECIAL-USE-Erkennung.
        flags_by_name = _liste_ordner(account, password, box)
        if not flags_by_name:
            # Jeder Server listet mindestens INBOX - leer heisst: LIST ist gescheitert.
            # Nicht mit einer Rumpfliste weitermachen, sonst verschwaenden alle
            # Ordner aus dem Cache (seit 1.99.1).
            raise RuntimeError("Ordnerliste leer (LIST fehlgeschlagen)")
        names = _sortiere_ordner(flags_by_name)
        specials = {n: _folder_special(n, flags_by_name.get(n, ())) for n in names}

        aufgaben: queue.Queue = queue.Queue()
        for n in names:
            aufgaben.put((n, specials[n]))
        ergebnis: dict[str, tuple[int, int]] = {}
        lock = threading.Lock()

        # Nur so viele Helfer, wie es ueberhaupt teure STATUS-Aufrufe gibt.
        teuer = sum(
            1 for n in names
            if specials[n] != "noselect" and specials[n] not in _VIRTUAL_GMAIL_KINDS
        )
        anzahl = 0
        if _POOL_ENABLED and account.id is not None:
            anzahl = max(0, min(_COUNT_WORKERS - 1, teuer - 1))
        helfer = [
            threading.Thread(
                target=_count_helfer,
                args=(account, password, aufgaben, ergebnis, lock),
                daemon=True,
            )
            for _ in range(anzahl)
        ]
        for t in helfer:
            t.start()

        _zaehl_ab(box, aufgaben, ergebnis, lock)
        for t in helfer:
            t.join(timeout=_LOCK_TIMEOUT)

        # Was ein haengender Helfer liegen liess, holt der Aufrufer nach: ein
        # fehlender Zaehler waere ein falsches Badge, kein leeres.
        # Gescheiterte STATUS (z. B. tote Helfer-Verbindung) einmal selbst wiederholen.
        for n in names:
            if ergebnis.get(n) is None:
                ergebnis[n] = _status_of(box, n, specials[n])

    with lock:
        werte = dict(ergebnis)
    out = []
    for n in names:
        w = werte.get(n)
        if w is None:
            # Unbekannt, NICHT 0: Cache und Push behalten den alten Stand.
            out.append({"name": n, "unseen": 0, "total": 0, "special": specials[n], "failed": True})
        else:
            out.append({"name": n, "unseen": w[0], "total": w[1], "special": specials[n]})
    return out


def inbox_unseen(account: MailAccount, password: str, folder: str = "INBOX") -> int:
    """Nur die Ungelesen-Zahl EINES Ordners via IMAP STATUS — schnell (1 Login,
    1 STATUS, KEIN Header-Download). Für die Dashboard-Übersicht, damit der
    Live-Abruf nicht in einen vollen Sync großer Postfächer läuft (Timeout)."""
    with _mailbox(account, password, op="inbox_unseen") as box:
        st = box.folder.status(folder, ["UNSEEN"])
        return int(st.get("UNSEEN", 0) or 0)


def set_flags_many(
    account: MailAccount, password: str, uids: list[str], folder: str = "INBOX",
    *, seen: bool | None = None, flagged: bool | None = None, uidvalidity: int | None = None,
) -> int:
    """Setzt Seen/Flagged für VIELE UIDs in EINER IMAP-Session (statt N Logins).

    In 200er-Chunks, damit das STORE-Kommando nicht zu lang wird (manche Server
    begrenzen die Zeilenlänge). Für "alles als gelesen" bei großen Ordnern."""
    uids = [u for u in uids if u]
    if not uids or (seen is None and flagged is None):
        return 0
    # read_fallback: bei belegtem Konto frische Kurzverbindung statt 503 (s. set_flags).
    with _mailbox(account, password, folder=folder, read_fallback=True, op="set_flags_many") as box:
        if uidvalidity is not None:
            mailbox_generation(box, folder, uidvalidity)
        for i in range(0, len(uids), 200):
            chunk = uids[i:i + 200]
            if seen is not None:
                _store_flags(box, chunk, SEEN, seen)
            if flagged is not None:
                _store_flags(box, chunk, FLAGGED, flagged)
    return len(uids)


def _snippet(text: str, html: str) -> str:
    """Kurze 1-Zeilen-Vorschau aus Text- oder HTML-Body.

    Beim HTML-Pfad zuerst <style>/<script>/<head> KOMPLETT entfernen (inkl. Inhalt)
    — nur Tags zu strippen ließ CSS-Quelltext in der Vorschau stehen
    („@media all and (max-width: 480px) …" bei Newsletter-Mails)."""
    src = text
    if not src:
        h = re.sub(r"(?is)<(style|script|head)[^>]*>.*?</\1>", " ", html or "")
        h = re.sub(r"(?is)<!--.*?-->", " ", h)
        src = unescape(re.sub(r"<[^>]+>", " ", h))
    return " ".join(src.split())[:160]


def thread_headers(msg) -> dict:
    """Thread-relevante Header einer Mail als flaches dict.

    ``msg.headers`` liefert je Header ein Tupel von Rohwerten (Groß-/Kleinschreibung
    egal, Schlüssel sind kleingeschrieben). Für die Konversations-Gruppierung
    brauchen wir Message-ID (Identität), In-Reply-To (direkte Antwort) und
    References (ganze Kette). Fehlt etwas, bleibt es leer — das Frontend fällt dann
    auf die Betreff-Heuristik zurück."""
    h = getattr(msg, "headers", None) or {}

    def first(name: str) -> str:
        vals = h.get(name) or ()
        return (vals[0] if vals else "").strip()

    return {
        "message_id": first("message-id"),
        "in_reply_to": first("in-reply-to"),
        "references": first("references"),
    }


# "Re:/AW:/Fwd:/WG: …" vorne (auch mehrfach) abschneiden → Basis-Betreff für die
# ordnerübergreifende Thread-Suche (IMAP SEARCH SUBJECT).
_SUBJ_PREFIX_RE = re.compile(r"^\s*(re|aw|fwd?|wg|sv|antw?|antwort)\s*(\[\d+\])?\s*:\s*", re.IGNORECASE)


def keywords_of(msg) -> list[str]:
    """Benutzer-Keywords (Labels) einer Mail — alle Flags OHNE führenden Backslash
    (\\Seen, \\Flagged usw. sind Systemflags und werden ausgelassen)."""
    return [f for f in (msg.flags or ()) if f and not f.startswith("\\")]


def set_keyword(
    account: MailAccount, password: str, uid: str, folder: str, keyword: str, on: bool,
    *, uidvalidity: int | None = None,
) -> bool:
    """Setzt/entfernt ein IMAP-Keyword (Label) an einer Nachricht. Liefert False,
    wenn der Server keine Keywords erlaubt (best effort, kein Absturz)."""
    if not keyword:
        return False
    try:
        with _mailbox(account, password, folder=folder, op="set_keyword") as box:
            if uidvalidity is not None:
                mailbox_generation(box, folder, uidvalidity)
            _store_flags(box, uid, keyword, on)
        return True
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - Server ohne PERMANENTFLAGS \\* o. Ä.
        _log_imap_problem("Keyword %r setzen fehlgeschlagen (account_id=%s)", keyword, account.id, exc=exc)
        return False


def set_keyword_many(
    account: MailAccount, password: str, uids: list[str], folder: str, keyword: str, on: bool,
    *, uidvalidity: int | None = None,
) -> list[str]:
    """Setzt/entfernt ein IMAP-Keyword (Label) für mehrere Nachrichten in EINER Session.

    Liefert die UIDs, bei denen der Server zugestimmt hat. Lehnt er ab (z. B. keine
    Keywords erlaubt), fehlen sie in der Liste - der Aufrufer muss das melden."""
    uids = [u for u in uids if u]
    if not keyword or not uids:
        return []
    done: list[str] = []
    try:
        with _mailbox(account, password, folder=folder, op="set_keyword_many") as box:
            if uidvalidity is not None:
                mailbox_generation(box, folder, uidvalidity)
            for i in range(0, len(uids), _STORE_CHUNK):
                chunk = uids[i:i + _STORE_CHUNK]
                try:
                    _store_flags(box, chunk, keyword, on)
                except Exception:  # noqa: BLE001 - Teilerfolg: was bestaetigt ist, zaehlt
                    raise BatchLabelTeilerfolg(done) from None
                done.extend(chunk)
    except HTTPException:
        raise
    except BatchLabelTeilerfolg:
        raise
    except Exception as exc:  # noqa: BLE001 - z. B. Server ohne eigene Keywords
        _log_imap_problem("Keyword %r Batch fehlgeschlagen (account_id=%s)", keyword, account.id, exc=exc)
    return done


class BatchLabelTeilerfolg(Exception):
    """Ein Chunk wurde abgelehnt; die Eigenschaft ``done`` traegt die UIDs,
    bei denen der Server vorher zugestimmt hat (Teil-Erfolg)."""

    def __init__(self, done: list[str]):
        super().__init__("Batch-Label nur teilweise erfolgreich")
        self.done = done


# Suchfelder, deren Wert Umlaute enthalten darf -> IMAP-Suchschluessel.
_UTF8_SEARCH_KEYS = {"text": "TEXT", "from_": "FROM", "to": "TO", "subject": "SUBJECT"}


def _search_uids(box: MailBox, crit: dict) -> list[str]:
    """UID SEARCH (UND-Verknuepfung von crit), das auch Umlaute kann (seit 1.99.1).

    imap_tools sucht mit CHARSET US-ASCII und wirft bei "Müller" schon beim
    Kodieren einen UnicodeEncodeError - die Suche lieferte still nichts, und
    Antworten mit Umlaut-Betreff fehlten in der Unterhaltung.

    Nicht-ASCII-Werte gehen als IMAP-Literal ({n} + Bytes) mit CHARSET UTF-8 raus;
    Gmail lehnt 8-Bit-Zeichen in einem normalen String ab ("Could not parse
    command"). imaplib kann nur EIN Literal je Befehl, deshalb je Umlaut-Feld ein
    eigenes SEARCH und Schnittmenge mit dem Rest. Reines ASCII wie bisher."""
    ascii_teil: dict = {}
    utf8: list[tuple[str, str]] = []
    for key, val in crit.items():
        if key in _UTF8_SEARCH_KEYS and isinstance(val, str) and not val.isascii():
            utf8.append((_UTF8_SEARCH_KEYS[key], val))
        else:
            ascii_teil[key] = val
    if not utf8:
        return box.uids(AND(**crit))
    mengen: list[set[str]] = []
    if ascii_teil:
        mengen.append(set(box.uids(AND(**ascii_teil))))
    for key, val in utf8:
        box.client.literal = val.encode("utf-8")
        typ, data = box.client.uid("SEARCH", "CHARSET", "UTF-8", key)
        if typ != "OK":
            raise RuntimeError(f"SEARCH fehlgeschlagen: {typ}")
        roh = data[0] if data and data[0] else b""
        mengen.append(set((roh.decode() if isinstance(roh, bytes) else str(roh)).split()))
    treffer = set.intersection(*mengen) if mengen else set()
    return sorted((u for u in treffer if u.isdigit()), key=int)


def _base_subject(subject: str) -> str:
    s = (subject or "").strip()
    for _ in range(10):
        n = _SUBJ_PREFIX_RE.sub("", s)
        if n == s:
            break
        s = n
    return s.strip()


def fetch_headers(box, uids: list[str], *, reverse: bool = False, deadline_s: float | None = None):
    """Known UIDs: no extra SEARCH, header + MIME metadata only, batches of 50."""
    from .metadata import header_messages

    ordered = list(reversed(uids)) if reverse else list(uids)
    started = time.monotonic()
    for offset in range(0, len(ordered), 50):
        if offset and deadline_s is not None and time.monotonic() - started >= deadline_s:
            break
        chunk = ordered[offset:offset + 50]
        try:
            rows = header_messages(box, chunk)
        except (ValueError, AttributeError, TypeError):  # never download bodies as a list fallback
            logger.debug("BODYSTRUCTURE unavailable, attachment indicator deferred", exc_info=True)
            rows = list(box.fetch(AND(uid=",".join(chunk)), uid_list=chunk, headers_only=True, mark_seen=False, bulk=True))
            for msg in rows:
                msg.has_attachments_hint = False
        order = {uid: index for index, uid in enumerate(chunk)}
        for msg in sorted((m for m in rows if m.uid in order), key=lambda m: order[m.uid]):
            yield msg


def has_attachments(msg) -> bool:
    return getattr(msg, "has_attachments_hint", None) if hasattr(msg, "has_attachments_hint") else bool(msg.attachments)


def collect_thread(
    account: MailAccount, password: str, folder: str, uid: str, *, per_folder: int = 50, uidvalidity: int | None = None
) -> list[dict]:
    """Sammelt ALLE Nachrichten einer Konversation über mehrere Ordner hinweg —
    besonders die EIGENEN Antworten aus „Gesendet", damit der Verlauf gesendet +
    empfangen zusammen zeigt (wie Synology MailPlus).

    Ansatz: Betreff der geöffneten Mail auf den Basis-Betreff reduzieren und in den
    relevanten Ordnern (aktueller Ordner, Gesendet, Posteingang) per IMAP SEARCH
    SUBJECT suchen. Bewusst betreffbasiert (wie die Frontend-Gruppierung) — robust,
    auch wenn ein Client keine References mitschickt. Papierkorb/Spam bleiben außen
    vor. Pro Ordner gedeckelt, damit ein generischer Betreff die Suche nicht sprengt.
    """
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    generations: dict[str, int] = {}

    def add(fol: str, msg) -> None:
        key = (fol, msg.uid or "")
        if not msg.uid or key in seen:
            return
        seen.add(key)
        out.append({
            "uid": msg.uid, "folder": fol, "subject": msg.subject, "from": msg.from_,
            "uidvalidity": generations.get(fol, 0),
            "date": msg.date_str, "seen": SEEN in msg.flags, "flagged": FLAGGED in msg.flags,
            "snippet": _snippet(msg.text or "", msg.html or ""), "has_attachments": has_attachments(msg),
            "labels": keywords_of(msg),
            **thread_headers(msg),
        })

    def collect_in(box: MailBox, fol: str) -> None:
        """Sammelt die Betreff-Treffer des GERADE ausgewählten Ordners ``fol``.

        Erwartet, dass ``box`` bereits auf ``fol`` selektiert ist — es wird hier
        KEIN Ordnerwechsel gemacht (siehe Kommentar am Aufrufer)."""
        generations[fol] = mailbox_generation(box, fol)
        uids = _search_uids(box, {"subject": base})
        sel = uids[-per_folder:]
        if not sel:
            return
        for m in fetch_headers(box, sel):
            add(fol, m)

    # Ausgangsordner: eine Session, in der wir NICHT den Ordner wechseln.
    # (Früher schaltete diese Funktion per box.folder.set() nacheinander durch
    # mehrere Ordner derselben Pool-Verbindung — die Verbindung landete danach mit
    # einem conn.folder im Pool, das nicht dem real selektierten Ordner entsprach.
    # Ein nachfolgender Zugriff bekam sie als "passend" ohne SELECT und arbeitete
    # still im falschen Ordner. Deshalb jetzt je Ordner eine eigene kurze Session,
    # genau wie search_messages.)
    with _mailbox(account, password, folder=folder, op="collect_thread") as box:
        generations[folder] = mailbox_generation(box, folder, uidvalidity)
        target = None
        for m in box.fetch(AND(uid=uid), uid_list=[uid], headers_only=True, mark_seen=False, limit=1):
            target = m
            break
        if target is None:
            return []
        # Steuerzeichen (z. B. CR/LF aus einem Encoded-Word) nie ins IMAP-SEARCH.
        base = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", _base_subject(target.subject or "")).split())[:200]
        if not base:
            add(folder, target)  # ohne sinnvollen Betreff nur die eine Mail
            return out
        sent = _sent_folder(box)  # nur LIST, kein SELECT — Ordner bleibt folder
        collect_in(box, folder)   # Ausgangsordner ist bereits selektiert

    # Restliche Ordner je in EIGENER Session (kein Ordnerwechsel auf einer
    # geteilten Pool-Verbindung).
    rest: list[str] = []
    for f in (sent, "INBOX"):
        if f and f != folder and f not in rest:
            rest.append(f)
    for fol in rest:
        try:
            with _mailbox(account, password, folder=fol, op="collect_thread") as box:
                collect_in(box, fol)
        except Exception as exc:  # noqa: BLE001 - einzelner Ordner darf die Sammlung nicht kippen
            _log_imap_problem("Thread-Suche in %r fehlgeschlagen (account_id=%s)", fol, account.id, exc=exc)
            continue
    return out


def list_messages(
    account: MailAccount, password: str, folder: str = "INBOX", limit: int = 50, offset: int = 0
) -> list[dict]:
    out: list[dict] = []
    # Header + BODYSTRUCTURE pro 50er-Paket, keine Body-/Anhang-Downloads.
    # offset/limit auf der absteigenden UID-Liste bleibt die Paginierung.
    page = slice(offset, offset + limit)
    with _mailbox(account, password, folder=folder, read_fallback=True, op="list_messages") as box:
        generation = mailbox_generation(box, folder)
        uids = list(reversed(box.uids()))[page]
        for msg in fetch_headers(box, uids):
            out.append(
                {
                    "uid": msg.uid or "",
                    "uidvalidity": generation, "folder": folder,
                    "subject": msg.subject,
                    "from": msg.from_,
                    "date": msg.date_str,
                    "seen": SEEN in msg.flags,
                    "flagged": FLAGGED in msg.flags,
                    "snippet": _snippet(msg.text or "", msg.html or ""),
                    "has_attachments": has_attachments(msg),
                    "labels": keywords_of(msg),
                    **thread_headers(msg),
                }
            )
    return out


_AUTH_RE = r"{m}\s*=\s*(pass|fail|softfail|hardfail|neutral|none|temperror|permerror|bestguesspass)"


def _ymd(s: str) -> date | None:
    try:
        return date.fromisoformat((s or "").strip()[:10])
    except (ValueError, TypeError):
        return None


def search_messages(
    account: MailAccount, password: str, query: str, folders: list[str],
    per_folder: int = 50, total_limit: int = 200, deadline_s: float = 25.0,
    *, from_addr: str = "", to_addr: str = "", subject: str = "", since: str = "", before: str = "",
    seen: bool | None = None, flagged: bool | None = None, keyword: str = "", offset: int = 0,
) -> dict:
    """VOLLTEXT-Suche direkt auf dem Mailserver (IMAP SEARCH TEXT).

    Warum serverseitig und nicht über den Cache: der Cache hält nur die neuesten
    ~1000 Kopfzeilen je Ordner und davon nur 160 Zeichen Vorschau. IMAP durchsucht
    dagegen Kopfzeilen UND vollständigen Text ALLER Mails im Ordner — auch solcher,
    die die App noch nie gesehen hat.

    Ablauf je Ordner: erst ``uids()`` (billig, nur Nummern, die Suche macht der
    Server), dann EIN Sammel-Fetch der neuesten Treffer. So bleibt die Datenmenge
    klein, auch wenn ein Suchwort tausende Treffer hat.

    ``deadline_s`` begrenzt die Gesamtdauer: über viele Ordner hinweg ist IMAP-Suche
    spürbar langsam, und ein Nutzer, der auf eine Liste wartet, soll lieber ein
    ehrliches Teilergebnis sehen als minutenlang nichts. Das Ergebnis meldet über
    ``timed_out``/``folders_searched``, ob abgeschnitten wurde — stilles Abschneiden
    würde wie ein vollständiges Ergebnis aussehen.
    """
    # Such-Kriterien aus Freitext + strukturierten Feldern bauen (IMAP SEARCH).
    crit: dict = {}
    if query:
        crit["text"] = query
    if from_addr:
        crit["from_"] = from_addr
    if to_addr:
        crit["to"] = to_addr
    if subject:
        crit["subject"] = subject
    if seen is not None:
        crit["seen"] = seen
    if flagged is not None:
        crit["flagged"] = flagged
    if keyword:
        crit["keyword"] = keyword
    d_since, d_before = _ymd(since), _ymd(before)
    if d_since:
        crit["date_gte"] = d_since   # IMAP SINCE
    if d_before:
        crit["date_lt"] = d_before   # IMAP BEFORE
    if not crit:
        return {"items": [], "folders_searched": 0, "folders_total": len(folders), "timed_out": False, "truncated": False}

    out: list[dict] = []
    started = time.monotonic()
    searched = 0
    timed_out = False
    total_count = 0
    truncated = False
    errors = 0
    for folder in folders:
        if time.monotonic() - started > deadline_s:
            timed_out = True
            break
        try:
            with _mailbox(account, password, folder=folder, read_fallback=True, op="search_messages") as box:
                generation = mailbox_generation(box, folder)
                uids = _search_uids(box, crit)
                total_count += len(uids)
                searched += 1
                if not uids:
                    continue
                # Höchste UIDs = neueste Mails. Nur die letzten per_folder holen.
                # Numeric ordering also works with providers returning unsorted UIDs.
                ordered = sorted(uids, key=int, reverse=True)
                selected = ordered[offset:offset + per_folder]
                truncated = truncated or offset + len(selected) < len(ordered)
                before_fetch = len(out)
                for msg in fetch_headers(box, selected, deadline_s=max(0.0, deadline_s - (time.monotonic() - started))):
                    out.append(
                        {
                            "uid": msg.uid or "",
                            "uidvalidity": generation,
                            "folder": folder,
                            "subject": msg.subject,
                            "from": msg.from_,
                            "date": msg.date_str,
                            "seen": SEEN in msg.flags,
                            "flagged": FLAGGED in msg.flags,
                            "snippet": _snippet(msg.text or "", msg.html or ""),
                            "has_attachments": has_attachments(msg),
                            "labels": keywords_of(msg),
                            "_sort": msg.date,
                        }
                    )
                if len(out) - before_fetch < len(selected):
                    timed_out = True
        except Exception as exc:  # noqa: BLE001
            # Ein kaputter/gesperrter Ordner darf die ganze Suche nicht kippen —
            # die übrigen Ordner liefern weiter Treffer.
            _log_imap_problem("Suche im Ordner %r fehlgeschlagen (account_id=%s)", folder, account.id, exc=exc)
            errors += 1
            continue
    # Über alle Ordner hinweg nach Datum sortieren. Über den Zeitstempel statt über
    # das datetime-Objekt: so kollidieren naive und zeitzonenbehaftete Datumsangaben
    # nicht, und Mails ganz ohne Datum (0.0) landen hinten statt einen Absturz
    # beim Vergleich None<None auszulösen.
    def _sort_key(m: dict) -> float:
        d = m.get("_sort")
        try:
            return d.timestamp()  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001 - fehlendes/kaputtes Datum
            return 0.0
    out.sort(key=_sort_key, reverse=True)
    for m in out:
        m.pop("_sort", None)
    return {
        "items": out[:total_limit],
        "folders_searched": searched,
        "folders_total": len(folders),
        "timed_out": timed_out,
        "truncated": truncated or len(out) > total_limit,
        "total_count": total_count,
        "complete": not timed_out and not errors and searched == len(folders),
        "errors": errors,
        "offset": offset,
    }


def auth_policy_key() -> str:
    return ",".join(sorted({s.strip().lower() for s in get_settings().trusted_authserv_ids.split(",") if s.strip()}))


def _analyze_auth(msg, account: MailAccount) -> dict:
    """Echtheits-Check aus den Authentifizierungs-Headern, die der EMPFANGS-Server
    setzt (Authentication-Results / Received-SPF). Erkennt Spoofing — speziell den
    Trick „Mail kommt angeblich von DEINER eigenen Adresse".

    verdict: pass (vertrautes DMARC pass) | fail (vertraute Prüfung fehlgeschlagen)
    | unknown (kein vertrautes Ergebnis). self_spoof: eigene Adresse und fail."""
    obj = msg.obj
    trusted = set(auth_policy_key().split(",")) - {""}
    # Nicht quer durch Header/Prüfer Ergebnisse kombinieren. Nur das erste
    # Resultat eines explizit vertrauten Empfangs-MTA auswerten (RFC 8601).
    blob = ""
    for header in obj.get_all("Authentication-Results") or []:
        server, sep, results = str(header).partition(";")
        server_id = server.strip().split()[0].lower() if server.strip() else ""
        if sep and server_id in trusted:
            blob = results.lower()
            break

    def res(method: str) -> str | None:
        m = re.search(r"(?:^|;)\s*" + _AUTH_RE.format(m=method), blob)
        return m.group(1) if m else None

    spf, dkim, dmarc = res("spf"), res("dkim"), res("dmarc")
    from_addr = (msg.from_ or "").lower().strip()
    from_domain = from_addr.rsplit("@", 1)[-1] if "@" in from_addr else ""
    own = {a.lower() for a in (account.email or "", account.auth_user or "") if a}

    # SPF/DKIM pass ohne Domain-Alignment bestätigt NICHT die sichtbare From-Adresse.
    passed = dmarc == "pass"
    failed = dmarc in ("fail",) or spf in ("fail", "softfail", "hardfail") or dkim == "fail"
    verdict = "pass" if passed else ("fail" if failed else "unknown")

    reasons: list[str] = []
    for label, val in (("SPF", spf), ("DKIM", dkim), ("DMARC", dmarc)):
        if val:
            reasons.append(f"{label}: {val}")
    if not reasons:
        reasons.append("Keine vertrauenswürdigen Authentifizierungs-Ergebnisse verfügbar")

    return {
        "spf": spf, "dkim": dkim, "dmarc": dmarc, "verdict": verdict,
        "self_spoof": from_addr in own and verdict == "fail",
        "from_domain": from_domain, "reasons": reasons,
        "analysis_version": 2, "analysis_policy": auth_policy_key(),
    }


# Eingebettete Bilder (multipart/related, <img src="cid:...">). Das Lese-iframe kann
# cid: nicht aufloesen, also werden die Verweise hier durch data:-URIs ersetzt. Nur
# Rasterformate (kein SVG), mit Obergrenzen, weil das Ergebnis im Cache landet.
CID_TYPES = frozenset({"image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp", "image/bmp"})
CID_MAX_PART = 1024 * 1024        # ein einzelnes eingebettetes Bild
CID_MAX_TOTAL = 4 * 1024 * 1024   # alle eingebetteten Bilder einer Mail zusammen
_CID_RE = re.compile(r"""cid:([^"'\s)<>]+)""", re.IGNORECASE)


def _cid_key(value: str) -> str:
    return unquote(value or "").strip().strip("<>").strip().lower()


def inline_cid_images(html: str, atts: list) -> tuple[str, set[int]]:
    """Ersetzt cid:-Verweise im HTML durch data:-URIs der passenden Anhaenge.

    Liefert (neues HTML, Indizes der eingesetzten Anhaenge). Was nicht passt
    (unbekannte ID, falscher Typ, zu gross), bleibt unveraendert stehen."""
    if not html or "cid:" not in html.lower():
        return html, set()
    by_cid: dict[str, int] = {}
    for i, att in enumerate(atts):
        key = _cid_key(getattr(att, "content_id", "") or "")
        if key and key not in by_cid:
            by_cid[key] = i
    if not by_cid:
        return html, set()

    uris: dict[int, str | None] = {}
    budget = [CID_MAX_TOTAL]

    def data_uri(i: int) -> str | None:
        if i not in uris:
            att = atts[i]
            ctype = (att.content_type or "").lower().split(";")[0].strip()
            payload = att.payload or b""
            if ctype not in CID_TYPES or not payload or len(payload) > CID_MAX_PART or len(payload) > budget[0]:
                uris[i] = None
            else:
                budget[0] -= len(payload)
                uris[i] = f"data:{ctype};base64,{base64.b64encode(payload).decode('ascii')}"
        return uris[i]

    def repl(m: re.Match) -> str:
        i = by_cid.get(_cid_key(m.group(1)))
        uri = data_uri(i) if i is not None else None
        return uri or m.group(0)

    out = _CID_RE.sub(repl, html)
    return out, {i for i, uri in uris.items() if uri}


def _detail_dict(msg, account: MailAccount) -> dict:
    """Baut das Detail-Dict (Volltext) aus einer gefetchten Nachricht."""
    atts = list(msg.attachments)
    html, inlined = inline_cid_images(msg.html or "", atts)
    # "index" bleibt die Position in msg.attachments (get_attachment zaehlt genauso);
    # eingesetzte Bilder fallen nur aus der sichtbaren Liste.
    attachments = [
        {
            "index": i,
            "filename": att.filename or f"anhang-{i + 1}",
            "content_type": att.content_type or "",
            "size": att.size or len(att.payload or b""),
        }
        for i, att in enumerate(atts)
        if i not in inlined
    ]
    return {
        "uid": msg.uid or "",
        "subject": msg.subject,
        "from": msg.from_,
        "to": list(msg.to),
        "message_id": msg.obj.get("Message-ID", "") or "",
        "date": msg.date_str,
        "seen": SEEN in msg.flags,
        "flagged": FLAGGED in msg.flags,
        "labels": keywords_of(msg),
        "text": msg.text or "",
        "html": html,
        "attachments": attachments,
        # Marker fuer den Cache: cid:-Bilder wurden bereits eingesetzt (seit 1.98.0).
        "cid_inline": 1,
        "auth": _analyze_auth(msg, account),
        # Bittet der Absender um eine Lesebestätigung? Adresse aus dem Header,
        # sonst leer. Das Frontend zeigt daraufhin den Bestätigungs-Hinweis.
        "mdn_request": msg.obj.get("Disposition-Notification-To", "") or "",
        # Ein-Klick-Abmeldung (RFC 8058, seit 1.97.3). Dekodiert gespeichert; was
        # davon angeboten wird, entscheidet mail/security.unsubscribe_info.
        "list_unsubscribe": header_text(msg.obj.get("List-Unsubscribe", ""))[:UNSUB_MAX],
        "list_unsubscribe_post": header_text(msg.obj.get("List-Unsubscribe-Post", ""))[:200],
    }


# Versender wie SendGrid (OpenAI u. a.) schicken Abmelde-Links mit ueber 2700 Zeichen.
UNSUB_MAX = 8000


def header_text(value: object) -> str:
    """Header-Wert als Klartext: RFC 2047 ("=?us-ascii?Q?=3Chttps...?=") dekodiert,
    Faltungen entfernt. Kaputte Kodierung -> der Rohwert, nie eine Ausnahme."""
    raw = str(value or "")
    if "=?" in raw:
        try:
            raw = str(make_header(decode_header(raw)))
        except Exception:  # noqa: BLE001 - fremder Header, lieber roh als gar nicht
            pass
    return re.sub(r"\r?\n[ \t]+", " ", raw).strip()


def get_raw(account: MailAccount, password: str, uid: str, folder: str = "INBOX", *, uidvalidity: int | None = None) -> str | None:
    """Rohe RFC822-Quelle einer Mail (Header + Body) für „Original anzeigen"."""
    with _mailbox(account, password, folder=folder, read_fallback=True, op="get_raw") as box:
        if uidvalidity is not None:
            mailbox_generation(box, folder, uidvalidity)
        for msg in box.fetch(AND(uid=uid), mark_seen=False, limit=1):
            try:
                return msg.obj.as_string()
            except Exception:  # noqa: BLE001 - Fallback über Bytes
                return (msg.obj.as_bytes() or b"").decode("utf-8", "replace")
    return None


class MboxUnlesbar(Exception):
    """Mindestens ein Datensatz liess sich nicht lesen (nur mit Scan-Callback).

    Wird am Exportende ausgeloest, damit der Aufrufer vor Response-Start einen
    kontrolierten, maschinenlesbaren 503 statt eines stillen Teildownloads
    liefern kann.
    """


def iter_mbox(account: MailAccount, password: str, folder: str = "INBOX", limit: int = 5000, scan=None):
    """Streamt alle Mails eines Ordners im mbox-Format (mboxrd) als Bytes-Chunks —
    für den Ordner-Export (Datenhoheit). Gedeckelt gegen Endlos-Exporte.

    Optional werden vor jedem Block alle rohen Nachrichten mit
    ``scan(raw_bytes, meta)`` geprueft. ``meta`` enthaelt uid, folder, subject
    und from — aus den bereits geladenen Rohdaten, ohne zusaetzliche
    IMAP-Verbindung; der Callback kann damit die betroffene Mail benennen.
    Der Callback muss bei einem nicht sauberen Befund einen Fehler ausloesen;
    dann wird kein Block ausgegeben. Bei aktivem Scan wird der gepruefte Block
    als ein Bytes-Chunk ausgegeben. Ein unlesbarer Datensatz wird nur
    uebersprungen, aber am Exportende als ``MboxUnlesbar`` gemeldet, damit
    lesbare Nachrichten nicht verloren gehen. Ohne Callback bleibt der bisherige
    Export unveraendert.

    WICHTIG: pro Block eine KURZLEBIGE Verbindung. Ein Generator in einem einzigen
    `with _mailbox(...)` hielte die Verbindung (Pool-Lock bzw. Fallback-Slot) so
    lange offen, wie der Client den Download zieht — bei langsamen Clients
    minutenlang. Das blockierte den Hintergrund-Sync desselben Kontos („Konto
    gerade beschäftigt"). Deshalb: UID-Liste einmal holen, dann je 50er-Block
    Verbindung öffnen, Block puffern, Verbindung schließen, DANN ausliefern."""
    _reject_folder_ctrl(folder)
    with _mailbox(account, password, folder=folder, op="iter_mbox") as box:
        uids = list(box.uids())
    if limit and len(uids) > limit:
        uids = uids[-limit:]  # neueste `limit` Mails
    if not uids:
        return
    unlesbar_fehler = False
    _CHUNK = 50  # Block im Speicher (typ. wenige MB); Verbindung nur währenddessen offen
    for i in range(0, len(uids), _CHUNK):
        sel = uids[i:i + _CHUNK]
        buf: list[bytes] = []
        roh_fuer_scan: list[tuple[bytes, dict]] = []
        unlesbar = False
        with _mailbox(account, password, folder=folder, op="iter_mbox") as box:
            for msg in box.fetch(AND(uid=",".join(sel)), mark_seen=False, bulk=25):
                try:
                    raw = msg.obj.as_bytes() or b""
                except Exception:  # noqa: BLE001
                    if scan is None:
                        # Bisheriges Normalverhalten: nur den defekten Datensatz
                        # ueberspringen und die uebrigen Mails exportieren.
                        continue
                    # Nur diesen Datensatz auslassen. Lesbare Nachrichten
                    # bleiben erhalten; der Fehler wird am Exportende gemeldet.
                    unlesbar = True
                    continue
                if scan is not None:
                    # Identifikation aus den bereits geladenen Rohdaten — keine
                    # zusaetzliche IMAP-Verbindung. Nur Metadaten, keine Logs.
                    roh_fuer_scan.append((raw, {
                        "uid": str(getattr(msg, "uid", "") or ""),
                        "folder": folder,
                        "subject": header_text(msg.obj.get("Subject", "")),
                        "from": header_text(msg.obj.get("From", "")),
                    }))
                # mboxrd: Zeilen, die mit (>*)From beginnen, um ein '>' ergänzen.
                raw = re.sub(rb"(?m)^(>*From )", rb">\1", raw)
                d = msg.date
                ts = d.strftime("%a %b %d %H:%M:%S %Y") if d else "Thu Jan  1 00:00:00 1970"
                buf.append(f"From MAILER-DAEMON@selfmailer {ts}\n".encode() + raw + b"\n")
        # Erst nach schliessen der Verbindung scannen; kein langer ClamAV-Lock.
        if scan is not None:
            for raw, meta in roh_fuer_scan:
                scan(raw, meta)
            if unlesbar:
                # Den Export nicht wegen eines einzelnen Datensatzes abbrechen.
                # Der Fehler wird nach allen lesbaren Bloecken als 503 gemeldet.
                unlesbar_fehler = True
            if buf:
                # Erst nach vollstaendiger Blockpruefung Bytes ausliefern.
                yield b"".join(buf)
        else:
            # Ohne Scan bleibt der bisherige Stream unveraendert.
            yield from buf

    if unlesbar_fehler:
        # Kein stilles, erfolgreich beendetes Teildownload: Der Generator
        # loest nach den lesbaren Bloecken MboxUnlesbar aus. Der Aufrufer
        # wandelt das vor Response-Start in einen kontrolllierten 503 um;
        # nach Response-Start waere das ein ASGI-Stream-Abbruch.
        raise MboxUnlesbar("Export nicht vollständig prüfbar (unlesbare Nachricht)")


def fetch_new_headers(account: MailAccount, password: str, last_uid: int, cap: int = 50) -> tuple[list[dict], int]:
    """Header (OHNE Body) aller INBOX-Mails mit UID > last_uid — für die
    Abwesenheitsnotiz. Liefert (Kandidaten, höchste vorhandene UID).

    Nur die neuesten ``cap`` neuen Mails werden geliefert (Notbremse gegen
    Antwort-Fluten nach langer Offline-Zeit); last_uid rückt trotzdem auf die
    höchste UID vor, damit Übersprungenes nicht später nachbeantwortet wird."""
    with _mailbox(account, password, folder="INBOX", op="fetch_new_headers") as box:
        try:
            all_uids = sorted(int(u) for u in box.uids() if str(u).isdigit())
        except Exception:  # noqa: BLE001 - defekte UID-Liste: lieber nichts tun
            return [], last_uid
        if not all_uids:
            return [], last_uid
        max_uid = all_uids[-1]
        new = [u for u in all_uids if u > last_uid][-cap:]
        if not new:
            return [], max_uid
        out: list[dict] = []
        for msg in box.fetch(AND(uid=",".join(str(u) for u in new)), headers_only=True, mark_seen=False, bulk=True):
            h = msg.obj
            out.append({
                "uid": msg.uid,
                "from": msg.from_ or "",
                "subject": msg.subject or "",
                "message_id": str(h.get("Message-ID", "") or ""),
                "auto_submitted": str(h.get("Auto-Submitted", "") or ""),
                "precedence": str(h.get("Precedence", "") or ""),
                "list_id": str(h.get("List-Id", "") or h.get("List-Unsubscribe", "") or h.get("X-Mailing-List", "") or ""),
                "suppress": str(h.get("X-Auto-Response-Suppress", "") or ""),
                "return_path": str(h.get("Return-Path", "") or ""),
            })
        return out, max_uid


def get_message(account: MailAccount, password: str, uid: str, folder: str = "INBOX", *, uidvalidity: int | None = None) -> dict | None:
    # Lesezugriff: bei belegter Verbindung frische Kurzverbindung statt warten/503.
    with _mailbox(account, password, folder=folder, read_fallback=True, op="get_message") as box:
        generation = mailbox_generation(box, folder, uidvalidity)
        with timing.phase("fetch_body"):
            for msg in box.fetch(AND(uid=uid), uid_list=[uid], mark_seen=False, limit=1):
                with timing.phase("parse_body"):
                    return {**_detail_dict(msg, account), "uidvalidity": generation, "folder": folder}
    return None


def get_messages(
    account: MailAccount, password: str, uids: list[str], folder: str = "INBOX", *,
    uidvalidity: int | None = None, limit: int = 3, max_size: int = 64 * 1024,
    lock_timeout: float = 0, op: str = "prefetch",
) -> list[dict]:
    """Mehrere kleine Mails vorladen, ohne UI-Reserve und ohne Gelesen-Flag.

    Standard (Vorwärmen aus der Liste): höchstens drei Mails je <=64 KiB, kein
    Warten auf eine belegte Verbindung. Der Hintergrund lädt neue Mails mit
    eigenen Grenzen vor (cache.prefetch_new).
    """
    if not uids:
        return []
    out: list[dict] = []
    with _mailbox(account, password, folder=folder, lock_timeout=lock_timeout, op=op) as box:
        generation = mailbox_generation(box, folder, uidvalidity)
        candidates = list(dict.fromkeys(uids))[:limit]
        headers = box.fetch(AND(uid=",".join(candidates)), uid_list=candidates, headers_only=True, mark_seen=False, bulk=True)
        small = [m.uid for m in headers if m.uid and 0 < m.size_rfc822 <= max_size]
        if not small:
            return []
        for msg in box.fetch(AND(uid=",".join(small)), uid_list=small, mark_seen=False, bulk=True):
            if msg.uid:
                out.append({**_detail_dict(msg, account), "uidvalidity": generation, "folder": folder})
    return out


def get_attachment(
    account: MailAccount, password: str, uid: str, index: int, folder: str = "INBOX", *, uidvalidity: int | None = None
) -> tuple[str, str, bytes] | None:
    """Liefert (filename, content_type, bytes) des Anhangs mit gegebenem Index."""
    with _mailbox(account, password, folder=folder, read_fallback=True, op="get_attachment") as box:
        if uidvalidity is not None:
            mailbox_generation(box, folder, uidvalidity)
        for msg in box.fetch(AND(uid=uid), mark_seen=False, limit=1):
            atts = list(msg.attachments)
            if 0 <= index < len(atts):
                att = atts[index]
                return (
                    att.filename or f"anhang-{index + 1}",
                    att.content_type or "application/octet-stream",
                    att.payload or b"",
                )
    return None


def set_flags(
    account: MailAccount,
    password: str,
    uid: str,
    folder: str = "INBOX",
    *,
    seen: bool | None = None,
    flagged: bool | None = None,
    uidvalidity: int | None = None,
) -> None:
    """Setzt/entfernt \\Seen bzw. \\Flagged für eine Nachricht (nur übergebene Flags).

    read_fallback=True: Gelesen-/Stern-Setzen darf NICHT an einer belegten Konto-
    Verbindung hängen bleiben (503 „Konto beschäftigt") — das passierte beim Öffnen
    einer Gmail-Konversation mit MEHREREN ungelesenen Mails (viele gleichzeitige
    Flag-Requests) → die Mails wurden nicht als gelesen markiert. STORE \\Seen/\\Flagged
    ist idempotent und über eine frische Kurzverbindung genauso sicher."""
    with _mailbox(account, password, folder=folder, read_fallback=True, op="set_flags") as box:
        if uidvalidity is not None:
            mailbox_generation(box, folder, uidvalidity)
        if seen is not None:
            _store_flags(box, uid, SEEN, seen)
        if flagged is not None:
            _store_flags(box, uid, FLAGGED, flagged)


# ---------------------------------------------------------------- CONDSTORE --
# Warum das hier steht: der Flag-Abgleich holte fuer JEDE gecachte Mail die Flags
# neu. Am 02.09.2026 an einem Gmail-Konto gemessen: 112 Mails = 14,5 s, also mehr
# als die Haelfte eines kompletten Syncs - und das alle paar Minuten, obwohl sich
# fast nie etwas aendert.
#
# CONDSTORE (RFC 7162) loest genau das: der Server fuehrt je Postfach einen
# Zaehler (MODSEQ), der bei jeder Aenderung steigt. Der Client merkt sich den
# Stand und fragt beim naechsten Mal nur noch "was hat sich seit X geaendert?".
# Sind keine Flags angefasst worden, kommt eine leere Antwort zurueck - statt 112
# Datensaetzen. Genau so machen es Thunderbird und die uebrigen ausgewachsenen
# Mail-Programme; Gmail unterstuetzt CONDSTORE (QRESYNC dagegen nicht).
#
# Alles hier ist best effort: kann der Server es nicht, oder passt eine Antwort
# nicht ins erwartete Muster, wird None geliefert und der Aufrufer macht den
# vollen Abgleich wie bisher. Ein Sync darf daran NIE scheitern.

_MODSEQ_RE = re.compile(rb"HIGHESTMODSEQ\s+(\d+)")
_FETCH_UID_RE = re.compile(rb"UID\s+(\d+)")
_FETCH_FLAGS_RE = re.compile(rb"FLAGS\s+\(([^)]*)\)")


def supports_condstore(box: MailBox) -> bool:
    """Meldet der Server die CONDSTORE-Faehigkeit?"""
    try:
        caps = tuple(str(c).upper() for c in (getattr(box.client, "capabilities", ()) or ()))
        return "CONDSTORE" in caps
    except Exception:  # noqa: BLE001
        return False


def _select_condstore(box: MailBox, folder: str) -> tuple:
    """SELECT with separate, safely encoded arguments on old/new imaplib.

    Python 3.13.15 quotes select()'s complete mailbox argument. Options are
    protocol syntax, not part of that name. Preserve select's response/state
    and read-only handling without changing imaplib's argument validation.
    """
    _reject_folder_ctrl(folder)
    client = box.client
    client.untagged_responses = {}
    client.is_readonly = False
    box.folder._current_folder = None
    try:
        result = client._simple_command("SELECT", encode_folder(folder), "(CONDSTORE)")
    except Exception:
        client.state = "AUTH"
        raise
    client.state = "SELECTED" if result[0] == "OK" else "AUTH"
    if result[0] == "OK":
        if "READ-ONLY" in client.untagged_responses:
            raise imaplib.IMAP4.readonly("Selected mailbox is not writable")
        box.folder._current_folder = folder
    return result


@timing.measured("select")
def _select(box: MailBox, folder: str) -> None:
    """Ordner auswaehlen und den dabei gemeldeten MODSEQ-Stand festhalten.

    Der Stand wird am Box-Objekt gemerkt, weil imaplib die ungetaggten Antworten
    beim naechsten Kommando verwirft - und zwischen Auswahl und Auswertung liegen
    im Sync noch STATUS und UID SEARCH. Eine wiederverwendete Pool-Verbindung
    behaelt ihren Wert so ueber den ganzen Sync.
    """
    _reject_folder_ctrl(folder)
    setattr(box, "_sm_selected_generation", None)
    setattr(box, "_sm_modseq", None)
    # Keep the encoded mailbox name and the fixed protocol option separate.
    extended = supports_condstore(box) and not getattr(box, "_sm_condstore_rejected", False)
    if extended:
        try:
            result = _select_condstore(box, folder)
        except imaplib.IMAP4.abort:
            raise  # A dead/desynchronised connection must never continue.
        except imaplib.IMAP4.error:
            result = ("BAD", [])
        if result[0] == "OK":
            timing.mark("condstore_mode", "select")
        else:
            setattr(box, "_sm_condstore_rejected", True)
            timing.mark("condstore_mode", "fallback")
            box.folder.set(folder)  # Only retry selection, never FETCH/STORE/MOVE.
    else:
        box.folder.set(folder)
    raw_generation = getattr(box.client, "untagged_responses", {}).get("UIDVALIDITY", [])
    if (isinstance(raw_generation, (list, tuple)) and len(raw_generation) == 1 and
            isinstance(raw_generation[0], bytes) and re.fullmatch(rb"[1-9][0-9]{0,9}", raw_generation[0])):
        generation = int(raw_generation[0])
        if generation <= 0xFFFFFFFF:
            setattr(box, "_sm_selected_generation", (folder, generation))
    stand = None
    try:
        for key in ("OK", "HIGHESTMODSEQ"):
            for wert in (box.client.untagged_responses.get(key) or []):
                roh = wert if isinstance(wert, bytes) else str(wert).encode()
                m = _MODSEQ_RE.search(roh)
                if m:
                    stand = int(m.group(1))
                    break
            if stand:
                break
    except Exception:  # noqa: BLE001
        logger.debug("MODSEQ nicht lesbar (folder=%s)", folder, exc_info=True)
    setattr(box, "_sm_modseq", stand)


def read_modseq(box: MailBox) -> int | None:
    """Der beim letzten Ordnerwechsel gemeldete MODSEQ-Stand (None = keiner)."""
    return getattr(box, "_sm_modseq", None)


def flag_mengen(box: MailBox) -> tuple[set[str], set[str]] | None:
    """(ungelesene UIDs, markierte UIDs) des gewaehlten Ordners - ZWEI Kommandos.

    Der Server durchsucht selbst und schickt nur UIDs zurueck. Das ist der
    einzige Weg, die Flags eines GANZEN Ordners zu erfahren, ohne fuer jede Mail
    Kopfzeilen zu holen: bei 964 Mails waeren das rund acht Fetch-Runden, hier
    sind es zwei winzige Antworten - unabhaengig von der Ordnergroesse.

    Bis 1.88.0 deckte der volle Flag-Abgleich nur die neuesten _FLAG_WINDOW (120)
    Mails ab. Bei einem Postfach mit 964 Mails wurden die Flags aelterer Mails
    nach dem ersten Einlesen also NIE wieder aufgefrischt: markierte man so eine
    Mail spaeter woanders als ungelesen, blieb sie hier fuer immer gelesen.

    None = nicht ermittelbar; der Aufrufer laesst die Flags dann in Ruhe.
    """
    try:
        ungelesen = {u for u in box.uids(AND(seen=False)) if u}
        markiert = {u for u in box.uids(AND(flagged=True)) if u}
    except Exception:  # noqa: BLE001 - SEARCH nicht unterstuetzt/fehlgeschlagen
        return None
    return ungelesen, markiert


def flags_changed_since(box: MailBox, modseq: int) -> dict[str, set[str]] | None:
    """Flags nur der seit ``modseq`` geaenderten Mails: {uid: {flags}}.

    None = nicht ermittelbar (Aufrufer macht den vollen Abgleich).
    Ein LEERES dict ist ein gueltiges Ergebnis und heisst: nichts geaendert.
    """
    if modseq <= 0:
        return None
    try:
        typ, dat = box.client.uid("FETCH", "1:*", "(UID FLAGS) (CHANGEDSINCE %d)" % modseq)
        if typ != "OK":
            return None
        out: dict[str, set[str]] = {}
        for zeile in dat or []:
            roh = zeile[0] if isinstance(zeile, tuple) else zeile
            if not isinstance(roh, (bytes, bytearray)):
                continue
            mu = _FETCH_UID_RE.search(roh)
            mf = _FETCH_FLAGS_RE.search(roh)
            if not mu:
                continue
            flags = set()
            if mf:
                flags = {f.decode("ascii", "ignore") for f in mf.group(1).split() if f}
            out[mu.group(1).decode()] = flags
        return out
    except Exception:  # noqa: BLE001
        logger.debug("CHANGEDSINCE-Fetch fehlgeschlagen", exc_info=True)
        return None


@timing.measured("folder_list")
def _trash_folder(box: MailBox, current: str) -> str | None:
    """Findet den Papierkorb: erst per SPECIAL-USE-Flag \\Trash, dann per Namensheuristik."""
    names: list[str] = []
    for f in box.folder.list():
        flags = " ".join(getattr(f, "flags", ()) or ()).lower()
        if "\\trash" in flags:
            return f.name
        names.append(f.name)
    for name in names:
        low = name.lower()
        if any(k in low for k in ("trash", "papierkorb", "deleted", "geloscht", "gelöscht")):
            return name
    return None


def _spam_folder(box: MailBox) -> str | None:
    """Findet den Spam/Junk-Ordner: erst per SPECIAL-USE-Flag \\Junk, dann per
    Namensheuristik (nutzt dieselbe Erkennung wie die Ordnerzähler)."""
    names: list[str] = []
    for f in box.folder.list():
        flags = " ".join(getattr(f, "flags", ()) or ()).lower()
        if "\\junk" in flags:
            return f.name
        names.append(f.name)
    for name in names:
        last = name.replace("/", ".").rsplit(".", 1)[-1]
        if _special_kind(last) == "spam":
            return name
    return None


def _find_spam_folder(account: MailAccount, password: str) -> str | None:
    """Spam-Ordnernamen ermitteln (eigener kurzer Kontext, damit der Verbindungs-
    Pool den selektierten Ordner sauber verwaltet)."""
    with _mailbox(account, password, op="_find_spam_folder") as box:
        return _spam_folder(box)


def _find_trash_folder(account: MailAccount, password: str) -> str | None:
    """Papierkorb-Ordnernamen ermitteln (analog _find_spam_folder)."""
    with _mailbox(account, password, op="_find_trash_folder") as box:
        return _trash_folder(box, "INBOX")


def _purge_folder(account: MailAccount, password: str, folder: str | None, older_than_days: int) -> dict:
    """Löscht Mails eines Ordners ENDGÜLTIG (expunge).

    older_than_days: 0 = alle | N>0 = nur Mails älter als N Tage | negativ = nichts.
    """
    if older_than_days < 0 or not folder:
        return {"deleted": 0}
    with _mailbox(account, password, folder=folder, op="_purge_folder") as box:
        if older_than_days == 0:
            criteria = AND(all=True)
        else:
            # Befund 22 der Durchsicht 2026-09-27: hier stand die naive Ortszeit,
            # während alle DB-Zeitstempel UTC sind. Das verschob die Aufräum-
            # grenze je nach Container-TZ um Stunden.
            cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).date()
            criteria = AND(date_lt=cutoff)
        uids = [m.uid for m in box.fetch(criteria, mark_seen=False, headers_only=True, bulk=True) if m.uid]
        if uids:
            box.delete(uids)
        return {"deleted": len(uids)}


def purge_spam(account: MailAccount, password: str, older_than_days: int) -> dict:
    """Spam/Junk-Ordner endgültig leeren (siehe _purge_folder)."""
    if older_than_days < 0:
        return {"deleted": 0}
    return _purge_folder(account, password, _find_spam_folder(account, password), older_than_days)


def purge_trash(account: MailAccount, password: str, older_than_days: int) -> dict:
    """Papierkorb endgültig leeren (siehe _purge_folder). So verschwinden auch die
    beim Blockieren verschobenen Mails nach Ablauf des Reue-Fensters von selbst."""
    if older_than_days < 0:
        return {"deleted": 0}
    return _purge_folder(account, password, _find_trash_folder(account, password), older_than_days)


def _soft_delete(box: MailBox, uids: list[str], current_folder: str) -> None:
    """Mails in den Papierkorb verschieben + als gelesen markieren. Ist kein
    Papierkorb da (oder wir sind schon drin), hart löschen (expunge)."""
    if not uids:
        return
    trash = _trash_folder(box, current_folder)
    try:
        _store_flags(box, uids, SEEN, True)  # im Papierkorb nicht als ungelesen zählen
    except Exception as exc:  # noqa: BLE001 - Markieren ist Beiwerk, darf das Verschieben nicht kippen
        _log_imap_problem("SEEN-Flag vor Soft-Delete fehlgeschlagen", exc=exc)
    if trash and trash != current_folder:
        box.move(uids, trash)
    else:
        box.delete(uids)


def delete_by_sender(
    account: MailAccount, password: str, sender: str, *, by_domain: bool = False,
    folders: list[str] | None = None,
) -> dict:
    """Verschiebt vorhandene Mails eines Absenders in den PAPIERKORB (als gelesen)
    in den genannten Ordnern.

    sender ist ein Teilstring (Adresse/Anzeigename bzw. Domain bei by_domain).
    folders=None -> Posteingang + Spam-Ordner (falls vorhanden). Ein Fehler in
    einem Ordner kippt die anderen nicht.
    """
    term = (sender or "").strip().lower()
    if not term:
        return {"deleted": 0}
    if folders is None:
        spam = _find_spam_folder(account, password)
        folders = ["INBOX"] + ([spam] if spam and spam != "INBOX" else [])
    total = 0
    for folder in folders:
        try:
            with _mailbox(account, password, folder=folder, op="delete_by_sender") as box:
                to_del: list[str] = []
                for msg in box.fetch(AND(all=True), reverse=True, mark_seen=False, limit=2000, headers_only=True, bulk=True):
                    if by_domain:
                        hay = (msg.from_ or "").rsplit("@", 1)[-1].lower()
                    else:
                        fv = getattr(msg, "from_values", None)
                        name = getattr(fv, "name", "") if fv else ""
                        hay = f"{msg.from_ or ''} {name}".lower()
                    if msg.uid and term in hay:
                        to_del.append(msg.uid)
                if to_del:
                    _soft_delete(box, to_del, folder)
                    total += len(to_del)
        except Exception as exc:  # noqa: BLE001 - ein Ordner darf den Rest nicht kippen
            _log_imap_problem("delete_by_sender fehlgeschlagen (account_id=%s, folder=%s)", account.id, folder, exc=exc)
    return {"deleted": total}


def delete_message(account: MailAccount, password: str, uid: str, folder: str = "INBOX", *, uidvalidity: int | None = None) -> str:
    """In den Papierkorb verschieben; ist keiner da (oder schon im Papierkorb) -> hart löschen.

    read_fallback=True: Loeschen darf NICHT an einer belegten Konto-Verbindung
    scheitern. Am 02.09.2026 an einem echten Gmail-Konto gemessen: ein
    Hintergrund-Sync haelt die Verbindung dort 27 s am Stueck (113 Mails,
    Flag-Abgleich). Jeder Loeschversuch in diesem Fenster lief in den
    Lock-Timeout und meldete "Loeschen fehlgeschlagen", obwohl nichts kaputt war.
    MOVE ist ein in sich abgeschlossenes IMAP-Kommando und braucht keine
    gemeinsame Sitzung mit anderen Operationen - eine eigene Kurzverbindung ist
    dafuer voellig ausreichend. Dieselbe Ueberlegung wie bei set_flags."""
    with _mailbox(account, password, folder=folder, read_fallback=True, op="delete_message") as box:
        if uidvalidity is not None:
            mailbox_generation(box, folder, uidvalidity)
        trash = _trash_folder(box, folder)
        if trash and trash != folder:
            # Same capability test as imap_tools.move; no extra server command.
            caps = getattr(getattr(box, "client", None), "capabilities", None)
            timing.mark("move_mode", "unknown" if caps is None else "native" if "MOVE" in caps else "copy_delete")
            with timing.phase("move"):
                box.move(uid, trash)
            return "moved"
        with timing.phase("delete"):
            box.delete(uid)
        return "deleted"


def move_message(account: MailAccount, password: str, uid: str, dest: str, folder: str = "INBOX", *, uidvalidity: int | None = None) -> None:
    _reject_folder_ctrl(dest)
    with _mailbox(account, password, folder=folder, read_fallback=True, op="move_message") as box:
        if uidvalidity is not None:
            mailbox_generation(box, folder, uidvalidity)
        box.move(uid, dest)


def delete_messages(account: MailAccount, password: str, uids: list[str], folder: str = "INBOX", *, uidvalidity: int | None = None) -> dict:
    """Mehrere Mails in EINER IMAP-Session löschen (Papierkorb oder hart).

    Statt pro Mail eine eigene Verbindung (N Logins) ein einziger Login + EIN
    MOVE/DELETE über die ganze UID-Liste — auf entfernten Servern (web.de) ist
    der Login-/Round-Trip der dominierende Kostenfaktor.
    """
    if not uids:
        return {"result": "none", "count": 0}
    with _mailbox(account, password, folder=folder, read_fallback=True, op="delete_messages") as box:
        if uidvalidity is not None:
            mailbox_generation(box, folder, uidvalidity)
        trash = _trash_folder(box, folder)
        if trash and trash != folder:
            box.move(uids, trash)
            return {"result": "moved", "count": len(uids)}
        box.delete(uids)
        return {"result": "deleted", "count": len(uids)}


def move_messages(account: MailAccount, password: str, uids: list[str], dest: str,
                  folder: str = "INBOX", *, uidvalidity: int | None = None) -> dict:
    """Mehrere Mails in EINER IMAP-Session verschieben (ein Login + EIN MOVE)."""
    if not uids:
        return {"count": 0}
    _reject_folder_ctrl(dest)
    with _mailbox(account, password, folder=folder, read_fallback=True, op="move_messages") as box:
        if uidvalidity is not None:
            mailbox_generation(box, folder, uidvalidity)
        box.move(uids, dest)
        return {"count": len(uids)}


def _delimiter(box: MailBox) -> str:
    """Server-Hierarchie-Trennzeichen (z. B. "/" oder ".") aus der Ordnerliste."""
    for f in box.folder.list():
        if getattr(f, "delim", None):
            return f.delim
    return "."


def create_folder(account: MailAccount, password: str, name: str, parent: str = "") -> str:
    """Legt einen (Unter-)Ordner an. parent leer = Top-Level. Liefert den vollen Namen."""
    with _mailbox(account, password, op="create_folder") as box:
        full = f"{parent}{_delimiter(box)}{name}" if parent else name
        box.folder.create(full)
        return full


def delete_folder(account: MailAccount, password: str, name: str) -> None:
    with _mailbox(account, password, op="delete_folder") as box:
        box.folder.delete(name)


def _draft_folder(box: MailBox) -> str:
    """Findet den Entwürfe-Ordner (SPECIAL-USE \\Drafts oder Namensheuristik).

    Bevorzugt den SERVER-eigenen Ordner vor einem evtl. von uns früher angelegten
    "INBOX/Drafts", damit Entwürfe dort landen, wo der Anbieter sie erwartet.
    """
    delim = _delimiter(box)
    ours = {f"INBOX{delim}{s}" for s in DEFAULT_SUBFOLDERS}
    matches: list[str] = []
    for f in box.folder.list():
        flags = " ".join(getattr(f, "flags", ()) or ()).lower()
        if "\\drafts" in flags:
            return f.name
        low = f.name.lower()
        if any(k in low for k in ("drafts", "entwurf", "entwürfe", "entwürfe")):
            matches.append(f.name)
    for name in matches:  # Server-eigenen Ordner bevorzugen
        if name not in ours:
            return name
    return matches[0] if matches else ""


def _sent_folder(box: MailBox) -> str:
    """Findet den Gesendet-Ordner (SPECIAL-USE \\Sent oder Namensheuristik).

    Bevorzugt den SERVER-eigenen Ordner vor einem evtl. von uns angelegten."""
    delim = _delimiter(box)
    ours = {f"INBOX{delim}{s}" for s in DEFAULT_SUBFOLDERS}
    matches: list[str] = []
    for f in box.folder.list():
        flags = " ".join(getattr(f, "flags", ()) or ()).lower()
        if "\\sent" in flags:
            return f.name
        low = f.name.lower()
        if any(k in low for k in ("sent", "gesendet", "gesendete")):
            matches.append(f.name)
    for name in matches:  # Server-eigenen Ordner bevorzugen
        if name not in ours:
            return name
    return matches[0] if matches else ""


# Anbieter, die SMTP-gesendete Mails SELBST in "Gesendet" ablegen → kein eigener
# APPEND, sonst entstehen Dubletten. Gmail ist der bekannte Fall.
_SELF_SAVES_SENT = ("gmail.com", "googlemail.com")


def save_to_sent(account: MailAccount, password: str, raw: bytes) -> bool:
    """Legt eine Kopie einer GESENDETEN Mail in den Gesendet-Ordner (IMAP APPEND,
    als gelesen markiert). Best-effort: ohne Gesendet-Ordner passiert nichts.

    Bei Anbietern, die das selbst tun (Gmail), wird NICHT abgelegt — sonst
    Dubletten. Der lokale Store/SelfMailer liest den Ordner ohnehin live per IMAP,
    daher ist die Kopie dort automatisch sichtbar (1:1 mit dem Anbieter)."""
    host = (account.smtp_host or "").lower()
    if any(h in host for h in _SELF_SAVES_SENT):
        return False
    with _mailbox(account, password, op="save_to_sent") as box:
        folder = _sent_folder(box)
        if not folder:
            return False
        box.append(raw, folder, flag_set=["\\Seen"])
        return True


def save_draft(
    account: MailAccount,
    password: str,
    *,
    to: str = "",
    cc: str = "",
    subject: str = "",
    body: str = "",
    html: str = "",
) -> bool:
    """Legt eine ungesendete Nachricht als Entwurf im Entwürfe-Ordner ab (IMAP APPEND)."""
    msg = EmailMessage()
    msg["From"] = account.email
    if to:
        msg["To"] = to
    if cc:
        msg["Cc"] = cc
    msg["Subject"] = subject
    msg.set_content(body or "")
    if html:
        msg.add_alternative(html, subtype="html")
    with _mailbox(account, password, op="save_draft") as box:
        folder = _draft_folder(box)
        if not folder:
            return False
        # Auch \Seen setzen: ein selbst geschriebener Entwurf ist keine "ungelesene"
        # Mail. Ohne \Seen zählt er als ungelesen und erzeugt eine Geisterzahl im
        # Konto, die man nirgends als ungelesene Nachricht wiederfindet.
        box.append(msg.as_bytes(), folder, flag_set=["\\Draft", "\\Seen"])
        return True


def move_folder(account: MailAccount, password: str, name: str, new_parent: str) -> str:
    """Verschiebt einen Ordner unter new_parent (leer = oberste Ebene) per IMAP-
    RENAME. Der Blattname bleibt; nur der Eltern-Pfad ändert sich."""
    with _mailbox(account, password, op="move_folder") as box:
        delim = _delimiter(box)
        leaf = name.rsplit(delim, 1)[-1] if delim in name else name
        new_path = f"{new_parent}{delim}{leaf}" if new_parent else leaf
        if new_path == name:
            return name
        box.folder.rename(name, new_path)
        return new_path


def rename_folder(account: MailAccount, password: str, old: str, new_name: str) -> str:
    """Benennt einen Ordner um (gleicher Eltern-Pfad, nur Anzeigename neu)."""
    with _mailbox(account, password, op="rename_folder") as box:
        delim = _delimiter(box)
        parent = old.rsplit(delim, 1)[0] if delim in old else ""
        new_path = f"{parent}{delim}{new_name}" if parent else new_name
        box.folder.rename(old, new_path)
        return new_path


# Standard-Unterordner unter INBOX (ASCII-Namen; Anzeige wird im Frontend lokalisiert).
DEFAULT_SUBFOLDERS = ["Sent", "Drafts", "Trash", "Spam", "Archive"]
_DEFAULT_KIND = {"Sent": "sent", "Drafts": "drafts", "Trash": "trash", "Spam": "spam", "Archive": "archive"}

# Sonderordner-Erkennung (DE+EN) — spiegelt frontend/src/lib/folders.ts.
_SPECIAL_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("inbox", re.compile(r"^inbox$", re.I)),
    ("drafts", re.compile(r"^(drafts?|entw[uü]rfe?|entwurf)$", re.I)),
    ("sent", re.compile(r"^(sent|sent items|gesendet|gesendete objekte)$", re.I)),
    ("spam", re.compile(r"^(spam|junk|junk[- ]?e-?mail|werbung)$", re.I)),
    ("trash", re.compile(r"^(trash|deleted|deleted items|papierkorb|gel[oö]schte? objekte)$", re.I)),
    ("archive", re.compile(r"^(archive|archiv|archiviert)$", re.I)),
]


def _special_kind(last_part: str) -> str | None:
    for kind, rx in _SPECIAL_PATTERNS:
        if rx.match(last_part):
            return kind
    return None


# IMAP SPECIAL-USE-Flags (RFC 6154) -> unsere special-Art. Vergleich case-
# insensitiv und OHNE führenden Backslash (siehe _folder_special).
_FLAG_KIND = {"sent": "sent", "drafts": "drafts", "junk": "spam", "trash": "trash", "archive": "archive",
              "all": "all", "flagged": "flagged", "important": "important"}

# Virtuelle Gmail-Label-Ordner: reine Sichten (Kopien) auf Mails, die schon in echten
# Ordnern gezählt sind → bei Ungelesen-Badges/Rollups ausschließen (Doppel-/Geisterzählung).
_VIRTUAL_GMAIL_KINDS = {"all", "important", "flagged"}


def _folder_special(name: str, flags) -> str:
    """Bestimmt die special-Art eines Ordners: erst \\Noselect, dann SPECIAL-USE-
    Flag (RFC 6154), zuletzt Namens-Heuristik. '' = normaler Ordner."""
    fl = {str(f).lstrip("\\").lower() for f in (flags or ())}
    if "noselect" in fl:
        return "noselect"
    for flag, kind in _FLAG_KIND.items():
        if flag in fl:
            return kind
    return _special_kind(name.replace("/", ".").rsplit(".", 1)[-1]) or ""


def _rule_hay(msg, field: str) -> str:
    """Baut den Text, gegen den eine Regel für das gegebene Feld matcht."""
    if field == "from":
        # Adresse UND Anzeigename prüfen (nur die Adresse würde Regeln auf den
        # Klarnamen verfehlen).
        fv = getattr(msg, "from_values", None)
        name = getattr(fv, "name", "") if fv else ""
        return f"{msg.from_ or ''} {name}".lower()
    if field == "from_domain":
        # Nur die Absender-Domain (Teil nach dem letzten @).
        return (msg.from_ or "").rsplit("@", 1)[-1].lower()
    if field == "to":
        return " ".join(msg.to or ()).lower()
    if field == "subject":
        return (msg.subject or "").lower()
    # Seit 1.97.3: Merkmale, die Spammer seltener wechseln als die Absenderadresse.
    if field == "reply_to":
        return " ".join(getattr(msg, "reply_to", ()) or ()).lower()
    if field == "list_id":
        headers = getattr(msg, "headers", None) or {}
        return " ".join(headers.get("list-id", ()) or ()).lower()
    return ""


def _first_match(msg, rules: list):
    """Erste passende Regel für eine Nachricht (oder None). Mehrere Begriffe
    kommagetrennt → trifft, wenn EINER vorkommt (z. B. "slot, casino, bonus");
    Einzelwert = Teilstring."""
    for rule in rules:
        if not getattr(rule, "enabled", True) or not rule.value:
            continue
        terms = [t.strip().lower() for t in rule.value.split(",") if t.strip()]
        hay = _rule_hay(msg, rule.field)
        if msg.uid and any(term in hay for term in terms):
            return rule
    return None


def apply_rules(account: MailAccount, password: str, rules: list, *, min_uid: int | None = None) -> dict:
    """Wendet Filterregeln auf den Posteingang an (Modus A). Erste passende Regel je
    Mail gewinnt. rules: Objekte mit .field/.value/.target_folder/.mark_read/.star/
    .enabled. Liefert {affected, matched, errors} — affected = erfolgreich
    bearbeitete Mails, matched = passende Mails, errors = erste Fehlermeldungen
    (z. B. wenn der Zielordner nicht beschreibbar ist).

    ``min_uid``: nur Mails ab dieser UID pruefen (IDLE-Schnelldurchlauf, seit
    1.97.2). Am 24.10.2026 gemessen: der volle Lauf kostete auf einem Gmail-Konto
    mit ~120 Mails 4,3 s - bei JEDER neuen Mail. Ein Server liefert fuer "N:*"
    mindestens die letzte Mail, auch wenn ihre UID kleiner ist; die wird unten
    herausgefiltert.
    """
    affected = 0
    errors: list[str] = []
    with _mailbox(account, password, folder="INBOX", op="apply_rules" if min_uid is None else "apply_rules-neu") as box:
        matches: list[tuple[str, object]] = []
        # Regeln prüfen nur Header (from/to/subject) → headers_only spart den
        # Body-Download; bulk=True bündelt die Round-Trips. reverse=True ist
        # ENTSCHEIDEND: ohne es holt imap-tools die ÄLTESTEN Mails — bei großen
        # Postfächern werden so die neuen (zu sortierenden) Mails nie gesehen.
        if min_uid is None:
            kandidaten = box.fetch(AND(all=True), reverse=True, mark_seen=False, limit=500, headers_only=True, bulk=True)
        else:
            kandidaten = (
                m for m in box.fetch(AND(uid=f"{int(min_uid)}:*"), mark_seen=False, limit=500, headers_only=True, bulk=True)
                if str(m.uid or "").isdigit() and int(m.uid) >= min_uid
            )
        for msg in kandidaten:
            rule = _first_match(msg, rules)
            if rule is not None:
                matches.append((msg.uid, rule))
        # Treffer je Regel (seit 1.97.3) - der Aufrufer schreibt sie zur Regel.
        hits: dict[int, int] = {}
        for _uid, rule in matches:
            rid = getattr(rule, "id", None)
            if rid is not None:
                hits[rid] = hits.get(rid, 0) + 1
        to_delete: list[str] = []
        star_uids: list[str] = []
        read_uids: list[str] = []
        move_groups: dict[str, list[str]] = {}
        nondelete: list[str] = []
        for uid, rule in matches:
            # "Löschen" hat Vorrang: Mail wandert (gebündelt) in den Papierkorb.
            if getattr(rule, "delete_msg", False):
                to_delete.append(uid)
                continue
            nondelete.append(uid)
            if getattr(rule, "star", False):
                star_uids.append(uid)
            if getattr(rule, "mark_read", False):
                read_uids.append(uid)
            if rule.target_folder:
                move_groups.setdefault(rule.target_folder, []).append(uid)
        # Flags ZUERST setzen (Mails liegen noch in INBOX; Move erst danach) — gebündelt:
        # ein STORE je Flag-Art statt eines pro Mail.
        for tagged, flag in ((star_uids, FLAGGED), (read_uids, SEEN)):
            if tagged:
                try:
                    _store_flags(box, tagged, flag, True)
                except Exception as exc:  # noqa: BLE001
                    if len(errors) < 3:
                        errors.append(f"flag: {type(exc).__name__}: {exc}")
        # Verschieben gebündelt je Zielordner (ein MOVE je Ordner statt N Round-Trips).
        failed_move: set[str] = set()
        for target, uids in move_groups.items():
            try:
                box.move(uids, target)
            except Exception as exc:  # noqa: BLE001 - ein Zielordner darf scheitern
                failed_move.update(uids)
                if len(errors) < 3:
                    errors.append(f"{target}: {type(exc).__name__}: {exc}")
        affected += sum(1 for uid in nondelete if uid not in failed_move)
        # Löschungen gebündelt in den Papierkorb (ein MOVE statt N Round-Trips).
        if to_delete:
            try:
                _soft_delete(box, to_delete, "INBOX")
                affected += len(to_delete)
            except Exception as exc:  # noqa: BLE001
                if len(errors) < 3:
                    errors.append(f"delete: {type(exc).__name__}: {exc}")
    return {"affected": affected, "matched": len(matches), "errors": errors, "hits": hits}


def sweep_block_folders(
    account: MailAccount, password: str, rules: list, notify_folders: list[str] | None = None
) -> dict:
    """Wendet NUR die Lösch-Regeln (delete_msg = geblockte Absender) auf weitere
    Ordner an — den Spam-Ordner und die für Push ausgewählten Ordner. Treffer
    wandern als gelesen in den Papierkorb.

    Hintergrund: apply_rules räumt nur den Posteingang auf. Landet eine Mail eines
    geblockten Absenders aber im Spam-Ordner (web.de sortiert oft serverseitig vor)
    oder in einem anderen überwachten Ordner, blieb sie dort liegen UND löste eine
    Push-Benachrichtigung aus. Dieser Durchlauf schließt genau diese Lücke.

    Verschiebe-/Markier-Regeln bleiben bewusst dem Posteingang vorbehalten: Mails
    aus Unterordnern automatisch weiterzuschieben würde nur Verwirrung stiften.
    """
    del_rules = [
        r for r in rules
        if getattr(r, "delete_msg", False) and getattr(r, "enabled", True) and getattr(r, "value", "")
    ]
    if not del_rules:
        return {"deleted": 0}

    # Ordnerliste zusammenstellen: Spam (falls vorhanden) + Push-Ordner, aber OHNE
    # den Posteingang (macht apply_rules schon) und OHNE den Papierkorb selbst.
    try:
        with _mailbox(account, password, op="sweep_block_folders") as box:
            spam = _spam_folder(box)
            trash = _trash_folder(box, "INBOX")
    except Exception as exc:  # noqa: BLE001 - ohne Ordnerliste keinen Sweep, aber nie den Sync kippen
        _log_imap_problem("Block-Sweep: Ordnerermittlung fehlgeschlagen (account_id=%s)", account.id, exc=exc)
        return {"deleted": 0}

    targets: list[str] = []
    seen: set[str] = set()
    for name in ([spam] if spam else []) + list(notify_folders or []):
        if not name:
            continue
        low = name.lower()
        if low in seen or name.upper().endswith("INBOX") or (trash and name == trash):
            continue
        seen.add(low)
        targets.append(name)

    total = 0
    hits: dict[int, int] = {}
    for folder in targets:
        try:
            # Cleanup shares only the background slots; the UI reserve stays free.
            with _mailbox(account, password, folder=folder,
                          op="sweep_block_folders") as box:
                to_del = []
                for m in box.fetch(
                    AND(all=True), reverse=True, mark_seen=False, limit=500, headers_only=True, bulk=True
                ):
                    rule = _first_match(m, del_rules) if m.uid else None
                    if rule is not None:
                        to_del.append(m.uid)
                        rid = getattr(rule, "id", None)
                        if rid is not None:
                            hits[rid] = hits.get(rid, 0) + 1
                if to_del:
                    _soft_delete(box, to_del, folder)
                    total += len(to_del)
        except Exception as exc:  # noqa: BLE001 - ein Ordner darf den Rest nicht kippen
            _log_imap_problem(
                "Block-Sweep fehlgeschlagen (account_id=%s, folder=%s)", account.id, folder, exc=exc
            )
    return {"deleted": total, "hits": hits}


def ensure_default_folders(account: MailAccount, password: str) -> None:
    """Bringt die Sonderordner in Ordnung (best effort).

    1. Früher von UNS angelegte LEERE Doppel (INBOX/Sent|Drafts|Trash|Spam|Archive)
       werden gelöscht, sobald der Server einen eigenen Ordner derselben Art mit-
       bringt. Server-Ordner haben immer Vorrang.
    2. Nur KOMPLETT fehlende Arten werden neu angelegt (z. B. Server mit nur INBOX),
       damit Entwürfe/Papierkorb-Funktionen einen Zielordner haben.
    Es wird nie ein nicht-leerer Ordner gelöscht.
    """
    with _mailbox(account, password, op="ensure_default_folders") as box:
        delim = _delimiter(box)
        names = [f.name for f in box.folder.list()]
        ours = {f"INBOX{delim}{s}": _DEFAULT_KIND[s] for s in DEFAULT_SUBFOLDERS}

        def kind_of(name: str) -> str | None:
            return _special_kind(re.split(r"[/.]", name)[-1])

        # 1) Unsere Doppel auf den Server-Ordner gleicher Art zusammenfuehren:
        #    evtl. Inhalt dorthin VERSCHIEBEN (kein Verlust), dann unseren Ordner löschen.
        for path, kind in ours.items():
            if path not in names:
                continue
            others = [n for n in names if n != path and kind_of(n) == kind]
            if not others:
                continue
            target = others[0]  # Server-eigener Ordner
            try:
                box.folder.set(path)
                uids = box.uids()
                if uids:
                    box.move(uids, target)  # Inhalt in den Server-Ordner
                box.folder.set("INBOX")
                box.folder.delete(path)
                names.remove(path)
            except Exception:  # noqa: BLE001 - best effort
                try:
                    box.folder.set("INBOX")
                except Exception:
                    pass

        # 2) Nur komplett fehlende Arten anlegen.
        present = {kind_of(n) for n in names if kind_of(n)}
        for sub in DEFAULT_SUBFOLDERS:
            kind = _DEFAULT_KIND[sub]
            if kind in present:
                continue
            full = f"INBOX{delim}{sub}"
            if full not in names:
                try:
                    box.folder.create(full)
                    names.append(full)
                    present.add(kind)
                except Exception:  # noqa: BLE001 - Server darf einzelne Namen ablehnen
                    continue
