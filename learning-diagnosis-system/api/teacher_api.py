from flask import Blueprint, session, jsonify, request
import pymysql
import json
from decimal import Decimal
from datetime import datetime
from agent.weak_weight_learner import ensure_weak_weight_tables, compute_kp_features

from common.crypto import decrypt_str
from common.privacy_audit import audit_access
from integration_example import PENDING_OUTCOMES, LEARNING_LOGS, agent_model
from agent.env import ACTION_MAP

teacher_bp = Blueprint("teacher", __name__, url_prefix="/api/teacher")

from config import database_config

DB_CONFIG = database_config()


# -------------------------
# basic helpers
# -------------------------
def get_conn():
    return pymysql.connect(**DB_CONFIG)


def require_teacher_login():
    u = session.get("user")
    return u and u.get("role") == "teacher"


def json_error(status, code, msg, detail=None):
    payload = {"error": code, "message": msg}
    if detail is not None:
        payload["detail"] = str(detail)
    return jsonify(payload), status


def _num(x, default=0):
    """Normalize numbers (PyMySQL may return Decimal)."""
    if x is None:
        return default
    if isinstance(x, Decimal):
        try:
            if x == x.to_integral_value():
                return int(x)
        except Exception:
            pass
        return float(x)
    try:
        return int(x)
    except Exception:
        try:
            return float(x)
        except Exception:
            return default


def list_tables(cur):
    cur.execute("SHOW TABLES")
    rows = cur.fetchall() or []
    out = []
    for r in rows:
        out.extend(list(r.values()))
    return [str(x) for x in out]


def list_cols(cur, table):
    cur.execute(f"SHOW COLUMNS FROM `{table}`")
    rows = cur.fetchall() or []
    return [r["Field"] for r in rows if r.get("Field")]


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


def pick_col(cols, candidates):
    s = set(cols)
    for c in candidates:
        if c in s:
            return c
    return None


def build_in_clause(values):
    if not values:
        return "(NULL)", []
    return "(" + ",".join(["%s"] * len(values)) + ")", values


def teacher_key_candidates_from_session():
    """
    session['user'] 常见结构：{"role":"teacher","ref_id":<教师表主键>, "account": "..."}
    """
    u = session.get("user") or {}
    ref_id = u.get("ref_id")
    account = u.get("account") or u.get("username") or u.get("teacher_account")

    cand = []
    if ref_id is not None:
        cand.append(ref_id)
        cand.append(str(ref_id))
    if account:
        cand.append(account)

    # 去重
    out, seen = [], set()
    for x in cand:
        if x not in seen:
            out.append(x)
            seen.add(x)
    return out


def col_or_literal(colname, alias, literal="''"):
    if colname:
        return f"`{colname}` AS `{alias}`"
    return f"{literal} AS `{alias}`"


# -------------------------
# relationship schema (teacher <-> student)
# -------------------------
def resolve_teacher_student_schema(cur):
    ts_table = find_table(
        cur,
        [
            "teacher_student",
            "teacher_students",
            "tb_teacher_student",
            "t_teacher_student",
            "teacher_student_rel",
            "t_s",
            "assign",
            "assignment",
        ],
        fuzzy="teacher",
    )

    if not ts_table:
        # 兜底：表名同时包含 teacher 和 student
        for t in list_tables(cur):
            tl = t.lower()
            if "teacher" in tl and "student" in tl:
                ts_table = t
                break

    if not ts_table:
        return None, None, None

    cols = list_cols(cur, ts_table)
    t_col = pick_col(
        cols,
        [
            "teacher_id", "t_id", "tid", "teacher",
            "teacher_ref_id", "teacher_account", "t_account",
            "teacherId", "tId",
        ],
    )
    s_col = pick_col(
        cols,
        [
            "student_id", "s_id", "sid", "student",
            "student_ref_id", "student_account", "s_account",
            "studentId", "sId",
        ],
    )
    return ts_table, t_col, s_col


def ensure_assigned(cur, student_id: int):
    ts_table, t_col, s_col = resolve_teacher_student_schema(cur)
    if not ts_table or not t_col or not s_col:
        return False, {"ts_table": ts_table, "t_col": t_col, "s_col": s_col}

    teacher_keys = teacher_key_candidates_from_session()
    in_sql, in_params = build_in_clause(teacher_keys)

    cur.execute(
        f"""
        SELECT 1
        FROM `{ts_table}`
        WHERE `{t_col}` IN {in_sql} AND `{s_col}`=%s
        LIMIT 1
        """,
        tuple(in_params) + (int(student_id),),
    )
    ok = cur.fetchone() is not None
    return ok, {"ts_table": ts_table, "t_col": t_col, "s_col": s_col}


# -------------------------
# student schema
# -------------------------
def resolve_student_schema(cur):
    s_table = find_table(cur, ["student", "students", "tb_student", "t_student", "student_info"], fuzzy="student")
    if not s_table:
        return None, None

    cols = list_cols(cur, s_table)
    pk = pick_col(cols, ["id", "student_id", "sid", "pk"])
    if not pk:
        cur.execute(f"SHOW KEYS FROM `{s_table}` WHERE Key_name='PRIMARY'")
        row = cur.fetchone()
        if row and row.get("Column_name") in cols:
            pk = row["Column_name"]

    name_col = pick_col(cols, ["name", "student_name", "real_name", "username", "nickname", "nick"])
    acc_col = pick_col(cols, ["student_account", "account", "stu_no", "student_no", "number", "login"])
    return s_table, {"pk": pk, "name": name_col, "account": acc_col}


