from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
import calendar
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_DURATION_RE = re.compile(
    r"^\s*(?:(?P<hours>\d+)\s*h(?:oras?)?)?\s*(?:(?P<minutes>\d+)\s*m(?:in(?:utos?)?)?)?\s*$",
    re.IGNORECASE,
)


def parse_duration_minutes(value: str) -> int:
    """Parse compact human durations such as 5h, 4h30m or 90m."""
    match = _DURATION_RE.fullmatch(value or "")
    if not match or (match.group("hours") is None and match.group("minutes") is None):
        raise ValueError("Usa una duración como `5h`, `4h30m` o `90m`.")
    hours = int(match.group("hours") or 0)
    minutes = int(match.group("minutes") or 0)
    total = hours * 60 + minutes
    if total <= 0:
        raise ValueError("La duración debe ser mayor que cero.")
    if total > 72 * 60:
        raise ValueError("La duración máxima permitida es 72 horas.")
    return total


def format_duration(minutes: int) -> str:
    minutes = max(0, int(minutes))
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return f"{hours} h {mins} min"
    if hours:
        return f"{hours} h"
    return f"{mins} min"


_UTC_OFFSET_RE = re.compile(r"^UTC(?:(?P<sign>[+-])(?P<hours>\d{1,2})(?::(?P<minutes>\d{2}))?)?$", re.IGNORECASE)
_CLOCK_RE = re.compile(
    r"\s*(?P<hour>[0-9]{1,2})(?:[:.](?P<minute>[0-9]{1,2}))?\s*"
    r"(?:(?P<period>[ap])\.?\s*m\.?)?\s*", re.IGNORECASE,
)


def parse_clock_time(value: str) -> time:
    """Accept 24-hour and AM/PM clocks independently of the Windows locale."""
    match = _CLOCK_RE.fullmatch(value or "")
    if match:
        hour, minute = int(match['hour']), int(match['minute'] or 0)
        period = match['period']
        if period and 1 <= hour <= 12:
            hour = hour % 12 + (12 if period.lower() == 'p' else 0)
        elif period or match['minute'] is None:
            raise ValueError('Usa la hora como `14:00` o `2:00pm` (también `2:00 PM`).')
        try:
            return time(hour, minute)
        except ValueError:
            pass
    raise ValueError('Usa la hora como `14:00` o `2:00pm` (también `2:00 PM`).')


def parse_utc_offset(value: str) -> tuple[timezone, str]:
    """Parse a fixed UTC offset such as UTC-05:00 or UTC+05:30."""
    raw = (value or "").strip().upper().replace(" ", "")
    match = _UTC_OFFSET_RE.fullmatch(raw)
    if not match:
        raise ValueError("Selecciona una zona UTC válida, por ejemplo `UTC-05:00`.")

    sign = match.group("sign")
    if sign is None:
        return timezone.utc, "UTC+00:00"

    hours = int(match.group("hours") or 0)
    minutes = int(match.group("minutes") or 0)
    if minutes >= 60:
        raise ValueError("El desfase UTC seleccionado no es válido.")

    total = hours * 60 + minutes
    if sign == "-":
        total = -total
    if total < -12 * 60 or total > 14 * 60:
        raise ValueError("El desfase UTC debe estar entre UTC-12:00 y UTC+14:00.")
    if abs(total) == 14 * 60 and minutes:
        raise ValueError("UTC+14 solo admite `UTC+14:00`.")
    if total == -12 * 60 and minutes:
        raise ValueError("UTC-12 solo admite `UTC-12:00`.")

    abs_minutes = abs(total)
    hh, mm = divmod(abs_minutes, 60)
    canonical_sign = "+" if total >= 0 else "-"
    canonical = f"UTC{canonical_sign}{hh:02d}:{mm:02d}"
    return timezone(timedelta(minutes=total), name=canonical), canonical


def parse_local_start(value: str, timezone_name: str) -> tuple[int, str]:
    """Convert a user-entered local datetime + UTC offset (or legacy IANA zone) to unix time."""
    zone_name = (timezone_name or "").strip()
    if not zone_name:
        raise ValueError("Selecciona una zona UTC.")

    if zone_name.upper().startswith("UTC"):
        zone, canonical_zone = parse_utc_offset(zone_name)
    else:
        # Backward compatibility for sessions created by v8/v8.1.
        try:
            zone = ZoneInfo(zone_name)
            canonical_zone = zone_name
        except ZoneInfoNotFoundError as exc:
            raise ValueError("Zona horaria no reconocida. Selecciona una zona UTC desde el menú.") from exc

    raw = (value or "").strip()
    parts = raw.split(maxsplit=1)
    if len(parts) != 2:
        raise ValueError("Usa la fecha/hora como `2026-10-07 14:00` o `07/10/2026 2:00pm`.")
    parsed_date = None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            parsed_date = datetime.strptime(parts[0], fmt).date()
            break
        except ValueError:
            pass
    if parsed_date is None:
        raise ValueError("Usa la fecha/hora como `2026-10-07 14:00` o `07/10/2026 2:00pm`.")

    localized = datetime.combine(parsed_date, parse_clock_time(parts[1]), tzinfo=zone)
    return int(localized.timestamp()), canonical_zone



_DATE_PRESET_LABELS = {
    "today": "Hoy",
    "tomorrow": "Mañana",
    "two_days": "En 2 días",
    "week": "En 1 semana",
    "month": "En 1 mes",
    "custom": "Otra fecha",
}


def add_calendar_month(value: date) -> date:
    """Move a date one calendar month forward, clamping the day when needed."""
    year = value.year + (1 if value.month == 12 else 0)
    month = 1 if value.month == 12 else value.month + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def preset_date_for_offset(preset: str, utc_offset: str, *, now: datetime | None = None) -> date:
    """Resolve a quick date preset using the organizer's selected fixed UTC offset."""
    zone, _ = parse_utc_offset(utc_offset)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    local_date = current.astimezone(zone).date()
    key = (preset or '').strip().lower()
    if key == 'today':
        return local_date
    if key == 'tomorrow':
        return local_date + timedelta(days=1)
    if key == 'two_days':
        return local_date + timedelta(days=2)
    if key == 'week':
        return local_date + timedelta(days=7)
    if key == 'month':
        return add_calendar_month(local_date)
    raise ValueError('Selecciona Hoy, Mañana, En 2 días, En 1 semana, En 1 mes u Otra fecha.')


def parse_preset_start(
    *,
    preset: str,
    time_value: str,
    utc_offset: str,
    custom_date: str | None = None,
    now: datetime | None = None,
) -> tuple[int, str]:
    """Build a unix start timestamp from a quick-day preset plus a local clock time."""
    parsed_time = parse_clock_time(time_value)

    if preset == 'custom':
        raw_date = (custom_date or '').strip()
        parsed_date = None
        for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%Y/%m/%d'):
            try:
                parsed_date = datetime.strptime(raw_date, fmt).date()
                break
            except ValueError:
                pass
        if parsed_date is None:
            raise ValueError('Usa la fecha como `2026-10-07` o `07/10/2026`.')
        target_date = parsed_date
    else:
        target_date = preset_date_for_offset(preset, utc_offset, now=now)

    start_unix, canonical_zone = parse_local_start(
        f'{target_date.isoformat()} {parsed_time.strftime("%H:%M")}',
        utc_offset,
    )

    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    if start_unix <= int(current.timestamp()):
        raise ValueError(
            f'La fecha y hora elegidas ya pasaron en {canonical_zone}. '
            'Elige una hora futura.'
        )

    return start_unix, canonical_zone
