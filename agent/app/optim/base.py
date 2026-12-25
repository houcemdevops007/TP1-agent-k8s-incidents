"""PostgreSQL (le pgvector du TP3, dans une base « agent » à part). BASE_URL vide = SQLite, comme au TP1."""
import os

SCHEMA = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS incidents (empreinte text PRIMARY KEY, donnees jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS file (id bigserial PRIMARY KEY, empreinte text UNIQUE NOT NULL, priorite int NOT NULL, alerte jsonb NOT NULL,
                                 cree timestamptz NOT NULL DEFAULT now(), essais int NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS cache (id bigserial PRIMARY KEY, cle text NOT NULL, texte text NOT NULL, vecteur vector, diagnostic jsonb NOT NULL, vus jsonb NOT NULL,
                                  origine text NOT NULL, cree timestamptz NOT NULL DEFAULT now(), appliquee timestamptz);
CREATE INDEX IF NOT EXISTS cache_cle ON cache (cle, cree);
"""


def url() -> str:
    return os.environ.get("BASE_URL", "")


def cnx():
    """Une connexion courte par opération, validée à la sortie du « with »."""
    import psycopg
    return psycopg.connect(url(), connect_timeout=6)


def preparer() -> None:
    if url():
        with cnx() as c:
            c.execute("SELECT pg_advisory_xact_lock(7001)")      # deux réplicas qui démarrent ensemble : un seul crée les tables
            c.execute(SCHEMA)
