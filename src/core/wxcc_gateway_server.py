"""
WxCC Gateway Server implementation.

This module implements the gRPC server that handles communication between
Webex Contact Center and the virtual agent connectors.
"""

import logging
import math
import queue
import re
import threading
import time
import uuid
from typing import Any, Callable, Dict, Iterator, Optional

import grpc

from src.generated.byova_common_pb2 import (
    DTMFDigits,
    DTMFInputConfig,
    EventInput,
    InputHandlingConfig,
    InputSpeechTimers,
    ListVARequest,
    ListVAResponse,
    OutputEvent,
    VirtualAgentInfo,
)
from src.generated.voicevirtualagent_pb2 import (
    Prompt,
    VoiceVAInputMode,
    VoiceVARequest,
    VoiceVAResponse,
)
from src.generated.voicevirtualagent_pb2_grpc import VoiceVirtualAgentServicer
from src.utils.audio_normalizer import normalize_wxcc_audio
from src.utils.handoff import normalize_handoff
from src.utils.silero_speech_boundary import (
    SileroSpeechBoundaryObserver,
    SpeechBoundarySignal,
)

from .conversation_registry import (
    ConversationConflictError,
    ConversationLease,
    ConversationRegistry,
    ConversationStore,
)
from .health_service import HealthCheckService
from .virtual_agent_router import VirtualAgentRouter

_RPC_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


def _get_upstream_rpc_id(context: Optional[grpc.ServicerContext]) -> Optional[str]:
    """Read one bounded correlation token from optional gRPC metadata."""
    metadata = context.invocation_metadata() if context is not None else ()
    rpc_ids = [value for key, value in metadata or () if key == "x-rpc-id"]
    if len(rpc_ids) == 1:
        rpc_id = rpc_ids[0]
        if isinstance(rpc_id, str) and _RPC_ID_PATTERN.fullmatch(rpc_id):
            return rpc_id
    return None


