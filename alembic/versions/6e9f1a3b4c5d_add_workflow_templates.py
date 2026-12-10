"""Add workflow_templates (template author mapping).

MLOps 는 단일 서비스 계정으로 템플릿을 만들어 실제 작성자를 알 수 없다. 그래서 일반 사용자 누구나
남의 템플릿을 고치거나 지울 수 있었다. 게이트웨이가 생성 때 작성자를 기록하고, 수정과 삭제는
작성자나 admin 만 하게 한다.

기존 템플릿은 작성자를 알 수 없어 행을 만들지 않는다. 행이 없는 템플릿은 admin 만 고친다.

Revision ID: 6e9f1a3b4c5d
Revises: 5d8e0f2a3b4c
Create Date: 2026-12-10 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "6e9f1a3b4c5d"
down_revision: Union[str, Sequence[str], None] = "5d8e0f2a3b4c"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "workflow_templates",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("surro_template_id", sa.String(length=255), nullable=False),
        sa.Column("created_by", sa.String(length=100), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["created_by"], ["members.member_id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_workflow_templates_surro_template_id"),
        "workflow_templates",
        ["surro_template_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_workflow_templates_surro_template_id"), table_name="workflow_templates")
    op.drop_table("workflow_templates")
