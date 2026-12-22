from collections.abc import Generator

from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from backend.config import settings


class Base(DeclarativeBase):
    pass


engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False},
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    with SessionLocal() as session:
        yield session


def init_db() -> None:
    from backend import models  # noqa: F401

    Base.metadata.create_all(bind=engine)
    if engine.dialect.name == "sqlite":
        _migrate_sqlite_match_columns()


def _migrate_sqlite_match_columns() -> None:
    additions = {
        "applications": {
            "mandatory_skills": "JSON NOT NULL DEFAULT '[]'",
            "preferred_skills": "JSON NOT NULL DEFAULT '[]'",
            "matched_preferred_skills": "JSON NOT NULL DEFAULT '[]'",
            "missing_preferred_skills": "JSON NOT NULL DEFAULT '[]'",
            "partial_skill_matches": "JSON NOT NULL DEFAULT '[]'",
            "partial_preferred_matches": "JSON NOT NULL DEFAULT '[]'",
            "match_category": "VARCHAR(32)",
            "match_explanation": "TEXT",
            "score_breakdown": "JSON NOT NULL DEFAULT '{}'",
        },
        "profile": {
            "experience_years": "FLOAT",
            "education_entries": "JSON NOT NULL DEFAULT '[]'",
            "work_experience": "JSON NOT NULL DEFAULT '[]'",
        },
    }

    with engine.begin() as connection:
        inspector = inspect(connection)
        tables = set(inspector.get_table_names())
        for table, columns in additions.items():
            if table not in tables:
                continue
            existing = {column["name"] for column in inspector.get_columns(table)}
            for name, declaration in columns.items():
                if name not in existing:
                    connection.exec_driver_sql(
                        f'ALTER TABLE "{table}" ADD COLUMN "{name}" {declaration}'
                    )
