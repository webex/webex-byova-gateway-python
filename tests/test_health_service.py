"""Exercise the gRPC health RPC without opening a listener."""

from unittest.mock import Mock

import grpc
import pytest
from grpc_health.v1.health_pb2 import HealthCheckRequest, HealthCheckResponse

from src.core.health_service import HealthCheckService
from src.core.virtual_agent_router import VirtualAgentRouter


@pytest.mark.parametrize(
    "service_name", ["", "byova.gateway", "byova.VoiceVirtualAgentService"]
)
def test_health_reflects_catalog_changes_and_recovers_after_a_failure(service_name):
    router = Mock(spec=VirtualAgentRouter)
    router.get_all_available_agents.side_effect = [
        [],
        ["Playback"],
        RuntimeError("catalog unavailable"),
        ["Playback"],
    ]
    service = HealthCheckService(router)
    request = HealthCheckRequest(service=service_name)

    for expected_status in (
        HealthCheckResponse.NOT_SERVING,
        HealthCheckResponse.SERVING,
        HealthCheckResponse.SERVICE_UNKNOWN,
        HealthCheckResponse.SERVING,
    ):
        assert service.Check(request, None).status == expected_status


def test_health_distinguishes_an_unknown_service_from_a_serving_gateway():
    router = Mock(spec=VirtualAgentRouter)
    router.get_all_available_agents.return_value = ["Playback"]
    service = HealthCheckService(router)

    assert (
        service.Check(HealthCheckRequest(service="byova.gateway"), None).status
        == HealthCheckResponse.SERVING
    )
    assert (
        service.Check(HealthCheckRequest(service="unknown.service"), None).status
        == HealthCheckResponse.SERVICE_UNKNOWN
    )


def test_health_snapshot_without_router_is_unknown_and_independent():
    service = HealthCheckService()
    expected_statuses = {
        "": HealthCheckResponse.SERVICE_UNKNOWN,
        "byova.gateway": HealthCheckResponse.SERVICE_UNKNOWN,
        "byova.VoiceVirtualAgentService": HealthCheckResponse.SERVICE_UNKNOWN,
    }

    snapshot = service.get_all_service_statuses()
    assert snapshot == expected_statuses
    snapshot.clear()
    assert service.get_all_service_statuses() == expected_statuses


def test_health_watch_reports_that_streaming_is_unimplemented():
    service = HealthCheckService()
    context = Mock(spec=grpc.ServicerContext)

    service.Watch(HealthCheckRequest(), context)

    context.set_code.assert_called_once_with(grpc.StatusCode.UNIMPLEMENTED)
