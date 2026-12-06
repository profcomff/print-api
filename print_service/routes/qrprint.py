import json
import logging
import re
import secrets
from asyncio import sleep
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Set

from auth_lib.aiomethods import AsyncAuthLib
from fastapi import APIRouter, Depends, Header, HTTPException, Request, WebSocket, WebSocketException
from fastapi.security import APIKeyHeader
from fastapi_sqlalchemy import db
from pydantic import Field
from redis import Redis
from sqlalchemy import func
from starlette.status import WS_1000_NORMAL_CLOSURE
from typing_extensions import Annotated

from print_service.exceptions import TerminalQRNotFound
from print_service.models import File
from print_service.routes.auth import session, submitter
from print_service.schema import BaseModel
from print_service.settings import Settings, get_settings
from print_service.utils import active_files, get_file


logger = logging.getLogger(__name__)
settings: Settings = get_settings()
router = APIRouter()
auth = AsyncAuthLib(auth_url=settings.AUTH_URL, userdata_url=settings.USERDATA_URL)


class InstantPrintCreate(BaseModel):
    qr_token: str
    files: Annotated[Set[str], Field(min_length=1, max_length=10)]


class InstantPrintSender:
    def __init__(self, settings: Settings = None) -> None:
        settings = settings or get_settings()
        self.redis: Redis = Redis.from_url(str(settings.REDIS_DSN))

    def send(self, qr_token: str, files: list[str], *, identity=None, grant=None):
        job_id = None
        if grant is not None:
            job = (
                active_files(db.session)
                .filter(
                    File.qr_grant_hash == sha256(grant.encode()).hexdigest(),
                    func.upper(File.pin) == next(iter(files)).upper(),
                )
                .one_or_none()
            )
            if job is None:
                raise HTTPException(403, 'Invalid job credential')
            job_id = job.id
        elif identity is None:
            raise HTTPException(403, 'Session required')
        key = 'print:qr:' + qr_token
        terminal = self.redis.get(key)
        if not terminal or self.redis.exists(terminal):
            return None
        files = get_file(db.session, files, submitter=identity, job_id=job_id, commit=False)
        # One QR can enqueue one job, even when two phones scan it together.
        queued = self.redis.eval(
            """
            if redis.call('GET', KEYS[1]) ~= KEYS[2] or redis.call('EXISTS', KEYS[2]) == 1 then
                return 0
            end
            redis.call('DEL', KEYS[1])
            redis.call('SET', KEYS[2], ARGV[1], 'EX', ARGV[2])
            return 1
        """,
            2,
            key,
            terminal,
            json.dumps({'files': files}),
            settings.QR_TOKEN_TTL + settings.QR_TOKEN_DELAY,
        )
        if not queued:
            return None
        db.session.commit()
        return files


class InstantPrintFetcher:
    def __init__(self, terminal_token: str, settings: Settings = None) -> None:
        self.terminal_token = terminal_token
        settings = settings or get_settings()
        self.redis: Redis = Redis.from_url(str(settings.REDIS_DSN))
        self.ttl = settings.QR_TOKEN_TTL
        self.delay = settings.QR_TOKEN_DELAY
        self.symbols = settings.QR_TOKEN_SYMBOLS
        self.length = settings.QR_TOKEN_LENGTH

    def new_qr(self):
        logger.debug("Generating new QR token")
        for _ in range(5):
            qr_token = ''.join(secrets.choice(self.symbols) for _ in range(self.length))
            if self.redis.set(
                'print:qr:' + qr_token, self.terminal_token, nx=True, ex=self.ttl + self.delay
            ):
                return qr_token
        raise RuntimeError('Could not allocate terminal QR')

    async def get_tasks(self) -> dict[str, list[str]]:
        until = datetime.utcnow() + timedelta(seconds=self.ttl)
        while datetime.utcnow() < until:
            raw_value: bytes = self.redis.getdel(self.terminal_token)
            if raw_value:
                break
            await sleep(0.5)
        else:
            return {}
        return json.loads(raw_value)

    async def check_token(self):
        """Check if token valid and not used"""
        logger.info("Checking token")

        # Token should be valid
        me = await auth.check_token(self.terminal_token)
        if me is None:
            logger.error("Not authenticated")
            raise Exception("Not authenticated")

        for scope in me['session_scopes']:
            if scope['name'] == "print.qr_task.get":
                break
        else:
            logger.error("Unauthorized")
            logger.debug(me)
            raise Exception("Unauthorized")

        # Token shouldn't be used yet
        for key in self.redis.scan_iter(match="print:qr:*"):
            if self.redis.get(key) == self.terminal_token.encode():
                logger.error("Token already used")
                raise Exception("Token already used")

    def __aiter__(self):
        return self

    async def __anext__(self):
        value = await self.get_tasks()
        qr_token = self.new_qr()
        result = {"qr_token": qr_token, **value}
        return result


redis_conn = InstantPrintSender()


qr_authorization = APIKeyHeader(
    name='Authorization',
    scheme_name='PrintQrAuthorization',
    description='Сессия Твой ФФ или PrintJob с разрешением бота на печать одного задания.',
    auto_error=False,
)


def qr_access(request: Request, authorization: str | None = Depends(qr_authorization)):
    # A bot link delegates only QR dispatch for one job. All other clients use a session.
    if authorization and authorization.startswith('PrintJob '):
        grant = authorization.removeprefix('PrintJob ')
        if not re.fullmatch(r'[A-Za-z0-9_-]{43}', grant):
            raise HTTPException(403, 'Invalid job credential')
        return {'grant': grant}
    return {'identity': submitter(session(request), request.headers.get('X-Print-Actor'))}


@router.post("")
async def instant_print(options: InstantPrintCreate, access=Depends(qr_access)):
    if 'grant' in access and len(options.files) != 1:
        raise HTTPException(403, 'Single job credential')
    options.qr_token = options.qr_token.removeprefix(str(settings.QR_TOKEN_PREFIX))
    if redis_conn.send(**options.model_dump(), **access):
        return {'status': 'ok'}
    raise TerminalQRNotFound()


@router.websocket("")
async def instant_print_terminal_connection(
    websocket: WebSocket,
    authorization: str = Header(),
):
    logger.debug("Websocket connection started")
    manager = InstantPrintFetcher(authorization.removeprefix("token "))
    try:
        await manager.check_token()
    except Exception:
        raise WebSocketException(WS_1000_NORMAL_CLOSURE, "Auth error")
    await websocket.accept()
    logger.debug("Websocket token checked")

    await websocket.send_text(json.dumps({"qr_token": str(settings.QR_TOKEN_PREFIX) + manager.new_qr()}))
    async for task in manager:
        task['qr_token'] = str(settings.QR_TOKEN_PREFIX) + task['qr_token']
        await websocket.send_text(json.dumps(task))
