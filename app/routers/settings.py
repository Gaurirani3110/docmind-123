"""User profile and preference routes."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..database import get_db
from ..deps import get_current_user
from ..models import User
from ..schemas import SettingsUpdateIn
from ..utils import serialize_user

router = APIRouter(prefix="/settings", tags=["settings"])


@router.get("")
def get_settings(user: User = Depends(get_current_user)):
    return serialize_user(user)


@router.patch("")
def update_settings(
    payload: SettingsUpdateIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if payload.name is not None:
        user.name = payload.name.strip()
    prefs = dict(user.settings or {})
    if payload.theme is not None:
        prefs["theme"] = payload.theme
    if payload.language is not None:
        prefs["language"] = payload.language
    if payload.notifications is not None:
        prefs["notifications"] = payload.notifications.model_dump()
    user.settings = prefs
    db.commit()
    db.refresh(user)
    return serialize_user(user)
