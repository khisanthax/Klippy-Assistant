"""Conversation repairs must ask for clarification before proposed changes can run."""
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest
from test_discovered_names import discovery  # noqa: F401

from klippy.audio import Playback
from klippy.diagnostics import timings
from klippy.domain import Intent, Printer
from klippy.history import InteractionHistory
from klippy.safety import Rejected
from klippy.voice import VoiceLoop


class NoModel:
    async def interpret(self, *_):
        pytest.fail("An uncertain command reached the model")

    interpret_query = interpret


@pytest.mark.parametrize("phrase", [
    "Set the Atlas I bed 255 degrees", "heat nozzle 260", "heat the bed temperature heat the bed 255",
    "keep the bed", "heat the bed heat the bed",
])
async def test_uncertain_value_or_verb_cannot_create_a_target(exchange, phrase):
    chat, sim = exchange
    with pytest.raises(Rejected, match="temperature"):
        await chat.hear("Klippy " + phrase, source="voice")
    assert chat.heat_question.fragment.target is None
    assert chat.engine.pending is None and not sim.writes
    answer = await chat.hear("fifty five degrees", source="voice")
    assert "Confirm" in answer and "55 degrees Celsius" in answer and not sim.writes


async def test_ambiguous_transcription_never_trims_a_real_three_digit_target(exchange):
    chat, sim = exchange
    with pytest.raises(Rejected):
        await chat.hear("Klippy heat nozzle 245", source="voice")
    answer = await chat.hear("245", source="voice")
    assert "Confirm" in answer and "245 degrees Celsius" in answer and not sim.writes


async def test_roman_number_requires_an_existing_alias_and_unique_match(exchange):
    chat, sim = exchange
    store = chat.engine.store
    store.set("selected", None)
    result = await chat.hear("Klippy what is the bed temp on Atlas I?", source="voice")
    assert "59.5" in result and store.get("selected") == "sim"
    answer = await chat.hear("Set the Atlas I bed to 55 degrees", source="voice")
    assert "Confirm" in answer
    store.save_printer(Printer(id="two", name="Atlas I", approved=True, url="http://127.0.0.1:17126"))
    with pytest.raises(Rejected, match="single printer"):
        await chat.hear("Set the Atlas I bed to 55 degrees", source="voice")
    assert not chat.engine.pending and not sim.writes


async def test_named_temperature_query_cannot_silently_use_selected_device(exchange):
    chat, sim = exchange
    with pytest.raises(Rejected, match="Which enrolled"):
        await chat.hear("Klippy what's the bed temp on my unknown device?", source="voice")
    assert not sim.writes and not chat.engine.pending


@pytest.fixture
async def exchange(discovery):  # noqa: F811
    printer, _, queries, chat, sim = discovery
    chat.llm = NoModel()
    await queries.refresh(printer)
    queries.store.set("confirmations", {"heat": False})
    return chat, sim


@pytest.mark.parametrize("prefix", ["That's good.", "Okay, um,", "Thanks!", "Great.", "Well,"])
@pytest.mark.parametrize("phrase", ["what is the bed temp on Atlas One?", "how hot is A one's bed?",
                                    "what's the bad temperature on Atlas 1?"])
async def test_acknowledged_questions_are_read_only(exchange, prefix, phrase):
    chat, sim = exchange
    result = await chat.hear("Klippy " + prefix + " " + phrase, source="voice")
    assert "59.5" in result and chat.last_query.subject == "bed"
    assert chat.engine.pending is None and not sim.writes


@pytest.mark.parametrize("command", [
    "heat the bed temperature. Heat the bed to 55",
    "heat the bed, sorry, set the bed to fifty five degrees",
    "heat bed to 55. Heat bed to 55",
    "um, warm the bed to 55",
    "set bed temp to 55",
])
async def test_repaired_command_requires_fresh_review(exchange, command):
    chat, sim = exchange
    answer = await chat.hear("Klippy " + command, source="voice")
    assert "Confirm" in answer and "55 degrees Celsius" in answer
    assert Intent.model_validate_json(chat.engine.pending.intent_json).params == {"heater": 1, "temperature": 55}
    assert not sim.writes


