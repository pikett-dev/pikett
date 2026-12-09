import asyncio
import json

import pytest
from pydantic import ValidationError

from app.agent.analysis import SUBMIT_TOOL, Analysis, verify_evidence
from app.agent.analyst import Analyst, IncidentContext
from app.agent.errors import SourceError
from app.agent.llm import LlmError, MaskedLlm, ToolCall
from app.agent.masking import Masker
from app.agent.ports import Sources
from app.agent.pricing import cost_usd
from app.agent.tools import build_registry
from app.agent.usage import LlmUsage
from tests.fakes import JWT, NOW, FakeLogs, FakeMetrics, FakeTraces, ScriptedLlm, llm_reply

LOG_LINE = "HikariPool-1 - Connection is not available, request timed out after 30000ms"
INCIDENT = IncidentContext(
    title="SlowRoute", severity="P2", summary="GET /api/v1/me is slow", started_at=NOW, labels={"service": "core"}
)


def submit(**overrides):
    args = {
        "summary": "Der Connection-Pool von core ist erschöpft.",
        "cause": "Alle Datenbankverbindungen sind belegt.",
        "evidence": [{"quote": "Connection is not available, request timed out after 30000ms", "source": "query_logs"}],
        "confidence": "medium",
        "affected": "core, alle Endpunkte mit Datenbankzugriff",
        "immediate_action": "core neu starten",
        "runbook": "",
        "runbook_host": "",
        "runbook_application": "",
        "fix_suggestion": "Pool-Größe und lange Transaktionen prüfen",
        "risk": "Ein Neustart unterbricht laufende Anfragen",
    }
    return ToolCall("toolu_submit", "submit_analysis", {**args, **overrides})


def sources(logs=None) -> Sources:
    return Sources(logs or FakeLogs([{"_msg": LOG_LINE}]), FakeMetrics(), FakeTraces())


def analyst(llm, logs=None, **overrides):
    settings = {"model": "claude-opus-5-5", "max_iterations": 12, "max_tokens": 8000, "timeout_seconds": 30}
    registry_for = lambda masker: build_registry(sources(logs), masker, clock=lambda: NOW)  # noqa: E731
    return Analyst(llm, registry_for, **{**settings, **overrides})


def search_logs(id_="toolu_1"):
    return ToolCall(id_, "query_logs", {"query": "error"})


async def test_a_backed_analysis_is_returned_with_cost_and_counts():
    llm = ScriptedLlm([llm_reply(search_logs()), llm_reply(submit())])
    outcome = await analyst(llm).run(INCIDENT)
    assert outcome.error is None and outcome.analysis is not None
    assert outcome.verified and outcome.dropped_evidence == 0
    assert (outcome.iterations, outcome.tool_calls) == (2, 1)
    usage = LlmUsage(input_tokens=2000, output_tokens=400, cache_read_tokens=6000)
    assert outcome.usage == usage and outcome.cost_usd == pytest.approx(cost_usd("claude-opus-5-5", usage))
    followup = llm.calls[1]["messages"][-1]["content"][0]  # the tool result went back in a tool_result block
    assert followup["type"] == "tool_result" and LOG_LINE in followup["content"] and followup["is_error"] is False


async def test_evidence_that_no_tool_returned_is_dropped_and_confidence_falls():
    invented = {"quote": "OutOfMemoryError: Java heap space", "source": "query_logs"}
    llm = ScriptedLlm([llm_reply(search_logs()), llm_reply(submit(evidence=[invented], confidence="high"))])
    outcome = await analyst(llm).run(INCIDENT)
    assert outcome.analysis is not None
    assert outcome.verified is False and outcome.dropped_evidence == 1
    assert outcome.analysis.evidence == [] and outcome.analysis.confidence == "low"


def test_a_quote_counts_only_for_the_tool_it_names_and_survives_json_escaping():
    analysis = Analysis.model_validate(submit().input)
    results = [
        (
            "query_logs",
            '{"rows": [{"_msg": "said \\"no\\"\\n  Connection is not available,  request timed out after 30000ms"}]}',
        )
    ]
    assert verify_evidence(analysis, results)[1] == 0
    other_tool = [("get_trace", results[0][1])]  # the quote exists, but not in a result of the tool it claims
    kept, dropped = verify_evidence(analysis, other_tool)
    assert dropped == 1 and kept.evidence == [] and kept.confidence == "low"


