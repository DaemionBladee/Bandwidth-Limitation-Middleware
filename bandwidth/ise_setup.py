"""Configure a fresh Cisco ISE ANC installation in the current checkout."""

import argparse
import hashlib
import json
import os
import socket
import subprocess
from ipaddress import ip_address
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from xml.etree.ElementTree import ParseError

from dotenv import set_key
from httpx import HTTPError, HTTPStatusError
from pydantic import ValidationError

from bandwidth.config import (
    CISCO_ISE_ACCOUNTING,
    CISCO_ISE_ANC,
    settings,
    write_private_file,
)
from bandwidth.ise import (
    ISEConnection,
    ISEError,
    prompt_ise_credentials,
    read_ise_credentials,
    write_ise_credentials,
)
from bandwidth.ise_anc import ANCISE, ANCContract, load_anc_contract, mac_address
from bandwidth.ise_mnt import active_rows, nas_addresses

ENV_FILE = Path(".env")
CAPTURE_FILE = Path("data/rsyslog/ise-raw.jsonl")
CONTRACT_FILE = Path("data/ise-anc.json")
CA_FILE = Path("data/ise-ca.pem")


def save_env(values):
    source = ENV_FILE if ENV_FILE.exists() else Path(".env.example")
    content = source.read_bytes()
    with NamedTemporaryFile(dir=ENV_FILE.parent, delete=False) as stream:
        edited = Path(stream.name)
    try:
        edited.write_bytes(content)
        for key, value in values.items():
            set_key(edited, key, str(value), quote_mode="auto")
        edited.replace(ENV_FILE)
    finally:
        edited.unlink(missing_ok=True)


def prompt(label, default=""):
    hint = f" [{default}]" if default else ""
    return input(f"{label}{hint}: ").strip() or default


def route_address(origin, connect_ip):
    target = urlsplit(origin)
    try:
        routes = socket.getaddrinfo(connect_ip or target.hostname, target.port or 443, type=socket.SOCK_DGRAM)
    except OSError:
        return ""
    for family, socket_type, protocol, _, remote in routes:
        with socket.socket(family, socket_type, protocol) as route:
            try:
                # A UDP connect selects the local interface without transmitting a datagram.
                route.connect(remote)
                return route.getsockname()[0]
            except OSError:
                continue
    return ""


def prepare_capture():
    Path("data").mkdir(mode=0o700, exist_ok=True)
    CAPTURE_FILE.parent.mkdir(mode=0o700, exist_ok=True)
    try:
        CAPTURE_FILE.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        if not CAPTURE_FILE.is_file():
            raise ISEError(f"Expected a regular accounting capture file at {CAPTURE_FILE}") from None


def discover_pilot_nas(client):
    username = prompt("Active pilot Wi-Fi username")
    if not username:
        raise ISEError("Connect a pilot device to the intended Wi-Fi network and enter its username")
    try:
        addresses = {
            address
            for row in active_rows(client)
            if row.findtext("user_name") == username and mac_address(row.findtext("calling_station_id"))
            for address in nas_addresses(row)
            if not address.is_unspecified
        }
    except HTTPStatusError as exc:
        raise ISEError(f"Cisco ISE active session lookup returned HTTP {exc.response.status_code}. Check MnT access.") from None
    except HTTPError as exc:
        raise ISEError(f"Could not read Cisco ISE active sessions ({type(exc).__name__})") from None
    except (ParseError, ValueError):
        raise ISEError("Cisco ISE returned invalid active-session data") from None
    if not addresses:
        raise ISEError("Cisco ISE lists no active pilot session with a NAS address. Connect the pilot device and retry.")
    if len(addresses) == 1:
        return addresses

    choices = sorted(addresses, key=lambda address: (address.version, int(address)))
    print("Cisco ISE listed multiple NAS addresses for this pilot account.")
    for number, address in enumerate(choices, start=1):
        print(f"  {number}. {address}")
    try:
        selected = {int(number) for number in prompt("Choose the Wi-Fi NAS numbers (comma-separated)").split(",")}
    except ValueError:
        raise ISEError("Enter the numbers of the NAS addresses to use") from None
    if any(not 1 <= number <= len(choices) for number in selected):
        raise ISEError("Choose only NAS numbers shown in the list")
    return {choices[number - 1] for number in selected}


