from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.session import get_db
from app.services import platform_settings

router = APIRouter(prefix="/platform", tags=["platform"])


@router.get("/config")
async def platform_config(db: AsyncSession = Depends(get_db)):
    await platform_settings.load_settings(db)
    return platform_settings.public_config()
