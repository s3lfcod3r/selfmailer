"""Push bei neuer Mail — ntfy (self-hosted) UND/ODER FCM (Google).

Der Hintergrund-Sync erkennt steigende Ungelesen-Zahlen je ausgewähltem Ordner
und ruft ``push_new_mail`` auf. Wir bauen eine kurze Vorschau und schicken sie an
beide aktivierten Kanaele: ntfy (an den ntfy-Server des Users) und FCM (an die
Android-Gerätetokens des Users). Best-effort — ein Fehler darf den Sync nie kippen.
"""
from __future__ import annotations

import logging

from sqlmodel import Session, select
from sqlalchemy.orm import load_only

from ..core.lan_policy import private_blocked_for
from ..dav.client import DavUrlError, lan_scope, post_pinned
from ..models import CachedMessage, MailAccount, PushConfig
from . import fcm as fcm_mod
from . import push_preview
from . import webpush as webpush_mod

logger = logging.getLogger(__name__)


def _preview(session: Session, account: MailAccount, folder: str, count: int) -> tuple[str, str, str | None, int, dict]:
    """Liefert (Titel, Text, uid, uidvalidity, Vorschau) für die Benachrichtigung — uid =
    neueste ungelesene Mail (für den Deep-Link „direkt zur Nachricht"). Die Vorschau
    (Konto, Absender, Betreff) geht nur VERSCHLÜSSELT an die App (push_preview)."""
    label = account.label or account.email
    leaf = folder.rsplit("/", 1)[-1].rsplit(".", 1)[-1]
    is_inbox = folder.upper().endswith("INBOX")

    # Vorschau (Absender/Betreff) nur für gecachte Ordner (i. d. R. INBOX).
    msg = session.exec(
        select(CachedMessage)
        .options(load_only(CachedMessage.uid, CachedMessage.uidvalidity, CachedMessage.from_addr, CachedMessage.subject))
        .where(
            CachedMessage.account_id == account.id,
            CachedMessage.folder == folder,
            CachedMessage.seen == False,  # noqa: E712
            CachedMessage.hidden == False,  # noqa: E712
        )
        .order_by(CachedMessage.sort_date.desc())
        .limit(1)
    ).first()

    sender = subject = None
    if msg is not None:
        sender = (msg.from_addr or "").split("<")[0].strip().strip('"') or (msg.from_addr or None)
        subject = msg.subject or None
    if count == 1 and msg is not None:
        text = f"{sender or 'Neue Mail'}: {subject or '(kein Betreff)'}"
    else:
        text = f"{count} neue E-Mails"
    if not is_inbox:
        text = f"{text} · {leaf}"
    vorschau = push_preview.build_payload(label, sender, subject, count, None if is_inbox else leaf)
    return (label, text, (msg.uid if msg is not None else None),
            (msg.uidvalidity if msg is not None else 0), vorschau)


def _push_ntfy(session: Session, account: MailAccount, title: str, text: str) -> None:
    cfg = session.exec(select(PushConfig).where(PushConfig.user_id == account.user_id)).first()
    if cfg is None or not cfg.enabled or not cfg.ntfy_url or not cfg.topic:
        return
    if not cfg.ntfy_details:
        # Ohne Zustimmung keine Absender/Betreffe im Klartext an ntfy (1.99.2, N6).
        title, text = "SelfMailer", "Neue E-Mail"
    payload = {"topic": cfg.topic, "title": title, "message": text, "tags": ["email"]}
    # SSRF-Schutz mit IP-Pinning: prüft die URL UND verbindet zur geprüften IP
    # (kein DNS-Rebinding zwischen Prüfung und POST).
    try:
        with lan_scope(private_blocked_for(account.user_id)):  # 1.99.2, M2
            post_pinned(cfg.ntfy_url.rstrip("/"), json=payload, timeout=10.0)
    except DavUrlError:
        logger.warning("ntfy-URL blockiert (SSRF-Schutz, user_id=%s)", account.user_id)
    except Exception:  # noqa: BLE001 - Push ist best-effort
        logger.warning("ntfy-Push fehlgeschlagen (user_id=%s)", account.user_id, exc_info=True)


def push_new_mail(session: Session, account: MailAccount, folder: str, count: int) -> None:
    title, text, uid, generation, vorschau = _preview(session, account, folder, count)
    _push_ntfy(session, account, title, text)
    try:
        # Im Klartext keine Betreffe/Absender/Kontonamen an Google: die Vorschau
        # geht nur je Geraet verschluesselt mit (fcm._device_data).
        fcm_mod.notify(session, account.user_id, "SelfMailer", "Neue E-Mail",
                       account_id=account.id, folder=folder, uid=uid, uidvalidity=generation,
                       preview=vorschau)
    except Exception:  # noqa: BLE001 - FCM ist best-effort
        logger.warning("FCM-Push fehlgeschlagen (user_id=%s)", account.user_id, exc_info=True)
    try:
        webpush_mod.notify(session, account.user_id, "SelfMailer", "Neue E-Mail",
                           account_id=account.id, folder=folder, uid=uid, uidvalidity=generation,
                           preview=vorschau)
    except Exception:  # noqa: BLE001 - Web-Push ist best-effort
        logger.warning("Web-Push fehlgeschlagen (user_id=%s)", account.user_id, exc_info=True)


def push_refresh(session: Session, user_id: int) -> None:
    """Stiller Refresh-Push (FCM), damit Geräte gelesene Benachrichtigungen
    aufräumen. ntfy kann nicht aufräumen → nur FCM."""
    try:
        fcm_mod.push_refresh(session, user_id)
    except Exception:  # noqa: BLE001 - best-effort
        logger.warning("FCM-Refresh fehlgeschlagen (user_id=%s)", user_id, exc_info=True)
    try:
        webpush_mod.push_refresh(session, user_id)
    except Exception:  # noqa: BLE001 - best-effort
        logger.warning("Web-Push-Refresh fehlgeschlagen (user_id=%s)", user_id, exc_info=True)
