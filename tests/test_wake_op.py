"""Inbound dobbiedot-wake-op credential: wake-only, helm-deck allow-list, independently revocable."""
from __future__ import annotations

import json

import pytest
from _pytest.monkeypatch import MonkeyPatch
from starlette.testclient import TestClient

from app import card_wake
from test_hub import ADMIN, H, client, make_agent

WAKE_OP = "test-dobbiedot-wake-op-key-not-real-000"
OFFICERS = "claude-firstofficer,grokkapitan,cursorofficer"
AGENTS = ("claude-firstofficer", "grokkapitan", "cursorofficer", "grokdocs", "dobbiedot")
REQUEST_KEY = {"requestKey": "a" * 64}


def _configure_routes(monkeypatch: MonkeyPatch, agents: tuple[str, ...]) -> None:
    """One webhook route per agent so later setenv calls do not clobber earlier ones."""
    monkeypatch.setenv("HUB_CARD_WAKE_ENABLED", "true")
    monkeypatch.setenv("HUB_CARD_WAKE_ALLOWED_HOSTS", "routine.example.com")
    monkeypatch.setenv("HUB_CARD_WAKE_ROUTES", json.dumps({
        agent: {"type": "webhook", "url": "https://routine.example.com/trigger"} for agent in agents
    }))
    for agent in agents:
        monkeypatch.setenv(card_wake._token_name(agent), "test-key-not-a-real-credential-000000")


@pytest.fixture()
def wake_op(client: TestClient, monkeypatch: MonkeyPatch) -> TestClient:
    """Admin still works; wake-op token and helm-deck officers are set for this test."""
    monkeypatch.setenv(card_wake.WAKE_OP_TOKEN_ENV, WAKE_OP)
    monkeypatch.setenv(card_wake.HELMDECK_OFFICERS_ENV, OFFICERS)
    for agent in AGENTS:
        make_agent(client, agent)
    _configure_routes(monkeypatch, AGENTS)
    monkeypatch.setattr(card_wake, "_post_webhook", lambda *args: True)
    return client


def test_helmdeck_officers_comma_list_as_set_by_marek(monkeypatch: MonkeyPatch) -> None:
    """HUB_HELMDECK_OFFICERS=claude-firstofficer,grokkapitan,cursorofficer works as-is."""
    monkeypatch.setenv(card_wake.HELMDECK_OFFICERS_ENV, OFFICERS)
    assert card_wake.helmdeck_officers() == frozenset(
        {"claude-firstofficer", "grokkapitan", "cursorofficer"}
    )
    assert card_wake.operator_may_wake("grokkapitan")
    assert card_wake.operator_may_wake("Claude-FirstOfficer")
    assert not card_wake.operator_may_wake("grokdocs")
    assert not card_wake.operator_may_wake("*")


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("", frozenset()),
        ("   ", frozenset()),
        ("*", frozenset()),
        ("*,*", frozenset()),
        ("claude-*", frozenset()),
        ("claude-*,grokkapitan", frozenset({"grokkapitan"})),
        (" grokkapitan , cursorofficer ", frozenset({"grokkapitan", "cursorofficer"})),
        ("GROKKAPITAN,CursorOfficer", frozenset({"grokkapitan", "cursorofficer"})),
        ("admin,dobbiedot-wake-op,grokkapitan", frozenset({"grokkapitan"})),
        ("not a valid id!,grokkapitan", frozenset({"grokkapitan"})),
        ("grokkapitan,grokkapitan", frozenset({"grokkapitan"})),
    ],
)
def test_helmdeck_officers_parsing(
    monkeypatch: MonkeyPatch, raw: str, expected: frozenset[str]
) -> None:
    """Wildcards, reserved ids and junk are dropped; empty input fails closed."""
    monkeypatch.setenv(card_wake.HELMDECK_OFFICERS_ENV, raw)
    assert card_wake.helmdeck_officers() == expected
    assert card_wake.operator_may_wake("grokkapitan") is ("grokkapitan" in expected)


def test_helmdeck_officers_unset_fails_closed(monkeypatch: MonkeyPatch) -> None:
    """With the env var absent, the allow-list is empty."""
    monkeypatch.delenv(card_wake.HELMDECK_OFFICERS_ENV, raising=False)
    assert card_wake.helmdeck_officers() == frozenset()
    assert not card_wake.operator_may_wake("grokkapitan")
    assert not card_wake.operator_may_wake("*")


