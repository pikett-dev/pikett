from datetime import timedelta

from app.notify.blocks import fallback_text, incident_blocks
from tests.fakes import EN, START, view


def buttons(blocks) -> dict[str, str]:
    return {e["text"]["text"]: e.get("action_id", "link") for e in blocks[1]["elements"] if e["type"] == "button"}


def menu(blocks) -> dict[str, str]:
    """The overflow menu: option text -> value."""
    found = [e for e in blocks[1]["elements"] if e["type"] == "overflow"]
    return {o["text"]["text"]: o["value"] for o in found[0]["options"]} if found else {}


def test_open_incident_offers_ack_silence_and_details():
    blocks = incident_blocks(EN, view())

    assert buttons(blocks) == {"Take over": "incident_ack", "Details": "link"}  # two buttons, the rest is in the menu
    assert menu(blocks) == {"Mute 1 h": "incident_silence_1h:7", "Mute 24 h": "incident_silence_24h:7"}
    assert "<@U_ALICE>" in blocks[0]["text"]["text"]
    assert all(e["value"] == "7" for e in blocks[1]["elements"] if e["type"] == "button" and "action_id" in e)


def test_acknowledged_incident_drops_the_ack_button_and_names_the_person():
    blocks = incident_blocks(EN, view(acked_by="U_BOB"))

    assert "Take over" not in buttons(blocks)
    assert "Mute 1 h" in menu(blocks)  # muting stays possible after taking over
    assert "Taken over by <@U_BOB>" in blocks[0]["text"]["text"]


def test_resolved_incident_only_keeps_the_details_link():
    blocks = incident_blocks(EN, view(status="resolved", resolved_at=START + timedelta(minutes=5)))

    assert buttons(blocks) == {"Details": "link"} and menu(blocks) == {}
    assert "resolved" in blocks[0]["text"]["text"]
    assert fallback_text(EN, view(status="resolved")) == "P1 AppServerSilent (resolved)"


def test_the_analyze_choices_are_only_in_the_menu_of_open_incidents_when_the_agent_is_on():
    def values(view_, **kwargs):
        return list(menu(incident_blocks(EN, view_, **kwargs)).values())

    assert "incident_analyze:7" not in values(view())
    assert "incident_analyze:7" in values(view(), analyze_button=True)
    assert "incident_analyze_deep:7" in values(view(), analyze_button=True)
    assert values(view(status="resolved"), analyze_button=True) == []
