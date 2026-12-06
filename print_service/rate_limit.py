from hashlib import sha256
from random import randrange

from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from print_service.settings import get_settings


settings = get_settings()
# The application and limiter share one connection pool. Each increment commits
# separately, including when authentication or the subsequent job request fails.
engine = create_engine(str(settings.DB_DSN), pool_pre_ping=True)

_INCREMENT = text(
    """
    INSERT INTO print_rate_limit AS counter (key, hits, expires_at)
    VALUES (:key, 1, statement_timestamp() + interval '1 minute')
    ON CONFLICT (key) DO UPDATE SET
        hits = CASE WHEN counter.expires_at <= statement_timestamp() THEN 1
                    ELSE least(counter.hits, :limit) + 1 END,
        expires_at = CASE WHEN counter.expires_at <= statement_timestamp() THEN EXCLUDED.expires_at
                          ELSE counter.expires_at END
    RETURNING hits, ceil(extract(epoch FROM expires_at - statement_timestamp()))::integer
"""
)

_CLEANUP = text(
    """
    DELETE FROM print_rate_limit WHERE key IN (
        SELECT key FROM print_rate_limit WHERE expires_at <= statement_timestamp()
        ORDER BY expires_at LIMIT 256 FOR UPDATE SKIP LOCKED
    )
"""
)


def increment(key: str, limit: int):
    with engine.begin() as conn:
        result = conn.execute(_INCREMENT, {'key': key, 'limit': limit}).one()
        # Sweep inactive identities in small batches without a scheduler.
        if randrange(64) == 0:
            conn.execute(_CLEANUP)
    return result


def check_limit(bucket: str, identity: str, limit: int):
    key = bucket + ':' + sha256(identity.encode()).hexdigest()
    try:
        count, ttl = increment(key, limit)
    except SQLAlchemyError:
        raise HTTPException(503, 'Rate limiter unavailable', headers={'Retry-After': '1'})
    if count > limit:
        raise HTTPException(429, 'Too many requests', headers={'Retry-After': str(max(ttl, 1))})


class RateLimitMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] in ('http', 'websocket'):
            peer = (scope.get('client') or ('unknown',))[0]
            try:
                await run_in_threadpool(check_limit, 'ip', peer, settings.REQUESTS_PER_IP)
            except HTTPException as error:
                if scope['type'] == 'websocket':
                    await send({'type': 'websocket.close', 'code': 1008})
                else:
                    response = JSONResponse(
                        {'detail': error.detail}, error.status_code, headers=error.headers
                    )
                    await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
