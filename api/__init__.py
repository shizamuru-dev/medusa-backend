"""
API module for fetching and parsing class schedules from the bsuedu.ru website.
"""

import asyncio
import enum
import os
import re
import traceback
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, TypedDict

import httpx
from bs4 import BeautifulSoup, NavigableString
from loguru import logger
from pybreaker import CircuitBreakerError

from api.circuit_breaker import bsu_breaker
from cache import schedule_cache
from utils import teacher_name_normalizer, week_validator

# HTTP request headers to bypass server restrictions
# Mapping of BSU lesson type markers to canonical names.
# Checked longest-first so that e.g. "дифф.зач." wins over "зач.".
LESSON_TYPE_MAP = {
    "дифф.зач.": "дифф",
    "кв.экз.": "квал",
    "конс.": "консультация",
    "экз.": "экзамен",
    "пер.": "пересдача",
    "лек.": "лекция",
    "пр.з": "пз",
    "курс.р.": "курсовая",
    "лаб.": "лабораторная",
    "практ.": "практика",
    "зач.": "зачёт",
}


def normalize_lesson_type(raw: str) -> str:
    """Normalize a BSU lesson type marker to a canonical name."""
    text = raw.strip().lower()
    for marker, name in LESSON_TYPE_MAP.items():
        if text == marker:
            return name
    for marker, name in sorted(
        LESSON_TYPE_MAP.items(), key=lambda item: len(item[0]), reverse=True
    ):
        if marker in text:
            return name
    return raw.strip().capitalize()


HEADERS = {
    "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
    "origin": "https://bsuedu.ru",
    "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "x-requested-with": "XMLHttpRequest",
}
SEARCH_URL = "https://bsuedu.ru/bsu/education/schedule/search/index.php"
TEACHER_LINK = re.compile(
    r"teachers/index\.php\?teacher=(\d+)[^>]*>([^<]*)</a>",
    re.IGNORECASE,
)
UPSTREAM_TIMEOUT = float(os.getenv("BSU_TIMEOUT", "10"))
UPSTREAM_RETRIES = int(os.getenv("BSU_RETRIES", "3"))
RETRY_DELAY = float(os.getenv("BSU_RETRY_DELAY", "1"))


class WeekActions(enum.Enum):
    """Enumeration of available week selection actions."""

    THIS_WEEK = "this_week"
    NEXT_WEEK = "next_week"
    LAST_WEEK = "last_week"


class Lesson(TypedDict, total=False):
    """Type definition for a lesson entry."""

    number: int
    time: str
    type: str
    name: str
    teacher: str
    auditory: str
    online: bool
    subgroup: Optional[int]
    url: str
    key: str


class ScheduleResult(TypedDict):
    """Type definition for the schedule result."""

    metadata: Dict[str, str]
    schedule: Dict[str, List[Dict[str, Any]]]