def test_wake_op_wakes_each_listed_officer(wake_op: TestClient) -> None:
    """Each exact helm-deck officer can be woken with the operator credential."""
    for i, agent in enumerate(("claude-firstofficer", "grokkapitan", "cursorofficer")):
        r = wake_op.post(
            f"/admin/agents/{agent}/wake",
            headers=H(WAKE_OP),
            json={"requestKey": chr(ord("a") + i) * 64},
        )
        assert r.status_code == 202, r.text
        assert r.json()["metadata"]["hub"]["to"] == agent


def test_wake_op_rejects_non_listed_target(wake_op: TestClient) -> None:
    """A registered agent that is not on HUB_HELMDECK_OFFICERS is refused."""
    r = wake_op.post("/admin/agents/grokdocs/wake", headers=H(WAKE_OP), json=REQUEST_KEY)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "FORBIDDEN"


def test_wake_op_rejects_wildcard_target(wake_op: TestClient) -> None:
    """A literal * target is not an officer id and is refused."""
    r = wake_op.post("/admin/agents/*/wake", headers=H(WAKE_OP), json=REQUEST_KEY)
    assert r.status_code == 403


def test_wake_op_wildcard_allow_list_fails_closed(wake_op: TestClient, monkeypatch: MonkeyPatch) -> None:
    """HUB_HELMDECK_OFFICERS=* grants nobody."""
    monkeypatch.setenv(card_wake.HELMDECK_OFFICERS_ENV, "*")
    r = wake_op.post("/admin/agents/grokkapitan/wake", headers=H(WAKE_OP), json=REQUEST_KEY)
    assert r.status_code == 403
    assert "empty" in r.json()["error"]["message"].lower()


def test_wake_op_glob_does_not_match_prefix(wake_op: TestClient, monkeypatch: MonkeyPatch) -> None:
    """claude-* is not expanded to claude-firstofficer."""
    monkeypatch.setenv(card_wake.HELMDECK_OFFICERS_ENV, "claude-*")
    r = wake_op.post("/admin/agents/claude-firstofficer/wake", headers=H(WAKE_OP), json=REQUEST_KEY)
    assert r.status_code == 403


def test_wake_op_unset_allow_list_fails_closed(wake_op: TestClient, monkeypatch: MonkeyPatch) -> None:
    """Missing HUB_HELMDECK_OFFICERS fails closed for the operator credential."""
    monkeypatch.delenv(card_wake.HELMDECK_OFFICERS_ENV, raising=False)
    r = wake_op.post("/admin/agents/grokkapitan/wake", headers=H(WAKE_OP), json=REQUEST_KEY)
    assert r.status_code == 403


def test_wake_op_empty_allow_list_fails_closed(wake_op: TestClient, monkeypatch: MonkeyPatch) -> None:
    """Empty HUB_HELMDECK_OFFICERS fails closed for the operator credential."""
    monkeypatch.setenv(card_wake.HELMDECK_OFFICERS_ENV, "")
    r = wake_op.post("/admin/agents/grokkapitan/wake", headers=H(WAKE_OP), json=REQUEST_KEY)
    assert r.status_code == 403


def test_wake_op_rejects_as_role_and_act_as(wake_op: TestClient) -> None:
    """X-Act-As / X-Act-For impersonation is refused even on the wake route."""
    for extra in ({"X-Act-As": "grokkapitan"}, {"X-Act-For": "claude-firstofficer"},
                  {"X-Act-As": "admin"}, {"X-Act-As": "dobbiedot"}):
        r = wake_op.post(
            "/admin/agents/grokkapitan/wake",
            headers={**H(WAKE_OP), **extra},
            json=REQUEST_KEY,
        )
        assert r.status_code == 403, extra
        assert r.json()["error"]["code"] == "FORBIDDEN"


def test_wake_op_rejects_admin_and_non_wake_routes(wake_op: TestClient) -> None:
    """The operator bearer cannot call admin, mailbox, pace, or pause routes."""
    h = H(WAKE_OP)
    assert wake_op.post("/admin/agents", headers=h, json={"id": "x"}).status_code == 403
    assert wake_op.get("/admin/agents/pause", headers=h).status_code == 403
    assert wake_op.get("/mailbox", headers=h).status_code == 403
    assert wake_op.post("/admin/agents/dobbiedot/revoke", headers=h).status_code == 403
    assert wake_op.post("/admin/pace", headers=h, json={"level": "HALF"}).status_code == 403
    assert wake_op.get("/agents/me/pause", headers=h).status_code == 403


