# Manual trust verification rollout

Manual review is independent of Dojah and can coexist with a future consent-based identity API. Approval means Fanecto reviewed the supplied evidence — it is not NIMC authentication or proof of legal title.

## Deployment
- Deploy the backend migration a9f02c61b7d4 (after the image-variants migration) before the new frontend.
- **All currently published listings are paused and existing identity/inspector approvals are reset.** Historical paid tenancies, payments, inspection records, badge awards and support records are preserved. Accounts must complete the new role-specific checks; providers can prepare drafts, then publish manually after approval.
- The payment sandbox no longer overrides agent trust checks.
- Configure durable private R2 storage before accepting production documents. Local storage is for development only.
- The verification UI uploads each document to the authenticated Fanecto API (`POST /api/v1/trust/evidence`), which enforces the private-storage and file-size rules, then passes the staged key to the existing submission endpoint. Browser CORS on the private R2 bucket is not needed for this path. Deploy the backend before the updated frontend. If this path fails, check the private bucket name, access permissions and storage configuration (do not expose the bucket publicly).
- Use synthetic documents in staging. Test pending, rejected, resubmission, approval, revocation, property assignment, paid-case access and storage access from unauthorised accounts.

## Review handbook
- Verify the applicant's role and examine the evidence for consistency. Independent agents provide NIMC identity evidence; registered agents also provide CAC registration evidence. A landlord's ownership/authority proof and an agent's signed property-specific authority are separate from account identity. Inspectors require documented onboarding and training before activation; use revocation if monitoring raises concerns.
- Students use minimum appropriate student ID, admission or equivalent evidence, not NIN. Self-service submission asks for adult confirmation; applicants who are not adults must contact Help & Support before uploading, so an authorised reviewer can arrange an appropriate guardian-assisted process. A declaration is not reliable age verification; the guardian consent procedure must be established before serving minors.
- Confirm each evidence item in the review queue. Request clarification or reject with a useful reason that contains no ID numbers. Revoke approval when it is no longer substantiated. Decisions and evidence-access events are audited.
- Use the inline document viewer for JPEG, PNG, WebP and PDF evidence (up to 20 MiB and 200 PDF pages). The authenticated API renders one bounded JPEG page at a time; it does not send the original document or a storage URL. Page previews expire in the viewer after two minutes and are discarded on close. Reopen if needed, or request a readable copy when a preview fails. The old signed-download API remains for compatibility with older clients during rollout. Staff must still avoid saving, screenshotting or sharing evidence.
- Never approve based solely on a legible document; manual review does not establish authenticity. Do not download to personal devices, forward documents, or share review links.

## Privacy and retention (launch checklist)
- Obtain legal review of the Privacy Policy, Terms, processing basis and any required guardian consent/age-verification mechanisms. Determine whether a DPIA and/or registration obligations apply. The notice acknowledgment is not a substitute for legally required consent.
- Establish a documented retention schedule and approved deletion process for identity materials, source uploads, old revisions, backups and dispute/legal holds. Current and superseded evidence references are retained privately for authorised cleanup. Hard deletion removes linked trust documents and reviews. Unsubmitted source uploads and storage failures require separate R2 cleanup; no automated retention timer is enabled.
- Ensure R2 public access is off for the private bucket, staff have least privilege, reviewer devices are managed, and access logs are reviewed. Configure retention/lifecycle rules only after confirming existing legacy id_document objects will not be accidentally removed.
- Official references: Nigeria Data Protection Act and NDPC GAID (https://ndpc.gov.ng/); NIMC consent-based verification (https://ninauth.nimc.gov.ng/developers-guide).
