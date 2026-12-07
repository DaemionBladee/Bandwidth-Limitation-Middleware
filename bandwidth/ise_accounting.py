"""Decode Cisco ISE accounting records captured by the rsyslog TCP listener."""

import hashlib
import json
import re
from ipaddress import ip_address

HEADER = re.compile(
    r"^(?:<\d+>)?(?P<stamp>[A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2})"
    r"\s+(?P<node>\S+)\s+CISE_RADIUS_Accounting\s+(?P<sequence>\d+)"
    r"\s+(?P<count>\d+)\s+(?P<index>\d+)\s(?P<body>.*)$"
)
ATTRIBUTE = re.compile(r"(?:\\.|[^,\\])+")
STATUS_ORDER = {"Start": 0, "Interim-Update": 1, "Stop": 2}
COUNTERS = (
    "Acct-Input-Octets",
    "Acct-Output-Octets",
    "Acct-Input-Gigawords",
    "Acct-Output-Gigawords",
)
MAX_PENDING = 32
MAX_SEGMENTS = 32
MAX_SEGMENT_CHARS = 8192
MAX_MESSAGE_CHARS = 65536


def digest(parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def address(value, version):
    try:
        ip = ip_address(value)
    except ValueError:
        return None
    return str(ip) if ip.version == version else None


def station_mac(value):
    digits = re.sub(r"[:.\-]", "", value).lower()
    if re.fullmatch(r"[0-9a-f]{12}", digits):
        return ":".join(re.findall(r"..", digits))
    return None


def decode_record(body):
    fields = {}
    for attribute in ATTRIBUTE.findall(body):
        key, sep, value = attribute.strip().partition("=")
        if sep:
            fields.setdefault(key, re.sub(r"\\([,\\])", r"\1", value.strip()))
    status = fields["Acct-Status-Type"]
    username = fields["User-Name"]
    # Preserve the session ID used for existing records when a NAS identifier is present.
    nas = fields.get("NAS-IP-Address") or fields.get("NAS-Identifier") or fields.get("NAS-IPv6-Address")
    session = fields["Acct-Session-Id"]
    timestamp = int(fields["Event-Timestamp"])
    if not all((username, nas, session)) or timestamp < 0:
        raise ValueError("Incomplete ISE accounting identity or timestamp")

    raw = {
        "User-Name": username,
        "Acct-Unique-Session-Id": digest([nas, session]),
        "Acct-Status-Type": status,
        "Event-Timestamp": timestamp,
    }
    for name in COUNTERS:
        if name in fields:
            value = int(fields[name])
            if not 0 <= value < 2**32:
                raise ValueError("ISE accounting counter out of range")
            raw[name] = value
    up, down = (raw.get(name, 0) for name in COUNTERS[:2])
    up += raw.get("Acct-Input-Gigawords", 0) << 32
    down += raw.get("Acct-Output-Gigawords", 0) << 32
    # Sort Start before Interim-Update before Stop at the same RADIUS timestamp.
    # Counter ordering also keeps same-second interim snapshots deterministic.
    identity = digest([username, raw["Acct-Unique-Session-Id"], status, timestamp, up, down])
    raw["record_id"] = f"ise:{STATUS_ORDER[status]}:{up:020d}:{down:020d}:{identity}"
    raw["session_details"] = {
        "status": status,
        "ipv4": address(fields.get("Framed-IP-Address", ""), 4),
        "ipv6": address(fields.get("Framed-IPv6-Address", ""), 6),
        "mac": station_mac(fields.get("Calling-Station-ID", "")),
        "nas_addresses": sorted({
            ip
            for ip in (
                address(fields.get("NAS-IP-Address", ""), 4),
                address(fields.get("NAS-IP-Address", ""), 6),
                address(fields.get("NAS-IPv6-Address", ""), 6),
            )
            if ip
        }),
    }
    return raw


def decode_envelope(envelope, checkpoint):
    """Return one RADIUS event when all segments are available."""
    raw = envelope["raw"]
    if "CISE_RADIUS_Accounting" not in raw:
        return None
    header = HEADER.fullmatch(raw.rstrip("\r\n"))
    if header is None:
        raise ValueError("Invalid Cisco ISE syslog header")
    count, index = int(header["count"]), int(header["index"])
    body = header["body"].removesuffix("#015")
    if not 0 <= index < count <= MAX_SEGMENTS or len(body) > MAX_SEGMENT_CHARS:
        raise ValueError("Invalid Cisco ISE syslog segment")
    if count == 1:
        return decode_record(body)

    # Scope fragment assembly to the sender and the syslog header. The
    # completed accounting event ID is independent of the syslog sequence.
    key = digest([envelope["peer"], header["node"], header["stamp"], header["sequence"]])
    pending = checkpoint.setdefault("pending_segments", {})
    if key not in pending:
        if len(pending) >= MAX_PENDING:
            oldest = min(pending, key=lambda item: pending[item]["offset"])
            del pending[oldest]
            checkpoint["dropped_messages"] = checkpoint.get("dropped_messages", 0) + 1
        pending[key] = {"count": count, "offset": checkpoint["offset"], "parts": {}}
    message = pending[key]
    parts = message["parts"]
    label = str(index)
    if message["count"] != count or (label in parts and parts[label] != body):
        del pending[key]
        raise ValueError("Conflicting Cisco ISE syslog segments")
    parts[label] = body
    if sum(map(len, parts.values())) > MAX_MESSAGE_CHARS:
        del pending[key]
        raise ValueError("Cisco ISE syslog message exceeds the assembly limit")
    if len(parts) < count:
        return None
    del pending[key]
    return decode_record("".join(parts[str(i)] for i in range(count)))
