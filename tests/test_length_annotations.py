"""`Custom.Statistics.MinLength`/`MaxLength` in per-dataset $metadata.

The catalog's `describe()` merges each data file's shortest and longest value
(bytes of the stored encoding) for text and binary columns, and leaves them out
when any file holding a value lacks the figure. This service publishes them as
Int annotations, and only when they are there: an absent length is unknown,
and a 0 would claim every value is empty.
"""

import re

from tests.test_ipv4_statistics_annotations import get_xml_for


def int_terms(content):
    """Every Custom.Statistics.* annotation carrying an Int value."""
    return {
        k: int(v)
        for k, v in re.findall(r'Term="Custom\.Statistics\.(\w+)"\s+Int="(-?\d+)"', content)
    }


def test_lengths_are_published_for_a_text_column():
    terms = int_terms(
        get_xml_for(column_type="VARCHAR", stats={"min_length": 3, "max_length": 117})
    )
    assert terms["MinLength"] == 3
    assert terms["MaxLength"] == 117


def test_an_empty_shortest_value_is_still_published():
    """0 from the catalog is a real empty string, not a placeholder."""
    terms = int_terms(get_xml_for(column_type="VARCHAR", stats={"min_length": 0, "max_length": 12}))
    assert terms["MinLength"] == 0


def test_unknown_lengths_are_left_out():
    terms = int_terms(get_xml_for(column_type="VARCHAR", stats={}))
    assert "MinLength" not in terms
    assert "MaxLength" not in terms


def test_a_non_integer_length_is_left_out():
    terms = int_terms(
        get_xml_for(column_type="VARCHAR", stats={"min_length": None, "max_length": "long"})
    )
    assert "MinLength" not in terms
    assert "MaxLength" not in terms
