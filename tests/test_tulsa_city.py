import json
import logging
import re
from datetime import datetime
from os.path import dirname, join
from unittest.mock import MagicMock

import pytest
from city_scrapers_core.constants import (
    CANCELLED,
    COMMISSION,
    COMMITTEE,
    PASSED,
    TENTATIVE,
)
from city_scrapers_core.utils import file_response
from freezegun import freeze_time
from scrapy import Request, signals
from scrapy.http import HtmlResponse, TextResponse
from twisted.python.failure import Failure

from city_scrapers.mixins.tulsa_city import TulsaCitySourceError
from city_scrapers.spiders import tulsa_city

TulokBoaSpider = tulsa_city.TulokBoaSpider
TulokHousingAuthoritySpider = tulsa_city.TulokHousingAuthoritySpider

API_URL = TulokBoaSpider.api_url
UPCOMING_URL = TulokBoaSpider.upcoming_url
BOA = "Board of Adjustment (BOA)"


def api_row(agenda_id, date, time, meeting_type="Regular", board=BOA):
    return {
        "Agenda_ID": agenda_id,
        "Meeting_Date": date,
        "Meeting_Time": time,
        "Meeting_Type": meeting_type,
        "Board_Name": board,
    }


def api_response(rows):
    return TextResponse(url=API_URL, body=json.dumps(rows), encoding="utf-8")


def fixture_path(name):
    return join(dirname(__file__), "files", name)


def parse_fixtures(spider_cls, api_file):
    """Saved city API response and Granicus page (January 2026 markup) through
    the spider's own path: API rows grouped first, then parse."""
    spider = spider_cls()
    with open(fixture_path(api_file), "rb") as f:
        api = TextResponse(url=API_URL, body=f.read(), encoding="utf-8")
    response = file_response(
        fixture_path("tulsa_city_upcoming_meetings.html"), url=UPCOMING_URL
    )
    with freeze_time("2026-01-09"):
        response.request = Request(
            url=UPCOMING_URL, meta={"api_data": spider.filter_meetings_data(api)}
        )
        return list(spider.parse(response))


@pytest.fixture(scope="module")
def audit_items():
    return parse_fixtures(
        tulsa_city.TulokAuditCommitteeSpider, "tulok_audit_committee.json"
    )


@pytest.fixture(scope="module")
def asian_items():
    return parse_fixtures(
        tulsa_city.TulokAsianAffairsSpider, "tulok_asian_affairs.json"
    )


def test_audit_committee_fixture(audit_items):
    assert len(audit_items) == 131
    assert len({i["id"] for i in audit_items}) == 131
    first = audit_items[0]
    assert first["title"] == "Audit Committee of the City of Tulsa (AUDIT)"
    assert first["classification"] == COMMITTEE
    assert first["start"] == datetime(2025, 11, 20, 11, 30)
    assert first["end"] is None
    assert first["all_day"] is False
    assert first["time_notes"] == ""
    assert first["id"] == (
        "tulok_audit_committee/202511201130/x/audit_committee_of_the_city_of_tulsa_audit_"  # noqa
    )
    assert first["source"] == "https://www.cityoftulsa.org/government/meeting-agendas/"
    assert [link["href"][-5:] for link in first["links"]] == ["31483", "31465"]


def test_asian_affairs_fixture(asian_items):
    assert len(asian_items) == 31
    assert len({i["id"] for i in asian_items}) == 31
    first = asian_items[0]
    assert first["title"] == "Asian Affairs Commission (AAC)"
    assert first["classification"] == COMMISSION
    assert first["start"] == datetime(2026, 1, 8, 12, 0)
    assert first["id"] == (
        "tulok_asian_affairs/202601081200/x/asian_affairs_commission_aac_"
    )
    assert [link["href"][-5:] for link in first["links"]] == ["31648"]


