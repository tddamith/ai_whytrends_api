"""Sends the admin sign-in code through Resend's HTTP API."""
import logging

import httpx

from app.core.config import get_settings

log = logging.getLogger("whytrends.admin_auth")


async def send_sign_in_code(to: str, code: str) -> bool:
    s = get_settings()
    if s.auth_log_codes:     # local development only: always show the code in the console
        print(f"\n[admin sign-in] OTP code for {to}: {code}\n", flush=True)
        log.warning("[admin sign-in] code for %s: %s", to, code)
    if not (s.resend_api_key and s.mail_from):
        return s.auth_log_codes
    spaced = f"{code[:2]} {code[2:4]} {code[4:]}"
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            res = await client.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {s.resend_api_key}"},
                json={
                    "from": s.mail_from, "to": to, "subject": f"Your sign-in code: {spaced}",
                    "text": f"Your sign-in code is {spaced}.\n\nIt expires in 10 minutes and works once. "
                            "If you didn't try to sign in, ignore this email. Nobody can get in without the code.",
                },
            )
        return res.is_success
    except httpx.HTTPError:
        return False
