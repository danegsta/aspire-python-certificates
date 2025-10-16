import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Dict, List, Optional

import requests
import httpx
import redis.asyncio as redis
from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
try:  # Logging instrumentation is optional
    from opentelemetry.instrumentation.logging import LoggingInstrumentor
except ImportError:  # pragma: no cover - optional dependency safeguard
    LoggingInstrumentor = None  # type: ignore
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase


class Settings(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    database_url: str = Field(..., alias="TODOS_URI")
    redis_url: Optional[str] = Field(default=None, alias="CACHE_URI")
    cache_ttl_seconds: int = Field(default=30, alias="CACHE_TTL_SECONDS")
    service_name: str = Field(default="todo-api", alias="SERVICE_NAME")
    telemetry_enabled: bool = Field(default=True, alias="ENABLE_TELEMETRY")
    ping_url: Optional[str] = Field(default=None, alias="services__ping__https__0")

    @classmethod
    def load(cls) -> "Settings":
        env_map = {key: value for key, value in os.environ.items()}
        if "TODOS_URI" not in env_map:
            raise RuntimeError("TODOS_URI environment variable is required")

        database_url = env_map["TODOS_URI"]
        if database_url.startswith("postgres://"):
            # SQLAlchemy requires the asyncpg scheme variant.
            database_url = database_url.replace("postgres://", "postgresql+asyncpg://", 1)
        elif database_url.startswith("postgresql://") and "+" not in database_url:
            database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)

        env_map["TODOS_URI"] = database_url
        return cls.model_validate(env_map)


class Base(DeclarativeBase):
    pass


class Todo(Base):
    __tablename__ = "todos"

    id = Column(Integer, primary_key=True)
    title = Column(String(200), nullable=False)
    description = Column(Text, nullable=True)
    completed = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))


class TodoCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = Field(default=None, max_length=2000)


class TodoUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    description: Optional[str] = Field(default=None, max_length=2000)
    completed: Optional[bool] = None


class TodoOut(BaseModel):
    id: int
    title: str
    description: Optional[str]
    completed: bool
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class AppState:
    def __init__(self, settings: Settings, engine: Any, redis_client: Optional[redis.Redis]):
        self.settings = settings
        self.engine = engine
        self.redis = redis_client
        self.SessionLocal = async_sessionmaker(bind=self.engine, expire_on_commit=False)


def configure_telemetry(app: FastAPI, settings: Settings, engine: Any, redis_client: Optional[redis.Redis]) -> None:
    if not settings.telemetry_enabled or os.getenv("OTEL_SDK_DISABLED", "").lower() == "true":
        logger.info("OpenTelemetry instrumentation disabled by configuration.")
        return

    trace.set_tracer_provider(TracerProvider())
    otlpExporter = OTLPSpanExporter()
    processor = BatchSpanProcessor(otlpExporter)
    trace.get_tracer_provider().add_span_processor(processor)

    logger = logging.getLogger("todo_api.telemetry")

    try:
        FastAPIInstrumentor().instrument_app(app)
    except Exception as exc:  # pragma: no cover - instrumentation should not fail
        logger.warning("FastAPI instrumentation failed: %s", exc)

    try:
        SQLAlchemyInstrumentor().instrument(engine=getattr(engine, "sync_engine", engine))
    except Exception as exc:
        logger.warning("SQLAlchemy instrumentation failed: %s", exc)

    if redis_client:
        try:
            RedisInstrumentor().instrument()
        except Exception as exc:
            logger.warning("Redis instrumentation failed: %s", exc)

    if LoggingInstrumentor:
        try:
            LoggingInstrumentor().instrument(set_logging_format=True)
        except Exception as exc:
            logger.warning("Logging instrumentation failed: %s", exc)


settings = Settings.load()
engine = create_async_engine(settings.database_url, future=True, echo=False)
redis_client: Optional[redis.Redis] = None
if settings.redis_url:
    redis_client = redis.from_url(settings.redis_url, encoding="utf-8", decode_responses=True)

state = AppState(settings=settings, engine=engine, redis_client=redis_client)
app = FastAPI(title="Todo API", version="0.1.0")
configure_telemetry(app, settings, engine, redis_client)
TODO_CACHE_KEY = "todos:all"

@app.exception_handler(HTTPException)
async def http_exception_handler(_: Request, exc: HTTPException) -> JSONResponse:
    message = exc.detail if isinstance(exc.detail, str) else "An error occurred"
    return JSONResponse(status_code=exc.status_code, content={"error": message})

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={"error": "Validation error", "details": exc.errors()},
    )


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[Dict[str, Any]]:
    await create_database_schema()
    try:
        yield {"state": state}
    finally:
        await engine.dispose()
        if redis_client:
            await redis_client.aclose()


