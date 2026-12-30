"""add rent schedules, invoices, and expenses

Revision ID: 8d4a9f17c2b1
Revises: ef76663c825c
Create Date: 2026-12-30
"""
from alembic import op
import sqlalchemy as sa


revision = "8d4a9f17c2b1"
down_revision = "ef76663c825c"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "rent_schedules",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenancy_id", sa.Integer(), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("frequency", sa.String(length=20), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("due_day", sa.Integer(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["tenancy_id"], ["tenancies.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("rent_schedules", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_rent_schedules_tenancy_id"), ["tenancy_id"], unique=False)

    op.create_table(
        "rent_invoices",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("schedule_id", sa.Integer(), nullable=False),
        sa.Column("period_start", sa.Date(), nullable=False),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column("issue_date", sa.Date(), nullable=False),
        sa.Column("due_date", sa.Date(), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.ForeignKeyConstraint(["schedule_id"], ["rent_schedules.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("schedule_id", "period_start", name="uq_rent_invoice_schedule_period"),
    )
    with op.batch_alter_table("rent_invoices", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_rent_invoices_schedule_id"), ["schedule_id"], unique=False)

    op.create_table(
        "expenses",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("landlord_id", sa.Integer(), nullable=False),
        sa.Column("property_id", sa.Integer(), nullable=True),
        sa.Column("category", sa.String(length=80), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("expense_date", sa.Date(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["landlord_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["property_id"], ["properties.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("expenses", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_expenses_landlord_id"), ["landlord_id"], unique=False)
        batch_op.create_index(batch_op.f("ix_expenses_property_id"), ["property_id"], unique=False)


def downgrade():
    with op.batch_alter_table("expenses", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_expenses_property_id"))
        batch_op.drop_index(batch_op.f("ix_expenses_landlord_id"))
    op.drop_table("expenses")

    with op.batch_alter_table("rent_invoices", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_rent_invoices_schedule_id"))
    op.drop_table("rent_invoices")

    with op.batch_alter_table("rent_schedules", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_rent_schedules_tenancy_id"))
    op.drop_table("rent_schedules")
