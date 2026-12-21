# Plan Refaktoryzacji — Coach Gemini AI (`REFACTOR_PLAN.md`)

> **Status:** Zaktualizowany plan architektoniczny (PostgreSQL / Neon, bez stanu w Gicie dla `daily`)  
> **Zakres:** Audyt obecnego repozytorium (Garmin Connect API + Gemini API + Telegram + GitHub Actions) oraz projekt docelowego, produkcyjnego pakietu Pythona z persystencją w **PostgreSQL (Neon)**, szyfrowanym magazynem tokenów Garmin OAuth w DB, 4-tygodniowym planem YAML edytowalnym z GitHub Mobile oraz deterministycznym silnikiem Context Engineering.

---

## 1. Audit Summary

### 1.1. Luki niezawodności i środowiska uruchomieniowego

1. **Niemutowalny cache tokenów OAuth Garmina w GitHub Actions (`.github/workflows/gemini_coach.yml:35-43`):**
   - Klucz cache `garmin-tokens-${{ secrets.GARMIN_EMAIL }}-${{ hashFiles('requirements.txt') }}` jest statyczny między uruchomieniami. `actions/cache@v4` przy *cache hit* **nigdy nie zapisuje z powrotem odświeżonych plików** z `~/.garminconnect`. W efekcie tokeny odświeżone przez `_persist_session_tokens()` są po każdym jobie wyrzucane, aż wygasną całkowicie.
   - Ponadto sekret `GARMIN_EMAIL` znajduje się bezpośrednio w kluczu cache (zbędna ekspozycja metadanych), a `_persist_session_tokens()` (`garmin_service.py:437-445`) po cichu tłumi błędy na poziomie `DEBUG` i sprawdza nieistniejący w `garminconnect 0.3.19` atrybut `garth`.
2. **Błędna kolejność fallbacku przy wygasłych tokenach (`garmin_service.py:466-483`):**
   - `garminconnect 0.3.19` wewnątrz `Garmin.login(tokenstore_dir_path)` po odrzuceniu starego tokena automatycznie wykonuje pełne logowanie `email/password` (SSO), **zanim** rzuci wyjątek do bloku `except`. Jeśli w środowisku ustawiono jednocześnie `GARMIN_EMAIL`/`GARMIN_PASSWORD` oraz odświeżony sekret `GARMIN_TOKENS_BASE64`, stary plik z cache powoduje natychmiastowy strzał do SSO i blokadę **HTTP 429** na IP runnera GitHub Actions — fallback w linii `474` w ogóle się nie uruchamia.
3. **Silent failures i zatruwanie lokalnego cache (`garmin_service.py:494-576`):**
   - `_safe_fetch()` łapie każdy `Exception` i zwraca `None`. Jeśli wszystkie lub część endpointów zawiedzie (timeout, 429, 503), `fetch_garmin_data()` mimo to zapisuje wybrakowany JSON (`sleep: null, hrv: null, activities: null`) do `garmin_data/YYYY-MM-DD.json`. Kolejne uruchomienie uznaje plik za poprawny (sprawdzając jedynie obecność kluczy `"today"` i `"yesterday"`) i serwuje puste dane.
   - Brak retry/backoff dla wywołań Garmin Connect API oraz brak jawnej opcji odświeżenia danych z CLI.
4. **Naiwna pętla retry dla Gemini API i brak walidacji odpowiedzi (`coach_gemini.py:71-118`):**
   - Stałe opóźnienie liniowe (`time.sleep(10)` × 10 prób) bez *exponential backoff* i *jittera*.
   - Ponawianie **każdego** wyjątku, w tym błędów permanentnych (`400 Invalid Argument`, `401/403 Invalid API Key`, `404 Model Not Found`) — strata 100 s przed nieuniknioną porażką.
   - Brak jawnego timeoutu HTTP i brak walidacji `response.text` (gdy odpowiedź jest `None` lub pusta po filtrze bezpieczeństwa, następuje `TypeError` lub zapis pustego raportu).
   - Niespójny domyślny model: `coach_gemini.py:56` ma `gemini-3.6-flash`, podczas gdy `.env.example:10` i `.github/workflows/gemini_coach.yml:55` używają `gemini-3.8-flash`.
5. **Brak idempotentności i wyścigi zapisu stanu w Gicie (`coach_gemini.py:371-416`, `send_telegram.py:334-349`, `gemini_coach.yml:79-91`):**
   - Dwukrotne uruchomienie `daily` tego samego dnia dwukrotnie wywołuje płatne API Gemini, nadpisuje raport w `trainings_history/` niedeterministyczną treścią oraz **wysyła duplikat powiadomienia na Telegram**.
   - **Nieatomowe efekty uboczne:** `update_strength_routines_from_workout()` (`coach_gemini.py:381`) mutuje `input/strength_routines.json` *zanim* wykona się pobranie danych z Garmina i wywołanie Gemini.
   - **Ryzyko utraty danych z Telegrama:** `save_telegram_state()` (`send_telegram.py:348`) wysyła `getUpdates?offset=u_id+1`, nieodwracalnie zatwierdzając wiadomości na serwerach Telegrama *zanim* wykona się `git push`. Workflow nie definiuje bloku `concurrency:` i nie robi `git pull --rebase` — równoległa edycja pliku z telefonu powoduje odrzucenie `git push` i utratę raportu oraz danych Hevy.
6. **Błąd strefy czasowej (UTC vs lokalna strefa zawodnika):**
   - `datetime.date.today()` (`coach_gemini.py:359`) oraz `datetime.fromtimestamp(m_date)` (`send_telegram.py:305`) działają w strefie runnera GitHub Actions (**UTC**). Przy uruchomieniu późnym wieczorem data audytu i znaczniki czasu wiadomości mogą przesunąć się o dobę względem `Europe/Warsaw`.
7. **Kruchy klient Telegrama (`send_telegram.py:58-75, 202-238`):**
   - Ręczne składanie `multipart/form-data` na `urllib.request` bez retry; w `send_telegram_document()` fallback usuwający tagi HTML uruchamia się także przy błędzie sieciowym/timeout (nie rozróżnia HTTP 400 parse error od błędu transportu); `fetch_recent_telegram_messages()` zwraca `(None, None)` zarówno przy błędzie API, jak i przy braku wiadomości.

---

### 1.2. Problemy z danymi, promptami i LLM

1. **Brak Structured Outputs — aktywne błędy produkcyjne w 400+ liniach regexów:**
   - **Zepsuta ekstrakcja decyzji trenera:** `prompts/daily_closing.md:10` wymusza nagłówek `Decyzja wykonawcza`, natomiast `RE_COACH_DECISION` (`coach_prompts.py:70`) oraz `extract_daily_report_caption()` (`send_telegram.py:191`) szukają wyłącznie starych wariantów (`DECYZJA ADAPTACYJNA`, `DYREKTYWA WYKONAWCZA`, `DECYZJA O KOREKCIE`). W bieżących raportach (`2026-12-16`..`2026-12-19`) podpis Telegrama gubi adaptację na jutro, a kompresja 5. tygodnia po cichu wpisuje `"Zgodnie z planem"`.
   - **Zepsuta ekstrakcja ćwiczeń siłowych:** `_extract_gym_exercises_summary()` (`coach_prompts.py:514`) szuka kolumny `| Nr | Ćwiczenie |`, podczas gdy `prompts/audit_gym.md:40` generuje tabelę bez kolumny `Nr`.
   - **Martwy regex oceny `X/10`:** `send_telegram.py:165` szuka `Ocena: X/10`, której obecny szablon `audit_run.md` nie generuje.
   - **Zanieczyszczone metadane z narracji LLM:** w `trainings_history/2026/12/2026-12-19.md:4` pole `Typ treningu biegowego` zawiera komentarz `"Samowolna zmiana jednostki – interwał VO2max..."`, psując dalszą agregację.
   - **Podwójne jednostki w prompcie:** `prompts/audit_rest.md:38` dokleja `ms` i `bpm` do wartości już sformatowanych przez `garmin_service.py` → `"62 ms ms / 47 bpm bpm"`.
2. **Niski stosunek sygnału do szumu (Context Bloat) i zlecenie arytmetyki LLM:**
   - Pojedynczy prompt `daily` (`debug/debug_log.md`) ma ~230 linii (~4 500–5 500 tokenów wejściowych): wysyła pełne 12-kolumnowe tabele wszystkich lapów (łącznie z przerwami w marszu), cały plan tygodniowy wraz z seriami z dni przeszłych, powtórzone `<planned_workout>`, całą 15-punktową rutynę wieczorną oraz ~90 linii progów matematycznych (`GCT > +3%`, `Pace:HR > 5%`, `Kroki < 4000`).
   - Brak trendów wielodniowych w `daily`: model widzi tylko wczorajszy dzień (`<context_history>`), bez trendów 7d/28d HRV, snu i objętości.
3. **Utrata typów numerycznych i pomijane metryki Garmina:**
   - `garmin_service.py` natychmiast zamienia liczby na napisy z jednostkami (`"156 bpm"`).
   - Pomijane są kluczowe pola: `activityId` (64-bitowy identyfikator — np. `25100648024` > $2^{31}-1$ → wymaga `BIGINT`), `averageSwolf`, `poolLength` (mimo że `audit_swim.md:38` nakazuje audyt SWOLF), `vO2MaxValue`, `activityTrainingLoad`.
   - Średnia kadencja i tempo interwałów obejmują przerwy w marszu (np. `116 spm` w `2026-12-19.md:37`).
   - `parse_activity_biomechanics()` (`garmin_service.py:192`) ustawia `"is_run": True` dla nieznanego `typeKey`.
