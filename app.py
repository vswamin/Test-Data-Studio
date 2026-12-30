"""Local upload, review and export interface for the STTM agent."""
import argparse
from datetime import date
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import urlsplit
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException

from export_sql import MOBILE_DECISIONS, REVENUE_DECISIONS, render
from generator import PROFILES, execute

ROOT = Path(__file__).resolve().parent
MAX_UPLOAD = 8 * 1024 * 1024
MAX_EXPANDED = 32 * 1024 * 1024
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
LABELS = {"mobile": "Mobile plan eligibility", "revenue": "Order-line revenue"}


def workbook_inventory(data):
    with ZipFile(BytesIO(data)) as archive:
        if sum(item.file_size for item in archive.infolist()) > MAX_EXPANDED:
            raise ValueError("The expanded workbook exceeds 32 MB.")
    workbook = load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)
    grid = {}
    try:
        for sheet in workbook.worksheets:
            if sheet.max_row is None or sheet.max_column is None:
                sheet.reset_dimensions()
            elif sheet.max_row * sheet.max_column > 250000:
                raise ValueError("A worksheet is too large to review in this interface.")
            cells = []
            for row_number, row in enumerate(sheet.iter_rows(values_only=True), 1):
                for column, value in enumerate(row, 1):
                    if row_number * column > 250000:
                        raise ValueError("A worksheet is too large to review in this interface.")
                    if value is not None:
                        cells.append([row_number, column, value])
            grid[sheet.title] = cells
    finally:
        workbook.close()
    canonical = json.dumps(grid, sort_keys=True, ensure_ascii=False, default=str)
    return {
        "fingerprint": sha256(canonical.encode()).hexdigest(),
        "sheets": [{"name": name, "populated_cells": len(cells)} for name, cells in grid.items()],
    }


def catalog():
    return {
        profile: {
            "label": LABELS[profile],
            "workbook": workbook,
            "cases": [{"id": case.id, "rule": case.rule, "decision": case.expected["decision"]}
                      for case in cases],
            "decisions": MOBILE_DECISIONS if profile == "mobile" else REVENUE_DECISIONS,
        }
        for profile, (_, cases, _, workbook) in PROFILES.items()
    }


def workbook_bytes(results):
    workbook = Workbook()
    workbook.remove(workbook.active)
    cases = workbook.create_sheet("Cases")
    cases.append(["Case", "Workbook reference", "Expected decision", "Observed decision", "Verified locally"])
    trace = workbook.create_sheet("Decision trace")
    trace.append(["Case", "Check", "Expected value", "Observed value", "Assertion"])
    sources = {}
    for result in results:
        case = result["case"]
        expected, observed = result["expected"], result["trace"]
        cases.append([case, result["rule"], expected["decision"], observed["decision"], result["verified"]])
        for field, value in observed.items():
            status = ""
            if field in expected:
                status = "PASS" if expected[field] == value else "FAIL"
            trace.append([case, field, expected.get(field), value, status])
        for table, rows in result["rows"].items():
            sources.setdefault(table, []).extend((case, row) for row in rows)
    index = workbook.create_sheet("Source tables")
    index.append(["Excel sheet", "Source table", "Synthetic row count"])
    for number, (table, entries) in enumerate(sources.items(), 1):
        tab = f"Source {number:02d}"
        index.append([tab, table, len(entries)])
        sheet = workbook.create_sheet(tab)
        keys = list(entries[0][1]) if entries else []
        sheet.append(["Case", *keys])
        for case, row in entries:
            sheet.append([case, *[row[key] for key in keys]])
    for sheet in workbook:
        sheet.freeze_panes = "B2"
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            cell.fill = PatternFill("solid", fgColor="223746")
            cell.font = Font(bold=True, color="FFFFFF")
            cell.alignment = Alignment(vertical="center")
        sheet.row_dimensions[1].height = 24
        for position, column in enumerate(sheet.columns, 1):
            for cell in column:
                if cell.data_type == "f":
                    cell.data_type = "s"
            width = min(58, max(14, max(len(str(cell.value or "")) for cell in column) + 3))
            sheet.column_dimensions[get_column_letter(position)].width = width
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def sql_bytes(profile, payload):
    dialect = payload.get("dialect")
    if dialect not in ("snowflake", "sqlserver"):
        raise ValueError("Choose Snowflake or SQL Server.")
    key = payload.get("key", "").strip() or None
    if key and len(key) > 128:
        raise ValueError("Enter a key with at most 128 characters.")
    decision = payload.get("decision") or None
    decisions = MOBILE_DECISIONS if profile == "mobile" else REVENUE_DECISIONS
    if decision is not None and decision not in decisions:
        raise ValueError("Choose a supported decision.")
    interpretation = payload.get("interpretation", "on")
    if interpretation not in ("on", "where"):
        raise ValueError("Choose one revenue filter interpretation.")
    as_of = week = start = end = None
    if profile == "mobile":
        if not key and not decision:
            raise ValueError("Enter a subscriber key or select a discovery decision.")
        if not payload.get("asOf"):
            raise ValueError("Choose the mobile batch date.")
        as_of = date.fromisoformat(payload["asOf"])
        week = int(payload.get("week") or 0)
        if not 1 <= week <= 999999999:
            raise ValueError("Enter a positive integer batch week key.")
    else:
        if payload.get("fromDate") or payload.get("toDate"):
            if not payload.get("fromDate") or not payload.get("toDate"):
                raise ValueError("Choose both revenue date boundaries.")
            start = date.fromisoformat(payload["fromDate"])
            end = date.fromisoformat(payload["toDate"])
            if start > end:
                raise ValueError("The revenue date range is reversed.")
        if not key and start is None:
            raise ValueError("Enter an order key or a bounded revenue date range.")
    args = SimpleNamespace(mapping=profile, dialect=dialect, key=key, decision=decision,
                           interpretation=interpretation, limit=100, as_of=as_of, week=week,
                           from_date=start, to_date=end)
    return render(args).encode()


