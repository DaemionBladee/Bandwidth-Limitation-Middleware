# Cisco ISE 3.4 ANC quota pilot

Usage is totaled by RADIUS username. At the quota threshold the worker applies the predefined ANC policy to
the account's active MACs. It also handles a device newly reported for an already-limited account as soon as
ISE lists the device's active session on a configured NAS. The quota reset clears assignments owned by the
middleware, including MACs that are offline. The regular ISE authorization policy supplies Normal access.

## Prepare and test ISE

1. Enable Adaptive Network Control in ISE. Under **Operations → Adaptive Network Control**, create a
   dedicated ANC policy such as `MW-Quota-Limited` with the `QUARANTINE` action. This action makes ISE
   reevaluate the session against your authorization rules. Configure matching authorization results in the
   existing Wi-Fi policy set so it keeps the intended access and applies the predefined Huawei rates.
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

## Configure and preflight the middleware

Copy [the ANC contract template](../integrations/ise.anc.contract.example.json) to `data/ise-anc.json`.
Set the ISE build and patch, the Huawei NAS addresses, and the request format. Each Limited rate pair in the
middleware maps to one dedicated, predefined ANC policy name. Set these options in your private `.env`.

```dotenv
ISE_MODE=mock
ISE_LIVE_ADAPTER=cisco-ise-anc
ISE_BASE_URL=https://ise.example.com
ISE_CA_BUNDLE=/absolute/path/to/ise-ca.pem
ISE_USERNAME=ise-api-account
ISE_PASSWORD="your-api-password"
ISE_CONTRACT_FILE=/absolute/path/to/bandwidth-middleware/data/ise-anc.json
```

Use the certificate hostname and ensure that it resolves from the middleware PC. The API account needs read
access to the ERS version, ANC policies and assignments, and MnT ActiveList. Live operation also requires
permission to apply and clear ANC assignments. ISE performs the needed session update as part of ANC.

```sh
uv run --locked --python 3.12 python -m bandwidth.cli ise-preflight --username 'pilot-user'
```

Preflight uses GET requests to check the policy definitions, the ANC inventory, and the pilot's active MACs
on configured NAS addresses. Clear any manual pilot assignment before running it.

## Test the threshold, late join, and reset

1. In the pilot database, assign one username a small quota with the tested Limited rate pair. Keep the
   default plan unset while testing with a capture containing other users. Apply the database migrations
   with `make dev`.
2. Set `ISE_MODE=live`, restart, and generate enough combined usage across two devices with the same
   username. Wait for the next usage import. Verify the assignment of both MACs in ISE and measure rates.
3. Join another device to the limited username. Once ISE reports its active session, verify its ANC
   assignment and speed. This check runs from the faster endpoint feed without a new quota calculation.
4. Disconnect one of the pilot devices and reset the allowance. Confirm that ISE clears all
   middleware-managed pilot assignments, including the offline device, and returns the active devices to
   their normal rates. Reconnect the offline device and verify its Normal profile.

The middleware verifies assignment and clear against the ISE ANC inventory. Verify actual speed on Huawei
during the pilot. Keep the configured ANC policies dedicated to this middleware. If changing appliances,
switching enforcement adapters, or ending a pilot, finish clearing the current quota assignments first.
