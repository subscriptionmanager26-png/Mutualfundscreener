from __future__ import annotations

import hashlib
import hmac
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from mfscreener.jobs.publish_pack import (
    FUNDS_COLUMNS,
    NAV_SHARD_COUNT,
    SCHEME_COLUMNS,
    _sig_v4_signing_key,
    build_main_pack,
    shard_of,
    sign_v4_headers,
)


def _recompute_sigv4_signature(
    method: str,
    url: str,
    body_sha256: str,
    secret_key: str,
    region: str,
    amz_date: str,
    date_stamp: str,
) -> str:
    from urllib.parse import urlparse

    parsed = urlparse(url)
    host = parsed.netloc
    canonical_uri = parsed.path or "/"
    canonical_headers = (
        f"host:{host}\n"
        f"x-amz-content-sha256:{body_sha256}\n"
        f"x-amz-date:{amz_date}\n"
    )
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical_request = (
        f"{method}\n{canonical_uri}\n\n{canonical_headers}\n{signed_headers}\n{body_sha256}"
    )
    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    hashed_canonical = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
    string_to_sign = f"AWS4-HMAC-SHA256\n{amz_date}\n{credential_scope}\n{hashed_canonical}"
    signing_key = _sig_v4_signing_key(secret_key, date_stamp, region, "s3")
    return hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()


def test_sign_v4_headers_shape_and_signature():
    method = "PUT"
    url = "https://acct123.r2.cloudflarestorage.com/my-bucket/agent-data/v1/mf.sqlite.gz"
    body_sha256 = hashlib.sha256(b"test-payload").hexdigest()
    access_key = "AKID"
    secret_key = "SECRET"
    region = "auto"
    now = datetime(2026, 12, 20, 15, 30, 45, tzinfo=UTC)

    headers = sign_v4_headers(method, url, body_sha256, access_key, secret_key, region, now)
    auth = headers["Authorization"]

    assert headers["x-amz-date"] == "20261220T153045Z"
    assert headers["x-amz-content-sha256"] == body_sha256
    assert headers["Host"] == "acct123.r2.cloudflarestorage.com"

    expected_prefix = (
        "AWS4-HMAC-SHA256 Credential=AKID/20261220/auto/s3/aws4_request, "
        "SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature="
    )
    assert auth.startswith(expected_prefix)
    sig = auth[len(expected_prefix) :]
    assert re.fullmatch(r"[0-9a-f]{64}", sig)

    expected_sig = _recompute_sigv4_signature(
        method,
        url,
        body_sha256,
        secret_key,
        region,
        "20261220T153045Z",
        "20261220",
    )
    assert sig == expected_sig


def test_sign_v4_headers_deterministic():
    fixed = datetime(2026, 12, 20, 0, 0, 0, tzinfo=UTC)
    kwargs = {
        "method": "PUT",
        "url": "https://x.r2.cloudflarestorage.com/b/k",
        "body_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        "access_key": "AKID",
        "secret_key": "SECRET",
        "region": "auto",
        "now": fixed,
    }
    h1 = sign_v4_headers(**kwargs)
    h2 = sign_v4_headers(**kwargs)
    assert h1 == h2


def test_shard_of():
    assert shard_of(0) == 0
    assert shard_of(63) == 63
    assert shard_of(64) == 0
    assert shard_of(100) == 36
    assert 100 % NAV_SHARD_COUNT == shard_of(100)


def test_build_main_pack_tables_meta_indexes(tmp_path: Path):
    as_of = "2026-12-19"
    built = "2026-12-20T12:00:00Z"
    fund_row = {c: None for c in FUNDS_COLUMNS}
    fund_row.update(
        {
            "scheme_code": 42,
            "as_of_date": as_of,
            "amc": "Test AMC",
            "scheme_name": "Test Fund",
            "sebi_category": "Flexi Cap",
            "plan": "direct",
            "option": "growth",
            "last_nav": 123.45,
            "nav_days": 100,
        }
    )
    scheme_row = {c: None for c in SCHEME_COLUMNS}
    scheme_row.update(
        {
            "scheme_code": 42,
            "amc": "Test AMC",
            "scheme_name": "Test Fund",
            "plan": "direct",
            "option": "growth",
            "is_active": 1,
        }
    )

    db_path = tmp_path / "mf.sqlite"
    funds_n, schemes_n = build_main_pack(db_path, [fund_row], [scheme_row], as_of, built)
    assert funds_n == 1
    assert schemes_n == 1

    conn = sqlite3.connect(db_path)
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )
        }
        assert {"funds", "schemes", "meta"}.issubset(tables)

        meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        assert meta["as_of_date"] == as_of
        assert meta["built_at"] == built
        assert meta["funds_rows"] == "1"
        assert meta["schemes_rows"] == "1"
        assert meta["nav_shards"] == "64"
        assert meta["nav_shard_rule"] == "scheme_code % 64"

        fund_cols = [row[1] for row in conn.execute("PRAGMA table_info(funds)")]
        assert fund_cols == list(FUNDS_COLUMNS)

        indexes = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        index_names = {row[0] for row in indexes}
        assert {
            "idx_funds_sebi_category",
            "idx_funds_scheme_name",
            "idx_funds_plan_option",
            "idx_schemes_scheme_name",
        }.issubset(index_names)

        count = conn.execute("SELECT COUNT(*) FROM funds WHERE scheme_code = 42").fetchone()[0]
        assert count == 1
    finally:
        conn.close()