async def fetch_week(action: WeekActions = WeekActions.THIS_WEEK, week=0) -> str:
    """
    Fetch current week number based on the specified action.

    Args:
        action: Week action to perform (this_week, next_week, last_week)
        week: Base week number (default: 0)

    Returns:
        Week number

    Raises:
        ConnectionError: If there's an issue with the API connection or data is invalid
        CircuitBreakerError: If circuit breaker is open (upstream unavailable)

    The result is cached by action and base-week value. Upstream HTTP failures
    are retried with exponential backoff before being exposed as
    ``ConnectionError``. Circuit breaker protects against cascading failures.
    """
    try:
        cached = await schedule_cache.get_week(action.value, str(week))
        if cached is not None:
            logger.debug(f"Week cache hit for action {action.value}, week {week}")
            return cached

        proxy = os.environ.get("BSU_PROXY")
        url = f"https://bsuedu.ru/bsu/education/schedule/week/week_json.php?week={week}&act={action.value}"
        logger.debug(f"Fetching week data from: {url}")

        @bsu_breaker
        async def _fetch():
            for attempt in range(UPSTREAM_RETRIES):
                try:
                    async with httpx.AsyncClient(proxy=proxy) as client:
                        response = await client.get(
                            url, headers=HEADERS, timeout=UPSTREAM_TIMEOUT
                        )
                        response.raise_for_status()
                        data = response.json()
                    return data
                except httpx.HTTPError:
                    if attempt == UPSTREAM_RETRIES - 1:
                        raise
                    await asyncio.sleep(RETRY_DELAY * (2**attempt))

        data = await _fetch()

        if not data or not isinstance(data, list):
            logger.error(f"Invalid data format received from API: {data}")
            raise ValueError("Invalid data format received from API")

        result = data[0]
        await schedule_cache.set_week(action.value, str(week), result)
        return result
    except CircuitBreakerError as e:
        logger.error(f"Circuit breaker is open for BSU upstream: {e}")
        raise ConnectionError(
            "BSU upstream is temporarily unavailable (circuit breaker open)"
        ) from e
    except (httpx.HTTPError, IndexError, ValueError) as e:
        logger.error(
            f"Failed to fetch week data: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise ConnectionError(f"Failed to fetch week data: {repr(e)}") from e


def extract_subject_name(name_cell) -> str:
    """
    Extract the subject name from a cell, ignoring <small> tags and other service elements.

    Args:
        name_cell: BeautifulSoup element containing the subject name

    Returns:
        Clean subject name as string
    """
    # If cell contains only one <a> tag and no text around it,
    # use its content as subject name
    if len(name_cell.contents) == 1 and name_cell.a:
        return name_cell.a.get_text(strip=True)

    # If structure is more complex, extract main text
    main_text = ""
    for content in name_cell.contents:
        # Skip small tags, which usually contain additional info
        if isinstance(content, NavigableString):
            main_text += content.strip()
        elif content.name != "small":
            main_text += content.get_text(strip=True)

    # Remove parentheses with content, which usually contain EUMKD info
    main_text = re.sub(r"\(.*?\)", "", main_text)
    main_text = main_text.strip()

    # If there's no text after processing, look for the first <a> tag
    if not main_text and name_cell.a:
        return name_cell.a.get_text(strip=True)

    return main_text


def process_day_lessons(lessons: List[Lesson]) -> List[Dict[str, Any]]:
    """
    Group subgroups of the same subject into one entry, but only if they occur
    at the same time and have the same lesson type.

    Args:
        lessons: List of lesson dictionaries for a day

    Returns:
        Processed list of lessons with grouped subgroups
    """
    result = []

    # Group lessons by key - combination of number, time, name and type
    grouped = {}
    for lesson in lessons:
        key = lesson["key"]
        if "subgroup" not in lesson:
            # If not a subgroup, add as is
            result.append({k: v for k, v in lesson.items() if k != "key"})
        else:
            # If it's a subgroup, group for further processing
            if key not in grouped:
                grouped[key] = []
            grouped[key].append(lesson)

    # Process grouped subgroups
    for key, group_lessons in grouped.items():
        if len(group_lessons) == 1:
            # If only one subgroup, add as is
            result.append({k: v for k, v in group_lessons[0].items() if k != "key"})
        else:
            # If multiple subgroups, create hierarchy
            # Sort by subgroup number
            group_lessons.sort(key=lambda x: x.get("subgroup", 999))

            # First subgroup becomes the main one
            main_lesson = {k: v for k, v in group_lessons[0].items() if k != "key"}

            # Add other subgroups as nested
            for sub_lesson in group_lessons[1:]:
                subgroup_num = sub_lesson.get("subgroup", "other")
                sub_data = {
                    "teacher": sub_lesson["teacher"],
                    "auditory": sub_lesson["auditory"],
                    "online": sub_lesson["online"],
                    "subgroup": subgroup_num,
                }
                if sub_lesson.get("url"):
                    sub_data["url"] = sub_lesson["url"]
                main_lesson[f"subgroup_{subgroup_num}"] = sub_data

            result.append(main_lesson)

    # Sort result by lesson number
    result.sort(key=lambda x: x["number"])
    return result


def parse_schedule(html: str, timestamp: Optional[str] = None) -> ScheduleResult:
    """
    Parse HTML schedule with correct subgroup grouping.

    Args:
        html: HTML content to parse
        timestamp: Timestamp for metadata (default: current time)

    Returns:
        Dictionary with schedule data and metadata
    """
    if timestamp is None:
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    soup = BeautifulSoup(html, "html.parser")

    # Use provided metadata
    result: ScheduleResult = {"metadata": {"timestamp": timestamp}, "schedule": {}}

    schedule = {}
    current_day = None

    # For tracking subgroups and rowspan
    current_rowspan = None
    current_rowspan_left = 0

    # For each day, store a list of lessons with their subgroups
    day_lessons: Dict[str, List[Lesson]] = {}

    for row in soup.select("table#shedule tr"):
        # Determine day
        day_header = row.find("td", class_="colspan")
        if day_header:
            # Process previous day if exists
            if current_day and day_lessons.get(current_day):
                schedule[current_day] = process_day_lessons(day_lessons[current_day])

            # Create new day
            day_text = day_header.get_text(strip=True)
            current_day = day_text
            if current_day not in day_lessons:
                day_lessons[current_day] = []

            # Reset rowspan for new day
            current_rowspan = None
            current_rowspan_left = 0
            continue

        # If day is not defined yet, skip row
        if not current_day:
            continue

        columns = row.find_all("td")
        if len(columns) < 3:  # At minimum there should be number, time, and type
            continue

        # Check for rowspan - determine if row belongs to previous pair
        num_cell = row.find("td", id="num")
        time_cell = row.find("td", id="time")

        if num_cell and time_cell:
            # New pair
            current_rowspan_left = 0
            current_rowspan = None

            # Get number and time
            number_text = num_cell.get_text(strip=True)
            num_match = re.search(r"(\d+)", number_text)
            number = int(num_match.group(1)) if num_match else 0
            time = time_cell.get_text(strip=True)

            # Check for rowspan for future processing
            rowspan_num = num_cell.get("rowspan")
            if rowspan_num:
                current_rowspan = {
                    "number": number,
                    "time": time,
                    "rows": int(rowspan_num),
                }
                current_rowspan_left = current_rowspan["rows"] - 1
        else:
            # This might be a row related to previous pair through rowspan
            if current_rowspan and current_rowspan_left > 0:
                number = current_rowspan["number"]
                time = current_rowspan["time"]
                current_rowspan_left -= 1
            else:
                # If not rowspan and no number and time, skip
                continue

        # Extract information about the pair
        type_cell = row.find("td", id="lesson")
        name_cell = row.select_one("td[id='lesson'][style='border-left:none;']")
        teacher_cell = row.find("td", id="teacher")
        auditory_cell = row.find("td", id="aud")

        if not all([type_cell, name_cell, teacher_cell, auditory_cell]):
            continue

        # Get lesson type
        lesson_type = normalize_lesson_type(type_cell.get_text(strip=True))

        # Get subject name and course URL (Pegasus link in the name cell)
        name = extract_subject_name(name_cell)
        course_link = name_cell.find("a", href=True)
        course_url = course_link["href"] if course_link else None

        # Determine subgroup
        subgroup = None
        name_text = name_cell.get_text(strip=True)
        subgroup_match = re.search(r"п/г\s*(\d+)", name_text) or re.search(
            r"(\d+)\s*подгруппа", name_text
        )
        if subgroup_match:
            subgroup = int(subgroup_match.group(1))

        # Get teacher
        teacher_text = teacher_cell.get_text(strip=True)
        teacher = teacher_name_normalizer(teacher_text)

        # Get auditory and online information
        auditory = auditory_cell.get_text(strip=True)
        online = (
            "Для студентов с возможностью подключиться он-лайн" in auditory
            or "Для студентов с возможностью подключиться онлайн" in auditory
        )

        # Create lesson entry
        lesson: Lesson = {
            "number": number,
            "time": time,
            "type": lesson_type,
            "name": name.replace("_", ""),
            "teacher": teacher,
            "auditory": auditory.replace(
                "Для студентов с возможностью подключиться он-лайн", ""
            )
            .replace("Для студентов с возможностью подключиться онлайн", "")
            .strip(),
            "online": online,
            "key": f"{number}_{time}_{name}_{lesson_type}",
        }
        if course_url:
            lesson["url"] = course_url

        if subgroup:
            lesson["subgroup"] = subgroup

        # Add lesson to the list for current day
        day_lessons[current_day].append(lesson)

    # Process last day
    if current_day and day_lessons.get(current_day):
        schedule[current_day] = process_day_lessons(day_lessons[current_day])

    result["schedule"] = schedule

    return result


async def fetch_schedule(
    week: Optional[str] = None, group: int = 90002493
) -> ScheduleResult:
    """
    Fetch and parse the schedule for a specific week and group.

    Args:
        week: Week number (default: current week)
        group: Group ID (default: 90002493)

    Returns:
        Dictionary with parsed schedule data and metadata

    Raises:
        ConnectionError: If the upstream request fails after all retries or
            the response cannot be parsed.
        HTTPException: If ``week`` is not a valid BSU week code.
    """
    if week is None:
        week = str(await fetch_week())

    week_validator(week)

    cached = await schedule_cache.get(group, week)
    if cached is not None:
        logger.debug(f"Schedule cache hit for group {group}, week {week}")
        return cached

    try:
        proxy = os.environ.get("BSU_PROXY")
        url = f"https://bsuedu.ru/bsu/education/schedule/groups/show_schedule.php?group={group}&week={week}"
        logger.debug(f"Fetching schedule for group {group}, week {week} from: {url}")

        @bsu_breaker
        async def _fetch():
            for attempt in range(UPSTREAM_RETRIES):
                try:
                    async with httpx.AsyncClient(proxy=proxy) as client:
                        response = await client.post(
                            url, headers=HEADERS, timeout=UPSTREAM_TIMEOUT
                        )
                        response.raise_for_status()
                        return response.text
                except httpx.HTTPError:
                    if attempt == UPSTREAM_RETRIES - 1:
                        raise
                    await asyncio.sleep(RETRY_DELAY * (2**attempt))

        data = await _fetch()

        result = parse_schedule(
            data, timestamp=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        )
        await schedule_cache.set(group, week, result)
        return result
    except CircuitBreakerError as e:
        logger.error(f"Circuit breaker is open for BSU upstream: {e}")
        raise ConnectionError(
            "BSU upstream is temporarily unavailable (circuit breaker open)"
        ) from e
    except (httpx.HTTPError, IndexError, ValueError) as e:
        logger.error(
            f"Failed to fetch schedule data: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise ConnectionError(f"Failed to fetch week data: {repr(e)}") from e


def _match_teacher_id(html: str, full_name: str) -> Optional[int]:
    """Pick a teacher id from BSU search HTML.

    An exact link-text match wins. Otherwise the first listed teacher is used,
    matching the client that originally resolved names this way.
    """
    first_id: Optional[str] = None
    normalized = " ".join(full_name.split())
    for match in TEACHER_LINK.finditer(html):
        teacher_id = match.group(1)
        if first_id is None:
            first_id = teacher_id
        text = " ".join(match.group(2).split())
        if text == normalized:
            return int(teacher_id)
    return int(first_id) if first_id is not None else None


async def resolve_teacher_id(full_name: str) -> int:
    """Resolve a BSU teacher id from a full name via the schedule search page.

    Results are cached by name. A missing teacher raises ``LookupError``.
    Upstream failures raise ``ConnectionError``.
    """
    name = " ".join(full_name.split())
    if not name:
        raise ValueError("Teacher name is required")

    cached = await schedule_cache.get_teacher(name)
    if cached is not None:
        logger.debug(f"Teacher cache hit for {name}")
        return cached

    try:
        proxy = os.environ.get("BSU_PROXY")

        @bsu_breaker
        async def _fetch():
            for attempt in range(UPSTREAM_RETRIES):
                try:
                    async with httpx.AsyncClient(proxy=proxy) as client:
                        response = await client.get(
                            SEARCH_URL,
                            params={"query": name},
                            headers=HEADERS,
                            timeout=UPSTREAM_TIMEOUT,
                        )
                        response.raise_for_status()
                        return response.text
                except httpx.HTTPError:
                    if attempt == UPSTREAM_RETRIES - 1:
                        raise
                    await asyncio.sleep(RETRY_DELAY * (2**attempt))

        html = await _fetch()
        teacher_id = _match_teacher_id(html, name)
        if teacher_id is None:
            raise LookupError(f"Преподаватель не найден: {name}")
        await schedule_cache.set_teacher(name, teacher_id)
        return teacher_id
    except CircuitBreakerError as e:
        logger.error(f"Circuit breaker is open for BSU upstream: {e}")
        raise ConnectionError(
            "BSU upstream is temporarily unavailable (circuit breaker open)"
        ) from e
    except LookupError:
        raise
    except (httpx.HTTPError, ValueError) as e:
        logger.error(
            f"Failed to resolve teacher: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise ConnectionError(f"Failed to resolve teacher: {repr(e)}") from e


def _parse_teacher_entries(html: str) -> List[Dict[str, Any]]:
    """Extract teacher entries from BSU search HTML.

    The search page lists each match as a table row:
      <td class="aud"><small>преп.</small>
        <a href="../teachers/index.php?teacher=128972">ФИО</a></td>
      <td class="lesson">Кафедра ...</td>
      <td class="aud">119208. Факультет ...</td>
    """
    entries: List[Dict[str, Any]] = []
    seen_ids = set()
    for row in re.findall(r"<tr>(.*?)</tr>", html, re.DOTALL):
        if "teachers/index.php?teacher=" not in row:
            continue
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL)
        if len(cells) < 2:
            continue
        link_match = re.search(
            r"teachers/index\.php\?teacher=(\d+)[^>]*>([^<]*)</a>", cells[0]
        )
        if not link_match:
            continue
        teacher_id = int(link_match.group(1))
        if teacher_id in seen_ids:
            continue
        seen_ids.add(teacher_id)

        # Должность лежит в <small> перед ссылкой: "преп.", "доц.", "ст.пр."
        small_match = re.search(r"<small>(.*?)</small>", cells[0], re.DOTALL)
        rank = (
            " ".join(re.sub(r"<[^>]+>", " ", small_match.group(1)).split())
            if small_match
            else ""
        )
        name = " ".join(link_match.group(2).split())
        # Вторая ячейка — кафедра, третья — факультет/институт.
        department = " ".join(re.sub(r"<[^>]+>", " ", cells[1]).split())
        faculty = (
            " ".join(re.sub(r"<[^>]+>", " ", cells[2]).split())
            if len(cells) > 2
            else ""
        )
        entries.append(
            {
                "id": teacher_id,
                "name": name,
                "rank": rank,
                "department": department,
                "faculty": faculty,
            }
        )
    return entries


async def search_teachers(query: str) -> List[Dict[str, Any]]:
    """Search BSU teachers by name via the schedule search page.

    Returns a list of matches with their ids, e.g.
    ``[{"id": 128972, "rank": "ст.пр.", "name": "Иванов Иван Иванович"}]``.
    Results are cached by query. An empty result raises ``LookupError``.
    Upstream failures raise ``ConnectionError``.
    """
    normalized = " ".join(query.split())
    if not normalized:
        raise ValueError("Teacher search query is required")

    cached = await schedule_cache.get_teacher_search(normalized)
    if cached is not None:
        logger.debug(f"Teacher search cache hit for {normalized}")
        return cached

    try:
        proxy = os.environ.get("BSU_PROXY")

        @bsu_breaker
        async def _fetch():
            for attempt in range(UPSTREAM_RETRIES):
                try:
                    async with httpx.AsyncClient(proxy=proxy) as client:
                        response = await client.get(
                            SEARCH_URL,
                            params={"query": normalized},
                            headers=HEADERS,
                            timeout=UPSTREAM_TIMEOUT,
                        )
                        response.raise_for_status()
                        return response.text
                except httpx.HTTPError:
                    if attempt == UPSTREAM_RETRIES - 1:
                        raise
                    await asyncio.sleep(RETRY_DELAY * (2**attempt))

        html = await _fetch()
        entries = _parse_teacher_entries(html)
        if not entries:
            raise LookupError(f"Преподаватели не найдены: {normalized}")
        await schedule_cache.set_teacher_search(normalized, entries)
        return entries
    except CircuitBreakerError as e:
        logger.error(f"Circuit breaker is open for BSU upstream: {e}")
        raise ConnectionError(
            "BSU upstream is temporarily unavailable (circuit breaker open)"
        ) from e
    except LookupError:
        raise
    except (httpx.HTTPError, ValueError) as e:
        logger.error(
            f"Failed to search teachers: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise ConnectionError(f"Failed to search teachers: {repr(e)}") from e


async def fetch_teacher_schedule(teacher_id: int) -> ScheduleResult:
    """
    Fetch and parse the schedule for a specific teacher.

    Args:
        teacher_id: Teacher ID from BSU system

    Returns:
        Dictionary with parsed schedule data and metadata

    Raises:
        ConnectionError: If the upstream request fails after all retries or
            the response cannot be parsed.
    """
    try:
        proxy = os.environ.get("BSU_PROXY")

        # Get current week token
        current_week = str(await fetch_week())

        url = "https://bsuedu.ru/bsu/education/schedule/teachers/show_schedule.php"
        body = f"group=&week={current_week}&aud=&teach={teacher_id}"

        logger.debug(
            f"Fetching teacher schedule for teacher {teacher_id}, week {current_week}"
        )

        @bsu_breaker
        async def _fetch():
            for attempt in range(UPSTREAM_RETRIES):
                try:
                    async with httpx.AsyncClient(proxy=proxy) as client:
                        response = await client.post(
                            url,
                            headers=HEADERS,
                            content=body,
                            timeout=UPSTREAM_TIMEOUT,
                        )
                        response.raise_for_status()
                        return response.text
                except httpx.HTTPError:
                    if attempt == UPSTREAM_RETRIES - 1:
                        raise
                    await asyncio.sleep(RETRY_DELAY * (2**attempt))

        data = await _fetch()
        result = parse_schedule(
            data, timestamp=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        )
        return result
    except CircuitBreakerError as e:
        logger.error(f"Circuit breaker is open for BSU upstream: {e}")
        raise ConnectionError(
            "BSU upstream is temporarily unavailable (circuit breaker open)"
        ) from e
    except (httpx.HTTPError, IndexError, ValueError) as e:
        logger.error(
            f"Failed to fetch teacher schedule: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise ConnectionError(f"Failed to fetch teacher schedule: {repr(e)}") from e


async def fetch_auditorium_schedule(
    auditorium_id: str, week: Optional[str] = None
) -> ScheduleResult:
    """
    Fetch and parse the schedule for a specific auditorium.

    Args:
        auditorium_id: Auditorium ID from BSU system
        week: Week number (default: current week)

    Returns:
        Dictionary with parsed schedule data and metadata

    Raises:
        ConnectionError: If the upstream request fails after all retries or
            the response cannot be parsed.
    """
    if week is None:
        week = str(await fetch_week())

    try:
        proxy = os.environ.get("BSU_PROXY")
        url = "https://bsuedu.ru/bsu/education/schedule/auditories/show_schedule.php"
        body = f"group=&week={week}&aud={auditorium_id}&teach="

        logger.debug(
            f"Fetching auditorium schedule for auditorium {auditorium_id}, week {week}"
        )

        @bsu_breaker
        async def _fetch():
            for attempt in range(UPSTREAM_RETRIES):
                try:
                    async with httpx.AsyncClient(proxy=proxy) as client:
                        response = await client.post(
                            url,
                            headers=HEADERS,
                            content=body,
                            timeout=UPSTREAM_TIMEOUT,
                        )
                        response.raise_for_status()
                        return response.text
                except httpx.HTTPError:
                    if attempt == UPSTREAM_RETRIES - 1:
                        raise
                    await asyncio.sleep(RETRY_DELAY * (2**attempt))

        data = await _fetch()
        result = parse_schedule(
            data, timestamp=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        )
        return result
    except CircuitBreakerError as e:
        logger.error(f"Circuit breaker is open for BSU upstream: {e}")
        raise ConnectionError(
            "BSU upstream is temporarily unavailable (circuit breaker open)"
        ) from e
    except (httpx.HTTPError, IndexError, ValueError) as e:
        logger.error(
            f"Failed to fetch auditorium schedule: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise ConnectionError(f"Failed to fetch auditorium schedule: {repr(e)}") from e


async def fetch_auditoriums() -> List[Dict[str, str]]:
    """
    Fetch all available auditoriums from BSU system.

    The full list is cached in Redis for ``REDIS_AUDITORIUMS_CACHE_TTL``
    (7 days by default): it changes rarely, while a single uncached call
    costs dozens of upstream requests.

    Returns:
        List of dictionaries with auditorium id and name

    Raises:
        ConnectionError: If the upstream request fails
    """
    cached = await schedule_cache.get_auditoriums()
    if cached is not None:
        logger.debug(f"Auditoriums cache hit ({len(cached)} auditoriums)")
        return cached

    try:
        proxy = os.environ.get("BSU_PROXY")

        # First, get the list of buildings
        page_url = "https://bsuedu.ru/bsu/education/schedule/auditories/"

        @bsu_breaker
        async def _fetch_page():
            for attempt in range(UPSTREAM_RETRIES):
                try:
                    async with httpx.AsyncClient(proxy=proxy) as client:
                        response = await client.get(
                            page_url, headers=HEADERS, timeout=UPSTREAM_TIMEOUT
                        )
                        response.raise_for_status()
                        return response.text
                except httpx.HTTPError:
                    if attempt == UPSTREAM_RETRIES - 1:
                        raise
                    await asyncio.sleep(RETRY_DELAY * (2**attempt))

        html = await _fetch_page()

        # Parse building IDs from the page
        soup = BeautifulSoup(html, "html.parser")
        build_select = soup.find("select", {"id": "build"})
        if not build_select:
            raise ValueError("Could not find building select on auditoriums page")

        building_ids = []
        for option in build_select.find_all("option"):
            build_id = option.get("id")
            if build_id and build_id.isdigit():
                building_ids.append(build_id)

        if not building_ids:
            raise ValueError("No building IDs found on auditoriums page")

        logger.debug(f"Found {len(building_ids)} buildings")

        # Fetch auditoriums for each building
        all_auditoriums = []

        @bsu_breaker
        async def _fetch_building_auditoriums(build_id: str):
            url = f"https://bsuedu.ru/bsu/education/schedule/auditories/aud_json.php?build={build_id}"
            for attempt in range(UPSTREAM_RETRIES):
                try:
                    async with httpx.AsyncClient(proxy=proxy) as client:
                        response = await client.get(
                            url, headers=HEADERS, timeout=UPSTREAM_TIMEOUT
                        )
                        response.raise_for_status()
                        data = response.json()
                        if isinstance(data, list):
                            return data
                        return []
                except httpx.HTTPError:
                    if attempt == UPSTREAM_RETRIES - 1:
                        logger.warning(
                            f"Failed to fetch auditoriums for building {build_id}"
                        )
                        return []
                    await asyncio.sleep(RETRY_DELAY * (2**attempt))
                except Exception as e:
                    logger.warning(f"Error fetching building {build_id}: {e}")
                    return []

        # Fetch in batches to avoid overwhelming the server
        batch_size = 6
        for i in range(0, len(building_ids), batch_size):
            batch = building_ids[i : i + batch_size]
            results = await asyncio.gather(
                *[_fetch_building_auditoriums(bid) for bid in batch]
            )
            for result in results:
                for item in result:
                    if isinstance(item, list) and len(item) >= 2:
                        aud_id = str(item[0]).strip()
                        aud_name = str(item[1]).strip()
                        if aud_id and aud_name:
                            all_auditoriums.append({"id": aud_id, "name": aud_name})

        if not all_auditoriums:
            raise ValueError("No auditoriums found")

        # Sort by name
        all_auditoriums.sort(key=lambda x: x["name"])

        await schedule_cache.set_auditoriums(all_auditoriums)
        logger.debug(f"Found {len(all_auditoriums)} auditoriums total")
        return all_auditoriums

    except CircuitBreakerError as e:
        logger.error(f"Circuit breaker is open for BSU upstream: {e}")
        raise ConnectionError(
            "BSU upstream is temporarily unavailable (circuit breaker open)"
        ) from e
    except (httpx.HTTPError, ValueError) as e:
        logger.error(
            f"Failed to fetch auditoriums: {type(e).__name__}: {e}\n{traceback.format_exc()}"
        )
        raise ConnectionError(f"Failed to fetch auditoriums: {repr(e)}") from e
