import os
from contextlib import closing
from pathlib import Path
from typing import cast

import pytest
from alembic import command
from alembic.config import Config
from fastapi import HTTPException
from fastapi.applications import FastAPI
from fastapi.testclient import TestClient as _TestClient
from sqlalchemy import create_engine, event, make_url, text
from sqlalchemy.orm import scoped_session, sessionmaker
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import JSONResponse

_JSON_CT = {"Content-Type": "application/json"}


class TestClient(_TestClient):
    """TestClient that auto-sets Content-Type: application/json when content= is used."""

    def _inject_json_ct(self, kwargs: dict) -> dict:
        if "content" in kwargs and "headers" not in kwargs:
            return {**kwargs, "headers": _JSON_CT}
        return kwargs

    def post(self, *args, **kwargs):
        return super().post(*args, **self._inject_json_ct(kwargs))

    def put(self, *args, **kwargs):
        return super().put(*args, **self._inject_json_ct(kwargs))

    def patch(self, *args, **kwargs):
        return super().patch(*args, **self._inject_json_ct(kwargs))


import server.security
from server.api.api import api_router
from server.api.error_handling import ProblemDetailException
from server.db import db, init_database
from server.db.database import (
    ENGINE_ARGUMENTS,
    SESSION_ARGUMENTS,
    BaseModel,
    Database,
    DBSessionMiddleware,
    SearchQuery,
)
from server.exception_handlers.generic_exception_handlers import problem_detail_handler
from server.security import CustomCognitoToken, Principal, current_principal, optional_principal
from server.settings import app_settings
from tests.unit_tests.factories.account import make_account
from tests.unit_tests.factories.attribute import (
    make_attribute,
    make_attribute_with_translation,
    make_option,
    make_option_with_translation,
    make_pav,
)
from tests.unit_tests.factories.categories import make_category, make_category_translated
from tests.unit_tests.factories.order import make_pending_order
from tests.unit_tests.factories.product import make_product, make_translated_product
from tests.unit_tests.factories.shop import make_shop
from tests.unit_tests.factories.tag import make_tag


def run_migrations(db_uri: str) -> None:
    """Configure the alembic context and run the migrations.

    Each test will start with a clean database. This a heavy operation but ensures that our database is clean and
    tests run within their own context.

    Args:
        db_uri: The database uri configuration to run the migration on.

    Returns:
    ---
        None

    """
    path = Path(__file__).resolve().parent
    os.environ["DATABASE_URI"] = db_uri
    app_settings.DATABASE_URI = db_uri  # type: ignore
    alembic_cfg = Config(file_=path / "../../alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", db_uri)

    alembic_cfg.set_main_option(
        "version_locations",
        f"{os.path.join(path, '../../migrations/versions/schema')} {os.path.join(path, '../../migrations/versions/general')}",
    )

    command.upgrade(alembic_cfg, "heads")


@pytest.fixture(scope="session")
def db_uri(worker_id):
    """Ensure each pytest thread has its database.

    When running tests with the -j option make sure each test worker is isolated within its own database.

    Args:
        worker_id: the worker id

    Returns:
        Database uri to be used in the test thread

    """
    database_uri = os.environ.get("DATABASE_URI", "postgresql://shop:shop@localhost/shop-test")
    if worker_id == "master":
        # pytest is being run without any workers
        return database_uri
    url = make_url(database_uri)
    if hasattr(url, "set"):
        url = url.set(database=f"{url.database}-{worker_id}")
    else:
        url.database = f"{url.database}-{worker_id}"
    return url.render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def database(db_uri):
    """Create database and run migrations and cleanup afterward.

    Args:
        db_uri: fixture for providing the application context and an initialized database. Although specifying this
            as an explicit parameter is redundant due to `fastapi_app`'s autouse setting, we have made the dependency
            explicit here for the purpose of documentation.

    """
    db.update(Database(db_uri))
    url = make_url(db_uri)
    db_to_create = url.database
    if hasattr(url, "set"):
        url = url.set(database="postgres")
    else:
        url.database = "postgres"
    engine = create_engine(url)
    with closing(engine.connect()) as conn:
        conn.execute(text("COMMIT;"))
        conn.execute(text(f'DROP DATABASE IF EXISTS "{db_to_create}";'))
        conn.execute(text("COMMIT;"))
        conn.execute(text(f'CREATE DATABASE "{db_to_create}";'))

    run_migrations(db_uri)
    db.wrapped_database.engine = create_engine(db_uri, **ENGINE_ARGUMENTS)

    try:
        yield
    finally:
        db.wrapped_database.engine.dispose()
        with closing(engine.connect()) as conn:
            conn.execute(text("COMMIT;"))
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_to_create}";'))


