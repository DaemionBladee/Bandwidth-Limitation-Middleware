"""One-device Cisco ISE 3.4 pilot using ERS endpoint groups and MnT CoA."""

from ipaddress import IPv4Address, IPv6Address, ip_address
from pathlib import Path
from typing import Literal
from urllib.parse import quote
from uuid import UUID
from xml.etree import ElementTree

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from bandwidth.ise import ISEConnection, ISEError, Profile
from bandwidth.ise_accounting import station_mac

VERSION_PATH = "/ers/config/op/systemconfig/iseversion"
MNT = "/admin/API/mnt"
JSON = {"Accept": "application/json"}
MNT_HEADERS = {"Accept": "application/xml, application/json", "Cache-Control": "no-cache"}


class EndpointProfile(Profile):
    group_id: UUID


class PilotContract(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = Field(pattern=r"^3\.4\.\d+\.\d+$")
    patch: int = Field(ge=0)
    username: str = Field(min_length=1, max_length=200, pattern=r"^\S+$")
    mac: str
    nas_ip: IPv4Address | IPv6Address
    endpoint_id: UUID
    psn_name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.-]*$", max_length=253)
    reauth_type: str = Field(pattern=r"^\d{1,3}$")
    profiles: list[EndpointProfile] = Field(min_length=2, max_length=2)

    @field_validator("mac")
    @classmethod
    def normalize_mac(cls, value):
        normalized = station_mac(value)
        if not normalized:
            raise ValueError("The pilot requires a valid client MAC")
        return normalized

    @model_validator(mode="after")
    def distinct_profiles(self):
        if (
            {profile.mode for profile in self.profiles} != {"NORMAL", "LIMITED"}
            or len({profile.group_id for profile in self.profiles}) != 2
            or len({profile.profile for profile in self.profiles}) != 2
            or any(not profile.profile.strip() or "," in profile.profile for profile in self.profiles)
        ):
            raise ValueError("NORMAL and LIMITED require distinct endpoint groups and authorization profiles")
        return self


def xml_fields(element):
    if not len(element):
        return (element.text or "").strip()
    values = {}
    for child in element:
        name = child.tag.rsplit("}", 1)[-1]
        value = xml_fields(child)
        if name not in values:
            values[name] = value
        elif isinstance(values[name], list):
            values[name].append(value)
        else:
            values[name] = [values[name], value]
    return values


def mnt_object(response, wrapper):
    response.raise_for_status()
    body = response.content.decode("utf-8-sig").strip()
    if body.startswith("<"):
        if "<!DOCTYPE" in body or "<!ENTITY" in body:
            raise ISEError("Unexpected XML declarations in Cisco ISE response")
        element = ElementTree.fromstring(body)
        if element.tag.rsplit("}", 1)[-1] != wrapper:
            raise ISEError("Unexpected Cisco ISE Monitoring response")
        data = xml_fields(element)
    else:
        data = response.json()
        if wrapper in data:
            data = data[wrapper]
    if not isinstance(data, dict):
        raise ISEError("Expected a Cisco ISE Monitoring object")
    return data


