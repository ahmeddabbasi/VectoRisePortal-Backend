"""Replay a mutation when the same person sends the same idempotency key again."""

from datetime import timedelta

from jose import JWTError, jwt
from sqlalchemy.exc import IntegrityError
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, Response

from app.config import settings
from app.core.time import as_utc, now_utc
from app.database import SessionLocal
from app.models.idempotency import IdempotencyRecord

MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
WINDOW = timedelta(hours=24)
PENDING_STALE = timedelta(seconds=60)


def _user_key(request) -> str | None:
    header = request.headers.get("authorization") or ""
    if not header.lower().startswith("bearer "):
        return None
    token = header.split(" ", 1)[1].strip()
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])
    except JWTError:
        return None
    email = payload.get("sub")
    return str(email).lower() if email else None


class IdempotencyMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        if request.method not in MUTATING:
            return await call_next(request)
        key = (request.headers.get("idempotency-key") or "").strip()
        if not key or len(key) > 80:
            return await call_next(request)
        user_key = _user_key(request)
        if not user_key:
            return await call_next(request)

        db = SessionLocal()
        try:
            existing = (
                db.query(IdempotencyRecord)
                .filter(IdempotencyRecord.user_key == user_key, IdempotencyRecord.idem_key == key)
                .first()
            )
            now = now_utc()
            created = as_utc(existing.created_at) if existing and existing.created_at else None
            if existing and created and created < now - WINDOW:
                db.delete(existing)
                db.commit()
                existing = None
            if existing and existing.status == "done" and existing.response_body is not None:
                return Response(
                    content=existing.response_body,
                    status_code=existing.status_code or 200,
                    media_type="application/json",
                )
            if existing and existing.status == "pending":
                pending_at = as_utc(existing.created_at) if existing.created_at else None
                if pending_at and pending_at > now - PENDING_STALE:
                    return JSONResponse({"detail": "That action is already being saved."}, status_code=409)
                db.delete(existing)
                db.commit()
            row = IdempotencyRecord(
                user_key=user_key,
                idem_key=key,
                method=request.method,
                path=request.url.path[:300],
                status="pending",
            )
            db.add(row)
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                replay = (
                    db.query(IdempotencyRecord)
                    .filter(IdempotencyRecord.user_key == user_key, IdempotencyRecord.idem_key == key)
                    .first()
                )
                if replay and replay.status == "done" and replay.response_body is not None:
                    return Response(
                        content=replay.response_body,
                        status_code=replay.status_code or 200,
                        media_type="application/json",
                    )
                return JSONResponse({"detail": "That action is already being saved."}, status_code=409)
            row_id = row.id
        finally:
            db.close()

        response = await call_next(request)
        body = b""
        async for chunk in response.body_iterator:
            body += chunk
        db = SessionLocal()
        try:
            stored = db.get(IdempotencyRecord, row_id)
            if stored and 200 <= response.status_code < 300:
                stored.status = "done"
                stored.status_code = response.status_code
                stored.response_body = body.decode("utf-8", errors="replace")
                db.commit()
            elif stored:
                db.delete(stored)
                db.commit()
        finally:
            db.close()
        headers = {key: value for key, value in response.headers.items() if key.lower() != "content-length"}
        return Response(content=body, status_code=response.status_code, headers=headers, media_type=response.media_type)