@pytest.mark.parametrize("command", [
    "heat the nozzle. Heat the bed to 55", "heat bed to 70. Heat bed to 55",
    "heat unknown bed. Heat the bed to 55", "heat bed to 55 and pause", "heat bed to 55 or 65",
    "heat Atlas One bed to 40 then heat A1 bed to 55", "heat bed to 70 no heat bed to 55",
    "static bed temp scrambled bed", "set bad to 55",
])
async def test_conflicting_or_garbled_speech_never_autocorrects_to_an_action(exchange, command):
    chat, sim = exchange
    with pytest.raises(Rejected):
        await chat.hear(command)
    assert not chat.engine.pending and not sim.writes


@pytest.mark.parametrize("first,reply,requested,heater", [
    ("heat Atlas 1 bad to 55", "the bed", 55, 1),
    ("set the A one bad to 55 degrees", "nozzle", 55, 0),
    ("heat the bed", "131 Fahrenheit", 55, 1),
    ("set the nozzle temperature", "ninety", 90, 0),
    ("heat to 55 degrees", "bed", 55, 1),
])
async def test_heater_repair_needs_specific_reply_then_separate_confirmation(exchange, first, reply, requested, heater):
    chat, sim = exchange
    with pytest.raises(Rejected, match="Which heater|What temperature") as exc:
        await chat.hear("Klippy " + first, source="voice")
    assert "A1" in str(exc.value) and chat.engine.pending is None
    response = await chat.hear(reply, source="voice", defer_confirmation=True)
    assert "Confirm" in response and f"{requested} degrees Celsius" in response
    pending = chat.engine.pending
    assert not pending.ready and not sim.writes
    assert Intent.model_validate_json(pending.intent_json).params == {"heater": heater, "temperature": requested}
    chat.engine.delivery_finished(pending.token, False)
    assert not chat.engine.pending and not sim.writes


async def test_only_printer_missing_is_bound_to_one_answer(exchange):
    chat, sim = exchange
    chat.engine.store.set("selected", None)
    with pytest.raises(Rejected, match="Which printer"):
        await chat.hear("heat bed to 55")
    assert "Confirm" in await chat.hear("Atlas One")
    assert chat.engine.pending and not sim.writes


@pytest.mark.parametrize("change", ["cancel", "timeout", "mute", "new_turn", "names", "printer", "confirm", "source"])
async def test_partial_heat_request_expires_or_is_superseded(exchange, rig, change):
    chat, sim = exchange
    with pytest.raises(Rejected):
        await chat.hear("Klippy heat the bed", source="voice")
    if change == "cancel":
        assert "canceled" in await chat.hear("Never mind", source="voice")
    elif change == "timeout":
        rig[3][0] += 60
    elif change == "mute":
        chat.clear("muted")
    elif change == "new_turn":
        await chat.hear("What is the bed temperature?", source="voice")
    elif change == "names":
        rig[0].clear_discovered_names("sim")
    elif change == "printer":
        rig[0].set("selected", None)
    elif change == "confirm":
        with pytest.raises(Rejected):
            await chat.hear("confirm", source="voice")
    if change in {"mute", "timeout"}:
        assert await chat.hear("55", source="voice") is None
    else:
        with pytest.raises(Rejected):
            await chat.hear("55", source="manual" if change == "source" else "voice")
    assert chat.heat_question is None and not chat.engine.pending and not sim.writes


async def test_clarified_target_obeys_firmware_limit(exchange):
    chat, sim = exchange
    assert "59.5" in await chat.hear("Bed temp?")
    with pytest.raises(Rejected, match="What temperature"):
        await chat.hear("heat bed")
    with pytest.raises(Rejected, match="limits"):
        await chat.hear("230 Celsius")
    assert not sim.writes and not chat.engine.pending


