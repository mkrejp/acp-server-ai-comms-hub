"""Fleet Directory HTTP and legacy-policy regression tests (isolated SQLite)."""
import hashlib
import json

import pytest
from starlette.testclient import TestClient

from app import fleet_acl, store
from app.main import app

HELM = "helm-secret-" + "h"*32
MCP = "mcp-secret-" + "m"*32
WORK = "workload-secret-" + "w"*32
ADMIN = "legacy-admin-" + "a"*32
OWNER = "human:google:verified_123"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HUB_DB_PATH", str(tmp_path / "hub.sqlite3"))
    monkeypatch.setenv("HUB_ADMIN_KEY", ADMIN)
    monkeypatch.setenv("FLEET_ACL_MODE", "off")
    monkeypatch.setenv("FLEET_POLICY_CALLER_TOKEN_HASHES", json.dumps({
        i: hashlib.sha256(k.encode()).hexdigest() for i,k in {"helm":HELM,"mcp":MCP,"workload-ingester":WORK}.items()
    }))
    with TestClient(app) as c:
        fleet_acl.bootstrap_owner("verified_123", "Owner")
        yield c


def auth(caller="helm", token=HELM):
    return {"X-Fleet-Service": caller, "Authorization": f"Bearer {token}"}


def command(c, name, data, actor=OWNER):
    return c.post("/internal/v1/crew/commands", json={"principal_id":actor,"command":name,"data":data}, headers=auth())


def create(c, pid):
    assert command(c,"create_principal",{"id":pid,"display_name":pid}).status_code==200


def activate(pid):
    fleet_acl.activate_verified_principal("verified_123",pid)


def grant(c, pid, role, st="fleet", sid="animarium", typ="principal"):
    return command(c,"grant_role",{"subject_type":typ,"subject_id":pid,"role":role,"scope_type":st,"scope_id":sid})


def check(c, pid, action, st="fleet", sid="animarium", caller="helm", token=HELM):
    return c.post("/internal/v1/authz/check",json={"principal_id":pid,"action":action,"scope_type":st,"scope_id":sid},headers=auth(caller,token))


def test_service_auth_router_and_owner_boundary(client):
    assert check(client, OWNER, "crew.manage").json()["allowed"] is True
    assert check(client, OWNER, "crew.manage", caller="mcp", token=HELM).status_code==401
    assert check(client, OWNER, "crew.manage", caller="mcp", token=MCP).status_code==403
    assert check(client, OWNER, "pace.write", caller="workload-ingester", token=WORK).status_code==403
    assert check(client, OWNER, "rag.ingest.write", "project", "geo-servus", "workload-ingester", WORK).json()["allowed"] is False
    assert check(client, "human:google:unverified", "crew.manage").json()["allowed"] is False
    assert check(client, "human:google:owner@example.com", "crew.manage").status_code==400
    assert client.post("/internal/v1/crew/list",json={"principal_id":OWNER},headers=auth("mcp",MCP)).status_code==403
    with pytest.raises(store.HubError): fleet_acl.bootstrap_owner("different_sub","Different")


def test_membership_revocation_and_scope(client):
    bot="bot:worker1"
    create(client,bot)
    assert client.post("/internal/v1/crew/list",json={"principal_id":bot},headers=auth()).status_code==403
    assert command(client,"create_group",{"id":"comms","name":"Communications","kind":"deck"}).status_code==200
    assert grant(client,"comms","officer","deck","comms","group").status_code==200
    assert command(client,"add_member",{"principal_id":bot,"group_id":"comms"}).status_code==200
    assert check(client,bot,"crew.profile.write","deck","comms").json()["reason"]=="inactive_or_unknown"
    assert command(client,"resume_principal",{"id":bot}).status_code==409
    activate(bot)
    yes=check(client,bot,"crew.profile.write","deck","comms").json()
    assert yes["allowed"] is True
    assert check(client,bot,"crew.profile.write","deck","engineering").json()["allowed"] is False
    assert check(client,bot,"crew.profile.write").json()["allowed"] is False
    assert grant(client,"comms","admin",typ="group").status_code==403
    assert grant(client,bot,"operator").status_code==403
    directory=client.post("/internal/v1/crew/list",json={"principal_id":OWNER},headers=auth()).json()
    assert directory["audit"][0]["command"]=="activate_verified_principal"
    gid=directory["grants"][-1]["id"]
    assert command(client,"revoke_grant",{"grant_id":gid}).status_code==200
    outcome=check(client,bot,"crew.profile.write","deck","comms").json()
    assert outcome["allowed"] is False and outcome["policy_version"] > yes["policy_version"]
    assert command(client,"suspend_principal",{"id":OWNER}).status_code==403