4. **Brak obsługi dat ISO w planie i brak rejestracji zmian użytkownika:**
   - Plan dopasowywany jest wyłącznie po nazwie dnia tygodnia (`extract_day_plan`), bez daty kalendarzowej.
   - Brak mechanizmu modyfikacji planu z uzasadnieniem (`reason`) sprawił, że świadome przeniesienie akcentu (`2026-12-19.md`) zostało uznane przez LLM za „samowolną zmianę”.
5. **Logika promptów zaszyta w kodzie Pythona:**
   - `coach_prompts.py:1094-1105` twardo zaszywa logikę niedzieli (`re.sub` na szablonie) i łączenia wielu typów treningów; szablony mieszają `{zmienne}` z literalnymi opisami `{max 2 zdania}`.

---

### 1.3. Dług technologiczny

- **Monolit i tight coupling:** `coach_prompts.py` liczy **1 399 linii** i łączy 6 różnych odpowiedzialności.
- **Mieszanie I/O z logiką domenową:** `generate_daily_prompt()` i `_get_valid_strength_names()` czytają dysk wewnątrz funkcji domenowych; `_send_telegram_report()` duplikuje generowanie HTML wykonane już w `save_daily_report()`.
- **`sys.exit()` w modułach biznesowych:** `exit_with_error()` wywoływane z klienta Gemini i logiki trybów uniemożliwia czyste użycie kodu jako biblioteki i utrudnia testy.
- **Zerowe typowanie i brak testów:** brak adnotacji typów w ~2 600 LOC, brak `pyproject.toml`, `ruff`, `mypy`, **0 testów**.
- **Rozproszona konfiguracja:** `load_dotenv()`, `logging.basicConfig()` i `os.getenv()` w wielu plikach w czasie importu; 4 niespójne formaty plików w `input/`.
- **Duplikacja kodu:** `_re_first`, `DAYS_PL`, `NO_DATA` powielone między plikami; mieszanie `print()` z `logger`.

---

### 1.4. Inwentaryzacja obecnych funkcji

| Obszar / Obecna funkcja | Lokalizacja | Decyzja | Uzasadnienie |
| :--- | :--- | :--- | :--- |
| Pobieranie telemetrii Garmin (sen, HRV, RHR, stres, kroki, BB, aktywności, splity, pogoda) | `garmin_service.py` | **[ZREFAKTORYZOWAĆ]** | Wydzielić do `clients/garmin.py` z `tenacity` backoff, typowaniem Pydantic, ekstrakcją `activityId` (`BIGINT`), SWOLF, `trainingLoad` oraz idempotentnym zapisem do PostgreSQL (Neon). |
| Obsługa sesji OAuth Garmin (`GARMIN_TOKENS_BASE64`, `actions/cache`) | `garmin_service.py`, `gemini_coach.yml` | **[ZREFAKTORYZOWAĆ]** | Usunąć zawodny `actions/cache`; przenieść odświeżane tokeny do tabeli `oauth_tokens` w PostgreSQL (szyfrowane aplikacyjnie przez `Fernet`) i naprawić priorytet tokenów nad hasłem. |
| Lokalny cache surowych JSON-ów (`garmin_data/YYYY-MM-DD.json`) | `garmin_service.py` | **[USUNĄĆ]** | Zastąpiony znormalizowaną bazą PostgreSQL z idempotentnym `INSERT ... ON CONFLICT DO UPDATE`; eliminuje 400 KB szumu/dzień i cache poisoning. |
| Wieczorny audyt dnia i adaptacja na jutro (`daily`) | `coach_gemini.py`, `coach_prompts.py` | **[ZREFAKTORYZOWAĆ]** | Deterministyczny preprocessing w Pythonie, dopasowanie po dacie ISO do 4-tygodniowego planu (z `override` i `reason`), Structured Outputs (Pydantic), zero `git push`. |
| Generowanie planu treningowego (`plan`) | `coach_gemini.py`, `coach_prompts.py`, `prompts/weekly_plan.md` | **[ZREFAKTORYZOWAĆ]** | Rozszerzyć na 4-tygodniowy mezocykl YAML (`plans/current_plan.yaml`) z wersjonowaniem zmian w PostgreSQL, fazami (`base`/`build`/`peak`/`deload`) i agregacją historii z SQL. |
| Kompresja 42-dniowej historii przez regex-mining `trainings_history/*.md` | `coach_prompts.py:512-818` | **[USUNĄĆ]** | Zastąpiona deterministycznymi zapytaniami SQL w PostgreSQL. Dotychczasowe 93 pliki `.md` zostaną jednorazowo zmigrowane deterministyczną komendą `coach backfill` (z zachowaniem `raw_markdown`). |
| Commitowanie nowych plików `trainings_history/YYYY/MM/*.md` oraz `output/*` do Gita | `coach_prompts.py:1355-1399`, `gemini_coach.yml:79-91` | **[USUNĄĆ]** | Źródłem prawdy jest wyłącznie PostgreSQL (Neon). Cron `daily` przestaje wykonywać jakiekolwiek `git commit`/`git push`; podgląd raportu zapewniają Telegram (HTML) oraz GitHub Actions Step Summary. |
| Modularne szablony promptów (`prompts/*.md`) | `prompts/` | **[ZREFAKTORYZOWAĆ]** | Czyste szablony Jinja2 (`prompts/*.j2`); usunięcie logiki niedzieli z kodu Pythona i przeniesienie reguł progowych do `domain/analytics.py`. |
| Odbiór raportów Hevy (i notatek `NOTE`) z Telegrama + aktualizacja ciężarów | `send_telegram.py`, `coach_prompts.py:267-505` | **[ZREFAKTORYZOWAĆ]** | Czysty parser Hevy (`domain/strength.py`), zapis `telegram_messages`, `strength_sessions`/`strength_sets` oraz `last_update_id` w jednej atomowej transakcji PostgreSQL. |
| Wysyłka raportów HTML z podpisem na Telegram | `send_telegram.py` | **[ZREFAKTORYZOWAĆ]** | Przepisać na `httpx` + `tenacity`; generować podpis (caption) bezpośrednio z obiektów Pydantic (koniec z regexami) oraz dodać wysyłkę alertów o błędach walidacji YAML planu. |
| Styl raportu HTML Dark Mode pod smartfon | `utils_html.py` | **[ZACHOWAĆ]** (CSS) / **[ZREFAKTORYZOWAĆ]** (silnik) | Zachować responsywny Dark Mode CSS, ale zastąpić własny parser Markdown→HTML szablonami Jinja2 renderującymi pola Pydantic. |
| Konfiguracja w `input/` (`personal_data.json`, `strength_routines.json`, `weekly_workout_structure.md`, `evening_routine.md`) | `input/` | **[ZREFAKTORYZOWAĆ]** | Skonsolidować w `config/` jako spójne, walidowane przez Pydantic pliki YAML (wygodne do edycji także w GitHub Mobile). |
| Plik `input/telegram_state.json` | `input/telegram_state.json` | **[USUNĄĆ]** | Przeniesiony do tabeli `sync_state` w PostgreSQL (atomowy zapis wraz z przetworzonymi wiadomościami). |
| Piaskownica `--debug` / `--send_debug` kopiująca pliki do `debug/` | `coach_gemini.py`, `coach_prompts.py` | **[ZREFAKTORYZOWAĆ]** | Zastąpić jawnymi flagami CLI (`--dry-run`, `--no-notify`, `--dump-prompt`) bez rozgałęzień ścieżek w logice domenowej. |
| Krok no-op `Wysyłka raportu na Telegram` w workflow | `.github/workflows/gemini_coach.yml:63-66` | **[USUNĄĆ]** | Martwy krok, który wyłącznie wypisywał komunikat `echo`. |

---

## 2. Architecture Decision Records (ADR)

### ADR-001: Format 4-tygodniowego planu, edycja przez GitHub Mobile i automatyczna walidacja
- **Kontekst:** Użytkownik edytuje 4-tygodniowy plan bezpośrednio na telefonie przez aplikację **GitHub Mobile** (commit do `main`). Oryginalny plan nie może zostać nadpisany bez śladu, a literówka w YAML na telefonie nie może powodować cichej awarii wieczornego crona.
- **Decyzja:**
  1. Edytowalny plik to płaski, czytelny **`plans/current_plan.yaml`** indeksowany datami ISO (`YYYY-MM-DD`).
  2. Podczas generowania planu (`coach plan`), **niemodyfikowalny baseline** trafia do PostgreSQL (kolumny `baseline_*` w tabeli `planned_days`), a wygenerowany plik `plans/current_plan.yaml` jest publikowany do repozytorium przez **automatyczny Pull Request** (zero bezpośrednich pushy bota na `main`; przed mergem w GitHub Mobile odpala się walidacja CI). Tryb `daily` nigdy nie wykonuje żadnych operacji Git.
  3. Aby zmienić trening z telefonu, użytkownik dopisuje pod dniem krótki blok `override:` (wystarczą zmienione pola + `reason:`), pozostawiając oryginalne założenia nad nim.
  4. **Defense-in-depth:** `PlanSyncService` przy każdym `daily` porównuje `plans/current_plan.yaml` z niezmiennym baseline'em w PostgreSQL. Nawet jeśli użytkownik nadpisze pola bazowe bezpośrednio zamiast użyć `override:`, system wykryje diff i zapisze niezmienny rekord w `plan_revisions` (idempotentnie po `content_hash`).
  5. **Dwupoziomowa ochrona przed błędami składni z telefonu:**
     - **Szybki feedback przy zapisie:** lekki workflow `.github/workflows/validate_plan.yml` uruchamiany przy każdym `push` / `pull_request` dotykającym `plans/current_plan.yaml` lub `config/*.yaml` — uruchamia `coach validate-plan` (składnia YAML + schemat Pydantic + ciągłość 28 dat).
     - **Ochrona w cronie (`daily`):** jeśli mimo błędu CI plik w `main` jest niepoprawny, `daily` łapie `PlanValidationError`, wysyła natychmiastowy **alert na Telegram** z dokładnym numerem linii / komunikatem błędu walidacji (bez cichego faila) i kończy job kodem wyjścia != 0.

