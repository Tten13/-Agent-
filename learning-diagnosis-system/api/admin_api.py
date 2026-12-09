from flask import Blueprint, session, jsonify, request
import pymysql
import json
import re
from decimal import Decimal
from datetime import datetime, date, timedelta
from agent.weak_weight_learner import ensure_weak_weight_tables, get_active_weights
from typing import Optional, List, Tuple
from werkzeug.security import generate_password_hash

from common.crypto import encrypt_str, decrypt_str, sha256_hex
from common.privacy_audit import audit_access, ensure_privacy_audit_table
from integration_example import agent_model, LEARNING_LOGS, PENDING_OUTCOMES
from agent.env import ACTION_MAP

admin_bp = Blueprint("admin", __name__, url_prefix="/api/admin")

from config import database_config

DB_CONFIG = database_config()

import secrets


def get_conn():
    return pymysql.connect(**DB_CONFIG)


def require_admin_login():
    user = session.get("user")
    return user and user.get("role") == "admin"


def json_error(status: int, code: str, message: str, detail=None):
    payload = {"error": code, "message": message}
    if detail is not None:
        payload["detail"] = str(detail)
    return jsonify(payload), status




def ensure_agent_analytics_tables_admin(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_event(
          id INT AUTO_INCREMENT PRIMARY KEY,
          decision_id VARCHAR(80) NULL,
          student_id INT NOT NULL,
          action_id INT NULL,
          action_text VARCHAR(80) NULL,
          mode VARCHAR(20) NOT NULL DEFAULT 'exploit',
          confidence DECIMAL(10,6) NULL DEFAULT NULL,
          decision_margin DECIMAL(10,6) NULL DEFAULT NULL,
          epsilon DECIMAL(10,6) NULL DEFAULT NULL,
          reward DECIMAL(10,6) NULL DEFAULT NULL,
          status VARCHAR(20) NOT NULL DEFAULT 'pending',
          prev_state_json LONGTEXT NULL,
          new_state_json LONGTEXT NULL,
          scores_before_json LONGTEXT NULL,
          scores_after_json LONGTEXT NULL,
          reward_breakdown_json LONGTEXT NULL,
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          settled_at DATETIME NULL DEFAULT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_learning_update(
          id INT AUTO_INCREMENT PRIMARY KEY,
          decision_id VARCHAR(80) NULL,
          student_id INT NOT NULL,
          action_id INT NULL,
          action_text VARCHAR(80) NULL,
          reward DECIMAL(10,6) NOT NULL DEFAULT 0,
          error_value DECIMAL(10,6) NOT NULL DEFAULT 0,
          prediction_before DECIMAL(10,6) NOT NULL DEFAULT 0,
          avg_reward DECIMAL(10,6) NOT NULL DEFAULT 0,
          update_count INT NOT NULL DEFAULT 0,
          weights_before_json LONGTEXT NULL,
          weights_after_json LONGTEXT NULL,
          reward_breakdown_json LONGTEXT NULL,
          new_state_json LONGTEXT NULL,
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )

def _json_default(o):
    """Convert common non-JSON-serializable values."""

    if isinstance(o, Decimal):
        try:
            if o == o.to_integral_value():
                return int(o)
        except Exception:
            pass
        return float(o)

    if isinstance(o, (datetime, date)):
        return o.isoformat()

    return str(o)


# -------------------------
# schema helpers（兼容表名/字段名）
# -------------------------
def list_tables(cursor) -> List[str]:
    cursor.execute("SHOW TABLES")
    rows = cursor.fetchall() or []
    names = []
    for r in rows:
        names.extend(list(r.values()))
    return [str(x) for x in names]


def find_first_table(cursor, candidates: List[str], fuzzy_contains: Optional[str] = None) -> Optional[str]:
    existing = set(list_tables(cursor))
    for t in candidates:
        if t in existing:
            return t
    if fuzzy_contains:
        for t in list_tables(cursor):
            if fuzzy_contains.lower() in t.lower():
                return t
    return None


def list_columns(cursor, table_name: str) -> List[str]:
    cursor.execute(f"SHOW COLUMNS FROM `{table_name}`")
    rows = cursor.fetchall() or []
    return [str(r.get("Field")) for r in rows if r.get("Field")]


def pick_first(cols: List[str], candidates: List[str]) -> Optional[str]:
    s = set(cols)
    for c in candidates:
        if c in s:
            return c
    return None


def ensure_account_hash_column(cursor, table_name: str) -> bool:
    """Ensure account_hash column exists for encrypted account lookups."""
    try:
        cols = list_columns(cursor, table_name)
        if "account_hash" in cols:
            return True
        cursor.execute(f"ALTER TABLE `{table_name}` ADD COLUMN `account_hash` VARCHAR(64) NULL DEFAULT NULL")
        cursor.execute(f"CREATE INDEX `idx_{table_name}_account_hash` ON `{table_name}`(`account_hash`)")
        return True
    except Exception:
        return False


def resolve_user_table(cursor, role: str) -> Tuple[str, str, Optional[str], Optional[str], Optional[str]]:
    """
    返回 (table, id_col, name_col, account_col, password_col)
    - 兼容表名：student/students/student_info/tb_student，teacher/teachers/teacher_info/tb_teacher
    - 兼容字段：id/student_id/teacher_id, name/student_name/teacher_name, account/student_account/teacher_account/username, password/password/passwd/student_password/teacher_password
    """
    if role == "student":
        table = find_first_table(cursor, ["student", "students", "student_info", "tb_student"], fuzzy_contains="student")
        if not table:
            raise ValueError("cannot find student table")
        cols = list_columns(cursor, table)
        id_col = pick_first(cols, ["id", "student_id"]) or "id"
        name_col = pick_first(cols, ["name", "student_name", "username"])
        account_col = pick_first(cols, ["student_account", "account", "username", "login", "student_no"])
        password_col = pick_first(cols, ["student_password", "password", "passwd"])
        return table, id_col, name_col, account_col, password_col

    if role == "teacher":
        table = find_first_table(cursor, ["teacher", "teachers", "teacher_info", "tb_teacher"], fuzzy_contains="teacher")
        if not table:
            raise ValueError("cannot find teacher table")
        cols = list_columns(cursor, table)
        id_col = pick_first(cols, ["id", "teacher_id"]) or "id"
        name_col = pick_first(cols, ["name", "teacher_name", "username"])
        account_col = pick_first(cols, ["teacher_account", "account", "username", "login"])
        password_col = pick_first(cols, ["teacher_password", "password", "passwd"])
        return table, id_col, name_col, account_col, password_col

    raise ValueError("unsupported role")


def resolve_teacher_student_table(cursor) -> Tuple[str, str, str]:
    """
    返回 (table, teacher_id_col, student_id_col)
    兼容：
      teacher_student / teacher_students / tb_teacher_student / t_s / teacherStudent...
    字段兼容：
      teacher_id / t_id / tid / teacher
      student_id / s_id / sid / student
    """
    table = find_first_table(
        cursor,
        ["teacher_student", "teacher_students", "tb_teacher_student", "t_s", "teacherStudent", "teacher_student_rel"],
        fuzzy_contains="teacher"
    )
    if not table:
        # 再兜底：找同时包含 teacher 和 student 的表
        for t in list_tables(cursor):
            tl = t.lower()
            if "teacher" in tl and "student" in tl:
                table = t
                break

    if not table:
        raise ValueError("cannot find teacher_student relation table")

    cols = list_columns(cursor, table)
    t_col = pick_first(cols, ["teacher_id", "t_id", "tid", "teacher"])
    s_col = pick_first(cols, ["student_id", "s_id", "sid", "student"])

    if not t_col or not s_col:
        raise ValueError(f"relation table `{table}` missing teacher/student id columns")

    return table, t_col, s_col


def normalize_account(account: str) -> str:
    return (account or "").strip()


def normalize_name(name: str) -> str:
    return (name or "").strip()


def validate_account(account: str) -> Optional[str]:
    if not account:
        return "账号不能为空"
    if len(account) < 3 or len(account) > 30:
        return "账号长度需为 3-30"
    if any(c.isspace() for c in account):
        return "账号不能包含空格"
    return None


# -------------------------
# List
# -------------------------
@admin_bp.route("/students", methods=["GET"])
def list_students():
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            table, id_col, name_col, account_col, _pwd_col = resolve_user_table(cursor, "student")
            if not account_col:
                return json_error(500, "schema_error", f"{table} 表缺少账号字段")

            select_cols = [f"`{id_col}` AS id"]
            select_cols.append(f"`{name_col}` AS name" if name_col else "'' AS name")
            select_cols.append(f"`{account_col}` AS account")

            cursor.execute(f"SELECT {', '.join(select_cols)} FROM `{table}` ORDER BY `{id_col}` ASC")
            rows = cursor.fetchall() or []
            # 隐私：解密敏感字段（name/account）并记录访问审计
            for r in rows:
                sid = r.get("id")
                r["name"] = decrypt_str(r.get("name"))
                r["account"] = decrypt_str(r.get("account"))
                audit_access(cursor, action="VIEW", object_type="student", object_id=sid, fields=["name","account"])

        return jsonify({"students": rows})
    except Exception as e:
        return json_error(500, "db_error", "获取学生列表失败", e)
    finally:
        conn.close()


# -------------------------
# Privacy MVP (Encryption + Audit + Compliance Report)
# -------------------------


def ensure_privacy_field_registry_table(cur) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS privacy_field_registry(
          id INT AUTO_INCREMENT PRIMARY KEY,
          table_name VARCHAR(64) NOT NULL,
          column_name VARCHAR(64) NOT NULL,
          object_type VARCHAR(32) NOT NULL,
          enabled TINYINT NOT NULL DEFAULT 1,
          updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
          UNIQUE KEY uniq_field(table_name, column_name)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )


def ensure_privacy_compliance_report_table(cur) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS privacy_compliance_report(
          id INT AUTO_INCREMENT PRIMARY KEY,
          report_month VARCHAR(7) NOT NULL,
          content_json LONGTEXT NOT NULL,
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          UNIQUE KEY uniq_month(report_month)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )


def upsert_default_privacy_fields(cur) -> None:
    """Register default sensitive fields for student/teacher (name+account).

    We resolve the actual table/column names dynamically and upsert into registry.
    """
    ensure_privacy_field_registry_table(cur)
    for role in ("student", "teacher"):
        table, _id, name_col, acc_col, _pwd = resolve_user_table(cur, role)
        for col in (name_col, acc_col):
            if not col:
                continue
            cur.execute(
                """
                INSERT INTO privacy_field_registry(table_name, column_name, object_type, enabled)
                VALUES(%s,%s,%s,1)
                ON DUPLICATE KEY UPDATE object_type=VALUES(object_type), enabled=1
                """,
                (table, col, role),
            )


def _month_like(s: str) -> bool:
    if not s or len(s) != 7:
        return False
    y, m = s.split("-", 1)
    return y.isdigit() and m.isdigit() and (1 <= int(m) <= 12)


@admin_bp.get("/privacy/status")
def privacy_status():
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            upsert_default_privacy_fields(cur)
            cur.execute("SELECT table_name, column_name, object_type, enabled, updated_at FROM privacy_field_registry ORDER BY object_type, table_name")
            fields = cur.fetchall() or []

            # best-effort encryption check by sampling first non-null value
            for f in fields:
                table = f.get("table_name")
                col = f.get("column_name")
                try:
                    cur.execute(f"SELECT `{col}` AS v FROM `{table}` WHERE `{col}` IS NOT NULL AND `{col}`<>'' LIMIT 1")
                    r = cur.fetchone() or {}
                    f["sample_encrypted"] = bool(str(r.get("v") or "").startswith("enc:"))
                except Exception:
                    f["sample_encrypted"] = None

        conn.commit()
        return jsonify({"ok": True, "fields": fields})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "获取隐私状态失败", e)
    finally:
        conn.close()


def _json_default(o):
    if isinstance(o, Decimal):
        try:
            if o == o.to_integral_value():
                return int(o)
        except Exception:
            pass
        return float(o)
    if isinstance(o, (datetime, date)):
        return o.isoformat()
    return str(o)


@admin_bp.post("/privacy/report/generate")
def generate_privacy_report():
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    month = (request.args.get("month") or "").strip()
    if not _month_like(month):
        return json_error(400, "bad_input", "month 参数需为 YYYY-MM")

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            # 1) 确保表存在（你项目里已有这些 ensure 函数/逻辑就沿用）
            ensure_privacy_audit_table(cur)
            ensure_privacy_compliance_report_table(cur)
            upsert_default_privacy_fields(cur)

            # 2) 统计：按角色
            cur.execute(
                """
                SELECT
                  actor_role,
                  COUNT(1) AS total,
                  SUM(CASE WHEN decision='DENY' THEN 1 ELSE 0 END) AS denied
                FROM privacy_audit_log
                WHERE DATE_FORMAT(created_at, '%%Y-%%m')=%s
                GROUP BY actor_role
                ORDER BY total DESC
                """,
                (month,),
            )
            by_role = cur.fetchall() or []

            # 3) 总计
            cur.execute(
                """
                SELECT
                  COUNT(1) AS total,
                  SUM(CASE WHEN decision='DENY' THEN 1 ELSE 0 END) AS denied
                FROM privacy_audit_log
                WHERE DATE_FORMAT(created_at, '%%Y-%%m')=%s
                """,
                (month,),
            )
            overall = cur.fetchone() or {"total": 0, "denied": 0}

            # 4) Top 访问字段
            cur.execute(
                """
                SELECT object_type, fields, COUNT(1) AS cnt
                FROM privacy_audit_log
                WHERE DATE_FORMAT(created_at, '%%Y-%%m')=%s
                GROUP BY object_type, fields
                ORDER BY cnt DESC
                LIMIT 50
                """,
                (month,),
            )
            top_fields = cur.fetchall() or []

            # 5) 敏感字段登记
            cur.execute(
                "SELECT table_name, column_name, object_type, enabled FROM privacy_field_registry WHERE enabled=1"
            )
            registry = cur.fetchall() or []

            content = {
                "report_month": month,
                "overall": overall,
                "audit_by_role": by_role,
                "top_access_fields": top_fields,
                "registered_sensitive_fields": registry,
            }

            # 6) 写入报告（可重复生成同月报告）
            cur.execute(
                """
                INSERT INTO privacy_compliance_report(report_month, content_json)
                VALUES(%s,%s)
                ON DUPLICATE KEY UPDATE content_json=VALUES(content_json)
                """,
                (month, json.dumps(content, ensure_ascii=False, default=_json_default)),
            )

        conn.commit()
        return jsonify({"ok": True, "month": month, "report": content})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "生成隐私合规报告失败", e)
    finally:
        conn.close()

