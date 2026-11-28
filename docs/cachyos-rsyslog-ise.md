# CachyOS pilot with rsyslog and Cisco ISE

Run the [CachyOS prerequisites](../README.md#set-up-on-cachyos) first. These steps use Docker Compose for PostgreSQL and rsyslog. Run the commands from the repository root unless stated otherwise.

## 1. Start the local accounting collector

Create the private spool directory and set the container identity so rsyslog and the middleware can share its files. Repeat the exports in any new terminal used to recreate the collectors.

```sh
install -d -m 700 data/rsyslog
(umask 077; touch data/rsyslog/accounting.jsonl data/rsyslog/ise-raw.jsonl)
if docker info --format '{{json .SecurityOptions}}' | grep -q 'name=rootless'; then
  export RSYSLOG_UID=0 RSYSLOG_GID=0
else
  export RSYSLOG_UID="$(id -u)" RSYSLOG_GID="$(id -g)"
fi

docker compose -f integrations/rsyslog/compose.yaml run --rm --no-deps accounting -N1 -f /collector.conf
docker compose -f integrations/rsyslog/compose.yaml up -d accounting
docker compose -f integrations/rsyslog/compose.yaml ps accounting
```

The accounting listener is published on loopback TCP 5514 and accepts the syslog application tag `bandwidth-radius`. A trusted local exporter sends one compact RADIUS JSON object per syslog message. rsyslog wraps each message in a JSON object and appends it to `data/rsyslog/accounting.jsonl`. Both sample listeners intentionally use plain TCP and rsyslog may report that in its configuration check.

## 2. Configure a separate pilot database

Stop any previously running middleware API and worker with Ctrl+C in their development terminal. Keep the Compose database available.

```sh
make install db
docker compose exec -T db createdb -U bandwidth bandwidth_ise_pilot
chmod 600 .env
printf 'Use this ACCOUNTING_FILE in .env\n%s/data/rsyslog/accounting.jsonl\n' "$(pwd -P)"
```

Run `createdb` once. If the name already exists, verify it belongs to this pilot before reusing it. Edit `.env` and replace the existing settings with the values below, using the absolute accounting path printed above. Keep the local database credentials aligned with your Compose database.

```dotenv
DATABASE_URL=postgresql+psycopg://bandwidth:bandwidth@127.0.0.1:5432/bandwidth_ise_pilot
ACCOUNTING_SOURCE=rsyslog-radius-jsonl
ACCOUNTING_FILE=/absolute/checkout/data/rsyslog/accounting.jsonl
ISE_MODE=mock
```

Run `make dev`. From a second terminal in the repository, run `make bootstrap` to set the pilot admin password and `make demo` to register `demo@example.com` with a 50 GB allowance. Check the database connection with `curl -fsS http://127.0.0.1:8000/health`.

## 3. Prove TCP accounting with mock enforcement

Run the following after seeding the demo. It sends Start, Interim-Update, and Stop on one synthetic session. The Interim-Update reaches 50 GB of download and Stop repeats the final cumulative counters.

```bash
sleep 3
.venv/bin/python - <<'PY' | while IFS= read -r record; do
import json
import time
from uuid import uuid4

now = int(time.time())
session = f"cachyos-pilot-{uuid4()}"
total = 50_000_000_000
for index, status in enumerate(("Start", "Interim-Update", "Stop")):
    record = {
        "record_id": f"{session}-{index}",
        "User-Name": "demo@example.com",
        "Acct-Unique-Session-Id": session,
        "Acct-Status-Type": status,
        "Event-Timestamp": now - 2 + index,
    }
    if index:
        record.update({
            "Acct-Input-Octets": 0,
            "Acct-Output-Octets": total % 2**32,
            "Acct-Output-Gigawords": total // 2**32,
        })
    print(json.dumps(record, separators=(",", ":")))
PY
  logger --tcp --rfc5424 --server 127.0.0.1 --port 5514 --tag bandwidth-radius -- "$record"
done
```

1. Run `wc -l data/rsyslog/accounting.jsonl`. The three deliveries should each add a line.
2. In **Subscribers**, check that the demo shows 50 GB used, requested **LIMITED**, and **MOCK · confirmed** after the worker processes the records. Stop should add zero bytes.
3. In **Overview → Accounting input**, check the ingestion timestamp and rejected-line count. Worker warnings point to the byte offset of invalid envelopes. Inspect the spool locally because it can contain usernames and session identifiers.

### Format for a real accounting exporter

| Field | Required value |
| --- | --- |
| `record_id` | Stable, source-wide unique event ID, at most 250 characters. A retransmission of the same event must keep its original ID and content. |
| `User-Name` | Exact subscriber identity used by ISE and the middleware. |
| `Acct-Unique-Session-Id` | Stable session identifier unique across NAS devices and reboots. `Acct-Session-Id` can substitute if the exporter already scopes it that way. |
| `Acct-Status-Type` | `Start`, `Interim-Update`, or `Stop`. |
| `Event-Timestamp` | Integer Unix timestamp in seconds from the accounting event. Synchronize clocks on the sender and CachyOS host. |
| `Acct-Input-Octets`, `Acct-Output-Octets` | Unsigned 32-bit cumulative counters. Required on Interim-Update and Stop. Missing Start counters default to zero. NAS input is subscriber upload, and NAS output is subscriber download. |
| `Acct-Input-Gigawords`, `Acct-Output-Gigawords` | Optional unsigned 32-bit high words. One gigaword represents 2³² bytes. Supply them when the low words wrap. |

Register identities in the pilot before ingestion or configure a default quota plan if intentional auto-enrollment is needed. An unknown identity without a default plan or a reused event ID with different contents stops the batch and preserves its checkpoint. Malformed envelopes increment the rejected count and remain in the spool. Keep the active spool append-only and monitor disk space. Rotation, replacement, and truncation require a planned checkpoint cutover.

## 4. Capture native Cisco ISE accounting over TCP

Use the capture listener for the ISE connection. It writes native messages to a separate file for inspection. Keep the middleware pointed at `accounting.jsonl` throughout this step.

1. Identify the CachyOS host's private management IPv4 address and the ISE nodes that send syslog. Use a restricted management network and allow TCP 5515 only from those sender addresses. This sample uses plain TCP, so keep it on the isolated pilot network. For a network requiring encryption, configure and verify a TLS syslog transport on both sides before sending logs.
2. Set `ISE_SYSLOG_BIND` to the private CachyOS host address and start the reader. The value below is an example to replace.

   ```sh
   export ISE_SYSLOG_BIND=192.0.2.20
   docker compose -f integrations/rsyslog/compose.yaml --profile capture run --rm --no-deps ise-capture -N1 -f /collector.conf
   docker compose -f integrations/rsyslog/compose.yaml --profile capture up -d ise-capture
   docker compose -f integrations/rsyslog/compose.yaml --profile capture ps ise-capture
   ```

3. In the ISE admin portal, first record the exact release and patch. Under **Administration → System → Logging → Remote Logging Targets**, add a target pointed at the CachyOS private address on TCP 5515. Under **Logging Categories**, associate that target with **RADIUS Accounting**. Confirm the label and transport options against the admin guide for the installed release. Keep the target limited to the pilot where possible.
4. On the pilot NAS, enable periodic RADIUS accounting updates. Connect one test subscriber, generate some traffic, wait for an Interim-Update, and disconnect. Verify that `data/rsyslog/ise-raw.jsonl` grows. If it stays empty, check the target/category association, NAS accounting, host bind address, and network ACL.
5. Recover the redacted Start, Interim-Update, and Stop messages. Preserve any segment number, event ID, session and NAS identifiers as consistent redacted values, escaping, and counter field names. Redact identities, addresses, device IDs, and credentials before sharing. Confirm whether all counters come through and whether the same event arrives from more than one ISE node.

The native ISE-to-normalized JSON conversion is pending those samples. The conversion must account for the actual field names, message segmentation, duplicates, timestamp semantics, and counter direction before it can feed TCP 5514.

## 5. Check live ISE readiness

The local accounting test and ISE capture can run with `ISE_MODE=mock`. Before enabling live reconciliation, verify all of the following against your ISE release and the pilot NAS.

1. Verify that the required ISE APIs are enabled and that the account can authenticate over verified HTTPS. Identify the exact version response, identity or policy update operation, and whether a CoA is needed.
2. Confirm that the pilot NAS actually applies the rates associated with the two authorization profiles. Map the exact policy rates in kbps for both **NORMAL** and **LIMITED**. The profile names and speed pairs must match the reviewed deployment.
3. Identify a readback operation returning the exact username, active boolean, session ID, and effective profile. The adapter accepts one JSON session object per username, dotted JSON keys, Basic authentication, and appliance-relative paths with optional `{username}` in session and write paths. If your release requires XML, another authentication method, session/MAC-based write paths, or multiple active sessions, the adapter needs a verified compatibility change before the pilot.
4. Copy [the contract template](../integrations/ise.contract.example.json) to the ignored local path `data/ise-contract.json`. Replace every placeholder with values verified against your appliance. Set the verification flags true only after confirming the corresponding capability. Keep the contract and CA path readable by the middleware. For mutation payloads the supported substitutions are `{username}`, `{profile}`, `{mode}`, `{download_kbps}`, `{upload_kbps}`, `{period_id}`, and `{version_id}`. If CoA is unnecessary, set `reauthorize` to `null` and `reauthorization_required` to `false`.
5. In the private `.env` file, fill in `ISE_BASE_URL`, `ISE_USERNAME`, `ISE_PASSWORD`, and the absolute `ISE_CONTRACT_FILE`. Set `ISE_CA_BUNDLE` to the absolute PEM trust bundle for a private CA. Leave `ISE_MODE=mock`. With the pilot subscriber connected, run:

   ```sh
   uv run --locked --python 3.12 python -m bandwidth.cli ise-preflight --username 'pilot-subscriber@example.com'
   ```

   This sends GET requests for version and active-session readback. A pass verifies those reads, TLS and authentication for those endpoints, and the currently reported profile. The authorized write and CoA still need the controlled pilot below.
6. Prepare a **fresh pilot database with only the authorized real pilot identity**. Stop the mock worker and the accounting collector. Archive the synthetic spool and create a fresh file before starting the collector for the live pilot.

   ```sh
   docker compose -f integrations/rsyslog/compose.yaml stop accounting
   mv -- data/rsyslog/accounting.jsonl "data/rsyslog/accounting-mock-$(date -u +%Y%m%dT%H%M%SZ).jsonl"
   (umask 077; touch data/rsyslog/accounting.jsonl)
   docker compose exec -T db createdb -U bandwidth bandwidth_ise_live_pilot
   docker compose -f integrations/rsyslog/compose.yaml up -d accounting
   ```

   Change `DATABASE_URL` to the new database and run `make migrate` and `make bootstrap`. Use the same absolute spool path for `ACCOUNTING_FILE`. Provide the verified normalized records for only the pilot identity.
7. Start the API and worker with `ISE_MODE=live` after preflight passes and the deployment owner approves the write/CoA pilot. Register the pilot subscriber through the dashboard, assign the reviewed quota policy, and observe **NORMAL**. Send verified accounting for that identity to cross the quota, observe **LIMITED**, then reset the pilot allowance and observe **NORMAL** again. Confirm the active profile in ISE and the effective rates on the NAS on both transitions.
8. If the pilot fails, stop the worker, restore the pilot authorization in ISE and reauthorize the session using the site's approved procedure. Set `ISE_MODE=mock` before restarting local validation. Switching the middleware to mock leaves the appliance's last applied state in place.

To stop the collectors while retaining their spool files, run `docker compose -f integrations/rsyslog/compose.yaml --profile capture stop`.
