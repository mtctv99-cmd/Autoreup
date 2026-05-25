import hashlib
from pathlib import Path

import pytest

from sever.services.browser_profile_sessions import browser_profile_devtools_port
from sever.services.tts_service import TikTokRateLimitedError, TikTokSessionLease, TikTokSessionPool, TikTokTTSEngine


class FakeRedis:
    def __init__(self):
        self.values = {}

    async def incr(self, key):
        value = int(self.values.get(key, 0)) + 1
        self.values[key] = value
        return value

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.values:
            return False
        self.values[key] = value
        return True

    async def get(self, key):
        return self.values.get(key)

    async def delete(self, key):
        self.values.pop(key, None)
        return 1


def test_tiktok_session_pool_does_not_put_raw_session_in_redis_keys():
    pool = TikTokSessionPool(redis=FakeRedis())
    session_id = "secret-session-id"
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()

    assert pool.lease_key(session_id) == f"tts:tiktok:session_lease:{digest}"
    assert pool.cooldown_key(session_id) == f"tts:tiktok:session_cooldown:{digest}"
    assert session_id not in pool.lease_key(session_id)
    assert session_id not in pool.cooldown_key(session_id)


@pytest.mark.asyncio
async def test_acquire_rotates_sessions_per_request_and_skips_leased_accounts():
    redis = FakeRedis()
    pool = TikTokSessionPool(redis=redis, lease_ttl_seconds=30, cooldown_seconds=300)
    sessions = ["session-a", "session-b", "session-c"]

    first = await pool.acquire(sessions)
    second = await pool.acquire(sessions)
    third = await pool.acquire(sessions)

    assert first is not None
    assert second is not None
    assert third is not None
    assert [first.session_id, second.session_id, third.session_id] == sessions

    unavailable = await pool.acquire(sessions)
    assert unavailable is None

    await pool.release(first)
    fourth = await pool.acquire(sessions)
    assert fourth is not None
    assert fourth.session_id == "session-a"


@pytest.mark.asyncio
async def test_acquire_skips_sessions_in_cooldown_until_cooldown_is_cleared():
    redis = FakeRedis()
    pool = TikTokSessionPool(redis=redis, lease_ttl_seconds=30, cooldown_seconds=300)
    sessions = ["session-a", "session-b"]

    first = await pool.acquire(sessions)
    assert first is not None
    await pool.cooldown(first)
    await pool.release(first)

    second = await pool.acquire(sessions)
    assert second is not None
    assert second.session_id == "session-b"

    await pool.release(second)
    redis.values.pop(pool.cooldown_key("session-a"), None)

    third = await pool.acquire(sessions)
    assert third is not None
    assert third.session_id == "session-a"


@pytest.mark.asyncio
async def test_tiktok_engine_waits_for_available_session_without_consuming_api_attempts(monkeypatch, tmp_path):
    engine = TikTokTTSEngine(redis=FakeRedis())
    lease = TikTokSessionLease(session_id="session-a", token="token-a")
    acquired = [None, None, lease]
    requests = []

    async def fake_acquire(session_ids):
        return acquired.pop(0)

    async def fake_release(value):
        pass

    async def fake_run_request(text, voice_id, session_id, endpoint, output_path):
        requests.append((voice_id, session_id))
        return True

    async def fake_sleep(seconds):
        pass

    monkeypatch.setattr(engine, "_session_ids", lambda: ["session-a"])
    monkeypatch.setattr(engine._session_pool, "acquire", fake_acquire)
    monkeypatch.setattr(engine._session_pool, "release", fake_release)
    monkeypatch.setattr(engine, "_run_request", fake_run_request)
    monkeypatch.setattr("sever.services.tts_service.asyncio.sleep", fake_sleep)

    result = await engine.generate("hello", "BV074_streaming", str(tmp_path / "out.mp3"))

    assert result is True
    assert requests == [("BV074_streaming", "session-a")]


@pytest.mark.asyncio
async def test_tiktok_engine_releases_session_after_success(monkeypatch, tmp_path):
    engine = TikTokTTSEngine(redis=FakeRedis())
    lease = TikTokSessionLease(session_id="session-a", token="token-a")
    released = []

    async def fake_acquire(session_ids):
        return lease

    async def fake_release(value):
        released.append(value)

    async def fake_run_request(text, voice_id, session_id, endpoint, output_path):
        return True

    monkeypatch.setattr(engine, "_session_ids", lambda: ["session-a"])
    monkeypatch.setattr(engine._session_pool, "acquire", fake_acquire)
    monkeypatch.setattr(engine._session_pool, "release", fake_release)
    monkeypatch.setattr(engine, "_run_request", fake_run_request)

    result = await engine.generate("hello", "BV074_streaming", str(tmp_path / "out.mp3"))

    assert result is True
    assert released == [lease]


