"""Absender-Server einer Mail fuer rspamd bestimmen (seit 1.99.0).

SelfMailer prueft Mails erst NACH der Zustellung (per IMAP). rspamd weiss dann
nicht, von welchem Server die Mail kam - ohne diese Angabe schlagen SPF/DMARC
falsch aus und jede Mail bekommt "unbekannter Absender-Hostname" (2,5 Punkte).
Befund 27.11.2026: echte Google-/Temu-Mails landeten so im Grenzbereich.

Hier wird aus den Received-Kopfzeilen der Hop gesucht, an dem der Mailanbieter
(web.de, Gmail, Strato ...) die Mail von AUSSEN angenommen hat. Dessen IP, HELO
und Hostname gehen als Kontext an rspamd. Findet sich nichts Eindeutiges, kommt
nichts mit - dann bewertet rspamd wie bisher.
"""
from __future__ import annotations

import ipaddress
import re
from email.message import Message
from email.utils import parseaddr

# "from HELO (RDNS [IP])" bzw. "from HELO ([IP])" - IPv6 mit oder ohne "IPv6:".
_FROM_RE = re.compile(
    r"^\s*from\s+(?P<helo>\S+)\s*\((?P<paren>[^)]*)\)", re.IGNORECASE | re.DOTALL)
_IP_RE = re.compile(r"\[(?:IPv6:)?(?P<ip>[0-9A-Fa-f:.]+)\]")
_BY_RE = re.compile(r"\bby\s+(?P<by>[A-Za-z0-9.\-]+)", re.IGNORECASE)

# Anbieter, deren interne Server unterschiedliche Domains tragen.
_SAME_PROVIDER = [
    {"google.com", "1e100.net", "googlemail.com", "gmail.com"},
    # Nur die Empfangs-Infrastruktur von web.de/GMX - NICHT kundenserver.de/IONOS:
    # dort versenden fremde Kunden, das ist ein echter externer Absender.
    {"web.de", "gmx.net", "gmx.de", "ui-portal.de"},
    {"strato.de", "rzone.de", "strato.com"},
    {"outlook.com", "microsoft.com", "office365.com", "protection.outlook.com", "hotmail.com"},
    {"t-online.de", "telekom.de"},
]
_MAX_HEADERS = 15


def _base(host: str) -> str:
    """Grobe registrierbare Domain (letzte zwei Teile, bei co.uk & Co. drei)."""
    teile = [t for t in host.lower().strip(".").split(".") if t]
    if len(teile) < 2:
        return ""
    if len(teile) >= 3 and teile[-2] in ("co", "com", "org", "net", "ac", "gov") and len(teile[-1]) == 2:
        return ".".join(teile[-3:])
    return ".".join(teile[-2:])


def _same(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return True
    return any(a in grp and b in grp for grp in _SAME_PROVIDER)


def _is_hostname(s: str) -> bool:
    if not s or "." not in s:
        return False
    try:
        ipaddress.ip_address(s.strip("[]"))
        return False
    except ValueError:
        return bool(re.fullmatch(r"[A-Za-z0-9.\-]+", s.strip(".")))


def _public_ip(ip: str) -> str | None:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return None
    return str(addr) if addr.is_global else None


def sender_context(msg: Message) -> dict[str, str]:
    """{"ip", "helo", "hostname"} des externen Absender-Servers - oder {}."""
    received = msg.get_all("Received") or []
    hops = []
    for raw in received[:_MAX_HEADERS]:
        text = " ".join(str(raw).split())
        m_from = _FROM_RE.search(text)
        m_by = _BY_RE.search(text)
        ip = None
        rdns = ""
        helo = ""
        if m_from:
            helo = m_from.group("helo").strip("[]")
            paren = m_from.group("paren")
            m_ip = _IP_RE.search(paren) or _IP_RE.search(m_from.group(0))
            ip = m_ip.group("ip") if m_ip else None
            vor = paren.split("[", 1)[0].strip().split()
            rdns = vor[0].rstrip(".") if vor and _is_hostname(vor[0].rstrip(".")) else ""
        hops.append({"ip": ip, "helo": helo, "rdns": rdns, "by": m_by.group("by") if m_by else ""})

    # Anbieter = Domain des obersten "by" mit echtem Hostnamen (Gmail schreibt oben
    # manchmal nur eine IPv6-Adresse).
    anbieter = ""
    for h in hops:
        if _is_hostname(h["by"]):
            anbieter = _base(h["by"])
            if anbieter:
                break
    if not anbieter:
        return {}

    def _out(h: dict, ip: str) -> dict[str, str]:
        out = {"ip": ip}
        if h["helo"]:
            out["helo"] = h["helo"][:255]
        if h["rdns"]:
            out["hostname"] = h["rdns"][:255]
        return out

    # Unterster Server des Anbieters mit oeffentlicher IP: Absender, wenn die Mail
    # vom Anbieter selbst stammt (z. B. Google -> Gmail).
    eigener: dict[str, str] = {}
    for h in hops:
        if not _same(_base(h["by"]), anbieter) and _is_hostname(h["by"]):
            # Hop gehoert nicht mehr zum Anbieter -> wir sind schon zu weit unten.
            return {}
        ip = _public_ip(h["ip"] or "")
        if not ip:
            continue   # interner Hop (privat/localhost) oder keine IP
        if _same(_base(h["rdns"]), anbieter) or (not h["rdns"] and _same(_base(h["helo"]), anbieter)):
            eigener = _out(h, ip)
            continue   # anbieter-interner Server
        return _out(h, ip)
    return eigener


def rspamd_headers(msg: Message, rcpt: str = "") -> dict[str, str]:
    """HTTP-Kopfzeilen fuer rspamd /checkv2 (nur, was sicher bekannt ist)."""
    h: dict[str, str] = {}
    ctx = sender_context(msg)
    if ctx.get("ip"):
        h["IP"] = ctx["ip"]
        if ctx.get("helo"):
            h["Helo"] = ctx["helo"]
        if ctx.get("hostname"):
            h["Hostname"] = ctx["hostname"]
    rp = parseaddr(str(msg.get("Return-Path", "") or ""))[1]
    if rp and "@" in rp and re.fullmatch(r"[^\s<>\r\n]{3,320}", rp):
        h["From"] = rp
    if rcpt and re.fullmatch(r"[^\s<>\r\n]{3,320}", rcpt):
        h["Rcpt"] = rcpt
    return h
