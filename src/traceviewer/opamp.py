"""OpAMP server (HTTP transport) for Fleet management: OpenTelemetry Collectors run by the OpAMP Supervisor connect to
POST /v1/opamp, report who they are, their health and the configuration they run, and receive the Fleet policy assigned
to them as remote configuration (pushed again whenever what they run differs from the policy).

The message classes come from the vendored descriptor set (proto/opamp.desc), so no generated code is tied to one
protobuf version."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from functools import lru_cache
from pathlib import Path

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

ACCEPTS_STATUS, OFFERS_REMOTE_CONFIG, ACCEPTS_EFFECTIVE_CONFIG = 0x1, 0x2, 0x4   # ServerCapabilities
AGENT_ACCEPTS_REMOTE_CONFIG = 0x2                                              # AgentCapabilities
REPORT_FULL_STATE = 0x1                                                        # ServerToAgentFlags
STATUS = {0: "", 1: "applied", 2: "applying", 3: "failed"}                     # RemoteConfigStatuses
MAX_BODY = 4 * 1024 * 1024
MAX_CONFIG = 200_000  # effective config kept per agent
OFFLINE_AFTER = 120   # seconds without a message before an agent shows as offline (HTTP clients poll every 30 s)


@lru_cache(maxsize=1)
def _classes():
    fds = descriptor_pb2.FileDescriptorSet.FromString((Path(__file__).parent / "proto" / "opamp.desc").read_bytes())
    pool = descriptor_pool.DescriptorPool()
    for f in fds.file:
        pool.Add(f)
    get = lambda n: message_factory.GetMessageClass(pool.FindMessageTypeByName("opamp.proto.v1." + n))
    return get("AgentToServer"), get("ServerToAgent")


def _value(av) -> str:
    kind = av.WhichOneof("value")
    return str(getattr(av, kind)) if kind in ("string_value", "int_value", "double_value", "bool_value") else ""


def config_hash(text: str) -> bytes:
    return hashlib.sha256(text.encode()).digest()


def handle(db_path: str, project_id: int, body: bytes, render_policy) -> bytes:
    """One OpAMP exchange: store what the agent reports, answer with remote config when its policy is not applied yet.
    ``render_policy(policy_id) -> str | None`` gives the policy's Collector YAML."""
    AgentToServer, ServerToAgent = _classes()
    msg = AgentToServer.FromString(body)
    uid = msg.instance_uid.hex()
    now = int(time.time())
    reply = ServerToAgent(instance_uid=msg.instance_uid, capabilities=ACCEPTS_STATUS | OFFERS_REMOTE_CONFIG | ACCEPTS_EFFECTIVE_CONFIG)
    if not uid:
        reply.error_response.type = 1  # BadRequest
        reply.error_response.error_message = "instance_uid is required"
        return reply.SerializeToString()
    c = sqlite3.connect(db_path, timeout=10)
    c.row_factory = sqlite3.Row
    try:
        row = c.execute("SELECT * FROM opamp_agents WHERE project_id = ? AND uid = ?", (project_id, uid)).fetchone()
        if row is None:
            c.execute("INSERT INTO opamp_agents (project_id, uid, first_seen, last_seen) VALUES (?, ?, ?, ?)", (project_id, uid, now, now))
            row = c.execute("SELECT * FROM opamp_agents WHERE project_id = ? AND uid = ?", (project_id, uid)).fetchone()
            if not msg.HasField("agent_description"):  # a stranger that sent only a delta: ask for everything
                reply.flags = REPORT_FULL_STATE
        sets: dict = {"last_seen": now, "connected": 0 if msg.HasField("agent_disconnect") else 1}
        if msg.HasField("agent_description"):
            attrs = {kv.key: _value(kv.value) for kv in list(msg.agent_description.identifying_attributes) + list(msg.agent_description.non_identifying_attributes)}
            sets.update(attrs=json.dumps(attrs), name=attrs.get("service.name", ""), version=attrs.get("service.version", ""),
                        host=attrs.get("host.name", "") or attrs.get("os.description", ""))
        if msg.capabilities:
            sets["capabilities"] = msg.capabilities
        if msg.HasField("health"):
            sets.update(healthy=1 if msg.health.healthy else 0, health_error=msg.health.last_error[:500])
        if msg.HasField("effective_config"):
            files = msg.effective_config.config_map.config_map
            sets["effective_config"] = "\n".join(files[k].body.decode("utf-8", "replace") for k in sorted(files))[:MAX_CONFIG]
        if msg.HasField("remote_config_status"):
            rs = msg.remote_config_status
            sets.update(applied_hash=rs.last_remote_config_hash.hex(), remote_status=int(rs.status), remote_error=rs.error_message[:500])
        caps = sets.get("capabilities", row["capabilities"])
        if row["policy_id"] and caps & AGENT_ACCEPTS_REMOTE_CONFIG:
            text = render_policy(row["policy_id"])
            if text is not None:
                h = config_hash(text)
                # applied_hash is the hash of the last config the agent received, whether it applied or failed, so a
                # broken config is not resent every poll; a changed policy or an agent that lost its config gets it again.
                if row["sent_hash"] != h.hex() or sets.get("applied_hash", row["applied_hash"]) != h.hex():
                    reply.remote_config.config_hash = h
                    f = reply.remote_config.config.config_map[""]
                    f.body = text.encode()
                    f.content_type = "text/yaml"
                    sets["sent_hash"] = h.hex()
        c.execute(f"UPDATE opamp_agents SET {', '.join(k + ' = ?' for k in sets)} WHERE id = ?", (*sets.values(), row["id"]))
        c.commit()
    finally:
        c.close()
    return reply.SerializeToString()


