"""catalog-service: products and their nutrition facts (Open Host Service for Diary)."""

from datetime import datetime
from typing import Annotated, Self
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Security, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import String, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Mapped, mapped_column

from calorie_tracker.catalog.domain import (
    SEED_PRODUCTS,
    ProductSource,
    is_valid_barcode,
    seed_product_id,
)
from calorie_tracker.shared.auth import CATALOG_ADMIN_ROLE, Principal, authenticate, require_role
from calorie_tracker.shared.db import Base, utcnow
from calorie_tracker.shared.events import Event, RoutingKey
from calorie_tracker.shared.outbox import add_event
from calorie_tracker.shared.service import (
    Ctx,
    DbSession,
    ServiceContext,
    ServiceDefinition,
    create_app,
)


class Product(Base):
    __tablename__ = "products"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(200), index=True)
    barcode: Mapped[str | None] = mapped_column(String(13), unique=True, default=None)
    kcal: Mapped[float]
    protein: Mapped[float]
    fat: Mapped[float]
    carbs: Mapped[float]
    source: Mapped[str] = mapped_column(String(20), default=ProductSource.USER)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(default=utcnow, onupdate=utcnow)


class NutritionPer100g(BaseModel):
    kcal: float = Field(ge=0, le=900)
    protein: float = Field(ge=0, le=100)
    fat: float = Field(ge=0, le=100)
    carbs: float = Field(ge=0, le=100)


class ProductIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    barcode: str | None = None
    per_100g: NutritionPer100g

    @field_validator("barcode")
    @classmethod
    def _check_barcode(cls, value: str | None) -> str | None:
        if value is not None and not is_valid_barcode(value):
            raise ValueError("invalid EAN-13 / UPC-A barcode")
        return value


class ProductOut(BaseModel):
    id: UUID
    name: str
    barcode: str | None
    source: str
    per_100g: NutritionPer100g
    served_by: str

    @classmethod
    def build(cls, p: Product, served_by: str) -> Self:
        return cls(
            id=p.id,
            name=p.name,
            barcode=p.barcode,
            source=p.source,
            per_100g=NutritionPer100g(kcal=p.kcal, protein=p.protein, fat=p.fat, carbs=p.carbs),
            served_by=served_by,
        )


def _event(ctx: ServiceContext, routing_key: str, event_type: str, p: Product) -> Event:
    return Event(
        event_type=event_type,
        routing_key=routing_key,
        producer=ctx.producer,
        payload={"product_id": str(p.id), "name": p.name, "kcal_per_100g": p.kcal},
    )


CatalogReader = Annotated[Principal, Security(authenticate, scopes=["catalog:read"])]
CatalogAdmin = Annotated[
    Principal, Security(require_role(CATALOG_ADMIN_ROLE), scopes=["catalog:write"])
]

router = APIRouter(prefix="/products", tags=["products"])


@router.get("")
async def search_products(
    ctx: Ctx, session: DbSession, _: CatalogReader, q: str = ""
) -> list[ProductOut]:
    stmt = select(Product).order_by(Product.name).limit(50)
    if q:
        stmt = stmt.where(Product.name.ilike(f"%{q}%"))
    products = (await session.scalars(stmt)).all()
    return [ProductOut.build(p, ctx.producer) for p in products]


@router.get("/barcode/{code}")
async def get_by_barcode(code: str, ctx: Ctx, session: DbSession, _: CatalogReader) -> ProductOut:
    product = await session.scalar(select(Product).where(Product.barcode == code))
    if product is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "product not found")
    return ProductOut.build(product, ctx.producer)


@router.get("/{product_id}")
async def get_product(
    product_id: UUID, ctx: Ctx, session: DbSession, _: CatalogReader
) -> ProductOut:
    product = await session.get(Product, product_id)
    if product is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "product not found")
    return ProductOut.build(product, ctx.producer)


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_product(
    body: ProductIn, ctx: Ctx, session: DbSession, _: CatalogAdmin
) -> ProductOut:
    async with session.begin():
        if body.barcode and await session.scalar(
            select(Product.id).where(Product.barcode == body.barcode)
        ):
            raise HTTPException(status.HTTP_409_CONFLICT, "barcode already exists")
        product = Product(
            name=body.name,
            barcode=body.barcode,
            source=ProductSource.USER,
            **body.per_100g.model_dump(),
        )
        session.add(product)
        await session.flush()
        add_event(session, _event(ctx, RoutingKey.PRODUCT_CREATED, "ProductCreated", product))
    return ProductOut.build(product, ctx.producer)


@router.put("/{product_id}")
async def update_product(
    product_id: UUID, body: ProductIn, ctx: Ctx, session: DbSession, _: CatalogAdmin
) -> ProductOut:
    async with session.begin():
        product = await session.get(Product, product_id, with_for_update=True)
        if product is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "product not found")
        product.name = body.name
        product.barcode = body.barcode
        for key, value in body.per_100g.model_dump().items():
            setattr(product, key, value)
        add_event(session, _event(ctx, RoutingKey.PRODUCT_UPDATED, "ProductUpdated", product))
    return ProductOut.build(product, ctx.producer)


async def seed(ctx: ServiceContext) -> None:
    rows = [
        {
            "id": seed_product_id(name),
            "name": name,
            "kcal": kcal,
            "protein": protein,
            "fat": fat,
            "carbs": carbs,
            "source": ProductSource.SYSTEM,
        }
        for name, kcal, protein, fat, carbs in SEED_PRODUCTS
    ]
    async with ctx.session() as session, session.begin():
        await session.execute(insert(Product).values(rows).on_conflict_do_nothing())


app = create_app(
    ServiceDefinition(
        title="catalog-service",
        routers=[router],
        models=[Product],
        uses_outbox=True,
        on_startup=seed,
    )
)
