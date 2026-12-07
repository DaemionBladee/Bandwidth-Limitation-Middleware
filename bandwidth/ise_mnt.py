"""Read the Cisco ISE Monitoring session inventory."""

import re
from ipaddress import ip_address
from xml.etree import ElementTree as ET

from bandwidth.ise import ISEError


def active_rows(client):
    response = client.get(
        "/admin/API/mnt/Session/ActiveList",
        headers={"Accept": "application/xml", "Cache-Control": "no-cache"},
    )
    response.raise_for_status()
    body = response.content.decode("utf-8-sig")
    if re.search(r"<!DOCTYPE|<!ENTITY", body, flags=re.IGNORECASE):
        raise ISEError("Unexpected declarations in Cisco ISE Monitoring XML")
    root = ET.fromstring(body)
    for item in root.iter():
        item.tag = item.tag.rsplit("}", 1)[-1]
    if root.tag != "activeList":
        raise ISEError("Unexpected Cisco ISE Monitoring XML response")
    rows = root.findall("activeSession")
    count = root.get("noOfActiveSession")
    if count is not None and int(count) != len(rows):
        raise ISEError("Cisco ISE ActiveList returned an incomplete session list")
    return rows


def nas_addresses(row):
    return {
        ip_address(text)
        for field in ("nas_ip_address", "nas_ipv6_address")
        if (text := row.findtext(field, "").strip())
    }
