import os
import secrets
from dataclasses import dataclass, field

from dotenv import load_dotenv


@dataclass
class Settings:
    database_url: str = ""
    database_path: str = "./data/tomato.db"
    jwt_secret: str = field(default_factory=lambda: secrets.token_urlsafe(48))
    payment_webhook_secret: str = "whsec_aiopen_r2_test"
    enable_eval: bool = False
    eval_api_key: str = ""
    worker_enabled: bool = True
    worker_idle_seconds: int = 600
    dispatch_radius_km: float = 5
    offer_ttl_seconds: int = 30
    rider_offline_seconds: int = 60
    webhook_tolerance_seconds: int = 300
    event_retention_seconds: int = 21600
    admin_email: str = ""
    admin_password: str = ""
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    environment: str = "development"

    @classmethod
    def from_env(cls):
        load_dotenv()
        defaults = cls()
        values = {}
        for name in cls.__dataclass_fields__:
            value = os.getenv(name.upper())
            if value is not None:
                default = getattr(defaults, name)
                values[name] = value.lower() == "true" if isinstance(default, bool) else type(default)(value)
        result = cls(**values)
        if result.environment == "production" and not os.getenv("JWT_SECRET"):
            raise ValueError("JWT_SECRET is required in production")
        if result.environment == "production" and not result.database_url:
            raise ValueError("DATABASE_URL is required in production; Render Free has ephemeral storage")
        if len(result.jwt_secret) < 32 or result.jwt_secret.startswith("replace-with"):
            raise ValueError("Set JWT_SECRET to a random value of at least 32 characters")
        if min(result.offer_ttl_seconds, result.rider_offline_seconds, result.dispatch_radius_km) <= 0:
            raise ValueError("Dispatch settings must be positive")
        return result
