import io
import re
from collections import Counter
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import scrapy
from city_scrapers_core.constants import (
    CANCELLED,
    CLASSIFICATIONS,
    NOT_CLASSIFIED,
    PASSED,
    TENTATIVE,
)
from city_scrapers_core.items import Meeting
from city_scrapers_core.spiders import CityScrapersSpider
from pypdf import PdfReader
from scrapy import FormRequest, signals
from twisted.python.failure import Failure

# e.g. "January&nbsp; 5,&nbsp;2027 - 12:00&nbsp;PM"
GRANICUS_DATE_RE = re.compile(
    r"([A-Z][a-z]+)\s+(\d{1,2}),\s*(\d{4})\s*-\s*(\d{1,2}:\d{2})\s*([AP]M)", re.I
)
VISIBLE_TEXT_XPATH = (
    ".//text()[not(ancestor::*[contains(concat(' ', normalize-space(@class), ' '),"
    " ' visuallyHidden ')])]"
)


# Times outside this range are AM/PM typos, e.g. "10:30PM" for 10:30 AM
EARLIEST_MEETING_TIME = time(7, 0)
LATEST_MEETING_TIME = time(20, 0)


AGENDAS_URL = "https://www.cityoftulsa.org/government/meeting-agendas/"

CITY_HALL_LOCATION = {
    "name": "City Hall at One Technology Center",
    "address": "175 E 2nd St, Tulsa, OK 74103",
}
TBD_LOCATION = {"name": "TBD", "address": ""}

# The status check reads the description: these must not contain "cancel"
LOCATION_NOTES = {
    "City Hall at One Technology Center": (
        "Meetings are usually held at City Hall, but the room changes from "
        "meeting to meeting and some meetings are held elsewhere. Check the "
        "meeting agenda, linked here once posted or listed at "
        f"{AGENDAS_URL}, for the room and address."
    ),
    "TBD": (
        "The meeting place changes from meeting to meeting. Check the meeting "
        "agenda, linked here once posted or listed at "
        f"{AGENDAS_URL}, for the location."
    ),
}


AGENDA_HEADING_RE = re.compile(r"notice.*agenda|agenda.*notice", re.I)
STREET_LINE_RE = re.compile(r"^\d{2,5}\s+[A-Za-z]")
DATE_OR_TIME_RE = re.compile(
    r"\b\d{1,2}(?::\d{2})?\s*(?:a\.?m|p\.?m)\b|\b(?:19|20)\d{2}\b", re.I
)
NO_VENUE_RE = re.compile(
    r"introduction|report, discuss|time\s+item|will hold this meeting|https?://",
    re.I,
)


class TulsaCitySourceError(Exception):
    """Raised at close when a source request failed, a source returned nothing
    usable, or rows could not be parsed."""


class TulsaCityMixinMeta(type):
    """
    Metaclass that enforces the implementation of required static
    variables in child classes that inherit from TulsaCityMixin.
    """

    def __init__(cls, name, bases, dct):
        required_static_vars = ["agency", "name", "board_id", "location"]
        missing_vars = [var for var in required_static_vars if var not in dct]

        if missing_vars:
            missing_vars_str = ", ".join(missing_vars)
            raise NotImplementedError(
                f"{name} must define the following static variable(s): "
                f"{missing_vars_str}."
            )

        super().__init__(name, bases, dct)


