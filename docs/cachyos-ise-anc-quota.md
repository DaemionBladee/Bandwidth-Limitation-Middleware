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

After installing the [CachyOS prerequisites](../README.md#set-up-on-cachyos), run these from a fresh checkout.

```sh
make setup-ise
make dev
```

Connect a pilot device to the intended Wi-Fi network before running setup. Enter its Wi-Fi username when prompted. Setup reads the NAS address from that account's active sessions in ISE and saves it in the contract. If ISE lists multiple NAS addresses for the account, choose the intended Wi-Fi NAS entries from the list. Setup reuses a valid existing contract in the checkout.

The setup asks for the ISE HTTPS hostname, direct connection IP if DNS is unavailable, API credentials, and a trusted PEM if required. It also asks for a local dashboard admin password when `admin` does not exist yet. It reads the ISE build and patch over HTTPS, creates the capture and contract files, saves the connection settings and credentials, and starts PostgreSQL and the syslog collector. The initial setup uses mock enforcement. Usage is imported every five minutes, with endpoint discovery on the worker interval.

Use the syslog target printed by setup in ISE. By default it uses the local address that routes to ISE. For a dedicated logging interface, run setup with `env ISE_SYSLOG_BIND=<local-IP> make setup-ise`. The listener uses TCP port 5515. Configure the remote target, RADIUS Accounting category, firewall access, and NAS Interim-Updates on your network. Follow the [native capture guide](cachyos-rsyslog-ise.md#2-capture-native-cisco-ise-syslog).

The generated contract uses `operation-additional-data`. If your appliance documents `ErsAncEndpoint`, start setup with `env ISE_ANC_REQUEST_FORMAT=ers-anc-endpoint make setup-ise`. Startup with `make dev` reuses the saved setup and starts the collector.

After validating capture and the pilot policy, run `make ise-live` with a connected pilot user and restart the middleware with `make dev`. The command saves live mode after a read-only preflight passes.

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
on configured NAS addresses. Clear any manual pilot assignment before running it.

In **Policy library → New quota plan**, select an existing **ISE ANC policy**. The list is read from ISE.
The quota plan stores the selected name, the allowance, and the reset schedule. Use **Use as default** on
the saved plan to enroll unassigned subscribers automatically. For plans using older `policy_name` or
`limited_rates` contract settings, select a policy in the library when you want to migrate that plan.

## Test the threshold, late join, and reset

1. In the pilot database, assign one username a small quota and select a reset schedule. Keep the
   default plan unset while testing with a capture containing other users. Apply the database migrations
   with `make dev`.
2. Set `ISE_MODE=live`, restart, and generate enough combined usage across two devices with the same
   username. Wait for the next usage import. Verify the assignment of both MACs in ISE and measure rates.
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
