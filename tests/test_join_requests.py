"""Per-channel request-to-join force-sub links and pending join request tracking."""
import importlib
from types import SimpleNamespace

import pytest
from mongomock_motor import AsyncMongoMockClient
from pyrogram.enums import ChatMemberStatus
from pyrogram.errors.exceptions.bad_request_400 import UserNotParticipant

import admin_access
import config
import helper_func
from database import database as db
from plugins import start


@pytest.fixture
def jr_collection(monkeypatch):
    """Point join_requests_data at an in-memory Mongo collection."""
    client = AsyncMongoMockClient()
    col = client["filesharexbot"]["join_requests"]
    monkeypatch.setattr(db, "join_requests_data", col)
    return col


def test_parse_channel_ids_and_config_reload(monkeypatch):
    monkeypatch.setenv("FORCE_SUB_CHANNEL", "-100111")
    monkeypatch.setenv("FORCE_SUB_CHANNEL2", "-100222")
    monkeypatch.setenv("FORCE_SUB_CHANNEL3", "0")
    monkeypatch.setenv("FORCE_SUB_CHANNEL4", "-100444")
    monkeypatch.setenv("JOIN_REQUEST_CHANNELS", "-100222, -100444")
    monkeypatch.delenv("JOIN_REQUEST_ENABLED", raising=False)

    reloaded = importlib.reload(config)
    try:
        assert reloaded.FORCE_SUB_CHANNELS == [-100111, -100222, -100444]
        assert reloaded.JOIN_REQUEST_CHANNELS == [-100222, -100444]
        assert reloaded.JOIN_REQUEST_ENABLE is False

        # JOIN_REQUEST_ENABLED=False must not enable join requests.
        monkeypatch.delenv("JOIN_REQUEST_CHANNELS", raising=False)
        monkeypatch.setenv("JOIN_REQUEST_ENABLED", "False")
        reloaded = importlib.reload(config)
        assert reloaded.JOIN_REQUEST_ENABLE is False
        assert reloaded.JOIN_REQUEST_CHANNELS == []

        # Legacy JOIN_REQUEST_ENABLED=True falls back to all FORCE_SUB_CHANNELS.
        monkeypatch.setenv("JOIN_REQUEST_ENABLED", "True")
        reloaded = importlib.reload(config)
        assert reloaded.JOIN_REQUEST_ENABLE is True
        assert reloaded.JOIN_REQUEST_CHANNELS == [-100111, -100222, -100444]
    finally:
        monkeypatch.delenv("FORCE_SUB_CHANNEL", raising=False)
        monkeypatch.delenv("FORCE_SUB_CHANNEL2", raising=False)
        monkeypatch.delenv("FORCE_SUB_CHANNEL3", raising=False)
        monkeypatch.delenv("FORCE_SUB_CHANNEL4", raising=False)
        monkeypatch.delenv("JOIN_REQUEST_CHANNELS", raising=False)
        monkeypatch.delenv("JOIN_REQUEST_ENABLED", raising=False)
        importlib.reload(config)


async def test_join_request_db_roundtrip(jr_collection):
    assert await db.has_join_request(-100111, 42) is False

    await db.add_join_request(-100111, 42)
    await db.add_join_request(-100111, 42)  # idempotent upsert
    assert await db.has_join_request(-100111, 42) is True
    assert await db.has_join_request(-100222, 42) is False

    await db.del_join_request(-100111, 42)
    assert await db.has_join_request(-100111, 42) is False


async def test_pending_join_request_counts_as_joined_only_for_configured_channels(
    monkeypatch, jr_collection
):
    ch_req = -100111
    ch_normal = -100222
    monkeypatch.setattr(helper_func, "FORCE_SUB_CHANNELS", [ch_req, ch_normal])
    monkeypatch.setattr(helper_func, "JOIN_REQUEST_CHANNELS", [ch_req])
    monkeypatch.setattr(admin_access, "_admin_ids", set())

    class Client:
        async def get_chat_member(self, chat_id, user_id):
            raise UserNotParticipant()

    # Neither channel has been requested or joined yet.
    assert await helper_func.get_missing_fsub_channels(Client(), 42) == [ch_req, ch_normal]

    # User sends a join request to both, but only ch_req is in JOIN_REQUEST_CHANNELS.
    await db.add_join_request(ch_req, 42)
    await db.add_join_request(ch_normal, 42)
    assert await helper_func.get_missing_fsub_channels(Client(), 42) == [ch_normal]


async def test_handle_join_request_records_only_configured_channels(
    monkeypatch, jr_collection
):
    ch_req = -100111
    ch_other = -100222
    monkeypatch.setattr(start, "JOIN_REQUEST_CHANNELS", [ch_req])

    await start.handle_join_request(
        None,
        SimpleNamespace(chat=SimpleNamespace(id=ch_req), from_user=SimpleNamespace(id=77)),
    )
    await start.handle_join_request(
        None,
        SimpleNamespace(chat=SimpleNamespace(id=ch_other), from_user=SimpleNamespace(id=77)),
    )

    assert await db.has_join_request(ch_req, 77) is True
    assert await db.has_join_request(ch_other, 77) is False


async def test_not_joined_creates_join_request_links_only_for_configured_channels(
    monkeypatch, jr_collection
):
    ch_req = -100111
    ch_normal = -100222
    monkeypatch.setattr(start, "FORCE_SUB_CHANNELS", [ch_req, ch_normal])
    monkeypatch.setattr(start, "JOIN_REQUEST_CHANNELS", [ch_req])
    monkeypatch.setattr(helper_func, "FORCE_SUB_CHANNELS", [ch_req, ch_normal])
    monkeypatch.setattr(helper_func, "JOIN_REQUEST_CHANNELS", [ch_req])
    monkeypatch.setattr(admin_access, "_admin_ids", set())

    created_links = []

    class FakeClient:
        username = "my_test_bot"
        force_sub_info = {
            ch_req: {"link": "https://t.me/+normal1", "title": "ReqChan"},
            ch_normal: {"link": "https://t.me/+normal2", "title": "NormalChan"},
        }

        async def get_chat_member(self, chat_id, user_id):
            raise UserNotParticipant()

        async def get_chat(self, chat_id):
            return SimpleNamespace(title=self.force_sub_info[chat_id]["title"])

        async def create_chat_invite_link(self, chat_id, creates_join_request=False):
            created_links.append((chat_id, creates_join_request))
            return SimpleNamespace(invite_link=f"https://t.me/+req_{chat_id}")

    sent = []

    class FakeMessage:
        from_user = SimpleNamespace(
            id=55,
            first_name="Test",
            last_name="",
            username="tester",
            mention="@tester",
        )
        command = ["start"]

        async def reply(self, text, reply_markup=None, quote=True, disable_web_page_preview=True):
            sent.append(reply_markup)

    client = FakeClient()
    await start.not_joined(client, FakeMessage())

    assert created_links == [(ch_req, True)]
    buttons = sent[0].inline_keyboard[0]
    assert buttons[0].url == f"https://t.me/+req_{ch_req}"
    assert buttons[1].url == "https://t.me/+normal2"

    # Second call reuses the cached join_request_link instead of creating a new one.
    await start.not_joined(client, FakeMessage())
    assert len(created_links) == 1
