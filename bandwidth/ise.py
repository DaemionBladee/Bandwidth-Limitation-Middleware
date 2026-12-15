"""Deployment-specific ISE integration. An HTTP acknowledgement is never confirmation."""

import getpass
import json
import ssl
import sys
from ipaddress import ip_address
from pathlib import Path
from typing import Literal, Protocol
from urllib.parse import quote, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from bandwidth.config import CISCO_ISE_ANC, settings, write_private_file
from bandwidth.models import MockISEState

ERS_JSON_HEADERS = {"Accept": "application/json", "Content-Type": "application/json"}


class ISEError(Exception):
    pass


def read_ise_credentials(path):
    try:
        values = json.loads(Path(path).read_text(encoding="utf-8"))
        username, password = values["username"], values["password"]
        if not isinstance(username, str) or not username.strip() or ":" in username:
            raise ValueError("Invalid ISE username")
        if not isinstance(password, str) or not password:
            raise ValueError("Invalid ISE password")
        return username, password
    except FileNotFoundError:
        raise ISEError("Save ISE credentials with ise-credentials or set ISE_USERNAME and ISE_PASSWORD") from None
    except (OSError, ValueError, KeyError, TypeError):
        raise ISEError("Could not read saved ISE credentials") from None


def prompt_ise_credentials(username=None):
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise ISEError("Use an interactive terminal to enter the ISE API credentials")
    username = username or input("ISE API username: ").strip()
    if not username.strip() or ":" in username:
        raise ISEError("Enter a valid ISE API username")
    password = getpass.getpass("ISE API password: ")
    if not password:
        raise ISEError("Enter the ISE API password")
    return username, password


def write_ise_credentials(path, username, password, *, replace=False):
    try:
        content = json.dumps({"username": username, "password": password}) + "\n"
        write_private_file(Path(path), content.encode(), replace=replace)
    except FileExistsError:
        raise ISEError("ISE credentials already exist. Use --replace to update them.") from None
    except OSError:
        raise ISEError("Could not save ISE credentials") from None


class ISEAdapter(Protocol):
    name: str

    def reconcile(self, db, user, desired: dict) -> bool: ...


class MockISE:
    name = "mock"

    def reconcile(self, db, user, desired):
        row = db.get(MockISEState, user.id)
        if not row:
            row = MockISEState(user_id=user.id, applied=desired.copy())
            db.add(row)
        else:
            row.applied = desired.copy()
        db.flush()
        return row.applied == desired


class Operation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    method: Literal["PUT", "POST", "PATCH"]
    path: str
    payload: dict
    success_codes: list[int] = Field(default=[200, 201, 202, 204], min_length=1)


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["NORMAL", "LIMITED"]
    download_kbps: int = Field(gt=0)
    upload_kbps: int = Field(gt=0)
    profile: str = Field(min_length=1)


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = Field(min_length=1)
    version_path: str
    version_field: str
    capabilities_verified: bool
    profile_mapping_verified: bool
    session_confirmation_verified: bool
    profiles: list[Profile] = Field(min_length=2)
    update: Operation
    reauthorize: Operation | None
    reauthorization_required: bool
    confirmation_path: str
    confirmation_profile_field: str
    confirmation_username_field: str
    confirmation_session_field: str
    confirmation_active_field: str

    @model_validator(mode="after")
    def verified(self):
        if not all(
            (self.capabilities_verified, self.profile_mapping_verified, self.session_confirmation_verified)
        ):
            raise ValueError(
                "ISE deployment capabilities, speed mapping, and session confirmation must be verified"
            )
        if self.reauthorization_required and not self.reauthorize:
            raise ValueError("This deployment requires a reauthorization operation")
        if "{" in self.version_path or "}" in self.version_path:
            raise ValueError("The ISE version path must be static")
        paths = [self.version_path, self.update.path, self.confirmation_path]
        if self.reauthorize:
            paths.append(self.reauthorize.path)
        for path in paths:
            if (
                not path.startswith("/")
                or path.startswith("//")
                or ".." in path
                or "\\" in path
                or "#" in path
            ):
                raise ValueError("ISE paths must be absolute appliance-relative paths")
            placeholders = {part.split("}")[0] for part in path.split("{")[1:]}
            if placeholders - {"username"}:
                raise ValueError("Only {username} is supported in paths")
        mappings = {(p.mode, p.download_kbps, p.upload_kbps) for p in self.profiles}
        if len(mappings) != len(self.profiles):
            raise ValueError("Duplicate speed/profile mapping")
        if {profile.mode for profile in self.profiles} != {"NORMAL", "LIMITED"}:
            raise ValueError("The ISE contract must map both NORMAL and LIMITED profiles")
        return self


