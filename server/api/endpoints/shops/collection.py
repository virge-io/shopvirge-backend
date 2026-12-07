from http import HTTPStatus
from typing import List

import structlog
from fastapi import APIRouter
from fastapi.param_functions import Body, Depends
from starlette.responses import Response

from server.agent_tags import AgentTag
from server.api.deps import PageParams, page_params_for
from server.api.error_handling import raise_status
from server.api.route_helpers import list_page
from server.crud.crud_shop import shop_crud
from server.db.models import ShopTable
from server.schemas.shop import (
    MyShopSchema,
    MyShopsResponse,
    ShopCreate,
    ShopLanguages,
    ShopSchema,
)
from server.security import Principal, current_principal, has_admin_group
from server.settings import app_settings

logger = structlog.get_logger(__name__)

router = APIRouter()

shop_page_params = page_params_for(shop_crud)


@router.get(
    "/",
    response_model=List[ShopSchema],
    summary="List shops",
    description="Returns all shops on the platform. Supports pagination, filtering, and sorting via common query parameters.",
)
def get_multi(response: Response, page: PageParams = Depends(shop_page_params)) -> List[ShopTable]:
    if app_settings.SINGLE_SHOP_ID:
        shops = _single_shop()
        response.headers["Content-Range"] = f"shops 0-{max(len(shops) - 1, 0)}/{len(shops)}"
        return shops
    return list_page(shop_crud, page, response)


def _single_shop() -> List[ShopTable]:
    """Single-shop mode (``SINGLE_SHOP_ID``): the only shop this deployment serves, if it exists."""
    shop_id = app_settings.SINGLE_SHOP_ID
    shop = shop_crud.get(shop_id) if shop_id else None
    return [shop] if shop else []


@router.get(
    "/my-shops",
    response_model=MyShopsResponse,
    tags=[AgentTag.EXPOSED],
    operation_id="list_my_shops",
    summary="List shops and capabilities for the current user",
    description=(
        "Returns the shops this user can manage, derived from their Cognito groups, "
        "plus capability flags the agent should use to tailor its welcome message and behaviour. "
        "Admins (group 'Admins') see all shops and have full write access. "
        "Tenant users see only the shop(s) whose ID matches one of their Cognito group names; "
        "their write access is also scoped to those shops. "
        "Each shop carries `languages`: which real language its `main`, `alt1` and `alt2` translation slots hold "
        "(`language_name`) and whether the alt storefront is `enabled`. "
        "Always call this first — before saying anything to the user."
    ),
)
def get_my_shops(
    principal: Principal = Depends(current_principal),
) -> MyShopsResponse:
    if app_settings.SINGLE_SHOP_ID:
        shops = _single_shop()
    else:
        shops, _ = shop_crud.get_multi(skip=0, limit=1000, filter_parameters=[], sort_parameters=[])
    is_admin = has_admin_group(principal.groups)
    if is_admin:
        accessible = shops
    else:
        accessible_ids = set(principal.groups)
        accessible = [s for s in shops if str(s.id) in accessible_ids]
    return MyShopsResponse(
        shops=[
            MyShopSchema(**ShopSchema.model_validate(s).model_dump(), languages=ShopLanguages.from_config(s.config))
            for s in accessible
        ],
        is_admin=is_admin,
        can_write=len(accessible) > 0,
    )


@router.post(
    "/",
    response_model=ShopSchema,
    status_code=HTTPStatus.CREATED,
    summary="Create shop",
    description=(
        "Create a new shop on the platform. Returns the created shop record. "
        "Refused with 403 when the deployment runs in single-shop mode (`SINGLE_SHOP_ID`)."
    ),
)
def create(data: ShopCreate = Body(...)) -> ShopTable:
    if app_settings.SINGLE_SHOP_ID:
        raise_status(HTTPStatus.FORBIDDEN, "This deployment serves a single shop; creating shops is disabled")
    logger.info("Saving shop", data=data)
    return shop_crud.create(obj_in=data)