@admin_bp.get("/privacy/report")
def get_privacy_report():
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    month = (request.args.get("month") or "").strip()
    if not _month_like(month):
        return json_error(400, "bad_input", "month 参数需为 YYYY-MM")

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ensure_privacy_compliance_report_table(cur)
            cur.execute(
                "SELECT content_json, created_at FROM privacy_compliance_report WHERE report_month=%s LIMIT 1",
                (month,),
            )
            row = cur.fetchone()
            if not row:
                return json_error(404, "not_found", "该月份尚未生成报告")
            content = json.loads(row.get("content_json") or "{}")
            return jsonify({"ok": True, "month": month, "created_at": str(row.get("created_at") or ""), "report": content})
    except Exception as e:
        return json_error(500, "db_error", "获取隐私合规报告失败", e)
    finally:
        conn.close()


@admin_bp.route("/teachers", methods=["GET"])
def list_teachers():
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            table, id_col, name_col, account_col, _pwd_col = resolve_user_table(cursor, "teacher")
            if not account_col:
                return json_error(500, "schema_error", f"{table} 表缺少账号字段")

            select_cols = [f"`{id_col}` AS id"]
            select_cols.append(f"`{name_col}` AS name" if name_col else "'' AS name")
            select_cols.append(f"`{account_col}` AS account")

            cursor.execute(f"SELECT {', '.join(select_cols)} FROM `{table}` ORDER BY `{id_col}` ASC")
            rows = cursor.fetchall() or []
            for r in rows:
                tid = r.get("id")
                r["name"] = decrypt_str(r.get("name"))
                r["account"] = decrypt_str(r.get("account"))
                audit_access(cursor, action="VIEW", object_type="teacher", object_id=tid, fields=["name","account"])

        return jsonify({"teachers": rows})
    except Exception as e:
        return json_error(500, "db_error", "获取教师列表失败", e)
    finally:
        conn.close()


