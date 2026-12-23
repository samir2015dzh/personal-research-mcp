import pytest

from app.services.clients import TOKEN_PREFIX, ClientError, ClientRegistry, hash_token


def test_create_and_authenticate(registry):
    token = registry.create("test-client", owner_name="tester", device_label="pytest", note="first client")
    assert token.startswith(TOKEN_PREFIX) and len(token) > 40
    client = registry.authenticate(token)
    assert client is not None and client.client_id == "test-client" and client.enabled


def test_tokens_are_unique(registry):
    assert registry.create("a", owner_name="tester", device_label="pytest") != registry.create("b", owner_name="tester", device_label="pytest")


def test_plaintext_token_not_stored(registry, settings):
    token = registry.create("claude-code", owner_name="tester", device_label="pytest")
    raw = settings.database_path.read_bytes()
    for suffix in ("-wal", "-shm"):
        side = settings.database_path.with_name(settings.database_path.name + suffix)
        if side.exists():
            raw += side.read_bytes()
    assert token.encode() not in raw
    with registry.db.connection() as conn:
        stored = conn.execute("SELECT token_hash FROM clients").fetchone()[0]
    assert stored == hash_token(token, settings.token_secret) != token


def test_wrong_or_malformed_token_rejected(registry):
    registry.create("codex", owner_name="tester", device_label="pytest")
    assert registry.authenticate(TOKEN_PREFIX + "nope") is None
    assert registry.authenticate("") is None
    assert registry.authenticate("not-a-prm-token") is None


def test_revoke(registry):
    token = registry.create("codex", owner_name="tester", device_label="pytest")
    registry.revoke("codex")
    assert registry.authenticate(token) is None
    [c] = registry.list()
    assert not c.enabled and c.revoked_at is not None
    with pytest.raises(ClientError):
        registry.revoke("codex")
    with pytest.raises(ClientError):
        registry.revoke("ghost")


def test_duplicate_and_invalid_ids(registry):
    registry.create("desk", owner_name="tester", device_label="pytest")
    with pytest.raises(ClientError):
        registry.create("desk", owner_name="tester", device_label="pytest")
    for bad in ("", "UPPER", "has space", "x" * 65, "-leading"):
        with pytest.raises(ClientError):
            registry.create(bad, owner_name="tester", device_label="pytest")


def test_last_seen_updated(registry):
    token = registry.create("desk", owner_name="tester", device_label="pytest")
    assert registry.list()[0].last_seen is None
    registry.authenticate(token)
    assert registry.list()[0].last_seen is not None


def test_last_seen_throttled(db, settings):
    reg = ClientRegistry(db, settings.token_secret, last_seen_interval_seconds=3600)
    token = reg.create("desk", owner_name="tester", device_label="pytest")
    reg.authenticate(token)
    first = reg.list()[0].last_seen
    with db.connection() as conn:
        conn.execute("UPDATE clients SET last_seen = ?", (first,))
    reg.authenticate(token)
    assert reg.list()[0].last_seen == first


def test_secret_rotation_invalidates_tokens(db, registry):
    token = registry.create("desk", owner_name="tester", device_label="pytest")
    other = ClientRegistry(db, "y" * 64)
    assert other.authenticate(token) is None


def test_owner_and_device_required(registry):
    for owner, device in (("", "d"), ("o", ""), ("  ", "d"), ("o", "x" * 65), ("a\nb", "d")):
        with pytest.raises(ClientError):
            registry.create("c1", owner_name=owner, device_label=device)
    registry.create("c1", owner_name=" 测试员 ", device_label="test device")
    c = registry.get("c1")
    assert c.owner_name == "测试员" and c.device_label == "test device"


def test_list_by_owner_and_revoke_owner(registry):
    t1 = registry.create("desk", owner_name="测试员", device_label="Desktop")
    t2 = registry.create("cc", owner_name="测试员", device_label="Claude Code")
    t3 = registry.create("bob", owner_name="Bob", device_label="codex")
    assert [c.client_id for c in registry.list(owner_name="测试员")] == ["cc", "desk"]
    assert registry.revoke_owner("测试员") == ["cc", "desk"]
    assert registry.authenticate(t1) is None and registry.authenticate(t2) is None
    assert registry.authenticate(t3) is not None
    assert registry.revoke_owner("测试员") == []  # already revoked: no-op
    with pytest.raises(ClientError):
        registry.revoke_owner("nobody")


def test_update_quotas_and_labels(registry):
    registry.create("desk", owner_name="测试员", device_label="Desktop", daily_quota=10)
    c = registry.update("desk", monthly_quota=300, device_label="test device")
    assert (c.daily_quota, c.monthly_quota, c.device_label) == (10, 300, "test device")
    c = registry.update("desk", daily_quota=None)
    assert c.daily_quota is None
    for bad in (-1, 1.5, True):
        with pytest.raises(ClientError):
            registry.update("desk", daily_quota=bad)
    with pytest.raises(ClientError):
        registry.update("ghost", daily_quota=1)
    with pytest.raises(ClientError):
        registry.update("desk")


def test_concurrent_create_same_id_has_one_success_and_one_client_error(registry, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from app.services import clients

    barrier = Barrier(2)
    generate = clients.generate_token

    def simultaneous_token():
        token = generate()
        barrier.wait(timeout=5)
        return token

    def create(_):
        try:
            return ("created", registry.create("race-device", owner_name="test", device_label="synthetic"))
        except clients.ClientError as exc:
            return ("refused", str(exc))

    monkeypatch.setattr(clients, "generate_token", simultaneous_token)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(create, range(2)))
    assert sorted(kind for kind, _ in results) == ["created", "refused"]
    assert "already exists" in next(value for kind, value in results if kind == "refused")
    token = next(value for kind, value in results if kind == "created")
    assert registry.authenticate(token).client_id == "race-device"
    assert [client.client_id for client in registry.list()] == ["race-device"]
