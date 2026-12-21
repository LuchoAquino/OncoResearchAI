from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    postgres_user: str
    postgres_password: str
    postgres_db: str
    # "localhost" en desarrollo; dentro de Docker, el nombre del servicio ("postgres", "qdrant").
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    qdrant_host: str = "localhost"
    qdrant_http_port: int = 6333
    groq_api_key: str = ""
    gemini_api_key: str = ""
    # Opcional: peticiones/día de tu proyecto Gemini (míralo en Google AI Studio) para estimar lo que queda.
    gemini_daily_request_limit: int = 0

    @property
    def postgres_url(self) -> URL:
        return URL.create(
            "postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password,
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )

    @property
    def qdrant_url(self) -> str:
        return f"http://{self.qdrant_host}:{self.qdrant_http_port}"


settings = Settings()
