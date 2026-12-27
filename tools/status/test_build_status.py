"""Tests for build_status.py with simulated data (no network, no real logs).

Run: python3 -m unittest discover -s tools/status -p "test_*.py"
"""
import datetime as dt
import json
import contextlib
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_status as bs  # noqa: E402

bs.BANNED = ("secret-word", "word-x")   # the real list lives in the private config, outside the repo
NOW = dt.datetime(2026, 11, 1, 9, 30, tzinfo=dt.timezone.utc)

# Simulated lines in the log format of the pipeline (names and categories are placeholders).
REAL = ('2026-11-01: 16 fuentes leídas, 120 avisos vigentes, CAT_A 27, CAT_B 87, nuevos 5; fallas: '
        'Fuente Ejemplo (HTTP 403 ({"error":"Public API disabled"})). Script (modo_x, modelo-x): 1 llamada(s), '
        'US$ 0,2100; pendientes 0; duración 4 min 50 s.')
NO_CALLS = ('2026-11-02: 16 fuentes leídas, 110 avisos vigentes , CAT_A 20, CAT_B 90, nuevos 0; fallas: ninguna. '
            'Script (real, modelo-x): 0 llamada(s), US$ 0; pendientes 0; duración 48 s.')
NO_COST = ('2026-11-02: 16 fuentes leídas, 110 avisos vigentes , CAT_A 20, CAT_B 90, nuevos 3; fallas: ninguna. '
           'Script (real, modelo-x): 2 llamada(s), costo FALTA; pendientes 0; duración 2 min 03 s.')
DRY = ('2026-11-03: 16 fuentes leídas, 99 avisos vigentes , CAT_A 1, CAT_B 98, nuevos 9; fallas: ninguna. '
       'Script (seco, modelo-x): 3 llamada(s), US$ 0,5000, SIMULADO; pendientes 0; duración 1 min 00 s.')
# The daily agent run: free text, no cost and no duration.
TASK = ('2026-11-01: 16 fuentes leídas, 32 avisos vigentes  (30 anteriores + 2 nuevos), CAT_A 11, CAT_B 21, '
        'nuevos 2; fallas: Fuente Ejemplo (HTTP 403).')
AGENT_OK = ('2026-11-02: 17 fuentes leídas, sin fallas; 200 avisos vigentes (190 del 1-nov − 2 salidos [Ejemplo] '
            '+ 12 nuevos), CAT_A 50, CAT_B 150; 7 descartes; nota interna. Foto en ~/carpeta/foto_2026-11-02/.')
AGENT_ONE_DOWN = ('2026-11-02: 16 fuentes leídas completas (Fuente Ejemplo, la 17.ª, falla), 90 avisos vigentes '
                  '(88 anteriores), CAT_A 20; fallas: Fuente Ejemplo (HTTP 403). Otra nota.')
AGENT_ADDENDUM = ('2026-11-03 (complemento): segunda pasada. Total del día: 17 fuentes leídas, sin fallas; '
                  'nuevos 3; 203 vigentes.')


def no_net():
    return True, 81, ""


def write(folder: Path, name: str, text: str) -> Path:
    p = folder / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def touch(p: Path, when: dt.datetime):
    ts = when.timestamp()
    os.utime(p, (ts, ts))


class ParseLine(unittest.TestCase):
    def test_real_line(self):
        r = bs.parse_radar_line(REAL)
        self.assertEqual(r, {"format": "script", "date": "2026-11-01", "sources": 16, "items": 120, "cost_usd": 0.21,
                             "duration_s": 290, "sources_failed": 1, "some_failed": True})

    def test_no_calls_costs_zero(self):
        r = bs.parse_radar_line(NO_CALLS)
        self.assertEqual((r["cost_usd"], r["duration_s"], r["sources_failed"]), (0.0, 48, 0))

    def test_missing_cost_is_none(self):
        self.assertIsNone(bs.parse_radar_line(NO_COST)["cost_usd"])

    def test_agent_line(self):
        r = bs.parse_radar_line(AGENT_OK)
        self.assertEqual(r, {"format": "agent", "date": "2026-11-02", "sources": 17, "items": 200, "cost_usd": None,
                             "duration_s": None, "sources_failed": 0, "some_failed": False})

    def test_agent_line_with_one_source_down(self):
        r = bs.parse_radar_line(AGENT_ONE_DOWN)
        self.assertEqual((r["sources"], r["items"], r["sources_failed"]), (17, 90, 1))

    def test_agent_failures_in_free_text_are_not_counted(self):
        r = bs.parse_radar_line(TASK)
        self.assertEqual((r["format"], r["items"], r["sources_failed"], r["some_failed"]), ("agent", 32, None, True))

    def test_agent_line_that_names_a_failure_is_never_clean(self):
        r = bs.parse_radar_line(TASK + " La otra fuente, sin fallas.")
        self.assertEqual((r["sources_failed"], r["some_failed"]), (None, True))

    def test_thousands_separator_is_not_cut(self):
        self.assertEqual(bs.parse_radar_line("2026-11-02: 17 fuentes leídas, 1.234 avisos vigentes")["items"], 1234)

    def test_other_counts_before_the_items_are_not_used(self):
        r = bs.parse_radar_line("2026-11-02: 17 fuentes leídas (una dio 3 avisos repetidos), 90 avisos vigentes; sin fallas")
        self.assertEqual(r["items"], 90)

    def test_dry_runs_and_other_lines_are_ignored(self):
        for line in (DRY, AGENT_ADDENDUM, "# Log", ""):
            self.assertIsNone(bs.parse_radar_line(line))