async def test_nothing_unmasked_reaches_the_model():
    incident = IncidentContext(
        title="Login failures for anna@example.at", severity="P1", summary=f"token {JWT} rejected", started_at=NOW
    )
    logs = FakeLogs([{"_msg": "login failed for ben@example.at"}])
    llm = ScriptedLlm([llm_reply(search_logs()), llm_reply(submit(evidence=[]))])
    await analyst(llm, logs=logs).run(incident)
    sent = json.dumps(llm.calls)
    assert "example.at" not in sent and "eyJ" not in sent
    assert "<EMAIL_1>" in sent and "<EMAIL_2>" in sent  # stable placeholders across incident text and tool results


async def test_the_port_wrapper_masks_user_turns_and_leaves_model_turns_alone():
    llm = ScriptedLlm([llm_reply(submit(evidence=[]))])
    raw = [{"type": "tool_use", "id": "t1", "name": "x", "input": {"who": "anna@example.at"}}]
    messages = [
        {"role": "user", "content": "alert for anna@example.at"},
        {"role": "assistant", "content": raw},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ben@example.at"}]},
    ]
    await MaskedLlm(llm, Masker()).complete(model="m", system="s", tools=[], messages=messages, max_tokens=10)
    sent = llm.calls[0]["messages"]
    assert sent[0]["content"] == "alert for <EMAIL_1>"
    assert sent[1]["content"] == raw  # unchanged: the model's own turn is sent back as received
    assert sent[2]["content"][0]["content"] == "<EMAIL_2>"


async def test_an_invalid_submission_is_sent_back_and_can_be_fixed():
    broken = ToolCall("toolu_bad", "submit_analysis", {"summary": "x"})
    llm = ScriptedLlm([llm_reply(search_logs()), llm_reply(broken), llm_reply(submit())])
    outcome = await analyst(llm).run(INCIDENT)
    assert outcome.analysis is not None and outcome.iterations == 3
    error_block = llm.calls[2]["messages"][-1]["content"][0]
    assert error_block["is_error"] is True and "cause" in error_block["content"]


async def test_parallel_tool_calls_all_get_a_result_in_the_order_of_the_calls():
    calls = (ToolCall("a", "query_logs", {"query": "x"}), ToolCall("b", "list_trace_services", {}))
    llm = ScriptedLlm([llm_reply(*calls), llm_reply(submit(evidence=[]))])
    outcome = await analyst(llm).run(INCIDENT)
    assert outcome.tool_calls == 2
    assert [b["tool_use_id"] for b in llm.calls[1]["messages"][-1]["content"]] == ["a", "b"]


async def test_a_model_api_failure_is_an_outcome_not_an_exception_and_keeps_the_cost_so_far():
    llm = ScriptedLlm([llm_reply(search_logs()), LlmError("model API call failed (RateLimitError, 429)")])
    outcome = await analyst(llm).run(INCIDENT)
    assert outcome.analysis is None and "RateLimitError" in (outcome.error or "")
    assert outcome.cost_usd > 0


async def test_the_iteration_limit_stops_a_runaway_loop():
    llm = ScriptedLlm([llm_reply(search_logs(f"t{i}")) for i in range(3)])
    outcome = await analyst(llm, max_iterations=3).run(INCIDENT)
    assert outcome.analysis is None and "after 3 model calls" in (outcome.error or "")
    assert outcome.cost_usd > 0 and not llm.replies


async def test_a_timeout_ends_the_run_and_still_reports_what_was_spent():
    class SlowSecondCall(ScriptedLlm):
        async def complete(self, **kwargs):
            if self.calls:
                await asyncio.sleep(5)
            return await super().complete(**kwargs)

    outcome = await analyst(SlowSecondCall([llm_reply(search_logs())]), timeout_seconds=0.1).run(INCIDENT)
    assert outcome.analysis is None and "timed out" in (outcome.error or "")
    assert outcome.cost_usd > 0 and outcome.iterations == 2


async def test_a_model_that_never_submits_is_nudged_once_then_given_up_on():
    llm = ScriptedLlm([llm_reply(text="I think it is the database."), llm_reply(text="Still the database.")])
    outcome = await analyst(llm).run(INCIDENT)
    assert "without submitting" in (outcome.error or "")
    assert "submit_analysis" in llm.calls[1]["messages"][-1]["content"]


