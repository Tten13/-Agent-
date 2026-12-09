"""Shared environment configuration for the web app and Spark jobs."""
import base64
import os
from pathlib import Path

import pymysql
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def required_env(name):
    value = os.environ.get(name, "").strip()
    if not value or value.startswith("replace-"):
        raise RuntimeError(f"Configure {name} in .env (see .env.example)")
    return value


def encryption_key():
    try:
        key = base64.b64decode(required_env("APP_ENC_KEY"), validate=True)
    except (ValueError, RuntimeError) as exc:
        raise RuntimeError("APP_ENC_KEY must be a base64-encoded 32-byte key") from exc
    if len(key) != 32:
        raise RuntimeError("APP_ENC_KEY must decode to exactly 32 bytes")
    return key


def database_config():
    return {
        "host": os.getenv("DB_HOST", "127.0.0.1"),
        "port": int(os.getenv("DB_PORT", "3306")),
        "user": os.getenv("DB_USER", "edu_app"),
        "password": required_env("DB_PASSWORD"),
        "database": os.getenv("DB_NAME", "edu_db"),
        "charset": "utf8mb4",
        "cursorclass": pymysql.cursors.DictCursor,
    }


def jdbc_url():
    db = database_config()
    return os.getenv("JDBC_URL") or (
        f"jdbc:mysql://{db['host']}:{db['port']}/{db['database']}"
        "?serverTimezone=UTC"
    )
