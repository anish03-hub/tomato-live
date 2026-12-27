# Submission details

Repository: https://github.com/anish03-hub/tomato-live

Live API: https://tomato-live-gbtn.onrender.com

Interactive API documentation: https://tomato-live-gbtn.onrender.com/docs

## Three-line description

FastAPI backend with JWT roles, idempotent orders, signed payment webhooks, and a durable asynchronous dispatch queue.
Nearest-rider offers reserve capacity transactionally; SSE streams live location, status, and ETA.
Includes grounded support tools, delay classification, concurrency tests, and a moving-rider simulator; deployed on Render Free with Neon PostgreSQL.

## Review before submitting

- Live AI model calls require OPENAI_API_KEY; the current deployment uses the documented deterministic tool fallback.
- Render Free sleeps when idle, so uninterrupted dispatch and immediate cold responses are not guaranteed.
- See docs/TEST_REPORT.md for measured performance; do not present the initial 300-order free-hosting run as passing the two-minute target.
- README.md and ARCHITECTURE.md explain setup and interview topics. The AI usage log discloses Codex assistance; answer the organizer's authorship declaration truthfully.
