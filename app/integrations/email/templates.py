"""Shared Fanecto email design. Table layout and inline styles for mail clients."""
from __future__ import annotations

from html import escape

from app.integrations.email.base import EmailMessage

BRAND = "#a1112b"
INK = "#151515"
MUTED = "#6b645c"

# Keep the brand mark in sync with the existing public frontend asset.
LOGO_PATH = "/brand/icon.jpg"


def build_email(*, to: str, subject: str, body: str, category: str,
                site: str, link: str | None = None, first_name: str | None = None,
                idempotency_key: str | None = None) -> EmailMessage:
    is_welcome = category == "verify" and subject.startswith("Welcome to Fanecto")
    label, action = {
        "reset": ("Account security", "Reset password"),
        "verify": ("Your account" if is_welcome else "Email verification", "Verify email"),
        "security": ("Account security", "Open Fanecto"),
        "payment": ("Payment confirmation", "View details"),
        "announcement": ("Important announcement", "Open Fanecto"),
        "contact": ("Contact enquiry", "Open Fanecto"),
        "diagnostic": ("Service check", "Open Fanecto"),
    }.get(category, ("Account update", "View update"))
    heading = "Welcome to Fanecto" if is_welcome else subject
    greeting = f"Hi {first_name.strip()}," if first_name and first_name.strip() else "Hello,"
    paragraphs = "".join(
        f'<p style="margin:0 0 14px;line-height:1.65;overflow-wrap:anywhere">{escape(line)}</p>'
        for line in body.splitlines() if line.strip()
    )
    if link:
        href = escape(link, quote=True)
        button = (
            '<table role="presentation" cellspacing="0" cellpadding="0" border="0" style="margin:24px 0">'
            f'<tr><td bgcolor="{BRAND}" style="border-radius:10px;mso-padding-alt:14px 24px">'
            f'<a href="{href}" style="display:inline-block;padding:14px 24px;color:#ffffff;text-decoration:none;'
            f'font-size:15px;font-weight:bold;border-radius:10px;background:{BRAND}">{escape(action)}</a>'
            '</td></tr></table>'
        )
        if category in {"reset", "verify"}:
            button += (
                f'<p style="font-size:12px;line-height:1.6;color:{MUTED};overflow-wrap:anywhere;word-break:break-all">'
                f'If the button does not work, copy and paste this link into your browser:<br>'
                f'<a style="color:{BRAND}" href="{href}">{href}</a></p>'
            )
    else:
        button = ""

    optional = category in {"activity", "payment", "announcement"}
    settings_url = site.rstrip("/") + "/settings/notifications"
    footer_note = (
        'You are receiving this because email updates are enabled on your Fanecto account. '
        f'<a href="{escape(settings_url, quote=True)}" style="color:{BRAND};text-decoration:underline">Manage email preferences</a>.'
        if optional else (
            "This is a response to an enquiry submitted through Fanecto. For further help, use our Contact page."
            if category == "contact" else "This is an automated email from Fanecto. Please do not reply."
        )
    )
    logo = escape(site.rstrip("/") + LOGO_PATH, quote=True)
    # The text wordmark remains visible even when a mail client blocks remote images.
    html = f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(subject)}</title></head>
<body style="margin:0;padding:0;background:#f4f0ea;color:{INK};font-family:Arial,Helvetica,sans-serif">
<table role="presentation" width="100%" border="0" cellpadding="0" cellspacing="0" bgcolor="#f4f0ea">
<tr><td align="center" style="padding:28px 12px">
<!--[if mso]><table role="presentation" width="600" align="center"><tr><td><![endif]-->
<table role="presentation" width="100%" border="0" cellpadding="0" cellspacing="0" style="max-width:600px">
<tr><td bgcolor="{BRAND}" height="6" style="height:6px;font-size:0;line-height:0;border-radius:12px 12px 0 0">&nbsp;</td></tr>
<tr><td align="left" bgcolor="#fffdf9" style="text-align:left;padding:24px 28px;border-left:1px solid #e0d8cd;border-right:1px solid #e0d8cd">
<table role="presentation" cellpadding="0" cellspacing="0" border="0">
<tr><td valign="middle"><img src="{logo}" width="42" height="42" alt="" style="display:block;width:42px;height:42px;border:0;border-radius:9px"></td>
<td valign="middle" style="padding-left:12px;font-size:18px;font-weight:bold;letter-spacing:2px;color:{INK}">FANECTO</td></tr></table>
</td></tr>
<tr><td align="left" bgcolor="#ffffff" style="text-align:left;padding:24px 28px 28px;border:1px solid #e0d8cd;border-bottom:0;font-size:16px;line-height:1.65;color:{INK}">
<p style="display:inline-block;margin:0 0 15px;padding:5px 10px;background:#f3e6e8;border-radius:5px;color:#7a1e26;font-weight:bold;font-size:11px;letter-spacing:1px;text-transform:uppercase">{escape(label)}</p>
<h1 style="font-size:28px;line-height:1.2;margin:0 0 24px;font-weight:bold;color:{INK};overflow-wrap:anywhere">{escape(heading)}</h1>
<p style="margin:0 0 14px">{escape(greeting)}</p>
{paragraphs}{button}
<p style="margin:24px 0 0;line-height:1.5">The Fanecto team</p>
</td></tr>
<tr><td align="left" bgcolor="#fffdf9" style="text-align:left;padding:18px 28px;border:1px solid #e0d8cd;border-radius:0 0 12px 12px;color:{MUTED};font-size:12px;line-height:1.6">
<strong style="color:{INK}">Fanecto</strong> &nbsp;·&nbsp; Student housing made simpler.<br>{footer_note}
</td></tr>
</table>
<!--[if mso]></td></tr></table><![endif]-->
</td></tr></table>
</body></html>"""
    text = f"{heading}\n\n{greeting}\n\n{body}"
    if link:
        text += f"\n\n{action}:\n{link}"
    text += "\n\nThe Fanecto team\nFanecto · Student housing made simpler."
    text += f"\nManage email preferences: {settings_url}" if optional else (
        "\nFor further help, use our Contact page: " + site.rstrip("/") + "/contact"
        if category == "contact" else "\nThis is an automated email. Please do not reply."
    )
    return EmailMessage(to, subject, text, html, idempotency_key)
