from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

ID = Annotated[str, Field(min_length=1, max_length=100)]
Latitude = Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False)]
Longitude = Annotated[float, Field(ge=-180, le=180, allow_inf_nan=False)]
Money = Annotated[int, Field(gt=0, le=100_000_000, strict=True)]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Point(Model):
    lat: Latitude
    lng: Longitude


class Item(Model):
    name: str = Field(min_length=1, max_length=200)
    quantity: int = Field(ge=1, le=100, strict=True)
    unit_price: Money


class CreateOrder(Model):
    restaurant_id: ID
    delivery_location: Point
    items: list[Item] = Field(min_length=1, max_length=100)
    total: Money | None = None


class StatusUpdate(Model):
    status: Literal["ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


class Location(Point):
    recorded_at: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class EvalActors(Model):
    riders: int = Field(ge=0, le=500, strict=True)
    restaurants: int = Field(ge=0, le=500, strict=True)
    customers: int = Field(ge=0, le=1000, strict=True)
    near: Point
    rider_capacity: int = Field(default=2, ge=1, le=10, strict=True)


class Credentials(Model):
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    password: str = Field(min_length=10, max_length=128)


class ProvisionActor(Model):
    role: Literal["restaurant", "rider"]
    location: Point
    capacity: int = Field(default=2, ge=1, le=10)


class PaymentData(Model):
    order_id: ID
    amount: Money


class PaymentEvent(Model):
    id: ID
    type: Literal["payment.succeeded"]
    data: PaymentData


class SupportQuestion(Model):
    order_id: ID
    question: str = Field(min_length=1, max_length=1000)


class RiderLocation(Point):
    online: bool
    last_seen: float


class OrderView(Model):
    id: str
    customer_id: str
    restaurant_id: str
    status: Literal["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]
    total: int = Field(description="Total in integer minor currency units")
    items: list[Item]
    paid: bool
    rider_id: str | None
    pickup_location: Point
    delivery_location: Point
    rider_location: RiderLocation | None
    eta_seconds: int | None
    eta_kind: Literal["estimate", "unavailable"]
    created_at: float
    updated_at: float
    ready_at: float | None
    promised_at: float
    as_of: float


class OfferView(Model):
    offer_id: str
    order_id: str
    expires_at: float


class OffersView(Model):
    offers: list[OfferView]


class ErrorInfo(Model):
    code: str
    message: str
    details: list[dict[str, str]] | None
    request_id: str


class ErrorView(Model):
    error: ErrorInfo