def rpc(c, token, method, params):
    return c.post("/a2a",headers={"Authorization":f"Bearer {token}"},json={"jsonrpc":"2.0","id":1,"method":method,"params":params}).json()


def test_additive_task_acl_modes_and_untrusted_public_headers(client,monkeypatch):
    alice=store.upsert_agent("alice","Alice")["key"]
    bob=store.upsert_agent("bob","Bob")["key"]
    params={"message":{"parts":[{"text":"a test"}],"metadata":{"target":"bob","intent":"merge"}}}
    assert "result" in rpc(client,alice,"SendMessage",params)
    monkeypatch.setenv("FLEET_ACL_MODE","shadow")
    assert "result" in rpc(client,alice,"SendMessage",params)
    monkeypatch.setenv("FLEET_ACL_MODE","enforce")
    assert rpc(client,alice,"SendMessage",params)["error"]["data"]["reason"]=="FORBIDDEN"
    for bot in ("bot:alice","bot:bob"):
        create(client,bot)
        activate(bot)
    assert grant(client,"bot:alice","crew","resource","agent:bob").status_code==200
    result=rpc(client,alice,"SendMessage",params)["result"]["task"]
    task_id=result["id"]
    assert result["status"]["state"]==store.AUTH_REQUIRED
    assert grant(client,"bot:bob","crew","resource",f"a2a:{task_id}").status_code==200
    assert rpc(client,bob,"GetTask",{"id":task_id})["result"]["id"]==task_id
    assert rpc(client,alice,"GetTask",{"id":task_id})["error"]["data"]["reason"]=="FORBIDDEN"
    r=client.post(f"/tasks/{task_id}/approval",json={"decision":"approve"},
                  headers={"Authorization":f"Bearer {bob}","X-Act-As":"admin","X-Fleet-Service":"helm"})
    assert r.status_code==403
    assert command(client,"suspend_principal",{"id":"bot:bob"}).status_code==200
    assert rpc(client,bob,"GetTask",{"id":task_id})["error"]["data"]["reason"]=="FORBIDDEN"



def test_offline_fleet_admin_grant_revoke(client):
    human = "human:google:verified_backup"
    bot = "bot:operator"
    create(client, human)
    create(client, bot)
    activate(bot)
    for prohibited in (human, bot, OWNER):
        with pytest.raises(store.HubError): fleet_acl.change_fleet_admin("verified_123", prohibited, grant=True)
    activate(human)
    with pytest.raises(store.HubError): fleet_acl.change_fleet_admin("verified_backup", human, grant=True)
    assert grant(client, human, "admin").status_code == 403
    original = check(client, human, "crew.manage").json()
    assert original["allowed"] is False
    enabled = fleet_acl.change_fleet_admin("verified_123", human, grant=True)
    assert check(client, human, "crew.manage").json()["allowed"] is True
    assert check(client, human, "pace.write").json()["allowed"] is False
    assert check(client, human, "billing.read").json()["allowed"] is False
    assert command(client,"grant_role",{"subject_type":"principal","subject_id":human,"role":"operator","scope_type":"fleet","scope_id":"animarium"},human).status_code==403
    assert fleet_acl.change_fleet_admin("verified_123", human, grant=False) > enabled
    assert check(client, human, "crew.manage").json()["allowed"] is False
    assert check(client, OWNER, "crew.manage").json()["allowed"] is True
    row = client.post("/internal/v1/crew/list",json={"principal_id":OWNER},headers=auth()).json()["audit"][0]
    assert row["command"]=="revoke_fleet_admin" and row["actor"]==OWNER and row["target"]==human