class CiscoISE34(ISEConnection):
    def __init__(self, config=None, transport=None):
        super().__init__(config, transport)
        try:
            self.contract = PilotContract.model_validate_json(Path(self.config.ise_contract_file).read_text())
        except (OSError, ValueError) as exc:
            raise ISEError("Invalid Cisco ISE 3.4 pilot contract") from exc

    def check_version(self, client):
        response = client.get(VERSION_PATH, headers=JSON)
        response.raise_for_status()
        values = response.json()["OperationResult"]["resultValue"]
        actual = {row["name"].strip().casefold(): str(row["value"]).strip() for row in values}
        if actual.get("version") != self.contract.version or actual.get("patch information") != str(
            self.contract.patch
        ):
            raise ISEError("Cisco ISE version or patch differs from the reviewed pilot contract")

    def check_pilot(self, username):
        if username != self.contract.username:
            raise ISEError("Subscriber is outside the Cisco ISE pilot")

    def session_profiles(self, client):
        cfg = self.contract
        response = client.get(f"{MNT}/Session/ActiveList", headers=MNT_HEADERS)
        active = mnt_object(response, "activeList")
        sessions = active.get("activeSession", [])
        if isinstance(sessions, dict):
            sessions = [sessions]
        matches = [
            session for session in sessions if station_mac(session.get("calling_station_id") or "") == cfg.mac
        ]
        if not matches:
            return None
        if len(matches) != 1:
            raise ISEError("Pilot MAC has multiple active sessions in Cisco ISE")
        session = matches[0]
        nas_field = "nas_ip_address" if cfg.nas_ip.version == 4 else "nas_ipv6_address"
        if (
            session.get("user_name") != cfg.username
            or str(session.get("server") or "").rstrip(".").casefold() != cfg.psn_name.rstrip(".").casefold()
            or ip_address(session[nas_field]) != cfg.nas_ip
        ):
            raise ISEError("Active Cisco ISE session differs from the configured pilot identity, PSN, or NAS")

        response = client.get(
            f"{MNT}/Session/MACAddress/{quote(cfg.mac, safe='')}", headers=MNT_HEADERS
        )
        detail = mnt_object(response, "sessionParameters")
        if (
            detail.get("user_name") != cfg.username
            or station_mac(detail.get("calling_station_id", "")) != cfg.mac
        ):
            raise ISEError("Cisco ISE session readback returned a different pilot identity")
        session_keys = ("acct_session_id", "audit_session_id")
        if not session.get("acct_session_id") and not session.get("audit_session_id"):
            raise ISEError("Cisco ISE active list returned no session identity")
        common_ids = [(session[key], detail[key]) for key in session_keys if session.get(key) and detail.get(key)]
        if not common_ids or any(active_id != reported_id for active_id, reported_id in common_ids):
            raise ISEError("Cisco ISE details could not be matched to the active pilot session")
        profile_names = detail["selected_azn_profiles"]
        if not isinstance(profile_names, str):
            raise ISEError("Cisco ISE session readback returned an unsupported profile format")
        return {name.strip() for name in profile_names.split(",") if name.strip()}

    def endpoint_group(self, client):
        cfg = self.contract
        response = client.get(f"/ers/config/endpoint/{cfg.endpoint_id}", headers=JSON)
        response.raise_for_status()
        endpoint = response.json()["ERSEndPoint"]
        if UUID(endpoint["id"]) != cfg.endpoint_id or station_mac(endpoint["mac"]) != cfg.mac:
            raise ISEError("Cisco ISE endpoint UUID and MAC do not match the pilot contract")
        group = UUID(endpoint["groupId"])
        if endpoint.get("staticGroupAssignment") is not True or group not in {
            profile.group_id for profile in cfg.profiles
        }:
            raise ISEError("Enroll the pilot endpoint in one of its two static ISE groups before enforcement")
        return group

    def preflight(self, username):
        self.check_pilot(username)
        try:
            with self.client() as client:
                self.check_version(client)
                profiles = self.session_profiles(client)
                self.endpoint_group(client)
            if not profiles or len(profiles & {p.profile for p in self.contract.profiles}) != 1:
                raise ISEError("Connect the pilot with one reviewed Cisco ISE authorization profile")
        except httpx.HTTPStatusError as exc:
            raise ISEError(f"Cisco ISE preflight returned HTTP {exc.response.status_code}") from None
        except (httpx.HTTPError, ElementTree.ParseError, KeyError, TypeError, ValueError) as exc:
            raise ISEError(f"Cisco ISE preflight readback failed ({type(exc).__name__})") from None

    def reconcile(self, db, user, desired):
        cfg = self.contract
        self.check_pilot(user.username)
        target = next(
            (
                profile
                for profile in cfg.profiles
                if (profile.mode, profile.download_kbps, profile.upload_kbps)
                == (desired["mode"], desired["download_kbps"], desired["upload_kbps"])
            ),
            None,
        )
        if target is None:
            raise ISEError("No reviewed ISE pilot profile matches the requested speeds and mode")

        pilot_profiles = {profile.profile for profile in cfg.profiles}
        try:
            with self.client() as client:
                self.check_version(client)
                reported = self.session_profiles(client)
                if reported is None:
                    raise ISEError("Connect the Cisco ISE pilot device before changing its authorization")
                if len(reported & pilot_profiles) != 1:
                    raise ISEError("Active pilot session has no single reviewed ISE authorization profile")

                group = self.endpoint_group(client)
                if group != target.group_id:
                    response = client.patch(
                        f"/ers/config/endpoint/{cfg.endpoint_id}",
                        headers=JSON,
                        json={"ERSEndPoint": {"groupId": str(target.group_id), "staticGroupAssignment": True}},
                    )
                    response.raise_for_status()
                    if self.endpoint_group(client) != target.group_id:
                        return False
                    reported = self.session_profiles(client)
                    if reported is None or len(reported & pilot_profiles) != 1:
                        return False
                if reported & pilot_profiles == {target.profile}:
                    return True

                # Cisco MnT performs this one MAC-scoped CoA using a GET request.
                node, mac = quote(cfg.psn_name, safe=""), quote(cfg.mac, safe="")
                response = client.get(f"{MNT}/CoA/Reauth/{node}/{mac}/{cfg.reauth_type}", headers=MNT_HEADERS)
                response.raise_for_status()
                reported = self.session_profiles(client)
                return reported is not None and reported & pilot_profiles == {target.profile}
        except httpx.HTTPStatusError as exc:
            raise ISEError(f"Cisco ISE pilot request returned HTTP {exc.response.status_code}") from None
        except (httpx.HTTPError, ElementTree.ParseError, KeyError, TypeError, ValueError) as exc:
            raise ISEError(f"Cisco ISE request or readback failed ({type(exc).__name__})") from None
