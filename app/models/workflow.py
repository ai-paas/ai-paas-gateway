from datetime import datetime

from sqlalchemy import Boolean, Column, Integer, String, Text, DateTime, ForeignKey, Index, Sequence
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from .base import Base


class Workflow(Base):
    __tablename__ = "workflows"

    # PostgreSQL SERIAL 타입을 명시적으로 사용
    id = Column(
        Integer,
        Sequence('workflows_id_seq'),
        primary_key=True,
        index=True,
        autoincrement=True
    )

    # 실제 데이터 컬럼
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)

    # 메타 정보
    created_at = Column(
        DateTime(timezone=True),
        default=datetime.utcnow,
        server_default=func.now(),
        nullable=False
    )
    updated_at = Column(
        DateTime(timezone=True),
        default=datetime.utcnow,
        server_default=func.now(),
        onupdate=datetime.utcnow,
        nullable=False
    )

    created_by = Column(String(100), ForeignKey("members.member_id"), nullable=False)
    surro_workflow_id = Column(String(255), nullable=False, index=True)  # UUID 문자열
    deleted_at = Column(DateTime(timezone=True), nullable=True)
    deleted_by = Column(String(100), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    # 생성 요청은 'auto' 행만 넘겨받는다.
    registered_via = Column(
        String(20), nullable=True,
        comment="'auto' = 목록 조회의 자동 등록이 만든 행. NULL = 생성 API 또는 알 수 없음",
    )

    creator = relationship("Member", backref="created_workflows")

    __table_args__ = (
        Index('idx_workflows_active', 'surro_workflow_id', 'is_active', 'deleted_at'),
        Index(
            'idx_workflows_unique_active',
            'surro_workflow_id',
            unique=True,
            postgresql_where=Column('deleted_at').is_(None),
            sqlite_where=Column('deleted_at').is_(None),
        ),
        {'extend_existing': True}
    )


class WorkflowTemplate(Base):
    """템플릿 작성자 매핑.

    MLOps 는 단일 서비스 계정으로 템플릿을 만들어 실제 작성자를 알 수 없다. 게이트웨이가 생성 때
    작성자를 기록하고, 수정과 삭제는 작성자나 admin 만 하게 한다. 매핑이 없는 템플릿(이 테이블이
    생기기 전 것, MLOps 에서 직접 만든 것)은 admin 만 고친다.
    """
    __tablename__ = "workflow_templates"

    id = Column(Integer, primary_key=True, autoincrement=True)
    surro_template_id = Column(String(255), nullable=False, unique=True, index=True)
    created_by = Column(String(100), ForeignKey("members.member_id"), nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        default=datetime.utcnow,
        server_default=func.now(),
        nullable=False,
    )
