from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
from sqlalchemy.orm import Session

from app.db.database import get_db
from app.schemas.user import UserCreate, UserResponse
from app.schemas.auth import (
    UserLogin,
    GoogleLogin,
    TokenResponse,
    PasswordResetRequest,
    PasswordResetConfirm,
)

from app.services.auth_service import (
    register_user,
    authenticate_password_user,
    EmailAlreadyRegisteredError,
    InvalidCredentialsError,
)

from app.services.google_auth_service import (
    verify_google_token,
    GoogleTokenVerificationError,
    GoogleAuthConfigurationError,
)

from app.services.google_account_service import (
    authenticate_google_user,
    GoogleAccountConflictError,
    GoogleAccountDisabledError,
)

from app.core.config import settings
from app.core.rate_limiter import limiter
from app.services.refresh_session_service import (
    create_persistent_session,
    rotate_refresh_session,
    revoke_refresh_session,
    InvalidRefreshSessionError,
    InactiveRefreshUserError,
)
from app.services.password_reset_service import (
    request_password_reset,
    deliver_password_reset_email,
    confirm_password_reset,
)


router = APIRouter(
    prefix="/auth",
    tags=["Authentication"],
)

PASSWORD_RESET_MESSAGE = "If an account exists for that email, a reset code has been sent."


def _require_allowed_origin(request: Request) -> None:
    origin = request.headers.get("origin", "").rstrip("/")
    if not origin or origin not in settings.FRONTEND_ORIGIN_LIST:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Request origin is not allowed.")


def _set_refresh_cookie(response: Response, token: str) -> None:
    expires_at = datetime.now(timezone.utc) + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    response.set_cookie(
        key=settings.REFRESH_COOKIE_NAME,
        value=token,
        max_age=settings.REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60 * 60,
        expires=expires_at,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite=settings.REFRESH_COOKIE_SAMESITE,
        path=settings.REFRESH_COOKIE_PATH,
    )


def _clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(
        key=settings.REFRESH_COOKIE_NAME,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite=settings.REFRESH_COOKIE_SAMESITE,
        path=settings.REFRESH_COOKIE_PATH,
    )


@router.post("/forgot-password", status_code=status.HTTP_202_ACCEPTED)
@limiter.limit("3/hour")
def forgot_password(
        request: Request,
        payload: PasswordResetRequest,
        background_tasks: BackgroundTasks,
        db: Session = Depends(get_db),
):
    if not settings.PASSWORD_RESET_EMAIL_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Password recovery is not available. Please contact support.",
        )
    delivery = request_password_reset(db, str(payload.email))
    if delivery is not None:
        broker_url = settings.EFFECTIVE_CELERY_BROKER_URL
        if broker_url.lower().startswith(("redis://", "rediss://", "unix://")):
            try:
                from app.worker.tasks import deliver_password_reset_email_task

                deliver_password_reset_email_task.apply_async(
                    args=[str(delivery.token_id), delivery.email, delivery.otp],
                    queue=settings.CELERY_TASK_DEFAULT_QUEUE,
                )
            except Exception:
                background_tasks.add_task(deliver_password_reset_email, delivery)
        else:
            background_tasks.add_task(deliver_password_reset_email, delivery)
    return {"message": PASSWORD_RESET_MESSAGE}


@router.post("/reset-password")
@limiter.limit("10/minute")
def reset_password(
        request: Request,
        payload: PasswordResetConfirm,
        db: Session = Depends(get_db),
):
    if not confirm_password_reset(
        db,
        str(payload.email),
        payload.otp,
        payload.new_password,
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired reset code.",
        )
    return {"message": "Password reset successfully."}


@router.post(
    "/register",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit("3/minute")
def register(
        request: Request,
        user_data: UserCreate,
        db: Session = Depends(get_db),
):
    try:
        user = register_user(db, user_data)
        return user

    except EmailAlreadyRegisteredError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )


@router.post(
    "/login",
    response_model=TokenResponse,
)
@limiter.limit("5/minute")
def login(
        request: Request,
        credentials: UserLogin,
        response: Response,
        db: Session = Depends(get_db),
):
    _require_allowed_origin(request)
    try:
        user = authenticate_password_user(db, credentials)
        tokens = create_persistent_session(db, user)
        _set_refresh_cookie(response, tokens.refresh_token)
        return TokenResponse(
            access_token=tokens.access_token,
            token_type="bearer",
        )

    except InvalidCredentialsError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
            headers={"WWW-Authenticate": "Bearer"},
        )


@router.post(
    "/google",
    response_model=TokenResponse,
)
@limiter.limit("10/minute")
def google_login(
        request: Request,
        credentials: GoogleLogin,
        response: Response,
        db: Session = Depends(get_db),
):
    _require_allowed_origin(request)
    # Step 1: Verify Google's ID token.
    try:
        google_user = verify_google_token(
            credentials.credential
        )

    except GoogleTokenVerificationError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired Google credential.",
        )

    except GoogleAuthConfigurationError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google authentication is not configured.",
        )

    # Step 2: Find or create the BGRemove user.
    try:
        user = authenticate_google_user(
            db=db,
            google_sub=google_user["google_sub"],
            email=google_user["email"],
            name=google_user["name"],
        )

    except GoogleAccountConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        )

    except GoogleAccountDisabledError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This account is disabled.",
        )

    # Both password and Google authentication use the same persistent session service.
    tokens = create_persistent_session(db, user)
    _set_refresh_cookie(response, tokens.refresh_token)

    return TokenResponse(
        access_token=tokens.access_token,
        token_type="bearer",
    )


@router.post("/refresh", response_model=TokenResponse)
def refresh(
        request: Request,
        response: Response,
        db: Session = Depends(get_db),
):
    _require_allowed_origin(request)
    raw_token = request.cookies.get(settings.REFRESH_COOKIE_NAME)
    if not raw_token:
        _clear_refresh_cookie(response)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh session is unavailable.")
    try:
        _user, tokens = rotate_refresh_session(db, raw_token)
    except (InvalidRefreshSessionError, InactiveRefreshUserError):
        _clear_refresh_cookie(response)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh session is invalid or expired.")

    _set_refresh_cookie(response, tokens.refresh_token)
    return TokenResponse(access_token=tokens.access_token, token_type="bearer")


@router.post("/logout")
def logout(
        request: Request,
        response: Response,
        db: Session = Depends(get_db),
):
    _require_allowed_origin(request)
    revoke_refresh_session(db, request.cookies.get(settings.REFRESH_COOKIE_NAME))
    _clear_refresh_cookie(response)
    return {"message": "Logged out successfully."}
