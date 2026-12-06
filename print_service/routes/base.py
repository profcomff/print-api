from logging import getLogger
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi_sqlalchemy import DBSessionMiddleware, db

from print_service import __version__
from print_service.models import File
from print_service.rate_limit import RateLimitMiddleware, engine
from print_service.routes.admin import router as admin_router
from print_service.routes.auth import terminal
from print_service.routes.file import router as file_router
from print_service.routes.qrprint import router as qrprint_router
from print_service.routes.user import router as user_router
from print_service.settings import Settings, get_settings
from print_service.utils import active_files


settings: Settings = get_settings()
logger = getLogger(__name__)

app = FastAPI(
    title='Сервис отправки заданий печати',
    description=(
        'Серверная часть сервиса отправки заданий на печать и получения файлов для печати с терминала'
    ),
    version=__version__,
    # Настраиваем интернет документацию
    root_path=settings.ROOT_PATH if __version__ != 'dev' else '',
    docs_url=None if __version__ != 'dev' else '/docs',
    redoc_url=None,
)
app.add_middleware(DBSessionMiddleware, custom_engine=engine)

app.add_middleware(RateLimitMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ALLOW_ORIGINS,
    allow_credentials=settings.CORS_ALLOW_CREDENTIALS,
    allow_methods=settings.CORS_ALLOW_METHODS,
    allow_headers=settings.CORS_ALLOW_HEADERS,
)


app.include_router(user_router, prefix='', tags=['User'])
app.include_router(file_router, prefix='/file', tags=['File'])
app.include_router(qrprint_router, prefix='/qr', tags=['File'])
app.include_router(admin_router, prefix='/admin', tags=['Admin'])


@app.head('/static/{filename}', dependencies=[Depends(terminal)], include_in_schema=False)
@app.get('/static/{filename}', dependencies=[Depends(terminal)], response_class=FileResponse)
def download(filename: str):
    directory = Path(settings.STATIC_FOLDER).resolve()
    path = (directory / filename).resolve()
    if (
        path.parent != directory
        or not active_files(db.session).filter(File.file == filename).first()
        or not path.is_file()
    ):
        raise HTTPException(404, 'File not found')
    return FileResponse(
        path,
        media_type='application/pdf',
        filename=filename,
        headers={'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'},
    )
