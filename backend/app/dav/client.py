"""Schlanker CalDAV/CardDAV-Lesezugriff (Client-Proxy, Variante B).

Bewusst minimal: kein Discovery-Tanz (well-known, current-user-principal).
Der User hinterlegt die direkte Collection-URL seines Servers (z. B.
Nextcloud ``.../remote.php/dav/calendars/<user>/personal/``). Wir machen ein
PROPFIND Depth:1, sammeln die Member-Hrefs und holen jede Ressource per GET.
Das genügt für einen read-only Pull und bleibt serverübergreifend robust.

Sicherheit: TLS-Zertifikate werden geprüft (httpx-Default). Credentials nur
transient im Speicher; persistiert wird ausschließlich Fernet-verschlüsselt.
"""
from __future__ import annotations

import ipaddress
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urljoin, urlparse
from xml.etree import ElementTree as ET

import httpx

from ..core.config import get_settings

# Heimnetz-Sperre fuer den laufenden Abruf (seit 1.99.2, core/lan_policy.py).
# Die DAV-Funktionen unten rufen sich gegenseitig mehrfach auf; statt den Wert
# durch jede Ebene zu reichen, setzt der Aufrufer ihn einmal per lan_scope().
# Ohne Scope gilt nur SELFMAILER_DAV_BLOCK_PRIVATE (Verhalten bis 1.99.1).
_lan_blocked: ContextVar[bool] = ContextVar("selfmailer_lan_blocked", default=False)


@contextmanager
def lan_scope(blocked: bool) -> Iterator[None]:
    """Fuer alle Abrufe in diesem Block Heimnetz-Adressen sperren (oder nicht)."""
    token = _lan_blocked.set(bool(blocked))
    try:
        yield
    finally:
        _lan_blocked.reset(token)

_ALLOWED_SCHEMES = {"http", "https"}
# RFC 6598 Shared Address Space (CGNAT, z. B. Tailscale 100.64.0.0/10) — von
# ipaddress je nach Version nicht als is_private geführt, daher explizit.
_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_CGNAT6 = ipaddress.ip_network("100::/64")  # IPv6 Discard-Only (RFC 6666)


class DavUrlError(ValueError):
    """Die Ziel-URL ist aus Sicherheitsgründen nicht erlaubt (SSRF-Schutz)."""


def _origin(url: str) -> tuple[str, str, int]:
    parsed = urlparse(url)
    if parsed.scheme not in _ALLOWED_SCHEMES or not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise DavUrlError("URL ohne gültigen HTTP(S)-Origin oder mit eingebetteten Zugangsdaten")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise DavUrlError("Ungültiger URL-Port") from exc
    return parsed.scheme.lower(), parsed.hostname.lower(), port


def _require_same_origin(url: str, credential_origin: str) -> None:
    # Verglichen wird die logische URL VOR dem IP-Pinning. Auch ein anderer
    # Host auf derselben IP, ein anderer Port oder ein TLS-Downgrade ist fremd.
    if _origin(url) != _origin(credential_origin):
        raise DavUrlError("DAV-Zugangsdaten dürfen den konfigurierten Server-Origin nicht verlassen")


def _ip_blocked(ip: ipaddress._BaseAddress, block_private: bool) -> bool:
    # IMMER blockieren: loopback (127/8, ::1), link-local inkl. Cloud-Metadata
    # (169.254.169.254, fe80::/10), multicast, unspecified, reserved.
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        return True
    if ip in _CGNAT or ip in _CGNAT6:
        return block_private
    # Privat (10/8, 172.16/12, 192.168/16, fc00::/7) nur im strikten Modus.
    if ip.is_private:
        return block_private
    return False