def test_granicus_meeting_in_older_markup(asian_items):
    granicus = [i for i in asian_items if not i["links"]]
    assert [(i["title"], i["start"], i["status"]) for i in granicus] == [
        ("Asian Affairs Commission (AAC)", datetime(2026, 2, 3, 12, 0), TENTATIVE)
    ]


UPCOMING_ROW = """
<tr class="listingRow">
  <td class="listItem" headers="Name" scope="row"><span class="visuallyHidden">Meeting, </span>{name}</td>
  <td class="listItem" headers="Date">
    <span class="visuallyHidden">Date, </span>
    {date}
  </td>
  <td class="listItem" id="AgendaLink not Available"></td>
  <td class="listItem" id="Event Link not available"></td>
</tr>"""  # noqa

IN_PROGRESS_ROW = """
<tr class="listingRow">
  <td class="listItem" headers="Name" scope="row"><span class="visuallyHidden">Meeting, </span>Board of Adjustment</td>
  <td class="listItem" headers="Date">
    <a href="javascript:void(0);" onclick="window.open('//tulsa-ok.granicus.com/MediaPlayer.php?view_id=4&event_id=1','player')" aria-label="Date, In Progress">In
      Progress</a>
  </td>
</tr>"""  # noqa


def upcoming_response(rows, api_data=None):
    html = (
        '<table class="listingTable" summary="Upcoming and In Progress Events">'
        "<tbody>" + "".join(rows) + "</tbody></table>"
    )
    response = HtmlResponse(url=UPCOMING_URL, body=html, encoding="utf-8")
    response.request = Request(url=UPCOMING_URL, meta={"api_data": api_data or []})
    return response


def boa_row(date):
    return UPCOMING_ROW.format(name="Board of Adjustment", date=date)


def test_granicus_date_with_hidden_label_and_nbsp():
    spider = TulokBoaSpider()
    response = upcoming_response(
        [
            boa_row("January&nbsp;12,&nbsp;2027 - 1:00&nbsp;PM"),
            boa_row("January&nbsp; 5,&nbsp;2027\n - \n 12:00&nbsp;PM"),
        ]
    )
    meetings = spider._get_upcoming_meetings(response, BOA)
    assert [m["Meeting_Date_Time"] for m in meetings] == [
        datetime(2027, 1, 12, 13, 0),
        datetime(2027, 1, 5, 12, 0),
    ]
    assert spider._row_errors == 0


def test_granicus_meeting_titled_like_the_api():
    """A Granicus meeting keeps its id when the city API lists it later."""
    spider = TulokBoaSpider()
    response = upcoming_response(
        [boa_row("January 12, 2027 - 1:00 PM")],
        api_data=[api_row(1, "12/14/2026", "1:00PM")],
    )
    with freeze_time("2026-12-17"):
        items = list(spider.parse(response))
    assert [i["title"] for i in items] == [BOA, BOA]
    assert items[1]["id"] == "tulok_boa/202701121300/x/board_of_adjustment_boa_"
    assert items[1]["status"] == TENTATIVE


@pytest.mark.parametrize("config", tulsa_city.spider_configs, ids=lambda c: c["name"])
def test_granicus_name_without_abbreviation_matches_agency(config):
    spider = getattr(tulsa_city, config["class_name"])()
    granicus_name = re.sub(r"\s*\([^)]*\)", "", config["agency"])
    assert spider._is_agency_match(granicus_name)


def test_unparseable_api_date_does_not_drop_the_response():
    spider = TulokBoaSpider()
    rows = [api_row(1, "12/14/2026", "1:00PM"), api_row(2, "14/12/2026", "1:00PM")]
    with freeze_time("2026-12-01"):
        items = list(spider._parse_meetings(rows, []))
    assert [item["start"] for item in items] == [datetime(2026, 12, 14, 13, 0)]
    assert spider._row_errors == 1


def test_in_progress_row_skipped_without_error():
    spider = TulokBoaSpider()
    assert spider._get_upcoming_meetings(upcoming_response([IN_PROGRESS_ROW])) == []
    assert spider._row_errors == 0


