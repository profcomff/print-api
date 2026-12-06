from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.exc import SQLAlchemyError

from print_service.routes.qrprint import InstantPrintFetcher
from print_service.settings import get_settings


@pytest.mark.parametrize('auth', [None, 'invalid'])
def test_private_endpoints_require_session(client, uploaded_file_os, auth):
    job = uploaded_file_os
    client.headers.pop('Authorization')
    if auth:
        client.headers['Authorization'] = auth
    file_url = '/file/' + job.pin
    assert client.get(file_url).status_code == 403
    assert client.get(file_url + '/options').status_code == 403
    assert client.patch(file_url, json={'options': {'copies': 2}}).status_code == 403
    assert (
        client.post(file_url, files={'file': ('test.pdf', b'pdf', 'application/pdf')}).status_code == 403
    )
    assert client.post('/file', json={'filename': 'test.pdf'}).status_code == 403
    assert client.get('/is_union_member', params={'number': '1', 'surname': 'test'}).status_code == 403
    assert client.post('/qr', json={'qr_token': 'local', 'files': [job.pin]}).status_code == 403
    for method in (client.get, client.head):
        assert method('/static/' + job.file).status_code == 403


def test_job_access_and_legacy_download(client, dbsession, uploaded_file_os):
    job = uploaded_file_os
    url = '/file/' + job.pin
    assert client.get(url + '/options').status_code == 200
    assert client.get(url + '/options', headers={'X-Print-Actor': '2'}).status_code == 404
    assert client.get(url + '/options', headers={'Authorization': 'web'}).status_code == 403
    client.headers.pop('X-Print-Actor')
    assert (
        client.patch(url, headers={'Authorization': 'web'}, json={'options': {'copies': 2}}).status_code
        == 404
    )
    assert (
        client.post(
            url, headers={'Authorization': 'web'}, files={'file': ('x.pdf', b'x', 'application/pdf')}
        ).status_code
        == 404
    )
    assert client.get(url, headers={'Authorization': 'bot'}).status_code == 401
    assert client.get(url, headers={'Authorization': 'qr-only'}).status_code == 401
    assert client.get('/static/' + job.file, headers={'Authorization': 'qr-only'}).status_code == 401
    assert client.get(url, headers={'Authorization': 'read-only'}).status_code == 200
    assert client.get('/static/' + job.file, headers={'Authorization': 'web'}).status_code == 401
    job.submitter = None
    dbsession.commit()
    assert client.get(url + '/options', headers={'X-Print-Actor': '1'}).status_code == 404
    terminal = {'Authorization': 'terminal'}
    assert client.get(url, headers=terminal).json()['filename'] == job.file
    pdf = client.get('/static/' + job.file, headers=terminal)
    assert pdf.status_code == 200 and pdf.content == b'\n'
    assert 'no-store' in pdf.headers['cache-control']
    job.created_at = datetime.utcnow() - timedelta(hours=get_settings().STORAGE_TIME + 1)
    dbsession.commit()
    assert client.get(url, headers=terminal).status_code == 404
    assert client.get('/static/' + job.file, headers=terminal).status_code == 404


def test_qr_link_only_dispatches_its_job(client, pin_pdf, dbsession):
    from print_service.models import File

    job = dbsession.query(File).filter_by(pin=pin_pdf).one()
    source = Path('tests/test_routes/test_files/correct.pdf').read_bytes()
    receipt = client.post('/file/' + pin_pdf, files={'file': ('test.pdf', source, 'application/pdf')})
    grant = {'Authorization': 'PrintJob ' + receipt.json()['qr_grant']}
    client.headers.pop('X-Print-Actor')
    terminal = InstantPrintFetcher('local-test-queue')
    code = terminal.new_qr()
    body = {'qr_token': code, 'files': [pin_pdf]}
    try:
        assert client.get('/static/' + job.file, headers=grant).status_code == 403
        assert client.post('/qr', headers=grant, json={**body, 'files': ['other']}).status_code == 403
        assert client.post('/qr', headers={'Authorization': 'other'}, json=body).status_code == 404
        assert client.post('/qr', headers=grant, json=body).json() == {'status': 'ok'}
        assert client.post('/qr', headers=grant, json=body).status_code == 400
    finally:
        terminal.redis.delete('local-test-queue', 'print:qr:' + code)
        (Path(get_settings().STATIC_FOLDER) / job.file).unlink(missing_ok=True)


