# Cisco ISE 3.4 ANC quota pilot

Usage is totaled by RADIUS username. At the quota threshold the worker applies the predefined ANC policy to
the account's active MACs. It also handles a device newly reported for an already-limited account as soon as
ISE lists the device's active session on a configured NAS. The quota reset clears assignments owned by the
middleware, including MACs that are offline. The regular ISE authorization policy supplies Normal access.

## Prepare and test ISE

1. Enable Adaptive Network Control in ISE. Under **Operations → Adaptive Network Control**, create a
   dedicated ANC policy such as `MW-Quota-Limited` with a single `REAUTHENTICATE` or `QUARANTINE` action.
   Configure matching authorization results in the existing Wi-Fi policy set so the session keeps the
   intended access and receives the predefined Huawei rates.
   Choose the ANC policy condition in ISE Conditions Studio and match the exact ANC policy name. Keep this
   rule above the existing normal Wi-Fi rule and within the intended Wi-Fi scope. Use an Access Accept
   authorization profile with the supported rate attributes. The Huawei device applies the rates.
2. In the ERS API reference for your appliance, check the request body for `PUT /ers/config/ancendpoint/apply`
   and `PUT /ers/config/ancendpoint/clear`. Cisco SDK versions describe two formats. The
   `operation-additional-data` format uses `OperationAdditionalData.additionalData` objects with names
   `macAddress` and `policyName`. The `ers-anc-endpoint` format wraps the same values in
   `ErsAncEndpoint`. Select the format documented on your appliance.
3. Apply the ANC policy manually to a pilot device MAC. Verify the assignment in ISE, the selected
   Limited authorization profile, and the measured upload and download speeds. Clear it through ANC and
   verify the normal profile and speeds are restored. Complete this test before enabling live mode.

