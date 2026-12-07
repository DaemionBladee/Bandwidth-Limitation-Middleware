import argparse
import getpass
import json
import os
import re
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from dotenv import load_dotenv
from sqlalchemy import select

from bandwidth.accounting import cutover_ise_capture
from bandwidth.auth import password_hash
from bandwidth.config import CISCO_ISE_ANC, settings
from bandwidth.db import transaction, utcnow
from bandwidth.defaults import register
from bandwidth.engine import assign
from bandwidth.ise import ISEError, live_ise_adapter, read_ise_credentials
from bandwidth.models import Admin, Audit, Policy, PolicyVersion
from bandwidth.schemas import PolicySpec

DEMO = PolicySpec(
    name="50 GB Monthly",
    quota_bytes=50_000_000_000,
    normal_download_kbps=20_000,
    normal_upload_kbps=10_000,
    limited_download_kbps=2_000,
    limited_upload_kbps=1_000,
    period_type="monthly",
    timezone="UTC",
    monthly_day=1,
)


def bootstrap(username="admin"):
    load_dotenv()
    if len(username) > 200 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]*", username):
        raise SystemExit("Use an admin username containing letters, numbers, dots, underscores, @ or hyphens")
    with transaction() as db:
        if db.scalar(select(Admin).where(Admin.username == username)):
            print("Admin already exists; no credentials changed")
            return
        configured_password = os.environ.get("ADMIN_BOOTSTRAP_PASSWORD")
        password = configured_password or getpass.getpass("New admin password (12+ characters): ")
        if (
            not 12 <= len(password) <= 512
            or not password.strip()
            or password.casefold() == username.casefold()
        ):
            raise SystemExit("Use a 12–512 character password distinct from the username")
        if not configured_password and getpass.getpass("Confirm new admin password: ") != password:
            raise SystemExit("Passwords do not match; no administrator created")
        db.add(Admin(role="admin", username=username, password_hash=password_hash(password)))
        db.add(Audit(actor="bootstrap", action="admin.create", entity=username))
    print(f"Admin {username} created")


def demo():
    with transaction() as db:
        policy = db.scalar(
            select(Policy).where(Policy.name == DEMO.name, Policy.archived_at.is_(None)).with_for_update()
        )
        if not policy:
            policy = Policy(name=DEMO.name)
            db.add(policy)
            db.flush()
            version = PolicyVersion(policy_id=policy.id, revision=1, spec=DEMO.model_dump(mode="json"))
            db.add(version)
            db.flush()
            db.add(
                Audit(actor="demo", action="policy.create", entity=f"policy:{policy.id}", after=version.spec)
            )
        else:
            version = db.scalar(
                select(PolicyVersion)
                .where(PolicyVersion.policy_id == policy.id)
                .order_by(PolicyVersion.revision.desc())
                .limit(1)
            )
        user, created = register(db, "demo@example.com", "demo", utcnow())
        if created:
            assign(db, user.id, version.id, True, "immediate")
            db.add(Audit(actor="demo", action="assignment.create", entity=f"user:{user.id}"))
    print("Demo policy and subscriber are present (decimal GB and Mbps)")


def save_ise_credentials(username=None, replace=False):
    config = settings()
    if config.ise_username and config.ise_password:
        print("Using the configured ISE_USERNAME and ISE_PASSWORD. Update that pair to rotate it.")
        return
    path = Path(config.ise_credentials_file)
    if path.exists() and not replace:
        saved_username, _ = read_ise_credentials(path)
        if username and username != saved_username:
            raise ISEError("Use --replace to change the saved ISE API account")
        print("Using the saved ISE API credentials.")
        return
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise ISEError("Run ise-credentials once in an interactive terminal to save the ISE password")

    username = username or config.ise_username or input("ISE API username: ").strip()
    if not username.strip() or ":" in username:
        raise ISEError("Enter a valid ISE API username")
    password = getpass.getpass("ISE API password: ")
    if not password:
        raise ISEError("Enter the ISE API password")

    temp_path = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
            temp_path = Path(temp.name)
            json.dump({"username": username, "password": password}, temp)
            temp.write("\n")
        if replace:
            os.replace(temp_path, path)
        else:
            os.link(temp_path, path)
    except FileExistsError:
        raise ISEError("ISE credentials already exist. Use --replace to update them.") from None
    except OSError:
        raise ISEError("Could not save ISE credentials") from None
    finally:
        if temp_path:
            temp_path.unlink(missing_ok=True)
    print("ISE API credentials saved for reuse.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command", choices=["bootstrap", "demo", "ise-credentials", "ise-preflight", "ise-capture-cutover"]
    )
    parser.add_argument("--username")
    parser.add_argument("--replace", action="store_true", help="Replace the saved ISE credentials")
    parser.add_argument("--previous-file", help="Retained capture consumed by both Cisco ISE readers")
    args = parser.parse_args()
    if args.replace and args.command != "ise-credentials":
        parser.error("--replace applies to ise-credentials")
    if args.previous_file and args.command != "ise-capture-cutover":
        parser.error("--previous-file applies to ise-capture-cutover")
    if args.command == "bootstrap":
        bootstrap(args.username if args.username is not None else "admin")
    elif args.command == "demo":
        demo()
    elif args.command == "ise-credentials":
        try:
            save_ise_credentials(args.username, args.replace)
        except ISEError as exc:
            raise SystemExit(str(exc)) from None
    elif args.command == "ise-capture-cutover":
        if not args.previous_file:
            parser.error("ise-capture-cutover requires --previous-file")
        try:
            with transaction() as db:
                cutover_ise_capture(db, args.previous_file)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        except OSError:
            raise SystemExit("Could not read the retained or replacement capture") from None
        print("Both Cisco ISE checkpoints now point to the start of the replacement capture.")
    else:
        if not args.username or not args.username.strip():
            parser.error("ise-preflight requires --username for an active pilot subscriber")
        try:
            adapter = live_ise_adapter()
            adapter.preflight(args.username)
        except ISEError as exc:
            raise SystemExit(str(exc)) from None
        if adapter.name == CISCO_ISE_ANC:
            print("ISE preflight passed: ANC policies, inventory and active pilot MACs read successfully")
        else:
            print("ISE preflight passed: version and active pilot profile verified with GET requests")


if __name__ == "__main__":
    main()
