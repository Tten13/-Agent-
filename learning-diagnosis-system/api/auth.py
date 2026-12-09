from flask import Blueprint, request, session, jsonify, Response
import pymysql
from typing import Optional, List, Tuple
from werkzeug.security import generate_password_hash, check_password_hash
import random
import html
import traceback

from common.crypto import encrypt_str, decrypt_str, sha256_hex

auth_bp = Blueprint("auth", __name__, url_prefix="/api/auth")

from config import database_config

DB_CONFIG = database_config()


def get_conn():
    return pymysql.connect(**DB_CONFIG)


# -------------------------
# schema helpers
# -------------------------
def column_exists(cursor, table_name: str, column_name: str) -> bool:
    cursor.execute(
        """
        SELECT COUNT(1) AS cnt
        FROM information_schema.columns
        WHERE table_schema = DATABASE()
          AND table_name = %s
          AND column_name = %s
        """,
        (table_name, column_name),
    )
    row = cursor.fetchone()
    return bool(row and row.get("cnt", 0) > 0)


def pick_first_existing_column(cursor, table_name: str, candidates: List[str]) -> Optional[str]:
    for c in candidates:
        if column_exists(cursor, table_name, c):
            return c
    return None


def looks_hashed(pwd: str) -> bool:
    return bool(pwd) and (":" in pwd) and (len(pwd) > 30)


def get_table_cols(cursor, role: str) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str], Optional[str]]:
    """
    返回 (table, id_col, account_col, password_col, name_col)
    """
    table_map = {"student": "student", "teacher": "teacher", "admin": "admin"}
    table = table_map.get(role)
    if not table:
        return None, None, None, None, None

    id_col = pick_first_existing_column(cursor, table, ["id", f"{role}_id"])
    account_col = pick_first_existing_column(cursor, table, [f"{role}_account", "account", "username"])
    password_col = pick_first_existing_column(cursor, table, [f"{role}_password", "password", "passwd"])
    name_col = pick_first_existing_column(cursor, table, [f"{role}_name", "name", "realname"])

    return table, id_col, account_col, password_col, name_col


def ensure_account_hash_column(cursor, table: str) -> bool:
    """Ensure a supporting hash column exists for encrypted account lookups."""
    if not table:
        return False
    if column_exists(cursor, table, "account_hash"):
        return True
    try:
        cursor.execute(f"ALTER TABLE `{table}` ADD COLUMN `account_hash` VARCHAR(64) NULL DEFAULT NULL")
        cursor.execute(f"CREATE INDEX `idx_{table}_account_hash` ON `{table}`(`account_hash`)")
        return True
    except Exception:
        # If ALTER/INDEX fails, we fall back to plaintext lookup.
        return False


def invalid_credentials():
    return jsonify({"error": "invalid_credentials", "message": "账号或密码错误"}), 401


# -------------------------
# Captcha (SVG)
# -------------------------
def gen_captcha_text(n: int = 5) -> str:
    chars = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
    return "".join(random.choice(chars) for _ in range(n))


def captcha_svg(text: str) -> str:
    w, h = 130, 44
    text_esc = html.escape(text)

    lines = []
    for _ in range(5):
        x1, y1 = random.randint(0, w), random.randint(0, h)
        x2, y2 = random.randint(0, w), random.randint(0, h)
        lines.append(
            f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" '
            f'stroke="#888" stroke-width="1" opacity="0.6"/>'
        )

    chars_svg = []
    x = 12
    for ch in text_esc:
        y = random.randint(26, 34)
        rot = random.randint(-18, 18)
        chars_svg.append(
            f'<text x="{x}" y="{y}" font-size="24" font-family="Arial" '
            f'fill="#222" transform="rotate({rot} {x} {y})">{ch}</text>'
        )
        x += 22

    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}">
  <rect width="100%" height="100%" fill="#f4f4f4"/>
  {"".join(lines)}
  {"".join(chars_svg)}
