from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, DeclarativeBase

from app.core.config import settings


_connect_args: dict[str, object] = {
    "connect_timeout": settings.DB_CONNECT_TIMEOUT_SECONDS,
}
if settings.IS_POOLED_DB:
    _connect_args["prepare_threshold"] = None

# SQLAlchemy database engine (pool_pre_ping + pool_recycle handle Neon cold-start reconnects)
engine = create_engine(
    settings.DATABASE_URL,
    pool_pre_ping=True,
    pool_size=settings.DB_POOL_SIZE,
    max_overflow=settings.DB_MAX_OVERFLOW,
    pool_recycle=settings.DB_POOL_RECYCLE,
    connect_args=_connect_args,
    echo=False,
)


# Database session factory
SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    autocommit=False
)


# Base class for all database models
class Base(DeclarativeBase):
    pass


# Dependency for FastAPI endpoints
def get_db():
    db = SessionLocal()

    try:
        yield db
    finally:
        db.close()