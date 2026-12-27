"""Initialize a private, first-run .env on the deployment host. No Docker calls."""
import argparse
import os
from pathlib import Path
import re
import secrets


def settings(email: str, port: int) -> dict[str, str]:
    # Allow a simple email form safe to write as an unquoted Compose value.
    if (len(email) > 254 or not re.fullmatch(
            r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", email)):
        raise ValueError("Use a simple administrator email address.")
    if not 1024 <= port <= 65535:
        raise ValueError("Choose a host port between 1024 and 65535.")
    return {
        "S2_PORT": str(port),
        "S2_ADMIN_EMAIL": email,
        "S2_ADMIN_PASSWORD": "Aa9!" + secrets.token_hex(20),
        "S2_DB_PASSWORD": secrets.token_hex(32),
        "S2_REDIS_PASSWORD": secrets.token_hex(32),
        "S2_JWT_SECRET": secrets.token_hex(32),
        "S2_TOTP_KEY": secrets.token_hex(32),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--email", required=True, help="Administrator login for a new instance")
    parser.add_argument("--port", type=int, default=18081)
    args = parser.parse_args()
    try:
        values = settings(args.email, args.port)
    except ValueError as exc:
        parser.error(str(exc))
    content = "".join(f"{name}={value}\n" for name, value in values.items())
    path = Path(__file__).resolve().with_name(".env")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        parser.error("An .env already exists. No values were changed.")
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
        out.write(content)
    print("Created .env next to compose.yaml. Store it securely. No service was started.")


if __name__ == "__main__":
    main()