def test_unparseable_granicus_date_does_not_stop_the_spider():
    """Regression: an unparseable date gave start=None and a TypeError in
    _get_status that dropped every meeting after it."""
    spider = TulokBoaSpider()
    response = upcoming_response(
        [boa_row("Sometime soon"), boa_row("January 12, 2027 - 1:00 PM")],
        api_data=[api_row(1, "12/14/2026", "1:00PM")],
    )
    with freeze_time("2026-12-17"):
        items = list(spider.parse(response))
    assert [i["start"] for i in items] == [
        datetime(2026, 12, 14, 13, 0),
        datetime(2027, 1, 12, 13, 0),
    ]
    assert spider._row_errors == 1


@pytest.mark.parametrize(
    "utc_now,expected",
    [
        ("2026-12-17 20:00:00", TENTATIVE),
        ("2026-12-17 21:30:00", PASSED),
    ],
)
def test_status_uses_spider_timezone(utc_now, expected):
    """At 20:00 UTC it is 2:00 PM in Tulsa, before a 3:00 PM meeting."""
    spider = TulokBoaSpider()
    with freeze_time(utc_now):
        meeting = spider._parse_meeting(api_row(1, "12/17/2026", "3:00PM"))
    assert meeting["status"] == expected


@pytest.mark.parametrize(
    "meeting_type,status,title",
    [
        ("Regular", TENTATIVE, BOA),
        ("Special", TENTATIVE, f"{BOA} - Special"),
        ("Canceled", CANCELLED, BOA),
        ("Reschedule", TENTATIVE, BOA),
    ],
)
def test_status_and_title_by_meeting_type(meeting_type, status, title):
    spider = TulokBoaSpider()
    with freeze_time("2026-12-01"):
        meeting = spider._parse_meeting(
            api_row(1, "12/17/2026", "3:00PM", meeting_type)
        )
    assert meeting["status"] == status
    assert meeting["title"] == title


def test_api_rows_grouped_by_board_date_and_time():
    spider = TulokHousingAuthoritySpider()
    spider.sub_boards = None
    tha = "Housing Authority of the City of Tulsa (THA)"
    rows = [
        api_row(10, "10/08/2026", "11:30AM", board=f"{tha} - AHPS"),
        api_row(11, "10/08/2026", "11:30AM", board=f"{tha} - Mohawk Manor"),
        api_row(12, "10/08/2026", "10:30AM", board=tha),
        api_row(14, "10/08/2026", "11:30AM", "Canceled", board=f"{tha} - AHPS"),
    ]
    meetings = spider.filter_meetings_data(api_response(rows))
    assert [
        (m["Board_Name"], m["Meeting_Type"], m["Agenda_IDs"]) for m in meetings
    ] == [
        (f"{tha} - AHPS", "Canceled", [14, 10]),
        (f"{tha} - Mohawk Manor", "Regular", [11]),
        (tha, "Regular", [12]),
    ]
    with freeze_time("2026-10-01"):
        ahps = spider._parse_meeting(meetings[0])
    assert ahps["status"] == CANCELLED
    assert [link["href"][-2:] for link in ahps["links"]] == ["14", "10"]
    assert spider._api_rows_parsed == 4


THA = "Housing Authority of the City of Tulsa (THA)"
THA_BOC = f"{THA} - Board of Commissioners"


def test_board_of_commissioners_agenda_and_main_board_notice_are_one_meeting():
    spider = TulokHousingAuthoritySpider()
    rows = [
        api_row(32993, "12/10/2026", "10:30AM", board=THA),
        api_row(33077, "12/10/2026", "10:30AM", board=THA_BOC),
        api_row(33094, "12/14/2026", "4:00PM", board=THA_BOC),
    ]
    meetings = spider.filter_meetings_data(api_response(rows))
    assert [(m["Board_Name"], m["Agenda_IDs"]) for m in meetings] == [
        (THA, [33077, 32993]),
        (THA_BOC, [33094]),
    ]
    with freeze_time("2026-12-01"):
        item = spider._parse_meeting(meetings[0])
    assert item["title"] == THA
    assert [link["title"] for link in item["links"]] == ["Agenda", "Attachment 1"]


