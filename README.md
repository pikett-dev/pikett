<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/pikett-logo-dark.svg">
    <img src="docs/assets/pikett-logo.svg" alt="Pikett" width="360">
  </picture>
</p>

# Pikett

**An on-call teammate for small teams. Reads everything, changes nothing without your OK.**

Self-hosted incident analysis, alerting and patch management for small teams that run their products on a few Docker servers.

When something breaks, Pikett opens one incident per alert, posts it to a Slack thread, pages the person on call, and lets an AI analyst read logs, metrics, traces and the last deploys to find the cause. Every claim in the analysis has to quote a tool result. The analyst can only read. Anything that changes a server (restart, rollback, security patches, reboot) runs through a signed runbook catalog, and only after someone presses a button in Slack.

It runs in production for two small products, each a handful of applications and microservices on a Hetzner server with Coolify and with its own ops server. No Kubernetes required.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/pikett-flow-dark.svg">
    <img src="docs/assets/pikett-flow.svg" alt="How Pikett handles an alert. Reads only: 1 an alert fires, 2 an incident opens in a Slack thread, 3 the analyst reads logs, metrics, traces and the last deploys, 4 the cause with quoted evidence and a proposal. Acts only after your OK: 5 you approve in Slack, 6 a signed runbook job runs or a fix pull request is opened, 7 health checks verify and the thread is resolved." width="100%">
  </picture>
</p>

What the on-call person sees: the incident thread (the analysis quotes its evidence; the rollback waits for an approval that shows the commit it goes back to) and the incident page. Both pictures use demo data. The thread is drawn from the real message output of the code, not from a chat screenshot.

<p align="center">
  <img src="docs/assets/screenshot-slack-thread.png" alt="An incident thread with the alert, the analysis with quoted log and metric evidence, and an approval request to redeploy the previous commit, naming the current and the target commit" width="760">
</p>

<p align="center">
  <img src="docs/assets/screenshot-incident-page.png" alt="The incident page of the same alert: status, who took it over, the alert rule with its expression, the analysis with evidence, and the approved action" width="760">
</p>

<img src="docs/assets/pikett-mascot.svg" alt="Pikett the marmot, standing on watch with a headlamp" width="140" align="right">

**The name.** *Pikett* is Swiss German for on-call duty, and a *picket* is a sentry. The mascot is an alpine marmot: marmots post a sentry that whistles when danger shows up, and the colony checks. Logo, icon and mascot are in [docs/assets](docs/assets).

> **Status: 0.x.** It works in production, but the configuration and the database schema may still change between minor versions. Read [CHANGELOG.md](CHANGELOG.md) before you upgrade.

## Contents

