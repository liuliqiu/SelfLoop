from __future__ import annotations

from task_center.services.access import can_view_space, can_write_space
from task_center.services.auth import AuthUser


def _user(user_id: str, *, kind: str = "human", created_by: str | None = None) -> AuthUser:
    return AuthUser(
        id=user_id,
        name=user_id,
        type=kind,
        role="agent" if kind == "agent" else "member",
        created_by=created_by,
        status="active",
    )


def test_space_visibility_rules() -> None:
    alice = _user("u_alice")
    bob = _user("u_bob")
    admin = _user("u_admin")
    agent = _user("u_ai", kind="agent", created_by="u_alice")
    other_agent = _user("u_ai2", kind="agent", created_by="u_bob")

    assert can_view_space(alice, alice)
    assert can_write_space(alice, alice)
    assert not can_view_space(alice, bob)
    assert not can_write_space(alice, bob)
    assert not can_view_space(admin, bob)

    # Creator can read (not write) its agent space.
    assert can_view_space(alice, agent)
    assert not can_write_space(alice, agent)
    assert not can_view_space(bob, agent)
    assert not can_view_space(admin, agent)
    assert not can_view_space(agent, alice)
    assert not can_view_space(agent, other_agent)
    assert can_view_space(agent, agent)
    assert can_write_space(agent, agent)
