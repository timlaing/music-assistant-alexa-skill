# Security Policy

## Supported versions

Security fixes are applied to the latest released version (see the repository's [Releases](https://github.com/timlaing/music-assistant-alexa-skill/releases)). Older releases and development builds are not backported; upgrade to the latest release to receive fixes.

## Reporting a vulnerability

Please **do not** disclose suspected vulnerabilities in public issues, discussions, or pull requests.

Use GitHub's private vulnerability reporting: go to the repository **Security** tab and select **Report a vulnerability** (or open [the reporting form](https://github.com/timlaing/music-assistant-alexa-skill/security/advisories/new)). Include:

- A description of the issue and its potential impact
- The affected version or commit
- Steps to reproduce or a proof of concept
- Any suggested remediation, if known

Reports are reviewed on a best-effort basis. You will receive an acknowledgement and updates as the issue is investigated. Please allow time for a fix and coordinated disclosure before publishing details. If you would like to be credited in the advisory, include your preferred attribution.

For vulnerabilities in Amazon/AWS services or upstream AWS code, follow the [AWS vulnerability reporting process](http://aws.amazon.com/security/vulnerability-reporting/) referenced in [Contributing Guidelines](CONTRIBUTING.md#security-issue-notifications).

## Deployment security notes

This skill handles Alexa/LWA OAuth tokens, Music Assistant API credentials, and web UI/API Basic Auth credentials. When deploying it:

- Persist and restrict access to credential and state directories: `/data` (`app-settings.json`, `skill-deployment.json`, `skill-access.json`, and `device_players.json` in the maintained add-on), plus `ASK_CREDENTIALS_DIR` / `/root/.ask` (mounted from `./ask_data` in Compose) for legacy ASK CLI credentials. For standalone deployments, set and persist `DEVICE_MAPPING_PATH` (otherwise device mappings default to `/app/instance_data/device_players.json` inside the container); see [Configuration](docs/CONFIGURATION.md).
- Supply credentials through Docker secrets or a secret manager rather than environment literals or committed files; never commit `./secrets/*.txt`.
- Use publicly trusted TLS for the skill and audio HTTPS endpoints, and keep the application ports internal behind a reverse proxy; see [Deployment](docs/DEPLOYMENT.md#public-https-and-nginx-proxy-manager).
- Keep the `/status` and `/setup` pages private (through Home Assistant ingress or network access controls) where possible.
- Keep the application, add-on image, and dependencies up to date.

This project is provided "as is" without warranty; see the [Disclaimer](docs/DISCLAIMER.md) and [Limitations](docs/LIMITATIONS.md).