@pytest.mark.parametrize("stop", ["max_tokens", "refusal"])
async def test_an_early_stop_is_an_error(stop):
    outcome = await analyst(ScriptedLlm([llm_reply(search_logs(), stop=stop)])).run(INCIDENT)
    assert outcome.analysis is None and stop in (outcome.error or "")


async def test_an_unexpected_crash_is_contained():
    def broken_registry(masker):
        raise RuntimeError("boom with anna@example.at")

    outcome = await Analyst(
        ScriptedLlm([]), broken_registry, model="claude-opus-5-5", max_iterations=3, max_tokens=100, timeout_seconds=5
    ).run(INCIDENT)
    assert outcome.analysis is None and "example.at" not in (outcome.error or "")


async def test_tool_errors_go_back_to_the_model_and_the_run_continues():
    llm = ScriptedLlm([llm_reply(search_logs()), llm_reply(submit(evidence=[]))])
    outcome = await analyst(llm, logs=FakeLogs(error=SourceError("VictoriaLogs returned 400"))).run(INCIDENT)
    assert outcome.analysis is not None
    block = llm.calls[1]["messages"][-1]["content"][0]
    assert block["is_error"] is True and "400" in block["content"]


async def test_the_model_is_offered_the_registry_tools_and_the_submit_tool_only():
    llm = ScriptedLlm([llm_reply(submit(evidence=[]))])
    await analyst(llm).run(INCIDENT)
    expected = {d["name"] for d in build_registry(sources(), Masker()).definitions()} | {"submit_analysis"}
    assert {t["name"] for t in llm.calls[0]["tools"]} == expected
    assert llm.calls[0]["model"] == "claude-opus-5-5"


def _objects(schema):
    """Every object schema in the submit schema, the top level first."""
    yield schema
    for spec in schema.get("properties", {}).values():
        if spec.get("type") == "array":
            yield from _objects(spec["items"])


def test_the_submit_tool_is_strict_and_uses_only_keywords_strict_mode_accepts():
    # Strict tool use makes the API return every required field (a missing `evidence` used up every model call), but
    # it answers 400 to string length and array size limits, so those stay in the model and in the descriptions.
    assert SUBMIT_TOOL["strict"] is True
    unsupported = {"minLength", "maxLength", "maxItems", "minimum", "maximum", "oneOf", "not"}
    for obj in _objects(SUBMIT_TOOL["input_schema"]):
        assert obj["additionalProperties"] is False
        assert set(obj["required"]) == set(obj["properties"])
        for name, spec in obj["properties"].items():
            assert not unsupported & set(spec), name
            assert spec.get("minItems", 0) in (0, 1), name


def test_the_submit_schema_matches_the_model_and_names_its_limits():
    hand = SUBMIT_TOOL["input_schema"]
    model = Analysis.model_json_schema()
    assert set(hand["properties"]) == set(model["properties"]) == set(hand["required"])
    pairs = [(hand["properties"], model["properties"])]
    pairs.append((hand["properties"]["evidence"]["items"]["properties"], model["$defs"]["Evidence"]["properties"]))
    for hand_props, model_props in pairs:
        assert set(hand_props) == set(model_props)
        for name, spec in model_props.items():
            assert hand_props[name].get("enum") == spec.get("enum"), name
            if "maxLength" in spec:
                assert f"At most {spec['maxLength']} characters" in hand_props[name]["description"], name
            if "maxItems" in spec:
                assert f"At most {spec['maxItems']} items" in hand_props[name]["description"], name


async def test_a_submission_with_too_long_texts_is_cut_to_the_limits_not_rejected():
    # A rejected submission costs a model call; a small model that keeps overshooting ran out of calls this way.
    quote = "Connection is not available, request timed out after 30000ms"
    long = submit(
        summary="s" * 400,
        cause="c" * 2000,
        evidence=[{"quote": quote, "source": "query_logs"}] * 8,
        fix_suggestion="f" * 1600,
    )
    llm = ScriptedLlm([llm_reply(search_logs()), llm_reply(long)])
    outcome = await analyst(llm).run(INCIDENT)
    assert outcome.error is None and outcome.analysis is not None and outcome.iterations == 2
    analysis = outcome.analysis
    assert (len(analysis.summary), len(analysis.cause), len(analysis.fix_suggestion)) == (300, 1500, 1500)
    assert analysis.summary.endswith("…") and analysis.cause.startswith("c" * 1000)
    assert len(analysis.evidence) == 6 and outcome.dropped_evidence == 0


