import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from app.api.routes.health import router as health_router
from app.api.routes.auth import router as auth_router
from app.api.routes.downloads import router as downloads_router
from app.api.routes.media import router as media_router
from app.core.config import settings
from app.core.database import SessionLocal
from app.services.download_service import fail_interrupted_jobs
from app.services.job_queue import download_job_queue
from app.services.storage_cleanup import cleanup_temporary_storage

logger = logging.getLogger('app')
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s: %(message)s'))
    logger.addHandler(_handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def _describe_database_error(exc: SQLAlchemyError) -> str:
    # str(exc) embeds the SQL statement and its bound parameters (emails, password
    # hashes), so log only the exception type and the driver's own message.
    if isinstance(exc, DBAPIError) and exc.orig is not None:
        return f'{type(exc).__name__}: {str(exc.orig).strip().splitlines()[0][:300]}'
    return type(exc).__name__


def _recover_download_state() -> None:
    try:
        with SessionLocal() as db:
            interrupted = fail_interrupted_jobs(db)
            removed = cleanup_temporary_storage(db)
        if interrupted or removed:
            logger.info(
                'Startup recovery: failed %d interrupted job(s), removed %d stale storage item(s).',
                interrupted,
                removed,
            )
    except SQLAlchemyError as exc:
        logger.error('Startup recovery skipped; database unavailable (%s).', _describe_database_error(exc))
    except OSError:
        logger.exception('Startup recovery could not clean temporary storage.')


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    if settings.download_recover_jobs_on_startup:
        _recover_download_state()
    yield
    shutdown = getattr(download_job_queue, 'shutdown', None)
    if shutdown is not None:
        shutdown()


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description='Backend API for DownloadIt URL analysis and metadata discovery.',
    lifespan=lifespan,
)


app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        settings.frontend_url.rstrip("/"),
        "http://localhost:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:5174",
    ],
    allow_origin_regex=r"http://(localhost|127\.0\.0\.1):\d+",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)



@app.exception_handler(SQLAlchemyError)
async def database_error_handler(request: Request, exc: SQLAlchemyError) -> JSONResponse:
    logger.error(
        'Database error during %s %s: %s',
        request.method,
        request.url.path,
        _describe_database_error(exc),
    )
    return JSONResponse(
        status_code=503,
        content={
            'detail': {
                'status': 'unavailable',
                'database': 'unavailable',
                'message': 'The DownloadIt database is unavailable. Please try again shortly.',
            }
        },
    )

app.include_router(health_router, prefix='/api')
app.include_router(auth_router, prefix='/api/auth', tags=['auth'])
app.include_router(downloads_router, prefix='/api')
app.include_router(media_router, prefix='/api')


@app.get('/')
def root() -> dict:
    return {'service': settings.app_name, 'version': settings.app_version}