def _resolve_validated(
    url: str, *, prefer_ipv4: bool = False, block_private: bool | None = None,
) -> tuple[str, str, int]:
    """SSRF-Schutz + IP-Pinning-Vorbereitung. Prüft Schema und ALLE aufgelösten
    IPs gegen die Blockliste und gibt ``(pinned_ip, host, port)`` zurück.

    link-local/loopback/metadata werden immer abgelehnt; private LAN-Ziele nur,
    wenn ``SELFMAILER_DAV_BLOCK_PRIVATE=true`` gesetzt ist (untrusted Multi-User).
    Die zurückgegebene IP ist die, zu der ANSCHLIESSEND verbunden wird — so kann
    zwischen Prüfung und Verbindung kein zweites DNS eine andere (interne) IP
    liefern (DNS-Rebinding/TOCTOU).
    """
    _origin(url)
    if block_private is None:
        block_private = _lan_blocked.get()
    block_private = bool(block_private) or get_settings().dav_block_private
    parsed = urlparse(url)
    if parsed.scheme not in _ALLOWED_SCHEMES:
        raise DavUrlError(f"Schema nicht erlaubt: {parsed.scheme or '(leer)'!r}")
    host = parsed.hostname
    if not host:
        raise DavUrlError("URL ohne Host")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise DavUrlError(f"Host nicht aufloesbar: {host}") from exc
    pinned: str | None = None
    for *_rest, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0])
        if _ip_blocked(ip, block_private):
            if block_private and not _ip_blocked(ip, False):
                # Nur wegen der Heimnetz-Sperre abgelehnt: dem Nutzer sagen,
                # woran es liegt (sonst sucht er den Fehler beim Server).
                raise DavUrlError(
                    f"Adresse im Heimnetz nur fuer den Admin erlaubt: {host} → {ip} "
                    "(Einstellung SELFMAILER_LAN_TARGETS)"
                )
            raise DavUrlError(f"Interne/gesperrte Adresse blockiert: {host} → {ip}")
        if pinned is None or (prefer_ipv4 and ":" in pinned and ip.version == 4):
            pinned = sockaddr[0]
    if pinned is None:
        raise DavUrlError(f"Keine Adresse fuer {host}")
    return pinned, host, port


def _validate_dav_url(url: str) -> None:
    """Nur validieren (ohne zu verbinden) — für Ziel-URLs, die erst später oder
    gar nicht selbst kontaktiert werden (z. B. beim Sammeln von Collection-Hrefs)."""
    _resolve_validated(url)


def _pinned_request(
    client: httpx.Client, method: str, url: str, *, content: str | bytes | None = None,
    json: object | None = None, headers: dict[str, str] | None = None, credential_origin: str | None = None,
    resolved: tuple[str, str, int] | None = None,
) -> httpx.Response:
    """Request mit an die vorab geprüfte IP GEPINNTER Verbindung.

    Der Socket verbindet exakt zur validierten IP (kein zweites DNS → kein
    DNS-Rebinding); TLS-SNI und Zertifikatsprüfung laufen weiter gegen den echten
    Hostnamen (``sni_hostname``-Extension + ``Host``-Header)."""
    if credential_origin is not None:
        _require_same_origin(url, credential_origin)
    # resolved: vom Aufrufer bereits geprueftes Ergebnis - NICHT neu aufloesen,
    # sonst koennte ein zweites DNS eine andere (z. B. private) IP liefern.
    ip, host, port = resolved if resolved is not None else _resolve_validated(url)
    parsed = urlparse(url)
    ip_host = f"[{ip}]" if ":" in ip else ip
    pinned_url = parsed._replace(netloc=f"{ip_host}:{port}").geturl()
    hdrs = dict(headers or {})
    host_header = f"[{host}]" if ":" in host else host
    default_port = 443 if parsed.scheme == "https" else 80
    hdrs["Host"] = host_header if port == default_port else f"{host_header}:{port}"
    return client.request(
        method, pinned_url, content=content, json=json, headers=hdrs,
        extensions={"sni_hostname": host},
    )


def post_pinned(url: str, *, json: object | None = None, timeout: float | httpx.Timeout = 10.0) -> httpx.Response:
    """Öffentlicher POST mit SSRF-Prüfung + IP-Pinning — für user-konfigurierte Ziele
    (z. B. ntfy). Validiert die URL und verbindet zur geprüften IP; kein DNS-Rebinding
    zwischen Prüfung und Verbindung."""
    with httpx.Client(timeout=timeout, follow_redirects=False) as client:
        return _pinned_request(client, "POST", url, json=json)


def post_pinned_bytes(url: str, body: bytes, *, headers: dict[str, str],
                      timeout: float | httpx.Timeout = 10.0) -> httpx.Response:
    """Wie post_pinned, aber mit Rohdaten und eigenen Headern (Web-Push).

    Nur https: der Absender-Nachweis im Header darf nie im Klartext reisen.
    IPv4 bevorzugt, weil Docker-Bridge-Netze meist kein IPv6 haben."""
    if urlparse(url).scheme != "https":
        raise DavUrlError("Web-Push nur ueber https")
    resolved = _resolve_validated(url, prefer_ipv4=True)
    with httpx.Client(timeout=timeout, follow_redirects=False) as client:
        return _pinned_request(client, "POST", url, content=body, headers=headers, resolved=resolved)