class PickLog(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_agent_lines_of_the_final_log_count(self):   # until 24-dec-2026 they were skipped and a dead log won
        final = write(self.tmp, "final/log.md", TASK + "\n" + AGENT_OK + "\n" + AGENT_ADDENDUM + "\n")
        shadow = write(self.tmp, "shadow/log.md", REAL + "\n")
        run, path = bs.last_radar_run([(final, "final"), (shadow, "shadow")])
        self.assertEqual((path, run["date"], run["items"]), (final, "2026-11-02", 200))

    def test_same_day_the_first_log_wins(self):
        final = write(self.tmp, "final/log.md", TASK + "\n")
        shadow = write(self.tmp, "shadow/log.md", REAL + "\n")
        self.assertEqual(bs.last_radar_run([(final, "final"), (shadow, "shadow")])[1], final)

    def test_a_date_in_the_future_is_a_typo(self):
        p = write(self.tmp, "log.md", TASK + "\n" + AGENT_OK.replace("2026-11-02", "2027-11-02") + "\n")
        self.assertEqual(bs.last_radar_run([(p, "x")], "2026-11-01")[0]["date"], "2026-11-01")

    def test_a_run_line_in_other_words_is_reported_and_skipped(self):
        odd = "2026-11-03: 17 fuentes, sin fallas; 210 avisos vigentes"
        p = write(self.tmp, "log.md", AGENT_OK + "\n  " + odd + "\n")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            run, _ = bs.last_radar_run([(p, "x")], "2026-11-03")
        self.assertEqual((run["date"], run["newer_unread"]), ("2026-11-02", True))
        self.assertIn("the line of 2026-11-03 was not understood", err.getvalue())
        self.assertNotIn("210", err.getvalue())          # the text of the line never goes to the error log

    def test_lines_that_are_not_runs_are_not_reported(self):
        p = write(self.tmp, "log.md", "\n".join(["# Log", AGENT_OK, AGENT_ADDENDUM, DRY, ""]))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            run, _ = bs.last_radar_run([(p, "x")])
        self.assertEqual((run["date"], run["newer_unread"], err.getvalue()), ("2026-11-02", False, ""))

    def test_empty_log(self):
        for text in ("", "# Log\n"):
            self.assertIsNone(bs.last_radar_run([(write(self.tmp, "log.md", text), "x")]))

    def test_newest_date_wins_and_dry_runs_are_skipped(self):
        final = write(self.tmp, "final/log.md", NO_CALLS + "\n")
        shadow = write(self.tmp, "shadow/log.md", REAL + "\n" + DRY + "\n")
        run, path = bs.last_radar_run([(final, "final"), (shadow, "shadow")])
        self.assertEqual((run["date"], path), ("2026-11-02", final))

    def test_missing_files(self):
        self.assertIsNone(bs.last_radar_run([(self.tmp / "nope.md", "x")]))


class RadarStatus(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_publishes_only_the_allowed_facts(self):
        p = write(self.tmp, "log.md", REAL + "\n")
        touch(p, dt.datetime(2026, 11, 1, 7, 45, 16, tzinfo=dt.timezone.utc))
        s = bs.radar_status([(p, "shadow")], NOW)
        self.assertTrue(s["ok"])
        self.assertEqual((s["items"], s["cost_usd"], s["duration_s"]), (120, 0.21, 290))
        self.assertEqual(s["last_run_utc"], "2026-11-01T07:45:16Z")
        self.assertEqual(s["title_en"], "Hiring-signal radar · 16 public sources")
        self.assertEqual(s["note"], "1 of 16 sources did not answer.")
        self.assertEqual(s["note_es"], "1 de 16 fuentes no respondió.")
        text = json.dumps(s, ensure_ascii=False)
        for word in ("Fuente Ejemplo", "CAT_A", "CAT_B", "avisos", "nuevos", "pendientes", "fallas", "modo_x",
                     "modelo-x", "403"):
            self.assertNotIn(word, text)
        self.assertEqual(bs.problems(s), [])

    def test_agent_run_is_ok_without_a_cost(self):
        p = write(self.tmp, "log.md", AGENT_OK + "\n")
        touch(p, dt.datetime(2026, 11, 2, 8, 6, 3, tzinfo=dt.timezone.utc))
        s = bs.radar_status([(p, "final")], dt.datetime(2026, 11, 2, 8, 30, tzinfo=dt.timezone.utc))
        self.assertTrue(s["ok"])
        self.assertEqual((s["items"], s["sources_total"], s["sources_failed"]), (200, 17, 0))
        self.assertEqual((s["cost_usd"], s["duration_s"]), (None, None))      # not logged: never published as 0
        self.assertEqual(s["last_run_utc"], "2026-11-02T08:06:03Z")
        self.assertEqual((s["schedule_en"], s["note"], s["note_es"]), ("Daily, 08:52 Berlin", "", ""))
        text = json.dumps(s, ensure_ascii=False)
        for word in ("Ejemplo", "CAT_A", "descartes", "nota interna", "carpeta", "avisos", "nuevos"):
            self.assertNotIn(word, text)
        self.assertEqual(bs.problems(s), [])

    def test_agent_run_with_uncounted_failures_says_so(self):
        p = write(self.tmp, "log.md", TASK + "\n")
        s = bs.radar_status([(p, "final")], NOW)
        self.assertTrue(s["ok"])
        self.assertEqual(s["note"], "Some sources did not answer.")
        self.assertEqual(s["note_es"], "Algunas fuentes no respondieron.")

    def test_agent_run_older_than_48_h_is_not_ok(self):
        p = write(self.tmp, "log.md", AGENT_OK + "\n")
        ran = dt.datetime(2026, 11, 2, 8, 6, tzinfo=dt.timezone.utc)
        touch(p, ran)
        self.assertTrue(bs.radar_status([(p, "final")], ran + dt.timedelta(hours=47))["ok"])
        s = bs.radar_status([(p, "final")], ran + dt.timedelta(hours=49))
        self.assertFalse(s["ok"])
        self.assertEqual(s["note"], "No run in the last 48 h.")

    def test_an_unreadable_newer_line_is_not_called_no_run(self):
        p = write(self.tmp, "log.md", AGENT_OK + "\n2026-11-05: 17 fuentes, sin fallas; 210 avisos vigentes\n")
        now = dt.datetime(2026, 11, 5, 9, 0, tzinfo=dt.timezone.utc)
        touch(p, now)
        with contextlib.redirect_stderr(io.StringIO()):
            s = bs.radar_status([(p, "final")], now)
        self.assertFalse(s["ok"])
        self.assertEqual((s["note"], s["note_es"]),
                         ("The latest log entry could not be read.", "No se pudo leer el último registro."))

    def test_a_run_that_read_nothing_is_not_ok(self):
        p = write(self.tmp, "log.md", "2026-11-01: 0 fuentes leídas, 0 avisos vigentes; fallas: todas.\n")
        self.assertFalse(bs.radar_status([(p, "final")], NOW)["ok"])

    def test_empty_log_is_no_data(self):
        s = bs.radar_status([(write(self.tmp, "log.md", ""), "final")], NOW)
        self.assertEqual((s["ok"], s["last_run_utc"], s["items"]), (False, None, None))

    def test_stale_run_is_not_ok(self):
        p = write(self.tmp, "log.md", REAL + "\n")
        touch(p, dt.datetime(2026, 11, 1, 7, 45, tzinfo=dt.timezone.utc))
        s = bs.radar_status([(p, "shadow")], NOW + dt.timedelta(days=4))
        self.assertFalse(s["ok"])
        self.assertIn("no run in the last 48 h", s["note"])
        self.assertIn("sin corridas en las últimas 48 h", s["note_es"])

    def test_missing_cost_is_not_ok(self):
        p = write(self.tmp, "log.md", NO_COST + "\n")
        s = bs.radar_status([(p, "shadow")], dt.datetime(2026, 11, 2, 12, tzinfo=dt.timezone.utc))
        self.assertFalse(s["ok"])
        self.assertIsNone(s["cost_usd"])

    def test_no_log_at_all(self):
        s = bs.radar_status([(self.tmp / "none.md", "x")], NOW)
        self.assertFalse(s["ok"])
        self.assertIsNone(s["last_run_utc"])


class Inputs(unittest.TestCase):
    GOOD = {"system": "kpi-report", "title_en": "Live KPI report", "title_es": "Reporte de KPIs en vivo",
            "last_run_utc": "2026-11-01T07:00:00Z", "ok": True, "items": 12, "items_label_en": "numbers checked",
            "items_label_es": "números verificados", "cost_usd": 0.01, "schedule_en": "Daily", "schedule_es": "Diario",
            "note": ""}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_valid_file_is_published_and_extra_fields_dropped(self):
        write(self.tmp, "kpi.json", json.dumps({**self.GOOD, "secret_path": "x"}))
        out = bs.input_statuses(self.tmp)
        self.assertEqual(out, [self.GOOD])

    def test_examples_and_broken_files_are_skipped(self):
        write(self.tmp, "_example.json", json.dumps(self.GOOD))
        write(self.tmp, "broken.json", "{not json")
        write(self.tmp, "list.json", "[1, 2]")
        self.assertEqual(bs.input_statuses(self.tmp), [])

    def test_contract_violations(self):
        cases = {
            "missing": {k: v for k, v in self.GOOD.items() if k != "ok"},
            "bool_items": {**self.GOOD, "items": True},
            "bad_date": {**self.GOOD, "last_run_utc": "yesterday"},
            "path": {**self.GOOD, "note": "read from /Users/someone/data.csv"},
            "email": {**self.GOOD, "note": "ask someone@example.com"},
            "banned": {**self.GOOD, "title_en": "Secret-word report"},
            "banned": {**self.GOOD, "note": "built at Word-X"},
            "reserved": {**self.GOOD, "system": "website"},
            "slug": {**self.GOOD, "system": "KPI Report!"},
            "long": {**self.GOOD, "note": "x" * 201},
        }
        for name, d in cases.items():
            with self.subTest(name):
                self.assertTrue(bs.check_input(d), name)

    def test_missing_folder(self):
        self.assertEqual(bs.input_statuses(self.tmp / "nope"), [])


class KpiCard(unittest.TestCase):
    """The KPI report writes "Weekly" in its file even when it has stopped. The note keeps the format of that program."""
    WEEKLY = {**Inputs.GOOD, "title_en": "AI KPI report, verified weekly", "title_es": "Reporte, verificado cada semana",
              "schedule_en": "Weekly, Mondays 07:30 Berlin", "schedule_es": "Semanal, lunes 07:30 Berlín"}
    FAILED = {**WEEKLY, "last_run_utc": "2026-11-30T06:32:36Z", "ok": False, "items": None, "cost_usd": None,
              "note": "2026-W48: run failed (AuthenticationError). 6 weekly runs, 3 blocked. Synthetic data."}
    LATER = dt.datetime(2026, 12, 28, 8, 30, tzinfo=dt.timezone.utc)

    @staticmethod
    def at(day, note, **more):
        return {**KpiCard.WEEKLY, "last_run_utc": day + "T06:32:00Z", "note": note + ". 7 weekly runs, 4 blocked. Synthetic data.", **more}

    def assert_stopped(self, card, en, es):
        self.assertEqual((card["schedule_en"], card["schedule_es"]),
                         (f"No new report since {en}", f"Sin reportes nuevos desde el {es}"))
        text = json.dumps(card, ensure_ascii=False).lower()
        for word in ("mondays", "lunes", "verified weekly", "cada semana", "paused", "en pausa"):
            self.assertNotIn(word, text)

    def test_a_failed_run_never_brings_weekly_back(self):
        c = bs.kpi_card(self.FAILED, self.LATER)
        self.assert_stopped(c, "16 Nov 2026", "16-nov-2026")
        self.assertEqual(c["note"], "The 30 Nov run failed: the AI provider rejected the access key. "
                                    "6 weekly runs completed, 3 of them blocked by the checks. Synthetic data.")
        self.assertEqual(c["note_es"], "La corrida del 30-nov falló: el proveedor de IA rechazó la clave de acceso. "
                                       "6 corridas semanales completas; los controles frenaron 3. Datos sintéticos.")
        self.assertEqual(c["last_run_utc"], self.FAILED["last_run_utc"])

    def test_the_text_is_the_same_kind_after_a_pause(self):
        paused = {**self.FAILED, "last_run_utc": "2026-11-23T06:31:32Z", "schedule_en": "Paused. It ran on Mondays",
                  "schedule_es": "En pausa. Corría los lunes", "note_es": "En pausa desde el 30-nov-2026.",
                  "note": "2026-W47: blocked by the number check. 6 weekly runs, 3 blocked. Paused since 30 Nov 2026. Synthetic data."}
        c = bs.kpi_card({**paused, "cost_usd": 0.0017}, self.LATER)
        self.assertIsNone(c["cost_usd"])
        self.assert_stopped(c, "16 Nov 2026", "16-nov-2026")
        self.assertTrue(c["note"].startswith("The 23 Nov run was blocked by the number check."))
        self.assertTrue(c["note_es"].startswith("El control de números frenó la corrida del 23-nov."))

    def test_a_blocked_run_is_not_a_report(self):   # the program writes ok = true for a blocked run too
        d = self.at("2026-12-28", "2026-W52: BLOCKED by the number check (WRONG_DIRECTION), 21 numbers checked")
        self.assert_stopped(bs.kpi_card(d, self.LATER), "16 Nov 2026", "16-nov-2026")

    def test_a_new_report_shows_the_card_of_the_program(self):
        d = self.at("2027-01-04", "2027-W53: RELEASED, 20 numbers checked")
        self.assertEqual(bs.kpi_card(d, dt.datetime(2027, 1, 4, 8, 30, tzinfo=dt.timezone.utc)), {**d, "last_report": "2027-01-04", "cost_usd": None})
        self.assert_stopped(bs.kpi_card(d, dt.datetime(2027, 1, 13, 8, 30, tzinfo=dt.timezone.utc)), "4 Jan 2027", "4-ene-2027")

    def test_the_last_report_is_remembered_from_the_published_data(self):
        tmp = Path(tempfile.mkdtemp())
        self.assertEqual(bs.previous_kpi_report(tmp / "none.json"), bs.KPI_LAST_REPORT)
        self.assertEqual(bs.previous_kpi_report(write(tmp, "old.json", "{}")), bs.KPI_LAST_REPORT)
        new = write(tmp, "new.json", json.dumps({"systems": [{"system": "kpi-report", "last_report": "2027-01-04"}]}))
        self.assertEqual(bs.previous_kpi_report(new), "2027-01-04")


class PrivateConfig(unittest.TestCase):
    def test_missing_config_means_no_logs_and_no_extra_words(self):
        self.assertEqual(bs.load_private(Path(tempfile.mkdtemp()) / "none.json"), ([], ()))

    def test_config_is_read(self):
        p = Path(tempfile.mkdtemp()) / "cfg.json"
        p.write_text(json.dumps({"pipeline_logs": ["/tmp/a.md"], "banned": ["Word"]}))
        logs, banned = bs.load_private(p)
        self.assertEqual((logs[0][0], banned), (Path("/tmp/a.md"), ("word",)))


class Health(unittest.TestCase):
    def test_failure_is_reported_not_raised(self):
        s = bs.searchedby_status(NOW, lambda: (False, None, "Health check did not answer (URLError)."))
        self.assertFalse(s["ok"])
        self.assertIsNone(s["latency_ms"])
        self.assertEqual(s["note_es"], "El chequeo de salud no respondió (URLError).")

    def test_unreachable_url_does_not_raise(self):
        ok, ms, note = bs.fetch_health("http://127.0.0.1:9/healthz", timeout=1)
        self.assertFalse(ok)
        self.assertTrue(note)


class Assemble(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        env = {**os.environ, "GIT_AUTHOR_DATE": "2026-10-31T10:00:00+01:00", "GIT_COMMITTER_DATE": "2026-10-31T10:00:00+01:00"}
        run = lambda *a: subprocess.run(["git", "-C", str(self.repo), *a], check=True, capture_output=True, env=env)
        run("init", "-q")
        run("config", "user.email", "test@invalid")
        run("config", "user.name", "test")
        write(self.repo, "index.html", "x")
        run("add", ".")
        run("commit", "-qm", "site")
        env2 = {**env, "GIT_AUTHOR_DATE": "2026-11-01T10:00:00+01:00", "GIT_COMMITTER_DATE": "2026-11-01T10:00:00+01:00"}
        for f in bs.DAILY_FILES:
            write(self.repo, f, "{}")
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True, env=env2)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "status"], check=True, env=env2, capture_output=True)

    def test_site_date_ignores_status_commits(self):
        self.assertEqual(bs.site_status(self.repo)["last_run_utc"], "2026-10-31T09:00:00Z")

    def test_full_build_is_clean_and_has_every_source(self):
        log = write(self.tmp, "log.md", REAL + "\n")
        inputs = self.tmp / "inputs"
        write(inputs, "kpi.json", json.dumps(Inputs.GOOD))
        data = bs.build(now=NOW, logs=[(log, "shadow")], inputs=inputs, repo=self.repo, fetch=no_net)
        self.assertEqual([s["system"] for s in data["systems"]], ["scoring-pipeline", "searchedby", "kpi-report", "website"])
        self.assertEqual(bs.validate(data), [])
        text = json.dumps(data, ensure_ascii=False)
        self.assertNotIn("/Users/", text)
        self.assertNotIn(str(self.tmp), text)

    def test_a_broken_source_does_not_stop_the_rest(self):
        def boom():
            raise RuntimeError("down")
        data = bs.build(now=NOW, logs=[], inputs=self.tmp / "none", repo=self.repo, fetch=boom)
        self.assertEqual([s["system"] for s in data["systems"]], ["scoring-pipeline", "website"])

    def test_main_writes_file(self):
        out = self.tmp / "out" / "status.json"
        bs.RADAR_LOGS = []
        rc = bs.main(["--out", str(out), "--inputs", str(self.tmp / "none"), "--offline"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.read_text())["schema"], 1)

    def test_stdout_writes_nothing(self):
        out = self.tmp / "status.json"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            bs.main(["--stdout", "--offline", "--out", str(out), "--inputs", str(self.tmp / "none")])
        self.assertEqual(json.loads(buf.getvalue())["schema"], 1)
        self.assertFalse(out.exists())


