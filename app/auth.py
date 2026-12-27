import hashlib
import hmac
import secrets
import time
import uuid

import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.db import INTEGRITY_ERRORS
from app.errors import APIError

bearer = HTTPBearer(auto_error=False)


def password_hash(password: str, salt: str | None = None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 600_000)
    return f"{salt}:{digest.hex()}"


def token_for(actor, settings):
    now = int(time.time())
    return jwt.encode(
        {
            "sub": actor["id"],
            "role": actor["role"],
            "iat": now,
            "exp": now + 86400,
            "iss": "tomato-live",
            "aud": "tomato-api",
        },
        settings.jwt_secret,
        algorithm="HS256",
    )


def authenticate(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
    if not credentials:
        raise APIError(401, "unauthorized", "A Bearer token is required")
    try:
        claims = jwt.decode(
            credentials.credentials,
            request.app.state.settings.jwt_secret,
            algorithms=["HS256"],
            audience="tomato-api",
            issuer="tomato-live",
            options={"require": ["exp", "iat", "sub", "role"]},
        )
    except jwt.PyJWTError:
        raise APIError(401, "unauthorized", "Invalid or expired token") from None
    cache = request.app.state.actor_cache
    cached = cache.get(claims["sub"])
    if cached and cached[0] > time.monotonic():
        actor = cached[1]
    else:
        with request.app.state.db.read() as conn:
            actor = conn.execute("SELECT id,role FROM actors WHERE id=?", (claims["sub"],)).fetchone()
        if actor:
            if len(cache) >= 10000:
                cache.clear()
            cache[claims["sub"]] = (time.monotonic() + 10, dict(actor))
    if not actor or actor["role"] != claims["role"]:
        raise APIError(401, "unauthorized", "Actor no longer exists or role changed")
    return {**dict(actor), "token_exp": claims["exp"]}


def require_role(actor, *roles):
    if actor["role"] not in roles:
        raise APIError(403, "forbidden", "This role cannot perform that operation")


def own_rider(actor, rider_id):
    require_role(actor, "rider", "admin")
    if actor["role"] != "admin" and actor["id"] != rider_id:
        raise APIError(403, "forbidden", "Rider identity does not match token")


def create_actor(conn, role, lat, lng, capacity=2, email=None, hashed_password=None):
    actor_id = str(uuid.uuid4())
    now = time.time()
    conn.execute(
        "INSERT INTO actors VALUES(?,?,?,?,?,?,?)", (actor_id, role, email, hashed_password, lat, lng, now)
    )
    if role == "rider":
        conn.execute(
            "INSERT INTO riders(id,capacity,lat,lng,last_seen) VALUES(?,?,?,?,?)",
            (actor_id, capacity, lat, lng, now),
        )
    return {"id": actor_id, "role": role}


def bootstrap_admin(db, settings):
    if settings.admin_email and settings.admin_password:
        if len(settings.admin_password) < 12:
            raise ValueError("ADMIN_PASSWORD must contain at least 12 characters")
        with db.transaction() as conn:
            existing = conn.execute(
                "SELECT role FROM actors WHERE email=?", (settings.admin_email.lower(),)
            ).fetchone()
            if existing:
                if existing["role"] != "admin":
                    raise ValueError("ADMIN_EMAIL belongs to a non-admin account")
                return
            create_actor(
                conn,
                "admin",
                0,
                0,
                email=settings.admin_email.lower(),
                hashed_password=password_hash(settings.admin_password),
            )


def register(db, settings, credentials):
    hashed = password_hash(credentials.password)
    try:
        with db.transaction() as conn:
            actor = create_actor(
                conn, "customer", 0, 0, email=credentials.email.lower(), hashed_password=hashed
            )
    except INTEGRITY_ERRORS:
        raise APIError(409, "email_exists", "This email is already registered") from None
    return {**actor, "token": token_for(actor, settings)}


def login(db, settings, credentials):
    with db.read() as conn:
        actor = conn.execute("SELECT * FROM actors WHERE email=?", (credentials.email.lower(),)).fetchone()
    # Perform the same expensive hash for unknown accounts to avoid a fast enumeration path.
    saved = actor["password_hash"] if actor and actor["password_hash"] else "00" * 16 + ":" + "00" * 32
    supplied = password_hash(credentials.password, saved.split(":")[0])
    if not actor or not hmac.compare_digest(saved, supplied):
        raise APIError(401, "invalid_credentials", "Invalid email or password")
    return {"id": actor["id"], "role": actor["role"], "token": token_for(actor, settings)}