def reviewed_contract(connection, path):
    with connection.client() as client:
        if path.exists():
            contract = load_anc_contract(path)
            connection.check_cisco_version(client, contract.version, contract.patch)
            return None
        version, patch = connection.cisco_version(client)
        nas_ips = discover_pilot_nas(client)
    try:
        return ANCContract(
            version=version,
            patch=patch,
            nas_ips=nas_ips,
            request_format=os.environ.get("ISE_ANC_REQUEST_FORMAT", "operation-additional-data"),
        )
    except ValidationError:
        raise ISEError("Unsupported Cisco ISE build, patch, or ANC request format") from None


def configure():
    config = settings()
    if config.ise_manage_syslog:
        print("Using the existing Cisco ISE setup.")
        return
    if config.accounting_source != "mock" or config.ise_mode != "mock":
        raise ISEError("An accounting integration is already configured. Use a fresh checkout for automated setup.")

    hostname = prompt("ISE HTTPS hostname or origin", config.ise_base_url)
    if not hostname:
        raise ISEError("Enter the HTTPS hostname on the ISE certificate")
    origin = hostname if "://" in hostname else f"https://{hostname}"
    connect_ip = prompt("ISE connection IP (blank for DNS)", config.ise_connect_ip)
    bundle = config.ise_ca_bundle or (str(CA_FILE) if CA_FILE.is_file() else "")
    bundle = bundle or prompt("Trusted ISE PEM file (blank for system trust)")
    ca_source = Path(bundle).expanduser() if bundle else None
    if ca_source is not None and not ca_source.is_file():
        raise ISEError("The trusted ISE PEM file does not exist")

    credentials = Path(config.ise_credentials_file).expanduser()
    supplied_credentials = bool(config.ise_username and config.ise_password)
    save_credentials = not supplied_credentials and not credentials.exists()
    if supplied_credentials:
        username, password = config.ise_username, config.ise_password
    elif save_credentials:
        username, password = prompt_ise_credentials(config.ise_username)
    else:
        username, password = read_ise_credentials(credentials)

    contract_path = Path(config.ise_contract_file or CONTRACT_FILE).expanduser()
    connection = ISEConnection(config.model_copy(update={
        "ise_base_url": origin,
        "ise_connect_ip": connect_ip,
        "ise_ca_bundle": str(ca_source) if ca_source is not None else "",
        "ise_contract_file": str(contract_path),
        "ise_username": username,
        "ise_password": password,
    }))
    contract = reviewed_contract(connection, contract_path)
    local_ip = config.ise_syslog_bind or route_address(origin, connect_ip) or prompt("Local IP for the ISE syslog listener")
    try:
        local_ip = str(ip_address(local_ip))
    except ValueError:
        raise ISEError("Enter a valid local IP address for the ISE syslog listener") from None

    prepare_capture()
    ca_bundle = str(ca_source) if ca_source is not None else ""
    if ca_source is not None and bundle != str(CA_FILE) and not config.ise_ca_bundle:
        if not CA_FILE.exists():
            write_private_file(CA_FILE, ca_source.read_bytes())
        elif ca_source.read_bytes() != CA_FILE.read_bytes():
            raise ISEError(f"A different trusted PEM file already exists at {CA_FILE}")
        ca_bundle = str(CA_FILE)
    if save_credentials:
        write_ise_credentials(credentials, username, password)
    if contract is not None:
        content = contract.model_dump_json(exclude_defaults=True, indent=2) + "\n"
        write_private_file(contract_path, content.encode())
        print(f"Detected Cisco ISE {contract.version} patch {contract.patch}.")
        print(f"RADIUS NAS scope {', '.join(sorted(map(str, contract.nas_ips)))}")
    save_env({
        "ACCOUNTING_SOURCE": CISCO_ISE_ACCOUNTING,
        "ACCOUNTING_FILE": CAPTURE_FILE,
        "ACCOUNTING_POLL_INTERVAL_SECONDS": config.accounting_poll_interval_seconds or 300,
        "ISE_MODE": "mock",
        "ISE_LIVE_ADAPTER": CISCO_ISE_ANC,
        "ISE_BASE_URL": origin,
        "ISE_CONNECT_IP": connect_ip,
        "ISE_CA_BUNDLE": ca_bundle,
        "ISE_CONTRACT_FILE": contract_path,
        "ISE_CREDENTIALS_FILE": credentials,
        "ISE_SYSLOG_BIND": local_ip,
        "ISE_MANAGE_SYSLOG": "true",
    })


