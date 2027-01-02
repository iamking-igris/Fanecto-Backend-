from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.session import get_db
from app.services import platform_settings

router = APIRouter(prefix="/platform", tags=["platform"])


@router.get("/config")
async def platform_config(response: Response, db: AsyncSession = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    await platform_settings.load_settings(db)
    return platform_settings.public_config()