class TulsaCityMixin(CityScrapersSpider, metaclass=TulsaCityMixinMeta):
    """
    This class is designed to be used as a mixin for Tulsa city website.
    Agencies are identified by a board ID and a sub-committee ID.

    To use this mixin, create a child spider class that inherits from TulsaCityMixin
    and define the required static variables: agency, name, board_id, and location.
    """

    # Common words to exclude when matching agency names to meeting titles.
    # These words are too generic to be meaningful for matching purposes.
    STOP_WORDS = {
        "of",
        "the",
        "for",
        "in",
        "at",
        "to",
        "a",
        "an",
        "and",
        "or",
        "city",
        "tulsa",
        "area",
        "greater",
        "commission",
        "committee",
        "board",
        "authority",
        "trust",
        "affairs",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Precompute agency keywords once, leaving out abbreviations like "(BOA)"
        agency = re.sub(r"\([^)]*\)", " ", self.agency)
        self.agency_keywords = (
            set(agency.replace("-", " ").lower().split()) - self.STOP_WORDS
        )
        self._failed_requests = 0
        self._api_rows_parsed = 0
        self._api_parse_failed = False
        self._upcoming_table_found = None
        self._upcoming_rows_parsed = 0
        self._row_errors = 0
        self._meetings_parsed = 0

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        crawler.signals.connect(spider._on_spider_closed, signal=signals.spider_closed)
        return spider

    def _now(self):
        """Current time in the spider's timezone, naive like the parsed starts."""
        return datetime.now(ZoneInfo(self.timezone)).replace(tzinfo=None)

    def _is_agency_match(self, title):
        """
        The secondary URL used for scraping upcoming agency meetings
        provides a list of all meetings for different agencies combined
        into one. This function determines if a meeting title matches with
        the correct agency by comparing meaningful keywords.

        Special handling for Tulsa City Council matches since the upcoming
        meetings page provides this specific agency's meetings with these
        titles: "Regular Council Meeting" or "Council Meeting Special".
        """
        row_title = set(title.replace("-", " ").lower().split())

        # Special case for Tulsa City Council
        if self.name == "tulok_city_council":
            s1 = {"regular", "council", "meeting"}
            s2 = {"council", "meeting", "special"}
            return row_title.issubset(s1) or row_title.issubset(s2)

        row_keywords = row_title - self.STOP_WORDS

        title_match = row_keywords.intersection(self.agency_keywords)

        # Need at least 2 meaningful keyword matches
        min_matches = min(2, len(self.agency_keywords))
        return len(title_match) >= min_matches

    custom_settings = {
        "ROBOTSTXT_OBEY": False,
    }

    name = None
    agency = None
    board_id = None
    location = None
    # Optional: read the venue from agenda PDFs of meetings up to this many days old
    agenda_location_days = None

    # Optional: location for meetings whose type isn't "Regular"
    non_regular_location = None
    # Optional: sub-boards whose rows at a main-board row's date and time are the
    # same meeting, e.g. ["Board of Commissioners"]
    same_meeting_sub_boards = ()
    # Optional: the only sub-boards to keep, by the name after "<main board> - "
    sub_boards = None
    time_notes = None

    # Optional - most boards use "0" for main committee
    sub_committee_id = "0"

    timezone = "America/Chicago"
    base_url = "https://www.cityoftulsa.org"
    api_url = "https://www.cityoftulsa.org/umbraco/surface/AgendasByBoard/GetAgendasByBoard/"  # noqa
    upcoming_url = "https://tulsa-ok.granicus.com/ViewPublisher.php?view_id=4"

    def start_requests(self):
        """
        This spider mixin uses a POST request to fetch meeting
        data from the Tulsa meeting API using a board ID which
        is specified in each child spider class. This spider also
        fetches upcoming meetings from a separate URL.
        """
        yield FormRequest(
            url=self.api_url,
            formdata={
                "boardID": str(self.board_id),
                "subCommitteeID": str(self.sub_committee_id),
            },
            callback=self.parse_upcoming,
            errback=self._handle_error,
            meta={"api_data": None},
        )

    def parse_upcoming(self, response):
        api_data = self.filter_meetings_data(response)

        yield scrapy.Request(
            self.upcoming_url,
            callback=self.parse,
            errback=self._handle_upcoming_error,
            meta={"api_data": api_data},
        )

    def _handle_upcoming_error(self, failure):
        """Granicus only adds upcoming meetings, so when it fails the city API
        meetings are still published. The failure is reported at close."""
        self._handle_error(failure)
        yield from self._parse_meetings(failure.request.meta.get("api_data") or [], [])

    def _handle_error(self, failure):
        """A failed request means missing meetings. It is counted and reported
        once when the spider closes."""
        self._failed_requests += 1
        self.logger.warning("Request failed: %r", failure.value)

    def _on_spider_closed(self, spider, reason):
        """Report one error per run if a source failed or returned nothing
        usable, so a broken run doesn't finish as a quiet success."""
        problems = []
        if self._failed_requests:
            problems.append(f"{self._failed_requests} failed request(s)")
        if self._api_parse_failed:
            problems.append("meeting agendas API response could not be parsed")
        if self._row_errors:
            problems.append(f"{self._row_errors} row(s) could not be parsed")
        if reason == "finished":
            if self._api_rows_parsed == 0:
                problems.append("0 meeting agendas API rows parsed")
            if self._upcoming_table_found is False:
                problems.append("Granicus upcoming meetings table not found")
        if not problems:
            return
        self._report_error(
            TulsaCitySourceError(
                f"{self.name} ({self.agency}): {'; '.join(problems)} "
                f"(finish_reason={reason}, meetings={self._meetings_parsed})"
            )
        )

    def _report_error(self, exc):
        """Report an error outside a callback the way Scrapy reports callback
        errors: ERROR log, spider_exceptions stat, and the spider_error signal
        that scrapy_sentry_errors forwards to Sentry."""
        self.logger.error(str(exc))
        self.crawler.stats.inc_value(
            f"spider_exceptions/{exc.__class__.__name__}", spider=self
        )
        self.crawler.signals.send_catch_log(
            signal=signals.spider_error,
            failure=Failure(exc),
            response=None,
            spider=self,
        )

    def parse(self, response):
        city_api_meetings = response.meta.get("api_data") or []
        granicus_meetings = self._get_upcoming_meetings(
            response, self._api_board_name(city_api_meetings)
        )

        yield from self._parse_meetings(city_api_meetings, granicus_meetings)

    def _parse_meetings(self, city_api_meetings, granicus_meetings):
        meetings_data = self.filter_duplicates(city_api_meetings, granicus_meetings)

        for meeting_data in meetings_data:
            if "Annual" in (meeting_data.get("Meeting_Type") or ""):
                continue
            try:
                meeting = self._parse_meeting(meeting_data)
            except Exception:
                self._row_errors += 1
                self.logger.exception(f"Failed to parse meeting: {meeting_data}")
                continue

            if not meeting:
                continue
            agenda_ids = list(
                filter(
                    None,
                    meeting_data.get("Agenda_IDs") or [meeting_data.get("Agenda_ID")],
                )
            )
            if self._needs_agenda_location(meeting) and agenda_ids:
                yield self._agenda_location_request(meeting, agenda_ids)
            else:
                self._meetings_parsed += 1
                yield meeting

    def _needs_agenda_location(self, meeting):
        if not self.agenda_location_days or meeting["status"] == CANCELLED:
            return False
        cutoff = self._now() - timedelta(days=self.agenda_location_days)
        return meeting["start"] >= cutoff

    def _agenda_url(self, agenda_id):
        return (
            f"{self.base_url}/apps/COTDisplayDocument/"
            f"?DocumentType=Agenda&DocumentIdentifiers={agenda_id}"
        )

    def _agenda_location_request(self, meeting, agenda_ids):
        """Request the meeting's documents newest first until one names the
        venue. The meeting is yielded from the callback or the errback."""
        return scrapy.Request(
            self._agenda_url(agenda_ids[0]),
            callback=self._parse_agenda_location,
            errback=self._handle_agenda_error,
            cb_kwargs={"meeting": meeting, "agenda_ids": agenda_ids},
        )

    def _parse_agenda_location(self, response, meeting, agenda_ids):
        location = None
        try:
            location = self._parse_agenda_venue(self._pdf_text(response.body))
        except Exception as e:
            self.logger.warning(f"Could not read agenda {response.url}: {e!r}")
        if location:
            meeting["location"] = location
            meeting["description"] = self._parse_description(location)
        elif len(agenda_ids) > 1:
            yield self._agenda_location_request(meeting, agenda_ids[1:])
            return
        else:
            self.logger.warning(
                f"No venue found in the agendas of {meeting['id']}; "
                f"keeping location {meeting['location']['name']!r}"
            )
        self._meetings_parsed += 1
        yield meeting

    def _handle_agenda_error(self, failure):
        """A failed agenda download only costs the venue: keep the default
        location and publish the meeting. Not reported as an error."""
        meeting = failure.request.cb_kwargs["meeting"]
        self.logger.warning(
            f"Agenda request failed for {meeting['id']}: {failure.value!r}; "
            f"keeping location {meeting['location']['name']!r}"
        )
        self._meetings_parsed += 1
        yield meeting

    def _pdf_text(self, body):
        """Text of the first two pages of a PDF."""
        reader = PdfReader(io.BytesIO(body))
        return "\n".join(page.extract_text() or "" for page in reader.pages[:2])

    def _parse_agenda_venue(self, text):
        """
        The venue and address under an agenda heading, e.g.:

            Notice and Agenda of Regular Meeting
            Tulsa Parks and Recreation Board
            January 6, 2026, at 9:00 AM
            Helmerich Center for American Research
            1400 N Gilcrease Museum Road | Tulsa, Oklahoma 74127

        Returns None when the text has no agenda heading followed by a venue
        and a street address within a few lines.
        """
        lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
        lines = [line for line in lines if line]
        for i, line in enumerate(lines):
            if not AGENDA_HEADING_RE.search(line):
                continue
            block = lines[i + 1 : i + 8]
            for j, candidate in enumerate(block):
                if NO_VENUE_RE.search(candidate):
                    return None
                if j == 0 or not STREET_LINE_RE.match(candidate):
                    continue
                venue = block[j - 1]
                if DATE_OR_TIME_RE.search(venue) or re.search(r"board", venue, re.I):
                    return None
                return {
                    "name": venue.strip(" .,"),
                    "address": self._clean_agenda_address(candidate),
                }
        return None

    def _clean_agenda_address(self, address):
        address = ", ".join(part.strip() for part in address.split("|"))
        address = re.sub(r"\s+\S*[^\w\s.,#'’-]\S*$", "", address)
        address = address.strip(" .,")
        if not re.search(r"tulsa", address, re.I):
            address += ", Tulsa, OK"
        return address

    def _api_board_name(self, city_api_meetings):
        """The board's name as the city API writes it (e.g. "Board of Adjustment
        (BOA)"), so a meeting found on Granicus gets the same title, and the same
        id, as when the API lists it later. When the API also lists sub-boards
        (e.g. "... (THA) - Board of Commissioners"), the main board's name, which
        the others start with, is used over the most common one."""
        names = Counter(
            (m.get("Board_Name") or "").strip()
            for m in city_api_meetings
            if (m.get("Board_Name") or "").strip()
        )
        if not names:
            return self.agency
        for name in sorted(names, key=len):
            if all(other.startswith(name) for other in names):
                return name
        return names.most_common(1)[0][0]

    def filter_duplicates(self, city_api_meetings, granicus_meetings):
        """
        This function combines meeting data from the Tulsa city API
        and the Granicus upcoming meetings page, removing duplicates.
        When a meeting appears in both sources, the City API data is
        preferred (for now) since it may contain additional information
        such as agenda links.
        """

        city_meetings_by_date = {}
        for meeting in city_api_meetings:
            try:
                meeting_date = self._parse_start(meeting)
            except ValueError:
                self.logger.warning(f"Unparseable meeting date: {meeting}")
                meeting_date = None
            if meeting_date is not None:
                city_meetings_by_date[meeting_date] = meeting

        filtered_meetings = list(city_api_meetings)

        for g_meeting in granicus_meetings:
            g_date = g_meeting.get("Meeting_Date_Time")
            if g_date is None or g_date not in city_meetings_by_date:
                filtered_meetings.append(g_meeting)

        return filtered_meetings

    def _visible_text(self, node):
        """Text of a node without screen-reader-only labels, whitespace collapsed."""
        if node is None:
            return ""
        text = " ".join(node.xpath(VISIBLE_TEXT_XPATH).getall())
        return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()

    def _get_upcoming_meetings(self, response, board_name=None):
        upcoming_table = response.css('table.listingTable[summary*="Upcoming"]')
        self._upcoming_table_found = bool(upcoming_table)
        meeting_rows = upcoming_table.css("tbody tr.listingRow")
        self._upcoming_rows_parsed += len(meeting_rows)
        upcoming_meetings = []

        for row in meeting_rows:
            title = self._visible_text(row.css('td.listItem[headers="Name"]'))
            if not title:
                continue

            if not self._is_agency_match(title):
                continue

            meeting_data = self._extract_upcoming_meeting_data(
                row, title, response, board_name
            )
            if meeting_data.get("Meeting_Date_Time"):
                upcoming_meetings.append(meeting_data)

        return upcoming_meetings

    def _extract_upcoming_meeting_data(self, row, title, response, board_name=None):
        meeting_data = {}

        agenda_link = row.css(
            'td.listItem[headers="AgendaLink"] a[href*="AgendaViewer"]::attr(href)'
        ).get()
        if agenda_link:
            meeting_data["Agenda_Link"] = response.urljoin(agenda_link)

        video_link = self._extract_video_link(row, response)
        if video_link:
            meeting_data["Video_Link"] = video_link

        meeting_data["Meeting_Date_Time"] = self._parse_upcoming_meeting_date(row)
        meeting_data["Meeting_Type"] = (
            "Special" if "special" in title.lower() else "Regular"
        )
        meeting_data["Board_Name"] = board_name or self.agency

        return meeting_data

    def _parse_upcoming_meeting_date(self, row):
        # This can contain either plain text date or "In Progress" with embedded link
        date_text = self._visible_text(row.css('td.listItem[headers="Date"]'))

        if not date_text or "in progress" in date_text.lower():
            return None

        match = GRANICUS_DATE_RE.search(date_text)
        try:
            if not match:
                raise ValueError("no date found")
            return datetime.strptime(" ".join(match.groups()), "%B %d %Y %I:%M %p")
        except ValueError as e:
            self._row_errors += 1
            self.logger.error(
                f"Failed to parse upcoming meeting date {date_text!r}: {e}"
            )
            return None

    def _extract_video_link(self, row, response):
        video_onclick = (
            row.css(
                'td.listItem[headers="ViewEventLink"] a[onclick*="MediaPlayer"]::attr(onclick)'  # noqa
            ).get()
            or row.css(
                'td.listItem[headers="Date"] a[onclick*="MediaPlayer"]::attr(onclick)'
            ).get()
        )

        if video_onclick:
            match = re.search(r'window\.open\(\s*[\'"]([^\'"]+)[\'"]', video_onclick)
            if match:
                return response.urljoin(match.group(1))

        return None

    def filter_meetings_data(self, response):
        """
        Parse the city API response into one entry per meeting. The API has
        one row per document (notice, agenda, cancellation notice...), so rows
        are grouped by board, date and time whatever their meeting type. The
        newest document (highest Agenda_ID) gives the type, and every document
        is kept as a link.
        """
        try:
            data = response.json()
            if not isinstance(data, list):
                raise ValueError(f"expected a list, got {type(data).__name__}")
        except Exception as e:
            self._api_parse_failed = True
            self.logger.error(f"Failed to parse meeting agendas API response: {e}")
            return []

        self._api_rows_parsed += len(data)
        data = self._filter_sub_boards(data)
        data = self._fix_meeting_times(data)
        data = self._merge_same_meeting_sub_boards(data)

        groups = {}
        for meeting_data in data:
            groups.setdefault(self._meeting_key(meeting_data), []).append(meeting_data)

        meetings = []
        for rows in groups.values():
            rows = sorted(rows, key=lambda m: m.get("Agenda_ID") or 0, reverse=True)
            meeting = dict(rows[0])
            meeting["Agenda_IDs"] = [m["Agenda_ID"] for m in rows if m.get("Agenda_ID")]
            meetings.append(meeting)
        return meetings

    def _filter_sub_boards(self, data):
        """Keep the main board's rows and those of the sub-boards in sub_boards,
        when it is set (e.g. to leave out a board's subsidiary LLCs)."""
        if self.sub_boards is None:
            return data
        main = self._api_board_name(data)
        keep = {main} | {f"{main} - {sub}" for sub in self.sub_boards}
        return [m for m in data if (m.get("Board_Name") or "").strip() in keep]

    def _merge_same_meeting_sub_boards(self, data):
        """Rows of a sub-board in same_meeting_sub_boards that share their date
        and time with a main-board row are the same meeting (e.g. the main board
        posts the notice and the sub-board the agenda), so they take the main
        board's name. Sub-board rows on their own keep theirs."""
        if not self.same_meeting_sub_boards:
            return data
        main = self._api_board_name(data)
        subs = {f"{main} - {sub}" for sub in self.same_meeting_sub_boards}
        main_slots = {
            self._meeting_key(m)[1:]
            for m in data
            if (m.get("Board_Name") or "").strip() == main
        }
        return [
            (
                {**m, "Board_Name": main}
                if (m.get("Board_Name") or "").strip() in subs
                and self._meeting_key(m)[1:] in main_slots
                else m
            )
            for m in data
        ]

    def _meeting_key(self, item):
        return (
            (item.get("Board_Name") or "").strip(),
            (item.get("Meeting_Date") or "").strip(),
            (item.get("Meeting_Time") or "").strip(),
        )

    def _parse_time(self, time_str):
        try:
            return datetime.strptime(time_str.strip(), "%I:%M%p").time()
        except (AttributeError, ValueError):
            return None

    def _is_plausible_time(self, t):
        return EARLIEST_MEETING_TIME <= t <= LATEST_MEETING_TIME

    def _fix_meeting_times(self, data):
        """
        Correct AM/PM typos. A row whose time is before 7:00 AM or after 8:00 PM
        takes the time of the same board's other rows that day when there is one
        (e.g. an agenda filed at "11:00PM" next to the notice at "6:00PM"), and
        otherwise has AM and PM swapped (e.g. "8:30PM" for an 8:30 AM meeting).
        """
        same_day_times = {}
        for item in data:
            t = self._parse_time(item.get("Meeting_Time"))
            if t and self._is_plausible_time(t):
                board, date, _ = self._meeting_key(item)
                same_day_times.setdefault((board, date), set()).add(t)

        fixed = []
        for item in data:
            time_str = (item.get("Meeting_Time") or "").strip()
            t = self._parse_time(time_str)
            if not t or self._is_plausible_time(t):
                fixed.append(item)
                continue
            board, date, _ = self._meeting_key(item)
            candidates = same_day_times.get((board, date), set())
            swapped = t.replace(hour=(t.hour + 12) % 24)
            if swapped not in candidates and len(candidates) == 1:
                new_time = next(iter(candidates))
            else:
                new_time = swapped
            new_time_str = new_time.strftime("%I:%M%p").lstrip("0")
            self.logger.info(
                f"Corrected meeting time {time_str} to {new_time_str} for "
                f"{board} on {date} (Agenda_ID {item.get('Agenda_ID')})"
            )
            fixed.append({**item, "Meeting_Time": new_time_str})
        return fixed

    def _parse_meeting(self, item):
        title = self._parse_title(item)
        start = self._parse_start(item)
        location = self._parse_location(item)
        if start is None:
            self._row_errors += 1
            self.logger.error(f"Meeting has no start date: {item}")
            return None

        meeting = Meeting(
            title=title,
            description=self._parse_description(location),
            classification=self._parse_classification(title),
            start=start,
            end=None,
            all_day=False,
            time_notes=self.time_notes or "",
            location=location,
            links=self._parse_links(item),
            source=f"{self.base_url}/government/meeting-agendas/",
        )

        meeting["status"] = self._get_status(meeting, text=item.get("Meeting_Type", ""))
        meeting["id"] = self._get_id(meeting)

        return meeting

    def _parse_title(self, item):
        board_name = (item.get("Board_Name") or "").strip()
        meeting_type = (item.get("Meeting_Type") or "").strip()

        if meeting_type and meeting_type.lower() not in [
            "regular",
            "canceled",
            "cancelled",
            "reschedule",
        ]:
            return f"{board_name} - {meeting_type}"
        return board_name or self.agency

    def _parse_start(self, item):
        if item.get("Meeting_Date_Time"):
            return item.get("Meeting_Date_Time")

        date_str = item.get("Meeting_Date", "")
        time_str = item.get("Meeting_Time", "")

        if not date_str:
            return None

        # Parse date (format: MM/DD/YYYY)
        date_obj = datetime.strptime(date_str.strip(), "%m/%d/%Y")

        # Parse time if available (format: H:MMAM/PM)
        if time_str:
            try:
                time_obj = datetime.strptime(time_str.strip(), "%I:%M%p")
                return date_obj.replace(hour=time_obj.hour, minute=time_obj.minute)
            except ValueError:
                pass

        return date_obj

    def _parse_location(self, item):
        meeting_type = (item.get("Meeting_Type") or "").strip().lower()
        if self.non_regular_location and meeting_type != "regular":
            return self.non_regular_location
        return self.location

    def _parse_description(self, location):
        """A note on where to confirm the meeting place, when the location
        doesn't give the room or the venue."""
        if location in (CITY_HALL_LOCATION, TBD_LOCATION):
            return LOCATION_NOTES[location["name"]]
        return ""

    def _parse_classification(self, title):
        if not title:
            return NOT_CLASSIFIED

        sub_agencies = [sub_agency.strip().lower() for sub_agency in title.split("-")]

        for part in sub_agencies[1:2] + sub_agencies[0:1]:
            for classification in CLASSIFICATIONS:
                if classification.lower() in part:
                    return classification

        return NOT_CLASSIFIED

    def _parse_links(self, item):
        """The newest document is the "Agenda" link and the meeting's other
        documents, newest first, are "Attachment 1", "Attachment 2"... The API
        doesn't say which document is the agenda and which is a notice; the
        city's own page links them all as agendas."""
        links = []
        agenda_ids = item.get("Agenda_IDs") or [item.get("Agenda_ID")]
        for n, agenda_id in enumerate(filter(None, agenda_ids)):
            links.append(
                {
                    "href": (
                        f"{self.base_url}/apps/COTDisplayDocument/"
                        f"?DocumentType=Agenda&DocumentIdentifiers={agenda_id}"
                    ),
                    "title": f"Attachment {n}" if n else "Agenda",
                }
            )

        if item.get("Agenda_Link"):
            links.append(
                {
                    "href": item.get("Agenda_Link"),
                    "title": "Agenda",
                }
            )

        if item.get("Video_Link"):
            links.append(
                {
                    "href": item.get("Video_Link"),
                    "title": "Video",
                }
            )

        return links

    def _get_status(self, item, text=""):
        """Status from the meeting type, with the past/upcoming cutoff in the
        spider's timezone (the core compares against the server's clock).

        A "Reschedule" row is the meeting at its new date and time (e.g. "Tulsa
        Stadium Trust - Rescheduled Regular Meeting Agenda"), not a cancellation.
        """
        text_lower = (text or "").lower()
        if text_lower.startswith("reschedule"):
            text = ""
        if any(word in text_lower for word in ["cancel", "postpone"]):
            return CANCELLED
        if super()._get_status(item, text=text) == CANCELLED:
            return CANCELLED
        if item["start"] < self._now():
            return PASSED
        return TENTATIVE
