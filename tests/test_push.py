"""Push behavior: which replies ring a phone, what the phone can open, and the
routes the app calls. Same run as test_pomelu.py."""

from __future__ import annotations

import base64
import importlib.util
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_root = Path(__file__).resolve().parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


push = _load("pomelu_push", _root / "push.py")
KEY = base64.b64encode(bytes(range(32))).decode()
IOS_TOKEN = "ab" * 32


class _Relay(BaseHTTPRequestHandler):
    status = 200
    received: list = []
    # The answers to the next requests, before [status].
    statuses: list = []
    # Set: each request waits for it before answering.
    gate: threading.Event | None = None

    def do_POST(self):
        self.received.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
        status = self.statuses.pop(0) if self.statuses else self.status
        if self.gate is not None:
            self.gate.wait(10)
        self.send_response(status)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *_):
        pass


@pytest.fixture
def threaded_relay(monkeypatch):
    """The relay, with sending on its own threads as in Hermes."""
    _Relay.status, _Relay.statuses, _Relay.received, _Relay.gate = 200, [], [], None
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Relay)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(push, "RELAY_URL", f"http://127.0.0.1:{server.server_port}/v1/push")
    yield _Relay
    if _Relay.gate is not None:
        _Relay.gate.set()
    server.shutdown()


@pytest.fixture
def relay(threaded_relay, monkeypatch):
    # Sending normally runs on its own thread; here it runs before on_reply returns.
    monkeypatch.setattr(push.threading, "Thread",
                        lambda target, args, **_: type("T", (), {"start": lambda self: target(*args)})())
    return threaded_relay


def _join_pushes():
    for thread in threading.enumerate():
        if thread.name == "pomelu-push":
            thread.join(5)
            assert not thread.is_alive(), "a push is stuck"


def _until(condition):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from hermes_state import SessionDB

    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session("chat", source="gui", model="m")
    db.set_session_title("chat", "Bot Chat")
    db.create_session("other", source="gui", model="m")
    db.close()
    (tmp_path / "profile.yaml").write_text("ui_meta:\n  hermes-bots:\n    title: Atlas\n")
    return tmp_path


def _phone(device_id="phone-0001", visible=False, **extra):
    push.register_device(device_id, {"platform": "ios", "token": IOS_TOKEN, "key": KEY, **extra})
    push.set_presence(device_id, visible)


def _opened(entry):
    raw = base64.b64decode(entry["data"])
    return json.loads(AESGCM(base64.b64decode(KEY)).decrypt(raw[:12], raw[12:], None))


def test_a_bot_chat_reply_rings_an_away_phone_sealed_with_its_key(home, relay):
    _phone()
    push.on_reply(session_id="chat", assistant_response="Time to stretch!\nMEDIA:/tmp/a.png")
    [sent] = relay.received
    assert (sent["platform"], sent["token"], sent["sandbox"]) == ("ios", IOS_TOKEN, False)
    assert "stretch" not in sent["data"]
    assert _opened(sent) == {"v": 1, "bot": "default", "title": "Atlas", "body": "Time to stretch!"}


def test_a_relay_that_fails_gets_one_more_try(home, relay, monkeypatch):
    monkeypatch.setattr(push, "RETRY_AFTER_S", 0)
    relay.status = 502
    _phone()
    push.on_reply(session_id="chat", assistant_response="hi")
    assert len(relay.received) == 2


def test_no_push_while_the_app_is_open(home, relay):
    _phone(visible=True)
    push.on_reply(session_id="chat", assistant_response="hi")
    assert relay.received == []


def test_an_open_app_that_went_quiet_counts_as_away(home, relay, monkeypatch):
    _phone(visible=True)
    later = push.time.time() + push.STALE_VISIBLE_S + 1
    monkeypatch.setattr(push.time, "time", lambda: later)
    push.on_reply(session_id="chat", assistant_response="hi")
    assert len(relay.received) == 1


