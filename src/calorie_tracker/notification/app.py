"""notification-service: a pure event consumer with no public traffic.

Real push/e-mail delivery (FCM/SMTP) sits behind the ``NotificationSender`` ACL;
in this lab ``LogSender`` writes notifications to the container log.
"""

import logging
from typing import Protocol

from calorie_tracker.shared.events import Event, RoutingKey
from calorie_tracker.shared.messaging import Subscription
from calorie_tracker.shared.service import ServiceContext, ServiceDefinition, create_app

log = logging.getLogger("notification")


class NotificationSender(Protocol):
    async def send(self, user_id: str, text: str) -> None: ...


class LogSender:
    async def send(self, user_id: str, text: str) -> None:
        log.info("PUSH -> user=%s: %s", user_id, text)


def render(event: Event) -> tuple[str, str] | None:
    """Turn a domain event into a notification as (recipient, text)."""
    p = event.payload
    match event.routing_key:
        case RoutingKey.DAILY_LIMIT_EXCEEDED:
            return p["user_id"], (
                f"Денну норму перевищено: {p['total_kcal']:.0f} / {p['limit_kcal']} ккал ({p['date']})"
            )
        case RoutingKey.FOOD_ENTRY_CANCELLED:
            return p["user_id"], f"Запис «{p['product_name']}» скасовано: {p['reason']}"
        case RoutingKey.GOAL_SET:
            return p["user_id"], f"Ціль {p['goal_type']} збережено, норма {p['kcal']} ккал/добу"
        case RoutingKey.PRODUCT_CREATED:
            return (
                "catalog-admins",
                f"Новий продукт у каталозі: {p['name']} ({p['kcal_per_100g']} ккал/100 г)",
            )
        case RoutingKey.PRODUCT_UPDATED:
            return "catalog-admins", f"Продукт оновлено: {p['name']}"
        case _:
            return None


def subscriptions(ctx: ServiceContext) -> list[Subscription]:
    sender: NotificationSender = LogSender()

    async def handle(event: Event) -> None:
        rendered = render(event)
        if rendered is not None:
            await sender.send(*rendered)

    return [
        Subscription(
            queue="notification.events",
            routing_keys=(
                RoutingKey.DAILY_LIMIT_EXCEEDED,
                RoutingKey.FOOD_ENTRY_CANCELLED,
                RoutingKey.GOAL_SET,
                "catalog.product.*",
            ),
            handler=handle,
        )
    ]


app = create_app(
    ServiceDefinition(title="notification-service", public=False, subscriptions=subscriptions)
)