### ADR-002: Persystencja w PostgreSQL (Neon), `psycopg` v3 i brak `git push` w cronie `daily`
- **Kontekst:** Cron działa na efemerycznych runnerach GitHub Actions. Zewnętrzny PostgreSQL (Neon) eliminuje konieczność commitowania stanu (bazy danych, archiwum `.md`, `telegram_state.json`) do repozytorium Git.
- **Decyzja:**
  1. **Połączenie:** bezpośrednie połączenie (**direct connection**, bez poolera PgBouncer) przez sekret `DATABASE_URL` z wymuszonym `sslmode=require` — idealne dla jednoprocesowego crona, bezproblemowe dla migracji DDL i blokad doradczych (`pg_advisory_lock`).
  2. **Biblioteka:** `psycopg[binary]>=3.2` (synchroniczny klient v3, natywne wsparcie typów `JSONB`/`DATE`/`TIMESTAMPTZ`, brak zbędnego ORM jak SQLAlchemy).
  3. **Obsługa cold startu Neon (*scale-to-zero*):**
     - `connect_timeout=15` (sekund) w parametrach połączenia `psycopg.connect()`.
     - Deklaratywny retry (`tenacity`: 4 próby, *exponential backoff* 2s → 4s → 8s + jitter) wyłącznie dla błędów połączeniowych (`psycopg.OperationalError`, `psycopg.errors.AdminShutdown` / timeout wybudzania compute).
  4. **Deterministyczne, wersjonowane migracje SQL:**
     - Numerowane pliki `src/coach/storage/migrations/001_initial.sql`, `002_*.sql`, ... śledzone w tabeli `schema_migrations`.
     - Każda migracja wykonywana w transakcji pod `SELECT pg_advisory_xact_lock(...)`, z weryfikacją sumy kontrolnej (`checksum_sha256`), aby zapobiec przypadkowej mutacji zaaplikowanych migracji.
  5. **Idempotentność i serializacja:** wszystkie zapisy korzystają z `INSERT ... ON CONFLICT (...) DO UPDATE SET ...`. Równoległe uruchomienia (np. cron + ręczny `workflow_dispatch`) są chronione zarówno przez `concurrency:` w GitHub Actions, jak i przez sesyjny `pg_advisory_lock` w PostgreSQL.
  6. **Testy integracyjne w CI:** `.github/workflows/ci.yml` uruchamia `services: postgres` (`postgres:16-alpine`), testując rzeczywiste migracje SQL, idempotentność `ON CONFLICT`, agregacje okien 7d/28d/42d, szyfrowanie tokenów i pełny pipeline E2E (z zamockowanymi API Garmin/Gemini/Telegram).

### ADR-003: Bezpieczne przechowywanie tokenów Garmin OAuth w PostgreSQL (zamiast `actions/cache`)
- **Kontekst:** Usunięcie `actions/cache` oraz brak `git push` w `daily` wymaga trwałego zapisu odświeżanych tokenów DI/OAuth Garmin Connect w PostgreSQL, przy zachowaniu wysokiego poziomu bezpieczeństwa (minimalizacja skutków ewentualnego wycieku dostępu do bazy lub snapshotu/brancha Neon).
- **Decyzja:**
  1. **Szyfrowanie w warstwie aplikacji (Application-Level Encryption at Rest):**
     - Token JSON nie jest nigdy zapisywany w bazie w postaci jawnej. Przed `UPSERT` do tabeli `oauth_tokens` payload jest szyfrowany uwierzytelnionym szyfrem symetrycznym **`Fernet` (AES-128-CBC + HMAC-SHA256)** z biblioteki `cryptography` (już obecnej w drzewie zależności).
     - Klucz szyfrujący `TOKEN_ENCRYPTION_KEY` jest przechowywany **wyłącznie** w GitHub Secrets / lokalnym `.env` (rozdzielenie klucza od danych — kompromitacja samego `DATABASE_URL` lub kopii zapasowej Neon nie ujawnia tokenów Garmin). Brak lub niepoprawny format `TOKEN_ENCRYPTION_KEY` powoduje natychmiastowy błąd **fail-fast** przy starcie operacji wymagających tokenów.
  2. **Bezpieczny cykl życia tokena w trakcie uruchomienia:**
     - Przy starcie `GarminClient` pobiera zaszyfrowany rekord z `oauth_tokens`, odszyfrowuje w pamięci i zapisuje tymczasowo do izolowanego `tempfile.TemporaryDirectory()` z uprawnieniami `0o600` (katalog jest usuwany w bloku `finally`).
     - **Detekcja ręcznej rotacji sekretu:** w tabeli `oauth_tokens` zapisujemy `bootstrap_source_hash` (SHA-256 obecnego sekretu `GARMIN_TOKENS_BASE64`). Jeśli użytkownik wygeneruje lokalnie nowy token i zaktualizuje sekret `GARMIN_TOKENS_BASE64`, hashe przestają się zgadzać → aplikacja automatycznie preferuje świeży sekret, nadpisując przeterminowany rekord w DB!
     - Logowanie wykonuje się najpierw wyłącznie tokenem (bez przekazywania hasła do `Garmin()`, co zapobiega niechcianemu fallbackowi do SSO i HTTP 429).
     - Po zakończeniu sesji, jeśli `garminconnect` odświeżył plik `garmin_tokens.json` (zmiana `token_fingerprint`), nowa wersja jest szyfrowana i zapisywana atomowo do `oauth_tokens`.
  3. **Ryzyka operacyjne (jawnie zaadresowane):**
     - *Utrata / rotacja `TOKEN_ENCRYPTION_KEY`:* `InvalidToken` jest łapany jawnie → system robi kontrolowany fallback na sekret `GARMIN_TOKENS_BASE64`, re-szyfruje token nowym kluczem i aktualizuje DB (albo rzuca jasny błąd wymagający podania `GARMIN_TOKENS_BASE64`).
     - *Wyścig równoległego odświeżania (single-use refresh token):* zablokowany przez `pg_advisory_lock` + `concurrency:` w GitHub Actions.
     - *Lokalny dev:* programista lokalnie korzysta z tego samego `DATABASE_URL` albo z flagą/zmienną `GARMIN_TOKEN_STORE=local` (`~/.garminconnect`), aby nie kolidować ze stanem produkcyjnym podczas eksperymentów.

### ADR-004: Atomowa ingestia Telegrama (Hevy + `NOTE`) i brak utraty wiadomości
- **Kontekst:** Wywołanie `getUpdates?offset=X` nieodwracalnie potwierdza i kasuje na serwerach Telegrama wszystkie wiadomości o `update_id < X`. W obecnym kodzie offset był potwierdzany przed końcowym utrwaleniem danych.
- **Decyzja:**
  1. W jednej **atomowej transakcji PostgreSQL** zapisujemy jednocześnie:
     - surowe przychodzące wiadomości do tabeli `telegram_messages` (z klasyfikacją `hevy_workout` / `note` i datą w strefie zawodnika),
     - sparsowane sesje i serie siłowe do `strength_sessions` + `strength_sets` (z zachowaniem ochrony kanonicznej listy ćwiczeń z `config/strength_routines.yaml`),
     - nowy `last_update_id` w tabeli `sync_state` (`key = 'telegram_offset'`).
  2. **Brak dodatkowego wywołania potwierdzającego po zapisie:** potwierdzenie na serwerach Telegrama następuje naturalnie przy kolejnym uruchomieniu, gdy zapytanie wyśle `offset = last_update_id + 1` odczytane z PostgreSQL.
  3. Jeśli w dalszym kroku zawiedzie Garmin lub Gemini, wiadomości z Telegrama i trening siłowy są już bezpiecznie zapisane w PostgreSQL i zostaną użyte podczas ponowienia `daily` bez duplikowania i bez utraty danych.

### ADR-005: Context Engineering i Structured Outputs (redukcja tokenów o ~65–70%)
- **Kontekst:** Obecny prompt `daily` wysyła ~4 500–5 500 tokenów surowych danych i reguł, a wyjście LLM jest luźnym Markdownem parsowanym przez 400+ linii zepsutych regexów.
- **Decyzja:**
  1. **Zero surowych payloadów z Garmin API w prompcie.** Deterministyczny moduł `domain/analytics.py` liczy w Pythonie:
     - separację lapów roboczych od przerw (`work`/`rest`) — naprawia przekłamania kadencji/tempa na interwałach,
     - *Cardiac Drift* (`Pa:HR %`), dryf `GCT`/`VO`/`VR` (1. vs 2. połowa), `%LTHR`, trendy 7d/28d, `ACWR` oraz dokładne delty `Plan vs. Wykonanie`,
     - ewaluację reguł progowych → LLM dostaje zwięzłą listę wykrytych flag (np. `["cardiac_drift_6.2pct", "parasympathetic_saturation"]`) zamiast 90-liniowego podręcznika.
  2. **Minimalistyczny kontekst (`~1 200–1 700` tokenów):** tylko dzisiejszy trening (oryginał + zmiana + `reason`), jutrzejszy trening (+ typ pojutrze dla wykrycia kolizji 48h), skompaktowane agregaty aktywności (dla biegów ciągłych podsumowanie połówkowe bez pełnej tabeli lapów; dla interwałów tylko zagregowane powtórzenia robocze) i krótkie nazwy ćwiczeń rutyny wieczornej.
  3. **Structured Outputs (`google-genai`):** natywne `response_mime_type="application/json"` + `response_schema=DailyAuditOutput` / `MesocyclePlanOutput` walidowane przez Pydantic. Raport HTML i podpis Telegrama są renderowane deterministycznie z obiektów Pydantic (0 regexów).