async def test_a_cut_quote_still_counts_as_evidence_and_a_too_short_one_is_dropped():
    long_quote = LOG_LINE + " " + "x" * 400  # the start is in the tool result, the rest is not
    evidence = [{"quote": long_quote, "source": "query_logs"}, {"quote": "short", "source": "query_logs"}]
    llm = ScriptedLlm([llm_reply(search_logs()), llm_reply(submit(evidence=evidence))])
    outcome = await analyst(llm, logs=FakeLogs([{"_msg": long_quote}])).run(INCIDENT)
    assert outcome.analysis is not None and outcome.iterations == 2
    assert [len(e.quote) for e in outcome.analysis.evidence] == [400]
    assert outcome.verified and outcome.dropped_evidence == 1


def test_quotes_match_decoded_json_strings_not_their_escapes():
    analysis = Analysis.model_validate(
        submit(evidence=[{"quote": "Verbindung für Pool fehlgeschlagen", "source": "query_logs"}]).input
    )
    escaped = '{"rows": [{"_msg": "Fehler: Verbindung f\\u00fcr Pool fehlgeschlagen"}]}'
    assert verify_evidence(analysis, [("query_logs", escaped)])[1] == 0


async def test_an_error_result_is_no_evidence():
    quote = "the tool failed unexpectedly; try a different query"
    claim = {"quote": quote, "source": "query_logs"}
    llm = ScriptedLlm([llm_reply(search_logs()), llm_reply(submit(evidence=[claim]))])
    outcome = await analyst(llm, logs=FakeLogs(error=KeyError("boom"))).run(INCIDENT)
    assert outcome.analysis is not None and outcome.verified is False and outcome.dropped_evidence == 1


async def test_a_submission_in_the_same_reply_as_lookups_skips_the_lookups():
    logs = FakeLogs([{"_msg": LOG_LINE}])
    llm = ScriptedLlm([llm_reply(search_logs(), submit())])
    outcome = await analyst(llm, logs=logs).run(INCIDENT)
    assert outcome.tool_calls == 0 and logs.calls == []
    assert outcome.verified is False  # the quote is not backed: the lookup it relies on never ran


async def test_an_empty_model_reply_is_an_error_not_a_rejected_request():
    llm = ScriptedLlm([llm_reply(text="", stop="end_turn")])
    outcome = await analyst(llm).run(INCIDENT)
    assert "empty reply" in (outcome.error or "")


async def test_the_long_prompt_price_applies_per_request_not_to_the_sum_of_a_run():
    usage = LlmUsage(input_tokens=60_000, output_tokens=1_000)  # under 100k each, 180k together
    llm = ScriptedLlm(
        [
            llm_reply(search_logs(), usage=usage),
            llm_reply(search_logs("b"), usage=usage),
            llm_reply(submit(evidence=[]), usage=usage),
        ]
    )
    outcome = await analyst(llm, model="claude-haiku-5-5").run(INCIDENT)
    assert outcome.cost_usd == pytest.approx(3 * cost_usd("claude-haiku-5-5", usage))
    assert outcome.cost_usd < cost_usd("claude-haiku-5-5", outcome.usage)  # the summed usage would hit the long tier


async def test_the_port_wrapper_masks_text_blocks_and_list_content_and_rejects_unknown_blocks():
    llm = ScriptedLlm([llm_reply(submit(evidence=[]))])
    wrapped = MaskedLlm(llm, Masker())
    turn = [
        {
            "type": "tool_result",
            "tool_use_id": "toolu_0123456789abcdefghijklmnopqrstuv",
            "content": [{"type": "text", "text": "ben@example.at"}],
        },
        {"type": "text", "text": "hint for anna@example.at"},
    ]
    await wrapped.complete(model="m", system="s", tools=[], messages=[{"role": "user", "content": turn}], max_tokens=10)
    sent = llm.calls[0]["messages"][0]["content"]
    assert sent[0]["content"][0]["text"] == "<EMAIL_1>" and sent[1]["text"] == "hint for <EMAIL_2>"
    assert sent[0]["tool_use_id"] == turn[0]["tool_use_id"]  # the pairing id is never masked
    bad = [{"role": "user", "content": [{"type": "image", "source": {}}]}]
    with pytest.raises(ValueError, match="unsupported block type"):
        await wrapped.complete(model="m", system="s", tools=[], messages=bad, max_tokens=10)