# -------------------------
# attempt schema (for wrong questions)
# -------------------------
def resolve_attempt_schema(cur):
    a_table = find_table(cur, ["attempt", "attempts", "tb_attempt", "t_attempt", "practice", "practice_log"], fuzzy="attempt")
    if not a_table:
        for t in list_tables(cur):
            tl = t.lower()
            if "attempt" in tl or ("practice" in tl and "log" in tl) or "record" in tl:
                a_table = t
                break
    if not a_table:
        return None, None

    cols = list_cols(cur, a_table)

    student_col = pick_col(cols, ["student_id", "stu_id", "sid", "s_id", "student", "studentId"])
    correct_col = pick_col(cols, ["is_correct", "correct", "is_right", "right", "isCorrect"])
    selected_col = pick_col(cols, ["selected", "answer", "choice", "selected_option", "pick", "selectedAnswer"])
    kp_col = pick_col(cols, ["knowledge_point", "kp", "point", "kpoint", "knowledge", "knowledgePoint"])
    time_col = pick_col(cols, ["created_at", "create_time", "created_time", "ctime", "timestamp", "time"])
    qid_col = pick_col(cols, ["question_pk", "question_id", "qid", "question", "q_id", "questionId"])

    return a_table, {
        "cols": cols,
        "student": student_col,
        "correct": correct_col,
        "selected": selected_col,
        "kp": kp_col,
        "time": time_col,
        "qid": qid_col,
    }


# -------------------------
# question bank schema (for wrong questions details)
# -------------------------
def resolve_question_schema(cur):
    q_table = find_table(
        cur,
        ["question", "questions", "question_bank", "qbank", "tb_question", "t_question"],
        fuzzy="question",
    )
    if not q_table:
        return None, None

    cols = list_cols(cur, q_table)
    m = {
        "cols": cols,
        "pk": pick_col(cols, ["id", "question_id", "qid", "pk"]),
        "stem": pick_col(cols, ["stem", "content", "question", "question_text", "title", "body", "text"]),
        "answer": pick_col(cols, ["answer", "correct_answer", "right_answer", "std_answer", "correct"]),
        "opt_a": pick_col(cols, ["opt_a", "option_a", "a", "choice_a"]),
        "opt_b": pick_col(cols, ["opt_b", "option_b", "b", "choice_b"]),
        "opt_c": pick_col(cols, ["opt_c", "option_c", "c", "choice_c"]),
        "opt_d": pick_col(cols, ["opt_d", "option_d", "d", "choice_d"]),
    }
    return q_table, m


