from datetime import timedelta
from app.services.rent_service import today


def offer(client, student_token, pid):
    chat = client.post("/api/v1/messages/conversations", json={"property_id": pid},
                       headers={"Authorization": "Bearer " + student_token})
    assert chat.status_code == 200, chat.text
    return {"conversation_id": chat.json()["id"], "months": 12, "period_start": (today() + timedelta(days=5)).isoformat(),
            "due_date": today().isoformat()}


def decide(client, token, rid, action="accept"):
    return client.post(f"/api/v1/payments/rent-requests/{rid}/respond",
                       headers={"Authorization": "Bearer " + token}, json={"action": action})
