"""Which webhook sources are on: one adapter for every source whose secret is set."""

from app.config import Settings
from app.inputs import InputAdapter
from app.inputs.ci import BitbucketInput, GitHubInput
from app.inputs.glitchtip import GlitchTipInput
from app.inputs.sentry import SentryInput


def build_inputs(settings: Settings) -> dict[str, InputAdapter]:
    adapters: dict[str, InputAdapter] = {}
    if settings.input_sentry_secret is not None:
        adapters["sentry"] = SentryInput(settings.input_sentry_secret, settings.locale)
    if settings.input_glitchtip_token is not None:
        adapters["glitchtip"] = GlitchTipInput(settings.input_glitchtip_token)
    if settings.input_github_secret is not None:
        adapters["github"] = GitHubInput(settings.input_github_secret, settings.input_ci_branches, settings.locale)
    if settings.input_bitbucket_secret is not None:
        adapters["bitbucket"] = BitbucketInput(settings.input_bitbucket_secret, settings.locale)
    return adapters
