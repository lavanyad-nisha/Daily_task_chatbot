"""Engine and session factory. Pure construction; no connection is opened until used."""

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker


class UnsafeTestDatabaseError(RuntimeError):
    """Raised when a test would run against a database that is not clearly a test database."""


# Exact allowlist. A substring check would accept names such as "contest_prod".
# To use a different test database, add its name here deliberately.
ALLOWED_TEST_DATABASES = frozenset({"dtb_test"})


def assert_test_database(url: str) -> None:
    name = make_url(url).database or ""
    if name not in ALLOWED_TEST_DATABASES:
        raise UnsafeTestDatabaseError(
            f"Refusing to run tests against database '{name}': "
            f"allowed test databases are {sorted(ALLOWED_TEST_DATABASES)}."
        )


# The app waits at most this long for a row another transaction holds. The bot runs as one process with blocking
# database calls, so waiting without a limit for a lock its own unfinished request holds would freeze it for good.
APP_LOCK_TIMEOUT_MS = 5000


def make_engine(url: str, *, lock_timeout_ms: int | None = None) -> Engine:
    if not url.startswith("postgresql+psycopg://"):
        raise ValueError("Database URL must use the postgresql+psycopg:// driver.")
    connect_args = {} if lock_timeout_ms is None else {"options": f"-c lock_timeout={int(lock_timeout_ms)}"}
    return create_engine(url, pool_pre_ping=True, future=True, connect_args=connect_args)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)
