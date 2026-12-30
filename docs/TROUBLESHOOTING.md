# Troubleshooting

## Status page

`/status`

Returns local API health and the saved personal-skill deployment result, including verification time and selected ID. With no direct API connection, a legacy ASK CLI check is still available. The saved result is not a live Amazon status check. Open `/setup` to review and deploy again.

## Device mapping

`/devices`

Alexa's Custom Skill API only exposes an opaque, per-skill device id in each request — there is no way to resolve it to a friendly device name or to a Music Assistant player. This page lets you pair each Echo's device id with the corresponding MA `player_id` so voice controls can be routed to the right player. To pair a new device: trigger any voice command from it (e.g. "next"), reload this page (it lists every device id seen in the current session), then enter the matching MA player_id.

Optionally select a **Music Assistant user** on the same device mapping.
The bridge token must have permission to list and impersonate MA users
(API schema 35 or newer). Search, audiobook and playlist selection, favorite
playback and new queue items then use that user's context. Unassigned devices
retain the bridge account. Existing assignments are retained when the user
list is unavailable if no new user ID is submitted. The devices page offers a raw user-ID input during outages; the user and player permissions are checked before any scoped voice operation. A user assignment requires a player. An unavailable or disabled mapped user is not replaced
with the bridge user. For mapped users, recommendations use their filtered
library; adding/removing favorites or library items via voice is unavailable
with the current client API.

Next, Previous and StartOver route to the mapped MA player. Pause, Stop and Resume retain Alexa-side playback control and also synchronize the mapped MA player when MA control credentials are configured. One-shot echo suppression prevents commands spoken back by the MA `alexa` player provider through `alexapy` from being sent to MA again. Basic playback does not require MA control credentials. Persist `DEVICE_MAPPING_PATH` for standalone deployments; the maintained add-on uses `/data/device_players.json`.

## TLS and proxy checks

Use a publicly trusted HTTPS certificate for the skill and stream hosts. Check that Amazon and the Echo can reach these endpoints from outside your LAN. If a proxy's TLS settings prevent connection, allow TLS 1.2 while investigating; the automated add-on checks do not establish compatibility with every TLS/proxy configuration. See the [public HTTPS and proxy guide](DEPLOYMENT.md#public-https-and-nginx-proxy-manager) for route details.
