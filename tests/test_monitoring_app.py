"""Exercise the monitoring dashboard through Flask's in-process test client."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from grpc_health.v1.health_pb2 import HealthCheckResponse

from src.monitoring import app as monitoring


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(monitoring, "auth_config", {"enabled": False})
    monkeypatch.setattr(monitoring, "router_instance", None)
    monkeypatch.setattr(monitoring, "gateway_server_instance", None)
    monkeypatch.setattr(monitoring, "connection_history", [])
    monkeypatch.setitem(monitoring.app.config, "TESTING", True)
    monkeypatch.setitem(monitoring.app.config, "SECRET_KEY", "monitoring-test-key")
    return monitoring.app.test_client()


@pytest.fixture
def dashboard_auth(client, monkeypatch):
    monkeypatch.setattr(
        monitoring,
        "auth_config",
        {
            "enabled": True,
            "session": {"timeout_hours": 1},
            "webex_oauth": {"state": "test-state"},
            "authorized_orgs_env": "TEST_DASHBOARD_ALLOWED_ORGS",
        },
    )
    monkeypatch.setenv("TEST_DASHBOARD_ALLOWED_ORGS", "other-org, allowed-org ")
    monkeypatch.setenv("WEBEX_CLIENT_ID", "test-client")
    monkeypatch.setenv("WEBEX_CLIENT_SECRET", "test-secret")
    monkeypatch.setenv("WEBEX_REDIRECT_URI", "https://gateway.example/oauth")


@pytest.fixture
def webex_oauth(monkeypatch):
    id_token = jwt.encode({"name": "From ID Token"}, "a" * 32, algorithm="HS256")
    token_response = Mock(status_code=200)
    token_response.json.return_value = {
        "access_token": "test-token_cluster_allowed-org",
        "id_token": id_token,
    }
    exchange = Mock(return_value=token_response)
    userinfo_response = Mock()
    userinfo_response.json.return_value = {
        "name": "From User Info",
        "email": "monitor@example.test",
    }
    userinfo = Mock(return_value=userinfo_response)
    monkeypatch.setattr(monitoring.requests, "post", exchange)
    monkeypatch.setattr(monitoring.requests, "get", userinfo)
    return exchange, userinfo


def test_health_probe_stays_available_when_dashboard_requires_login(
    client, dashboard_auth
):
    dashboard = client.get("/")
    assert dashboard.status_code == 302
    assert dashboard.location == "/login"

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json["status"] == "healthy"


@pytest.mark.parametrize(
    ("voice_status", "gateway_status", "grpc_status", "healthy", "serving_count"),
    [
        ("SERVING", "SERVING", "SERVING", True, 2),
        ("NOT_SERVING", "SERVING", "DEGRADED", False, 1),
        ("NOT_SERVING", "NOT_SERVING", "NOT_SERVING", False, 0),
    ],
)
def test_status_reports_router_inventory_sessions_and_service_health(
    client, voice_status, gateway_status, grpc_status, healthy, serving_count
):
    router = Mock()
    router.get_all_available_agents.return_value = ["Playback", "Booking"]
    router.get_connector_info.return_value = {"total_connectors": 2}
    monitoring.set_router(router)
    statuses = {
        "byova.gateway": gateway_status,
        "byova.VoiceVirtualAgentService": voice_status,
    }
    health_service = Mock()
    health_service.get_all_service_statuses.return_value = {
        name: HealthCheckResponse.ServingStatus.Value(status)
        for name, status in statuses.items()
    }
    monitoring.set_gateway_server(
        SimpleNamespace(
            active_sessions={"call-1": object()}, health_service=health_service
        )
    )

    response = client.get("/api/status")

    assert response.status_code == 200
    assert response.json["status"] == "running"
    assert response.json["available_agents"] == ["Playback", "Booking"]
    assert response.json["active_sessions"] == ["call-1"]
    assert response.json["total_agents"] == 2
    assert response.json["total_sessions"] == 1
    assert response.json["total_connectors"] == 2
    assert response.json["health"] == {
        "overall_healthy": healthy,
        "grpc_status": grpc_status,
        "services": statuses,
        "serving_services": serving_count,
        "total_services": 2,
    }


def test_connections_reports_active_conversations_and_bounded_history(client):
    gateway = Mock()
    gateway.get_active_conversations.return_value = {
        "call-1": {
            "agent_id": "Playback",
            "customer_org_id": "org-1",
            "rpc_sessions": ["rpc-1"],
            "welcome_sent": True,
        },
    }
    gateway.get_connection_events.return_value = [{"event_type": "start"}]
    monitoring.set_gateway_server(gateway)
    for index in range(105):
        monitoring.add_connection_history({"conversation_id": f"previous-{index}"})

    response = client.get("/api/connections")

    assert response.status_code == 200
    assert response.json["total_active"] == 1
    assert response.json["active_conversations"] == [
        {
            "conversation_id": "call-1",
            "agent_id": "Playback",
            "customer_org_id": "org-1",
            "rpc_sessions": ["rpc-1"],
            "welcome_sent": True,
            "status": "Active",
        }
    ]
    assert response.json["connection_events"] == [{"event_type": "start"}]
    assert response.json["total_history"] == 100
    assert [event["conversation_id"] for event in response.json["history"]] == [
        f"previous-{index}" for index in range(85, 105)
    ]


def test_expired_dashboard_session_is_cleared(client, dashboard_auth):
    with client.session_transaction() as session:
        session["authenticated"] = True
        session["auth_time"] = (datetime.now() - timedelta(hours=2)).isoformat()
        session["user_name"] = "Test User"

    response = client.get("/")

    assert response.status_code == 302
    assert response.location == "/login"
    status = client.get("/auth/status").json
    assert status["authenticated"] is False
    assert status["user_name"] is None


@pytest.mark.parametrize(
    "query", [{"code": "test-code"}, {"code": "test-code", "state": "wrong-state"}]
)
def test_oauth_callback_rejects_invalid_state_before_token_exchange(
    client, dashboard_auth, webex_oauth, query
):
    exchange, _ = webex_oauth

    response = client.get("/oauth", query_string=query)

    assert response.status_code == 302
    assert urlsplit(response.location).path == "/login"
    assert client.get("/auth/status").json["authenticated"] is False
    exchange.assert_not_called()


@pytest.mark.parametrize("allowed_orgs", ["", "other-org"])
def test_oauth_denies_organizations_outside_allowlist_without_fetching_profile(
    client, dashboard_auth, webex_oauth, monkeypatch, allowed_orgs
):
    _, userinfo = webex_oauth
    monkeypatch.setenv("TEST_DASHBOARD_ALLOWED_ORGS", allowed_orgs)

    response = client.get(
        "/oauth", query_string={"state": "test-state", "code": "test-code"}
    )

    assert response.status_code == 302
    assert urlsplit(response.location).path == "/login"
    status = client.get("/auth/status").json
    assert status["authenticated"] is False
    assert status["org_id"] is None
    userinfo.assert_not_called()


def test_oauth_creates_session_for_allowed_org_and_logout_clears_it(
    client, dashboard_auth, webex_oauth
):
    exchange, userinfo = webex_oauth

    response = client.get(
        "/oauth", query_string={"state": "test-state", "code": "test-code"}
    )

    assert response.status_code == 302
    assert response.location == "/"
    assert parse_qs(exchange.call_args.kwargs["data"])["code"] == ["test-code"]
    assert userinfo.call_args.kwargs["headers"]["Authorization"] == (
        "Bearer test-token_cluster_allowed-org"
    )
    assert client.get("/auth/status").json == {
        "authenticated": True,
        "org_id": "allowed-org",
        "user_email": "monitor@example.test",
        "user_name": "From User Info",
    }
    assert b"From User Info" in client.get("/").data

    logout = client.get("/logout")
    assert logout.status_code == 302
    assert logout.location == "/login"
    assert client.get("/auth/status").json["authenticated"] is False
