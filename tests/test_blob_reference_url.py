from __future__ import annotations

import pytest

from repo2rlenv.sources import SourceKind, blob_reference_url


@pytest.mark.parametrize(
    ("kind", "prefix", "anchor"),
    [
        (SourceKind.GITHUB, "https://github.com/org/repo/blob", "L3-L8"),
        (SourceKind.GITLAB, "https://gitlab.com/org/repo/-/blob", "L3-8"),
    ],
)
def test_blob_reference_url_escapes_ref_and_path(kind, prefix, anchor):
    url = blob_reference_url(kind, "org", "repo", "fix/issue#42", "src/example #1.py", 3, 8)

    assert url == f"{prefix}/fix/issue%2342/src/example%20%231.py#{anchor}"
