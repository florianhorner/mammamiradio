"""Shared log format: every log record starts with date, time and UTC offset.

The Home Assistant add-on log tab shows raw stdout with no timestamps of its
own, so the app, uvicorn and the startup script must all stamp their lines.
Continuation lines of a multi-line record (a traceback) carry no stamp of
their own.
"""

from __future__ import annotations

import logging
import os

from uvicorn.logging import AccessFormatter, DefaultFormatter

LOG_FORMAT = "%(asctime)s [%(name)s] %(levelname)s: %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S%z"

UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")
# uvicorn's stock formatters: its own class paired with its own format string.
# Written out, not read from uvicorn.config.LOGGING_CONFIG: a launcher may edit
# that dict before the app is imported, and its format must not count as stock.
_UVICORN_STOCK_FORMATTERS = {
    (DefaultFormatter, "%(levelprefix)s %(message)s"),
    (AccessFormatter, '%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s'),
}


def configure_logging() -> None:
    """Configure root logging and give uvicorn's own lines the same format.

    The parent process of ``--reload`` or ``--workers`` never imports the app
    and keeps uvicorn's own format.
    """
    logging.basicConfig(
        level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
        format=LOG_FORMAT,
        datefmt=DATE_FORMAT,
    )
    stamp_uvicorn_handlers()


def stamp_uvicorn_handlers() -> None:
    """Swap uvicorn's stock formatters for the shared one, in place.

    Handlers, their streams and their filters stay as uvicorn set them up, so
    ``--no-access-log`` (no access handler at all) stays silent and an enabled
    access log keeps its stream. A handler whose formatter differs from the
    stock one in class or in format string comes from a custom log config and
    is left alone.
    """
    for name in UVICORN_LOGGERS:
        for handler in logging.getLogger(name).handlers:
            formatter = handler.formatter
            # No public accessor exists for a formatter's format string. A JSON
            # formatter may hold a dict there, which is custom by definition.
            fmt = getattr(formatter, "_fmt", None)
            if isinstance(fmt, str) and (type(formatter), fmt) in _UVICORN_STOCK_FORMATTERS:
                handler.setFormatter(logging.Formatter(LOG_FORMAT, DATE_FORMAT))
