# Cisco ISE 3.4 native enforcement pilot on CachyOS

The native adapter moves one registered MAC between two static Cisco ISE endpoint groups. The ISE policy maps those groups to authorization profiles with the rate attributes your Huawei device supports. The worker requests reauthentication and checks that the active session reports the target profile. Use a dedicated test username and the Wi-Fi MAC the device actually uses on the pilot SSID.

## 1. Prepare the policy in ISE

1. Under **Administration → Identity Management → Groups → Endpoint Identity Groups**, create two pilot groups, for example `Middleware-Pilot-Normal` and `Middleware-Pilot-Limited`.
2. Under **Policy → Policy Elements → Results → Authorization → Authorization Profiles**, create two profiles that preserve the pilot’s intended VLAN and access. Give them the normal and limited rates supported by your Huawei model and software version. The API changes group membership. The authorization profiles carry the applicable RADIUS attributes.
3. Under **Policy → Policy Sets**, open the policy set for the **pilot SSID**. Add an authorization rule for each new endpoint group and return its matching profile. Place the two rules before the rule that would otherwise match the pilot. Limit the rules to the pilot SSID or NAS. Confirm that their order preserves the other clients’ policies.
4. Find the pilot endpoint in ISE by the client MAC. Assign it **statically** to the normal group. Record the endpoint UUID, both endpoint group UUIDs, the exact profile names, the NAS IP, and the ISE Policy Service Node that handles the session. The endpoint UUID identifies the database record, and the MAC identifies the device in Monitoring.
5. Enable the necessary ISE API services and use an approved account that can read ERS deployment information and endpoint details, update endpoints via ERS, and read sessions and send CoA via MnT. A read-only account is useful for inventory lookup. Verify the reauthentication type that reruns the policy for your Huawei deployment in ISE’s API reference.

If you need UUIDs, use the API references in ISE or read the ERS resources `/ers/config/endpoint?filter=mac.EQ.<MAC>` and `/ers/config/endpointgroup/name/<group>`. Use HTTPS, the appliance hostname on its certificate, and the trusted CA. The API references below show the resource model and calls. [Cisco ISE SDK](https://github.com/CiscoISE/ciscoisesdk) · [Cisco ISE Monitoring session references](https://github.com/CiscoISE/ansible-ise/tree/main/plugins/modules)

## 2. Enable the native adapter on CachyOS

Use an isolated pilot database and a native capture that contains only the authorized pilot’s accounting. Open the updated middleware checkout and create the local contract.

```fish
install -d -m 700 data
cp -n integrations/ise34.pilot.example.json data/ise34-pilot.json
chmod 600 data/ise34-pilot.json .env
printf 'ISE_CONTRACT_FILE="%s/data/ise34-pilot.json"\n' (pwd -P)
```

Edit `data/ise34-pilot.json` and replace the example values.

| Key | Enter |
| --- | --- |
| `version`, `patch` | Exact build and patch shown on the appliance. The example is build `3.4.0.608`, patch `7`. |
| `username`, `mac` | Exact accounting username and client Wi-Fi MAC for this pilot. |
| `nas_ip`, `psn_name` | Huawei NAS address and the ISE node name exactly as reported in Monitoring. |
| `endpoint_id` | ERS UUID for the endpoint with that MAC. |
| `reauth_type` | The verified numeric MnT CoA reauthentication type. |
| `profiles` | Exactly one `NORMAL` and one `LIMITED` entry. Use the policy rates in kbps, the exact ISE authorization profile names, and each static group’s UUID. |

Set these values in the private `.env` file. Keep the existing verified `ACCOUNTING_FILE` path and the pilot `DATABASE_URL`.

```dotenv
ACCOUNTING_SOURCE=cisco-ise-jsonl
ISE_MODE=live
ISE_LIVE_ADAPTER=cisco-ise-3.4
ISE_BASE_URL=https://your-ise-hostname
ISE_USERNAME=your-approved-live-api-account
ISE_PASSWORD="your-live-api-password"
ISE_CONTRACT_FILE="/absolute/path/to/your/checkout/data/ise34-pilot.json"
```

For an appliance signed by a private CA, also set `ISE_CA_BUNDLE` to the absolute path of the trusted PEM bundle. Use the shared ISE HTTPS origin that exposes both APIs. TLS verification stays enabled.

## 3. Run the pilot

1. Start the updated middleware and worker with `make dev` using the pilot database project. On the CachyOS setup that originally created the old PostgreSQL container, the equivalent startup command is `env COMPOSE_PROJECT_NAME=bandwidth-limitation-middleware-middleware make dev` if that project hosts the pilot database.
2. Connect the pilot device so ISE has an active session. Assign its subscriber a quota policy with the two exact rate pairs in the contract.
3. Generate enough traffic to exceed that single pilot quota and wait for a report to be read. Check that the requested state becomes **LIMITED**, the endpoint is in the limited group, and ISE reports the limited authorization profile for the active session. Check the applied rates on Huawei.
4. Reset the pilot allowance and confirm the reverse transition to **NORMAL**. If you need to stop the test, stop the worker, move the pilot endpoint back to its normal group in ISE, and reauthorize the pilot session using your site’s procedure.

The worker checks the build and patch and verifies the active pilot identity, MAC, NAS, and PSN before sending changes. It updates only the endpoint UUID in the contract. It checks the persisted group and active authorization as separate results, and confirms the requested profile only after readback. For an HTTP error, **Subscribers → History → Enforcement** shows the worker’s error. For example, a write HTTP 403 calls for checking permissions, and an HTTP 405 on the endpoint update calls for checking the ERS route and PATCH support for the installed build.
