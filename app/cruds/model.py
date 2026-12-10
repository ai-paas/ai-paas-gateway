from datetime import datetime
from typing import Dict, List, Optional, Set

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.models.model import Model
from app.schemas.model import ModelCreate, ModelUpdate


class ModelCRUD:
    """모델 CRUD 작업 클래스 - Inno DB에서 사용자별 모델 ID만 관리"""

    def get_model(self, db: Session, model_id: int) -> Optional[Model]:
        """ID로 모델 조회"""
        return db.query(Model).filter(
            and_(Model.id == model_id, Model.deleted_at.is_(None))
        ).first()

    def get_models(
            self,
            db: Session,
            skip: int = 0,
            limit: int = 100,
            provider_id: Optional[int] = None,
            type_id: Optional[int] = None,
            format_id: Optional[int] = None,
            search: Optional[str] = None,
            is_active: Optional[bool] = True
    ) -> List[Model]:
        """모델 목록 조회"""
        query = db.query(Model).filter(Model.deleted_at.is_(None))

        # 필터링 조건 추가
        if provider_id:
            query = query.filter(Model.provider_id == provider_id)
        if type_id:
            query = query.filter(Model.type_id == type_id)
        if format_id:
            query = query.filter(Model.format_id == format_id)
        if is_active is not None:
            query = query.filter(Model.is_active == is_active)

        # 검색 조건 추가
        if search:
            search_term = f"%{search}%"
            query = query.filter(
                or_(
                    Model.name.ilike(search_term),
                    Model.description.ilike(search_term)
                )
            )

        return query.offset(skip).limit(limit).all()

    def get_models_count(
            self,
            db: Session,
            provider_id: Optional[int] = None,
            type_id: Optional[int] = None,
            format_id: Optional[int] = None,
            search: Optional[str] = None,
            is_active: Optional[bool] = True
    ) -> int:
        """모델 총 개수 조회"""
        query = db.query(Model).filter(Model.deleted_at.is_(None))

        # 필터링 조건 추가
        if provider_id:
            query = query.filter(Model.provider_id == provider_id)
        if type_id:
            query = query.filter(Model.type_id == type_id)
        if format_id:
            query = query.filter(Model.format_id == format_id)
        if is_active is not None:
            query = query.filter(Model.is_active == is_active)

        # 검색 조건 추가
        if search:
            search_term = f"%{search}%"
            query = query.filter(
                or_(
                    Model.name.ilike(search_term),
                    Model.description.ilike(search_term)
                )
            )

        return query.count()

    def get_models_by_member_id(
            self,
            db: Session,
            member_id: str,
            skip: int = 0,
            limit: int = 100
    ) -> List[int]:
        """특정 사용자가 만든 모델의 ID 목록 조회 (Surro API ID)"""
        models = db.query(Model).filter(
            and_(
                Model.created_by == member_id,
                Model.deleted_at.is_(None),
                Model.is_active == True,
            )
        ).offset(skip).limit(limit).all()

        # Surro API의 모델 ID만 반환
        return [model.surro_model_id for model in models if model.surro_model_id]

    def count_models_by_member_id(self, db: Session, member_id: str) -> int:
        """사용자가 소유한 모델 총 개수 반환"""
        return db.query(Model).filter(
            Model.created_by == member_id,
            Model.deleted_at.is_(None),
            Model.is_active == True,
        ).count()

    def count_catalog_models(self, db: Session) -> int:
        """카탈로그 모델 총 개수 반환"""
        return db.query(Model).filter(
            Model.is_catalog == True,
            Model.deleted_at.is_(None),
            Model.is_active == True,
        ).count()

    def get_catalog_models_paginated(
            self,
            db: Session,
            skip: int = 0,
            limit: int = 20
    ) -> List[Model]:
        """카탈로그 모델을 페이지네이션으로 조회"""
        return db.query(Model).filter(
            Model.is_catalog == True,
            Model.deleted_at.is_(None),
            Model.is_active == True,
        ).offset(skip).limit(limit).all()

    def get_user_models_paginated(
            self,
            db: Session,
            member_id: str,
            skip: int = 0,
            limit: int = 20
    ) -> List[Model]:
        """사용자 모델을 페이지네이션으로 조회"""
        return db.query(Model).filter(
            Model.created_by == member_id,
            Model.deleted_at.is_(None),
            Model.is_active == True,
        ).offset(skip).limit(limit).all()

    def get_model_by_surro_id(self, db: Session, surro_model_id: int, member_id: str) -> Optional[Model]:
        """Surro 모델 ID와 멤버 ID로 모델 조회"""
        return db.query(Model).filter(
            and_(
                Model.surro_model_id == surro_model_id,
                Model.created_by == member_id,
                Model.deleted_at.is_(None),
                Model.is_active == True,
            )
        ).first()

    def create_model_mapping(
            self,
            db: Session,
            surro_model_id: int,
            member_id: str,
            model_name: str = None,
            is_catalog: bool = False
    ) -> Model:
        """Surro 모델과 Inno 사용자 매핑 생성 (간소화된 버전)

        Args:
            db: 데이터베이스 세션
            surro_model_id: Surro API의 모델 ID
            member_id: 생성한 사용자 ID
            model_name: 모델 이름 (선택)
            is_catalog: MLOps visibility가 CATALOG인지 여부

        Returns:
            생성된 Model 객체
        """
        db_model = Model(
            surro_model_id=surro_model_id,  # Surro API의 모델 ID
            name=model_name or f"Model_{surro_model_id}",
            is_catalog=is_catalog,
            created_by=member_id,
            updated_by=member_id
        )
        db.add(db_model)
        db.commit()
        db.refresh(db_model)
        return db_model

    def upsert_model_mapping(
            self,
            db: Session,
            surro_model_id: int,
            member_id: str,
            model_name: str = None,
            is_catalog: bool = False
    ) -> Model:
        """활성 매핑을 갱신하거나 soft-delete 이력을 보존한 새 행을 만든다."""
        existing = self.get_model_by_surro_id(db, surro_model_id, member_id)

        if existing:
            existing.name = model_name or existing.name
            existing.is_catalog = is_catalog
            existing.updated_by = member_id
            existing.updated_at = datetime.utcnow()
            db.commit()
            db.refresh(existing)
            return existing

        return self.create_model_mapping(
            db=db,
            surro_model_id=surro_model_id,
            member_id=member_id,
            model_name=model_name,
            is_catalog=is_catalog
        )

    def soft_delete_missing_mappings(
            self,
            db: Session,
            member_id: str,
            active_surro_model_ids: List[int],
            deleted_by: Optional[str] = None
    ) -> int:
        """외부 목록에 없는 활성 매핑을 소프트 삭제한다."""
        # 빈 목록은 "전부 삭제됨"과 "업스트림 일시 장애"를 구분할 수 없다.
        if not active_surro_model_ids:
            return 0
        active_id_set = set(active_surro_model_ids)
        targets = db.query(Model).filter(
            and_(
                Model.created_by == member_id,
                Model.deleted_at.is_(None),
                Model.is_active == True
            )
        ).all()

        deleted_count = 0
        actor = deleted_by or member_id
        now = datetime.utcnow()

        for model in targets:
            if model.surro_model_id in active_id_set:
                continue
            model.is_active = False
            model.deleted_at = now
            model.deleted_by = actor
            model.updated_by = actor
            model.updated_at = now
            deleted_count += 1

        if deleted_count:
            db.commit()

        return deleted_count

    def delete_model_mapping(self, db: Session, surro_model_id: int, member_id: str) -> bool:
        """모델 매핑 소프트 삭제"""
        db_model = self.get_model_by_surro_id(db, surro_model_id, member_id)
        if not db_model:
            return False

        db_model.deleted_at = datetime.utcnow()
        db_model.deleted_by = member_id
        db_model.is_active = False

        db.commit()
        return True

    def check_model_ownership(self, db: Session, surro_model_id: int, member_id: str) -> bool:
        """사용자가 해당 모델의 소유자인지 확인"""
        model = self.get_model_by_surro_id(db, surro_model_id, member_id)
        return model is not None

    def get_accessible_visibility_map(
            self,
            db: Session,
            surro_model_ids: List[int],
            member_id: str,
    ) -> Dict[int, str]:
        """현재 사용자가 접근 가능한 관계 모델의 gateway 분류를 반환."""
        ids = set(surro_model_ids)
        if not ids:
            return {}

        mappings = db.query(Model).filter(
            Model.surro_model_id.in_(ids),
            Model.deleted_at.is_(None),
            Model.is_active == True,
            or_(
                Model.created_by == member_id,
                Model.is_catalog == True,
            ),
        ).all()

        visibility_by_id: Dict[int, str] = {}
        for mapping in mappings:
            visibility = "CATALOG" if mapping.is_catalog else "CUSTOM"
            if visibility == "CATALOG" or mapping.surro_model_id not in visibility_by_id:
                visibility_by_id[mapping.surro_model_id] = visibility
        return visibility_by_id

    def get_hidden_model_ids(
            self,
            db: Session,
            surro_model_ids: List[int],
            member_id: str,
    ) -> Set[int]:
        """게이트웨이 매핑은 있지만 현재 사용자가 쓸 수 없는 모델 ID(남의 커스텀 모델).

        워크플로우 참조 검사(`_ensure_component_refs_accessible`)와 같은 규칙이다. 본인 커스텀과
        카탈로그는 쓸 수 있고, 매핑이 하나도 없는 모델은 누구의 비공개 모델도 아니라 넣지 않는다.
        admin 은 검사하지 않으므로 admin 분기는 호출자가 한다.
        """
        ids = {i for i in surro_model_ids if i is not None}
        others = ids - set(self.get_accessible_visibility_map(db, list(ids), member_id))
        if not others:
            return set()
        rows = db.query(Model.surro_model_id).filter(
            Model.surro_model_id.in_(others),
            Model.deleted_at.is_(None),
        ).all()
        return {row[0] for row in rows}

    def get_active_mappings_brief(
            self,
            db: Session,
            surro_model_ids: List[int],
    ) -> List[tuple]:
        """활성(미삭제) 매핑의 (surro_model_id, is_catalog, created_by) 목록.

        목록 분류/노출 판정용 — 권한(created_by)과 soft-delete 상태는 gateway DB가 소스.
        """
        ids = {i for i in surro_model_ids if i is not None}
        if not ids:
            return []
        return db.query(
            Model.surro_model_id, Model.is_catalog, Model.created_by
        ).filter(
            Model.surro_model_id.in_(ids),
            Model.deleted_at.is_(None),
            Model.is_active == True,
        ).all()

    def sync_visibility_cache(
            self,
            db: Session,
            is_catalog_by_surro_id: Dict[int, bool],
    ) -> int:
        """MLOps visibility를 소스로 is_catalog 캐시를 정정. 갱신된 행 수 반환.

        분류의 단일 소스는 MLOps `visibility`이며 is_catalog는 그 로컬 캐시
        (DB-only 소비처: 대시보드 카운트, 관계 노드 보강, 접근 체크용).
        soft-delete된 행도 캐시는 최신으로 유지한다.
        """
        if not is_catalog_by_surro_id:
            return 0
        rows = db.query(Model).filter(
            Model.surro_model_id.in_(is_catalog_by_surro_id.keys()),
        ).all()
        changed = 0
        for row in rows:
            want = is_catalog_by_surro_id.get(row.surro_model_id)
            if want is not None and row.is_catalog != want:
                row.is_catalog = want
                row.updated_by = "visibility-sync"
                changed += 1
        if changed:
            db.commit()
        return changed

    # 기존 메서드들은 호환성을 위해 유지하되, 새로운 구조에 맞게 수정할 수 있음
    def get_model_by_name(self, db: Session, name: str, provider_id: int) -> Optional[Model]:
        """이름과 프로바이더로 모델 조회 (기존 호환성 유지)"""
        return db.query(Model).filter(
            and_(
                Model.name == name,
                Model.provider_id == provider_id,
                Model.deleted_at.is_(None),
                Model.is_active == True,
            )
        ).first()

    def create_model(self, db: Session, model: ModelCreate, created_by: str) -> Model:
        """모델 생성 (기존 호환성 유지)"""
        db_model = Model(
            name=model.name,
            description=model.description,
            provider_id=model.provider_id,
            type_id=model.type_id,
            format_id=model.format_id,
            parent_model_id=model.parent_model_id,
            registry_schema=model.registry_schema,
            created_by=created_by,
            updated_by=created_by
        )
        db.add(db_model)
        db.commit()
        db.refresh(db_model)
        return db_model

    def update_model(
            self,
            db: Session,
            model_id: int,
            model_update: ModelUpdate,
            updated_by: str
    ) -> Optional[Model]:
        """모델 정보 업데이트"""
        db_model = self.get_model(db, model_id)
        if not db_model:
            return None

        # 업데이트할 필드만 적용
        update_data = model_update.model_dump(exclude_unset=True, exclude_none=True)

        for field, value in update_data.items():
            setattr(db_model, field, value)

        db_model.updated_by = updated_by
        db_model.updated_at = datetime.utcnow()

        db.commit()
        db.refresh(db_model)
        return db_model

    def delete_model(self, db: Session, model_id: int, deleted_by: str) -> bool:
        """모델 소프트 삭제"""
        db_model = self.get_model(db, model_id)
        if not db_model:
            return False

        db_model.deleted_at = datetime.utcnow()
        db_model.deleted_by = deleted_by
        db_model.is_active = False

        db.commit()
        return True

    def activate_model(self, db: Session, model_id: int, updated_by: str) -> Optional[Model]:
        """모델 활성화"""
        db_model = self.get_model(db, model_id)
        if not db_model:
            return None

        db_model.is_active = True
        db_model.updated_by = updated_by
        db_model.updated_at = datetime.utcnow()

        db.commit()
        db.refresh(db_model)
        return db_model

    def deactivate_model(self, db: Session, model_id: int, updated_by: str) -> Optional[Model]:
        """모델 비활성화"""
        db_model = self.get_model(db, model_id)
        if not db_model:
            return None

        db_model.is_active = False
        db_model.updated_by = updated_by
        db_model.updated_at = datetime.utcnow()

        db.commit()
        db.refresh(db_model)
        return db_model

    def get_models_by_provider(self, db: Session, provider_id: int) -> List[Model]:
        """특정 프로바이더의 모든 모델 조회"""
        return db.query(Model).filter(
            and_(
                Model.provider_id == provider_id,
                Model.deleted_at.is_(None),
                Model.is_active == True,
            )
        ).all()

    def get_child_models(self, db: Session, parent_model_id: int) -> List[Model]:
        """특정 부모 모델의 자식 모델들 조회"""
        return db.query(Model).filter(
            and_(
                Model.parent_model_id == parent_model_id,
                Model.deleted_at.is_(None),
                Model.is_active == True,
            )
        ).all()

    def update_registry_info(
            self,
            db: Session,
            model_id: int,
            artifact_path: str,
            uri: str,
            updated_by: str
    ) -> Optional[Model]:
        """모델 레지스트리 정보 업데이트"""
        db_model = self.get_model(db, model_id)
        if not db_model:
            return None

        db_model.artifact_path = artifact_path
        db_model.uri = uri
        db_model.updated_by = updated_by
        db_model.updated_at = datetime.utcnow()

        db.commit()
        db.refresh(db_model)
        return db_model

    # 검색 및 필터링을 위한 추가 메서드들
    def search_models_by_member(
            self,
            db: Session,
            member_id: str,
            search: Optional[str] = None,
            provider_id: Optional[int] = None,
            type_id: Optional[int] = None,
            format_id: Optional[int] = None,
            skip: int = 0,
            limit: int = 20
    ) -> tuple[List[Model], int]:
        """사용자 모델 검색 (데이터와 총 개수 함께 반환)"""
        query = db.query(Model).filter(
            Model.created_by == member_id,
            Model.deleted_at.is_(None),
            Model.is_active == True,
        )

        # 필터링 조건 추가
        if provider_id:
            query = query.filter(Model.provider_id == provider_id)
        if type_id:
            query = query.filter(Model.type_id == type_id)
        if format_id:
            query = query.filter(Model.format_id == format_id)

        # 검색 조건 추가
        if search:
            search_term = f"%{search}%"
            query = query.filter(
                or_(
                    Model.name.ilike(search_term),
                    Model.description.ilike(search_term)
                )
            )

        total = query.count()
        models = query.offset(skip).limit(limit).all()

        return models, total

    def search_catalog_models(
            self,
            db: Session,
            search: Optional[str] = None,
            provider_id: Optional[int] = None,
            type_id: Optional[int] = None,
            format_id: Optional[int] = None,
            skip: int = 0,
            limit: int = 20
    ) -> tuple[List[Model], int]:
        """카탈로그 모델 검색 (데이터와 총 개수 함께 반환)"""
        query = db.query(Model).filter(
            Model.is_catalog == True,
            Model.deleted_at.is_(None),
            Model.is_active == True,
        )

        # 필터링 조건 추가
        if provider_id:
            query = query.filter(Model.provider_id == provider_id)
        if type_id:
            query = query.filter(Model.type_id == type_id)
        if format_id:
            query = query.filter(Model.format_id == format_id)

        # 검색 조건 추가
        if search:
            search_term = f"%{search}%"
            query = query.filter(
                or_(
                    Model.name.ilike(search_term),
                    Model.description.ilike(search_term)
                )
            )

        total = query.count()
        models = query.offset(skip).limit(limit).all()

        return models, total


# 싱글톤 인스턴스
model_crud = ModelCRUD()