def test_only_main_board_and_listed_sub_boards_kept():
    spider = TulokHousingAuthoritySpider()
    rows = [
        api_row(1, "04/13/2023", "10:30AM", board=THA_BOC),
        api_row(
            2,
            "04/13/2023",
            "11:30AM",
            board=f"{THA} - Affordable Housing Property Solutions, Inc.",
        ),
        api_row(
            3, "04/13/2023", "12:00PM", board=f"{THA} - Tulsa Housing Endeavors I, LP "
        ),
        api_row(4, "05/11/2023", "10:30AM", board=THA),
        api_row(5, "05/11/2023", "9:00AM", board=f"{THA_BOC} Study Session"),
    ]
    meetings = spider.filter_meetings_data(api_response(rows))
    assert sorted(m["Agenda_ID"] for m in meetings) == [1, 4, 5]


def test_api_board_name_prefers_main_board_over_most_common():
    rows = [api_row(i, "01/01/2026", "10:30AM", board=THA_BOC) for i in range(3)]
    rows += [api_row(9, "02/01/2026", "10:30AM", board=THA)]
    assert TulokHousingAuthoritySpider()._api_board_name(rows) == THA


def test_api_response_not_json_is_flagged():
    spider = TulokBoaSpider()
    response = TextResponse(url=API_URL, body=b"<html>Error</html>")
    assert spider.filter_meetings_data(response) == []
    assert spider._api_parse_failed


def reported_errors(spider):
    """The exceptions the spider sent through Scrapy's spider_error signal,
    which scrapy_sentry_errors forwards to Sentry in production."""
    return [
        c.kwargs["failure"].value
        for c in spider.crawler.signals.send_catch_log.call_args_list
        if c.kwargs.get("signal") is signals.spider_error
    ]


def closed_spider(reason="finished", **counts):
    """A spider with a mock crawler, closed after a run with these counts."""
    closed = TulokBoaSpider()
    closed.crawler = MagicMock()
    closed._api_rows_parsed = 400
    closed._upcoming_table_found = True
    for name, value in counts.items():
        setattr(closed, f"_{name}", value)
    closed._on_spider_closed(closed, reason)
    return closed


def test_failed_request_is_counted_and_logged(caplog):
    failing = TulokBoaSpider()
    with caplog.at_level(logging.WARNING):
        failing._handle_error(Failure(Exception("503 Service Unavailable")))
    assert failing._failed_requests == 1
    assert "Request failed" in caplog.text


def test_blocked_run_reports_one_error():
    closed = closed_spider(failed_requests=1, api_rows_parsed=0)
    errors = reported_errors(closed)
    assert len(errors) == 1
    assert isinstance(errors[0], TulsaCitySourceError)
    assert str(errors[0]) == (
        "tulok_boa (Tulsa Board of Adjustment (BOA)): 1 failed request(s); "
        "0 meeting agendas API rows parsed (finish_reason=finished, meetings=0)"
    )
    closed.crawler.stats.inc_value.assert_called_once_with(
        "spider_exceptions/TulsaCitySourceError", spider=closed
    )


@pytest.mark.parametrize(
    "counts,message",
    [
        ({"failed_requests": 2}, "2 failed request(s)"),
        (
            {"api_parse_failed": True},
            "meeting agendas API response could not be parsed",
        ),
        ({"row_errors": 3}, "3 row(s) could not be parsed"),
        ({"upcoming_table_found": False}, "Granicus upcoming meetings table not found"),
    ],
)
def test_each_problem_is_reported(counts, message):
    errors = reported_errors(closed_spider(**counts))
    assert [str(e) for e in errors] == [
        f"tulok_boa (Tulsa Board of Adjustment (BOA)): {message} "
        "(finish_reason=finished, meetings=0)"
    ]


