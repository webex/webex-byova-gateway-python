"""Exercise the Local Audio diagnostic turns without network listeners."""

import base64
import itertools
import logging
import struct
import wave
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from src.core.virtual_agent_router import VirtualAgentRouter
from src.core.wxcc_gateway_server import ConversationProcessor
from src.generated.byova_common_pb2 import DTMFDigits, EventInput
from src.generated.voicevirtualagent_pb2 import VoiceInput, VoiceVARequest
from src.transports.websocket_adapter import (
    frame_response_payloads,
    request_to_protobuf,
    response_to_payload,
)
from src.transports.websocket_models import VoiceVARequestEnvelope
from src.utils.silero_speech_boundary import SpeechBoundarySignal
from src.utils.telephony_audio import linear16_to_mulaw

_PROMPT_LEVELS = {
    "welcome": 1000,
    "no-input": 2000,
    "lookup-found": 3000,
    "lookup-unavailable": 4000,
}


@pytest.fixture(params=["grpc", "websocket"])
def transport(request: pytest.FixtureRequest) -> str:
    """Run the same diagnostic workflow on both gateway transports."""
    return request.param


@pytest.fixture
def router_factory(tmp_path: Path) -> Callable[..., VirtualAgentRouter]:
    """Load a real Local Audio connector with distinct short prompt fixtures."""
    for name, level in _PROMPT_LEVELS.items():
        with wave.open(str(tmp_path / f"{name}.wav"), "wb") as prompt:
            prompt.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            prompt.writeframes(struct.pack("<h", level) * 800)

    def make_router(**config: Any) -> VirtualAgentRouter:
        router = VirtualAgentRouter()
        router.load_connectors(
            {
                "connectors": {
                    "local": {
                        "class": "LocalAudioConnector",
                        "module": "connectors.local_audio_connector",
                        "config": {"audio_base_path": str(tmp_path), **config},
                    }
                }
            }
        )
        return router

    return make_router


@pytest.fixture
def open_call(transport: str) -> Callable[..., Any]:
    """Provide an in-process call that passes requests through the shared engine."""

    def connect(router: VirtualAgentRouter, org_id: str = "org-a"):
        (agent_id,) = router.get_all_available_agents(transport=transport)
        processor = ConversationProcessor(
            "diagnostic-call",
            agent_id,
            router,
            transport=transport,
            customer_org_id=org_id,
        )
        sequence = itertools.count(1)
        ids = {
            "customer_org_id": org_id,
            "conversation_id": "diagnostic-call",
            "virtual_agent_id": agent_id,
        }

        def send(message_type: str, **values: Any) -> list[dict[str, Any]]:
            if transport == "websocket":
                if message_type == "audio_input":
                    values["caller_audio_b64"] = base64.b64encode(
                        values.pop("caller_audio")
                    ).decode("ascii")
                envelope = VoiceVARequestEnvelope.model_validate(
                    {
                        "type": "VOICE_VA_REQUEST",
                        "seq": next(sequence),
                        "ts": "2026-12-16T00:00:00Z",
                        "conversation_id": ids["conversation_id"],
                        "payload": {
                            **ids,
                            "voice_va_input_type": {message_type: values},
                        },
                    }
                )
                request = request_to_protobuf(envelope)
            else:
                if message_type == "event_input":
                    values["event_type"] = EventInput.EventType.Value(
                        values["event_type"]
                    )
                elif message_type == "audio_input":
                    values["encoding"] = VoiceInput.VoiceEncoding.Value(
                        values["encoding"]
                    )
                else:
                    values["dtmf_events"] = [
                        DTMFDigits.Value(value) for value in values["dtmf_events"]
                    ]
                request = VoiceVARequest(**ids, **{message_type: values})

            responses = processor.process_request(request)
            if transport == "websocket":
                return [
                    payload
                    for response in responses
                    for payload in frame_response_payloads(
                        response, output_mode="raw_chunk"
                    )
                ]
            return [response_to_payload(response) for response in responses]

        welcome = send("event_input", event_type="SESSION_START")
        return processor, send, welcome

    return connect


def _audio(frames: list[dict[str, Any]]) -> bytes:
    return b"".join(
        base64.b64decode(prompt["audio_content_b64"])
        for frame in frames
        for prompt in frame.get("prompts", [])
        if prompt.get("audio_content_b64")
    )


