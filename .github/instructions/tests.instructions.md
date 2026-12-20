---
applyTo: "backend/tests/**"
---
- Unit tests are offline and fast. The socket guard in `conftest.py` fails any unmarked test that opens a network connection.
- Unit tests may import `app.main`: `conftest.py` sets `MRD_START_BACKGROUND=0`, so importing it starts nothing and its lifespan starts no background services. Set `MRD_ADMIN_TOKEN` (monkeypatch) before entering a `TestClient(app)` so the lifespan does not write `data/admin_token.txt`.
- Server-dependent tests use the `backend_url` fixture and the `integration` marker. Never hard-code hosts, ports, or absolute paths such as `/app/...`.
- Recorded HTTP payloads live in `backend/tests/fixtures/`, trimmed to the fields the code reads.
- Prefer testing pure functions, and inject time (`now=` or a clock object) instead of sleeping.