async def test_the_model_is_asked_to_submit_on_its_last_call():
    llm = ScriptedLlm([llm_reply(search_logs()), llm_reply(search_logs("b"))])
    await analyst(llm, max_iterations=2).run(INCIDENT)
    hint = llm.calls[1]["messages"][-1]["content"][-1]
    assert hint["type"] == "text" and "last call" in hint["text"]


@pytest.mark.parametrize("stop", ["model_context_window_exceeded", "pause_turn"])
async def test_any_unexpected_stop_reason_is_an_error(stop):
    outcome = await analyst(ScriptedLlm([llm_reply(text="partial", stop=stop)])).run(INCIDENT)
    assert stop in (outcome.error or "")


async def test_a_crash_is_logged_without_the_raw_message(caplog):
    def broken_registry(masker):
        raise RuntimeError("boom with anna@example.at")

    broken = Analyst(
        ScriptedLlm([]), broken_registry, model="claude-opus-5-5", max_iterations=3, max_tokens=100, timeout_seconds=5
    )
    with caplog.at_level("ERROR"):
        await broken.run(INCIDENT)
    assert "RuntimeError" in caplog.text and "example.at" not in caplog.text


def test_a_question_from_the_thread_is_part_of_the_incident_text_and_marked_as_text() -> None:
    with_question = IncidentContext(**{**INCIDENT.__dict__, "question": "did the last deploy change anything?"})

    assert "Question from the person handling this incident" in with_question.describe()
    assert "did the last deploy change anything?" in with_question.describe()
    assert "Question" not in INCIDENT.describe()


async def test_a_quote_of_blanks_only_is_dropped_not_matched_everywhere():
    blank = {"quote": " " * 20, "source": "query_logs"}
    llm = ScriptedLlm([llm_reply(search_logs()), llm_reply(submit(evidence=[blank], confidence="high"))])
    outcome = await analyst(llm).run(INCIDENT)
    assert outcome.analysis is not None and outcome.analysis.evidence == []
    assert outcome.dropped_evidence == 1 and outcome.analysis.confidence == "low"


@pytest.mark.parametrize(
    "field", ["runbook", "runbook_host", "runbook_application", "fix_repo", "fix_title", "fix_diff"]
)
async def test_a_too_long_identifier_or_diff_is_sent_back_not_cut(field):
    # A cut id names something else and a cut diff does not apply: the model has to write it again.
    llm = ScriptedLlm([llm_reply(submit(**{field: "x" * 2100})), llm_reply(submit())])
    outcome = await analyst(llm).run(INCIDENT)
    assert outcome.analysis is not None and outcome.iterations == 2
    error_block = llm.calls[1]["messages"][-1]["content"][0]
    assert error_block["is_error"] is True and field in error_block["content"]


async def test_a_quote_that_is_mostly_blanks_before_the_cut_is_dropped():
    padded = {"quote": " " * 395 + LOG_LINE, "source": "query_logs"}  # after the cut at 400 only "Hikar" is left
    llm = ScriptedLlm([llm_reply(search_logs()), llm_reply(submit(evidence=[padded], confidence="high"))])
    outcome = await analyst(llm).run(INCIDENT)
    assert outcome.analysis is not None and outcome.analysis.evidence == []
    assert outcome.dropped_evidence == 1 and outcome.analysis.confidence == "low"


async def test_a_quote_with_a_true_start_and_an_invented_rest_is_dropped_not_cut_into_evidence():
    invented = {"quote": LOG_LINE + " " + "y" * 400, "source": "query_logs"}  # only the first part is in the log
    llm = ScriptedLlm([llm_reply(search_logs()), llm_reply(submit(evidence=[invented], confidence="high"))])
    outcome = await analyst(llm).run(INCIDENT)
    assert outcome.analysis is not None and outcome.analysis.evidence == []
    assert outcome.dropped_evidence == 1 and outcome.analysis.confidence == "low"


async def test_the_limit_of_six_keeps_the_first_backed_quotes_not_the_first_quotes():
    invented = [{"quote": f"invented log line number {i}", "source": "query_logs"} for i in range(6)]
    real = {"quote": LOG_LINE, "source": "query_logs"}
    llm = ScriptedLlm([llm_reply(search_logs()), llm_reply(submit(evidence=[*invented, real]))])
    outcome = await analyst(llm).run(INCIDENT)
    assert outcome.analysis is not None and [e.quote for e in outcome.analysis.evidence] == [LOG_LINE]
    assert outcome.dropped_evidence == 6 and outcome.verified