### ADR-006: Dyscyplina zależności (Anti-Over-Engineering)
- **Zależności runtime (`pyproject.toml`):**
  - `psycopg[binary]>=3.2` — oficjalny sterownik PostgreSQL v3 (bez ORM).
  - `garminconnect>=0.3.19` — integracja z Garmin Connect API.
  - `google-genai>=1.0` — oficjalny SDK Gemini z natywnym Pydantic `response_schema`.
  - `pydantic>=2.10` + `pydantic-settings>=2.7` — modele domenowe, kontrakty LLM, walidacja env/YAML.
  - `pyyaml>=6.0` — obsługa plików konfiguracyjnych i `plans/current_plan.yaml`.
  - `httpx>=0.28` — klient HTTP dla Telegrama (timeouty, multipart, `MockTransport` do testów; już w drzewie `google-genai`).
  - `tenacity>=9.0` — *exponential backoff + jitter* dla Neon cold start, Garmin, Gemini i Telegrama (już w drzewie `google-genai`).
  - `cryptography>=44.0` — uwierzytelnione szyfrowanie `Fernet` dla tokenów Garmin OAuth w DB (już w drzewie zależności).
  - `jinja2>=3.1` — separacja szablonów promptów (`prompts/*.j2`) i raportów HTML (`rendering/templates/*.html.j2`).
  - `typer>=0.15` — czytelne, typowane CLI (`coach daily`, `coach plan`, `coach validate-plan`, `coach sync-plan`, `coach backfill`).
- **Świadomie odrzucone:** SQLAlchemy / Alembic (zbędny ciężar przy 11 prostych tabelach w batchu), LangChain / LlamaIndex, Pandas / NumPy, FastAPI / Celery / Redis.

---

## 3. Target Directory Structure