def test_limiter_by_actor_and_peer(client, monkeypatch):
    cfg = get_settings()
    monkeypatch.setattr(cfg, 'MEMBERSHIP_CHECKS_PER_ACTOR', 1)
    params = {'surname': 'test', 'number': '1', 'v': '1'}
    assert client.get('/is_union_member', params=params).status_code == 202
    limited = client.get('/is_union_member', params=params)
    assert limited.status_code == 429
    assert 0 < int(limited.headers['Retry-After']) <= 60
    assert (
        client.get('/is_union_member', params=params, headers={'X-Print-Actor': '2'}).status_code == 202
    )
    monkeypatch.setattr(cfg, 'REQUESTS_PER_IP', 3)
    assert client.get('/openapi.json', headers={'X-Forwarded-For': 'example'}).status_code == 429


def test_limiter_outage_is_closed(client, mocker):
    mocker.patch('print_service.rate_limit.increment', side_effect=SQLAlchemyError())
    assert client.get('/file/test').status_code == 503


def test_web_session_owns_its_reservation(client, dbsession, union_member_user):
    from print_service.models import File, PrintFact

    client.headers.pop('X-Print-Actor')
    client.headers['Authorization'] = 'web'
    body = {
        'filename': 'test.pdf',
        'surname': union_member_user['surname'],
        'number': union_member_user['union_number'],
    }
    receipt = client.post('/file', json=body)
    assert receipt.status_code == 200 and 'qr_grant' not in receipt.json()
    pin = receipt.json()['pin']
    job = dbsession.query(File).filter_by(pin=pin).one()
    path = Path(get_settings().STATIC_FOLDER) / job.file
    try:
        source = Path('tests/test_routes/test_files/correct.pdf').read_bytes()
        url = '/file/' + pin
        assert (
            client.post(url, files={'file': ('test.pdf', source, 'application/pdf')}).status_code == 200
        )
        assert client.patch(url, json={'options': {'copies': 2}}).status_code == 200
        assert client.get(url + '/options').json()['options']['copies'] == 2
        assert client.get(url + '/options', headers={'Authorization': 'other'}).status_code == 404
        assert client.get(url).status_code == 401
        assert client.get('/static/' + job.file).status_code == 401
        params = {'surname': body['surname'], 'number': body['number'], 'v': '1'}
        assert client.get('/is_union_member', params=params).status_code == 403
        assert (
            client.get('/is_union_member', params=params, headers={'Authorization': 'bot'}).status_code
            == 403
        )
    finally:
        path.unlink(missing_ok=True)
        dbsession.query(PrintFact).filter_by(file_id=job.id).delete()
        dbsession.delete(job)
        dbsession.commit()


def test_postgres_counter_concurrency_and_expiry(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from uuid import uuid4

    from sqlalchemy import text

    from print_service import rate_limit

    key = uuid4().hex
    # The test fixture prefixes keys. Capture the effective key using a unique suffix.
    with ThreadPoolExecutor(max_workers=8) as pool:
        counts = list(pool.map(lambda _: rate_limit.increment(key, 3)[0], range(12)))
    assert sorted(counts) == [1, 2, 3] + [4] * 9

    with rate_limit.engine.begin() as conn:
        conn.execute(
            text("UPDATE print_rate_limit SET expires_at = now() WHERE key LIKE :key"),
            {'key': '%' + key},
        )
    assert rate_limit.increment(key, 3)[0] == 1
