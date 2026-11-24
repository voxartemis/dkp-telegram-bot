import logging
import re


class RedactSecrets(logging.Filter):
    def filter(self, record):
        # Telegram embeds the token in its URL; avoid leaking it from third-party logs.
        record.msg = re.sub(r"\b\d{5,}:[A-Za-z0-9_-]{20,}\b", "[TELEGRAM_TOKEN]", record.getMessage())
        record.args = ()
        return True


def configure_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler()
    handler.addFilter(RedactSecrets())
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    logging.basicConfig(level=level, handlers=[handler], force=True)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