async def test_the_confidence_is_accepted_in_any_case():
    llm = ScriptedLlm([llm_reply(search_logs()), llm_reply(submit(confidence="High"))])
    outcome = await analyst(llm).run(INCIDENT)
    assert outcome.analysis is not None and outcome.analysis.confidence == "high" and outcome.iterations == 2


def _fit(data, results=(("query_logs", LOG_LINE),)):
    from app.agent.analysis import fit_submission

    return fit_submission(data, list(results))


def _args(**overrides):
    return {**submit().input, **overrides}


@pytest.mark.parametrize("data", [None, "text", 42, [], [_args()], ("a", "b")])
def test_a_submission_that_is_not_a_dict_is_rejected(data):
    with pytest.raises(ValidationError):
        _fit(data)


@pytest.mark.parametrize("item", ["a quote as plain text", 7, ["quote", "query_logs"]])
def test_an_evidence_item_that_is_not_a_dict_is_rejected_not_dropped(item):
    with pytest.raises(ValidationError):
        _fit(_args(evidence=[item]))


def test_a_null_evidence_item_is_rejected_not_counted_as_a_dropped_quote():
    with pytest.raises(ValidationError):
        _fit(_args(evidence=[None]))


@pytest.mark.parametrize("evidence", ["not a list", None, {"quote": LOG_LINE, "source": "query_logs"}])
def test_evidence_that_is_not_a_list_is_rejected(evidence):
    with pytest.raises(ValidationError):
        _fit(_args(evidence=evidence))


@pytest.mark.parametrize(
    "item",
    [
        {"quote": LOG_LINE, "source": 5},
        {"quote": LOG_LINE, "source": None},
        {"quote": LOG_LINE},
        {"quote": 12345678901234, "source": "query_logs"},
        {"source": "query_logs"},
    ],
)
def test_an_evidence_item_with_a_quote_or_source_of_the_wrong_type_is_rejected(item):
    with pytest.raises(ValidationError):
        _fit(_args(evidence=[item]))


def test_a_good_item_does_not_save_a_bad_item_next_to_it():
    with pytest.raises(ValidationError):
        _fit(_args(evidence=[{"quote": LOG_LINE, "source": "query_logs"}, "junk"]))


def test_a_missing_evidence_field_is_rejected():
    data = _args()
    del data["evidence"]
    with pytest.raises(ValidationError):
        _fit(data)


def test_an_empty_evidence_list_is_valid_and_drops_nothing():
    analysis, dropped = _fit(_args(evidence=[]))
    assert analysis.evidence == [] and dropped == 0


@pytest.mark.parametrize("confidence", ["urgent", "", "hi gh", " high", "high ", None, 3, ["high"]])
def test_a_confidence_with_an_unknown_value_is_still_rejected(confidence):
    with pytest.raises(ValidationError):
        _fit(_args(confidence=confidence))


@pytest.mark.parametrize("confidence", ["LOW", "Medium", "hIgH"])
def test_the_confidence_is_lower_cased(confidence):
    analysis, _ = _fit(_args(confidence=confidence))
    assert analysis.confidence == confidence.lower()


@pytest.mark.parametrize("field,limit", [("summary", 300), ("cause", 1500), ("affected", 600), ("risk", 600)])
def test_prose_exactly_at_the_limit_is_kept_and_one_over_is_cut_to_the_limit(field, limit):
    exact, _ = _fit(_args(**{field: "ä" * limit}))
    assert getattr(exact, field) == "ä" * limit
    over, _ = _fit(_args(**{field: "ä" * (limit + 1)}))
    assert getattr(over, field) == "ä" * (limit - 1) + "…" and len(getattr(over, field)) == limit


def test_an_empty_summary_is_still_rejected_not_filled():
    with pytest.raises(ValidationError):
        _fit(_args(summary=""))


def test_a_prose_field_that_is_not_a_string_is_rejected():
    with pytest.raises(ValidationError):
        _fit(_args(cause=["a", "list"]))


def test_a_quote_of_exactly_the_minimum_length_is_kept_and_one_short_is_dropped():
    twelve, eleven = "Connection i", "onnection i"
    analysis, dropped = _fit(
        _args(evidence=[{"quote": twelve, "source": "query_logs"}, {"quote": eleven, "source": "query_logs"}])
    )
    assert [e.quote for e in analysis.evidence] == [twelve] and dropped == 1