# -------------------------
# Create
# -------------------------
@admin_bp.route("/students", methods=["POST"])
def create_student():
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    data = request.get_json(silent=True) or {}
    name = normalize_name(data.get("name"))
    account = normalize_account(data.get("account"))
    password = data.get("password") or ""
    if not 6 <= len(password) <= 50:
        return json_error(400, "invalid_password", "密码长度需为 6-50")

    msg = validate_account(account)
    if msg:
        return json_error(400, "bad_input", msg)

    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            table, id_col, name_col, account_col, pwd_col = resolve_user_table(cursor, "student")
            if not (account_col and pwd_col):
                return json_error(500, "schema_error", f"{table} 表缺少账号/密码字段")

            has_hash = ensure_account_hash_column(cursor, table)
            if has_hash:
                cursor.execute(f"SELECT `{id_col}` AS id FROM `{table}` WHERE account_hash=%s LIMIT 1", (sha256_hex(account),))
            else:
                cursor.execute(f"SELECT `{id_col}` AS id FROM `{table}` WHERE `{account_col}`=%s LIMIT 1", (account,))
            if cursor.fetchone():
                return json_error(409, "account_exists", "账号已存在")

            pwd_hash = generate_password_hash(password)

            enc_account = encrypt_str(account)
            enc_name = encrypt_str(name) if name else None

            if name_col:
                if has_hash:
                    cursor.execute(
                        f"INSERT INTO `{table}`(`{name_col}`, `{account_col}`, `account_hash`, `{pwd_col}`) VALUES(%s,%s,%s,%s)",
                        (enc_name, enc_account, sha256_hex(account), pwd_hash)
                    )
                else:
                    cursor.execute(
                        f"INSERT INTO `{table}`(`{name_col}`, `{account_col}`, `{pwd_col}`) VALUES(%s,%s,%s)",
                        (enc_name, enc_account, pwd_hash)
                    )
            else:
                if has_hash:
                    cursor.execute(
                        f"INSERT INTO `{table}`(`{account_col}`, `account_hash`, `{pwd_col}`) VALUES(%s,%s,%s)",
                        (enc_account, sha256_hex(account), pwd_hash)
                    )
                else:
                    cursor.execute(
                        f"INSERT INTO `{table}`(`{account_col}`, `{pwd_col}`) VALUES(%s,%s)",
                        (enc_account, pwd_hash)
                    )

            conn.commit()
            new_id = cursor.lastrowid

        return jsonify({"ok": True, "id": int(new_id)})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "创建学生失败", e)
    finally:
        conn.close()


