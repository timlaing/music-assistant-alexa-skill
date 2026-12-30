# Music Assistant Alexa Skill

[![Test](https://github.com/timlaing/music-assistant-alexa-skill/actions/workflows/test.yml/badge.svg)](https://github.com/timlaing/music-assistant-alexa-skill/actions/workflows/test.yml)
[![Docker](https://github.com/timlaing/music-assistant-alexa-skill/actions/workflows/docker-ghcr.yml/badge.svg)](https://github.com/timlaing/music-assistant-alexa-skill/actions/workflows/docker-ghcr.yml)
[![Quality Gate Status](https://sonarcloud.io/api/project_badges/measure?project=timlaing_music-assistant-alexa-skill&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=timlaing_music-assistant-alexa-skill)
[![Coverage](https://sonarcloud.io/api/project_badges/measure?project=timlaing_music-assistant-alexa-skill&metric=coverage)](https://sonarcloud.io/summary/new_code?id=timlaing_music-assistant-alexa-skill)
[![Security Rating](https://sonarcloud.io/api/project_badges/measure?project=timlaing_music-assistant-alexa-skill&metric=security_rating)](https://sonarcloud.io/summary/new_code?id=timlaing_music-assistant-alexa-skill)
[![License](https://img.shields.io/badge/license-Amazon%20Software%20License%201.0-blue.svg)](LICENSE)

An Alexa skill service for [Music Assistant](https://github.com/music-assistant/server): a Flask API, Alexa skill handler, and a personal-skill deployment wizard.

For Home Assistant Supervisor, use the maintained [Music Assistant Alexa API add-on](https://github.com/timlaing/music-assistant-alexa-api). This repository contains the application; the companion repository packages and configures it for Home Assistant.

## Quick start

Choose a deployment path, then connect Amazon through the Setup page:

- **Home Assistant add-on (recommended):** add `https://github.com/timlaing/music-assistant-alexa-api` as a custom repository, install the add-on, and open **Web UI → Setup** through ingress. See [Home Assistant add-on](docs/DEPLOYMENT.md#home-assistant-add-on).
- **Standalone Docker Compose:** create the three `./secrets/*.txt` files described in [Using Docker Compose](docs/DEPLOYMENT.md#using-docker-compose-standalone), persist `./deployment_data:/data`, and run `docker compose up -d`. Open `/setup` with the app credentials.
- **Setup wizard:** register a Login with Amazon security profile once, connect Amazon, and deploy your personal skill from `/setup`. See [Skill Setup](docs/SKILL_SETUP.md).

Alexa needs publicly reachable HTTPS endpoints for both the skill and Music Assistant audio streams; see [Public HTTPS and Nginx Proxy Manager](docs/DEPLOYMENT.md#public-https-and-nginx-proxy-manager).

## Web endpoints

| Endpoint       | Purpose                                                                                |
| -------------- | -------------------------------------------------------------------------------------- |
| `/setup`       | Configure settings, connect Login with Amazon, and create or update the personal skill |
| `/status`      | Local API health and saved personal-skill deployment result                            |
| `/devices`     | Pair opaque Alexa device IDs with Music Assistant `player_id`s and optional MA users   |
| `/invocations` | Search and playback timing diagnostics                                                 |
| `/health`      | Unauthenticated process liveness                                                       |

## Documentation

All detailed guides live in [`docs/`](docs/README.md):

| Guide                                                                                                        | What it covers                                                                           |
| ------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------- |
| [Deployment](docs/DEPLOYMENT.md)                                                                             | Prerequisites, add-on and Docker deployment, proxy routes, TLS checks, validation status |
| [Skill Setup](docs/SKILL_SETUP.md)                                                                           | LWA registration, Amazon connection, personal skill creation and deployment              |
| [Configuration](docs/CONFIGURATION.md)                                                                       | Environment variables, secrets, and `/data` persistence                                  |
| [Voice Commands](docs/VOICE_COMMANDS.md)                                                                     | Supported phrases and German audiobook dialogue                                          |
| [Manual Setup](docs/SETUP_MANUAL.md)                                                                         | Legacy standalone Docker and Alexa Developer Console setup with screenshots              |
| [Troubleshooting](docs/TROUBLESHOOTING.md)                                                                   | `/status`, device mapping, and TLS/proxy checks                                          |
| [Compatibility](docs/COMPATIBILITY.md), [Limitations](docs/LIMITATIONS.md), [Disclaimer](docs/DISCLAIMER.md) | Tested devices, known issues, and development disclosures                                |

## Security

Report suspected vulnerabilities privately through the [Security Policy](SECURITY.md), not in public issues. Protect `/data`, use Docker secrets, and keep the public HTTPS endpoints and private setup/status pages appropriately restricted.

## Contributing and license

See [Contributing Guidelines](CONTRIBUTING.md), the [Code of Conduct](CODE_OF_CONDUCT.md), and [LICENSE](LICENSE).
