"""Live PostgreSQL reauthorization and fenced migration of a paused research run."""

import asyncio
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url


@pytest.mark.asyncio
async def test_revocation_and_explicit_owner_rebind(monkeypatch, tmp_path):
    url = os.environ.get("RUOYI_TEST_DATABASE_URL")
    if not url:
        pytest.skip("需要已迁移的独立若依 PostgreSQL 验收库")
    if make_url(url).database in {"postgres", "market_scout", "template0", "template1"}:
        pytest.fail("请使用独立命名的验收库")
    monkeypatch.setenv("IAM_DATABASE_URL", url)
    monkeypatch.setenv("IAM_IDENTITY_PROVIDER", "ruoyi")
    monkeypatch.setenv("LOCAL_DEV_AUTH_BYPASS", "false")
    from market_scout.agentscope_runtime.production import authorize_run_owner
    from market_scout.agentscope_runtime.recovery import RecoverySession
    from market_scout.agentscope_runtime.recovery_store import RecoveryStore
    from market_scout.agentscope_runtime.research_pipeline import ResearchSnapshot
    from market_scout.api.stream_host import _reauthorize_stream
    from market_scout.api.streams import StreamOptions, _public_event_iterator
    from market_scout.events.public import RunEventStore
    from security.rbac.database import dispose_engine, get_engine
    from security.ruoyi.provider import rebind_legacy_run

    await dispose_engine()
    engine = get_engine()
    owner, sid, legacy, run = (str(uuid4()) for _ in range(4))
    args = {"owner": owner, "sid": sid, "old": legacy, "email": owner + "@example.com"}
    ledger = RecoveryStore("sqlite+aiosqlite:///" + (tmp_path / "recovery.db").as_posix())
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("""INSERT INTO ruoyi.iam_users(id,email,email_normalized,status,authz_version)
                VALUES (cast(:owner AS uuid),:email,:email,'active',1)"""),
                args,
            )
            await conn.execute(
                text("""INSERT INTO ruoyi.iam_user_roles(user_id,role_id)
                SELECT cast(:owner AS uuid),id FROM ruoyi.iam_roles WHERE code='researcher'"""),
                args,
            )
            await conn.execute(
                text("""INSERT INTO ruoyi.sys_sso_session(sid,session_secret_hash,user_id,subject_id,auth_version,
                auth_time,last_seen_at,idle_expires_at,absolute_expires_at,acr,amr,create_time)
                SELECT :sid,repeat('0',64),user_id,subject_id,1,now(),now(),now()+interval '1 hour',
                now()+interval '1 hour','urn:ruoyi:acr:pwd','["pwd"]',now()
                FROM ruoyi.sys_identity_subject WHERE subject_id=:owner"""),
                args,
            )
            await conn.execute(
                text(
                    """INSERT INTO ruoyi.ms_previous_sessions(session_id,subject_id,auth_version)
                       VALUES(cast(:old AS uuid),cast(:owner AS uuid),1)"""
                ),
                args,
            )
        fresh = {"identity": {"session_id": sid, "authz_version": 1, "provider": "ruoyi"}}
        principal = await authorize_run_owner(owner, fresh)
        assert principal and principal.has("research.run.create")
        await ledger.create_tables()
        await ledger.create_run(
            owner,
            ResearchSnapshot(
                run_id=run,
                config_fingerprint="fixture",
                status="waiting",
                application={"identity": {"session_id": legacy, "authz_version": 1}},
            ),
        )
        recovery = await RecoverySession.open(ledger, run, owner)
        try:
            assert not await rebind_legacy_run(recovery, principal, str(uuid4()))
            assert await rebind_legacy_run(recovery, principal, owner)
        finally:
            await recovery.close()
        restored, _ = await ledger.load(run, owner)
        assert restored.application["identity"] == fresh["identity"]
        assert await authorize_run_owner(owner, restored.application)
        stream = _public_event_iterator(
            RunEventStore(run, runs_dir=str(tmp_path)),
            principal=principal,
            options=StreamOptions(
                SimpleNamespace(sse_poll_interval_ms=5, sse_heartbeat_seconds=0),
                asyncio.Event(),
                _reauthorize_stream,
                0,
            ),
        )
        assert "keep-alive" in await anext(stream)
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE ruoyi.sys_identity_subject SET auth_version=2 WHERE subject_id=:owner"),
                args,
            )
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
        assert await authorize_run_owner(owner, restored.application) is None
    finally:
        await ledger.aclose()
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM ruoyi.ms_previous_sessions WHERE session_id=cast(:old AS uuid)"), args
            )
            await conn.execute(text("DELETE FROM ruoyi.sys_sso_session WHERE sid=:sid"), args)
            await conn.execute(
                text("DELETE FROM ruoyi.sys_identity_subject WHERE subject_id=:owner"), args
            )
            await conn.execute(text("DELETE FROM ruoyi.sys_user WHERE user_name=:owner"), args)
        await dispose_engine()
