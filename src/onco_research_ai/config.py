"""Configuración: variables de entorno o `.env` (en Streamlit Cloud, los "secrets" de primer
nivel también llegan como variables de entorno).

Dos formas de apuntar a los servicios:
- Local (docker compose): POSTGRES_USER/PASSWORD/DB/HOST/PORT y QDRANT_HOST/QDRANT_HTTP_PORT.
- Nube (Neon, Qdrant Cloud): DATABASE_URL completa (con ?sslmode=require) y QDRANT_URL +
  QDRANT_API_KEY. Si están, mandan sobre las anteriores.
"""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL, make_url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    postgres_user: str = ""
    postgres_password: str = ""
    postgres_db: str = ""
    # "localhost" en desarrollo; dentro de Docker, el nombre del servicio ("postgres", "qdrant").
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    database_url: str = ""
    qdrant_host: str = "localhost"
    qdrant_http_port: int = 6333
    # Se lee de la variable QDRANT_URL (el nombre `qdrant_url` es la propiedad de abajo).
    qdrant_url_override: str = Field("", validation_alias="qdrant_url")
    qdrant_api_key: str = ""
    groq_api_key: str = ""
    gemini_api_key: str = ""
    # Opcional: peticiones/día de tu proyecto Gemini (míralo en Google AI Studio) para estimar lo que queda.
    gemini_daily_request_limit: int = 0
    # Avisos del worker diario (opcionales: sin ellos, solo quedan los registros).
    hc_ping_url: str = ""  # healthchecks.io: https://hc-ping.com/<uuid>
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    @property
    def postgres_url(self) -> URL:
        if self.database_url:
            # Neon da "postgresql://..."; SQLAlchemy necesita saber que el driver es psycopg 3.
            return make_url(self.database_url).set(drivername="postgresql+psycopg")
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
        return (
            self.qdrant_url_override
            or f"http://{self.qdrant_host}:{self.qdrant_http_port}"
        )


settings = Settings()