def start_collector():
    config = settings()
    if not config.ise_manage_syslog or config.accounting_source != CISCO_ISE_ACCOUNTING:
        return
    if Path(config.accounting_file).resolve() != CAPTURE_FILE.resolve():
        # A retained capture may temporarily be selected during an accounting cutover.
        return
    bind = ip_address(config.ise_syslog_bind)
    if not CAPTURE_FILE.is_file():
        raise ISEError(f"The accounting capture is missing at {CAPTURE_FILE}. Restore it or complete a capture cutover.")
    options = subprocess.check_output(["docker", "info", "--format", "{{json .SecurityOptions}}"], text=True)
    rootless = "name=rootless" in (json.loads(options) or [])
    env = os.environ | {
        "RSYSLOG_UID": "0" if rootless else str(os.getuid()),
        "RSYSLOG_GID": "0" if rootless else str(os.getgid()),
        "ISE_SYSLOG_BIND": f"[{bind}]" if bind.version == 6 else str(bind),
    }
    # Keep each checkout's collector separate from manually managed Compose projects.
    checkout_id = hashlib.sha256(os.fsencode(Path.cwd())).hexdigest()[:12]
    subprocess.run([
        "docker", "compose", "--project-name", f"bandwidth-rsyslog-{checkout_id}",
        "-f", "integrations/rsyslog/compose.yaml", "--profile", "capture", "up", "-d", "--wait", "ise-capture",
    ], env=env, check=True)
    print(f"Cisco ISE accounting target {env['ISE_SYSLOG_BIND']}:5515 (TCP)")


def enable_live():
    config = settings()
    if config.ise_live_adapter != CISCO_ISE_ANC or config.accounting_source != CISCO_ISE_ACCOUNTING:
        raise ISEError("Configure Cisco ISE accounting and ANC before enabling live enforcement")
    if config.ise_mode == "live":
        print("Live ANC enforcement is already configured.")
        return
    username = prompt("Active pilot Wi-Fi username")
    if not username:
        raise ISEError("Enter an active pilot Wi-Fi username for preflight")
    ANCISE(config).preflight(username)
    save_env({"ISE_MODE": "live"})
    print("ISE preflight passed. Start or restart the middleware with make dev.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = {"configure": configure, "start-collector": start_collector, "enable-live": enable_live}
    parser.add_argument("command", choices=commands)
    args = parser.parse_args()
    try:
        commands[args.command]()
    except HTTPStatusError as exc:
        raise SystemExit(f"Cisco ISE version lookup returned HTTP {exc.response.status_code}") from None
    except HTTPError as exc:
        raise SystemExit(f"Could not read the Cisco ISE version ({type(exc).__name__}). Check the address and trusted PEM.") from None
    except (ISEError, OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.CalledProcessError) as exc:
        if isinstance(exc, ISEError):
            raise SystemExit(str(exc)) from None
        raise SystemExit(f"Cisco ISE setup could not complete ({type(exc).__name__}). Check your setup inputs and Docker output.") from None
    except (EOFError, KeyboardInterrupt):
        raise SystemExit("Cisco ISE setup cancelled") from None


if __name__ == "__main__":
    main()
