import ipaddress
import math
import re
import unicodedata
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from html import unescape
from urllib.parse import urlsplit


_NON_CONTENT_HTML_RE = re.compile(
    r"<(script|style)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL
)
_MAX_STORED_SALARY = 9_999_999_999.99  # Posting salary columns are NUMERIC(12, 2).
_MAX_JOB_URL_LENGTH = 2048
_MAX_PROVIDER_CLOCK_SKEW = timedelta(minutes=5)


def _text(value) -> str:
    """Return database-safe provider text when its JSON type is a string.

    PostgreSQL rejects the NUL code point and Python cannot UTF-8 encode
    unpaired surrogates. One malformed description should not roll back an
    otherwise valid provider batch, so remove both at the untrusted-input
    boundary.
    """
    if not isinstance(value, str):
        return ""
    return "".join(
        character
        for character in value
        if character != "\x00" and unicodedata.category(character) != "Cs"
    )


def _bounded_text(value, max_length: int) -> str:
    """Fit provider text into a bounded database column."""
    return _text(value).strip()[:max_length].rstrip()


def _first_text(*values) -> str:
    """Return the first meaningful, database-safe provider string."""
    for value in values:
        text = _text(value)
        if text.strip():
            return text.strip()
    return ""


def valid_job_url(url) -> bool:
    """Accept absent URLs or public HTTP(S) links for ingestion and cached answers."""
    if url is None or url == "":
        return True
    if (
        not isinstance(url, str)
        or len(url) > _MAX_JOB_URL_LENGTH
        or not url.isprintable()
        or any(char.isspace() for char in url)
        or "\\" in url
    ):
        return False
    try:
        parsed = urlsplit(url)
        if parsed.netloc.endswith(":"):
            return False
        # Accessing ``port`` validates both its numeric form and range.
        _ = parsed.port
        hostname = parsed.hostname
        if not hostname or hostname.endswith(".") or "%" in hostname:
            return False
        if hostname == "localhost" or hostname.endswith(".localhost"):
            return False
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            if "." not in hostname:
                return False
        else:
            if not address.is_global:
                return False
        return (
            parsed.scheme in {"http", "https"}
            and parsed.username is None
            and parsed.password is None
        )
    except (TypeError, ValueError):
        return False


def _safe_url(*values) -> str:
    """Return the first absolute HTTP(S) URL from provider-controlled data."""
    for value in values:
        candidate = _text(value).strip()
        if candidate and valid_job_url(candidate):
            return candidate
    return ""


def _mapping_text(value, key: str, max_length: int | None = None) -> str:
    """Read a string from provider metadata without trusting its shape."""
    if not isinstance(value, Mapping):
        return ""
    text = _text(value.get(key)).strip()
    return text if max_length is None else text[:max_length].rstrip()


def _source_id(job: Mapping) -> str:
    """Normalize a provider ID without allowing empty-key collisions."""
    value = job.get("id")
    # Public APIs represent identifiers as JSON strings or integers. Coercing
    # floats, lists, or objects creates unstable keys such as "nan" or a
    # Python container representation and can collapse unrelated postings.
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("provider job is missing a valid id")
    normalized = str(value)
    if not normalized.strip():
        raise ValueError("provider job is missing a valid id")
    if normalized != normalized.strip():
        raise ValueError("provider job id must not contain edge whitespace")
    if any(unicodedata.category(character).startswith("C") for character in normalized):
        # Silently removing or preserving format/control characters in an
        # identity field can collapse visually identical IDs or make them
        # impossible to diagnose in logs.
        raise ValueError("provider job id contains a control or format character")
    if len(normalized) > 512:
        raise ValueError("provider job id exceeds the 512-character storage limit")
    return normalized


def _iso_timestamp(value) -> datetime | None:
    """Parse provider ISO timestamps into timezone-aware UTC datetimes."""
    if not isinstance(value, str) or not value:
        return None
    encoded = f"{value[:-1]}+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(encoded)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        else:
            parsed = parsed.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        return None
    return (
        parsed
        if parsed <= datetime.now(timezone.utc) + _MAX_PROVIDER_CLOCK_SKEW
        else None
    )


