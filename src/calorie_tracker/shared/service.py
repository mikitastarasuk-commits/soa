"""Microservice chassis: lifecycle, Consul registration and shared endpoints.

Each service describes itself with a ``ServiceDefinition`` (routers, tables,
queue subscriptions) and ``create_app`` adds the infrastructure:

* ``GET /health`` for the Consul health check and Docker HEALTHCHECK;
* ``GET /whoami`` shows which instance served the request (load-balancing demo);
* ``POST /chain`` runs a synchronous chain of calls between services and relays
  the caller's access token to every hop;
* ``GET /auth/me`` shows the verified token of the caller;
* ``X-Service`` / ``X-Instance`` headers on every response;
* CORS for the origins in ``CORS_ALLOWED_ORIGINS`` (the department site cad.kpi.ua);
* JWT verification against the Keycloak realm (see ``shared.auth``);
* observability (see ``shared.observability``): RED metrics per route on
  ``METRICS_PORT``, one structured JSON access log line per request, OpenTelemetry
  spans for HTTP, SQL and messaging, and an ``X-Trace-Id`` response header.
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response, Security
from fastapi.middleware.cors import CORSMiddleware
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from starlette.middleware.base import RequestResponseEndpoint

from calorie_tracker.shared.auth import JwksCache, Principal, TokenVerifier, authenticate
from calorie_tracker.shared.config import Settings
from calorie_tracker.shared.db import Base, create_schema, make_engine, make_sessionmaker
from calorie_tracker.shared.discovery import ConsulClient, ServiceClient, ServiceUnavailableError
from calorie_tracker.shared.inbox import InboxMessage
from calorie_tracker.shared.messaging import Broker, Subscription
from calorie_tracker.shared.observability import (
    HTTP_IN_FLIGHT,
    HTTP_LATENCY,
    HTTP_REQUESTS,
    configure_logging,
    configure_tracing,
    current_trace_id,
    start_metrics_server,
)
from calorie_tracker.shared.outbox import OutboxMessage, run_outbox_relay

log = logging.getLogger(__name__)

RATE_LIMIT_AVERAGE = 20
HTTP_SERVER_ERROR = 500
UNOBSERVED_PATHS = frozenset({"/health"})
RATE_LIMIT_BURST = 40


@dataclass
class ServiceContext:
    settings: Settings
    http: httpx.AsyncClient
    consul: ConsulClient
    broker: Broker
    engine: AsyncEngine | None = None
    sessionmaker: async_sessionmaker[AsyncSession] | None = None
    _clients: dict[str, ServiceClient] = field(default_factory=dict)

    def client(self, service_name: str) -> ServiceClient:
        """Client for another service; one per process so its breaker state is shared."""
        if service_name not in self._clients:
            self._clients[service_name] = ServiceClient(service_name, self.consul, self.http)
        return self._clients[service_name]

    @property
    def producer(self) -> str:
        return f"{self.settings.service_name}@{self.settings.instance_id}"

    def session(self) -> AsyncSession:
        if self.sessionmaker is None:
            raise RuntimeError(f"{self.settings.service_name} has no database")
        return self.sessionmaker()


type ContextHook = Callable[[ServiceContext], Awaitable[None]]
type SubscriptionFactory = Callable[[ServiceContext], Sequence[Subscription]]
type Worker = Callable[[ServiceContext], Coroutine[Any, Any, None]]


@dataclass(frozen=True)
class ServiceDefinition:
    title: str
    routers: Sequence[APIRouter] = ()
    models: Sequence[type[Base]] = ()
    uses_outbox: bool = False
    uses_inbox: bool = False
    public: bool = True
    subscriptions: SubscriptionFactory | None = None
    on_startup: ContextHook | None = None
    workers: Sequence[Worker] = ()


def get_ctx(request: Request) -> ServiceContext:
    return request.app.state.ctx


async def get_session(request: Request) -> AsyncGenerator[AsyncSession]:
    async with get_ctx(request).session() as session:
        yield session


Ctx = Annotated[ServiceContext, Depends(get_ctx)]
DbSession = Annotated[AsyncSession, Depends(get_session)]
Authenticated = Annotated[Principal, Security(authenticate)]


def gateway_tags(name: str) -> list[str]:
    """Tags Traefik's Consul Catalog provider uses to build the /api/<name>/* route."""
    return [
        "traefik.enable=true",
        f"traefik.http.routers.{name}.rule=PathPrefix(`/api/{name}`)",
        f"traefik.http.routers.{name}.entrypoints=web",
        f"traefik.http.routers.{name}.middlewares={name}-ratelimit,{name}-strip",
        f"traefik.http.middlewares.{name}-strip.stripprefix.prefixes=/api/{name}",
        f"traefik.http.middlewares.{name}-ratelimit.ratelimit.average={RATE_LIMIT_AVERAGE}",
        f"traefik.http.middlewares.{name}-ratelimit.ratelimit.burst={RATE_LIMIT_BURST}",
        f"traefik.http.middlewares.{name}-ratelimit.ratelimit.period=1s",
    ]


