#!/usr/bin/env python3
"""Model registry watch: is model_registry.toml decided lately, and are its pins alive?

Two questions, answered without provider API keys:

  --age        Did a maintainer decide the pins recently? Reads [models].last_reviewed
               (a YYYY-MM-DD date) and fails when it is missing, malformed, more than a
               day in the future, or older than MAX_AGE_DAYS. Offline.
  --providers  Are the pinned model IDs current, and are they still alive? Reads the
               public provider docs (Anthropic models overview + per-ID lifecycle table;
               OpenAI models page + deprecation tables) and classifies every catalog
               entry as current | legacy | unlisted | deprecated(<date>) | retired.
               --gate drift (default) fails on anything not current; --gate liveness
               fails only on deprecated / retired.
               --gate watch accepts dated, exact-pin legacy/unlisted holds only.
  --report     Age and watch, unconditionally; exit = max of the two.

Exit codes: 0 nothing to report under the chosen gate; 1 a finding; 2 the provider docs
could not be read, lost the anchors this parser relies on, or the checker itself failed.
Exit 2 is deliberate: a broken scraper must look broken, never green.

Where it runs: scripts/pre-release-check.sh section 11 (release cuts and `make
pre-release`) runs --age and --providers --gate liveness. --report is what
.github/workflows/model-registry-watch.yml runs every Monday. It is never an every-PR pytest
assertion: a calendar gate on unrelated PRs gets bumped reflexively.

Parsing is deliberately dumb and anchored: tables are read by their own header row,
never by position on the page. Fixtures for offline tests are trimmed real captures
under tests/scripts/fixtures/model_registry/ (--fixture-dir).
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import http.client
import re
import sys
import time
import tomllib
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

MAX_AGE_DAYS = 45
FUTURE_TOLERANCE_DAYS = 1  # a stamp written after UTC midnight from a later timezone is not "the future"
FETCH_TIMEOUT_SECONDS = 10.0
FETCH_ATTEMPTS = 2
RETRY_DELAY_SECONDS = 2.0
MAX_SOURCE_BYTES = 4 * 1024 * 1024
USER_AGENT = "mammamiradio-model-registry-watch/1 (+https://github.com/florianhorner/mammamiradio)"
REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY = REPO_ROOT / "model_registry.toml"

SOURCES: dict[str, str] = {
    "anthropic_overview": "https://platform.claude.com/docs/en/models/overview.md",
    "anthropic_deprecations": "https://platform.claude.com/docs/en/about-claude/model-deprecations.md",
    "openai_models": "https://developers.openai.com/api/docs/models",
    "openai_deprecations": "https://developers.openai.com/api/docs/deprecations",
}
FIXTURE_FILES: dict[str, str] = {
    "anthropic_overview": "anthropic-overview.md",
    "anthropic_deprecations": "anthropic-deprecations.md",
    "openai_models": "openai-models.html",
    "openai_deprecations": "openai-deprecations.md",
}

GATES = ("drift", "liveness", "watch")
LIVENESS_STATUSES = frozenset({"deprecated", "retired"})
ANTHROPIC_STATES = frozenset({"active", "legacy", "deprecated", "retired"})

EXIT_OK = 0
EXIT_FINDING = 1
EXIT_SOURCE = 2

WAY_OUT = (
    "Run `python scripts/check_model_registry.py --providers`, decide each pin, "
    "then set last_reviewed to today and say why in the comment."
)

_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_DATE_FORMATS = ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d")
_DASHES = re.compile(r"[‐-―−]")
_ORDINAL = re.compile(r"(\d)(?:st|nd|rd|th)\b")
_BACKTICKED = re.compile(r"`([^`]+)`")
_LEGACY_SLUG = re.compile(r"/models/([a-z0-9\-]+)/overview")
_GPT_TOKEN = re.compile(r"(?<![A-Za-z0-9.\-])gpt-[0-9A-Za-z.\-]+")
_IMAGE_SUFFIX = re.compile(r"\.(?:png|svg|jpe?g|webp|gif)$", re.IGNORECASE)
_TEXT_MODEL = re.compile(r"^gpt-\d+(?:\.\d+)?(?:-[a-z]+)?$")
_HTML_TABLE = re.compile(r"<table\b.*?</table>", re.IGNORECASE | re.DOTALL)
_TABLE_ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_TABLE_CELL = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.IGNORECASE | re.DOTALL)
_HTML_CODE = re.compile(r"<code\b[^>]*>(.*?)</code>", re.IGNORECASE | re.DOTALL)
_TAG = re.compile(r"<[^>]+>")
_CLAUDE_MODEL_ID = re.compile(r"claude-[A-Za-z0-9][A-Za-z0-9.\-]*")
_OPENAI_MODEL_ID = re.compile(
    r"(?:(?:gpt|chatgpt|ft|sora|whisper|tts|omni-moderation|dall-e|text|code|codex|computer-use)[-:]"
    r"[A-Za-z0-9][A-Za-z0-9._:/=\-]*|o[1-9](?:-[A-Za-z0-9._:/=\-]+)?|"
    r"(?:ada|babbage|curie|davinci)(?:-[A-Za-z0-9._:/=\-]+)?)"
)
_OPENAI_ENDPOINT_ID = re.compile(r"/v\d+/[A-Za-z0-9][A-Za-z0-9._/\-]*")
_OPENAI_BETA_ID = re.compile(r"OpenAI-Beta:\s*[A-Za-z0-9_-]+=[A-Za-z0-9._-]+", re.IGNORECASE)
_NEGATIVE_SOURCE = re.compile(r"^(?:no|none|not)(?:\b|[-_/])", re.IGNORECASE)
_SEPARATOR_CELL = re.compile(r":?-{2,}:?")
_OPENAI_PLACEHOLDERS = frozenset({"n/a", "na", "none", "null", "tbd"})
_OPENAI_SYSTEM_LABELS = frozenset({"assistants api", "videos api"})
_OPENAI_AFFECTED_MODEL = "affected model"
_OPENAI_AFFECTED_FEATURE = "affected feature or endpoint"
_OPENAI_AFFECTED_MIXED = "affected model or feature"
_OPENAI_SCOPED_HEADERS = frozenset({_OPENAI_AFFECTED_MODEL, _OPENAI_AFFECTED_FEATURE, _OPENAI_AFFECTED_MIXED})
_OPENAI_SCOPED_FEATURES = frozenset(
    {
        "gpt-5.2, gpt-5.4, and gpt-5.4 mini with eu data residency and `service_tier: fast` or `priority`",
        "self-serve fine-tuning api and dashboard",
        "evals api and dashboard, datasets, prompt optimizer, and graders for eval workflows",
        "agent builder",
    }
)
_OPENAI_TRAINING_ONLY = re.compile(
    r"(?:New fine-tuning training on `(?:babbage|davinci)-002`|"
    r"Fine-tuning on `(?:ada|babbage|curie|davinci)` Training price [^`]+)"
)
_OPENAI_SOURCE_HEADERS = frozenset(
    {
        _OPENAI_AFFECTED_MODEL,
        _OPENAI_AFFECTED_FEATURE,
        _OPENAI_AFFECTED_MIXED,
        "model",
        "model / system",
        "model family / snapshot",
        "model snapshot",
        "model id",
        "system",
        "api id",
        "deprecated model",
        "deprecated model snapshot",
        "deprecated model id",
        "deprecated api id",
        "legacy model",
        "legacy model snapshot",
        "legacy model id",
        "legacy api id",
        "retired model",
        "retired model snapshot",
        "retired model id",
        "retired api id",
    }
)


class RegistryError(Exception):
    """model_registry.toml is missing or schema-invalid (exit 1)."""


class SourceError(Exception):
    """A registry or provider source is unreadable or missing an anchor (exit 2)."""


@dataclass(frozen=True)
class Entry:
    label: str
    provider: str
    model_id: str


@dataclass(frozen=True)
class Verdict:
    entry: Entry
    status: str
    detail: str = ""


@dataclass(frozen=True)
class AnthropicRow:
    state: str
    retirement: str


@dataclass(frozen=True)
class Shutdown:
    """An announced OpenAI shutdown; `date` is None when the docs give no readable date."""

    date: dt.date | None
    text: str


@dataclass(frozen=True)
class ProviderDocs:
    anthropic_current: frozenset[str]
    anthropic_legacy_slugs: tuple[str, ...]
    anthropic_rows: dict[str, AnthropicRow]
    openai_models: frozenset[str]
    openai_shutdowns: dict[str, Shutdown]


# --- registry -----------------------------------------------------------------


def load_registry(path: Path) -> dict:
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except FileNotFoundError as exc:
        raise RegistryError(f"{path} not found") from exc
    except OSError as exc:
        raise SourceError(f"{path} could not be read: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise SourceError(f"{path} could not be parsed: {exc}") from exc


def registry_entries(raw: dict) -> list[Entry]:
    entries: list[Entry] = []
    models = raw.get("models")
    if not isinstance(models, dict):
        raise RegistryError("model_registry.toml has no [models] table")
    catalog = models.get("catalog")
    if catalog is None or catalog == {}:
        raise RegistryError("model_registry.toml names no models under [models.catalog] or [tts]")
    if not isinstance(catalog, dict):
        raise RegistryError("model_registry.toml [models].catalog must be a table")
    for provider, keys in catalog.items():
        if not isinstance(keys, dict) or not keys:
            raise RegistryError(f"model_registry.toml [models.catalog.{provider}] must be a non-empty table")
        for key, model_id in keys.items():
            if not isinstance(model_id, str) or not model_id.strip():
                raise RegistryError(f"model_registry.toml [models.catalog.{provider}].{key} must be a non-empty string")
            entries.append(Entry(f"{provider}.{key}", str(provider), model_id.strip()))
    # No pinned speech model is valid: OpenAI voices then use their Edge fallback.
    tts = raw.get("tts", {})
    if not isinstance(tts, dict):
        raise RegistryError("model_registry.toml [tts] must be a table")
    for provider, section in tts.items():
        if not isinstance(section, dict):
            raise RegistryError(f"model_registry.toml [tts.{provider}] must be a table")
        model_id = section.get("model")
        if not isinstance(model_id, str) or not model_id.strip():
            raise RegistryError(f"model_registry.toml [tts.{provider}].model must be a non-empty string")
        entries.append(Entry(f"tts.{provider}", str(provider), model_id.strip()))
    return entries


def parse_last_reviewed(models: dict) -> dt.date:
    value = models.get("last_reviewed")
    if value is None:
        raise RegistryError("[models].last_reviewed is missing")
    # datetime subclasses date: a timestamp is not a review day.
    if isinstance(value, dt.date) and not isinstance(value, dt.datetime):
        return value
    if isinstance(value, str) and _ISO_DATE.fullmatch(value):
        try:
            return dt.date.fromisoformat(value)
        except ValueError:
            pass
    raise RegistryError(f"[models].last_reviewed={value!r} is not a YYYY-MM-DD date")


def check_age(raw: dict, today: dt.date) -> tuple[bool, str]:
    models = raw.get("models")
    if not isinstance(models, dict):
        return False, f"model_registry.toml has no [models] table. {WAY_OUT}"
    try:
        reviewed = parse_last_reviewed(models)
    except RegistryError as exc:
        return False, f"model_registry.toml {exc}. {WAY_OUT}"
    if reviewed > today + dt.timedelta(days=FUTURE_TOLERANCE_DAYS):
        return False, (
            f"model_registry.toml last_reviewed={reviewed} is in the future (today is {today} UTC). {WAY_OUT}"
        )
    age = max((today - reviewed).days, 0)
    if age > MAX_AGE_DAYS:
        return False, (
            f"model_registry.toml last_reviewed={reviewed} is {age} days old (max {MAX_AGE_DAYS}). {WAY_OUT}"
        )
    return True, f"model_registry.toml last_reviewed={reviewed} is {age} days old (max {MAX_AGE_DAYS})."


# --- provider docs ------------------------------------------------------------


def _normalize_cell(text: str) -> str:
    """Docs text with entities decoded, exotic dashes and spaces folded, whitespace collapsed."""
    text = html.unescape(_TAG.sub(" ", text)).replace("\xa0", " ")
    text = _DASHES.sub("-", text)
    return re.sub(r"\s+", " ", text).strip()


def parse_docs_date(text: str) -> dt.date | None:
    """A calendar date from the docs, or None for floors and prose like 'Not sooner than ...'."""
    cleaned = _normalize_cell(text).strip("* ").replace("Sept ", "Sep ")
    cleaned = _ORDINAL.sub(r"\1", cleaned)
    for fmt in _DATE_FORMATS:
        try:
            return dt.datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def _split_pipe_row(line: str) -> list[str]:
    r"""Cells of one markdown table row; `\|` inside a cell is a literal pipe."""
    cells = re.split(r"(?<!\\)\|", line.strip())
    if len(cells) > 1 and not cells[-1]:
        cells.pop()
    if len(cells) > 1 and not cells[0]:
        cells.pop(0)
    return [cell.replace("\\|", "|").strip() for cell in cells]


def _is_separator(cells: list[str]) -> bool:
    return all(_SEPARATOR_CELL.fullmatch(cell) for cell in cells if cell) and any(cells)


def _markdown_tables(text: str) -> list[list[list[str]]]:
    """Every markdown pipe table on the page as rows of cells, header row first, separators dropped."""
    tables: list[list[list[str]]] = []
    current: list[list[str]] = []
    relevant = False
    lines = text.splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        cells = _split_pipe_row(line)
        header = [_normalize_cell(cell).lower() for cell in cells]
        relevant_header = not _OPENAI_SCOPED_HEADERS.isdisjoint(header) or (
            len(cells) > 1 and any("shutdown date" in cell for cell in header)
        )
        block_end = not stripped or stripped.startswith(("#", ">", "```", "~~~", "<table"))
        if current and (block_end or (not relevant and len(cells) < 2)):
            tables.append(current)
            current = []
            relevant = False
        if block_end:
            continue
        if not current:
            delimiter_follows = (
                len(cells) > 1 and index + 1 < len(lines) and _is_separator(_split_pipe_row(lines[index + 1]))
            )
            if not (stripped.startswith("|") or relevant_header or delimiter_follows):
                continue
            relevant = relevant_header
        if _is_separator(cells):
            if relevant and current and (len(current) != 1 or len(cells) != len(current[0]) or not all(cells)):
                current.append([])
        else:
            # A shutdown-table continuation with one cell must reach the row validator.
            # Ending the table here would silently drop an affected ID.
            current.append(cells)
    if current:
        tables.append(current)
    return tables


def _html_tables(text: str) -> list[list[list[str]]]:
    tables: list[list[list[str]]] = []
    for table in _HTML_TABLE.findall(text):
        rows = [
            [
                _normalize_cell(_HTML_CODE.sub(lambda match: f"`{_normalize_cell(match.group(1))}`", cell))
                for cell in _TABLE_CELL.findall(row)
            ]
            for row in _TABLE_ROW.findall(table)
        ]
        rows = [row for row in rows if row]
        if rows:
            tables.append(rows)
    return tables


def parse_anthropic_overview(text: str) -> tuple[frozenset[str], tuple[str, ...]]:
    """The current lineup (first `| Claude API ID |` row) and the slugs of the legacy line."""
    current: set[str] = set()
    legacy_slugs: tuple[str, ...] = ()
    for line in text.splitlines():
        stripped = line.strip()
        if not current and stripped.startswith("| Claude API ID"):
            current.update(token.strip() for token in _BACKTICKED.findall(stripped))
        elif stripped.startswith("Legacy models"):
            legacy_slugs = tuple(_LEGACY_SLUG.findall(stripped))
    if not current:
        raise SourceError("Anthropic models overview: the `| Claude API ID |` row is missing")
    return frozenset(current), legacy_slugs


def parse_anthropic_deprecations(text: str) -> dict[str, AnthropicRow]:
    """Lifecycle state per model ID from the 'Model status' table, read by its header names."""
    lines = text.splitlines()
    header_index = next(
        (
            index
            for index, line in enumerate(lines)
            if line.lstrip().startswith("|") and "API model name" in line and "Current state" in line
        ),
        None,
    )
    if header_index is None:
        raise SourceError("Anthropic deprecations: the 'Model status' table header is missing")
    header = [cell.lower() for cell in _split_pipe_row(lines[header_index])]
    columns: dict[str, int] = {}
    for name, key in (("model", "api model name"), ("state", "current state"), ("retirement", "retirement")):
        index = next((position for position, cell in enumerate(header) if key in cell), None)
        if index is None:
            raise SourceError("Anthropic deprecations: the 'Model status' table lost a column this parser reads")
        columns[name] = index
    rows: dict[str, AnthropicRow] = {}
    for line in lines[header_index + 1 :]:
        stripped = line.strip()
        if stripped.startswith("#"):
            break
        if not stripped.startswith("|"):
            continue
        cells = _split_pipe_row(stripped)
        if _is_separator(cells):
            continue
        if len(cells) <= max(columns.values()):
            raise SourceError("Anthropic deprecations: malformed row in the 'Model status' table")
        state_text = cells[columns["state"]]
        state = state_text.lower()
        retirement = cells[columns["retirement"]]
        model_ids = [token.strip("`") for token in re.split(r"[,\s|]+", cells[columns["model"]]) if token]
        if not model_ids or any(_CLAUDE_MODEL_ID.fullmatch(model_id) is None for model_id in model_ids):
            raise SourceError(f"Anthropic deprecations: invalid API model name cell {cells[columns['model']]!r}")
        for model_id in model_ids:
            if state not in ANTHROPIC_STATES:
                raise SourceError(f"Anthropic deprecations: unknown lifecycle state {state_text!r} for {model_id}")
            row = AnthropicRow(state=state, retirement=retirement)
            known = rows.get(model_id)
            if known is not None and known != row:
                raise SourceError(f"Anthropic deprecations: conflicting lifecycle rows for {model_id}")
            rows[model_id] = row
    if not rows:
        raise SourceError("Anthropic deprecations: the 'Model status' table has no rows")
    return rows


def parse_openai_models(text: str) -> frozenset[str]:
    """Every gpt-* ID the models page mentions, in visible text or in link/image attributes.

    The page is HTML (it does not negotiate to markdown) and lists some models, the TTS
    and transcription ones among them, only as link targets and icon names, so the scan
    runs over the raw markup. Image file names are dropped; an ID that appears anywhere
    on the page counts as listed, which errs toward `current`, never toward a false alarm.
    """
    tokens: set[str] = set()
    for raw_token in _GPT_TOKEN.findall(text):
        token = raw_token.rstrip(".-")
        if token and not _IMAGE_SUFFIX.search(token):
            tokens.add(token)
    if not tokens:
        raise SourceError("OpenAI models page: no gpt-* model IDs found")
    return frozenset(tokens)


def _openai_deprecation_source_columns(header: list[str], date_col: int) -> tuple[int, ...]:
    return tuple(
        index
        for index, raw_cell in enumerate(header)
        if index != date_col and _normalize_cell(raw_cell).lower() in _OPENAI_SOURCE_HEADERS
    )


def _openai_source_ids(cell: str) -> tuple[str, ...]:
    """Structured IDs from one shutdown-table source cell, never arbitrary prose."""

    def is_identifier(candidate: str) -> bool:
        return bool(
            _OPENAI_MODEL_ID.fullmatch(candidate)
            or _OPENAI_ENDPOINT_ID.fullmatch(candidate)
            or _OPENAI_BETA_ID.fullmatch(candidate)
            or candidate.lower() in _OPENAI_SYSTEM_LABELS
        )

    identifiers: list[str] = []
    for code_span in _BACKTICKED.findall(cell):
        for candidate in re.split(r"\s*(?:,|\|)\s*", _normalize_cell(code_span)):
            candidate = candidate.rstrip(".")
            if (
                candidate
                and candidate.lower() not in _OPENAI_PLACEHOLDERS
                and _NEGATIVE_SOURCE.match(candidate) is None
                and is_identifier(candidate)
            ):
                identifiers.append(candidate)
    if identifiers:
        return tuple(dict.fromkeys(identifiers))

    normalized = _normalize_cell(cell).strip("` ").rstrip(".")
    if normalized.lower() in _OPENAI_PLACEHOLDERS or _NEGATIVE_SOURCE.match(normalized):
        return ()
    if is_identifier(normalized):
        return (normalized,)
    return ()


def _openai_scoped_ids(cell: str, header: str) -> tuple[str, ...] | None:
    """Return IDs, an empty tuple for a documented feature-only change, or None for drift."""
    normalized = _normalize_cell(cell)
    if header != _OPENAI_AFFECTED_MODEL and (
        normalized.lower() in _OPENAI_SCOPED_FEATURES or _OPENAI_TRAINING_ONLY.fullmatch(normalized)
    ):
        return ()
    identifiers = _openai_source_ids(normalized)
    if not identifiers:
        return None
    for code_span in _BACKTICKED.findall(normalized):
        if any(part.strip().rstrip(".") not in identifiers for part in re.split(r"[,|]", code_span)):
            return None

    remainder = _BACKTICKED.sub("", normalized).strip(" ,;|")
    if _BACKTICKED.search(normalized) and not (
        not remainder
        or remainder.startswith("Historical price $")
        or remainder
        in {
            "and reusable prompt objects",
            "(including  and , which point to this snapshot)",
            "(base GPT models)",
            "(Codex models)",
        }
    ):
        return None
    if header == _OPENAI_AFFECTED_MODEL and any(not _OPENAI_MODEL_ID.fullmatch(item) for item in identifiers):
        return None
    if header == _OPENAI_AFFECTED_FEATURE and any(not _OPENAI_ENDPOINT_ID.fullmatch(item) for item in identifiers):
        return None
    return identifiers


def parse_openai_deprecations(text: str) -> dict[str, Shutdown]:
    """Announced shutdown per model ID, read from every table that has both a
    'Shutdown date' column and a model column, by that table's own header.

    The live check uses OpenAI's Markdown tables. The parser also reads supported
    legacy HTML tables. OpenAI's current HTML page raises SourceError, which fails
    the liveness gate. Unrelated tables do not contribute shutdown dates. A row
    whose date cell contains prose or an estimate still counts as an announced
    shutdown with an unreadable date.
    """
    shutdowns: dict[str, Shutdown] = {}
    shutdown_tables = 0
    model_scope_seen = False
    tables = _markdown_tables(text)
    if "<table" in text.lower():
        tables += _html_tables(text)
    for table in tables:
        header = [_normalize_cell(cell).lower() for cell in table[0]]
        scoped = not _OPENAI_SCOPED_HEADERS.isdisjoint(header)
        date_cols = [index for index, cell in enumerate(header) if "shutdown date" in cell]
        if scoped and not date_cols:
            raise SourceError("OpenAI deprecations page: missing Shutdown date in an Affected table")
        if scoped and len(date_cols) > 1:
            raise SourceError("OpenAI deprecations page: ambiguous Shutdown date columns in an Affected table")
        if not date_cols:
            continue
        date_col = date_cols[0]
        shutdown_tables += 1
        model_cols = _openai_deprecation_source_columns(header, date_col)
        if not model_cols:
            raise SourceError("OpenAI deprecations page: no recognized source-model column in a Shutdown date table")
        if len(model_cols) != 1:
            raise SourceError("OpenAI deprecations page: ambiguous source-model columns in a Shutdown date table")
        model_col = model_cols[0]
        source_header = header[model_col]
        if len(table) == 1:
            raise SourceError("OpenAI deprecations page: no model shutdown rows in a Shutdown date table")
        table_shutdowns: dict[str, Shutdown] = {}
        for cells in table[1:]:
            if len(cells) != len(header):
                raise SourceError("OpenAI deprecations page: malformed row in a Shutdown date table")
            if scoped and not _normalize_cell(cells[date_col]).strip("* "):
                raise SourceError("OpenAI deprecations page: empty Shutdown date in an Affected table")
            shutdown = Shutdown(date=parse_docs_date(cells[date_col]), text=cells[date_col])
            identifiers = (
                _openai_scoped_ids(cells[model_col], source_header)
                if scoped
                else _openai_source_ids(cells[model_col]) or None
            )
            if identifiers is None:
                raise SourceError(f"OpenAI deprecations page: unparseable source-model cell {cells[model_col]!r}")
            for identifier in identifiers:
                known = table_shutdowns.get(identifier)  # keep the earliest readable date
                if known is None or (shutdown.date is not None and (known.date is None or shutdown.date < known.date)):
                    table_shutdowns[identifier] = shutdown
        for identifier, shutdown in table_shutdowns.items():
            known = shutdowns.get(identifier)
            if known is None or (shutdown.date is not None and (known.date is None or shutdown.date < known.date)):
                shutdowns[identifier] = shutdown
        if not scoped or any(_OPENAI_MODEL_ID.fullmatch(identifier) for identifier in table_shutdowns):
            model_scope_seen = True
    if shutdown_tables == 0:
        raise SourceError("OpenAI deprecations page: no table with 'Shutdown date' and model columns found")
    if not shutdowns or not model_scope_seen:
        raise SourceError("OpenAI deprecations page: no model shutdown rows in a Shutdown date table")
    return shutdowns


def fetch_text(url: str) -> str:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "text/markdown, text/html;q=0.9, */*;q=0.5"},
    )
    last_error: Exception | None = None
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
                status = getattr(response, "status", 200)
                if status != 200:
                    raise SourceError(f"could not read {url}: HTTP {status}")
                headers = getattr(response, "headers", {})
                raw_length = headers.get("Content-Length") if hasattr(headers, "get") else None
                try:
                    content_length = int(raw_length) if raw_length is not None else None
                except (TypeError, ValueError):
                    content_length = None
                if content_length is not None and content_length > MAX_SOURCE_BYTES:
                    raise SourceError(f"could not read {url}: response exceeds {MAX_SOURCE_BYTES} bytes")
                payload = response.read(MAX_SOURCE_BYTES + 1)
                if len(payload) > MAX_SOURCE_BYTES:
                    raise SourceError(f"could not read {url}: response exceeds {MAX_SOURCE_BYTES} bytes")
                return payload.decode("utf-8", errors="replace")
        except SourceError:
            raise
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
            last_error = exc
            if attempt < FETCH_ATTEMPTS:
                time.sleep(RETRY_DELAY_SECONDS)
    raise SourceError(f"could not read {url} after {FETCH_ATTEMPTS} attempts: {last_error}") from last_error


def load_docs(fixture_dir: Path | None) -> ProviderDocs:
    texts: dict[str, str] = {}
    if fixture_dir is None:
        # The four pages are independent; the wall clock is the slowest source, not the sum.
        with ThreadPoolExecutor(max_workers=len(SOURCES)) as pool:
            texts = dict(zip(SOURCES, pool.map(fetch_text, SOURCES.values()), strict=True))
    else:
        for key in SOURCES:
            fixture = fixture_dir / FIXTURE_FILES[key]
            try:
                texts[key] = fixture.read_text(encoding="utf-8")
            except OSError as exc:
                raise SourceError(f"fixture {fixture} unreadable: {exc}") from exc
    current, legacy_slugs = parse_anthropic_overview(texts["anthropic_overview"])
    return ProviderDocs(
        anthropic_current=current,
        anthropic_legacy_slugs=legacy_slugs,
        anthropic_rows=parse_anthropic_deprecations(texts["anthropic_deprecations"]),
        openai_models=parse_openai_models(texts["openai_models"]),
        openai_shutdowns=parse_openai_deprecations(texts["openai_deprecations"]),
    )


# --- classification -----------------------------------------------------------


def _matches_slug(model_id: str, slug: str) -> bool:
    return model_id == f"claude-{slug}" or re.fullmatch(rf"claude-{re.escape(slug)}-\d{{8}}", model_id) is not None


def _current_for_family(current: frozenset[str], model_id: str) -> str:
    match = re.match(r"claude-([a-z]+)", model_id)
    if match is None:
        return ""
    family = match.group(1)
    candidates = sorted(candidate for candidate in current if candidate.startswith(f"claude-{family}-"))
    return candidates[0] if candidates else ""


def classify_anthropic(entry: Entry, docs: ProviderDocs) -> Verdict:
    row = docs.anthropic_rows.get(entry.model_id)
    if row is not None and row.state == "retired":
        return Verdict(entry, "retired", f"retired {row.retirement}")
    if row is not None and row.state == "deprecated":
        return Verdict(entry, "deprecated", f"retires {row.retirement}")
    if entry.model_id in docs.anthropic_current:
        return Verdict(entry, "current")
    suggestion = _current_for_family(docs.anthropic_current, entry.model_id)
    hint = f"(current: {suggestion})" if suggestion else "(not on the models overview)"
    is_legacy = (row is not None and row.state == "legacy") or any(
        _matches_slug(entry.model_id, slug) for slug in docs.anthropic_legacy_slugs
    )
    return Verdict(entry, "legacy" if is_legacy else "unlisted", hint)


def classify_openai(entry: Entry, docs: ProviderDocs, today: dt.date) -> Verdict:
    shutdown = docs.openai_shutdowns.get(entry.model_id)
    if shutdown is not None:
        if shutdown.date is None:
            return Verdict(entry, "deprecated", f"shutdown announced, date unreadable: {shutdown.text!r}")
        if shutdown.date <= today:
            return Verdict(entry, "retired", f"shut down {shutdown.date.isoformat()}")
        return Verdict(entry, "deprecated", f"shuts down {shutdown.date.isoformat()}")
    if entry.model_id in docs.openai_models:
        return Verdict(entry, "current")
    lineup = sorted((token for token in docs.openai_models if _TEXT_MODEL.match(token)), reverse=True)[:6]
    hint = f"(not on the models page; text lineup: {', '.join(lineup)})" if lineup else "(not on the models page)"
    return Verdict(entry, "unlisted", hint)


def classify(entries: list[Entry], docs: ProviderDocs, today: dt.date) -> list[Verdict]:
    verdicts: list[Verdict] = []
    for entry in entries:
        if entry.provider == "anthropic":
            verdicts.append(classify_anthropic(entry, docs))
        elif entry.provider == "openai":
            verdicts.append(classify_openai(entry, docs, today))
        else:
            verdicts.append(Verdict(entry, "unlisted", f"(no docs source for provider {entry.provider!r})"))
    return verdicts


def format_verdict(verdict: Verdict) -> str:
    return f"{verdict.entry.label:<18} {verdict.entry.model_id:<28} {verdict.status:<11} {verdict.detail}".rstrip()


def accepted_holds(raw: dict, verdicts: list[Verdict], today: dt.date) -> set[str]:
    """Validate bounded decisions, never permitting a lifecycle warning to be held."""
    section = raw.get("model_watch", {})
    if not isinstance(section, dict) or set(section) - {"holds"}:
        raise RegistryError("[model_watch] must contain only a holds table")
    holds = section.get("holds", {})
    if not isinstance(holds, dict):
        raise RegistryError("[model_watch.holds] must be a table")
    by_label = {verdict.entry.label: verdict for verdict in verdicts}
    accepted: set[str] = set()
    messages: list[str] = []
    for label, hold in holds.items():
        prefix = f"model_watch.holds.{label}"
        if not isinstance(hold, dict) or set(hold) != {"model_id", "status", "reviewed_on", "review_by", "reason"}:
            raise RegistryError(f"{prefix} needs model_id, status, reviewed_on, review_by and reason")
        verdict = by_label.get(label)
        if verdict is None or hold["model_id"] != verdict.entry.model_id:
            raise RegistryError(f"{prefix} must match an exact catalog label and model_id")
        if hold["status"] not in ("legacy", "unlisted"):
            raise RegistryError(f"{prefix}.status must be legacy or unlisted; lifecycle warnings cannot be held")
        if not isinstance(hold["reason"], str) or not hold["reason"].strip():
            raise RegistryError(f"{prefix}.reason must be a non-empty string")
        dates: dict[str, dt.date] = {}
        for key in ("reviewed_on", "review_by"):
            value = hold[key]
            if not isinstance(value, str) or not _ISO_DATE.fullmatch(value):
                raise RegistryError(f"{prefix}.{key} must be a YYYY-MM-DD string")
            try:
                dates[key] = dt.date.fromisoformat(value)
            except ValueError as exc:
                raise RegistryError(f"{prefix}.{key} must be a valid date") from exc
        reviewed, due = dates["reviewed_on"], dates["review_by"]
        if reviewed > today + dt.timedelta(days=FUTURE_TOLERANCE_DAYS):
            raise RegistryError(f"{prefix}.reviewed_on is in the future")
        if not reviewed <= due <= reviewed + dt.timedelta(days=MAX_AGE_DAYS):
            raise RegistryError(f"{prefix}.review_by must be within {MAX_AGE_DAYS} days of reviewed_on")
        if today > due:
            raise RegistryError(f"{prefix} review overdue since {due}; decide the pin again")
        if verdict.status == hold["status"]:
            accepted.add(label)
            messages.append(f"HELD: {label} {verdict.entry.model_id} ({verdict.status}) until {due}: {hold['reason']}")
        elif verdict.status == "current":
            messages.append(f"HOLD INACTIVE: {label} is current; decision still due {due}: {hold['reason']}")
    for message in messages:
        print(message)
    return accepted


# --- modes --------------------------------------------------------------------


def run_age(raw: dict, today: dt.date) -> int:
    ok, message = check_age(raw, today)
    print(("OK: " if ok else "FAIL: ") + message)
    return EXIT_OK if ok else EXIT_FINDING


def run_providers(raw: dict, today: dt.date, gate: str, fixture_dir: Path | None) -> int:
    try:
        entries = registry_entries(raw)
    except RegistryError as exc:
        print(f"FAIL: {exc}")
        return EXIT_FINDING
    try:
        docs = load_docs(fixture_dir)
    except SourceError as exc:
        print(f"UNREADABLE: {exc}")
        return EXIT_SOURCE
    verdicts = classify(entries, docs, today)
    for verdict in verdicts:
        print(format_verdict(verdict))
    accepted: set[str] = set()
    hold_error = False
    if gate == "watch":
        try:
            accepted = accepted_holds(raw, verdicts, today)
        except RegistryError as exc:
            print(f"FAIL: {exc}")
            hold_error = True
    if gate == "liveness":
        flagged = [verdict for verdict in verdicts if verdict.status in LIVENESS_STATUSES]
    else:
        flagged = [
            verdict for verdict in verdicts if verdict.status != "current" and verdict.entry.label not in accepted
        ]
    if flagged:
        names = ", ".join(verdict.entry.label for verdict in flagged)
        print(f"FINDINGS ({gate}): {len(flagged)} of {len(verdicts)} pinned models: {names}")
        return EXIT_FINDING
    if hold_error:
        return EXIT_FINDING
    description = {"liveness": "alive", "drift": "current", "watch": "current or explicitly held"}[gate]
    print(f"OK ({gate}): all {len(verdicts)} pinned models are {description}")
    return EXIT_OK


def run_report(raw: dict, today: dt.date, fixture_dir: Path | None) -> int:
    print("== Review age ==")
    age_code = run_age(raw, today)
    print("")
    print("== Providers (watch) ==")
    providers_code = run_providers(raw, today, "watch", fixture_dir)
    return max(age_code, providers_code)


def _parse_iso_argument(value: str) -> dt.date:
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{value!r} is not a YYYY-MM-DD date") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_model_registry.py",
        description=(
            "Model registry watch: is model_registry.toml decided lately (--age), are its pinned "
            "models current and alive at the providers (--providers), or both (--report)."
        ),
        epilog=(
            "Exit codes: 0 nothing to report under the chosen gate, 1 a finding, "
            "2 provider docs unreadable, missing the anchors this parser relies on, or a checker failure."
        ),
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--age",
        action="store_true",
        help=f"fail when last_reviewed is missing, malformed, future, or older than {MAX_AGE_DAYS} days",
    )
    mode.add_argument(
        "--providers", action="store_true", help="classify every pinned model against the public provider docs"
    )
    mode.add_argument(
        "--report", action="store_true", help="run --age and --providers (watch) unconditionally; exit = max"
    )
    parser.add_argument(
        "--gate",
        choices=GATES,
        default=None,
        help="with --providers only. drift (default): not current; liveness: deprecated/retired; watch: dated holds",
    )
    parser.add_argument(
        "--registry", type=Path, default=DEFAULT_REGISTRY, help="path to model_registry.toml (default: repo root)"
    )
    parser.add_argument(
        "--fixture-dir", type=Path, default=None, help="read provider docs from this directory instead of the network"
    )
    parser.add_argument(
        "--today", type=_parse_iso_argument, default=None, help="pretend today is this YYYY-MM-DD date (tests)"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.gate is not None and not args.providers:
        parser.error("--gate applies to --providers only; --report always uses watch")
    today = args.today or dt.datetime.now(dt.UTC).date()
    try:
        raw = load_registry(args.registry)
    except SourceError as exc:
        print(f"UNREADABLE: {exc}")
        return EXIT_SOURCE
    except RegistryError as exc:
        print(f"FAIL: {exc}")
        return EXIT_FINDING
    try:
        if args.age:
            return run_age(raw, today)
        if args.providers:
            return run_providers(raw, today, args.gate or "drift", args.fixture_dir)
        return run_report(raw, today, args.fixture_dir)
    except Exception as exc:  # a checker bug must read as "not verified", never as a dead or alive pin
        print(f"UNREADABLE: the checker failed: {exc!r}")
        return EXIT_SOURCE


if __name__ == "__main__":
    sys.exit(main())
