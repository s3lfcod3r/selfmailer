"""Mailkonten des angemeldeten Users (Self-Service).

Zugangsdaten werden verschlüsselt gespeichert (secret_enc) und nie zurück-
gegeben. Klartext nur transient beim Verbindungsaufbau.
"""
from __future__ import annotations

import imaplib
import logging
import ssl

from fastapi import APIRouter, Depends, HTTPException, status
from sqlmodel import Session, select

from ..core.crypto import decrypt, encrypt
from ..core.cleanup import delete_mail_account
from ..core.db import get_session
from ..core.ids import allocate_id
from ..core.lan_policy import private_blocked_for
from ..dav.client import DavUrlError, validate_external_url
from ..mail import imap as imap_mod
from ..models import (
    MailAccount,
    Protocol,
    User,
)
from ..schemas import AccountCreate, AccountOut, AccountUpdate, TlsCertificateOut
from .deps import get_current_user

router = APIRouter(prefix="/api/v1/accounts", tags=["accounts"])

logger = logging.getLogger(__name__)


def _owned(account_id: int, user: User, session: Session) -> MailAccount:
    acc = session.get(MailAccount, account_id)
    if acc is None or acc.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Konto nicht gefunden")
    return acc


def _check_mail_host(label: str, host: str, port: int, owner_id: int | None) -> None:
    """SSRF-Schutz: der Server verbindet sich serverseitig zu imap_host/smtp_host.
    Ohne Prüfung könnte ein angemeldeter Nutzer interne Ziele (Loopback,
    link-local 169.254.169.254 Cloud-Metadata, LAN) ansteuern. Dieselbe
    Blockliste/DNS-Auflösung wie bei DAV/ntfy wiederverwenden. Eine ``http``-
    URL ist nur Träger für Host+Port — geprüft wird die aufgelöste IP, nicht
    das Schema.

    owner_id = Eigentuemer des Kontos (seit 1.99.2, M2): Heimnetz-Adressen nur,
    wenn core/lan_policy.py es fuer ihn erlaubt - standardmaessig nur dem Admin."""
    host = (host or "").strip()
    if not host:
        return
    try:
        validate_external_url(f"http://{host}:{port}/", block_private=private_blocked_for(owner_id))
    except DavUrlError as exc:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"{label} nicht erlaubt: {exc}"
        ) from exc


@router.get("", response_model=list[AccountOut])
def list_accounts(
    user: User = Depends(get_current_user), session: Session = Depends(get_session)
) -> list[MailAccount]:
    return list(session.exec(select(MailAccount).where(MailAccount.user_id == user.id)).all())


@router.post("", response_model=AccountOut, status_code=status.HTTP_201_CREATED)
def add_account(
    data: AccountCreate,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> MailAccount:
    _check_mail_host("IMAP-Host", data.imap_host, data.imap_port, user.id)
    _check_mail_host("SMTP-Host", data.smtp_host, data.smtp_port, user.id)
    acc = MailAccount(
        id=allocate_id(session, MailAccount),
        user_id=user.id,
        label=data.label or data.email,
        email=data.email,
        protocol=data.protocol,
        imap_host=data.imap_host,
        imap_port=data.imap_port,
        imap_ssl=data.imap_ssl,
        imap_tls_fingerprint=data.imap_tls_fingerprint,
        smtp_host=data.smtp_host,
        smtp_port=data.smtp_port,
        smtp_starttls=data.smtp_starttls,
        auth_user=data.auth_user,
        secret_enc=encrypt(data.password),
    )
    session.add(acc)
    session.commit()
    session.refresh(acc)
    return acc


@router.patch("/{account_id}", response_model=AccountOut)
def update_account(
    account_id: int,
    data: AccountUpdate,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> MailAccount:
    """Ändert Felder des eigenen Kontos. Passwort wird verschlüsselt abgelegt."""
    acc = _owned(account_id, user, session)
    fields = data.model_dump(exclude_unset=True)
    password = fields.pop("password", None)
    # SSRF: geänderte Hosts/Ports gegen die effektiven Werte prüfen, bevor sie
    # gespeichert und später serverseitig angesteuert werden.
    if "imap_host" in fields or "imap_port" in fields:
        _check_mail_host(
            "IMAP-Host",
            fields.get("imap_host", acc.imap_host),
            fields.get("imap_port", acc.imap_port),
            acc.user_id,
        )
    if "smtp_host" in fields or "smtp_port" in fields:
        _check_mail_host(
            "SMTP-Host",
            fields.get("smtp_host", acc.smtp_host),
            fields.get("smtp_port", acc.smtp_port),
            acc.user_id,
        )
    if password:  # leeres Passwort = Zugangsdaten nicht ändern
        acc.secret_enc = encrypt(password)
    for field, value in fields.items():
        setattr(acc, field, value)
    session.add(acc)
    session.commit()
    session.refresh(acc)
    return acc


@router.post("/{account_id}/test")
def test_account(
    account_id: int,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """Prüft den IMAP-Login. Nützlich direkt nach dem Anlegen."""
    acc = _owned(account_id, user, session)
    if acc.protocol != Protocol.imap:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Test nur für IMAP")
    try:
        folders = imap_mod.list_folders(acc, decrypt(acc.secret_enc))
        return {"ok": True, "folders": folders}
    except ssl.SSLCertVerificationError as exc:
        # Eigene Meldung: sonst sucht man bei "Login fehlgeschlagen" am Passwort.
        # Der Grund (z. B. "self-signed certificate", "Hostname mismatch") ist
        # keine vertrauliche Information.
        grund = (getattr(exc, "verify_message", "") or str(exc))[:200]
        logger.warning("IMAP-Zertifikat abgelehnt (account_id=%s): %s", account_id, grund)
        return {"ok": False, "error": f"TLS-Zertifikat des IMAP-Servers abgelehnt: {grund}",
                "tls_error": True}
    except Exception:  # noqa: BLE001
        logger.warning("IMAP-Login-Test fehlgeschlagen (account_id=%s)", account_id, exc_info=True)
        return {"ok": False, "error": "Login fehlgeschlagen"}


@router.post("/{account_id}/tls-certificate", response_model=TlsCertificateOut)
def tls_certificate(
    account_id: int,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """Zertifikat des IMAP-Servers abrufen, um es per Fingerprint zu vertrauen.

    Sendet KEINE Zugangsdaten und speichert nichts - der Nutzer vergleicht den
    Fingerprint (z. B. mit der Anzeige im DSM) und uebernimmt ihn selbst ins
    Konto. Nutzt die gespeicherten Host-/Port-/TLS-Einstellungen; vorher also
    speichern, falls sie gerade geaendert wurden.
    """
    acc = _owned(account_id, user, session)
    if acc.protocol != Protocol.imap or not acc.imap_host:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Kein IMAP-Server eingetragen")
    try:
        return imap_mod.zertifikat_abrufen(acc)
    except HTTPException:
        raise
    except (OSError, imaplib.IMAP4.error) as exc:
        logger.warning("Zertifikat-Abruf fehlgeschlagen (account_id=%s): %s", account_id, exc)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "IMAP-Server nicht erreichbar oder kein TLS") from exc


@router.delete("/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_account(
    account_id: int,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> None:
    acc = _owned(account_id, user, session)
    delete_mail_account(session, acc)
    session.commit()
