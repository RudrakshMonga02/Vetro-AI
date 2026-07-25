"""
One-time migration: push every seeded Postgres row needed by
CaseRepository into Catalyst Data Store via concurrent ZCQL INSERTs
(CatalystCaseRepository._insert(), the same method the app itself uses).

WHY REST INSERTS, NOT `catalyst ds:import`: ds:import needs a Stratus
bucket to stage the CSV through, and its interactive bucket-picker prompt
has no non-interactive flag -- a dead end in this environment (confirmed
live). The --config/object_url path avoids that prompt but needs the CSV
already uploaded to Stratus first (a second REST call needing a Stratus
OAuth scope not yet granted) -- not worth the extra round trip when the
ZCQL insert path is already built, authorized, and needs to be exercised
live anyway. Concurrency (ThreadPoolExecutor) keeps ~8,300 rows across 21
tables from being 8,300 sequential round trips.

Table order matters for two reasons, not just one: Data Store doesn't
enforce FK constraints itself, so a naive child-before-parent load
wouldn't error, just dangle -- but more importantly, most FK-named
columns in this schema are Catalyst-native "Foreign Key" fields storing
the PARENT ROW'S ROWID, not its business key (see
catalyst_repository.py's module docstring for the full story). This
script resolves that by keeping a per-table {business_key: ROWID} map,
built as each parent table finishes, and substituting mapped ROWIDs into
child rows' FK columns before insert -- see ROWID_REMAP below for exactly
which columns need this. Rows WITHIN a table are independent, so those
still run in parallel; tables run strictly sequentially so a parent's
ROWID map is always complete before its children start.

Run: python -m db.migrate_to_catalyst
"""
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from db import models
from db.connection import get_session
from infrastructure.persistence.catalyst_repository import CatalystCaseRepository

# FK-safe order. CrimeHeadActSection is included for completeness but is
# empty in the seeded dataset (0 rows) -- see docs/PRD.md's known
# limitations -- migrate_table() below no-ops on empty tables.
# ActSectionAssociation is deliberately excluded -- not read by any
# CaseRepository query (confirmed by grep), and its ActID/SectionID
# columns would need Section/Act ROWID resolution for zero functional
# benefit, so it's not worth migrating.
TABLES_IN_ORDER = [
    models.State,
    models.District,
    models.CaseCategory,
    models.GravityOffence,
    models.CaseStatusMaster,
    models.Act,
    models.Section,
    models.CrimeHead,
    models.CrimeSubHead,
    models.CrimeHeadActSection,
    models.CasteMaster,
    models.ReligionMaster,
    models.OccupationMaster,
    # Unit: needed for STATION_OFFICER jurisdiction scoping (RBAC) --
    # CaseMaster.PoliceStationID resolves against this table's ROWID map,
    # so Unit must finish migrating before CaseMaster starts.
    models.Unit,
    models.CaseMaster,
    models.ComplainantDetails,
    models.Victim,
    models.Accused,
    models.ArrestSurrender,
    models.InvArrestSurrenderAccused,
    models.CaseMoExtraction,
]


MAX_WORKERS = 8  # lowered from 15 -- a burst of transient failures under
# higher concurrency was observed to trip the early-abort below even
# though most in-flight requests (already sent over the network, immune
# to ThreadPoolExecutor.cancel() on not-yet-started futures only) went on
# to succeed anyway, undercounting real progress.
# Abort a table early if this many *consecutive* row failures happen --
# raised from 8 now that every schema mismatch found during development
# is fixed, so a real systemic issue is less likely and a short streak of
# transient failures (network blip, momentary rate limiting) shouldn't
# abort a run that would otherwise finish.
MAX_CONSECUTIVE_FAILURES = 25


def _row_to_dict(row, columns: list[str]) -> dict:
    return {col: getattr(row, col) for col in columns}