def test_good_run_reports_nothing():
    assert reported_errors(closed_spider()) == []


def test_empty_sources_not_reported_when_run_was_stopped():
    stopped = closed_spider(
        reason="shutdown", api_rows_parsed=0, upcoming_table_found=False
    )
    assert reported_errors(stopped) == []


def test_missing_upcoming_table_is_flagged():
    spider = TulokBoaSpider()
    response = HtmlResponse(url=UPCOMING_URL, body=b"<html></html>")
    assert spider._get_upcoming_meetings(response) == []
    assert spider._upcoming_table_found is False


def test_requests_have_errback():
    spider = TulokBoaSpider()
    start = next(iter(spider.start_requests()))
    assert start.errback == spider._handle_error

    upcoming = next(iter(spider.parse_upcoming(api_response([]))))
    assert upcoming.errback == spider._handle_upcoming_error


def test_api_meetings_published_when_granicus_fails():
    spider = TulokBoaSpider()
    failure = Failure(Exception("503 Service Unavailable"))
    failure.request = Request(
        UPCOMING_URL, meta={"api_data": [api_row(1, "12/14/2026", "1:00PM")]}
    )
    with freeze_time("2026-12-17"):
        items = list(spider._handle_upcoming_error(failure))
    assert [i["start"] for i in items] == [datetime(2026, 12, 14, 13, 0)]
    assert spider._failed_requests == 1
    assert spider._meetings_parsed == 1


@pytest.mark.parametrize(
    "rows,expected",
    [
        (
            [("10:30PM", "Regular"), ("10:30AM", "Regular")],
            [(datetime(2026, 4, 9, 10, 30), [2, 1])],
        ),
        ([("8:30PM", "Regular")], [(datetime(2026, 4, 9, 8, 30), [1])]),
        ([("6:00AM", "Regular")], [(datetime(2026, 4, 9, 18, 0), [1])]),
        (
            [("11:00PM", "Regular"), ("6:00PM", "Regular")],
            [(datetime(2026, 4, 9, 18, 0), [2, 1])],
        ),
        (
            [("7:00AM", "Regular"), ("8:00PM", "Special")],
            [
                (datetime(2026, 4, 9, 7, 0), [1]),
                (datetime(2026, 4, 9, 20, 0), [2]),
            ],
        ),
    ],
)
def test_meeting_time_typos_corrected(rows, expected):
    spider = TulokBoaSpider()
    data = [api_row(n, "04/09/2026", t, mt) for n, (t, mt) in enumerate(rows, 1)]
    meetings = spider.filter_meetings_data(api_response(data))
    assert [(spider._parse_start(m), m["Agenda_IDs"]) for m in meetings] == expected


def test_documents_of_different_types_are_one_meeting():
    """A cancellation notice is filed as "Canceled" next to the "Regular"
    agenda of the same meeting."""
    spider = TulokBoaSpider()
    rows = [
        api_row(1, "11/30/2021", "6:00PM", "Special"),
        api_row(2, "11/30/2021", "6:00PM", "Canceled"),
    ]
    meetings = spider.filter_meetings_data(api_response(rows))
    assert len(meetings) == 1
    with freeze_time("2026-01-01"):
        meeting = spider._parse_meeting(meetings[0])
    assert meeting["status"] == CANCELLED


def test_link_titles():
    spider = TulokBoaSpider()
    rows = [api_row(n, "12/14/2026", "1:00PM") for n in (31, 33, 32)]
    (meeting,) = spider.filter_meetings_data(api_response(rows))
    with freeze_time("2026-12-01"):
        links = spider._parse_meeting(meeting)["links"]
    assert [(link["title"], link["href"][-2:]) for link in links] == [
        ("Agenda", "33"),
        ("Attachment 1", "32"),
        ("Attachment 2", "31"),
    ]


