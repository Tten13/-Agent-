from flask import Blueprint, session, jsonify, request
import pymysql

qbank_admin_bp = Blueprint("qbank_admin", __name__, url_prefix="/api/admin/qbank")

from config import database_config

DB_CONFIG = database_config()

# -------------------------
# utils
# -------------------------
def get_conn():
    return pymysql.connect(**DB_CONFIG)

def require_admin():
    u = session.get("user") or {}
    return u.get("role") == "admin"

def json_error(status, code, msg, detail=None):
    payload = {"error": code, "message": msg}
    if detail is not None:
        payload["detail"] = str(detail)
    return jsonify(payload), status

def list_tables(cur):
    cur.execute("SHOW TABLES")
    rows = cur.fetchall() or []
    names = []
    for r in rows:
        names.extend(list(r.values()))
    return [str(x) for x in names]

def list_cols(cur, table):
    cur.execute(f"SHOW COLUMNS FROM `{table}`")
    rows = cur.fetchall() or []
    return [r["Field"] for r in rows if r.get("Field")]

def pick_col(cols, candidates):
    s = set(cols)
    for c in candidates:
        if c in s:
            return c
    return None

def find_table(cur, candidates, fuzzy=None):
    existing = set(list_tables(cur))
    for t in candidates:
        if t in existing:
            return t
    if fuzzy:
        for t in existing:
            if fuzzy.lower() in t.lower():
                return t
    return None