@admin_bp.route("/teachers", methods=["POST"])
def create_teacher():
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    data = request.get_json(silent=True) or {}
    name = normalize_name(data.get("name"))
    account = normalize_account(data.get("account"))
    password = data.get("password") or ""
    if not 6 <= len(password) <= 50:
        return json_error(400, "invalid_password", "密码长度需为 6-50")

    msg = validate_account(account)
    if msg:
        return json_error(400, "bad_input", msg)

    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            table, id_col, name_col, account_col, pwd_col = resolve_user_table(cursor, "teacher")
            if not (account_col and pwd_col):
                return json_error(500, "schema_error", f"{table} 表缺少账号/密码字段")

            has_hash = ensure_account_hash_column(cursor, table)
            if has_hash:
                cursor.execute(f"SELECT `{id_col}` AS id FROM `{table}` WHERE account_hash=%s LIMIT 1", (sha256_hex(account),))
            else:
                cursor.execute(f"SELECT `{id_col}` AS id FROM `{table}` WHERE `{account_col}`=%s LIMIT 1", (account,))
            if cursor.fetchone():
                return json_error(409, "account_exists", "账号已存在")

            pwd_hash = generate_password_hash(password)

            enc_account = encrypt_str(account)
            enc_name = encrypt_str(name) if name else None

            if name_col:
                if has_hash:
                    cursor.execute(
                        f"INSERT INTO `{table}`(`{name_col}`, `{account_col}`, `account_hash`, `{pwd_col}`) VALUES(%s,%s,%s,%s)",
                        (enc_name, enc_account, sha256_hex(account), pwd_hash)
                    )
                else:
                    cursor.execute(
                        f"INSERT INTO `{table}`(`{name_col}`, `{account_col}`, `{pwd_col}`) VALUES(%s,%s,%s)",
                        (enc_name, enc_account, pwd_hash)
                    )
            else:
                if has_hash:
                    cursor.execute(
                        f"INSERT INTO `{table}`(`{account_col}`, `account_hash`, `{pwd_col}`) VALUES(%s,%s,%s)",
                        (enc_account, sha256_hex(account), pwd_hash)
                    )
                else:
                    cursor.execute(
                        f"INSERT INTO `{table}`(`{account_col}`, `{pwd_col}`) VALUES(%s,%s)",
                        (enc_account, pwd_hash)
                    )

            conn.commit()
            new_id = cursor.lastrowid

        return jsonify({"ok": True, "id": int(new_id)})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "创建教师失败", e)
    finally:
        conn.close()


# -------------------------
# Update
# -------------------------
@admin_bp.route("/students/<int:user_id>", methods=["PUT"])
def update_student(user_id: int):
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    data = request.get_json(silent=True) or {}
    name = normalize_name(data.get("name"))
    account = normalize_account(data.get("account"))
    password = data.get("password")  # 可选：为空则不改

    if account:
        msg = validate_account(account)
        if msg:
            return json_error(400, "bad_input", msg)

    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            table, id_col, name_col, account_col, pwd_col = resolve_user_table(cursor, "student")
            if not (account_col and pwd_col):
                return json_error(500, "schema_error", f"{table} 表缺少账号/密码字段")

            cursor.execute(f"SELECT `{id_col}` AS id FROM `{table}` WHERE `{id_col}`=%s LIMIT 1", (user_id,))
            if not cursor.fetchone():
                return json_error(404, "not_found", "学生不存在")

            has_hash = ensure_account_hash_column(cursor, table)
            if data.get("account") is not None:
                if has_hash:
                    cursor.execute(
                        f"SELECT `{id_col}` AS id FROM `{table}` WHERE account_hash=%s AND `{id_col}`<>%s LIMIT 1",
                        (sha256_hex(account), user_id)
                    )
                else:
                    cursor.execute(
                        f"SELECT `{id_col}` AS id FROM `{table}` WHERE `{account_col}`=%s AND `{id_col}`<>%s LIMIT 1",
                        (account, user_id)
                    )
                if cursor.fetchone():
                    return json_error(409, "account_exists", "账号已被占用")

            sets = []
            params = []

            if name_col and data.get("name") is not None:
                sets.append(f"`{name_col}`=%s")
                params.append(encrypt_str(name) if name else None)

            if data.get("account") is not None:
                sets.append(f"`{account_col}`=%s")
                params.append(encrypt_str(account))
                if has_hash:
                    sets.append("`account_hash`=%s")
                    params.append(sha256_hex(account))

            if password:
                sets.append(f"`{pwd_col}`=%s")
                params.append(generate_password_hash(password))

            if not sets:
                return jsonify({"ok": True})

            params.append(user_id)
            cursor.execute(
                f"UPDATE `{table}` SET {', '.join(sets)} WHERE `{id_col}`=%s",
                tuple(params)
            )
            conn.commit()

        return jsonify({"ok": True})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "更新学生失败", e)
    finally:
        conn.close()


