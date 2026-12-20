from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mfscreener.db import connection

NAV_SHARD_COUNT = 64

FUNDS_COLUMNS: tuple[str, ...] = (
    "scheme_code",
    "as_of_date",
    "amc",
    "scheme_name",
    "sebi_category",
    "plan",
    "option",
    "last_nav",
    "ter_pct",
    "aum_cr",
    "ret_1w_pct",
    "ret_1m_pct",
    "ret_3m_pct",
    "ret_6m_pct",
    "ret_ytd_pct",
    "ret_1y_pct",
    "ret_2y_pct",
    "ret_3y_pct",
    "ret_5y_pct",
    "ret_10y_pct",
    "ret_si_pct",
    "vol_1y_pct",
    "vol_3y_pct",
    "mdd_1y_pct",
    "mdd_3y_pct",
    "mdd_5y_pct",
    "sharpe_1y",
    "sharpe_3y",
    "sortino_3y",
    "beta_3y",
    "alpha_3y",
    "rank_ret_1y_category_pctile",
    "rank_ret_3y_category_pctile",
    "rank_sharpe_3y_category_pctile",
    "top10_concentration_pct",
    "equity_pct",
    "first_nav_date",
    "nav_days",
    "benchmark_id",
)

SCHEME_COLUMNS: tuple[str, ...] = (
    "scheme_code",
    "amc",
    "scheme_name",
    "plan",
    "option",
    "sebi_category",
    "isin_growth",
    "isin_reinvest",
    "first_nav_date",
    "last_nav_date",
    "last_nav",
    "is_active",
)

FUNDS_SELECT_SQL = """
SELECT
    scheme_code,
    to_char(as_of_date, 'YYYY-MM-DD') AS as_of_date,
    amc,
    scheme_name,
    sebi_category,
    plan,
    option,
    last_nav::double precision AS last_nav,
    ter_pct::double precision AS ter_pct,
    aum_cr::double precision AS aum_cr,
    round((ret_1w * 100)::numeric, 2)::double precision AS ret_1w_pct,
    round((ret_1m * 100)::numeric, 2)::double precision AS ret_1m_pct,
    round((ret_3m * 100)::numeric, 2)::double precision AS ret_3m_pct,
    round((ret_6m * 100)::numeric, 2)::double precision AS ret_6m_pct,
    round((ret_ytd * 100)::numeric, 2)::double precision AS ret_ytd_pct,
    round((ret_1y * 100)::numeric, 2)::double precision AS ret_1y_pct,
    round((ret_2y * 100)::numeric, 2)::double precision AS ret_2y_pct,
    round((ret_3y * 100)::numeric, 2)::double precision AS ret_3y_pct,
    round((ret_5y * 100)::numeric, 2)::double precision AS ret_5y_pct,
    round((ret_10y * 100)::numeric, 2)::double precision AS ret_10y_pct,
    round((ret_si * 100)::numeric, 2)::double precision AS ret_si_pct,
    round((vol_1y * 100)::numeric, 2)::double precision AS vol_1y_pct,
    round((vol_3y * 100)::numeric, 2)::double precision AS vol_3y_pct,
    round((mdd_1y * 100)::numeric, 2)::double precision AS mdd_1y_pct,
    round((mdd_3y * 100)::numeric, 2)::double precision AS mdd_3y_pct,
    round((mdd_5y * 100)::numeric, 2)::double precision AS mdd_5y_pct,
    round(sharpe_1y::numeric, 2)::double precision AS sharpe_1y,
    round(sharpe_3y::numeric, 2)::double precision AS sharpe_3y,
    round(sortino_3y::numeric, 2)::double precision AS sortino_3y,
    round(beta_3y::numeric, 2)::double precision AS beta_3y,
    round(alpha_3y::numeric, 4)::double precision AS alpha_3y,
    round(rank_ret_1y_category::numeric, 1)::double precision AS rank_ret_1y_category_pctile,
    round(rank_ret_3y_category::numeric, 1)::double precision AS rank_ret_3y_category_pctile,
    round(rank_sharpe_3y_category::numeric, 1)::double precision AS rank_sharpe_3y_category_pctile,
    top10_concentration_pct::double precision AS top10_concentration_pct,
    equity_pct::double precision AS equity_pct,
    to_char(first_nav_date, 'YYYY-MM-DD') AS first_nav_date,
    nav_days,
    benchmark_id
FROM screener_wide
"""