# -------------------------
# push table (teacher -> student messages)
# -------------------------
def ensure_teacher_push_table(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS teacher_push(
          id INT AUTO_INCREMENT PRIMARY KEY,
          teacher_id INT NOT NULL,
          student_id INT NOT NULL,
          knowledge_point VARCHAR(100) NOT NULL DEFAULT '',
          content TEXT NOT NULL,
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          read_at TIMESTAMP NULL DEFAULT NULL,
          INDEX idx_student_read(student_id, read_at),
          INDEX idx_student_time(student_id, created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )


# -------------------------
# routes
# -------------------------
@teacher_bp.get("/ping")
def ping():
    return jsonify({"ok": True, "bp": "teacher", "prefix": "/api/teacher"})


@teacher_bp.get("/students")
def my_students():
    """
    teacher.html 常见读法：json.items
    所以这里返回 {"items":[...]}
    """
    if not require_teacher_login():
        return json_error(401, "unauthorized", "需要教师登录")

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ts_table, t_col, s_col = resolve_teacher_student_schema(cur)
            if not ts_table or not t_col or not s_col:
                return jsonify({"items": [], "notice": "未发现师生分配表或字段不匹配（teacher_id/t_id 与 student_id/s_id）"})

            teacher_keys = teacher_key_candidates_from_session()
            in_sql, in_params = build_in_clause(teacher_keys)

            s_table, sm = resolve_student_schema(cur)
            if not s_table or not sm.get("pk"):
                cur.execute(
                    f"""
                    SELECT `{s_col}` AS student_id
                    FROM `{ts_table}`
                    WHERE `{t_col}` IN {in_sql}
                    ORDER BY `{s_col}` ASC
                    """,
                    tuple(in_params),
                )
                rows = cur.fetchall() or []
                items = [{"student_id": r.get("student_id"), "student_name": "", "student_account": ""} for r in rows]
                conn.commit()
                return jsonify({"items": items})

            pk = sm["pk"]
            name_col = sm.get("name")
            acc_col = sm.get("account")

            cur.execute(
                f"""
                SELECT
                  s.`{pk}` AS student_id,
                  {("s.`%s` AS student_name" % name_col) if name_col else "'' AS student_name"},
                  {("s.`%s` AS student_account" % acc_col) if acc_col else "'' AS student_account"}
                FROM `{ts_table}` ts
                JOIN `{s_table}` s
                  ON s.`{pk}` = ts.`{s_col}`
                WHERE ts.`{t_col}` IN {in_sql}
                ORDER BY s.`{pk}` ASC
                """,
                tuple(in_params),
            )
            items = cur.fetchall() or []
            # 隐私：解密展示字段 + 审计
            for it in items:
                sid = it.get("student_id")
                it["student_name"] = decrypt_str(it.get("student_name"))
                it["student_account"] = decrypt_str(it.get("student_account"))
                audit_access(cur, action="VIEW", object_type="student", object_id=sid, fields=["name","account"])

        conn.commit()
        return jsonify({"items": items})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "获取教师分配学生失败", e)
    finally:
        conn.close()


@teacher_bp.get("/risk/students")
def risk_students():
    """教师端风险学生（MVP）。

    判定规则：
      - 近 days 天练习总数 >= min_total 且正确率 <= max_acc  => 风险
      - 或者任一知识点最近 5 次中错 >= 3（连续错风险） => 风险

    返回：风险学生列表 + 原因 + 教学建议 + Top3 薄弱知识点
    """
    if not require_teacher_login():
        return json_error(401, "unauthorized", "需要教师登录")

    try:
        days = int(float(request.args.get("days") or 7))
    except Exception:
        days = 7
    try:
        min_total = int(float(request.args.get("min_total") or 20))
    except Exception:
        min_total = 20
    try:
        max_acc = float(request.args.get("max_acc") or 0.4)
    except Exception:
        max_acc = 0.4

    days = max(1, min(days, 90))
    min_total = max(1, min(min_total, 9999))
    max_acc = max(0.0, min(max_acc, 1.0))

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            # 获取当前教师分配的学生ID集合
            ts_table, t_col, s_col = resolve_teacher_student_schema(cur)
            if not ts_table or not t_col or not s_col:
                return jsonify({"items": [], "notice": "未发现师生分配表"})

            teacher_keys = teacher_key_candidates_from_session()
            in_sql, in_params = build_in_clause(teacher_keys)

            cur.execute(
                f"""
                SELECT `{s_col}` AS student_id
                FROM `{ts_table}`
                WHERE `{t_col}` IN {in_sql}
                """,
                tuple(in_params),
            )
            sid_rows = cur.fetchall() or []
            student_ids = [int(r.get("student_id")) for r in sid_rows if r.get("student_id") is not None]
            if not student_ids:
                return jsonify({"items": []})

            # 学生基本信息
            s_table, sm = resolve_student_schema(cur)
            pk = (sm or {}).get("pk")
            name_col = (sm or {}).get("name")
            acc_col = (sm or {}).get("account")

            stu_info = {sid: {"student_name": "", "student_account": ""} for sid in student_ids}
            if s_table and pk:
                in_sid_sql, sid_params = build_in_clause(student_ids)
                cur.execute(
                    f"""
                    SELECT
                      s.`{pk}` AS student_id,
                      {col_or_literal(name_col, 'student_name')},
                      {col_or_literal(acc_col, 'student_account')}
                    FROM `{s_table}` s
                    WHERE s.`{pk}` IN {in_sid_sql}
                    """,
                    tuple(sid_params),
                )
                for r in (cur.fetchall() or []):
                    sid = r.get("student_id")
                    if sid is None:
                        continue
                    try:
                        sid_int = int(sid)
                    except Exception:
                        continue
                    stu_info[sid_int] = {
                        "student_name": decrypt_str(r.get("student_name")),
                        "student_account": decrypt_str(r.get("student_account")),
                    }

            # attempt 表
            a_table, am = resolve_attempt_schema(cur)
            if not a_table:
                return jsonify({"items": [], "notice": "未发现作答记录表（attempt）"})
            a_student = am.get("student")
            a_kp = am.get("kp")
            a_correct = am.get("correct")
            a_time = am.get("time")
            if not (a_student and a_kp and a_correct and a_time):
                return jsonify({"items": [], "notice": "作答记录表字段不完整"})

            # 近 N 天汇总：总量/正确数
            in_sid_sql, sid_params = build_in_clause(student_ids)
            cur.execute(
                f"""
                SELECT
                  `{a_student}` AS student_id,
                  COUNT(1) AS total,
                  SUM(CASE WHEN `{a_correct}`=1 THEN 1 ELSE 0 END) AS correct
                FROM `{a_table}`
                WHERE `{a_student}` IN {in_sid_sql}
                  AND `{a_time}` >= (NOW() - INTERVAL %s DAY)
                GROUP BY `{a_student}`
                """,
                tuple(sid_params) + (days,),
            )
            agg_rows = cur.fetchall() or []
            agg = {}
            for r in agg_rows:
                sid = r.get("student_id")
                if sid is None:
                    continue
                sid = int(sid)
                total = _num(r.get("total"), 0)
                correct = _num(r.get("correct"), 0)
                acc = (float(correct) / float(total)) if total > 0 else 0.0
                agg[sid] = {"total": int(total), "correct": int(correct), "acc": acc}

            # 近 N 天按知识点统计错误数（用于 TopKPs）
            cur.execute(
                f"""
                SELECT
                  `{a_student}` AS student_id,
                  `{a_kp}` AS kp,
                  SUM(CASE WHEN `{a_correct}`=0 THEN 1 ELSE 0 END) AS wrong,
                  COUNT(1) AS total
                FROM `{a_table}`
                WHERE `{a_student}` IN {in_sid_sql}
                  AND `{a_time}` >= (NOW() - INTERVAL %s DAY)
                  AND `{a_kp}` <> ''
                GROUP BY `{a_student}`, `{a_kp}`
                """,
                tuple(sid_params) + (days,),
            )
            kp_rows = cur.fetchall() or []
            kp_map = {sid: [] for sid in student_ids}
            for r in kp_rows:
                sid = r.get("student_id")
                kp = (r.get("kp") or "").strip()
                if sid is None or not kp:
                    continue
                sid = int(sid)
                wrong = _num(r.get("wrong"), 0)
                total = _num(r.get("total"), 0)
                kp_map.setdefault(sid, []).append({"kp": kp, "wrong": int(wrong), "total": int(total)})

            def _kp_sort_key(it):
                # 优先错题数，其次错误率
                total = it.get("total") or 1
                wrong = it.get("wrong") or 0
                rate = float(wrong) / float(total)
                return (wrong, rate)

            items = []
            # 隐私审计：教师查看风险列表（会解密 name/account）
            audit_access(cur, action="VIEW", object_type="student", object_id=None, fields=["name", "account"])

            for sid in student_ids:
                a = agg.get(sid, {"total": 0, "correct": 0, "acc": 0.0})
                total = a["total"]
                acc = a["acc"]

                # Top3 薄弱知识点
                kps = sorted(kp_map.get(sid, []), key=_kp_sort_key, reverse=True)
                top_kps = [x["kp"] for x in kps[:3]]

                # 连续错证据：对 TopKPs 逐个拉最近 5 次
                streak_evidence = []
                for kp in top_kps[:3]:
                    cur.execute(
                        f"""
                        SELECT `{a_correct}` AS c
                        FROM `{a_table}`
                        WHERE `{a_student}`=%s AND `{a_kp}`=%s
                        ORDER BY `{a_time}` DESC
                        LIMIT 5
                        """,
                        (sid, kp),
                    )
                    last = cur.fetchall() or []
                    wrong5 = sum(1 for x in last if _num(x.get("c"), 0) == 0)
                    if len(last) >= 5 and wrong5 >= 3:
                        streak_evidence.append(f"{kp} 最近5次错{wrong5}次")

                # 风险判定
                risk_by_acc = (total >= min_total and acc <= max_acc)
                risk_by_streak = len(streak_evidence) > 0
                if not (risk_by_acc or risk_by_streak):
                    continue

                # 原因
                reasons = []
                if risk_by_acc:
                    reasons.append(f"近{days}天练习{total}次，正确率{acc:.2f}")
                if risk_by_streak:
                    reasons.append("；".join(streak_evidence))
                reason = "；".join(reasons)

                # 教学建议（模板）
                suggest_kps = "、".join(top_kps) if top_kps else "（暂无）"
                suggestion = (
                    f"建议下次课堂重点讲解：{suggest_kps}。"
                    "可布置分层练习：基础题10道（概念/公式）+ 提高题5道（综合应用），"
                    "并关注该生近期错因（概念不清/审题/计算）。"
                )

                info = stu_info.get(sid, {"student_name": "", "student_account": ""})
                items.append(
                    {
                        "student_id": sid,
                        "student_name": info.get("student_name") or "",
                        "student_account": info.get("student_account") or "",
                        "total": total,
                        "acc": acc,
                        "top_kps": top_kps,
                        "reason": reason,
                        "suggestion": suggestion,
                    }
                )

            # 按正确率升序，练习量降序
            items.sort(key=lambda x: (x.get("acc", 1.0), -(x.get("total", 0) or 0)))

        conn.commit()
        return jsonify({"items": items})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "获取风险学生失败", e)
    finally:
        conn.close()


