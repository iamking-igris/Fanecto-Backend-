"""Only student–landlord rental threads. Decisions survive a rejected send."""
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.core.config import get_settings
from app.core.exceptions import ForbiddenError, ValidationAppError
from app.models.messaging import ConversationParticipant, RentalIncident as Case
from app.models.platform import Notification
from app.models.user import User
from app.services import rental_media
from app.services.rental_filter import detect, excerpt


def now():
    return datetime.now(timezone.utc)


def standing(rows):
    # Recompute from non-reversed decisions so a successful appeal undoes its penalty.
    flags = suspensions = 0
    banned = False
    until = None
    for row in sorted((r for r in rows if r.decided), key=lambda r: r.decided.replace(tzinfo=timezone.utc)):
        when = row.decided.replace(tzinfo=timezone.utc)
        if row.state == "restore":
            banned, until, flags, suspensions = False, None, 0, 0
        elif row.state == "ban":
            banned = True
        elif row.state in ("confirmed", "suspend"):
            if row.state == "confirmed":
                flags += 1
                if flags < 4:
                    continue
            flags = 0
            suspensions += 1
            until = when + timedelta(hours=72)
            banned |= suspensions >= 3
    active = until and until > now()
    return dict(flags=flags, suspensions=suspensions,
                status="banned" if banned else "suspended" if active else "active",
                until=until.isoformat() if active and not banned else None)


async def history(db, uid):
    return list(await db.scalars(select(Case).where(Case.user_id == uid).order_by(Case.created.desc())))


def summary(info):
    if info["status"] == "banned":
        return "Landlord account banned. You can appeal in Messages."
    if info["until"]:
        return f"Account suspended until {info['until'][:16].replace('T', ' ')} UTC. You can appeal in Messages."
    n = info["flags"]
    return f"{n}/4 flags. " + ("Final warning: one more means suspension." if n == 3 else "Four flags trigger suspension.")


async def ensure_active(db, uid):
    info = standing(await history(db, uid))
    if info["status"] != "active":
        raise ForbiddenError(summary(info))


async def screen(db, user, thread, body, attachments=None, source="text"):
    if thread.context != "rental" or user.role not in ("student", "landlord", "agent"):
        return
    roles = list(await db.scalars(select(User.role).join(
        ConversationParticipant, User.id == ConversationParticipant.user_id
    ).where(ConversationParticipant.conversation_id == thread.id)))
    if sorted(roles) not in (["landlord", "student"], ["agent", "student"]):
        return
    parts = [(source, body)] + [("filename", a["name"]) for a in attachments or []]
    copies = []
    media_screening = get_settings().chat_media_screening_enabled
    if media_screening:
        for item in attachments or []:
            data, transcript = await rental_media.worker(rental_media.scan, item)
            copies.append((item, data))
            parts.append(("image" if item["mime_type"].startswith("image/") else "voice", transcript))
    if len(parts) > 1:
        parts.append(("combined", " ".join(value for _, value in parts)))
    hit = next(((kind, match) for kind, value in parts if (match := detect(value))), None)
    if user.role == "landlord":
        await db.scalar(select(User.id).where(User.id == user.id).with_for_update())
        await ensure_active(db, user.id)
    if not hit:
        # Media OCR/ASR is paused by default. Preserve private immutable copies
        # and upload checks without depending on Tesseract or Whisper.
        error = "Attachment could not be prepared. Nothing sent. Please retry."
        if not media_screening:
            for item in attachments or []:
                data = await rental_media.worker(rental_media.read_attachment, item, error_message=error)
                copies.append((item, data))
        for item, data in copies:
            await rental_media.worker(rental_media.publish, user.id, item, data, error_message=error)
        return
    kind, (reason, definite, normalized, pos) = hit
    message = "Message blocked. Keep contact and payments on Fanecto."
    if user.role != "landlord":
        raise ValidationAppError(message + " No strike recorded.")
    digest = hmac.new(get_settings().session_secret.encode(),
                      json.dumps([thread.id, user.id, kind, normalized]).encode(), hashlib.sha256).hexdigest()
    case = await db.scalar(select(Case).where(Case.fingerprint == digest))
    if not case:
        confirmed = definite and kind in ("text", "terms")
        stamp = now()
        case = Case(user_id=user.id, thread=thread.id, fingerprint=digest,
                    source=kind, reason=reason, evidence=excerpt(normalized, pos),
                    state="confirmed" if confirmed else "pending", created=stamp,
                    decided=stamp if confirmed else None)
        db.add(case)
        await db.flush()
        from app.services.dispute_service import sync_legacy_reports

        await sync_legacy_reports(db)
        info = standing(await history(db, user.id))
        note = summary(info) if confirmed else "Pending review. No flag added."
        db.add(Notification(user_id=user.id, title="Rental message blocked", body=reason + ". " + note,
                            link="/landlord/messages"))
        # No message, agreement or media copy has been created at this point.
        await db.commit()
    else:
        note = "No extra flag. " + summary(standing(await history(db, user.id)))
    raise ValidationAppError(f"{message} {reason}. {note}")