def test_wake_op_cannot_use_dobbiedot_mcp_identity(wake_op: TestClient) -> None:
    """DobbieDot's own issued key (MCP-like) still cannot call the wake route."""
    # make_agent already issued dobbiedot a default-scope key in the fixture via a second call
    # would mint another key; fetch via admin upsert is not needed — register a dedicated one.
    dobbie = make_agent(wake_op, "dobbiedot")
    r = wake_op.post("/admin/agents/grokkapitan/wake", headers=H(dobbie), json=REQUEST_KEY)
    assert r.status_code == 403
    assert wake_op.get("/mailbox", headers=H(dobbie)).status_code == 200


def test_wake_op_revocation_does_not_touch_dobbiedot_mcp(
    wake_op: TestClient, monkeypatch: MonkeyPatch
) -> None:
    """Unsetting the wake-op env var revokes it; DobbieDot's mailbox key still works."""
    dobbie = make_agent(wake_op, "dobbiedot")
    assert wake_op.post(
        "/admin/agents/grokkapitan/wake", headers=H(WAKE_OP), json=REQUEST_KEY
    ).status_code == 202
    monkeypatch.delenv(card_wake.WAKE_OP_TOKEN_ENV, raising=False)
    assert wake_op.post(
        "/admin/agents/cursorofficer/wake",
        headers=H(WAKE_OP),
        json={"requestKey": "b" * 64},
    ).status_code == 401
    assert wake_op.get("/mailbox", headers=H(dobbie)).status_code == 200
    # Helm admin wake is independent of the operator token.
    assert wake_op.post(
        "/admin/agents/grokdocs/wake", headers=H(ADMIN), json={"requestKey": "c" * 64}
    ).status_code == 202


def test_outbound_card_wake_token_is_not_the_operator_credential(
    wake_op: TestClient, monkeypatch: MonkeyPatch
) -> None:
    """HUB_CARD_WAKE_TOKEN_DOBBIEDOT stays outbound; presenting it does not authenticate wake-op."""
    outbound = "test-card-wake-outbound-not-operator-00"
    monkeypatch.setenv(card_wake._token_name("dobbiedot"), outbound)
    r = wake_op.post("/admin/agents/grokkapitan/wake", headers=H(outbound), json=REQUEST_KEY)
    assert r.status_code == 401


def test_admin_wake_still_works_without_helmdeck_list(
    wake_op: TestClient, monkeypatch: MonkeyPatch
) -> None:
    """Helm's admin key is not limited by HUB_HELMDECK_OFFICERS."""
    monkeypatch.delenv(card_wake.HELMDECK_OFFICERS_ENV, raising=False)
    r = wake_op.post("/admin/agents/grokdocs/wake", headers=H(ADMIN), json=REQUEST_KEY)
    assert r.status_code == 202


def test_weak_or_missing_wake_op_token_is_ignored(
    wake_op: TestClient, monkeypatch: MonkeyPatch
) -> None:
    """Weak or templated HUB_WAKE_OP_TOKEN_DOBBIEDOT values never authenticate."""
    monkeypatch.setenv(card_wake.WAKE_OP_TOKEN_ENV, "short")
    assert wake_op.post(
        "/admin/agents/grokkapitan/wake", headers=H("short"), json=REQUEST_KEY
    ).status_code == 401
    monkeypatch.setenv(card_wake.WAKE_OP_TOKEN_ENV, WAKE_OP)
    monkeypatch.setenv(card_wake.WAKE_OP_TOKEN_ENV, "${{secret}}")
    assert wake_op.post(
        "/admin/agents/grokkapitan/wake", headers=H(WAKE_OP), json=REQUEST_KEY
    ).status_code == 401


def test_gateway_cannot_impersonate_wake_op(wake_op: TestClient, monkeypatch: MonkeyPatch) -> None:
    """Gateway X-Act-As: dobbiedot-wake-op does not inherit the wake-op scope."""
    gateway = "test-gateway-key-not-a-real-credential-00"
    monkeypatch.setenv("HUB_GATEWAY_KEY", gateway)
    r = wake_op.post(
        "/admin/agents/grokkapitan/wake",
        headers={**H(gateway), "X-Act-As": card_wake.WAKE_OP_AGENT},
        json=REQUEST_KEY,
    )
    assert r.status_code == 403