def get_state() -> AppState:
    return state


async def get_session(app_state: AppState = Depends(get_state)) -> AsyncIterator[AsyncSession]:
    async with app_state.SessionLocal() as session:
        yield session


async def create_database_schema() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


def serialize_todo(todo: Todo) -> Dict[str, Any]:
    return {
        "id": todo.id,
        "title": todo.title,
        "description": todo.description,
        "completed": todo.completed,
        "created_at": todo.created_at.isoformat(),
        "updated_at": todo.updated_at.isoformat(),
    }


async def load_todos_from_cache(app_state: AppState) -> Optional[List[Dict[str, Any]]]:
    if not app_state.redis:
        return None

    cached = await app_state.redis.get(TODO_CACHE_KEY)
    if not cached:
        return None

    try:
        return json.loads(cached)
    except json.JSONDecodeError:
        return None


async def store_todos_in_cache(app_state: AppState, todos: List[Dict[str, Any]]) -> None:
    if not app_state.redis:
        return

    payload = json.dumps(todos)
    await app_state.redis.set(TODO_CACHE_KEY, payload, ex=app_state.settings.cache_ttl_seconds)


async def invalidate_cache(app_state: AppState) -> None:
    if not app_state.redis:
        return
    await app_state.redis.delete(TODO_CACHE_KEY)


@app.get("/api/todos", response_model=List[TodoOut])
async def list_todos(response: Response, app_state: AppState = Depends(get_state), session: AsyncSession = Depends(get_session)):
    cached = await load_todos_from_cache(app_state)
    if cached is not None:
        response.headers["X-Cache"] = "HIT"
        return cached

    result = await session.execute(select(Todo).order_by(Todo.created_at.desc()))
    todos = result.scalars().all()
    serialized = [serialize_todo(todo) for todo in todos]
    await store_todos_in_cache(app_state, serialized)
    response.headers["X-Cache"] = "MISS"
    return serialized


@app.post("/api/todos", response_model=TodoOut, status_code=status.HTTP_201_CREATED)
async def create_todo(payload: TodoCreate, app_state: AppState = Depends(get_state), session: AsyncSession = Depends(get_session)):
    new_todo = Todo(
        title=payload.title.strip(),
        description=payload.description.strip() if payload.description else None,
        completed=False,
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )

    session.add(new_todo)
    await session.commit()
    await session.refresh(new_todo)

    await invalidate_cache(app_state)
    return serialize_todo(new_todo)


@app.patch("/api/todos/{todo_id}/toggle", response_model=TodoOut)
async def toggle_todo(todo_id: int, app_state: AppState = Depends(get_state), session: AsyncSession = Depends(get_session)):
    todo = await session.get(Todo, todo_id)
    if not todo:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Todo not found")

    todo.completed = not todo.completed
    todo.updated_at = datetime.now(timezone.utc)
    await session.commit()
    await session.refresh(todo)

    await invalidate_cache(app_state)
    return serialize_todo(todo)


@app.put("/api/todos/{todo_id}", response_model=TodoOut)
async def update_todo(todo_id: int, payload: TodoUpdate, app_state: AppState = Depends(get_state), session: AsyncSession = Depends(get_session)):
    todo = await session.get(Todo, todo_id)
    if not todo:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Todo not found")

    if payload.title is not None:
        title = payload.title.strip()
        if not title:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Title cannot be empty")
        todo.title = title
    if payload.description is not None:
        todo.description = payload.description.strip() or None
    if payload.completed is not None:
        todo.completed = payload.completed
    todo.updated_at = datetime.now(timezone.utc)

    await session.commit()
    await session.refresh(todo)

    await invalidate_cache(app_state)
    return serialize_todo(todo)


@app.delete("/api/todos/{todo_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_todo(todo_id: int, app_state: AppState = Depends(get_state), session: AsyncSession = Depends(get_session)):
    todo = await session.get(Todo, todo_id)
    if not todo:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Todo not found")

    await session.delete(todo)
    await session.commit()

    await invalidate_cache(app_state)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.delete("/cache", status_code=status.HTTP_204_NO_CONTENT)
async def clear_cache(app_state: AppState = Depends(get_state)):
    await invalidate_cache(app_state)
    return Response(status_code=status.HTTP_204_NO_CONTENT)

@app.get("/api/nuget")
async def get_nuget_index():
    # Use requests to fetch https://api.nuget.org/v3/index.json
    response = httpx.get("https://api.nuget.org/v3/index.json")
    return response.json()

@app.get("/api/ping")
async def ping() -> str:
    if settings.ping_url:
        response = httpx.get(settings.ping_url)
        return response.content.decode()
    else:
        return "pong"

app.router.lifespan_context = lifespan
