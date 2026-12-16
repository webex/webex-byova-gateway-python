"""Tests for process-wide transport ownership."""

import pytest

from src.core.conversation_registry import (
    ConversationConflictError,
    ConversationRegistry,
    ConversationStore,
)


def test_same_conversation_id_is_isolated_by_customer_org():
    registry = ConversationRegistry()
    first = registry.acquire(
        customer_org_id="org-a",
        conversation_id="call-1",
        transport="grpc",
        agent_id="agent",
        connection_id="grpc-1",
    )
    second = registry.acquire(
        customer_org_id="org-b",
        conversation_id="call-1",
        transport="websocket",
        agent_id="agent",
        connection_id="ws-1",
    )
    assert first.key != second.key


def test_active_conversation_rejects_another_transport():
    registry = ConversationRegistry()
    registry.acquire(
        customer_org_id="org-a",
        conversation_id="call-1",
        transport="grpc",
        agent_id="agent",
        connection_id="grpc-1",
    )
    with pytest.raises(ConversationConflictError):
        registry.acquire(
            customer_org_id="org-a",
            conversation_id="call-1",
            transport="websocket",
            agent_id="agent",
            connection_id="ws-1",
        )


def test_grpc_can_reactivate_inactive_matching_lease():
    registry = ConversationRegistry()
    lease = registry.acquire(
        customer_org_id="org-a",
        conversation_id="call-1",
        transport="grpc",
        agent_id="agent",
        connection_id="grpc-1",
    )
    registry.deactivate(lease)
    replacement = registry.acquire(
        customer_org_id="org-a",
        conversation_id="call-1",
        transport="grpc",
        agent_id="agent",
        connection_id="grpc-2",
        allow_transport_reconnect=True,
    )
    assert replacement.connection_id == "grpc-2"


@pytest.mark.parametrize(
    ("transport", "agent_id"),
    [("websocket", "agent"), ("grpc", "different-agent")],
)
def test_inactive_lease_still_requires_matching_transport_and_agent(
    transport, agent_id
):
    registry = ConversationRegistry()
    lease = registry.acquire(
        customer_org_id="org-a",
        conversation_id="call-1",
        transport="grpc",
        agent_id="agent",
        connection_id="grpc-1",
    )
    registry.deactivate(lease)

    with pytest.raises(ConversationConflictError):
        registry.acquire(
            customer_org_id="org-a",
            conversation_id="call-1",
            transport=transport,
            agent_id=agent_id,
            connection_id="new-connection",
            allow_transport_reconnect=True,
        )

    owner = registry.get(lease.key)
    assert owner is not None
    assert (owner.transport, owner.agent_id, owner.connection_id) == (
        "grpc",
        "agent",
        None,
    )


def test_late_cleanup_cannot_remove_or_deactivate_reconnected_owner():
    registry = ConversationRegistry()
    conversation = {
        "customer_org_id": "org-a",
        "conversation_id": "call-1",
        "transport": "grpc",
        "agent_id": "agent",
    }
    first = registry.acquire(**conversation, connection_id="grpc-1")
    registry.deactivate(first)
    replacement = registry.acquire(
        **conversation, connection_id="grpc-2", allow_transport_reconnect=True
    )

    registry.deactivate(first)
    registry.release(first)
    assert registry.get(first.key) == replacement

    registry.release(replacement)
    assert registry.get(first.key) is None


def test_store_preserves_unambiguous_legacy_string_reads():
    store = ConversationStore[str]()
    store[("org-a", "call-1")] = "processor"
    assert "call-1" in store
    assert store["call-1"] == "processor"


def test_store_rejects_legacy_lookup_when_two_orgs_have_the_same_id():
    store = ConversationStore[str]()
    store[("org-a", "call-1")] = "processor-a"
    store[("org-b", "call-1")] = "processor-b"

    assert "call-1" not in store
    with pytest.raises(KeyError, match="ambiguous across organizations"):
        _ = store["call-1"]
    assert store[("org-a", "call-1")] == "processor-a"
    assert store[("org-b", "call-1")] == "processor-b"

    del store[("org-a", "call-1")]
    assert store["call-1"] == "processor-b"
