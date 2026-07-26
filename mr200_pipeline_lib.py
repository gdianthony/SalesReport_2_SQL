from __future__ import annotations

import csv
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

try:
    import fitz  # PyMuPDF
except ImportError:
    print("PyMuPDF is required. Installing it now...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "pymupdf"])
    import fitz


DATE_FMT = "%Y-%m-%d"
MONEY_RE = re.compile(r"\(?\$\d[\d,]*\.\d{2}\)?")
APPT_LINE_RE = re.compile(r"^(\d{13,15})\s+([A-Za-z0-9-]+):\s*(.*)$")
EMPLOYEE_HEADER_PATTERN = r"Employee:\s*[^:]+:\s*[^,]+,\s*.+?\s+Client Transaction"
TABLE_SUFFIXES = {
    "_clients.csv": "clients",
    "_appointments.csv": "appointments",
    "_payments.csv": "payments",
    "_metrics.csv": "metrics",
    "_report_manifest.csv": "reports",
}


@dataclass
class ReportInfo:
    source_file: str
    source_path: str
    raw_text_path: str
    clinic_name: str
    clinic_folder: str
    employee_first_name: str
    employee_last_name: str
    employee_folder: str
    report_start: str
    report_end: str
    report_run_date: str

    @property
    def span_days(self) -> int:
        start = datetime.strptime(self.report_start, DATE_FMT)
        end = datetime.strptime(self.report_end, DATE_FMT)
        return (end - start).days + 1


@dataclass
class AppointmentRecord:
    appt_id: str
    appt_date: str
    duration: str
    client_first_name: str
    client_last_name: str
    service_id: str
    enhancement_ids: list[str]
    service_total: float
    tip: float | None
    clinic_name: str
    employee_folder: str
    employee_name: str
    source_reports: list[str]
    source_priority: tuple[int, str, str]


def get_project_dir() -> Path:
    env_path = os.environ.get("PROJECT_DIR")
    if env_path:
        return Path(env_path).expanduser().resolve()

    script_dir = Path(__file__).resolve().parent

    # Normal installed layout: project/src/scripts/*.py
    if script_dir.name.lower() in {"scripts", "python"} and script_dir.parent.name.lower() == "src":
        return script_dir.parent.parent

    # Otherwise use the nearest existing project marker.
    for candidate in [script_dir, *script_dir.parents]:
        if any((candidate / marker).exists() for marker in ("input files", "Data", "query.txt")):
            return candidate

    return script_dir


def project_paths(project_dir: Path | None = None) -> dict[str, Path]:
    root = project_dir or get_project_dir()
    return {
        "root": root,
        "input": root / "input files",
        "data": root / "Data",
        "index": root / "Data" / "_pipeline" / "report_index.json",
        "log": root / "Data" / "processing_log.txt",
    }


def safe_windows_folder(value: str, fallback: str = "Unknown") -> str:
    value = re.sub(r'[<>:"/\\|?*]+', " ", value)
    value = " ".join(value.split()).strip(" .")
    return value or fallback


def employee_folder_name(first_name: str, last_name: str) -> str:
    first = re.sub(r"[^A-Za-z0-9]", "", first_name)
    last_initial_match = re.search(r"[A-Za-z0-9]", last_name)
    last_initial = last_initial_match.group(0).upper() if last_initial_match else "X"
    if first:
        first = first[0].upper() + first[1:]
    else:
        first = "Unknown"
    return f"{first}{last_initial}"


def parse_pdf_date(text: str) -> str:
    text = text.strip()
    for fmt in ("%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(text, fmt).strftime(DATE_FMT)
        except ValueError:
            continue
    raise ValueError(f"Unsupported date: {text}")


def money_to_float(value: str | None) -> float:
    if not value:
        return 0.0
    negative = value.strip().startswith("(")
    number = re.sub(r"[^0-9.]", "", value)
    amount = float(number) if number else 0.0
    return -amount if negative else amount


def money_text(value: float) -> str:
    if value < 0:
        return f"(${abs(value):.2f})"
    return f"${value:.2f}"


def normalize_client_name(first_name: str, last_name: str) -> str:
    return " ".join(f"{first_name} {last_name}".lower().split())


def extract_report_metadata(pdf: fitz.Document, source_path: Path) -> ReportInfo:
    if len(pdf) == 0:
        raise ValueError("PDF has no pages")

    first_page_text = pdf[0].get_text("text")
    lines = [line.strip() for line in first_page_text.splitlines() if line.strip()]

    clinic_name = "Unknown Clinic"
    for index, line in enumerate(lines):
        if line.startswith("MR200:") and index > 0:
            clinic_name = lines[index - 1]
            break

    employee_match = re.search(
        r"^Employee:\s*[^:\r\n]+:\s*([^,\r\n]+),\s*([^\r\n]+)$",
        first_page_text,
        flags=re.MULTILINE,
    )
    if not employee_match:
        raise ValueError("Could not read the employee name")

    employee_last_name = employee_match.group(1).strip()
    employee_first_name = employee_match.group(2).strip()

    range_match = re.search(
        r"From:\s*(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)?\s*(\d{1,2}/\d{1,2}/\d{2,4})"
        r"\s+To:\s*(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)?\s*(\d{1,2}/\d{1,2}/\d{2,4})",
        first_page_text,
        flags=re.IGNORECASE,
    )
    if not range_match:
        raise ValueError("Could not read the report start and end dates")

    run_match = re.search(
        r"Report run on:\s*(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)?\s*(\d{1,2}/\d{1,2}/\d{2,4})",
        first_page_text,
        flags=re.IGNORECASE,
    )

    report_start = parse_pdf_date(range_match.group(1))
    report_end = parse_pdf_date(range_match.group(2))
    if report_end < report_start:
        raise ValueError("Report end date is earlier than its start date")

    report_run_date = parse_pdf_date(run_match.group(1)) if run_match else ""
    clinic_folder = safe_windows_folder(clinic_name, "Unknown Clinic")
    employee_folder = employee_folder_name(employee_first_name, employee_last_name)

    return ReportInfo(
        source_file=source_path.name,
        source_path=str(source_path.resolve()),
        raw_text_path="",
        clinic_name=clinic_name,
        clinic_folder=clinic_folder,
        employee_first_name=employee_first_name,
        employee_last_name=employee_last_name,
        employee_folder=employee_folder,
        report_start=report_start,
        report_end=report_end,
        report_run_date=report_run_date,
    )


def is_mr200_sales_report(file_path: Path) -> bool:
    if file_path.suffix.lower() != ".pdf":
        return False
    try:
        with fitz.open(file_path) as pdf:
            text = " ".join(pdf[0].get_text("text").splitlines()) if len(pdf) else ""
        return "MR200" in text and "Employee Sales" in text
    except Exception:
        return False


def clean_pdf_text(pdf: fitz.Document, metadata: ReportInfo) -> str:
    text = ""

    for page in pdf:
        page_text = " ".join(page.get_text("text").splitlines())

        page_text = re.sub(r"(?<!Total for) (Fri |Sat |Sun |Mon |Tue |Wed |Thu )", r"\n\1", page_text)
        page_text = re.sub(r"(\*Item sold at discount, will be paid at Full Commission\. )", "", page_text)
        page_text = re.sub(r"©\d{4} Meevo® by Millennium Systems International\s*", "", page_text)
        page_text = re.sub(r"\s*Page\s+\d+\s+of\s+\d+\s*", " ", page_text)

        page_text = re.sub(
            r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+\d{1,2}/\d{1,2}/\d{2,4}\s+"
            r"MR200: Employee Sales\s+From:\s*(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)?\s*"
            r"\d{1,2}/\d{1,2}/\d{2,4}\s+To:\s*(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)?\s*"
            r"\d{1,2}/\d{1,2}/\d{2,4}\s*",
            "",
            page_text,
        )
        page_text = re.sub(
            r"Report run on:\s*(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)?\s*\d{1,2}/\d{1,2}/\d{2,4}\s*",
            "",
            page_text,
        )
        page_text = re.sub(
            r"MR200: Employee Sales\s+From:\s*(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)?\s*"
            r"\d{1,2}/\d{1,2}/\d{2,4}\s+To:\s*(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)?\s*"
            r"\d{1,2}/\d{1,2}/\d{2,4}\s*",
            "",
            page_text,
        )

        page_text = re.sub(
            rf"{EMPLOYEE_HEADER_PATTERN}\s+Description Quantity Price Services",
            "\n===== Services =====\n",
            page_text,
        )
        page_text = re.sub(
            rf"{EMPLOYEE_HEADER_PATTERN}\s+Description Quantity Price Cancellation Fees",
            "\n===== Cancellation Fees =====\n",
            page_text,
        )
        page_text = re.sub(
            rf"{EMPLOYEE_HEADER_PATTERN}\s+Description Quantity Price Upgrade Fees",
            "\n===== Upgrade Fees =====\n",
            page_text,
        )
        page_text = re.sub(
            rf"{EMPLOYEE_HEADER_PATTERN}\s+Description Quantity Price Products",
            "\n===== Products =====\n",
            page_text,
        )
        page_text = re.sub(
            rf"{EMPLOYEE_HEADER_PATTERN}\s+Tips Tips",
            "\n===== Tips =====\n",
            page_text,
        )

        # Some pages transition to a new table without repeating the employee header.
        page_text = page_text.replace(
            "Client Transaction Description Quantity Price Services",
            "\n===== Services =====\n",
        )
        page_text = page_text.replace(
            "Client Transaction Description Quantity Price Cancellation Fees",
            "\n===== Cancellation Fees =====\n",
        )
        page_text = page_text.replace(
            "Client Transaction Description Quantity Price Upgrade Fees",
            "\n===== Upgrade Fees =====\n",
        )
        page_text = page_text.replace(
            "Client Transaction Description Quantity Price Products",
            "\n===== Products =====\n",
        )
        page_text = page_text.replace(
            "Client Transaction Tips Tips",
            "\n===== Tips =====\n",
        )

        # Remove any remaining repeated employee/table headers.
        page_text = re.sub(
            rf"{EMPLOYEE_HEADER_PATTERN}\s+(?:Description Quantity Price|Tips Tips)\s*",
            "",
            page_text,
        )

        page_text = re.sub(
            r"(Total Services for Date Range\s+\d[\d,]*\s+\(?\$[\d,.]+\)?\s+)(Cancellation Fees)",
            r"\1\n\n===== \2 =====\n",
            page_text,
        )
        page_text = re.sub(
            r"(Total Cancellation Fees for Date Range\s+\d[\d,]*\s+\(?\$[\d,.]+\)?\s+)(Upgrade Fees)",
            r"\1\n\n===== \2 =====\n",
            page_text,
        )
        page_text = re.sub(
            r"(Total Upgrade Fees for Date Range\s+\d[\d,]*\s+\(?\$[\d,.]+\)?\s+)(Products)",
            r"\1\n\n===== \2 =====\n",
            page_text,
        )
        page_text = re.sub(r"\s+(?=\d{13,15}\s)", "\n", page_text)
        page_text = re.sub(
            r"\s+(?=Total for (?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+\d{1,2}/\d{1,2}/\d{2,4})",
            "\n",
            page_text,
        )
        page_text = re.sub(
            r"\s+(?=Total (?:Services|Cancellation Fees|Upgrade Fees|Products|Sales|Tips) for Date Range)",
            "\n",
            page_text,
        )
        page_text = re.sub(r"[ \t]+\n", "\n", page_text)
        page_text = re.sub(r"\n[ \t]+", "\n", page_text)
        text += page_text.strip() + "\n"

    # Remove the first-page clinic heading if it survived cleaning.
    text = re.sub(
        rf"^\s*{re.escape(metadata.clinic_name)}\s*",
        "",
        text,
        count=1,
    )

    # Guarantee one Services marker before service data.
    if "===== Services =====" not in text:
        text = "===== Services =====\n" + text

    text = re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"

    metadata_text = (
        "===== Report Metadata =====\n"
        f"Clinic: {metadata.clinic_name}\n"
        f"Employee First Name: {metadata.employee_first_name}\n"
        f"Employee Last Name: {metadata.employee_last_name}\n"
        f"Employee Folder: {metadata.employee_folder}\n"
        f"Report Start: {metadata.report_start}\n"
        f"Report End: {metadata.report_end}\n"
        f"Report Run Date: {metadata.report_run_date}\n"
        f"Source File: {metadata.source_file}\n\n"
    )
    return metadata_text + text


def unique_output_name(folder: Path, base_name: str, suffix: str) -> Path:
    candidate = folder / f"{base_name}{suffix}"
    counter = 2
    while candidate.exists():
        candidate = folder / f"{base_name}__{counter}{suffix}"
        counter += 1
    return candidate


def stage1_process_pdfs(project_dir: Path | None = None, reset_data: bool = True) -> list[ReportInfo]:
    paths = project_paths(project_dir)
    input_dir = paths["input"]
    data_dir = paths["data"]

    input_dir.mkdir(parents=True, exist_ok=True)
    if reset_data and data_dir.exists():
        shutil.rmtree(data_dir)
    (data_dir / "_pipeline").mkdir(parents=True, exist_ok=True)

    input_files = sorted(p for p in input_dir.iterdir() if p.is_file())
    if not input_files:
        paths["log"].write_text(
            "The input files folder was created, but it is empty. Add MR200 PDFs and run again.\n",
            encoding="utf-8",
        )
        print(f"Input folder is ready: {input_dir}")
        print("Add MR200 PDF files, then run the pipeline again.")
        return []

    valid_reports: list[tuple[ReportInfo, str]] = []
    invalid_files: list[str] = []
    errors: list[str] = []

    for source_path in input_files:
        if not is_mr200_sales_report(source_path):
            invalid_files.append(source_path.name)
            continue
        try:
            with fitz.open(source_path) as pdf:
                metadata = extract_report_metadata(pdf, source_path)
                raw_text = clean_pdf_text(pdf, metadata)
            valid_reports.append((metadata, raw_text))
        except Exception as exc:
            errors.append(f"{source_path.name}: {exc}")

    valid_reports.sort(
        key=lambda pair: (
            pair[0].clinic_folder.lower(),
            pair[0].employee_folder.lower(),
            pair[0].report_start,
            pair[0].report_end,
            pair[0].source_file.lower(),
        )
    )

    reports: list[ReportInfo] = []
    for metadata, raw_text in valid_reports:
        employee_root = data_dir / metadata.clinic_folder / metadata.employee_folder
        raw_dir = employee_root / "raw_txt"
        csv_dir = employee_root / "csv"
        db_dir = employee_root / "database"
        raw_dir.mkdir(parents=True, exist_ok=True)
        csv_dir.mkdir(parents=True, exist_ok=True)
        db_dir.mkdir(parents=True, exist_ok=True)

        source_stem = safe_windows_folder(Path(metadata.source_file).stem, "report").replace(" ", "_")
        base_name = f"{metadata.report_start}_to_{metadata.report_end}__{source_stem}"
        raw_path = unique_output_name(raw_dir, base_name, ".txt")
        raw_path.write_text(raw_text, encoding="utf-8")
        metadata.raw_text_path = str(raw_path.resolve())
        reports.append(metadata)
        print(
            f"Processed {metadata.source_file} -> "
            f"Data/{metadata.clinic_folder}/{metadata.employee_folder}/raw_txt/{raw_path.name}"
        )

    # Employee report manifests, already in chronological order.
    grouped: dict[tuple[str, str], list[ReportInfo]] = defaultdict(list)
    for report in reports:
        grouped[(report.clinic_folder, report.employee_folder)].append(report)

    for (clinic_folder, employee_folder), employee_reports in grouped.items():
        manifest_path = data_dir / clinic_folder / employee_folder / "csv" / f"{employee_folder}_report_manifest.csv"
        with manifest_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                [
                    "source_file",
                    "report_start",
                    "report_end",
                    "report_run_date",
                    "date_span_days",
                    "raw_text_file",
                ]
            )
            for report in sorted(employee_reports, key=lambda r: (r.report_start, r.report_end, r.source_file.lower())):
                writer.writerow(
                    [
                        report.source_file,
                        report.report_start,
                        report.report_end,
                        report.report_run_date,
                        report.span_days,
                        Path(report.raw_text_path).name,
                    ]
                )

    paths["index"].write_text(
        json.dumps([asdict(report) for report in reports], indent=2),
        encoding="utf-8",
    )

    log_lines = [
        f"Valid MR200 reports: {len(reports)}",
        f"Invalid/non-MR200 files: {len(invalid_files)}",
        f"Metadata/processing errors: {len(errors)}",
        "",
    ]
    if invalid_files:
        log_lines.append("Invalid/non-MR200 files:")
        log_lines.extend(f"- {name}" for name in invalid_files)
        log_lines.append("")
    if errors:
        log_lines.append("Processing errors:")
        log_lines.extend(f"- {message}" for message in errors)
        log_lines.append("")
    paths["log"].write_text("\n".join(log_lines), encoding="utf-8")

    return reports


def load_report_index(project_dir: Path | None = None) -> list[ReportInfo]:
    index_path = project_paths(project_dir)["index"]
    if not index_path.exists():
        raise FileNotFoundError("Report index not found. Run 1_process_mr200.py first.")
    data = json.loads(index_path.read_text(encoding="utf-8"))
    return [ReportInfo(**item) for item in data]


def section_slice(text: str, start_marker: str, end_markers: Iterable[str]) -> str:
    start = text.find(start_marker)
    if start == -1:
        return ""
    start += len(start_marker)
    ends = [text.find(marker, start) for marker in end_markers]
    valid_ends = [end for end in ends if end != -1]
    return text[start : min(valid_ends) if valid_ends else len(text)]


def extract_tips(text: str) -> dict[str, float]:
    tips_section = section_slice(text, "===== Tips =====", [])
    tips: dict[str, float] = {}
    if not tips_section:
        return tips
    for line in tips_section.splitlines():
        match = re.match(r"^(\d{13,15})\s+(\(?\$\d[\d,]*\.\d{2}\)?)", line.strip())
        if match:
            tips[match.group(1)] = money_to_float(match.group(2))
    return tips


def split_client_name(value: str, appt_id: str) -> tuple[str, str]:
    value = re.sub(r"\bTotal for\b.*$", "", value).strip()
    value = re.sub(r"\bPage\s+\d+\s+of\s+\d+\b", "", value).strip()
    value = value.replace("*", "").strip(" -")
    value = " ".join(value.split())

    if not value or re.search(r"\$\d", value):
        return "Unknown", appt_id

    parts = value.split()
    if len(parts) == 1:
        return parts[0], ""
    return " ".join(parts[:-1]), parts[-1]


def parse_report_records(report: ReportInfo) -> list[AppointmentRecord]:
    text = Path(report.raw_text_path).read_text(encoding="utf-8")
    tips = extract_tips(text)
    services = section_slice(
        text,
        "===== Services =====",
        [
            "===== Cancellation Fees =====",
            "===== Upgrade Fees =====",
            "===== Products =====",
            "===== Tips =====",
        ],
    )
    if not services:
        return []

    priority = (report.span_days, report.report_run_date, report.source_file.lower())
    employee_name = f"{report.employee_first_name} {report.employee_last_name}".strip()
    records: list[AppointmentRecord] = []

    for raw_line in services.splitlines():
        line = raw_line.strip()
        match = APPT_LINE_RE.match(line)
        if not match:
            continue

        appt_id, service_id, body = match.groups()
        try:
            appt_date = datetime.strptime(appt_id[:8], "%Y%m%d").strftime(DATE_FMT)
        except ValueError:
            continue

        duration_match = re.search(r"(\d{2,3})$", service_id)
        if not duration_match:
            # Chargebacks and other non-session transactions do not belong in appointments.
            continue

        money_matches = list(MONEY_RE.finditer(body))
        if not money_matches:
            continue

        service_cost = money_to_float(money_matches[0].group(0))
        enhancement_total = sum(money_to_float(item.group(0)) for item in money_matches[1:])

        code_matches = re.findall(r"(?:^|\s)([A-Za-z][A-Za-z0-9-]*):", f"{service_id}: {body}")
        enhancement_ids = []
        for code in code_matches[1:]:
            if code not in enhancement_ids:
                enhancement_ids.append(code)

        client_text = body[money_matches[-1].end() :].strip()
        client_first, client_last = split_client_name(client_text, appt_id)

        records.append(
            AppointmentRecord(
                appt_id=appt_id,
                appt_date=appt_date,
                duration=duration_match.group(1),
                client_first_name=client_first,
                client_last_name=client_last,
                service_id=service_id,
                enhancement_ids=enhancement_ids,
                service_total=service_cost + enhancement_total,
                tip=tips.get(appt_id),
                clinic_name=report.clinic_name,
                employee_folder=report.employee_folder,
                employee_name=employee_name,
                source_reports=[report.source_file],
                source_priority=priority,
            )
        )

    return records


def parse_report_tip_map(report: ReportInfo) -> dict[str, float]:
    text = Path(report.raw_text_path).read_text(encoding="utf-8")
    return extract_tips(text)


def is_unknown_record(record: AppointmentRecord) -> bool:
    return record.client_first_name.lower() == "unknown"


def merge_duplicate_record(current: AppointmentRecord, incoming: AppointmentRecord) -> AppointmentRecord:
    # The wider report window is the primary version, matching the requested scaffold logic.
    primary, secondary = (
        (incoming, current)
        if incoming.source_priority > current.source_priority
        else (current, incoming)
    )

    first_name = primary.client_first_name
    last_name = primary.client_last_name
    if is_unknown_record(primary) and not is_unknown_record(secondary):
        first_name = secondary.client_first_name
        last_name = secondary.client_last_name

    enhancements: list[str] = []
    for code in [*primary.enhancement_ids, *secondary.enhancement_ids]:
        if code and code not in enhancements:
            enhancements.append(code)

    source_reports: list[str] = []
    for source in [*primary.source_reports, *secondary.source_reports]:
        if source not in source_reports:
            source_reports.append(source)

    tip = primary.tip if primary.tip is not None else secondary.tip
    service_total = primary.service_total
    if service_total == 0 and secondary.service_total != 0:
        service_total = secondary.service_total

    return AppointmentRecord(
        appt_id=primary.appt_id,
        appt_date=primary.appt_date,
        duration=primary.duration or secondary.duration,
        client_first_name=first_name,
        client_last_name=last_name,
        service_id=primary.service_id or secondary.service_id,
        enhancement_ids=enhancements,
        service_total=service_total,
        tip=tip,
        clinic_name=primary.clinic_name,
        employee_folder=primary.employee_folder,
        employee_name=primary.employee_name,
        source_reports=source_reports,
        source_priority=max(primary.source_priority, secondary.source_priority),
    )


def deduplicate_employee_records(records: Iterable[AppointmentRecord]) -> list[AppointmentRecord]:
    merged: dict[str, AppointmentRecord] = {}
    for record in records:
        existing = merged.get(record.appt_id)
        merged[record.appt_id] = merge_duplicate_record(existing, record) if existing else record
    return sorted(merged.values(), key=lambda row: (row.appt_date, row.appt_id))


def write_dict_csv(path: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def build_scope_tables(
    records: list[AppointmentRecord],
    scope_name: str,
    scope_type: str,
    reported_tip_total: float | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    records = sorted(records, key=lambda row: (row.appt_date, row.employee_folder, row.appt_id))

    # Appointment IDs are normally clinic-wide. Prefix only if the same ID appears for different employees.
    id_owners: dict[str, set[str]] = defaultdict(set)
    for record in records:
        id_owners[record.appt_id].add(record.employee_folder)

    client_appointments: dict[str, list[AppointmentRecord]] = defaultdict(list)
    for record in records:
        client_key = normalize_client_name(record.client_first_name, record.client_last_name)
        if is_unknown_record(record):
            client_key = f"unknown::{record.employee_folder}::{record.appt_id}"
        client_appointments[client_key].append(record)

    sorted_clients = sorted(
        client_appointments.items(),
        key=lambda item: (
            min(record.appt_date for record in item[1]),
            item[0],
        ),
    )

    client_id_map: dict[str, str] = {}
    clients: list[dict[str, Any]] = []
    for index, (client_key, client_records) in enumerate(sorted_clients, start=1):
        client_id = f"C{index:04d}"
        client_id_map[client_key] = client_id
        representative = next((r for r in client_records if not is_unknown_record(r)), client_records[0])
        clients.append(
            {
                "client_ID": client_id,
                "first_name": representative.client_first_name,
                "last_name": representative.client_last_name,
                "first_session": min(record.appt_date for record in client_records),
            }
        )

    appointments: list[dict[str, Any]] = []
    payments: list[dict[str, Any]] = []

    for record in records:
        client_key = normalize_client_name(record.client_first_name, record.client_last_name)
        if is_unknown_record(record):
            client_key = f"unknown::{record.employee_folder}::{record.appt_id}"

        output_appt_id = record.appt_id
        if len(id_owners[record.appt_id]) > 1:
            output_appt_id = f"{record.employee_folder}_{record.appt_id}"

        tip_value = record.tip if record.tip is not None else 0.0
        tip_text = "CASH" if record.tip is None else money_text(tip_value)
        pay_total = record.service_total + tip_value

        appointments.append(
            {
                "appt_ID": output_appt_id,
                "appt_date": record.appt_date,
                "appt_time": "",
                "appt_duration": record.duration,
                "client_ID": client_id_map[client_key],
                "SP_ID": record.employee_folder,
                "FDA_ID": "",
                "service_id": record.service_id,
                "enh_id": ",".join(record.enhancement_ids),
                "employee_name": record.employee_name,
                "clinic": record.clinic_name,
                "source_report": "; ".join(record.source_reports),
            }
        )
        payments.append(
            {
                "payment_ID": f"{output_appt_id}p",
                "pay_type": "unknown",
                "tip": tip_text,
                "service_total": money_text(record.service_total),
                "pay_total": money_text(pay_total),
                "appt_ID": output_appt_id,
            }
        )

    total_appointments = len(records)
    total_clients = len(clients)
    repeat_appointments = max(total_appointments - total_clients, 0)
    repeat_rate = repeat_appointments / total_appointments if total_appointments else 0.0
    total_service_revenue = sum(record.service_total for record in records)
    linked_tips = sum(record.tip or 0.0 for record in records)
    total_tips = linked_tips if reported_tip_total is None else reported_tip_total
    unlinked_tips = total_tips - linked_tips
    total_sales = total_service_revenue + total_tips

    metrics = [
        {"metric": "scope_type", "value": scope_type},
        {"metric": "scope_name", "value": scope_name},
        {"metric": "date_start", "value": min((r.appt_date for r in records), default="")},
        {"metric": "date_end", "value": max((r.appt_date for r in records), default="")},
        {"metric": "total_clients", "value": total_clients},
        {"metric": "total_appointments", "value": total_appointments},
        {"metric": "new_client_appointments", "value": total_clients},
        {"metric": "repeat_appointments", "value": repeat_appointments},
        {"metric": "repeat_appointment_rate", "value": f"{repeat_rate:.4f}"},
        {"metric": "total_service_revenue", "value": f"{total_service_revenue:.2f}"},
        {"metric": "total_tips", "value": f"{total_tips:.2f}"},
        {"metric": "tips_linked_to_appointments", "value": f"{linked_tips:.2f}"},
        {"metric": "tips_without_matching_appointment", "value": f"{unlinked_tips:.2f}"},
        {"metric": "total_sales_including_tips", "value": f"{total_sales:.2f}"},
        {
            "metric": "average_service_value",
            "value": f"{(total_service_revenue / total_appointments if total_appointments else 0):.2f}",
        },
    ]

    return clients, appointments, payments, metrics


def write_scope_outputs(
    root: Path,
    prefix: str,
    scope_type: str,
    display_name: str,
    records: list[AppointmentRecord],
    reported_tip_total: float | None = None,
) -> None:
    csv_dir = root / "csv"
    db_dir = root / "database"
    csv_dir.mkdir(parents=True, exist_ok=True)
    db_dir.mkdir(parents=True, exist_ok=True)

    clients, appointments, payments, metrics = build_scope_tables(
        records, display_name, scope_type, reported_tip_total
    )

    write_dict_csv(
        csv_dir / f"{prefix}_clients.csv",
        ["client_ID", "first_name", "last_name", "first_session"],
        clients,
    )
    write_dict_csv(
        csv_dir / f"{prefix}_appointments.csv",
        [
            "appt_ID",
            "appt_date",
            "appt_time",
            "appt_duration",
            "client_ID",
            "SP_ID",
            "FDA_ID",
            "service_id",
            "enh_id",
            "employee_name",
            "clinic",
            "source_report",
        ],
        appointments,
    )
    write_dict_csv(
        csv_dir / f"{prefix}_payments.csv",
        ["payment_ID", "pay_type", "tip", "service_total", "pay_total", "appt_ID"],
        payments,
    )
    write_dict_csv(csv_dir / f"{prefix}_metrics.csv", ["metric", "value"], metrics)

    scope_metadata = {
        "scope_type": scope_type,
        "scope_name": display_name,
        "prefix": prefix,
        "database_filename": f"{prefix}.db",
    }
    (csv_dir / "_scope.json").write_text(json.dumps(scope_metadata, indent=2), encoding="utf-8")

    metrics_text = "\n".join(f"{row['metric']}: {row['value']}" for row in metrics) + "\n"
    (db_dir / f"{prefix}_metrics.txt").write_text(metrics_text, encoding="utf-8")


def stage2_make_csvs(project_dir: Path | None = None) -> dict[str, int]:
    paths = project_paths(project_dir)
    reports = load_report_index(project_dir)
    if not reports:
        print("No processed reports were found.")
        return {"employees": 0, "clinics": 0, "appointments": 0}

    grouped_reports: dict[tuple[str, str], list[ReportInfo]] = defaultdict(list)
    for report in reports:
        grouped_reports[(report.clinic_folder, report.employee_folder)].append(report)

    clinic_records: dict[str, list[AppointmentRecord]] = defaultdict(list)
    clinic_reported_tips: dict[str, float] = defaultdict(float)
    employee_count = 0
    total_appointments = 0

    for (clinic_folder, employee_folder), employee_reports in sorted(grouped_reports.items()):
        all_records: list[AppointmentRecord] = []
        reported_tips_by_id: dict[str, tuple[tuple[int, str, str], float]] = {}
        for report in sorted(employee_reports, key=lambda r: (r.report_start, r.report_end, r.source_file.lower())):
            all_records.extend(parse_report_records(report))
            priority = (report.span_days, report.report_run_date, report.source_file.lower())
            for tip_id, amount in parse_report_tip_map(report).items():
                current = reported_tips_by_id.get(tip_id)
                if current is None or priority > current[0]:
                    reported_tips_by_id[tip_id] = (priority, amount)

        reported_tip_total = sum(amount for _, amount in reported_tips_by_id.values())
        deduped = deduplicate_employee_records(all_records)
        total_appointments += len(deduped)
        clinic_records[clinic_folder].extend(deduped)
        clinic_reported_tips[clinic_folder] += reported_tip_total

        first_report = employee_reports[0]
        employee_display = f"{first_report.employee_first_name} {first_report.employee_last_name}".strip()
        employee_root = paths["data"] / clinic_folder / employee_folder
        write_scope_outputs(
            employee_root, employee_folder, "employee", employee_display, deduped, reported_tip_total
        )
        employee_count += 1
        print(
            f"Built employee CSVs: {clinic_folder}/{employee_folder} "
            f"({len(deduped)} unique appointments from {len(all_records)} parsed rows)"
        )

    for clinic_folder, records in sorted(clinic_records.items()):
        # Keep the same appointment once per employee. This permits legitimate cross-employee ID collisions.
        clinic_unique: dict[tuple[str, str], AppointmentRecord] = {}
        for record in records:
            key = (record.employee_folder, record.appt_id)
            existing = clinic_unique.get(key)
            clinic_unique[key] = merge_duplicate_record(existing, record) if existing else record
        combined = sorted(clinic_unique.values(), key=lambda r: (r.appt_date, r.employee_folder, r.appt_id))
        clinic_root = paths["data"] / clinic_folder
        clinic_prefix = re.sub(r"[^A-Za-z0-9]", "", clinic_folder) or "Clinic"
        clinic_display = combined[0].clinic_name if combined else clinic_folder
        write_scope_outputs(
            clinic_root, clinic_prefix, "clinic", clinic_display, combined, clinic_reported_tips[clinic_folder]
        )
        print(f"Built clinic CSVs: {clinic_folder} ({len(combined)} appointments)")

    return {
        "employees": employee_count,
        "clinics": len(clinic_records),
        "appointments": total_appointments,
    }


def find_csv_table(csv_dir: Path, suffix: str) -> Path | None:
    matches = sorted(csv_dir.glob(f"*{suffix}"))
    return matches[0] if matches else None


def create_database_for_scope(csv_dir: Path) -> Path:
    scope_file = csv_dir / "_scope.json"
    if not scope_file.exists():
        raise FileNotFoundError(f"Missing scope metadata: {scope_file}")

    scope = json.loads(scope_file.read_text(encoding="utf-8"))
    db_dir = csv_dir.parent / "database"
    db_dir.mkdir(parents=True, exist_ok=True)
    db_path = db_dir / scope["database_filename"]
    if db_path.exists():
        db_path.unlink()

    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    for suffix, table_name in TABLE_SUFFIXES.items():
        csv_path = find_csv_table(csv_dir, suffix)
        if not csv_path:
            continue
        with csv_path.open("r", newline="", encoding="utf-8") as handle:
            reader = csv.reader(handle)
            rows = list(reader)
        if not rows:
            continue
        headers = rows[0]
        data = rows[1:]
        columns = ", ".join(f'"{header}" TEXT' for header in headers)
        cursor.execute(f'CREATE TABLE "{table_name}" ({columns})')
        if data:
            placeholders = ", ".join("?" for _ in headers)
            cursor.executemany(
                f'INSERT INTO "{table_name}" VALUES ({placeholders})',
                data,
            )

    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_clients_id ON clients(client_ID)")
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_appointments_id ON appointments(appt_ID)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_appointments_date ON appointments(appt_date)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_appointments_client ON appointments(client_ID)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_appointments_employee ON appointments(SP_ID)")
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_payments_id ON payments(payment_ID)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_payments_appt ON payments(appt_ID)")

    cursor.execute(
        """
        CREATE VIEW appointment_details AS
        SELECT
            a.appt_ID,
            a.appt_date,
            a.appt_time,
            a.appt_duration,
            a.SP_ID,
            a.employee_name,
            a.clinic,
            a.service_id,
            a.enh_id,
            c.client_ID,
            c.first_name,
            c.last_name,
            c.first_session,
            p.pay_type,
            p.tip,
            p.service_total,
            p.pay_total,
            a.source_report
        FROM appointments AS a
        LEFT JOIN clients AS c ON c.client_ID = a.client_ID
        LEFT JOIN payments AS p ON p.appt_ID = a.appt_ID
        """
    )

    conn.commit()
    conn.close()
    return db_path


def stage3_build_databases(project_dir: Path | None = None) -> list[Path]:
    data_dir = project_paths(project_dir)["data"]
    scope_dirs = sorted(path.parent for path in data_dir.rglob("_scope.json"))
    databases: list[Path] = []
    for csv_dir in scope_dirs:
        db_path = create_database_for_scope(csv_dir)
        databases.append(db_path)
        print(f"Built database: {db_path.relative_to(data_dir.parent)}")
    return databases


def rebuild_all(project_dir: Path | None = None) -> dict[str, Any]:
    reports = stage1_process_pdfs(project_dir, reset_data=True)
    if not reports:
        return {"reports": 0, "employees": 0, "clinics": 0, "databases": 0}
    csv_summary = stage2_make_csvs(project_dir)
    databases = stage3_build_databases(project_dir)
    summary = {
        "reports": len(reports),
        "employees": csv_summary["employees"],
        "clinics": csv_summary["clinics"],
        "appointments": csv_summary["appointments"],
        "databases": len(databases),
    }
    print("\nRebuild complete:")
    for key, value in summary.items():
        print(f"  {key}: {value}")
    return summary