def generate(payload):
    profile, mode = payload.get("profile"), payload.get("mode")
    if profile not in PROFILES or mode not in ("synthetic", "sql", "both"):
        raise ValueError("Choose a recognized mapping and an output mode.")
    sql = sql_bytes(profile, payload) if mode in ("sql", "both") else None
    if mode == "sql":
        return f"{profile}-{payload['dialect']}.sql", "application/sql", sql
    _, available, _, _ = PROFILES[profile]
    requested = set(payload.get("cases", []))
    if not requested or requested - {scenario.id for scenario in available}:
        raise ValueError("Select at least one valid synthetic scenario.")
    if payload.get("control"):
        requested.add(available[0].id)
    with TemporaryDirectory(prefix="sttm-fixtures-") as temporary:
        directory = Path(temporary)
        results = [execute(profile, scenario, directory / scenario.id)
                   for scenario in available if scenario.id in requested]
        excel = workbook_bytes(results)
        if mode == "synthetic":
            return f"{profile}-synthetic-data.xlsx", XLSX, excel
        bundle = BytesIO()
        with ZipFile(bundle, "w", ZIP_DEFLATED) as archive:
            archive.writestr(f"{profile}-synthetic-data.xlsx", excel)
            archive.writestr(f"{profile}-{payload['dialect']}.sql", sql)
            for result in results:
                case = result["case"]
                archive.write(directory / case / "inserts.sql", f"fixture-inserts/{case}.sql")
        return f"{profile}-test-kit.zip", "application/zip", bundle.getvalue()


class Handler(BaseHTTPRequestHandler):
    def send_data(self, status, mime, data, filename=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, status, value):
        self.send_data(status, "application/json; charset=utf-8", json.dumps(value).encode())

    def check_host(self):
        port = self.server.server_port
        host = self.headers.get("Host")
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            self.send_json(403, {"error": "Use the local address printed by the server."})
            return False
        origin = self.headers.get("Origin")
        if origin and origin != "http://" + host:
            self.send_json(403, {"error": "The request must originate from the local app."})
            return False
        return True

    def do_GET(self):
        if not self.check_host():
            return
        path = urlsplit(self.path).path
        assets = {
            "/": ("index.html", "text/html"),
            "/app.css": ("app.css", "text/css"),
            "/app.js": ("app.js", "text/javascript"),
        }
        if path == "/api/catalog":
            self.send_json(200, catalog())
        elif path in assets:
            name, mime = assets[path]
            self.send_data(200, mime + "; charset=utf-8", (ROOT / "web" / name).read_bytes())
        else:
            self.send_json(404, {"error": "Page not found."})

    def do_POST(self):
        if not self.check_host():
            return
        path = urlsplit(self.path).path
        if path not in ("/api/upload", "/api/download"):
            self.send_json(404, {"error": "Action not found."})
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0 or length > (MAX_UPLOAD if path == "/api/upload" else 65536):
                raise ValueError("Upload an XLSX up to 8 MB or submit a valid request.")
            data = self.rfile.read(length)
            if path == "/api/upload":
                inventory = workbook_inventory(data)
                known = json.loads((ROOT / "workbook-profiles.json").read_text(encoding="utf-8"))
                self.send_json(200, {**inventory, "profile": known.get(inventory["fingerprint"])})
            else:
                name, mime, artifact = generate(json.loads(data))
                self.send_data(200, mime, artifact, name)
        except (BadZipFile, InvalidFileException, KeyError, ParseError):
            self.send_json(400, {"error": "The file or request could not be read. Use a valid .xlsx workbook."})
        except (TypeError, ValueError) as exc:
            self.send_json(400, {"error": str(exc)})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        print(f"Open http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()