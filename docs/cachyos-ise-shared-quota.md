# Cisco ISE 3.4 shared Wi-Fi quota pilot

Cisco ISE accounting totals usage by RADIUS username. The middleware assigns the enabled default plan to an
unassigned subscriber and requests the configured Limited speed when imported usage reaches the allowance.
Keep `ISE_MODE=mock` while setting up and verifying this pilot.

## Configure the shared authorization rule

1. In ISE, make a Limited authorization profile with the Huawei upload and download rate attributes supported
   by your network device. Use the same VLAN and access settings as the current Wi-Fi authorization.
2. Create a library condition via `POST /api/v1/policy/network-access/condition` with the
   [condition template](../integrations/ise.shared.condition.example.json). Use HTTPS, the trusted CA and an
   account authorized to edit ISE network access conditions. The template starts with a condition that can never
   match. Save its ISE UUID. Use this condition exclusively for the middleware's limited usernames.
3. In the ISE policy set for the Wi-Fi network, add one authorization rule above the normal Wi-Fi rule. Match
   the normal rule's Wi-Fi scope AND a reference to the library condition. Return the Limited profile and
   preserve any required VLAN, ACL or other authorization profiles. With the condition empty, the normal rule
   still applies. When testing, edit the condition through its library entry so the rule keeps its reference.
4. Add the pilot username to the condition, reauthenticate its active sessions, and measure the Limited speeds.
   Remove the username, reauthenticate, and verify normal service before allowing the worker to apply the rule.

From the middleware checkout, create the condition using your ISE hostname, CA file, and API username.

```sh
curl --fail-with-body --cacert /absolute/path/to/ise-ca.pem --user 'ise-api-account' \
  --json @integrations/ise.shared.condition.example.json \
  'https://ise.example.com/api/v1/policy/network-access/condition'
```

If you need to recover its UUID, read `GET /api/v1/policy/network-access/condition/condition-by-name/MW-Quota-Limited-Users`.

## Run the read-only preflight

Copy [the shared contract](../integrations/ise.shared.contract.example.json) to `data/ise-shared.json`. Replace
the condition UUID and NAS addresses with the values from your ISE deployment. Update the build and patch if
needed, and set the Normal and Limited profile names and rates to the tested values. The Normal profile name
must appear in the ordinary session result, and the Limited profile name must identify the rate-limited result.
Use the same rate pairs in the middleware plans.

Set these options in the private `.env` file.

```dotenv
ISE_MODE=mock
ISE_LIVE_ADAPTER=cisco-ise-shared
ISE_BASE_URL=https://ise.example.com
ISE_CA_BUNDLE=/absolute/path/to/ise-ca.pem
ISE_USERNAME=ise-api-account
ISE_PASSWORD="your-api-password"
ISE_CONTRACT_FILE=/absolute/path/to/bandwidth-middleware/data/ise-shared.json
```

Use the certificate hostname with DNS that resolves from the middleware PC. The account needs permission to read
the ERS version and ISE conditions and read MnT ActiveList and AuthStatus. Live operation also needs authorization
to update the shared condition and send MnT CoA.

Connect your pilot device and run:

```sh
uv run --locked --python 3.12 python -m bandwidth.cli ise-preflight --username 'pilot-user'
```

Preflight checks the appliance version, condition structure, and the actual profile for every matching pilot
session on the configured NAS addresses. It reads AuthStatus and matches the audit session ID from ActiveList.
If AuthStatus returns an empty list, confirm that ISE logs fresh successful authentications for those sessions
and that ActiveList includes their audit session IDs before enabling live operation.

## Test the quota trigger and restoration

1. In a fresh pilot database, create a small quota policy with the verified rate pairs and assign it to the
   pilot username. Leave the default plan unset during this test so you can reuse the accounting capture while
   enrolling just the pilot. Once the read-only preflight and manual ISE/Huawei test pass, set `ISE_MODE=live`
   and restart the middleware.
2. Connect two devices using the pilot username. Generate enough traffic to reach the **combined** quota, then
   wait for the accounting import. Check **Subscribers → History → Enforcement**, the condition's membership,
   and the selected profile in ISE. Measure the Limited speed on both devices and connect a third device with
   the same username to confirm that new sessions receive the same Limited profile.
3. Reset the quota in the subscriber's usage history. Confirm the username leaves the condition and the active
   sessions return to their normal profile and speed. If you stop the pilot while an account is limited, remove
   its condition entry and reauthenticate its active sessions from ISE.
4. For rollout, select an enabled default plan with the verified rates in the database that serves your Wi-Fi
   users. Unassigned subscribers receive it on their next accounting import.

The worker reads back the condition update, sends CoA type 2 to sessions that need reevaluation, and confirms
enforcement only when the active sessions report the expected profile. Accounts with no active sessions get the
condition change for their next login and stay pending until an active session can be checked.
