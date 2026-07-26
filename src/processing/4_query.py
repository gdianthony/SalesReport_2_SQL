from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

from mr200_pipeline_lib import get_project_dir


PROJECT_DIR = get_project_dir()
DATA_DIR = PROJECT_DIR / "Data"
QUERY_FILE = PROJECT_DIR / "query.txt"
CONFIG_FILE = PROJECT_DIR / "src" / "config" / "config.json"


def load_config() -> dict:
    if not CONFIG_FILE.exists():
        return {"query_mode": "1"}
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"query_mode": "1"}


def choose_database(config: dict) -> Path | None:
    env_db = os.environ.get("MR200_DB_PATH")
    configured_db = config.get("database_path")

    for value in (env_db, configured_db):
        if value:
            candidate = Path(value)
            if not candidate.is_absolute():
                candidate = PROJECT_DIR / candidate
            if candidate.exists():
                return candidate.resolve()

    databases = sorted(DATA_DIR.rglob("*.db")) if DATA_DIR.exists() else []
    if not databases:
        print("No MR200 databases were found. Run the rebuild pipeline first.")
        return None
    if len(databases) == 1:
        return databases[0]

    print("Choose a database:\n")
    for index, database in enumerate(databases, start=1):
        print(f"{index}. {database.relative_to(PROJECT_DIR)}")

    while True:
        choice = input("\nDatabase number: ").strip()
        if choice.isdigit() and 1 <= int(choice) <= len(databases):
            return databases[int(choice) - 1]
        print("Please enter one of the listed numbers.")


def get_query_from_file() -> str | None:
    if not QUERY_FILE.exists():
        QUERY_FILE.write_text("-- Write your SQL query here\n", encoding="utf-8")
        print("Created query.txt and opening it for you...")
        time.sleep(1)
        try:
            os.startfile(QUERY_FILE)  # type: ignore[attr-defined]
        except Exception:
            pass
        print("Add a query, save the file, and run this script again.")
        return None

    lines = QUERY_FILE.read_text(encoding="utf-8").splitlines()
    query = "\n".join(line for line in lines if line.strip() and not line.lstrip().startswith("--")).strip()
    if not query:
        print("query.txt is empty. Add a SQL query and run again.")
        return None
    return query


def print_results(columns: list[str], rows: list[tuple]) -> None:
    text_rows = [["" if value is None else str(value) for value in row] for row in rows]
    widths = [len(column) for column in columns]
    for row in text_rows:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], len(value))
    row_format = " | ".join(f"{{:<{width}}}" for width in widths)
    print()
    print(row_format.format(*columns))
    print("-" * (sum(widths) + 3 * (len(widths) - 1)))
    for row in text_rows:
        print(row_format.format(*row))
    print()


def run_query() -> str:
    config = load_config()
    database = choose_database(config)
    if not database:
        return "empty"

    query_mode = str(config.get("query_mode", "1"))
    query = get_query_from_file() if query_mode == "1" else input("Enter SQL query:\n").strip()
    if not query:
        return "empty"

    print(f"\nDatabase: {database.relative_to(PROJECT_DIR)}")
    try:
        with sqlite3.connect(database) as connection:
            cursor = connection.cursor()
            cursor.execute(query)
            if cursor.description is None:
                connection.commit()
                print(f"Query completed. Rows affected: {cursor.rowcount}")
                return "success"
            rows = cursor.fetchall()
            columns = [description[0] for description in cursor.description]
            if rows:
                print_results(columns, rows)
            else:
                print("\nNo results found.\n")
        return "success"
    except sqlite3.Error as exc:
        print(f"\nSQL error: {exc}\n")
        return "error"


if __name__ == "__main__":
    run_query()
