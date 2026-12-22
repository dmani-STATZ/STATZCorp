# Confirmed interfaces (read from source before writing):
# - run_import() signature: run_import(in_file, bq_file, as_file, imported_by: str) -> dict
# - fetch_dibbs_archive_files() returns: dict with tmp_dir, in_path, bq_path, as_path,
#   in_file_name, bq_file_name, as_file_name (str paths / names).
# - ImportBatch: stores import_date (DateField); reconciliation treats any existing row
#   for a calendar date as "already imported."
# - Nightly flow: Loop A (IN/BQ/AS import, plain HTTP), 120s F5 cooldown,
#   then per-date: download ca zip → blob PDFs → parse inline → wait remainder of
#   120s cooldown before next zip.
import logging
import os
import shutil
import sys
import threading
import time
import zipfile
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

logger = logging.getLogger(__name__)

COOLDOWN_SECONDS = 120
PROGRESS_SECONDS = 30
# Short: when www.dibbs stays unreachable, dibbs2 is tried instead.
DISCOVERY_WAITS = (90,)
# Each failure has already used up its retries, so stop hammering a dead dibbs2.
MAX_CONSECUTIVE_CA_FAILURES = 2
MAX_CONSECUTIVE_IMPORT_FAILURES = 2
# When www.dibbs is down: how far back to look, and the pause between days so dibbs2
# doesn't reset the connection.
FALLBACK_IMPORT_DAYS = 14
FALLBACK_PAUSE_SECONDS = 30


