import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pipeline"))
from links4 import control_name, parse  # noqa: E402


def test_parse_reads_every_provider_form():
    assert parse("booking", "https://www.booking.com/hotel/gb/a-b.html?aid=1") == "gb/a-b"
    assert parse("booking", "https://www.booking.com/searchresults.html?dest_id=-12&dest_type=hotel") == "id:-12"
    assert parse("booking", "https://www.booking.com/searchresults.html?ss=x") is None
    assert parse("expedia", "https://x/destination:https://www.expedia.com/Hotel-Search?&regionId=3023&selected=787014") == "787014"
    assert parse("expedia", "https://www.expedia.com/Hotel-Search?regionId=3023") is None
    assert parse("hotelscom", "https://x/destination:https://www.hotels.com/ho239300?adults=2") == "ho239300"
    assert parse("hotelscom", "https://www.hotels.com/Hotel-Search?selected=5") == "x5"
    assert parse("agoda", "https://www.agoda.com/partners/partnersearch.aspx?cid=1&hid=6412") == "6412"


def test_control_name_drops_the_own_name():
    assert control_name("The Sheiling Guest House") == "Guest House"
    assert control_name("Cape East") == "Hotel"