def field(data, dotted):
    for key in dotted.split("."):
        data = data[key]
    return data


def render(value, bindings):
    if isinstance(value, str):
        if value in {"{" + key + "}" for key in bindings}:
            return bindings[value[1:-1]]
        return value.format_map(bindings)
    if isinstance(value, list):
        return [render(item, bindings) for item in value]
    if isinstance(value, dict):
        return {key: render(item, bindings) for key, item in value.items()}
    return value


class ISEAddressTransport(httpx.HTTPTransport):
    def __init__(self, base_url: str, address: str, tls: ssl.SSLContext):
        super().__init__(verify=tls)
        self.origin = httpx.URL(base_url).copy_with(raw_path=b"/")
        self.address = address

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.copy_with(raw_path=b"/") != self.origin:
            raise ISEError("ISE requests must use the configured appliance origin")
        # Dial the IP while retaining the original Host header and TLS hostname.
        return super().handle_request(httpx.Request(
            request.method,
            request.url.copy_with(host=self.address),
            headers=request.headers,
            stream=request.stream,
            extensions={**request.extensions, "sni_hostname": request.url.raw_host.decode("ascii")},
        ))


class ISEConnection:
    def __init__(self, config=None, transport=None):
        self.config = config or settings()
        cfg = self.config
        parsed = urlsplit(cfg.ise_base_url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
        ):
            raise ISEError("ISE_BASE_URL must be an HTTPS appliance origin without credentials or path")
        try:
            self.connect_ip = str(ip_address(cfg.ise_connect_ip)) if cfg.ise_connect_ip else None
        except ValueError:
            raise ISEError("ISE_CONNECT_IP must be an IPv4 or IPv6 address") from None
        if not cfg.ise_contract_file:
            raise ISEError("Configure ISE_CONTRACT_FILE for Cisco ISE")
        self.auth = (
            (cfg.ise_username, cfg.ise_password)
            if cfg.ise_username and cfg.ise_password
            else read_ise_credentials(cfg.ise_credentials_file)
        )
        try:
            self.tls = ssl.create_default_context(cafile=cfg.ise_ca_bundle or None)
        except (OSError, ValueError) as exc:
            raise ISEError("Invalid ISE contract or trusted CA configuration") from exc
        self.transport = transport

    def client(self):
        transport = self.transport
        if transport is None and self.connect_ip:
            transport = ISEAddressTransport(self.config.ise_base_url, self.connect_ip, self.tls)
        return httpx.Client(
            base_url=self.config.ise_base_url,
            auth=self.auth,
            verify=self.tls,
            timeout=self.config.ise_timeout_seconds,
            follow_redirects=False,
            transport=transport,
        )

    def cisco_version(self, client):
        response = client.get("/ers/config/op/systemconfig/iseversion", headers=ERS_JSON_HEADERS)
        response.raise_for_status()
        result = response.json()["OperationResult"]["resultValue"]
        values = {row["name"].strip().casefold(): str(row["value"]).strip() for row in result}
        return values.get("version"), values.get("patch information")

    def check_cisco_version(self, client, version, patch):
        if self.cisco_version(client) != (version, str(patch)):
            raise ISEError("Cisco ISE version or patch differs from the deployment contract")