# Columns to skip during migration entirely: not read by any
# CaseRepository query (confirmed by grep against
# postgres_repository.py/catalyst_repository.py), pointing at tables
# outside our migrated set (Employee/Court/UnitType), and NULL/unused in
# the seeded data per README's own documented limitations -- not a new
# gap introduced here.
SKIP_COLUMNS: dict[str, set[str]] = {
    # District.StateID is a confirmed ROWID-typed FK to State, which
    # nothing in this app ever joins against -- simpler to omit than
    # resolve a relationship with zero readers.
    "District": {"StateID"},
    # CrimeSubHead.CrimeHeadID is a confirmed ROWID-typed FK to CrimeHead,
    # which nothing in this app ever joins against -- CrimeSubHead.
    # CrimeHeadName is what every query actually reads.
    "CrimeSubHead": {"CrimeHeadID"},
    # PoliceStationID IS migrated (RBAC STATION_OFFICER jurisdiction
    # scoping needs it -- see ROWID_REMAP below). PolicePersonID/CourtID
    # point at tables outside our migrated set; CrimeMajorHeadID is
    # redundant with CrimeMinorHeadID (the one every query actually
    # joins through via CrimeSubHead).
    "CaseMaster": {"PolicePersonID", "CourtID", "CrimeMajorHeadID"},
    # VictimPolice: unused by any query, and the seeded values ('0' as a
    # string) don't match the Catalyst column's Boolean type -- not worth
    # a console fix for a field nothing reads.
    "Victim": {"VictimPolice"},
    "ArrestSurrender": {
        "PoliceStationID", "IOID", "CourtID",
        "ArrestSurrenderStateId", "ArrestSurrenderDistrictId",
    },
    # TypeID/ParentUnit/NationalityID/StateID/DistrictID: none read by any
    # CaseRepository query -- RBAC jurisdiction scoping only needs
    # UnitID/UnitName. TypeID and StateID/DistrictID point at tables that
    # would need their own ROWID resolution for zero functional benefit;
    # ParentUnit self-references Unit, which -- unlike every other
    # ROWID_REMAP entry -- would need its OWN table's ROWID map fully
    # built before its own rows finish inserting, not workable with this
    # script's parallel-within-a-table insert model.
    "Unit": {"TypeID", "ParentUnit", "NationalityID", "StateID", "DistrictID"},
}

# {table: {column: (parent_table, parent_business_key_col)}} for columns
# that must be substituted with the PARENT's Catalyst ROWID before insert
# -- confirmed live that most FK-named columns in this schema need this;
# the two confirmed exceptions (CaseMaster.DistrictID, CaseMoExtraction.
# case_id, both created fresh mid-project as plain Number columns) are
# deliberately absent from this map. See catalyst_repository.py's module
# docstring for the full explanation and which of the rest are
# individually confirmed vs assumed-by-pattern.
ROWID_REMAP: dict[str, dict[str, tuple[str, str]]] = {
    "CaseMaster": {
        "CaseCategoryID": ("CaseCategory", "CaseCategoryID"),
        "GravityOffenceID": ("GravityOffence", "GravityOffenceID"),
        "CrimeMinorHeadID": ("CrimeSubHead", "CrimeSubHeadID"),
        "CaseStatusID": ("CaseStatusMaster", "CaseStatusID"),
        "PoliceStationID": ("Unit", "UnitID"),
    },
    "ComplainantDetails": {
        "CaseMasterID": ("CaseMaster", "CaseMasterID"),
        "CasteID": ("CasteMaster", "caste_master_id"),
        "ReligionID": ("ReligionMaster", "ReligionID"),
        "OccupationID": ("OccupationMaster", "OccupationID"),
    },
    "Victim": {"CaseMasterID": ("CaseMaster", "CaseMasterID")},
    "Accused": {"CaseMasterID": ("CaseMaster", "CaseMasterID")},
    "ArrestSurrender": {"CaseMasterID": ("CaseMaster", "CaseMasterID")},
    # InvArrestSurrenderAccused deliberately absent -- confirmed live that
    # both its ArrestSurrenderID and AccusedMasterID are plain Number
    # columns, not Foreign-Key-typed. Correlates with *when* a column was
    # created, not just what it's named: this whole table (like
    # CaseMaster.DistrictID and CaseMoExtraction.case_id) was added fresh
    # this session with a plain "int" spec, not through whatever
    # relationship-wizard flow the original schema-creation session used
    # for District/Section/CaseMaster/etc. Don't assume every FK-named
    # column needs ROWID resolution -- confirm per column, as this file
    # and catalyst_repository.py's module docstring both do.
}

# Each table's own business-key column -- what a row's ROWID gets indexed
# under in ROWID_MAPS once inserted, for any child table's ROWID_REMAP to
# resolve against later.
BUSINESS_KEY_COL: dict[str, str] = {
    "CaseCategory": "CaseCategoryID", "GravityOffence": "GravityOffenceID",
    "CrimeSubHead": "CrimeSubHeadID", "CaseStatusMaster": "CaseStatusID",
    "CaseMaster": "CaseMasterID", "CasteMaster": "caste_master_id",
    "ReligionMaster": "ReligionID", "OccupationMaster": "OccupationID",
    "ArrestSurrender": "ArrestSurrenderID", "Accused": "AccusedMasterID",
    "Unit": "UnitID",
}

# {table_name: {business_key_value: rowid}}, filled in as each table
# finishes migrating. A plain dict (not per-table locked) is fine here --
# writes only happen from workers of the CURRENT table, and the next
# table's workers only ever READ already-finished tables' maps, so
# there's no concurrent read/write on the same sub-dict.
ROWID_MAPS: dict[str, dict] = {}
_maps_lock = threading.Lock()