def _events(frames: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [event for frame in frames for event in frame.get("output_events", [])]


def _media(frames: list[dict[str, Any]], transport: str) -> bytes:
    audio = _audio(frames)
    if transport == "websocket":
        return audio
    assert audio[:4] == b"RIFF"
    assert audio[8:12] == b"WAVE"
    _, marker, data = audio.partition(b"data")
    assert marker == b"data"
    assert struct.unpack("<I", data[:4])[0] == len(data[4:])
    return data[4:]


def _send_audio(send: Callable[..., Any], samples: bytes) -> list[dict[str, Any]]:
    return send(
        "audio_input",
        caller_audio=samples,
        encoding="MULAW_FORMAT",
        sample_rate_hertz=8000,
    )


def test_no_input_plays_an_interruptible_reprompt_and_keeps_call_open(
    router_factory: Callable[..., VirtualAgentRouter],
    open_call: Callable[..., Any],
    transport: str,
) -> None:
    processor, send, welcome = open_call(router_factory())

    reprompt = send("event_input", event_type="NO_INPUT")

    assert reprompt[-1]["response_type"] == "FINAL"
    assert reprompt[0]["prompts"][0]["is_barge_in_enabled"] is True
    assert _media(reprompt, transport) == linear16_to_mulaw(
        struct.pack("<h", _PROMPT_LEVELS["no-input"]) * 800
    )
    assert _audio(reprompt) != _audio(welcome)
    assert not _events(reprompt)
    assert not processor.can_be_deleted


@pytest.mark.parametrize("status", ["found", "unavailable"])
def test_lookup_round_trip_requires_a_matching_pending_call(
    router_factory: Callable[..., VirtualAgentRouter],
    open_call: Callable[..., Any],
    status: str,
    transport: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    router = router_factory(custom_event_demo=True)
    processor, send, welcome = open_call(router)
    _, other_call, _ = open_call(router, "org-b")
    lookup_result = {
        "event_type": "CUSTOM_EVENT",
        "name": "local_audio_lookup_result",
        "parameters": {"status": status, "extra": "demo-private-lookup-value"},
    }

    assert send("event_input", **lookup_result) == []
    request = send("dtmf_input", dtmf_events=["DTMF_DIGIT_SEVEN"])
    assert request[-1]["response_type"] == "FINAL"
    assert _audio(request) == b""
    assert _events(request) == [
        {
            "event_type": "CUSTOM_EVENT",
            "name": "local_audio_lookup_requested",
            "metadata": {"lookup": "demo"},
        }
    ]
    assert other_call("event_input", **lookup_result) == []
    assert (
        send(
            "event_input", **{**lookup_result, "parameters": {"status": "unsupported"}}
        )
        == []
    )

    with caplog.at_level(logging.DEBUG):
        reply = send("event_input", **lookup_result)

    assert reply[-1]["response_type"] == "FINAL"
    assert _media(reply, transport) == linear16_to_mulaw(
        struct.pack("<h", _PROMPT_LEVELS[f"lookup-{status}"]) * 800
    )
    assert _audio(reply) != _audio(welcome)
    assert not _events(reply)
    assert not processor.can_be_deleted
    assert "demo-private-lookup-value" not in caplog.text
    assert send("event_input", **lookup_result) == []


def test_session_end_discards_pending_lookup(
    router_factory: Callable[..., VirtualAgentRouter],
    open_call: Callable[..., Any],
) -> None:
    router = router_factory(custom_event_demo=True)
    _, send, _ = open_call(router)
    assert _events(send("dtmf_input", dtmf_events=["DTMF_DIGIT_SEVEN"]))
    assert send("dtmf_input", dtmf_events=["DTMF_DIGIT_SEVEN"]) == []

    terminal = send("event_input", event_type="SESSION_END")

    assert [event["event_type"] for event in _events(terminal)] == ["SESSION_END"]
    assert (
        send(
            "event_input",
            event_type="CUSTOM_EVENT",
            name="local_audio_lookup_result",
            parameters={"status": "found"},
        )
        == []
    )


def test_echo_preserves_the_current_call_audio_and_finishes_its_reply(
    router_factory: Callable[..., VirtualAgentRouter],
    open_call: Callable[..., Any],
    transport: str,
) -> None:
    router = router_factory(echo_caller_audio=True)
    processor, send, _ = open_call(router)
    other_processor, other_call, _ = open_call(router, "org-b")
    started = SpeechBoundarySignal("speech_started", "diagnostic-call", 8000)
    ended = SpeechBoundarySignal("speech_ended", "diagnostic-call", 8000)
    processor.speech_boundary_observer.observe = Mock(
        side_effect=[[], [started], [ended]]
    )
    other_processor.speech_boundary_observer.observe = Mock(return_value=[])
    prefix, utterance, end = b"\xab" * 320, b"\x9d" * 320, b"\xff" * 320

    assert _send_audio(send, prefix) == []
    interrupted = _send_audio(send, utterance)
    assert [event["event_type"] for event in _events(interrupted)] == ["START_OF_INPUT"]
    assert _send_audio(other_call, b"\x88" * 320) == []
    echoed = _send_audio(send, end)

    assert [event["event_type"] for event in _events(echoed)] == ["END_OF_INPUT"]
    assert [frame["response_type"] for frame in echoed].count("FINAL") == 1
    assert echoed[-1]["response_type"] == "FINAL"
    assert not processor.can_be_deleted
    if transport == "websocket":
        assert echoed[-1]["prompts"][0]["audio_content_b64"] == ""
    media = _media(echoed, transport)
    assert media.startswith(prefix + utterance)
    assert b"\x88" not in media


def test_echo_limits_pre_roll_and_utterance_size(
    router_factory: Callable[..., VirtualAgentRouter],
    open_call: Callable[..., Any],
    transport: str,
) -> None:
    processor, send, _ = open_call(router_factory(echo_caller_audio=True))
    processor.speech_boundary_observer.observe = Mock(
        side_effect=[
            [],
            [SpeechBoundarySignal("speech_started", "diagnostic-call", 8000)],
            *([] for _ in range(10)),
            [SpeechBoundarySignal("speech_ended", "diagnostic-call", 8000)],
        ]
    )

    _send_audio(send, b"\x87" * 5000)
    _send_audio(send, b"\x9d" * 320)
    for _ in range(10):
        _send_audio(send, b"\xac" * 8000)
    echoed = _send_audio(send, b"\xff" * 320)

    media = _media(echoed, transport)
    assert media.startswith(b"\x87" * 3680 + b"\x9d" * 320)
    assert len(media) == 80_000


def test_dtmf_interrupt_discards_the_interrupted_utterance(
    router_factory: Callable[..., VirtualAgentRouter],
    open_call: Callable[..., Any],
    transport: str,
) -> None:
    processor, send, _ = open_call(router_factory(echo_caller_audio=True))
    started = SpeechBoundarySignal("speech_started", "diagnostic-call", 8000)
    ended = SpeechBoundarySignal("speech_ended", "diagnostic-call", 8000)
    processor.speech_boundary_observer.observe = Mock(
        side_effect=[[started], [ended], [started], [ended]]
    )

    _send_audio(send, b"\x9d" * 320)
    assert send("event_input", event_type="START_OF_DTMF") == []
    interrupted = _send_audio(send, b"\xff" * 320)
    assert _audio(interrupted) == b""
    assert interrupted[-1]["response_type"] == "FINAL"

    _send_audio(send, b"\xa1" * 320)
    resumed = _send_audio(send, b"\xff" * 320)
    assert b"\x9d" not in _media(resumed, transport)
    assert b"\xa1" * 320 in _media(resumed, transport)


def test_diagnostics_are_opt_in_except_for_the_no_input_reprompt(
    router_factory: Callable[..., VirtualAgentRouter],
    open_call: Callable[..., Any],
) -> None:
    processor, send, _ = open_call(router_factory())
    processor.speech_boundary_observer.observe = Mock(
        side_effect=[
            [SpeechBoundarySignal("speech_started", "diagnostic-call", 8000)],
            [SpeechBoundarySignal("speech_ended", "diagnostic-call", 8000)],
        ]
    )

    assert send("dtmf_input", dtmf_events=["DTMF_DIGIT_SEVEN"]) == []
    _send_audio(send, b"\x9d" * 320)
    responses = _send_audio(send, b"\xff" * 320)

    assert [event["event_type"] for event in _events(responses)] == ["END_OF_INPUT"]
    assert _audio(responses) == b""
