"""Authentication service: password hashing, JWT tokens, FastAPI dependencies."""

import re
from datetime import datetime, timedelta
from typing import Optional

import bcrypt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from sqlalchemy.orm import Session

from orchestrator.models.database import get_session
from orchestrator.models.orm import UserORM

# JWT settings
SECRET_KEY = "change-this-in-production"  # override via env or config
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 480  # 8 hours

# OAuth2 scheme for token extraction from Authorization header
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")


def hash_password(plain_password: str) -> str:
    """Hash a plain-text password using bcrypt."""
    password_bytes = plain_password.encode("utf-8")
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(password_bytes, salt).decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a plain-text password against a bcrypt hash."""
    return bcrypt.checkpw(
        plain_password.encode("utf-8"),
        hashed_password.encode("utf-8"),
    )


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """Create a JWT access token."""
    to_encode = data.copy()
    expire = datetime.utcnow() + (expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))
    to_encode["exp"] = expire
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def authenticate_user(session: Session, username: str, password: str) -> Optional[UserORM]:
    """Authenticate a user by username and password. Returns user or None."""
    user = session.query(UserORM).filter(UserORM.username == username).first()
    if not user:
        return None
    if not user.is_active:
        return None
    if not verify_password(password, user.password_hash):
        return None
    return user


def get_current_user(
    token: str = Depends(oauth2_scheme),
    session: Session = Depends(get_session),
) -> UserORM:
    """FastAPI dependency: extract and validate JWT, return current user."""
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired token",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        username: str = payload.get("sub")
        if username is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    user = session.query(UserORM).filter(UserORM.username == username).first()
    if user is None or not user.is_active:
        raise credentials_exception
    return user


def require_admin(current_user: UserORM = Depends(get_current_user)) -> UserORM:
    """FastAPI dependency: require the current user to have admin role."""
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )
    return current_user


# ---------------------------------------------------------------------------
# Scoped access for the non-admin "user" role.
#
# The whole /api/admin router is admin-only by default. The "user" role needs a
# narrow slice of it to create/execute tests and update the primary agent's
# installer download version. This allowlist grants exactly that and nothing
# more — every other /api/admin endpoint stays admin-only. Paths are matched
# without query string and with any trailing slash removed.
# ---------------------------------------------------------------------------

# GET-only reads the create-test forms (baseline + grouped) need for their
# dropdowns / coverage tables.
_USER_GET = [re.compile(p) for p in (
    r"/api/admin/servers",
    r"/api/admin/labs",
    r"/api/admin/subgroup-definitions",
    r"/api/admin/agents",
    r"/api/admin/agent-installers(/\d+)?",
    r"/api/admin/load-profiles",
)]
# The whole grouped-test lifecycle the user creates and runs (create, view,
# Phase B/C actions, recovery). Any method.
_USER_ANY = [re.compile(r"/api/admin/test-batches(/.*)?")]
# Editing an EXISTING installer (the version editor). Create/delete stay
# admin-only, so the user can only update a version, never add/remove installers.
_USER_PUT = [re.compile(r"/api/admin/agent-installers/\d+")]


def _user_scope_allows(method: str, path: str) -> bool:
    path = path.rstrip("/")
    if any(p.fullmatch(path) for p in _USER_ANY):
        return True
    if method == "GET" and any(p.fullmatch(path) for p in _USER_GET):
        return True
    if method == "PUT" and any(p.fullmatch(path) for p in _USER_PUT):
        return True
    return False


def require_admin_or_user_scope(
    request: Request,
    current_user: UserORM = Depends(get_current_user),
) -> UserORM:
    """Router dependency for /api/admin: admins get everything; the "user" role
    gets only the allowlisted create/execute-test + version-update endpoints."""
    if current_user.role == "admin":
        return current_user
    if current_user.role == "user" and _user_scope_allows(request.method, request.url.path):
        return current_user
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Admin access required",
    )
