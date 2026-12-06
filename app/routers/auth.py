"""Authentication routes."""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..deps import get_current_user
from ..models import User
from ..schemas import LoginIn, PasswordChangeIn, RegisterIn
from ..security import (
    create_access_token,
    hash_password,
    verify_password,
)
from ..utils import iso, serialize_user

router = APIRouter(prefix="/auth", tags=["auth"])


def _token_response(user: User) -> dict:
    token, expires = create_access_token(user.id, user.email)
    return {
        "access_token": token,
        "token_type": "bearer",
        "expires_at": iso(expires),
        "user": serialize_user(user),
    }


@router.post("/register", status_code=201)
def register(payload: RegisterIn, db: Session = Depends(get_db)):
    email = payload.email.lower().strip()
    existing = db.scalar(select(User).where(User.email == email))
    if existing:
        raise HTTPException(status_code=409, detail="An account with this email already exists.")
    if not re.search(r"[A-Za-z]", payload.password) or not re.search(r"\d", payload.password):
        raise HTTPException(
            status_code=422,
            detail="Password must include at least one letter and one number.",
        )
    user = User(
        name=payload.name.strip(),
        email=email,
        password_hash=hash_password(payload.password),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return _token_response(user)


@router.post("/login")
def login(payload: LoginIn, db: Session = Depends(get_db)):
    email = payload.email.lower().strip()
    user = db.scalar(select(User).where(User.email == email))
    if user is None or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Incorrect email or password.")
    return _token_response(user)


@router.post("/demo")
def demo_login(db: Session = Depends(get_db)):
    if not settings.seed_demo:
        raise HTTPException(status_code=404, detail="The demo account is disabled.")
    email = settings.demo_email.lower().strip()
    user = db.scalar(select(User).where(User.email == email))
    if user is None or not verify_password(settings.demo_password, user.password_hash):
        raise HTTPException(status_code=503, detail="The demo account is not ready yet.")
    return _token_response(user)


@router.get("/me")
def me(user: User = Depends(get_current_user)):
    return serialize_user(user)


@router.post("/password")
def change_password(
    payload: PasswordChangeIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not verify_password(payload.current_password, user.password_hash):
        raise HTTPException(status_code=400, detail="Your current password is incorrect.")
    if not re.search(r"[A-Za-z]", payload.new_password) or not re.search(r"\d", payload.new_password):
        raise HTTPException(
            status_code=422,
            detail="New password must include at least one letter and one number.",
        )
    user.password_hash = hash_password(payload.new_password)
    db.commit()
    return {"message": "Password updated."}
