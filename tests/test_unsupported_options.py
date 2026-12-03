"""Tests for rejecting unsupported OData query options ($expand).

$compute and $search were rejected here too until they shipped -- see
tests/test_compute_execution.py and tests/test_search_execution.py for their
real coverage, and tests/test_minimum_conformance.py::TestItem7SystemQueryOptions
for why they moved out of the "unsupported" list.
"""
class TestExpandRejection:
    """Test that $expand queries are rejected with 501."""

    def test_expand_with_value_rejected(self, client):
        """$expand=Orders should return 501 Not Implemented."""
        response = client.get(
            "/api/v4/public/demo/users?$expand=Orders"
        )
        assert response.status_code == 501
        data = response.json()
        assert "error" in data
        assert "$expand" in data["error"]["message"]

    def test_expand_empty_allowed(self, client):
        """$expand= with empty value should not trigger rejection."""
        response = client.get(
            "/api/v4/public/demo/users?$expand=&$top=1"
        )
        # Empty expand should be treated as not present
        assert response.status_code != 501

    def test_expand_with_filter_rejected(self, client):
        """$expand=Orders($filter=Amount gt 100) should return 501."""
        response = client.get(
            "/api/v4/public/demo/users?$expand=Orders($filter=Amount%20gt%20100)&$top=10"
        )
        assert response.status_code == 501
        data = response.json()
        assert "$expand" in data["error"]["message"]

    def test_expand_multiple_properties_rejected(self, client):
        """$expand=Orders,Products should return 501."""
        response = client.get(
            "/api/v4/public/demo/users?$expand=Orders,Products"
        )
        assert response.status_code == 501

    def test_expand_with_select_rejected(self, client):
        """$expand combined with $select should return 501."""
        response = client.get(
            "/api/v4/public/demo/users?$expand=Orders&$select=id,name&$top=10"
        )
        assert response.status_code == 501
        data = response.json()
        assert "$expand" in data["error"]["message"]

    def test_expand_error_format(self, client):
        """Error response should be valid OData format."""
        response = client.get(
            "/api/v4/public/demo/users?$expand=Orders"
        )
        assert response.status_code == 501
        assert response.headers.get("OData-Version") == "4.0"
        data = response.json()
        assert "error" in data
        assert "code" in data["error"]
        assert "message" in data["error"]




class TestSupportedOptionsStillWork:
    """Regression: verify that supported options still work without $search/$expand."""

    def test_filter_still_works(self, client):
        """$filter alone should not be rejected."""
        response = client.get(
            "/api/v4/public/demo/users?$filter=id eq 1&$top=10"
        )
        # Should not be 501; catalog loading might fail (404) but not from our check
        assert response.status_code != 501

    def test_select_still_works(self, client):
        """$select alone should not be rejected."""
        response = client.get(
            "/api/v4/public/demo/users?$select=id,name&$top=10"
        )
        assert response.status_code != 501

    def test_orderby_still_works(self, client):
        """$orderby alone should not be rejected."""
        response = client.get(
            "/api/v4/public/demo/users?$orderby=name asc&$top=10"
        )
        assert response.status_code != 501

    def test_top_skip_still_work(self, client):
        """$top and $skip alone should not be rejected."""
        response = client.get(
            "/api/v4/public/demo/users?$top=10&$skip=5"
        )
        assert response.status_code != 501

    def test_count_still_works(self, client):
        """$count alone should not be rejected."""
        response = client.get(
            "/api/v4/public/demo/users?$count=true&$top=10"
        )
        assert response.status_code != 501

    def test_compute_still_works(self, client):
        """$compute alone should not be rejected -- see test_compute_execution.py
        for its actual behaviour; $planets has no HTTP route to reach with a
        real identity, so this only pins "not summarily 501'd" the way the
        others above do."""
        response = client.get(
            "/api/v4/public/demo/users?$compute=id mul 2 as DoubledId&$top=10"
        )
        assert response.status_code != 501

    def test_apply_still_works(self, client):
        """$apply alone should not be rejected."""
        response = client.get(
            "/api/v4/public/demo/users?$apply=groupby((id), aggregate($count as Count))&$top=10"
        )
        assert response.status_code != 501

    def test_combined_supported_options(self, client):
        """Combination of supported options should work."""
        response = client.get(
            "/api/v4/public/demo/users?$filter=id gt 0&$select=id,name&$orderby=name asc&$top=10&$skip=0"
        )
        assert response.status_code != 501
