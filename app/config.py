import ipaddress
import re
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.agent.pricing import PRICED_MODELS
from app.i18n import Locale

MIN_TOKEN_LENGTH = 32  # openssl rand -hex 32 gives 64
MIN_INPUT_SECRET = 16  # the secret of a webhook source; openssl rand -hex 16 gives 32


class Person(BaseModel):
    name: str
    slack_user_id: str
    ntfy_topic: str
    phone: str = ""  # for the "call" channel of the escalation chain; without one the person is paged by push


class EscalationStep(BaseModel):
    """One step of the escalation chain: who is paged, how, and how long after the incident started."""

    after_minutes: int = Field(ge=0, le=1440)
    to: Literal["primary", "secondary", "everyone"] = "primary"
    channel: Literal["push", "call"] = "push"


# The chain of every install that sets nothing: push the person on call at once, the second person after 10 minutes.
DEFAULT_ESCALATION = [EscalationStep(after_minutes=0, to="primary"), EscalationStep(after_minutes=10, to="secondary")]
MAX_ESCALATION_STEPS = 8


class KnownSshKey(BaseModel):
    """An SSH key that is expected on a server: who uses it, as which user and from which networks (CIDR)."""

    label: str
    fingerprint: str = Field(pattern=r"^SHA256:\S+$")  # as ssh-keygen -lf prints it
    user: str
    hosts: list[str] = []  # servers the key is expected on (HOST_NAME there); empty: all
    # Parsed once at startup, so a typo fails the start and not a login review.
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = Field(min_length=1)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Shown in the web UI and in the analyst prompt, e.g. "Acme". Empty: just "Pikett".
    project_name: str = ""
    # Language of the web UI, Slack messages, ntfy pushes, reports and the analysis.
    language: Literal["en", "de"] = "en"
    # IANA time zone name. Times are shown in it, and it also sets the day boundary of the schedule (digest time),
    # the agent budget day, the on-call week, SSH quiet hours and the reboot window.
    timezone: str = "UTC"
    # A few sentences about your stack for the analyst: services, frameworks, how you deploy. Plain text.
    agent_stack_description: str = ""

    environment: str = "local"
    log_level: str = "INFO"
    # Commit SHA of the running image, injected at build time.
    service_version: str = "dev"

    database_url: str = "postgresql+asyncpg://ops:ops@localhost:5436/ops"
    # Public base URL of this service as seen by the team (Tailscale name); used for links in messages.
    base_url: str = "http://localhost:8030"

    # Slack runs in Socket Mode (outbound only). Without both tokens, messages are only logged.
    slack_bot_token: SecretStr | None = None
    slack_app_token: SecretStr | None = None
    slack_alerts_channel: str = ""
    slack_ops_channel: str = ""
    # Only these Slack user ids may press buttons.
    slack_allowed_users: list[str] = []

    ntfy_url: str = "https://ntfy.sh"
    ntfy_token: SecretStr | None = None

    # JSON list of {name, slack_user_id, ntfy_topic}. The first entry is on call in the week of oncall_anchor.
    oncall_people: list[Person] = []
    # Monday that starts rotation week 0 (ISO date).
    oncall_anchor: str = "2026-10-19"
    # Alerts of one host that arrive together become one incident (app/incidents/grouping.py). An incident whose
    # first alert is a key absorbs the listed alerts of the same host for as long as it is open, JSON like
    # {"AppHostSilent": ["ContainerGone"]}. Set {} to group by the time window only.
    alert_suppressions: dict[str, list[str]] = {"AppHostSilent": ["ContainerGone"]}
    # The escalation chain of a P1 nobody acknowledges, JSON like
    # [{"after_minutes": 0, "to": "primary"}, {"after_minutes": 5, "to": "primary", "channel": "call"},
    #  {"after_minutes": 10, "to": "secondary"}, {"after_minutes": 20, "to": "everyone"}].
    # `to` is primary, secondary or everyone; `channel` is push (ntfy) or call (the webhook below). The first step is
    # the first page and is repeated every page_repeat_minutes; every later step runs once.
    escalation: list[EscalationStep] = DEFAULT_ESCALATION
    # The "call" channel: a webhook that a bridge to a phone or SMS provider listens on. Unset: no call channel.
    call_webhook_url: str = ""
    call_webhook_token: SecretStr | None = None
    # An unacknowledged P1 is paged again after this many minutes (0: page once, at most one day).
    page_repeat_minutes: int = Field(5, ge=0, le=1440)

    # The web UI has no login, so its writing routes (maintenance windows on /silences) stay off until this token is
    # set; the forms then ask for it. Windows from Slack need no token: the Slack allow-list applies there.
    web_write_token: SecretStr | None = None
    # Who is at the web UI, from the headers `tailscale serve` adds (Tailscale-User-Login). Trust them only when the
    # service listens on localhost and is reached through Serve alone: from any other path they can be forged.
    web_trust_tailscale_headers: bool = False
    # The header is only read from these peer addresses (the Serve proxy). Behind Docker the proxy shows up as the
    # gateway address of the compose network, not as 127.0.0.1: add it here.
    web_trusted_proxies: list[str] = ["127.0.0.1", "::1"]
    # Tailscale login -> Slack user id, JSON like {"alice@example.com": "U0123456"}. The Slack id is the person the
    # action is recorded for, and SLACK_ALLOWED_USERS decides what they may do, as in Slack. Others read only.
    web_users: dict[str, str] = {}
    # The buttons on the incident page (take over, mute, analyze, approve). Off until you switch it on.
    web_actions: bool = False
    # Maintenance windows that Pikett opens itself while Coolify deploys an application (needs COOLIFY_URL).
    deploy_windows: bool = True
    # More ways to open an incident (app/inputs). A source is off until its secret is set: its webhook is
    # POST /api/v2/inputs/<source>. Sentry (the client secret of an internal integration) and GitHub and Bitbucket
    # (the webhook secret) sign the body; GlitchTip has no signature, so its token goes into the URL (?token=...).
    input_sentry_secret: SecretStr | None = None
    input_glitchtip_token: SecretStr | None = None
    input_github_secret: SecretStr | None = None
    input_bitbucket_secret: SecretStr | None = None
    # GitHub only: failed runs on these branches count (empty: every branch). Bitbucket does not name a branch.
    input_ci_branches: list[str] = ["main", "master"]
    # Open an alert when the latest production deployment of a Coolify application failed (needs COOLIFY_URL).
    coolify_deploy_alerts: bool = False

    # Shared secret of the alert webhook (POST /api/v2/alerts): vmalert sends it as `Authorization: Bearer <token>`
    # (deploy/ops-server/alert-token). Unset: the webhook accepts every caller in the tailnet and the service warns.
    alert_token: SecretStr | None = None

    # Telemetry backends the agent tools read from. On the ops server these are the compose service names.
    # vmalert, to show the rule behind an incident (compose sets it). Empty: the incident page shows the rule name only.
    vmalert_url: str = ""
    # The rule files vmalert runs (compose mounts rules.live here): the weekly review attaches a diff for rules.local/.
    rules_dir: str = ""
    victoria_logs_url: str = "http://localhost:9428"
    victoria_metrics_url: str = "http://localhost:8428"
    victoria_traces_url: str = "http://localhost:10428"

    # The analysis agent. Without a key the agent is off and incidents work as before.
    anthropic_api_key: SecretStr | None = None
    # Three stages: the automatic run uses the fallback model (Haiku), the button "Analyze deeper" uses
    # `agent_model` (Sonnet), the button "Analyze with Opus" uses `agent_deep_model`.
    agent_model: str = "claude-sonnet-5-5"
    agent_deep_model: str = "claude-opus-5-5"
    agent_max_iterations: int = Field(default=12, gt=0)
    agent_max_tokens: int = Field(default=8000, gt=0)
    agent_timeout_seconds: int = Field(default=300, gt=0)  # one whole analysis: all model and tool calls together
    # Daily limit in USD (a day in `timezone`). Over it only the fallback model runs, up to twice the budget.
    agent_daily_budget_usd: float = Field(default=5.0, gt=0)
    agent_fallback_model: str = "claude-haiku-5-5"
    agent_auto_analyze: bool = True  # analyse P1 and P2 incidents when they open; off: only the button
    agent_max_parallel: int = Field(default=2, gt=0)  # analyses running at the same time, which bounds the overshoot

    # Own runbook catalog, used instead of runner/catalog.json when the file exists (README, "Runbook catalog").
    catalog_file: Path = Path("/etc/pikett/catalog.json")

    # Security checks (app/security). One token per server (HOST_NAME there -> token); a report is accepted only with
    # the token of the server it names, so one server cannot report for the other. Empty: reports are refused.
    host_report_tokens: dict[str, SecretStr] = {}
    # Servers that run the collector (HOST_NAME there). An expected report that stops arriving opens a P2.
    security_hosts: list[str] = []
    # Servers that reboot themselves after updates (the ops server, Sunday 05:00); the others get a question in Slack.
    self_rebooting_hosts: list[str] = []
    # SSH login review: users that are expected at all, and those that may log in at night (the pipeline).
    ssh_known_users: list[str] = ["root", "deploy"]
    ssh_any_time_users: list[str] = ["deploy"]
    # Known keys by fingerprint (JSON in SSH_KNOWN_KEYS). Once any key applies to a server, a login with another key,
    # or with a listed key as another user or from another network, is reported on its own; a login that matches is
    # usual at any time. Keep the networks narrow: a stolen key used from them stays silent. Empty: the review judges
    # by network, user and time only.
    ssh_known_keys: list[KnownSshKey] = []
    # Coolify database UUIDs whose backups are checked through the Coolify API (COOLIFY_URL, COOLIFY_TOKEN).
    # Empty: the backup check is off and the digest says so.
    backup_databases: list[str] = []

    # OSV scan of the dependencies and the agent's change tools (commits and diffs between deploys): repository
    # (workspace/slug) -> its Bitbucket repository access token with the `repository` (read) scope only; workspace
    # tokens need Bitbucket Premium. Empty: the scan is off and the digest says so.
    bitbucket_read_tokens: dict[str, SecretStr] = {}
    # Fix pull requests: repository -> a Bitbucket repository access token with the scopes repository:write
    # and pullrequest:write. The ops service only ever writes branches named ops-fix/... and opens pull requests; it
    # never merges. Empty: no fix pull requests are offered.
    bitbucket_write_tokens: dict[str, SecretStr] = {}

    # Coolify version check and the agent's change tools (deploys): base URL of the Coolify instance and an API token
    # with read rights only. Without both the agent has no `recent_changes`.
    coolify_url: str | None = None
    coolify_token: SecretStr | None = None

    # The ops-runner (runner/). One token per server (RUNNER_TOKENS: HOST_NAME there -> token); the runner
    # of a server can fetch and report only jobs of that server. The signing key is the 32 byte seed of the Ed25519
    # key in base64; its public half is on the app servers. Without the key no job is ever delivered.
    runner_tokens: dict[str, SecretStr] = {}
    runner_signing_key: SecretStr | None = None
    # Health URLs per server (HOST_NAME -> URLs): after every action the ops service checks that they answer 2xx.
    # A server without URLs gets no health check after an action (and says so in the history).
    runner_health_urls: dict[str, list[str]] = {}
    # The Coolify applications an action may touch, per server: UUID -> name. A runbook that takes an application is
    # created only for a UUID listed here, and the approval message shows the name. Empty: those runbooks are off.
    runner_applications: dict[str, dict[str, str]] = {}

    # healthchecks.io ping URL; unset disables the heartbeat.
    healthchecks_ping_url: str | None = None

    @field_validator("language", mode="before")
    @classmethod
    def _language_from_a_locale_name(cls, value: object) -> object:
        """Many systems set LANGUAGE to a locale list such as `de_AT:de`: the first entry's language part counts."""
        if isinstance(value, str):
            return re.split(r"[:_.@-]", value.strip().lower(), maxsplit=1)[0]
        return value

    @field_validator("alert_token", mode="before")
    @classmethod
    def _empty_alert_token_is_unset(cls, value: object) -> object:
        """Compose passes `ALERT_TOKEN=` as an empty string when .env leaves it blank."""
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("ssh_known_keys")
    @classmethod
    def _fingerprints_are_unique(cls, keys: list[KnownSshKey]) -> list[KnownSshKey]:
        fingerprints = [key.fingerprint for key in keys]
        if len(set(fingerprints)) != len(fingerprints):
            raise ValueError("ssh_known_keys: every fingerprint may be listed once (leave hosts empty for all servers)")
        return keys

    @field_validator("timezone")
    @classmethod
    def _timezone_exists(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, OSError) as error:
            raise ValueError(f"unknown time zone {value!r}, use an IANA name like Europe/Vienna") from error
        return value

    @model_validator(mode="after")
    def _agent_models_are_priced_and_different(self) -> "Settings":
        for name in ("agent_model", "agent_deep_model", "agent_fallback_model"):
            if getattr(self, name) not in PRICED_MODELS:
                raise ValueError(
                    f"{name} must be one of {sorted(PRICED_MODELS)}: add a price in app/agent/pricing.py first"
                )
        for key in self.ssh_known_keys:
            if unknown := set(key.hosts) - set(self.security_hosts):
                raise ValueError(
                    f"ssh_known_keys: {key.label} names {sorted(unknown)}, which are not in security_hosts"
                )
        tokens = [t.get_secret_value() for t in self.runner_tokens.values()]
        if len(set(tokens)) != len(tokens):
            raise ValueError("runner_tokens: every server needs its own token")
        if any(len(token) < MIN_TOKEN_LENGTH for token in tokens):
            raise ValueError(f"runner_tokens: a token needs at least {MIN_TOKEN_LENGTH} characters")
        if set(tokens) & {t.get_secret_value() for t in self.host_report_tokens.values()}:
            raise ValueError(
                "runner_tokens must differ from host_report_tokens: the collector token is not a runner token"
            )
        if self.alert_token is not None:
            alert_token = self.alert_token.get_secret_value()
            if len(alert_token) < MIN_TOKEN_LENGTH:
                raise ValueError(f"alert_token needs at least {MIN_TOKEN_LENGTH} characters")
            if alert_token in set(tokens) | {t.get_secret_value() for t in self.host_report_tokens.values()}:
                raise ValueError("alert_token must differ from runner_tokens and host_report_tokens")
        for name in ("sentry_secret", "glitchtip_token", "github_secret", "bitbucket_secret"):
            secret = getattr(self, f"input_{name}")
            if secret is not None and len(secret.get_secret_value()) < MIN_INPUT_SECRET:
                raise ValueError(f"input_{name} needs at least {MIN_INPUT_SECRET} characters")
        others = [t.get_secret_value() for t in (*self.runner_tokens.values(), *self.host_report_tokens.values())]
        if self.alert_token is not None:
            others.append(self.alert_token.get_secret_value())
        secrets = [
            s.get_secret_value()
            for s in (
                self.input_sentry_secret, self.input_glitchtip_token, self.input_github_secret,
                self.input_bitbucket_secret, self.web_write_token,
            )
            if s is not None
        ]  # fmt: skip
        if len(set(secrets)) != len(secrets) or set(secrets) & set(others):
            raise ValueError(
                "webhook secrets and web_write_token must differ from each other and from the other tokens"
            )
        if self.web_write_token is not None and len(self.web_write_token.get_secret_value()) < MIN_INPUT_SECRET:
            raise ValueError(f"web_write_token needs at least {MIN_INPUT_SECRET} characters")
        if self.coolify_deploy_alerts and not (self.coolify_url and self.coolify_token):
            raise ValueError("coolify_deploy_alerts needs coolify_url and coolify_token")
        steps = self.escalation
        if not steps or len(steps) > MAX_ESCALATION_STEPS:
            raise ValueError(f"escalation: one to {MAX_ESCALATION_STEPS} steps")
        if steps[0].after_minutes != 0:
            raise ValueError("escalation: the first step is the first page and has after_minutes 0")
        if any(later.after_minutes <= earlier.after_minutes for earlier, later in zip(steps, steps[1:], strict=False)):
            raise ValueError("escalation: every step comes later than the one before")
        if any(step.channel == "call" for step in steps) and not self.call_webhook_url:
            raise ValueError("escalation: a step uses the call channel, set call_webhook_url")
        if self.call_webhook_url:
            parts = urlsplit(self.call_webhook_url)
            local = parts.hostname in (None, "localhost", "127.0.0.1", "::1") or "." not in (parts.hostname or ".")
            if parts.scheme not in ("http", "https") or (parts.scheme == "http" and not local):
                raise ValueError(
                    "call_webhook_url must be an https URL (http only for localhost or a single-label host name)"
                )
        if len({self.agent_model, self.agent_deep_model, self.agent_fallback_model}) != 3:
            raise ValueError("agent_model, agent_deep_model and agent_fallback_model must differ: they are three tiers")
        return self

    @property
    def brand(self) -> str:
        return f"Pikett · {self.project_name}" if self.project_name else "Pikett"

    @cached_property
    def locale(self) -> Locale:
        return Locale(self.language, ZoneInfo(self.timezone))


@lru_cache
def get_settings() -> Settings:
    return Settings()