[Cisco ERS API reference](https://developer.cisco.com/docs/identity-services-engine/v1/ers-open-api-ers-open-api/)
· [Cisco SDK ANC endpoint operations](https://github.com/CiscoISE/ciscoisesdk/blob/main/ciscoisesdk/api/v3_3_patch_1/anc_endpoint.py)

## Fresh middleware setup

### 1. Install the tools and clone the repository

```sh
sudo pacman -Syu --needed git docker docker-compose make uv
sudo systemctl enable --now docker.service
sudo usermod -aG docker "$USER"
```

Sign out and back in so your account can use Docker. On a fresh CachyOS PC, run the following commands.

```sh
docker info
docker compose version
mkdir -p "$HOME/Desktop"
git clone --branch Middleware --single-branch \
  https://github.com/DaemionBladee/Bandwidth-Limitation-Middleware.git \
  "$HOME/Desktop/bandwidth-middleware"
cd "$HOME/Desktop/bandwidth-middleware"
```

### 2. Prepare ISE access

1. Enable ERS on the ISE appliance. Use an API account with ERS Admin and access to MnT ActiveList.
   The pilot uses the **ERS Admin** and **MnT Admin** groups.
2. Record the ISE HTTPS hostname shown on its certificate. If the middleware PC cannot resolve that name,
   have the appliance IP ready as a direct connection address. If ISE uses a private CA or a self-signed
   certificate, prepare the [trusted PEM file](#prepare-the-trusted-pem-file) on the middleware PC.
3. Identify the RADIUS network access servers (NAS) for the Wi-Fi networks you manage. Setup can discover
   their addresses from active ISE sessions. If no devices are connected, you can enter the controller
   addresses yourself or finish NAS selection later. A pilot Wi-Fi username is optional.

#### Prepare the trusted PEM file

- **Existing working installation.** Copy the PEM referenced by `ISE_CA_BUNDLE` to the new PC if it still
  verifies your ISE appliance. A local path such as `~/Downloads/ise-ca.pem` works.
- **Self-signed ISE certificate.** In ISE, open **Administration → System → Certificates** and go to
  **System Certificates**. On the node used for the API, select the certificate with **Admin** usage and
  export the public certificate as PEM. Keep its private key on ISE.
- **Private CA.** Obtain the trusted CA bundle in PEM format from your certificate administrator. If the
  PC already trusts the issuer through its system trust store, press Enter at the **Trusted ISE PEM file** prompt.

To inspect an exported Admin certificate, run this with its actual filename. Use a DNS name listed in the
certificate as the ISE HTTPS hostname, even when setup connects through a direct IP.

```sh
openssl x509 -in "$HOME/Downloads/ise-admin.pem" -noout -subject -issuer -dates -ext subjectAltName
```

On a fresh installation, the setup wizard copies the supplied PEM into `data/ise-ca.pem` and saves the
path as `ISE_CA_BUNDLE` in `.env`.

### 3. Run the guided setup

```sh
make setup-ise
```

| Prompt | What to enter |
| --- | --- |
| ISE HTTPS hostname or origin | The certificate hostname, such as `ise.example.com`. |
| ISE connection IP | The appliance IP, such as `192.0.2.10`, if DNS is unavailable. Press Enter to use DNS. |
| Trusted ISE PEM file | The path to your trusted PEM file. Press Enter if the system already trusts the certificate. |
| ISE API username and password | The API account from step 2. The terminal hides the password as you type. |
| Wi-Fi NAS selection | Confirm the detected controller or select the entries for your Wi-Fi network as described below. |
| New admin password | A password of at least 12 characters for the local `admin` account. This prompt appears when the account needs to be created. |

#### Confirm the Wi-Fi controllers

**Check the addresses before confirming.** The active session list can include wired networks. Select
only the RADIUS NAS addresses for the intended Wi-Fi networks. These addresses limit both accounting
imports and the devices eligible for ANC assignment.

| Situation | What to enter |
| --- | --- |
| One controller detected | Enter `yes` after verifying the address. |
| Several addresses detected | Enter the numbers of the intended controllers, for example `1,3`. |
| You want to find the controller for a particular device | Enter `pilot`, type its exact active RADIUS username, then confirm or select from the filtered list. |
| An address is missing or no sessions are active | Enter `manual`, then the full list of Wi-Fi NAS IPs separated by commas. |
| You want to select controllers later | Enter `later`. Run `make setup-ise` again when ready. |

If you defer, setup saves the connection details and credentials and continues with database and admin
setup. Accounting and enforcement stay in mock mode. The collector stays off and live activation is blocked
until you finish NAS selection. Resume setup before continuing to step 4.

After confirmation, setup saves the detected ISE build and patch with your selected NAS addresses.
It preserves the saved selection on subsequent runs. It writes `.env`, the ANC contract at
`data/ise-anc.json`, and the capture at `data/rsyslog/ise-raw.jsonl`. It saves the API credentials privately
and starts PostgreSQL and the collector. The initial configuration uses mock enforcement.

Setup uses the local address that routes to ISE for the collector. To use a dedicated logging interface,
pass its local address when running setup, for example `env ISE_SYSLOG_BIND=192.0.2.20 make setup-ise`.
The generated contract uses `operation-additional-data`. If your appliance documents `ErsAncEndpoint`,
use `env ISE_ANC_REQUEST_FORMAT=ers-anc-endpoint make setup-ise`.

### 4. Point ISE at the accounting collector

1. In ISE, open **Administration → System → Logging → Remote Logging Targets**. Add the middleware PC address printed by setup as a TCP target on port **5515**.
2. Under **Logging Categories**, send **RADIUS Accounting** to that target. Permit traffic on TCP 5515 from the ISE nodes that send the records.
3. On the NAS, enable periodic RADIUS Interim-Updates. Connect a pilot device for the accounting test. Generate traffic and check that the capture count increases as ISE sends accounting records.

   ```sh
   wc -l data/rsyslog/ise-raw.jsonl
   ```

### 5. Start the dashboard and verify accounting

```sh
make dev
```

Sign in as `admin`, then check **Endpoints** for the pilot device and **Subscribers** for its Wi-Fi account.
**Overview → Accounting input** shows the last read and the five-minute accounting interval. The worker
discovers endpoints on its shorter worker interval. [Local dashboard](http://127.0.0.1:8000/)

In a second terminal, check worker readiness after the first accounting read.

```sh
curl -fsS http://127.0.0.1:8000/ready
```

### 6. Create the pilot quota plan

1. Verify the dedicated ANC policy and the bandwidth profile it selects on the NAS. Clear any manual pilot
   assignment before preflight. [Prepare and test ISE](#prepare-and-test-ise)
2. Open **Policy library → New quota plan**. Select the existing ISE ANC policy and enter the allowance.
   For example, `0.05` GB gives the pilot a 50 MB allowance. For a daily pilot plan, choose **Daily**, set
   the policy timezone and local reset time, then save.
3. Under **Subscribers**, open the pilot account and select **Assign policy**. Choose the pilot plan.
   Leave the default plan unset while testing this one account.

### 7. Enable and verify live enforcement

Press Ctrl+C in the `make dev` terminal, then run the following from the same checkout.

```sh
make ise-live && make dev
```

Review the displayed NAS addresses. Press Enter for API checks alone, or enter an active pilot username
to also check session ownership and existing assignments for that account. Preflight reads the ISE
version, compatible ANC policies, MnT active session list and ANC endpoint assignments. The API checks
can pass with zero active sessions. They cannot verify a particular device or its bandwidth.

**A successful `make ise-live` saves live mode even if you skip the pilot.** For a read-only check
that leaves enforcement unchanged, use `.venv/bin/python -m bandwidth.cli ise-preflight` instead.

Generate pilot traffic and verify the assignment at the quota threshold, including a new device joining
the same account and policy removal at reset. After verifying the pilot, select **Use as default** in the
policy library if you want automatic enrollment. [Test the threshold, late join, and reset](#test-the-threshold-late-join-and-reset)

### 8. Start again after a reboot

```sh
cd "$HOME/Desktop/bandwidth-middleware"
sudo systemctl start docker && make dev
```

`make dev` starts PostgreSQL, applies migrations, starts the collector configured by setup, and runs the API and worker in the terminal.

### Troubleshoot setup

| Symptom | Check |
| --- | --- |
| ISE connection failure | Verify the HTTPS hostname, optional direct IP, and trusted PEM. |
| ISE returns HTTP 401 or 403 | Confirm the API credentials and ERS or MnT access for the step that failed. |
| Setup finds no NAS addresses | Enter `manual` with the correct Wi-Fi controller IPs or choose `later` and rerun setup with an active device. |
| The capture file stays empty | Check the ISE logging target, the RADIUS Accounting category, TCP 5515, and NAS Interim-Updates. |
| Capture grows but the pilot stays missing | Check **Overview → Accounting input** for errors or out-of-scope records. |
| Preflight finds an existing assignment | Clear the manual ANC assignment from the pilot device in ISE and rerun preflight. |

## Manual configuration and preflight

Copy [the ANC contract template](../integrations/ise.anc.contract.example.json) to `data/ise-anc.json`.
Set the ISE build and patch, the Huawei NAS addresses, and the request format. Define bandwidth rates in
the ISE authorization profile. Set these options in your private `.env`.

```dotenv
ISE_MODE=mock
ISE_LIVE_ADAPTER=cisco-ise-anc
ISE_BASE_URL=https://ise.example.com
# Optional when the appliance hostname cannot be resolved from this PC.
# ISE_CONNECT_IP=192.0.2.10
ISE_CA_BUNDLE=/absolute/path/to/ise-ca.pem
ISE_CONTRACT_FILE=/absolute/path/to/bandwidth-middleware/data/ise-anc.json
```

With the ANC adapter selected, accounting and endpoint sync accept reports from the `nas_ips` in this
contract, including in mock mode. Set the RADIUS NAS addresses shown in ISE accounting. **Overview →
Accounting input** counts reports skipped for NAS scope. Scope applies to new imports. Existing usage
remains recorded, and already tracked endpoint sessions age out at the configured timeout.

Save the API account once from the checkout. The command prompts for the password once and writes it to a
private file under `data/`. The library, preflight, and worker reuse it. If you already set both
`ISE_USERNAME` and `ISE_PASSWORD` in `.env`, they take precedence over the saved file.

```sh
uv run --locked --python 3.12 python -m bandwidth.cli ise-credentials --username ISE_API
```

To rotate saved credentials, rerun the command with `--replace`. Use `ISE_CREDENTIALS_FILE` in `.env` if
you store the file at a different private path.

Use the certificate hostname in `ISE_BASE_URL`. If it does not resolve from the middleware PC, set
`ISE_CONNECT_IP` to the actual ISE appliance IP. This works like `curl --resolve` for middleware requests
and still verifies the certificate against the hostname. The API account needs read
access to the ERS version, ANC policies and assignments, and MnT ActiveList. Live operation also requires
permission to apply and clear ANC assignments. Use an ERS Admin account for these writes. ISE performs the
needed session update as part of ANC.

```sh
uv run --locked --python 3.12 python -m bandwidth.cli ise-preflight --username 'pilot-user'
```

Preflight uses GET requests to check the policy definitions, the ANC inventory, and the pilot's active MACs
on configured NAS addresses. Clear any manual pilot assignment before running it. Omit `--username` and
its value to check ANC and MnT API access without an active pilot device.

In **Policy library → New quota plan**, select an existing **ISE ANC policy**. The list is read from ISE.
The quota plan stores the selected name, the allowance, and the reset schedule. Use **Use as default** on
the saved plan to enroll unassigned subscribers automatically. For plans using older `policy_name` or
`limited_rates` contract settings, select a policy in the library when you want to migrate that plan.

## Test the threshold, late join, and reset

1. With live mode enabled after preflight, assign one pilot username a small quota and select a reset schedule.
   Keep the default plan unset while testing with a capture containing other users.
2. Generate enough combined usage across two devices with the same username. Wait for the next usage
   import. Verify the assignment of both MACs in ISE and measure rates.
3. Join another device to the limited username. Once ISE reports its active session, verify its ANC
   assignment and speed. This check runs from the faster endpoint feed without a new quota calculation.
4. Disconnect one of the pilot devices and wait for the scheduled reset. Confirm that ISE clears all
   middleware-managed pilot assignments, including the offline device, and returns the active devices to
   their normal rates. Reconnect the offline device and verify its Normal profile.

When cumulative reports span a quota reset, the middleware estimates the split from time elapsed on each
side. Shorter NAS Interim-Update intervals narrow this estimate. A first report or a counter decrease has
no known start time and counts at the report timestamp.

The middleware verifies assignment and clear against the ISE ANC inventory. Verify actual speed on Huawei
during the pilot. Keep the configured ANC policies dedicated to this middleware. If changing appliances,
switching enforcement adapters, or ending a pilot, finish clearing the current quota assignments first.
