# инициализация БД, GraphQL и health-check
from contextlib import asynccontextmanager
from fastapi import FastAPI
from strawberry.fastapi import GraphQLRouter
from app import db
from app.schema import get_context, schema


# lifespan выполняется один раз на запуск и завершение приложения
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Создаём четыре таблицы до приёма первых GraphQL-запросов
    await db.create_tables()
    # yield отдаёт управление серверу
    yield
    # При остановке освобождаем соединения к PostgreSQL
    await db.engine.dispose()


app = FastAPI(title="ЛР6 - доставка еды", lifespan=lifespan)
# Один endpoint /graphql принимает Query, Mutation и подписки WebSocket GraphiQL позволяет выполнять запросы прямо в браузере
app.include_router(GraphQLRouter(schema, context_getter=get_context, graphql_ide="graphiql"), prefix="/graphql")


@app.get("/health")
async def health():
    return {"status": "ok"}
