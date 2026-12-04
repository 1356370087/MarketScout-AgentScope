"""Rehearse or seal an identity cutover in a single PostgreSQL transaction."""

import argparse
import asyncio
import json

from sqlalchemy import text

from security.rbac.database import get_engine

MENUS = (
    ("平台概览", "/admin", ("platform.operations.read",)),
    ("配置中心", "/admin/configurations", ("platform.config.read", "platform.config.personal")),
    ("模型与凭据", "/admin/models", ("platform.credentials.manage", "platform.credentials.personal")),
    ("工具与安全策略", "/admin/tools", ("platform.config.read",)),
    ("任务与 Worker", "/admin/operations", ("platform.operations.read",)),
    ("用量与配额", "/admin/usage", ("platform.usage.read", "platform.quotas.write")),
    ("成员与权限", "/admin/members", ("iam.users.read", "iam.roles.read")),
    ("审计记录", "/admin/audit", ("iam.audit.read", "platform.audit.read")),
)


async def copy_identity(conn) -> dict:
    """Copy and compare the identity rows in the caller's transaction."""
    await conn.execute(text("LOCK TABLE ruoyi.ms_cutover IN EXCLUSIVE MODE"))
    if await conn.scalar(text("SELECT EXISTS(SELECT 1 FROM ruoyi.ms_cutover)")):
        return {"status": "already_applied"}
    # Keep the source consistent through the final copy, including role changes
    # and consumption of verification links. A rehearsal rolls everything back.
    await conn.execute(
        text(
            "LOCK TABLE public.iam_users,public.iam_roles,public.iam_permissions,"
            "public.iam_role_permissions,public.iam_user_roles,public.iam_sessions,public.iam_email_tokens IN SHARE MODE"
        )
    )
    await conn.execute(
        text("""INSERT INTO ruoyi.sys_menu(menu_name,perms,menu_type,status,visible)
        SELECT left(name,50),code,'F','0','1' FROM marketscout_compat.iam_permissions""")
    )
    for order, (name, path, perms) in enumerate(MENUS):
        await conn.execute(
            text("""INSERT INTO ruoyi.sys_menu(menu_name,path,menu_type,order_num,remark)
            VALUES (:name,:path,'C',:position,:permissions)"""),
            {"name": name, "path": path, "position": order, "permissions": ",".join(perms)},
        )
    # The adapters preserve the application IDs and register the RuoYi
    # subject in the same transaction as its sys_user.
    copies = {
        "iam_users": "id,email,email_normalized,password_hash,display_name,status,email_verified_at,authz_version,failed_login_count,locked_until,create_time,update_time,created_at,updated_at,is_deleted",
        "iam_roles": "id,code,name,description,is_system,create_time,update_time,created_at,updated_at,is_deleted",
        "iam_user_roles": "id,user_id,role_id,assigned_by,assigned_at",
        "iam_role_permissions": "id,role_id,permission_id",
        "iam_email_tokens": "id,user_id,purpose,digest,expires_at,used_at,create_time,update_time,created_at,updated_at,is_deleted",
    }
    counts = {}
    for relation, fields in copies.items():
        await conn.execute(
            text(
                f"INSERT INTO ruoyi.{relation} ({fields}) SELECT {fields} FROM marketscout_compat.{relation}"
            )
        )
        differences = await conn.scalar(
            text(f"""SELECT EXISTS(
            (SELECT {fields} FROM marketscout_compat.{relation} EXCEPT SELECT {fields} FROM ruoyi.{relation})
            UNION ALL (SELECT {fields} FROM ruoyi.{relation} EXCEPT SELECT {fields} FROM marketscout_compat.{relation}))""")
        )
        if differences:
            raise RuntimeError(f"identity_migration_mismatch:{relation}")
        counts[relation] = await conn.scalar(text(f"SELECT count(*) FROM ruoyi.{relation}"))
    await conn.execute(
        text("""INSERT INTO ruoyi.ms_previous_sessions(session_id,subject_id,auth_version)
        SELECT s.id,u.id,u.authz_version FROM marketscout_compat.iam_sessions s
        JOIN marketscout_compat.iam_users u ON u.id=s.user_id
        WHERE s.revoked_at IS NULL AND s.absolute_expires_at>now() AND u.status='active'""")
    )
    await conn.execute(text("INSERT INTO ruoyi.ms_cutover DEFAULT VALUES"))
    await conn.execute(
        text("""UPDATE marketscout_compat.platform_state SET initialized=true
        WHERE id=1 AND initialized=false AND EXISTS (
          SELECT 1 FROM ruoyi.iam_user_roles a JOIN ruoyi.iam_roles r ON r.id=a.role_id
          JOIN ruoyi.iam_users u ON u.id=a.user_id WHERE r.code='admin' AND u.status='active')""")
    )
    return {"status": "applied", "matched": counts}


async def migrate(*, apply: bool) -> dict:
    async with get_engine().connect() as conn:
        txn = await conn.begin()
        try:
            result = await copy_identity(conn)
            if apply:
                await txn.commit()
            elif result["status"] == "applied":
                result["status"] = "rehearsed"
            return result
        finally:
            if txn.is_active:
                await txn.rollback()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="提交身份切换数据，默认在核对后回滚")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(migrate(apply=args.apply)), ensure_ascii=False))
