"""
Local Audio Connector implementation.

This connector simulates a virtual agent by playing local audio files.
It's useful for testing and development purposes.
"""

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from src.generated.byova_common_pb2 import DTMFDigits, EventInput
from src.generated.voicevirtualagent_pb2 import VoiceInput

from ..utils.audio_buffer import AudioBuffer
from ..utils.audio_recorder import AudioRecorder
from ..utils.audio_utils import AudioConverter
from ..utils.telephony_audio import G711MulawOutputConverter, mulaw_to_linear16
from .i_vendor_connector import EventTypes, IVendorConnector

_ECHO_PREROLL_BYTES = 4_000
_ECHO_MAX_BYTES = 80_000
_LOOKUP_REQUEST = "local_audio_lookup_requested"
_LOOKUP_RESULT = "local_audio_lookup_result"
_LOOKUP_PROMPTS = {
    "found": ("lookup_found", "lookup-found.wav", "The sample lookup succeeded."),
    "unavailable": (
        "lookup_unavailable", "lookup-unavailable.wav", "The sample lookup is unavailable."
    ),
}


@dataclass
class _DiagnosticSession:
    """In-memory state belonging to one organization and conversation."""

    audio: bytearray = field(default_factory=bytearray)
    speaking: bool = False
    converter: G711MulawOutputConverter | None = None
    source_format: tuple[int, int] | None = None
    lookup_pending: bool = False

    def reset_audio(self) -> None:
        """Discard this turn while keeping the diagnostic session."""
        self.audio.clear()
        self.speaking = False
        self.converter = None
        self.source_format = None


