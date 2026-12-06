"""Light lane: ``file.attach`` / ``image.attach_bytes`` / ``commands.catalog`` / ``complete.slash`` must not queue behind a
slow handler of ANOTHER chat on the same socket (Desktop: ``request timed out after 30s: file.attach``), and must never
overtake or be overtaken by an earlier frame naming the SAME chat. The real ``handle_ws`` dispatcher; only
``_dispatch_request`` is an event-gated stand-in, as in test_ws_concurrent_reads.py. No sleep decides a verdict."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from tui_gateway import server
from tests.waiting import async_wait_until
from tui_gateway import ws as ws_mod

# Read with defaults so the module imports (and the behaviour tests run) on a tree without the light lane.
LANE_MAX = getattr(ws_mod, "_WS_LIGHT_LANE_MAX", 4)
PAYLOAD_MAX = getattr(ws_mod, "_WS_LIGHT_LANE_MAX_PAYLOAD", 1 << 20)


class Socket:
    def __init__(self):
        self.inbound = asyncio.Queue()
        self.sent = []
        self.fail_ids = set()
        self.start_gate = None  # when set, no frame is read before it opens (readers then wake in one loop turn)
        self.parked = False  # the reader is waiting on start_gate

    async def accept(self):
        pass

    async def send_text(self, line):
        frame = json.loads(line)
        if frame.get("id") in self.fail_ids:
            raise RuntimeError("peer gone")
        self.sent.append(frame)

    async def receive_text(self):
        if self.start_gate is not None:
            self.parked = True
            await self.start_gate.wait()
        item = await self.inbound.get()
        if item is None:
            raise ws_mod._WebSocketDisconnect()
        return json.dumps(item)

    async def close(self):
        pass


@pytest.fixture
def rig(monkeypatch):
    gates, started, log, slow_cancel, peak = {}, {}, [], {}, [0]

    async def close():
        log.append("authority_closed")

    connection = SimpleNamespace(subscriptions={"s1": "sub1", "s2": "sub2"}, awaits_profile_start=lambda req, held=(): None,
                                 actor=SimpleNamespace(profile_id="/tmp/p"), close=close)

    async def dispatch(authority, req, method, transport):
        started.setdefault(req["id"], asyncio.Event()).set()
        log.append(f"start:{req['id']}")
        peak[0] = max(peak[0], getattr(ws_mod, "_light_inflight", 0))
        gate = gates.get(req["id"])
        try:
            if gate is not None:
                await gate.wait()
        except asyncio.CancelledError:
            cleanup = slow_cancel.get(req["id"])
            if cleanup is not None:  # a handler that needs a moment to unwind after a cancel
                log.append(f"unwinding:{req['id']}")
                await cleanup.wait()
            raise
        log.append(f"done:{req['id']}")
        return {"jsonrpc": "2.0", "id": req["id"], "result": {}}

    monkeypatch.setattr(ws_mod, "_dispatch_request", dispatch)
    monkeypatch.setattr(ws_mod, "_authority_connection", lambda *a, **k: connection)
    monkeypatch.setattr(ws_mod, "_start_backend_liveness", lambda: None)
    monkeypatch.setattr(ws_mod, "_light_inflight", 0, raising=False)
    monkeypatch.setattr(server, "_ensure_skin_watcher", lambda: None)
    monkeypatch.setattr(server, "_ensure_lease_watcher", lambda: None)
    monkeypatch.setattr(server, "_skin_home_for", lambda profile_id: None)
    monkeypatch.setattr(server, "_WS_ORPHAN_REAP_GRACE_S", 0)
    monkeypatch.setattr(server, "_close_sessions_for_transport",
                        lambda transport, end_reason: (log.append("teardown"), (0, 0))[1])

    def gate(req_id):
        gates[req_id] = event = asyncio.Event()
        return event

    async def reached(req_id, timeout=5.0):
        await asyncio.wait_for(started.setdefault(req_id, asyncio.Event()).wait(), timeout)

    async def settle():
        """Every task that can run without a gate being opened has run: the dispatcher only uses in-memory
        queues and events, so a bounded number of scheduler turns is a progress marker, not a clock."""
        for _ in range(200):
            await asyncio.sleep(0)

    async def never(req_id):
        """A frame that must stay unstarted while everything else has run to a standstill."""
        await settle()
        assert f"start:{req_id}" not in log, log

    def cleanup_gate(req_id):
        slow_cancel[req_id] = event = asyncio.Event()
        return event

    return SimpleNamespace(socket=Socket(), gate=gate, reached=reached, never=never, settle=settle, log=log,
                           connection=connection, cleanup_gate=cleanup_gate, peak=peak)


def rpc(req_id, method, **params):
    return {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}


async def finish(task, socket):
    socket.inbound.put_nowait(None)
    await asyncio.wait_for(task, 10)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["file.attach", "image.attach_bytes"])
async def test_attach_is_not_held_by_a_slow_handler_of_another_chat(rig, method):
    release = rig.gate("resume-s2")
    task = asyncio.create_task(ws_mod.handle_ws(rig.socket))
    rig.socket.inbound.put_nowait(rpc("resume-s2", "session.resume", session_id="s2"))
    await rig.reached("resume-s2")
    rig.socket.inbound.put_nowait(rpc("att", method, session_id="s1"))
    try:
        await rig.reached("att")
        assert "done:resume-s2" not in rig.log
    finally:
        release.set()
    await finish(task, rig.socket)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["commands.catalog", "complete.slash"])
async def test_palette_read_naming_no_chat_is_not_held_by_a_slow_handler(rig, method):
    release = rig.gate("resume-s2")
    task = asyncio.create_task(ws_mod.handle_ws(rig.socket))
    rig.socket.inbound.put_nowait(rpc("resume-s2", "session.resume", session_id="s2"))
    await rig.reached("resume-s2")
    rig.socket.inbound.put_nowait(rpc("cat", method))
    try:
        await rig.reached("cat")
        assert "done:resume-s2" not in rig.log
    finally:
        release.set()
    await finish(task, rig.socket)


@pytest.mark.asyncio
async def test_a_frame_for_another_chat_is_not_held_behind_a_slow_palette_read(rig):
    """The reverse of the incident: a slow commands.catalog (light lane) never holds the serial lane."""
    release = rig.gate("cat")
    task = asyncio.create_task(ws_mod.handle_ws(rig.socket))
    rig.socket.inbound.put_nowait(rpc("cat", "commands.catalog"))
    await rig.reached("cat")
    rig.socket.inbound.put_nowait(rpc("stop", "session.interrupt", session_id="s1"))
    try:
        await rig.reached("stop")
        assert "done:cat" not in rig.log
    finally:
        release.set()
    await finish(task, rig.socket)


@pytest.mark.asyncio
@pytest.mark.parametrize("earlier", ["session.resume", "session.detach", "prompt.submit"])
async def test_attach_waits_for_an_earlier_frame_naming_its_own_chat(rig, earlier):
    release = rig.gate("first")
    task = asyncio.create_task(ws_mod.handle_ws(rig.socket))
    rig.socket.inbound.put_nowait(rpc("first", earlier, session_id="s1"))
    await rig.reached("first")
    rig.socket.inbound.put_nowait(rpc("att", "file.attach", session_id="s1"))
    try:
        await rig.never("att")
    finally:
        release.set()
    await rig.reached("att")
    assert rig.log.index("done:first") < rig.log.index("start:att")
    await finish(task, rig.socket)


@pytest.mark.asyncio
@pytest.mark.parametrize("later", ["session.detach", "prompt.submit", "session.resume"])
async def test_a_later_frame_naming_the_chat_waits_for_its_running_attach(rig, later):
    release = rig.gate("att")
    task = asyncio.create_task(ws_mod.handle_ws(rig.socket))
    rig.socket.inbound.put_nowait(rpc("att", "file.attach", session_id="s1"))
    await rig.reached("att")
    rig.socket.inbound.put_nowait(rpc("later", later, session_id="s1"))
    try:
        await rig.never("later")
    finally:
        release.set()
    await rig.reached("later")
    assert rig.log.index("done:att") < rig.log.index("start:later")
    await finish(task, rig.socket)


@pytest.mark.asyncio
async def test_attach_for_a_chat_the_socket_is_not_attached_to_keeps_arrival_order(rig):
    release = rig.gate("resume-s3")
    task = asyncio.create_task(ws_mod.handle_ws(rig.socket))
    rig.socket.inbound.put_nowait(rpc("resume-s3", "session.resume", session_id="s3"))
    await rig.reached("resume-s3")
    rig.socket.inbound.put_nowait(rpc("att", "file.attach", session_id="s3"))
    try:
        await rig.never("att")
    finally:
        release.set()
    await rig.reached("att")
    await finish(task, rig.socket)


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [{"profile": "beta"}, {"data_url": "x" * (PAYLOAD_MAX + 1)}])
async def test_a_sibling_profile_or_a_large_inline_payload_keeps_the_serial_lane(rig, params):
    release = rig.gate("resume-s2")
    task = asyncio.create_task(ws_mod.handle_ws(rig.socket))
    rig.socket.inbound.put_nowait(rpc("resume-s2", "session.resume", session_id="s2"))
    await rig.reached("resume-s2")
    rig.socket.inbound.put_nowait(rpc("att", "file.attach", session_id="s1", **params))
    try:
        await rig.never("att")
    finally:
        release.set()
    await rig.reached("att")
    await finish(task, rig.socket)


@pytest.mark.asyncio
async def test_a_burst_past_the_lane_bound_waits_its_turn_and_loses_nothing(rig):
    names = [f"a{n}" for n in range(LANE_MAX + 2)]
    gates = {name: rig.gate(name) for name in names}
    task = asyncio.create_task(ws_mod.handle_ws(rig.socket))
    for name in names:
        rig.socket.inbound.put_nowait(rpc(name, "file.attach", session_id="s1"))
    for name in names[:LANE_MAX]:
        await rig.reached(name)
    await rig.never(names[LANE_MAX])
    for event in gates.values():
        event.set()
    await rig.reached(names[-1])
    await finish(task, rig.socket)
    assert {f["id"] for f in rig.socket.sent if "result" in f} == set(names)


@pytest.mark.asyncio
async def test_hang_up_lets_a_running_attach_finish_before_the_authority_closes(rig):
    release = rig.gate("att")
    task = asyncio.create_task(ws_mod.handle_ws(rig.socket))
    rig.socket.inbound.put_nowait(rpc("att", "file.attach", session_id="s1"))
    await rig.reached("att")
    rig.socket.inbound.put_nowait(None)
    await rig.settle()
    assert "authority_closed" not in rig.log, rig.log
    release.set()
    await asyncio.wait_for(task, 10)
    assert rig.log.index("done:att") < rig.log.index("authority_closed")


@pytest.mark.asyncio
async def test_a_light_reply_that_cannot_be_sent_stops_admitting_light_work(rig):
    hold = rig.gate("resume-s2")
    rig.socket.fail_ids.add("lost")
    task = asyncio.create_task(ws_mod.handle_ws(rig.socket))
    rig.socket.inbound.put_nowait(rpc("resume-s2", "session.resume", session_id="s2"))
    await rig.reached("resume-s2")
    rig.socket.inbound.put_nowait(rpc("lost", "file.attach", session_id="s1"))
    await rig.reached("lost")
    await async_wait_until(lambda: "done:lost" in rig.log)
    rig.socket.inbound.put_nowait(rpc("after", "file.attach", session_id="s1"))
    hold.set()
    # The reader ends by itself, on the failed reply: no disconnect frame is sent. Had "after" been admitted
    # to the light lane the reader would still be waiting for input here.
    await asyncio.wait_for(task, 10)
    assert "start:after" not in rig.log, rig.log


@pytest.mark.asyncio
async def test_the_gateway_wide_bound_holds_across_sockets_and_nothing_is_lost(rig):
    sockets = [Socket() for _ in range(3)]
    go = asyncio.Event()
    for sock in sockets:
        sock.start_gate = go
    names = [f"{n}{i}" for n in "abc" for i in range(LANE_MAX)]
    gates = {name: rig.gate(name) for name in names}
    for name, sock in ((name, sockets["abc".index(name[0])]) for name in names):
        sock.inbound.put_nowait(rpc(name, "file.attach", session_id="s1"))  # all queued before any reader runs
    tasks = [asyncio.create_task(ws_mod.handle_ws(sock)) for sock in sockets]
    await async_wait_until(lambda: all(sock.parked for sock in sockets))  # every reader reached the gate
    go.set()  # they wake in the same loop turn: a bound checked only when a task starts is overshot here
    await async_wait_until(lambda: ws_mod._light_inflight == ws_mod._WS_LIGHT_LANE_MAX_GLOBAL)
    await rig.settle()
    assert rig.peak[0] <= ws_mod._WS_LIGHT_LANE_MAX_GLOBAL, rig.peak
    for event in gates.values():
        event.set()
    for sock in sockets:
        sock.inbound.put_nowait(None)
    await asyncio.wait_for(asyncio.gather(*tasks), 10)
    assert {f["id"] for sock in sockets for f in sock.sent if "result" in f} == set(names)
    assert ws_mod._light_inflight == 0


@pytest.mark.asyncio
async def test_shutdown_during_a_running_attach_still_closes_the_authority(rig):
    gate = rig.gate("att")
    unwind = rig.cleanup_gate("att")
    task = asyncio.create_task(ws_mod.handle_ws(rig.socket))
    rig.socket.inbound.put_nowait(rpc("att", "file.attach", session_id="s1"))
    await rig.reached("att")
    task.cancel()  # server shutdown
    await async_wait_until(lambda: "unwinding:att" in rig.log)
    task.cancel()  # a second one lands while the handler is still unwinding
    await rig.settle()
    unwind.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert "authority_closed" in rig.log, rig.log
    assert ws_mod._light_inflight == 0
    gate.set()
