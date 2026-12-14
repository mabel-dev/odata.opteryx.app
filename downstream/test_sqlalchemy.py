"""opteryx-sqlalchemy, as published, reading results from this OData revision.

Every query here runs on the production jobs service; its rows are read back
through OData's /api/v4/job/{id}, which is the route under test.

Every statement is built from the constants in this file; nothing outside it
reaches a query. That is why the f-strings passed to `text()` carry a
`nosemgrep` for Semgrep's SQL-injection rule.
"""

import datetime

import pytest
from sqlalchemy import inspect
from sqlalchemy import text

import odata_target

KEV = "public.security.cisa_kev"
NVD = "public.security.nvd_vulnerabilities"


def rows(engine, sql):
    with engine.connect() as conn:
        return conn.execute(text(sql)).fetchall()


def test_reads_go_to_the_revision_under_test(engine):
    with engine.connect() as conn:
        dbapi_conn = conn.connection.dbapi_connection
        assert dbapi_conn._odata_base_url() == odata_target.ODATA_URL


def test_strings_and_dates(engine):
    result = rows(engine, f"SELECT cve_id, date_added FROM {KEV} ORDER BY date_added DESC LIMIT 5")
    assert len(result) == 5
    for cve_id, date_added in result:
        assert isinstance(cve_id, str) and cve_id.startswith("CVE-")
        assert isinstance(date_added, datetime.date)


def test_timestamps_floats_and_nulls(engine):
    # Two reads: Opteryx does not parse a LIMIT on each side of a UNION ALL.
    unscored = rows(engine, f"SELECT published_at, cvss_score FROM {NVD} WHERE cvss_score IS NULL LIMIT 3")
    scored = rows(engine, f"SELECT published_at, cvss_score FROM {NVD} WHERE cvss_score IS NOT NULL LIMIT 3")
    assert len(unscored) == len(scored) == 3
    assert all(isinstance(published, datetime.datetime) for published, _ in unscored + scored)
    assert all(score is None for _, score in unscored)
    assert all(isinstance(score, float) for _, score in scored)


def test_empty_result_still_describes_its_columns(engine):
    with engine.connect() as conn:
        result = conn.execute(text(f"SELECT cve_id, date_added FROM {KEV} WHERE 1 = 0"))  # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
        assert list(result.keys()) == ["cve_id", "date_added"]
        assert result.fetchall() == []


def test_result_spanning_several_pages(engine):
    # Over OData's 25,000-row page, so the read takes more than one request.
    result = rows(engine, f"SELECT cve_id FROM {NVD} LIMIT 30000")
    assert len(result) == 30000
    assert len({cve_id for (cve_id,) in result}) == 30000, "pages overlapped or repeated rows"


def test_streamed_read(engine):
    seen = 0
    with engine.connect().execution_options(yield_per=5000) as conn:
        for partition in conn.execute(text(f"SELECT cve_id FROM {NVD} LIMIT 12000")).partitions():  # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
            seen += len(partition)
    assert seen == 12000


def test_aggregate_over_typed_null_fixture_union_all(engine):
    # The shape of a dbt unit test: a fixture CTE whose missing columns are typed
    # NULLs, the model's aggregate over it, and the expected rows UNION ALLed on.
    # This is what failed for the Colab notebook on 2026-12-14 (a 400 reading results).
    # As dbt writes them: every column of every row is cast and aliased.
    sql = """
    WITH fixture AS (
        SELECT CAST('CVE-1' AS VARCHAR) AS cve_id,
               CAST('Acme' AS VARCHAR) AS vendor_project,
               CAST(NULL AS VARCHAR) AS product,
               CAST(NULL AS DATE) AS date_added,
               CAST('Known' AS VARCHAR) AS known_ransomware_campaign_use,
               CAST(NULL AS VARCHAR) AS severity,
               CAST(NULL AS FLOAT64) AS cvss_score
        UNION ALL
        SELECT CAST('CVE-2' AS VARCHAR) AS cve_id,
               CAST('Acme' AS VARCHAR) AS vendor_project,
               CAST(NULL AS VARCHAR) AS product,
               CAST(NULL AS DATE) AS date_added,
               CAST('Unknown' AS VARCHAR) AS known_ransomware_campaign_use,
               CAST(NULL AS VARCHAR) AS severity,
               CAST(NULL AS FLOAT64) AS cvss_score
        UNION ALL
        SELECT CAST('CVE-3' AS VARCHAR) AS cve_id,
               CAST('Initech' AS VARCHAR) AS vendor_project,
               CAST(NULL AS VARCHAR) AS product,
               CAST(NULL AS DATE) AS date_added,
               CAST('Unknown' AS VARCHAR) AS known_ransomware_campaign_use,
               CAST(NULL AS VARCHAR) AS severity,
               CAST(NULL AS FLOAT64) AS cvss_score
    ),
    actual AS (
        SELECT vendor_project, COUNT(*) AS exploited_cves,
               SUM(CASE WHEN known_ransomware_campaign_use = 'Known' THEN 1 ELSE 0 END)
                   AS used_by_ransomware
          FROM fixture
         GROUP BY vendor_project
    )
    SELECT vendor_project, exploited_cves, used_by_ransomware, 'actual' AS "actual_or_expected"
      FROM actual
    UNION ALL
    SELECT CAST('Acme' AS VARCHAR) AS vendor_project, CAST(2 AS INTEGER) AS exploited_cves,
           CAST(1 AS INTEGER) AS used_by_ransomware, 'expected' AS "actual_or_expected"
    UNION ALL
    SELECT CAST('Initech' AS VARCHAR) AS vendor_project, CAST(1 AS INTEGER) AS exploited_cves,
           CAST(0 AS INTEGER) AS used_by_ransomware, 'expected' AS "actual_or_expected"
    """
    result = rows(engine, sql)
    actual = sorted((v, int(n), int(r)) for v, n, r, kind in result if kind == "actual")
    expected = sorted((v, int(n), int(r)) for v, n, r, kind in result if kind == "expected")
    assert actual == expected == [("Acme", 2, 1), ("Initech", 1, 0)]


def test_schema_discovery(engine):
    inspector = inspect(engine)
    assert "public.security" in inspector.get_schema_names()
    assert "cisa_kev" in inspector.get_table_names(schema="public.security")
    columns = {c["name"] for c in inspector.get_columns("cisa_kev", schema="public.security")}
    assert {"cve_id", "vendor_project", "date_added"} <= columns


@pytest.mark.parametrize("result_format", ["json", "ndjson"])
def test_result_formats(engine, result_format):
    with engine.connect().execution_options(result_format=result_format) as conn:
        result = conn.execute(text(f"SELECT cve_id FROM {KEV} LIMIT 10")).fetchall()  # nosemgrep: python.sqlalchemy.security.audit.avoid-sqlalchemy-text.avoid-sqlalchemy-text
    assert len(result) == 10
