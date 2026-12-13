from datetime import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, Field

Platform = Literal["facebook", "instagram", "x", "linkedin", "pinterest", "reddit"]
_WORKSPACE = Field(default="Worldwide", max_length=60)


class ConnectIn(BaseModel):
    platform: Platform
    workspace: str = _WORKSPACE      # label shown on the card, e.g. "Worldwide", "Sri Lanka"


class CallbackIn(BaseModel):
    state: str = Field(default="", max_length=200)
    code: str = Field(default="", max_length=2000)
    error: str = Field(default="", max_length=500)   # the platform's ?error= when the admin cancels


class WorkspaceIn(BaseModel):
    workspace: str = Field(min_length=1, max_length=60)


class AccountOut(BaseModel):
    id: str
    platform: Platform
    name: str
    kind: str
    workspace: str
    status: Literal["connected", "expiring", "reconnect_needed"]
    access_until: Optional[datetime] = None
    expires_in_days: Optional[int] = None
    last_sync_at: Optional[datetime] = None
    connected_at: Optional[datetime] = None
    last_error: Optional[str] = None


class PlatformOut(BaseModel):
    platform: Platform
    name: str
    kind: str
    configured: bool


class SummaryOut(BaseModel):
    total: int
    connected: int
    expiring: int
    reconnect_needed: int
    platforms_connected: int
    platforms_total: int


class AccountsOut(BaseModel):
    accounts: List[AccountOut]
    platforms: List[PlatformOut]
    summary: SummaryOut


class ConnectOut(BaseModel):
    status: Literal["ok", "not_configured", "unknown_platform"]
    platform: Optional[Platform] = None
    authorize_url: Optional[str] = None     # send the admin's browser here
    detail: Optional[str] = None


class CallbackOut(BaseModel):
    status: Literal["ok", "expired", "denied", "platform_error", "no_accounts"]
    accounts: List[AccountOut] = []
    reconnected: Optional[bool] = None      # set when this sign-in was a Reconnect: did it include that account?
    detail: Optional[str] = None


class SyncOut(BaseModel):
    result: Literal["ok", "reconnect_needed", "platform_error"]
    account: AccountOut


class DisconnectOut(BaseModel):
    deleted: bool
    revoked_at_platform: bool               # false: also remove BuzzWhy in the platform's own app settings
