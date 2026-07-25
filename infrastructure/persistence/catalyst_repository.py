"""
Catalyst Data Store implementation of CaseRepository -- hand-rolled OAuth +
direct ZCQL REST calls, NOT the zcatalyst_sdk.

WHY NOT THE SDK: zcatalyst_sdk.initialize() (no req=) only works inside a
deployed Catalyst Function's request context -- it unconditionally reads
Catalyst-injected headers from thread-local state and raises "Catalyst
headers are empty" otherwise (confirmed by tracing the SDK source, see
docs/PRD.md's decision log). initialize_app() avoids that but requires a
project_key/ZAID, which itself needs Catalyst Authentication configured
just to obtain. infrastructure/llm/catalyst_quickml_provider.py and
infrastructure/cache/catalyst_cache_provider.py already hit this exact
dead end and solved it by calling Catalyst's REST APIs directly with a
plain OAuth access token instead -- this file follows the same proven
pattern, reusing the shared CatalystOAuthSession from
infrastructure/catalyst_oauth.py rather than re-deriving it.

ZCQL REST shape -- the public docs page for this (docs.catalyst.zoho.com's
ZCQL "Execute Query" reference) turned out to be a JS-rendered page that
tools here could only fetch as a generic summary, and the endpoint path it
implied (`/zcql` / `/zcql/execute`) was wrong (live 404, INVALID_URL_PATTERN
both times). Ground truth instead came from reading the installed
`zcatalyst_sdk` package source directly (`zcql.py` + `_http_client.py` +
`_constants.py` in site-packages) -- that's what the SDK itself actually
calls, not a paraphrase of docs:
  POST {api-domain}/baas/v1/project/{project_id}/query
  Headers: Authorization: Zoho-oauthtoken <token>, CATALYST-ORG: <org_id>,
           Accept: application/vnd.catalyst.v2+zcql  (mandatory -- this is
           what routes the generic-looking /query path to the ZCQL handler
           specifically; confirmed by reading zcql.py's execute_query())
  Body: {"query": "<ZCQL string>"}
  Response: {"status": "success", "data": [ {"<TableName>": {...cols...}}, ... ]}
  Scope required: ZohoCatalyst.zcql.CREATE -- per Catalyst's docs this one
  scope covers SELECT/INSERT/UPDATE/DELETE all through this same endpoint,
  so writes below go through ZCQL INSERT/UPDATE statements too rather than
  the separate Data Store row-insert REST endpoint, to avoid needing a
  second OAuth scope that hasn't been confirmed by name yet.

*** CRITICAL, CONFIRMED-LIVE SCHEMA FACT -- READ BEFORE TOUCHING A QUERY ***
Most FK-named columns in this Catalyst project's console-created tables are
typed as native Catalyst "Foreign Key" relation fields, NOT plain Number
columns holding the referenced row's business key. A Foreign-Key-typed
column stores the PARENT ROW'S INTERNAL ROWID (a Catalyst-assigned bigint
like 49904000000082005), not the parent's own id column value (e.g.
CaseCategory.CaseCategoryID). This was discovered the hard way: District,
Section, and CaseMaster (built in an earlier session) all have this typing
on most of their FK columns; the two EXCEPTIONS are CaseMaster.DistrictID
and CaseMoExtraction.case_id, both plain Number columns, both because they
were created fresh mid-project after this exact problem was already
understood -- see docs/PRD.md's decision log for the full discovery story.

Practical consequence for every query below:
  - Joining/filtering through a Foreign-Key-typed column must compare
    against the PARENT table's ROWID: `JOIN CaseCategory ON
    CaseMaster.CaseCategoryID = CaseCategory.ROWID`, never
    `= CaseCategory.CaseCategoryID`.
  - CaseMaster.DistrictID is the one exception among CaseMaster's FK
    columns -- it's plain, so `JOIN District ON CaseMaster.DistrictID =
    District.DistrictID` (business key, like every other backend in this
    app) is correct there specifically.
  - CaseMoExtraction.case_id is also plain -- joins/filters against it use
    CaseMaster.CaseMasterID directly, no ROWID involved.
  - A caller passing in a business-key id (e.g. a case_id from a URL) must
    resolve it to the relevant table's ROWID via `_rowid()` below BEFORE
    using it to filter a CHILD table whose own FK column back to that
    table is Foreign-Key-typed (e.g. Victim/Accused/ArrestSurrender's
    CaseMasterID). Filtering a table by ITS OWN business-key column (e.g.
    `CaseMaster.CaseMasterID = {case_id}`) is unaffected -- that column is
    the table's own identity, never Foreign-Key-typed in this schema.
  - Confirmed ROWID-typed (live-tested): District.StateID, Section.ActCode,
    CaseMaster.{PoliceStationID, CaseCategoryID, GravityOffenceID},
    Accused.CaseMasterID, ArrestSurrender.CaseMasterID. PoliceStationID
    resolves against Unit's ROWID map (db/migrate_to_catalyst.py) --
    needed for STATION_OFFICER jurisdiction scoping, see
    _jurisdiction_where() below.
  - Confirmed PLAIN, not ROWID-typed (live-tested): CaseMaster.DistrictID,
    CaseMoExtraction.case_id, InvArrestSurrenderAccused.{ArrestSurrenderID,
    AccusedMasterID}. Pattern noticed: every plain column so far was one
    added FRESH this session (either a new column on an old table, or an
    entire new table) via a plain "int"/"bool" spec -- apparently a
    different console flow than whatever the original schema-creation
    session used for District/Section/CaseMaster/etc., which defaulted to
    Catalyst's native "Foreign Key" relation type. Correlate by *when a
    column was created*, not just by name -- don't assume a whole table's
    columns share one typing just because one of them does.
  - Assumed ROWID-typed by the above pattern (original-session columns,
    not yet each individually tested against a real row): CaseMaster.
    CrimeMinorHeadID/CaseStatusID, Victim.CaseMasterID,
    ComplainantDetails.{CaseMasterID, CasteID, ReligionID, OccupationID}.
    If migration surfaces one of these as actually-plain, fix the
    specific query below and this comment -- don't assume the whole
    pattern is wrong from one exception, that's exactly what happened
    with InvArrestSurrenderAccused after DistrictID and cost real time
    re-litigating settled columns.

Tables referenced below are confirmed to already exist in this project's
Catalyst Data Store console (checked live via `catalyst ds:export --table
<Name>`): CaseMaster, District, CrimeSubHead, CrimeHead, CaseCategory,
GravityOffence, CaseStatusMaster, Victim, Accused, ArrestSurrender, State,
Act, Section, CrimeHeadActSection, CasteMaster, ReligionMaster,
OccupationMaster, ComplainantDetails, ActSectionAssociation,
InvArrestSurrenderAccused, CaseMoExtraction, Unit. Unit was already
present in the console schema (UnitID/UnitName plus unused TypeID/
ParentUnit/NationalityID/StateID/DistrictID/Active columns, confirmed
live) but had 0 rows before this merge's migration -- see
db/migrate_to_catalyst.py.

ChargesheetDetails is deliberately NOT queried here (unlike
postgres_repository.py's get_case_timeline) -- it isn't part of the
migrated table set (unseeded in Postgres too, per README's known
limitations), so a chargesheet event branch would only ever 404 against
Data Store. get_case_timeline() below always returns zero chargesheet
events, which is the already-established "normal case" for this table,
not a new gap.

Datetime columns backing this app's "DateTime"-typed Postgres fields
(IncidentFromDate/IncidentToDate/InfoReceivedPSDate) were created as plain
Date type in the Catalyst console -- confirmed live: any time-of-day
component in the literal 400s with "datetime value expected" regardless of
format tried. _sql_value() below truncates every datetime to a date for
this reason; nothing in this app's UI needs sub-day precision anyway.

Known Catalyst dev-environment limits: 5,000 rows/table, 25,000
rows/project. db/migrate_to_catalyst.py's dataset (~8,300 rows total, 1,000
rows max in any one table) fits comfortably, no trimming needed.
"""
import json
import os
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

