import os
import sqlite3
from contextlib import contextmanager

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DB_PATH = os.environ.get("DPCRIS_DB_PATH", os.path.join(BASE_DIR, "dpcris_prototype.db"))
EXCEL_PATH = os.environ.get("DPCRIS_EXCEL_PATH", os.path.join(BASE_DIR, "data", "DPCRIS DUMMY DATA.xlsx"))


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


@contextmanager
def db_session():
    conn = get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
