"""Prepare the pinned upstream sources used by the standalone identity service."""

import argparse
import hashlib
import shutil
import tarfile
import tempfile
import urllib.request
from pathlib import Path

COMMIT = "5b908acf2935a8f02bfdd8e4bcc3bcab0c01c6c6"
DIGEST = "aa1bb1ea2bc16ef81af74ea36cd3de3fab4a6d5abb48caf2ec10c06a30ff6018"


def replace(directory, filename, before, after):
    path = directory / filename
    source = path.read_text("utf-8")
    if source.count(before) != 1:
        raise ValueError(f"Unexpected upstream source: {filename}")
    path.write_text(source.replace(before, after), encoding="utf-8")


def prepare(target: Path, archive: Path):
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != DIGEST:
            raise ValueError("Unexpected RuoYi archive digest")
    prefix = f"RuoYi-FastAPI-{COMMIT}/ruoyi-fastapi-backend/"
    with tarfile.open(archive, "r:gz") as bundle:
        for item in bundle:
            if not item.isfile() or not item.name.startswith(prefix):
                continue
            relative = Path(item.name.removeprefix(prefix))
            if relative.parts[0].startswith(".") or relative.parts[0] in {"tests", "docs", "sql"}:
                continue
            path = target / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("wb") as out:
                shutil.copyfileobj(bundle.extractfile(item), out)
        (target / "LICENSE").write_bytes(bundle.extractfile(f"RuoYi-FastAPI-{COMMIT}/LICENSE").read())
    replace(
        target,
        "config/database.py",
        "{'timezone': 'UTC'}",
        "{'timezone': 'UTC', 'search_path': 'ruoyi,public'}",
    )
    replace(
        target,
        "config/database.py",
        "'-c timezone=UTC'",
        "'-c timezone=UTC -c search_path=ruoyi,public'",
    )
    replace(
        target,
        "module_admin/dao/login_dao.py",
        "from sqlalchemy import Row, and_, select",
        "from sqlalchemy import Row, and_, select, or_, func\nfrom security.rbac.emails import normalize_email",
    )
    replace(
        target,
        "module_admin/dao/login_dao.py",
        "SysUser.user_name == user_name",
        "SysUser.ms_email_normalized == normalize_email(user_name), "
        "or_(SysUser.ms_locked_until.is_(None), SysUser.ms_locked_until <= func.now())",
    )
    replace(
        target,
        "module_admin/entity/do/user_do.py",
        "    user_name = Column(",
        "    ms_email_normalized = Column(String(320))\n    ms_locked_until = Column(DbUtcDateTime())\n    user_name = Column(",
    )
    replace(
        target,
        "module_identity/entity/vo/interaction_vo.py",
        "user_name: str = Field(min_length=1, max_length=64",
        "user_name: str = Field(min_length=1, max_length=320",
    )
    replace(
        target,
        "module_identity/service/identity_service.py",
        "        username_digest = OidcUtil.hash_sensitive_identifier(user_name,",
        "        from security.rbac.emails import normalize_email\n"
        "        user_name = normalize_email(user_name)\n"
        "        username_digest = OidcUtil.hash_sensitive_identifier(user_name,",
    )
    replace(
        target,
        "utils/pwd_util.py",
        "        return (",
        "        if hashed_password and hashed_password.startswith('$argon2id$'):\n"
        "            from security.rbac.passwords import verify_password\n"
        "            return verify_password(plain_password, hashed_password)\n        return (",
    )
    replace(
        target,
        "module_identity/service/interaction_service.py",
        "await UserService.validate_password_services(redis, body.new_password)\n            user.password = PwdUtil.get_password_hash(body.new_password)",
        "from security.rbac.passwords import validate_password, hash_password\n"
        "            user.password = hash_password(validate_password(body.new_password))",
    )

    controller = "module_identity/controller/token_controller.py"
    replace(
        target,
        controller,
        "    client_id = form.get('client_id')\n    authorization = request.headers.get('authorization')",
        "    client_id = form.get('client_id')\n    supplied_secret = None\n    authorization = request.headers.get('authorization')",
    )
    replace(
        target,
        controller,
        "client_id, _ = OidcUtil.parse_basic_credentials(authorization)",
        "client_id, supplied_secret = OidcUtil.parse_basic_credentials(authorization)",
    )
    replace(
        target,
        controller,
        "    await OidcRateLimiter.enforce(redis, key, limit=_RATE_LIMIT, window_seconds=_RATE_WINDOW_SECONDS)",
        "    from security.ruoyi.limits import introspection_bucket\n"
        "    key, limit = introspection_bucket(endpoint, client_id, supplied_secret, key, _RATE_LIMIT)\n"
        "    await OidcRateLimiter.enforce(redis, key, limit=limit, window_seconds=_RATE_WINDOW_SECONDS)",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path)
    parser.add_argument("--archive", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        archive = args.archive
        if archive is None:
            archive = Path(tmp) / "upstream.tar.gz"
            urllib.request.urlretrieve(
                f"https://codeload.github.com/insistence/RuoYi-FastAPI/tar.gz/{COMMIT}", archive
            )
        prepare(args.target, archive)