async def _register_with_retry(ctx: ServiceContext, tags: list[str], attempts: int = 30) -> None:
    for attempt in range(1, attempts + 1):
        try:
            await ctx.consul.register(ctx.settings, tags)
        except httpx.HTTPError as exc:
            log.warning("Consul not ready (%d/%d): %s", attempt, attempts, exc)
            await asyncio.sleep(2)
        else:
            return
    raise RuntimeError("could not register in Consul")


common = APIRouter(tags=["infrastructure"])


@common.get("/health")
async def health() -> dict[str, str]:
    return {"status": "UP"}


@common.get("/whoami")
async def whoami(ctx: Ctx) -> dict[str, str]:
    s = ctx.settings
    return {
        "service": s.service_name,
        "instance": s.instance_id,
        "address": f"{s.advertise_address}:{s.service_port}",
    }


class MeOut(BaseModel):
    subject: str
    username: str
    client_id: str
    scopes: list[str]
    roles: list[str]


@common.get("/auth/me")
async def me(principal: Authenticated) -> MeOut:
    return MeOut(
        subject=principal.subject,
        username=principal.username,
        client_id=principal.client_id,
        scopes=sorted(principal.scopes),
        roles=sorted(principal.roles),
    )


class ChainHop(BaseModel):
    service: str
    instance: str
    appended: str
    called_next: str | None = None


class ChainRequest(BaseModel):
    message: str
    route: list[str] = []


class ChainResponse(BaseModel):
    message: str
    hops: list[ChainHop]


@common.post("/chain")
async def chain(body: ChainRequest, ctx: Ctx, principal: Authenticated) -> ChainResponse:
    """Each service appends its name and instance to the message and forwards it along ``route``."""
    s = ctx.settings
    appended = f" -> {s.service_name}[{s.instance_id}]"
    message = body.message + appended
    if not body.route:
        return ChainResponse(
            message=message,
            hops=[ChainHop(service=s.service_name, instance=s.instance_id, appended=appended)],
        )
    nxt, *rest = body.route
    try:
        resp = await ctx.client(nxt).request(
            "POST",
            "/chain",
            json={"message": message, "route": rest},
            headers=principal.authorization_header(),
        )
    except ServiceUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    resp.raise_for_status()
    downstream = ChainResponse.model_validate(resp.json())
    hop = ChainHop(
        service=s.service_name,
        instance=s.instance_id,
        appended=appended,
        called_next=f"HTTP/1.1 POST {resp.request.url} (Consul: {nxt})",
    )
    return ChainResponse(message=downstream.message, hops=[hop, *downstream.hops])


async def _start(ctx: ServiceContext, definition: ServiceDefinition) -> list[asyncio.Task[None]]:
    """Start in order: database, broker, consumers/relay, then Consul registration.

    The instance appears in Consul last, once it is ready to take traffic.
    """
    settings = ctx.settings
    tasks: list[asyncio.Task[None]] = []
    if settings.database_url:
        ctx.engine = make_engine(settings.database_url)
        SQLAlchemyInstrumentor().instrument(engine=ctx.engine.sync_engine)
        ctx.sessionmaker = make_sessionmaker(ctx.engine)
        models = [
            *definition.models,
            *([OutboxMessage] if definition.uses_outbox else []),
            *([InboxMessage] if definition.uses_inbox else []),
        ]
        await create_schema(ctx.engine, models)

    await ctx.broker.connect()
    if definition.on_startup:
        await definition.on_startup(ctx)
    if definition.uses_outbox and ctx.sessionmaker:
        tasks.append(asyncio.create_task(run_outbox_relay(ctx.sessionmaker, ctx.broker)))
    for sub in definition.subscriptions(ctx) if definition.subscriptions else ():
        await ctx.broker.subscribe(sub)
    tasks.extend(asyncio.create_task(worker(ctx)) for worker in definition.workers)

    tags = gateway_tags(settings.service_name) if definition.public else []
    await _register_with_retry(ctx, tags)
    return tasks


