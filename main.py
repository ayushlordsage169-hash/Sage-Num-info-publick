# DEV NUM TO INFO API SRC
# main.py

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel
import sqlite3
import re

app = FastAPI(title="DEV NUM TO INFO API")

API_KEY = "@DEVCODEX"
DB_FILE = "numbers.db"


def get_db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn


def normalize(number: str) -> str:
    return re.sub(r"[^\d+]", "", number.strip())


def check_key(x_api_key: str | None):
    if x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="Invalid API key")


conn = get_db()
conn.execute("""
CREATE TABLE IF NOT EXISTS numbers (
    number TEXT PRIMARY KEY,
    name TEXT,
    country TEXT,
    carrier TEXT,
    line_type TEXT
)
""")
conn.commit()
conn.close()


class NumberInfo(BaseModel):
    number: str
    name: str | None = None
    country: str | None = None
    carrier: str | None = None
    line_type: str | None = None


@app.get("/")
def home():
    return {
        "success": True,
        "api": "DEV NUM TO INFO API",
        "status": "online"
    }


@app.get("/api/health")
def health():
    return {"success": True, "status": "online"}


@app.get("/api/lookup")
def lookup(number: str, x_api_key: str | None = Header(default=None)):
    check_key(x_api_key)
    number = normalize(number)

    conn = get_db()
    row = conn.execute(
        "SELECT number, name, country, carrier, line_type "
        "FROM numbers WHERE number = ?",
        (number,)
    ).fetchone()
    conn.close()

    if not row:
        return {
            "success": False,
            "message": "Number not found"
        }

    return {
        "success": True,
        "number": row["number"],
        "info": {
            "name": row["name"],
            "country": row["country"],
            "carrier": row["carrier"],
            "line_type": row["line_type"]
        }
    }


@app.post("/api/add")
def add_number(
    data: NumberInfo,
    x_api_key: str | None = Header(default=None)
):
    check_key(x_api_key)
    number = normalize(data.number)

    conn = get_db()
    try:
        conn.execute("""
            INSERT OR REPLACE INTO numbers
            (number, name, country, carrier, line_type)
            VALUES (?, ?, ?, ?, ?)
        """, (
            number,
            data.name,
            data.country,
            data.carrier,
            data.line_type
        ))
        conn.commit()
    finally:
        conn.close()

    return {
        "success": True,
        "message": "Number added",
        "number": number
    }


@app.delete("/api/delete")
def delete_number(
    number: str,
    x_api_key: str | None = Header(default=None)
):
    check_key(x_api_key)
    number = normalize(number)

    conn = get_db()
    cursor = conn.execute(
        "DELETE FROM numbers WHERE number = ?",
        (number,)
    )
    conn.commit()
    deleted = cursor.rowcount
    conn.close()

    if deleted == 0:
        return {
            "success": False,
            "message": "Number not found"
        }

    return {
        "success": True,
        "message": "Number deleted",
        "number": number
    }


# Run:
# pip install fastapi uvicorn
# uvicorn main:app --host 0.0.0.0 --port 8000