def post_pinned_form(url: str, data: dict[str, str], *, timeout: float | httpx.Timeout = 10.0) -> httpx.Response:
    """Wie post_pinned, aber als Formular (application/x-www-form-urlencoded).

    Fuer die Ein-Klick-Abmeldung aus Newslettern (RFC 8058): Ziel kommt aus einer
    FREMDEN Mail, deshalb dieselbe SSRF-Pruefung + IP-Pinning und keine Redirects.
    Zusaetzlich NUR oeffentliche Adressen: die allgemeine Pruefung laesst private
    LAN-Ziele zu (DAV im Heimnetz) - eine Spam-Mail duerfte den Server so aber nie
    auf Geraete im eigenen Netz ansetzen."""
    import ipaddress
    from urllib.parse import urlencode

    resolved = _resolve_validated(url)
    if not ipaddress.ip_address(resolved[0]).is_global:
        raise DavUrlError("Nur oeffentliche Adressen erlaubt")
    with httpx.Client(timeout=timeout, follow_redirects=False) as client:
        return _pinned_request(client, "POST", url, content=urlencode(data),
                               headers={"Content-Type": "application/x-www-form-urlencoded"},
                               resolved=resolved)


def validate_external_url(url: str, *, block_private: bool | None = None) -> None:
    """Öffentliche SSRF-Prüfung für beliebige user-konfigurierte Ziel-URLs.

    Wird neben DAV auch für den ntfy-Push genutzt. Blockt immer
    loopback/link-local/Cloud-Metadata; private LAN-Ziele bei
    ``SELFMAILER_DAV_BLOCK_PRIVATE=true``, bei ``block_private=True`` bzw.
    innerhalb von ``lan_scope(True)`` (core/lan_policy.py). Raises ``DavUrlError``.
    """
    _resolve_validated(url, block_private=block_private)


def resolve_pinned_host(host: str, port: int, *, block_private: bool | None = None) -> str:
    """Hostnamen prüfen und die IP zurückgeben, zu der verbunden werden darf.

    Durchsicht 2026-09-27, Befund 10: IMAP/SMTP prüften den Hostnamen beim
    Speichern des Kontos, verbanden danach aber wieder PER NAMEN - ein zweites
    DNS konnte also auf 127.0.0.1 oder 169.254.169.254 zeigen (DNS-Rebinding).
    Diese Funktion ist der gemeinsame Einstiegspunkt für IMAP und SMTP: gleiche
    Blockliste wie bei DAV/ntfy, und der Aufrufer verbindet zur ZURÜCKGEGEBENEN
    IP (TLS-Name bleibt der Hostname).

    Raises ``DavUrlError``, wenn Auflösung oder Blockliste das Ziel verbieten.
    """
    name = (host or "").strip()
    if not name:
        raise DavUrlError("Kein Host angegeben")
    huelle = f"[{name}]" if ":" in name and not name.startswith("[") else name
    # Docker-Bridge-Netze haben meist kein IPv6. Ohne Pinning probierte
    # create_connection alle Adressen durch; mit Pinning zaehlt nur eine.
    # Deshalb aus den GEPRUEFTEN Adressen eine IPv4 bevorzugen.
    ip, _host, _port = _resolve_validated(
        f"http://{huelle}:{int(port)}/", prefer_ipv4=True, block_private=block_private,
    )
    return ip


_PROPFIND_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:">'
    "<d:prop><d:getcontenttype/><d:getetag/><d:resourcetype/></d:prop>"
    "</d:propfind>"
)

_TIMEOUT = httpx.Timeout(20.0)


def _is_member(href: str, collection_path: str, content_type: str, is_collection: bool) -> bool:
    """Entscheidet, ob ein PROPFIND-Eintrag eine abrufbare Ressource ist."""
    if is_collection:
        return False
    if href.rstrip("/") == collection_path.rstrip("/"):
        return False
    if content_type:
        ct = content_type.lower()
        if "calendar" in ct or "vcard" in ct:
            return True
    return href.lower().endswith((".ics", ".vcf"))