def _insert_with_remap(repo: CatalystCaseRepository, table_name: str, data: dict, remap: dict) -> dict:
    resolved = dict(data)
    for col, (parent_table, parent_key_col) in remap.items():
        business_val = data[col]
        if business_val is None:
            continue  # nullable FK left unset -- nothing to resolve
        parent_map = ROWID_MAPS.get(parent_table, {})
        rowid = parent_map.get(business_val)
        if rowid is None:
            raise ValueError(
                f"{table_name}.{col}={business_val} has no matching {parent_table}."
                f"{parent_key_col} in ROWID_MAPS -- parent row missing or migrated with a different key"
            )
        resolved[col] = rowid
    row = repo._insert(table_name, resolved)
    business_key_col = BUSINESS_KEY_COL.get(table_name)
    if business_key_col:
        with _maps_lock:
            ROWID_MAPS.setdefault(table_name, {})[data[business_key_col]] = int(row["ROWID"])
    return row


def _clear_table(repo: CatalystCaseRepository, table_name: str) -> None:
    """Delete every existing row in a Catalyst table before (re-)migrating
    it -- makes re-running this script after fixing a schema issue
    idempotent instead of requiring hand-tracking of which tables already
    succeeded in a prior partial run (this took several rounds of manual
    cleanup scripts during development before being folded in here).

    Must page through ALL rows (_zcql_all), not a single _zcql() call --
    a single call silently caps at 300 rows (see catalyst_repository.py's
    _PAGE_SIZE), which on a table with >300 existing rows (e.g. CaseMaster
    with 1,000) left the remaining rows undeleted and produced "Duplicate
    value" errors on re-insert. Confirmed live: this is exactly what
    happened on the first re-run after adding the Unit table."""
    existing = repo._zcql_all(f"SELECT ROWID FROM {table_name}")
    if not existing:
        return
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = [
            pool.submit(repo._zcql, f"DELETE FROM {table_name} WHERE ROWID = {r[table_name]['ROWID']}")
            for r in existing
        ]
        for f in as_completed(futures):
            f.result()


def migrate_table(session, repo: CatalystCaseRepository, model_cls) -> tuple[int, int, list[str]]:
    table_name = model_cls.__name__
    skip = SKIP_COLUMNS.get(table_name, set())
    remap = ROWID_REMAP.get(table_name, {})
    columns = [c.name for c in model_cls.__table__.columns if c.name not in skip]
    rows = session.query(model_cls).all()
    if not rows:
        return 0, 0, []

    _clear_table(repo, table_name)

    dicts = [_row_to_dict(r, columns) for r in rows]
    success = 0
    errors: list[str] = []

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(_insert_with_remap, repo, table_name, d, remap): d for d in dicts}
        consecutive_failures = 0
        for future in as_completed(futures):
            try:
                future.result()
                success += 1
                consecutive_failures = 0
            except Exception as exc:  # noqa: BLE001 -- collecting for a summary, not handling per-type
                consecutive_failures += 1
                # The real Catalyst error is in the response body, not
                # str(exc) -- an HTTPError's default str() is just
                # "400 Client Error: ... for url: ...", useless for
                # diagnosing *why*. Capturing the body here means a
                # failure is diagnosable from this script's own output,
                # not a separate reproduction script every time.
                resp = getattr(exc, "response", None)
                errors.append(resp.text if resp is not None else str(exc))
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    for f in futures:
                        f.cancel()
                    break

    return success, len(dicts), errors


def main():
    repo = CatalystCaseRepository()
    print(f"Migrating {len(TABLES_IN_ORDER)} tables to Catalyst Data Store (project {repo._project_id})\n")
    for model_cls in TABLES_IN_ORDER:
        name = model_cls.__name__
        # A fresh session per table, not one held open for the whole
        # run -- a long-idle Supabase pooled connection dropped mid-run
        # once already ("server closed the connection unexpectedly"),
        # unrelated to anything Catalyst-side. Short-lived sessions
        # sidestep that instead of trying to detect/retry a dead
        # connection mid-query.
        session = get_session()
        try:
            success, total, errors = migrate_table(session, repo, model_cls)
        finally:
            session.close()
        if total == 0:
            print(f"  {name}: 0 rows (nothing to migrate)")
            continue
        status = "OK" if success == total else "INCOMPLETE"
        print(f"  {name}: {success}/{total} rows inserted [{status}]")
        if errors:
            print(f"    Sample errors ({min(3, len(errors))} of {len(errors)}):")
            for e in errors[:3]:
                print(f"      - {e}")
            if success < total:
                print(f"  Aborting migration at {name} -- fix the error above before continuing.")
                sys.exit(1)


if __name__ == "__main__":
    main()
