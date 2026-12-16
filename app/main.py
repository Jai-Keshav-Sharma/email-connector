import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import db, http
from app.errors import register_error_handlers
from app.routes import admin_router, public_router
from app.worker import Worker

logging.basicConfig(level=logging.WARNING)
logging.getLogger("app").setLevel(logging.INFO)


@asynccontextmanager
async def lifespan(app: FastAPI):
    worker = Worker()
    try:
        await db.ensure_indexes()
        worker.start()
        yield
    finally:
        await worker.stop()
        await http.close()
        await db.close()


app = FastAPI(
    title="Email Connector",
    version="0.1.0",
    lifespan=lifespan,
)
register_error_handlers(app)
app.include_router(public_router)
app.include_router(admin_router)
