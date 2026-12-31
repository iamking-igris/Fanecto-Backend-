from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession
from app.api.deps import require_roles
from app.database.session import get_db
from app.services.security_monitor import summary

router = APIRouter(prefix="/admin", tags=["security"])


@router.get("/security-monitoring", dependencies=[Depends(require_roles("admin"))])
async def security_monitoring(response: Response, db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    return await summary(db)
