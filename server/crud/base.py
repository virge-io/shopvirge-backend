# Copyright 2024 René Dohmen <acidjunk@gmail.com>
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
from typing import Any, Generic, List, Optional, Sequence, Tuple, Type, TypeVar
from uuid import UUID

import structlog
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from more_itertools import one
from sqlalchemy import String, cast, or_
from sqlalchemy.inspection import inspect as sa_inspect
from sqlalchemy.sql import expression

from server.api.models import transform_json
from server.db import db
from server.db import models as db_models
from server.db.database import BaseModel

logger = structlog.getLogger()


def _translation_model(name: str) -> Optional[Type[Any]]:
    """Resolve the ``<name>TranslationTable`` class on ``server.db.models``.

    This lookup used to go through this module's ``globals()``, which silently
    made four otherwise-unused imports load-bearing — removing one of them left
    ``translation_model`` as ``None`` and raised ``TypeError`` at call time
    rather than at import time. Resolving against the models module keeps the
    mapping dynamic without that hidden coupling.
    """
    return getattr(db_models, f"{name}TranslationTable", None)


ModelType = TypeVar("ModelType", bound=BaseModel)
CreateSchemaType = TypeVar("CreateSchemaType", bound=BaseModel)
UpdateSchemaType = TypeVar("UpdateSchemaType", bound=BaseModel)


class NotFound(Exception):
    pass


