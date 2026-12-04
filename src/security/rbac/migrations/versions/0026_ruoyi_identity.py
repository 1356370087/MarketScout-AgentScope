"""Install the RuoYi v2 identity schema without touching live account data."""

from pathlib import Path

from alembic import op

revision = "0026_ruoyi_identity"
down_revision = "0025_business_time_seconds"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    directory = Path(__file__).resolve().parents[1]
    conn.exec_driver_sql("CREATE SCHEMA ruoyi")
    conn.exec_driver_sql("SET LOCAL search_path TO ruoyi, public")
    for statement in (directory / "ruoyi_v2_schema.sql").read_text("utf-8").split(";"):
        if statement.strip():
            conn.exec_driver_sql(statement)
    for statement in (directory / "ruoyi_accounts.sql").read_text("utf-8").split("-- next"):
        if statement.strip():
            conn.exec_driver_sql(statement)
    conn.exec_driver_sql("SET LOCAL search_path TO public")


def downgrade():
    raise RuntimeError("Retain the RuoYi identity schema when rolling back the application")
