# Test rsyslog and Cisco ISE on CachyOS

Complete the [CachyOS prerequisites](../README.md#set-up-on-cachyos), then run the commands from the repository root.

For an automated fresh Cisco ISE 3.4 ANC installation, use [`make setup-ise`](cachyos-ise-anc-quota.md#fresh-middleware-setup). The steps below describe manual deployment and capture diagnostics.

| Test | What to edit manually | What success looks like |
| --- | --- | --- |
| **1. Local mock test** | Edit four settings in `.env`. Use your checkout path and pilot database. | Sample usage flows through rsyslog on TCP **5514** and triggers **MOCK · confirmed**. |
| **2. Capture and ingest from Cisco ISE** | Set `ISE_SYSLOG_BIND` and the ISE logging target for TCP **5515**. Select `cisco-ise-jsonl` and the capture path in `.env`. | Subscribers are discovered automatically and active devices appear under **Endpoints**. |
| **3. ISE preflight** | Fill in the ISE connection settings in `.env`, edit your local contract JSON, and enter the actual pilot subscriber name. | GET requests confirm the exact ISE version and the subscriber's active profile. |
| **4. Live enforcement pilot** | Set a fresh database URL and switch `ISE_MODE` to `live` after preflight passes. | The pilot session changes from **NORMAL** to **LIMITED** and back, with the expected rates on the NAS. |

Use the shipped rsyslog configuration files as-is for the ports shown. Port 5514 accepts normalized records for the local mock test. Port 5515 captures native Cisco accounting, which the middleware can read directly using `cisco-ise-jsonl`.

## 1. Run the local mock test

### Start rsyslog

Run this block as written. It creates private log files and chooses the container user for your Docker setup. Repeat the user-selection block in a new terminal before recreating either collector.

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

The service should be **Up**, with TCP 5514 published on `127.0.0.1`. The configuration check may report that the sample uses plain TCP.

### Set up the middleware

1. If the API and worker are already running, stop them with Ctrl+C in their development terminal. Start PostgreSQL and create the mock pilot database once.

   ```sh
   make install db
   docker compose exec -T db createdb -U bandwidth bandwidth_ise_pilot
   chmod 600 .env
   printf '%s/data/rsyslog/accounting.jsonl\n' "$(pwd -P)"
   ```

2. **Edit `.env` by hand.** Replace existing entries for these keys. Use the path printed above for `ACCOUNTING_FILE`. If you customized PostgreSQL, use the matching database credentials in `DATABASE_URL` and the matching user in `createdb`. Keep the database name `bandwidth_ise_pilot` for this test.

   ```dotenv
   DATABASE_URL=postgresql+psycopg://bandwidth:bandwidth@127.0.0.1:5432/bandwidth_ise_pilot
   ACCOUNTING_SOURCE=rsyslog-radius-jsonl
   ACCOUNTING_FILE="/absolute/checkout/data/rsyslog/accounting.jsonl"
   ISE_MODE=mock
   ```

3. Run `make dev` in one terminal. In a second terminal, run `make bootstrap` to choose the pilot admin password, then `make demo` to add `demo@example.com` with a 50 GB allowance. Check `curl -fsS http://127.0.0.1:8000/health` for `{"status":"ok"}`.

### Send sample accounting

Run this block as written in Bash after `make demo`. It sends Start, Interim-Update, and Stop for the demo subscriber. Run it once on a fresh mock pilot to get the expected 50 GB total.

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

**Check the result.** `wc -l data/rsyslog/accounting.jsonl` should show three new lines. In **Subscribers**, the demo should show 50 GB used, **LIMITED**, and **MOCK · confirmed** after the worker processes the records. Stop repeats the same cumulative counters and adds zero bytes. If usage stays unchanged, check **Overview → Accounting input** for ingestion status, rejected lines, or worker errors.

## 2. Capture native Cisco ISE syslog

Keep `ISE_MODE=mock` and keep `ACCOUNTING_FILE` pointing to `accounting.jsonl`. ISE sends native logs to a separate listener and file for inspection.

1. **On CachyOS**, identify the private IPv4 address bound to your management interface. Replace the example address in the export below with that **CachyOS address**, then run the commands. Use the Docker user exports from Test 1 in this terminal.

   ```sh
   export ISE_SYSLOG_BIND=192.0.2.20
   docker compose -f integrations/rsyslog/compose.yaml --profile capture run --rm --no-deps ise-capture -N1 -f /collector.conf
   docker compose -f integrations/rsyslog/compose.yaml --profile capture up -d ise-capture
   docker compose -f integrations/rsyslog/compose.yaml --profile capture ps ise-capture
   ```

2. **On the management network**, permit TCP 5515 from the ISE nodes that send syslog. The example uses plain TCP on an isolated pilot network. If your site requires encrypted transport, configure TLS on both sides before sending real logs.
3. **In the ISE admin portal**, record the exact release and patch. Under **Administration → System → Logging → Remote Logging Targets**, add a target using the same **CachyOS address**, port **5515**, and **TCP**. Under **Logging Categories**, associate the target with **RADIUS Accounting**. Confirm the menu labels and transport options for your installed release.
4. **On the pilot NAS**, enable periodic RADIUS accounting updates. Connect one test subscriber, generate traffic, wait for an Interim-Update, then disconnect. Run `wc -l data/rsyslog/ise-raw.jsonl` to check that the file grows. If it stays empty, check the collector bind address, network ACL, ISE target/category, and NAS accounting in that order.

### Read the native capture with the middleware

1. Use a separate pilot database. The worker reads the selected file from the beginning on first run. If the existing capture contains other subscribers, copy only your pilot subscriber’s complete events (all segments of each event) into a separate file for the mock replay, or start with a fresh pilot capture. Retain the original capture.
2. Stop `make dev` and **edit `.env`**. Keep `ISE_MODE=mock` and use the absolute capture file path from your checkout.

   ```dotenv
   ACCOUNTING_SOURCE=cisco-ise-jsonl
   ACCOUNTING_FILE="/absolute/checkout/data/rsyslog/ise-raw.jsonl"
   ISE_MODE=mock
   ```

3. Start `make dev` to apply the migration and restart the worker. **Overview → Accounting input** should show **CISCO-ISE-JSONL**. The worker automatically creates a **Subscriber** when it sees a new username in a complete native event. An enabled default plan applies at first registration or the next accounting import for an unassigned ISE subscriber. The plan counts usage already recorded in its current quota period. Without a default, new subscribers appear as unassigned and accounting still imports.
4. Open **Endpoints**. The worker checks the capture at startup and then at the worker interval (`WORKER_INTERVAL_SECONDS`, five seconds by default). A Start or Interim-Update adds the device with the client addresses reported by ISE. A Stop removes the session. A session also leaves the list after 90 minutes without an update by default. Set `ISE_ENDPOINT_TIMEOUT_MINUTES` in `.env` if needed and choose a value longer than the network device’s normal accounting interval.
5. Open **Subscribers → History → Usage & resets** for the subscriber’s last ISE report and usage history. That history remains available after disconnect. Under **Overview → Accounting input**, watch for rejected lines or dropped incomplete messages.

**Update usage every five minutes.** Set `ACCOUNTING_POLL_INTERVAL_SECONDS=300` in `.env` and restart
the middleware. The worker imports transfer counters at startup and then every five minutes, including for
**Endpoints → Session transfer**. Huawei and ISE control when Interim-Updates arrive in the capture.
The worker processes any backlog in bounded batches. **Overview → Accounting input** shows the usage import
interval and last read. See **Overview → Background activity → Endpoint sync** for the session reader’s status.

**View usage without a policy.** **Endpoints → Session transfer** shows upload and download for the current
reported session. **Subscribers → Usage** and the subscriber’s **History** show the last seven days of recorded
transfer when the subscriber has no active allowance. For subscribers with an active allowance, those views
show usage against that quota.

Native ingestion supports the `CISE_RADIUS_Accounting` format with sequence, segment count, and zero-based segment number captured by the supplied rsyslog listener. Each complete Start, Interim-Update, or Stop is one accounting event. The worker uses `Event-Timestamp` and the RADIUS cumulative counters. The endpoint list follows these accounting events. Its initial population depends on which sessions have reported to your capture. Keep the selected file append-only. If you retest with a replacement file, use a new pilot database so an old checkpoint or previously imported usage cannot affect the result.

When a reboot changes the filesystem device number, the Cisco ISE readers can resume from their saved offsets if the inode and sampled capture bytes match. An older checkpoint without a sample replays the same-inode capture once and deduplicates previously imported events.

### Rotate the native capture

1. Stop the ISE syslog collector. Restart the middleware against the current capture and let both
   accounting and endpoint sync catch up. Then stop the middleware.
2. Rename the capture to a retained path on the same filesystem. Create the replacement at
   `ACCOUNTING_FILE` with the collector's existing ownership and permissions.
3. From the checkout, run:

   ```sh
   uv run --locked --python 3.12 python -m bandwidth.cli ise-capture-cutover --previous-file /absolute/path/to/retained-capture.jsonl
   ```

   The command verifies that both readers reached the end of the retained file before switching their
   checkpoints together. If a reader has bytes left, temporarily point `ACCOUNTING_FILE` to the retained
   file, let it finish, then restore the replacement path and repeat the cutover.
4. Start the collector and middleware. Check `curl -f http://127.0.0.1:8000/ready` and **Overview →
   Background activity** after the worker starts. Keep the retained capture for recovery and verification.

## 3. Run the read-only ISE preflight

For the Cisco ISE 3.4 workflow that applies predefined ANC policies by device MAC, use the
[ANC quota pilot](cachyos-ise-anc-quota.md). The generic JSON contract below applies to other integrations.

Keep `ISE_MODE=mock`. The preflight uses GET requests to verify HTTPS, the version response, and session readback. The update and Change of Authorization (CoA) are exercised in Test 4.

### Edit your local ISE contract

Copy the [contract template](../integrations/ise.contract.example.json), then edit the copy.

```sh
cp -n integrations/ise.contract.example.json data/ise-contract.json
chmod 600 data/ise-contract.json
printf '%s/data/ise-contract.json\n' "$(pwd -P)"
```

| JSON keys to edit | What to enter |
| --- | --- |
| `version`, `version_path`, `version_field` | The exact version value returned by ISE, the version GET path, and the JSON key containing that value. |
| `profiles` list | Actual ISE authorization profile names and exact download/upload rates in kbps for both `NORMAL` and `LIMITED`. The template speeds are examples. Verify the NAS applies both profiles. |
| `update` | Verified HTTP method, appliance-relative path, JSON payload, and success codes for changing the pilot subscriber's authorization. |
| `reauthorization_required`, `reauthorize` | If CoA is required, supply its verified method, path, payload, and success codes. Otherwise use `false` and `null`, respectively. |
| `confirmation_path` | GET path for active-session readback. |
| `confirmation_profile_field`, `confirmation_username_field` | JSON keys for the effective profile and exact username. |
| `confirmation_session_field`, `confirmation_active_field` | JSON keys for the session ID and boolean active status. |
| `capabilities_verified`, `profile_mapping_verified`, `session_confirmation_verified` | Change each value to `true` after verifying that item against your deployment. |

The adapter expects HTTPS Basic authentication and one JSON session object per username. Use dotted keys for nested JSON, such as `session.profile`. Session and write paths can include `{username}`. Payload substitutions are `{username}`, `{profile}`, `{mode}`, `{download_kbps}`, `{upload_kbps}`, `{period_id}`, and `{version_id}`. XML responses, other authentication methods, session/MAC-based writes, or multiple active sessions require adapter changes before live testing.

### Edit the ISE settings in `.env`

| Key | What to enter |
| --- | --- |
| `ISE_BASE_URL` | Your **ISE appliance's HTTPS origin**, for example `https://ise.example.com:443`. Use the hostname on the certificate. Enter paths separately in the contract. |
| `ISE_USERNAME`, `ISE_PASSWORD` | Credentials for the approved ISE API account. Keep them in your private `.env`. |
| `ISE_CONTRACT_FILE` | Absolute path to your edited `data/ise-contract.json`. |
| `ISE_CA_BUNDLE` | Absolute path to a PEM CA bundle if ISE uses a private CA. Omit for a certificate trusted by the system. |
| `ISE_MODE` | Keep `mock` for preflight. |

Connect the real pilot subscriber and replace the example username in this command with the exact case-sensitive identity that ISE reports.

```sh
uv run --locked --python 3.12 python -m bandwidth.cli ise-preflight --username 'pilot-subscriber@example.com'
```

**Check the result.** Look for `ISE preflight passed`. If it fails, compare the reported error to your ISE hostname and CA, credentials, exact version response, or active-session fields. Successful reads establish readiness for a controlled write test once the accounting feed is verified.

## 4. Run the controlled live pilot

1. Verify the native accounting feed in mock mode and obtain approval for pilot writes and CoA. Stop `make dev` and prepare a fresh database and capture containing only the authorized test subscriber. To roll over the capture file, stop the ISE capture collector before archiving it. Restart the collector with the same `ISE_SYSLOG_BIND` and Docker user settings after creating the new file.

   ```sh
   docker compose -f integrations/rsyslog/compose.yaml --profile capture stop ise-capture
   mv -- data/rsyslog/ise-raw.jsonl "data/rsyslog/ise-raw-mock-$(date -u +%Y%m%dT%H%M%SZ).jsonl"
   (umask 077; touch data/rsyslog/ise-raw.jsonl)
   docker compose exec -T db createdb -U bandwidth bandwidth_ise_live_pilot
   docker compose -f integrations/rsyslog/compose.yaml --profile capture up -d ise-capture
   ```

2. **Edit `.env` again.** Change the database name in `DATABASE_URL` to `bandwidth_ise_live_pilot` and set `ISE_MODE=live`. Keep `ACCOUNTING_SOURCE=cisco-ise-jsonl` and set `ACCOUNTING_FILE` to the absolute path of the fresh capture.
3. Start `make dev` and run `make bootstrap` in another terminal for the new database. Generate accounting for the authorized pilot subscriber, then assign a policy with the verified contract speeds once the subscriber appears.
4. Observe **NORMAL**, send usage to cross the quota, observe **LIMITED**, then reset the pilot allowance to return to **NORMAL**. Check the effective profile in ISE and the applied rates on the NAS after both transitions.
5. If the pilot fails, stop the worker and restore the pilot authorization and session using your site's ISE procedure. Switch `ISE_MODE` back to `mock` before restarting local validation. The appliance retains the last applied authorization until it is restored.

To stop both collectors and preserve their files, run `docker compose -f integrations/rsyslog/compose.yaml --profile capture stop`.


## Reference for a normalized accounting exporter

Send one compact JSON object per TCP syslog message on port 5514 with the tag `bandwidth-radius`.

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