def test_replies_outside_the_bot_chat_stay_quiet(home, relay):
    _phone()
    push.on_reply(session_id="other", assistant_response="hi")
    assert relay.received == []


def test_a_phone_the_relay_calls_gone_is_forgotten(home, relay):
    _phone()
    relay.status = 410
    push.on_reply(session_id="chat", assistant_response="hi")
    assert push.load_devices() == {}


def test_a_reinstalled_app_replaces_its_old_entry(home):
    _phone("phone-0001")
    _phone("phone-0002")
    assert list(push.load_devices()) == ["phone-0002"]


@pytest.mark.parametrize(
    "body",
    [
        {"platform": "web", "token": IOS_TOKEN, "key": KEY},
        {"platform": "ios", "token": "nope", "key": KEY},
        {"platform": "ios", "token": IOS_TOKEN, "key": base64.b64encode(b"short").decode()},
        {"platform": "ios", "token": IOS_TOKEN, "key": KEY, "sandbox": "yes"},
    ],
)
def test_a_malformed_phone_is_refused(home, body):
    with pytest.raises(ValueError):
        push.register_device("phone-0001", body)


def test_a_question_in_any_session_rings_with_its_session_and_prompt(home, relay):
    _phone()
    push.on_prompt(session_id="other", kind="clarify", prompt_id="clr-1",
                   params={"question": "Continue?", "choices": ["yes", "no"]})
    [sent] = relay.received
    assert "Continue" not in sent["data"]
    assert _opened(sent) == {"v": 1, "bot": "default", "title": "Atlas", "body": "Question: Continue?",
                             "prompt": "clr-1", "session": "other"}


def test_a_prompt_in_the_bot_chat_names_no_session(home, relay):
    _phone()
    push.on_prompt(session_id="chat", kind="approval", prompt_id="apr-1",
                   params={"description": "MCP tool call", "command": "exec printf"})
    opened = _opened(relay.received[0])
    assert "session" not in opened
    assert opened["body"] == "Approval needed: MCP tool call / exec printf"


def test_a_settled_prompt_clears_the_phones_it_rang_in_the_same_collapse(home, relay):
    _phone()
    push.on_prompt(session_id="other", kind="clarify", prompt_id="clr-2", params={"questions": [{"question": "A?"}]})
    push.on_prompt_settled(session_id="other", kind="clarify", prompt_id="clr-2", reason="resolved")
    asked, settled = relay.received
    assert _opened(settled) == {"v": 1, "bot": "default", "settled": "clr-2"}
    assert asked["collapse"] == settled["collapse"]
    assert asked["collapse"] != push.collapse_id(KEY, "default")
    # Once only, and never for a prompt that rang nobody.
    push.on_prompt_settled(prompt_id="clr-2")
    push.on_prompt_settled(prompt_id="never-rung")
    assert len(relay.received) == 2


@pytest.mark.parametrize("settled_while", ["sending", "waiting to retry"])
def test_a_question_never_follows_its_settle(home, threaded_relay, monkeypatch, settled_while):
    # The relay fails (a retry is due), and the question is answered while
    # its first send is out, or while it waits to retry.
    monkeypatch.setattr(push, "RETRY_AFTER_S", 30)
    threaded_relay.statuses = [502]
    if settled_while == "sending":
        threaded_relay.gate = threading.Event()
    _phone()
    push.on_prompt(session_id="other", kind="clarify", prompt_id="clr-9", params={"question": "A?"})
    _until(lambda: len(threaded_relay.received) == 1)
    push.on_prompt_settled(prompt_id="clr-9")
    if threaded_relay.gate is not None:
        threaded_relay.gate.set()
    _join_pushes()
    asked, settled = threaded_relay.received
    assert "prompt" in _opened(asked)
    assert _opened(settled) == {"v": 1, "bot": "default", "settled": "clr-9"}