@admin_bp.route("/teachers/<int:user_id>", methods=["PUT"])
def update_teacher(user_id: int):
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    data = request.get_json(silent=True) or {}
    name = normalize_name(data.get("name"))
    account = normalize_account(data.get("account"))
    password = data.get("password")

    if account:
        msg = validate_account(account)
        if msg:
            return json_error(400, "bad_input", msg)

    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            table, id_col, name_col, account_col, pwd_col = resolve_user_table(cursor, "teacher")
            if not (account_col and pwd_col):
                return json_error(500, "schema_error", f"{table} 表缺少账号/密码字段")

            cursor.execute(f"SELECT `{id_col}` AS id FROM `{table}` WHERE `{id_col}`=%s LIMIT 1", (user_id,))
            if not cursor.fetchone():
                return json_error(404, "not_found", "教师不存在")

            has_hash = ensure_account_hash_column(cursor, table)
            if data.get("account") is not None:
                if has_hash:
                    cursor.execute(
                        f"SELECT `{id_col}` AS id FROM `{table}` WHERE account_hash=%s AND `{id_col}`<>%s LIMIT 1",
                        (sha256_hex(account), user_id)
                    )
                else:
                    cursor.execute(
                        f"SELECT `{id_col}` AS id FROM `{table}` WHERE `{account_col}`=%s AND `{id_col}`<>%s LIMIT 1",
                        (account, user_id)
                    )
                if cursor.fetchone():
                    return json_error(409, "account_exists", "账号已被占用")

            sets = []
            params = []

            if name_col and data.get("name") is not None:
                sets.append(f"`{name_col}`=%s")
                params.append(encrypt_str(name) if name else None)

            if data.get("account") is not None:
                sets.append(f"`{account_col}`=%s")
                params.append(encrypt_str(account))
                if has_hash:
                    sets.append("`account_hash`=%s")
                    params.append(sha256_hex(account))

            if password:
                sets.append(f"`{pwd_col}`=%s")
                params.append(generate_password_hash(password))

            if not sets:
                return jsonify({"ok": True})

            params.append(user_id)
            cursor.execute(
                f"UPDATE `{table}` SET {', '.join(sets)} WHERE `{id_col}`=%s",
                tuple(params)
            )
            conn.commit()

        return jsonify({"ok": True})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "更新教师失败", e)
    finally:
        conn.close()


# -------------------------
# Delete
# -------------------------
@admin_bp.route("/students/<int:user_id>", methods=["DELETE"])
def delete_student(user_id: int):
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            table, id_col, _name_col, _account_col, _pwd_col = resolve_user_table(cursor, "student")
            cursor.execute(f"DELETE FROM `{table}` WHERE `{id_col}`=%s", (user_id,))
            conn.commit()
        return jsonify({"ok": True})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "删除学生失败", e)
    finally:
        conn.close()


@admin_bp.route("/teachers/<int:user_id>", methods=["DELETE"])
def delete_teacher(user_id: int):
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            table, id_col, _name_col, _account_col, _pwd_col = resolve_user_table(cursor, "teacher")
            cursor.execute(f"DELETE FROM `{table}` WHERE `{id_col}`=%s", (user_id,))
            conn.commit()
        return jsonify({"ok": True})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "删除教师失败", e)
    finally:
        conn.close()


# -------------------------
# Reset password
# -------------------------
@admin_bp.route("/students/<int:user_id>/reset_password", methods=["POST"])
def reset_student_password(user_id: int):
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    new_password = secrets.token_urlsafe(12)
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            table, id_col, _name_col, _account_col, pwd_col = resolve_user_table(cursor, "student")
            if not pwd_col:
                return json_error(500, "schema_error", f"{table} 表缺少密码字段")

            cursor.execute(
                f"UPDATE `{table}` SET `{pwd_col}`=%s WHERE `{id_col}`=%s",
                (generate_password_hash(new_password), user_id)
            )
            conn.commit()

        return jsonify({"ok": True, "new_password": new_password})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "重置学生密码失败", e)
    finally:
        conn.close()


@admin_bp.route("/teachers/<int:user_id>/reset_password", methods=["POST"])
def reset_teacher_password(user_id: int):
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    new_password = secrets.token_urlsafe(12)
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            table, id_col, _name_col, _account_col, pwd_col = resolve_user_table(cursor, "teacher")
            if not pwd_col:
                return json_error(500, "schema_error", f"{table} 表缺少密码字段")

            cursor.execute(
                f"UPDATE `{table}` SET `{pwd_col}`=%s WHERE `{id_col}`=%s",
                (generate_password_hash(new_password), user_id)
            )
            conn.commit()

        return jsonify({"ok": True, "new_password": new_password})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "重置教师密码失败", e)
    finally:
        conn.close()


# =========================================================
# ✅ 师生分配（teacher_student）——全面自适应
# =========================================================

@admin_bp.route("/assign/teachers", methods=["GET"])
def assign_teachers():
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            table, id_col, name_col, account_col, _pwd = resolve_user_table(cursor, "teacher")
            cols = [f"`{id_col}` AS id"]
            cols.append(f"`{name_col}` AS name" if name_col else "'' AS name")
            cols.append(f"`{account_col}` AS account" if account_col else "'' AS account")
            cursor.execute(f"SELECT {', '.join(cols)} FROM `{table}` ORDER BY `{id_col}` ASC")
            rows = cursor.fetchall() or []
        return jsonify({"teachers": rows})
    except Exception as e:
        return json_error(500, "db_error", "获取教师列表失败", e)
    finally:
        conn.close()


@admin_bp.route("/assign/students", methods=["GET"])
def assign_students():
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            table, id_col, name_col, account_col, _pwd = resolve_user_table(cursor, "student")
            cols = [f"`{id_col}` AS id"]
            cols.append(f"`{name_col}` AS name" if name_col else "'' AS name")
            cols.append(f"`{account_col}` AS account" if account_col else "'' AS account")
            cursor.execute(f"SELECT {', '.join(cols)} FROM `{table}` ORDER BY `{id_col}` ASC")
            rows = cursor.fetchall() or []
        return jsonify({"students": rows})
    except Exception as e:
        return json_error(500, "db_error", "获取学生列表失败", e)
    finally:
        conn.close()


