"""Deterministic bilingual (English/Arabic) parser for Telegram task messages."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from urllib.parse import urlparse


class ParseStatus(str, Enum):
    """Outcome classification for an administrator message."""

    VALID_TASK = "valid_task"
    NOT_A_TASK = "not_a_task"
    INVALID_TASK = "invalid_task"


@dataclass(frozen=True)
class ParsedTask:
    """Structured representation of a validated task message."""

    message_id: int
    sender_id: int
    chat_id: int
    received_at: str  # ISO-8601 UTC string
    task_number: str
    business_name: str
    maps_url: str
    commission_amount: str | None = None
    deadline_minutes: int | None = None
    deadline_text: str | None = None
    next_task_time: str | None = None
    raw_text: str = ""


@dataclass(frozen=True)
class ParseResult:
    """Result returned by TaskParser.parse()."""

    status: ParseStatus
    task: ParsedTask | None = None
    error_reason: str | None = None
    missing_fields: tuple[str, ...] = field(default_factory=tuple)
    extracted_url: str | None = None


# Arabic-Indic digits (٠١٢٣٤٥٦٧٨٩) and Extended Arabic-Indic (۰۱۲۳۴۵۶۷۸۹) -> ASCII digits
_DIGIT_TRANSLATION = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")

# Allowed Google Maps hostnames (case-insensitive)
_ALLOWED_MAPS_HOSTS = {
    "maps.app.goo.gl",
    "goo.gl",
    "maps.google.com",
    "www.google.com",
    "google.com",
    "www.google.com.eg",
    "google.com.eg",
    "maps.google.com.eg",
}

# Match URLs inside message text while trimming trailing punctuation
_URL_REGEX = re.compile(r"https?://[^\s<>\"'()\[\]]+", re.IGNORECASE)

# Task number patterns (English + Arabic)
# Require an explicit separator (:, #, -) OR a numeric task identifier so lines like
# "Task duration: 25 minutes" or "Task commission: EGP 50" never match as a task number.
_TASK_NUMBER_PATTERNS = [
    re.compile(
        r"(?:^|\n)\s*(?:task\s*(?:no\.?|number|#)|task)\s*[:#\-]\s*([A-Za-z0-9\-]+)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:^|\n)\s*(?:task\s*(?:no\.?|number|#)?)\s+([0-9][A-Za-z0-9\-]*)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:^|\n)\s*(?:المهمة|مهمة|رقم\s*المهمة)\s*[:#\-]\s*([0-9A-Za-z\-]+)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:^|\n)\s*(?:المهمة|مهمة|رقم\s*المهمة)\s+([0-9][0-9A-Za-z\-]*)",
        re.IGNORECASE,
    ),
]

# Commission patterns (English + Arabic)
_COMMISSION_PATTERNS = [
    re.compile(
        r"(?:^|\n)\s*(?:task\s*)?(?:commission|reward|payout|pay)\s*[:\-]\s*([^\n]+)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:^|\n)\s*(?:العمولة|عمولة\s*المهمة|المكافأة|الأجر)\s*[:\-]\s*([^\n]+)",
        re.IGNORECASE,
    ),
]

# Hotel / Business name patterns (English + Arabic + Egyptian Arabic)
_BUSINESS_PATTERNS = [
    re.compile(
        r"(?:^|\n)\s*(?:hotel|business|place|location|name|hotel\s*name|business\s*name)\s*[:\-]\s*([^\n]+)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:^|\n)\s*(?:الفندق|اسم\s*الفندق|المكان|النشاط|العمل|اسم\s*المكان)\s*[:\-]\s*([^\n]+)",
        re.IGNORECASE,
    ),
    # Common alternate formats: "Open Google Maps and search for: <Name>" (same line or next line)
    re.compile(
        r"search\s+for\s*[:\-]\s*(?:\r?\n\s*)?([^\n]+)",
        re.IGNORECASE,
    ),
    re.compile(
        r"ابحث(?:/ي)?\s+عن\s*[:\-]?\s*(?:\r?\n\s*)?([^\n]+)",
        re.IGNORECASE,
    ),
    # Egyptian Arabic actual task format: افتح/ي "Google Maps" ودوّر/ي على:\n<Hotel Name>
    re.compile(
        r"(?:و?\s*دو[ّ]?ر(?:/ي)?|دوري)\s+عل[ىي]\s*[:\-]?\s*(?:\r?\n\s*)?([^\n]+)",
        re.IGNORECASE,
    ),
]

# Deadline / Task duration patterns (English + Arabic + Egyptian Arabic)
_DURATION_PATTERNS = [
    re.compile(
        r"(?:task\s*)?(?:duration|deadline|time\s*limit)\s*[:\-]?\s*(\d+)\s*(?:minutes?|mins?|دقيقة|دقائق)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:مدة\s*المهمة|وقت\s*المهمة|المدة|المهلة|الوقت\s*المتاح)\s*[:\-]?\s*(\d+)\s*(?:دقيقة|دقائق|minutes?|mins?)?",
        re.IGNORECASE,
    ),
]

# Next scheduled task time patterns (English + Arabic + Egyptian Arabic)
_NEXT_TASK_PATTERNS = [
    re.compile(
        r"(?:next\s*task(?:\s*(?:time|at|schedule))?)\s*[:\-]?\s*([^\n]+)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:المهمة\s*(?:القادمة|التالية|الجاية)(?:\s*(?:هتنزل|في|الساعة))*)\s*[:\-]?\s*([^\n]+)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:موعد\s*المهمة\s*(?:القادمة|التالية|الجاية))\s*[:\-]?\s*([^\n]+)",
        re.IGNORECASE,
    ),
]

# Signals indicating a message looks like an attempted task (to distinguish casual chat from broken tasks)
_TASK_SIGNAL_KEYWORDS = re.compile(
    r"\b(task|commission|hotel|duration|deadline|google\s*maps)\b|"
    r"(المهمة|مهمة|العمولة|الفندق|مدة\s*المهمة|وقت\s*المهمة|خرائط\s*جوجل|دو[ّ]?ر(?:/ي)?\s+عل[ىي]|دوري\s+عل[ىي])",
    re.IGNORECASE,
)


def normalize_digits(text: str) -> str:
    """Convert Arabic-Indic digits to standard ASCII digits."""
    return text.translate(_DIGIT_TRANSLATION)


def is_valid_google_maps_url(url: str) -> bool:
    """Return True if url is an HTTPS/HTTP Google Maps link on an allowlisted host."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False

    if parsed.scheme.lower() not in {"http", "https"}:
        return False

    host = (parsed.hostname or "").lower()
    if host not in _ALLOWED_MAPS_HOSTS:
        return False

    path = parsed.path.lower()
    # For google.com / google.com.eg / goo.gl, ensure it actually points to maps
    if host in {"google.com", "www.google.com", "google.com.eg", "www.google.com.eg", "goo.gl"}:
        return path.startswith("/maps")

    # maps.app.goo.gl, maps.google.com, maps.google.com.eg are Maps-dedicated hosts
    return len(path) > 1 or bool(parsed.query)


