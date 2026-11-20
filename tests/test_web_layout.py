from pathlib import Path

TEMPLATES = Path(__file__).resolve().parent.parent / "app" / "web" / "templates"


def test_table_cells_wrap_long_unbroken_text_so_the_page_does_not_scroll_sideways_on_a_phone():
    # Evidence lines, URLs and label values have no spaces. Without this rule they widen the table past a
    # 390 px screen (checked in a browser; this test keeps the rule from being dropped).
    css = (TEMPLATES / "base.html").read_text()

    assert "td code { overflow-wrap: anywhere; }" in css
    assert ".detail td { overflow-wrap: anywhere; }" in css  # prose cells of the incident page: long URLs
    assert '<div class="detail">' in (TEMPLATES / "incident.html").read_text()
