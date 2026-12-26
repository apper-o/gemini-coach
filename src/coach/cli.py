"""Punkt wejścia CLI (`coach`) oparty na Typer."""

from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
from typing import Annotated

import typer

from coach import __version__
from coach.clients.garmin import GarminClient
from coach.clients.gemini import GeminiClient
from coach.clients.telegram import TelegramClient
from coach.config import Settings, load_all_configs
from coach.domain.plan import load_and_validate_plan
from coach.exceptions import CoachError
from coach.logging_setup import configure_logging
from coach.services.backfill_service import run_backfill
from coach.services.daily_service import run_daily
from coach.services.plan_service import run_plan
from coach.services.plan_sync import sync_plan_file_to_db
from coach.storage.database import advisory_lock, open_connection, run_migrations
from coach.storage.repositories import CoachRepository
from coach.storage.token_store import PostgresTokenStore

app = typer.Typer(
    name="coach",
    help="Coach Gemini: autonomiczny asystent treningowy (synchronizuje Garmin, Gemini i Neon PostgreSQL).",
    no_args_is_help=True,
)


def _init_runtime() -> Settings:
    settings = Settings()
    configure_logging(level=settings.log_level)
    return settings


def _build_telegram(settings: Settings) -> TelegramClient | None:
    if settings.telegram_bot_token and settings.telegram_chat_id:
        return TelegramClient(
            bot_token=settings.telegram_bot_token,
            chat_id=settings.telegram_chat_id,
        )
    return None


def _build_gemini(settings: Settings) -> GeminiClient:
    return GeminiClient(
        api_key=settings.require_gemini_api_key(),
        default_model=settings.gemini_model,
        thinking_level=settings.gemini_thinking_level,
        max_attempts=settings.gemini_max_attempts,
        retry_max_wait_sec=settings.gemini_retry_max_wait_sec,
    )


def _append_step_summary(markdown_text: str) -> None:
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as fh:
            fh.write(markdown_text)


@app.command("version")
def version_cmd() -> None:
    """Wyświetla wersję pakietu."""
    typer.echo(f"coach {__version__}")


