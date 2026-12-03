"""Apply quota decisions through one Cisco ISE authorization condition."""

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import quote
from uuid import UUID
from xml.etree import ElementTree as ET

import httpx
from pydantic import BaseModel, ConfigDict, Field, IPvAnyAddress, model_validator
from sqlalchemy import func, select

from bandwidth.config import CISCO_ISE_SHARED
from bandwidth.ise import ISEConnection, ISEError, Profile
from bandwidth.ise_accounting import station_mac
from bandwidth.schemas import UserCreate

MNT = "/admin/API/mnt"
VERSION_PATH = "/ers/config/op/systemconfig/iseversion"
CONDITION_PATH = "/api/v1/policy/network-access/condition"
XML = {"Accept": "application/xml", "Cache-Control": "no-cache"}
NO_MATCH_USERNAME = "__mw_quota_no_match__"


class SharedContract(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = Field(pattern=r"^3\.4\.\d+\.\d+$")
    patch: int = Field(ge=0)
    condition_id: UUID
    condition_name: str = Field(min_length=1, max_length=120)
    nas_ips: set[IPvAnyAddress] = Field(min_length=1)
    profiles: list[Profile] = Field(min_length=2, max_length=2)

    @model_validator(mode="after")
    def validate_profiles(self):
        if (
            {profile.mode for profile in self.profiles} != {"NORMAL", "LIMITED"}
            or len({profile.profile for profile in self.profiles}) != 2
            or any("," in profile.profile or profile.profile.strip() != profile.profile for profile in self.profiles)
        ):
            raise ValueError("Provide distinct NORMAL and LIMITED authorization profile names")
        return self


@dataclass(frozen=True)
class Session:
    server: str
    mac: str
    nas: IPvAnyAddress
    audit_id: str


def xml_root(response, tag):
    response.raise_for_status()
    body = response.content.decode("utf-8-sig")
    if re.search(r"<!DOCTYPE|<!ENTITY", body, flags=re.IGNORECASE):
        raise ISEError("Unexpected declarations in Cisco ISE Monitoring XML")
    root = ET.fromstring(body)
    for item in root.iter():
        item.tag = item.tag.rsplit("}", 1)[-1]
    if root.tag != tag:
        raise ISEError("Unexpected Cisco ISE Monitoring XML response")
    return root


def username_condition(username, operator="equals"):
    return {
        "conditionType": "ConditionAttributes",
        "isNegate": False,
        "dictionaryName": "Network Access",
        "attributeName": "UserName",
        "operator": operator,
        "attributeValue": username,
    }


def no_match_condition():
    # An OR block with no limited users must still have a valid child that can never match.
    return {
        "conditionType": "ConditionAndBlock",
        "isNegate": False,
        "children": [username_condition(NO_MATCH_USERNAME), username_condition(NO_MATCH_USERNAME, "notEquals")],
    }


def matches_fields(value, required):
    if not isinstance(value, dict):
        return False
    return all(
        value.get(key, False if key == "isNegate" else None) == expected
        for key, expected in required.items()
    )


def condition_members(condition):
    if not matches_fields(condition, {"conditionType": "LibraryConditionOrBlock", "isNegate": False}):
        raise ISEError("The shared ISE condition must be a non-negated library OR block")

    members = set()
    marker_count = 0
    for child in condition["children"]:
        if matches_fields(child, {"conditionType": "ConditionAndBlock", "isNegate": False}):
            parts = child.get("children", [])
            expected = no_match_condition()["children"]
            if len(parts) == 2 and all(any(matches_fields(part, fields) for part in parts) for fields in expected):
                marker_count += 1
                continue
        elif isinstance(child, dict):
            username = child.get("attributeValue")
            if isinstance(username, str) and matches_fields(child, username_condition(username)):
                members.add(UserCreate(username=username).username)
                continue
        raise ISEError("The shared ISE condition contains an unexpected matcher")
    if marker_count != 1:
        raise ISEError("The shared ISE condition needs its never-match child")
    return members


def nas_addresses(row):
    return {
        ip_address(text)
        for field in ("nas_ip_address", "nas_ipv6_address")
        if (text := row.findtext(field, "").strip())
    }


class SharedISE(ISEConnection):
    name = CISCO_ISE_SHARED

    def __init__(self, config=None, transport=None):
        super().__init__(config, transport)
        try:
            self.contract = SharedContract.model_validate_json(Path(self.config.ise_contract_file).read_text())
        except (OSError, ValueError) as exc:
            raise ISEError("Invalid Cisco ISE shared quota contract") from exc
        self.profiles = {profile.mode: profile for profile in self.contract.profiles}

    def check_version(self, client):
        response = client.get(VERSION_PATH)
        response.raise_for_status()
        result = response.json()["OperationResult"]["resultValue"]
        values = {row["name"].strip().casefold(): str(row["value"]).strip() for row in result}
        if values.get("version") != self.contract.version or values.get("patch information") != str(
            self.contract.patch
        ):
            raise ISEError("Cisco ISE version or patch differs from the shared quota contract")

    def read_condition(self, client):
        response = client.get(f"{CONDITION_PATH}/{self.contract.condition_id}")
        response.raise_for_status()
        body = response.json()
        condition = body.get("response", body)
        if UUID(condition["id"]) != self.contract.condition_id or condition["name"] != self.contract.condition_name:
            raise ISEError("Cisco ISE returned a different authorization condition")
        return condition, condition_members(condition)

    def update_membership(self, db, client, username, limited):
        lock_id = int.from_bytes(self.contract.condition_id.bytes[:8], "big", signed=True)
        # Worker processes share this lock through their database. Keep it until the
        # transaction completes so two users cannot overwrite each other's changes.
        db.execute(select(func.pg_advisory_xact_lock(lock_id)))
        condition, members = self.read_condition(client)
        if (username in members) == limited:
            return
        target = members | {username} if limited else members - {username}
        update = {
            key: condition[key] for key in ("id", "name", "conditionType", "description") if key in condition
        }
        update["isNegate"] = False
        update["children"] = [no_match_condition(), *(username_condition(name) for name in sorted(target))]
        response = client.put(f"{CONDITION_PATH}/{self.contract.condition_id}", json=update)
        response.raise_for_status()
        if self.read_condition(client)[1] != target:
            raise ISEError("Cisco ISE did not confirm the shared quota condition update")

    def sessions(self, client, username):
        root = xml_root(client.get(f"{MNT}/Session/ActiveList", headers=XML), "activeList")
        rows = root.findall("activeSession")
        count = root.get("noOfActiveSession")
        if count is not None and int(count) != len(rows):
            raise ISEError("Cisco ISE ActiveList returned an incomplete session list")
        targets = Counter(
            (
                row.findtext("server", "").strip().rstrip(".").casefold(),
                station_mac(row.findtext("calling_station_id", "")),
            )
            for row in rows
        )
        sessions = []
        for row in rows:
            if row.findtext("user_name") != username:
                continue
            # Only touch sessions whose NAS is covered by the configured Limited rule.
            scoped = nas_addresses(row) & self.contract.nas_ips
            if not scoped:
                continue
            server = row.findtext("server", "").strip().rstrip(".")
            mac = station_mac(row.findtext("calling_station_id", ""))
            audit_id = row.findtext("audit_session_id", "").strip()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", server) or not mac or not audit_id:
                raise ISEError("Cisco ISE active session is missing its PSN, MAC, or audit session ID")
            if targets[server.casefold(), mac] != 1 or len(scoped) != 1:
                raise ISEError("Cisco ISE returned an ambiguous reauthentication target")
            sessions.append(Session(server, mac.upper(), scoped.pop(), audit_id))
        return sessions

    def session_profile(self, client, username, session):
        path = f"{MNT}/AuthStatus/MACAddress/{quote(session.mac, safe='')}/3600/20/All"
        root = xml_root(client.get(path, headers=XML), "authStatusOutputList")
        matches = []
        for row in root.iter("authStatusElements"):
            if (
                row.findtext("user_name") != username
                or row.findtext("audit_session_id", "").strip() != session.audit_id
                or station_mac(row.findtext("calling_station_id", "")) != session.mac.lower()
                or row.findtext("acs_server", "").strip().rstrip(".").casefold() != session.server.casefold()
                or session.nas not in nas_addresses(row)
            ):
                continue
            timestamp = datetime.fromisoformat(row.findtext("acs_timestamp", ""))
            if timestamp.utcoffset() is None:
                raise ISEError("Cisco ISE authentication readback has no time zone")
            profiles = set()
            if row.findtext("passed", "").lower() == "true" and row.findtext("failed", "").lower() != "true":
                for value in row.findall("selected_azn_profiles"):
                    profiles.update(name.strip() for name in (value.text or "").split(",") if name.strip())
            matches.append((timestamp, profiles))
        if not matches:
            return set()
        latest, profiles = max(matches, key=lambda match: match[0])
        return profiles if all(stamp != latest or names == profiles for stamp, names in matches) else set()

    def confirmed(self, client, username, session, limited):
        names = self.session_profile(client, username, session)
        limited_name = self.profiles["LIMITED"].profile
        if limited:
            return limited_name in names
        return self.profiles["NORMAL"].profile in names and limited_name not in names

    def preflight(self, username):
        try:
            with self.client() as client:
                self.check_version(client)
                _, members = self.read_condition(client)
                sessions = self.sessions(client, username)
                if not sessions or not all(
                    self.confirmed(client, username, session, username in members) for session in sessions
                ):
                    raise ISEError("ISE preflight requires a matching AuthStatus profile for every active pilot session")
        except (httpx.HTTPError, ET.ParseError, KeyError, ValueError, TypeError, AttributeError) as exc:
            raise ISEError(f"Cisco ISE shared quota preflight failed ({type(exc).__name__})") from None

    def reconcile(self, db, user, desired):
        profile = self.profiles[desired["mode"]]
        if (desired["download_kbps"], desired["upload_kbps"]) != (profile.download_kbps, profile.upload_kbps):
            raise ISEError("The requested rates differ from the configured Cisco ISE profile")
        username = UserCreate(username=user.username).username
        limited = profile.mode == "LIMITED"
        try:
            with self.client() as client:
                self.check_version(client)
                self.update_membership(db, client, username, limited)
                sessions = self.sessions(client, username)
                awaiting = [session for session in sessions if not self.confirmed(client, username, session, limited)]
                if not awaiting:
                    return bool(sessions)
                acknowledged = True
                for session in awaiting:
                    server, mac = quote(session.server, safe=""), quote(session.mac, safe="")
                    try:
                        response = client.get(f"{MNT}/CoA/Reauth/{server}/{mac}/2", headers=XML)
                        result = xml_root(response, "remoteCoA")
                        accepted = (
                            result.get("requestType") == "reauth"
                            and result.findtext("results", "").strip().lower() == "true"
                        )
                        acknowledged = acknowledged and accepted
                    except (httpx.HTTPError, ET.ParseError, ISEError, ValueError):
                        acknowledged = False
                if not acknowledged:
                    raise ISEError("Cisco ISE reported a failed session reauthentication")
                current = self.sessions(client, username)
                return bool(current) and all(self.confirmed(client, username, session, limited) for session in current)
        except httpx.HTTPStatusError as exc:
            raise ISEError(f"Cisco ISE shared quota request returned HTTP {exc.response.status_code}") from None
        except (httpx.HTTPError, ET.ParseError, KeyError, ValueError, TypeError, AttributeError) as exc:
            raise ISEError(f"Cisco ISE shared quota request failed ({type(exc).__name__})") from None