@teacher_bp.get("/student/<int:student_id>/overview")
def student_overview(student_id: int):
    """
    teacher_student.html 总览接口：
      - student 基本信息
      - latest_push
      - latest study plan
      - Agent 学习摘要（当前待观察建议 / 最近一次更新 / 当前策略快照）
    """
    if not require_teacher_login():
        return json_error(401, "unauthorized", "需要教师登录")

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ok, dbg = ensure_assigned(cur, student_id)
            if not ok:
                return json_error(403, "forbidden", "该学生未分配给当前教师或分配表无法识别", dbg)

            # student meta
            s_table, sm = resolve_student_schema(cur)
            student = {"student_id": int(student_id), "student_name": "", "student_account": ""}
            if s_table and sm and sm.get("pk"):
                pk = sm["pk"]
                name_col = sm.get("name")
                acc_col = sm.get("account")
                cur.execute(
                    f"""
                    SELECT
                      {col_or_literal(pk, "student_id", "0")},
                      {col_or_literal(name_col, "student_name", "''")},
                      {col_or_literal(acc_col, "student_account", "''")}
                    FROM `{s_table}`
                    WHERE `{pk}`=%s
                    LIMIT 1
                    """,
                    (int(student_id),),
                )
                row = cur.fetchone()
                if row:
                    student = row
                    student["student_id"] = int(student.get("student_id") or student_id)

            student["student_name"] = decrypt_str(student.get("student_name"))
            student["student_account"] = decrypt_str(student.get("student_account"))
            audit_access(cur, action="VIEW", object_type="student", object_id=int(student_id), fields=["name", "account"])

            # latest unread push
            ensure_teacher_push_table(cur)
            cur.execute(
                """
                SELECT id, teacher_id, student_id, knowledge_point, content, created_at, read_at
                FROM teacher_push
                WHERE student_id=%s
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (int(student_id),),
            )
            p = cur.fetchone()
            latest_push = None
            if p:
                latest_push = {
                    "id": int(p["id"]),
                    "teacher_id": int(p.get("teacher_id") or 0),
                    "student_id": int(p.get("student_id") or 0),
                    "knowledge_point": p.get("knowledge_point") or "",
                    "message": p.get("content") or "",
                    "created_at": str(p.get("created_at") or ""),
                    "read_at": str(p.get("read_at") or "") if p.get("read_at") else None,
                }

            cur.execute(
                """
                SELECT id, teacher_id, student_id, knowledge_point, content, created_at, read_at
                FROM teacher_push
                WHERE student_id=%s
                ORDER BY created_at DESC
                LIMIT 10
                """,
                (int(student_id),),
            )
            recent_pushes = []
            for row in (cur.fetchall() or []):
                recent_pushes.append({
                    "id": int(row["id"]),
                    "teacher_id": int(row.get("teacher_id") or 0),
                    "student_id": int(row.get("student_id") or 0),
                    "knowledge_point": row.get("knowledge_point") or "",
                    "message": row.get("content") or "",
                    "created_at": str(row.get("created_at") or ""),
                    "read_at": str(row.get("read_at") or "") if row.get("read_at") else None,
                })

            # latest study plan
            plan = []
            cur.execute(
                """
                SELECT id
                FROM study_plan
                WHERE student_id=%s
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (int(student_id),),
            )
            sp = cur.fetchone()

            if sp:
                plan_id = int(sp["id"])
                cur.execute(
                    """
                    SELECT knowledge_point, target_questions, done_questions, target_accuracy
                    FROM study_plan_item
                    WHERE plan_id=%s
                    ORDER BY id ASC
                    """,
                    (plan_id,),
                )
                rows = cur.fetchall() or []
                for r in rows:
                    plan.append(
                        {
                            "knowledge_point": r.get("knowledge_point") or "",
                            "target_questions": int(r.get("target_questions") or 0),
                            "done_questions": int(r.get("done_questions") or 0),
                            "target_accuracy": float(r.get("target_accuracy") or 0),
                        }
                    )

        pending = PENDING_OUTCOMES.get(int(student_id))
        latest_learning = next((item for item in LEARNING_LOGS if int(item.get("student_id") or 0) == int(student_id)), None)
        policy_snapshot = agent_model.get_policy_snapshot()

        agent_summary = {
            "has_pending": bool(pending),
            "pending_decision": None,
            "latest_learning": None,
            "policy_snapshot": policy_snapshot,
        }

        if pending:
            action_id = int(pending.get("action") or 0)
            agent_summary["pending_decision"] = {
                "decision_id": pending.get("decision_id"),
                "action_id": action_id,
                "action_text": ACTION_MAP.get(action_id, f"动作{action_id}"),
                "scores_before": [round(float(v), 4) for v in (pending.get("scores_before") or [])],
                "prev_state": pending.get("prev_state") or {},
                "waiting_text": "该建议已下发，正在等待学生后续学习结果，用于结算本轮反馈。",
            }

        if latest_learning:
            action_id = int(latest_learning.get("action") or 0)
            rb = latest_learning.get("reward_breakdown") or {}
            agent_summary["latest_learning"] = {
                "decision_id": latest_learning.get("decision_id"),
                "action_id": action_id,
                "action_text": latest_learning.get("action_text") or ACTION_MAP.get(action_id, f"动作{action_id}"),
                "reward": round(float(latest_learning.get("reward") or 0.0), 4),
                "prediction_before": round(float(latest_learning.get("prediction_before") or 0.0), 4),
                "error": round(float(latest_learning.get("error") or 0.0), 4),
                "update_count": int(latest_learning.get("update_count") or 0),
                "avg_reward": round(float(latest_learning.get("avg_reward") or 0.0), 4),
                "weights_before": [round(float(v), 4) for v in (latest_learning.get("weights_before") or [])],
                "weights_after": [round(float(v), 4) for v in (latest_learning.get("weights_after") or [])],
                "effect_text": rb.get("effect_text") or "系统已完成一次反馈结算。",
            }

        conn.commit()
        return jsonify(
            {
                "student": student,
                "latest_diagnosis": None,
                "weak_points": [],
                "plan": plan,
                "latest_push": latest_push,
                "recent_pushes": recent_pushes,
                "attempt_stat": {"all": {"total": 0, "correct": 0}, "last_7_days": {"total": 0, "correct": 0}, "by_kp_top10": []},
                "agent_summary": agent_summary,
            }
        )
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "获取学生详情失败", e)
    finally:
        conn.close()


