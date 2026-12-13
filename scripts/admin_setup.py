"""Usage: python -m scripts.admin_setup
Prints the env lines for admin sign-in. Nothing is written to disk: paste the output into the API's .env yourself."""
import base64
import re
import secrets
import sys


def main() -> None:
    email = input("Admin email: ").strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        sys.exit("That is not a valid email.")
    totp = base64.b32encode(secrets.token_bytes(20)).decode()
    print(f"""
Add these lines to the API's .env, then restart the API:

ADMIN_EMAIL={email}
ADMIN_TOTP_SECRET={totp}
AUTH_SECRET={secrets.token_urlsafe(32)}

Also set the mail provider (https://resend.com): RESEND_API_KEY=... and MAIL_FROM="BuzzWhy <no-reply@your-domain>"
(on your own computer you can instead set AUTH_LOG_CODES=true: the code is printed in the API log).

In your authenticator app choose "enter a setup key":
  Account: BuzzWhy admin ({email})
  Key:     {totp}
  Type:    time based
""")


if __name__ == "__main__":
    main()