@pytest.mark.parametrize(
    "meeting_type,location_name",
    [
        ("Regular", "Room 411, City Hall at One Technology Center"),
        ("Special", "TBD"),
        ("Canceled", "TBD"),
    ],
)
def test_location_by_meeting_type(meeting_type, location_name):
    spider = tulsa_city.TulokAsianAffairsSpider()
    with freeze_time("2026-12-01"):
        meeting = spider._parse_meeting(
            api_row(1, "12/14/2026", "1:00PM", meeting_type)
        )
    assert meeting["location"]["name"] == location_name


@pytest.mark.parametrize(
    "spider_cls,meeting_type,note_start",
    [
        (tulsa_city.TulokParksRecSpider, "Regular", "The meeting place changes"),
        (
            tulsa_city.TulokWomensSpider,
            "Regular",
            "Meetings are usually held at City Hall",
        ),
        (TulokBoaSpider, "Regular", ""),
    ],
)
def test_location_note_in_description(spider_cls, meeting_type, note_start):
    spider = spider_cls()
    with freeze_time("2026-12-01"):
        meeting = spider._parse_meeting(
            api_row(1, "12/14/2026", "1:00PM", meeting_type)
        )
    assert meeting["description"].startswith(note_start)
    if note_start:
        assert "https://www.cityoftulsa.org/government/meeting-agendas/" in (
            meeting["description"]
        )
    assert meeting["status"] == TENTATIVE


TulokParksRecSpider = tulsa_city.TulokParksRecSpider
PRB = "Parks and Recreation Board (PRB)"

AGENDA_2026 = """*Denotes backup material.
Should you wish to attend and participate in the Board's meeting but require
prior to the meeting so that your needs can be met.
Notice and Agenda of Regular Meeting
Tulsa Parks and Recreation Board
January 6, 2026, at 9:00 AM
Helmerich Center for American Research
1400 N Gilcrease Museum Road | Tulsa, Oklahoma 74127
Introduction and Notice to the Public:"""

AGENDA_2019 = """NOTICE AND AGENDA OF REGULAR MEETING
TULSA PARK AND RECREATION BOARD
January 8, 2019
8:30 a.m.
City Hall, One Technology Center, 10-South
175 E. 2nd Street
Time  Item  Action  Presenter"""

AGENDA_VIRTUAL = """SPECIAL MEETING AGENDA (virtual)
NOTICE and AGENDA
TULSA PARK & RECREATION BOARD—REGULAR MEETING
8:30 am, Tuesday, May 5, 2020
The Tulsa Park & Recreation Board will hold this meeting by videoconferencing
https://www.gotomeet.me/CityOfTulsa/tulsa-park-board-meeting-may-5th"""

CANCELLATION = """TULSA PARK AND RECREATION BOARD CANCELLATION NOTICE
Notice is hereby given that the regularly scheduled meeting of the Park and
Recreation Board for January 7, 2025 has been cancelled."""


@pytest.mark.parametrize(
    "text,expected",
    [
        (
            AGENDA_2026,
            {
                "name": "Helmerich Center for American Research",
                "address": "1400 N Gilcrease Museum Road, Tulsa, Oklahoma 74127",
            },
        ),
        (
            AGENDA_2019,
            {
                "name": "City Hall, One Technology Center, 10-South",
                "address": "175 E. 2nd Street, Tulsa, OK",
            },
        ),
        (AGENDA_VIRTUAL, None),
        (CANCELLATION, None),
        ("", None),
    ],
)
def test_parse_agenda_venue(text, expected):
    assert TulokParksRecSpider()._parse_agenda_venue(text) == expected


def test_clean_agenda_address():
    spider = TulokParksRecSpider()
    assert spider._clean_agenda_address("2345 S. Peoria $YH") == (
        "2345 S. Peoria, Tulsa, OK"
    )


