"""Social distribution · Connected accounts. Called by the website's server only, with a key holding `distribution:accounts`
AND the signed-in admin's session token in `X-Admin-Session` (checked on every call, so a leaked key alone cannot connect or remove accounts).

OAuth flow: POST /accounts/connect -> redirect the browser to authorize_url -> the platform returns to DISTRIBUTION_REDIRECT_URL
(a website page) with ?state=&code= -> the website POSTs them to /oauth/callback."""
from fastapi import APIRouter, Depends, Header, HTTPException, Path

from app.core.database import get_db
from app.modules.admin_auth import service as admin_auth
from app.modules.auth.dependencies import require_scope
from app.modules.distribution import service
from app.modules.distribution.schemas import (AccountOut, AccountsOut, CallbackIn, CallbackOut, ConnectIn, ConnectOut, DisconnectOut,
                                              SyncOut, WorkspaceIn)


async def admin_session(x_admin_session: str = Header(default="", max_length=200), db=Depends(get_db)) -> str:
    if not (await admin_auth.session_state(db, x_admin_session))["valid"]:
        raise HTTPException(401, "Admin session required")
    return x_admin_session


router = APIRouter(prefix="/api/v1/distribution", tags=["distribution"],
                   dependencies=[Depends(require_scope("distribution:accounts")), Depends(admin_session)])


def _found(value):
    if value is None:
        raise HTTPException(404, "Account not found")
    return value


@router.get("/accounts", response_model=AccountsOut)
async def accounts(db=Depends(get_db)):
    return await service.list_accounts(db)


@router.post("/accounts/connect", response_model=ConnectOut)
async def connect(body: ConnectIn, session: str = Depends(admin_session), db=Depends(get_db)):
    return await service.start_connect(db, body.platform, body.workspace, session)


@router.post("/oauth/callback", response_model=CallbackOut)
async def oauth_callback(body: CallbackIn, session: str = Depends(admin_session), db=Depends(get_db)):
    return await service.finish_connect(db, body.state, body.code, body.error, session)


@router.post("/accounts/{account_id}/sync", response_model=SyncOut)
async def sync(account_id: str = Path(min_length=1, max_length=32, pattern=r"^[0-9a-f]+$"), db=Depends(get_db)):
    return _found(await service.sync(db, account_id))


@router.post("/accounts/{account_id}/reconnect", response_model=ConnectOut)
async def reconnect(account_id: str = Path(min_length=1, max_length=32, pattern=r"^[0-9a-f]+$"), session: str = Depends(admin_session), db=Depends(get_db)):
    return _found(await service.reconnect(db, account_id, session))


@router.patch("/accounts/{account_id}", response_model=AccountOut)
async def set_workspace(body: WorkspaceIn, account_id: str = Path(min_length=1, max_length=32, pattern=r"^[0-9a-f]+$"), db=Depends(get_db)):
    return _found(await service.set_workspace(db, account_id, body.workspace))


@router.delete("/accounts/{account_id}", response_model=DisconnectOut)
async def disconnect(account_id: str = Path(min_length=1, max_length=32, pattern=r"^[0-9a-f]+$"), db=Depends(get_db)):
    return _found(await service.disconnect(db, account_id))