def ws_unframe(data: bytes) -> bytes:
    """OpAMP over WebSocket prefixes each protobuf message with a varint header (0 today); strip it."""
    i = 0
    while i < len(data) and data[i] & 0x80:
        i += 1
    if i >= len(data):
        raise ValueError("bad OpAMP WebSocket header")
    return data[i + 1:]


def ws_frame(msg: bytes) -> bytes:
    return b"\x00" + msg


def poke(uid: bytes) -> bytes:
    """A minimal AgentToServer for an agent on an open WebSocket: lets the server push a changed policy right away."""
    AgentToServer, _ = _classes()
    return AgentToServer(instance_uid=uid).SerializeToString()


def has_remote_config(reply: bytes) -> bool:
    _, ServerToAgent = _classes()
    return ServerToAgent.FromString(reply).HasField("remote_config")


def agents(store, project_id: int, now: float | None = None) -> list[dict]:
    now = now or time.time()
    with store.catalog() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM opamp_agents WHERE project_id = ? ORDER BY name, host, uid", (project_id,))]
    for r in rows:
        r["online"] = bool(r["connected"]) and now - r["last_seen"] < OFFLINE_AFTER
        r["status"] = STATUS.get(r["remote_status"], "")
        r["in_sync"] = bool(r["policy_id"]) and r["sent_hash"] and r["applied_hash"] == r["sent_hash"] and r["status"] == "applied"
    return rows


def assign(store, project_id: int, agent_id: int, policy_id: int | None) -> bool:
    """Give an agent a Fleet policy (None: stop managing its config). It is pushed on the agent's next message."""
    with store.catalog() as c:
        return c.execute("UPDATE opamp_agents SET policy_id = ?, sent_hash = '' WHERE id = ? AND project_id = ?",
                         (policy_id, agent_id, project_id)).rowcount > 0


def forget(store, project_id: int, agent_id: int) -> bool:
    with store.catalog() as c:
        return c.execute("DELETE FROM opamp_agents WHERE id = ? AND project_id = ?", (agent_id, project_id)).rowcount > 0