</svg>"""


@auth_bp.route("/captcha", methods=["GET"])
def get_captcha():
    text = gen_captcha_text(5)
    session["captcha"] = text.lower()
    session.modified = True
    return Response(captcha_svg(text), mimetype="image/svg+xml")


def verify_captcha(user_input: str) -> bool:
    if not user_input:
        return False
    expected = session.get("captcha")
    if not expected:
        return False
    ok = (user_input.strip().lower() == str(expected).lower())
    session.pop("captcha", None)  # 用完即失效
    session.modified = True
    return ok


# -------------------------
# Register
# -------------------------
def validate_account_password(account: str, password: str) -> Optional[str]:
    if len(account) < 3 or len(account) > 30:
        return "账号长度需为 3-30"
    if any(c.isspace() for c in account):
        return "账号不能包含空格"
    if len(password) < 6 or len(password) > 50:
        return "密码长度需为 6-50"
    return None


@auth_bp.route("/register", methods=["POST"])
def register():
    """
    注册（仅 student/teacher）
    body:
      {
        "role": "student"|"teacher",
        "account": "...",
        "password": "...",
        "name": "...",        # 可选
        "captcha": "ABCDE"    # 必填
      }
    """
    try:
        data = request.get_json(silent=True) or {}
        role = data.get("role")
        account = (data.get("account") or "").strip()
        password = data.get("password") or ""
        name = (data.get("name") or "").strip()
        captcha = (data.get("captcha") or "").strip()

        if role not in ("student", "teacher"):
            return jsonify({"error": "invalid_role", "message": "只允许学生/教师注册"}), 400

        if not verify_captcha(captcha):
            return jsonify({"error": "bad_captcha", "message": "验证码错误或已失效，请刷新"}), 400

        msg = validate_account_password(account, password)
        if msg:
            return jsonify({"error": "bad_input", "message": msg}), 400

        conn = get_conn()
        try:
            with conn.cursor() as cursor:
                table, id_col, account_col, password_col, name_col = get_table_cols(cursor, role)
                if not (table and id_col and account_col and password_col):
                    return jsonify({"error": "schema_error", "message": f"{role} 表缺少账号/密码字段，无法注册"}), 500

                # 隐私保护：支持账号加密存储。若有 account_hash，则用 hash 查重。
                has_hash = ensure_account_hash_column(cursor, table)
                if has_hash:
                    cursor.execute(
                        f"SELECT {id_col} AS rid FROM {table} WHERE account_hash=%s LIMIT 1",
                        (sha256_hex(account),)
                    )
                else:
                    cursor.execute(
                        f"SELECT {id_col} AS rid FROM {table} WHERE {account_col}=%s LIMIT 1",
                        (account,)
                    )
                if cursor.fetchone():
                    return jsonify({"error": "account_exists", "message": "账号已存在"}), 409

                pwd_hash = generate_password_hash(password)

                # ⚠️ 如果表里还有其它 NOT NULL 且无默认值的字段，这里会报错（我们会把 detail 返回给你）
                enc_account = encrypt_str(account)
                enc_name = encrypt_str(name) if name else None

                if name_col:
                    if has_hash:
                        cursor.execute(
                            f"INSERT INTO {table}({account_col}, account_hash, {password_col}, {name_col}) VALUES(%s,%s,%s,%s)",
                            (enc_account, sha256_hex(account), pwd_hash, enc_name)
                        )
                    else:
                        cursor.execute(
                            f"INSERT INTO {table}({account_col}, {password_col}, {name_col}) VALUES(%s,%s,%s)",
                            (enc_account, pwd_hash, enc_name)
                        )
                else:
                    if has_hash:
                        cursor.execute(
                            f"INSERT INTO {table}({account_col}, account_hash, {password_col}) VALUES(%s,%s,%s)",
                            (enc_account, sha256_hex(account), pwd_hash)
                        )
                    else:
                        cursor.execute(
                            f"INSERT INTO {table}({account_col}, {password_col}) VALUES(%s,%s)",
                            (enc_account, pwd_hash)
                        )

                conn.commit()
                new_id = cursor.lastrowid

            return jsonify({"ok": True, "message": "注册成功，请登录", "ref_id": int(new_id)})
        finally:
            conn.close()

    except Exception as e:
        # ✅ 关键：把真正异常打印出来 + 返回 detail（开发阶段非常有用）
        traceback.print_exc()
        return jsonify({
            "error": "server_error",
            "message": "注册失败（服务器内部错误）",
            "detail": str(e)
        }), 500


# -------------------------
# Login / current / logout
# -------------------------
@auth_bp.route("/login", methods=["POST"])
def login():
    data = request.get_json(silent=True) or {}
    role = data.get("role")
    account = (data.get("account") or "").strip()
    password = data.get("password") or ""

    if role not in ("student", "teacher", "admin"):
        return jsonify({"error": "invalid_role", "message": "身份不合法"}), 400
    if not account or not password:
        return jsonify({"error": "missing_account_or_password", "message": "账号和密码不能为空"}), 400

    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            table, id_col, account_col, password_col, _ = get_table_cols(cursor, role)
            if not (table and id_col and account_col and password_col):
                return jsonify({"error": "schema_error", "message": "用户表结构不完整（缺少账号/密码字段）"}), 500

            # 隐私保护：若存在 account_hash，则用 hash 做登录查询（账号字段可为密文）
            has_hash = (role in ("student", "teacher")) and column_exists(cursor, table, "account_hash")
            migrated = False
            if has_hash:
                cursor.execute(
                    f"SELECT {id_col} AS rid, {password_col} AS pwd "
                    f"FROM {table} WHERE account_hash=%s LIMIT 1",
                    (sha256_hex(account),)
                )
                row = cursor.fetchone()
                if not row:
                    # 兼容历史数据：旧数据可能还是明文 account（尚未写入 account_hash）
                    cursor.execute(
                        f"SELECT {id_col} AS rid, {password_col} AS pwd "
                        f"FROM {table} WHERE {account_col}=%s LIMIT 1",
                        (account,)
                    )
                    row = cursor.fetchone()
                    if row:
                        migrated = True
            else:
                cursor.execute(
                    f"SELECT {id_col} AS rid, {password_col} AS pwd "
                    f"FROM {table} WHERE {account_col}=%s LIMIT 1",
                    (account,)
                )
                row = cursor.fetchone()
            if not row:
                return invalid_credentials()

            rid = int(row["rid"])
            db_pwd = str(row.get("pwd") or "")

            if looks_hashed(db_pwd):
                if not check_password_hash(db_pwd, password):
                    return invalid_credentials()
            else:
                if db_pwd != password:
                    return invalid_credentials()
                new_hash = generate_password_hash(password)
                cursor.execute(
                    f"UPDATE {table} SET {password_col}=%s WHERE {id_col}=%s",
                    (new_hash, rid)
                )
                conn.commit()

            # 若命中历史明文账号，则在首次登录时把账号迁移为密文 + 写入 account_hash
            if migrated:
                try:
                    cursor.execute(
                        f"UPDATE {table} SET {account_col}=%s, account_hash=%s WHERE {id_col}=%s",
                        (encrypt_str(account), sha256_hex(account), rid)
                    )
                    conn.commit()
                except Exception:
                    pass

        session.clear()
        u = {"role": role, "ref_id": rid}
        if role in ("student", "teacher"):
            u["account"] = account
        session["user"] = u
        session.modified = True
        return jsonify({"ok": True, "user": session["user"]})
    finally:
        conn.close()


@auth_bp.route("/current", methods=["GET"])
def current():
    user = session.get("user")
    if not user:
        return jsonify({"logged_in": False, "user": None})
    return jsonify({"logged_in": True, "user": user})


@auth_bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return jsonify({"ok": True})