class Command(BaseCommand):
    help = (
        "DIBBS auto-import: IN/BQ/AS daily import, set-aside PDF harvest "
        "from ca zip with inline parse. Use --date to run Loop A for one day only."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--date",
            type=str,
            metavar="YYYY-MM-DD",
            help=(
                "Process Loop A only for this date (must appear on DIBBS RFQDates with "
                "IN and BQ). PDF harvest still runs as usual. Skips Loop A if ImportBatch "
                "already exists unless you remove that batch."
            ),
        )

    def handle(self, *args, **options):
        # WebJob stdout is a pipe, so Python holds output back until its buffer
        # fills and the log looks frozen. Send every line as it is written.
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(line_buffering=True)

        from dibbs.services.dibbs_fetch import (
            DibbsFetchError,
            DibbsFileMissing,
            _make_www_session,
            _scrape_rfq_hrefs,
            call_with_retries,
            fetch_dibbs_archive_files,
            is_transient,
            recent_archive_hrefs,
        )
        from dibbs.models import ImportBatch, Solicitation
        from dibbs.services.importer import run_import, purge_expired_pdf_blobs

        only_date = None
        raw_date = options.get("date")
        if raw_date:
            try:
                only_date = date.fromisoformat(raw_date)
            except ValueError as e:
                raise CommandError(
                    f"Invalid --date {raw_date!r}; use YYYY-MM-DD."
                ) from e

        self.stdout.write(f"[{timezone.now().isoformat()}] auto_import_dibbs starting...")
        if only_date:
            self.stdout.write(
                self.style.NOTICE(f"--date mode: Loop A limited to {only_date}.")
            )

        self.stdout.write("Reading available dates from DIBBS...")
        failures = []

        def discover():
            www = _make_www_session()
            return www, _scrape_rfq_hrefs(www)

        try:
            try:
                session, available = call_with_retries(
                    discover,
                    label="RFQDates discovery",
                    waits=DISCOVERY_WAITS,
                    log=self.stdout.write,
                )
            except Exception as e:
                if not is_transient(e):
                    raise
                logger.warning("auto_import_dibbs: RFQDates unreachable: %s", e)
                self.stdout.write(
                    self.style.WARNING(
                        f"www.dibbs unreachable ({type(e).__name__}). Getting "
                        "missing days directly from dibbs2 instead."
                    )
                )
                session = None  # no www: skip the record-count checks
                available = recent_archive_hrefs(timezone.localdate())
        except Exception as e:
            logger.exception("auto_import_dibbs: RFQDates scrape failed")
            self._send_alert([("discovery", str(e))])
            self.stdout.write(self.style.ERROR(f"FAILED: could not scrape RFQDates: {e}"))
            return

        if session is not None:
            self.stdout.write(f"DIBBS has {len(available)} available date tags.")
        oldest_fallback = timezone.localdate() - timedelta(days=FALLBACK_IMPORT_DAYS)

        imported_dates = set(
            ImportBatch.objects.values_list("import_date", flat=True).distinct()
        )

        if only_date is not None:
            work_list = self._work_list_single_date(
                session,
                available,
                imported_dates,
                only_date,
                failures,
                ImportBatch,
            )
        else:
            work_list = []
            for tag, hrefs in available.items():
                if not hrefs.get("in") or not hrefs.get("bq"):
                    continue
                try:
                    d = datetime.strptime(tag, "%y%m%d").date()
                except ValueError:
                    continue
                if d in imported_dates:
                    continue
                if session is None:
                    if d >= oldest_fallback:
                        work_list.append((d, tag, hrefs))
                    continue

                self.stdout.write(f"  {d}: checking record count...")
                sol_count = self._sol_count(session, d, failures)
                if sol_count is None:
                    continue
                if sol_count == 0:
                    logger.warning(
                        "auto_import_dibbs: %s has 0 records on DIBBS — stamping empty "
                        "ImportBatch and skipping.",
                        d,
                    )
                    self.stdout.write(
                        self.style.WARNING(
                            f"  {d} (tag {tag}): 0 records on DIBBS — skipping download, "
                            "stamping ImportBatch."
                        )
                    )
                    ImportBatch.objects.create(
                        import_date=d,
                        in_file_name="",
                        bq_file_name="",
                        as_file_name="",
                        imported_at=timezone.now(),
                        solicitation_count=0,
                        imported_by="auto_import_dibbs:empty",
                    )
                    continue

                work_list.append((d, tag, hrefs))

            work_list.sort(key=lambda x: x[0])

        # Loop A — IN/BQ/AS import
        n_unchecked = len(failures)
        if work_list:
            self.stdout.write(
                f"Loop A: dates to import — {[str(d) for d, _, _ in work_list]}"
            )
        elif n_unchecked:
            self.stdout.write("Loop A: nothing to import (see failed dates above).")
        else:
            self.stdout.write("Loop A: all DIBBS dates already have an ImportBatch.")

        n_imported = 0
        not_posted = []
        consecutive_failures = 0
        for idx, (import_date, tag, hrefs) in enumerate(work_list):
            if consecutive_failures >= MAX_CONSECUTIVE_IMPORT_FAILURES:
                left = ", ".join(str(d) for d, _, _ in work_list[idx:])
                self.stdout.write(
                    self.style.ERROR(f"  Loop A: dibbs2 unreachable, not trying {left}.")
                )
                failures.append(("not tried", f"dibbs2 unreachable; still missing {left}"))
                break
            if session is None and idx:
                self._sleep_with_progress(FALLBACK_PAUSE_SECONDS, "  Pausing before next day")
            self.stdout.write(f"  Loop A — {import_date} (tag {tag})...")
            tmp_dir = None
            try:
                self.stdout.write(f"  {import_date}: downloading IN and BQ files...")
                result = call_with_retries(
                    lambda: fetch_dibbs_archive_files(
                        target_date=import_date, hrefs=hrefs
                    ),
                    label=f"{import_date} download",
                    log=self.stdout.write,
                )
                tmp_dir = result.get("tmp_dir")

                in_path = result["in_path"]
                bq_path = result["bq_path"]
                as_path = result["as_path"]

                self.stdout.write(f"  {import_date}: importing into the database...")
                with open(in_path, "rb") as inf, open(bq_path, "rb") as bf, open(
                    as_path, "rb"
                ) as af, self._heartbeat(f"  {import_date}: still importing"):
                    summary = run_import(inf, bf, af, imported_by="auto_import_dibbs")

                n_imported += 1
                consecutive_failures = 0
                sol_count = summary.get("solicitation_count", 0)
                self.stdout.write(
                    self.style.SUCCESS(
                        f"  {import_date}: imported — {sol_count} solicitations"
                    )
                )
            except DibbsFileMissing as e:
                consecutive_failures = 0
                if session is None:
                    # Weekend, holiday, or not posted yet. Not stamped, so it is
                    # looked for again next run.
                    self.stdout.write(f"  {import_date}: nothing posted on dibbs2.")
                    not_posted.append(import_date)
                else:
                    self.stdout.write(
                        self.style.ERROR(f"  {import_date}: FETCH FAILED — {e}")
                    )
                    failures.append((import_date, f"DibbsFetchError: {e}"))
            except DibbsFetchError as e:
                consecutive_failures = consecutive_failures + 1 if is_transient(e) else 0
                logger.error("auto_import_dibbs fetch failed for %s: %s", import_date, e)
                self.stdout.write(
                    self.style.ERROR(f"  {import_date}: FETCH FAILED — {e}")
                )
                failures.append((import_date, f"DibbsFetchError: {e}"))
            except Exception as e:
                consecutive_failures = consecutive_failures + 1 if is_transient(e) else 0
                logger.exception("auto_import_dibbs import failed for %s", import_date)
                self.stdout.write(
                    self.style.ERROR(f"  {import_date}: IMPORT FAILED — {e}")
                )
                failures.append((import_date, str(e)))
            finally:
                if tmp_dir:
                    shutil.rmtree(tmp_dir, ignore_errors=True)

        # A holiday is normal; several weekdays and no files at all is not.
        if not n_imported and sum(d.weekday() < 5 for d in not_posted) >= 3:
            failures.append(
                ("dibbs2", f"No files found for any of: {', '.join(map(str, not_posted))}")
            )

        # PDF blob retention
        blob_purged = purge_expired_pdf_blobs()
        self.stdout.write(
            self.style.SUCCESS(f"PDF retention: {blob_purged} expired blob(s) purged.")
        )

        # F5 ASM resets new dibbs2 sessions that arrive too soon after the last one.
        # Always wait 120s before starting CA zip downloads.
        self._sleep_with_progress(COOLDOWN_SECONDS, "Cooling down after Loop A before PDF harvest")

        # PDF harvest + inline parse — one ca zip at a time, parse between zips,
        # wait out remainder of cooldown before next zip.
        self.stdout.write("PDF harvest: fetching CA zips and parsing inline...")
        b_fetched, b_failed, n_parsed = self._harvest_and_parse(available)
        self.stdout.write(
            self.style.SUCCESS(
                f"PDF harvest complete — {b_fetched} fetched, {b_failed} failed, "
                f"{n_parsed} parsed."
            )
        )

        if failures:
            self._send_alert(failures)

        self.stdout.write(
            f"auto_import_dibbs complete: Loop A {n_imported}/{len(work_list) - len(not_posted)} date(s) imported, "
            f"{len(failures)} failed."
        )

    def _harvest_and_parse(self, available: dict) -> tuple[int, int, int]:
        """
        For each distinct import_date among pending set-aside solicitations:

          1. Download ca{tag}.zip (retries transient failures)
          2. Record timestamp immediately after zip is purged
          3. Extract matching PDFs and blob them to the DB
          4. Parse procurement history + packaging inline for those sols
          5. After parse, check elapsed time since step 2 — if less than
             COOLDOWN_SECONDS has passed, wait out the remainder with a
             progress bar. If parse took longer, go straight to the next zip.

        Returns (total_fetched, total_failed, total_parsed).
        """
        from dibbs.models import Solicitation
        from dibbs.services.dibbs_fetch import (
            DibbsFetchError,
            call_with_retries,
            fetch_ca_zip,
            is_transient,
        )
        from dibbs.services.dibbs_pdf import persist_pdf_procurement_extract

        pending_filter = {
            "pdf_blob__isnull": True,
            "pdf_fetch_attempts__lt": 5,
            "pdf_data_pulled__isnull": True,
        }

        pending_base = (
            Solicitation.objects.filter(**pending_filter)
            .exclude(small_business_set_aside="N")
            .exclude(return_by_date__lt=timezone.now().date())
        )

        if not pending_base.exists():
            self.stdout.write("PDF harvest: no set-aside PDFs pending — skipping.")
            return (0, 0, 0)

        n_pending = pending_base.count()
        n_distinct_dates = (
            pending_base.filter(import_date__isnull=False)
            .values("import_date")
            .distinct()
            .count()
        )
        n_null_date = pending_base.filter(import_date__isnull=True).count()
        if n_null_date:
            self.stdout.write(
                self.style.WARNING(
                    f"PDF harvest: {n_null_date} pending sol(s) have no import_date — "
                    "skipping CA zip matching for those rows."
                )
            )
        self.stdout.write(
            f"PDF harvest: {n_pending} set-aside sol(s) pending across "
            f"{n_distinct_dates} distinct import date(s)..."
        )

        import_dates = list(
            pending_base.filter(import_date__isnull=False)
            .values_list("import_date", flat=True)
            .distinct()
            .order_by("import_date")
        )

        total_fetched = 0
        total_failed = 0
        total_parsed = 0
        consecutive_failures = 0

        for idx, import_d in enumerate(import_dates):
            tag = import_d.strftime("%y%m%d")
            entry = available.get(tag) or {}
            ca_url = entry.get("ca")
            if not ca_url:
                self.stdout.write(
                    self.style.WARNING(
                        f"  {tag} ({import_d}): no CA link on RFQDates — skipping."
                    )
                )
                continue

            if consecutive_failures >= MAX_CONSECUTIVE_CA_FAILURES:
                self.stdout.write(
                    self.style.ERROR(
                        f"PDF harvest: stopping after {consecutive_failures} dates in a "
                        "row could not be downloaded. The rest will be tried next run."
                    )
                )
                break

            zip_path = None
            fetched = failed = parsed = 0
            fetched_sol_numbers: list[str] = []

            # ── Step 1: download zip, blob PDFs ──────────────────────────────
            try:
                zip_path = call_with_retries(
                    lambda: fetch_ca_zip(ca_url, tag, log=self.stdout.write),
                    label=f"ca{tag}.zip",
                    log=self.stdout.write,
                )
                consecutive_failures = 0
                self.stdout.write(
                    f"  {tag} ({import_d}): downloaded {zip_path.name}"
                )

                now = timezone.now()

                with zipfile.ZipFile(zip_path, "r") as zf:
                    zip_members: dict[str, str] = {}
                    for m in zf.namelist():
                        if m.upper().endswith(".PDF"):
                            stem = Path(m).stem.upper()
                            zip_members.setdefault(stem, m)

                    if not zip_members:
                        self.stdout.write(
                            self.style.WARNING(f"  {tag}: no .PDF members in zip.")
                        )

                    rows = list(
                        pending_base.filter(import_date=import_d).values_list(
                            "solicitation_number", "pdf_fetch_attempts"
                        )
                    )

                    for sol_number, attempts in rows:
                        sn = (sol_number or "").strip()
                        if not sn:
                            continue
                        stem_key = sn.upper()
                        member = zip_members.get(stem_key)

                        def bump_failed() -> None:
                            nonlocal failed
                            new_att = (attempts or 0) + 1
                            upd = {
                                "pdf_fetch_status": "FAILED",
                                "pdf_fetch_attempts": new_att,
                            }
                            if new_att >= 5:
                                upd["pdf_data_pulled"] = now
                            Solicitation.objects.filter(
                                solicitation_number=sol_number
                            ).update(**upd)
                            failed += 1

                        if member is None:
                            bump_failed()
                            continue

                        try:
                            pdf_bytes = zf.read(member)
                            if not pdf_bytes:
                                raise ValueError("empty PDF bytes")
                            Solicitation.objects.filter(
                                solicitation_number=sol_number
                            ).update(
                                pdf_blob=pdf_bytes,
                                pdf_fetched_at=now,
                                pdf_fetch_status="DONE",
                            )
                            fetched_sol_numbers.append(sn)
                            fetched += 1
                        except Exception as e:
                            logger.warning(
                                "PDF harvest: failed to extract %s from %s: %s",
                                stem_key, zip_path.name, e,
                            )
                            bump_failed()

            except DibbsFetchError as e:
                if is_transient(e):
                    consecutive_failures += 1
                logger.error("PDF harvest: CA zip fetch failed for %s: %s", tag, e)
                self.stdout.write(
                    self.style.ERROR(f"  {tag}: CA zip FAILED — {e}")
                )
                continue
            except Exception as e:
                if zip_path is None and is_transient(e):
                    consecutive_failures += 1
                logger.exception("PDF harvest: unexpected error for tag %s", tag)
                self.stdout.write(
                    self.style.ERROR(f"  {tag}: ERROR — {e}")
                )
                continue
            finally:
                if zip_path is not None:
                    shutil.rmtree(zip_path.parent, ignore_errors=True)
                    logger.info("PDF harvest: purged temp dir for %s", tag)

            # ── Step 2: record timestamp immediately after zip is purged ─────
            zip_done_at = time.monotonic()

            total_fetched += fetched
            total_failed += failed
            self.stdout.write(
                f"  {tag} ({import_d}): fetched {fetched}, failed {failed}"
            )

            # ── Step 3: parse inline for this date's sols ─────────────────────
            if fetched_sol_numbers:
                self.stdout.write(
                    f"  {tag}: parsing {len(fetched_sol_numbers)} PDF(s)..."
                )
                blob_qs = (
                    Solicitation.objects
                    .filter(
                        solicitation_number__in=fetched_sol_numbers,
                        pdf_blob__isnull=False,
                        pdf_data_pulled__isnull=True,
                    )
                    .values_list("solicitation_number", "pdf_blob")
                )
                for sol_number, blob in list(blob_qs):
                    if not blob:
                        continue
                    key = (sol_number or "").strip().upper()
                    try:
                        persist_pdf_procurement_extract(key, bytes(blob))
                        parsed += 1
                        self.stdout.write(f"    parsed: {key}")
                    except Exception as e:
                        logger.exception(
                            "PDF harvest: parse failed for %s: %s", key, e
                        )

                total_parsed += parsed
                self.stdout.write(
                    self.style.SUCCESS(f"  {tag}: parsed {parsed} sol(s).")
                )

            # ── Step 4: cooldown — wait remainder of 120s if more dates ahead ─
            is_last = idx == len(import_dates) - 1
            if not is_last:
                elapsed = time.monotonic() - zip_done_at
                remaining = COOLDOWN_SECONDS - elapsed
                if remaining > 0:
                    self._sleep_with_progress(
                        int(remaining),
                        "  Cooling down before next CA zip",
                    )
                else:
                    self.stdout.write(
                        f"  Parse took {elapsed:.0f}s — no cooldown needed."
                    )

        return (total_fetched, total_failed, total_parsed)

    @contextmanager
    def _heartbeat(self, label: str):
        """Log ``label`` and elapsed time every 30s while the block runs."""
        done = threading.Event()
        started = time.monotonic()

        def beat():
            while not done.wait(PROGRESS_SECONDS):
                self.stdout.write(f"{label} ({time.monotonic() - started:.0f}s)")

        thread = threading.Thread(target=beat, daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()

    def _sleep_with_progress(self, seconds: int, label: str = "Cooling down") -> None:
        """Progress bar in a terminal; a plain line every 30s in a WebJob log."""
        width = 40
        self.stdout.write(f"{label} ({seconds}s)")
        if not sys.stdout.isatty():
            while seconds > 0:
                delay = min(PROGRESS_SECONDS, seconds)
                time.sleep(delay)
                seconds -= delay
                if seconds:
                    self.stdout.write(f"  {seconds}s left")
            return
        for i in range(seconds + 1):
            filled = int(width * i / seconds)
            bar = "=" * filled + " " * (width - filled)
            sys.stdout.write(f"\r  [{bar}] {i}/{seconds}s")
            sys.stdout.flush()
            if i < seconds:
                time.sleep(1)
        sys.stdout.write("\n")
        sys.stdout.flush()

    def _sol_count(self, session, target_date, failures):
        """
        Record count for the date, or None (added to ``failures``) if DIBBS can't
        be read. Never treat unreadable as 0: that stamps the date as empty and it
        is never imported.
        """
        if session is None:
            # Found by probing dibbs2, which only lists days with a non-empty file.
            return 1

        from dibbs.services.dibbs_fetch import (
            _check_date_sol_count,
            _make_www_session,
            call_with_retries,
        )

        sessions = iter([session])

        def check():
            # First attempt reuses the discovery session; retries start clean.
            www = next(sessions, None) or _make_www_session()
            return _check_date_sol_count(www, target_date)

        try:
            return call_with_retries(
                check, label=f"{target_date} record count", log=self.stdout.write
            )
        except Exception as e:
            logger.exception("auto_import_dibbs: count check failed for %s", target_date)
            self.stdout.write(
                self.style.ERROR(f"  {target_date}: COUNT CHECK FAILED — {e}")
            )
            failures.append((target_date, f"Record count check failed: {e}"))
            return None

    def _work_list_single_date(
        self,
        session,
        available,
        imported_dates,
        only_date,
        failures,
        ImportBatch,
    ):
        tag = None
        hrefs = None
        for t, h in available.items():
            if not h.get("in") or not h.get("bq"):
                continue
            try:
                d = datetime.strptime(t, "%y%m%d").date()
            except ValueError:
                continue
            if d == only_date:
                tag, hrefs = t, h
                break

        if tag is None:
            raise CommandError(
                f"{only_date} is not available on DIBBS RFQDates (no day with IN and BQ links)."
            )

        if only_date in imported_dates:
            self.stdout.write(
                self.style.WARNING(
                    f"{only_date} already has an ImportBatch — skipping Loop A. "
                    "Delete that batch if you need to re-import."
                )
            )
            return []

        sol_count = self._sol_count(session, only_date, failures)
        if sol_count is None:
            return []
        if sol_count == 0:
            logger.warning(
                "auto_import_dibbs: %s has 0 records on DIBBS — stamping empty "
                "ImportBatch and skipping.",
                only_date,
            )
            self.stdout.write(
                self.style.WARNING(
                    f"  {only_date} (tag {tag}): 0 records on DIBBS — skipping download, "
                    "stamping ImportBatch."
                )
            )
            ImportBatch.objects.create(
                import_date=only_date,
                in_file_name="",
                bq_file_name="",
                as_file_name="",
                imported_at=timezone.now(),
                solicitation_count=0,
                imported_by="auto_import_dibbs:empty",
            )
            return []

        return [(only_date, tag, hrefs)]

    def _send_alert(self, failures):
        if not getattr(settings, "GRAPH_MAIL_ENABLED", False):
            self.stdout.write("Alert email skipped (GRAPH_MAIL_ENABLED is false).")
            self._print_failure_summary(failures)
            return

        alert_email = os.environ.get("AWARDS_ALERT_EMAIL", "").strip()
        sender = os.environ.get("GRAPH_MAIL_SENDER_RFQ", "").strip() or getattr(
            settings, "GRAPH_MAIL_SENDER_RFQ", ""
        )

        if not alert_email or not sender:
            self.stdout.write(
                "Alert email not configured (AWARDS_ALERT_EMAIL or GRAPH_MAIL_SENDER_RFQ missing) — skipping."
            )
            self._print_failure_summary(failures)
            return

        try:
            from mailer.services.graph_mail import send_mail_via_graph

            subject = (
                f"STATZ Auto Import Failed — {len(failures)} date(s) need attention"
            )
            body_lines = ["The following DIBBS import dates failed:\n"]
            for item in failures:
                d, err = item[0], item[1]
                body_lines.append(f"  {d}: {err}")
            body_lines.append("\nPlease review and manually import if necessary.")
            body = "\n".join(body_lines)

            ok = send_mail_via_graph(
                to_address=alert_email,
                subject=subject,
                body=body,
                reply_to=sender,
            )
            if ok:
                self.stdout.write(f"Alert email sent to {alert_email}.")
            else:
                self.stdout.write(
                    "Alert email not accepted by Graph (see server logs)."
                )
        except Exception as e:
            logger.exception("auto_import_dibbs: alert email failed")
            self.stdout.write(f"Failed to send alert email: {e}")

        self._print_failure_summary(failures)

    def _print_failure_summary(self, failures):
        self.stdout.write(self.style.WARNING("--- Failure summary ---"))
        for d, err in failures:
            self.stdout.write(f"  {d}: {err}")