async def _stop(ctx: ServiceContext, tasks: list[asyncio.Task[None]]) -> None:
    """Leave Consul first so the gateway and clients stop sending traffic."""
    with contextlib.suppress(httpx.HTTPError):
        await ctx.consul.deregister(ctx.settings.consul_service_id)
    for task in tasks:
        task.cancel()
    await ctx.broker.close()
    if ctx.engine:
        await ctx.engine.dispose()
    await ctx.http.aclose()


def create_app(definition: ServiceDefinition) -> FastAPI:
    settings = Settings.from_env()
    configure_logging(settings.service_name, settings.instance_id)
    configure_tracing(settings.service_name, settings.instance_id)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        http = httpx.AsyncClient()
        ctx = ServiceContext(
            settings=settings,
            http=http,
            consul=ConsulClient(settings.consul_url, http),
            broker=Broker(settings.rabbitmq_url, f"{settings.service_name}@{settings.instance_id}"),
        )
        app.state.ctx = ctx
        start_metrics_server(settings.metrics_port)
        if settings.oidc_issuer and settings.jwks_url:
            app.state.verifier = TokenVerifier(
                settings.oidc_issuer, settings.oidc_audience, JwksCache(settings.jwks_url, http)
            )
        tasks = await _start(ctx, definition)
        try:
            yield
        finally:
            await _stop(ctx, tasks)

    app = FastAPI(
        title=definition.title,
        lifespan=lifespan,
        root_path=f"/api/{settings.service_name}",
        swagger_ui_init_oauth={
            "clientId": "calorietrack-web",
            "usePkceWithAuthorizationCodeGrant": True,
            "scopes": "openid",
        },
    )
    app.state.verifier = None

    observe_requests(app, settings.service_name, settings.instance_id)

    install_cors(app, settings.cors_allowed_origins)
    FastAPIInstrumentor.instrument_app(app, excluded_urls="/health")
    app.include_router(common)
    for router in definition.routers:
        app.include_router(router)
    return app


def observe_requests(app: FastAPI, service: str, instance: str) -> None:
    """RED metrics, a structured access log line and trace/instance headers per request."""

    @app.middleware("http")
    async def observe(request: Request, call_next: RequestResponseEndpoint) -> Response:
        if request.url.path in UNOBSERVED_PATHS:
            return await call_next(request)
        started = time.perf_counter()
        HTTP_IN_FLIGHT.inc()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
        finally:
            HTTP_IN_FLIGHT.dec()
            elapsed = time.perf_counter() - started
            route = getattr(request.scope.get("route"), "path", "unmatched")
            HTTP_REQUESTS.labels(request.method, route, str(status)).inc()
            HTTP_LATENCY.labels(request.method, route).observe(elapsed)
            log.log(
                logging.WARNING if status >= HTTP_SERVER_ERROR else logging.INFO,
                "%s %s %d %.1fms",
                request.method,
                request.url.path,
                status,
                elapsed * 1000,
                extra={
                    "fields": {
                        "event": "http_request",
                        "method": request.method,
                        "path": request.url.path,
                        "route": route,
                        "status": status,
                        "duration_ms": round(elapsed * 1000, 1),
                    }
                },
            )
        response.headers["X-Service"] = service
        response.headers["X-Instance"] = instance
        if trace_id := current_trace_id():
            response.headers["X-Trace-Id"] = trace_id
        return response


def install_cors(app: FastAPI, origins: Sequence[str]) -> None:
    """Let the listed browser origins call the API with a bearer token.

    No cookies are used (``allow_credentials=False``), so CSRF does not apply:
    a cross-site page cannot make the browser attach the Authorization header.
    """
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(origins),
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
        expose_headers=["X-Service", "X-Instance", "X-Trace-Id", "WWW-Authenticate"],
        allow_credentials=False,
        max_age=600,
    )