@app.command("validate-plan")
def validate_plan_cmd(
    plan_file: Annotated[
        Path | None,
        typer.Option("--plan-file", help="Ścieżka do pliku planu (domyślnie plans/current_plan.yaml)."),
    ] = None,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Katalog plików config/*.yaml."),
    ] = None,
    require_plan: Annotated[
        bool,
        typer.Option(
            "--require-plan/--allow-missing-plan",
            help="Wymagaj istnienia pliku planu (wyłącz, jeśli chcesz sprawdzić tylko config/).",
        ),
    ] = True,
) -> None:
    """Waliduje konfigurację YAML (`config/`) oraz aktywny 4-tygodniowy plan treningowy."""
    settings = _init_runtime()
    target_config_dir = config_dir or settings.config_dir
    target_plan_file = plan_file or settings.plan_file

    try:
        configs = load_all_configs(target_config_dir)
        typer.echo(
            f"OK: Konfiguracja w {target_config_dir}/ poprawna "
            f"(cel: {configs.athlete.primary_goal.target}, fazy: {configs.preferences.mesocycle_phases})."
        )

        if target_plan_file.exists():
            plan = load_and_validate_plan(target_plan_file)
            overrides = sum(1 for day in plan.days if day.override is not None)
            typer.echo(
                f"OK: Plan {target_plan_file} poprawny "
                f"({plan.mesocycle_id}, {plan.start_date}..{plan.end_date}, overrides: {overrides})."
            )
        elif require_plan:
            typer.echo(f"BŁĄD: Nie znaleziono pliku planu: {target_plan_file}", err=True)
            raise typer.Exit(code=1)
        else:
            typer.echo(f"INFO: Pominięto walidację planu (brak pliku {target_plan_file}).")
    except CoachError as exc:
        typer.echo(f"BŁĄD WALIDACJI:\n{exc}", err=True)
        raise typer.Exit(code=1) from exc


@app.command("migrate")
def migrate_cmd() -> None:
    """Uruchamia zaległe migracje SQL w PostgreSQL (Neon)."""
    settings = _init_runtime()
    try:
        db_url = settings.require_database_url()
        with open_connection(db_url) as conn:
            applied = run_migrations(conn)
        if applied:
            typer.echo(f"OK: Zaaplikowano migracje: {', '.join(applied)}")
        else:
            typer.echo("OK: Schemat bazy danych jest aktualny (brak nowych migracji).")
    except CoachError as exc:
        typer.echo(f"BŁĄD MIGRACJI: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@app.command("backfill")
def backfill_cmd(
    history_dir: Annotated[
        Path,
        typer.Option("--history-dir", help="Katalog archiwum trainings_history/."),
    ] = Path("trainings_history"),
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Katalog plików config/*.yaml."),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Parsuje pliki i wypisuje raport bez zapisu do bazy."),
    ] = False,
) -> None:
    """Jednorazowo, deterministycznie importuje historyczne raporty .md do PostgreSQL."""
    settings = _init_runtime()
    try:
        configs = load_all_configs(config_dir or settings.config_dir)
        if dry_run:
            summary = run_backfill(
                history_dir,
                repo=None,
                routines_cfg=configs.strength_routines,
                dry_run=True,
            )
        else:
            db_url = settings.require_database_url()
            with open_connection(db_url) as conn:
                run_migrations(conn)
                repo = CoachRepository(conn)
                summary = run_backfill(
                    history_dir,
                    repo=repo,
                    routines_cfg=configs.strength_routines,
                    dry_run=False,
                )

        mode_tag = "[DRY-RUN] " if dry_run else ""
        typer.echo(
            f"{mode_tag}Backfill zakończony: pliki={summary.total_files}, "
            f"complete={summary.complete_count}, partial={summary.partial_count}, "
            f"failed={summary.failed_count}, metryki={summary.metrics_imported}, "
            f"sesje_siłowe={summary.strength_imported}."
        )
        if summary.warnings_by_file:
            typer.echo(f"Pliki z ostrzeżeniami ({len(summary.warnings_by_file)}):")
            for filepath, warns in summary.warnings_by_file.items():
                typer.echo(f"  - {filepath}: {', '.join(warns)}")
    except CoachError as exc:
        typer.echo(f"BŁĄD BACKFILL: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@app.command("sync-plan")
def sync_plan_cmd(
    plan_file: Annotated[
        Path | None,
        typer.Option("--plan-file", help="Ścieżka do pliku plans/current_plan.yaml."),
    ] = None,
) -> None:
    """Waliduje plans/current_plan.yaml i zapisuje wykryte zmiany (rewizje) w PostgreSQL."""
    settings = _init_runtime()
    target_plan = plan_file or settings.plan_file
    try:
        db_url = settings.require_database_url()
        with open_connection(db_url) as conn:
            run_migrations(conn)
            repo = CoachRepository(conn)
            _, result = sync_plan_file_to_db(target_plan, repo)
        typer.echo(
            f"OK: Zsynchronizowano plan {result.mesocycle_id} "
            f"(dni={result.days_checked}, zmodyfikowanych={len(result.modified_dates)}, "
            f"nowych_rewizji={result.new_revisions_recorded})."
        )
    except CoachError as exc:
        typer.echo(f"BŁĄD SYNC-PLAN: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@app.command("daily")
def daily_cmd(
    target_date: Annotated[
        str | None,
        typer.Option("--date", help="Opcjonalna data audytu YYYY-MM-DD (domyślnie dziś wg TIMEZONE)."),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Nie zapisuje wyników audytu ani nie wysyła powiadomień."),
    ] = False,
    no_notify: Annotated[
        bool,
        typer.Option("--no-notify", help="Pomija wysyłkę raportu i alertów na Telegram."),
    ] = False,
    dump_prompt: Annotated[
        bool,
        typer.Option("--dump-prompt", help="Wypisuje wygenerowany prompt na stderr."),
    ] = False,
    force: Annotated[
        bool,
        typer.Option("--force", help="Wymusza ponowne wywołanie Gemini mimo zgodnego fingerprintu."),
    ] = False,
) -> None:
    """Codzienny audyt treningu i regeneracji oraz adaptacja na jutro."""
    settings = _init_runtime()
    telegram = _build_telegram(settings)
    try:
        tz = settings.tzinfo()
        audit_date = dt.date.fromisoformat(target_date) if target_date else settings.today_local()
        configs = load_all_configs(settings.config_dir)
        db_url = settings.require_database_url()
        fernet_key = settings.require_token_encryption_key()
        llm = _build_gemini(settings)

        with open_connection(db_url) as conn, advisory_lock(conn, "coach_daily_lock"):
            run_migrations(conn)
            repo = CoachRepository(conn, reconnect=lambda: open_connection(db_url))
            try:
                token_store = PostgresTokenStore(conn, fernet_key)
                garmin = GarminClient(
                    token_store=token_store,
                    bootstrap_tokens_b64=settings.garmin_tokens_base64,
                    email=settings.garmin_email,
                    password=settings.garmin_password,
                )

                result = run_daily(
                    audit_date=audit_date,
                    configs=configs,
                    plan_path=settings.plan_file,
                    repo=repo,
                    garmin=garmin,
                    llm=llm,
                    telegram=telegram,
                    tz=tz,
                    dry_run=dry_run,
                    no_notify=no_notify,
                    force=force,
                )
            finally:
                repo.close()

        if dump_prompt:
            typer.echo(result.prompt, err=True)

        _append_step_summary(result.step_summary_md)
        status = "POMINIĘTO (bez zmian)" if result.skipped_unchanged else "OK"
        typer.echo(
            f"{status}: Audyt {result.audit_date.isoformat()} — "
            f"{result.audit.workout_classification} | decyzja={result.audit.next_day_decision.decision} | "
            f"telegram={result.telegram_sent}"
        )
    except (CoachError, ValueError) as exc:
        typer.echo(f"BŁĄD DAILY: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        if telegram is not None:
            telegram.close()


@app.command("plan")
def plan_cmd(
    start_date: Annotated[
        str | None,
        typer.Option("--start-date", help="Data poniedziałku startu 4-tygodniowego planu YYYY-MM-DD."),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Generuje i waliduje plan bez zapisu do bazy/pliku."),
    ] = False,
    no_notify: Annotated[
        bool,
        typer.Option("--no-notify", help="Pomija wysyłkę planu na Telegram."),
    ] = False,
    dump_prompt: Annotated[
        bool,
        typer.Option("--dump-prompt", help="Wypisuje prompt planowania na stderr."),
    ] = False,
) -> None:
    """Generuje nowy 4-tygodniowy mezocykl treningowy (plans/current_plan.yaml + baseline w DB)."""
    settings = _init_runtime()
    telegram = _build_telegram(settings)
    try:
        ref_date = settings.today_local()
        parsed_start = dt.date.fromisoformat(start_date) if start_date else None
        configs = load_all_configs(settings.config_dir)
        db_url = settings.require_database_url()
        llm = _build_gemini(settings)

        with open_connection(db_url) as conn, advisory_lock(conn, "coach_plan_lock"):
            run_migrations(conn)
            repo = CoachRepository(conn, reconnect=lambda: open_connection(db_url))
            try:
                result = run_plan(
                    ref_date=ref_date,
                    start_date=parsed_start,
                    configs=configs,
                    plan_path=settings.plan_file,
                    repo=repo,
                    llm=llm,
                    telegram=telegram,
                    dry_run=dry_run,
                    no_notify=no_notify,
                )
            finally:
                repo.close()

        if dump_prompt:
            typer.echo(result.prompt, err=True)

        _append_step_summary(result.step_summary_md)
        typer.echo(
            f"OK: Wygenerowano 4-tygodniowy plan {result.mesocycle_id} "
            f"(plik={result.plan_path}, dry_run={dry_run}, telegram={result.telegram_sent})."
        )
    except (CoachError, ValueError) as exc:
        typer.echo(f"BŁĄD PLAN: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        if telegram is not None:
            telegram.close()
