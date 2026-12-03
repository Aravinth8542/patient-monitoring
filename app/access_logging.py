"""Keep Uvicorn access logs without raw query strings."""
import logging


class StripQueryFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "uvicorn.access":
            args = record.args
            # Uvicorn access records: client, method, target, HTTP version, status.
            if not isinstance(args, tuple) or len(args) != 5 or not isinstance(args[2], str):
                return False
            record.args = (*args[:2], args[2].split("?", 1)[0], *args[3:])
        return True
