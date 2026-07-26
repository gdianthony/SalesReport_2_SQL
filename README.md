MR200 rebuild pipeline
======================

Put the Python files together in the same scripts folder. Put RUN_MR200.bat in the project root.
The batch file supports either:
  project_root\run_pipeline.py
or:
  project_root\src\scripts\run_pipeline.py

At launch, the pipeline creates "input files" when needed. Drop any mixture of MR200 PDFs into it.
Every rebuild deletes and recreates the generated Data folder from the PDFs currently in input files.

Output layout
-------------
Data\Clinic Name\EmployeeFirstLastInitial\raw_txt
Data\Clinic Name\EmployeeFirstLastInitial\csv
Data\Clinic Name\EmployeeFirstLastInitial\database
Data\Clinic Name\csv                         (combined clinic CSVs)
Data\Clinic Name\database                    (combined clinic database)

Example:
Data\Short Hills\GreggD\raw_txt
Data\Short Hills\GreggD\csv
Data\Short Hills\GreggD\database\GreggD.db
Data\Short Hills\database\ShortHills.db

Overlap handling
----------------
Reports are ordered by clinic, employee, start date, and end date. All rows are compiled, then repeated
appointment IDs are merged once per employee. A wider date-window report is preferred when duplicate
records conflict, but missing names, tips, and enhancements can still be filled from the overlapping report.
Thus a partially overlapping report can contribute its non-overlapping appointments without duplicating the overlap.

Accuracy notes
--------------
MR200 does not provide appointment time, front-desk associate, or payment type. Those fields are left blank
or marked unknown. SP_ID contains the employee folder key (for example GreggD). No random values are created.

Run individual stages when needed:
1_process_mr200.py  - rebuild Data and extract/sort raw text
2_make_csv.py       - merge overlaps and make employee + clinic CSVs/metrics
3_csv_to_sql.py     - create employee + clinic SQLite databases
4_query.py          - choose a database and run query.txt

The main run_pipeline.py executes stages 1 through 3 in order.

Client identity limitation
--------------------------
MR200 does not expose Meevo's internal client ID. Clients are therefore matched by normalized displayed name.
Two different people with exactly the same displayed name cannot be distinguished from this report alone.
Metrics separately show tips linked to appointment rows and tips reported without a matching service row.
