"""Content-type annotations in per-dataset $metadata.

The catalog's `describe()` classifies text columns from per-file content
profiles (opteryx_catalog/catalog/content_types.py): a content type, a list
delimiter, and the shares behind them. This service publishes them as
Custom.Statistics.ContentType / ContentTypeShare / ListDelimiter / ListShare /
ListElementAverageLength and a ContentShares collection - and nothing at all
when the catalog did not classify the column, so absence means "not profiled".
"""

import re

from tests.test_ipv4_statistics_annotations import get_xml_for


def terms(content):
    """Every Custom.Statistics.* annotation with a scalar value."""
    return {
        term: value
        for term, _, value in re.findall(
            r'Term="Custom\.Statistics\.(\w+)"\s+(String|Decimal|Int)="([^"]*)"', content
        )
    }


def shares(content):
    block = re.search(
        r'Term="Custom\.Statistics\.ContentShares">(.*?)</\w*:?Annotation>', content, re.DOTALL
    )
    if not block:
        return None
    return dict(
        re.findall(
            r'Property="Type"\s+String="([^"]*)"\s*/>\s*<[^>]*Property="Share"\s+Decimal="([^"]*)"',
            block.group(1),
        )
    )


CWE_LIST = {
    "content_type": "cwe",
    "content_type_share": 1.0,
    "list_delimiter": ",",
    "list_share": 0.3,
    "list_element_avg_bytes": 6.0,
    "content_shares": {"cwe": 1.0, "url": 0.012345},
    "list_element_count": 1300,
    "list_element_distinct_count": 940,
    "list_element_distinct_exact": False,
}


def test_a_typed_list_column():
    content = get_xml_for(column_type="VARCHAR", stats=CWE_LIST)
    t = terms(content)
    assert t["ContentType"] == "cwe"
    assert t["ContentTypeShare"] == "1"
    assert t["ListDelimiter"] == "comma"
    assert t["ListShare"] == "0.3"
    assert t["ListElementAverageLength"] == "6"
    assert shares(content) == {"cwe": "1", "url": "0.012345"}
    assert t["ListElementCount"] == "1300"
    assert t["ListElementDistinctValueCountEstimate"] == "940"
    assert "ListElementDistinctValueCount" not in t


def test_an_exact_distinct_element_count_drops_estimate_from_the_term():
    content = get_xml_for(
        column_type="VARCHAR",
        stats={**CWE_LIST, "list_element_distinct_count": 12, "list_element_distinct_exact": True},
    )
    t = terms(content)
    assert t["ListElementDistinctValueCount"] == "12"
    assert "ListElementDistinctValueCountEstimate" not in t


def test_an_estimate_is_capped_at_the_element_count():
    content = get_xml_for(
        column_type="VARCHAR",
        stats={**CWE_LIST, "list_element_count": 50, "list_element_distinct_count": 61},
    )
    assert terms(content)["ListElementDistinctValueCountEstimate"] == "50"


def test_a_tab_list_is_named_not_sent_as_a_tab():
    content = get_xml_for(
        column_type="VARCHAR",
        stats={
            "content_type": None,
            "list_delimiter": "\t",
            "list_share": 0.6,
            "content_shares": {},
        },
    )
    t = terms(content)
    assert t["ListDelimiter"] == "tab"
    assert "ContentType" not in t


def test_no_type_still_reports_the_list_share():
    content = get_xml_for(
        column_type="VARCHAR",
        stats={
            "content_type": None,
            "content_type_share": None,
            "list_delimiter": None,
            "list_share": 0.0,
            "content_shares": {},
        },
    )
    t = terms(content)
    assert t["ListShare"] == "0"
    assert "ContentType" not in t
    assert "ListDelimiter" not in t
    assert shares(content) is None


def test_an_unclassified_column_gets_no_content_annotations():
    content = get_xml_for(column_type="VARCHAR", stats={})
    t = terms(content)
    for term in ("ContentType", "ContentTypeShare", "ListDelimiter", "ListShare"):
        assert term not in t
    assert shares(content) is None


def test_bad_values_are_dropped_not_sent():
    content = get_xml_for(
        column_type="VARCHAR",
        stats={
            "content_type": "cve",
            "content_type_share": 1.7,
            "list_delimiter": ";",
            "list_share": 0.1,
            "content_shares": {"cve": "lots", "url": 0.5},
        },
    )
    t = terms(content)
    assert "ContentType" not in t  # its share is not a share
    assert "ListDelimiter" not in t  # not a delimiter the catalog writes
    assert shares(content) == {"url": "0.5"}