@admin_bp.route("/assign/list/<int:teacher_id>", methods=["GET"])
def assign_list(teacher_id: int):
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            rel_table, rel_tid, rel_sid = resolve_teacher_student_table(cursor)
            s_table, s_id, s_name, s_account, _ = resolve_user_table(cursor, "student")

            cols = [f"s.`{s_id}` AS id"]
            cols.append(f"s.`{s_name}` AS name" if s_name else "'' AS name")
            cols.append(f"s.`{s_account}` AS account" if s_account else "'' AS account")

            cursor.execute(
                f"""
                SELECT {', '.join(cols)}
                FROM `{rel_table}` ts
                JOIN `{s_table}` s ON s.`{s_id}` = ts.`{rel_sid}`
                WHERE ts.`{rel_tid}` = %s
                ORDER BY s.`{s_id}` ASC
                """,
                (teacher_id,)
            )
            rows = cursor.fetchall() or []

        return jsonify({"teacher_id": teacher_id, "students": rows})
    except Exception as e:
        return json_error(500, "db_error", "获取分配学生列表失败", e)
    finally:
        conn.close()


@admin_bp.route("/assign", methods=["POST"])
def assign_add():
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    data = request.get_json(silent=True) or {}
    teacher_id = data.get("teacher_id")
    student_id = data.get("student_id")
    if teacher_id is None or student_id is None:
        return json_error(400, "bad_input", "teacher_id 与 student_id 必填")

    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            rel_table, rel_tid, rel_sid = resolve_teacher_student_table(cursor)

            cursor.execute(
                f"SELECT 1 FROM `{rel_table}` WHERE `{rel_tid}`=%s AND `{rel_sid}`=%s LIMIT 1",
                (teacher_id, student_id)
            )
            if cursor.fetchone():
                return jsonify({"ok": True, "already": True})

            cursor.execute(
                f"INSERT INTO `{rel_table}`(`{rel_tid}`, `{rel_sid}`) VALUES(%s,%s)",
                (teacher_id, student_id)
            )
            conn.commit()

        return jsonify({"ok": True})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "分配失败", e)
    finally:
        conn.close()


@admin_bp.route("/assign", methods=["DELETE"])
def assign_remove():
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    data = request.get_json(silent=True) or {}
    teacher_id = data.get("teacher_id")
    student_id = data.get("student_id")
    if teacher_id is None or student_id is None:
        return json_error(400, "bad_input", "teacher_id 与 student_id 必填")

    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            rel_table, rel_tid, rel_sid = resolve_teacher_student_table(cursor)
            cursor.execute(
                f"DELETE FROM `{rel_table}` WHERE `{rel_tid}`=%s AND `{rel_sid}`=%s",
                (teacher_id, student_id)
            )
            conn.commit()
        return jsonify({"ok": True})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "移除失败", e)
    finally:
        conn.close()


# -------------------------
# Agent weak-point weights (A+B)
# -------------------------
@admin_bp.route("/agent/weights", methods=["GET"])
def get_agent_weights():
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ensure_weak_weight_tables(cur)
            w = get_active_weights(cur)
            updated_at = w.get("updated_at")
        conn.commit()
        return jsonify({"ok": True, "weights": w, "updated_at": updated_at})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "获取权重失败", e)
    finally:
        conn.close()


def _normalize_weights(payload: dict):
    keys = ["w_wrong_rate", "w_recency", "w_streak", "w_impact"]
    vals = []
    for k in keys:
        v = payload.get(k)
        try:
            v = float(v)
        except Exception:
            v = 0.0
        if v < 0:
            v = 0.0
        vals.append(v)
    s = sum(vals)
    if s <= 0:
        # default
        vals = [0.45, 0.25, 0.20, 0.10]
        s = sum(vals)
    vals = [v / s for v in vals]
    return dict(zip(keys, vals))


@admin_bp.route("/agent/weights", methods=["POST"])
def set_agent_weights():
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    user = session.get("user") or {}
    admin_id = int(user.get("ref_id") or 0)

    data = request.get_json(silent=True) or {}
    nw = _normalize_weights(data)
    lr = data.get("lr", None)
    try:
        lr = float(lr) if lr is not None else None
    except Exception:
        lr = None
    if lr is not None:
        if lr < 0:
            lr = 0.0
        if lr > 1:
            lr = 1.0

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ensure_weak_weight_tables(cur)

            # read old
            old_w = get_active_weights(cur)

            # update active row (assume 1 row active=1)
            sets = [
                ("w_wrong_rate", nw["w_wrong_rate"]),
                ("w_recency", nw["w_recency"]),
                ("w_streak", nw["w_streak"]),
                ("w_impact", nw["w_impact"]),
            ]
            if lr is not None:
                sets.append(("lr", lr))

            set_sql = ", ".join([f"{k}=%s" for k, _ in sets])
            params = [v for _, v in sets]

            cur.execute(
                f"UPDATE agent_weak_weight_config SET {set_sql} WHERE active=1 LIMIT 1",
                tuple(params),
            )

            # fetch new
            new_w = get_active_weights(cur)

            # write history as evidence (reward=0 for manual)
            cur.execute(
                """
                INSERT INTO agent_weak_weight_history(config_id, reward, features_json, old_weights_json, new_weights_json, reason)
                VALUES(1, 0, %s, %s, %s, %s)
                """,
                (
                    json.dumps({}, ensure_ascii=False),
                    json.dumps(old_w, ensure_ascii=False),
                    json.dumps(new_w, ensure_ascii=False),
                    f"manual_update by admin:{admin_id}",
                ),
            )

        conn.commit()
        return jsonify({"ok": True, "weights": new_w})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "保存权重失败", e)
    finally:
        conn.close()