class ConversationProcessor:
    """
    Handles individual conversation processing.

    This class manages the state and processing for a single conversation,
    similar to the AudioProcessor in the Webex example.
    """

    # Event type mapping for readable logging
    EVENT_TYPE_NAMES = {
        0: "UNSPECIFIED_INPUT",
        1: "SESSION_START",
        2: "SESSION_END",
        3: "NO_INPUT",
        4: "START_OF_DTMF",
        5: "CUSTOM_EVENT",
    }

    def __init__(
        self,
        conversation_id: str,
        virtual_agent_id: str,
        router: VirtualAgentRouter,
        vad_config: Optional[Dict[str, Any]] = None,
        max_terminal_playback_seconds: float = 30.0,
        transport: str = "grpc",
        no_input_timeout_msec: int = 0,
        customer_org_id: str = "",
    ):
        self.conversation_id = conversation_id
        self._connector_scope = ({"customer_org_id": customer_org_id} if customer_org_id else {})
        self.virtual_agent_id = virtual_agent_id
        self.router = router
        self.transport = transport
        self.logger = logging.getLogger(
            f"{__name__}.ConversationProcessor.{conversation_id}"
        )
        self.start_time = time.time()
        self.session_started = False
        self.can_be_deleted = False
        self.max_terminal_playback_seconds = max(
            0.0, float(max_terminal_playback_seconds)
        )
        self.no_input_timeout_msec = no_input_timeout_msec
        self._stream_cancel_event = threading.Event()
        self._async_response_sink: Optional[Callable[[VoiceVAResponse], bool]] = None
        self._connector_response_sink: Optional[Callable[[Dict[str, Any]], bool]] = None
        self._connector_input_acknowledgement_sink: Callable[[str], None] = (
            self._handle_input_acknowledgement
        )
        self._speech_end_lock = threading.Lock()
        self._connector_end_lock = threading.Lock()
        self._connector_end_called = False
        self._audio_frames_received = 0
        self._audio_bytes_received = 0
        self._audio_peak_frame_rms = 0.0
        self._pending_speech_end_timer: Optional[threading.Timer] = None
        self._pending_speech_end_sample_rate_hertz: Optional[int] = None
        self._pending_speech_end_uses_recognition_grace = False
        self._caller_input_acknowledged = False
        self._speech_response_pending = False
        self._async_task_count = 0
        vad_settings = dict(vad_config or {})
        self.vad_fallback_sample_rate_hertz = vad_settings.get(
            "fallback_sample_rate_hertz", 8000
        )
        self.speech_end_grace_ms = min(
            2000,
            max(0, int(vad_settings.get("speech_end_grace_ms", 1000))),
        )
        self.recognition_assisted_endpointing_enabled = (
            vad_settings.get("recognition_assisted_endpointing_enabled", False) is True
        )
        self.recognition_assisted_grace_ms = min(
            self.speech_end_grace_ms,
            max(
                0,
                int(vad_settings.get("recognition_assisted_grace_ms", 200)),
            ),
        )
        self.speech_boundary_observer = SileroSpeechBoundaryObserver(
            conversation_id,
            **{
                key: value
                for key, value in vad_settings.items()
                if key
                not in {
                    "fallback_sample_rate_hertz",
                    "speech_end_grace_ms",
                    "recognition_assisted_endpointing_enabled",
                    "recognition_assisted_grace_ms",
                }
            },
        )

        self.logger.info(
            "Created conversation processor for %s with agent %s over %s",
            conversation_id,
            virtual_agent_id,
            transport,
        )

    def _configure_next_input(self, response: VoiceVAResponse) -> None:
        """Apply connector input collection semantics for this transport."""
        capability = getattr(self.router, "get_input_mode", None)
        input_mode_name = (
            capability(self.virtual_agent_id, self.transport)
            if callable(capability)
            else "INPUT_VOICE_DTMF"
        )
        if not isinstance(input_mode_name, str):
            input_mode_name = "INPUT_VOICE_DTMF"
        config_capability = getattr(self.router, "get_dtmf_input_config", None)
        default_dtmf_config = {
            "dtmf_input_length": 1,
            "inter_digit_timeout_msec": 3000,
            "termchar": "DTMF_DIGIT_POUND",
        }
        dtmf_config = (
            config_capability(self.virtual_agent_id, self.transport)
            if callable(config_capability)
            else default_dtmf_config
        )
        if not isinstance(dtmf_config, dict):
            dtmf_config = default_dtmf_config
        self._apply_input_configuration(response, input_mode_name, dtmf_config)

    def _speech_timers(self, response: VoiceVAResponse) -> InputSpeechTimers:
        """Build the speech timers, including the gRPC-only no-input value."""
        timers = InputSpeechTimers(complete_timeout_msec=5000)
        if self.transport == "grpc" and self.no_input_timeout_msec and not any(
            event.event_type in (OutputEvent.TRANSFER_TO_AGENT, OutputEvent.SESSION_END)
            for event in response.output_events
        ):
            timers.no_input_timeout_msec = self.no_input_timeout_msec
        return timers

    def _apply_input_configuration(
        self,
        response: VoiceVAResponse,
        input_mode_name: str,
        dtmf_config: Dict[str, Any],
    ) -> None:
        """Apply one validated input mode and the shared DTMF collection policy."""
        response.input_mode = VoiceVAInputMode.Value(input_mode_name)
        input_config = InputHandlingConfig(
            dtmf_config=DTMFInputConfig(
                dtmf_input_length=dtmf_config["dtmf_input_length"],
                inter_digit_timeout_msec=dtmf_config[
                    "inter_digit_timeout_msec"
                ],
                termchar=DTMFDigits.Value(dtmf_config["termchar"]),
            )
        )
        # gRPC speech timers. The WebSocket transport keeps its own
        # no_input_timeout_msec, added by the WebSocket wire adapter.
        if self.transport != "websocket":
            input_config.speech_timers.CopyFrom(self._speech_timers(response))
        response.input_handling_config.CopyFrom(input_config)

    def set_stream_cancel_event(self, cancel_event: threading.Event) -> None:
        """Attach the cancellation signal for the active WxCC request stream."""
        self._stream_cancel_event = cancel_event

    def set_async_response_sink(
        self, response_sink: Callable[[VoiceVAResponse], bool]
    ) -> None:
        """Attach the bounded stream queue used by asynchronous connector work."""

        def connector_response_sink(
            connector_response: Dict[str, Any],
        ) -> bool:
            grpc_response = self._convert_connector_response_to_grpc(connector_response)
            if grpc_response is None:
                return True
            accepted = response_sink(grpc_response)
            if accepted:
                self.logger.debug(
                    "Forwarded asynchronous connector response to WxCC for "
                    "conversation %s (response_type=%s, prompts=%d, events=%d)",
                    self.conversation_id,
                    grpc_response.response_type,
                    len(grpc_response.prompts),
                    len(grpc_response.output_events),
                )
            return accepted

        with self._speech_end_lock:
            self._async_response_sink = response_sink
            self._connector_response_sink = connector_response_sink

        self.router.set_async_response_sink(
            self.virtual_agent_id,
            self.conversation_id,
            connector_response_sink,
        )
        if self.recognition_assisted_endpointing_enabled:
            self.router.set_input_acknowledgement_sink(
                self.virtual_agent_id,
                self.conversation_id,
                self._connector_input_acknowledgement_sink,
            )

    def clear_async_response_sink(
        self, response_sink: Callable[[VoiceVAResponse], bool]
    ) -> None:
        """Detach one completed stream without clearing a newer reconnect."""
        connector_response_sink = None
        with self._speech_end_lock:
            if self._async_response_sink is response_sink:
                self._async_response_sink = None
                connector_response_sink = self._connector_response_sink
                self._connector_response_sink = None
                self._caller_input_acknowledged = False

        if connector_response_sink is not None:
            self.router.clear_async_response_sink(
                self.virtual_agent_id,
                self.conversation_id,
                connector_response_sink,
            )
            if self.recognition_assisted_endpointing_enabled:
                self.router.clear_input_acknowledgement_sink(
                    self.virtual_agent_id,
                    self.conversation_id,
                    self._connector_input_acknowledgement_sink,
                )

    def has_async_work(self) -> bool:
        """Return whether a delayed speech boundary is still being processed."""
        with self._speech_end_lock:
            return self._async_task_count > 0

    def _resume_pending_speech_end(self) -> bool:
        """Cancel a held end boundary and merge resumed speech into the turn."""
        with self._speech_end_lock:
            timer = self._pending_speech_end_timer
            if timer is None:
                return False
            self._pending_speech_end_timer = None
            self._pending_speech_end_sample_rate_hertz = None
            self._pending_speech_end_uses_recognition_grace = False
            self._caller_input_acknowledged = False
            self._async_task_count = max(0, self._async_task_count - 1)
            timer.cancel()

        self.router.route_request(
            self.virtual_agent_id,
            "resume_speech_turn",
            self.conversation_id,
        )
        self.logger.info(
            "Merged speech resumed during %dms end grace for conversation %s",
            self.speech_end_grace_ms,
            self.conversation_id,
        )
        return True

    def _build_speech_end_timer(
        self, sample_rate_hertz: int, grace_ms: int
    ) -> threading.Timer:
        """Build a cancellable delayed commit for one pause-qualified turn."""
        timer: threading.Timer

        def finalize() -> None:
            owns_timer = False
            owns_response_wait = False
            try:
                with self._speech_end_lock:
                    if self._pending_speech_end_timer is not timer:
                        return
                    owns_timer = True
                    self._pending_speech_end_timer = None
                    self._pending_speech_end_sample_rate_hertz = None
                    self._pending_speech_end_uses_recognition_grace = False
                    self._caller_input_acknowledged = False
                    if not self._speech_response_pending:
                        self._speech_response_pending = True
                        owns_response_wait = True

                self.router.route_request(
                    self.virtual_agent_id,
                    "commit_speech_turn",
                    self.conversation_id,
                )

                if not owns_response_wait:
                    self.logger.info(
                        "Extended the pending CES caller turn without another "
                        "WxCC END_OF_INPUT for conversation %s",
                        self.conversation_id,
                    )
                    return

                signal = SpeechBoundarySignal(
                    "speech_ended",
                    self.conversation_id,
                    sample_rate_hertz,
                )
                for response in self._process_speech_boundary(
                    signal,
                    speech_turn_committed=True,
                ):
                    sink = self._async_response_sink
                    if sink is None or not sink(response):
                        break
            finally:
                if owns_timer:
                    with self._speech_end_lock:
                        if owns_response_wait:
                            self._speech_response_pending = False
                        self._async_task_count = max(0, self._async_task_count - 1)

        timer = threading.Timer(grace_ms / 1000.0, finalize)
        timer.daemon = True
        return timer

    def _handle_input_acknowledgement(self, source: str) -> None:
        """Shorten a pending VAD grace after CES accepts the caller turn."""
        replacement_timer = None
        waiting_for_pause = False
        with self._speech_end_lock:
            if (
                not self.recognition_assisted_endpointing_enabled
                or self._async_response_sink is None
                or self._speech_response_pending
            ):
                return

            self._caller_input_acknowledged = True
            pending_timer = self._pending_speech_end_timer
            sample_rate_hertz = self._pending_speech_end_sample_rate_hertz
            if pending_timer is None or sample_rate_hertz is None:
                waiting_for_pause = True
            elif self._pending_speech_end_uses_recognition_grace:
                return
            else:
                pending_timer.cancel()
                replacement_timer = self._build_speech_end_timer(
                    sample_rate_hertz,
                    self.recognition_assisted_grace_ms,
                )
                self._pending_speech_end_timer = replacement_timer
                self._pending_speech_end_uses_recognition_grace = True

        if waiting_for_pause:
            self.logger.info(
                "gateway_input_acknowledged_before_vad_pause "
                "conversation_id=%s source=%s recognition_grace_ms=%d",
                self.conversation_id,
                source,
                self.recognition_assisted_grace_ms,
            )
        elif replacement_timer is not None:
            self.logger.info(
                "gateway_recognition_assisted_endpointing "
                "conversation_id=%s source=%s fallback_grace_ms=%d "
                "recognition_grace_ms=%d",
                self.conversation_id,
                source,
                self.speech_end_grace_ms,
                self.recognition_assisted_grace_ms,
            )
            replacement_timer.start()

    def _schedule_speech_end(self, sample_rate_hertz: int) -> None:
        """Hold a speech end so a natural pause can resume the same turn."""
        self.router.route_request(
            self.virtual_agent_id,
            "pause_speech_turn",
            self.conversation_id,
            self.speech_boundary_observer.end_silence_ms,
        )
        with self._speech_end_lock:
            uses_recognition_grace = (
                self.recognition_assisted_endpointing_enabled
                and self._caller_input_acknowledged
            )
            grace_ms = (
                self.recognition_assisted_grace_ms
                if uses_recognition_grace
                else self.speech_end_grace_ms
            )
            timer = self._build_speech_end_timer(sample_rate_hertz, grace_ms)
            previous = self._pending_speech_end_timer
            if previous is not None:
                previous.cancel()
                self._async_task_count = max(0, self._async_task_count - 1)
            self._pending_speech_end_timer = timer
            self._pending_speech_end_sample_rate_hertz = sample_rate_hertz
            self._pending_speech_end_uses_recognition_grace = uses_recognition_grace
            self._async_task_count += 1
        self.logger.info(
            "Holding END_OF_INPUT for %dms speech-resume grace in conversation "
            "%s (recognition_assisted=%s)",
            grace_ms,
            self.conversation_id,
            uses_recognition_grace,
        )
        timer.start()

    def _continue_pending_speech_turn(self) -> bool:
        """Start another input segment without duplicating the WxCC boundary."""
        with self._speech_end_lock:
            if not self._speech_response_pending:
                return False
            self._caller_input_acknowledged = False
        self.router.route_request(
            self.virtual_agent_id,
            "handle_speech_boundary",
            self.conversation_id,
            {
                "conversation_id": self.conversation_id,
                "virtual_agent_id": self.virtual_agent_id,
                "input_type": "speech_boundary",
                "speech_boundary": {"kind": "speech_started"},
            },
        )
        self.logger.info(
            "Continued caller speech while the CES response was pending; "
            "suppressed duplicate WxCC START_OF_INPUT for conversation %s",
            self.conversation_id,
        )
        return True

    def process_request(self, request: VoiceVARequest) -> Iterator[VoiceVAResponse]:
        """
        Process a single request and yield responses.

        Args:
            request: The gRPC request to process

        Yields:
            VoiceVAResponse messages
        """
        try:
            # Process the request based on input type
            if request.HasField("audio_input"):
                yield from self._process_audio_input(request.audio_input)
            elif request.HasField("dtmf_input"):
                yield from self._process_dtmf_input(request.dtmf_input)
            elif request.HasField("event_input"):
                yield from self._process_event_input(request.event_input)
            else:
                self.logger.warning(
                    f"Unknown input type for conversation {self.conversation_id}"
                )

        except Exception as e:
            self.logger.error(
                f"Error processing request for conversation {self.conversation_id}: {e}"
            )
            yield self._create_error_response(f"Processing error: {str(e)}")

    def _start_conversation(self) -> Iterator[VoiceVAResponse]:
        """Start the conversation."""
        try:
            # Convert request to connector format
            message_data = {
                "conversation_id": self.conversation_id,
                **self._connector_scope,
                "virtual_agent_id": self.virtual_agent_id,
                "input_type": "conversation_start",
            }

            self.logger.debug(
                f"Starting conversation with message_data: {message_data}"
            )

            # Route to connector
            connector_response = self.router.route_request(
                self.virtual_agent_id,
                "start_conversation",
                self.conversation_id,
                message_data,
            )

            self.logger.debug(
                f"Start Conversation Connector response received for {self.conversation_id}"
            )
            self.logger.debug(f"Connector response type: {type(connector_response)}")
            is_iterator = hasattr(connector_response, "__iter__") and not isinstance(
                connector_response, (dict, str, bytes)
            )
            if is_iterator:
                yield from self._iter_grpc_connector_responses(
                    connector_response,
                )
                return

            if isinstance(connector_response, dict):
                self.logger.debug(
                    f"Connector response keys: {list(connector_response.keys())}"
                )
                self.logger.debug(
                    f"Audio content present: {connector_response.get('audio_content') is not None}"
                )
                if connector_response.get("audio_content"):
                    self.logger.debug(
                        f"Audio content size: {len(connector_response.get('audio_content'))}"
                    )

            # Preserve the connector's prompt semantics for conversation start.
            # In particular, an interruptible welcome enables WxCC to collect
            # first-turn voice and DTMF while the prompt is active.
            grpc_response = self._convert_connector_response_to_grpc(
                connector_response,
                response_type=VoiceVAResponse.ResponseType.FINAL,
            )

            self.logger.debug(
                f"Start Conversation Connector response converted to gRPC format for {self.conversation_id}"
            )
            if grpc_response and hasattr(grpc_response, "prompts"):
                self.logger.debug(
                    f"gRPC response has {len(grpc_response.prompts)} prompts"
                )

            yield grpc_response

        except Exception as e:
            self.logger.error(
                f"Error starting conversation for conversation {self.conversation_id}: {e}"
            )
            import traceback

            self.logger.error(f"Traceback: {traceback.format_exc()}")
            yield self._create_error_response(f"Conversation start error: {str(e)}")

    def _process_audio_input(self, audio_input) -> Iterator[VoiceVAResponse]:
        """Process audio input."""
        try:
            self._audio_frames_received += 1
            self._audio_bytes_received += len(audio_input.caller_audio)
            if self._audio_frames_received == 1:
                self.logger.info(
                    "gateway_audio_format conversation_id=%s transport=%s "
                    "encoding=%s sample_rate_hertz=%d frame_bytes=%d",
                    self.conversation_id,
                    self.transport,
                    audio_input.encoding,
                    audio_input.sample_rate_hertz,
                    len(audio_input.caller_audio),
                )
            # Convert request to connector format
            message_data = {
                "conversation_id": self.conversation_id,
                **self._connector_scope,
                "virtual_agent_id": self.virtual_agent_id,
                "input_type": "audio",
                "audio_data": audio_input.caller_audio,
                "audio_metadata": {
                    "encoding": audio_input.encoding,
                    "sample_rate_hertz": audio_input.sample_rate_hertz,
                    "language_code": audio_input.language_code,
                },
            }

            # Route to connector
            connector_response = self.router.route_request(
                self.virtual_agent_id,
                "send_message",
                self.conversation_id,
                message_data,
            )

            yield from self._iter_grpc_connector_responses(connector_response)

            if not self.router.should_observe_speech_boundaries(
                self.virtual_agent_id, self.conversation_id
            ):
                self.logger.debug(
                    "Skipping speech-boundary observation during DTMF input for "
                    "conversation %s",
                    self.conversation_id,
                )
                return

            frame = normalize_wxcc_audio(
                audio_input.caller_audio,
                audio_input.encoding,
                audio_input.sample_rate_hertz,
                fallback_sample_rate_hertz=self.vad_fallback_sample_rate_hertz,
            )
            if frame.samples:
                frame_rms = math.sqrt(
                    sum(sample * sample for sample in frame.samples) / len(frame.samples)
                )
                self._audio_peak_frame_rms = max(self._audio_peak_frame_rms, frame_rms)
            for signal in self.speech_boundary_observer.observe(frame):
                event_type = (
                    "START_OF_INPUT"
                    if signal.kind == "speech_started"
                    else "END_OF_INPUT"
                )
                if signal.kind == "speech_started":
                    self.logger.info(
                        "gateway_caller_speech_start_detected "
                        "conversation_id=%s sample_rate_hertz=%d event_type=%s",
                        self.conversation_id,
                        signal.sample_rate_hertz,
                        event_type,
                    )
                else:
                    self.logger.info(
                        "gateway_caller_speech_end_detected "
                        "conversation_id=%s sample_rate_hertz=%d event_type=%s "
                        "vad_end_silence_ms=%d speech_end_grace_ms=%d",
                        self.conversation_id,
                        signal.sample_rate_hertz,
                        event_type,
                        self.speech_boundary_observer.end_silence_ms,
                        self.speech_end_grace_ms,
                    )
                merges_speech_pauses = (
                    self._async_response_sink is not None
                    and self.speech_end_grace_ms > 0
                    and self.router.should_merge_speech_pauses(self.virtual_agent_id)
                )
                if (
                    merges_speech_pauses
                    and signal.kind == "speech_started"
                    and self._resume_pending_speech_end()
                ):
                    continue
                if (
                    merges_speech_pauses
                    and signal.kind == "speech_started"
                    and self._continue_pending_speech_turn()
                ):
                    continue
                if signal.kind == "speech_started":
                    with self._speech_end_lock:
                        self._caller_input_acknowledged = False
                if merges_speech_pauses and signal.kind == "speech_ended":
                    self._schedule_speech_end(signal.sample_rate_hertz)
                    continue
                yield from self._process_speech_boundary(signal)

        except Exception as e:
            self.logger.error(
                f"Error processing audio input for conversation {self.conversation_id}: {e}"
            )
            yield self._create_error_response(f"Audio processing error: {str(e)}")

    def _process_speech_boundary(
        self,
        signal: SpeechBoundarySignal,
        *,
        speech_turn_committed: bool = False,
    ) -> Iterator[VoiceVAResponse]:
        """Commit one gateway speech boundary and convert connector responses."""
        event_type = (
            "START_OF_INPUT" if signal.kind == "speech_started" else "END_OF_INPUT"
        )
        boundary_event = {
            "event_type": event_type,
            "name": "" if event_type == "START_OF_INPUT" else "end_of_input",
        }
        boundary_connector_response = {
            "message_type": "silence",
            "output_events": [boundary_event],
        }
        coalesce_speech_end = (
            signal.kind == "speech_ended"
            and self.router.should_coalesce_speech_end_with_response(
                self.virtual_agent_id
            )
        )
        if coalesce_speech_end:
            # END_OF_INPUT begins the streamed response turn and therefore
            # remains open through the following audio CHUNKs. START_OF_INPUT
            # stays a standalone FINAL event so WxCC continues forwarding
            # caller audio during the bounded speech-resume grace window.
            boundary_connector_response["response_type"] = "chunk"

        if not coalesce_speech_end:
            response = self._convert_connector_response_to_grpc(
                boundary_connector_response,
            )
            if response is not None:
                yield response

        boundary_message_data = {
            "conversation_id": self.conversation_id,
            **self._connector_scope,
            "virtual_agent_id": self.virtual_agent_id,
            "input_type": "speech_boundary",
            "speech_boundary": {"kind": signal.kind},
        }
        if speech_turn_committed:
            boundary_message_data["speech_turn_committed"] = True

        boundary_response = self.router.route_request(
            self.virtual_agent_id,
            "handle_speech_boundary",
            self.conversation_id,
            boundary_message_data,
        )
        if not coalesce_speech_end:
            yield from self._iter_grpc_connector_responses(
                boundary_response, include_single_response=False
            )
            return

        self.logger.info(
            "Emitting END_OF_INPUT before the connector response stream for "
            "conversation %s",
            self.conversation_id,
        )
        response = self._convert_connector_response_to_grpc(
            boundary_connector_response,
            response_type=VoiceVAResponse.ResponseType.CHUNK,
        )
        if response is not None:
            yield response
        yield from self._iter_grpc_connector_responses(boundary_response)

    def _iter_grpc_connector_responses(
        self,
        connector_response,
        *,
        include_single_response: bool = True,
        additional_output_event: Optional[Dict[str, Any]] = None,
        delay_terminal_after_audio: bool = False,
    ) -> Iterator[VoiceVAResponse]:
        """Convert a connector response or response iterator to gRPC responses."""
        is_iterator = hasattr(connector_response, "__iter__") and not isinstance(
            connector_response, (dict, str, bytes)
        )
        if not is_iterator and not include_single_response:
            return

        responses = connector_response if is_iterator else (connector_response,)
        pending_output_event = (
            dict(additional_output_event)
            if additional_output_event is not None
            else None
        )
        pending_playback_seconds = 0.0

        for response in responses:
            if response is None:
                self.logger.debug(
                    "Skipping None response for conversation %s", self.conversation_id
                )
                continue

            if (
                delay_terminal_after_audio
                and pending_playback_seconds > 0
                and isinstance(response, dict)
                and response.get("message_type") in {"transfer", "session_end"}
            ):
                self.logger.info(
                    "Delaying terminal response %.3f seconds for CES audio "
                    "playback in conversation %s",
                    min(
                        pending_playback_seconds,
                        self.max_terminal_playback_seconds,
                    ),
                    self.conversation_id,
                )
                wait_seconds = min(
                    pending_playback_seconds,
                    self.max_terminal_playback_seconds,
                )
                if pending_playback_seconds > wait_seconds:
                    self.logger.warning(
                        "Capped terminal playback wait from %.3f to %.3f seconds "
                        "for conversation %s",
                        pending_playback_seconds,
                        wait_seconds,
                        self.conversation_id,
                    )
                if self._stream_cancel_event.wait(wait_seconds):
                    self.logger.info(
                        "Suppressed delayed terminal response after stream "
                        "cancellation for conversation %s",
                        self.conversation_id,
                    )
                    return
                pending_playback_seconds = 0.0

            if pending_output_event is not None and isinstance(response, dict):
                response = dict(response)
                output_events = list(response.get("output_events", []))
                output_events.append(pending_output_event)
                response["output_events"] = output_events
                pending_output_event = None

            if delay_terminal_after_audio and isinstance(response, dict):
                pending_playback_seconds = self._wav_playback_seconds(
                    response.get("audio_content", b"")
                )

            grpc_response = self._convert_connector_response_to_grpc(response)
            if grpc_response is not None:
                yield grpc_response

    @staticmethod
    def _wav_playback_seconds(audio_content: bytes) -> float:
        """Return playback duration for the connector's canonical WAV shape."""
        if (
            not isinstance(audio_content, bytes)
            or len(audio_content) < 44
            or audio_content[:4] != b"RIFF"
            or audio_content[8:12] != b"WAVE"
            or audio_content[36:40] != b"data"
        ):
            return 0.0

        byte_rate = int.from_bytes(audio_content[28:32], "little")
        data_size = int.from_bytes(audio_content[40:44], "little")
        if byte_rate <= 0 or data_size <= 0:
            return 0.0
        return data_size / byte_rate

    def _process_dtmf_input(self, dtmf_input) -> Iterator[VoiceVAResponse]:
        """Process DTMF input."""
        try:
            # Convert request to connector format
            message_data = {
                "conversation_id": self.conversation_id,
                **self._connector_scope,
                "virtual_agent_id": self.virtual_agent_id,
                "input_type": "dtmf",
                "dtmf_data": {
                    "dtmf_events": list(dtmf_input.dtmf_events),
                },
            }

            # Route to connector
            connector_response = self.router.route_request(
                self.virtual_agent_id,
                "send_message",
                self.conversation_id,
                message_data,
            )

            # Handle the new yield pattern from connectors
            if hasattr(connector_response, "__iter__") and not isinstance(
                connector_response, (dict, str, bytes)
            ):
                # It's a generator/iterator, yield each response
                for response in connector_response:
                    if response is not None:  # Skip None responses
                        grpc_response = self._convert_connector_response_to_grpc(
                            response, response_type=VoiceVAResponse.ResponseType.FINAL
                        )
                        if grpc_response is not None:
                            yield grpc_response
                    else:
                        self.logger.debug(
                            f"Skipping None response for conversation {self.conversation_id}"
                        )
            else:
                # It's a single response (backward compatibility)
                if connector_response is not None:  # Skip None responses
                    grpc_response = self._convert_connector_response_to_grpc(
                        connector_response,
                        response_type=VoiceVAResponse.ResponseType.FINAL,
                    )
                    if grpc_response is not None:
                        yield grpc_response
                else:
                    self.logger.debug(
                        f"Skipping None response for conversation {self.conversation_id}"
                    )

        except Exception as e:
            self.logger.error(
                f"Error processing DTMF input for conversation {self.conversation_id}: {e}"
            )
            yield self._create_error_response(f"DTMF processing error: {str(e)}")

    def _process_event_input(self, event_input) -> Iterator[VoiceVAResponse]:
        """Process event input."""
        try:
            # Log the event input details with readable event type name
            event_type_name = self.EVENT_TYPE_NAMES.get(
                event_input.event_type, f"UNKNOWN({event_input.event_type})"
            )
            self.logger.debug(
                "Received event input for conversation %s: event_type=%s",
                self.conversation_id,
                event_type_name,
            )

            # Handle SESSION_START event explicitly
            if event_input.event_type == EventInput.EventType.SESSION_START:
                if not self.session_started:
                    self.logger.debug(
                        f"Processing SESSION_START event for conversation {self.conversation_id}"
                    )
                    yield from self._start_conversation()
                    self.session_started = True
                else:
                    self.logger.warning(
                        f"SESSION_START event received but session already started for conversation {self.conversation_id}"
                    )
                return

            # Handle SESSION_END event explicitly
            if event_input.event_type == EventInput.EventType.SESSION_END:
                self.logger.info(
                    f"Processing SESSION_END event for conversation {self.conversation_id}"
                )
                # Mark conversation for cleanup
                self.can_be_deleted = True

                # End conversation with connector
                try:
                    message_data = {
                        "conversation_id": self.conversation_id,
                        "virtual_agent_id": self.virtual_agent_id,
                        "input_type": "conversation_end",
                        "termination_reason": "client_session_end",
                    }

                    # Route to connector to end conversation
                    connector_response = self._end_connector_once(message_data)

                    # If connector returns a response, convert and yield it
                    if connector_response:
                        if hasattr(connector_response, "__iter__") and not isinstance(
                            connector_response, (dict, str, bytes)
                        ):
                            # It's a generator/iterator, yield each response
                            for response in connector_response:
                                grpc_response = (
                                    self._convert_connector_response_to_grpc(response)
                                )
                                if grpc_response is not None:
                                    yield grpc_response
                        else:
                            # It's a single response (backward compatibility)
                            grpc_response = self._convert_connector_response_to_grpc(
                                connector_response
                            )
                            if grpc_response is not None:
                                yield grpc_response

                except Exception as e:
                    self.logger.warning(
                        f"Error ending conversation with connector for {self.conversation_id}: {e}"
                    )

                # Create a final response indicating session end
                va_response = VoiceVAResponse()
                va_response.response_type = VoiceVAResponse.ResponseType.FINAL

                # Add SESSION_END output event
                output_event = OutputEvent()
                output_event.event_type = OutputEvent.EventType.SESSION_END
                output_event.name = "session_ended_by_client"
                va_response.output_events.append(output_event)

                self.logger.info(
                    f"Sent SESSION_END event to WxCC for conversation {self.conversation_id} (client-initiated)"
                )
                yield va_response
                return

            # Handle other event types
            # Convert request to connector format
            message_data = {
                "conversation_id": self.conversation_id,
                **self._connector_scope,
                "virtual_agent_id": self.virtual_agent_id,
                "input_type": "event",
                "event_data": {
                    "event_type": event_input.event_type,
                    "name": event_input.name,
                    "parameters": event_input.parameters,
                },
            }

            # Route to connector
            connector_response = self.router.route_request(
                self.virtual_agent_id,
                "send_message",
                self.conversation_id,
                message_data,
            )

            # Handle the new yield pattern from connectors
            if hasattr(connector_response, "__iter__") and not isinstance(
                connector_response, (dict, str, bytes)
            ):
                # It's a generator/iterator, yield each response
                for response in connector_response:
                    if response is not None:  # Skip None responses
                        grpc_response = self._convert_connector_response_to_grpc(
                            response
                        )
                        if grpc_response is not None:
                            yield grpc_response
                    else:
                        self.logger.debug(
                            f"Skipping None response for conversation {self.conversation_id}"
                        )
            else:
                # It's a single response (backward compatibility)
                if connector_response is not None:  # Skip None responses
                    grpc_response = self._convert_connector_response_to_grpc(
                        connector_response
                    )
                    if grpc_response is not None:
                        yield grpc_response
                else:
                    self.logger.debug(
                        f"Skipping None response for conversation {self.conversation_id}"
                    )

        except Exception as e:
            self.logger.error(
                f"Error processing event input for conversation {self.conversation_id}: {e}"
            )
            yield self._create_error_response(f"Event processing error: {str(e)}")

    def _convert_connector_response_to_grpc(
        self,
        connector_response: Optional[Dict[str, Any]],
        response_type: VoiceVAResponse.ResponseType = None,
        barge_in_enabled: bool = None,
    ) -> Optional[VoiceVAResponse]:
        """Convert connector response to gRPC format with optional response type and barge-in settings."""
        try:
            # Handle None input
            if connector_response is None:
                self.logger.debug(
                    f"Received None response for conversation {self.conversation_id}"
                )
                return None

            self.logger.debug(
                f"Converting connector response to gRPC format for {self.conversation_id}"
            )
            self.logger.debug(
                "Connector response keys for %s: %s",
                self.conversation_id,
                sorted(str(key) for key in connector_response),
            )

            va_response = VoiceVAResponse()

            # Handle empty or silence responses
            if (
                not connector_response
                or connector_response.get("message_type") == "silence"
            ):
                self.logger.debug("Handling silence/empty response")

                # Check if this is a START_OF_INPUT event
                has_start_event = False
                if connector_response is not None:
                    has_start_event = any(
                        event.get("event_type") == "START_OF_INPUT"
                        for event in connector_response.get("output_events", [])
                    )

                # Always set input_handling_config as it's mandatory in the protobuf
                # For START_OF_INPUT events, we'll set minimal config to satisfy the requirement
                if has_start_event:
                    self.logger.debug(
                        "Detected START_OF_INPUT event, setting minimal input_handling_config"
                    )
                    va_response.response_type = (
                        response_type
                        if response_type is not None
                        else VoiceVAResponse.ResponseType.FINAL
                    )
                    # Set minimal input_handling_config for START_OF_INPUT events
                    va_response.input_handling_config.CopyFrom(
                        InputHandlingConfig(
                            dtmf_config=DTMFInputConfig(
                                dtmf_input_length=1,
                                inter_digit_timeout_msec=3000,
                                termchar=DTMFDigits.DTMF_DIGIT_POUND,
                            ),
                            speech_timers=self._speech_timers(va_response),
                        )
                    )
                else:
                    # For regular silence responses, use specified response type or default to FINAL
                    final_response_type = (
                        response_type
                        if response_type is not None
                        else VoiceVAResponse.ResponseType.FINAL
                    )
                    va_response.response_type = final_response_type
                    self._configure_next_input(va_response)

                # Handle output events for silence responses before returning
                if connector_response and "output_events" in connector_response:
                    for event in connector_response["output_events"]:
                        event_type = event.get("event_type")
                        if event_type in [
                            "START_OF_INPUT",
                            "END_OF_INPUT",
                            "NO_MATCH",
                            "NO_INPUT",
                            "CUSTOM_EVENT",
                        ]:
                            output_event = OutputEvent()

                            # Convert event_type string to protobuf enum
                            if event_type == "END_OF_INPUT":
                                output_event.event_type = (
                                    OutputEvent.EventType.END_OF_INPUT
                                )
                            elif event_type == "START_OF_INPUT":
                                output_event.event_type = (
                                    OutputEvent.EventType.START_OF_INPUT
                                )
                            elif event_type == "NO_MATCH":
                                output_event.event_type = OutputEvent.EventType.NO_MATCH
                            elif event_type == "NO_INPUT":
                                output_event.event_type = OutputEvent.EventType.NO_INPUT
                            elif event_type == "CUSTOM_EVENT":
                                output_event.event_type = (
                                    OutputEvent.EventType.CUSTOM_EVENT
                                )

                            # Set event name
                            output_event.name = event.get("name", "")

                            # Convert metadata dict to google.protobuf.Struct if present
                            if event.get("metadata"):
                                try:
                                    from google.protobuf import struct_pb2

                                    metadata_struct = struct_pb2.Struct()
                                    metadata_struct.update(event["metadata"])
                                    output_event.metadata.CopyFrom(metadata_struct)
                                except Exception as e:
                                    self.logger.warning(
                                        f"Failed to convert metadata for event {event_type}: {e}"
                                    )

                            va_response.output_events.append(output_event)
                            self.logger.info(
                                f"Sent {event_type} event to WxCC for conversation {self.conversation_id}"
                            )
                            self.logger.debug(
                                f"Added {event_type} event to silence response"
                            )

                return va_response

            # Create prompts
            audio_content = connector_response.get("audio_content")
            self.logger.debug(
                f"Audio content present: {audio_content is not None}, size: {len(audio_content) if audio_content else 0}"
            )

            if audio_content:
                # Use specified barge-in setting, or fall back to connector response setting
                if barge_in_enabled is not None:
                    # Use the explicitly specified barge-in setting
                    final_barge_in_enabled = barge_in_enabled
                else:
                    # Use the barge-in setting from the connector response
                    final_barge_in_enabled = connector_response.get(
                        "barge_in_enabled", True
                    )

                self.logger.debug(
                    f"Creating prompt with audio content, barge_in_enabled: {final_barge_in_enabled}"
                )
                prompt = Prompt()
                prompt.text = connector_response["text"]
                prompt.audio_content = audio_content
                prompt.is_barge_in_enabled = final_barge_in_enabled
                va_response.prompts.append(prompt)
            else:
                # For responses without audio content, still create a text prompt
                # This is important for session_end and transfer responses
                if connector_response.get("text"):
                    self.logger.debug("Creating text-only prompt")
                    prompt = Prompt()
                    prompt.text = connector_response["text"]
                    prompt.is_barge_in_enabled = connector_response.get(
                        "barge_in_enabled", False
                    )
                    va_response.prompts.append(prompt)
                else:
                    self.logger.warning(
                        "No audio content or text found in connector response"
                    )

            # Create output events
            message_type = connector_response.get("message_type", "")

            if message_type == "goodbye":
                output_event = OutputEvent()
                output_event.event_type = OutputEvent.EventType.SESSION_END
                output_event.name = "session_ended"
                va_response.output_events.append(output_event)
                self.logger.info(
                    f"Sent SESSION_END event to WxCC for conversation {self.conversation_id} (goodbye message)"
                )
                self.can_be_deleted = True
            elif message_type == "transfer":
                output_event = OutputEvent()
                output_event.event_type = OutputEvent.EventType.TRANSFER_TO_AGENT
                output_event.name = "transfer_requested"
                handoff = normalize_handoff(connector_response.get("handoff"))
                handoff_summary = handoff.get("summary")
                routing_hint = handoff.get("routing_hint")
                if handoff_summary:
                    output_event.metadata.update({"summary": handoff_summary})
                    va_response.session_summary.text = handoff_summary
                if routing_hint:
                    output_event.metadata.update({"routing_hint": routing_hint})
                if handoff_summary or routing_hint:
                    self.logger.info(
                        "Forwarded allowlisted handoff data for conversation %s "
                        "(summary_chars=%d, routing_hint_chars=%d)",
                        self.conversation_id,
                        len(handoff_summary or ""),
                        len(routing_hint or ""),
                    )
                va_response.output_events.append(output_event)
                self.logger.info(
                    f"Sent TRANSFER_TO_AGENT event to WxCC for conversation {self.conversation_id}"
                )
                self.can_be_deleted = True
            elif message_type == "session_end":
                output_event = OutputEvent()
                output_event.event_type = OutputEvent.EventType.SESSION_END
                output_event.name = "session_ended"
                va_response.output_events.append(output_event)
                self.logger.info(
                    f"Sent SESSION_END event to WxCC for conversation {self.conversation_id} (session_end message)"
                )
                self.can_be_deleted = True

            # Handle generic output events from connector responses
            if "output_events" in connector_response:
                for event in connector_response["output_events"]:
                    event_type = event.get("event_type")
                    if (
                        message_type == "transfer"
                        and event_type == "TRANSFER_TO_AGENT"
                    ):
                        # The canonical transfer above owns the sole terminal
                        # event and its allowlisted handoff metadata.
                        self.logger.warning(
                            "Ignoring duplicate TRANSFER_TO_AGENT event for "
                            "conversation %s",
                            self.conversation_id,
                        )
                        continue
                    if event_type in [
                        "START_OF_INPUT",
                        "END_OF_INPUT",
                        "NO_MATCH",
                        "NO_INPUT",
                        "CUSTOM_EVENT",
                        "SESSION_END",
                        "TRANSFER_TO_AGENT",
                    ]:
                        output_event = OutputEvent()

                        # Convert event_type string to protobuf enum
                        if event_type == "END_OF_INPUT":
                            output_event.event_type = OutputEvent.EventType.END_OF_INPUT
                        elif event_type == "START_OF_INPUT":
                            output_event.event_type = (
                                OutputEvent.EventType.START_OF_INPUT
                            )
                        elif event_type == "NO_MATCH":
                            output_event.event_type = OutputEvent.EventType.NO_MATCH
                        elif event_type == "NO_INPUT":
                            output_event.event_type = OutputEvent.EventType.NO_INPUT
                        elif event_type == "CUSTOM_EVENT":
                            output_event.event_type = OutputEvent.EventType.CUSTOM_EVENT
                        elif event_type == "SESSION_END":
                            output_event.event_type = OutputEvent.EventType.SESSION_END
                        elif event_type == "TRANSFER_TO_AGENT":
                            output_event.event_type = (
                                OutputEvent.EventType.TRANSFER_TO_AGENT
                            )

                        # Set event name
                        output_event.name = event.get("name", "")

                        # Convert metadata dict to google.protobuf.Struct if present
                        if event.get("metadata"):
                            try:
                                from google.protobuf import struct_pb2

                                metadata_struct = struct_pb2.Struct()
                                metadata_struct.update(event["metadata"])
                                output_event.metadata.CopyFrom(metadata_struct)
                            except Exception as e:
                                self.logger.warning(
                                    f"Failed to convert metadata for event {event_type}: {e}"
                                )

                        va_response.output_events.append(output_event)
                        self.logger.info(
                            f"Sent {event_type} event to WxCC for conversation {self.conversation_id}"
                        )
                        self.logger.debug(f"Added {event_type} event to gRPC response")

            # Set response type
            if response_type is not None:
                va_response.response_type = response_type
            elif connector_response and "response_type" in connector_response:
                # Convert string response type from connector to protobuf enum
                response_type_str = connector_response["response_type"]
                if response_type_str == "final":
                    va_response.response_type = VoiceVAResponse.ResponseType.FINAL
                elif response_type_str == "partial":
                    va_response.response_type = VoiceVAResponse.ResponseType.PARTIAL
                elif response_type_str == "chunk":
                    va_response.response_type = VoiceVAResponse.ResponseType.CHUNK
                else:
                    self.logger.warning(
                        f"Unknown response_type '{response_type_str}', defaulting to FINAL"
                    )
                    va_response.response_type = VoiceVAResponse.ResponseType.FINAL
            else:
                va_response.response_type = VoiceVAResponse.ResponseType.FINAL

            has_session_end_event = any(
                event.event_type == OutputEvent.EventType.SESSION_END
                for event in va_response.output_events
            )
            if has_session_end_event:
                # A server-originated SESSION_END is a terminal-only response.
                # Do not also tell WxCC to collect another voice/DTMF turn.
                # This matches Cisco's BYOVA reference response shape.
                self.can_be_deleted = True
            else:
                # Set the next input mode and handling configuration only while
                # the virtual-agent session is still active.
                self._configure_next_input(va_response)

            self.logger.debug(
                f"Final gRPC response created with {len(va_response.prompts)} prompts"
            )
            return va_response

        except Exception as e:
            self.logger.error(f"Error converting connector response to gRPC: {e}")
            import traceback

            self.logger.error(f"Traceback: {traceback.format_exc()}")
            return self._create_error_response(f"Response conversion error: {str(e)}")

    def _create_error_response(self, error_message: str) -> VoiceVAResponse:
        """Create an error response."""
        va_response = VoiceVAResponse()

        # Create prompt
        prompt = Prompt()
        prompt.text = f"I'm sorry, I encountered an error: {error_message}"
        prompt.is_barge_in_enabled = False
        va_response.prompts.append(prompt)

        # Create output event
        output_event = OutputEvent()
        output_event.event_type = OutputEvent.EventType.CUSTOM_EVENT
        output_event.name = "error_occurred"
        va_response.output_events.append(output_event)
        self.logger.info(
            f"Sent CUSTOM_EVENT (error_occurred) to WxCC for conversation {self.conversation_id}"
        )

        # Set response type
        va_response.response_type = VoiceVAResponse.ResponseType.FINAL

        try:
            self._configure_next_input(va_response)
        except Exception as error:
            # Error rendering must remain reliable even when a connector has
            # disappeared or advertises an invalid input capability.  The
            # literal fallback is schema-valid and cannot invoke connector
            # code again.
            self.logger.warning(
                "Falling back to default input configuration while rendering "
                "an error response for conversation %s: %s",
                self.conversation_id,
                error,
            )
            self._apply_input_configuration(
                va_response,
                "INPUT_VOICE_DTMF",
                {
                    "dtmf_input_length": 1,
                    "inter_digit_timeout_msec": 3000,
                    "termchar": "DTMF_DIGIT_POUND",
                },
            )

        self.logger.debug(
            f"Sending error response for conversation {self.conversation_id}"
        )
        return va_response

    def cleanup(self, termination_reason: str = "gateway_cleanup"):
        """Clean up conversation resources with a lifecycle reason."""
        with self._speech_end_lock:
            timer = self._pending_speech_end_timer
            self._pending_speech_end_timer = None
            self._pending_speech_end_sample_rate_hertz = None
            self._pending_speech_end_uses_recognition_grace = False
            self._caller_input_acknowledged = False
            self._speech_response_pending = False
            self._async_task_count = 0
        if timer is not None:
            timer.cancel()
        try:
            self._end_connector_once(
                {
                    "conversation_id": self.conversation_id,
                    "virtual_agent_id": self.virtual_agent_id,
                    "input_type": "conversation_end",
                    "termination_reason": termination_reason,
                }
            )
        except Exception as e:
            self.logger.error(
                f"Error cleaning up conversation {self.conversation_id}: {e}"
            )

        duration = time.time() - self.start_time
        self.logger.debug(
            f"Cleaned up conversation {self.conversation_id} (duration: {duration:.2f}s)"
        )

    def _end_connector_once(self, message_data: Dict[str, Any]) -> Any:
        """End the provider session at most once across all cleanup paths."""
        with self._connector_end_lock:
            if self._connector_end_called:
                return None
            self._connector_end_called = True
        self.logger.info(
            "gateway_audio_summary conversation_id=%s transport=%s "
            "frames=%d audio_bytes=%d peak_frame_rms=%.6f",
            self.conversation_id,
            self.transport,
            self._audio_frames_received,
            self._audio_bytes_received,
            self._audio_peak_frame_rms,
        )
        try:
            return self.router.route_request(
                self.virtual_agent_id,
                "end_conversation",
                self.conversation_id,
                {**message_data, **self._connector_scope},
            )
        except Exception:
            # A failed provider termination is still a consumed cleanup attempt;
            # retrying from another transport callback risks duplicate effects.
            raise