def test_venue_read_from_agenda_pdf():
    spider = TulokParksRecSpider()
    with open(
        join(dirname(__file__), "files", "tulok_parks_rec_agenda.pdf"), "rb"
    ) as f:
        text = spider._pdf_text(f.read())
    assert spider._parse_agenda_venue(text) == {
        "name": "Oxley Nature Center",
        "address": "6700 Mohawk Boulevard, Tulsa, Oklahoma 74115",
    }


def parks_requests(rows, now="2026-12-17 18:00:00"):
    spider = TulokParksRecSpider()
    with freeze_time(now):
        meetings = spider.filter_meetings_data(api_response(rows))
        output = list(spider._parse_meetings(meetings, []))
    return spider, output


def test_agenda_requested_only_for_last_year_and_upcoming():
    rows = [
        api_row(40, "01/05/2027", "9:00AM", board=PRB),
        api_row(30, "12/08/2026", "9:00AM", board=PRB),
        api_row(20, "12/09/2025", "9:00AM", board=PRB),
        api_row(25, "10/06/2026", "9:00AM", "Canceled", board=PRB),
    ]
    spider, output = parks_requests(rows)
    requests = [o for o in output if isinstance(o, Request)]
    meetings = [o for o in output if not isinstance(o, Request)]
    assert [r.url[-2:] for r in requests] == ["40", "30"]
    assert all(r.errback == spider._handle_agenda_error for r in requests)
    assert [(m["start"].year, m["location"]["name"]) for m in meetings] == [
        (2025, "TBD"),
        (2026, "TBD"),
    ]


def test_other_spiders_do_not_request_agendas():
    spider = TulokBoaSpider()
    with freeze_time("2026-12-17"):
        output = list(spider._parse_meetings([api_row(1, "12/14/2026", "1:00PM")], []))
    assert len(output) == 1 and not isinstance(output[0], Request)


def agenda_callback(spider, request, text):
    spider._pdf_text = lambda body: text
    response = HtmlResponse(url=request.url, body=b"%PDF", encoding="utf-8")
    response.request = request
    return list(request.callback(response, **request.cb_kwargs))


def test_venue_from_agenda_replaces_tbd():
    spider, (request,) = parks_requests(
        [api_row(30, "12/08/2026", "9:00AM", board=PRB)]
    )
    (meeting,) = agenda_callback(spider, request, AGENDA_2026)
    assert meeting["location"]["name"] == "Helmerich Center for American Research"
    assert meeting["description"] == ""
    assert spider._meetings_parsed == 1


def test_next_document_tried_when_newest_has_no_venue(caplog):
    rows = [
        api_row(30, "12/08/2026", "9:00AM", board=PRB),
        api_row(31, "12/08/2026", "9:00AM", board=PRB),
    ]
    spider, (request,) = parks_requests(rows)
    assert request.url.endswith("=31")
    (next_request,) = agenda_callback(spider, request, CANCELLATION)
    assert next_request.url.endswith("=30")
    with caplog.at_level(logging.WARNING):
        (meeting,) = agenda_callback(spider, next_request, AGENDA_VIRTUAL)
    assert meeting["location"] == {"name": "TBD", "address": ""}
    assert meeting["description"].startswith("The meeting place changes")
    assert "No venue found" in caplog.text
    assert spider._row_errors == 0


def test_failed_agenda_request_keeps_tbd(caplog):
    spider, (request,) = parks_requests(
        [api_row(30, "12/08/2026", "9:00AM", board=PRB)]
    )
    failure = Failure(Exception("503 Service Unavailable"))
    failure.request = request
    with caplog.at_level(logging.WARNING):
        (meeting,) = list(spider._handle_agenda_error(failure))
    assert meeting["location"]["name"] == "TBD"
    assert "Agenda request failed" in caplog.text
    assert spider._failed_requests == 0
    assert spider._meetings_parsed == 1