def test_a_quote_of_exactly_400_characters_is_kept_unchanged():
    quote = "ö" + "x" * 399
    analysis, dropped = _fit(_args(evidence=[{"quote": quote, "source": "query_logs"}]), [("query_logs", quote)])
    assert [e.quote for e in analysis.evidence] == [quote] and dropped == 0


def test_a_quote_with_umlauts_is_backed_by_a_result_with_umlauts():
    line = "Zeitüberschreitung beim Öffnen der Verbindung für Straße 5"
    analysis, dropped = _fit(_args(evidence=[{"quote": line, "source": "query_logs"}]), [("query_logs", line)])
    assert len(analysis.evidence) == 1 and dropped == 0


def test_a_quote_is_dropped_when_only_another_tool_returned_it():
    item = {"quote": LOG_LINE, "source": "query_metrics"}
    analysis, dropped = _fit(_args(evidence=[item]))
    assert analysis.evidence == [] and dropped == 1


def test_a_source_that_no_tool_has_is_dropped_not_raised():
    item = {"quote": LOG_LINE, "source": "no_such_tool"}
    analysis, dropped = _fit(_args(evidence=[item]))
    assert analysis.evidence == [] and dropped == 1


def test_a_long_source_is_cut_only_after_the_quote_was_found():
    item = {"quote": LOG_LINE, "source": "query_logs"}
    analysis, _ = _fit(_args(evidence=[{**item, "source": "query_logs" + "x" * 200}]))
    assert analysis.evidence == []  # the long source names no tool, so the item is dropped before any cut


def test_exactly_six_backed_quotes_are_kept_and_the_seventh_is_over_the_limit(caplog):
    lines = [f"backed log line number {i}" for i in range(7)]
    items = [{"quote": line, "source": "query_logs"} for line in lines]
    with caplog.at_level("INFO", logger="app.agent.analysis"):
        analysis, dropped = _fit(_args(evidence=items[:6]), [("query_logs", "\n".join(lines))])
        assert len(analysis.evidence) == 6 and dropped == 0 and not caplog.records
        analysis, dropped = _fit(_args(evidence=items), [("query_logs", "\n".join(lines))])
    assert [e.quote for e in analysis.evidence] == lines[:6] and dropped == 0
    assert len(caplog.records) == 1 and "1 evidence items over the limit" in caplog.text


def test_the_log_line_holds_counts_only_no_content(caplog):
    secret = "marker-text-in-the-cause"  # noqa: S105
    with caplog.at_level("INFO", logger="app.agent.analysis"):
        _fit(_args(cause=secret + "c" * 1600))
    assert "1 texts cut" in caplog.text and secret not in caplog.text


def test_the_input_is_not_changed():
    data = _args(
        summary="s" * 400, confidence="HIGH", evidence=[{"quote": LOG_LINE + "z" * 400, "source": "query_logs"}]
    )
    before = json.dumps(data, sort_keys=True)
    _fit(data, [("query_logs", LOG_LINE + "z" * 400)])
    assert json.dumps(data, sort_keys=True) == before


async def test_a_submission_that_is_not_a_dict_goes_back_to_the_model_as_an_error():
    llm = ScriptedLlm([llm_reply(ToolCall("toolu_submit", "submit_analysis", "oops")), llm_reply(submit())])
    outcome = await analyst(llm).run(INCIDENT)
    assert outcome.analysis is not None and outcome.iterations == 2
    assert llm.calls[1]["messages"][-1]["content"][0]["is_error"] is True


def test_the_submit_schema_names_the_minimum_lengths_of_the_model():
    hand = SUBMIT_TOOL["input_schema"]["properties"]
    model = Analysis.model_json_schema()
    pairs = [
        (hand, model["properties"]),
        (hand["evidence"]["items"]["properties"], model["$defs"]["Evidence"]["properties"]),
    ]
    for hand_props, model_props in pairs:
        for name, spec in model_props.items():
            minimum = spec.get("minLength", 0)
            text = hand_props[name].get("description", "")
            expected = "Not empty." if minimum == 1 else f"At least {minimum} characters." if minimum else None
            if expected:
                assert expected in text, name
            else:
                assert "Not empty." not in text and "At least" not in text, name
