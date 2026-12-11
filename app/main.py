from contextlib import asynccontextmanager
from fastapi.middleware.cors import CORSMiddleware
from fastapi import FastAPI
from slowapi.errors import RateLimitExceeded
from app.api.routes.remove_background import router as remove_background_router
from app.api.routes.jobs import router as jobs_router
from app.api.routes.auth import router as auth_router
from app.api.routes.users import router as users_router
from app.api.routes.images import router as images_router
from app.core.config import settings
from app.core.rate_limiter import limiter, rate_limit_exceeded_handler
from app.core.security_headers import install_security_headers

@asynccontextmanager
async def lifespan(app: FastAPI):
    print("Starting AI Background Remover API server...")
    yield
    print("Shutting down AI Background Remover API server...")


app = FastAPI(
    title="AI Background Remover API",
    description="Backend API for AI-powered background removal.",
    version="0.1.0",
    lifespan=lifespan,
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.FRONTEND_ORIGIN_LIST,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Image-ID"],
)

# Register at the outer ASGI boundary so security headers are applied to
# CORS responses, exception handlers, and ServerErrorMiddleware 500 responses.
install_security_headers(app)


@app.get("/")
def home():
    return {
        "message": "AI Background Remover backend is running!"
    }


@app.get("/health")
def health_check():
    return {
        "status": "healthy"
    }


app.include_router(
    remove_background_router,
    prefix="/api/v1",
    tags=["Background Removal"],
)
app.include_router(
    jobs_router,
    prefix="/api/v1",
    tags=["Jobs"],
)

app.include_router(auth_router)
app.include_router(users_router)
app.include_router(images_router)
