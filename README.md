# Coach Gemini AI — Garmin Connect + Gemini + PostgreSQL (Neon)

Modularny pakiet Pythona działający jako bezawaryjny system batchowy (cron w GitHub Actions), łączący telemetrię z **Garmin Connect**, treningi siłowe z **Hevy / notatki `NOTE` z Telegrama**, persystencję w **PostgreSQL (Neon)** oraz **Google Gemini (Structured Outputs)**.

---

## Architektura i kluczowe założenia (KISS)

- **Persystencja w PostgreSQL (Neon) + `psycopg` v3:** czysty, parametryzowany SQL bez ciężkich ORM-ów, deterministyczne migracje (`src/coach/storage/migrations/`), obsługa cold startu Neon (*scale-to-zero*) oraz serializacja uruchomień (`pg_advisory_lock` + `concurrency` w CI).
- **Zero `git push` w cronie `daily` i zero `actions/cache`:** odświeżane tokeny Garmin OAuth są przechowywane w tabeli `oauth_tokens` z szyfrowaniem aplikacyjnym `Fernet` (`TOKEN_ENCRYPTION_KEY`, tryb fail-fast). Wiadomości Telegram + offset są zapisywane atomowo w jednej transakcji SQL.
- **4-tygodniowy plan edytowalny z telefonu (`plans/current_plan.yaml`):**
  - Tryb `plan` (raz na 4 tygodnie) zapisuje niemodyfikowalny baseline w PostgreSQL i otwiera **automatyczny Pull Request** z nowym `plans/current_plan.yaml` (zero bezpośrednich pushy bota na `main`).
  - Edycja treningu z GitHub Mobile odbywa się przez dopisanie krótkiego bloku `override:` z polem `reason:`. Oryginał nie znika, a każda zmiana trafia do `plan_revisions` i do Gemini w trybie `daily`.
  - Każdy `push` / PR zmieniający `plans/current_plan.yaml` waliduje workflow [validate_plan.yml](.github/workflows/validate_plan.yml), a błąd składni w cronie wysyła alert na Telegram.
- **Context Engineering + Structured Outputs:** zero surowych payloadów Garmin API w prompcie; Python deterministycznie wylicza separację lapów `work`/`rest`, *Cardiac Drift* (`Pa:HR`), dryf `GCT`, `ACWR`, trendy 7d/28d oraz flagi ANS/biomechaniczne. Odpowiedzi Gemini są wymuszane schematem Pydantic (`response_schema`), a raport HTML Dark Mode i podpis Telegrama renderowane są szablonami Jinja2 bez regexów.

---

## Instalacja i uruchomienie lokalne

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Utwórz `.env` na bazie `.env.example` i wygeneruj klucz szyfrowania tokenów Garmin:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

---

## Komendy CLI (`coach`)

| Komenda | Zastosowanie |
| :--- | :--- |
| `coach daily [--date YYYY-MM-DD] [--dry-run] [--no-notify] [--dump-prompt] [--force]` | Wieczorny audyt dnia, walidacja i sync planu, idempotentna ingestia Garmin/Telegram, adaptacja na jutro + raport HTML na Telegram. |
| `coach plan [--start-date YYYY-MM-DD] [--dry-run] [--no-notify] [--dump-prompt]` | Wygenerowanie nowego 4-tygodniowego mezocyklu z historii PostgreSQL i `config/training_preferences.yaml`. |
| `coach validate-plan [--plan-file ...] [--allow-missing-plan]` | Szybka walidacja składni YAML i schematów Pydantic dla `config/*.yaml` oraz `plans/current_plan.yaml`. |
| `coach sync-plan` | Ręczna synchronizacja zmian z `plans/current_plan.yaml` do tabeli `plan_revisions`. |
| `coach migrate` | Uruchomienie zaległych migracji SQL w PostgreSQL. |
| `coach backfill [--dry-run]` | Jednorazowy, deterministyczny import historycznych plików `trainings_history/**/*.md` do PostgreSQL (z zachowaniem `raw_markdown` i raportem ostrzeżeń). |

---

## Jakość i testy

```bash
ruff check src tests
mypy src tests
pytest tests/unit -v --cov=src/coach
```

Testy integracyjne przeciwko PostgreSQL (`tests/integration/`) uruchamiają się automatycznie w [ci.yml](.github/workflows/ci.yml) z usługą `services: postgres` (`postgres:16-alpine`) lub lokalnie po ustawieniu zmiennej `DATABASE_URL`.