@teacher_bp.post("/student/<int:student_id>/push")
def push_to_student(student_id: int):
    """
    teacher_student.html 推送接口（必须存在）
    body: {knowledge_point, message}
    """
    if not require_teacher_login():
        return json_error(401, "unauthorized", "需要教师登录")

    teacher_id = int((session.get("user") or {}).get("ref_id") or 0)
    data = request.get_json(silent=True) or {}
    kp = (data.get("knowledge_point") or "").strip()
    msg = (data.get("message") or "").strip()

    if not kp:
        return json_error(400, "bad_request", "knowledge_point 必填")

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ok, dbg = ensure_assigned(cur, student_id)
            if not ok:
                return json_error(403, "forbidden", "该学生未分配给当前教师或分配表无法识别", dbg)

            ensure_teacher_push_table(cur)
            cur.execute(
                """
                INSERT INTO teacher_push(teacher_id, student_id, knowledge_point, content)
                VALUES(%s,%s,%s,%s)
                """,
                (int(teacher_id), int(student_id), kp, msg),
            )
            push_id = cur.lastrowid

        conn.commit()
        return jsonify({"ok": True, "push_id": int(push_id)})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "推送失败", e)
    finally:
        conn.close()


@teacher_bp.get("/student/<int:student_id>/wrong_questions")
def wrong_questions(student_id: int):
    """
    错题集：自动识别 attempt / question 字段，避免 1054 Unknown column
    """
    if not require_teacher_login():
        return json_error(401, "unauthorized", "需要教师登录")

    limit = request.args.get("limit", "20").strip()
    try:
        limit_n = max(1, min(200, int(limit)))
    except Exception:
        limit_n = 20

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ok, dbg = ensure_assigned(cur, student_id)
            if not ok:
                return json_error(403, "forbidden", "该学生未分配给当前教师或分配表无法识别", dbg)

            a_table, am = resolve_attempt_schema(cur)
            if not a_table or not am:
                return jsonify({"items": [], "notice": "未找到答题记录表（attempt/attempts/practice_log...）"})

            missing = [k for k in ["student", "correct", "qid", "time"] if not am.get(k)]
            if missing:
                return jsonify({
                    "items": [],
                    "notice": "答题记录表字段不全，无法生成错题集（会导致 1054）。",
                    "debug": {
                        "attempt_table": a_table,
                        "attempt_cols": am.get("cols"),
                        "missing_keys": missing,
                        "picked": {k: am.get(k) for k in ["student", "correct", "selected", "kp", "qid", "time"]},
                    }
                })

            student_col = am["student"]
            correct_col = am["correct"]
            selected_col = am.get("selected")
            kp_col = am.get("kp")
            qid_col = am["qid"]
            time_col = am["time"]

            cur.execute(
                f"""
                SELECT
                  `{qid_col}` AS question_id,
                  {f"`{kp_col}`" if kp_col else "''"} AS knowledge_point,
                  {f"`{selected_col}`" if selected_col else "''"} AS selected,
                  `{time_col}` AS created_at
                FROM `{a_table}`
                WHERE `{student_col}`=%s AND `{correct_col}`=0
                ORDER BY `{time_col}` DESC
                LIMIT %s
                """,
                (int(student_id), int(limit_n)),
            )
            rows = cur.fetchall() or []
            if not rows:
                conn.commit()
                return jsonify({"items": []})

            q_table, qm = resolve_question_schema(cur)
            qmap = {}

            qids = [str(r.get("question_id") or "").strip() for r in rows if str(r.get("question_id") or "").strip()]
            qids = list(dict.fromkeys(qids))

            if q_table and qm and qm.get("pk") and qids:
                pk = qm["pk"]
                in_sql, in_params = build_in_clause(qids)

                cur.execute(
                    f"""
                    SELECT
                      {col_or_literal(pk, "id", "''")},
                      {col_or_literal(qm.get("stem"), "stem", "''")},
                      {col_or_literal(qm.get("opt_a"), "opt_a", "''")},
                      {col_or_literal(qm.get("opt_b"), "opt_b", "''")},
                      {col_or_literal(qm.get("opt_c"), "opt_c", "''")},
                      {col_or_literal(qm.get("opt_d"), "opt_d", "''")},
                      {col_or_literal(qm.get("answer"), "answer", "''")}
                    FROM `{q_table}`
                    WHERE `{pk}` IN {in_sql}
                    """,
                    tuple(in_params),
                )
                qrows = cur.fetchall() or []
                for q in qrows:
                    qid = str(q.get("id") or "").strip()
                    if qid:
                        qmap[qid] = {
                            "stem": q.get("stem") or "",
                            "opt_a": q.get("opt_a") or "",
                            "opt_b": q.get("opt_b") or "",
                            "opt_c": q.get("opt_c") or "",
                            "opt_d": q.get("opt_d") or "",
                            "answer": (q.get("answer") or "").strip(),
                        }

            items = []
            for r in rows:
                qid = str(r.get("question_id") or "").strip()
                items.append({
                    "question_id": qid,
                    "knowledge_point": r.get("knowledge_point") or "",
                    "selected": r.get("selected") or "",
                    "created_at": str(r.get("created_at") or ""),
                    "question": qmap.get(qid),
                })

        conn.commit()
        return jsonify({"items": items})
    except pymysql.err.OperationalError as e:
        conn.rollback()
        return json_error(500, "mysql_operational_error", "获取错题集失败（字段不匹配，常见 1054 Unknown column）", e)
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "获取错题集失败", e)
    finally:
        conn.close()


