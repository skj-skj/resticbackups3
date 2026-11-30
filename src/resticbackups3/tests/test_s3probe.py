from __future__ import annotations

from datetime import UTC, datetime

import pytest

from resticbackups3 import net, s3probe
from resticbackups3.creds import parse_repository

NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
CREDS = s3probe.Credentials("AKIDEXAMPLE", "secret/Key+x", "auto")


def test_get_vanilla_from_the_aws_test_suite() -> None:
    """AWS's published SigV4 vector: GET / on example.amazonaws.com, no body."""
    auth = s3probe.authorization(
        s3probe.Credentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "us-east-1"),
        method="GET",
        path="/",
        query="",
        headers={"Host": "example.amazonaws.com", "X-Amz-Date": "20150830T123600Z"},
        payload_hash=s3probe.sha256_hex(b""),
        amz_date="20150830T123600Z",
        service="service",
    )
    assert auth == (
        "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/service/aws4_request, "
        "SignedHeaders=host;x-amz-date, "
        "Signature=5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31"
    )


def _capture(monkeypatch: pytest.MonkeyPatch, response: net.Response) -> dict[str, object]:
    seen: dict[str, object] = {}

    def fake(method: str, url: str, **kw: object) -> net.Response:
        seen.update(method=method, url=url, **kw)
        return response

    monkeypatch.setattr(net, "request", fake)
    return seen


def _client() -> s3probe.Client:
    return s3probe.Client(
        parse_repository("s3:https://acct.r2.cloudflarestorage.com:8443/bkt"), CREDS
    )


# Expected signatures computed with botocore's S3SigV4Auth for the same requests.
@pytest.mark.parametrize(
    ("method", "key", "query", "data", "url", "signature"),
    [
        (
            "GET",
            "",
            {"list-type": "2", "max-keys": "1", "prefix": "my prefix/ü+x/"},
            b"",
            "/bkt?list-type=2&max-keys=1&prefix=my%20prefix%2F%C3%BC%2Bx%2F",
            "56681db2e1acd15c05ffd0ded8001aaf0d77d1e98a63e59f0e1356b142a76103",
        ),
        (
            "PUT",
            "pre fix/.rbs3-write-test-ab~c",
            None,
            b"hello",
            "/bkt/pre%20fix/.rbs3-write-test-ab~c",
            "77fd6a161ac539a0b73da5394393e68417e7aacbda4e0f88e929f1c4746ba92a",
        ),
        (
            "DELETE",
            "a/b c",
            None,
            b"",
            "/bkt/a/b%20c",
            "8d4a1504e5a301d313e2ea431bb8fb4528dd59ca51cb025c33c286e373efb3cd",
        ),
    ],
)
def test_call_signs_like_botocore(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    key: str,
    query: dict[str, str] | None,
    data: bytes,
    url: str,
    signature: str,
) -> None:
    seen = _capture(monkeypatch, net.Response(200, b""))
    _client().call(method, key, query=query, data=data, now=NOW)
    assert seen["url"] == "https://acct.r2.cloudflarestorage.com:8443" + url
    headers = seen["headers"]
    assert isinstance(headers, dict)
    assert headers["Authorization"].endswith("Signature=" + signature)
    assert headers["Host"] == "acct.r2.cloudflarestorage.com:8443"
    assert seen["data"] == (data if method == "PUT" else None)


def test_error_status_raises_with_the_xml_code(monkeypatch: pytest.MonkeyPatch) -> None:
    body = b"<?xml version='1.0'?><Error><Code>NoSuchBucket</Code><Message>gone</Message></Error>"
    _capture(monkeypatch, net.Response(404, body))
    with pytest.raises(s3probe.S3Error) as exc:
        _client().list_one()
    assert (exc.value.status, exc.value.code, exc.value.message) == (404, "NoSuchBucket", "gone")
    assert str(exc.value) == "HTTP 404 NoSuchBucket: gone"


def test_error_without_xml_keeps_the_status() -> None:
    e = s3probe.parse_error(403, b"")
    assert (e.status, e.code, str(e)) == (403, "", "HTTP 403")


@pytest.mark.parametrize(
    ("repo", "prefix"),
    [("s3:https://h/b", ""), ("s3:https://h/b/some/where/", "some/where/")],
)
def test_list_one_stays_inside_the_prefix(
    monkeypatch: pytest.MonkeyPatch, repo: str, prefix: str
) -> None:
    seen = _capture(monkeypatch, net.Response(200, b""))
    s3probe.Client(parse_repository(repo), CREDS).list_one()
    assert str(seen["url"]).endswith("prefix=" + prefix.replace("/", "%2F"))
