from uuid import UUID

import structlog
from fastapi import APIRouter, Depends

from server.agent_tags import AgentTag
from server.api.endpoints.shops.common import shop_or_404
from server.schemas.shop import MyShopSchema, ShopAbout, ShopLanguages, ShopProfile, ShopSchema
from server.security import Principal, require_shop

logger = structlog.get_logger(__name__)

router = APIRouter()


@router.get(
    "/about",
    response_model=ShopProfile,
    tags=[AgentTag.EXPOSED],
    operation_id="get_shop_about",
    summary="Get what a shop is about",
    description=(
        "Returns the shop's own About text (markdown) for each translation slot (`main`, `alt1`, `alt2`), "
        "with the slot's `language_name`. Use it to learn what the shop sells and how it presents itself, "
        "so your answers and any copy you write fit that shop. A slot without a text has `about` null. "
        "Also returns this shop's VAT rates, language settings, storefront URLs, and caller write access."
    ),
)
def get_about(shop_id: UUID, principal: Principal = Depends(require_shop)) -> ShopProfile:
    shop = shop_or_404(shop_id)
    return ShopProfile(
        **ShopAbout.from_shop(shop.name, shop.config).model_dump(),
        shop=MyShopSchema(
            **ShopSchema.model_validate(shop).model_dump(),
            languages=ShopLanguages.from_config(shop.config),
        ),
        can_write=principal.via == "rest" or principal.mcp_access == "write",
    )