PAGE = """<!doctype html>
<html><head><title>T</title></head><body><main>
<p class="st-meta" id="st-meta" hidden></p>
<div class="container">
<div class="st-grid" id="st-grid" aria-live="polite">
  <p class="st-empty"><span>The status data could not be loaded.</span></p>
</div>
<p class="st-how">Sources: how it works.</p>
</div></main><script src="/x.js"></script></body></html>
"""
DATA = {"schema": 1, "generated_utc": "2026-12-24T08:30:00Z", "systems": [
    {"system": "scoring-pipeline", "title_en": "Radar", "title_es": "Radar ES", "kind_en": "Pipeline", "kind_es": "Proceso",
     "last_run_utc": "2026-12-24T08:06:03Z", "ok": True, "items": 1310, "items_label_en": "items", "items_label_es": "ítems",
     "cost_usd": 0.21, "duration_s": 125, "schedule_en": "Daily", "schedule_es": "Diario", "note": "", "note_es": ""},
    {"system": "searchedby", "title_en": "App", "title_es": "App ES", "last_run_utc": "2026-07-01T08:30:00Z", "ok": True,
     "items": None, "cost_usd": None, "latency_ms": 81, "link": "https://example.com/", "note": ""},
    {"system": "kpi-report", "title_en": "Report", "title_es": "Reporte", "last_run_utc": "2026-11-30", "ok": False,
     "cost_usd": 0, "note": "Run failed."},
    {"system": "website", "title_en": "Site", "title_es": "Sitio", "last_run_utc": None, "ok": False}]}