# -------------------------
# Agent 主动干预事件（教师审核流）
# -------------------------
def ensure_agent_event_table(cur):
    from agent.intervention_agent import ensure_agent_event_table as _ensure
    _ensure(cur)


def get_assigned_student_ids(cur):
    """获取当前教师被分配的学生 id 列表。"""
    ts_table, t_col, s_col = resolve_teacher_student_schema(cur)
    if not ts_table or not t_col or not s_col:
        return []

    teacher_keys = teacher_key_candidates_from_session()
    in_sql, in_params = build_in_clause(teacher_keys)

    cur.execute(
        f"""
        SELECT `{s_col}` AS student_id
        FROM `{ts_table}`
        WHERE `{t_col}` IN {in_sql}
        """,
        tuple(in_params),
    )
    rows = cur.fetchall() or []
    out = []
    for r in rows:
        try:
            out.append(int(r.get("student_id")))
        except Exception:
            pass
    return out


@teacher_bp.get("/agent/events")
def agent_events_list():
    """列出当前教师可见的 Agent 干预事件。默认 status=pending。"""
    if not require_teacher_login():
        return json_error(401, "unauthorized", "需要教师登录")

    status = (request.args.get("status") or "pending").strip()
    if status not in ("pending", "approved", "dismissed"):
        status = "pending"

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ensure_agent_event_table(cur)

            assigned_ids = get_assigned_student_ids(cur)
            if not assigned_ids:
                conn.commit()
                return jsonify({"items": []})

            in_sql, in_params = build_in_clause(assigned_ids)

            # 关联 student 表信息（若存在）
            s_table, sm = resolve_student_schema(cur)
            if s_table and sm and sm.get("pk"):
                pk = sm["pk"]
                name_col = sm.get("name")
                acc_col = sm.get("account")
                cur.execute(
                    f"""
                    SELECT
                      e.id, e.student_id, e.knowledge_point, e.rule_code,
                      e.evidence_json, e.suggestion, e.status, e.created_at,
                      {col_or_literal(name_col, "student_name", "''")},
                      {col_or_literal(acc_col, "student_account", "''")}
                    FROM agent_event e
                    LEFT JOIN `{s_table}` s
                      ON s.`{pk}` = e.student_id
                    WHERE e.student_id IN {in_sql} 
                        AND e.status=%s
                        AND TRIM(COALESCE(e.knowledge_point, '')) <> ''
                        AND TRIM(COALESCE(e.rule_code, '')) <> ''
                    ORDER BY e.created_at DESC
                    LIMIT 200
                    """,
                    tuple(in_params) + (status,),
                )
            else:
                cur.execute(
                    f"""
                    SELECT
                      id, student_id, knowledge_point, rule_code,
                      evidence_json, suggestion, status, created_at
                    FROM agent_event
                    WHERE student_id IN {in_sql} 
                        AND status=%s
                        AND TRIM(COALESCE(knowledge_point, '')) <> ''
                        AND TRIM(COALESCE(rule_code, '')) <> ''
                    ORDER BY created_at DESC
                    LIMIT 200
                    """,
                    tuple(in_params) + (status,),
                )

            items = cur.fetchall() or []

        conn.commit()
        # 直接返回 items；前端只需要 suggestion/kp/student_id
        return jsonify({"items": items})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "获取 Agent 干预事件失败", e)
    finally:
        conn.close()


