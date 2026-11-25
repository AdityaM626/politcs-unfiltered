# PoliticsUnfiltered V2 — Complete replacement starter

**This is a newly built replacement package, not a modification of your existing n8n workflow.** It has been syntax-checked locally. Live Gmail, Gemini, PIB, and Buffer integrations **have not** been end-to-end tested against your accounts. Do not activate unattended publishing until the test checklist is completed.

## Included
- Three independent n8n schedule workflows (PIB discovery every 30 minutes; regular publishing 09:00, 14:00, 20:00 IST; urgent publishing checks every 10 minutes).
- Persistent SQLite database (volume-mounted `output/newsroom.db`) and an audit log.
- Gemini editorial scoring, article-grounded summaries, headlines, caption and 4–6 relevant hashtags. Score >=60 drafts; urgent requires score >=85 **and** Gemini urgent=true. Scores are editorial heuristics, not verified facts.
- Professional 1080x1350 text-only graphic and four-slide carousel renderer.
- Gmail SMTP sends the full draft, preview links, source URL and separate approve/reject links. **Clicking the link alone does not approve**; confirmation requires a second POST button. No approval = no Buffer submission.
- Buffer GraphQL submission after approval, with separate Facebook/Instagram results and no automatic retries of partially submitted posts (avoids duplicates).

## Mac setup
1. Extract ZIP and open `PoliticsUnfiltered-V2` in VS Code.
2. Copy `.env.example` to `.env`.
3. Set `APP_SECRET` and `ADMIN_KEY` to **two different, long random values**. In Terminal: `openssl rand -hex 32` twice.
4. Set `GEMINI_API_KEY`, `GMAIL_ADDRESS`, `REVIEW_EMAIL`, and `GMAIL_APP_PASSWORD` (a Google App Password requires a supported Google account with 2-Step Verification; don't use your normal Gmail password).
5. Set `BUFFER_ACCESS_TOKEN`, `BUFFER_FACEBOOK_CHANNEL_ID`, and `BUFFER_INSTAGRAM_CHANNEL_ID`. Keep `BUFFER_MODE=disabled` during initial testing.
6. From this folder run `docker compose up --build -d` (do **not** run `down -v` on your old stack).
7. Open `http://localhost:8020/health`. It should return `ok:true`.
8. Test discovery: `curl -X POST http://localhost:8020/jobs/discover -H 'X-Admin-Key: YOUR_ADMIN_KEY'`.
9. Check Gmail for a draft. Click preview URLs, review original PIB source, and test reject/approve confirmation. See records: `curl http://localhost:8020/admin/posts -H 'X-Admin-Key: YOUR_ADMIN_KEY'`.
10. Import the three JSON files from `workflows/` in n8n. In **each** HTTP Request node replace `REPLACE_WITH_ADMIN_KEY` with the same `ADMIN_KEY` from `.env`. Better: use n8n Header Auth credential instead of literal node fields. **Do not activate workflows yet**.
11. Configure a secure public HTTPS hostname for this service and set `PUBLIC_BASE_URL` to it. This requires a reverse proxy/tunnel or hosting. Do not expose the admin key. Approval URLs use signed links, but their possession permits approval; keep emails private.
12. Test Buffer **manually on a nonproduction test channel** with a single-image draft. Buffer's GraphQL mutation fields, asset format and multi-image/carousel support may change by account/API version; update the integration if the API returns validation errors. Verify that images are accessible publicly before testing.
13. Set `BUFFER_MODE=queue` (Buffer scheduling) or `BUFFER_MODE=now` (submit immediately at the n8n slot), restart `docker compose up -d`, and activate the workflows after confirming credentials, API compatibility and public image delivery.

## Important operational details
- **Approval is mandatory for every post**. The publishing jobs only select `status=approved` posts. An approved post waits for its next eligible slot; urgent drafts use the separate urgent queue.
- The 3 regular slots are *up to three posts per day*, not a guarantee. If you have no approved drafts, the slot stays empty. Approve drafts in advance. The urgent workflow checks every 10 minutes; it is not immediate at the instant of approval.
- Buffer queue mode **adds posts to Buffer's queue**, and Buffer determines final release time. To aim for exactly 9 AM, 2 PM and 8 PM from n8n, use `BUFFER_MODE=now` after successful tests. Actual delivery can be delayed by providers.
- Buffer accepts an API request before Instagram/Facebook actually publish it. `submitted_to_buffer` is **not** a verified published status. Check Buffer's delivery history. This starter does not yet automatically reconcile provider delivery receipts or collect analytics.
- Partial submission is deliberately **not automatically retried**; inspect Buffer first, then repair safely to avoid double posts.
- No external source can guarantee virality. The model generates relevant hashtags, not viral promises. Do not publish unverifiable government claims as established facts.
- PIB's feed URL may change; adjust `PIB_RSS_URL` if it stops working. Gemini errors/quotas cause articles to be skipped in that run; retry in later discovery runs.
- Image layouts are text-only; longer source headlines and complex Unicode scripts may need typography adjustments. Current renderer uses DejaVu fonts and English captions.
- For a production deployment, put the service behind HTTPS, restrict `/jobs/*` and `/admin/*` at the proxy, rotate secrets periodically, and use managed PostgreSQL if multiple workers or high concurrency are needed.
- Use only content and images you have the rights to publish. These graphics contain original text and no downloaded photos.

## API
- `GET /health`
- `POST /jobs/discover` (X-Admin-Key)
- `POST /jobs/publish?slot=regular|urgent` (X-Admin-Key)
- `GET /admin/posts` (X-Admin-Key)
- `POST /admin/retry-review/{id}` (X-Admin-Key)
- `GET /media/{id}/{number}` (public PNG)
- `GET /review/{id}/approve|reject?sig=...` (confirmation page)
- `POST /review/{id}/approve|reject?sig=...` (actual state change)

## Existing work
Keep your current `PoliticsUnfiltered - PIB News + Image Review (Phase 1)` and `ai-reels-starter` untouched. This package uses a **different port (8020)** and Docker Compose project name. You can switch back at any time.