@pytest.fixture(autouse=True)
def db_session(database):
    """Ensure tests are run in a transaction with automatic rollback.

    This implementation creates a connection and transaction before yielding to the test function. Any transactions
    started and committed from within the test will be tied to this outer transaction. From the test function's
    perspective it looks like everything will indeed be committed; allowing for queries on the database to be
    performed to see if functions under test have persisted their changes to the database correctly. However once
    the test function returns this fixture will clean everything up by rolling back the outer transaction; leaving the
    database in a known state (=empty with the exception of what migrations have added as the initial state).

    Args:
        database: fixture for providing an initialized database.

    """
    with closing(db.wrapped_database.engine.connect()) as test_connection:
        db.wrapped_database.session_factory = sessionmaker(**SESSION_ARGUMENTS, bind=test_connection)
        db.wrapped_database.scoped_session = scoped_session(
            db.wrapped_database.session_factory, db.wrapped_database._scopefunc
        )
        BaseModel.set_query(cast(SearchQuery, db.wrapped_database.scoped_session.query_property()))

        trans = test_connection.begin()
        try:
            yield
        finally:
            if not trans._deactivated_from_connection:
                trans.rollback()


@pytest.fixture()
def query_counter():
    """Every SQL statement the test connection runs, in order (``before_cursor_execute``).

    Requests made through the test client share this connection, so ``len(statements)`` after a request is
    its statement count; call ``statements.clear()`` between steps.
    """
    statements: list[str] = []
    target = db.session.bind

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(target, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(target, "before_cursor_execute", record)


@pytest.fixture(scope="session", autouse=True)
def fastapi_app(database, db_uri):
    app = FastAPI(
        title="Shop backend",
        description="Backend for shop.",
        openapi_url="/openapi.json",
        docs_url="/docs",
        redoc_url="/redoc",
        version="0.2.0",
        default_response_class=JSONResponse,
    )
    init_database(app_settings)

    app.include_router(api_router)

    app.add_middleware(SessionMiddleware, secret_key=app_settings.SESSION_SECRET)
    app.add_middleware(DBSessionMiddleware, database=db)
    origins = app_settings.CORS_ORIGINS.split(",")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=app_settings.CORS_ALLOW_METHODS,
        allow_headers=app_settings.CORS_ALLOW_HEADERS,
        expose_headers=app_settings.CORS_EXPOSE_HEADERS,
    )

    app.add_exception_handler(ProblemDetailException, problem_detail_handler)

    # A Cognito user in the ``admins`` group, so every guard lets requests through.
    app.dependency_overrides[current_principal] = lambda: _principal(["admins"])
    # Public routes that do more for a known caller see the same stub user.
    app.dependency_overrides[optional_principal] = lambda: _principal(["admins"])

    return app


@pytest.fixture(scope="session", autouse=True)
def fastapi_app_not_authenticated(database, db_uri):
    app = FastAPI(
        title="Shop backend",
        description="Backend for shop.",
        openapi_url="/openapi.json",
        docs_url="/docs",
        redoc_url="/redoc",
        version="0.2.0",
        default_response_class=JSONResponse,
    )
    init_database(app_settings)

    app.include_router(api_router)

    app.add_middleware(SessionMiddleware, secret_key=app_settings.SESSION_SECRET)
    app.add_middleware(DBSessionMiddleware, database=db)
    origins = app_settings.CORS_ORIGINS.split(",")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=app_settings.CORS_ALLOW_METHODS,
        allow_headers=app_settings.CORS_ALLOW_HEADERS,
        expose_headers=app_settings.CORS_EXPOSE_HEADERS,
    )

    app.add_exception_handler(ProblemDetailException, problem_detail_handler)

    def get_current_active_superuser_override():
        raise HTTPException(status_code=401, detail="Not authenticated")

    app.dependency_overrides[current_principal] = get_current_active_superuser_override
    app.dependency_overrides[optional_principal] = lambda: None

    return app