class Text(HTMLParser):
    """What a reader without JavaScript gets: the visible text, script excluded. Also checks that tags are balanced."""

    def __init__(self, page):
        super().__init__()
        self.words, self.open, self.balanced = [], [], True
        self.feed(page)
        self.text = " ".join(" ".join(self.words).split())
        self.balanced = self.balanced and not self.open

    def handle_starttag(self, tag, attrs):
        self.open.append(tag)

    def handle_endtag(self, tag):
        if not self.open or self.open.pop() != tag:
            self.balanced = False

    def handle_data(self, data):
        if "script" not in self.open:
            self.words.append(data)


class Pages(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def site(self, en=PAGE, es=PAGE):
        write(self.tmp, "status.html", en)
        write(self.tmp, "es/status.html", es)

    def read(self, rel):
        return (self.tmp / rel).read_text(encoding="utf-8")

    def test_all_cards_are_readable_without_javascript(self):
        self.site()
        self.assertEqual(bs.write_pages(DATA, self.tmp), ["status.html", "es/status.html"])
        en, es = Text(self.read("status.html")), Text(self.read("es/status.html"))
        self.assertTrue(en.balanced and es.balanced)
        for part in ("Data generated: 24 Dec 2026, 09:30 CET", "Radar Pipeline Running Last run 24 Dec 2026, 09:06 CET",
                     "Processed 1,310 items", "Cost US$ 0.2100", "Duration 2 min 05 s", "Schedule Daily",
                     "App Running Last run 1 Jul 2026, 10:30 CEST", "Response 81 ms", "Open: example.com",
                     "Report Check Last run 30 Nov 2026 Cost US$ 0", "Run failed.", "Site No data Last run —"):
            self.assertIn(part, en.text)
        for part in ("Datos generados: 24 dic 2026, 09:30 CET", "Radar ES Proceso Funcionando Última corrida 24 dic 2026",
                     "Procesado 1.310 ítems", "Costo US$ 0,2100", "Reporte Revisar", "Sitio Sin datos"):
            self.assertIn(part, es.text)
        for t in (en, es):
            self.assertNotIn("could not be loaded", t.text)
            self.assertIn("Sources: how it works.", t.text)

    def test_only_the_cards_and_the_date_change(self):
        out = bs.render_page(PAGE, DATA, "en")
        self.assertTrue(out.startswith(PAGE.split(' hidden')[0]))
        self.assertTrue(out.endswith(PAGE[PAGE.index('</div>\n<p class="st-how">'):]))

    def test_writing_twice_gives_the_same_page(self):
        once = bs.render_page(PAGE, DATA, "en")
        self.assertEqual(bs.render_page(once, DATA, "en"), once)

    def test_text_from_other_systems_is_escaped(self):
        s = {"title_en": '<script>x</script>', "last_run_utc": "2026-11-30", "ok": True, "note": '</div><b "q">',
             "link": 'javascript:alert(1)'}
        out = bs.render_page(PAGE, {"generated_utc": None, "systems": [s]}, "en")
        self.assertNotIn("<script>x", out)
        self.assertNotIn("<b ", out)
        self.assertNotIn("javascript:", out)
        self.assertTrue(Text(out).balanced)

    def test_a_page_without_the_grid_is_left_alone(self):
        self.site(en="<p>other</p>")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(bs.write_pages(DATA, self.tmp), ["es/status.html"])
        self.assertEqual(self.read("status.html"), "<p>other</p>")
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["es", "status.html"])

    def test_no_systems_keeps_the_page(self):
        self.site()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(bs.write_pages({**DATA, "systems": []}, self.tmp), [])
        self.assertEqual(self.read("status.html"), PAGE)

    def test_private_data_never_reaches_the_pages(self):
        self.site()
        for note in ("read from /Users/someone/x", "ask someone@example.com", "a secret-word"):
            bad = {**DATA, "systems": [{**DATA["systems"][0], "note": note}]}
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(bs.write_pages(bad, self.tmp), [])
        self.assertEqual(self.read("status.html"), PAGE)

    def test_pages_only_uses_the_existing_json(self):
        self.site()
        j = write(self.tmp, "status.json", json.dumps(DATA))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(bs.main(["--pages-only", "--out", str(j), "--site", str(self.tmp)]), 0)
        self.assertIn("24 Dec 2026, 09:06 CET", self.read("status.html"))
        self.assertEqual(json.loads(j.read_text()), DATA)

    def test_words_match_the_javascript(self):
        js = (bs.ROOT / "assets/js/status.js").read_text(encoding="utf-8")
        blocks = dict(zip(("es", "en"), re.findall(r"[?:] \{ (ok: .*?)\}", js, re.S)))
        for lang, block in blocks.items():
            words = dict(re.findall(r"(\w+): '([^']*)'", block))
            self.assertEqual({k: words.get(k) for k in bs.LABELS[lang]}, bs.LABELS[lang])
        self.assertEqual(len(blocks), 2)

    def test_the_real_pages_can_be_filled(self):
        for lang, rel in bs.PAGES.items():
            out = bs.render_page((bs.ROOT / rel).read_text(encoding="utf-8"), DATA, lang)
            self.assertEqual(out.count('<article class="st-card">'), 4)
            self.assertNotIn('id="st-meta" hidden', out)


