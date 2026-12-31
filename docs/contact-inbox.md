# Public contact inbox
Deploy the backend first and apply the usual `alembic upgrade head` (revision
`ca7f19e6d820`) to the existing database after backup. Then deploy the frontend.

Public `POST /api/v1/contact` stores anonymous contact enquiries with bounded
fields and a per-process client rate limit. It does not send an automatic email.
Admin-only `/api/v1/admin/contact` lists and reads messages and sends a reply to
the original submitted address. Contact messages and replies are private; never
request identity documents, passwords or payment information here.

Replies reuse the existing Resend configuration and branded email template.
No new API key or environment variable is required if email delivery is healthy.
A successful status means Resend accepted the email, not guaranteed inbox
delivery. Explicit provider rejections are recorded as failed; timeouts or
interrupted sends are unconfirmed. Check the Resend dashboard before manually
sending another reply in an unconfirmed case. Repeating the same reply request
ID returns its stored outcome without another provider send. Responses sent
back by recipients to a mailbox are not imported into this inbox.

Earlier public Contact form submissions were not persisted by the old frontend
and cannot be recovered from this workflow.
