import io
import math
import re
import secrets
from datetime import date, datetime, timedelta
from os.path import abspath, exists

from fastapi import File
from fastapi.exceptions import HTTPException
from PyPDF4 import PdfFileReader
from sqlalchemy import func, select
from sqlalchemy.orm.session import Session

from print_service.exceptions import (
    FileNotFound,
    InvalidPageRequest,
    IsNotUploaded,
    UnprocessableFileInstance,
)
from print_service.models import File
from print_service.models import File as FileModel
from print_service.models import PrintFact
from print_service.settings import Settings, get_settings


settings: Settings = get_settings()


def generate_pin(session: Session):
    # Serialize reservation until the row with the new PIN is committed.
    session.execute(select(func.pg_advisory_xact_lock(0x5052494E)))
    for i in range(15):
        pin = ''.join(secrets.choice(settings.PIN_SYMBOLS) for _ in range(settings.PIN_LENGTH))
        cnt = (
            session.query(File)
            .filter(
                File.pin == pin,
                File.created_at + timedelta(hours=settings.STORAGE_TIME) >= datetime.utcnow(),
            )
            .count()
        )
        if cnt == 0:
            return pin
    else:
        raise RuntimeError('Can not create unique PIN')


def generate_filename(original_filename: str):
    datestr = date.today().isoformat()
    salt = ''.join(secrets.choice(settings.PIN_SYMBOLS) for _ in range(128))
    ext_list = re.findall(r'\w+', original_filename.split('.')[-1])
    if not ext_list:
        raise UnprocessableFileInstance()
    ext = ext_list[0]
    return f'{datestr}-{salt}.{ext}'


def active_files(session):
    cutoff = datetime.utcnow() - timedelta(hours=settings.STORAGE_TIME)
    return session.query(FileModel).filter(FileModel.created_at >= cutoff)


def get_file(dbsession, pin: str | list[str], *, submitter=None, job_id=None, commit=True):
    pin = [pin.upper()] if isinstance(pin, str) else tuple(p.upper() for p in pin)
    query = active_files(dbsession)
    if submitter is not None:
        query = query.filter(FileModel.submitter == submitter)
    if job_id is not None:
        query = query.filter(FileModel.id == job_id)
    files: list[FileModel] = (
        query.filter(func.upper(FileModel.pin).in_(pin)).order_by(FileModel.created_at.desc()).all()
    )
    if {f.pin.upper() for f in files} != set(pin) or len(pin) != len(files):
        raise FileNotFound(len(pin) - len(files))

    result = []
    for f in files:
        path = abspath(settings.STATIC_FOLDER) + '/' + f.file
        if not exists(path):
            raise IsNotUploaded()

        result.append(
            {
                'filename': f.file,
                'options': {
                    'pages': f.option_pages or '',
                    'copies': f.option_copies or 1,
                    'two_sided': f.option_two_sided or False,
                },
            }
        )
        if f.flatten_pages and f.number_of_pages < max(f.flatten_pages):
            raise InvalidPageRequest()
        file_model = PrintFact(file_id=f.id, owner_id=f.owner_id, sheets_used=f.sheets_count)
        dbsession.add(file_model)
    if commit:
        dbsession.commit()
    return result


def checking_for_pdf(f: bytes) -> tuple[bool, int]:
    """_summary_

    Args:
        f (bytes): file to check

    Returns:
        tuple[bool, int]: The first argument returns whether the file is a valid pdf.
        The second argument returns the number of pages in the pdf document (0- if the check failed)
    """
    try:
        pdf_file = PdfFileReader(io.BytesIO(f))
        return True, pdf_file.getNumPages()
    except Exception:
        return False, 0
