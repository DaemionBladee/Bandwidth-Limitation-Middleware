"""Reconcile per-device Cisco ISE ANC assignments for a shared subscriber quota."""

from collections import defaultdict
from datetime import timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlsplit
from xml.etree.ElementTree import ParseError

import httpx
from pydantic import BaseModel, ConfigDict, Field, IPvAnyAddress, model_validator
from sqlalchemy import func, select

from bandwidth.config import CISCO_ISE_ANC, settings
from bandwidth.db import transaction, utcnow
from bandwidth.ise import ERS_JSON_HEADERS, ISEConnection, ISEError
from bandwidth.ise_accounting import station_mac
from bandwidth.ise_mnt import active_rows, nas_addresses
from bandwidth.models import (
    ANCManagedEndpoint,
    EnforcementState,
    ISEEndpointSession,
    User,
)
from bandwidth.queue import enqueue_enforcement
from bandwidth.schemas import ANCPolicyName

ENDPOINTS = "/ers/config/ancendpoint"
POLICY_INVENTORY = "/ers/config/ancpolicy"
POLICIES = f"{POLICY_INVENTORY}/name"
REAUTH_ACTIONS = {"REAUTHENTICATE", "QUARANTINE"}
READ_ERRORS = (httpx.HTTPError, ParseError, KeyError, ValueError, TypeError, AttributeError)


class ANCRate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    download_kbps: int = Field(gt=0)
    upload_kbps: int = Field(gt=0)
    policy_name: ANCPolicyName


