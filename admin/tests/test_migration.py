"""Transactional exercises on an empty, migrated acceptance database."""

import os
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from security.rbac.models import User, UserRole
from security.rbac.passwords import hash_password, verify_password
from security.rbac.services import email_tokens
from security.rbac.services.bootstrap import bootstrap_admin
from security.rbac.services.roles import create_role
from security.rbac.settings import get_settings
from security.ruoyi.migration import copy_identity


@pytest_asyncio.fixture
async def connection(monkeypatch):
    url = os.getenv("RUOYI_EMPTY_TEST_DATABASE_URL")
    if not url:
        pytest.skip("需要未执行身份导入的独立若依验收库")
    assert make_url(url).database not in {"market_scout", "postgres", "template0", "template1"}
    monkeypatch.setenv("IAM_TOKEN_DIGEST_SECRET", "migration-fixture")
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            txn = await conn.begin()
            await conn.execute(text("SET LOCAL search_path=marketscout_compat,public"))
            assert not await conn.scalar(text("SELECT EXISTS(SELECT 1 FROM ruoyi.ms_cutover)"))
            try:
                yield conn
            finally:
                await txn.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_first_admin_on_empty_ruoyi_install(connection):
    assert (await copy_identity(connection))["matched"]["iam_users"] == 0
    await connection.execute(text("SET LOCAL search_path=ruoyi,marketscout_compat,public"))
    async with AsyncSession(bind=connection) as db:
        args = {"email": "initial@example.com", "password": "One-time-setup-password-123"}
        admin = await bootstrap_admin(db, **args)
        assert admin and await bootstrap_admin(db, **args) is None
        assert await db.scalar(text("SELECT subject_id FROM ruoyi.sys_identity_subject")) == str(
            admin.id
        )


@pytest.mark.asyncio
async def test_existing_ownership_roles_password_and_single_use_links(connection):
    from market_scout.knowledge.authz import document_read_sql

    owner, other = (str(uuid4()) for _ in range(2))
    password = "原有密码e\u0301" * 12
    email = "owner@" + "a" * 55 + ".example.com"
    async with AsyncSession(
        bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
    ) as db:
        db.add_all(
            [
                User(
                    id=owner,
                    email=email,
                    email_normalized=email,
                    password_hash=hash_password(password),
                    display_name="研究成员" * 40,
                    status="pending_email",
                    authz_version=7,
                ),
                User(
                    id=other,
                    email="second@example.com",
                    email_normalized="second@example.com",
                    status="disabled",
                ),
            ]
        )
        await db.flush()
        role = await create_role(
            db,
            code="original",
            name="原研究角色",
            description=None,
            permission_codes=["document.read_own"],
        )
        db.add(UserRole(user_id=owner, role_id=role.id))
        link = await email_tokens.issue(
            db, user_id=owner, purpose="email_verification", settings=get_settings()
        )
        await db.commit()
    doc = await connection.scalar(
        text("""INSERT INTO research_documents(owner_id,filename,media_type,size_bytes,
        sha256,storage_key,status) VALUES(cast(:owner AS uuid),'既有文档','text/plain',3,repeat('a',64),'fixture.txt','ready') RETURNING id"""),
        {"owner": owner},
    )
    workspace = await connection.scalar(
        text("INSERT INTO knowledge_workspaces(kind,name) VALUES('team','既有工作空间') RETURNING id")
    )
    await connection.execute(
        text("""INSERT INTO knowledge_workspace_members(workspace_id,user_id,role)
        VALUES(:workspace,cast(:owner AS uuid),'owner')"""),
        {"workspace": workspace, "owner": owner},
    )
    kb = await connection.scalar(
        text("""INSERT INTO knowledge_bases(owner_id,workspace_id,name)
        VALUES(cast(:owner AS uuid),:workspace,'既有知识库') RETURNING id"""),
        {"owner": owner, "workspace": workspace},
    )
    assert (await copy_identity(connection))["matched"]["iam_users"] == 2
    assert (await copy_identity(connection))["status"] == "already_applied"
    await connection.execute(text("SET LOCAL search_path=ruoyi,marketscout_compat,public"))
    async with AsyncSession(bind=connection, join_transaction_mode="create_savepoint") as db:
        user = await db.get(User, owner)
        assert user.email == email and len(user.display_name) == 160 and user.authz_version == 7
        assert verify_password(password, user.password_hash)
        assert [r.role.code for r in user.roles] == ["original"]
        sub = await db.scalar(
            text("SELECT subject_id FROM ruoyi.sys_identity_subject WHERE subject_id=:owner"),
            {"owner": owner},
        )
        query = text(
            "SELECT d.id FROM research_documents d WHERE d.id=:id AND "
            + document_read_sql("cast(:who AS uuid)")
        )
        assert await db.scalar(query, {"who": sub, "id": doc}) == doc
        assert await db.scalar(query, {"who": other, "id": doc}) is None
        assert (
            await db.scalar(
                text("""SELECT kb.id FROM knowledge_bases kb JOIN knowledge_workspace_members m
            ON m.workspace_id=kb.workspace_id WHERE m.user_id=cast(:sub AS uuid) AND kb.id=:kb"""),
                {"sub": sub, "kb": kb},
            )
            == kb
        )
        verified = await email_tokens.verify_email_with_token(
            db, raw_token=link, settings=get_settings()
        )
        assert verified.status == "pending_approval"
        with pytest.raises(email_tokens.TokenNotFound):
            await email_tokens.consume(db, raw_token=link, purpose="email_verification")
