# Deployment

Prerequisites and deployment options for the Music Assistant Alexa skill service.

## Prerequisites

- An Amazon developer account: https://developer.amazon.com/en-US/docs/alexa/ask-overviews/create-developer-account.html
- Skill Access Management enabled for your developer account: [https://developer.amazon.com/alexa/console/ask/settings/access-management](https://developer.amazon.com/alexa/console/ask/settings/access-management)
  ![Skill Access Management](../assets/screenshots/skill-access-management.png)
- Home Assistant Supervisor for add-on deployment, or Docker and Docker Compose for standalone deployment
- Public HTTPS endpoints for the skill and audio streams; Nginx Proxy Manager can provide both

## Home Assistant add-on

Use [timlaing/music-assistant-alexa-api](https://github.com/timlaing/music-assistant-alexa-api) as the custom add-on repository. Install **Music Assistant Alexa API add-on** on an **aarch64** or **amd64** Home Assistant Supervisor installation.

1. Add `https://github.com/timlaing/music-assistant-alexa-api` in **Settings > Add-ons > Add-on Store > Repositories**.
2. Start the add-on and open **Web UI → Setup** through Home Assistant ingress. Edit application settings there; the old Supervisor options are retained only for one-time migration. The default locale is `en-US`, and an empty API password is generated and saved on startup.
3. Configure the public HTTPS endpoints described below, then follow [Skill Setup](SKILL_SETUP.md) to register LWA, connect Amazon and create or update your personal skill.
4. In Music Assistant's Alexa provider, set **API URL** to the add-on LAN base URL, such as `http://<HA-LAN-IP>:5000`, without `/ma`. Use the add-on API username and password for Basic Auth.

Use the companion repository’s [setup guide](https://github.com/timlaing/music-assistant-alexa-api#configuration) and [option reference](https://github.com/timlaing/music-assistant-alexa-api/blob/main/music-assistant-alexa-api/DOCS.md) for Supervisor deployment.

### Public HTTPS and Nginx Proxy Manager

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

### TLS and proxy checks

Use a publicly trusted HTTPS certificate for the skill and stream hosts. Check that Amazon and the Echo can reach these endpoints from outside your LAN. If a proxy's TLS settings prevent connection, allow TLS 1.2 while investigating; the automated add-on checks do not establish compatibility with every TLS/proxy configuration.

## Using Docker Compose (standalone)

For a standalone host, run the project with Docker Compose. This will build and start the Alexa skill container with required environment variables, secrets, and a persistent private deployment volume.

1. Ensure [docker-compose.yml](../docker-compose.yml) is present and edit environment variables as needed (e.g., `SKILL_HOSTNAME`, `MA_HOSTNAME`, `PORT`). See [Configuration](CONFIGURATION.md) for details on each variable.
2. Create `./secrets/app_username.txt` and `./secrets/app_password.txt` to provide `APP_USERNAME` and `APP_PASSWORD` for basic authentication of the web UI and API. Also create `./secrets/lwa_client_secret.txt`: put your Login with Amazon client secret in it, or create an empty file if you will enter the secret later through Setup. Compose requires all three declared secret files to exist, even when you do not use the deployment wizard.
3. Persist `./deployment_data:/data` for private deployment credentials/progress. Register Login with Amazon and configure the client ID and secret, then register the generated callback as described in [Skill Setup](SKILL_SETUP.md).
4. Start the service:

   ```sh
   docker compose up -d
   ```

5. The service will be available at `http://localhost:5000` (or the IP/port you configured).
6. For standalone Docker, open `/setup` and authenticate with app credentials; for the maintained add-on use Home Assistant ingress with no second login. Connect Amazon, explicitly select your existing personal skill (or request creation), review the configuration and deploy. Amazon returns through `/ma-alexa-skill/setup/oauth/callback`, and the original wizard completes the connection automatically. See [Skill Setup](SKILL_SETUP.md).

The wizard is available in stable **1.3.0**. The maintainer confirmed it was tested and working on 4 October 2026. Login with Amazon security-profile registration is a one-time manual prerequisite; the skill configuration pages are populated through the management API afterwards. The bundled Compose file builds this checkout so it includes this implementation rather than an upstream image.

For the older manual Alexa Developer Console flow (including screenshots), see [Manual Setup](SETUP_MANUAL.md).

## Using `docker run`

Build this checkout to include the setup wizard. This standalone Dockerfile has not been validated by the maintained add-on container checks. Set the Login with Amazon options and persist `/data` as described in [Skill Setup](SKILL_SETUP.md).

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

## Validation and release status

Stable **1.2.0** includes merged [add-on PR #28](https://github.com/timlaing/music-assistant-alexa-api/pull/28), application fixes in [skill PR #1](https://github.com/timlaing/music-assistant-alexa-skill/pull/1) and the [publication repair](https://github.com/timlaing/music-assistant-alexa-api/pull/29):

- Optional `ma_api_url` (normally `http://<MA-LAN-IP>:8095`) and `ma_api_token` for mapped voice controls. These control API credentials are separate from the public stream URL and are unnecessary for basic playback.
- `/devices` maps each opaque Alexa device ID to the actual MA `player_id`, rather than its display name. Next, previous and start-over route to MA; pause, stop and resume also synchronize mapped players, with one-shot suppression of commands echoed back by MA.
- Device mappings persist at `/data/device_players.json` in the maintained add-on (standalone deployments should set and persist `DEVICE_MAPPING_PATH`), deployment credentials/progress at `/data/skill-deployment.json`, and legacy ASK credentials at `/root/.ask` (or `ASK_CREDENTIALS_DIR`).
- `enable_apl` defaults to `false`; enable it for Echo Show artwork and controls. `skip_url_validation` defaults to `false`; skipping the local check does not remove Alexa's need for a reachable HTTPS stream.
- Internal service port **5000** remains fixed when changing the host port mapping. `/health` provides unauthenticated process liveness; status pages and APIs use the configured credentials.

Version 1.2.0 passed 46 combined application/add-on tests and HTTP, concurrency and shutdown checks in ARM64 and AMD64 add-on containers, plus CI lint, CodeQL and image builds. On 3 October 2026 the maintainer confirmed playback on a real Alexa device with NPM. This covers the tested installation, not every device or optional feature; the standalone Docker image and bundled development wrapper were not validated by those checks.

### Migration release compatibility

Stable 1.3.0 keeps the legacy Supervisor schema with migration-only labels to preserve existing configuration during upgrade. Settings are imported once into `/data/app-settings.json`; all subsequent edits belong in ingress Setup. Later edits to the legacy fields are ignored. The obsolete AWS region option remains removed. Remove this temporary compatibility schema only in a later release once migration is verified.