class LiveISE(ISEConnection):
    name = "live"

    def __init__(self, config=None, transport=None):
        super().__init__(config, transport)
        try:
            self.contract = Contract.model_validate_json(Path(self.config.ise_contract_file).read_text())
        except (OSError, ValueError) as exc:
            raise ISEError("Invalid ISE contract or trusted CA configuration") from exc

    def check_version(self, client):
        response = client.get(self.contract.version_path)
        response.raise_for_status()
        if str(field(response.json(), self.contract.version_field)) != self.contract.version:
            raise ISEError("ISE version differs from the reviewed deployment contract")

    def session_profile(self, client, username):
        contract = self.contract
        path = contract.confirmation_path.format(username=quote(username, safe=""))
        response = client.get(path)
        response.raise_for_status()
        data = response.json()
        active = field(data, contract.confirmation_active_field)
        if type(active) is not bool:
            raise ISEError("ISE active-session readback must provide a boolean active status")
        if not active:
            return None
        if field(data, contract.confirmation_username_field) != username:
            raise ISEError("ISE active-session readback returned a different identity")
        session = field(data, contract.confirmation_session_field)
        profile = field(data, contract.confirmation_profile_field)
        if not isinstance(session, str) or not session.strip() or not isinstance(profile, str) or not profile.strip():
            raise ISEError("ISE active-session readback requires a session ID and profile name")
        return profile

    def preflight(self, username):
        """Verify version and an active pilot session using only GET requests."""
        try:
            with self.client() as client:
                self.check_version(client)
                profile = self.session_profile(client, username)
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
            raise ISEError(f"ISE preflight request or readback failed ({type(exc).__name__})") from exc
        if not profile:
            raise ISEError("ISE preflight requires an active session with an ID and a profile")
        if profile not in {mapping.profile for mapping in self.contract.profiles}:
            raise ISEError("The active ISE profile does not occur in the deployment contract")

    def reconcile(self, db, user, desired):
        contract = self.contract
        if desired.get("download_kbps") is None or desired.get("upload_kbps") is None:
            raise ISEError("The generic ISE adapter requires Normal and Limited rates in the quota plan")
        profile = next(
            (
                p.profile
                for p in contract.profiles
                if (p.mode, p.download_kbps, p.upload_kbps)
                == (desired["mode"], desired["download_kbps"], desired["upload_kbps"])
            ),
            None,
        )
        if not profile:
            raise ISEError("No verified ISE profile maps to the requested speeds and mode")
        bindings = {"username": user.username, "profile": profile, **desired}
        path_bindings = {"username": quote(user.username, safe="")}
        try:
            operations = [
                (op, op.path.format_map(path_bindings), render(op.payload, bindings))
                for op in (contract.update, contract.reauthorize)
                if op is not None
            ]
            with self.client() as client:
                self.check_version(client)
                if self.session_profile(client, user.username) == profile:
                    return True
                for operation, path, payload in operations:
                    response = client.request(operation.method, path, json=payload)
                    if response.status_code not in operation.success_codes:
                        raise ISEError(f"ISE {operation.method} rejected with HTTP {response.status_code}")
                # Success means an active session reports the expected profile. A 202
                # response alone leaves enforcement pending and triggers a bounded retry.
                return self.session_profile(client, user.username) == profile
        except ISEError:
            raise
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
            # Do not persist response bodies, headers, URLs or credentials in errors.
            raise ISEError(f"ISE request or readback failed ({type(exc).__name__})") from exc


def live_ise_adapter():
    adapter = settings().ise_live_adapter
    if adapter == "contract":
        return LiveISE()
    if adapter == CISCO_ISE_ANC:
        from bandwidth.ise_anc import ANCISE

        return ANCISE()
    raise ISEError("ISE_LIVE_ADAPTER must be contract or cisco-ise-anc")


def ise_adapter():
    mode = settings().ise_mode
    if mode == "mock":
        return MockISE()
    if mode == "live":
        return live_ise_adapter()
    raise ISEError("ISE_MODE must be mock or live")
