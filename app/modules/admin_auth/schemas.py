from typing import Literal, Optional

from pydantic import BaseModel, Field

# `ip` is the visitor's address as seen by the website; only a holder of the admin:auth key can send it.
_IP = Field(default="unknown", max_length=64)
_TOKEN = Field(default="", max_length=200)


class SendCodeIn(BaseModel):
    email: str = Field(max_length=200)
    remember: bool = False
    previous: str = _TOKEN       # the challenge being replaced (resend): it stops working
    ip: str = _IP


class CodeIn(BaseModel):
    token: str = _TOKEN          # challenge (email step) or pending token (authenticator step)
    code: str = Field(default="", max_length=12)
    ip: str = _IP


class TokenIn(BaseModel):
    token: str = _TOKEN


class SendCodeOut(BaseModel):
    status: Literal["sent", "totp", "bad_email", "locked", "mail_failed", "not_configured"]
    challenge: Optional[str] = None
    pending: Optional[str] = None      # status "totp": emailed codes are off, go straight to the authenticator code


class MailCodeOut(BaseModel):
    status: Literal["ok", "wrong", "expired", "locked", "not_configured"]
    pending: Optional[str] = None
    tries_left: Optional[int] = None


class TotpOut(BaseModel):
    status: Literal["ok", "wrong", "expired", "locked", "not_configured"]
    session: Optional[str] = None
    max_age: Optional[int] = None
    remember: bool = False


class SessionOut(BaseModel):
    configured: bool
    valid: bool
    email_code: bool = False