import requests
from dotenv import load_dotenv

from api.middleware.auth import OfficerContext
from domain.interfaces.case_repository import CaseRepository
from infrastructure.catalyst_oauth import CatalystOAuthSession

load_dotenv()

_API_BASE = "https://api.catalyst.zoho.in"


def _risk_tier(case_count: int) -> str:
    """Same v1 thresholds as postgres_repository.py -- keep these two in
    sync if either changes, there's no shared constant on purpose (small
    enough not to be worth an import just for two numbers)."""
    if case_count >= 5:
        return "high"
    if case_count >= 3:
        return "medium"
    return "low"


def _esc(value: str) -> str:
    """Escape a string for interpolation into a ZCQL query string. The
    ZCQL REST endpoint takes one raw query string, not bind parameters
    (the exact bind-parameter syntax for this API isn't confirmed) --
    this is the minimum defense-in-depth every interpolated string gets:
    doubling embedded single quotes, the standard SQL escape, so a value
    containing a quote can't break out of the string literal it's placed
    in. Every filter/name value below goes through this before being put
    in a query; integer ids go through int() instead (raises ValueError
    on anything non-numeric rather than ever reaching the query string)."""
    return value.replace("'", "''")


def _sql_value(value: Any) -> str:
    """Render a Python value as a ZCQL literal for INSERT/UPDATE
    statements. None -> NULL; bool -> true/false; numbers (including
    Decimal, e.g. CaseMaster.latitude/longitude via SQLAlchemy's Numeric)
    unquoted; dates/datetimes -> quoted date-only literal (see module
    docstring on why datetimes are truncated); everything else quoted
    +escaped as a string."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, Decimal)):
        return str(value)
    if isinstance(value, (datetime, date)):
        return f"'{value.strftime('%Y-%m-%d')}'"
    return f"'{_esc(str(value))}'"


class CatalystCaseRepository(CaseRepository):

    def __init__(self):
        self._oauth = CatalystOAuthSession()
        # Not "CATALYST_PROJECT_ID" -- AppSail's console env-var UI
        # rejects any key containing CATALYST/ZOHO/QUICKML as a reserved
        # word, confirmed live.
        self._project_id = os.environ["VETRO_PROJECT_ID"]
        self._zcql_url = f"{_API_BASE}/baas/v1/project/{self._project_id}/query"
        self._district_by_id: dict[int, str] | None = None
        self._district_by_name: dict[str, int] | None = None
        self._all_accused_cache: list[dict[str, Any]] | None = None
        self._occupation_by_id: dict[int, str] | None = None
        self._unit_by_name: dict[str, int] | None = None

    def _district_maps(self) -> tuple[dict[int, str], dict[str, int]]:
        """CaseMaster.DistrictID is a plain business-key column, not a
        declared Catalyst relationship (see module docstring) -- ZCQL
        rejects any JOIN between two tables with no declared relationship
        ("No relationship between tables District and CaseMaster",
        confirmed live), so District lookups are done here in Python
        instead, cached for the life of this repository instance (31
        districts, effectively static within a request)."""
        if self._district_by_id is None:
            rows = self._zcql_all("SELECT DistrictID, DistrictName FROM District")
            self._district_by_id = {
                int(r["District"]["DistrictID"]): r["District"]["DistrictName"] for r in rows
            }
            self._district_by_name = {v: k for k, v in self._district_by_id.items()}
        return self._district_by_id, self._district_by_name

    def _unit_maps(self) -> dict[str, int]:
        """UnitName -> Unit's Catalyst ROWID, cached -- needed to resolve a
        STATION_OFFICER's jurisdiction_id (a station name) to
        CaseMaster.PoliceStationID's stored value for _jurisdiction_where()
        below. Maps to ROWID, not UnitID -- PoliceStationID is confirmed
        Foreign-Key-typed (see module docstring), so it stores the parent
        Unit row's ROWID, not its business-key UnitID. Live-tested: mapping
        to UnitID here silently returned zero rows for every station,
        including valid ones, rather than raising -- an unresolvable
        jurisdiction and a wrong-typed comparison both look identical
        (empty results) from the caller's side, which is exactly why this
        got caught by testing a KNOWN-valid station, not just a bogus one."""
        if self._unit_by_name is None:
            rows = self._zcql_all("SELECT ROWID, UnitName FROM Unit")
            self._unit_by_name = {r["Unit"]["UnitName"]: int(r["Unit"]["ROWID"]) for r in rows}
        return self._unit_by_name

    def _jurisdiction_where(self, officer: OfficerContext | None) -> str | None:
        """ZCQL equivalent of postgres_repository.py's
        _apply_jurisdiction_scope() -- returns a raw CaseMaster-scoped WHERE
        condition (no leading AND/WHERE) restricting results to the
        officer's jurisdiction, or None for unrestricted access (STATE_DGP,
        or no officer -- e.g. an internal/migration caller).

        An unresolvable jurisdiction name (station/district not found in
        the lookup) returns a condition that matches nothing rather than
        silently falling back to unrestricted access -- a wrong jurisdiction
        name must never leak other jurisdictions' cases."""
        if officer is None or officer.role == "STATE_DGP":
            return None
        if officer.role == "DISTRICT_SP":
            _, district_by_name = self._district_maps()
            district_id = district_by_name.get(officer.jurisdiction_id)
            if district_id is None:
                return "CaseMaster.CaseMasterID = -1"
            return f"CaseMaster.DistrictID = {district_id}"
        # STATION_OFFICER
        unit_id = self._unit_maps().get(officer.jurisdiction_id)
        if unit_id is None:
            return "CaseMaster.CaseMasterID = -1"
        return f"CaseMaster.PoliceStationID = {unit_id}"

    def _zcql(self, query: str) -> list[dict[str, Any]]:
        resp = requests.post(
            self._zcql_url,
            headers={
                **self._oauth.auth_headers(),
                "Content-Type": "application/json",
                "Accept": "application/vnd.catalyst.v2+zcql",
            },
            json={"query": query},
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json().get("data", [])

    _PAGE_SIZE = 300  # confirmed live: ZCQL silently caps any query at 300
    # rows regardless of an unbounded SELECT or an explicit LIMIT above 300
    # (LIMIT 500 outright 400s) -- pagination is via LIMIT <1-indexed
    # offset>,<count>, confirmed live against a 1,000-row table.

    def _zcql_all(self, base_query: str, max_rows: int | None = None) -> list[dict[str, Any]]:
        """Like _zcql(), but pages through ALL matching rows rather than
        silently truncating at 300 -- for queries with no natural cap of
        their own (e.g. get_cases_for_map's default 5,000-row limit, or a
        GROUP BY whose distinct-value count isn't bounded by this app's
        small lookup tables). `base_query` must not already contain its
        own LIMIT clause."""
        results: list[dict[str, Any]] = []
        offset = 1
        while True:
            page = self._zcql(f"{base_query} LIMIT {offset},{self._PAGE_SIZE}")
            results.extend(page)
            if max_rows is not None and len(results) >= max_rows:
                return results[:max_rows]
            if len(page) < self._PAGE_SIZE:
                return results
            offset += self._PAGE_SIZE

    def _insert(self, table: str, data: dict[str, Any]) -> dict[str, Any]:
        """INSERT one row via ZCQL, return the inserted row payload
        (includes ROWID) as returned by Catalyst. Callers are responsible
        for pre-resolving any Foreign-Key-typed column's value to the
        parent's ROWID first (see module docstring) -- this method has no
        way to know which columns of an arbitrary table need that."""
        cols = ", ".join(data.keys())
        vals = ", ".join(_sql_value(v) for v in data.values())
        result = self._zcql(f"INSERT INTO {table} ({cols}) VALUES ({vals})")
        if not result:
            raise RuntimeError(f"INSERT into {table} returned no result row")
        return result[0][table]

    def _rowid(self, table: str, id_col: str, id_val: Any) -> int:
        """Resolve a table's own business-key value to its Catalyst ROWID
        -- needed wherever a caller has a business-key id (e.g. a case_id
        from a URL) but must filter a CHILD table whose FK column back to
        `table` is Foreign-Key-typed (see module docstring). Raises if no
        matching row exists, rather than letting a bad id silently
        resolve to no rows further down."""
        id_val = int(id_val)
        rows = self._zcql(f"SELECT ROWID FROM {table} WHERE {id_col} = {id_val}")
        if not rows:
            raise ValueError(f"{table} with {id_col}={id_val} not found")
        return int(rows[0][table]["ROWID"])

    @staticmethod
    def _count_value(row: dict[str, Any]) -> int:
        """ZCQL's aggregate result key is the literal expression string
        (e.g. "COUNT(CaseMasterID)"), not a fixed alias -- match on
        startswith("COUNT") rather than hardcoding the exact key per
        query, same defensive approach the first draft of this file used."""
        return int(next(v for k, v in row.items() if k.upper().startswith("COUNT")))

    # ------------------------------------------------------------------

    def get_total_case_count(self, officer: OfficerContext | None = None) -> int:
        query = "SELECT COUNT(CaseMasterID) FROM CaseMaster"
        jurisdiction = self._jurisdiction_where(officer)
        if jurisdiction:
            query += f" WHERE {jurisdiction}"
        result = self._zcql(query)
        if not result:
            return 0
        row = result[0]["CaseMaster"]
        return int(next(iter(row.values()), 0))

    def get_accused_list(self, limit: int = 50, officer: OfficerContext | None = None) -> list[dict[str, Any]]:
        limit = int(limit)
        query = """
            SELECT Accused.AccusedName, Accused.AgeYear, Accused.GenderID,
                   CaseMaster.CrimeNo, CrimeSubHead.CrimeHeadName,
                   CaseStatusMaster.CaseStatusName
            FROM Accused
            JOIN CaseMaster ON Accused.CaseMasterID = CaseMaster.ROWID
            JOIN CrimeSubHead ON CaseMaster.CrimeMinorHeadID = CrimeSubHead.ROWID
            JOIN CaseStatusMaster ON CaseMaster.CaseStatusID = CaseStatusMaster.ROWID
        """
        jurisdiction = self._jurisdiction_where(officer)
        if jurisdiction:
            query += f" WHERE {jurisdiction}"
        query += " ORDER BY CaseMaster.CrimeRegisteredDate DESC"
        # _zcql_all, not a single LIMIT clause -- ZCQL caps any one query
        # at 300 rows regardless of the LIMIT requested (see _zcql_all's
        # docstring), so a caller-requested limit above that would
        # otherwise silently truncate.
        rows = self._zcql_all(query, max_rows=limit)
        return [
            {
                "accused_name": r["Accused"]["AccusedName"],
                "age": r["Accused"]["AgeYear"],
                "gender": r["Accused"]["GenderID"],
                "crime_no": r["CaseMaster"]["CrimeNo"],
                "crime_type": r["CrimeSubHead"]["CrimeHeadName"],
                "case_status": r["CaseStatusMaster"]["CaseStatusName"],
            }
            for r in rows
        ]

    def get_case_by_id(self, case_id: int, officer: OfficerContext | None = None) -> dict[str, Any] | None:
        case_id = int(case_id)
        # District is deliberately NOT joined here -- ZCQL caps queries at
        # 4 JOINs ("More than 4 joins are not allowed", confirmed live)
        # and District has no declared relationship to CaseMaster anyway
        # (see _district_maps' docstring), so it'd be invalid even under
        # the cap. DistrictID is resolved via the cached Python-side map
        # instead, keeping this at exactly 4 real joins.
        query = f"""
            SELECT CaseMaster.CaseMasterID, CaseMaster.CrimeNo, CaseMaster.CrimeRegisteredDate,
                   CaseMaster.DistrictID, CrimeSubHead.CrimeHeadName, CaseCategory.LookupValue,
                   GravityOffence.LookupValue, CaseStatusMaster.CaseStatusName,
                   CaseMaster.latitude, CaseMaster.longitude, CaseMaster.BriefFacts
            FROM CaseMaster
            JOIN CrimeSubHead ON CaseMaster.CrimeMinorHeadID = CrimeSubHead.ROWID
            JOIN CaseCategory ON CaseMaster.CaseCategoryID = CaseCategory.ROWID
            JOIN GravityOffence ON CaseMaster.GravityOffenceID = GravityOffence.ROWID
            JOIN CaseStatusMaster ON CaseMaster.CaseStatusID = CaseStatusMaster.ROWID
            WHERE CaseMaster.CaseMasterID = {case_id}
        """
        jurisdiction = self._jurisdiction_where(officer)
        if jurisdiction:
            query += f" AND {jurisdiction}"
        result = self._zcql(query)
        if not result:
            return None
        row = result[0]
        cm = row["CaseMaster"]
        district_by_id, _ = self._district_maps()
        return {
            "case_id": cm["CaseMasterID"], "crime_no": cm["CrimeNo"], "date": str(cm["CrimeRegisteredDate"]),
            "district": district_by_id.get(int(cm["DistrictID"])) if cm.get("DistrictID") else None,
            "crime_type": row["CrimeSubHead"]["CrimeHeadName"],
            "category": row["CaseCategory"]["LookupValue"],
            "gravity": row["GravityOffence"]["LookupValue"],
            "status": row["CaseStatusMaster"]["CaseStatusName"],
            "lat": float(cm["latitude"]) if cm.get("latitude") else None,
            "lng": float(cm["longitude"]) if cm.get("longitude") else None,
            "brief": cm.get("BriefFacts"),
        }

    def get_district_counts(self, officer: OfficerContext | None = None) -> list[dict[str, Any]]:
        # No JOIN to District -- see _district_maps' docstring (no
        # declared relationship, ZCQL rejects it outright). Group by the
        # plain DistrictID and map names in Python instead.
        query = "SELECT CaseMaster.DistrictID, COUNT(CaseMaster.CaseMasterID) FROM CaseMaster"
        jurisdiction = self._jurisdiction_where(officer)
        if jurisdiction:
            query += f" WHERE {jurisdiction}"
        query += " GROUP BY CaseMaster.DistrictID"
        result = self._zcql_all(query)
        district_by_id, _ = self._district_maps()
        counts = [
            {"district": district_by_id.get(int(r["CaseMaster"]["DistrictID"])), "count": self._count_value(r["CaseMaster"])}
            for r in result
        ]
        counts.sort(key=lambda c: c["count"], reverse=True)
        return counts

    def get_crime_type_counts(
        self, district: str | None = None, officer: OfficerContext | None = None
    ) -> list[dict[str, Any]]:
        query = """
            SELECT CrimeSubHead.CrimeHeadName, COUNT(CaseMaster.CaseMasterID)
            FROM CaseMaster
            JOIN CrimeSubHead ON CaseMaster.CrimeMinorHeadID = CrimeSubHead.ROWID
        """
        wheres = []
        if district:
            # District filter resolved to its plain DistrictID and
            # applied directly to CaseMaster -- no JOIN to District (see
            # _district_maps' docstring).
            _, district_by_name = self._district_maps()
            district_id = district_by_name.get(district)
            if district_id is None:
                return []
            wheres.append(f"CaseMaster.DistrictID = {district_id}")
        jurisdiction = self._jurisdiction_where(officer)
        if jurisdiction:
            wheres.append(jurisdiction)
        if wheres:
            query += " WHERE " + " AND ".join(wheres)
        query += " GROUP BY CrimeSubHead.CrimeHeadName ORDER BY COUNT(CaseMaster.CaseMasterID) DESC"

        result = self._zcql(query)
        return [
            {"crime_type": r["CrimeSubHead"]["CrimeHeadName"], "count": self._count_value(r["CaseMaster"])}
            for r in result
        ]

    def get_monthly_trend(
        self, district: str | None = None, crime_type: str | None = None,
        officer: OfficerContext | None = None
    ) -> list[dict[str, Any]]:
        # Collapsed to YYYY-MM in Python rather than relying on a ZCQL
        # date-truncation function, whose exact name/behavior isn't
        # confirmed -- same caution the prior draft of this file used.
        query = """
            SELECT CaseMaster.CrimeRegisteredDate, COUNT(CaseMaster.CaseMasterID)
            FROM CaseMaster
        """
        joins = []
        wheres = []
        if district:
            # No JOIN to District -- resolved to plain DistrictID instead
            # (see _district_maps' docstring).
            _, district_by_name = self._district_maps()
            district_id = district_by_name.get(district)
            if district_id is None:
                return []
            wheres.append(f"CaseMaster.DistrictID = {district_id}")
        if crime_type:
            joins.append("JOIN CrimeSubHead ON CaseMaster.CrimeMinorHeadID = CrimeSubHead.ROWID")
            wheres.append(f"CrimeSubHead.CrimeHeadName = '{_esc(crime_type)}'")
        jurisdiction = self._jurisdiction_where(officer)
        if jurisdiction:
            wheres.append(jurisdiction)
        query += " " + " ".join(joins)
        if wheres:
            query += " WHERE " + " AND ".join(wheres)
        query += " GROUP BY CaseMaster.CrimeRegisteredDate ORDER BY CaseMaster.CrimeRegisteredDate"

        # _zcql_all: one row per distinct CrimeRegisteredDate, which with
        # ~1,000 seeded cases can plausibly exceed ZCQL's 300-row page cap.
        result = self._zcql_all(query)
        monthly: dict[str, int] = {}
        for r in result:
            cm = r["CaseMaster"]
            date_str = cm["CrimeRegisteredDate"]
            month = str(date_str)[:7]
            monthly[month] = monthly.get(month, 0) + self._count_value(cm)
        return [{"month": m, "count": c} for m, c in sorted(monthly.items())]

    def get_cases_for_map(
        self, limit: int = 5000, crime_type: str | None = None
    ) -> list[dict[str, Any]]:
        records = self.get_hotspot_records(limit=limit, crime_type=crime_type)
        return [
            {
                "case_id": record["case_id"],
                "lat": record["lat"],
                "lng": record["lng"],
                "crime_type": record["crime_type"],
                "date": str(record["crime_registered_date"]),
            }
            for record in records
        ]

    def get_hotspot_records(
        self,
        *,
        limit: int = 5000,
        crime_type: str | None = None,
        incident_start: datetime | None = None,
        incident_end: datetime | None = None,
        registered_start: date | None = None,
        registered_end: date | None = None,
        officer: OfficerContext | None = None,
    ) -> list[dict[str, Any]]:
        """New in the upstream merge (api/services/hotspot_intelligence.py) --
        reimplemented here against this file's own proven ZCQL patterns
        (hand-rolled REST via _zcql_all, ROWID-aware CrimeSubHead join,
        Python-side jurisdiction scoping) rather than the original PR's
        zcatalyst_sdk-based draft, which hits the same request-scope dead
        end already solved elsewhere in this file (see module docstring)."""
        limit = int(limit)
        wheres = [
            "CaseMaster.latitude IS NOT NULL",
            "CaseMaster.longitude IS NOT NULL",
        ]
        if crime_type:
            wheres.append(f"CrimeSubHead.CrimeHeadName = '{_esc(crime_type)}'")
        if incident_start:
            wheres.append(f"CaseMaster.IncidentFromDate >= {_sql_value(incident_start)}")
        if incident_end:
            wheres.append(f"CaseMaster.IncidentFromDate < {_sql_value(incident_end)}")
        if registered_start:
            wheres.append(f"CaseMaster.CrimeRegisteredDate >= {_sql_value(registered_start)}")
        if registered_end:
            wheres.append(f"CaseMaster.CrimeRegisteredDate < {_sql_value(registered_end)}")
        jurisdiction = self._jurisdiction_where(officer)
        if jurisdiction:
            wheres.append(jurisdiction)

        order_column = (
            "CaseMaster.IncidentFromDate"
            if incident_start or incident_end
            else "CaseMaster.CrimeRegisteredDate"
        )
        query = f"""
            SELECT CaseMaster.CaseMasterID, CaseMaster.latitude, CaseMaster.longitude,
                   CaseMaster.CrimeMajorHeadID, CaseMaster.IncidentFromDate,
                   CaseMaster.CrimeRegisteredDate, CrimeSubHead.CrimeHeadName
            FROM CaseMaster
            JOIN CrimeSubHead ON CaseMaster.CrimeMinorHeadID = CrimeSubHead.ROWID
            WHERE {' AND '.join(wheres)}
            ORDER BY {order_column} DESC
        """
        # _zcql_all: the default limit (5,000) far exceeds ZCQL's 300-row
        # page cap, and this is exactly the query the hotspot map relies
        # on to plot every case -- a single-page _zcql() call here would
        # have silently shown only 300 of ~1,000 seeded cases.
        rows = self._zcql_all(query, max_rows=limit)
        return [
            {
                "case_id": row["CaseMaster"]["CaseMasterID"],
                "lat": float(row["CaseMaster"]["latitude"]),
                "lng": float(row["CaseMaster"]["longitude"]),
                "crime_type": row["CrimeSubHead"]["CrimeHeadName"],
                "crime_major_head_id": row["CaseMaster"].get("CrimeMajorHeadID"),
                "incident_from_date": row["CaseMaster"].get("IncidentFromDate"),
                "crime_registered_date": row["CaseMaster"].get("CrimeRegisteredDate"),
            }
            for row in rows
        ]

    def _all_accused(self) -> list[dict[str, Any]]:
        """All Accused rows (AccusedMasterID/AccusedName/CaseMasterID),
        cached for this repository instance's lifetime. ZCQL does not
        support LOWER()/TRIM() at all -- confirmed live ("The function
        you have used is not supported") -- so every case-insensitive/
        trimmed name match or grouping this app does (cross-case links,
        repeat-offender detection) happens here in Python instead of in
        the query. 1,378 rows in the current dataset; cheap to hold in
        memory rather than re-fetching per call within one request."""
        if self._all_accused_cache is None:
            rows = self._zcql_all("SELECT AccusedMasterID, AccusedName, CaseMasterID FROM Accused")
            self._all_accused_cache = [r["Accused"] for r in rows]
        return self._all_accused_cache

    def _cases_by_rowid(self, case_rowids: set[int]) -> dict[int, dict[str, Any]]:
        """Fetch case summary fields (crime_no, district, crime_type,
        date) for a set of CaseMaster ROWIDs in one query, keyed by ROWID
        -- the natural key here since callers (get_cross_case_links,
        get_repeat_offender_network, get_investigative_leads) all start
        from Accused.CaseMasterID values, which store the parent's ROWID
        (see module docstring), not its business CaseMasterID. District
        resolved via the Python-side map (see _district_maps)."""
        if not case_rowids:
            return {}
        rowid_list = ", ".join(str(r) for r in case_rowids)
        rows = self._zcql(f"""
            SELECT CaseMaster.ROWID, CaseMaster.CaseMasterID, CaseMaster.CrimeNo, CaseMaster.DistrictID,
                   CrimeSubHead.CrimeHeadName, CaseMaster.CrimeRegisteredDate
            FROM CaseMaster
            JOIN CrimeSubHead ON CaseMaster.CrimeMinorHeadID = CrimeSubHead.ROWID
            WHERE CaseMaster.ROWID IN ({rowid_list})
            ORDER BY CaseMaster.CrimeRegisteredDate DESC
        """)
        district_by_id, _ = self._district_maps()
        return {
            int(r["CaseMaster"]["ROWID"]): {
                "case_id": r["CaseMaster"]["CaseMasterID"], "crime_no": r["CaseMaster"]["CrimeNo"],
                "district": district_by_id.get(int(r["CaseMaster"]["DistrictID"])) if r["CaseMaster"].get("DistrictID") else None,
                "crime_type": r["CrimeSubHead"]["CrimeHeadName"],
                "date": str(r["CaseMaster"]["CrimeRegisteredDate"]),
            }
            for r in rows
        }

    def _cross_case_counts(self, accused_names: list[str]) -> dict[str, int]:
        """Shared by get_case_network()/get_repeat_offender_network(): for
        each given (already lower/trimmed) name, how many distinct cases
        it appears in."""
        if not accused_names:
            return {}
        target = set(accused_names)
        case_sets: dict[str, set[int]] = {}
        for av in self._all_accused():
            norm = av["AccusedName"].strip().lower()
            if norm in target:
                case_sets.setdefault(norm, set()).add(int(av["CaseMasterID"]))
        return {name: len(cases) for name, cases in case_sets.items()}

    def get_case_network(self, case_id: int) -> dict[str, Any]:
        case_id = int(case_id)
        case_rowid = self._rowid("CaseMaster", "CaseMasterID", case_id)

        victims = self._zcql(
            f"SELECT VictimMasterID, VictimName, AgeYear, GenderID FROM Victim "
            f"WHERE CaseMasterID = {case_rowid}"
        )
        accused = self._zcql(
            f"SELECT AccusedMasterID, AccusedName, AgeYear, GenderID FROM Accused "
            f"WHERE CaseMasterID = {case_rowid}"
        )
        accused_names = [a["Accused"]["AccusedName"].strip().lower() for a in accused]
        cross_case_counts = self._cross_case_counts(accused_names)

        nodes = [{"id": f"case_{case_id}", "label": f"Case {case_id}", "type": "case"}]
        edges = []
        for v in victims:
            vv = v["Victim"]
            vid = vv["VictimMasterID"]
            nodes.append({
                "id": f"victim_{vid}", "label": vv["VictimName"], "type": "victim",
                "age": vv.get("AgeYear"), "gender": vv.get("GenderID"),
            })
            edges.append({"source": f"case_{case_id}", "target": f"victim_{vid}"})
        for a in accused:
            av = a["Accused"]
            aid = av["AccusedMasterID"]
            case_count = cross_case_counts.get(av["AccusedName"].strip().lower(), 1)
            nodes.append({
                "id": f"accused_{aid}", "label": av["AccusedName"], "type": "accused",
                "age": av.get("AgeYear"), "gender": av.get("GenderID"),
                "cross_case": case_count >= 2,
                "case_count": case_count,
            })
            edges.append({"source": f"case_{case_id}", "target": f"accused_{aid}"})

        # One arrest EVENT can cover multiple accused (joint raids) --
        # two-hop query (ArrestSurrender -> InvArrestSurrenderAccused),
        # mirroring postgres_repository.py's junction-table walk.
        # InvArrestSurrenderAccused's ArrestSurrenderID/AccusedMasterID are
        # confirmed live to be plain Number columns (not Foreign-Key-typed
        # like most of this schema) -- this whole table was created fresh
        # this session with a plain "int" spec, unlike District/CaseMaster/
        # etc. from the original schema-creation session. So business-key
        # values work directly here, no ROWID resolution needed.
        arrests = self._zcql(
            f"SELECT ArrestSurrenderID, ArrestSurrenderDate FROM ArrestSurrender "
            f"WHERE CaseMasterID = {case_rowid}"
        )
        for ar in arrests:
            arv = ar["ArrestSurrender"]
            arrest_id = int(arv["ArrestSurrenderID"])
            arrest_date = arv["ArrestSurrenderDate"]
            nodes.append({
                "id": f"arrest_{arrest_id}",
                "label": f"Arrest {arrest_date}",
                "type": "arrest_event",
            })
            edges.append({
                "source": f"arrest_{arrest_id}",
                "target": f"case_{case_id}",
                "label": "arrest event for",
            })
            links = self._zcql(
                f"SELECT AccusedMasterID, IsAccused FROM InvArrestSurrenderAccused "
                f"WHERE ArrestSurrenderID = {arrest_id}"
            )
            for link in links:
                lv = link["InvArrestSurrenderAccused"]
                edges.append({
                    "source": f"accused_{lv['AccusedMasterID']}",
                    "target": f"arrest_{arrest_id}",
                    "label": "primary" if lv["IsAccused"] else "co-arrested",
                })

        case_summary = self.get_case_by_id(case_id)
        mo = self.get_mo_extraction(case_id)
        brief = (case_summary or {}).get("brief") or ""
        case_context = {
            "crime_type": (case_summary or {}).get("crime_type"),
            "district": (case_summary or {}).get("district"),
            "date": (case_summary or {}).get("date"),
            "brief": brief[:200] + ("..." if len(brief) > 200 else ""),
            "mo_summary": mo["mo_summary"] if mo else None,
            "keywords": mo["keywords"] if mo else [],
        }
        return {"nodes": nodes, "edges": edges, "case_context": case_context}

    def insert_case(self, case_data: dict[str, Any]) -> int:
        """Caller must pre-resolve any Foreign-Key-typed column (e.g.
        CaseCategoryID/GravityOffenceID/CrimeMinorHeadID/CaseStatusID) to
        the parent's ROWID via _rowid() before calling this -- see module
        docstring. Not currently called by any live route; kept
        interface-compatible for seed/migration use."""
        row = self._insert("CaseMaster", case_data)
        return int(row["CaseMasterID"])

    def get_cross_case_links(self, accused_name: str) -> dict[str, Any]:
        # Matching done in Python, not via a ZCQL LOWER(TRIM()) filter --
        # see _all_accused()'s docstring for why.
        norm = accused_name.strip().lower()
        matches = [av for av in self._all_accused() if av["AccusedName"].strip().lower() == norm]
        if not matches:
            return {"accused_name": accused_name, "cases": [], "match_count": 0, "match_basis": "name"}
        case_rowids = {int(av["CaseMasterID"]) for av in matches}
        cases = sorted(self._cases_by_rowid(case_rowids).values(), key=lambda c: c["date"], reverse=True)
        return {
            "accused_name": matches[0]["AccusedName"], "cases": cases,
            "match_count": len(cases), "match_basis": "name",
        }

    def get_repeat_offender_network(self, min_case_count: int = 2) -> list[dict[str, Any]]:
        # Grouped in Python, not via ZCQL GROUP BY LOWER(TRIM())/HAVING --
        # see _all_accused()'s docstring for why.
        min_case_count = int(min_case_count)
        grouped: dict[str, dict[str, Any]] = {}
        for av in self._all_accused():
            norm = av["AccusedName"].strip().lower()
            g = grouped.setdefault(norm, {"display_name": av["AccusedName"], "case_rowids": set()})
            g["case_rowids"].add(int(av["CaseMasterID"]))

        result: list[dict[str, Any]] = []
        for g in grouped.values():
            case_count = len(g["case_rowids"])
            if case_count < min_case_count:
                continue
            cases = sorted(self._cases_by_rowid(g["case_rowids"]).values(), key=lambda c: c["date"], reverse=True)
            if not cases:
                continue
            result.append({
                "accused_name": g["display_name"],
                "case_count": case_count,
                "cases": cases,
                "risk_tier": _risk_tier(case_count),
            })
        result.sort(key=lambda g: g["case_count"], reverse=True)
        return result

    def get_case_timeline(self, case_id: int) -> list[dict[str, Any]]:
        case_id = int(case_id)
        result = self._zcql(
            f"SELECT CrimeRegisteredDate, IncidentFromDate, IncidentToDate, InfoReceivedPSDate "
            f"FROM CaseMaster WHERE CaseMasterID = {case_id}"
        )
        if not result:
            return []
        cm = result[0]["CaseMaster"]

        events: list[dict[str, Any]] = []
        if cm.get("CrimeRegisteredDate"):
            events.append({"date": str(cm["CrimeRegisteredDate"]), "label": "Case registered", "type": "registered"})
        if cm.get("IncidentFromDate"):
            events.append({"date": str(cm["IncidentFromDate"]), "label": "Incident start", "type": "incident_start"})
        if cm.get("IncidentToDate"):
            events.append({"date": str(cm["IncidentToDate"]), "label": "Incident end", "type": "incident_end"})
        if cm.get("InfoReceivedPSDate"):
            events.append({
                "date": str(cm["InfoReceivedPSDate"]), "label": "Info received at police station",
                "type": "info_received",
            })

        case_rowid = self._rowid("CaseMaster", "CaseMasterID", case_id)
        arrests = self._zcql(
            f"SELECT ArrestSurrenderDate FROM ArrestSurrender WHERE CaseMasterID = {case_rowid}"
        )
        for ar in arrests:
            arrest_date = ar["ArrestSurrender"].get("ArrestSurrenderDate")
            if arrest_date:
                events.append({"date": str(arrest_date), "label": "Arrest/surrender", "type": "arrest"})

        # No ChargesheetDetails table in Data Store (unseeded in Postgres
        # too, see module docstring) -- zero chargesheet events is the
        # already-established normal case, not a gap introduced here.

        events.sort(key=lambda e: e["date"])
        return events

    def get_investigative_leads(self, case_id: int) -> dict[str, Any]:
        case_id = int(case_id)
        case = self._zcql(
            f"SELECT DistrictID, CrimeMinorHeadID FROM CaseMaster WHERE CaseMasterID = {case_id}"
        )
        if not case:
            return {"case_id": case_id, "cross_case_links": [], "similar_open_cases": []}
        cm = case[0]["CaseMaster"]
        district_id = cm["DistrictID"]  # plain business key (DistrictID is the one non-ROWID FK column)
        crime_sub_head_id = cm["CrimeMinorHeadID"]  # this is CrimeSubHead's ROWID, reused directly below --
        # comparing CaseMaster's own stored value to itself across rows needs no further resolution.

        case_rowid = self._rowid("CaseMaster", "CaseMasterID", case_id)
        accused_rows = self._zcql(f"SELECT AccusedName FROM Accused WHERE CaseMasterID = {case_rowid}")
        accused_names = {a["Accused"]["AccusedName"].strip().lower() for a in accused_rows}

        # Matching + District resolution done in Python -- see
        # _all_accused()/_district_maps()'s docstrings for why (no
        # LOWER/TRIM support, no declared District relationship).
        cross_case_links: list[dict[str, Any]] = []
        if accused_names:
            matches = [
                av for av in self._all_accused()
                if av["AccusedName"].strip().lower() in accused_names
                and int(av["CaseMasterID"]) != case_rowid
            ]
            if matches:
                case_rowids = {int(av["CaseMasterID"]) for av in matches}
                cases_by_rowid = self._cases_by_rowid(case_rowids)
                for av in matches:
                    case_info = cases_by_rowid.get(int(av["CaseMasterID"]))
                    if not case_info:
                        continue
                    cross_case_links.append({"accused_name": av["AccusedName"], **case_info})
                cross_case_links.sort(key=lambda c: c["date"], reverse=True)

        rows = self._zcql(f"""
            SELECT CaseMaster.CaseMasterID, CaseMaster.CrimeNo,
                   CrimeSubHead.CrimeHeadName, CaseMaster.CrimeRegisteredDate,
                   CaseStatusMaster.CaseStatusName
            FROM CaseMaster
            JOIN CrimeSubHead ON CaseMaster.CrimeMinorHeadID = CrimeSubHead.ROWID
            JOIN CaseStatusMaster ON CaseMaster.CaseStatusID = CaseStatusMaster.ROWID
            WHERE CaseMaster.DistrictID = {int(district_id)}
              AND CaseMaster.CrimeMinorHeadID = {int(crime_sub_head_id)}
              AND CaseStatusMaster.CaseStatusName IN ('Under Investigation', 'Undetected')
              AND CaseMaster.CaseMasterID != {case_id}
            ORDER BY CaseMaster.CrimeRegisteredDate DESC
            LIMIT 10
        """)
        district_by_id, _ = self._district_maps()
        similar_open_cases = [
            {
                "case_id": r["CaseMaster"]["CaseMasterID"], "crime_no": r["CaseMaster"]["CrimeNo"],
                "district": district_by_id.get(int(district_id)), "crime_type": r["CrimeSubHead"]["CrimeHeadName"],
                "date": str(r["CaseMaster"]["CrimeRegisteredDate"]), "status": r["CaseStatusMaster"]["CaseStatusName"],
            }
            for r in rows
        ]

        return {"case_id": case_id, "cross_case_links": cross_case_links, "similar_open_cases": similar_open_cases}

    def get_sociological_breakdown(self, crime_type: str | None = None) -> list[dict[str, Any]]:
        # LEFT JOIN since Caste/Religion/Occupation are optional FKs on
        # ComplainantDetails -- ZCQL's LEFT JOIN support isn't confirmed,
        # flagged here rather than assumed.
        # OccupationMaster deliberately NOT joined here -- ZCQL caps
        # queries at 4 JOINs ("More than 4 joins are not allowed",
        # confirmed live) and this query already needs CaseMaster +
        # CrimeSubHead + CasteMaster + ReligionMaster. OccupationID is
        # grouped/selected raw and mapped to a name in Python via a
        # cached lookup instead (9 rows, trivial to hold in memory).
        if self._occupation_by_id is None:
            occ_rows = self._zcql_all("SELECT OccupationID, OccupationName FROM OccupationMaster")
            self._occupation_by_id = {
                int(r["OccupationMaster"]["OccupationID"]): r["OccupationMaster"]["OccupationName"] for r in occ_rows
            }

        query = """
            SELECT CasteMaster.caste_master_name, ReligionMaster.ReligionName,
                   ComplainantDetails.OccupationID, CrimeSubHead.CrimeHeadName,
                   COUNT(ComplainantDetails.ComplainantID)
            FROM ComplainantDetails
            JOIN CaseMaster ON ComplainantDetails.CaseMasterID = CaseMaster.ROWID
            JOIN CrimeSubHead ON CaseMaster.CrimeMinorHeadID = CrimeSubHead.ROWID
            LEFT JOIN CasteMaster ON ComplainantDetails.CasteID = CasteMaster.ROWID
            LEFT JOIN ReligionMaster ON ComplainantDetails.ReligionID = ReligionMaster.ROWID
        """
        if crime_type:
            query += f" WHERE CrimeSubHead.CrimeHeadName = '{_esc(crime_type)}'"
        query += """
            GROUP BY CasteMaster.caste_master_name, ReligionMaster.ReligionName,
                     ComplainantDetails.OccupationID, CrimeSubHead.CrimeHeadName
            ORDER BY COUNT(ComplainantDetails.ComplainantID) DESC
        """
        # _zcql_all: caste x religion x occupation x crime_type combos
        # could plausibly exceed 300 distinct groups at full dataset scale.
        rows = self._zcql_all(query)
        return [
            {
                "caste": r.get("CasteMaster", {}).get("caste_master_name"),
                "religion": r.get("ReligionMaster", {}).get("ReligionName"),
                "occupation": (
                    self._occupation_by_id.get(int(r["ComplainantDetails"]["OccupationID"]))
                    if r["ComplainantDetails"].get("OccupationID") else None
                ),
                "crime_type": r["CrimeSubHead"]["CrimeHeadName"],
                "count": self._count_value(r["ComplainantDetails"]),
            }
            for r in rows
        ]

    def get_mo_extraction(self, case_id: int) -> dict[str, Any] | None:
        # CaseMoExtraction.case_id is a plain Number column, not
        # Foreign-Key-typed (confirmed live) -- no ROWID resolution
        # needed here, filters directly against the business CaseMasterID.
        case_id = int(case_id)
        result = self._zcql(
            f"SELECT mo_summary, keywords FROM CaseMoExtraction WHERE case_id = {case_id}"
        )
        if not result:
            return None
        row = result[0]["CaseMoExtraction"]
        return {
            "mo_summary": row.get("mo_summary"),
            "keywords": json.loads(row["keywords"]) if row.get("keywords") else [],
        }

    def save_mo_extraction(
        self, case_id: int, mo_summary: str | None, keywords: list[str]
    ) -> None:
        # Not atomic (no ZCQL upsert confirmed) -- a real gap vs.
        # postgres_repository.py's ON CONFLICT upsert. Two concurrent
        # extractions for the same not-yet-extracted case could both
        # see no existing row and both INSERT. Flagged, not hidden --
        # acceptable for this app's actual call pattern (one explicit,
        # human-triggered "Extract MO" click per case), revisit if that
        # ever changes.
        case_id = int(case_id)
        existing = self._zcql(f"SELECT case_id FROM CaseMoExtraction WHERE case_id = {case_id}")
        payload = {
            "mo_summary": mo_summary,
            "keywords": json.dumps(keywords),
            "extracted_at": datetime.now(timezone.utc),
        }
        if existing:
            set_clause = ", ".join(f"{k} = {_sql_value(v)}" for k, v in payload.items())
            self._zcql(f"UPDATE CaseMoExtraction SET {set_clause} WHERE case_id = {case_id}")
        else:
            self._insert("CaseMoExtraction", {"case_id": case_id, **payload})

    def get_similar_mo_cases(
        self, case_id: int, keywords: list[str], min_shared: int = 2, limit: int = 10
    ) -> list[dict[str, Any]]:
        case_id = int(case_id)
        limit = int(limit)
        case = self._zcql(f"SELECT CrimeMinorHeadID FROM CaseMaster WHERE CaseMasterID = {case_id}")
        target_keyword_set = {k.strip().lower() for k in keywords if k.strip()}
        if not case or not target_keyword_set:
            return []
        target_crime_sub_head_id = case[0]["CaseMaster"]["CrimeMinorHeadID"]

        # CaseMoExtraction.case_id is plain (see get_mo_extraction) --
        # but plain means NO declared Catalyst relationship to CaseMaster
        # either, and ZCQL rejects a JOIN between tables with no declared
        # relationship regardless of column typing ("No relationship
        # between tables CaseMaster and CaseMoExtraction", confirmed
        # live). Two separate queries instead: same-crime-type cases
        # (real ROWID-based join to CrimeSubHead, unaffected), then every
        # CaseMoExtraction row (cheap -- opt-in per case, stays small by
        # design, see this method's own docstring on quota discipline),
        # joined in Python by matching case_id against the first set.
        same_type_cases = self._zcql_all(f"""
            SELECT CaseMaster.CaseMasterID, CaseMaster.CrimeNo, CaseMaster.DistrictID,
                   CaseMaster.CrimeRegisteredDate
            FROM CaseMaster
            WHERE CaseMaster.CrimeMinorHeadID = {int(target_crime_sub_head_id)}
              AND CaseMaster.CaseMasterID != {case_id}
        """)
        case_info_by_id = {int(r["CaseMaster"]["CaseMasterID"]): r["CaseMaster"] for r in same_type_cases}
        if not case_info_by_id:
            return []

        target_crime_type = self._zcql(f"SELECT CrimeHeadName FROM CrimeSubHead WHERE ROWID = {int(target_crime_sub_head_id)}")
        crime_type_name = target_crime_type[0]["CrimeSubHead"]["CrimeHeadName"] if target_crime_type else None
        district_by_id, _ = self._district_maps()

        all_mo = self._zcql_all("SELECT case_id, mo_summary, keywords FROM CaseMoExtraction")
        scored: list[dict[str, Any]] = []
        for r in all_mo:
            mo = r["CaseMoExtraction"]
            cid = int(mo["case_id"])
            case_info = case_info_by_id.get(cid)
            if not case_info:
                continue
            candidate_keywords = json.loads(mo["keywords"]) if mo.get("keywords") else []
            candidate_keyword_set = {k.strip().lower() for k in candidate_keywords}
            shared = sorted(target_keyword_set & candidate_keyword_set)
            if len(shared) >= min_shared:
                scored.append({
                    "case_id": cid, "mo_summary": mo.get("mo_summary"),
                    "crime_no": case_info["CrimeNo"],
                    "district": district_by_id.get(int(case_info["DistrictID"])) if case_info.get("DistrictID") else None,
                    "crime_type": crime_type_name, "date": str(case_info["CrimeRegisteredDate"]),
                    "shared_keywords": shared,
                })
        scored.sort(key=lambda c: len(c["shared_keywords"]), reverse=True)
        return scored[:limit]
