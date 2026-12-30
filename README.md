# Music Assistant Alexa Skill

[![Test](https://github.com/timlaing/music-assistant-alexa-skill/actions/workflows/test.yml/badge.svg)](https://github.com/timlaing/music-assistant-alexa-skill/actions/workflows/test.yml)
[![Docker](https://github.com/timlaing/music-assistant-alexa-skill/actions/workflows/docker-ghcr.yml/badge.svg)](https://github.com/timlaing/music-assistant-alexa-skill/actions/workflows/docker-ghcr.yml)
[![License](https://img.shields.io/badge/license-Amazon%20Software%20License%201.0-blue.svg)](LICENSE)

[![Lines of Code](https://sonarcloud.io/api/project_badges/measure?project=timlaing_music-assistant-alexa-skill&metric=ncloc)](https://sonarcloud.io/summary/new_code?id=timlaing_music-assistant-alexa-skill)
[![Duplicated Lines (%)](https://sonarcloud.io/api/project_badges/measure?project=timlaing_music-assistant-alexa-skill&metric=duplicated_lines_density)](https://sonarcloud.io/summary/new_code?id=timlaing_music-assistant-alexa-skill)
[![Coverage](https://sonarcloud.io/api/project_badges/measure?project=timlaing_music-assistant-alexa-skill&metric=coverage)](https://sonarcloud.io/summary/new_code?id=timlaing_music-assistant-alexa-skill)

[![Vulnerabilities](https://sonarcloud.io/api/project_badges/measure?project=timlaing_music-assistant-alexa-skill&metric=vulnerabilities)](https://sonarcloud.io/summary/new_code?id=timlaing_music-assistant-alexa-skill)
[![Security Rating](https://sonarcloud.io/api/project_badges/measure?project=timlaing_music-assistant-alexa-skill&metric=security_rating)](https://sonarcloud.io/summary/new_code?id=timlaing_music-assistant-alexa-skill)
[![Maintainability Rating](https://sonarcloud.io/api/project_badges/measure?project=timlaing_music-assistant-alexa-skill&metric=sqale_rating)](https://sonarcloud.io/summary/new_code?id=timlaing_music-assistant-alexa-skill)
[![Reliability Rating](https://sonarcloud.io/api/project_badges/measure?project=timlaing_music-assistant-alexa-skill&metric=reliability_rating)](https://sonarcloud.io/summary/new_code?id=timlaing_music-assistant-alexa-skill)
[![Quality Gate Status](https://sonarcloud.io/api/project_badges/measure?project=timlaing_music-assistant-alexa-skill&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=timlaing_music-assistant-alexa-skill)
[![Code Smells](https://sonarcloud.io/api/project_badges/measure?project=timlaing_music-assistant-alexa-skill&metric=code_smells)](https://sonarcloud.io/summary/new_code?id=timlaing_music-assistant-alexa-skill)
[![Bugs](https://sonarcloud.io/api/project_badges/measure?project=timlaing_music-assistant-alexa-skill&metric=bugs)](https://sonarcloud.io/summary/new_code?id=timlaing_music-assistant-alexa-skill)
[![Technical Debt](https://sonarcloud.io/api/project_badges/measure?project=timlaing_music-assistant-alexa-skill&metric=sqale_index)](https://sonarcloud.io/summary/new_code?id=timlaing_music-assistant-alexa-skill)

This project provides the Alexa skill service for Music Assistant, with a Flask API and a personal-skill deployment wizard.

For Home Assistant Supervisor, use the maintained [Music Assistant Alexa API add-on](https://github.com/timlaing/music-assistant-alexa-api). This skill repository contains the application; the companion repository packages and configures it for Home Assistant.

## How to Run

#### Prerequisites

- An Amazon developer account: https://developer.amazon.com/en-US/docs/alexa/ask-overviews/create-developer-account.html
- Skill Access Management enabled for your developer account: [https://developer.amazon.com/alexa/console/ask/settings/access-management](https://developer.amazon.com/alexa/console/ask/settings/access-management)
  ![Skill Access Management](assets/screenshots/skill-access-management.png)
- Home Assistant Supervisor for add-on deployment, or Docker and Docker Compose for standalone deployment
- Public HTTPS endpoints for the skill and audio streams; Nginx Proxy Manager can provide both

### 1. Using Docker Compose (standalone)

For a standalone host, run the project with Docker Compose. This will build and start the Alexa skill container with required environment variables, secrets, and a persistent private deployment volume.

#### Steps:

1. Ensure `docker-compose.yml` is present and edit environment variables as needed (e.g., `SKILL_HOSTNAME`, `MA_HOSTNAME`, `PORT`). See the [Environment Variables](#environment-variables) section below for details on each variable.
2. Create `./secrets/app_username.txt` and `./secrets/app_password.txt` to provide `APP_USERNAME` and `APP_PASSWORD` for basic authentication of the web UI and API. Also create `./secrets/lwa_client_secret.txt`: put your Login with Amazon client secret in it, or create an empty file if you will enter the secret later through Setup. Compose requires all three declared secret files to exist, even when you do not use the deployment wizard.
3. Persist `./deployment_data:/data` for private deployment credentials/progress. Register Login with Amazon and configure the client ID and secret, then register the generated callback as described in the [Skill Setup](#skill-setup).
4. Start the service:

   ```sh
   docker compose up -d
   ```

5. The service will be available at `http://localhost:5000` (or the IP/port you configured).
6. For standalone Docker, open `/setup` and authenticate with app credentials; for the maintained add-on use Home Assistant ingress with no second login. Connect Amazon, explicitly select your existing personal skill (or request creation), review the configuration and deploy. Amazon returns through `/ma-alexa-skill/setup/oauth/callback`, and the original wizard completes the connection automatically. See the [Skill Setup](#skill-setup).

The wizard is available in stable **1.3.0**. The maintainer confirmed it was tested and working on 4 October 2026. Login with Amazon security-profile registration is a one-time manual prerequisite; the skill configuration pages are populated through the management API afterwards. The bundled Compose file builds this checkout so it includes this implementation rather than an upstream image.

### 2. Home Assistant add-on

Use [timlaing/music-assistant-alexa-api](https://github.com/timlaing/music-assistant-alexa-api) as the custom add-on repository. Install **Music Assistant Alexa API add-on** on an **aarch64** or **amd64** Home Assistant Supervisor installation.

1. Add `https://github.com/timlaing/music-assistant-alexa-api` in **Settings > Add-ons > Add-on Store > Repositories**.
2. Start the add-on and open **Web UI → Setup** through Home Assistant ingress. Edit application settings there; the old Supervisor options are retained only for one-time migration. The default locale is `en-US`, and an empty API password is generated and saved on startup.
3. Configure the public HTTPS endpoints described below, then follow [Skill Setup](#skill-setup) to register LWA, connect Amazon and create or update your personal skill.
4. In Music Assistant's Alexa provider, set **API URL** to the add-on LAN base URL, such as `http://<HA-LAN-IP>:5000`, without `/ma`. Use the add-on API username and password for Basic Auth.

Use the companion repository’s [setup guide](https://github.com/timlaing/music-assistant-alexa-api#configuration) and [option reference](https://github.com/timlaing/music-assistant-alexa-api/blob/main/music-assistant-alexa-api/DOCS.md) for Supervisor deployment.

#### Public HTTPS and Nginx Proxy Manager

| Address                       | Proxy upstream            | Add-on option    |
| ----------------------------- | ------------------------- | ---------------- |
| `https://alexa.example.com`   | `http://<HA-LAN-IP>:5000` | `skill_hostname` |
| `https://streams.example.com` | `http://<MA-LAN-IP>:8097` | `ma_hostname`    |

Expose NPM's HTTPS port **443** to the internet; keep add-on **5000** and Music Assistant stream **8097** internal. Alexa needs public HTTPS access to both the skill and the audio, including on APL devices. Direct internet forwarding of the application ports is unnecessary. Use publicly trusted TLS certificates, and allow signed Alexa POST requests through the public skill proxy without an additional NPM login or access list.

For a shared public hostname, configure these NPM custom locations. Stream routes preserve their full paths; the skill route strips its prefix.

| NPM location       | Forward to                | Path handling                                         | When needed                                                                 |
| ------------------ | ------------------------- | ----------------------------------------------------- | --------------------------------------------------------------------------- |
| `/ma-alexa-skill/` | `http://<HA-LAN-IP>:5000` | Strip `/ma-alexa-skill/`; forward to the add-on root. | Skill requests and Amazon setup callback.                                   |
| `/flow/`           | `http://<MA-LAN-IP>:8097` | Preserve the full path.                               | Music Assistant queue streams.                                              |
| `/pluginsource/`   | `http://<MA-LAN-IP>:8097` | Preserve the full path.                               | Plugin audio streams using this route.                                      |
| `/source/`         | `http://<MA-LAN-IP>:8097` | Preserve the full path.                               | Live sources, including iPhone audio via AirPlay Receiver.                  |
| `/announcement/`   | `http://<MA-LAN-IP>:8097` | Preserve the full path.                               | Announcement audio using this route.                                        |
| `/imageproxy/`     | `http://<MA-LAN-IP>:8097` | Preserve the full path.                               | Music Assistant artwork.                                                    |
| `/alexa/`          | `http://<HA-LAN-IP>:5000` | Preserve the full path, including `/alexa/intents`.   | Only if Music Assistant's Alexa provider API URL uses this public hostname. |
| `/ma/`             | `http://<HA-LAN-IP>:5000` | Preserve the full path, including `/ma/push-url`.     | Only if Music Assistant's Alexa provider API URL uses this public hostname. |

A dedicated stream hostname forwarding all paths to **8097** already covers the stream locations and needs no extra custom locations. A dedicated add-on hostname forwarding all paths to **5000** already covers `/alexa/` and `/ma/`; keep the core `/ma-alexa-skill/` route for the Amazon setup callback. `/status` and `/setup` are provided through Home Assistant ingress and need no public NPM locations.

If Music Assistant connects directly to the add-on LAN API URL, `/alexa/` and `/ma/` proxy locations are unnecessary. If it connects through the public proxy instead, set its Alexa provider **API URL** to the hostname's base URL (for example, `https://music.example.com`, without `/ma` or `/ma-alexa-skill`). Use the add-on API credentials in its Basic Auth fields and avoid an additional NPM authentication layer on these API locations. The optional Music Assistant control API on **8095** is separate from these routes.

The add-on supports a public audio URL path prefix without duplicating it when rewriting stream URLs. Changing the Supervisor host port mapping does not change internal port **5000**; adjust NPM's forwarding port and the LAN API URL to match the host mapping.

If a live stream returns 404, compare the same path through the public HTTPS hostname and directly against the internal Music Assistant stream server while the iPhone is actively streaming. Internal success with a public 404 points to proxy routing; a 404 from both requires investigation of the Music Assistant stream URL. The maintainer confirmed successful iPhone-to-Alexa playback on 6 October 2026 after adding `/source/` and correcting the NPM configuration. This confirms the tested installation, rather than every live-source configuration.

#### 1.2.0 features and validation

Stable **1.2.0** includes merged [add-on PR #28](https://github.com/timlaing/music-assistant-alexa-api/pull/28), application fixes in [skill PR #1](https://github.com/timlaing/music-assistant-alexa-skill/pull/1) and the [publication repair](https://github.com/timlaing/music-assistant-alexa-api/pull/29):

- Optional `ma_api_url` (normally `http://<MA-LAN-IP>:8095`) and `ma_api_token` for mapped voice controls. These control API credentials are separate from the public stream URL and are unnecessary for basic playback.
- `/devices` maps each opaque Alexa device ID to the actual MA `player_id`, rather than its display name. Next, previous and start-over route to MA; pause, stop and resume also synchronize mapped players, with one-shot suppression of commands echoed back by MA.
- Device mappings persist at `/data/device_players.json`, deployment credentials/progress at `/data/skill-deployment.json`, and legacy ASK credentials at `/data/.ask`.
- `enable_apl` defaults to `false`; enable it for Echo Show artwork and controls. `skip_url_validation` defaults to `false`; skipping the local check does not remove Alexa's need for a reachable HTTPS stream.
- Internal service port **5000** remains fixed when changing the host port mapping. `/health` provides unauthenticated process liveness; status pages and APIs use the configured credentials.

Version 1.2.0 passed 46 combined application/add-on tests and HTTP, concurrency and shutdown checks in ARM64 and AMD64 add-on containers, plus CI lint, CodeQL and image builds. On 3 October 2026 the maintainer confirmed playback on a real Alexa device with NPM. This covers the tested installation, not every device or optional feature; the standalone Docker image and bundled development wrapper were not validated by those checks.

### 3. Using `docker run`

Build this checkout to include the setup wizard. This standalone Dockerfile has not been validated by the maintained add-on container checks. Set the Login with Amazon options and persist `/data` as described in the [Skill Setup](#skill-setup).

```sh
docker build -t music-assistant-skill:local .
docker run --rm \
    -p 5000:5000 \
    -e SKILL_HOSTNAME=https://alexa.example.com/ \
    -e MA_HOSTNAME=ma.example.com \
    -e APP_USERNAME=/run/secrets/APP_USERNAME \
    -e APP_PASSWORD=/run/secrets/APP_PASSWORD \
    -e LWA_CLIENT_ID=YOUR_CLIENT_ID \
    -e LWA_CLIENT_SECRET=/run/secrets/LWA_CLIENT_SECRET \
    -e SKILL_DEPLOYMENT_PATH=/data/skill-deployment.json \
    -e PORT=5000 \
    -e LOCALE=en-US \
    -v "$(pwd)/ask_data:/root/.ask" \
    -v "$(pwd)/deployment_data:/data" \
    -v "$(pwd)/secrets/lwa_client_secret.txt:/run/secrets/LWA_CLIENT_SECRET:ro" \
    -v "$(pwd)/secrets/app_username.txt:/run/secrets/APP_USERNAME:ro" \
    -v "$(pwd)/secrets/app_password.txt:/run/secrets/APP_PASSWORD:ro" \
    music-assistant-skill:local
```

Notes:

- Adjust `SKILL_HOSTNAME` to the public HTTPS host you'll use in the skill manifest.
- The `ask_data` volume preserves legacy CLI credentials. The new wizard uses its own OAuth client and requires a persistent `/data` volume.
- Mounting files into `/run/secrets` is a simple way to provide secrets for local testing; for production use Docker secrets or your platform's secret manager.

## Skill Setup

Create or update your personal Alexa development skill through the **Setup** page. You do not need to manually create the skill, import interaction-model JSON, configure interfaces or build it in the Alexa Developer Console. One-time **Login with Amazon (LWA) security-profile registration** is still required.

1. Configure the public HTTPS skill and audio routes in the NPM table above, then start the add-on. Open **Web UI** in Home Assistant and select **Set up personal Alexa skill →** on the status page. Setup uses Home Assistant ingress with no separate app login. For standalone Docker, open `/setup` and sign in with the app credentials.
2. In **Application settings**, enter the public audio URL and save. In **Credentials**, set or reveal the API username/password that Music Assistant will use. The public skill endpoint defaults to the audio URL's origin plus `/ma-alexa-skill/`; use **Skill setup → Advanced skill settings** only if you need to override it.
3. In **Connect to Amazon**, follow the registration instructions and open the linked [Login with Amazon console](https://developer.amazon.com/loginwithamazon/console/site/lwa/overview.html). Create a security profile with the Amazon developer account associated with your Echo devices. Copy the page's generated **Amazon callback URL** into the profile's **Web Settings → Allowed Return URLs**. It uses `https://<public-host>/ma-alexa-skill/setup/oauth/callback` and the existing skill proxy route.
4. Copy the profile's **Client ID** and **Client Secret** into **Connect to Amazon**, select **Save Amazon settings**, then **Connect**. Approve Amazon access and return to Setup; the connection finishes automatically. Allow pop-ups, or use **Continue to Amazon sign-in** if the window does not open. A green tick confirms connection.
5. In **Skill setup**, select the developer account and your existing personal skill, or explicitly choose **Create a new personal skill**. Set the Echo's locale and optional Echo Show display. Under **Advanced skill settings**, choose **Trusted** for a normal CA-issued certificate such as NPM Let's Encrypt, **Trusted sub-domain** for a wildcard certificate, or **File** for a self-signed development certificate with a public PEM upload. Select **Save skill settings**.
6. Select **Review settings**, check the skill ID/name, endpoint, locale, certificate and display preference, then select **Deploy approved settings**. The app configures the skill, imports/builds the voice model, applies the add-on icon and enables development testing. Saving settings alone does not deploy them. This creates a personal development skill; it does not publish it to the Alexa Skills Store.
7. In Music Assistant's Alexa provider, set **API URL** to `http://<HA-LAN-IP>:5000` (without `/ma`) and copy the API credentials from Setup. Return to **Status** to check URL reachability, then start playback in Music Assistant and test your Echo using the skill's displayed invocation name.

The callback and audio must be publicly reachable; Home Assistant's Setup and Status pages remain private through ingress. For standalone deployment, use your container's API address instead of the add-on LAN address.

### Environment Variables

For stable **1.3.0**, edit application settings on `/setup`; standalone environment variables are bootstrap defaults until the first web save. Persist `/data/app-settings.json` (or set `APP_SETTINGS_PATH`). Home Assistant add-on users use ingress Setup instead of the add-on Configuration tab. Existing available legacy values migrate once; saved web settings take precedence after restarts. Secrets stay masked, blank inputs retain them, and Credentials provides an explicit API-password reveal for connecting Music Assistant. The callback is derived from the skill endpoint origin; saving does not deploy to Amazon. The unused AWS region setting has been removed.

| Variable              |        Required         |              Default               | Description                                                                                                                                                                                                                                                                                                  |
| --------------------- | :---------------------: | :--------------------------------: | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `SKILL_HOSTNAME`      |           No            | `MA_HOSTNAME` + `/ma-alexa-skill/` | Must be a full publicly reachable HTTPS URL (example: `https://alexa.example.com/`). Should proxy to your open port on this container (port **5000** by default). Public hostname used in the Alexa skill manifest and to validate the skill endpoint.                                                       |
| `MA_HOSTNAME`         | Yes for LAN stream URLs |                 —                  | Public HTTPS hostname for streams (example: `streams.example.com`, without a scheme), proxied to Music Assistant stream port **8097**. Alexa needs public streams on both screenless and APL devices. The maintained add-on also accepts a full HTTPS base URL in its setup-page `ma_hostname` setting.      |
| `APP_USERNAME`        |      Yes for setup      |                 —                  | Username for the web UI and API basic authentication. In Docker Compose this is provided via a Docker secret (`/run/secrets/APP_USERNAME`) pointing to `./secrets/app_username.txt`, or as a plain env var when not using secrets.                                                                           |
| `APP_PASSWORD`        |      Yes for setup      |                 —                  | Password for the web UI and API basic authentication. Can be supplied as a Docker secret file or plain env var.                                                                                                                                                                                              |
| `PORT`                |           No            |               `5000`               | Port the app lives at. Ensure the `ports` mapping in [docker-compose.yml](docker-compose.yml) matches this value.                                                                                                                                                                                            |
| `WAITRESS_THREADS`    |           No            |                `8`                 | Worker thread count for the Waitress WSGI server used when running `app.py` outside debug mode.                                                                                                                                                                                                              |
| `DEBUG_PORT`          |           No            |               `5678`               | Remote debug port (if you enable remote debugging).                                                                                                                                                                                                                                                          |
| `LOCALE`              |           *No           |              `en-US`               | ***REQUIRED** if your device is not configured for en-US. Skill locale used by the setup and interaction model operations (examples: `en-US`, `en-GB`, `de-DE`).                                                                                                                                             |
| `TZ`                  |           No            |               `UTC`                | Container timezone (example: `America/Chicago`) to make logs/timestamps match your locale.                                                                                                                                                                                                                   |
| `SKIP_URL_VALIDATION` |           No            |              `false`               | Skip server-side HEAD/GET validation of the rewritten stream URL before sending it to the Echo. Useful when the skill container cannot reach the external stream URL due to Docker network routing (e.g., macvlan isolation, custom outbound firewall rules).                                                |
| `ENABLE_APL`          |           No            |              `false`               | Enable rich APL rendering (cover art, title, progress, on-screen playback controls) alongside native `AudioPlayer.Play` on Echo Show and other APL-capable devices. Disabled by default; set to `true` to opt into screen rendering and live metadata refresh on supported devices.                          |
| `MA_API_URL`          |           *No           |                 —                  | Needed for mapped MA voice controls. Base URL of the Music Assistant control API (normally `http://<MA-LAN-IP>:8095`), used to send commands to the MA player paired with the requesting Echo (see [Device Mapping](#device-mapping) below).                                                                 |
| `MA_API_TOKEN`        |           *No           |                 —                  | ***REQUIRED** alongside `MA_API_URL` if your MA server enforces authentication. A long-lived token created via MA's own auth flow (`auth/token/create`). Can be provided as a Docker secret the same way as `APP_PASSWORD`.                                                                                  |
| `MA_ARTWORK_ORIGIN`   |           No            |                 —                  | Optional exact origin of Music Assistant's `/imageproxy/` artwork (for example `http://<MA-LAN-IP>:8097`), used only when the proxy runs on a separate host or a non-default port. Set it in the add-on environment if needed; otherwise the API URL and documented proxy port **8097** identify MA artwork. |

**Secrets and persistence**

- The example [docker-compose.yml](docker-compose.yml) demonstrates using Docker secrets for `APP_USERNAME` and `APP_PASSWORD` (files in `./secrets`). When using Docker secrets, the container environment will contain the path to the secret file (for example `/run/secrets/APP_PASSWORD`) and the service reads the file content.
- Persist `/data` for the new setup wizard. Legacy ASK credentials in `/root/.ask` belong to another OAuth client and do not skip the new browser connection.

**Notes on values**

- `SKILL_HOSTNAME` must refer to a public HTTPS endpoint reachable by Amazon; it is embedded in the skill manifest and used for endpoint validation.
- If you override `PORT` or `DEBUG_PORT`, update the `ports` mapping in [docker-compose.yml](docker-compose.yml) accordingly (host:container).

## Voice commands

Every locale’s voice model uses the invocation name **music assistant** — the same name Music Assistant addresses when it starts or pauses playback on its own:

| Command                                                                    | Behavior                                                                  |
| -------------------------------------------------------------------------- | ------------------------------------------------------------------------- |
| Alexa, ask Music Assistant to play Teardrop                                | Find a song and start a similar-song mix                                  |
| Alexa, ask Music Assistant to play One by Metallica                        | Match the song title and artist                                           |
| Alexa, ask Music Assistant to play songs by Linkin Park                    | Queue the artist's tracks                                                 |
| Alexa, ask Music Assistant to play the album Hybrid Theory                 | Queue an album in order                                                   |
| Alexa, ask Music Assistant to play the album One More Light by Linkin Park | Match the album title and artist                                          |
| Alexa, ask Music Assistant to play my playlist Favorites                   | Play a library playlist                                                   |
| Alexa, ask Music Assistant to play the audiobook Papis Pony                | Find an audiobook or audio drama in the provider catalogue and play it    |
| Alexa, ask Music Assistant to play music                                   | Pick a random recommended song and start a mix from it                    |
| Alexa, ask Music Assistant to play similar songs                           | Replace the upcoming tracks with a mix based on the current song          |
| Alexa, ask Music Assistant to play Teardrop by Massive Attack next         | Play a song right after the current one; a running mix continues after it |
| Alexa, ask Music Assistant to add this song to my favorites                | Heart the current song in Music Assistant                                 |
| Alexa, ask Music Assistant to remove this song from my favorites           | Remove the heart from the current song                                    |
| Alexa, ask Music Assistant to add this song to my library                  | Save the current song to the Music Assistant library                      |
| Alexa, ask Music Assistant to remove this song from my library             | Remove the current song from the Music Assistant library                  |
| Alexa, ask Music Assistant to play my favorites                            | Play your favorite songs, shuffled                                        |
| Alexa, ask Music Assistant to resume music                                 | Continue this Echo's queue where it stopped, if it still has songs        |
| Alexa, ask Music Assistant to shuffle this album / playlist                | Shuffle the remaining tracks once, without turning on shuffle mode        |
| Alexa, ask Music Assistant what is playing / what is next                  | Announce the current or next song                                         |
| Alexa, ask Music Assistant what played before this                         | Announce the previous queue entry                                         |
| Alexa, ask Music Assistant to start radio                                  | Resume this Echo's current or last station, or pick a random saved one    |
| Alexa, ask Music Assistant to start BBC Radio 6 Music                      | Start a station saved in the Music Assistant radio library                |
| Alexa, ask Music Assistant to change to next / previous station            | Move through saved stations alphabetically, only while radio is playing   |

### German audiobook dialogue

The German (`de-DE`) model supports both a direct request and a two-turn dialogue. For example:

- `Alexa, sage Music Assistant, spiele das Hörspiel Bibi und Tina Folge 23.`
- `Alexa, sage Music Assistant, spiele das Hörspiel.` Alexa asks `Welches Hörspiel möchtest du hören?`; reply with a title or a series and episode number. The skill searches the mapped user's audiobook catalogue without requiring a previously saved playlist or favorite.

To make this easier to say, create an Alexa routine:

1. Set the voice trigger to `Hörspiel Kiste`.
2. Add a custom action with the text `Sage Music Assistant, spiele das Hörspiel` (without the wake word).
3. Select the Echo you speak to as the execution device, if available in your Alexa app. This allows one routine to use the requesting device's existing player and user mapping.

After updating the skill software, redeploy the existing personal skill using Setup → Review & deploy so Amazon builds the updated German interaction model. Keep the invocation name `music assistant` because Music Assistant's Alexa provider still uses it for playback. The routine is only a friendly voice trigger, not a second skill.

Audiobook voice requests select the beginning (schema 102 or newer) or the first chapter (older servers); use resume to continue the existing queue. Older servers need chapter metadata for chapter selection, so chapterless books may require a newer server for an explicit restart. The dialogue and routine have been verified on a real German Echo. Actual start latency can vary: the skill announces the selection, then Music Assistant provides a stream and Alexa starts playback. Use the Invocations page (`/invocations`) to distinguish search and playback delays. Per-device profile and history attribution must be verified with your own music provider.

## Basic Troubleshooting

### Status Page

`/status`

Returns local API health and the saved personal-skill deployment result, including verification time and selected ID. With no direct API connection, a legacy ASK CLI check is still available. The saved result is not a live Amazon status check. Open `/setup` to review and deploy again.

### Device Mapping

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

### TLS and proxy checks

Use a publicly trusted HTTPS certificate for the skill and stream hosts. Check that Amazon and the Echo can reach these endpoints from outside your LAN. If a proxy's TLS settings prevent connection, allow TLS 1.2 while investigating; the automated add-on checks do not establish compatibility with every TLS/proxy configuration.

---

See [COMPATIBILITY.md](COMPATIBILITY.md) for known supported devices, languages, and regions.

See [LIMITATIONS.md](LIMITATIONS.md) for known limitations.

See [DISCLAIMER.md](DISCLAIMER.md) for security concerns and development disclosures.

Standalone deployments can bootstrap Amazon credentials with `LWA_CLIENT_ID` and `LWA_CLIENT_SECRET`, and certificate selection with `SKILL_CERTIFICATE_TYPE`. Settings persist at `/data/app-settings.json` (`APP_SETTINGS_PATH` override), and deployment credentials/progress at `/data/skill-deployment.json` (`SKILL_DEPLOYMENT_PATH` override). Persist and protect `/data`; Home Assistant users edit these settings in Setup.

The maintained add-on exposes `/status` and `/setup` through Home Assistant ingress on private port 8099, with no app login. It blocks these pages on the external 5000 listener. Status also checks skill-health, stream-host and current-audio HTTPS reachability in the background; see the [Skill Setup](#skill-setup).

### Migration release compatibility

Stable 1.3.0 keeps the legacy Supervisor schema with migration-only labels to preserve existing configuration during upgrade. Settings are imported once into `/data/app-settings.json`; all subsequent edits belong in ingress Setup. Later edits to the legacy fields are ignored. The obsolete AWS region option remains removed. Remove this temporary compatibility schema only in a later release once migration is verified.