SCHEMES_SELECT_SQL = """
SELECT
    scheme_code,
    amc,
    scheme_name,
    plan,
    option,
    sebi_category,
    isin_growth,
    isin_reinvest,
    to_char(first_nav_date, 'YYYY-MM-DD') AS first_nav_date,
    to_char(last_nav_date, 'YYYY-MM-DD') AS last_nav_date,
    last_nav::double precision AS last_nav,
    CASE WHEN is_active THEN 1 ELSE 0 END AS is_active
FROM scheme_master
"""

NAV_SHARD_SQL = """
SELECT nd.scheme_code, to_char(nd.nav_date, 'YYYY-MM-DD') AS nav_date, nd.nav::double precision AS nav
FROM nav_daily nd
JOIN scheme_master sm ON sm.scheme_code = nd.scheme_code
WHERE sm.is_active
  AND nd.nav_date >= current_date - interval '10 years'
  AND nd.scheme_code %% 64 = %s
ORDER BY nd.scheme_code, nd.nav_date
"""


def shard_of(scheme_code: int) -> int:
    return scheme_code % NAV_SHARD_COUNT


def _funds_ddl() -> str:
    col_defs: list[str] = []
    for name in FUNDS_COLUMNS:
        if name in ("scheme_code", "nav_days"):
            col_defs.append(f"{name} INTEGER")
        elif name in (
            "as_of_date",
            "amc",
            "scheme_name",
            "sebi_category",
            "plan",
            "option",
            "first_nav_date",
            "benchmark_id",
        ):
            col_defs.append(f"{name} TEXT")
        else:
            col_defs.append(f"{name} REAL")
    return "CREATE TABLE funds (" + ", ".join(col_defs) + ")"


def _insert_rows(
    conn: sqlite3.Connection,
    table: str,
    columns: tuple[str, ...],
    rows: Iterable[dict[str, Any]],
) -> int:
    placeholders = ", ".join("?" * len(columns))
    col_list = ", ".join(columns)
    sql = f"INSERT INTO {table} ({col_list}) VALUES ({placeholders})"
    count = 0
    batch: list[tuple[Any, ...]] = []
    for row in rows:
        batch.append(tuple(row.get(c) for c in columns))
        if len(batch) >= 5000:
            conn.executemany(sql, batch)
            count += len(batch)
            batch.clear()
    if batch:
        conn.executemany(sql, batch)
        count += len(batch)
    return count


def _write_meta(conn: sqlite3.Connection, meta: dict[str, str]) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.executemany(
        "INSERT INTO meta (key, value) VALUES (?, ?)",
        list(meta.items()),
    )


def build_main_pack(
    sqlite_path: Path,
    fund_rows: Iterable[dict[str, Any]],
    scheme_rows: Iterable[dict[str, Any]],
    as_of_date: str,
    built_at: str,
) -> tuple[int, int]:
    """Write mf.sqlite with funds, schemes, and meta tables."""
    if sqlite_path.exists():
        sqlite_path.unlink()
    conn = sqlite3.connect(sqlite_path)
    try:
        conn.execute(_funds_ddl())
        conn.execute(
            "CREATE TABLE schemes ("
            "scheme_code INTEGER, amc TEXT, scheme_name TEXT, plan TEXT, option TEXT, "
            "sebi_category TEXT, isin_growth TEXT, isin_reinvest TEXT, "
            "first_nav_date TEXT, last_nav_date TEXT, last_nav REAL, is_active INTEGER)"
        )
        funds_n = _insert_rows(conn, "funds", FUNDS_COLUMNS, fund_rows)
        schemes_n = _insert_rows(conn, "schemes", SCHEME_COLUMNS, scheme_rows)
        _write_meta(
            conn,
            {
                "as_of_date": as_of_date,
                "built_at": built_at,
                "funds_rows": str(funds_n),
                "schemes_rows": str(schemes_n),
                "nav_shards": str(NAV_SHARD_COUNT),
                "nav_shard_rule": "scheme_code % 64",
            },
        )
        conn.execute("CREATE INDEX idx_funds_sebi_category ON funds(sebi_category)")
        conn.execute("CREATE INDEX idx_funds_scheme_name ON funds(scheme_name)")
        conn.execute("CREATE INDEX idx_funds_plan_option ON funds(plan, option)")
        conn.execute("CREATE INDEX idx_schemes_scheme_name ON schemes(scheme_name)")
        conn.commit()
        conn.execute("VACUUM")
    finally:
        conn.close()
    return funds_n, schemes_n


