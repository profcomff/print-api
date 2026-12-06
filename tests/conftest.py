import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from print_service.routes import app
from print_service.settings import Settings


@pytest.fixture(autouse=True)
def isolated_limits(monkeypatch):
    from uuid import uuid4

    from print_service import rate_limit

    prefix = uuid4().hex
    increment = rate_limit.increment
    monkeypatch.setattr(rate_limit, 'increment', lambda key, limit: increment(prefix + key, limit))


@pytest.fixture
def client(mocker):
    sessions = {
        'fixture': (
            1,
            [
                'print.bot.submit',
                'print.qr_task.get',
                'print.file.read',
                'print.user.create',
                'print.user.update',
                'print.user.delete',
            ],
        ),
        'web': (2, []),
        'other': (3, []),
        'bot': (4, ['print.bot.submit']),
        'terminal': (5, ['print.qr_task.get', 'print.file.read']),
        'qr-only': (6, ['print.qr_task.get']),
        'read-only': (7, ['print.file.read']),
    }

    def check(token):
        if token not in sessions:
            return None
        user_id, scopes = sessions[token]
        return {'id': user_id, 'session_scopes': [{'name': s} for s in scopes]}

    mocker.patch('auth_lib.methods.AuthLib.check_token', side_effect=check)
    with TestClient(app, headers={'Authorization': 'fixture', 'X-Print-Actor': '1'}) as client:
        yield client


@pytest.fixture
def dbsession() -> Session:
    settings = Settings()
    engine = create_engine(str(settings.DB_DSN), pool_pre_ping=True)
    TestingSessionLocal = sessionmaker(bind=engine)
    yield TestingSessionLocal()