# -------------------------
# Weekly Analytics (PySpark) - 方向3
# -------------------------
def ensure_weekly_analytics_table(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS weekly_analytics(
          id INT AUTO_INCREMENT PRIMARY KEY,
          report_key VARCHAR(50) NOT NULL,
          scope VARCHAR(20) NOT NULL DEFAULT 'global',
          teacher_id INT NULL DEFAULT NULL,
          start_at DATETIME NOT NULL,
          end_at DATETIME NOT NULL,
          content_json LONGTEXT NOT NULL,
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          UNIQUE KEY uq_report_scope(report_key, scope, teacher_id),
          INDEX idx_created(created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )


from typing import Optional

def _parse_week_range(
    week: Optional[str],
    start: Optional[str],
    end: Optional[str],
):

    """
    支持三种传参：
    - week=YYYY-WW（ISO week），例如 2026-05
    - start=YYYY-MM-DD & end=YYYY-MM-DD
    - 都不传：默认最近7天
    返回：(report_key, start_dt, end_dt)
    """
    if week:
        week = week.strip()
        if not re.match(r"^\d{4}-\d{2}$", week):
            raise ValueError("week 参数需为 YYYY-WW（ISO周，例如 2026-05）")
        y = int(week[:4])
        w = int(week[5:])
        # ISO week: Monday as day 1
        start_dt = datetime.fromisocalendar(y, w, 1)
        end_dt = start_dt + timedelta(days=7)
        report_key = week
        return report_key, start_dt, end_dt

    if start and end:
        try:
            start_dt = datetime.strptime(start.strip(), "%Y-%m-%d")
            end_dt = datetime.strptime(end.strip(), "%Y-%m-%d") + timedelta(days=1)
        except Exception:
            raise ValueError("start/end 参数需为 YYYY-MM-DD")
        report_key = f"{start_dt.date().isoformat()}_{(end_dt - timedelta(days=1)).date().isoformat()}"
        return report_key, start_dt, end_dt

    # default last 7 days
    end_dt = datetime.now()
    start_dt = end_dt - timedelta(days=7)
    report_key = f"last7d_{end_dt.strftime('%Y%m%d')}"
    return report_key, start_dt, end_dt


@admin_bp.post("/jobs/weekly_report/generate")
def generate_weekly_report_job():
    """
    触发 PySpark 周报（离线聚合产物），落库 weekly_analytics。
    Query:
      - week=YYYY-WW（ISO周，例如 2026-05）
      - 或 start=YYYY-MM-DD&end=YYYY-MM-DD
    """
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    week = request.args.get("week")
    start = request.args.get("start")
    end = request.args.get("end")

    try:
        report_key, start_dt, end_dt = _parse_week_range(week, start, end)
    except Exception as e:
        return json_error(400, "bad_input", "参数错误", e)

    # 运行 Spark 计算（失败也给出明确错误）
    try:
        from spark.weekly_report import generate_weekly_report as spark_generate_weekly_report
    except Exception as e:
        return json_error(500, "spark_import_error", "PySpark 组件不可用（请确认安装 pyspark/Java）", e)

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ensure_weekly_analytics_table(cur)

        # 直接复用本项目 DB_CONFIG（由 get_conn 定义）；这里从配置中拷贝连接参数
        db_cfg = DB_CONFIG.copy()
        # spark 模块使用 DictCursor
        db_cfg["cursorclass"] = pymysql.cursors.DictCursor

        report = spark_generate_weekly_report(db_cfg, start_dt, end_dt)

        with conn.cursor() as cur:
            ensure_weekly_analytics_table(cur)

            # upsert global
            cur.execute(
                """
                INSERT INTO weekly_analytics(report_key, scope, teacher_id, start_at, end_at, content_json)
                VALUES(%s,'global',NULL,%s,%s,%s)
                ON DUPLICATE KEY UPDATE
                  start_at=VALUES(start_at),
                  end_at=VALUES(end_at),
                  content_json=VALUES(content_json)
                """,
                (report_key, start_dt, end_dt, json.dumps(report, ensure_ascii=False, default=_json_default)),
            )

            # upsert per teacher
            for t in report.get("by_teacher") or []:
                tid = int(t.get("teacher_id") or 0)
                cur.execute(
                    """
                    INSERT INTO weekly_analytics(report_key, scope, teacher_id, start_at, end_at, content_json)
                    VALUES(%s,'teacher',%s,%s,%s,%s)
                    ON DUPLICATE KEY UPDATE
                      start_at=VALUES(start_at),
                      end_at=VALUES(end_at),
                      content_json=VALUES(content_json)
                    """,
                    (report_key, tid, start_dt, end_dt, json.dumps(t, ensure_ascii=False, default=_json_default)),
                )

        conn.commit()
        return jsonify({"ok": True, "report_key": report_key, "start": str(start_dt), "end": str(end_dt), "report": report})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "生成周报失败", e)
    finally:
        conn.close()


@admin_bp.get("/jobs/weekly_report/latest")
def get_latest_weekly_report():
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ensure_weekly_analytics_table(cur)
            cur.execute(
                """
                SELECT report_key, start_at, end_at, content_json, created_at
                FROM weekly_analytics
                WHERE scope='global'
                ORDER BY created_at DESC
                LIMIT 1
                """
            )
            row = cur.fetchone()
            if not row:
                return jsonify({"ok": True, "item": None})

            item = {
                "report_key": row.get("report_key"),
                "start_at": str(row.get("start_at") or ""),
                "end_at": str(row.get("end_at") or ""),
                "created_at": str(row.get("created_at") or ""),
                "report": json.loads(row.get("content_json") or "{}"),
            }
        conn.commit()
        return jsonify({"ok": True, "item": item})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "获取周报失败", e)
    finally:
        conn.close()