@pytest.fixture(scope="session")
def test_client(fastapi_app):
    return TestClient(fastapi_app)


def _principal(groups: list) -> Principal:
    """A Cognito *user* principal (sub ``5678``) carrying ``groups``."""
    return Principal(kind="user", subject="5678", groups=tuple(groups))


def _cognito_token(groups: list) -> CustomCognitoToken:
    """A user (not M2M) Cognito token carrying ``groups``, for stubbing Cognito itself."""
    return CustomCognitoToken(
        client_id=app_settings.AWS_COGNITO_CLIENT_ID,
        sub="5678",
        token_use="access",
        scope="openid profile email",
        auth_time=1727169594,
        iss="https://cognito-idp.eu-central-1.amazonaws.com/secret",
        exp=9727169594,
        iat=9727169594,
        jti="jti",
        username="5678",
        **{"cognito:groups": groups},
    )


@pytest.fixture()
def as_cognito_user(fastapi_app):
    """Factory: swap the stub Cognito principal for one with specific groups.

    The default stub is in the ``admins`` group, which passes every shop check.
    Use this to test a plain tenant user — ``as_cognito_user([str(shop_id)])`` —
    or someone with no shop at all.
    """
    saved = {dep: fastapi_app.dependency_overrides.get(dep) for dep in (current_principal, optional_principal)}
    try:

        def _apply(groups: list) -> TestClient:
            for dep in saved:
                fastapi_app.dependency_overrides[dep] = lambda: _principal(groups)
            return TestClient(fastapi_app)

        yield _apply
    finally:
        for dep, override in saved.items():
            if override is None:
                fastapi_app.dependency_overrides.pop(dep, None)
            else:
                fastapi_app.dependency_overrides[dep] = override


@pytest.fixture()
def as_anonymous(fastapi_app):
    """A TestClient without credentials on the public routes that look for an optional caller."""
    saved = fastapi_app.dependency_overrides.get(optional_principal)
    fastapi_app.dependency_overrides[optional_principal] = lambda: None
    try:
        yield TestClient(fastapi_app)
    finally:
        fastapi_app.dependency_overrides[optional_principal] = saved


@pytest.fixture
def real_auth_client(fastapi_app, monkeypatch):
    """A TestClient on which ``current_principal`` runs for real.

    API keys are validated against the database, which is what makes the shop
    binding of ``require_shop`` observable. Only Cognito itself is stubbed, to an
    admin user, so tests can still mint keys through the endpoint.
    """

    async def _cognito_admin(request):
        return _cognito_token(["admins"])

    monkeypatch.setattr(server.security.cognito_eu, "auth_required", _cognito_admin)
    overrides = {
        dep: fastapi_app.dependency_overrides.pop(dep, None) for dep in (current_principal, optional_principal)
    }
    try:
        yield TestClient(fastapi_app)
    finally:
        for dep, override in overrides.items():
            if override is not None:
                fastapi_app.dependency_overrides[dep] = override


@pytest.fixture()
def shop():
    return make_shop(with_config=False)


@pytest.fixture()
def shop_with_config():
    return make_shop(with_config=True)


@pytest.fixture()
def shop_with_categories():
    shop_id = make_shop(with_config=False)
    make_category(shop_id=shop_id)
    make_category(shop_id=shop_id, main_name="Main Cat 2", main_description="Main Cat Desc 2")
    return shop_id


@pytest.fixture()
def shop_with_products():
    shop_id = make_shop(with_config=False)
    category = make_category(shop_id=shop_id)
    make_product(shop_id=shop_id, category_id=category)
    make_product(shop_id=shop_id, category_id=category, main_name="Main Product 2")
    return shop_id