@unittest.skipUnless(shutil.which("zsh"), "publish_status.sh runs on zsh")
class Publish(unittest.TestCase):
    """publish_status.sh against a local repository: no network, and nothing leaves the temporary folder."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.repo, self.bare = self.tmp / "site", self.tmp / "origin.git"
        self.log = write(self.tmp, "log.md", TASK + "\n")
        cfg = write(self.tmp, "private.json", json.dumps({"pipeline_logs": [str(self.log)], "banned": []}))
        self.env = {**os.environ, "STATUS_PRIVATE": str(cfg), "STATUS_INPUTS": str(self.tmp / "none")}
        here = Path(__file__).resolve().parent
        code = (here / "build_status.py").read_text(encoding="utf-8")
        self.assertIn(bs.HEALTH_URL, code)
        write(self.repo, "tools/status/build_status.py", code.replace(bs.HEALTH_URL, "http://127.0.0.1:9/healthz"))
        write(self.repo, "tools/status/publish_status.sh", (here / "publish_status.sh").read_text(encoding="utf-8"))
        write(self.repo, ".gitignore", "__pycache__/\n")
        write(self.repo, "assets/data/status.json", "{}\n")
        for rel in bs.PAGES.values():
            write(self.repo, rel, PAGE)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.bare)], check=True)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@invalid")
        self.git("config", "user.name", "test")
        self.git("add", ".")
        self.git("commit", "-qm", "site")
        self.git("remote", "add", "origin", str(self.bare))
        self.git("push", "-q", "origin", "main")

    def git(self, *a):
        return subprocess.run(["git", "-C", str(self.repo), *a], check=True, capture_output=True, text=True).stdout

    def publish(self, **env):
        return subprocess.run(["zsh", str(self.repo / "tools/status/publish_status.sh")], env={**self.env, **env},
                              capture_output=True, text=True, timeout=60)

    def published(self):
        """Files in the last commit of origin."""
        r = subprocess.run(["git", "-C", str(self.bare), "show", "--format=", "--name-only", "main"],
                           check=True, capture_output=True, text=True)
        return sorted(r.stdout.split())

    def hook(self, name, text):
        h = write(self.repo, f".git/hooks/{name}", "#!/bin/sh\n" + text + "\n")
        h.chmod(0o755)
        return h

    def assert_all_published(self):
        r = self.publish()
        self.assertIn("published", r.stdout.splitlines(), r.stderr)
        self.assertEqual(self.published(), sorted(bs.DAILY_FILES))
        self.assertEqual(self.git("status", "--porcelain"), "")

    def leave_cards_behind(self):
        """A run that fails and cannot clean up either: its three files stay changed in the folder."""
        lock = write(self.repo, ".git/index.lock", "")
        self.assertNotEqual(self.publish().returncode, 0)
        lock.unlink()
        self.assertEqual(self.git("diff", "--name-only").split(), sorted(bs.DAILY_FILES))

    def push_from_another_copy(self, files):
        """What a web release does: those files change in another clone and reach origin before the next daily run."""
        other = self.tmp / "other"
        self.git("clone", "-q", str(self.bare), str(other))
        for rel, text in files.items():
            write(other, rel, text)
        self.git("-C", str(other), "-c", "user.email=test@invalid", "-c", "user.name=test", "commit", "-qam", "release")
        self.git("-C", str(other), "push", "-q", "origin", "main")

    def test_normal_run(self):
        self.assert_all_published()

    def test_recovers_after_a_failed_commit(self):
        h = self.hook("pre-commit", "exit 1")
        self.assertNotEqual(self.publish().returncode, 0)
        self.assertEqual(self.git("status", "--porcelain"), "")
        h.unlink()
        self.assert_all_published()

    def test_recovers_after_a_failed_push(self):
        h = self.hook("pre-push", "exit 1")
        self.assertNotEqual(self.publish().returncode, 0)
        self.assertEqual(self.git("status", "--porcelain"), "")
        h.unlink()
        self.log.write_text(AGENT_OK + "\n", encoding="utf-8")          # the next day: with new data
        r = self.publish()
        self.assertIn("published", r.stdout.splitlines(), r.stderr)
        self.assertEqual(self.git("rev-parse", "main"), self.git("rev-parse", "origin/main"))

    def test_recovers_after_being_stopped(self):
        fake = write(self.tmp, "bin/python3", f'#!/bin/sh\n"{sys.executable}" "$@"\nkill -TERM $PPID\n')
        fake.chmod(0o755)
        r = self.publish(PATH=f"{fake.parent}:{os.environ['PATH']}")
        self.assertEqual(r.returncode, 143, r.stderr)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assert_all_published()

    def test_recovers_when_git_was_locked(self):
        lock = write(self.repo, ".git/index.lock", "")
        self.assertNotEqual(self.publish().returncode, 0)
        self.assertNotEqual(self.git("status", "--porcelain"), "")       # git could not clean up either
        lock.unlink()
        self.assert_all_published()

    def test_recovers_when_the_pages_also_changed_in_another_copy(self):
        self.leave_cards_behind()
        self.push_from_another_copy({rel: PAGE.replace("how it works", "new text") for rel in bs.PAGES.values()})
        self.assert_all_published()
        for rel in bs.PAGES.values():
            page = (self.repo / rel).read_text(encoding="utf-8")
            self.assertIn("new text", page)                              # the change made outside is kept
            self.assertIn('<article class="st-card">', page)

    def test_recovers_when_the_data_also_changed_in_another_copy(self):
        self.leave_cards_behind()
        self.push_from_another_copy({"assets/data/status.json": '{"from": "another copy"}\n'})
        self.assert_all_published()

    def test_a_page_edited_by_hand_stays_and_only_the_data_goes_out(self):
        page = self.repo / "status.html"
        edited = page.read_text(encoding="utf-8").replace("how it works", "half-made text")
        page.write_text(edited, encoding="utf-8")
        h = self.hook("pre-commit", "exit 1")
        self.assertNotEqual(self.publish().returncode, 0)                # a failure must not take the edit away
        self.assertEqual(page.read_text(encoding="utf-8"), edited)
        h.unlink()
        self.assertIn("local edits", self.publish().stdout)
        self.assertEqual(self.published(), ["assets/data/status.json"])
        self.assertEqual(page.read_text(encoding="utf-8"), edited)


if __name__ == "__main__":
    unittest.main()