def _parse_propfind(xml_text: str, collection_path: str) -> list[str]:
    """Extrahiert Member-Hrefs aus einer PROPFIND-Multistatus-Antwort."""
    ns = {"d": "DAV:"}
    root = ET.fromstring(xml_text)
    hrefs: list[str] = []
    for resp in root.findall("d:response", ns):
        href_el = resp.find("d:href", ns)
        if href_el is None or not href_el.text:
            continue
        href = href_el.text.strip()
        ctype_el = resp.find(".//d:getcontenttype", ns)
        content_type = (ctype_el.text or "") if ctype_el is not None else ""
        is_collection = resp.find(".//d:resourcetype/d:collection", ns) is not None
        if _is_member(href, collection_path, content_type, is_collection):
            hrefs.append(href)
    return hrefs


def _local(tag: str) -> str:
    """XML-Tag ohne Namespace ('{DAV:}href' -> 'href')."""
    return tag.split("}", 1)[-1]


_PRINCIPAL_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:"><d:prop><d:current-user-principal/></d:prop></d:propfind>'
)
_HOME_BODY_CAL = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
    "<d:prop><c:calendar-home-set/></d:prop></d:propfind>"
)
_HOME_BODY_CARD = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav">'
    "<d:prop><c:addressbook-home-set/></d:prop></d:propfind>"
)
_LIST_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/><d:displayname/></d:prop></d:propfind>'
)


def _propfind(
    http: httpx.Client, url: str, body: str, depth: str, *, credential_origin: str | None = None,
) -> tuple[httpx.Response, str]:
    """PROPFIND mit MANUELLEM Redirect-Folgen (jede Ziel-URL SSRF-geprüft + IP-gepinnt).

    Gibt ``(response, final_url)`` zurück — ``final_url`` ist die LOGISCHE (Hostname-)
    URL nach etwaigen Redirects und die korrekte Basis für relative Hrefs (die
    IP-gepinnte ``response.url`` wäre dafür falsch)."""
    cur = url
    credential_origin = credential_origin or url
    for _ in range(5):
        r = _pinned_request(
            http, "PROPFIND", cur, content=body,
            headers={"Depth": depth, "Content-Type": "application/xml; charset=utf-8"},
            credential_origin=credential_origin,
        )
        if r.status_code in (301, 302, 307, 308) and "location" in r.headers:
            cur = urljoin(cur, r.headers["location"])
            continue
        r.raise_for_status()
        return r, cur
    raise httpx.HTTPError("Zu viele Weiterleitungen")


def _first_href(xml_text: str, prop_local: str) -> str | None:
    """href innerhalb des erstgenannten Property-Elements (z. B. calendar-home-set)."""
    root = ET.fromstring(xml_text)
    for el in root.iter():
        if _local(el.tag) == prop_local:
            for child in el.iter():
                if _local(child.tag) == "href" and child.text:
                    return child.text.strip()
    return None


def _parse_collections(xml_text: str, base: str, want_contacts: bool) -> list[dict]:
    """Sammelt Kalender- (bzw. Adressbuch-)Collections aus einer Depth:1-Antwort."""
    want = "addressbook" if want_contacts else "calendar"
    root = ET.fromstring(xml_text)
    out: list[dict] = []
    for resp in root.iter():
        if _local(resp.tag) != "response":
            continue
        href: str | None = None
        name = ""
        is_target = False
        for el in resp.iter():
            ln = _local(el.tag)
            if ln == "href" and el.text and href is None:
                href = el.text.strip()
            elif ln == "displayname" and el.text:
                name = el.text.strip()
            elif ln == "resourcetype":
                for c in el.iter():
                    if _local(c.tag) == want:
                        is_target = True
        if href and is_target:
            url = urljoin(base, href)
            _require_same_origin(url, base)
            try:
                _validate_dav_url(url)
            except DavUrlError:
                continue
            out.append({"url": url, "name": name or href.rstrip("/").rsplit("/", 1)[-1]})
    return out


