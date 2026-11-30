"""A2A agents built on the LR3 producer and consumer.

* Diary Agent (producer): diary-service is the producer of LR3 - adding an entry
  starts the AddFoodEntry saga and publishes FoodEntryAdded. The agent exposes
  this as A2A skills (log a meal, add a product to the catalog), driven by Claude
  with the producer-side tools only.
* Nutrition Analyst Agent (consumer): analytics-service consumes those events.
  The agent reads statistics, the diary and the target, and integrates with the
  producer: when the user wants something logged it calls the Diary Agent over
  A2A (agent card discovery + ``message/send``) instead of writing itself.

Each request carries the user in message metadata (``{"user_id": ...}``); the
agent binds every tool to that user. Guardrails are those of the assistant.

    uv run python -m calorie_tracker.ai.a2a_agents diary      # :9101
    uv run python -m calorie_tracker.ai.a2a_agents analyst    # :9102
"""

import logging
import os
import sys
from collections.abc import Callable

import anthropic
import httpx
import uvicorn
from a2a.client import A2ACardResolver, ClientConfig, create_client
from a2a.helpers import (
    get_artifact_text,
    get_message_text,
    new_data_part,
    new_task_from_user_message,
    new_text_message,
    new_text_part,
)
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Role,
    SendMessageRequest,
    TaskState,
)
from anthropic import beta_async_tool
from anthropic.lib.tools import ToolError
from starlette.applications import Starlette

from calorie_tracker.ai.api import CalorieTrackApi
from calorie_tracker.ai.assistant import AnyTool, NutritionAssistant
from calorie_tracker.ai.guardrails import TokenBudget, screen_user_input

log = logging.getLogger(__name__)

DIARY_TOOLS = ("search_products", "create_product", "add_food_entry", "check_entry_status")
ANALYST_TOOLS = ("get_diary", "get_daily_target", "get_stats", "search_products")

type AssistantFactory = Callable[[CalorieTrackApi, str], NutritionAssistant]


def _public_url(port: int) -> str:
    return os.environ.get("A2A_PUBLIC_URL", f"http://localhost:{port}")


def diary_card(port: int) -> AgentCard:
    return AgentCard(
        name="CalorieTrack Diary Agent",
        description=(
            "Producer agent of the CalorieTrack diary. Logs meals into a user's diary, which "
            "starts the AddFoodEntry saga and publishes FoodEntryAdded events, and adds "
            "products to the catalog (ProductCreated)."
        ),
        version="1.0.0",
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain", "application/json"],
        capabilities=AgentCapabilities(streaming=True),
        supported_interfaces=[
            AgentInterface(
                protocol_binding="JSONRPC", url=_public_url(port), protocol_version="1.0"
            )
        ],
        skills=[
            AgentSkill(
                id="log_meal",
                name="Log a meal",
                description=(
                    "Find products and add them to the user's diary; waits until each "
                    "entry's saga is confirmed or cancelled and reports the result."
                ),
                tags=["diary", "producer", "saga"],
                examples=["Запиши на сніданок 80 г вівсянки і банан 120 г"],
                input_modes=["text/plain"],
                output_modes=["text/plain", "application/json"],
            ),
            AgentSkill(
                id="add_product",
                name="Add a product to the catalog",
                description="Create a catalog product with nutrition per 100 g (ProductCreated).",
                tags=["catalog", "producer"],
                examples=["Додай продукт «Сирники»: 220 ккал, 15 б, 9 ж, 20 в на 100 г"],
            ),
        ],
    )


def analyst_card(port: int) -> AgentCard:
    return AgentCard(
        name="CalorieTrack Nutrition Analyst",
        description=(
            "Consumer-side agent over the analytics read model. Reviews a user's intake "
            "against the daily target and, when food should be logged, delegates it to "
            "the Diary Agent over A2A."
        ),
        version="1.0.0",
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain", "application/json"],
        capabilities=AgentCapabilities(streaming=True),
        supported_interfaces=[
            AgentInterface(
                protocol_binding="JSONRPC", url=_public_url(port), protocol_version="1.0"
            )
        ],
        skills=[
            AgentSkill(
                id="daily_review",
                name="Daily nutrition review",
                description="Totals, remaining calories and advice for a day or a week.",
                tags=["analytics", "consumer"],
                examples=["Як я харчувався сьогодні і скільки ще можна з'їсти?"],
            ),
            AgentSkill(
                id="plan_and_log",
                name="Suggest a meal and log it via the Diary Agent",
                description="Suggests a meal that fits the remaining calories and asks the Diary Agent to log it.",
                tags=["analytics", "a2a", "delegation"],
                examples=["Підбери перекус до 300 ккал і запиши його"],
            ),
        ],
    )