```text
.
├── pyproject.toml                         # Metadane pakietu, zależności, entry point `coach`, konfiguracja ruff/mypy/pytest
├── .env.example                           # Szablon zmiennych środowiskowych (DATABASE_URL, TOKEN_ENCRYPTION_KEY, TIMEZONE, API keys)
├── .gitignore                             # Wykluczenia środowiskowe (.env, .venv, cache, tymczasowe logi)
├── README.md                              # Dokumentacja architektury, konfiguracji Neon, CLI i edycji planu w GitHub Mobile
├── REFACTOR_PLAN.md                       # Niniejszy plan audytu i refaktoryzacji
├── .github/
│   └── workflows/
│       ├── ci.yml                         # Jakość na push/PR: ruff + mypy + pytest (unit + integration na `services: postgres`)
│       ├── validate_plan.yml              # Lekki workflow na push w `plans/current_plan.yaml` i `config/*.yaml` (szybki feedback na telefon)
│       └── gemini_coach.yml               # Produkcja: `daily` (zero git push, zero actions/cache) + `plan` (publikacja nowego current_plan.yaml)
├── config/
│   ├── athlete_profile.yaml               # Profil zawodnika, cele, LTHR, strefy HR/tempa, PB, uwagi stałe
│   ├── training_preferences.yaml          # Preferencje 4-tygodniowego mezocyklu (fazy tyg. 1-4, ograniczenia dni tygodnia)
│   ├── strength_routines.yaml             # Kanoniczne rutyny siłowe (FBW A/B) i docelowe serie/powtórzenia
│   └── evening_routine.yaml               # Katalog ćwiczeń rutyny wieczornej (krótkie nazwy i kategorie)
├── plans/
│   └── current_plan.yaml                  # Aktywny 4-tygodniowy plan treningowy edytowalny z GitHub Mobile (baseline w DB + blok override)
├── src/
│   └── coach/
│       ├── __init__.py                    # Wersja pakietu i publiczne metadane
│       ├── cli.py                         # Punkt wejścia CLI (Typer): `daily`, `plan`, `validate-plan`, `sync-plan`, `backfill`, `migrate`
│       ├── config.py                      # Walidowane ustawienia (`pydantic-settings`: DATABASE_URL, TOKEN_ENCRYPTION_KEY, TIMEZONE)
│       ├── logging_setup.py               # Strukturalne logowanie (JSON w CI, czytelny format lokalnie, maskowanie sekretów)
│       ├── exceptions.py                  # Hierarchia wyjątków domenowych i transportowych (w tym `PlanValidationError`)
│       ├── clients/
│       │   ├── __init__.py                # Eksport protokołów i klientów zewnętrznych
│       │   ├── protocols.py               # Interfejsy `Protocol` (GarminClientProtocol, LLMClientProtocol, NotifierProtocol)
│       │   ├── garmin.py                  # Klient Garmin Connect: tokeny z Postgres (tempdir 0o600), backoff, mapowanie Pydantic
│       │   ├── gemini.py                  # Klient Google Gemini: Structured Outputs, selektywny backoff, logowanie tokenów
│       │   └── telegram.py                # Klient Telegram (`httpx`): wysyłka HTML/caption, alerty błędów walidacji, odczyt `getUpdates`
│       ├── domain/
│       │   ├── __init__.py                # Eksport modeli domenowych
│       │   ├── telemetry.py               # Modele Pydantic: DailyBiometrics, ActivityRecord, ActivityLap, WeatherSnapshot
│       │   ├── strength.py                # Modele treningu siłowego i czysty parser eksportów z aplikacji Hevy
│       │   ├── plan.py                    # Modele 4-tygodniowego planu YAML, `DayOverride`, kalkulacja diffów i `content_hash`
│       │   ├── contracts.py               # Kontrakty wejścia/wyjścia dla Gemini (`DailyAuditContext/Output`, `MesocyclePlanContext/Output`)
│       │   ├── analytics.py               # Deterministyczny silnik metryk: work/rest lapy, Pa:HR drift, dryf GCT, ACWR, flagi ANS/biomech
│       │   └── compliance.py              # Porównanie `Plan vs. Wykonanie` oraz deterministyczny `input_fingerprint` (SHA-256)
│       ├── storage/
│       │   ├── __init__.py                # Eksport połączenia, repozytoriów i magazynu tokenów
│       │   ├── database.py                # Połączenie `psycopg` v3 (Neon cold-start retry, `sslmode=require`), advisory locks i runner migracji
│       │   ├── token_store.py             # Szyfrowany (`Fernet`) odczyt/zapis tokenów OAuth Garmin w tabeli `oauth_tokens`
│       │   ├── repositories.py            # Idempotentne `INSERT ... ON CONFLICT DO UPDATE`, atomowa ingestia Telegrama, agregacje SQL 7d/28d/42d
│       │   ├── plan_files.py              # Odczyt, walidacja i zapis `plans/current_plan.yaml` (z dokładnym raportowaniem błędów linii YAML)
│       │   └── migrations/
│       │       └── 001_initial.sql        # Początkowy schemat DDL PostgreSQL
│       ├── services/
│       │   ├── __init__.py                # Eksport serwisów aplikacyjnych
│       │   ├── ingestion.py               # Przyrostowa i idempotentna ingestia Garmin + atomowa ingestia Telegram/Hevy do PostgreSQL
│       │   ├── plan_sync.py               # Wykrywanie zmian w `plans/current_plan.yaml` vs baseline w Postgres i zapis `plan_revisions`
│       │   ├── daily_service.py           # Orkiestracja `daily`: lock -> walidacja planu (+alert TG) -> ingestia -> analytics -> Gemini -> DB -> TG
│       │   ├── plan_service.py            # Orkiestracja `plan`: agregacja SQL -> Gemini -> walidacja 28 dni -> zapis baseline w DB + YAML
│       │   └── backfill_service.py        # Jednorazowy, deterministyczny parser 93 historycznych `.md` (best-effort + `raw_markdown` + raport)
│       ├── prompts/
│       │   ├── renderer.py                # Silnik renderowania szablonów Jinja2 dla promptów (zero promptów w kodzie Pythona)
│       │   ├── daily_audit.j2             # Szablon promptu dla trybu `daily`
│       │   └── mesocycle_plan.j2          # Szablon promptu dla trybu `plan`
│       └── rendering/
│           ├── html_renderer.py           # Deterministyczny generator raportów i planów HTML (Jinja2 + zachowany Dark Mode CSS)
│           ├── telegram_formatter.py      # Podpis HTML (caption) i formatowanie alertów błędów bezpośrednio z modeli Pydantic
│           └── templates/
│               ├── daily_report.html.j2   # Szablon mobilnego raportu dziennego (Dark Mode)
│               └── mesocycle_plan.html.j2 # Szablon mobilnego podglądu 4-tygodniowego planu (Dark Mode)
└── tests/
    ├── conftest.py                        # Fixtures: połączenie testowe Postgres (rollbacks/truncate), fake Garmin/Gemini/Telegram
    ├── fixtures/                          # Zanonimizowane payloady testowe (lapy interwałowe, ciągłe, Hevy, błędny/poprawny YAML, stare .md)
    ├── unit/                              # Szybkie testy bez DB i sieci: analytics, compliance, hevy, plan_diff, token crypto, clients (mocked)
    └── integration/                       # Testy przeciwko prawdziwemu PostgreSQL (`services: postgres`): migracje, upserty, backfill, E2E
```

---

## 4. Data Models & Schemas

### 4.1. Schemat bazy danych PostgreSQL (`src/coach/storage/migrations/001_initial.sql`)

```sql
-- 0. Rejestr wersji migracji (zarządzany przez runner z pg_advisory_xact_lock)
CREATE TABLE IF NOT EXISTS schema_migrations (
    version          INTEGER PRIMARY KEY,
    name             TEXT NOT NULL,
    checksum_sha256  TEXT NOT NULL,
    applied_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 1. Szyfrowany magazyn tokenów OAuth (zastępuje zawodny actions/cache)
CREATE TABLE IF NOT EXISTS oauth_tokens (
    provider              TEXT PRIMARY KEY,              -- np. 'garmin'
    encrypted_payload     BYTEA NOT NULL,                -- Szyfrogram Fernet (klucz w TOKEN_ENCRYPTION_KEY)
    token_fingerprint     TEXT NOT NULL,                 -- SHA-256 odszyfrowanego JSON-a (detekcja zmian)
    bootstrap_source_hash TEXT,                          -- SHA-256 sekretu GARMIN_TOKENS_BASE64 (detekcja ręcznej rotacji)
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 2. Dzienne metryki fizjologiczne i regeneracyjne (1 rekord/dzień, idempotentny UPSERT)
CREATE TABLE IF NOT EXISTS daily_metrics (
    metric_date          DATE PRIMARY KEY,
    data_source          TEXT NOT NULL DEFAULT 'garmin_api', -- garmin_api | legacy_md (garmin_api ma priorytet)
    hrv_last_night_ms    DOUBLE PRECISION,
    hrv_weekly_avg_ms    DOUBLE PRECISION,
    hrv_baseline_low_ms  DOUBLE PRECISION,
    hrv_baseline_high_ms DOUBLE PRECISION,
    hrv_status           TEXT,
    rhr_bpm              INTEGER,
    rhr_7d_avg_bpm       INTEGER,
    sleep_score          INTEGER,
    sleep_total_sec      INTEGER,
    sleep_deep_sec       INTEGER,
    sleep_rem_sec        INTEGER,
    sleep_light_sec      INTEGER,
    sleep_avg_stress     DOUBLE PRECISION,
    bb_morning           INTEGER,
    bb_evening           INTEGER,
    bb_drain             INTEGER,
    steps                INTEGER,
    active_kcal          INTEGER,
    avg_stress           INTEGER,
    max_stress           INTEGER,
    synced_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 3. Aktywności z Garmin Connect (BIGINT wymagany dla 64-bitowych ID, np. 25100648024)
CREATE TABLE IF NOT EXISTS activities (
    garmin_activity_id   BIGINT PRIMARY KEY,
    activity_date        DATE NOT NULL,
    start_time_local     TIMESTAMP,                      -- Czas lokalny startu w strefie zawodnika
    sport_type           TEXT NOT NULL,                  -- run | strength | swim | cross | other
    garmin_type_key      TEXT NOT NULL,
    name                 TEXT NOT NULL,
    distance_m           DOUBLE PRECISION NOT NULL DEFAULT 0,
    duration_sec         DOUBLE PRECISION NOT NULL DEFAULT 0,
    avg_speed_mps        DOUBLE PRECISION,
    gap_speed_mps        DOUBLE PRECISION,
    avg_hr               INTEGER,
    max_hr               INTEGER,
    avg_cadence          DOUBLE PRECISION,
    max_cadence          DOUBLE PRECISION,
    avg_stride_len_m     DOUBLE PRECISION,
    avg_gct_ms           DOUBLE PRECISION,
    avg_vo_cm            DOUBLE PRECISION,
    avg_vr_pct           DOUBLE PRECISION,
    avg_power_w          INTEGER,
    elevation_gain_m     DOUBLE PRECISION,
    elevation_loss_m     DOUBLE PRECISION,
    aerobic_te           DOUBLE PRECISION,
    anaerobic_te         DOUBLE PRECISION,
    te_label             TEXT,
    training_load        DOUBLE PRECISION,
    vo2max               DOUBLE PRECISION,
    avg_swolf            INTEGER,
    pool_length_m        DOUBLE PRECISION,
    weather_temp_c       DOUBLE PRECISION,
    weather_feels_like_c DOUBLE PRECISION,
    weather_wind_kmh     DOUBLE PRECISION,
    weather_humidity_pct INTEGER,
    weather_condition    TEXT,
    synced_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_activities_date ON activities (activity_date DESC);

-- 4. Splity / okrążenia aktywności z klasyfikacją work/rest
CREATE TABLE IF NOT EXISTS activity_laps (
    garmin_activity_id   BIGINT NOT NULL REFERENCES activities (garmin_activity_id) ON DELETE CASCADE,
    lap_index            INTEGER NOT NULL,
    lap_kind             TEXT NOT NULL DEFAULT 'work',   -- work | rest | warmup | cooldown
    distance_m           DOUBLE PRECISION NOT NULL DEFAULT 0,
    duration_sec         DOUBLE PRECISION NOT NULL DEFAULT 0,
    avg_speed_mps        DOUBLE PRECISION,
    gap_speed_mps        DOUBLE PRECISION,
    avg_hr               INTEGER,
    max_hr               INTEGER,
    avg_cadence          DOUBLE PRECISION,
    stride_len_m         DOUBLE PRECISION,
    gct_ms               DOUBLE PRECISION,
    vo_cm                DOUBLE PRECISION,
    vr_pct               DOUBLE PRECISION,
    avg_power_w          INTEGER,
    elev_gain_m          DOUBLE PRECISION,
    elev_loss_m          DOUBLE PRECISION,
    PRIMARY KEY (garmin_activity_id, lap_index)
);

-- 5. Trwały bufor odebranych wiadomości Telegram (zapisywany atomowo z offsetem)
CREATE TABLE IF NOT EXISTS telegram_messages (
    message_id           BIGINT PRIMARY KEY,
    update_id            BIGINT NOT NULL UNIQUE,
    message_date         DATE NOT NULL,                  -- Data w strefie zawodnika (Europe/Warsaw)
    sent_at              TIMESTAMPTZ NOT NULL,
    message_kind         TEXT NOT NULL,                  -- hevy_workout | note
    raw_text             TEXT NOT NULL,
    ingested_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_telegram_messages_date ON telegram_messages (message_date DESC);

-- 6. Sesje siłowe (Hevy / Telegram / backfill) i historia obciążeń roboczych
CREATE TABLE IF NOT EXISTS strength_sessions (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_date         DATE NOT NULL,
    routine_key          TEXT NOT NULL,                  -- np. fbw_a, fbw_b
    muscle_groups        TEXT NOT NULL,                  -- np. GÓRA + DÓŁ
    source               TEXT NOT NULL DEFAULT 'telegram_hevy', -- telegram_hevy | legacy_md
    source_message_id    BIGINT NOT NULL DEFAULT 0,      -- ID wiadomości Telegram (0 dla backfill)
    total_tonnage_kg     DOUBLE PRECISION NOT NULL DEFAULT 0,
    total_sets           INTEGER NOT NULL DEFAULT 0,
    raw_text             TEXT,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (session_date, routine_key, source_message_id)
);

CREATE TABLE IF NOT EXISTS strength_sets (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    session_id           BIGINT NOT NULL REFERENCES strength_sessions (id) ON DELETE CASCADE,
    exercise_name        TEXT NOT NULL,
    canonical_name       TEXT,                           -- NULL dla ćwiczeń doraźnych spoza config/strength_routines.yaml
    set_number           INTEGER NOT NULL,
    weight_kg            DOUBLE PRECISION,               -- NULL dla masy ciała bez dociążenia
    is_bodyweight        BOOLEAN NOT NULL DEFAULT FALSE,
    reps                 INTEGER,
    duration_sec         INTEGER,
    UNIQUE (session_id, exercise_name, set_number)
);

CREATE INDEX IF NOT EXISTS idx_strength_sets_canonical ON strength_sets (canonical_name, session_id DESC);

-- 7. 4-tygodniowe mezocykle treningowe
CREATE TABLE IF NOT EXISTS mesocycles (
    id                   TEXT PRIMARY KEY,               -- np. 2026-12-21_4w
    start_date           DATE NOT NULL,
    end_date             DATE NOT NULL,
    goal_summary         TEXT NOT NULL,
    phase_sequence       JSONB NOT NULL,                 -- np. ["build","build","peak","deload"]
    status               TEXT NOT NULL DEFAULT 'active', -- active | completed | archived
    model_name           TEXT NOT NULL,
    rationale            TEXT NOT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 8. Zaplanowane dni mezocyklu (rozdzielenie niemodyfikowalnego baseline od wersji efektywnej)
CREATE TABLE IF NOT EXISTS planned_days (
    id                       BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    mesocycle_id             TEXT NOT NULL REFERENCES mesocycles (id) ON DELETE CASCADE,
    workout_date             DATE NOT NULL UNIQUE,
    week_number              INTEGER NOT NULL CHECK (week_number BETWEEN 1 AND 4),
    week_phase               TEXT NOT NULL,              -- base | build | peak | deload | taper | race
    -- Niemodyfikowalne pierwotne założenie wygenerowane przez `plan`
    baseline_type            TEXT NOT NULL,              -- run | strength | swim | cross | rest | double
    baseline_title           TEXT NOT NULL,
    baseline_target          TEXT NOT NULL,
    baseline_distance_km     DOUBLE PRECISION NOT NULL DEFAULT 0,
    baseline_intensity_zone  TEXT,
    baseline_payload         JSONB NOT NULL,
    -- Efektywny plan na dzień (równy baseline lub uwzględniający override użytkownika)
    effective_type           TEXT NOT NULL,
    effective_title          TEXT NOT NULL,
    effective_target         TEXT NOT NULL,
    effective_distance_km    DOUBLE PRECISION NOT NULL DEFAULT 0,
    effective_intensity_zone TEXT,
    effective_payload        JSONB NOT NULL,
    is_modified              BOOLEAN NOT NULL DEFAULT FALSE,
    latest_reason            TEXT,
    effective_hash           TEXT NOT NULL,
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 9. Niemodyfikowalny dziennik zmian planu (append-only, idempotentny po content_hash)
CREATE TABLE IF NOT EXISTS plan_revisions (
    id                     BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    planned_day_id         BIGINT NOT NULL REFERENCES planned_days (id) ON DELETE CASCADE,
    workout_date           DATE NOT NULL,
    revision_no            INTEGER NOT NULL,
    source                 TEXT NOT NULL,                -- yaml_override | yaml_direct_edit
    original_snapshot      JSONB NOT NULL,
    modified_snapshot      JSONB NOT NULL,
    diff_summary           TEXT NOT NULL,                -- np. "type: strength -> run; distance_km: 2.5 -> 6.7"
    reason                 TEXT,
    content_hash           TEXT NOT NULL,
    detected_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (planned_day_id, content_hash)
);

-- 10. Audyty dzienne i idempotentność wywołań LLM/Telegram
CREATE TABLE IF NOT EXISTS daily_audits (
    audit_date           DATE PRIMARY KEY,
    mesocycle_id         TEXT REFERENCES mesocycles (id) ON DELETE SET NULL,
    input_fingerprint    TEXT NOT NULL,                  -- SHA-256 kanonicznego wejścia (chroni przed duplikatami crona)
    model_name           TEXT NOT NULL,
    prompt_tokens        INTEGER,
    output_tokens        INTEGER,
    adherence_status     TEXT NOT NULL,                  -- on_plan | modified_justified | modified_unjustified | partial | missed | unplanned_rest
    override_justified   BOOLEAN,                        -- NULL gdy brak zmiany, TRUE/FALSE gdy była modyfikacja
    readiness_decision   TEXT NOT NULL,                  -- execute_plan | tactical_adjust | emergency_reduce
    tomorrow_directive   TEXT NOT NULL,
    user_note            TEXT,
    audit_payload        JSONB NOT NULL,                 -- Zwalidowany JSON DailyAuditOutput
    telegram_sent_at     TIMESTAMPTZ,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 11. Bezstratne archiwum historycznych raportów z `coach backfill` (93 pliki .md)
CREATE TABLE IF NOT EXISTS legacy_reports (
    report_date          DATE PRIMARY KEY,
    source_path          TEXT NOT NULL,
    day_type             TEXT,
    run_distance_km      DOUBLE PRECISION,
    run_sessions         INTEGER,
    had_strength         BOOLEAN NOT NULL DEFAULT FALSE,
    swim_distance_m      INTEGER,
    coach_decision       TEXT,
    parse_status         TEXT NOT NULL,                  -- complete | partial | failed
    parse_warnings       JSONB NOT NULL DEFAULT '[]'::jsonb,
    raw_markdown         TEXT NOT NULL,                  -- Surowa treść pliku zachowana bezstratnie
    imported_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 12. Stan synchronizacji (zastępuje input/telegram_state.json)
CREATE TABLE IF NOT EXISTS sync_state (
    key                  TEXT PRIMARY KEY,               -- np. 'telegram_offset', 'last_garmin_sync_date'
    value                JSONB NOT NULL,
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

---

### 4.2. Przykład pliku 4-tygodniowego planu (`plans/current_plan.yaml`)

Płaska, minimalna struktura przystosowana do szybkiej edycji w **GitHub Mobile**. Użytkownik **nie usuwa pól bazowych** — dopisuje jedynie blok `override:` (zmienione pola + `reason:`). Każdy `push` modyfikujący ten plik automatycznie uruchamia `validate_plan.yml`.

```yaml
# ==============================================================================
# AKTYWNY PLAN 4-TYGODNIOWY (EDYCJA W GITHUB MOBILE)
# Aby zmodyfikować trening w wybranym dniu, NIE usuwaj pól bazowych.
# Dopisz pod dniem blok `override:` (wystarczą zmienione pola + `reason`):
#
#   override:
#     type: rest          # run | strength | swim | cross | rest | double
#     title: "Nowy tytuł jednostki"
#     target: "Nowe założenie"
#     distance_km: 0.0
#     zone: Z1
#     reason: "Krótkie uzasadnienie dla trenera AI (np. brak czasu / ból łydki)"
# ==============================================================================

schema_version: 1
mesocycle_id: "2026-12-21_4w"
start_date: "2026-12-21"
end_date: "2027-01-17"
goal: "800m (2027-05-30) | Poboczny: 400m płotki (2027-05-23)"

weeks:
  - week: 1
    phase: build
    target_run_km: 34.0
    focus: "Powrót do objętości po deloadzie + próg LT2 i szybkość techniczna"
  - week: 2
    phase: build
    target_run_km: 37.5
    focus: "Progresja objętości +10%, wzmocnienie tolerancji mleczanu"
  - week: 3
    phase: peak
    target_run_km: 35.0
    focus: "Maksymalna jakość na prędkościach docelowych 800m/5K"
  - week: 4
    phase: deload
    target_run_km: 28.0
    focus: "Asymilacja (-20% objętości) z pełnym zachowaniem prędkości i ciężarów"

days:
  # --- TYDZIEŃ 1 (BUILD) ---
  - date: "2026-12-21"
    day: Poniedziałek
    week: 1
    phase: build
    type: run
    title: "Technika biegowa + rytmy"
    target: "2 km Z1 + skipy/płotki + 6x80m @ 3:30 (p. 90s marsz) + 3 km Z1"
    distance_km: 5.5
    zone: Z1/Z5

  - date: "2026-12-22"
    day: Wtorek
    week: 1
    phase: build
    type: rest
    title: "Dzień wolny / Regeneracja"
    target: "Sen >= 8h, 10 min mobilności bioder"
    distance_km: 0.0
    zone: REST

  - date: "2026-12-23"
    day: Środa
    week: 1
    phase: build
    type: run
    title: "Threshold Z4 (4x1.5 km)"
    target: "2 km Z1 + 4x1.5 km @ 4:15-4:20 (HR 171-178, p. 60s trucht) + 1.5 km Z1"
    distance_km: 9.5
    zone: Z4

  - date: "2026-12-24"
    day: Czwartek
    week: 1
    phase: build
    type: strength
    title: "Siłownia: FBW B (Neural Priming)"
    target: "FBW B bez wykroków (Trap Bar 3x5x70kg, Landmine 3x6x35kg, RIR 2-3) + 15 min Z1"
    distance_km: 2.0
    zone: Z1

  # === PRZYKŁAD EDYCJI Z TELEFONU (Przeniesienie piątkowego akcentu na sobotę) ===
  - date: "2026-12-25"
    day: Piątek
    week: 1
    phase: build
    type: run
    title: "VO2max (4x800 m)"
    target: "2 km Z1 + 4x800m @ 3:42-3:45 (p. 2:30 marsz/trucht) + 1.5 km Z1"
    distance_km: 6.7
    zone: Z5
    override:
      type: rest
      title: "Dzień wolny (przeniesienie VO2max na sobotę)"
      target: "Regeneracja pasywna, brak treningu"
      distance_km: 0.0
      zone: REST
      reason: "Wyjazd świąteczny i brak dostępu do stadionu — przekładam VO2max na sobotę"

  - date: "2026-12-26"
    day: Sobota
    week: 1
    phase: build
    type: strength
    title: "Siłownia: FBW A (Neural Priming)"
    target: "FBW A bez wykroków (RIR 2-3) + 15 min bieżnia Z1"
    distance_km: 2.3
    zone: Z1
    override:
      type: run
      title: "VO2max (4x800 m) — przeniesione z piątku"
      target: "2 km Z1 + 4x800m @ 3:42-3:45 (p. 2:30) + 1.5 km Z1"
      distance_km: 6.7
      zone: Z5
      reason: "Nadrabiam piątkowe VO2max po pełnym rest day; czuję wysoką świeżość, siłownię FBW A odpuszczam w tym tygodniu"

  - date: "2026-12-27"
    day: Niedziela
    week: 1
    phase: build
    type: run
    title: "Long Run ciągły Z2"
    target: "10.0 km ciągłego biegu Z2 @ 5:35-5:45 (HR 148-156, limit <70 min)"
    distance_km: 10.0
    zone: Z2

  # --- TYGODNIE 2–4 (2026-12-28 .. 2027-01-17) w identycznym, płaskim formacie ---
  # Łącznie dokładnie 28 wpisów walidowanych przez Pydantic (ciągłość dat bez luk).
```

---

### 4.3. Kontrakt wejścia/wyjścia dla Gemini (`src/coach/domain/contracts.py`)

```python
from __future__ import annotations

from datetime import date
from typing import Literal
from pydantic import BaseModel, Field, model_validator

# ==============================================================================
# TRYB 1: DAILY — WEJŚCIE (Minimalistyczny, deterministycznie policzony kontekst)
# ==============================================================================

class PlannedDaySummary(BaseModel):
    workout_date: date
    week_number: int
    week_phase: str
    workout_type: Literal["run", "strength", "swim", "cross", "rest", "double"]
    title: str
    target: str
    distance_km: float
    intensity_zone: str | None = None


class PlanOverrideContext(BaseModel):
    was_modified: bool = False
    original: PlannedDaySummary
    effective: PlannedDaySummary
    diff_summary: str | None = None
    user_reason: str | None = None


class RecoveryContext(BaseModel):
    hrv_ms: float | None = None
    hrv_baseline_range_ms: tuple[float, float] | None = None
    hrv_7d_delta_pct: float | None = None
    rhr_bpm: int | None = None
    rhr_delta_vs_7d_bpm: int | None = None
    sleep_score: int | None = None
    sleep_duration_min: int | None = None
    sleep_deep_min: int | None = None
    sleep_rem_min: int | None = None
    sleep_debt_7d_min: int | None = None
    bb_morning: int | None = None
    bb_evening: int | None = None
    bb_drain: int | None = None
    steps: int | None = None
    avg_stress: int | None = None
    ans_flags: list[str] = Field(default_factory=list)


class WorkRepSummary(BaseModel):
    rep_index: int
    distance_km: float
    duration_sec: float
    pace_str: str
    avg_hr: int | None = None
    max_hr: int | None = None
    cadence_spm: int | None = None
    gct_ms: float | None = None
    vr_pct: float | None = None


class ExecutedActivitySummary(BaseModel):
    sport_type: str
    name: str
    start_time: str | None = None
    distance_km: float
    duration_min: float
    avg_pace_str: str | None = None
    avg_hr: int | None = None
    max_hr: int | None = None
    pct_lthr: float | None = None
    aerobic_te: float | None = None
    anaerobic_te: float | None = None
    avg_cadence_work_spm: int | None = None
    avg_gct_work_ms: float | None = None
    avg_vr_work_pct: float | None = None
    cardiac_drift_pct: float | None = None
    gct_drift_pct: float | None = None
    weather_summary: str | None = None
    swolf: int | None = None
    work_reps: list[WorkRepSummary] = Field(default_factory=list)  # Tylko dla akcentów
    biomech_flags: list[str] = Field(default_factory=list)


class ComplianceSummary(BaseModel):
    distance_delta_km: float | None = None
    distance_compliance_pct: float | None = None
    intensity_mismatch: str | None = None
    workout_type_matched: bool


class RollingLoadContext(BaseModel):
    last_7d_run_km: float
    last_28d_weekly_avg_km: float
    acwr_ratio: float | None = None
    hard_sessions_last_72h: int
    strength_sessions_last_7d: int
    yesterday_summary: str


class DailyAuditContext(BaseModel):
    """Minimalistyczny payload JSON przekazywany do Gemini w trybie `daily`."""
    audit_date: date
    day_of_week: str
    is_week_end: bool
    athlete_goal: str
    lthr_bpm: int
    hr_zones: dict[str, str]
    pace_zones: dict[str, str]
    plan_today: PlanOverrideContext
    plan_tomorrow: PlannedDaySummary | None = None
    plan_day_after_type: str | None = None
    recovery: RecoveryContext
    executed_activities: list[ExecutedActivitySummary]
    strength_summary: str | None = None
    compliance: ComplianceSummary
    rolling_load: RollingLoadContext
    user_note: str | None = None
    evening_routine_options: list[str]


# ==============================================================================
# TRYB 1: DAILY — WYJŚCIE (Gemini Structured Output: response_schema)
# ==============================================================================

class OverrideEvaluation(BaseModel):
    is_justified: bool
    verdict: str = Field(..., max_length=300)
    impact_on_mesocycle: str = Field(..., max_length=300)


class CoachingIssue(BaseModel):
    category: Literal["decision", "pacing", "biomechanics", "recovery", "collision"]
    title: str
    diagnosis: str
    correction: str


class EveningProtocol(BaseModel):
    nutrition_and_hydration: str
    add_or_extend: list[str] = Field(default_factory=list, max_length=2)
    skip_or_shorten: list[str] = Field(default_factory=list, max_length=2)
    sleep_hygiene: str


class NextDayDecision(BaseModel):
    decision: Literal["execute_plan", "tactical_adjust", "emergency_reduce"]
    directive: str
    motor_or_tactical_cue: str
    physiological_rationale: str


class DailyAuditOutput(BaseModel):
    """Wymuszony kontrakt odpowiedzi Gemini w trybie `daily`."""
    workout_classification: str
    adherence_status: Literal[
        "on_plan", "modified_justified", "modified_unjustified",
        "partial", "missed", "unplanned_rest"
    ]
    override_evaluation: OverrideEvaluation | None = None
    strengths: list[str] = Field(default_factory=list, max_length=2)
    issues: list[CoachingIssue] = Field(default_factory=list, max_length=3)
    physiological_context: str
    summary_and_adaptation: str
    muscular_drain: str
    ans_balance: str
    evening_protocol: EveningProtocol
    next_day_decision: NextDayDecision


# ==============================================================================
# TRYB 2: PLAN (4-TYGODNIOWY MEZOCYKL) — WEJŚCIE I WYJŚCIE
# ==============================================================================

class WeeklyHistoryBlock(BaseModel):
    week_start: date
    run_km: float
    run_sessions: int
    strength_sessions: int
    swim_m: int
    avg_hrv_ms: float | None = None
    avg_rhr_bpm: float | None = None
    adherence_pct: float | None = None


class MesocyclePlanContext(BaseModel):
    """Kompaktowe wejście z PostgreSQL + YAML preferencji dla trybu `plan`."""
    start_date: date
    end_date: date
    athlete_goal: str
    lthr_bpm: int
    hr_zones: dict[str, str]
    pace_zones: dict[str, str]
    phase_sequence: list[Literal["base", "build", "peak", "deload", "taper", "race"]] = Field(
        ..., min_length=4, max_length=4
    )
    weekday_preferences: dict[str, str | None]
    history_6w: list[WeeklyHistoryBlock]
    recent_strength_baselines: dict[str, list[str]]
    recent_injury_or_user_notes: list[str] = Field(default_factory=list)


class PlannedWeekSummary(BaseModel):
    week: int = Field(..., ge=1, le=4)
    phase: Literal["base", "build", "peak", "deload", "taper", "race"]
    target_run_km: float = Field(..., ge=0)
    easy_pct: int = Field(..., ge=0, le=100)
    focus: str


class PlannedDayOutput(BaseModel):
    date: date
    week: int = Field(..., ge=1, le=4)
    phase: Literal["base", "build", "peak", "deload", "taper", "race"]
    type: Literal["run", "strength", "swim", "cross", "rest", "double"]
    title: str
    target: str
    distance_km: float = Field(..., ge=0)
    zone: str | None = None
    notes: str | None = None


class MesocyclePlanOutput(BaseModel):
    """Wymuszony kontrakt odpowiedzi Gemini dla 4-tygodniowego mezocyklu."""
    rationale: str
    weeks: list[PlannedWeekSummary] = Field(..., min_length=4, max_length=4)
    days: list[PlannedDayOutput] = Field(..., min_length=28, max_length=28)

    @model_validator(mode="after")
    def validate_28_consecutive_days(self) -> MesocyclePlanOutput:
        dates = [d.date for d in self.days]
        if len(set(dates)) != 28:
            raise ValueError("Plan musi zawierać 28 unikalnych dat.")
        for idx in range(1, len(dates)):
            if (dates[idx] - dates[idx - 1]).days != 1:
                raise ValueError("Daty w planie 4-tygodniowym muszą być ciągłe dzień po dniu.")
        return self
```

---

## 5. Phased Implementation Roadmap

Wdrożenie podzielono na **5 atomowych etapów (Milestones)**. Przez etapy 1–4 dotychczasowe skrypty produkcyjne (`coach_gemini.py`, `garmin_service.py`, `coach_prompts.py`, `send_telegram.py`) oraz zamrożone archiwum `trainings_history/` pozostają nienaruszone; przełączenie następuje w Milestone 5 po pełnej weryfikacji.

### Milestone 1: Fundacja pakietu, konfiguracja YAML, CLI i brama jakości CI
- **Zakres:**
  - Utworzenie `pyproject.toml` (`src/coach/` layout, skrypt `coach`, `psycopg[binary]`, `cryptography`, `pydantic-settings`, `typer`, `httpx`, `tenacity`, `jinja2`, `pyyaml`; dev: `pytest`, `pytest-cov`, `ruff`, `mypy`).
  - Utworzenie spójnych plików konfiguracyjnych w `config/` (`athlete_profile.yaml`, `training_preferences.yaml`, `strength_routines.yaml`, `evening_routine.yaml`) bez kasowania `input/`.
  - Implementacja `src/coach/config.py` (walidacja `DATABASE_URL`, `TOKEN_ENCRYPTION_KEY`, `TIMEZONE="Europe/Warsaw"`), `src/coach/logging_setup.py`, `src/coach/exceptions.py` (w tym `PlanValidationError`) oraz szkieletu `src/coach/cli.py` (`daily`, `plan`, `validate-plan`, `sync-plan`, `backfill`, `migrate`).
  - Dodanie `.github/workflows/ci.yml` (`ruff` + `mypy` + `pytest` z usługą `services: postgres` (`postgres:16-alpine`)) oraz lekkiego `.github/workflows/validate_plan.yml` (wyzwalanego zmianami w `plans/current_plan.yaml` i `config/*.yaml`).
- **Definition of Done:**
  - `pip install -e ".[dev]"` działa czysto, `coach --help` wypisuje wszystkie komendy.
  - Pliki `config/*.yaml` są walidowane przez Pydantic i pokryte testami jednostkowymi (poprawne i błędne przypadki).
- **Komenda weryfikacyjna:**
  ```bash
  ruff check src tests && mypy src tests && pytest tests/unit/test_config.py -v && coach --help
  ```

### Milestone 2: Warstwa PostgreSQL (Neon), migracje, szyfrowany `token_store` i `coach backfill`
- **Zakres:**
  - Implementacja `src/coach/storage/database.py`: bezpośrednie połączenie `psycopg` v3 (`sslmode=require`, `connect_timeout=15`), retry *exponential backoff* na cold start Neon (`OperationalError`), `pg_advisory_lock` dla serializacji uruchomień oraz deterministyczny runner migracji (`migrations/001_initial.sql` z weryfikacją sumy kontrolnej i `pg_advisory_xact_lock`).
  - Implementacja `src/coach/storage/token_store.py`: szyfrowany (`Fernet`) odczyt/zapis tokenów Garmin OAuth w `oauth_tokens` z obsługą rotacji `GARMIN_TOKENS_BASE64` (`bootstrap_source_hash`) i bezpiecznym fallbackiem przy błędzie klucza.
  - Implementacja `src/coach/storage/repositories.py`: idempotentne `INSERT ... ON CONFLICT DO UPDATE` dla wszystkich tabel (w tym atomowa transakcja zapisu `telegram_messages` + `strength_sessions` + `sync_state('telegram_offset')` oraz agregacje SQL dla okien 7d / 28d / 42d).
  - Implementacja `src/coach/services/backfill_service.py`: jednorazowa, idempotentna, deterministyczna (0 wywołań LLM) komenda `coach backfill` parsująca 93 historyczne pliki `trainings_history/**/*.md` w trybie *best-effort* — zapisuje pełne `raw_markdown` i `parse_warnings` do `legacy_reports`, zasila `daily_metrics` (`data_source='legacy_md'`) oraz `strength_sessions`, a na końcu wypisuje szczegółowy raport plików/pól z ostrzeżeniami.
- **Definition of Done:**
  - Testy integracyjne przeciwko `postgres:16-alpine` przechodzą w 100%: podwójna migracja, podwójny zapis (idempotentność), szyfrowanie/odszyfrowanie tokenów, agregacje 7d/28d/42d oraz `coach backfill` uruchomiony dwukrotnie na zestawie historycznych `.md`.
- **Komenda weryfikacyjna:**
  ```bash
  pytest tests/unit/test_token_store.py tests/integration/test_storage_postgres.py tests/integration/test_backfill.py -v && mypy src/coach/storage
  ```

### Milestone 3: Klienci zewnętrzni (Garmin, Gemini, Telegram) i parser Hevy z pełnym mockowaniem
- **Zakres:**
  - Definicja protokołów `src/coach/clients/protocols.py` oraz modeli `domain/telemetry.py`, `domain/strength.py`, `domain/contracts.py`.
  - Implementacja `clients/garmin.py`: pobieranie i zapis odświeżonych tokenów przez `token_store` (tymczasowy katalog `0o600`, brak `actions/cache`, brak niekontrolowanego fallbacku do SSO), `tenacity` backoff dla błędów przejściowych, twarda obsługa błędów zamiast cichych `None`, mapowanie na typy numeryczne (`BIGINT` `activity_id`, `SWOLF`, `training_load`).
  - Implementacja `clients/gemini.py`: natywne Structured Outputs (`response_schema`), selektywny backoff (wyłącznie 429/5xx/timeout, zero retry na 400/401/403), walidacja odpowiedzi Pydantic i logowanie zużycia tokenów.
  - Implementacja `clients/telegram.py` na `httpx` + `tenacity` (wysyłka HTML z rozróżnieniem HTTP 400 vs błąd sieci, metoda `send_alert()` do natychmiastowego zgłaszania błędów walidacji YAML, pobieranie `getUpdates` bez przedwczesnego potwierdzania offsetu) oraz wydzielony parser Hevy w `domain/strength.py`.
- **Definition of Done:**
  - 100% testów klientów działa w pełnej izolacji offline (`httpx.MockTransport` i fake SDK), weryfikując ścieżkę poprawną, retry dla błędów przejściowych oraz natychmiastowy wyjątek przy błędzie permanentnym.
- **Komenda weryfikacyjna:**
  ```bash
  pytest tests/unit/test_clients_garmin.py tests/unit/test_clients_gemini.py tests/unit/test_clients_telegram.py tests/unit/test_hevy.py -v --cov=src/coach/clients
  ```

### Milestone 4: Silnik Context Engineering (`analytics`/`compliance`) i wersjonowanie 4-tygodniowego planu
- **Zakres:**
  - Implementacja `domain/analytics.py`: klasyfikacja lapów `work`/`rest`, `Pa:HR` cardiac drift, dryf `GCT`/`VO`/`VR`, `%LTHR`, flagi biomechaniczne i ANS, `ACWR` (7d/28d) oraz kompresja lapów pod LLM.
  - Implementacja `domain/compliance.py`: deterministyczne porównanie `Plan vs. Wykonanie` i wyliczanie `input_fingerprint` (SHA-256).
  - Implementacja `storage/plan_files.py` i `services/plan_sync.py`: walidacja `plans/current_plan.yaml` (z czytelnym komunikatem numeru linii/pola przy błędzie YAML/Pydantic), automatyczne wykrywanie `override:` oraz edycji bezpośrednich względem baseline w PostgreSQL, idempotentny zapis `plan_revisions` z `reason`.
  - Szablony Jinja2: `prompts/daily_audit.j2` i `prompts/mesocycle_plan.j2`.
- **Definition of Done:**
  - Testy na zanonimizowanych danych z repozytorium (bieg ciągły `2026-10-30`, interwały na stadionie `2026-12-19` z zamianą dnia i `reason`, dzień podwójny `2026-10-28`) poprawnie separują przerwy, wyliczają flagi i mieszczą wejście poniżej 2 000 tokenów.
  - Błędny plik `plans/current_plan.yaml` zwraca czytelny `PlanValidationError` (gotowy do CI i alertu Telegram).
- **Komenda weryfikacyjna:**
  ```bash
  pytest tests/unit/test_analytics.py tests/unit/test_compliance.py tests/unit/test_plan_sync.py -v && mypy src/coach/domain
  ```

### Milestone 5: Serwisy `daily`/`plan`, renderer HTML/Telegram, testy E2E i przełączenie CI/CD
- **Zakres:**
  - Implementacja `services/ingestion.py`, `services/daily_service.py` (pełna idempotentność z `input_fingerprint`, obsługa `PlanValidationError` z wysyłką alertu na Telegram, brak operacji Git) oraz `services/plan_service.py` (generowanie 4-tygodniowego mezocyklu z historii SQL w Neon + `training_preferences.yaml`, zapis baseline do Postgres + zapis `plans/current_plan.yaml`).
  - Implementacja `rendering/html_renderer.py` (Jinja2 + zachowany Dark Mode CSS z `utils_html.py`) i `rendering/telegram_formatter.py` (zero regexów).
  - Testy integracyjne E2E przeciwko `services: postgres`:
    - dwukrotne uruchomienie `daily` tego samego dnia = 1 wywołanie Gemini, 1 wysyłka Telegram, 0 duplikatów w tabelach;
    - awaria Gemini po pobraniu wiadomości Hevy z Telegrama = wiadomość bezpieczna w DB, kolejne uruchomienie ją uwzględnia;
    - generowanie 28-dniowego planu -> symulacja edycji z telefonu -> `daily` ocenia `reason` -> uszkodzony YAML wysyła alert na Telegram.
  - Aktualizacja `.github/workflows/gemini_coach.yml`:
    - `concurrency: { group: gemini-coach-run, cancel-in-progress: false }`;
    - usunięcie `actions/cache`, usunięcie kroku `git commit`/`git push` z trybu `daily`, usunięcie martwego kroku Telegrama i commitowania plików `.html`;
    - dla trybu `plan` (raz na 4 tygodnie): otwarcie automatycznego Pull Requesta z nowym `plans/current_plan.yaml` (zero bezpośrednich pushy bota na `main`; na PR uruchamia się `validate_plan.yml`);
    - dodanie sekretów `DATABASE_URL` i `TOKEN_ENCRYPTION_KEY` (fail-fast przy braku).
  - Jednorazowe uruchomienie `coach backfill` przeciwko Neon, weryfikacja kompletności (liczba rekordów + próbka danych), a następnie w osobnym commicie porządkowym usunięcie przestarzałych skryptów głównych (`coach_gemini.py`, `coach_prompts.py`, `garmin_service.py`, `send_telegram.py`, `utils_html.py`, `requirements.txt`, `input/telegram_state.json`) oraz starych plików `trainings_history/`.
- **Definition of Done:**
  - Pokrycie `src/coach` >= 80%, `ruff`, `mypy` i testy integracyjne na `services: postgres` przechodzą w CI.
  - Pierwsze produkcyjne uruchomienie `daily` w GitHub Actions zapisuje stan wyłącznie do Neon (0 commitów do Gita), odświeża zaszyfrowany token w `oauth_tokens` i wysyła raport HTML na Telegram + Step Summary.
- **Komenda weryfikacyjna:**
  ```bash
  ruff check src tests && mypy src tests && pytest --cov=src/coach --cov-fail-under=80 && coach validate-plan && coach daily --dry-run
  ```

---

## 6. Zatwierdzone decyzje i zasady implementacji (KISS)

1. **`plans/current_plan.yaml`:** Tryb `plan` otwiera **automatyczny Pull Request** (zero bezpośrednich pushy bota na `main`); przed mergem uruchamia się CI z walidacją YAML/Pydantic (`validate_plan.yml`). Tryb `daily` nie dotyka Gita.
2. **Szyfrowanie tokenów Garmin OAuth:** Szyfrowanie aplikacyjne `Fernet` z osobnym sekretem `TOKEN_ENCRYPTION_KEY` (tryb **fail-fast** przy braku klucza).
3. **Telegram (`Hevy` + `NOTE`):** Oba typy wejść zostają zachowane w maksymalnie prostej, czytelnej postaci, z atomowym zapisem offsetu w PostgreSQL.
4. **Archiwum `trainings_history/`:** Pozostaje zamrożone do czasu uruchomienia i weryfikacji `coach backfill` w Neon (liczba rekordów + próbka danych), a następnie usuwane w osobnym commicie porządkowym.
5. **Zasada KISS (krytyczna):** Płaska struktura modułów, małe i jawne funkcje, brak zbędnych warstw abstrakcji/fabryk/głębokiego dziedziczenia, czysty SQL (`psycopg` v3), jawne type hints i zwięzłe komentarze wyłącznie tam, gdzie logika nie jest oczywista.