def build_nav_shard_pack(
    sqlite_path: Path,
    nav_rows: Iterable[dict[str, Any]],
    shard: int,
    as_of_date: str,
    built_at: str,
) -> int:
    if sqlite_path.exists():
        sqlite_path.unlink()
    conn = sqlite3.connect(sqlite_path)
    try:
        conn.execute(
            "CREATE TABLE nav ("
            "scheme_code INTEGER, nav_date TEXT, nav REAL, "
            "PRIMARY KEY (scheme_code, nav_date)) WITHOUT ROWID"
        )
        count = _insert_rows(
            conn,
            "nav",
            ("scheme_code", "nav_date", "nav"),
            nav_rows,
        )
        _write_meta(
            conn,
            {
                "as_of_date": as_of_date,
                "built_at": built_at,
                "shard": f"{shard:02d}",
            },
        )
        conn.commit()
        conn.execute("VACUUM")
    finally:
        conn.close()
    return count


def gzip_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with open(src, "rb") as fin, gzip.open(dst, "wb", compresslevel=6) as fout:
        shutil.copyfileobj(fin, fout)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sig_v4_signing_key(secret_key: str, date_stamp: str, region: str, service: str) -> bytes:
    k_date = _hmac_sha256(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    return _hmac_sha256(k_service, "aws4_request")


def sign_v4_headers(
    method: str,
    url: str,
    body_sha256: str,
    access_key: str,
    secret_key: str,
    region: str,
    now: datetime,
) -> dict[str, str]:
    """AWS SigV4 headers for S3 PUT (signed: host, x-amz-content-sha256, x-amz-date)."""
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc
    canonical_uri = parsed.path or "/"
    if not canonical_uri.startswith("/"):
        canonical_uri = "/" + canonical_uri

    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")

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
    signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    authorization = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return {
        "Host": host,
        "x-amz-date": amz_date,
        "x-amz-content-sha256": body_sha256,
        "Authorization": authorization,
        "Content-Type": "application/gzip",
    }


def _r2_env() -> dict[str, str] | None:
    keys = ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET")
    values = {k: os.environ.get(k, "") for k in keys}
    if not all(values[k] for k in keys):
        return None
    prefix = os.environ.get("R2_PREFIX", "agent-data/v1").strip("/")
    return {**values, "R2_PREFIX": prefix}


def _object_url(account_id: str, bucket: str, key: str) -> str:
    return f"https://{account_id}.r2.cloudflarestorage.com/{bucket}/{key}"


def put_object(
    url: str,
    body: bytes,
    access_key: str,
    secret_key: str,
    region: str = "auto",
    now: datetime | None = None,
) -> None:
    body_sha256 = hashlib.sha256(body).hexdigest()
    headers = sign_v4_headers(
        "PUT",
        url,
        body_sha256,
        access_key,
        secret_key,
        region,
        now or datetime.now(UTC),
    )
    req = urllib.request.Request(url, data=body, method="PUT")
    for name, value in headers.items():
        req.add_header(name, value)
    with urllib.request.urlopen(req, timeout=120) as resp:
        if resp.status not in (200, 201):
            raise RuntimeError(f"PUT {url} unexpected status {resp.status}")


def put_object_with_retry(
    url: str,
    path: Path,
    access_key: str,
    secret_key: str,
    region: str = "auto",
) -> None:
    body = path.read_bytes()
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            put_object(url, body, access_key, secret_key, region=region)
            return
        except (urllib.error.URLError, urllib.error.HTTPError, RuntimeError, TimeoutError) as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(2**attempt)
    raise RuntimeError(f"PUT failed after 3 attempts: {url}") from last_err


def _stream_nav_shard(shard: int) -> Iterator[dict[str, Any]]:
    with connection() as conn:
        conn.autocommit = False
        with conn.cursor(name=f"nav_shard_{shard}") as cur:
            cur.itersize = 10_000
            cur.execute(NAV_SHARD_SQL, (shard,))
            for row in cur:
                yield dict(row)


def publish_pack(
    out_dir: Path,
    *,
    skip_upload: bool = False,
    skip_nav: bool = False,
) -> dict[str, Any]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    nav_dir = out_dir / "nav"
    nav_dir.mkdir(parents=True, exist_ok=True)

    built_at = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    with connection() as conn:
        as_of_row = conn.execute("SELECT MAX(as_of_date) AS d FROM screener_wide").fetchone()
        if not as_of_row or as_of_row["d"] is None:
            raise RuntimeError("screener_wide is empty; run catch-up first")
        as_of_date = as_of_row["d"].isoformat()

        fund_rows = list(conn.execute(FUNDS_SELECT_SQL).fetchall())
        scheme_rows = list(conn.execute(SCHEMES_SELECT_SQL).fetchall())

    funds_rows, schemes_rows = build_main_pack(
        out_dir / "mf.sqlite",
        fund_rows,
        scheme_rows,
        as_of_date,
        built_at,
    )
    main_gz = out_dir / "mf.sqlite.gz"
    gzip_file(out_dir / "mf.sqlite", main_gz)

    shard_bytes = 0
    if not skip_nav:
        for shard in range(NAV_SHARD_COUNT):
            raw_path = nav_dir / f"{shard:02d}.sqlite"
            build_nav_shard_pack(
                raw_path,
                _stream_nav_shard(shard),
                shard,
                as_of_date,
                built_at,
            )
            gz_path = nav_dir / f"{shard:02d}.sqlite.gz"
            gzip_file(raw_path, gz_path)
            raw_path.unlink(missing_ok=True)
            shard_bytes += gz_path.stat().st_size

    main_bytes = main_gz.stat().st_size
    r2 = _r2_env()
    upload_seconds = 0.0

    file_entries: dict[str, dict[str, Any]] = {}
    prefix = (r2 or {}).get("R2_PREFIX", "agent-data/v1")

    def rel_key(name: str) -> str:
        return f"{prefix}/{name}" if prefix else name

    if not skip_nav:
        for shard in range(NAV_SHARD_COUNT):
            name = f"nav/{shard:02d}.sqlite.gz"
            path = nav_dir / f"{shard:02d}.sqlite.gz"
            file_entries[rel_key(name)] = {
                "bytes": path.stat().st_size,
                "sha256": sha256_file(path),
            }

    file_entries[rel_key("mf.sqlite.gz")] = {
        "bytes": main_bytes,
        "sha256": sha256_file(main_gz),
    }

    manifest_path = out_dir / "manifest.json"
    manifest_key = rel_key("manifest.json")
    manifest = {
        "as_of_date": as_of_date,
        "built_at": built_at,
        "files": dict(file_entries),
    }
    manifest_path.write_text(
        json.dumps(manifest, separators=(",", ":"), sort_keys=True),
        encoding="utf-8",
    )

    do_upload = r2 is not None and not skip_upload
    if r2 is None:
        print("R2 not configured; built pack locally only", flush=True)
    elif do_upload:
        account_id = r2["R2_ACCOUNT_ID"]
        bucket = r2["R2_BUCKET"]
        access_key = r2["R2_ACCESS_KEY_ID"]
        secret_key = r2["R2_SECRET_ACCESS_KEY"]
        t0 = time.monotonic()
        upload_order: list[tuple[str, Path]] = []
        if not skip_nav:
            for shard in range(NAV_SHARD_COUNT):
                name = f"nav/{shard:02d}.sqlite.gz"
                upload_order.append((rel_key(name), nav_dir / f"{shard:02d}.sqlite.gz"))
        upload_order.append((rel_key("mf.sqlite.gz"), main_gz))
        for key, path in upload_order:
            url = _object_url(account_id, bucket, key)
            put_object_with_retry(url, path, access_key, secret_key)
        manifest_url = _object_url(account_id, bucket, manifest_key)
        put_object_with_retry(manifest_url, manifest_path, access_key, secret_key)
        upload_seconds = time.monotonic() - t0

    return {
        "as_of_date": as_of_date,
        "funds_rows": funds_rows,
        "schemes_rows": schemes_rows,
        "bytes": {
            "main": main_bytes,
            "nav_shards": shard_bytes,
            "manifest": manifest_path.stat().st_size,
        },
        "upload_seconds": round(upload_seconds, 3),
        "uploaded": do_upload,
    }