"""A minimal S3 client: AWS Signature V4 with the stdlib, and list / put / delete of one object.

Enough to prove that a key pair can read and write a bucket before restic is trusted with it.
Requests are path-style (`https://host/bucket/key`), which R2 and Versity Gateway both accept.
"""

from __future__ import annotations

import hashlib
import hmac
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from resticbackups3 import net
from resticbackups3.creds import DEFAULT_REGION, S3Repo, parse_repository
from resticbackups3.errors import Rbs3Error

ALGORITHM = "AWS4-HMAC-SHA256"


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def uri_encode(text: str, safe: str = "") -> str:
    """RFC 3986 encoding as SigV4 wants it: only A-Z a-z 0-9 - _ . ~ (and `safe`) stay as is."""
    return urllib.parse.quote(text, safe="-_.~" + safe)


def canonical_query(params: Mapping[str, str]) -> str:
    return "&".join(f"{uri_encode(k)}={uri_encode(v)}" for k, v in sorted(params.items()))


def signing_key(secret_key: str, date: str, region: str, service: str) -> bytes:
    key = ("AWS4" + secret_key).encode()
    for part in (date, region, service, "aws4_request"):
        key = _hmac(key, part)
    return key


@dataclass(frozen=True)
class Credentials:
    access_key: str
    secret_key: str
    region: str


def authorization(
    creds: Credentials,
    *,
    method: str,
    path: str,
    query: str,
    headers: Mapping[str, str],
    payload_hash: str,
    amz_date: str,
    service: str = "s3",
) -> str:
    """The Authorization header for a request whose every header in `headers` is signed."""
    canon = {k.lower(): " ".join(v.split()) for k, v in headers.items()}
    names = sorted(canon)
    signed = ";".join(names)
    canonical_request = "\n".join(
        [method, path, query, "".join(f"{n}:{canon[n]}\n" for n in names), signed, payload_hash]
    )
    scope = f"{amz_date[:8]}/{creds.region}/{service}/aws4_request"
    to_sign = "\n".join([ALGORITHM, amz_date, scope, sha256_hex(canonical_request.encode())])
    key = signing_key(creds.secret_key, amz_date[:8], creds.region, service)
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    return (
        f"{ALGORITHM} Credential={creds.access_key}/{scope}, "
        f"SignedHeaders={signed}, Signature={signature}"
    )


class S3Error(Rbs3Error):
    """S3 answered with an error status. `code` is the <Code> of its XML body, if any."""

    def __init__(self, status: int, code: str = "", message: str = "") -> None:
        self.status, self.code, self.message = status, code, message
        super().__init__(
            f"HTTP {status}" + (f" {code}" if code else "") + (f": {message}" if message else "")
        )


def parse_error(status: int, body: bytes) -> S3Error:
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return S3Error(status)
    return S3Error(status, root.findtext("Code") or "", root.findtext("Message") or "")


@dataclass(frozen=True)
class Client:
    repo: S3Repo
    creds: Credentials
    timeout: float = 20

    @classmethod
    def from_values(cls, values: Mapping[str, str]) -> Client:
        """A client for the bucket of RESTIC_REPOSITORY, with the AWS_* keys of a profile."""
        return cls(
            parse_repository(values["RESTIC_REPOSITORY"]),
            Credentials(
                values["AWS_ACCESS_KEY_ID"],
                values["AWS_SECRET_ACCESS_KEY"],
                values.get("AWS_DEFAULT_REGION") or DEFAULT_REGION,
            ),
        )

    def key(self, name: str) -> str:
        """`name` inside the repository's prefix."""
        return f"{self.repo.prefix}/{name}" if self.repo.prefix else name

    def call(
        self,
        method: str,
        key: str = "",
        *,
        query: Mapping[str, str] | None = None,
        data: bytes = b"",
        now: datetime | None = None,
    ) -> net.Response:
        """Send one signed request; an error status raises S3Error, no answer net.Unreachable."""
        path = "/" + uri_encode(self.repo.bucket) + ("/" + uri_encode(key, safe="/") if key else "")
        qs = canonical_query(query or {})
        payload_hash = sha256_hex(data)
        amz_date = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
        headers = {
            "Host": urllib.parse.urlsplit(self.repo.endpoint).netloc,
            "x-amz-date": amz_date,
            "x-amz-content-sha256": payload_hash,
        }
        headers["Authorization"] = authorization(
            self.creds,
            method=method,
            path=path,
            query=qs,
            headers=headers,
            payload_hash=payload_hash,
            amz_date=amz_date,
        )
        url = self.repo.endpoint + path + (f"?{qs}" if qs else "")
        r = net.request(
            method,
            url,
            headers=headers,
            data=data if method == "PUT" else None,
            timeout=self.timeout,
        )
        if r.status >= 300:
            raise parse_error(r.status, r.body)
        return r

    def list_one(self) -> None:
        """ListObjectsV2 for at most one key under the prefix: proves read access."""
        self.call("GET", query={"list-type": "2", "max-keys": "1", "prefix": self.key("")})

    def put(self, key: str, data: bytes = b"") -> None:
        self.call("PUT", key, data=data)

    def delete(self, key: str) -> None:
        self.call("DELETE", key)
