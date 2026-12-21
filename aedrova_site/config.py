"""Explicit launch gates. Public configuration never includes private credentials."""

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse
from uuid import UUID

from cryptography.fernet import Fernet
from sqlalchemy.engine import make_url

from aedrova_site import ai_provider
from aedrova_site.policy import PLAN_POLICY, PLAN_TIERS, SUBSCRIPTION_POLICY

# The production project answers on its own address and on its custom domain. Staging must
# use neither, and the custom domain is only accepted for this project's database.
PRODUCTION_SUPABASE_REF = "cpelagtufyocepnqcqqd"
PRODUCTION_SUPABASE_CUSTOM_HOST = "auth.aedrova.com"
PRODUCTION_SUPABASE_HOSTS = {
    PRODUCTION_SUPABASE_REF + ".supabase.co",
    PRODUCTION_SUPABASE_CUSTOM_HOST,
}


@dataclass
class Config:
    origin: str = "http://127.0.0.1:8090"
    database: str = "sqlite:///work/site.sqlite3"
    production: bool = False
    deployment_environment: str = "unspecified"
    waitlist_only: bool = False
    email_auth_enabled: bool = False
    public_sign_in_enabled: bool = False
    apple_login_enabled: bool = False
    supabase_database: bool = False
    db_pool_size: int = 5
    db_max_overflow: int = 5
    db_pool_timeout: int = 5
    gateway_max_concurrency: int = 8
    provider_deadline_seconds: int = 240
    supabase_url: str = "https://" + PRODUCTION_SUPABASE_CUSTOM_HOST
    supabase_key: str = "sb_publishable_k0ShwloMENXCGppXHEG5NA_-DAmfDgR"
    encryption_key: str = field(default="", repr=False)
    stripe_key: str = field(default="", repr=False)
    stripe_portal_configuration: str = ""
    stripe_icon_file: str = ""
    topup_price_id: str = ""
    webhook_secret: str = field(default="", repr=False)
    push_webhook_secret: str = field(default="", repr=False)
    apns_key: str = field(default="", repr=False)
    apns_key_id: str = ""
    apns_team_id: str = ""
    apns_topic: str = "com.aedrova.desktop"
    fcm_service_account: str = field(default="", repr=False)
    openrouter_enabled: bool = False
    openrouter_key: str = field(default="", repr=False)
    openrouter_extensions: dict = field(default_factory=dict)
    openrouter_approved: dict = field(default_factory=dict)
    openai_key: str = field(default="", repr=False)
    anthropic_key: str = field(default="", repr=False)
    dots_enabled: bool = False
    github_dot_client_id: str = ""
    github_dot_client_secret: str = field(default="", repr=False)
    github_dot_webhook_secret: str = field(default="", repr=False)
    github_bud_writes: bool = False
    figma_bud_client_id: str = ""
    figma_bud_client_secret: str = field(default="", repr=False)
    figma_bud_writes: bool = False
    buffer_bud_client_id: str = ""
    buffer_bud_client_secret: str = field(default="", repr=False)
    buffer_bud_writes: bool = False
    social_publishing_enabled: bool = False
    buffer_primary_social: bool = False
    notion_bud_client_id: str = ""
    notion_bud_client_secret: str = field(default="", repr=False)
    notion_bud_writes: bool = False
    # Unused since Supabase moved to its hosted MCP server (dynamic registration); kept so
    # existing deployments' settings still load. Safe to remove with the deploy files.
    supabase_bud_client_id: str = ""
    supabase_bud_client_secret: str = field(default="", repr=False)
    stripe_bud_client_id: str = ""
    stripe_bud_client_secret: str = field(default="", repr=False)
    stripe_bud_authorize_url: str = "https://marketplace.stripe.com/oauth/v2/authorize"
    stripe_bud_writes: bool = False
    vercel_bud_client_id: str = ""
    vercel_bud_client_secret: str = field(default="", repr=False)
    vercel_bud_slug: str = ""
    vercel_bud_writes: bool = False
    linear_bud_writes: bool = False
    supabase_bud_writes: bool = False
    # Linear and Supabase connect over their hosted MCP servers; each stays off until its
    # tool pins are re-captured from a live connection.
    linear_mcp: bool = False
    supabase_mcp: bool = False
    # Google Docs, Slides and Sheets share one Google connection; everything Google stays hidden
    # until the flag is on.
    google_docs_enabled: bool = False
    google_bud_client_id: str = ""
    google_bud_client_secret: str = field(default="", repr=False)
    google_picker_api_key: str = field(default="", repr=False)
    google_picker_app_id: str = ""
    search_bud_key: str = field(default="", repr=False)
    search_bud_daily_limit: int = 100
    search_bud_workspace_daily_limit: int = 10
    meetings_enabled: bool = False
    meeting_context_enabled: bool = False
    speech_enabled: bool = False
    chat_speech_enabled: bool = False
    speech_rate_microusd_per_minute: int = 6000
    speech_key: str = field(default="", repr=False)
    livekit_url: str = ""
    livekit_api_key: str = field(default="", repr=False)
    livekit_api_secret: str = field(default="", repr=False)
    stripe_test_mode: bool = False
    checkout_enabled: bool = False
    personal_billing_enabled: bool = False
    gateway_enabled: bool = False
    ai_pilot_workspace: str = ""
    development_ai: bool = False
    bud_tasks_enabled: bool = False
    # A Bud mentioned in a channel may start a task there (needs bud_tasks_enabled).
    bud_channel_tasks: bool = False
    # An owner may call their personal Bud into a channel (migration 202612200001).
    personal_bud_calls: bool = False
    bud_model_provider: str = "openai"
    # Included AI (the coding gateway, research, translations): "openai" or "azure".
    ai_provider: str = "openai"
    azure_openai_endpoint: str = ""
    azure_openai_deployment: str = ""
    azure_openai_key: str = field(default="", repr=False)
    # Model id to Azure deployment name, for deployments not named after their model.
    azure_openai_deployments: dict = field(default_factory=dict)
    bud_task_budget_microusd: int = 500000
    bud_monitor_report_budget_microusd: int = 100000
    bud_task_max_steps: int = 24
    usage_limits: dict = field(default_factory=dict)
    company_budget_microusd: int = 100_000_000
    free_pool_microusd: int = 25_000_000
    space_hierarchy_enabled: bool = False
    budget_alert_thresholds: str = "75,90"
    free_enabled: bool = False
    early_access_enabled: bool = False
    # Allowances early-access gifts use: "monthly" is Pro-sized, "annual" is Teams-sized.
    early_access_plan: str = "annual"
    plans: dict = field(default_factory=dict)
    models: dict = field(default_factory=dict)
    download_path: str = ""
    download_sha256: str = ""
    release_ready: bool = False
    legal_ready: bool = False
    # Shared password for the invited beta download. Empty keeps downloads ungated.
    beta_password: str = field(default="", repr=False)
    # Private Cloudflare R2 bucket holding the beta installer; links are signed and short-lived.
    r2_endpoint: str = ""
    r2_bucket: str = ""
    r2_access_key_id: str = field(default="", repr=False)
    r2_secret_access_key: str = field(default="", repr=False)

    @property
    def beta_download_ready(self):
        """Only the password-gated beta serves the R2 installer, never an open download."""
        return bool(
            self.beta_password
            and self.r2_endpoint.startswith("https://")
            and self.r2_bucket
            and self.r2_access_key_id
            and self.r2_secret_access_key
        )

    def managed_ai_for(self, workspace):
        return self.gateway_enabled and (
            not self.ai_pilot_workspace or workspace == self.ai_pilot_workspace
        )

    @classmethod
    def load(cls):
        kwargs = {}
        for name, item in cls.__dataclass_fields__.items():
            raw = os.environ.get("AEDROVA_" + name.upper())
            if (
                name in {"plans", "models", "usage_limits", "azure_openai_deployments"}
                and raw is None
            ):
                config_file = os.environ.get("AEDROVA_" + name.upper() + "_FILE")
                if config_file:
                    path = Path(config_file)
                    values = json.loads(path.read_text())
                    if name == "models" and "include" in values:
                        filenames = values.pop("include")
                        if isinstance(filenames, str):
                            filenames = [filenames]
                        if not isinstance(filenames, list) or not filenames:
                            raise ValueError(
                                "Model includes must name files in the same directory."
                            )
                        for filename in filenames:
                            if not isinstance(filename, str) or Path(filename).name != filename:
                                raise ValueError(
                                    "Model includes must name files in the same directory."
                                )
                            included = json.loads(path.with_name(filename).read_text())
                            if "include" in included or included.keys() & values.keys():
                                raise ValueError(
                                    "Model includes must define distinct provider profiles."
                                )
                            values.update(included)
                    kwargs[name] = values
                    continue
            if raw is None:
                continue
            if item.type is bool:
                kwargs[name] = raw.lower() == "true"
            elif item.type is int:
                kwargs[name] = int(raw)
            elif name in {
                "openrouter_extensions",
                "openrouter_approved",
                "plans",
                "models",
                "usage_limits",
                "azure_openai_deployments",
            }:
                kwargs[name] = json.loads(raw)
            else:
                kwargs[name] = raw
        config = cls(**kwargs)
        config.validate()
        return config

    def validate(self):
        if self.push_webhook_secret and len(self.push_webhook_secret) < 32:
            raise ValueError("The push webhook secret needs at least 32 characters.")
        if self.beta_password and len(self.beta_password) < 12:
            raise ValueError("The beta password needs at least 12 characters.")
        if self.buffer_primary_social and not (
            self.dots_enabled
            and self.social_publishing_enabled
            and self.origin.startswith("https://")
            and self.buffer_bud_client_id
            and self.buffer_bud_client_secret
        ):
            raise ValueError(
                "Configure Buffer account sign-in before switching the social catalog."
            )
        for name, minimum, maximum in (
            ("db_pool_size", 1, 50),
            ("db_max_overflow", 0, 50),
            ("db_pool_timeout", 1, 30),
            ("gateway_max_concurrency", 1, 64),
            ("provider_deadline_seconds", 30, 600),
        ):
            value = getattr(self, name)
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f"Configure a bounded {name} between {minimum} and {maximum}.")
        if self.encryption_key:
            try:
                Fernet(self.encryption_key.encode())
            except (ValueError, TypeError) as error:
                raise ValueError("Configure a valid persistent server Fernet key.") from error
        parsed = urlparse(self.origin)
        if (
            parsed.scheme not in {"https", "http"}
            or not parsed.hostname
            or parsed.path not in {"", "/"}
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Set a valid website origin, without a path.")
        if self.production:
            if parsed.scheme != "https" or not self.database.startswith("postgresql"):
                raise ValueError("Production requires HTTPS and PostgreSQL.")
            if not self.encryption_key:
                raise ValueError(
                    "Configure the server encryption key in the deployment secret store."
                )
        if self.deployment_environment not in {
            "unspecified",
            "development",
            "staging",
            "production",
        }:
            raise ValueError("Choose development, staging or production environment.")
        if self.deployment_environment == "staging":
            if not self.production or not self.supabase_database:
                raise ValueError("Staging requires HTTPS and a separate Supabase database.")
            if urlparse(self.supabase_url).hostname in PRODUCTION_SUPABASE_HOSTS:
                raise ValueError("Staging must not use the production Supabase project.")
            if parsed.hostname in {
                "aedrova.com",
                "www.aedrova.com",
                "aedrova-connectors.onrender.com",
            }:
                raise ValueError("Staging requires its own service origin.")
            if self.checkout_enabled or self.release_ready or self.development_ai:
                raise ValueError(
                    "Staging cannot enable public checkout, downloads or development bypass."
                )
            if self.stripe_key.startswith("sk_live_") or self.stripe_bud_client_secret.startswith(
                "sk_live_"
            ):
                raise ValueError("Staging must use Stripe test credentials only.")
        if self.supabase_database:
            try:
                database = make_url(self.database)
                database_port = database.port
            except Exception:
                raise ValueError(
                    "Configure a valid private Supabase database connection."
                ) from None
            project_host = urlparse(self.supabase_url).hostname or ""
            if project_host == PRODUCTION_SUPABASE_CUSTOM_HOST:
                project_ref = PRODUCTION_SUPABASE_REF
            elif re.fullmatch(r"[a-z0-9]{20}\.supabase\.co", project_host):
                project_ref = project_host.split(".")[0]
            else:
                raise ValueError("Use a valid hosted Supabase project URL.")
            if (
                database.drivername != "postgresql+psycopg"
                or database.username != "aedrova_website." + project_ref
                or not database.password
                or not (database.host or "").endswith(".pooler.supabase.com")
                or database_port != 5432
                or database.database != "postgres"
                or database.query.get("sslmode") not in {"require", "verify-ca", "verify-full"}
                or self.db_pool_size + self.db_max_overflow > 3
            ):
                raise ValueError(
                    "Use the restricted Aedrova website role, Supabase session pooler "
                    "on port 5432, TLS and at most three pooled connections."
                )
        if self.ai_pilot_workspace:
            try:
                pilot = str(UUID(self.ai_pilot_workspace))
            except ValueError:
                raise ValueError("The AI pilot requires a workspace UUID.") from None
            if pilot != self.ai_pilot_workspace or not self.waitlist_only:
                raise ValueError("Use a canonical workspace UUID for the waitlist AI pilot.")
        if self.waitlist_only and (
            self.checkout_enabled
            or (self.gateway_enabled and not self.ai_pilot_workspace)
            or self.meetings_enabled
            or self.chat_speech_enabled
            or self.free_enabled
        ):
            raise ValueError(
                "Waitlist launch must keep checkout, managed AI and meetings disabled."
            )
        if self.dots_enabled and not self.encryption_key:
            raise ValueError("Dots require a persistent server encryption key.")
        if bool(self.github_dot_client_id) != bool(self.github_dot_client_secret):
            raise ValueError("Configure both GitHub Dot OAuth credentials server-side.")
        for provider in ("figma", "notion", "supabase", "stripe", "vercel"):
            if bool(getattr(self, provider + "_bud_client_id")) != bool(
                getattr(self, provider + "_bud_client_secret")
            ):
                raise ValueError(
                    "Configure both " + provider + " Bud OAuth credentials server-side."
                )
        if self.vercel_bud_slug and not re.fullmatch(
            r"[a-z0-9][a-z0-9-]{0,100}", self.vercel_bud_slug
        ):
            raise ValueError("Configure a valid Vercel integration slug.")
        stripe_url = urlparse(self.stripe_bud_authorize_url)
        if (
            stripe_url.scheme != "https"
            or stripe_url.netloc != "marketplace.stripe.com"
            or not re.fullmatch(
                r"/oauth/v2/(?:chnlink_[A-Za-z0-9]{1,100}/)?authorize", stripe_url.path
            )
            or stripe_url.fragment
        ):
            raise ValueError("Use the Stripe Marketplace OAuth install link.")
        if self.search_bud_daily_limit < 1 or self.search_bud_workspace_daily_limit < 1:
            raise ValueError("Managed Search requires positive daily request limits.")
        if self.meeting_context_enabled and not self.meetings_enabled:
            raise ValueError("Meeting context requires the enabled meeting service.")
        if self.speech_rate_microusd_per_minute <= 0:
            raise ValueError("Configure a positive speech cost estimate.")
        if self.chat_speech_enabled and (not self.supabase_database or not self.speech_key):
            raise ValueError(
                "Chat dictation needs restricted Supabase and a server-only speech key."
            )
        if self.speech_enabled and (
            not self.meeting_context_enabled or not self.supabase_database or not self.speech_key
        ):
            raise ValueError(
                "Speech needs meeting context, restricted Supabase PostgreSQL "
                "and a server-only speech key."
            )
        if self.meetings_enabled:
            media = urlparse(self.livekit_url)
            if (
                media.scheme != "wss"
                or not media.hostname
                or media.username
                or media.password
                or media.query
                or media.fragment
                or media.path not in {"", "/"}
                or not self.livekit_api_key
                or len(self.livekit_api_secret) < 32
                or not media.hostname.endswith(".livekit.cloud")
                or not self.encryption_key
            ):
                raise ValueError(
                    "Meetings require LiveKit Cloud credentials and a persistent "
                    "server encryption key."
                )
        if self.development_ai and (
            self.production
            or self.checkout_enabled
            or self.release_ready
            or self.waitlist_only
            or not self.database.startswith("sqlite:///")
            or urlparse(self.origin).hostname not in {"127.0.0.1", "localhost", "::1"}
            or urlparse(self.origin).scheme != "http"
        ):
            raise ValueError("Development AI is restricted to private loopback SQLite testing.")
        from aedrova_site import openrouter

        openrouter.validate(self)
        if self.gateway_enabled and not self.openrouter_enabled:
            if not self.models:
                raise ValueError("Managed AI requires approved models and rates.")
            for provider in self.models:
                if not (ai_provider.key(self) if provider == "codex" else self.anthropic_key):
                    raise ValueError("Configure every enabled provider's server-only API key.")
        if self.ai_provider not in {"openai", "azure"}:
            raise ValueError("Choose the openai or azure included AI provider.")
        if self.ai_provider == "azure" and not (
            ai_provider.valid_azure_endpoint(self.azure_openai_endpoint) and self.azure_openai_key
        ):
            raise ValueError(
                "Azure included AI requires an HTTPS Azure OpenAI resource endpoint "
                "and a server-only key."
            )
        if not isinstance(self.azure_openai_deployments, dict) or not all(
            isinstance(k, str) and isinstance(v, str) and v.strip()
            for k, v in self.azure_openai_deployments.items()
        ):
            raise ValueError("Azure deployments must map each model id to a deployment name.")
        if self.bud_model_provider not in {"openai", "azure"}:
            raise ValueError("Choose the openai or azure Bud model provider.")
        if self.bud_model_provider == "azure":
            if (
                not self.azure_openai_deployment
                or not self.azure_openai_key
                or not ai_provider.valid_azure_endpoint(self.azure_openai_endpoint)
            ):
                raise ValueError(
                    "Azure Bud models require an HTTPS Azure OpenAI endpoint, "
                    "a deployment name and a server-only key."
                )
        if (
            type(self.bud_task_budget_microusd) is not int
            or not 0 < self.bud_task_budget_microusd <= 5_000_000
        ):
            raise ValueError("Configure a Bud task cost budget between 1 and 5000000 micro-USD.")
        if (
            type(self.bud_monitor_report_budget_microusd) is not int
            or not 0 < self.bud_monitor_report_budget_microusd <= 1_000_000
        ):
            raise ValueError(
                "Configure a Bud daily update cost budget between 1 and 1000000 micro-USD."
            )
        if type(self.bud_task_max_steps) is not int or not 1 <= self.bud_task_max_steps <= 200:
            raise ValueError("Configure a bounded Bud task step limit between 1 and 200.")
        if self.bud_channel_tasks and not self.bud_tasks_enabled:
            raise ValueError("Channel Bud tasks require Bud tasks.")
        if self.bud_tasks_enabled and not self.openrouter_enabled:
            if "codex" not in self.models:
                raise ValueError("Bud tasks require approved codex model rates.")
            if self.bud_model_provider == "openai" and not self.openai_key:
                raise ValueError("Bud tasks require the server-only OpenAI key.")
        from aedrova_site.budgets import policies

        usage_policy = policies(self.usage_limits)
        if min(self.company_budget_microusd, self.free_pool_microusd) <= 0:
            raise ValueError("Company and Free pool budgets must be positive.")
        if self.early_access_plan not in ("monthly", "annual"):
            raise ValueError(
                "Early access plan must be monthly (Pro-sized) or annual (Teams-sized)."
            )
        if self.early_access_enabled and (not self.free_enabled or self.waitlist_only):
            raise ValueError("Early access requires enabled Free access outside waitlist mode.")
        if self.free_enabled and not (
            self.gateway_enabled or self.speech_enabled or self.chat_speech_enabled
        ):
            raise ValueError("Free activation requires a configured AI or speech service.")
        for name, plan in self.plans.items():
            if name not in SUBSCRIPTION_POLICY or not plan.get("price_id", "").startswith("price_"):
                raise ValueError("Use approved Stripe plan and price identifiers.")
            for key in ("amount_cents", "allowance_microusd", "concurrency"):
                if type(plan.get(key)) is not int or plan[key] <= 0:
                    raise ValueError(
                        "Plans require positive approved price, allowance and concurrency."
                    )
            expected_policy = {
                **SUBSCRIPTION_POLICY[name],
                "allowance_microusd": usage_policy[PLAN_TIERS.get(name, name)]["budget"]
                * (12 if SUBSCRIPTION_POLICY[name]["interval"] == "year" else 1),
            }
            if any(plan.get(key) != value for key, value in expected_policy.items()):
                raise ValueError("Plan limits must match the published beta policy.")
            if plan.get("currency", "usd") != "usd":
                raise ValueError("This beta checkout currently supports USD plans.")
        codex = self.models.get("codex", {})
        if (
            self.bud_tasks_enabled
            and self.bud_model_provider == "azure"
            and codex.get("build_reasoning_effort")
        ):
            model_id = codex["id"]
            if self.azure_openai_deployment != self.azure_openai_deployments.get(
                model_id, model_id
            ):
                raise ValueError(
                    "The Azure Bud deployment must explicitly match the approved model profile."
                )
        for provider, model in self.models.items():
            if provider not in {"codex", "claude_code"} or not model.get("id"):
                raise ValueError("Configure an explicitly approved provider model.")
            if "reasoning_efforts" in model or "build_reasoning_effort" in model:
                efforts = model.get("reasoning_efforts")
                effort = model.get("build_reasoning_effort")
                if (
                    provider != "codex"
                    or not isinstance(efforts, list)
                    or any(
                        not isinstance(value, str)
                        or value not in ("none", "minimal", "low", "medium", "high", "xhigh", "max")
                        for value in efforts
                    )
                    or effort not in efforts
                ):
                    raise ValueError("Configure a supported Responses reasoning effort for builds.")
            if "claude_effort" in model and (
                provider != "claude_code"
                or model["claude_effort"] not in ("low", "medium", "high", "xhigh", "max")
            ):
                raise ValueError("Configure a supported Claude effort.")
            for key in (
                "max_input_tokens",
                "max_output_tokens",
                "cache_read_rate",
                "cache_write_rate",
                "cache_long_write_rate",
            ):
                if key in model and (type(model[key]) is not int or model[key] <= 0):
                    raise ValueError("Model capacity and cache rates must be positive integers.")
            choices = model.get("choices", [])
            if not isinstance(choices, list):
                raise ValueError("Configure selectable models as a list of profiles.")
            seen = {model["id"]}
            for choice in choices:
                if (
                    not isinstance(choice, dict)
                    or not isinstance(choice.get("id"), str)
                    or not choice["id"]
                    or choice["id"] in seen
                    or not isinstance(choice.get("label"), str)
                    or any(
                        type(choice.get(rate)) is not int or choice[rate] <= 0
                        for rate in (
                            "input_rate",
                            "output_rate",
                            "cache_read_rate",
                            "cache_write_rate",
                            "cache_long_write_rate",
                        )
                    )
                ):
                    raise ValueError("Selectable models need unique IDs, labels, and rates.")
                seen.add(choice["id"])
            if model.get("research_model", model["id"]) not in seen:
                raise ValueError("Auto research must select a configured model.")
            for key in ("input_rate", "output_rate"):
                if type(model.get(key)) is not int or model[key] <= 0:
                    raise ValueError("Configure micro-USD per million token rates for every model.")
        if self.stripe_portal_configuration and not self.stripe_portal_configuration.startswith(
            "bpc_"
        ):
            raise ValueError("Use a Stripe billing portal configuration identifier.")
        if self.topup_price_id and not self.topup_price_id.startswith("price_"):
            raise ValueError("Use a Stripe price identifier for optional AI credit purchases.")
        if self.release_ready:
            path = Path(self.download_path)
            if not path.is_file() or path.suffix != ".dmg" or len(self.download_sha256) != 64:
                raise ValueError("Release requires a verified DMG and its SHA-256 digest.")
            with path.open("rb") as stream:
                checksum = hashlib.file_digest(stream, "sha256").hexdigest()
            manifest_path = path.with_suffix(".manifest.json")
            if not manifest_path.is_file():
                raise ValueError("Public release requires its signing/notarization manifest.")
            manifest = json.loads(manifest_path.read_text())
            if manifest.get("public_release") is not True or manifest.get("sha256") != checksum:
                raise ValueError("Preview or unverified installers cannot be released.")
            if checksum != self.download_sha256:
                raise ValueError("The Mac installer does not match its release digest.")
            if (
                not re.fullmatch(r"\d{1,4}\.\d{1,4}\.\d{1,4}", str(manifest.get("version", "")))
                or manifest.get("architecture") not in {"arm64", "x86_64", "universal2"}
                or not re.fullmatch(r"\d{1,2}\.\d{1,2}", str(manifest.get("minimum_macos", "")))
            ):
                raise ValueError(
                    "Release manifest requires version, processor and macOS requirements."
                )
        if self.stripe_test_mode and not self.stripe_key.startswith(("sk_test_", "rk_test_")):
            raise ValueError(
                "Stripe sandbox mode requires a test secret key; live keys are rejected."
            )
        if self.stripe_test_mode and self.database == "sqlite:///work/site.sqlite3":
            raise ValueError("Use a separate sandbox billing database.")
        if self.stripe_test_mode and self.gateway_enabled:
            raise ValueError("Sandbox payments cannot enable paid model execution.")
        if self.stripe_test_mode and self.production:
            raise ValueError("Stripe sandbox checkout must use a non-production staging server.")
        billing_ready = (
            self.stripe_key
            and self.webhook_secret
            and PLAN_POLICY.keys() <= self.plans.keys()
            and self.encryption_key
        )
        public_ready = (
            self.legal_ready
            and self.release_ready
            and self.gateway_enabled
            and "codex" in self.models
            and self.stripe_key.startswith(("sk_live_", "rk_live_"))
        )
        if self.checkout_enabled and not (
            billing_ready and (self.stripe_test_mode or public_ready)
        ):
            raise ValueError(
                "Checkout requires approved plans, persistent encryption, billing and "
                "either explicit sandbox mode or every legal, release and gateway gate."
            )
        if (
            self.checkout_enabled
            and not self.stripe_test_mode
            and not self.personal_billing_enabled
        ):
            raise ValueError("Live checkout requires individual account billing.")