@pytest.mark.asyncio
async def test_tiktok_engine_cools_down_session_on_rate_limit(monkeypatch, tmp_path):
    engine = TikTokTTSEngine(redis=FakeRedis())
    lease = TikTokSessionLease(session_id="session-a", token="token-a")
    cooled_down = []
    released = []

    async def fake_acquire(session_ids):
        return lease

    async def fake_cooldown(value):
        cooled_down.append(value)

    async def fake_release(value):
        released.append(value)

    async def fake_run_request(text, voice_id, session_id, endpoint, output_path):
        raise TikTokRateLimitedError("rate limit")

    monkeypatch.setattr(engine, "_session_ids", lambda: ["session-a"])
    monkeypatch.setattr(engine._session_pool, "acquire", fake_acquire)
    monkeypatch.setattr(engine._session_pool, "cooldown", fake_cooldown)
    monkeypatch.setattr(engine._session_pool, "release", fake_release)
    monkeypatch.setattr(engine, "_run_request", fake_run_request)

    result = await engine.generate("hello", "BV074_streaming", str(tmp_path / "out.mp3"))

    assert result is False
    assert cooled_down == [lease, lease, lease]
    assert released == [lease, lease, lease]


@pytest.mark.asyncio
async def test_tiktok_engine_keeps_requested_voice_across_retries(monkeypatch, tmp_path):
    engine = TikTokTTSEngine(redis=FakeRedis())
    lease = TikTokSessionLease(session_id="session-a", token="token-a")
    requests = []

    async def fake_acquire(session_ids):
        return lease

    async def fake_release(value):
        pass

    async def fake_run_request(text, voice_id, session_id, endpoint, output_path):
        requests.append(voice_id)
        return False

    async def fake_sleep(seconds):
        pass

    monkeypatch.setattr(engine, "_session_ids", lambda: ["session-a"])
    monkeypatch.setattr(engine._session_pool, "acquire", fake_acquire)
    monkeypatch.setattr(engine._session_pool, "release", fake_release)
    monkeypatch.setattr(engine, "_run_request", fake_run_request)
    monkeypatch.setattr("sever.services.tts_service.asyncio.sleep", fake_sleep)

    result = await engine.generate("hello", "BV075_streaming", str(tmp_path / "out.mp3"))

    assert result is False
    assert requests == ["BV075_streaming", "BV075_streaming", "BV075_streaming"]


def test_tiktok_engine_uses_db_session_without_browser_cookie(monkeypatch):
    monkeypatch.setattr(
        "sever.services.tts_service.TikTokAccountDB.list",
        lambda group_name=None: [
            {
                "id": 8,
                "name": "TikTok Main",
                "data": {"browser_profile_id": "tt-main", "sessionid": "sid-from-db"},
                "status": "alive",
                "group_name": "tts_pool",
            }
        ],
    )
    session_reads = []
    monkeypatch.setattr(
        "sever.services.tts_service.read_tiktok_session_from_browser_profile",
        lambda profile_path, devtools_port=None: session_reads.append((profile_path, devtools_port)) or None,
    )

    engine = TikTokTTSEngine(redis=FakeRedis())

    assert engine._session_ids() == ["sid-from-db"]
    assert session_reads == []



def test_tiktok_engine_resolves_session_from_linked_browser_profile(monkeypatch):
    monkeypatch.setattr(
        "sever.services.tts_service.TikTokAccountDB.list",
        lambda group_name=None: [
            {
                "id": 8,
                "name": "TikTok Main",
                "data": {"browser_profile_id": "tt-main"},
                "status": "alive",
                "group_name": "tts_pool",
            }
        ],
    )
    monkeypatch.setattr(
        "sever.services.tts_service.BrowserProfilesDB.get",
        lambda profile_id: {"id": profile_id, "config": {"profile_path": "/profiles/tt-main"}},
    )
    session_reads = []

    def fake_read_session(profile_path, devtools_port=None):
        session_reads.append((profile_path, devtools_port))
        return "sid-from-profile"

    monkeypatch.setattr("sever.services.tts_service.read_tiktok_session_from_browser_profile", fake_read_session)
    updated_accounts = []
    monkeypatch.setattr(
        "sever.services.tts_service.TikTokAccountDB.update_data",
        lambda account_id, data: updated_accounts.append((account_id, data)),
    )

    engine = TikTokTTSEngine(redis=FakeRedis())

    assert engine._session_ids() == ["sid-from-profile"]
    assert session_reads == [("/profiles/tt-main", browser_profile_devtools_port("tt-main"))]
    assert updated_accounts == [(8, {"browser_profile_id": "tt-main", "sessionid": "sid-from-profile"})]


