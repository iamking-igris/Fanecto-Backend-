"""Platform settings, disputes centre, and legacy rental-incident surfacing.

Revision ID: f4b8c21e90a7
Revises: e7c4a91b02d6
"""
import uuid

from alembic import op
import sqlalchemy as sa

revision = "f4b8c21e90a7"
down_revision = "e7c4a91b02d6"
branch_labels = None
depends_on = None

DEFAULT_SETTINGS = (
    '{"fees":{"platform_fee_pct":5.0,"inspector_fee_pct":20.0,'
    '"agent_commission_min_pct":0,"agent_commission_max_pct":99,'
    '"agent_commission_default_pct":10,"roommate_connection_fee_ngn":3000},'
    '"inspections":{"min_price":1000,"max_price":0,'
    '"cancellation_full_refund_before_authorization":true,"reschedule_allowed":true},'
    '"refunds":{"auto_refund_on_preauth_cancel":true,"refund_window_hours":0},'
    '"listings":{"rapid_duplicate_window_seconds":20},'
    '"uploads":{"property_image_max_mb":10,"property_video_max_mb":100,"avatar_max_mb":10,'
    '"roommate_photo_max_mb":10,"id_document_max_mb":20,"inspection_photo_max_mb":10,'
    '"inspection_video_max_mb":100,"chat_attachment_max_mb":25},'
    '"rent":{"max_rent_months":120},'
    '"platform":{"maintenance_mode":false,"maintenance_message":"",'
    '"signups_enabled":true,"support_email":"","support_whatsapp":""},'
    '"moderation":{"auto_hide_review_reports_threshold":3}}'
)


def upgrade():
    op.create_table(
        "platform_settings",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("values_json", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_by_id", sa.String(36), nullable=True),
    )
    op.create_table(
        "platform_setting_changes",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("changed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("actor_id", sa.String(36), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("changes_json", sa.Text(), nullable=False),
    )
    op.create_index("ix_platform_setting_changes_actor_id", "platform_setting_changes", ["actor_id"])
    op.execute(
        sa.text(
            "INSERT INTO platform_settings (id, values_json, updated_at, updated_by_id) "
            "VALUES ('default', :values, NULL, NULL)"
        ).bindparams(values=DEFAULT_SETTINGS)
    )

    op.create_table(
        "disputes",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("type", sa.String(16), nullable=False),
        sa.Column("category", sa.String(32), nullable=False),
        sa.Column("subject", sa.String(200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("priority", sa.String(16), nullable=False),
        sa.Column("opened_by_id", sa.String(36), nullable=True),
        sa.Column("against_user_id", sa.String(36), nullable=True),
        sa.Column("property_id", sa.String(36), nullable=True),
        sa.Column("inspection_id", sa.String(36), nullable=True),
        sa.Column("payment_id", sa.String(36), nullable=True),
        sa.Column("agreement_id", sa.String(36), nullable=True),
        sa.Column("review_id", sa.String(36), nullable=True),
        sa.Column("message_id", sa.String(36), nullable=True),
        sa.Column("evidence_json", sa.Text(), nullable=True),
        sa.Column("amount_at_stake", sa.Integer(), nullable=True),
        sa.Column("assigned_to_id", sa.String(36), nullable=True),
        sa.Column("resolution_json", sa.Text(), nullable=True),
        sa.Column("legacy_source", sa.String(32), nullable=True),
        sa.Column("legacy_id", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("last_activity_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("legacy_source", "legacy_id", name="uq_dispute_legacy"),
    )
    op.create_index("ix_disputes_status", "disputes", ["status"])
    op.create_index("ix_disputes_opened_by_id", "disputes", ["opened_by_id"])
    op.create_index("ix_disputes_against_user_id", "disputes", ["against_user_id"])

    op.create_table(
        "dispute_events",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("dispute_id", sa.String(36), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("author_id", sa.String(36), nullable=True),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("visibility", sa.String(16), nullable=False),
        sa.Column("evidence_json", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_dispute_events_dispute_id", "dispute_events", ["dispute_id"])

    # Surface existing rental chat safety reports in the disputes centre.
    bind = op.get_bind()
    incidents = bind.execute(
        sa.text(
            "SELECT id, user_id, reason, evidence, state, created, decided, appeal, resolution "
            "FROM rental_incidents"
        )
    ).fetchall()
    for row in incidents:
        incident_id, user_id, reason, evidence, state, created, decided, appeal, resolution = row
        status = {
            "pending": "open",
            "dismissed": "dismissed",
        }.get(state or "", "resolved")
        subject = (reason or "Rental safety report")[:200]
        description = evidence or reason or "Legacy rental safety report"
        bind.execute(
            sa.text(
                "INSERT INTO disputes (id, type, category, subject, description, status, priority, "
                "opened_by_id, against_user_id, evidence_json, legacy_source, legacy_id, "
                "created_at, updated_at, last_activity_at, resolution_json) "
                "VALUES (:id, 'report', 'harassment', :subject, :description, :status, 'normal', "
                "NULL, :against, :evidence, 'rental_incident', :legacy, :created, :updated, :updated, :resolution)"
            ),
            {
                "id": incident_id,
                "subject": subject,
                "description": description,
                "status": status,
                "against": user_id,
                "evidence": None,
                "legacy": incident_id,
                "created": created,
                "updated": decided or created,
                "resolution": (
                    '{"outcome":"no_action","summary":"%s"}' % (resolution or state or "legacy")
                    if status in {"resolved", "dismissed"}
                    else None
                ),
            },
        )
        bind.execute(
            sa.text(
                "INSERT INTO dispute_events (id, dispute_id, kind, author_id, body, visibility, created_at) "
                "VALUES (:id, :dispute_id, 'status', NULL, :body, 'internal', :created)"
            ),
            {
                "id": str(uuid.uuid4()),
                "dispute_id": incident_id,
                "body": f"Imported from rental safety report ({state}).",
                "created": created,
            },
        )


def downgrade():
    op.drop_index("ix_dispute_events_dispute_id", table_name="dispute_events")
    op.drop_table("dispute_events")
    op.drop_index("ix_disputes_against_user_id", table_name="disputes")
    op.drop_index("ix_disputes_opened_by_id", table_name="disputes")
    op.drop_index("ix_disputes_status", table_name="disputes")
    op.drop_table("disputes")
    op.drop_index("ix_platform_setting_changes_actor_id", table_name="platform_setting_changes")
    op.drop_table("platform_setting_changes")
    op.drop_table("platform_settings")
