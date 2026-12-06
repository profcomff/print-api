from auth_lib.fastapi import UnionAuth
from fastapi import Depends, Header, HTTPException

from print_service.rate_limit import check_limit
from print_service.settings import get_settings


session = UnionAuth(allow_none=False, auto_error=True)
terminal_session = UnionAuth(scopes=['print.file.read'], allow_none=False, auto_error=True)


def submitter(user=Depends(session), x_print_actor: str | None = Header(default=None)):
    identity = f"user:{user['id']}"
    if any(scope['name'] == 'print.bot.submit' for scope in user['session_scopes']):
        if (
            not x_print_actor
            or not x_print_actor.isascii()
            or not x_print_actor.isdigit()
            or len(x_print_actor) > 20
        ):
            raise HTTPException(403, 'Bot sender ID required')
        identity = f"bot:{user['id']}:{x_print_actor}"
    elif x_print_actor is not None:
        raise HTTPException(403, 'Bot scope required')
    check_limit('submitter', identity, get_settings().REQUESTS_PER_ACTOR)
    return identity


def membership_reader(identity=Depends(submitter)):
    if not identity.startswith('bot:'):
        raise HTTPException(403, 'Bot scope required')
    check_limit('membership', identity, get_settings().MEMBERSHIP_CHECKS_PER_ACTOR)


def terminal(user=Depends(terminal_session)):
    check_limit('terminal', str(user['id']), get_settings().REQUESTS_PER_TERMINAL)