def test_tts_adapter_passes_redis_to_tiktok_service(monkeypatch):
    from sever.adapters_tts import TTSAdapter

    redis = object()
    captured = []

    class Service:
        _tiktok = object()

    def fake_get_tts_service(*, redis=None):
        captured.append(redis)
        return Service()

    monkeypatch.setattr("sever.adapters_tts.get_tts_service", fake_get_tts_service)

    adapter = TTSAdapter(redis=redis)
    generator, voice = adapter._resolve_tiktok("BV074_streaming")

    assert generator is Service._tiktok
    assert voice == "BV074_streaming"
    assert captured == [redis]


def test_tts_service_with_redis_uses_redis_backed_tiktok_engine():
    from sever.services.tts_service import get_tts_service

    redis = object()

    service = get_tts_service(redis=redis)

    assert service._tiktok._session_pool._redis is redis


@pytest.mark.asyncio
async def test_omnivoice_engine_invokes_cli_with_reference_voice(monkeypatch, tmp_path):
    from sever.services import tts_service
    from sever.services.tts_service import OmniVoiceTTSEngine

    root = tmp_path / "OmniVoice-Studio"
    ref_dir = root / "voice_refs" / "voice-a"
    ref_dir.mkdir(parents=True)
    (ref_dir / "ref.wav").write_bytes(b"ref")
    (ref_dir / "ref.txt").write_text("reference text", encoding="utf-8")
    output = tmp_path / "out.mp3"
    commands = []

    class FakeProcess:
        returncode = 0

        async def communicate(self):
            output.with_suffix(".omnivoice.wav").write_bytes(b"wav")
            return b"", b""

        def kill(self):
            pass

    async def fake_create_subprocess_exec(*command, **kwargs):
        commands.append((command, kwargs))
        return FakeProcess()

    def fake_convert(wav_path: Path, output_path: Path) -> None:
        assert wav_path == output.with_suffix(".omnivoice.wav")
        output_path.write_bytes(b"mp3")

    monkeypatch.setattr(tts_service, "get_omnivoice_root", lambda: str(root))
    monkeypatch.setattr(tts_service, "get_omnivoice_model", lambda: "test/model")
    monkeypatch.setattr(tts_service, "get_omnivoice_device", lambda: "cpu")
    monkeypatch.setattr(tts_service, "get_omnivoice_timeout_seconds", lambda: 30)
    monkeypatch.setattr(tts_service.asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(tts_service.F5TTSEngine, "_convert_wav_to_output", staticmethod(fake_convert))

    result = await OmniVoiceTTSEngine().generate("hello", "voice-a", str(output))

    assert result is True
    assert output.read_bytes() == b"mp3"
    command, kwargs = commands[0]
    assert command[:3] == (tts_service.sys.executable, "-m", "sever.tools.omnivoice_infer")
    assert "--model" in command
    assert "test/model" in command
    assert "--ref_audio" in command
    assert str(ref_dir / "ref.wav") in command
    assert "reference text" in command
    assert "--device" in command
    assert "cpu" in command
    assert kwargs["cwd"] == str(root)
    assert str(root) in kwargs["env"]["PYTHONPATH"]


def test_tts_worker_constructs_default_adapter_with_redis():
    from sever.workers.tts_worker import TTSWorker

    redis = object()
    worker = object.__new__(TTSWorker)

    TTSWorker.__init__(
        worker,
        redis=redis,
        blackboard=object(),
        queue_consumer=object(),
        heartbeat=object(),
        inflight=object(),
        metrics=object(),
        stage="tts",
        queue_name="queue:tts",
        worker_id="tts-test",
    )

    assert worker._adapter._redis is redis
