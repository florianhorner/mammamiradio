"""Every log record, app and uvicorn alike, must start with date, time and offset."""

import io
import logging
import os
import re
import subprocess
import sys

import pytest
from uvicorn.logging import AccessFormatter, DefaultFormatter

from mammamiradio.core.logging_setup import (
    DATE_FORMAT,
    LOG_FORMAT,
    UVICORN_LOGGERS,
    configure_logging,
    stamp_uvicorn_handlers,
)

STAMP = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[+-]\d{4} \[")


@pytest.fixture
def restore_logging():
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    uv = {n: (lg.handlers[:], lg.propagate, lg.level) for n in UVICORN_LOGGERS for lg in [logging.getLogger(n)]}
    yield
    root.handlers[:], root.level = saved[0], saved[1]
    for n, (handlers, propagate, level) in uv.items():
        lg = logging.getLogger(n)
        lg.handlers[:], lg.propagate, lg.level = handlers, propagate, level


def _uvicorn_style_handler(name: str, formatter: logging.Formatter) -> tuple[logging.Logger, io.StringIO]:
    """Attach a handler the way uvicorn's default log config does."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(formatter)
    uv = logging.getLogger(name)
    uv.addHandler(handler)
    uv.propagate = False
    uv.setLevel(logging.INFO)
    return uv, stream


def test_formatter_stamps_date_time_offset():
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "hello", None, None)
    line = logging.Formatter(LOG_FORMAT, DATE_FORMAT).format(record)
    assert STAMP.match(line)


def test_uvicorn_server_lines_are_stamped_on_their_own_handler(restore_logging):
    uv, stream = _uvicorn_style_handler("uvicorn", DefaultFormatter("%(levelprefix)s %(message)s"))
    handler = uv.handlers[-1]
    stamp_uvicorn_handlers()
    logging.getLogger("uvicorn.error").error("boom")
    assert uv.handlers[-1] is handler
    assert uv.propagate is False
    assert STAMP.match(stream.getvalue())
    assert stream.getvalue().rstrip().endswith("[uvicorn.error] ERROR: boom")


def test_enabled_access_log_is_stamped_once_on_its_own_stream(restore_logging):
    access, stream = _uvicorn_style_handler(
        "uvicorn.access", AccessFormatter('%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s')
    )
    configure_logging()
    access.info('%s - "%s %s HTTP/%s" %d', "1.2.3.4:5", "GET", "/x", "1.1", 200)
    lines = stream.getvalue().splitlines()
    assert len(lines) == 1
    assert STAMP.match(lines[0])
    assert lines[0].endswith('[uvicorn.access] INFO: 1.2.3.4:5 - "GET /x HTTP/1.1" 200')
    assert access.propagate is False


def test_disabled_access_log_stays_disabled(restore_logging):
    # What uvicorn --no-access-log leaves behind.
    access = logging.getLogger("uvicorn.access")
    access.handlers.clear()
    access.propagate = False
    configure_logging()
    assert access.propagate is False
    assert access.handlers == []
    assert access.hasHandlers() is False


def test_custom_log_config_handler_keeps_formatter_filter_and_stream(restore_logging):
    custom = logging.Formatter("CUSTOM %(message)s")
    access, stream = _uvicorn_style_handler("uvicorn.access", custom)
    handler = access.handlers[-1]

    def redact(record: logging.LogRecord) -> bool:
        record.msg = "redacted"
        record.args = None
        return True

    handler.addFilter(redact)
    configure_logging()
    access.info("GET /x?token=secret")
    assert handler.formatter is custom
    assert stream.getvalue() == "CUSTOM redacted\n"


@pytest.mark.parametrize(
    ("logger_name", "formatter"),
    [
        ("uvicorn", DefaultFormatter("MINE %(levelprefix)s %(message)s")),
        ("uvicorn.access", AccessFormatter("MINE %(status_code)s")),
    ],
)
def test_custom_format_on_a_uvicorn_formatter_class_is_kept(restore_logging, logger_name, formatter):
    # A log config that reuses uvicorn's classes with its own format, for example to omit the request line.
    uv, stream = _uvicorn_style_handler(logger_name, formatter)
    configure_logging()
    uv.info('%s - "%s %s HTTP/%s" %d', "1.2.3.4:5", "GET", "/x?token=secret", "1.1", 200)
    assert uv.handlers[-1].formatter is formatter
    assert stream.getvalue().startswith("MINE ")
    if logger_name == "uvicorn.access":
        assert "token" not in stream.getvalue()


def test_formatter_with_a_non_string_format_is_kept(restore_logging):
    # JSON formatters keep a dict or list as their format; looking one up must not raise.
    custom = logging.Formatter("%(message)s")
    custom._fmt = {"message": "%(message)s"}  # type: ignore[assignment]
    uv, _ = _uvicorn_style_handler("uvicorn", custom)
    configure_logging()
    assert uv.handlers[-1].formatter is custom


@pytest.mark.parametrize(
    ("edit", "expected"),
    [
        (
            "LOGGING_CONFIG['formatters']['access']['fmt'] = '%(levelprefix)s %(client_addr)s %(status_code)s'",
            {"uvicorn": "stamped", "uvicorn.access": "kept"},
        ),
        (
            "LOGGING_CONFIG['formatters']['default'] = {'()': 'logging.Formatter', 'format': 'MINE %(message)s'}",
            {"uvicorn": "kept", "uvicorn.access": "stamped"},
        ),
    ],
)
def test_default_log_config_edited_before_import_is_kept(edit, expected):
    # A launcher may edit uvicorn's default config in place, for example to keep URLs out of the access log.
    script = (
        "import logging, uvicorn\n"
        "from uvicorn.config import LOGGING_CONFIG\n"
        f"{edit}\n"
        "uvicorn.Config('mammamiradio.main:app', access_log=True)\n"
        "names = ('uvicorn', 'uvicorn.access')\n"
        "before = {n: logging.getLogger(n).handlers[0].formatter for n in names}\n"
        "import mammamiradio.main\n"
        "for n in names:\n"
        "    same = logging.getLogger(n).handlers[0].formatter is before[n]\n"
        "    print('RESULT', n, 'kept' if same else 'stamped')\n"
    )
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True, timeout=120)
    seen = dict(line.split()[1:] for line in result.stdout.splitlines() if line.startswith("RESULT "))
    assert seen == expected, result.stdout + result.stderr


def test_stock_formats_match_what_uvicorn_installs(restore_logging):
    # Guards the stock-format lookup against a uvicorn release that changes its defaults.
    import uvicorn

    for name in UVICORN_LOGGERS:
        logging.getLogger(name).handlers.clear()
    uvicorn.Config("mammamiradio.main:app", access_log=True)
    handlers = [h for name in UVICORN_LOGGERS for h in logging.getLogger(name).handlers]
    assert len(handlers) == 2
    stamp_uvicorn_handlers()
    assert all(type(h.formatter) is logging.Formatter for h in handlers)


def test_stamping_twice_changes_nothing(restore_logging):
    uv, _ = _uvicorn_style_handler("uvicorn", DefaultFormatter("%(levelprefix)s %(message)s"))
    stamp_uvicorn_handlers()
    first = uv.handlers[-1].formatter
    stamp_uvicorn_handlers()
    assert uv.handlers[-1].formatter is first


async def test_lifespan_stamps_handlers_uvicorn_installs_after_import(restore_logging, monkeypatch):
    # uvicorn.run() from a script imports the app first and configures logging second.
    import mammamiradio.main as main

    async def noop():
        return None

    monkeypatch.setattr(main, "startup", noop)
    monkeypatch.setattr(main, "shutdown", noop)
    uv, stream = _uvicorn_style_handler("uvicorn", DefaultFormatter("%(levelprefix)s %(message)s"))
    async with main._lifespan(main.app):
        uv.info("ready")
    assert STAMP.match(stream.getvalue())


@pytest.mark.parametrize(("level", "info_expected"), [("INFO", True), ("WARNING", False), ("nonsense", True)])
def test_served_app_stamps_every_line(level, info_expected):
    # A subprocess, because pytest's root handlers make basicConfig a no-op here.
    script = (
        "import logging, uvicorn\n"
        "uvicorn.Config('mammamiradio.main:app', access_log=False)\n"
        "import mammamiradio.main\n"
        "logging.getLogger('mammamiradio').info('app-info')\n"
        "logging.getLogger('mammamiradio').warning('app-warning')\n"
        "logging.getLogger('uvicorn.error').warning('server-warning')\n"
        "assert not logging.getLogger('uvicorn.access').hasHandlers()\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, "LOG_LEVEL": level},
    )
    assert result.stdout == ""
    lines = result.stderr.splitlines()
    assert all(STAMP.match(line) for line in lines), result.stderr
    assert sum("app-warning" in line for line in lines) == 1
    assert sum("server-warning" in line for line in lines) == 1
    assert any("app-info" in line for line in lines) is info_expected