@teacher_bp.post("/agent/events/<int:event_id>/approve")
def agent_events_approve(event_id: int):
    """审批并一键推送：把事件 suggestion 写入 teacher_push，并将事件标记为 approved。"""
    if not require_teacher_login():
        return json_error(401, "unauthorized", "需要教师登录")

    teacher_id = int((session.get("user") or {}).get("ref_id") or 0)

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ensure_agent_event_table(cur)
            ensure_teacher_push_table(cur)

            # 取事件
            cur.execute(
                """
                SELECT *
                FROM agent_event
                WHERE id=%s
                  AND TRIM(COALESCE(knowledge_point, '')) <> ''
                  AND TRIM(COALESCE(rule_code, '')) <> ''
                LIMIT 1
                """,
                (int(event_id),),
            )
            ev = cur.fetchone()
            if not ev:
                return json_error(404, "not_found", "事件不存在")

            if (ev.get("status") or "") != "pending":
                return json_error(400, "bad_request", "事件已处理")

            student_id = int(ev.get("student_id") or 0)
            kp = (ev.get("knowledge_point") or "").strip()
            suggestion = ev.get("suggestion") or ""

            # 权限：只能处理自己分配的学生事件
            ok, dbg = ensure_assigned(cur, student_id)
            if not ok:
                return json_error(403, "forbidden", "该学生未分配给当前教师或分配表无法识别", dbg)

            cur.execute(
                """
                INSERT INTO teacher_push(teacher_id, student_id, knowledge_point, content)
                VALUES(%s,%s,%s,%s)
                """,
                (int(teacher_id), int(student_id), kp, suggestion),
            )
            push_id = cur.lastrowid

            # 保存当时的“特征向量 + 证据”，用于学生反馈后进行权重迭代（B 方案）
            ensure_weak_weight_tables(cur)
            try:
                features = compute_kp_features(cur, student_id, kp)
            except Exception:
                features = {"wrong_rate": 0.0, "recency": 0.0, "streak": 0.0, "impact": 0.5}

            cur.execute(
                """
                INSERT INTO teacher_push_meta(push_id, student_id, knowledge_point, source_event_id, rule_code, evidence_json, features_json)
                VALUES(%s,%s,%s,%s,%s,%s,%s)
                """,
                (
                    int(push_id),
                    int(student_id),
                    kp,
                    int(event_id),
                    (ev.get("rule_code") or ""),
                    (ev.get("evidence_json") or "{}"),
                    json.dumps(features, ensure_ascii=False),
                ),
            )


            cur.execute(
                """
                UPDATE agent_event
                SET status='approved', handled_at=NOW(), handled_by=%s, action='push'
                WHERE id=%s
                """,
                (int(teacher_id), int(event_id)),
            )

        conn.commit()
        return jsonify({"ok": True, "push_id": int(push_id)})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "审批推送失败", e)
    finally:
        conn.close()


