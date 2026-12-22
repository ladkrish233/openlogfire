"""Gaps not covered by tests/test_identity.py: the short-circuit branches — an unparseable JSON-string tag, an
unparseable metadata key, a span that mentions a needle but is not valid JSON, and trace_meta's bad-JSON branch.
Pure unit tests on identity.* (no network)."""

from types import SimpleNamespace

from traceviewer import identity


def raw(attrs, start=10, session=None):
    """A span whose ``attributes`` are a raw (possibly invalid) JSON string."""
    return SimpleNamespace(attributes=attrs, start_ns=start, session_id=session)


def test_tags_of_unparseable_json_string():
    assert identity.tags_of({"tag": "[not valid json"}) == ["[not valid json"]  # lines 34-35: bad JSON -> kept as a literal tag


def test_metadata_of_unparseable_json_key():
    assert identity.metadata_of({"metadata": "[not valid"}) == {}  # lines 49-50: a bad JSON metadata key is skipped


def test_of_spans_skips_span_that_mentions_but_is_not_json():
    s = raw('{"user.id": bad}', start=10)   # contains a needle but json.loads fails -> continue (lines 69-70)
    assert identity.of_spans([s]) == (None, [])


def test_trace_meta_skips_bad_json_metadata():
    s = raw('{"metadata": bad}', start=10)  # carries "metadata" but isn't valid JSON -> continue (lines 89-90)
    assert identity.trace_meta([s])["metadata"] == {}


def test_user_of_first_element_of_list():
    assert identity.user_of({"user.id": ["alice"]}) == "alice"  # line 21: first element of a list-valued user key