def test_marginal_first_sentence_waits_for_pcm_and_has_no_gaps():
    audio = Playback()
    stream = audio.begin(0)
    audio.buffer_first_chunk(0, stream, .91, 1., .5)
    audio.enqueue(np.full(16000, .4, np.float32), 0, stream=stream)
    for _ in range(125):
        assert not audio.render().any()
    audio.enqueue(np.full(16000, .5, np.float32), 0, stream=stream, final=True)
    assert np.all(audio.render(32000) > 0)
    assert audio.receipt(0, stream) and not audio.diagnostics()["queue_underruns"]


@pytest.mark.parametrize("wake", ["Hey Clippy", "Hey Clibby", "Hello there"])
async def test_printer_terminology_is_handled_only_after_wake_check(exchange, wake):
    chat, sim = exchange
    raw = wake + ", heat the Atlas One bad to 55"
    inputs = []
    voice = VoiceLoop(SimpleNamespace(transcribe=lambda _: raw), inputs.append, lambda _: None, session=chat.session)
    try:
        voice.enabled.set()
        voice._transcribe(np.ones(6400, np.float32), voice.epoch, True, False)
        voice.asr_pool.submit(lambda: None).result(timeout=4)
        if wake == "Hey Clippy":
            assert inputs and inputs[0].raw_transcript == raw
            with pytest.raises(Rejected, match="Which heater"):
                await chat.hear(inputs[0].text, source="voice")
        else:
            assert not inputs and not chat.heat_question
        assert not sim.writes and not chat.engine.pending
    finally:
        voice.close()


async def test_repaired_request_only_consumes_one_precise_review_on_simulator(exchange):
    chat, sim = exchange
    with pytest.raises(Rejected):
        await chat.hear("Klippy heat the Atlas One bad to 55", source="voice")
    await chat.hear("bed", source="voice", defer_confirmation=True)
    token = chat.engine.pending.token
    chat.engine.delivery_finished(token, True)
    assert not sim.writes
    await chat.hear("confirm", source="voice", confirmation_token=token)
    assert len(sim.writes) == 1 and b"M140 S55" in sim.writes[0][1]
    with pytest.raises(Rejected):
        await chat.engine.confirm(token)
    assert len(sim.writes) == 1


@pytest.mark.parametrize("case,expected", [
    ("success", "delivered"), ("error", "synthesis_failed"), ("silence", "synthesis_failed"),
    ("muted", "muted"), ("barge_in", "interrupted"), ("underflow", "playback_failed"),
    ("device_changed", "playback_failed"),
])
def test_speech_result_independent_of_answer(rig, case, expected):
    history = InteractionHistory(rig[0])
    history.configure(enabled=True, responses=False, transcripts=False, timing=True)
    trace = timings.new()
    history.record("query", trace=trace, outcome="success", query="temperatures")
    deliveries = []
    states = []

    def synthesize(*a, **kw):
        if case == "error":
            raise ValueError("synthetic failure")
        return SimpleNamespace(samples=np.full(160, 0 if case == "silence" else .25, np.float32), sample_rate=16000)

    voice = VoiceLoop(SimpleNamespace(synthesize=synthesize), lambda _: None, states.append,
                      history=history, on_delivery=lambda *v: deliveries.append(v))
    worker = threading.Thread(target=voice._speak)
    worker.start()
    try:
        voice.say("synthetic reply", trace=trace)
        deadline = time.monotonic() + 4
        while not deliveries and time.monotonic() < deadline:
            if voice.playback.remaining:
                if case in {"muted", "barge_in", "device_changed"}:
                    voice.interrupt(case)
                else:
                    voice._render(160)
                    if case == "underflow":
                        voice.playback.mark_fault(*voice.render_key, "device_underflows")
            time.sleep(.01)
        assert deliveries == [(None, case == "success")]
    finally:
        voice.close()
        worker.join(3)
    try:
        row = next(r for r in history.entries() if "query" in r["events"])
        assert row["outcome"] == "success" and row["delivery"] == expected
        assert "spoken_response" not in row
        assert ("playback_complete" in row["events"]) == (case == "success")
        if case in {"muted", "barge_in"}:
            assert row["delivery_reason"] == case
            assert not any(getattr(s, "code", None) == "playback_delivery_failed" for s in states)
        if case == "underflow":
            assert row["delivery_reason"] == "device_underflows"
    finally:
        history.close()