def test_a_prompt_settled_before_it_rang_sends_nothing(home, threaded_relay, monkeypatch):
    pending = []
    real = threading.Thread

    def thread(target, args=(), name=None, **kw):
        if name != "pomelu-push":  # the relay's own
            return real(target=target, args=args, name=name, **kw)
        return type("T", (), {"start": lambda self: pending.append((target, args))})()

    monkeypatch.setattr(push.threading, "Thread", thread)
    _phone()
    push.on_prompt(session_id="other", kind="clarify", prompt_id="clr-8", params={"question": "A?"})
    push.on_prompt_settled(prompt_id="clr-8")
    # The settle's thread runs first, then the question's.
    assert len(pending) == 2
    for target, args in reversed(pending):
        target(*args)
    assert threaded_relay.received == []


def test_prompts_stay_quiet_for_an_open_app_and_for_vault_prompts(home, relay):
    _phone(visible=True)
    push.on_prompt(session_id="other", kind="clarify", prompt_id="clr-3", params={"question": "?"})
    _phone(visible=False)
    push.on_prompt(session_id="other", kind="vault.code", prompt_id="srq-1", params={})
    assert relay.received == []


def test_the_preview_drops_file_lines_and_cuts_long_text():
    assert push.preview("MEDIA:/tmp/x.png") == "\U0001f4ce"
    long = push.preview("word " * 100)
    assert len(long) <= push.PREVIEW_CHARS + 1 and long.endswith("…")


def test_setup_turns_the_plugin_on_for_bots_that_lack_it(home, monkeypatch):
    for name, plugins in [("atlas", "enabled: []"), ("muse", "enabled: [pomelu]"), ("quiet", "disabled: [pomelu]")]:
        (home / "profiles" / name).mkdir(parents=True)
        (home / "profiles" / name / "config.yaml").write_text(f"plugins:\n  {plugins}\n")
    calls = []
    monkeypatch.setattr(push.subprocess, "run",
                        lambda argv, **_: calls.append(argv) or type("R", (), {"returncode": 0})())
    assert push.enable_everywhere() == ["atlas"]
    assert calls[0][-5:-1] == ["atlas", "plugins", "enable", "pomelu"]
    # Without the link in its own folder, the bot's Hermes does not know the plugin.
    assert (home / "profiles" / "atlas" / "plugins" / "pomelu").resolve() == _root
    assert not (home / "profiles" / "quiet" / "plugins").exists()


def test_setup_says_which_bots_it_could_not_turn_on(home, monkeypatch, capsys):
    (home / "profiles" / "atlas").mkdir(parents=True)
    (home / "profiles" / "atlas" / "config.yaml").write_text("plugins:\n  enabled: []\n")
    monkeypatch.setattr(push.subprocess, "run",
                        lambda *_, **__: type("R", (), {"returncode": 1, "stderr": "", "stdout": "no such plugin"})())
    plugin = _load("pomelu_plugin", _root / "__init__.py")
    monkeypatch.setattr(plugin, "load_push", lambda: push)
    with pytest.raises(SystemExit):
        plugin._cli(type("Args", (), {"pomelu_command": "setup"})())
    assert "Could not turn on for: atlas" in capsys.readouterr().out


def test_the_app_routes(home, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    api = _load("pomelu_api", _root / "dashboard" / "plugin_api.py")
    monkeypatch.setattr(push, "enable_everywhere_soon", lambda: None)
    import sys

    monkeypatch.setitem(sys.modules, "pomelu_push", push)
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    assert client.get("/status").json()["push"] is True
    phone = {"platform": "ios", "token": IOS_TOKEN, "key": KEY, "sandbox": True}
    assert client.put("/devices/phone-0001", json=phone).status_code == 200
    assert client.put("/devices/phone-0001", json={**phone, "key": "x"}).status_code == 400
    assert client.put("/devices/phone-0001/presence", json={"visible": False}).status_code == 200
    assert client.put("/devices/unknown-01/presence", json={"visible": False}).status_code == 404
    assert push.load_devices()["phone-0001"]["visible"] is False
    assert client.delete("/devices/phone-0001").status_code == 200
    assert push.load_devices() == {}
