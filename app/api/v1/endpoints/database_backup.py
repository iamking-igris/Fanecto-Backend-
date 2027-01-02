import asyncio

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_roles
from app.core.exceptions import FanectoError, ForbiddenError
from app.database.session import get_db
from app.models.platform import AuditLog
from app.models.user import User
from app.services import database_backup as backups

router = APIRouter(prefix="/admin/backups", tags=["database-backup"])


def require_operator(user):
    if not backups.operator(user.id):
        raise ForbiddenError("This operation requires an authorised backup administrator.")


@router.get("")
async def status(response: Response, user: User = Depends(require_roles("admin"))):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return await backups.status(user.id)
    except Exception:
        raise FanectoError("Backup status is temporarily unavailable.", status_code=503) from None


@router.post("", status_code=202)
async def create(response: Response, user: User = Depends(require_roles("admin")), db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    require_operator(user)
    try:
        backup_id = await backups.start_backup(user.id)
    except backups.BackupStartError as exc:
        raise FanectoError(str(exc), code="backup_start_" + exc.stage, status_code=503) from None
    except backups.BackupError as exc:
        raise FanectoError(str(exc), status_code=409) from None
    except Exception:
        raise FanectoError("Backup service is temporarily unavailable.", status_code=503) from None
    if backup_id is None:
        raise FanectoError("A backup is already in progress.", status_code=409)
    db.add(AuditLog(actor_id=user.id, action="backup.create", target=backup_id))
    await db.commit()
    return {"id": backup_id, "status": "running"}


@router.post("/{backup_id}/download")
async def download(backup_id: str, response: Response, user: User = Depends(require_roles("admin")),
                   db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    require_operator(user)
    if not backups.enabled() or backups.configuration():
        raise FanectoError("Backup service is disabled or not configured.", status_code=503)
    try:
        url = await asyncio.to_thread(backups.download_link, backups.client(), backup_id)
    except backups.BackupError as exc:
        raise FanectoError(str(exc), status_code=409) from None
    except Exception:
        raise FanectoError("Backup download is temporarily unavailable.", status_code=503) from None
    db.add(AuditLog(actor_id=user.id, action="backup.download", target=backup_id))
    await db.commit()
    return {"url": url, "expires_in": 60}
