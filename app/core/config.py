from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    email: str = "name@example.com"
    mongo_uri: str
    mongo_db: str
    api_key: str
    sentry_dsn: str | None = None
    pcgw_user: str
    pcgw_pass: str
    model_config = SettingsConfigDict(
        env_file=".env", str_min_length=1, str_strip_whitespace=True
    )


settings = Settings()
