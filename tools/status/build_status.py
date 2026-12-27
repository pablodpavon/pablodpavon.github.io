"""Build assets/data/status.json, the data behind /status (Systems status), and write the same cards into the pages.

Runs on Pablo's Mac (launchd, daily 09:30 Berlin), never on GitHub Actions: two of the sources are local files.
Stdlib only. Every source is independent: if one fails, the others are still published and the script exits 0.

Sources
(a) Scheduled LLM scoring pipeline: the last run found in the logs listed in the private config (outside this
    repository). Two line formats are read: the daily agent run (sources, items and failures) and the API script
    (the same plus "Script (...)", with cost and duration). Only the number of public sources, the items in scope,
    the cost, the duration and the date are published. Nothing else from that line leaves this machine.
(b) SearchedBy: one public GET to https://searchedby.com/healthz (only "ok" and the response time are published).
(c) Web/status_inputs/*.json written by other systems (contract in Web/status_inputs/README.md).
    Files whose name starts with "_" are examples and are ignored. The card of the weekly KPI report says "no new
    report since <date>" when its last released report is more than 8 days old, whatever its file says (kpi_card).
(d) The date of the last commit of this site, ignoring the files this script publishes every day.

Pages: with --pages the cards are also written, as plain HTML, inside #st-grid of status.html and es/status.html, so
the page can be read without JavaScript. assets/js/status.js then replaces them with the same data plus "x h ago".
tools/build_site.py rewrites both pages without the cards: run --pages-only after it.

The published JSON never carries local paths, e-mail addresses, banned words or the raw log text; validate() enforces it.

Run:   python3 tools/status/build_status.py                 (writes assets/data/status.json)
       python3 tools/status/build_status.py --pages         (the same, plus the cards in the two pages)
       python3 tools/status/build_status.py --pages-only    (cards from the status.json already there; no network)
       python3 tools/status/build_status.py --pages-edited  (exit 3 if the pages have hand-made changes; writes nothing)
       python3 tools/status/build_status.py --stdout        (print the JSON, write nothing)
Tests: python3 -m unittest discover -s tools/status -p "test_*.py"
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "assets" / "data" / "status.json"
PAGES = {"en": "status.html", "es": "es/status.html"}          # relative to the site root
DAILY_FILES = ("assets/data/status.json", *PAGES.values())     # what publish_status.sh commits every day
BERLIN = ZoneInfo("Europe/Berlin")
# Both locations come from the environment (set in the launchd job), so the public code holds no local paths.
INPUTS = Path(os.environ["STATUS_INPUTS"]) if os.environ.get("STATUS_INPUTS") else None
# Local settings that must not be public (log locations, the list of words that may never be published) live
# outside the repository: {"pipeline_logs": ["/abs/path/log.md", ...], "banned": ["word", ...]}.
PRIVATE_CONFIG = Path(os.environ["STATUS_PRIVATE"]) if os.environ.get("STATUS_PRIVATE") else None
HEALTH_URL = "https://searchedby.com/healthz"
STALE_HOURS = 48
SCHEMA = 1


def load_private(path: Path | None = PRIVATE_CONFIG) -> tuple[list, tuple]:
    if path is None:
        return [], ()
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], ()
    logs = [(Path(p).expanduser(), f"log {i + 1}") for i, p in enumerate(cfg.get("pipeline_logs", []))]
    return logs, tuple(str(w).lower() for w in cfg.get("banned", []))


# Pipeline logs in priority order (on a date tie the first wins) and banned words, checked case-insensitively
# over every published string.
RADAR_LOGS, BANNED = load_private()
PATH_RE = re.compile(r"(/Users/|/home/|~/|[A-Za-z]:\\\\|\.env\b)")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")

CONTRACT = {  # field: (type(s), required)
    "system": (str, True), "title_en": (str, True), "title_es": (str, True), "last_run_utc": (str, True),
    "ok": (bool, True), "items": ((int, float, type(None)), False), "items_label_en": (str, False),
    "items_label_es": (str, False), "cost_usd": ((int, float, type(None)), False),
    "schedule_en": (str, False), "schedule_es": (str, False), "note": (str, False), "note_es": (str, False),
}
RESERVED = {"scoring-pipeline", "searchedby", "website"}


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(s: str) -> dt.datetime | None:
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            return dt.datetime.fromisoformat(s).replace(tzinfo=dt.timezone.utc)
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except (ValueError, AttributeError):
        return None


def warn(msg: str) -> None:
    print("status:", msg, file=sys.stderr)


def sentence(parts: list[str]) -> str:
    return (parts[0][:1].upper() + "; ".join(parts)[1:] + ".") if parts else ""


# ------------------------------------------------------------------ (a) scoring pipeline log
# Start of a run line. Between the sources and the items there may be a short remark, which can hold other counts:
# only "N avisos vigentes" is the number of items. The look-behind keeps "1.234" from being read as 234.
LINE_RE = re.compile(r"^(?P<date>\d{4}-\d{2}-\d{2}): (?P<sources>\d+) fuentes leídas\b(?P<gap>.{0,300}?)"
                     r"(?<![\d.,])(?P<items>\d{1,3}(?:\.\d{3})+|\d+) avisos vigentes\b")
SCRIPT_RE = re.compile(r"Script \([^()]*\): \d+ llamada")
COST_RE = re.compile(r"US\$ (?P<v>\d+(?:,\d+)?)")
DUR_RE = re.compile(r"duración (?:(?P<m>\d+) min )?(?P<s>\d+) s")
FAILS_RE = re.compile(r"fallas: (?P<f>.*?)\. Script \(")
NO_FAILS_RE = re.compile(r"\bsin fallas\b|\bfallas: ninguna\b")
EXTRA_FAILED_RE = re.compile(r"\bla (?P<total>\d+)\.ª, falla\b")     # "16 read in full (X, the 17th, fails)"


RUN_START_RE = re.compile(r"\d{4}-\d{2}-\d{2}: ")                     # what every run line starts with, whatever follows


def parse_radar_line(line: str) -> dict | None:
    """Return the publishable facts of one log line, or None if it is not a real run.

    "format" is "script" (cost and duration in the line) or "agent" (neither is logged: both stay None, never 0).
    "sources_failed" is None when the line names failures in free text that cannot be counted for sure.
    """
    line = line.strip()
    m = LINE_RE.match(line)
    if not m or "SIMULADO" in line:
        return None
    sources = int(m.group("sources"))
    run = {"format": "agent", "date": m.group("date"), "sources": sources, "items": int(m.group("items").replace(".", "")),
           "cost_usd": None, "duration_s": None, "sources_failed": None, "some_failed": False}
    if not SCRIPT_RE.search(line):
        extra = EXTRA_FAILED_RE.search(m.group("gap"))
        if extra and int(extra.group("total")) > sources:
            total = int(extra.group("total"))
            run.update(sources=total, sources_failed=total - sources, some_failed=True)
        elif "fallas: " in line and "fallas: ninguna" not in line:
            run["some_failed"] = True
        elif NO_FAILS_RE.search(line):
            run["sources_failed"] = 0
        return run
    script_part = line.split("Script (", 1)[1]
    if "costo FALTA" not in script_part:
        c = COST_RE.search(script_part)
        if not c:
            return None
        run["cost_usd"] = float(c.group("v").replace(",", "."))
    d = DUR_RE.search(script_part)
    if d:
        run["duration_s"] = int(d.group("m") or 0) * 60 + int(d.group("s"))
    f = FAILS_RE.search(line)
    fails_txt = f.group("f").strip() if f else ""
    failed = 0 if fails_txt in ("", "ninguna") else len(re.findall(r"\([^()]*(?:\([^()]*\)[^()]*)*\)", fails_txt)) or 1
    run.update(format="script", sources_failed=failed, some_failed=failed > 0)
    return run


def last_radar_run(logs: list[tuple[Path, str]], today: str | None = None) -> tuple[dict, Path] | None:
    """Newest run over all the logs. Dates after today are typing mistakes: they would look fresh for ever.

    The daily log is free text. A run line that cannot be read is reported and skipped, and the run that is used
    instead carries "newer_unread", so the page does not say that nothing ran.
    """
    best = None
    for rank, (path, _label) in enumerate(logs):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError as e:
            warn(f"pipeline log {rank + 1}: unreadable ({type(e).__name__}), skipped")
            continue
        unread = ""
        for line in map(str.strip, reversed(lines)):
            run = parse_radar_line(line)
            if run is None and RUN_START_RE.match(line) and "SIMULADO" not in line:
                warn(f"pipeline log {rank + 1}: the line of {line[:10]} was not understood, skipped")
                if today is None or line[:10] <= today:
                    unread = max(unread, line[:10])
            if run and (today is None or run["date"] <= today):
                run["newer_unread"] = unread > run["date"]
                key = (run["date"], -rank)          # latest date wins; on a tie the first log (final) wins
                if best is None or key > best[0]:
                    best = (key, run, path)
                break
    return (best[1], best[2]) if best else None


def radar_status(logs, now: dt.datetime) -> dict:
    base = {"system": "scoring-pipeline", "title_en": "Hiring-signal radar · 16 public sources",
            "title_es": "Radar de señales de contratación · 16 fuentes públicas",
            "items_label_en": "items in scope", "items_label_es": "ítems en alcance",
            "schedule_en": "Daily, 08:40 Berlin", "schedule_es": "Diario, 08:40 Berlín",
            "kind_en": "Scheduled LLM scoring pipeline", "kind_es": "Pipeline programado de puntaje con LLM"}
    found = last_radar_run(logs, now.astimezone(BERLIN).date().isoformat())
    if not found:
        return {**base, "last_run_utc": None, "ok": False, "items": None, "cost_usd": None,
                "note": "No run recorded yet.", "note_es": "Todavía no hay corridas registradas."}
    run, path = found
    n = run["sources"]
    if run["format"] == "agent":            # the daily agent run has its own slot; 08:40 is the API script
        base["schedule_en"], base["schedule_es"] = "Daily, 08:52 Berlin", "Diario, 08:52 Berlín"
    base["title_en"] = f"Hiring-signal radar · {n} public sources"
    base["title_es"] = f"Radar de señales de contratación · {n} fuentes públicas"
    last = run["date"]
    try:   # the log line only has the date; the file time gives the hour when it is the same day
        mtime = dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc)
        if mtime.astimezone(BERLIN).date().isoformat() == run["date"]:
            last = iso(mtime)
    except OSError:
        pass
    when = parse_iso(last)
    fresh = when is not None and now - when <= dt.timedelta(hours=STALE_HOURS + (24 if len(last) == 10 else 0))
    notes, notes_es = [], []
    if run["sources_failed"]:
        k = run["sources_failed"]
        notes.append(f"{k} of {n} sources did not answer")
        notes_es.append(f"{k} de {n} fuentes no respondi{'ó' if k == 1 else 'eron'}")
    elif run["some_failed"]:
        notes.append("some sources did not answer")
        notes_es.append("algunas fuentes no respondieron")
    cost_missing = run["format"] == "script" and run["cost_usd"] is None    # the agent run never logs a cost
    if cost_missing:
        notes.append("cost not reported")
        notes_es.append("costo no informado")
    if not fresh and run["newer_unread"]:
        notes.append("the latest log entry could not be read")
        notes_es.append("no se pudo leer el último registro")
    elif not fresh:
        notes.append(f"no run in the last {STALE_HOURS} h")
        notes_es.append(f"sin corridas en las últimas {STALE_HOURS} h")
    return {**base, "last_run_utc": last, "ok": bool(fresh and not cost_missing and n > (run["sources_failed"] or 0)),
            "items": run["items"], "cost_usd": run["cost_usd"], "duration_s": run["duration_s"],
            "sources_total": n, "sources_failed": run["sources_failed"],
            "note": sentence(notes), "note_es": sentence(notes_es)}


# ------------------------------------------------------------------ (b) SearchedBy health
def tls_context() -> ssl.SSLContext:
    """Verified TLS. The python.org build on macOS ships without CA certificates; add the system bundle."""
    ctx = ssl.create_default_context()
    if Path("/etc/ssl/cert.pem").exists():
        ctx.load_verify_locations("/etc/ssl/cert.pem")
    return ctx


NOTE_ES = {  # Spanish for the notes fetch_health() can return
    "Health check answered without ok.": "El chequeo de salud respondió sin ok.",
    "Not checked in this run.": "No se revisó en esta corrida.",
}


def note_es(note: str) -> str:
    if note in NOTE_ES:
        return NOTE_ES[note]
    m = re.match(r"Health check answered HTTP (\d+)\.", note)
    if m:
        return f"El chequeo de salud respondió HTTP {m.group(1)}."
    if note.startswith("Health check did not answer"):
        return "El chequeo de salud no respondió" + note[len("Health check did not answer"):]
    return note


def fetch_health(url: str = HEALTH_URL, timeout: float = 8.0) -> tuple[bool, int | None, str]:
    """GET only. Returns (ok, latency_ms, note)."""
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "pablodpavon.com status check"})
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=tls_context()) as r:
            body = r.read(4096)
            ms = int((time.monotonic() - t0) * 1000)
            try:
                ok = r.status == 200 and json.loads(body).get("ok") is True
            except (ValueError, AttributeError):
                ok = False
            return ok, ms, "" if ok else "Health check answered without ok."
    except urllib.error.HTTPError as e:
        return False, int((time.monotonic() - t0) * 1000), f"Health check answered HTTP {e.code}."
    except Exception as e:  # noqa: BLE001  (timeout, DNS, TLS: the page must still be built)
        return False, None, "Health check did not answer (" + type(e).__name__ + ")."


def searchedby_status(now: dt.datetime, fetch=fetch_health) -> dict:
    ok, ms, note = fetch()
    return {"system": "searchedby", "title_en": "SearchedBy · public web app", "title_es": "SearchedBy · aplicación web pública",
            "kind_en": "Live product", "kind_es": "Producto en producción",
            "last_run_utc": iso(now), "ok": ok, "items": None, "cost_usd": None, "latency_ms": ms,
            "schedule_en": "Health checked once a day", "schedule_es": "Salud revisada una vez por día",
            "link": "https://searchedby.com/", "note": note, "note_es": note_es(note)}


# ------------------------------------------------------------------ (c) status inputs from other systems
def strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield str(k)
            yield from strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from strings(v)


def problems(obj) -> list[str]:
    out = []
    for s in strings(obj):
        low = s.lower()
        if PATH_RE.search(s):
            out.append(f"local path in {s[:40]!r}")
        if EMAIL_RE.search(s):
            out.append(f"e-mail address in {s[:40]!r}")
        for w in BANNED:
            if w in low:
                out.append(f"banned word {w.strip()!r} in {s[:40]!r}")
    return out


def check_input(d) -> list[str]:
    if not isinstance(d, dict):
        return ["not a JSON object"]
    errs = []
    for k, (typ, req) in CONTRACT.items():
        if k not in d:
            if req:
                errs.append(f"missing {k}")
            continue
        if isinstance(d[k], bool) and typ in ((int, float, type(None)),):
            errs.append(f"{k} must be a number")
        elif not isinstance(d[k], typ):
            errs.append(f"{k} has the wrong type")
    if isinstance(d.get("system"), str):
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,40}", d["system"]):
            errs.append("system must be a short lowercase slug")
        elif d["system"] in RESERVED:
            errs.append("system name is reserved")
    if isinstance(d.get("last_run_utc"), str) and parse_iso(d["last_run_utc"]) is None:
        errs.append("last_run_utc is not ISO 8601")
    for k, v in d.items():
        if isinstance(v, str) and len(v) > 200:
            errs.append(f"{k} longer than 200 characters")
    return errs + problems(d)


def input_statuses(folder: Path) -> list[dict]:
    out = []
    if folder is None or not folder.is_dir():
        return out
    for f in sorted(folder.glob("*.json")):
        if f.name.startswith("_"):
            continue
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            warn(f"{f.name}: unreadable ({type(e).__name__}), skipped")
            continue
        errs = check_input(d)
        if errs:
            warn(f"{f.name}: skipped: " + "; ".join(errs))
            continue
        out.append({k: d[k] for k in CONTRACT if k in d})   # unknown fields are dropped
    return out


# The KPI report writes its weekly schedule in its file on every run, also when the run fails or releases nothing.
KPI_SYSTEM = "kpi-report"
KPI_LAST_REPORT = "2026-11-16"     # last released report (2026-W46) in the public history; newer ones are kept in status.json
KPI_FRESH_DAYS = 8                 # one week and a day: after that, a weekly report is late
KPI_HISTORY_RE = re.compile(r"\b(?P<runs>\d+) weekly runs, (?P<blocked>\d+) blocked\b")
KPI_FAILED_RE = re.compile(r"\brun failed \((?P<err>\w+)\)")
KPI_BLOCKED_RE = re.compile(r"\bblocked by the (?P<check>number|data) check\b", re.I)


def previous_kpi_report(path: Path = OUT) -> str:
    """Date of the last released report, as published in the last run of this script."""
    try:
        systems = json.loads(path.read_text(encoding="utf-8"))["systems"]
        dates = [s["last_report"] for s in systems if s.get("system") == KPI_SYSTEM and parse_iso(s.get("last_report"))]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        dates = []
    return max([KPI_LAST_REPORT, *dates])


def kpi_card(d: dict, now: dt.datetime, previous: str = KPI_LAST_REPORT) -> dict:
    """The card of the KPI report. With a recent released report, as its file says; if not, it says since when there is none."""
    t = parse_iso(d["last_run_utc"])
    note = d.get("note", "")
    day = t.astimezone(BERLIN).date()
    if d["ok"] and "RELEASED" in note:
        previous = max(previous, day.isoformat())
    last = dt.date.fromisoformat(previous)
    d = {**d, "last_report": previous, "cost_usd": None}      # the page does not promise costs, so this card shows none
    if (now.astimezone(BERLIN).date() - last).days <= KPI_FRESH_DAYS:
        return d
    en, es = [], []
    run_en, run_es = f"{day.day} {MONTHS['en'][day.month - 1]}", f"{day.day}-{MONTHS['es'][day.month - 1]}"
    failed, blocked, history = KPI_FAILED_RE.search(note), KPI_BLOCKED_RE.search(note), KPI_HISTORY_RE.search(note)
    if failed:
        key = failed["err"] == "AuthenticationError"
        en.append(f"The {run_en} run failed" + (": the AI provider rejected the access key." if key else f" ({failed['err']})."))
        es.append(f"La corrida del {run_es} falló" + (": el proveedor de IA rechazó la clave de acceso." if key else f" ({failed['err']})."))
    elif blocked:
        number = blocked["check"].lower() == "number"
        en.append(f"The {run_en} run was blocked by the {'number' if number else 'data'} check.")
        es.append(f"El control de {'números' if number else 'datos'} frenó la corrida del {run_es}.")
    if history:
        en.append(f"{history['runs']} weekly runs completed, {history['blocked']} of them blocked by the checks.")
        es.append(f"{history['runs']} corridas semanales completas; los controles frenaron {history['blocked']}.")
    return {**d, "title_en": "AI KPI report, every number verified", "title_es": "Reporte de KPIs con IA, cada número verificado",
            "schedule_en": f"No new report since {last.day} {MONTHS['en'][last.month - 1]} {last.year}",
            "schedule_es": f"Sin reportes nuevos desde el {last.day}-{MONTHS['es'][last.month - 1]}-{last.year}",
            "note": " ".join([*en, "Synthetic data."]), "note_es": " ".join([*es, "Datos sintéticos."])}


# ------------------------------------------------------------------ (d) the site itself
def site_status(repo: Path = ROOT) -> dict:
    base = {"system": "website", "title_en": "pablodpavon.com", "title_es": "pablodpavon.com",
            "kind_en": "Static site, built from source by a script", "kind_es": "Sitio estático, generado por un script",
            "schedule_en": "Updated on every change", "schedule_es": "Se actualiza con cada cambio",
            "items": None, "cost_usd": None, "link": "https://github.com/pablodpavon/pablodpavon.github.io"}
    try:
        r = subprocess.run(["git", "-C", str(repo), "log", "-1", "--format=%cI", "--", ".",
                            *(f":(exclude){f}" for f in DAILY_FILES)],
                           capture_output=True, text=True, timeout=10, check=True)
        t = parse_iso(r.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        t = None
    if t is None:
        return {**base, "last_run_utc": None, "ok": False, "note": "Last commit date not available.",
                "note_es": "La fecha del último commit no está disponible."}
    return {**base, "last_run_utc": iso(t), "ok": True, "note": "", "note_es": ""}


# ------------------------------------------------------------------ assemble
def build(now: dt.datetime | None = None, logs=None, inputs: Path = INPUTS, repo: Path = ROOT, fetch=fetch_health,
          last_report: str = KPI_LAST_REPORT) -> dict:
    now = now or utc_now()
    systems = []
    for name, fn in (("pipeline", lambda: radar_status(RADAR_LOGS if logs is None else logs, now)),
                     ("searchedby", lambda: searchedby_status(now, fetch)),
                     ("inputs", lambda: [kpi_card(d, now, last_report) if d["system"] == KPI_SYSTEM else d
                                         for d in input_statuses(inputs)]),
                     ("site", lambda: site_status(repo))):
        try:
            res = fn()
        except Exception as e:  # noqa: BLE001  (one broken source never blocks the others)
            warn(f"{name}: {type(e).__name__}: {e}")
            continue
        systems.extend(res if isinstance(res, list) else [res])
    data = {"schema": SCHEMA, "generated_utc": iso(now), "systems": systems}
    bad = validate(data)
    if bad:   # last line of defence: drop any system that still carries something it should not
        keep = [s for s in systems if not problems(s)]
        warn("dropped systems that failed the publish check: " + "; ".join(bad))
        data["systems"] = keep
    return data


def validate(data: dict) -> list[str]:
    return problems(data)


# ------------------------------------------------------------------ the same cards as plain HTML
# Same words as the T table in assets/js/status.js (a test compares them).
LABELS = {
    "en": {"ok": "Running", "bad": "Check", "none": "No data", "last": "Last run", "items": "Processed", "cost": "Cost",
           "dur": "Duration", "resp": "Response", "sched": "Schedule", "open": "Open", "gen": "Data generated"},
    "es": {"ok": "Funcionando", "bad": "Revisar", "none": "Sin datos", "last": "Última corrida", "items": "Procesado",
           "cost": "Costo", "dur": "Duración", "resp": "Respuesta", "sched": "Frecuencia", "open": "Abrir",
           "gen": "Datos generados"},
}
MONTHS = {"en": "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(),
          "es": "ene feb mar abr may jun jul ago sep oct nov dic".split()}


def esc(v) -> str:
    return html.escape(str(v), quote=True)


def number(v, lang: str, dec: int = 0) -> str:
    s = f"{v:,.{dec}f}"
    return s.translate(str.maketrans(",.", ".,")) if lang == "es" else s


def when_html(stamp: str | None, lang: str) -> str:
    """Absolute date with the year: this text may be read long after it was written, so no "x h ago"."""
    t = parse_iso(stamp) if stamp else None
    if t is None:
        return "—"
    if len(stamp) == 10:
        return f'<time datetime="{esc(stamp)}">{t.day} {MONTHS[lang][t.month - 1]} {t.year}</time>'
    b = t.astimezone(BERLIN)
    return f'<time datetime="{esc(stamp)}">{b.day} {MONTHS[lang][b.month - 1]} {b.year}, {b:%H:%M %Z}</time>'


def card_html(s: dict, lang: str) -> str:
    """One card, with the same structure as card() in assets/js/status.js."""
    lab = LABELS[lang]

    def pick(key: str) -> str:
        return s.get(f"{key}_{lang}") or s.get(f"{key}_en") or s.get(key) or ""

    state = "none" if s.get("last_run_utc") is None else "ok" if s.get("ok") else "bad"
    kind = f"<small>{esc(pick('kind'))}</small>" if pick("kind") else ""
    rows = [(lab["last"], when_html(s.get("last_run_utc"), lang))]
    if s.get("items") is not None:
        rows.append((lab["items"], esc(f"{number(s['items'], lang)} {pick('items_label')}".strip())))
    if s.get("cost_usd") is not None:
        c = s["cost_usd"]
        rows.append((lab["cost"], "US$ " + (number(c, lang, 4 if c < 1 else 2) if c else "0")))
    if s.get("duration_s") is not None:
        m, sec = divmod(int(s["duration_s"]), 60)
        rows.append((lab["dur"], f"{m} min {sec:02d} s" if m else f"{sec} s"))
    if s.get("latency_ms") is not None:
        rows.append((lab["resp"], f"{number(s['latency_ms'], lang)} ms"))
    if pick("schedule"):
        rows.append((lab["sched"], esc(pick("schedule"))))
    out = ['  <article class="st-card">',
           f'    <div class="st-head"><div><h2>{esc(pick("title"))}</h2>{kind}</div>'
           f'<span class="st-state {state}"><i></i>{lab[state]}</span></div>',
           '    <dl class="st-rows">' + "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows) + "</dl>"]
    note = (s.get("note_es") or s.get("note")) if lang == "es" else s.get("note")
    if note:
        out.append(f'    <p class="st-note">{esc(note)}</p>')
    link = s.get("link") or ""
    if link.startswith("https://"):
        label = link[len("https://"):].rstrip("/")
        out.append(f'    <p class="st-note"><a href="{esc(link)}" rel="noopener">{lab["open"]}: {esc(label)}</a></p>')
    return "\n".join(out + ["  </article>"])


def replace_inner(page: str, elem_id: str, inner: str) -> str:
    """Replace what is inside the element with that id, counting nested tags of the same name."""
    found = list(re.finditer(rf'<([a-z0-9]+)\b[^>]*\bid="{re.escape(elem_id)}"[^>]*>', page))
    if len(found) != 1:
        raise ValueError(f"#{elem_id} found {len(found)} times")
    start, depth = found[0].end(), 1
    for tag in re.compile(rf"<(/?){found[0].group(1)}\b[^>]*>").finditer(page, start):
        depth += -1 if tag.group(1) else 1
        if depth == 0:
            return page[:start] + inner + page[tag.start():]
    raise ValueError(f"#{elem_id} is not closed")


def render_page(page: str, data: dict, lang: str) -> str:
    """The page with the cards of `data` inside #st-grid and the date in #st-meta. Nothing else changes."""
    if not data.get("systems"):
        raise ValueError("no systems to show")
    page = replace_inner(page, "st-grid", "\n" + "\n".join(card_html(s, lang) for s in data["systems"]) + "\n")
    if 'id="st-meta"' in page:
        page = replace_inner(page, "st-meta", f'{LABELS[lang]["gen"]}: {when_html(data.get("generated_utc"), lang)}')
        page = re.sub(r'(<[a-z]+\b[^>]*\bid="st-meta"[^>]*?)\s+hidden(?=[\s>])', r"\1", page)
    return page