class CRUDBase(Generic[ModelType, CreateSchemaType, UpdateSchemaType]):
    def __init__(self, model: Type[ModelType]):
        """CRUD object with default methods to Create, Read, Update, Delete (CRUD).

        **Parameters**
        * `model`: A SQLAlchemy model class
        * `schema`: A Pydantic model (schema) class
        """
        self.model = model

    def get(self, id: UUID | str, for_update: bool = False) -> Optional[ModelType]:
        # for_update: row lock that serializes concurrent writers on the same entity
        # so that revision numbering (max + 1) is race-free.
        obj = db.session.get(self.model, id, with_for_update=True if for_update else None)
        # Session.get() can bypass the do_orm_execute soft-delete filter (identity map),
        # so re-check deleted_at explicitly for soft-deletable models.
        if obj is not None and getattr(obj, "deleted_at", None) is not None:
            return None
        return obj

    def get_id(self, id: UUID | str) -> Optional[ModelType]:
        return self.get(id)

    def get_id_by_shop_id(
        self,
        shop_id: UUID,
        id: UUID,
        for_update: bool = False,
        include_deleted: bool = False,
        options: Sequence[Any] = (),
    ) -> Optional[ModelType]:
        # options: loader options (``selectinload`` chains) for the relationship graph the caller will read,
        # so it arrives in a few batched queries instead of one lazy load per attribute access.
        query = db.session.query(self.model).filter(self.model.shop_id == shop_id, self.model.id == id)
        if options:
            query = query.options(*options)
        if include_deleted:
            query = query.execution_options(include_deleted=True)
        if for_update:
            # Row lock: serializes concurrent writers on the same entity so that
            # revision numbering (max + 1) is race-free.
            query = query.with_for_update()
        return query.first()

    def get_multi(
        self,
        *,
        skip: int = 0,
        limit: int = 100,
        filter_parameters: Optional[List[str]],
        sort_parameters: Optional[List[str]],
        query_parameter: Optional[Any] = None,
    ) -> Tuple[List[ModelType], str]:
        query = query_parameter
        if query is None:
            query = db.session.query(self.model)

        logger.debug(
            f"Filter and Sort parameters model={self.model}, sort_parameters={sort_parameters}, filter_parameters={filter_parameters}",
        )
        if filter_parameters:
            joined_models = set()
            for filter_parameter in filter_parameters:
                if ":" not in filter_parameter:
                    continue
                key, val_str = filter_parameter.split(":", 1)
                if not val_str:
                    continue

                if key.startswith("translation."):
                    field_name = key.split(".", 1)[1]
                    translation_relation = getattr(self.model, "translation", None)
                    if translation_relation is not None:
                        trans_model = translation_relation.property.mapper.class_
                        if field_name in sa_inspect(trans_model).columns.keys():
                            if trans_model not in joined_models:
                                query = query.join(trans_model)
                                joined_models.add(trans_model)
                            query = query.filter(
                                cast(trans_model.__dict__[field_name], String).ilike("%" + val_str + "%")
                            )
                        else:
                            logger.warning(
                                f"Translation filter field not found: key={key}, field_name={field_name}, trans_model={trans_model.__name__}, model={self.model}"
                            )
                            raise HTTPException(
                                status_code=400,
                                detail=f"Filter field '{key}' not found on translation model '{trans_model.__name__}'",
                            )
                    else:
                        logger.warning(f"Model has no translation relationship: key={key}, model={self.model}")
                        raise HTTPException(
                            status_code=400,
                            detail=f"Model '{self.model.__name__}' has no translation relationship for filter '{key}'",
                        )
                elif key in sa_inspect(self.model).columns.keys():
                    query = query.filter(cast(self.model.__dict__[key], String).ilike("%" + val_str + "%"))
                else:
                    logger.warning(f"Key not found: key={key}, model={self.model}")
                    raise HTTPException(
                        status_code=400,
                        detail=f"Filter field '{key}' not found on model '{self.model.__name__}'",
                    )

        if sort_parameters and len(sort_parameters):
            for sort_parameter in sort_parameters:
                try:
                    sort_col, sort_order = sort_parameter.split(":")
                    if sort_col in sa_inspect(self.model).columns.keys():
                        if sort_order.upper() == "DESC":
                            query = query.order_by(expression.desc(self.model.__dict__[sort_col]))
                        else:
                            query = query.order_by(expression.asc(self.model.__dict__[sort_col]))
                    else:
                        logger.warning(f"Sort column not found: sort_col={sort_col}, model={self.model}")
                        raise HTTPException(
                            status_code=400,
                            detail=f"Sort field '{sort_col}' not found on model '{self.model.__name__}'",
                        )
                except ValueError:
                    if sort_parameter in sa_inspect(self.model).columns.keys():
                        query = query.order_by(expression.asc(self.model.__dict__[sort_parameter]))
                    else:
                        logger.warning(f"Sort parameter not found: sort_parameter={sort_parameter}, model={self.model}")
                        raise HTTPException(
                            status_code=400,
                            detail=f"Sort field '{sort_parameter}' not found on model '{self.model.__name__}'",
                        )

        # Generate Content Range Header Values
        count = query.count()

        if limit:
            # Limit is not 0: use limit
            response_range = "{}s {}-{}/{}".format(self.model.__name__.lower(), skip, skip + limit, count)
            return query.offset(skip).limit(limit).all(), response_range
        # Limit is 0: unlimited
        response_range = "{}s {}/{}".format(self.model.__name__.lower(), skip, count)
        return query.offset(skip).all(), response_range

    def get_multi_by_shop_id(
        self,
        *,
        shop_id: any,
        skip: int = 0,
        limit: int = 100,
        filter_parameters: Optional[List[str]],
        sort_parameters: Optional[List[str]],
        query_parameter: Optional[Any] = None,
    ) -> Tuple[List[ModelType], str]:
        query = query_parameter
        if query is None:
            query = db.session.query(self.model).filter(self.model.shop_id == shop_id)
        return self.get_multi(
            skip=skip,
            limit=limit,
            filter_parameters=filter_parameters,
            sort_parameters=sort_parameters,
            query_parameter=query,
        )

    def create(self, *, obj_in: CreateSchemaType) -> ModelType:
        obj_in_data = transform_json(obj_in.model_dump())
        # Todo: remove translate from base? We should handle this in a more generic way, for now a UGLY hack:
        translation_data = obj_in_data.pop("translation", None)

        db_obj = self.model(**{**obj_in_data, **self._extra_create_fields()})
        db.session.add(db_obj)
        db.session.commit()
        db.session.refresh(db_obj)

        if translation_data:
            translation_name = db_obj.__class__.__name__.split("Table")[0]
            translation_model = _translation_model(translation_name)
            translation_data[translation_name.lower() + "_id"] = db_obj.id
            translation = translation_model(**translation_data)
            db.session.add(translation)
            db.session.commit()
            db.session.refresh(translation)

        return db_obj

    def _extra_create_fields(self) -> dict:
        return {}

    def create_by_shop_id(self, *, shop_id: any, obj_in: CreateSchemaType, commit: bool = True) -> ModelType:
        obj_in_data = transform_json(obj_in.model_dump())
        # Todo: remove translate from base? We should handle this in a more generic way, for now a UGLY hack:
        translation_data = obj_in_data.pop("translation", None)

        try:
            db_obj = self.model(**{**obj_in_data, "shop_id": shop_id, **self._extra_create_fields()})
            db.session.add(db_obj)
            db.session.flush()

            if translation_data:
                for field in translation_data:
                    if translation_data[field] == "":
                        translation_data[field] = None
                translation_name = db_obj.__class__.__name__.split("Table")[0]
                translation_model = _translation_model(translation_name)
                translation_data[translation_name.lower() + "_id"] = db_obj.id
                translation = translation_model(**translation_data)
                db.session.add(translation)
                if commit:
                    db.session.commit()
                    db.session.refresh(db_obj)
                    db.session.refresh(translation)
                else:
                    db.session.flush()
        except:
            db.session.rollback()
            raise

        return db_obj

    def update(self, *, db_obj: ModelType, obj_in: UpdateSchemaType, commit: bool = True) -> ModelType:
        obj_data = jsonable_encoder(db_obj)
        update_data = obj_in.model_dump(exclude_unset=True)

        # Update translations. An explicit `"translation": null` means "no
        # translation change" (still popped so it doesn't hit the DB record loop).
        if "translation" in update_data and (translation_data := update_data.pop("translation")) is not None:
            translation_name = db_obj.__class__.__name__.split("Table")[0]
            translation_model = _translation_model(translation_name)
            translation = (
                db.session.query(translation_model).filter_by(**{translation_name.lower() + "_id": db_obj.id}).first()
            )
            if translation:
                for field in translation_data:
                    if translation_data[field] != "":
                        setattr(translation, field, translation_data[field])
                    else:
                        setattr(translation, field, None)
                db.session.add(translation)

        # Update DB record
        for field in obj_data:
            if field != "id" and field in update_data:
                setattr(db_obj, field, update_data[field])

        db.session.add(db_obj)

        # Set to false if you make two or more updates consecutively
        if commit:
            db.session.commit()

        return db_obj

    def delete(self, *, id: str) -> None:
        obj = db.session.get(self.model, id)
        if obj is None:
            raise NotFound
        db.session.delete(obj)
        db.session.commit()
        return

    def delete_by_shop_id(self, *, shop_id: UUID, id: UUID, commit: bool = True, include_deleted: bool = False) -> None:
        query = db.session.query(self.model).filter(self.model.shop_id == shop_id, self.model.id == id)
        if include_deleted:
            query = query.execution_options(include_deleted=True)
        obj = query.first()
        if obj is None:
            raise NotFound

        if obj.translation:
            translation_name = obj.__class__.__name__.split("Table")[0]
            translation_model = _translation_model(translation_name)
            if translation_model:
                translation_obj = (
                    db.session.query(translation_model).filter(translation_model.id == obj.translation.id).first()
                )

                if translation_obj:
                    db.session.delete(translation_obj)

        db.session.delete(obj)
        if commit:
            db.session.commit()
        return