@pytest.fixture()
def shop_with_tags():
    shop_id = make_shop(with_config=False)
    make_tag(shop_id=shop_id)
    make_tag(shop_id=shop_id)
    return shop_id


@pytest.fixture()
def shop_with_products_and_attributes(shop_with_products):
    shop = make_shop(with_config=False, random_shop_name=True)
    main_shop_id = shop_with_products

    # Fetch one product id in this shop by creating a category and a product if needed
    category_id = make_category(shop_id=main_shop_id)
    product_id = make_product(shop_id=main_shop_id, category_id=category_id)

    # Create two attributes in main shop, each with options
    attr1_id = make_attribute(main_shop_id, name="size")
    opt1a_id = make_option(attr1_id, "S")
    opt1b_id = make_option(attr1_id, "M")

    attr2_id = make_attribute(main_shop_id, name="color")
    opt2a_id = make_option_with_translation(attr2_id, "RED", main_name="Red", alt1_name="Rood", alt2_name="Rot")
    opt2b_id = make_option_with_translation(attr2_id, "BLUE", alt1_name="Blauw", alt2_name="Blau")

    # Create a second shop with its own attribute/option to test scoping
    other_shop_id = shop  # empty shop id (no products for now)
    other_attr_id = make_attribute(other_shop_id, name="other-attr")
    other_opt_id = make_option(other_attr_id, "X")

    return {
        "shop_id": main_shop_id,
        "product_id": product_id,
        "attr1_id": attr1_id,
        "opt1a_id": opt1a_id,
        "opt1b_id": opt1b_id,
        "attr2_id": attr2_id,
        "opt2a_id": opt2a_id,
        "opt2b_id": opt2b_id,
        "other_shop_id": other_shop_id,
        "other_attr_id": other_attr_id,
        "other_opt_id": other_opt_id,
    }


@pytest.fixture()
def other_shop_product(shop_with_products_and_attributes):
    """Create and return a product that belongs to the 'other_shop_id' from the ids bundle.
    Useful for negative scoping tests across multiple test cases.
    """
    ids = shop_with_products_and_attributes
    other_cat = make_category(shop_id=ids["other_shop_id"])
    return make_product(shop_id=ids["other_shop_id"], category_id=other_cat)


@pytest.fixture()
def category(shop):
    return make_category(shop_id=shop)


@pytest.fixture()
def tag(shop):
    return make_tag(shop_id=shop)


@pytest.fixture()
def product(shop_with_config):
    category = make_category(shop_id=shop_with_config)
    return make_product(shop_id=shop_with_config, category_id=category)


@pytest.fixture()
def product_translated(shop_with_config):
    category = make_category_translated(shop_id=shop_with_config)
    return make_translated_product(shop_id=shop_with_config, category_id=category)


@pytest.fixture()
def product_translated_category_untranslated(shop):
    category = make_category(shop_id=shop)
    return make_translated_product(shop_id=shop, category_id=category)


