from fastapi import APIRouter

from app.api.v1.endpoints import (
    admin,
    agents,
    agreements,
    auth,
    inspections,
    leads,
    messages,
    notifications,
    payments,
    payouts,
    properties,
    profiles,
    realtime,
    roommates,
    support,
    contact,
    security_monitor,
    database_backup,
    safety,
    uploads,
    webhooks,
    disputes,
    platform,
    trust,
)

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(agents.router)
api_router.include_router(agreements.router)
api_router.include_router(leads.router)
api_router.include_router(properties.router)
api_router.include_router(profiles.router)
api_router.include_router(inspections.router)
api_router.include_router(messages.router)
api_router.include_router(roommates.router)
api_router.include_router(payments.router)
api_router.include_router(notifications.router)
api_router.include_router(realtime.router)
api_router.include_router(support.router)
api_router.include_router(contact.router)
api_router.include_router(security_monitor.router)
api_router.include_router(database_backup.router)
api_router.include_router(admin.router)
api_router.include_router(uploads.router)
api_router.include_router(uploads.files_router)
api_router.include_router(webhooks.router)

api_router.include_router(safety.router)

api_router.include_router(payouts.router)
api_router.include_router(disputes.router)
api_router.include_router(platform.router)
api_router.include_router(trust.router)