@admin_bp.route("/agent/overview", methods=["GET"])
def agent_overview():
    if not require_admin_login():
        return json_error(401, "unauthorized", "需要管理员登录")

    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            ensure_agent_analytics_tables_admin(cursor)

            cursor.execute("SELECT COUNT(*) AS cnt FROM agent_event WHERE DATE(created_at)=CURDATE()")
            decisions_today = int((cursor.fetchone() or {}).get("cnt") or 0)

            cursor.execute("""
                SELECT COUNT(*) AS cnt FROM agent_event
                WHERE COALESCE(status,'pending')='pending'
                  AND TRIM(COALESCE(knowledge_point, '')) <> ''
                  AND TRIM(COALESCE(rule_code, '')) <> ''
            """)
            pending_events = int((cursor.fetchone() or {}).get("cnt") or 0)

            cursor.execute("SELECT COUNT(*) AS cnt FROM agent_learning_update WHERE created_at >= DATE_SUB(NOW(), INTERVAL 7 DAY)")
            handled_last7 = int((cursor.fetchone() or {}).get("cnt") or 0)

            cursor.execute("SELECT COUNT(DISTINCT student_id) AS cnt FROM agent_learning_update WHERE created_at >= DATE_SUB(NOW(), INTERVAL 7 DAY)")
            focus_students_last7 = int((cursor.fetchone() or {}).get("cnt") or 0)

            cursor.execute("""
                SELECT COALESCE(action_text, CONCAT('动作', action_id)) AS action_name,
                       COUNT(*) AS cnt,
                       AVG(reward) AS avg_reward
                FROM agent_event
                WHERE reward IS NOT NULL
                GROUP BY COALESCE(action_text, CONCAT('动作', action_id))
                ORDER BY cnt DESC, action_name ASC
            """)
            effect_overview = []
            for row in (cursor.fetchall() or []):
                avg_reward = float(row.get("avg_reward") or 0.0)
                effect_overview.append({
                    "action": row.get("action_name") or "未知策略",
                    "value": "效果较好" if avg_reward > 0.15 else ("效果一般" if avg_reward >= -0.05 else "效果偏弱"),
                    "avg_reward": round(avg_reward, 4),
                    "count": int(row.get("cnt") or 0),
                })

            cursor.execute("""
                SELECT student_id, decision_id, action_text, reward, error_value, update_count, created_at
                FROM agent_learning_update
                ORDER BY created_at DESC
                LIMIT 10
            """)
            recent_updates = [{
                "student_id": item.get("student_id"),
                "decision_id": item.get("decision_id"),
                "action": item.get("action_text") or "-",
                "reward": round(float(item.get("reward") or 0.0), 4),
                "error": round(float(item.get("error_value") or 0.0), 4),
                "update_count": int(item.get("update_count") or 0),
                "created_at": str(item.get("created_at") or ""),
            } for item in (cursor.fetchall() or [])]

            hot_knowledge_points = []
            tables = set(list_tables(cursor))
            if "weak_point" in tables:
                wp_cols = set(list_columns(cursor, "weak_point"))
                if "created_at" in wp_cols:
                    cursor.execute("""
                        SELECT knowledge_point, COUNT(*) AS cnt
                        FROM weak_point
                        WHERE created_at >= DATE_SUB(NOW(), INTERVAL 7 DAY)
                          AND TRIM(COALESCE(knowledge_point, '')) <> ''
                          AND knowledge_point NOT IN ('未知', '未知知识点', '未标注知识点', 'None', 'null')
                        GROUP BY knowledge_point
                        ORDER BY cnt DESC, knowledge_point ASC
                        LIMIT 8
                    """)
                else:
                    cursor.execute("""
                        SELECT knowledge_point, COUNT(*) AS cnt
                        FROM weak_point
                        WHERE TRIM(COALESCE(knowledge_point, '')) <> ''
                          AND knowledge_point NOT IN ('未知', '未知知识点', '未标注知识点', 'None', 'null')
                        GROUP BY knowledge_point
                        ORDER BY cnt DESC, knowledge_point ASC
                        LIMIT 8
                    """)
                hot_knowledge_points = [{
                    "knowledge_point": row.get("knowledge_point") or "未知",
                    "count": int(row.get("cnt") or 0),
                } for row in (cursor.fetchall() or [])]

            cursor.execute("""
                SELECT student_id, COALESCE(action_text, CONCAT('动作', action_id)) AS action_name,
                       reward, COALESCE(settled_at, created_at) AS event_time
                FROM agent_event
                WHERE reward IS NOT NULL
                ORDER BY COALESCE(settled_at, created_at) DESC
                LIMIT 5
            """)
            strategy_changes = [
                f"学生{row.get('student_id')}：动作“{row.get('action_name') or '-'}”已结算，reward={round(float(row.get('reward') or 0.0), 4)}，时间={str(row.get('event_time') or '')}。"
                for row in (cursor.fetchall() or [])
            ]

            policy_snapshot = agent_model.get_policy_snapshot()
            current_weights = {
                "epsilon": round(float(policy_snapshot.get("epsilon") or 0.0), 4),
                "lr": round(float(policy_snapshot.get("lr") or 0.0), 4),
                "update_count": int(policy_snapshot.get("update_count") or 0),
                "avg_reward": round(float(policy_snapshot.get("avg_reward") or 0.0), 4),
                "last_updated_at": policy_snapshot.get("last_updated_at") or "-",
            }

            cursor.execute("""
                SELECT COUNT(*) AS update_count,
                       AVG(reward) AS avg_reward,
                       AVG(error_value) AS avg_error,
                       AVG(CASE WHEN reward > 0 THEN 1 ELSE 0 END) AS positive_ratio
                FROM agent_learning_update
            """)
            ls = cursor.fetchone() or {}
            learning_summary = {
                "update_count": int(ls.get("update_count") or 0),
                "avg_reward": round(float(ls.get("avg_reward") or 0.0), 4),
                "avg_error": round(float(ls.get("avg_error") or 0.0), 4),
                "positive_ratio": round(float(ls.get("positive_ratio") or 0.0), 4),
                "epsilon": current_weights["epsilon"],
            }

        return jsonify({
            "decisions_today": decisions_today,
            "pending_events": pending_events,
            "handled_last7": handled_last7,
            "focus_students_last7": focus_students_last7,
            "hot_knowledge_points": hot_knowledge_points,
            "effect_overview": effect_overview,
            "strategy_changes": strategy_changes,
            "current_weights": current_weights,
            "recent_updates": recent_updates,
            "learning_summary": learning_summary,
        })
    except Exception as e:
        return json_error(500, "db_error", "获取Agent运行看板失败", e)
    finally:
        conn.close()
