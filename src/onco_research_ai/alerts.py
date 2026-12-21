"""Avisos del worker diario: healthchecks.io (¿se ejecutó hoy?) y Telegram (qué pasó).

Los dos son opcionales y nunca tumban el pipeline: si no hay configuración o la petición falla,
solo queda una línea en el log. Las URLs llevan secretos (el uuid del check, el token del bot),
así que los errores se registran sin la URL.

- healthchecks.io: un "check" con periodo 1 día y gracia de unas horas. Se le hace ping al
  empezar (/start), al terminar bien (sin sufijo) o mal (/fail). Si un día no llega ningún ping
  (el cron de GitHub se desactivó, el runner no arrancó...), healthchecks.io avisa por su cuenta.
- Telegram: un bot creado con @BotFather; el chat_id es el de tu conversación con el bot.
"""

import logging

import httpx

from onco_research_ai.config import settings

logger = logging.getLogger(__name__)
TELEGRAM_MAX = 4000  # Telegram corta los mensajes a 4096 caracteres


def ping(kind: str = "", body: str = "") -> None:
    """kind: "start" | "" (éxito) | "fail". `body` se guarda en healthchecks.io (máx. 100 kB)."""
    if not settings.hc_ping_url:
        return
    url = settings.hc_ping_url.rstrip("/") + (f"/{kind}" if kind else "")
    try:
        httpx.post(url, content=body.encode()[:100_000], timeout=10)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "healthchecks.io: ping %r fallido (%s)", kind or "ok", type(exc).__name__
        )


def telegram(text: str) -> None:
    if not (settings.telegram_bot_token and settings.telegram_chat_id):
        return
    try:
        r = httpx.post(
            f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
            json={
                "chat_id": settings.telegram_chat_id,
                "text": text[:TELEGRAM_MAX],
                "disable_web_page_preview": True,
            },
            timeout=10,
        )
        if r.status_code != 200:
            logger.warning("Telegram: respuesta %d", r.status_code)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Telegram: envío fallido (%s)", type(exc).__name__)


def chat_ids() -> list[tuple[int, str]]:
    """Chats que han escrito al bot (para saber tu TELEGRAM_CHAT_ID). Escríbele algo antes."""
    r = httpx.get(
        f"https://api.telegram.org/bot{settings.telegram_bot_token}/getUpdates",
        timeout=10,
    )
    r.raise_for_status()
    found = {}
    for update in r.json().get("result", []):
        chat = (update.get("message") or update.get("my_chat_member") or {}).get(
            "chat", {}
        )
        if chat.get("id"):
            found[chat["id"]] = chat.get("username") or chat.get("title") or ""
    return list(found.items())


if __name__ == "__main__":
    import sys

    cmd = sys.argv[1] if len(sys.argv) > 1 else "test"
    if cmd == "chat-id":
        if not settings.telegram_bot_token:
            sys.exit("Falta TELEGRAM_BOT_TOKEN")
        ids = chat_ids()
        if not ids:
            sys.exit(
                "Ningún chat todavía: abre tu bot en Telegram, pulsa Start y repite."
            )
        for chat_id, name in ids:
            print(f"TELEGRAM_CHAT_ID={chat_id}   ({name})")
    elif cmd == "test":
        print(
            "healthchecks.io:",
            "configurado" if settings.hc_ping_url else "sin HC_PING_URL",
        )
        print(
            "Telegram:",
            "configurado"
            if settings.telegram_bot_token and settings.telegram_chat_id
            else "sin TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID",
        )
        if not (settings.hc_ping_url or settings.telegram_chat_id):
            sys.exit(
                "Nada que probar: configura los avisos (ver docs/deploy.md, paso 5)."
            )
        telegram("🧪 OncoResearchAI: mensaje de prueba de los avisos.")
        ping("", "prueba manual de avisos")
        print("Enviado a lo configurado. Mira Telegram y el check en healthchecks.io.")
    else:
        sys.exit("uso: python -m onco_research_ai.alerts [test|chat-id]")