def extract_google_maps_url(text: str) -> str | None:
    """Extract the first valid Google Maps URL from text, trimming trailing punctuation."""
    for match in _URL_REGEX.finditer(text):
        candidate = match.group(0).rstrip(".,;:!?\"')]>")
        if is_valid_google_maps_url(candidate):
            return candidate
    return None


def _first_match(patterns: list[re.Pattern[str]], text: str) -> str | None:
    for pattern in patterns:
        match = pattern.search(text)
        if match:
            value = match.group(1).strip().strip(".")
            if value:
                return value
    return None


def parse_task_message(
    *,
    text: str | None,
    message_id: int,
    sender_id: int,
    chat_id: int,
    received_at: datetime | None = None,
) -> ParseResult:
    """Parse an administrator message into a structured task if valid.

    Classification rules:
    - Empty text or text with neither task keywords nor a Google Maps URL -> NOT_A_TASK
    - Looks like a task (has task keyword or Maps URL) but missing required fields -> INVALID_TASK
    - Has task number, business name (optional fallback? no, required when structured), and valid Google Maps URL -> VALID_TASK
    """
    if not text or not text.strip():
        return ParseResult(status=ParseStatus.NOT_A_TASK, error_reason="empty_message")

    cleaned_text = text.strip()
    normalized = normalize_digits(cleaned_text)

    maps_url = extract_google_maps_url(cleaned_text)
    has_signal = bool(_TASK_SIGNAL_KEYWORDS.search(cleaned_text))

    if not has_signal and not maps_url:
        return ParseResult(status=ParseStatus.NOT_A_TASK, error_reason="no_task_structure")

    task_number = _first_match(_TASK_NUMBER_PATTERNS, normalized)
    commission_amount = _first_match(_COMMISSION_PATTERNS, normalized)
    business_name = _first_match(_BUSINESS_PATTERNS, cleaned_text)
    duration_raw = _first_match(_DURATION_PATTERNS, normalized)
    next_task_time = _first_match(_NEXT_TASK_PATTERNS, cleaned_text)

    deadline_minutes: int | None = None
    deadline_text: str | None = None
    if duration_raw is not None:
        try:
            deadline_minutes = int(duration_raw)
            deadline_text = f"{deadline_minutes} minutes"
        except ValueError:
            deadline_text = duration_raw

    # Clean business name if a URL got glued onto the same line
    if business_name:
        business_name = _URL_REGEX.sub("", business_name).strip(" -:\t")
        if not business_name:
            business_name = None

    missing: list[str] = []
    if not task_number:
        missing.append("task_number")
    if not maps_url:
        missing.append("maps_url")
    if not business_name:
        missing.append("business_name")

    if missing:
        return ParseResult(
            status=ParseStatus.INVALID_TASK,
            error_reason=f"missing_required_fields: {', '.join(missing)}",
            missing_fields=tuple(missing),
            extracted_url=maps_url,
        )

    assert task_number is not None
    assert maps_url is not None
    assert business_name is not None

    if received_at is None:
        received_iso = datetime.now(timezone.utc).isoformat()
    elif received_at.tzinfo is None:
        received_iso = received_at.replace(tzinfo=timezone.utc).isoformat()
    else:
        received_iso = received_at.astimezone(timezone.utc).isoformat()

    task = ParsedTask(
        message_id=message_id,
        sender_id=sender_id,
        chat_id=chat_id,
        received_at=received_iso,
        task_number=task_number,
        business_name=business_name,
        maps_url=maps_url,
        commission_amount=commission_amount,
        deadline_minutes=deadline_minutes,
        deadline_text=deadline_text,
        next_task_time=next_task_time,
        raw_text=cleaned_text,
    )
    return ParseResult(status=ParseStatus.VALID_TASK, task=task, extracted_url=maps_url)
