"""SQLite state and environment configuration."""
import sqlite3

import pytest
from cryptography.fernet import Fernet

from bridge.config import REQUIRED, ConfigError, load_settings
from bridge.storage import Storage

KEY = Fernet.generate_key().decode()
ENV = {
    "PLANE_BASE_URL": "https://plane.example.com/", "PLANE_WORKSPACE_SLUG": "acme", "PLANE_API_KEY": "k",
    "PLANE_WEBHOOK_SECRET": "w", "SLACK_BOT_TOKEN": "xoxb", "SLACK_SIGNING_SECRET": "s", "ENCRYPTION_KEY": KEY,
    "DATA_DIR": "/tmp/x",
}


def test_settings_defaults():
    s = load_settings(ENV)
    assert s.plane_base_url == "https://plane.example.com"  # trailing slash dropped
    assert s.plane_api_url == s.plane_base_url  # PLANE_API_URL defaults to the public URL
    assert s.plane_host == "plane.example.com" and s.port == 8080
    assert str(s.db_path) == "/tmp/x/bridge.db"
    private = load_settings({**ENV, "PLANE_API_URL": "http://plane-api.railway.internal:8000", "PORT": "9000"})
    assert private.plane_api_url == "http://plane-api.railway.internal:8000" and private.port == 9000


def test_every_missing_variable_is_named():
    with pytest.raises(ConfigError) as exc:
        load_settings({})
    for name in REQUIRED:
        assert name in str(exc.value)
    with pytest.raises(ConfigError) as exc:
        load_settings({**ENV, "SLACK_SIGNING_SECRET": "  ", "PLANE_API_KEY": ""})
    assert "SLACK_SIGNING_SECRET" in str(exc.value) and "PLANE_API_KEY" in str(exc.value)
    assert "PLANE_BASE_URL" not in str(exc.value)


def test_invalid_values_are_reported_without_echoing_secrets():
    with pytest.raises(ConfigError) as exc:
        load_settings({**ENV, "ENCRYPTION_KEY": "not-a-fernet-key-SECRETVALUE", "PLANE_BASE_URL": "plane.example.com"})
    message = str(exc.value)
    assert "ENCRYPTION_KEY is not a valid Fernet key" in message and "PLANE_BASE_URL must be an http(s) URL" in message
    assert "SECRETVALUE" not in message


@pytest.fixture
def store(tmp_path):
    s = Storage(tmp_path / "data" / "bridge.db", KEY)
    yield s
    s.close()


def test_database_is_created_in_wal_mode(tmp_path, store):
    db = sqlite3.connect(tmp_path / "data" / "bridge.db")
    assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_mark_seen_is_once_per_source(store):
    assert store.mark_seen("plane", "d1") is True
    assert store.mark_seen("plane", "d1") is False
    assert store.mark_seen("slack", "d1") is True  # separate namespaces
    assert store.prune_seen(max_age_seconds=-1) == 2
    assert store.mark_seen("plane", "d1") is True


def test_personal_token_is_encrypted_at_rest(tmp_path, store):
    store.set_token("U1", "plane_api_supersecret", "plane-user-1")
    assert store.get_token("U1") == "plane_api_supersecret"
    row = store.get_user("U1")
    assert row.has_token and row.token_plane_user_id == "plane-user-1" and row.plane_user_id == "plane-user-1"
    raw = (tmp_path / "data" / "bridge.db").read_bytes() + (tmp_path / "data" / "bridge.db-wal").read_bytes()
    assert b"plane_api_supersecret" not in raw
    other = Storage(tmp_path / "data" / "bridge.db", Fernet.generate_key().decode())
    assert other.get_token("U1") is None  # a different ENCRYPTION_KEY cannot read it
    other.close()
    store.clear_token("U1")
    assert store.get_token("U1") is None and not store.get_user("U1").has_token


def test_user_prefs_and_reverse_lookup(store):
    store.set_plane_user("U1", "p1")
    store.set_plane_user("U2", "p1")
    store.set_dm_enabled("U2", True)
    assert store.slack_users_for_plane_user("p1") == ["U1", "U2"]
    assert store.slack_users_for_plane_user("p1", dm_only=True) == ["U2"]
    store.set_plane_user("U2", None)
    assert store.slack_users_for_plane_user("p1", dm_only=True) == []
    assert store.get_user("U2").dm_enabled is True  # preference survives an identity change


def test_thread_links(store):
    store.link_thread("C1", "1.1", "p", "i1", sync=True, created_by="U1")
    store.link_thread("C2", "2.2", "p", "i1", sync=False)
    assert store.get_link("C1", "1.1").sync is True and store.get_link("C1", "9.9") is None
    assert {(l.channel, l.sync) for l in store.links_for_issue("i1")} == {("C1", True), ("C2", False)}
    store.set_card("C1", "1.1", "1.5")
    assert store.link_by_card("C1", "1.5").issue_id == "i1"
    store.link_thread("C1", "1.1", "p", "i2", sync=False)  # re-linking re-points the thread
    assert store.get_link("C1", "1.1").issue_id == "i2" and [l.channel for l in store.links_for_issue("i1")] == ["C2"]
    store.unlink_thread("C2", "2.2")
    assert store.links_for_issue("i1") == []


def test_comment_map_both_directions(store):
    store.map_comment("c1", "C1", "1.2", project_id="p", issue_id="i", origin="slack", via="U1")
    store.map_comment("c2", "C1", "1.3", project_id="p", issue_id="i", origin="plane")
    store.map_comment("c2", "C2", "5.5", project_id="p", issue_id="i", origin="plane")  # one comment, two threads
    assert store.comment_for_message("C1", "1.2").plane_comment_id == "c1"
    assert store.comment_for_message("C1", "1.2").via == "U1"
    assert {(r.channel, r.ts) for r in store.messages_for_comment("c2")} == {("C1", "1.3"), ("C2", "5.5")}
    assert len(store.comments_for_issue("i")) == 3
    store.link_thread("C1", "1.0", "p", "i", sync=True)
    assert store.synced_issues(since=0, limit=10) == [("p", "i")]
    store.unmap_comment("c2")
    assert store.messages_for_comment("c2") == [] and store.synced_issues(since=0, limit=10) == []
    with pytest.raises(sqlite3.IntegrityError):
        store.map_comment("c3", "C1", "1.9", project_id="p", issue_id="i", origin="email")


def test_project_channel_mappings(store):
    a = store.save_project_channel("p1", "C1", {"on_created": True, "on_done": True}, created_by="U1")
    m = store.get_project_channel(a)
    assert (m.on_created, m.on_state, m.on_comment, m.on_done) == (True, False, False, True)
    with pytest.raises(sqlite3.IntegrityError):
        store.save_project_channel("p1", "C1", {})
    store.save_project_channel("p1", "C2", {"on_comment": True})
    store.save_project_channel("p1", "C1", {"on_state": True}, mapping_id=a)
    assert [(x.channel, x.on_state) for x in store.list_project_channels("p1")] == [("C1", True), ("C2", False)]
    assert store.list_project_channels("p2") == [] and len(store.list_project_channels()) == 2
    store.delete_project_channel(a)
    assert [x.channel for x in store.list_project_channels()] == ["C2"]