class LocalAudioConnector(IVendorConnector):
    """
    Local audio connector for testing and development.

    This connector simulates a virtual agent by playing local audio files
    from the audio directory. It's useful for testing the gateway without
    requiring an actual vendor integration.
    """

    def __init__(self, config: Dict[str, Any]) -> None:
        """
        Initialize the local audio connector.

        Args:
            config: Configuration dictionary containing:
                   - 'audio_base_path': Base path to audio directory (optional)
                   - 'agent_id': Custom agent ID (optional, defaults to "Local Playback")
                   - 'record_caller_audio': Whether to record caller audio (optional, defaults to False)
                   - 'audio_recording': Dictionary with audio recording configuration:
                     - 'output_dir': Directory to save recorded audio (optional, defaults to "logs")
        """
        self.agent_id = config.get("agent_id", "Local Playback")
        self.audio_base_path = Path(config.get("audio_base_path", "audio"))

        # Ensure audio directory exists
        self.audio_base_path.mkdir(exist_ok=True)

        # Set up logging
        self.logger = logging.getLogger(__name__)

        # Initialize audio converter for WXCC compatibility
        self.audio_converter = AudioConverter(self.logger)

        # Audio recording configuration
        self.record_caller_audio = config.get("record_caller_audio", False)
        self.audio_recorders = {}  # Dictionary to store audio recorders by conversation ID
        self.echo_caller_audio = config.get("echo_caller_audio") is True
        self.custom_event_demo = config.get("custom_event_demo") is True
        self._diagnostic_sessions: dict[tuple[str, str], _DiagnosticSession] = {}

        # Get audio recording configuration
        self.audio_recording_config = config.get("audio_recording", {})

        if self.record_caller_audio:
            self.logger.info("Caller audio recording is enabled")

        # Audio file mappings for different scenarios
        self.audio_files = config.get(
            "audio_files",
            {
                "welcome": "welcome.wav",
                "transfer": "transferring.wav",
                "goodbye": "goodbye.wav",
                "error": "error.wav",
                "default": "default_response.wav",
            },
        )

        self.logger.info(
            f"LocalAudioConnector initialized with audio path: {self.audio_base_path}"
        )

    def get_available_agents(self) -> List[str]:
        """
        Get available virtual agent IDs.

        Returns:
            List containing the local playback agent ID with connector prefix
        """
        return [f"Local Audio: {self.agent_id}"]

    def get_supported_transports(self) -> frozenset[str]:
        """Expose the deterministic test connector over both gateway protocols."""
        return frozenset({"grpc", "websocket"})

    def get_websocket_output_mode(self) -> str:
        """Stream prompts as headerless chunks with config on the first frame."""
        return "raw_chunk"

    def should_cleanup_on_client_stream_end(self) -> bool:
        """Release diagnostic state after a cancelled or failed gRPC stream."""
        return self.echo_caller_audio or self.custom_event_demo

    def should_coalesce_speech_end_with_response(self) -> bool:
        """Keep the audio reply open after the end-of-input event."""
        return self.echo_caller_audio

    def get_input_mode(self, transport: str) -> str:
        """Accept voice and DTMF on both gateway transports."""
        del transport
        return "INPUT_VOICE_DTMF"

    def get_dtmf_input_config(self, transport: str) -> Dict[str, Any]:
        """Collect the connector's single-digit menu actions immediately."""
        if transport == "websocket":
            return {
                "dtmf_input_length": 1,
                "inter_digit_timeout_msec": 5000,
                "termchar": "DTMF_DIGIT_POUND",
            }
        return super().get_dtmf_input_config(transport)

    def start_conversation(
        self, conversation_id: str, request_data: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Start a virtual agent conversation.

        Args:
            conversation_id: Unique identifier for the conversation
            request_data: Initial request data

        Returns:
            Dictionary containing welcome message and audio file
        """
        self.logger.info(f"Starting conversation {conversation_id}")

        if self.echo_caller_audio or self.custom_event_demo:
            key = (request_data.get("customer_org_id", ""), conversation_id)
            self._diagnostic_sessions[key] = _DiagnosticSession()

        # Initialize audio recorder for this conversation if recording is enabled
        if self.record_caller_audio:
            self._init_audio_recorder(conversation_id)

        # Get welcome audio file
        welcome_audio = self.audio_files.get("welcome", "welcome.wav")
        audio_path = self.audio_base_path / welcome_audio

        # Convert audio file to WXCC-compatible format
        try:
            audio_bytes = self._convert_audio_to_wxcc_format(audio_path)
        except Exception as e:
            self.logger.error(f"Error converting welcome audio file {audio_path}: {e}")
            audio_bytes = b""

        return {
            "audio_content": audio_bytes,
            "text": "Hello, welcome to the webex contact center voice virtual agent gateway. How can I help you today?",
            "conversation_id": conversation_id,
            "agent_id": self.agent_id,
            "message_type": "welcome",
            # WxCC activates caller input collection from the response prompt.
            # Keep the welcome interruptible so voice and DTMF are accepted on
            # the first input turn, matching the official simulator contract.
            "barge_in_enabled": True,
        }

    def send_message(self, conversation_id: str, message_data: Dict[str, Any]) -> Iterator[Optional[Dict[str, Any]]]:
        """
        Send a message to the local audio connector and get a response.

        Args:
            conversation_id: Active conversation identifier
            message_data: Message data containing input (audio, text, or events)

        Returns:
            Iterator yielding responses from the local audio connector.
            Yield None when no response is needed.
        """
        self.logger.info(f"Processing message for conversation {conversation_id}, input_type: {message_data.get('input_type')}")


        # Log relevant parts of message_data without audio bytes
        log_data = {
            "conversation_id": message_data.get("conversation_id"),
            "virtual_agent_id": message_data.get("virtual_agent_id"),
            "input_type": message_data.get("input_type"),
        }
        self.logger.debug(f"Message data for conversation {conversation_id}: {log_data}")

        # Handle conversation start events
        if message_data.get("input_type") == "conversation_start":
            yield self.handle_conversation_start(conversation_id, message_data, self.logger)
            return

        # Handle DTMF input
        if message_data.get("input_type") == "dtmf":
            response = self._handle_dtmf_input(conversation_id, message_data)
            if response is not None:
                yield response
            return

        # Handle event input
        if message_data.get("input_type") == "event":
            response = self._handle_local_event(conversation_id, message_data)
            if response is not None:
                yield response
            return

        # Handle audio input
        if message_data.get("input_type") == "audio":
            yield from self._handle_audio_input(conversation_id, message_data)
            return

        # Handle unrecognized input
        response = self.handle_unrecognized_input(conversation_id, message_data, self.logger)
        if response is not None:
            yield response

    def _handle_dtmf_input(self, conversation_id: str, message_data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """
        Handle DTMF input for the local audio connector.

        Args:
            conversation_id: Conversation identifier
            message_data: Message data containing DTMF input

        Returns:
            Response based on DTMF input, or None if no response is needed
        """
        dtmf_data = message_data.get("dtmf_data", {})
        dtmf_events = dtmf_data.get("dtmf_events", [])
        session = self._get_diagnostic_session(conversation_id, message_data)
        if session is not None:
            session.reset_audio()
            if self.custom_event_demo and dtmf_events == [DTMFDigits.DTMF_DIGIT_SEVEN]:
                if session.lookup_pending:
                    return None
                session.lookup_pending = True
                return self.create_response(
                    conversation_id=conversation_id,
                    output_events=[
                        self.create_output_event(
                            EventTypes.CUSTOM_EVENT, _LOOKUP_REQUEST, {"lookup": "demo"}
                        )
                    ],
                )
        if dtmf_events:
            self.logger.info(
                "Received %d DTMF control digit(s) for conversation %s",
                len(dtmf_events),
                conversation_id,
            )

            # Check if user entered '5' for transfer
            if len(dtmf_events) == 1 and dtmf_events[0] == 5:  # DTMF_DIGIT_FIVE = 5
                self.logger.info(
                    f"Transfer requested by user for conversation {conversation_id}"
                )

                # Get transfer audio file
                transfer_audio = self.audio_files.get(
                    "transfer", "transferring.wav"
                )
                audio_path = self.audio_base_path / transfer_audio

                # Convert audio file to WXCC-compatible format
                try:
                    audio_bytes = self._convert_audio_to_wxcc_format(audio_path)
                except Exception as e:
                    self.logger.error(
                        f"Error converting transfer audio file {audio_path}: {e}"
                    )
                    audio_bytes = b""

                # Return transfer response
                return self.create_response(
                    conversation_id=conversation_id,
                    message_type="transfer",
                    text="Transferring you to an agent. Please wait.",
                    audio_content=audio_bytes,
                    barge_in_enabled=False
                )

            # Check if user entered '6' for goodbye
            elif (
                len(dtmf_events) == 1 and dtmf_events[0] == 6
            ):  # DTMF_DIGIT_SIX = 6
                self.logger.info(
                    f"Goodbye requested by user for conversation {conversation_id}"
                )

                # Get goodbye audio file
                goodbye_audio = self.audio_files.get("goodbye", "goodbye.wav")
                audio_path = self.audio_base_path / goodbye_audio

                # Convert audio file to WXCC-compatible format
                try:
                    audio_bytes = self._convert_audio_to_wxcc_format(audio_path)
                except Exception as e:
                    self.logger.error(
                        f"Error converting goodbye audio file {audio_path}: {e}"
                    )
                    audio_bytes = b""

                # Return goodbye response
                return self.create_response(
                    conversation_id=conversation_id,
                    message_type="goodbye",
                    text="Thank you for calling. Goodbye!",
                    audio_content=audio_bytes,
                    barge_in_enabled=False
                )

        # Return None for unrecognized DTMF inputs (no response needed)
        self.logger.debug(
            "Unrecognized DTMF input for conversation %s (%d digit(s)); returning None",
            conversation_id,
            len(dtmf_events),
        )
        return None

    def _get_diagnostic_session(
        self, conversation_id: str, message_data: Dict[str, Any]
    ) -> _DiagnosticSession | None:
        """Look up diagnostic state without creating it for stray requests."""
        return self._diagnostic_sessions.get(
            (message_data.get("customer_org_id", ""), conversation_id)
        )

    def _diagnostic_prompt(
        self, conversation_id: str, key: str, default_file: str, text: str
    ) -> Dict[str, Any]:
        """Load a diagnostic prompt using the existing transport audio format."""
        audio_path = self.audio_base_path / self.audio_files.get(key, default_file)
        try:
            audio = self._convert_audio_to_wxcc_format(audio_path)
        except (OSError, ValueError):
            self.logger.warning("Local Audio prompt could not be loaded: %s", key)
            audio = b""
        return self.create_response(
            conversation_id=conversation_id,
            message_type="diagnostic_prompt",
            audio_content=audio,
            text=text,
            barge_in_enabled=True,
        )

    def _handle_local_event(
        self, conversation_id: str, message_data: Dict[str, Any]
    ) -> Dict[str, Any] | None:
        """Reprompt after silence and handle the optional synthetic lookup."""
        event = message_data.get("event_data", {})
        event_type = event.get("event_type")
        session = self._get_diagnostic_session(conversation_id, message_data)
        if event_type == EventInput.EventType.NO_INPUT:
            if session is not None:
                session.reset_audio()
            return self._diagnostic_prompt(
                conversation_id, "no_input", "no-input.wav",
                "I didn't hear anything. Please try again.",
            )
        if event_type == EventInput.EventType.START_OF_DTMF and session is not None:
            session.reset_audio()
            return None
        if event_type == EventInput.EventType.CUSTOM_EVENT and self.custom_event_demo:
            if session is None or not session.lookup_pending or event.get("name") != _LOOKUP_RESULT:
                return None
            parameters = event.get("parameters", {})
            status = parameters["status"] if "status" in parameters else None
            prompt = _LOOKUP_PROMPTS.get(status) if isinstance(status, str) else None
            if prompt is None:
                return None
            session.lookup_pending = False
            return self._diagnostic_prompt(conversation_id, *prompt)
        return self.handle_event(conversation_id, message_data, self.logger)

    def _append_echo_audio(
        self, session: _DiagnosticSession, audio: bytes, metadata: Dict[str, Any]
    ) -> None:
        """Keep bounded pre-roll and normalize the utterance to 8 kHz mu-law."""
        encoding = metadata.get("encoding") or VoiceInput.VoiceEncoding.MULAW_FORMAT
        sample_rate = metadata.get("sample_rate_hertz") or 8000
        if sample_rate not in (8000, 16000) or encoding not in (
            VoiceInput.VoiceEncoding.MULAW_FORMAT, VoiceInput.VoiceEncoding.LINEAR16_FORMAT
        ):
            return
        if session.speaking and len(session.audio) >= _ECHO_MAX_BYTES:
            return
        mulaw_input = encoding == VoiceInput.VoiceEncoding.MULAW_FORMAT
        source_format = (encoding, sample_rate)
        if session.converter is None or session.source_format != source_format:
            session.converter = G711MulawOutputConverter(
                "MULAW" if mulaw_input and sample_rate == 8000 else "LINEAR16", sample_rate
            )
            session.source_format = source_format
        if mulaw_input and sample_rate == 16000:
            audio = mulaw_to_linear16(audio)
        converted = session.converter.process(audio)
        if session.speaking:
            session.audio.extend(converted[: _ECHO_MAX_BYTES - len(session.audio)])
        else:
            session.audio.extend(converted)
            del session.audio[:-_ECHO_PREROLL_BYTES]

    def handle_speech_boundary(
        self, conversation_id: str, message_data: Dict[str, Any]
    ) -> Iterator[Dict[str, Any]]:
        """Echo one detected utterance using the shared speech-boundary events."""
        if not self.echo_caller_audio:
            return
        session = self._get_diagnostic_session(conversation_id, message_data)
        kind = message_data.get("speech_boundary", {}).get("kind")
        if kind == "speech_started":
            if session is not None:
                session.speaking = True
            return
        if kind != "speech_ended":
            return
        audio = bytes(session.audio) if session is not None and session.speaking else b""
        if session is not None:
            session.reset_audio()
        if len(audio) < 100:
            yield self.create_response(conversation_id=conversation_id)
            return
        yield self.create_response(
            conversation_id=conversation_id,
            message_type="audio_echo",
            audio_content=self.audio_converter.pcm_to_wav(audio),
            barge_in_enabled=True,
        )

    def _handle_audio_input(self, conversation_id: str, message_data: Dict[str, Any]) -> Iterator[Optional[Dict[str, Any]]]:
        """
        Handle audio input for the local audio connector.

        Args:
            conversation_id: Conversation identifier
            message_data: Message data containing audio input

        Returns:
            Iterator yielding responses for audio input.
            Yields None when no response is needed.
        """
        # Record audio if enabled
        if self.record_caller_audio and "audio_data" in message_data:
            self._process_audio_for_recording(
                message_data["audio_data"], conversation_id
            )

        if self.echo_caller_audio and message_data.get("audio_data"):
            session = self._get_diagnostic_session(conversation_id, message_data)
            if session is not None:
                self._append_echo_audio(
                    session, message_data["audio_data"], message_data.get("audio_metadata", {})
                )

        # For local audio connector, we typically don't need to respond to audio input
        # unless it's for recording purposes. Return None to reduce unnecessary responses.
        self.logger.debug(f"Audio input received for conversation {conversation_id} - returning None (no response needed)")
        yield None

    def end_conversation(
        self, conversation_id: str, message_data: Dict[str, Any] = None
    ) -> None:
        """
        End a virtual agent conversation.

        Args:
            conversation_id: Unique identifier for the conversation to end
            message_data: Optional message data for the conversation end (default: None)
        """
        self.logger.info(f"Ending conversation {conversation_id}")
        key = ((message_data or {}).get("customer_org_id", ""), conversation_id)
        self._diagnostic_sessions.pop(key, None)

        # Log message data if provided
        if message_data:
            self.logger.debug(f"End conversation message data: {message_data}")

        # Finalize audio recording if enabled
        if self.record_caller_audio and conversation_id in self.audio_recorders:
            file_path = self.audio_recorders[conversation_id].finalize_recording()
            if file_path:
                self.logger.info(f"Audio recording saved to {file_path}")
            else:
                self.logger.info(f"No audio recording was created for conversation {conversation_id} (no speech detected)")
            del self.audio_recorders[conversation_id]

        # Simulate playing goodbye message
        goodbye_audio = self.audio_files.get("goodbye", "goodbye.wav")
        audio_path = self.audio_base_path / goodbye_audio

        self.logger.info(f"Playing goodbye message: {audio_path}")

    def convert_wxcc_to_vendor(self, grpc_data: Any) -> Any:
        """
        Convert WxCC gRPC data to vendor format.

        For the local connector, we extract relevant information from the gRPC data
        to use in our send_message method.

        Args:
            grpc_data: Data in WxCC gRPC format

        Returns:
            Simplified dictionary with relevant data for local processing
        """
        # Extract relevant data from gRPC format
        if hasattr(grpc_data, "voice_va_input_type"):
            # Handle voice input
            if hasattr(grpc_data, "audio_input"):
                return {
                    "type": "audio",
                    "audio_data": grpc_data.audio_input.caller_audio,
                    "encoding": grpc_data.audio_input.encoding,
                    "sample_rate": grpc_data.audio_input.sample_rate_hertz,
                    "language_code": grpc_data.audio_input.language_code,
                    "input_type": "audio",  # Add input_type for send_message compatibility
                }
            elif hasattr(grpc_data, "dtmf_input"):
                return {"type": "dtmf", "dtmf_digits": grpc_data.dtmf_input.dtmf_digits}
            elif hasattr(grpc_data, "event_input"):
                return {"type": "event", "event_type": grpc_data.event_input.event_type}

        # For simplicity, return as-is if we can't parse it
        return grpc_data

    def convert_vendor_to_wxcc(self, vendor_data: Any) -> Any:
        """
        Convert vendor data to WxCC gRPC format.

        Converts the dictionary returned by start_conversation/send_message
        into a format that can be used to construct WxCC gRPC responses.

        Args:
            vendor_data: Data in vendor's native format (dict from local connector)

        Returns:
            Dictionary that can be used to construct WxCC gRPC responses
        """
        if not isinstance(vendor_data, dict):
            return vendor_data

        # Convert local connector response to WxCC format
        response = {
            "text": vendor_data.get("text", ""),
            "audio_file": vendor_data.get("audio_file", ""),
            "conversation_id": vendor_data.get("conversation_id", ""),
            "agent_id": vendor_data.get("agent_id", ""),
            "message_type": vendor_data.get("message_type", "default"),
            "input_sensitive": False,
            "input_mode": "VOICE",  # Default to voice input
            "output_events": [],
            "prompts": [],
        }

        # Add prompt information if text is available
        if response["text"]:
            response["prompts"].append(
                {
                    "text": response["text"],
                    "ssml": f"<speak>{response['text']}</speak>",
                    "language_code": "en-US",
                }
            )

        # Add output events based on message type
        if response["message_type"] == "goodbye":
            response["output_events"].append(
                self.create_output_event(
                    EventTypes.CONVERSATION_END,
                    "conversation_ended",
                    {
                        "reason": "user_requested_end",
                        "conversation_id": response["conversation_id"],
                    }
                )
            )
        elif response["message_type"] == "transfer":
            response["output_events"].append(
                self.create_output_event(
                    EventTypes.TRANSFER_TO_HUMAN,
                    "transfer_requested",
                    {
                        "reason": "user_requested_transfer",
                        "conversation_id": response["conversation_id"],
                    }
                )
            )

        return response

    def _init_audio_recorder(self, conversation_id: str) -> None:
        """
        Initialize an audio recorder for a conversation.

        Args:
            conversation_id: Unique identifier for the conversation
        """
        if conversation_id in self.audio_recorders:
            self.logger.info(
                f"Audio recorder already exists for conversation {conversation_id}"
            )
            return

        try:
            # Get audio recording configuration
            output_dir = self.audio_recording_config.get("output_dir", "logs")
            # Create a byte buffer; the gateway VAD owns endpointing.
            audio_buffer = AudioBuffer(
                conversation_id=conversation_id,
                sample_rate=8000,  # WxCC compatible sample rate
                bit_depth=8,       # WxCC compatible bit depth
                channels=1,        # WxCC compatible channels
                encoding="ulaw",   # WxCC compatible encoding
                logger=self.logger,
            )

            # Create audio recorder that uses the audio buffer
            self.audio_recorders[conversation_id] = AudioRecorder(
                conversation_id=conversation_id,
                audio_buffer=audio_buffer,
                output_dir=output_dir,
                sample_rate=8000,  # WxCC compatible sample rate
                bit_depth=8,       # WxCC compatible bit depth
                channels=1,        # WxCC compatible channels
                encoding="ulaw",   # WxCC compatible encoding
                logger=self.logger,
            )

            self.logger.info(
                f"Initialized audio recorder for conversation {conversation_id} "
                f"(output: {output_dir})"
            )
        except Exception as e:
            self.logger.error(f"Failed to initialize audio recorder: {e}")
            # Don't raise the exception, continue without recording

    def _process_audio_for_recording(self, audio_data, conversation_id: str) -> None:
        """
        Process audio data for recording.

        Args:
            audio_data: Audio data to record (bytes, bytearray, or str)
            conversation_id: Unique identifier for the conversation
        """
        if not self.record_caller_audio or not audio_data:
            return

        # Initialize recorder if not already done
        if conversation_id not in self.audio_recorders:
            self._init_audio_recorder(conversation_id)

        if conversation_id not in self.audio_recorders:
            # Initialization failed
            return

        try:
            # Use the parent class method to extract audio bytes
            audio_bytes = self.extract_audio_data(audio_data, conversation_id, self.logger)

            # Ensure we have valid audio bytes before proceeding
            if audio_bytes is None:
                self.logger.error(f"Failed to extract audio data for conversation {conversation_id}")
                return

            # Start recording if not already started
            audio_recorder = self.audio_recorders[conversation_id]
            if not audio_recorder.is_recording():
                audio_recorder.start_recording()

            audio_recorder.add_audio_data(audio_bytes, "ulaw")
        except Exception as e:
            self.logger.error(
                f"Error recording audio for conversation {conversation_id}: {e}"
            )
            # Don't raise the exception, continue without recording



    def _convert_audio_to_wxcc_format(self, audio_path: Path) -> bytes:
        """
        Convert local audio file to WXCC-compatible format (8kHz, 8-bit u-law).

        Args:
            audio_path: Path to the audio file to convert

        Returns:
            Audio data in WXCC-compatible WAV format (8kHz, 8-bit u-law)
        """
        try:
            # Use the centralized audio conversion utility
            return self.audio_converter.convert_any_audio_to_wxcc(audio_path)
        except Exception as e:
            self.logger.error(f"Error converting audio file {audio_path}: {e}")
            # Return empty bytes if conversion fails
            return b""
