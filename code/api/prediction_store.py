"""SQLite 예측 이력. 이력 수는 전체 GitHub PR 수가 아닌 관측한 PR의 근사치다."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def created_at_utc(raw):
    if not raw:
        return None
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(
        timezone.utc
    ).isoformat(timespec="microseconds")


def repository_key(raw):
    name = (raw.get("repo") or {}).get("full_name")
    return name.strip().casefold() if name and name.strip() else None


class PredictionStore:
    def __init__(self, db_path):
        self.path = Path(db_path).expanduser().resolve()

    def connect(self):
        con = sqlite3.connect(self.path, timeout=15)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout = 15000")
        return con

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as con:
            con.execute("PRAGMA journal_mode = WAL")
            con.executescript("""
                CREATE TABLE IF NOT EXISTS predictions (
                    request_id TEXT PRIMARY KEY,
                    requested_at TEXT NOT NULL,
                    repo_full_name TEXT,
                    pr_number INTEGER,
                    created_at TEXT,
                    request_json TEXT NOT NULL,
                    features_json TEXT NOT NULL,
                    repo_prior_prs INTEGER NOT NULL,
                    prior_source TEXT NOT NULL,
                    prior_basis TEXT NOT NULL,
                    merge_probability REAL NOT NULL,
                    model_version TEXT NOT NULL,
                    elapsed_ms REAL NOT NULL,
                    actual_result TEXT
                );
                CREATE INDEX IF NOT EXISTS predictions_repo
                    ON predictions(repo_full_name, pr_number);
                CREATE TABLE IF NOT EXISTS observed_prs (
                    repo_full_name TEXT NOT NULL,
                    pr_number INTEGER NOT NULL,
                    created_at TEXT,
                    first_seen_at TEXT NOT NULL,
                    PRIMARY KEY (repo_full_name, pr_number)
                );
            """)
            con.commit()

    @contextmanager
    def transaction(self):
        # count → predict → save를 한 transaction으로 묶어 동시 요청의 이력을 직렬화한다.
        con = self.connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def resolve_prior(self, con, raw):
        if raw.get("repo_prior_prs") is not None:
            return raw["repo_prior_prs"], "explicit", "client"
        repo = repository_key(raw)
        number = raw.get("pr_number")
        if not repo or number is None:
            return 0, "default", "unknown"
        sql = "SELECT count(*) FROM observed_prs WHERE repo_full_name=? AND pr_number<>?"
        args = [repo, number]
        cutoff = created_at_utc(raw.get("created_at"))
        if cutoff:
            sql += " AND created_at < ?"
            args.append(cutoff)
        count = con.execute(sql, args).fetchone()[0]
        return count, "history", "created_at" if cutoff else "observed_requests"

    def save(self, con, request_id, raw, features, result, prior_source, prior_basis):
        now = utc_now()
        repo, number = repository_key(raw), raw.get("pr_number")
        created = created_at_utc(raw.get("created_at"))
        con.execute("""
            INSERT INTO predictions VALUES
                (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
        """, (
            request_id, now, repo, number, created,
            json.dumps(raw, ensure_ascii=False, allow_nan=False),
            json.dumps(features, ensure_ascii=False, allow_nan=False),
            features["repo_prior_prs"], prior_source, prior_basis,
            result["merge_probability"], result["model_version"], result["elapsed_ms"],
        ))
        if repo and number is not None:
            con.execute("""
                INSERT INTO observed_prs VALUES (?, ?, ?, ?)
                ON CONFLICT(repo_full_name, pr_number) DO UPDATE SET
                    created_at=coalesce(observed_prs.created_at, excluded.created_at)
            """, (repo, number, created, now))