@teacher_bp.post("/agent/events/<int:event_id>/dismiss")
def agent_events_dismiss(event_id: int):
    """忽略事件：标记为 dismissed。"""
    if not require_teacher_login():
        return json_error(401, "unauthorized", "需要教师登录")

    teacher_id = int((session.get("user") or {}).get("ref_id") or 0)

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ensure_agent_event_table(cur)

            cur.execute(
                """
                SELECT *
                FROM agent_event
                WHERE id=%s
                  AND TRIM(COALESCE(knowledge_point, '')) <> ''
                  AND TRIM(COALESCE(rule_code, '')) <> ''
                LIMIT 1
                """,
                (int(event_id),),
            )
            ev = cur.fetchone()
            if not ev:
                return json_error(404, "not_found", "事件不存在")

            if (ev.get("status") or "") != "pending":
                return json_error(400, "bad_request", "事件已处理")

            student_id = int(ev.get("student_id") or 0)
            ok, dbg = ensure_assigned(cur, student_id)
            if not ok:
                return json_error(403, "forbidden", "该学生未分配给当前教师或分配表无法识别", dbg)

            cur.execute(
                """
                UPDATE agent_event
                SET status='dismissed', handled_at=NOW(), handled_by=%s, action='dismiss'
                WHERE id=%s
                """,
                (int(teacher_id), int(event_id)),
            )

        conn.commit()
        return jsonify({"ok": True})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "忽略事件失败", e)
    finally:
        conn.close()



@teacher_bp.get("/dashboard/summary")
def dashboard_summary():
    if not require_teacher_login():
        return json_error(401, "unauthorized", "需要教师登录")

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            assigned_ids = get_assigned_student_ids(cur)
            if not assigned_ids:
                return jsonify({
                    "high_risk_count": 0,
                    "pending_event_count": 0,
                    "top_weak_points": [],
                    "recommended_action": "继续观察",
                    "reason": "当前教师名下暂无分配学生，暂时没有需要重点处理的对象。",
                    "focus_students": [],
                    "recent_events": []
                })

            in_sql, in_params = build_in_clause(assigned_ids)

            try:
                ensure_agent_event_table(cur)
                cur.execute(
                    f"""
                    SELECT COUNT(*) AS cnt
                    FROM agent_event
                    WHERE student_id IN {in_sql}
                      AND status='pending'
                      AND TRIM(COALESCE(knowledge_point, '')) <> ''
                      AND TRIM(COALESCE(rule_code, '')) <> ''
                    """,
                    tuple(in_params),
                )
                pending_event_count = int((cur.fetchone() or {}).get("cnt") or 0)

                cur.execute(
                    f"""
                    SELECT student_id, knowledge_point, rule_code, created_at
                    FROM agent_event
                    WHERE student_id IN {in_sql}
                      AND TRIM(COALESCE(knowledge_point, '')) <> ''
                      AND TRIM(COALESCE(rule_code, '')) <> ''
                    ORDER BY created_at DESC
                    LIMIT 8
                    """,
                    tuple(in_params),
                )
                raw_events = cur.fetchall() or []
            except Exception:
                pending_event_count = 0
                raw_events = []

            try:
                risk_resp = risk_students()
                risk_json = risk_resp.get_json(silent=True) if hasattr(risk_resp, 'get_json') else None
                risk_items = (risk_json or {}).get('items', []) if isinstance(risk_json, dict) else []
            except Exception:
                risk_items = []

            high_risk_count = len(risk_items)
            kp_counter = {}
            focus_students = []
            for it in risk_items[:5]:
                sid = it.get('student_id')
                top_kps = it.get('top_kps') or []
                reason = it.get('reason') or it.get('risk_reason') or '需要重点干预'
                focus_students.append({
                    'student_id': sid,
                    'student_name': decrypt_str(it.get('student_name')) if it.get('student_name') else '',
                    'reason': reason,
                })
                for kp in top_kps[:3]:
                    if kp:
                        kp_counter[str(kp)] = kp_counter.get(str(kp), 0) + 1

            top_weak_points = [k for k, _ in sorted(kp_counter.items(), key=lambda x: x[1], reverse=True)[:3]]

            if high_risk_count >= 3:
                recommended_action = '优先处理高风险学生'
                reason = '当前高风险学生较多，建议优先查看高风险名单，并对重点学生进行针对性干预。'
            elif pending_event_count > 0:
                recommended_action = '处理待推送干预事件'
                reason = '系统已自动识别出可干预事件，建议教师优先审批并推送给学生。'
            elif top_weak_points:
                recommended_action = '围绕共性薄弱点组织练习'
                reason = '当前班级主要薄弱点集中在：' + '、'.join(top_weak_points) + '。'
            else:
                recommended_action = '继续观察'
                reason = '当前没有明显高风险信号，建议继续跟踪学生学习情况。'

            recent_events = []
            for ev in raw_events[:5]:
                sid = ev.get('student_id')
                kp = (ev.get('knowledge_point') or '').strip()
                if not kp:
                    continue
                created_at = ev.get('created_at')
                when = str(created_at)[:19] if created_at else ''
                recent_events.append(f"学生 {sid} 在 {kp} 上触发了Agent事件{('（'+when+'）') if when else ''}")

        conn.commit()
        return jsonify({
            'high_risk_count': high_risk_count,
            'pending_event_count': pending_event_count,
            'top_weak_points': top_weak_points,
            'recommended_action': recommended_action,
            'reason': reason,
            'focus_students': focus_students,
            'recent_events': recent_events,
        })
    except Exception as e:
        conn.rollback()
        return json_error(500, 'db_error', '获取教师端Agent教学建议失败', e)
    finally:
        conn.close()
