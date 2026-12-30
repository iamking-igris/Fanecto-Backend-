# Fanecto device notifications

Web Push is optional and disabled until the backend is configured. The frontend obtains only the public key from the authenticated push configuration endpoint. Existing email and in-app notification settings are independent.

## Enable in production

1. Deploy the backend and apply `alembic upgrade head` to the production database using your normal migration workflow.
2. In a local backend environment with requirements installed, run `python -m scripts.generate_web_push_keys` once. Save the two printed values securely. Never commit or share the private key.
3. Set these variables on the backend hosting service (not Vercel):
   - `PUSH_VAPID_PUBLIC_KEY`: generated public key
   - `PUSH_VAPID_PRIVATE_KEY`: generated private key
   - `PUSH_VAPID_SUBJECT=mailto:support@fanecto.com` (replace with a monitored operational email if needed)
   - `PUSH_ENABLED=true`
4. Redeploy the backend and frontend. Keep the same VAPID keys across deployments. Rotating them requires devices to re-enable push.
5. In a supported browser on the HTTPS production domain, sign in, complete the journey guide if required, then open Settings → Notifications → Enable notifications → Send test. Allow browser permission when prompted.

Android Chrome supports browser push and Home Screen installation. On iOS/iPadOS 16.4+, add Fanecto to the Home Screen and open the installed app first. Browser/OS permission and background settings control actual delivery. An expired login session may require signing in before viewing an update. Test a real message and an inspection or rental event, background delivery, clicking an alert, disabling a preference, and explicit logout. Do not test with real payment captures.

The service worker does not cache private pages or API data. It stores only the current installation's subscription ID. Chat notifications include the sender display name and a short message preview (or a media label); they may be visible on the lock screen according to device settings. The outbox stores only a message reference and resolves the preview at delivery after checking the recipient’s conversation membership. Other notification categories stay generic, including payment and verification updates. Chat pushes request high urgency and re-alert on new messages in the same conversation; the OS controls banner, sound and vibration behavior. The Reply action opens the authenticated conversation rather than sending an inline reply. A database outbox is committed with the originating notification/message and retries transient failures. Push provider errors 404/410 remove the expired subscription. Push delivery can be disabled by setting `PUSH_ENABLED=false` without changing email or in-app notifications. The background process needs to be awake to deliver updates; sleeping hosting plans may delay them.