@pytest.fixture()
def shop_with_category_attributes():
    shop_id = make_shop(with_config=False)

    # Category 1 with 3 products
    cat1_id = make_category(shop_id=shop_id, main_name="T-Shirts", main_description="T-Shirts category")
    prod1_id = make_product(shop_id=shop_id, category_id=cat1_id, main_name="Shirt A")
    prod2_id = make_product(shop_id=shop_id, category_id=cat1_id, main_name="Shirt B")
    prod3_id = make_product(shop_id=shop_id, category_id=cat1_id, main_name="Shirt C")

    # Category 2 with 1 product (for scoping tests)
    cat2_id = make_category(shop_id=shop_id, main_name="Pants", main_description="Pants category")
    prod4_id = make_product(shop_id=shop_id, category_id=cat2_id, main_name="Jeans A")

    # Attribute: size (with translation)
    size_attr_id = make_attribute_with_translation(
        shop_id, name="size", unit="EU", main_name="Maat", alt1_name="Size", alt2_name="Taille"
    )
    size_s_id = make_option(size_attr_id, "S")
    size_m_id = make_option(size_attr_id, "M")
    size_l_id = make_option(size_attr_id, "L")

    # Attribute: color (with translation)
    color_attr_id = make_attribute_with_translation(shop_id, name="color", main_name="Kleur", alt1_name="Color")
    color_red_id = make_option_with_translation(color_attr_id, "RED")
    color_blue_id = make_option_with_translation(color_attr_id, "BLUE")

    # PAVs for category 1 products
    # prod1: size S, color RED
    make_pav(prod1_id, size_attr_id, size_s_id)
    make_pav(prod1_id, color_attr_id, color_red_id)
    # prod2: size S, size M, color RED
    make_pav(prod2_id, size_attr_id, size_s_id)
    make_pav(prod2_id, size_attr_id, size_m_id)
    make_pav(prod2_id, color_attr_id, color_red_id)
    # prod3: size L, color BLUE
    make_pav(prod3_id, size_attr_id, size_l_id)
    make_pav(prod3_id, color_attr_id, color_blue_id)

    # PAVs for category 2 product (only size M — should not appear in cat1 results)
    make_pav(prod4_id, size_attr_id, size_m_id)

    return {
        "shop_id": shop_id,
        "cat1_id": cat1_id,
        "cat2_id": cat2_id,
        "size_attr_id": size_attr_id,
        "color_attr_id": color_attr_id,
        "size_s_id": size_s_id,
        "size_m_id": size_m_id,
        "size_l_id": size_l_id,
        "color_red_id": color_red_id,
        "color_blue_id": color_blue_id,
    }


@pytest.fixture()
def pending_order(shop):
    account = make_account(shop_id=shop)
    category = make_category(shop_id=shop)
    product_1 = make_product(shop_id=shop, category_id=category)
    product_2 = make_product(shop_id=shop, category_id=category)
    return make_pending_order(shop_id=shop, account_id=account, product_id_1=product_1, product_id_2=product_2)


@pytest.fixture()
def real_db(db_session):
    """Sessions on their own pooled connections, committing for real.

    The ``db_session`` fixture binds every session to one connection inside an
    outer transaction. That serializes concurrent requests by itself, and a request
    session that is closed there cannot roll back either (SQLAlchemy joins the
    outer transaction in "rollback_only" mode). Tests that need either behaviour
    use this fixture and register the shops they create, so their rows can be
    deleted afterwards, which the outer rollback can't do for them.
    """
    wrapped = db.wrapped_database
    original_factory, original_scoped = wrapped.session_factory, wrapped.scoped_session
    wrapped.session_factory = sessionmaker(**SESSION_ARGUMENTS, bind=wrapped.engine)
    wrapped.scoped_session = scoped_session(wrapped.session_factory, wrapped._scopefunc)
    BaseModel.set_query(cast(SearchQuery, wrapped.scoped_session.query_property()))

    shop_ids: list = []
    try:
        yield shop_ids
    finally:
        wrapped.scoped_session.remove()
        with wrapped.engine.begin() as conn:
            for shop_id in shop_ids:
                params = {"s": str(shop_id)}
                conn.execute(text("DELETE FROM orders WHERE shop_id = :s"), params)
                conn.execute(text("DELETE FROM accounts WHERE shop_id = :s"), params)
                conn.execute(
                    text(
                        "DELETE FROM product_translations "
                        "WHERE product_id IN (SELECT id FROM products WHERE shop_id = :s)"
                    ),
                    params,
                )
                conn.execute(text("DELETE FROM products WHERE shop_id = :s"), params)
                conn.execute(
                    text(
                        "DELETE FROM category_translations "
                        "WHERE category_id IN (SELECT id FROM categories WHERE shop_id = :s)"
                    ),
                    params,
                )
                conn.execute(text("DELETE FROM categories WHERE shop_id = :s"), params)
                conn.execute(text("DELETE FROM shops WHERE id = :s"), params)
        wrapped.session_factory, wrapped.scoped_session = original_factory, original_scoped
        BaseModel.set_query(cast(SearchQuery, original_scoped.query_property()))
