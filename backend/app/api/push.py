"""ntfy-Push-Konfiguration des angemeldeten Users (Self-Service)."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import delete
from sqlmodel import Session, select

from ..core.db import get_session
from ..core.lan_policy import private_blocked_for
from ..dav.client import DavUrlError, lan_scope, post_pinned, validate_external_url
from ..mail import fcm as fcm_mod
from ..mail import push_preview
from ..mail import webpush as webpush_mod
from ..models import DeviceToken, FolderNotify, MailAccount, PushConfig, User
from ..schemas import DeviceTokenIn, FolderNotifyIn, PushConfigIn, PushConfigOut
from .deps import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/push", tags=["push"])


def _own_account(account_id: int, user: User, session: Session) -> MailAccount:
    acc = session.get(MailAccount, account_id)
    if acc is None or acc.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Konto nicht gefunden")
    return acc


@router.get("", response_model=PushConfigOut)
def get_push(
    user: User = Depends(get_current_user), session: Session = Depends(get_session)
) -> PushConfigOut:
    cfg = session.exec(select(PushConfig).where(PushConfig.user_id == user.id)).first()
    if cfg is None:
        return PushConfigOut(enabled=False, ntfy_url="", topic="")
    return _out(cfg)


def _out(cfg: PushConfig) -> PushConfigOut:
    return PushConfigOut(enabled=cfg.enabled, ntfy_url=cfg.ntfy_url, topic=cfg.topic,
                         ntfy_details=bool(cfg.ntfy_details))


@router.put("", response_model=PushConfigOut)
def set_push(
    data: PushConfigIn,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> PushConfigOut:
    cfg = session.exec(select(PushConfig).where(PushConfig.user_id == user.id)).first()
    if cfg is None:
        cfg = PushConfig(user_id=user.id)
    cfg.ntfy_url = data.ntfy_url.rstrip("/")
    cfg.topic = data.topic.strip()
    # SSRF-Schutz: ntfy-URL wird serverseitig abgerufen — interne/Metadata-Ziele
    # ablehnen, bevor sie persistiert werden.
    if cfg.ntfy_url:
        try:
            # Heimnetz-Adresse nur, wenn der Nutzer sie darf (1.99.2, M2).
            validate_external_url(cfg.ntfy_url, block_private=private_blocked_for(user.id))
        except DavUrlError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"ntfy-URL nicht erlaubt: {exc}") from exc
    cfg.enabled = data.enabled and bool(cfg.ntfy_url) and bool(cfg.topic)
    if data.ntfy_details is not None:
        cfg.ntfy_details = data.ntfy_details
    session.add(cfg)
    session.commit()
    session.refresh(cfg)
    return _out(cfg)


# ---- Pro-Ordner-Benachrichtigung je Konto -------------------------------
@router.get("/folders", response_model=list[str])
def get_notify_folders(
    account_id: int,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> list[str]:
    """Welche Ordner dieses Kontos lösen eine Benachrichtigung aus."""
    _own_account(account_id, user, session)
    rows = session.exec(select(FolderNotify).where(FolderNotify.account_id == account_id)).all()
    return [r.folder for r in rows]


@router.put("/folders", response_model=list[str])
def set_notify_folders(
    data: FolderNotifyIn,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> list[str]:
    """Ersetzt die Ordnerauswahl eines Kontos (volle Liste). Neue Ordner starten
    mit Basis -1 (erster Lauf meldet nicht)."""
    _own_account(data.account_id, user, session)
    existing = {
        r.folder: r
        for r in session.exec(select(FolderNotify).where(FolderNotify.account_id == data.account_id)).all()
    }
    wanted = {f for f in data.folders if f.strip()}
    for folder, row in existing.items():
        if folder not in wanted:
            session.delete(row)
    for folder in wanted:
        if folder not in existing:
            session.add(FolderNotify(account_id=data.account_id, folder=folder, last_unseen=-1))
    session.commit()
    return sorted(wanted)


# ---- Geräte: Web-Push und FCM (Google-Push) ----------------------------
@router.get("/webpush")
def webpush_info(user: User = Depends(get_current_user)) -> dict:
    """Schlüssel, mit dem sich die App beim Push-Dienst anmeldet. ``fcm_enabled``
    sagt der App, ob dieser Server zusätzlich Firebase eingerichtet hat."""
    return {"key": webpush_mod.public_key(), "fcm_enabled": fcm_mod.enabled()}


def _check_webpush(data: DeviceTokenIn, user: User) -> None:
    if not data.token.startswith("https://") or not webpush_mod.valid_keys(data.p256dh, data.auth):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Web-Push-Anmeldung ungültig")
    try:
        # Der Server ruft diese Adresse später selbst auf -> SSRF-Prüfung wie bei ntfy.
        validate_external_url(data.token, block_private=private_blocked_for(user.id))
    except DavUrlError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Web-Push-Adresse nicht erlaubt") from exc


@router.post("/device", status_code=status.HTTP_204_NO_CONTENT)
def register_device(
    data: DeviceTokenIn,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> None:
    """Registriert/aktualisiert den FCM-Token dieses Geräts für den User."""
    if not data.token.strip():
        return
    if data.platform == webpush_mod.PLATFORM:
        _check_webpush(data, user)
    # Erst schreiben: SQLite serialisiert dadurch konkurrierende Registrierungen.
    # Ein Gerät gehört immer nur zur zuletzt angemeldeten Sitzung, nie zwei Usern.
    session.execute(delete(DeviceToken).where(DeviceToken.token == data.token))
    # Unbrauchbarer Schluessel -> leer: das Geraet bekommt dann den alten leeren Push.
    session.add(DeviceToken(user_id=user.id, token=data.token, platform=data.platform,
                            session_id=data.session_id,
                            preview_key=push_preview.normalize_public_key(data.preview_key),
                            p256dh=data.p256dh, auth_secret=data.auth))
    session.flush()
    # Alte Anmeldungen nicht endlos sammeln: jedes Geraet kostet je Mail einen Versand.
    for old in webpush_mod.devices(session, user.id)[:-webpush_mod.MAX_DEVICES_PER_USER]:
        session.delete(old)
    session.commit()


@router.post("/test")
def test_push(
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> dict:
    """Schickt eine Test-Benachrichtigung über alle aktiven Kanäle und meldet den
    Diagnose-Status zurück — zeigt sofort, wo es klemmt."""
    tokens = session.exec(select(DeviceToken).where(DeviceToken.user_id == user.id)).all()
    cfg = session.exec(select(PushConfig).where(PushConfig.user_id == user.id)).first()
    fcm_on = fcm_mod.enabled()
    ntfy_on = bool(cfg and cfg.enabled and cfg.ntfy_url and cfg.topic)
    web = webpush_mod.devices(session, user.id)
    web_count, errors = len(web), []

    if fcm_on and len(tokens) > web_count:
        try:
            errors += fcm_mod.notify(session, user.id, "SelfMailer Test", "Push funktioniert ✅")
        except Exception:  # noqa: BLE001
            logger.warning("Test-FCM fehlgeschlagen (user_id=%s)", user.id, exc_info=True)
            errors.append("FCM-Versand fehlgeschlagen")
    elif len(tokens) > web_count:
        errors.append("Firebase ist auf diesem Server nicht eingerichtet - in der App ein anderes Verfahren wählen")
    if web:
        try:
            errors += webpush_mod.notify(session, user.id, "SelfMailer Test", "Push funktioniert ✅")
        except Exception:  # noqa: BLE001
            logger.warning("Test-Web-Push fehlgeschlagen (user_id=%s)", user.id, exc_info=True)
            errors.append("Web-Push-Versand fehlgeschlagen")
    if ntfy_on and cfg is not None:
        try:
            # SSRF-Schutz mit IP-Pinning (prüft + verbindet zur geprüften IP).
            with lan_scope(private_blocked_for(user.id)):
                post_pinned(cfg.ntfy_url.rstrip("/"),
                            json={"topic": cfg.topic, "title": "SelfMailer Test",
                                  "message": "Push funktioniert ✅", "tags": ["white_check_mark"]},
                            timeout=10.0)
        except Exception:  # noqa: BLE001
            logger.warning("Test-ntfy fehlgeschlagen (user_id=%s)", user.id, exc_info=True)

    return {"fcm_enabled": fcm_on, "device_tokens": len(tokens), "ntfy_configured": ntfy_on,
            "webpush_devices": web_count, "errors": errors}


@router.delete("/device", status_code=status.HTTP_204_NO_CONTENT)
def unregister_device(
    data: DeviceTokenIn,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
) -> None:
    stmt = delete(DeviceToken).where(DeviceToken.user_id == user.id, DeviceToken.token == data.token)
    # Ein verspätetes Logout darf die neuere Anmeldung nicht abmelden.
    if data.session_id:
        stmt = stmt.where(DeviceToken.session_id == data.session_id)
    session.execute(stmt)
    session.commit()
