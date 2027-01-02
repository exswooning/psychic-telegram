"""Make a superadmin login, or reset one's password. Run on the box that holds the control-plane database:

    python scripts/ops/make_admin.py                      # a new operator-<hex>@bitport.local with a random password
    python scripts/ops/make_admin.py --email me@x.test    # a new superadmin with that address
    python scripts/ops/make_admin.py --reset me@x.test    # a new random password for an existing login

The password is printed once and stored nowhere else (only its hash is kept). A reset also clears the login lockout.
"""
from __future__ import annotations

import argparse
import os
import secrets
import string
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

import accounts_auth  # noqa: E402
import control_plane_db as cpdb  # noqa: E402

ALPHABET = string.ascii_letters + string.digits


def random_password(n: int = 20) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(n))


def make(email: str | None = None) -> tuple[int, str, str]:
    email = (email or f"operator-{secrets.token_hex(3)}@bitport.local").strip().lower()
    password = random_password()
    account_id = accounts_auth.create_account(email, password, "Operator", plan="admin")
    accounts_auth.promote_to_superadmin(email)
    return account_id, email, password


def reset(email: str) -> str:
    email = email.strip().lower()
    password = random_password()
    with cpdb.rw() as conn:
        n = conn.execute("UPDATE accounts SET password_hash=? WHERE email=?",
                         (accounts_auth.hash_password(password), email)).rowcount
    if not n:
        raise SystemExit(f"no login named {email}")
    accounts_auth.clear_login_failures(email)
    return password


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--email", help="the address for a new superadmin")
    ap.add_argument("--reset", metavar="EMAIL", help="set a new random password for this existing login")
    args = ap.parse_args(argv)
    if args.reset:
        print(f"login:    {args.reset.strip().lower()}\npassword: {reset(args.reset)}")
        return 0
    account_id, email, password = make(args.email)
    print(f"account id: {account_id}\nlogin:      {email}\npassword:   {password}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
