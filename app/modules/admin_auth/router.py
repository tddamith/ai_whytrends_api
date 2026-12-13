"""Admin sign-in. Called by the website's server only (never the browser) with a key holding `admin:auth`.
No per-key rate limit: every dashboard request checks its session. Attempts are limited per visitor in the service."""
from fastapi import APIRouter, Depends

from app.core.database import get_db
from app.modules.admin_auth import service
from app.modules.admin_auth.schemas import CodeIn, MailCodeOut, SendCodeIn, SendCodeOut, SessionOut, TokenIn, TotpOut
from app.modules.auth.dependencies import require_scope

router = APIRouter(prefix="/api/v1/admin-auth", tags=["admin-auth"], dependencies=[Depends(require_scope("admin:auth"))])


@router.post("/email-code", response_model=SendCodeOut)
async def email_code(body: SendCodeIn, db=Depends(get_db)):
    return await service.send_code(db, body.email, body.remember, body.previous, body.ip)


@router.post("/verify-code", response_model=MailCodeOut)
async def verify_code(body: CodeIn, db=Depends(get_db)):
    return await service.verify_mail_code(db, body.token, body.code, body.ip)


@router.post("/verify-totp", response_model=TotpOut)
async def verify_totp(body: CodeIn, db=Depends(get_db)):
    return await service.verify_totp(db, body.token, body.code, body.ip)


@router.post("/session", response_model=SessionOut)
async def session(body: TokenIn, db=Depends(get_db)):
    return await service.session_state(db, body.token)


@router.post("/sign-out", status_code=204)
async def sign_out(body: TokenIn, db=Depends(get_db)):
    await service.sign_out(db, body.token)