def pages_edited(root: Path = ROOT) -> bool:
    """True if a page differs from the last commit in anything but the cards and their date (hand-made changes).

    A run that was cut short, or --pages typed by hand, only leaves new cards behind: those can be written again.
    """
    blank = {"generated_utc": None, "systems": [{"title_en": "-"}]}
    for lang, rel in PAGES.items():
        head = subprocess.run(["git", "-C", str(root), "show", f"HEAD:{rel}"], capture_output=True, timeout=10, check=True)
        if (render_page(head.stdout.decode("utf-8"), blank, lang)
                != render_page((root / rel).read_bytes().decode("utf-8"), blank, lang)):
            return True
    return False


def write_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        shutil.copymode(path, tmp)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def write_pages(data: dict, root: Path = ROOT) -> list[str]:
    """Write the cards into both pages. A page that cannot be written is left as it was; the data is published anyway."""
    bad = validate(data)
    if bad:
        warn("pages not written, the data failed the publish check: " + "; ".join(bad))
        return []
    done = []
    for lang, rel in PAGES.items():
        try:
            path = root / rel
            write_atomic(path, render_page(path.read_text(encoding="utf-8"), data, lang))
            done.append(rel)
        except Exception as e:  # noqa: BLE001  (a page problem never blocks status.json)
            warn(f"{rel}: cards not written ({type(e).__name__}: {e if isinstance(e, ValueError) else 'see the file'})")
    return done


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", type=Path, default=OUT)
    ap.add_argument("--inputs", type=Path, default=INPUTS)
    ap.add_argument("--site", type=Path, default=ROOT, help="site root that holds the pages (default: this repo)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--stdout", action="store_true", help="print the JSON instead of writing it")
    mode.add_argument("--pages", action="store_true", help="also write the cards into status.html and es/status.html")
    mode.add_argument("--pages-only", action="store_true", help="only the cards, from the existing JSON; no network")
    mode.add_argument("--pages-edited", action="store_true",
                      help="write nothing; exit 0 if the pages only differ from the last commit in the cards, 3 if not")
    ap.add_argument("--offline", action="store_true", help="skip the SearchedBy GET (marks it as not checked)")
    a = ap.parse_args(argv)
    if a.pages_edited:
        try:
            return 3 if pages_edited(a.site) else 0
        except Exception as e:  # noqa: BLE001  (when in doubt, the pages count as edited and are left alone)
            warn(f"pages not compared ({type(e).__name__}), taken as edited")
            return 3
    if a.pages_only:
        try:
            data = json.loads(a.out.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            warn(f"{a.out.name}: unreadable ({type(e).__name__}), pages not written")
            return 0
        print("status: cards written in " + (", ".join(write_pages(data, a.site)) or "no page"))
        return 0
    fetch = (lambda: (False, None, "Not checked in this run.")) if a.offline else fetch_health
    data = build(inputs=a.inputs, fetch=fetch, last_report=previous_kpi_report(a.out))
    text = json.dumps(data, ensure_ascii=False, indent=1) + "\n"
    if a.stdout:
        sys.stdout.write(text)
        return 0
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(text, encoding="utf-8")
    print(f"status: wrote {a.out.name} with {len(data['systems'])} systems")
    if a.pages:
        print("status: cards written in " + (", ".join(write_pages(data, a.site)) or "no page"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