def _epoch_millis_timestamp(value) -> datetime | None:
    """Parse numeric epoch milliseconds without accepting booleans."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0:
        return None
    try:
        parsed = datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return (
        parsed
        if parsed <= datetime.now(timezone.utc) + _MAX_PROVIDER_CLOCK_SKEW
        else None
    )


def normalize_greenhouse(job: dict, company_id: int) -> dict:
    """Normalize a Greenhouse API job record to common shape."""
    title = _bounded_text(job.get("title"), 512)
    location = _mapping_text(job.get("location"), "name", 255)
    description = _strip_html(job.get("content", ""))
    url = _safe_url(job.get("absolute_url"))
    source_id = _source_id(job)
    posted_at = _iso_timestamp(job.get("updated_at"))
    return {
        "company_id": company_id,
        "title": title,
        "location": location,
        "description": description,
        "salary_min": None,
        "salary_max": None,
        "currency": "USD",
        "source": "greenhouse",
        "source_id": source_id,
        "url": url,
        "posted_at": posted_at,
    }


def normalize_lever(job: dict, company_id: int) -> dict:
    """Normalize a Lever API posting to common shape."""
    title = _bounded_text(job.get("text"), 512)
    location = _mapping_text(job.get("categories"), "location", 255)
    description = _strip_html(_first_text(
        job.get("descriptionPlain"), job.get("description")
    ))
    url = _safe_url(job.get("hostedUrl"))
    source_id = _source_id(job)
    posted_at = _epoch_millis_timestamp(job.get("createdAt"))
    return {
        "company_id": company_id,
        "title": title,
        "location": location,
        "description": description,
        "salary_min": None,
        "salary_max": None,
        "currency": "USD",
        "source": "lever",
        "source_id": source_id,
        "url": url,
        "posted_at": posted_at,
    }


def normalize_ashby(job: dict, company_id: int) -> dict:
    """Normalize an Ashby public job-board API posting to common shape."""
    title = _bounded_text(job.get("title"), 512)
    location = _bounded_text(job.get("location"), 255)
    description = _strip_html(job.get("descriptionHtml") or "")
    url = _safe_url(job.get("jobUrl"), job.get("applyUrl"))
    source_id = _source_id(job)
    posted_at = _iso_timestamp(job.get("publishedAt"))
    return {
        "company_id": company_id,
        "title": title,
        "location": location,
        "description": description,
        "salary_min": None,
        "salary_max": None,
        "currency": "USD",
        "source": "ashby",
        "source_id": source_id,
        "url": url,
        "posted_at": posted_at,
    }


def normalize_adzuna(job: dict) -> dict:
    """Normalize an Adzuna API result to common shape."""
    title = _bounded_text(job.get("title"), 512)
    location = _mapping_text(job.get("location"), "display_name", 255)
    description = _text(job.get("description"))
    salary_min = _optional_float(job.get("salary_min"))
    salary_max = _optional_float(job.get("salary_max"))
    if salary_min is not None and salary_max is not None and salary_min > salary_max:
        salary_min = None
        salary_max = None
    url = _safe_url(job.get("redirect_url"))
    source_id = _source_id(job)
    posted_at = _iso_timestamp(job.get("created"))
    company_name = _mapping_text(job.get("company"), "display_name", 255)
    return {
        "company_id": None,  # Adzuna postings don't always map to our company list
        "company_name": company_name,
        "title": title,
        "location": location,
        "description": description,
        "salary_min": salary_min,
        "salary_max": salary_max,
        "currency": "USD",
        "source": "adzuna",
        "source_id": source_id,
        "url": url,
        "posted_at": posted_at,
    }


def _optional_float(value) -> float | None:
    """Parse optional numeric API fields without poisoning a whole batch."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    return (
        parsed
        if math.isfinite(parsed) and 0 <= parsed <= _MAX_STORED_SALARY
        else None
    )


def _strip_html(html: object) -> str:
    html = _text(html)
    if not html:
        return ""
    html = _NON_CONTENT_HTML_RE.sub(" ", html)
    clean = re.sub(r"<[^>]+>", " ", html)
    clean = unescape(clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean
