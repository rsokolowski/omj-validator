import secrets
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import model_validator
from pathlib import Path
from typing import Optional


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    # E2E Testing Mode - enables test utility endpoints
    e2e_mode: bool = False

    # Authentication
    auth_disabled: bool = False  # Set to True to disable all auth (local dev)
    auth_key: str = ""  # Deprecated, kept for backward compatibility

    # Google OAuth
    google_client_id: Optional[str] = None
    google_client_secret: Optional[str] = None

    # Access control
    # Public access: when True, all authenticated users can submit (with rate limits)
    # Allowlisted users still bypass rate limits
    public_access: bool = False

    # Email allowlist (comma-separated) - used for rate limit bypass when public_access=True
    # When public_access=False, only allowlisted users get full access
    allowed_emails: Optional[str] = None  # e.g., "user1@gmail.com,user2@gmail.com"

    # Admin emails (comma-separated) - users with access to admin panel
    admin_emails: Optional[str] = None  # e.g., "admin1@gmail.com,admin2@gmail.com"

    # Option 2: Google Groups API (requires Workspace Admin + Domain-Wide Delegation)
    google_group_email: str = "omj-validator-alpha@googlegroups.com"
    google_service_account_json: Optional[str] = None  # JSON string or file path

    # Session - MUST be set explicitly in production for multi-worker consistency
    session_secret_key: Optional[str] = None

    # Public URL of the frontend, used for the OAuth callback URL (the API sits
    # behind the Next.js proxy and cannot see it). Production sets it although
    # frontend and API share one origin behind nginx. It is also trusted as an
    # Origin by the cross-site request guard (app/csrf.py).
    frontend_url: Optional[str] = None
    # True only when the frontend is served from a different SITE than the API.
    # Then the session cookie needs SameSite=None and the API needs CORS; any
    # other deployment keeps SameSite=Lax (cross-site POSTs carry no session).
    split_deployment: bool = False

    @model_validator(mode="after")
    def validate_session_secret(self):
        """Ensure session_secret_key is set in production (when auth is enabled)."""
        if not self.auth_disabled and not self.session_secret_key:
            # Auto-generate for development, but warn
            import logging
            logging.warning(
                "SESSION_SECRET_KEY not set. Generating random key. "
                "This will cause session loss on restart and issues with multiple workers. "
                "Set SESSION_SECRET_KEY in production!"
            )
            self.session_secret_key = secrets.token_hex(32)
        elif self.auth_disabled and not self.session_secret_key:
            # Auth disabled, generate a throwaway key
            self.session_secret_key = secrets.token_hex(32)
        return self

    # AI Provider Selection
    ai_provider: str = "gemini"

    # Gemini API Configuration
    gemini_api_key: Optional[str] = None
    gemini_model: str = "gemini-3.8-flash"
    gemini_timeout: int = 90
    gemini_api_base_url: Optional[str] = None  # Custom API endpoint for testing
    gemini_debug_logs: bool = False  # Enable verbose debug logging for Gemini API
    gemini_thinking_level: str = "low"  # Thinking effort: "low" (fast) or "high" (thorough)
    gemini_media_resolution: str = "high"  # Global resolution for PDFs: "low", "medium", "high"
    gemini_media_resolution_images: str = "ultra_high"  # Per-part resolution for student images (Gemini 3 only): "high", "ultra_high"
    gemini_disable_file_cache: bool = False  # Disable PDF file caching (forces fresh upload each request)

    # Anthropic (Claude) API Configuration - selectable in /admin/settings
    anthropic_api_key: Optional[str] = None
    anthropic_api_base_url: Optional[str] = None  # Custom endpoint for testing
    anthropic_effort: str = "high"        # output_config.effort for grading
    anthropic_effort_aux: str = "medium"  # extraction, hints, patterns
    anthropic_timeout: int = 180
    # GDPR gate: Anthropic is a processor only once the DPIA/regulamin cover it
    # and the owner has signed off. False keeps every request on Gemini.
    anthropic_processor_approved: bool = False

    # Automatic failover: when the active provider cannot serve a call
    # (auth/permission, model gone, 429, 502/503/504, no connection) the call
    # is retried once on AI_FAILOVER_MODEL (a Claude primary: on the env Gemini
    # default) - only if that provider passes the gates above (key set; for
    # Anthropic ANTHROPIC_PROCESSOR_APPROVED). Never on a content/safety block,
    # an abuse verdict or an unreadable answer; timeouts and 500s (which the
    # request's content can cause) only feed the breaker - app/ai/failover.py.
    ai_failover_enabled: bool = True
    ai_failover_model: str = "claude-opus-5-5"  # any model from app/ai/models_catalog.py
    # Circuit breaker: after a permanent-looking error (401/403/404) - or this
    # many transient ones in a row - every call goes straight to the backup
    # for ai_failover_breaker_minutes.
    ai_failover_breaker_minutes: int = 15
    ai_failover_breaker_threshold: int = 3

    # Global cap on estimated AI spend in a rolling 24 h window (USD; grading
    # + extraction/hints/patterns). 0 disables it. Telegram alert at 80% and 100%.
    ai_daily_spend_limit_usd: float = 25.0
    # Grading jobs running AI calls at once in the background worker; the rest
    # wait (status stays "pending") for at most ai_grading_queue_timeout seconds.
    ai_grading_max_concurrent: int = 4
    ai_grading_queue_timeout: int = 300

    # Google Cloud Translation v2 (for status message translation EN->PL)
    translate_enabled: bool = False  # Enable status message translation
    translate_api_key: Optional[str] = None  # API key for Translation v2 Basic
    translate_timeout: float = 2.0  # Translation timeout in seconds
    translate_api_endpoint: Optional[str] = None  # Custom endpoint for e2e testing

    # Telegram notifications: anonymous submission digest + operational alerts
    # (app/notifications.py). Disabled unless both are set. Token lives only in
    # .env / .env.prod.
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None

    # Web Push reminders about due patterns (app/push). Off unless both keys are
    # set: VAPID_PUBLIC_KEY = applicationServerKey (base64url, uncompressed P-256
    # point), VAPID_PRIVATE_KEY = raw 32-byte key (base64url). Generate with
    # scripts/generate_vapid_keys.py. Changing the keys invalidates every device.
    vapid_public_key: Optional[str] = None
    vapid_private_key: Optional[str] = None
    vapid_subject: str = "mailto:kontakt@omj-validator.pl"

    # App Configuration
    upload_max_size_mb: int = 10
    # Typed solutions ("solution_text" form field): cap in Unicode code points,
    # i.e. len(). Mirrored by SUBMISSION_TEXT_MAX_CHARS in
    # frontend/src/lib/utils/constants.ts - keep the two in sync by hand.
    submission_text_max_chars: int = 20000

    # Rate Limiting (rolling 24h windows)
    # New accounts per 24h, in two separate pools so that one cannot use up
    # the other: accounts that need no parent (Google, 16+) and accounts that
    # wait for (or got) a parent's consent - login accounts and under-16
    # Google accounts, the kind anyone can create with any parent address.
    rate_limit_new_users_per_day: int = 50           # No parent needed
    rate_limit_new_pending_users_per_day: int = 50   # With a parent
    # New accounts per client IP per 24h (all registration paths). A school
    # lab shares one NAT address, so this allows a whole class (~30) to
    # register in one lesson; counted in memory (single worker), see
    # accounts.service.take_registration_slot
    rate_limit_registrations_per_ip_per_day: int = 30
    rate_limit_submissions_per_user_per_day: int = 30  # Max submissions per user per 24h
    rate_limit_submissions_global_per_day: int = 500   # Max total submissions per 24h
    # Submissions of one user waiting for / in grading at the same time
    rate_limit_submissions_in_flight_per_user: int = 2

    # Private tasks ("Moje zadania"). Grading a private task is a submission and
    # shares the limits above; these cover the AI calls made while CREATING a
    # task, which have no submission row (counted in the ai_usage table).
    rate_limit_private_tasks_per_user_per_day: int = 10     # Tasks created + hint regenerations
    rate_limit_private_extracts_per_user_per_day: int = 15  # Photo -> text extractions
    rate_limit_ai_usage_global_per_day: int = 1000          # All non-submission AI calls
    # abuse_score (0-100) at or above which extraction / hint generation /
    # pattern calls are treated as a manipulation attempt and nothing is saved,
    # and a graded solution gets 0 points whatever issue_type the model chose
    private_abuse_threshold: int = 70
    # Patterns ("Wzorce"): AI calls while writing a pattern (ai_usage kinds
    # pattern_refine / pattern_suggest / pattern_link). Recall reviews make none.
    rate_limit_pattern_refines_per_user_per_day: int = 30   # Guided refine rounds
    rate_limit_pattern_suggests_per_user_per_day: int = 10  # "Podpowiedz wzorzec"
    rate_limit_pattern_links_per_user_per_day: int = 10     # OMJ task suggestions
    rate_limit_pattern_exercises_per_user_per_day: int = 6  # Exercise batches (5 each)
    rate_limit_disputes_per_user_per_day: int = 10          # "Nie zgadzam się z oceną" messages

    # Data retention (RODO art. 5(1)(e) - storage limitation)
    # Submissions belong to children, so nothing may be kept "just in case".
    # Both periods can be set to 0 (or None) to disable expiry entirely, which
    # is what local dev wants - never do that on a public deployment.
    #
    # Full submission = DB row + the uploaded photos of the handwritten work.
    # 24 months spans the two school years an OMJ cohort runs across, so a
    # student keeps their progress history for as long as it is useful to them.
    retention_submission_months: Optional[int] = 24
    # The raw model "thinking" trace inside submissions.scoring_meta reproduces
    # the student's work verbatim and is a large blob. It is only useful for
    # short-term debugging of scoring quality, so it is stripped much earlier
    # than the submission itself. The rest of scoring_meta (model name, token
    # counts, cost, timings) is non-personal and stays for cost accounting.
    retention_scoring_thinking_days: Optional[int] = 90
    # An account with no sign-in and no submission for this long is deleted with
    # everything attached to it. Purging submissions alone would leave an empty
    # account holding a child's Google id, e-mail and name forever. Longer than
    # retention_submission_months so a returning student still finds their work.
    retention_inactive_account_months: Optional[int] = 36
    # Admin access audit trail (RODO art. 5(2)). Long enough to investigate a
    # complaint, short enough not to become an archive of who looked at whom.
    retention_admin_audit_months: Optional[int] = 12
    # A private task (statement, photos of the problem, its submissions) is
    # deleted this long after its last activity - create, edit or submission.
    # Same horizon as submissions: two school years of an OMJ cohort.
    retention_private_task_months: Optional[int] = 24
    # A pattern (text, refine history, typed recall answers, review log) is
    # deleted this long after its last activity - edit, refine round or review.
    retention_pattern_months: Optional[int] = 24
    # ai_usage rows only exist for rate limiting and cost accounting; 90 days
    # covers the 24h window many times over plus a billing period.
    retention_ai_usage_days: Optional[int] = 90
    # Run the retention passes from inside the app once a day. The production
    # image runs a single gunicorn worker, so exactly one loop exists. Set to
    # False when scaling out and run scripts/purge_expired_data.py from cron.
    retention_auto_purge: bool = True

    # Transactional e-mail (parent consent, password reset, parent links).
    # "console" logs subject + masked recipient + links and keeps the last 50
    # messages in memory (GET /api/dev/outbox in e2e); "resend" sends through
    # the Resend API (EU region, domain omj-validator.pl).
    email_backend: str = "console"
    resend_api_key: Optional[str] = None
    resend_api_url: str = "https://api.resend.com/emails"
    email_from: str = "Trener OMJ <noreply@omj-validator.pl>"
    email_reply_to: str = "kontakt@omj-validator.pl"
    # Absolute links in e-mails (and the e-mail logo) are built from this
    public_base_url: str = "https://omj-validator.pl"
    # Date of the /regulamin text, stored with every consent record. Bump it
    # together with LAST_UPDATED in frontend/src/app/regulamin/page.tsx.
    terms_version: str = "2026-12-30.2"

    # Cloudflare Turnstile on registration (the steps that create an account
    # or e-mail a parent). Disabled while TURNSTILE_SECRET_KEY is unset (dev,
    # e2e). The site key is public: the registration page gets it from
    # GET /api/auth/register/state.
    turnstile_site_key: Optional[str] = None
    turnstile_secret_key: Optional[str] = None

    # Database
    database_url: Optional[str] = None  # Override with DATABASE_URL env var

    # Paths - can be overridden via environment
    data_dir: Optional[str] = None  # External data dir for cloud deployments

    # Paths (derived)
    base_dir: Path = Path(__file__).parent.parent

    @property
    def _data_path(self) -> Path:
        """Get data directory - external if set, otherwise base_dir."""
        if self.data_dir:
            return Path(self.data_dir)
        return self.base_dir

    @property
    def tasks_dir(self) -> Path:
        return self.base_dir / "tasks"

    @property
    def tasks_data_dir(self) -> Path:
        """Task metadata (difficulty, categories, hints, ...) - tracked in git."""
        return self.base_dir / "data" / "tasks"

    @property
    def task_content_dir(self) -> Path:
        """Task statements (title + content) transcribed from the OMJ PDFs.

        This is competition material owned by the OMJ organiser, so it is NOT
        part of the repository. It is generated locally by fix_latex_content.py
        and may legitimately be missing - see app/storage.py for the fallback.
        """
        return self.base_dir / "data" / "task_content"

    def task_data_path(self, year: str, etap: str, number: int) -> Path:
        """Path to individual task metadata file."""
        return self.tasks_data_dir / year / etap / f"task_{number}.json"

    def task_content_path(self, year: str, etap: str) -> Path:
        """Path to the generated statement file for a whole year/etap."""
        return self.task_content_dir / year / f"{etap}.json"

    @property
    def submissions_dir(self) -> Path:
        path = self._data_path / "data" / "submissions"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def uploads_dir(self) -> Path:
        path = self._data_path / "data" / "uploads"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def prompts_dir(self) -> Path:
        return self.base_dir / "prompts"

    @property
    def db_url(self) -> str:
        """Get database URL, defaulting to local PostgreSQL."""
        if self.database_url:
            return self.database_url
        # Default to local PostgreSQL (via Docker on port 5433)
        return "postgresql://omj:omj@localhost:5433/omj"


settings = Settings()