- [What it does](#what-it-does)
- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Try it locally](#try-it-locally)
- [Run it in production](#run-it-in-production)
- [Configuration](#configuration)
- [Adapting it to your stack](#adapting-it-to-your-stack)
- [Security model](#security-model)
- [Data that leaves your servers](#data-that-leaves-your-servers)
- [Operating Pikett](#operating-pikett)
- [Current limits](#current-limits)
- [Development](#development)
- [Contributing](#contributing)
- [License](#license)

## What it does

**Alerting**
- Accepts alerts in the Alertmanager v2 format (`POST /api/v2/alerts`), so vmalert, Prometheus or anything that speaks that format can feed it.
- One incident per alert, one Slack thread per incident, with buttons: take over and details, and a menu for mute 1 h / 24 h and the analyses. `/pikett status` says who is on call and what is open, `/pikett run` proposes a runbook (approved by button), the App Home tab shows the same, and `@Pikett <question>` in an incident thread starts an analysis that answers it.
- P1 pages the person on call through [ntfy](https://ntfy.sh); without an acknowledgement after 10 minutes the second person is paged too. Weekly on-call rotation that lives in the database: swap with `/pikett oncall swap bob 2d`, add or remove people, quiet hours for P2 (`/pikett oncall quiet 22:00-07:00`), a page `/oncall` and a calendar file `/oncall.ics`, all without a restart. `/oncall` in Slack still says who is on call.
- Maintenance windows hold back the alerts of a server or an app while you work on it: `/pikett silence host=app-1 2h` in Slack or the page `/silences`. Pikett opens them itself while it patches or reboots a server and while Coolify deploys.
- Reminders in the thread (P1 every 30 min, at most 6; P2 every 4 h, at most 3) and "resolved after X min" on recovery.
- A watchdog alert proves the alerting pipeline itself works. If Slack or ntfy are down for a moment, notifications are retried on the next tick (30 s). A heartbeat covers the case where the ops server itself dies: a plain `GET` every 5 minutes to [healthchecks.io](https://healthchecks.io) or any other push monitor that runs outside the ops server (an Uptime Kuma push monitor works too).
- A daily digest (08:00) with the night's patches, backups and security findings, and a weekly report (Monday) with security findings, SSH and CrowdSec, image updates, the Coolify version, the Lynis trend and a review of alarms that look like false alarms.

**AI incident analysis** (optional, Anthropic API)
- Read-only tools: LogsQL against VictoriaLogs, PromQL against VictoriaMetrics, traces and span trees from VictoriaTraces, log templates (drain3) that compare the alert window with the window before, recent deploys with their commits and diffs.
- Three stages: an automatic quick analysis (Haiku), "analyse deeper" (Sonnet) and "analyse with Opus" on demand, with a daily budget in USD.
- Every claim must quote a tool result verbatim; quotes that do not appear in the named tool's output are rejected. If the data does not show the cause, the analysis says so.
- PII (e-mail addresses, tokens, JWTs, IBANs, passwords) is masked with stable placeholders before any text reaches the model.
- Incident memory: a known alarm with a confirmed solution gets that solution in the thread right away, without a model call. Feedback buttons under each analysis.
- The analysis can propose a runbook or a fix pull request; both need an approval in Slack.

**Change correlation**
- `recent_changes` lists the deploys of the hours before an alert (Coolify) with the commits and files that changed since the previous deploy (Bitbucket), including rollbacks and redeploys without code changes. `get_change_diff` shows the code.

**Actions, only after approval**
- A runner on each app server pulls signed jobs over Tailscale. It opens no port.
- Runbooks: restart an application, redeploy the previous commit, prune old images, install security updates now, scheduled reboot.
- Fix pull requests: after an approval, Pikett opens a pull request on a branch `ops-fix/...`. It never merges.
- After every action the health URLs are checked; red means a P1 with the rollback hint.

**Security and patches**
- Patch window at 03:00 with security updates only (unattended-upgrades) and needrestart; failed patch or red health check afterwards is a P1. A pending kernel reboot becomes a question in Slack (asked between 08:00 and 21:00, open for approval until the Sunday 04:00 it names, in Slack or, with web actions on, on the overview and the server page; reboot then); servers in `SELF_REBOOTING_HOSTS`, normally the ops server, reboot themselves on Sunday at 05:00 instead. A server without a runner, a signing key and the reboot runbook gets the question without a button, to be rebooted by hand. Open questions are listed on the App Home tab, and their messages are kept up to date also after a Slack failure.
- Trivy scans of the running images against a central trivy-server, OSV scans of your repositories.
- CISA KEV and EPSS: a finding that is actively exploited is a P1 immediately.
- Image updates by registry digest (like Diun), Coolify version check.
- Lynis weekly with a score trend, CrowdSec with a Tailscale whitelist, unusual SSH logins.
- Backup check through the Coolify API (age, size, upload to S3).

**Web UI** (Tailscale only)
- `/ops`: one card per check with its last run and status, the AI budget, the runner heartbeat, actions waiting for approval.
- `/ops/history`: everything that ran, filterable. `/ops/runs/{id}`: one check run. `/ops/help`: what each check does. `/ops/actions/{id}`: one action. `/incidents`: all incidents. `/incidents/{id}`: what is wrong, since when, who has it and the next step at the top, then the metric curve with deploy markers, one timeline, the analysis with its evidence and the actions; it refreshes itself while the incident is open and has the buttons of Slack when you switch them on. `/servers/{name}`: patches, pending reboot, images, Lynis, recent SSH logins, runner heartbeat, disk, RAM and the incidents of one server. `/services/{name}`: error rate, p95, deploys and incidents of one service. `/setup`: what is configured and what is missing, the on-call calendar and the runbook catalog. (The old German paths `/ops/verlauf`, `/ops/hilfe` and `/ops/aktionen/{id}` redirect with `301`.)

## How it works

| Term | What it is |
|---|---|
| Ops server | The one server that runs Pikett and its backends (VictoriaLogs, VictoriaMetrics, VictoriaTraces, vmalert, Postgres, trivy-server, Uptime Kuma with its MariaDB). It never runs your applications. |
| App server | A server that runs your applications, usually with Coolify. You can have several. |
| Pikett service (`ops-service`) | The FastAPI service on the ops server: incidents, the web UI, Slack and ntfy, the analyst, the security checks and the job queue for actions. |
| Runner (`ops-runner`) | A small program on each app server (and on the ops server) that pulls approved jobs from the service, checks their signature and runs the matching runbook. |
| Collector (`ops-collect`) | Read-only systemd timers on each server that read patch state, SSH logins, Lynis, CrowdSec and Trivy results and post them to the service as host reports. |
| Alloy | Grafana Alloy on each app server: ships container and host logs, host and container metrics and your applications' OTLP traces to the ops server. With your own `local-*.alloy` files it also scrapes your applications' `/metrics` and your Postgres databases. |
| Runbook | One fixed action from the signed catalog in `runner/catalog.json` (restart a container, reboot, prune images). The analyst can propose one; it runs only after an approval in Slack or on the web pages. |

```mermaid
flowchart LR
  subgraph app["App server, one or more"]
    apps["Your applications"]
    alloy["Grafana Alloy"]
    collect["ops-collect<br/>systemd timers, read-only"]
    runner["ops-runner<br/>pulls signed jobs"]
    coolifyLocal["Coolify API, local<br/>optional"]
    patch["unattended-upgrades<br/>needrestart, CrowdSec"]
    scrape["App /metrics, Postgres<br/>optional, your own Alloy files"]
  end
  subgraph ops["Ops server, ports on Tailscale only"]
    vl[("VictoriaLogs")]
    vm[("VictoriaMetrics")]
    vt[("VictoriaTraces")]
    vmalert["vmalert"]
    kuma["Uptime Kuma"]
    trivy["trivy-server"]
    svc["Pikett service, ops-service<br/>incidents, analyst, actions, web UI"]
    db[("Postgres")]
  end
  subgraph ext["External services"]
    slack["Slack, Socket Mode"]
    ntfy["ntfy"]
    llm["Anthropic API"]
    git["Bitbucket API"]
    hc["Heartbeat monitor<br/>healthchecks.io or similar"]
  end
  apps -- "OTLP, stdout logs" --> alloy
  scrape -- "scraped by" --> alloy
  alloy -- "logs" --> vl
  alloy -- "metrics" --> vm
  alloy -- "traces" --> vt
  vm --> vmalert
  vmalert -- "alerts, Alertmanager v2" --> svc
  kuma -- "HTTP probes" --> apps
  collect -- "host reports" --> svc
  collect -- "image scans" --> trivy
  runner -- "poll, report result" --> svc
  runner -- "restart, rollback" --> coolifyLocal
  svc -- "read-only queries" --> vl
  svc -- "read-only queries" --> vm
  svc -- "read-only queries" --> vt
  svc --> db
  svc <--> slack
  svc -- "P1 pages" --> ntfy
  svc -- "masked text" --> llm
  svc -- "diffs, fix PRs" --> git
  svc -- "heartbeat" --> hc
  svc -- "deploy history, backups,<br/>version" --> coolifyLocal
```

Not drawn: the collector, the runner and the patch tools also run on the ops server, and the security checks call CISA, FIRST, OSV and the container registries (see [Data that leaves your servers](#data-that-leaves-your-servers)). Uptime Kuma probes your applications and sends its own notifications; it is not connected to Pikett's incidents.

Retention on the ops server: logs 30 days, metrics 90 days, traces 14 days. Every port of the ops server is bound to its Tailscale address.

Why a separate ops server: if the app server dies (disk full, kernel panic, provider outage), monitoring on the same box dies with it. Scans and agent runs would also compete with your applications for memory, and a host cannot check whether it came back from its own reboot. The ops stack needs about 0.8 GB of RAM idle; a 4 GB VM is enough.

Why VictoriaLogs and VictoriaMetrics: about 1 GB of RAM instead of 4 to 7 GB for Loki and Prometheus, and a plain HTTP API the analyst can query. Your applications talk OTLP to Alloy, so the backend can be swapped without touching them. Host, container and scraped metrics go to VictoriaMetrics by Prometheus remote write.

## Requirements

**Ops server:** Ubuntu 24.04 (or another Debian-based system with systemd), Docker with the compose plugin, Tailscale.

**App servers:** Ubuntu 24.04, Docker with Compose 2.24 or later, Tailscale. Coolify is optional (see [Without Coolify](#without-coolify)).

**Accounts:** a Slack workspace where you can install an app. Optional: an Anthropic API key, an ntfy topic, a heartbeat monitor (healthchecks.io or similar), Bitbucket repository access tokens.

**Your applications** should log to stdout (JSON with `trace_id` is best) and export OTLP traces and metrics with `service.name`, `service.version` (the commit SHA) and `deployment.environment`.

## Try it locally

You need Docker and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/pikett-dev/pikett.git
cd pikett
dev/compose.sh up -d --build        # ops-service, Postgres, Victoria*, vmalert, ntfy, Alloy
dev/alert.sh fire P1                # send a test alert in the vmalert format
open http://localhost:8030/ops      # web UI
open http://localhost:8030/incidents
dev/alert.sh resolve P1
dev/compose.sh down -v              # stop and delete the data
```

Without Slack tokens, messages are only logged (`dev/compose.sh logs ops-service`). To try Slack from your machine, create an app from `deploy/slack-app-manifest.json` and fill in the tokens in `dev/ops-service.env` (Socket Mode needs no public URL). `dev/ntfy-test.sh` sends a test page.

To run the service from source against a local Postgres:

```bash
cp .env.example .env
docker compose up -d ops-db          # Postgres on port 5436 (compose project pikett)
uv sync
uv run uvicorn app.main:create_app --factory --port 8030 --reload
```

Migrations in `app/migrations` are applied at startup.

## Run it in production

Using an AI coding agent? Point it at [docs/install-with-an-ai-agent.md](docs/install-with-an-ai-agent.md): a phase-by-phase guide with checks, written so the agent never handles your secrets in the chat.

The steps below are the path we use. Each folder under `deploy/` has a README with the details, an "Undo" section and the expected result.

1. **Ops server.** `deploy/ops-server/provision.sh` creates a server at Hetzner with `hcloud`, joins it to your tailnet, copies the stack and starts it (`create`, `join`, `deploy`, `lockdown`, `status`; `DRY_RUN=1` prints every command first). Port 22 stays open to the internet until you run `lockdown` once Tailscale SSH works. On another provider, use `deploy/ops-server/cloud-init.yaml` and `firewall.json` as the template: no public ports except SSH until Tailscale SSH works.
2. **Configuration.** Copy `deploy/ops-server/.env.example` to `.env` and `deploy/ops-server/ops-service.env.example` to `ops-service.env` on the server and fill them in. Both files stay on the server and are git-ignored; `docs/operating.md`, "Configuration files", lists all five configuration files (also the ones of the runner and the collector), where they live and how they get there. Generate `ALERT_TOKEN` (`openssl rand -hex 32`) and write the same value to the file `alert-token` next to `.env` (mode 600, also git-ignored): the service checks it, vmalert sends it. Then apply the tailnet policy from `deploy/tailscale-acl.example.hujson` (see [Security model](#security-model)).
3. **Slack.** Create the app from `deploy/slack-app-manifest.json` (upload `docs/assets/pikett-icon-512.png` under Basic Information > Display Information), enable Socket Mode, invite the bot to an alerts channel and an ops channel, and set `SLACK_*`.
4. **App servers.** Install Alloy (`deploy/app-host/`; set `TEST_HOST`, `HOST_NAME` and `OPS_HOST` for `agent.sh`, because the defaults name one server `app-1`), the host collector (`deploy/host-agent/`) and, if you want actions, the runner (`deploy/runner/`). Point your applications' OTLP exporter at Alloy.
5. **Alert rules.** The shipped rules cover error rate, slow routes, disk, memory, missing containers, silent app servers, Postgres and the watchdog (`deploy/vmalert/rules/*.yml`). Do not edit them: add your own files to `deploy/vmalert/rules.local/` (same name replaces a shipped file, `groups: []` switches it off) and send them with the deploy, see `docs/operating.md`, "Your own rules and scrape targets".
6. **Deploys.** `deploy/ops-server/ops-deploy.sh <release tag or commit>` checks out that commit of `main` on the ops server, builds the image there (no registry needed), restarts the service and rolls back if `/health` stays red. Call it from your CI over Tailscale (examples in `deploy/ci/`, see `docs/operating.md`, "Deploy from CI"), or by hand.

## Configuration

The service reads its settings from environment variables in `app/config.py` (pydantic-settings). The commented template is `deploy/ops-server/ops-service.env.example`. Compose reads a second file, `.env` next to it, for `TAILSCALE_IP`, `OPS_IMAGE`, `ALERT_NOTIFIER_URL`, the database passwords and `TRIVY_TOKEN` (set it: without a token every device in the tailnet can use the trivy-server). The most important settings of the service:

| Variable | Purpose |
|---|---|
| `PROJECT_NAME` | Name in the web UI and the analysis prompt |
| `LANGUAGE` | `en` (default) or `de`: web UI, Slack messages, ntfy pushes, reports and the analysis |
| `TIMEZONE` | IANA name, default `UTC`. Times are shown in it, and it sets the day for the digest time, the AI budget day, the on-call week, SSH quiet hours and the reboot window. Set it to the zone your servers use: their logs are read in it, and the timers in `deploy/` say `Europe/Vienna`. `cloud-init.yaml` also sets the system clock of a new ops server to `Europe/Vienna`, and the self-reboot cron runs on that clock |
| `AGENT_STACK_DESCRIPTION` | A few sentences about your stack, so the analyst knows what it is looking at |
| `DATABASE_URL` | Postgres of the ops service |
| `BASE_URL` | URL of the ops service as your team reaches it (Tailscale), used for links in messages |
| `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`, `SLACK_ALERTS_CHANNEL`, `SLACK_OPS_CHANNEL` | Slack app in Socket Mode |
| `SLACK_ALLOWED_USERS` | Slack user IDs allowed to press buttons |
| `ONCALL_PEOPLE`, `ONCALL_ANCHOR` | The first on-call rotation (name, Slack ID, ntfy topic) and the Monday it starts. They are copied into the database once, at the first start with an empty rotation; after that the rotation lives in the database and these variables are ignored. Change it with `/pikett oncall` in Slack |
| `NTFY_URL`, `NTFY_TOKEN` | Pager |
| `ALERT_SUPPRESSIONS` | Alerts of one host that arrive together become one incident. An incident whose first alert is a key absorbs the listed alerts of the same host while it is open. JSON, default `{"AppHostSilent": ["ContainerGone"]}`, `{}` for none |
| `INPUT_SENTRY_SECRET`, `INPUT_GLITCHTIP_TOKEN`, `INPUT_GITHUB_SECRET`, `INPUT_BITBUCKET_SECRET` | More ways to open an incident, each off until its secret is set (at least 16 characters, see `docs/operating.md`, "More inputs"). The webhook is `POST /api/v2/inputs/<source>` with `sentry`, `glitchtip`, `github` or `bitbucket`. Sentry (client secret of an internal integration), GitHub and Bitbucket (webhook secret) sign the body; GlitchTip has no signature, so its token goes into the URL |
| `INPUT_CI_BRANCHES` | GitHub only: failed runs on these branches count (JSON list, default `["main", "master"]`, `[]` for every branch) |
| `COOLIFY_DEPLOY_ALERTS` | `true` opens a P2 when the latest production deployment of a Coolify application failed (read every 5 minutes from the Coolify API, needs `COOLIFY_URL` and `COOLIFY_TOKEN`) |
| `WEB_ACTIONS`, `WEB_TRUST_TAILSCALE_HEADERS`, `WEB_TRUSTED_PROXIES`, `WEB_USERS` | The buttons on the incident page (take over, mute, analyze, rate, approve a runbook or fix pull request) and the approval of a pending reboot on the overview and the server page. Off until `WEB_ACTIONS=true`; the person comes from the `Tailscale-User-Login` header that `tailscale serve` adds, which is only read when `WEB_TRUST_TAILSCALE_HEADERS=true` (set it only when Serve is the sole way in). `WEB_USERS` maps a login to a Slack user id, JSON like `{"alice@example.com": "U0123456"}`; `SLACK_ALLOWED_USERS` still decides what that person may do, and `BASE_URL` must be the Serve address. See `docs/operating.md`, "Buttons on the incident page" |
| `WEB_WRITE_TOKEN` | The web pages have no login, so the page `/silences` writes only when this token is set (at least 16 characters, different from the other tokens); its forms then ask for it. Windows from Slack need no token |
| `DEPLOY_WINDOWS` | `false` switches off the maintenance windows Pikett opens itself while Coolify deploys (default `true`, needs `COOLIFY_URL`) |
| `RULES_DIR` | The rule files vmalert runs; compose mounts `deploy/vmalert/rules.live` there. The weekly report attaches a ready `patch` diff for `deploy/vmalert/rules.local/` to each false-alarm candidate (a longer `for:`). Unset: the report names the candidates only |
| `ESCALATION` | The escalation chain of a P1 nobody acknowledges: JSON list of steps `{"after_minutes": 5, "to": "primary", "channel": "call"}`. `to` is `primary`, `secondary` or `everyone`, `channel` is `push` (ntfy, the default) or `call`. The first step is the first page (`after_minutes` 0, repeated every `PAGE_REPEAT_MINUTES`), later steps run once, at most eight, each later than the one before. Default: push the person on call, the second person after 10 minutes |
| `CALL_WEBHOOK_URL`, `CALL_WEBHOOK_TOKEN` | The `call` channel: Pikett posts `{"to": "<phone>", "name", "message", "severity", "title", "url", "escalated"}` with a bearer token to this URL, and a bridge you run turns it into a call or an SMS with the provider of your choice. Needed when a step uses `call`. A person without a phone number (`/pikett oncall phone bob +15555550123`) is paged by push instead |
| `PAGE_REPEAT_MINUTES` | An unacknowledged P1 is paged again at least this many minutes apart until someone acknowledges or it resolves (default 5, `0` pages once) |
| `HEALTHCHECKS_PING_URL` | Dead man's switch for the ops server itself: a `GET` every 5 minutes to any URL that answers 2xx (healthchecks.io, an Uptime Kuma push monitor). Redirects are not followed. The monitor must not run on the ops server, and its period plus grace time has to cover 5 minutes |
| `ALERT_TOKEN` | Bearer token of the alert webhook `POST /api/v2/alerts`, at least 32 characters (`openssl rand -hex 32`), different from the runner and host-report tokens. Set it in `.env` (compose passes it to the service) and write the same value to `deploy/ops-server/alert-token`, which vmalert reads. Unset: the webhook accepts every caller in the tailnet and the service logs a warning at startup |
| `SSH_KNOWN_KEYS` | Optional JSON list of expected SSH keys (label, fingerprint, user, networks, optional hosts). A login that matches is usual at any time; keep the networks narrow. Details in `deploy/host-agent/README.md` |
| `SSH_KNOWN_USERS`, `SSH_ANY_TIME_USERS` | Users expected to log in over SSH, and those that may log in at night. List every user your CI or deploy pipeline uses, or each deploy raises an SSH alert |
| `ANTHROPIC_API_KEY` | Turns the analyst on; without it there is no analysis and no analysis button |
| `AGENT_MODEL`, `AGENT_DEEP_MODEL`, `AGENT_FALLBACK_MODEL`, `AGENT_DAILY_BUDGET_USD` | Model stages and daily budget. The three models must differ and must be priced in `app/agent/pricing.py`, or the service does not start |
| `AGENT_AUTO_ANALYZE`, `AGENT_MAX_PARALLEL`, `AGENT_MAX_ITERATIONS`, `AGENT_MAX_TOKENS`, `AGENT_TIMEOUT_SECONDS` | Whether P1 and P2 are analysed without a button press, and the limits of one analysis (defaults in the env example) |
| `SELF_REBOOTING_HOSTS` | Servers that reboot themselves on Sunday at 05:00 when a kernel update needs it (normally the ops server). Every other server gets a reboot question in Slack |
| `CATALOG_FILE` | Your own runbook catalog, default `/etc/pikett/catalog.json`; see [Runbook catalog](#runbook-catalog) |
| `HOST_REPORT_TOKENS`, `SECURITY_HOSTS` | One token per server for the collector; servers expected to report |
| `COOLIFY_URL`, `COOLIFY_TOKEN`, `BACKUP_DATABASES` | Deploy history, Coolify version and backup checks |
| `BITBUCKET_READ_TOKENS`, `BITBUCKET_WRITE_TOKENS` | Per repository: read for diffs and OSV, write for fix pull requests |
| `RUNNER_TOKENS`, `RUNNER_SIGNING_KEY`, `RUNNER_HEALTH_URLS`, `RUNNER_APPLICATIONS` | Runner per server, Ed25519 signing seed, health checks after actions, applications actions may touch |

Every integration is optional. Without its settings a feature is switched off, not broken: no Coolify means no deploy history, no runner tokens means no actions, and so on.

## Adapting it to your stack

| What | Where |
|---|---|
| Own alert rules, or switch off a shipped file | `deploy/vmalert/rules.local/` (git-ignored); a file with the name of a shipped one replaces it. Sent with `tar -C rules -cf - . \| ssh deploy@<ops-server> "v1.2.3 rules"`; see `docs/operating.md` |
| Scraping your apps' `/metrics`, Postgres monitoring | your own `local-*.alloy` files, copied with `ALLOY_LOCAL_DIR=<folder> deploy/app-host/agent.sh deploy`; secrets in `/opt/ops-agent/secrets.env` on the app server. Examples in `deploy/app-host/alloy/examples/` |
| Shipped alert rules | `deploy/vmalert/rules/` (changes come with a release) |
| What Alloy collects, sampling, labels | `deploy/app-host/alloy/config.alloy` (shipped; extra collection goes into your own `local-*.alloy` next to it) |
| Runbooks, their risk and the servers they may run on | `runner/catalog.json` (allows every runbook on any server); only to restrict servers or change texts, your own `deploy/ops-server/catalog/catalog.json` (see below) |
| What the analyst knows about your stack | `PROJECT_NAME`, `AGENT_STACK_DESCRIPTION` |
| New read-only tools for the analyst | `app/agent/tools/` behind the ports in `app/agent/ports.py` |
| A new security check | a module in `app/security/` that implements the `Check` protocol in `app/security/base.py` |
| Another chat or pager | the ports in `app/notify/base.py` |

### Without Coolify

Coolify is used in four places: the deploy history for the analyst, the backup check, the Coolify version check, and the `container_restart` and `redeploy_previous` runbooks. Without `COOLIFY_URL` these are off and the service runs without them (a rollback proposal needs the ops service to read the deployments from the Coolify at `COOLIFY_URL`, so without it, or for applications in another Coolify, no rollback is offered). The Alloy compose file on the app server attaches to the Docker network `coolify`; without Coolify, change the network in `deploy/app-host/compose.yml` to the one your applications use (both the `networks:` of the `alloy` service and the top-level `networks:` entry `coolify`, which is declared `external: true`). A deploy source for plain `docker compose` or another platform is a `ChangeSource` implementation (`app/agent/ports.py`) and a `Coolify`-like protocol in `runner/runbooks.py`. Contributions welcome.

### Runbook catalog

`runner/catalog.json` lists the runbooks and allows them on any server (`hosts: ["*"]`). What a server may do is decided by your settings: only servers in `RUNNER_TOKENS` get jobs, and the Coolify runbooks need the application on that server's `RUNNER_APPLICATIONS` list. You need your own catalog only to restrict a runbook to named servers, or to change texts or risk levels: copy it to `deploy/ops-server/catalog/catalog.json` on the ops server and edit it; compose mounts that folder into the container and the service uses the file when it exists (`CATALOG_FILE`, default `/etc/pikett/catalog.json`), otherwise the shipped one. Restart the service after a change. A file that does not parse stops the service with the reason, and so does a `CATALOG_FILE` you set yourself that points to a missing file. The folder is git-ignored and compose creates it empty when it is missing, so an update of Pikett never overwrites your file. Every runner must hold a catalog with the same runbooks, risk levels, servers, verify modes and parameters (the digest signed into each job covers exactly these, or it rejects the jobs; texts and `proposable` are not in it, keep `proposable` equal by hand). Install it on a runner with `ssh root@<server> CATALOG_FILE=<path on the server> .../install.sh` (`deploy/runner/README.md`); it lands in `/etc/ops-runner/catalog.json` and stays there when the script runs again.

## Security model

- **No secrets in the repository.** Only `*.example` files with placeholders are committed; real values live in env files on the servers, which `.gitignore` excludes. CI runs [gitleaks](https://github.com/gitleaks/gitleaks) on every push and pull request.
- **No public ports.** All services on the ops server bind to its Tailscale address. Slack runs in Socket Mode (outbound only). The runner pulls jobs instead of listening.
- **Access control is your tailnet policy.** The web UI has no login, and VictoriaLogs, VictoriaMetrics and VictoriaTraces accept reads and writes from any device that can reach their ports. Binding to the Tailscale address keeps the internet out; the tailnet ACL decides which of your own devices get in. [`deploy/tailscale-acl.example.hujson`](deploy/tailscale-acl.example.hujson) is a ready policy: app servers reach the ops server only on the telemetry, service and Trivy ports, the team reaches the web UI, Uptime Kuma and SSH, and nothing else gets through. Apply it before you rely on Pikett.
- **Authenticated alert webhook.** With `ALERT_TOKEN` set, `POST /api/v2/alerts` needs `Authorization: Bearer <token>` (compared in constant time; a rejected request is logged without the presented value). Without it, any device in the tailnet can open fake incidents, page people and spend AI budget. Request bodies are limited (alerts 1 MB, host reports 4 MB, runner calls 256 KB) and one alert request holds at most 100 alerts with 64 labels and 64 annotations each.
- **Hardened service container.** `ops-service` runs with a read-only root file system, no Linux capabilities and `no-new-privileges`; only a small scratch volume for the OSV scan and a 64 MB `/tmp` are writable. Every image in the compose files and the Dockerfile is pinned by digest and every CI action by commit SHA; Renovate keeps the pins current.
- **The agent cannot act.** It has read-only tools. Text from commits, diffs and logs is treated as data, never as instructions.
- **Signed jobs.** The ops service holds an Ed25519 private key, runners only the public key. A compromised app server can verify jobs but not create them. Jobs expire after at most an hour, carry a digest of the catalog, are bound to one host and run at most once.
- **Least privilege on the app server.** The runner runs as its own user without capabilities in a read-only sandbox. Root actions are fixed systemd units it may start through one polkit rule. No `sudo`, no shell, no command from a job.
- **Approvals.** Only Slack users on the allowlist can approve. A runbook or fix pull request button works once and for 15 minutes and is written to an audit log; a reboot question works once, until the window it names, and records who approved it.
- **PII masking** before every model call, with its own tests.

Found a vulnerability? See [SECURITY.md](SECURITY.md). Please do not open a public issue.

## Data that leaves your servers

This is what the code sends today. The last column says what switches each destination on. Anthropic, Slack, Bitbucket, OSV, the Coolify release check and the heartbeat monitor stay silent until you set their tokens or URLs. The CISA, GitHub and FIRST downloads need no setup, and ntfy defaults to the public `ntfy.sh`.

| Destination | What it receives | Switched on by |
|---|---|---|
| Anthropic API | The alert (title, summary, labels, annotations) and what the analyst's read-only tools return: log lines, metric series, trace spans, deploy history, commit messages and author names, and code diffs (at most 400 lines of 300 characters per changed file). All of it is masked first. The fixed system prompt is not masked: it holds `PROJECT_NAME`, `AGENT_STACK_DESCRIPTION`, the runbook descriptions and your runner server and application names. | `ANTHROPIC_API_KEY` |
| Slack | Incident titles and summaries, analysis results (built from masked input), fix diffs, digests and reports, messages about unusual SSH logins (server, user, source IP, method) and reboot questions. | `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN` |
| ntfy | The page: severity, incident title, summary and a link to `BASE_URL`. The default `NTFY_URL` is the public `ntfy.sh`; use your own server or a token if titles must stay private. | An on-call person with a topic |
| Bitbucket | Read requests for commits, diffs and the nightly `git clone` of your repositories. With write tokens only: branches named `ops-fix/...`, commits and pull requests. It never merges. | `BITBUCKET_READ_TOKENS`, `BITBUCKET_WRITE_TOKENS` |
| `api.osv.dev` | The nightly OSV scan runs `osv-scanner` online: package names, versions and ecosystems from the lock files of your repositories (including private package names). No source code. | `BITBUCKET_READ_TOKENS` |
| CISA, GitHub (KEV mirror), FIRST (EPSS) | Daily downloads of the known-exploited list (GitHub only as fallback). The EPSS request lists the CVE IDs of your current findings, so FIRST can tell which vulnerabilities you have, but not on which server or in which image. | Always on |
| Container registries (Docker Hub, GHCR and others) | A `HEAD` request per running image with its repository and tag, to compare digests. The collector on a server pulls the Trivy image from Docker Hub when it is missing. | `SECURITY_HOSTS` and received `images` reports |
| GitHub | A request for the latest Coolify release. | `COOLIFY_URL` and `COOLIFY_TOKEN` |
| Heartbeat monitor (healthchecks.io or similar) | A plain `GET` of your ping URL every 5 minutes, no payload. | `HEALTHCHECKS_PING_URL` |
| Vulnerability database of the trivy-server | The trivy-server downloads its vulnerability database from a public registry (GHCR by default). | Always on, with the ops stack |
| CrowdSec central API | CrowdSec is installed with its default configuration, which talks to CrowdSec's central API and shares signals about attackers. See the CrowdSec documentation to change that. | You install CrowdSec on a server (`deploy/host-agent/`) |

Masking replaces JWTs, `Bearer` and `Basic` tokens, values next to keys such as `password`, `secret`, `token`, `api_key` and `authorization`, IBANs (checksum-validated), e-mail addresses and long random-looking tokens with placeholders. It does not touch IP addresses, people's names (commit authors stay readable), phone numbers, postal addresses, free text such as "the password is ...", base64 secrets that contain `+` or `/`, and 32-hex, 40-hex or UUID-shaped values that have no key such as `token=` in front.

If you are in the EU: masking reduces the personal data that reaches the model, it does not remove it. Check whether your agreement with Anthropic covers the data you send before you set `ANTHROPIC_API_KEY`.

## Operating Pikett

Upgrade, backup and uninstall are described in [docs/operating.md](docs/operating.md). In short: read the [CHANGELOG](CHANGELOG.md) before every upgrade (it says when runners and service must be updated together), back up the `ops-db` Postgres with `pg_dump` (it holds incidents, analyses, the audit log, incident memory and findings), and uninstall in the order runner, collector, Alloy, ops server.

## Current limits

- **Two languages.** English and German (`LANGUAGE`). A new language needs a `locales/<code>.json` in `app/i18n/` (a test checks that it has the same keys and placeholders as `en.json`), an entry in `LANGUAGES` in `app/i18n/catalog.py` and in the `language` setting in `app/config.py`.
- **Bitbucket only** for diffs, OSV scans and fix pull requests. GitHub and GitLab adapters are open.
- **Slack only** for threads and approvals; ntfy is the pager.
- **Open to-do: the evidence of an analysis is not clickable yet.** The page carries the anchors and a hook (`app/web/evidence.py`), but the agent's tool results are not stored, so there is nothing to open. This waits for the stored tool log (#33, Phase 3).
- **Open to-do: web login.** The web buttons rely on the Tailscale Serve identity header. Whether Pikett also needs a login of its own is not decided (#11).
- **Open to-do: a provider for the call channel.** The escalation chain can step to `"channel": "call"`, but Pikett ships no phone or SMS provider: it posts a small JSON object to `CALL_WEBHOOK_URL` and a bridge you run does the rest (see `docs/operating.md`, "The call channel of the escalation chain"). Which provider to support, and whether to ship an example bridge, is not decided yet. Until then a step with the channel `call` needs your own bridge, and a person without a phone number is paged by push.
- **Debian/Ubuntu with systemd** on the servers (apt, unattended-upgrades, needrestart, Lynis).
- **Anthropic only** for the analyst; the model sits behind a port (`app/agent/llm.py`), other providers are possible.
- Pikett asks Coolify for the last 20 deploys per application and the analyst's tool shows at most 10 per time window; applications with the same name in several Coolify environments are counted together.

## Development

```bash
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy app runner && uv run pytest
```

The tests start a real Postgres with [Testcontainers](https://testcontainers.com/), so Docker must be running. Without Docker, the database tests error and the rest still runs.

Layout:

```
app/            the ops service (FastAPI)
  agent/        analyst, tools, masking, budget, change correlation
  api/          webhooks (alerts, host reports, runner) and request size limits
  incidents/    incident engine, digest, memory, weekly review
  security/     host reports and checks (Trivy, OSV, KEV/EPSS, patches, Lynis, CrowdSec, backups)
  actions/      runbook approvals, jobs, verification, fix pull requests
  activity/     run log of the checks and the timeline
  notify/       Slack (Bolt), ntfy, message blocks
  web/          pages, templates and static files
  i18n/         message catalogs (en.json, de.json)
  migrations/   numbered SQL files, applied once at startup
runner/         the ops-runner (standard library only) and the runbook catalog
deploy/         ops server, app host (Alloy), host collector, runner units, vmalert rules, example CI pipelines (ci/), tailnet policy example, Slack manifest
dev/            local all-in-one stack and test scripts
docs/           operating guide, install guide for AI agents, logo and diagrams
tests/
```

Rules that keep the code base sane: incident logic goes through `IncidentService`; Slack and ntfy sit behind ports so tests use fakes; migrations are never edited once released, a change is the next numbered file.

## Contributing

Issues and pull requests are welcome. Start with [CONTRIBUTING.md](CONTRIBUTING.md). Good first areas: translations of the UI and messages, a GitHub or GitLab adapter, a deploy source without Coolify.

## License

Copyright 2026 Karl Schaubmair-Füreder and the Pikett contributors. Licensed under the Apache License 2.0, see [LICENSE](LICENSE) and [NOTICE](NOTICE).