class WxCCGatewayServer(VoiceVirtualAgentServicer):
    """
    WxCC Gateway Server implementation.

    This class implements the VoiceVirtualAgentServicer interface to handle
    gRPC requests from Webex Contact Center and route them to appropriate
    virtual agent connectors.
    """

    def __init__(
        self,
        router: VirtualAgentRouter,
        vad_config: Optional[Dict[str, Any]] = None,
        max_terminal_playback_seconds: float = 30.0,
        request_queue_maxsize: int = 100,
        response_queue_maxsize: int = 100,
        conversation_registry: Optional[ConversationRegistry] = None,
        no_input_timeout_msec: int = 0,
    ) -> None:
        """
        Initialize the WxCC Gateway Server.

        Args:
            router: VirtualAgentRouter instance for routing requests to connectors
            vad_config: Gateway-owned voice activity detection settings.
            request_queue_maxsize: Maximum caller requests buffered per stream.
            response_queue_maxsize: Maximum gateway responses buffered per stream.
            no_input_timeout_msec: WxCC no-input timer for gRPC responses
                that collect caller input. Zero omits the timer.
        """
        if type(no_input_timeout_msec) is not int or not (
            0 <= no_input_timeout_msec <= 2_147_483_647
        ):
            raise ValueError(
                "gateway.no_input_timeout_msec must be an integer between 0 and 2147483647"
            )
        self.router = router
        self.no_input_timeout_msec = no_input_timeout_msec
        self.vad_config = vad_config or {}
        self.max_terminal_playback_seconds = max_terminal_playback_seconds
        self.request_queue_maxsize = self._positive_queue_size(
            request_queue_maxsize, "request_queue_maxsize"
        )
        self.response_queue_maxsize = self._positive_queue_size(
            response_queue_maxsize, "response_queue_maxsize"
        )
        self.logger = logging.getLogger(__name__)

        # Conversation identity includes the customer org. Legacy string reads
        # remain supported while unambiguous for monitoring and integrations.
        self.conversations: ConversationStore[ConversationProcessor] = (
            ConversationStore()
        )
        self.conversation_registry = conversation_registry or ConversationRegistry()

        # Connection tracking for monitoring
        self.connection_events = []

        # Health check service with router for real health monitoring
        self.health_service = HealthCheckService(self.router)

        self.logger.info("WxCCGatewayServer initialized")

    @staticmethod
    def _positive_queue_size(value: int, name: str) -> int:
        """Return a validated bounded stream queue size."""
        queue_size = int(value)
        if queue_size <= 0:
            raise ValueError(f"{name} must be greater than zero")
        return queue_size

    def shutdown(self):
        """Gracefully shut down the server and cleanup conversations."""
        self.logger.info("Shutting down WxCCGatewayServer...")

        # Clean up all active conversations
        for conversation_id in list(self.conversations.keys()):
            self._cleanup_conversation(
                conversation_id, termination_reason="gateway_shutdown"
            )

        self.logger.info("WxCCGatewayServer shutdown complete")

    def _cleanup_conversation(
        self,
        conversation_id,
        termination_reason: str = "gateway_cleanup",
    ):
        """Clean up a specific conversation."""
        if conversation_id in self.conversations:
            try:
                self.conversations[conversation_id].cleanup(termination_reason)
            except Exception as e:
                self.logger.warning(
                    f"Error cleaning up conversation {conversation_id}: {e}"
                )
            finally:
                del self.conversations[conversation_id]
                if isinstance(conversation_id, tuple):
                    self.conversation_registry.release_key(conversation_id)

    def add_connection_event(
        self, event_type: str, conversation_id: str, agent_id: str, **kwargs
    ) -> None:
        """
        Add a connection event for monitoring.

        Args:
            event_type: Type of event (start, message, end)
            conversation_id: Conversation identifier
            agent_id: Agent identifier
            **kwargs: Additional event data
        """
        event = {
            "event_type": event_type,
            "conversation_id": conversation_id,
            "agent_id": agent_id,
            "timestamp": time.time(),
            **kwargs,
        }
        self.connection_events.append(event)

        # Keep only the last 100 events
        if len(self.connection_events) > 100:
            self.connection_events.pop(0)

        self.logger.debug(
            f"Added connection event: {event_type} for conversation {conversation_id}"
        )

    def get_health_status(self) -> Dict[str, Any]:
        """Get basic health status."""
        return self.health_service.get_overall_health()

    def get_connection_events(self) -> list:
        """
        Get connection events for monitoring.

        Returns:
            List of connection events
        """
        return self.connection_events.copy()

    def get_active_conversations(self) -> Dict[str, Dict[str, Any]]:
        """
        Get current active conversations for monitoring.

        Returns:
            Dictionary of active conversations
        """
        active_conversations = {}
        for (customer_org_id, conversation_id), processor in self.conversations.items():
            display_id = (
                conversation_id
                if not customer_org_id
                else f"{customer_org_id}:{conversation_id}"
            )
            active_conversations[display_id] = {
                "agent_id": processor.virtual_agent_id,
                "conversation_id": processor.conversation_id,
                "customer_org_id": customer_org_id,
                "transport": "grpc",
                "session_started": processor.session_started,
                "can_be_deleted": processor.can_be_deleted,
                "start_time": processor.start_time,
            }
        return active_conversations

    def ListVirtualAgents(
        self, request: ListVARequest, context: grpc.ServicerContext
    ) -> ListVAResponse:
        """
        List all available virtual agents.

        This method returns a list of all virtual agents that are available
        through the configured connectors.

        Args:
            request: ListVARequest containing customer org ID and other parameters
            context: gRPC context for the request

        Returns:
            ListVAResponse containing all available virtual agents
        """
        try:
            self.logger.debug("ListVirtualAgents called")

            # Get all available agents from the router
            available_agents = self.router.get_all_available_agents(transport="grpc")

            # Build the response
            virtual_agents = []
            for i, full_agent_id in enumerate(available_agents):
                # The full_agent_id includes the connector prefix (e.g., "aws_lex_connector: Bot Name")
                # Extract just the agent name for display
                if ": " in full_agent_id:
                    agent_name = full_agent_id.split(": ", 1)[1]
                else:
                    agent_name = full_agent_id

                agent_info = VirtualAgentInfo(
                    virtual_agent_id=full_agent_id,  # Use the full agent ID for routing
                    virtual_agent_name=agent_name,  # Use the extracted name for display
                    is_default=(i == 0),  # First agent is default
                    attributes={},
                )
                virtual_agents.append(agent_info)

            response = ListVAResponse(virtual_agents=virtual_agents)

            self.logger.debug(
                f"ListVirtualAgents: Returning {len(virtual_agents)} agents"
            )
            return response

        except Exception as e:
            self.logger.error(f"Error in ListVirtualAgents: {e}")
            context.set_code(grpc.StatusCode.INTERNAL)
            context.set_details(f"Internal server error: {str(e)}")
            return ListVAResponse()

    def ProcessCallerInput(
        self,
        request_iterator: Iterator[VoiceVARequest],
        context: grpc.ServicerContext,
    ) -> Iterator[VoiceVAResponse]:
        """
        Process caller input in a bidirectional streaming RPC.

        This method handles real-time communication between the caller and
        virtual agent, processing audio, DTMF, and event inputs.

        Args:
            request_iterator: Iterator of VoiceVARequest messages
            context: gRPC context for the stream

        Yields:
            VoiceVAResponse messages containing agent responses
        """
        conversation_id = None
        customer_org_id = None
        agent_id = None
        processor = None
        conversation_key = None
        lease: Optional[ConversationLease] = None
        stream_id = uuid.uuid4().hex
        upstream_rpc_id = _get_upstream_rpc_id(context)
        stream_cancel_event = threading.Event()
        request_reader_done = threading.Event()
        request_processor_done = threading.Event()
        request_queue: queue.Queue[VoiceVARequest] = queue.Queue(
            maxsize=self.request_queue_maxsize
        )
        response_queue: queue.Queue[VoiceVAResponse] = queue.Queue(
            maxsize=self.response_queue_maxsize
        )
        state = {"stream_end_reason": "client_half_close"}
        state_lock = threading.Lock()

        def wake_stream() -> None:
            stream_cancel_event.set()

        if context:
            context.add_callback(wake_stream)

        def set_stream_end_reason(reason: str) -> None:
            """Record lifecycle outcomes without losing a terminal decision."""
            with state_lock:
                current_reason = state["stream_end_reason"]
                if current_reason == "server_terminal":
                    return
                if reason == "server_terminal" or current_reason == "client_half_close":
                    state["stream_end_reason"] = reason

        def enqueue_request(request: VoiceVARequest) -> bool:
            while not stream_cancel_event.is_set():
                try:
                    request_queue.put(request, timeout=0.25)
                    return not stream_cancel_event.is_set()
                except queue.Full:
                    continue
            return False

        def enqueue_response(response: VoiceVAResponse) -> bool:
            while not stream_cancel_event.is_set():
                try:
                    response_queue.put(response, timeout=0.25)
                    return not stream_cancel_event.is_set()
                except queue.Full:
                    continue
            return False

        def read_requests() -> None:
            """Read WxCC input independently of connector response production."""
            try:
                for request in request_iterator:
                    if not enqueue_request(request):
                        return
            except grpc.RpcError as error:
                if error.code() == grpc.StatusCode.CANCELLED:
                    set_stream_end_reason("client_cancelled")
                else:
                    set_stream_end_reason("stream_error")
                    self.logger.error(
                        "Error reading ProcessCallerInput stream: %s", error
                    )
                    context.set_code(grpc.StatusCode.INTERNAL)
                    context.set_details(f"Stream error: {str(error)}")
            except Exception as error:
                set_stream_end_reason("stream_error")
                self.logger.error("Error reading ProcessCallerInput stream: %s", error)
                context.set_code(grpc.StatusCode.INTERNAL)
                context.set_details(f"Stream error: {str(error)}")
            finally:
                request_reader_done.set()

        def process_requests() -> None:
            """Process caller requests in order and enqueue outbound responses."""
            nonlocal \
                conversation_id, \
                customer_org_id, \
                agent_id, \
                processor, \
                conversation_key, \
                lease
            try:
                while True:
                    if stream_cancel_event.is_set():
                        break
                    try:
                        request = request_queue.get(timeout=0.25)
                    except queue.Empty:
                        if request_reader_done.is_set():
                            break
                        continue

                    # Extract conversation and agent information from the first request
                    if conversation_id is None:
                        conversation_id = request.conversation_id
                        customer_org_id = request.customer_org_id
                        agent_id = request.virtual_agent_id

                        # Use default agent if none specified
                        if not agent_id:
                            available_agents = self.router.get_all_available_agents(
                                transport="grpc"
                            )
                            if available_agents:
                                agent_id = available_agents[0]
                                self.logger.debug(
                                    "No agent_id specified, using default: %s",
                                    agent_id,
                                )
                            else:
                                context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                                context.set_details("No virtual agents available")
                                return

                        try:
                            self.router.get_connector_for_agent(
                                agent_id, transport="grpc"
                            )
                        except ValueError:
                            self.logger.error("Agent not found: %s", agent_id)
                            context.set_code(grpc.StatusCode.NOT_FOUND)
                            context.set_details(f"Agent not found: {agent_id}")
                            return

                        conversation_key = self.conversation_registry.key(
                            customer_org_id, conversation_id
                        )
                        if conversation_key in self.conversations:
                            existing_processor = self.conversations[conversation_key]
                            if existing_processor.virtual_agent_id != agent_id:
                                context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                                context.set_details(
                                    "virtual_agent_id does not match the existing "
                                    "conversation"
                                )
                                return
                        try:
                            lease = self.conversation_registry.acquire(
                                customer_org_id=customer_org_id,
                                conversation_id=conversation_id,
                                transport="grpc",
                                agent_id=agent_id,
                                connection_id=stream_id,
                                allow_transport_reconnect=True,
                            )
                        except ConversationConflictError:
                            context.set_code(grpc.StatusCode.ALREADY_EXISTS)
                            context.set_details(
                                "conversation is already owned by another connection"
                            )
                            return

                        self.logger.info(
                            "wxcc_rpc_started conversation_id=%r stream_id=%s "
                            "upstream_rpc_id=%s",
                            conversation_id,
                            stream_id,
                            upstream_rpc_id,
                        )

                        if conversation_key not in self.conversations:
                            processor = ConversationProcessor(
                                conversation_id,
                                agent_id,
                                self.router,
                                self.vad_config,
                                self.max_terminal_playback_seconds,
                                no_input_timeout_msec=self.no_input_timeout_msec,
                                customer_org_id=customer_org_id,
                            )
                            self.conversations[conversation_key] = processor
                            self.add_connection_event(
                                "start", conversation_id, agent_id
                            )
                            self.logger.debug(
                                "Created new conversation processor for %s",
                                conversation_id,
                            )
                        else:
                            processor = self.conversations[conversation_key]
                            if processor.virtual_agent_id != agent_id:
                                self.logger.error(
                                    "Rejected conversation %s reconnection with "
                                    "agent %s; existing agent is %s",
                                    conversation_id,
                                    agent_id,
                                    processor.virtual_agent_id,
                                )
                                context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                                context.set_details(
                                    "virtual_agent_id does not match the existing "
                                    "conversation"
                                )
                                return
                            agent_id = processor.virtual_agent_id
                            self.logger.debug(
                                "Using existing conversation processor for %s",
                                conversation_id,
                            )

                        processor.set_stream_cancel_event(stream_cancel_event)
                        processor.set_async_response_sink(enqueue_response)

                    if request.HasField("audio_input"):
                        self.logger.debug(
                            "Processing audio input for conversation %s",
                            conversation_id,
                        )
                    elif request.HasField("dtmf_input"):
                        self.logger.debug(
                            "Processing DTMF input for conversation %s",
                            conversation_id,
                        )
                    elif request.HasField("event_input"):
                        event_type_name = ConversationProcessor.EVENT_TYPE_NAMES.get(
                            request.event_input.event_type,
                            f"UNKNOWN({request.event_input.event_type})",
                        )
                        self.logger.debug(
                            "Processing event input for conversation %s: %s",
                            conversation_id,
                            event_type_name,
                        )
                    else:
                        self.logger.warning(
                            "Unknown input type for conversation %s",
                            conversation_id,
                        )

                    for response in processor.process_request(request):
                        if not enqueue_response(response):
                            return

                    self.add_connection_event("message", conversation_id, agent_id)
                    if processor.can_be_deleted:
                        set_stream_end_reason("server_terminal")
                        return

            except grpc.RpcError as error:
                if error.code() == grpc.StatusCode.CANCELLED:
                    set_stream_end_reason("client_cancelled")
                else:
                    set_stream_end_reason("stream_error")
                    self.logger.error(
                        "Error processing ProcessCallerInput stream: %s", error
                    )
                    context.set_code(grpc.StatusCode.INTERNAL)
                    context.set_details(f"Stream error: {str(error)}")
            except Exception as error:
                set_stream_end_reason("stream_error")
                self.logger.error(
                    "Error processing ProcessCallerInput stream: %s", error
                )
                context.set_code(grpc.StatusCode.INTERNAL)
                context.set_details(f"Stream error: {str(error)}")
            finally:
                request_processor_done.set()

        request_processor_thread = threading.Thread(
            target=process_requests,
            name="wxcc-request-processor",
            daemon=True,
        )
        request_reader_thread = threading.Thread(
            target=read_requests,
            name="wxcc-request-reader",
            daemon=True,
        )
        request_processor_thread.start()
        request_reader_thread.start()

        try:
            while True:
                try:
                    response = response_queue.get(timeout=0.25)
                except queue.Empty:
                    if stream_cancel_event.is_set():
                        break
                    if (
                        request_processor_done.is_set()
                        and response_queue.empty()
                        and (processor is None or not processor.has_async_work())
                    ):
                        break
                    continue

                if stream_cancel_event.is_set():
                    self.logger.debug(
                        "Suppressing queued response after stream cancellation "
                        "for conversation %s",
                        conversation_id,
                    )
                    break

                terminal_events = [
                    event
                    for event in response.output_events
                    if event.event_type
                    in {
                        OutputEvent.EventType.SESSION_END,
                        OutputEvent.EventType.TRANSFER_TO_AGENT,
                    }
                ]
                for terminal_event in terminal_events:
                    outcome = (
                        "SESSION_END"
                        if terminal_event.event_type
                        == OutputEvent.EventType.SESSION_END
                        else "TRANSFER_TO_AGENT"
                    )
                    self.add_connection_event(
                        "terminal",
                        conversation_id,
                        agent_id,
                        outcome=outcome,
                        name=terminal_event.name,
                    )
                    self.logger.info(
                        "wxcc_terminal_output conversation_id=%s agent_id=%s "
                        "outcome=%s name=%s",
                        conversation_id,
                        agent_id,
                        outcome,
                        terminal_event.name,
                    )

                yield response
                if terminal_events:
                    set_stream_end_reason("server_terminal")
                    self.logger.info(
                        "Completing WxCC response stream after terminal response "
                        "for conversation %s",
                        conversation_id,
                    )
                    stream_cancel_event.set()
                    break
        finally:
            stream_cancel_event.set()
            request_reader_thread.join(timeout=2.0)
            request_processor_thread.join(timeout=2.0)
            for thread in (request_reader_thread, request_processor_thread):
                if thread.is_alive():
                    self.logger.error(
                        "wxcc_stream_thread_join_timeout conversation_id=%s thread=%s",
                        conversation_id,
                        thread.name,
                    )
            if processor is not None:
                processor.clear_async_response_sink(enqueue_response)
            if context and not context.is_active():
                set_stream_end_reason("client_cancelled")
            if lease is not None:
                self.logger.info(
                    "wxcc_rpc_finished conversation_id=%r stream_id=%s "
                    "upstream_rpc_id=%s reason=%s",
                    conversation_id,
                    stream_id,
                    upstream_rpc_id,
                    state["stream_end_reason"],
                )

            # WxCC normally half-closes one request RPC and reconnects with the
            # same conversation ID for subsequent caller input. Preserve the
            # processor and vendor session across that continuation boundary.
            # Connector opt-in applies only to cancellation and actual request
            # stream failures, where no continuation is expected.
            if conversation_key and conversation_key in self.conversations:
                processor = self.conversations[conversation_key]
                agent_id = processor.virtual_agent_id
                cleanup_on_stream_end = (
                    not processor.can_be_deleted
                    and state["stream_end_reason"] != "client_half_close"
                    and self.router.should_cleanup_on_client_stream_end(agent_id)
                    is True
                )
                if processor.can_be_deleted or cleanup_on_stream_end:
                    termination_reason = (
                        "completed"
                        if processor.can_be_deleted
                        else state["stream_end_reason"]
                    )
                    self.logger.debug(
                        "Cleaning up conversation %s (reason=%s)",
                        conversation_id,
                        termination_reason,
                    )
                    self._cleanup_conversation(
                        conversation_key, termination_reason=termination_reason
                    )
                    self.add_connection_event(
                        "end", conversation_id, agent_id, reason=termination_reason
                    )
                else:
                    if lease is not None:
                        self.conversation_registry.deactivate(lease)
                    self.logger.debug(
                        f"Keeping conversation {conversation_id} active for potential reconnection"
                    )
            elif lease is not None:
                self.conversation_registry.release(lease)