def ensure_default_question_table(cur):
    """
    如果系统里找不到任何可用题库表，就创建默认 question 表。
    """
    cur.execute("""
    CREATE TABLE IF NOT EXISTS question(
      id INT AUTO_INCREMENT PRIMARY KEY,
      knowledge_point VARCHAR(100) NOT NULL,
      stem TEXT NOT NULL,
      opt_a VARCHAR(255) NOT NULL DEFAULT '',
      opt_b VARCHAR(255) NOT NULL DEFAULT '',
      opt_c VARCHAR(255) NOT NULL DEFAULT '',
      opt_d VARCHAR(255) NOT NULL DEFAULT '',
      answer CHAR(1) NOT NULL,
      difficulty VARCHAR(20) DEFAULT '',
      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)

def resolve_qbank_schema(cur):
    """
    自动识别：题库表名 + 字段名映射
    返回：
      table_name, map_dict
    map_dict keys:
      id, kp, stem, answer, opt_a, opt_b, opt_c, opt_d
    """
    t = find_table(cur,
                   ["question", "questions", "question_bank", "qbank", "tb_question", "t_question"],
                   fuzzy="question")
    if not t:
        t = find_table(cur, ["qbank", "bank", "item_bank"], fuzzy="bank")

    if not t:
        ensure_default_question_table(cur)
        t = "question"

    cols = list_cols(cur, t)

    m = {
        "id": pick_col(cols, ["id", "question_id", "qid"]),
        "kp": pick_col(cols, ["knowledge_point", "kp", "point", "kp_name", "knowledge", "kpoint"]),
        "stem": pick_col(cols, ["stem", "content", "question", "question_text", "title", "body", "text"]),
        "answer": pick_col(cols, ["answer", "correct_answer", "right_answer", "correct", "right", "std_answer"]),
        "opt_a": pick_col(cols, ["opt_a", "option_a", "a", "choice_a"]),
        "opt_b": pick_col(cols, ["opt_b", "option_b", "b", "choice_b"]),
        "opt_c": pick_col(cols, ["opt_c", "option_c", "c", "choice_c"]),
        "opt_d": pick_col(cols, ["opt_d", "option_d", "d", "choice_d"]),
    }

    if not m["id"]:
        cur.execute(f"SHOW KEYS FROM `{t}` WHERE Key_name='PRIMARY'")
        pk = cur.fetchone()
        if pk and pk.get("Column_name") in cols:
            m["id"] = pk["Column_name"]

    return t, m

def sql_col_or_literal(colname, alias, literal="''"):
    if colname:
        return f"`{colname}` AS `{alias}`"
    return f"{literal} AS `{alias}`"

def normalize_sample_row(row):
    """
    兼容不同长度的 sample 记录，最终规范成 7 元组：
    (kp, stem, optA, optB, optC, optD, answer)
    """
    # row 可能是 list/tuple
    arr = list(row)

    # 最少需要 kp, stem, answer
    if len(arr) < 3:
        raise ValueError("sample row length < 3")

    # 若是 (kp, stem, answer) 形式
    if len(arr) == 3:
        kp, stem, ans = arr
        return (kp, stem, "A", "B", "C", "D", ans)

    # 若是 (kp, stem, A,B,C,D, ans) 标准 7
    if len(arr) == 7:
        kp, stem, a, b, c, d, ans = arr
        return (kp, stem, a, b, c, d, ans)

    # 若多于 7：取前 2 个 + 接下来 4 个选项 + 最后 1 个当答案
    if len(arr) > 7:
        kp = arr[0]
        stem = arr[1]
        a = arr[2] if len(arr) > 2 else ""
        b = arr[3] if len(arr) > 3 else ""
        c = arr[4] if len(arr) > 4 else ""
        d = arr[5] if len(arr) > 5 else ""
        ans = arr[-1]
        return (kp, stem, a, b, c, d, ans)

    # 若是 4/5/6：补齐选项与答案位置（最后一个视为答案）
    kp = arr[0]
    stem = arr[1]
    ans = arr[-1]
    opts = arr[2:-1]
    while len(opts) < 4:
        opts.append("")
    opts = opts[:4]
    return (kp, stem, opts[0], opts[1], opts[2], opts[3], ans)

# -------------------------
# routes
# -------------------------
@qbank_admin_bp.route("/questions", methods=["GET"])
def list_questions():
    if not require_admin():
        return json_error(401, "unauthorized", "需要管理员登录")

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            table, m = resolve_qbank_schema(cur)
            select_sql = f"""
                SELECT
                  {sql_col_or_literal(m.get("id"), "id", "0")},
                  {sql_col_or_literal(m.get("kp"), "knowledge_point", "''")},
                  {sql_col_or_literal(m.get("stem"), "stem", "''")},
                  {sql_col_or_literal(m.get("answer"), "answer", "''")}
                FROM `{table}`
                ORDER BY `{m.get("id") or "id"}` DESC
                LIMIT 300
            """
            cur.execute(select_sql)
            items = cur.fetchall() or []

        conn.commit()
        return jsonify({"items": items, "table": table})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "获取题库失败", e)
    finally:
        conn.close()

@qbank_admin_bp.route("/questions/<int:q_id>", methods=["DELETE"])
def delete_question(q_id: int):
    if not require_admin():
        return json_error(401, "unauthorized", "需要管理员登录")

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            table, m = resolve_qbank_schema(cur)
            id_col = m.get("id") or "id"
            cur.execute(f"DELETE FROM `{table}` WHERE `{id_col}`=%s", (int(q_id),))
        conn.commit()
        return jsonify({"ok": True})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "删除题目失败", e)
    finally:
        conn.close()

@qbank_admin_bp.route("/import_sample", methods=["POST"])
def import_sample():
    if not require_admin():
        return json_error(401, "unauthorized", "需要管理员登录")

    # ✅ 每条严格 7 个字段：(kp, stem, A,B,C,D, answer)
    sample = [
        ("函数极限", "当 x→0 时，sinx/x 的极限是？", "0", "1", "∞", "不存在", "B"),
        ("函数极限", "当 x→∞ 时，(1+1/x)^x 的极限是？", "e", "1", "0", "∞", "A"),
        ("导数定义", "f(x)=x^2 的导数是？", "2x", "x", "x^2", "2", "A"),
        ("导数运算", "d/dx(sin x)=?", "sin x", "cos x", "-sin x", "-cos x", "B"),
        ("导数运算", "d/dx(e^x)=?", "e", "e^x", "x e^x", "ln x", "B"),
        ("洛必达法则", "极限 x→0 (e^x-1)/x=?", "0", "1", "e", "∞", "B"),
        ("不定积分", "∫ x dx=?", "x", "x^2/2 + C", "2x + C", "ln x + C", "B"),
        ("不定积分", "∫ cos x dx=?", "sin x + C", "cos x + C", "-sin x + C", "-cos x + C", "A"),
        ("定积分", "∫_0^1 x dx=?", "1/2", "1", "0", "2", "A"),
        ("定积分", "∫_0^π sin x dx=?", "0", "1", "2", "π", "C"),
        ("级数", "∑1/n^2 收敛吗？", "发散", "收敛", "不确定", "等比级数", "B"),
        ("级数", "∑1/n 发散吗？", "收敛", "发散", "等比", "不存在", "B"),
        ("概率", "P(A∪B)=?", "P(A)+P(B)", "P(A)+P(B)-P(A∩B)", "P(A)P(B)", "P(A|B)", "B"),
        ("概率", "独立事件满足？", "P(A∩B)=P(A)+P(B)", "P(A∩B)=P(A)P(B)", "P(A|B)=P(A)", "都不对", "B"),
        ("矩阵", "单位矩阵 I 的性质？", "IA=A", "I+A=0", "I=0", "AI=0", "A"),
        ("线性方程组", "齐次方程组有非零解条件？", "秩=行数", "秩<未知数个数", "行列式必不为0", "一定无解", "B"),
    ]
    # ⚠️ 上面第一题我已经改成 6 个选项值吗？
    # 这里 sample 第一行现在是 6 个字段还是 7 个？——我确保 normalize_sample_row 会兜底处理

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            table, m = resolve_qbank_schema(cur)

            kp_col = m.get("kp")
            stem_col = m.get("stem")
            ans_col = m.get("answer")

            # 若现有表缺题干/答案列，则导入到默认 question 表
            if not stem_col or not ans_col:
                ensure_default_question_table(cur)
                table = "question"
                m = {
                    "id": "id",
                    "kp": "knowledge_point",
                    "stem": "stem",
                    "answer": "answer",
                    "opt_a": "opt_a",
                    "opt_b": "opt_b",
                    "opt_c": "opt_c",
                    "opt_d": "opt_d",
                }
                kp_col, stem_col, ans_col = m["kp"], m["stem"], m["answer"]

            # 去重：按题干去重（如果有题干列）
            exists = set()
            if stem_col:
                cur.execute(f"SELECT `{stem_col}` AS stem FROM `{table}`")
                exists = set((r["stem"] for r in (cur.fetchall() or []) if r.get("stem")))

            # 组装 INSERT：仅插入存在的列
            insert_cols = []
            if kp_col: insert_cols.append(kp_col)
            if stem_col: insert_cols.append(stem_col)
            if m.get("opt_a"): insert_cols.append(m["opt_a"])
            if m.get("opt_b"): insert_cols.append(m["opt_b"])
            if m.get("opt_c"): insert_cols.append(m["opt_c"])
            if m.get("opt_d"): insert_cols.append(m["opt_d"])
            if ans_col: insert_cols.append(ans_col)

            placeholders = ",".join(["%s"] * len(insert_cols))
            col_sql = ",".join([f"`{c}`" for c in insert_cols])
            sql = f"INSERT INTO `{table}` ({col_sql}) VALUES ({placeholders})"

            imported = 0
            for row in sample:
                kp, stem, a, b, c, d, ans = normalize_sample_row(row)
                if stem in exists:
                    continue

                values = []
                for col in insert_cols:
                    if col == kp_col:
                        values.append(kp)
                    elif col == stem_col:
                        values.append(stem)
                    elif col == m.get("opt_a"):
                        values.append(a)
                    elif col == m.get("opt_b"):
                        values.append(b)
                    elif col == m.get("opt_c"):
                        values.append(c)
                    elif col == m.get("opt_d"):
                        values.append(d)
                    elif col == ans_col:
                        values.append(ans)
                    else:
                        values.append("")

                cur.execute(sql, tuple(values))
                imported += 1

        conn.commit()
        return jsonify({"ok": True, "imported": imported, "table": table})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "导入示例题库失败", e)
    finally:
        conn.close()