class ANCContract(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = Field(pattern=r"^3\.4\.\d+\.\d+$")
    patch: int = Field(ge=0)
    nas_ips: set[IPvAnyAddress] = Field(min_length=1)
    request_format: Literal["operation-additional-data", "ers-anc-endpoint"]
    policy_name: ANCPolicyName | None = None
    limited_rates: list[ANCRate] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_mappings(self):
        rates = {(r.download_kbps, r.upload_kbps) for r in self.limited_rates}
        names = {r.policy_name for r in self.limited_rates}
        if len(rates) != len(self.limited_rates) or len(names) != len(self.limited_rates):
            raise ValueError("Each ANC policy must map to one unique Limited rate pair")
        return self


def usable_nas(address):
    if address.version == 6 and (address.scope_id or address.ipv4_mapped):
        return False
    return not (
        address.is_unspecified
        or address.is_multicast
        or address.is_loopback
        or str(address) == "255.255.255.255"
    )


def load_anc_contract(path):
    try:
        return ANCContract.model_validate_json(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise ISEError("Invalid Cisco ISE ANC quota contract. Check ISE_CONTRACT_FILE.") from exc


def mac_address(value):
    mac = station_mac(value or "")
    return mac.upper() if mac else None


def anc_resource_id(row):
    resource_id = row["id"]
    if (
        not isinstance(resource_id, str)
        or not resource_id.strip()
        or resource_id in (".", "..")
        or any(char in "/\\" or ord(char) < 32 or ord(char) == 127 for char in resource_id)
    ):
        raise ISEError("Cisco ISE returned an invalid ANC resource ID")
    return resource_id


def ers_resources(client, path):
    seen = set()
    page = 1
    while True:
        response = client.get(path, params={"page": page, "size": 100}, headers=ERS_JSON_HEADERS)
        response.raise_for_status()
        result = response.json()["SearchResult"]
        rows = result.get("resources") or []
        for row in rows:
            resource_id = anc_resource_id(row)
            if resource_id in seen:
                raise ISEError("Cisco ISE returned duplicate entries in the ANC inventory")
            seen.add(resource_id)
            yield row
        if not result.get("nextPage"):
            if len(seen) != int(result["total"]):
                raise ISEError("Cisco ISE returned an incomplete ANC inventory")
            return
        if not rows:
            raise ISEError("Cisco ISE returned an empty ANC inventory page")
        page += 1


def appliance_key(config):
    url = urlsplit(config.ise_base_url)
    return f"{url.hostname}:{url.port or 443}"


def queue_anc_reports(db, now, records):
    """Wake quota jobs for newly seen devices and devices changing accounts."""
    config = settings()
    cutoff = now - timedelta(minutes=config.ise_endpoint_timeout_minutes)
    reports = [
        (record, mac_address(record.session_details.mac))
        for record in records
        if record.observed_at > cutoff and record.session_details.status in ("Start", "Interim-Update")
    ]
    reports = [(record, mac) for record, mac in reports if mac]
    if not reports:
        return
    previous_owners = dict(db.execute(
        select(ANCManagedEndpoint.mac, ANCManagedEndpoint.username).where(
            ANCManagedEndpoint.origin == appliance_key(config),
            ANCManagedEndpoint.mac.in_({mac for _, mac in reports}),
        )
    ).tuples().all())
    pending, moved = defaultdict(list), {}
    for record, mac in reports:
        previous = previous_owners.get(mac)
        if previous == record.username:
            continue
        pending[record.username].append(record)
        if previous:
            moved[previous] = record.record_id
    for user, state in db.execute(
        select(User, EnforcementState)
        .join(EnforcementState, EnforcementState.user_id == User.id)
        .where(User.username.in_(pending.keys() | moved.keys()), EnforcementState.adapter == CISCO_ISE_ANC)
    ):
        pending_reports = pending.get(user.username, []) if state.desired["mode"] == "LIMITED" else []
        event_id = moved.get(user.username)
        if not event_id and pending_reports:
            event_id = pending_reports[-1].record_id
        if event_id:
            enqueue_enforcement(
                db,
                user.id,
                state.generation,
                key=f"anc-session:{user.id}:{state.generation}:{event_id}",
                reported_sessions=sorted({record.session_id for record in pending_reports}),
            )


class ANCISE(ISEConnection):
    name = CISCO_ISE_ANC

    def __init__(self, config=None, transport=None):
        super().__init__(config, transport)
        self.contract = load_anc_contract(self.config.ise_contract_file)
        self.origin = appliance_key(self.config)
        self.rates = {(r.download_kbps, r.upload_kbps): r.policy_name for r in self.contract.limited_rates}

    def policy_action(self, client, name):
        response = client.get(f"{POLICIES}/{quote(name, safe='')}", headers=ERS_JSON_HEADERS)
        response.raise_for_status()
        body = response.json()
        policy = body.get("ANCPolicy", body.get("ErsAncPolicy"))
        actions = policy["actions"]
        if policy["name"] != name or not isinstance(actions, list):
            raise ISEError("Cisco ISE returned an invalid ANC policy response")
        return actions[0] if len(actions) == 1 and actions[0] in REAUTH_ACTIONS else None

    def check_policy(self, client, name):
        if not self.policy_action(client, name):
            raise ISEError("The mapped ANC policy must exist and use REAUTHENTICATE or QUARANTINE as its only action")

    def policy_catalog(self, client):
        policies = {}
        for row in ers_resources(client, POLICY_INVENTORY):
            name = row["name"]
            if not isinstance(name, str) or not name.strip() or name in policies:
                raise ISEError("Cisco ISE returned an invalid or duplicate ANC policy name")
            policies[name] = self.policy_action(client, name)
        return [
            {"name": name, "action": action}
            for name, action in sorted(policies.items(), key=lambda pair: pair[0].casefold())
            if action
        ]

    def enrolled_devices(self, client, username):
        owners = defaultdict(set)
        active = set()
        for row in active_rows(client):
            mac = mac_address(row.findtext("calling_station_id"))
            identity = row.findtext("user_name", "")
            if mac:
                owners[mac].add(identity)
            if identity == username and nas_addresses(row) & self.contract.nas_ips:
                if not mac:
                    raise ISEError("An active Cisco ISE session has no valid device MAC")
                active.add(mac)
        return active, owners

    def assignments(self, client):
        """Read the ERS ANC inventory, including deployments that paginate the result."""
        assigned = {}
        for row in ers_resources(client, ENDPOINTS):
            if "macAddress" not in row or "policyName" not in row:
                endpoint_id = anc_resource_id(row)
                detail = client.get(f"{ENDPOINTS}/{quote(endpoint_id, safe='')}", headers=ERS_JSON_HEADERS)
                detail.raise_for_status()
                body = detail.json()
                row = body.get("ANCEndpoint", body.get("ErsAncEndpoint"))
                if anc_resource_id(row) != endpoint_id:
                    raise ISEError("Cisco ISE returned a different ANC endpoint")
            mac = mac_address(row["macAddress"])
            policy = row["policyName"]
            if not mac or not isinstance(policy, str) or not policy or mac in assigned:
                raise ISEError("Cisco ISE returned an ambiguous ANC assignment")
            assigned[mac] = policy
        return assigned

    def change(self, client, action, mac, policy):
        values = {"macAddress": mac, "policyName": policy}
        if self.contract.request_format == "operation-additional-data":
            payload = {
                "OperationAdditionalData": {
                    "additionalData": [{"name": key, "value": value} for key, value in values.items()]
                }
            }
        else:
            payload = {"ErsAncEndpoint": values}
        try:
            response = client.put(f"{ENDPOINTS}/{action}", headers=ERS_JSON_HEADERS, json=payload)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            return f"Cisco ISE ANC {action} returned HTTP {exc.response.status_code}"
        except httpx.HTTPError as exc:
            return f"Cisco ISE ANC {action} failed ({type(exc).__name__})"
        return None

    def reserve(self, mac, username, policy):
        # Commit ownership before the remote write. A failed HTTP response or worker
        # restart can then still reconcile or clear an assignment that ISE applied.
        with transaction() as receipt_db:
            receipt_db.add(ANCManagedEndpoint(
                origin=self.origin, mac=mac, username=username, policy_name=policy
            ))

    def preflight(self, username=None):
        if not all(map(usable_nas, self.contract.nas_ips)):
            raise ISEError("ISE preflight requires valid Wi-Fi NAS addresses in the ANC contract")
        stage = "reading the ERS version"
        try:
            with self.client() as client:
                self.check_cisco_version(client, self.contract.version, self.contract.patch)
                stage = "reading ANC policies"
                policies = {self.contract.policy_name} if self.contract.policy_name else set(self.rates.values())
                for policy in sorted(policies):
                    self.check_policy(client, policy)
                if not policies and not self.policy_catalog(client):
                    raise ISEError("ISE preflight found no compatible ANC policies")
                stage = "reading MnT active sessions"
                active = set()
                if username is None:
                    active_rows(client)
                else:
                    active, owners = self.enrolled_devices(client, username)
                    if not active:
                        raise ISEError("ISE preflight requires an active pilot device on a configured NAS")
                    if any(owners[mac] != {username} for mac in active):
                        raise ISEError("ISE preflight found a pilot MAC shared by different usernames")
                stage = "reading ANC endpoint assignments"
                assigned = self.assignments(client)
                if active & assigned.keys():
                    raise ISEError("Clear existing ANC assignments from pilot devices before starting the pilot")
        except httpx.HTTPStatusError as exc:
            raise ISEError(f"Cisco ISE ANC preflight returned HTTP {exc.response.status_code} while {stage}") from None
        except READ_ERRORS as exc:
            raise ISEError(f"Cisco ISE ANC preflight failed while {stage} ({type(exc).__name__})") from None

    def reconcile(self, db, user, desired, *, reported_sessions=()):
        policy = None
        if desired["mode"] == "LIMITED":
            policy = desired.get("anc_policy_name") or self.contract.policy_name
            if not policy:
                # Older installations can keep their mappings until they select policy names.
                policy = self.rates.get((desired.get("download_kbps"), desired.get("upload_kbps")))
                if not policy and desired.get("download_kbps") is None and len(self.rates) == 1:
                    policy = next(iter(self.rates.values()))
            if not policy:
                raise ISEError("Select an ANC policy for the quota plan or set a default in the ANC contract")

        # Serialize ownership and ANC changes for this appliance across worker processes.
        db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"anc:{self.origin}", 0))))
        owned = {
            row.mac: row
            for row in db.scalars(select(ANCManagedEndpoint).where(
                ANCManagedEndpoint.origin == self.origin,
                ANCManagedEndpoint.username == user.username,
            ))
        }
        if not owned and not policy:
            return True
        reported_macs = set()
        if policy and reported_sessions:
            # A Stop or an expired accounting session no longer needs an ANC assignment.
            cutoff = utcnow() - timedelta(minutes=self.config.ise_endpoint_timeout_minutes)
            session = ISEEndpointSession
            macs = db.scalars(
                select(session.session_details["mac"].as_string()).where(
                    session.username == user.username,
                    session.session_id.in_(reported_sessions),
                    session.observed_at > cutoff,
                    session.session_details["status"].as_string() != "Stop",
                )
            )
            reported_macs = {mac for value in macs if (mac := mac_address(value))}
        try:
            with self.client() as client:
                self.check_cisco_version(client, self.contract.version, self.contract.patch)
                return self.reconcile_devices(db, client, user.username, policy, owned, reported_macs)
        except httpx.HTTPStatusError as exc:
            raise ISEError(f"Cisco ISE ANC read returned HTTP {exc.response.status_code}") from None
        except READ_ERRORS as exc:
            raise ISEError(f"Cisco ISE ANC read failed ({type(exc).__name__})") from None

    def reconcile_devices(self, db, client, username, policy, owned, reported_macs):
        active, owners = self.enrolled_devices(client, username) if policy else (set(), {})
        moved = {mac for mac in active | owned.keys() if owners.get(mac, set()) - {username}}
        retire = {mac: row for mac, row in owned.items() if row.policy_name != policy or mac in moved}
        targets = (active | owned.keys()) - moved if policy else set()
        if not targets and not retire:
            if active & moved:
                raise ISEError("An active device MAC belongs to more than one ISE username")
            return False
        current = self.assignments(client)
        conflicts, write_errors = [], []
        changed = False

        for mac, row in sorted(retire.items()):
            if current.get(mac) == row.policy_name:
                changed = True
                if error := self.change(client, "clear", mac, row.policy_name):
                    write_errors.append((mac, row.policy_name, False, error))

        # A policy change clears the old assignment before a retry applies the new one.
        to_apply = targets - retire.keys()
        if any(mac not in current for mac in to_apply):
            self.check_policy(client, policy)
        for mac in sorted(to_apply):
            if mac in current:
                if mac not in owned or current[mac] != policy:
                    conflicts.append("An active device already has an ANC policy managed outside this quota")
                continue
            if mac not in owned:
                if db.get(ANCManagedEndpoint, (self.origin, mac)):
                    conflicts.append("An active device is still tracked under another quota account")
                    continue
                self.reserve(mac, username, policy)
            changed = True
            if error := self.change(client, "apply", mac, policy):
                write_errors.append((mac, policy, True, error))

        verified = self.assignments(client) if changed else current
        for mac, row in retire.items():
            if verified.get(mac) != row.policy_name:
                db.delete(row)
        if conflicts:
            raise ISEError(conflicts[0])
        for mac, name, expected_present, error in write_errors:
            if (verified.get(mac) == name) != expected_present:
                raise ISEError(error)
        if active & moved:
            raise ISEError("An active device MAC belongs to more than one ISE username")
        if reported_macs - active:
            raise ISEError("A recently reported device is awaiting Cisco ISE ActiveList on a configured NAS")
        # A replacement policy still needs a confirmed assignment owned by this quota.
        if targets & retire.keys():
            return False
        if any(verified.get(mac) == row.policy_name for mac, row in retire.items()):
            return False
        return not policy or bool(targets) and all(verified.get(mac) == policy for mac in targets)