def discover_collections(base_url: str, username: str, password: str, *, want_contacts: bool = False) -> list[dict]:
    """Findet automatisch die Kalender-/Adressbuch-Collections eines Servers.

    Standard-CalDAV-Discovery: (well-known →) current-user-principal →
    calendar-home-set → Collections auflisten. Gibt ``[{url, name}, …]`` zurück.
    Der Nutzer muss so nur Server + E-Mail + (App-)Passwort eingeben.
    """
    _validate_dav_url(base_url)
    well_known = urljoin(base_url, "/.well-known/carddav" if want_contacts else "/.well-known/caldav")
    auth = httpx.BasicAuth(username, password)
    with httpx.Client(auth=auth, timeout=_TIMEOUT, follow_redirects=False) as http:
        # 1) current-user-principal (erst well-known, dann die Basis-URL)
        principal: str | None = None
        for start in (well_known, base_url):
            try:
                r, base = _propfind(http, start, _PRINCIPAL_BODY, "0", credential_origin=base_url)
            except httpx.HTTPError:
                continue
            p = _first_href(r.text, "current-user-principal")
            if p:
                principal = urljoin(base, p)
                break
        if not principal:
            principal = base_url
        _require_same_origin(principal, base_url)
        _validate_dav_url(principal)
        # 2) home-set
        r, base = _propfind(http, principal, _HOME_BODY_CARD if want_contacts else _HOME_BODY_CAL, "0", credential_origin=base_url)
        home_prop = "addressbook-home-set" if want_contacts else "calendar-home-set"
        home_href = _first_href(r.text, home_prop)
        home = urljoin(base, home_href) if home_href else principal
        _require_same_origin(home, base_url)
        _validate_dav_url(home)
        # 3) Collections unter dem Home-Set auflisten
        r, base = _propfind(http, home, _LIST_BODY, "1", credential_origin=base_url)
        return _parse_collections(r.text, base, want_contacts)


def fetch_ics(url: str, username: str = "", password: str = "") -> str:
    """Liest einen einzelnen iCal-Feed (eine .ics-Datei) per GET.

    Für read-only Abos wie Googles geheime iCal-URL (kein OAuth nötig). Folgt
    Redirects MANUELL und prüft jede Ziel-URL gegen die SSRF-Blockliste.
    BasicAuth nur, wenn ein Benutzer gesetzt ist (Google-Feed braucht keinen).
    """
    auth = httpx.BasicAuth(username, password) if username else None
    cur = url
    with httpx.Client(auth=auth, timeout=_TIMEOUT, follow_redirects=False) as http:
        for _ in range(5):
            r = _pinned_request(http, "GET", cur, credential_origin=url if username else None)
            if r.status_code in (301, 302, 307, 308) and "location" in r.headers:
                cur = urljoin(cur, r.headers["location"])
                continue
            r.raise_for_status()
            return r.text
    raise httpx.HTTPError("Zu viele Weiterleitungen")


def fetch_collection(url: str, username: str, password: str, *, token: str | None = None) -> list[tuple[str, str]]:
    """Liest alle Ressourcen einer CalDAV/CardDAV-Collection.

    Auth wahlweise per BasicAuth (username/password) ODER OAuth-Bearer (``token``,
    z. B. Google). Returns eine Liste ``(href, body)``. Wirft httpx.HTTPError bei
    Netz-/Status-Fehlern, damit der aufrufende Endpoint sie als Sync-Fehler melden kann.
    """
    _validate_dav_url(url)
    auth = None if token else httpx.BasicAuth(username, password)
    headers = {"Authorization": f"Bearer {token}"} if token else None
    collection_path = httpx.URL(url).path
    # follow_redirects=False: ein bösartiger/übernommener Server könnte sonst
    # per 3xx auf eine interne Adresse umleiten und damit die Vorab-Prüfung
    # umgehen (SSRF via Redirect).
    with httpx.Client(auth=auth, headers=headers, timeout=_TIMEOUT, follow_redirects=False) as client:
        pf = _pinned_request(
            client, "PROPFIND", url, content=_PROPFIND_BODY,
            headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
            credential_origin=url,
        )
        pf.raise_for_status()
        hrefs = _parse_propfind(pf.text, collection_path)

        results: list[tuple[str, str]] = []
        for href in hrefs:
            # Gegen die LOGISCHE (Hostname-)URL joinen, nicht die IP-gepinnte pf.url.
            resource_url = urljoin(url, href)
            # _pinned_request validiert die Ziel-URL erneut (böse absolute hrefs auf
            # interne Ziele) und pinnt die Verbindung auf die geprüfte IP.
            r = _pinned_request(client, "GET", resource_url, credential_origin=url)
            r.raise_for_status()
            results.append((href, r.text))
    return results
