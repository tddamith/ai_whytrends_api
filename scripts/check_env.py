"""What is missing or wrong in the API's production settings. Shows names only, never values.

    python3 scripts/check_env.py [.env.deploy]
"""
import sys
from pathlib import Path


def check(text: str):
    env, errors, warnings = {}, [], []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = (x.strip() for x in line.split("=", 1))
        if value.startswith("#"):
            value = ""
        elif " #" in value or "\t#" in value:       # docker --env-file keeps the comment as part of the value
            errors.append(f"{key}: remove the comment after the value.")
        if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
            errors.append(f"{key}: remove the quotes (docker passes them on as part of the value).")
        env[key] = value

    for key in ("API_SERVER", "API_DIR"):
        if not env.get(key):
            errors.append(f"{key} is missing: deploy.sh needs it to know where the API runs.")
    if not env.get("MONGODB_URI") or "localhost" in env["MONGODB_URI"]:
        errors.append("MONGODB_URI is missing or points at localhost.")
    if env.get("AUTH_LOG_CODES", "").lower() in ("true", "1"):
        errors.append("AUTH_LOG_CODES must not be on for the live server: it writes sign-in codes to the log.")
    needed = ["ADMIN_EMAIL", "ADMIN_TOTP_SECRET"]
    if env.get("ADMIN_EMAIL_CODE", "").lower() in ("true", "1"):     # emailed codes are off unless asked for
        needed += ["RESEND_API_KEY", "MAIL_FROM"]
    missing = [k for k in needed if not env.get(k)]
    if len(env.get("AUTH_SECRET", "")) < 32:
        missing.append("AUTH_SECRET (32 characters or more)")
    if missing:
        warnings.append("Sign-in will not work. Missing: " + ", ".join(missing))
    if env.get("ENABLE_SCHEDULER", "").lower() not in ("true", "1"):     # deploy.sh runs only the API container, no worker
        warnings.append("ENABLE_SCHEDULER is not true: nothing runs on a timer (publishing queue posts, news collection, scheduled articles).")
    if not (env.get("SHARED_SECRET") or env.get("WEB_REVALIDATE_SECRET")):
        warnings.append("SHARED_SECRET is empty: published pages refresh only after a few minutes.")
    if not env.get("WEB_REVALIDATE_URL"):
        warnings.append("WEB_REVALIDATE_URL is empty: the website is not told about new articles.")
    if not env.get("DISTRIBUTION_SITE_URL"):
        warnings.append("DISTRIBUTION_SITE_URL is empty: social posting cannot build links.")
    return errors, warnings


def main() -> int:
    path = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent / ".env.deploy")
    print("API (.env.deploy)")
    if not path.is_file():
        print("  ✕ No .env.deploy. Run  cp .env .env.deploy  and see README, Deploying.")
        return 1
    errors, warnings = check(path.read_text())
    for e in errors:
        print(f"  ✕ {e}")
    for w in warnings:
        print(f"  ! {w}")
    if not errors and not warnings:
        print("  ✓ ready")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