async def send_to_agent(base_url: str, text: str, user_id: str) -> str:
    """Send one A2A message and return the agent's final answer text."""
    async with httpx.AsyncClient(timeout=180) as http:
        card = await A2ACardResolver(httpx_client=http, base_url=base_url).get_agent_card()
    for interface in card.supported_interfaces:
        interface.url = base_url
    client = await create_client(agent=card, client_config=ClientConfig(streaming=False))
    message = new_text_message(text, role=Role.ROLE_USER)
    message.metadata.update({"user_id": user_id})
    answer, status = "", ""
    try:
        async for chunk in client.send_message(SendMessageRequest(message=message)):
            if chunk.HasField("task"):
                task = chunk.task
                answers = [get_artifact_text(a) for a in task.artifacts if a.name == "answer"]
                answer = answers[-1] if answers else answer
                status = (
                    get_message_text(task.status.message)
                    if task.status.HasField("message")
                    else status
                )
            elif chunk.HasField("message"):
                answer = get_message_text(chunk.message)
    finally:
        await client.close()
    return answer or status


def diary_agent_tool(base_url: str, user_id: str) -> AnyTool:
    @beta_async_tool(strict=True)
    async def ask_diary_agent(request: str) -> str:
        """Ask the Diary Agent (A2A) to log food or add a product for the current user.

        Args:
            request: What to log, in plain words, e.g. "Запиши перекус: банан 120 г".
        """
        try:
            screen_user_input(request)
            return await send_to_agent(base_url, request, user_id)
        except (httpx.HTTPError, ValueError) as exc:
            raise ToolError(f"Diary Agent unavailable: {exc}") from exc

    return ask_diary_agent


class AssistantExecutor(AgentExecutor):
    """Runs one NutritionAssistant per A2A task for the user named in metadata."""

    def __init__(self, factory: AssistantFactory, gateway: str) -> None:
        self._factory = factory
        self._gateway = gateway

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        message = context.message
        if message is None:
            return
        task = context.current_task or new_task_from_user_message(message)
        if context.current_task is None:
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue=event_queue, task_id=task.id, context_id=task.context_id)

        user_id = str(message.metadata["user_id"]) if "user_id" in message.metadata else ""
        if not user_id:
            await updater.update_status(
                TaskState.TASK_STATE_REJECTED,
                message=new_text_message("message metadata must contain user_id"),
            )
            return

        await updater.update_status(
            TaskState.TASK_STATE_WORKING, message=new_text_message(f"working for {user_id}")
        )
        api = CalorieTrackApi(self._gateway)
        try:
            result = await self._factory(api, user_id).run(get_message_text(message))
        except anthropic.APIError as exc:
            await updater.update_status(
                TaskState.TASK_STATE_FAILED, message=new_text_message(f"Claude API error: {exc}")
            )
            return
        finally:
            await api.aclose()

        await updater.add_artifact(parts=[new_text_part(result.answer)], name="answer")
        trace = [
            {"tool": c.name, "arguments": c.arguments, "ok": c.ok, "result": c.summary}
            for c in result.trace
        ]
        await updater.add_artifact(
            parts=[
                new_data_part(
                    {"usage": result.usage, "stopped_by": result.stopped_by, "trace": trace}
                )
            ],
            name="trace",
        )
        rejected = result.stopped_by in {"GuardrailError", "PromptInjectionError"}
        await updater.update_status(
            TaskState.TASK_STATE_REJECTED if rejected else TaskState.TASK_STATE_COMPLETED,
            message=new_text_message(result.answer),
        )

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError("cancel is not supported")


def diary_factory(api: CalorieTrackApi, user_id: str) -> NutritionAssistant:
    return NutritionAssistant(
        api,
        user_id,
        tool_names=DIARY_TOOLS,
        budget=TokenBudget(max_output_tokens=6000, max_tool_calls=10),
        system_suffix=(
            "\n\nYou are the Diary Agent (producer). You only log food and add products; "
            "for analysis, tell the caller to ask the Nutrition Analyst."
        ),
    )


def analyst_factory_for(diary_url: str) -> AssistantFactory:
    def factory(api: CalorieTrackApi, user_id: str) -> NutritionAssistant:
        return NutritionAssistant(
            api,
            user_id,
            tool_names=ANALYST_TOOLS,
            extra_tools=[diary_agent_tool(diary_url, user_id)],
            budget=TokenBudget(max_output_tokens=6000, max_tool_calls=8),
            system_suffix=(
                "\n\nYou are the Nutrition Analyst (consumer side). You cannot write to the "
                "diary yourself: to log food, call ask_diary_agent with a short, concrete "
                "request, then report what the Diary Agent answered."
            ),
        )

    return factory


def build_app(card: AgentCard, factory: AssistantFactory, gateway: str) -> Starlette:
    handler = DefaultRequestHandler(
        agent_executor=AssistantExecutor(factory, gateway),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )
    return Starlette(routes=[*create_agent_card_routes(card), *create_jsonrpc_routes(handler, "/")])


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    role = sys.argv[1] if len(sys.argv) > 1 else "diary"
    gateway = os.environ.get("CALORIETRACK_GATEWAY", "http://localhost:8088")
    if role == "diary":
        port = int(os.environ.get("A2A_PORT", "9101"))
        app = build_app(diary_card(port), diary_factory, gateway)
    else:
        port = int(os.environ.get("A2A_PORT", "9102"))
        diary_url = os.environ.get("DIARY_AGENT_URL", "http://localhost:9101")
        app = build_app(analyst_card(port), analyst_factory_for(diary_url), gateway)
    uvicorn.run(app, host="0.0.0.0", port=port)  # noqa: S104


if __name__ == "__main__":
    main()
