

def pick_attempt_recent_qrefs(cur, student_id: int, qref_col: str, limit: int = 20, only_wrong: bool = False):
    where = "WHERE student_id=%s"
    params = [student_id]
    if only_wrong:
        where += " AND is_correct=0"
    sql = f"""
        SELECT {qref_col} AS qref
        FROM attempt
        {where}
        GROUP BY {qref_col}
        ORDER BY MAX(created_at) DESC
        LIMIT %s
    """
    params.append(limit)
    cur.execute(sql, tuple(params))
    rows = cur.fetchall() or []
    return [str(r.get("qref")) for r in rows if r.get("qref") not in (None, "")]

from flask import Blueprint, session, jsonify, request
import pymysql
import datetime
import json

from common.analysis_rules import LEVEL_RULES

from agent.intervention_agent import maybe_trigger_intervention_event
from agent.weak_weight_learner import ensure_weak_weight_tables, get_active_weights, compute_kp_features, compute_weak_score, update_weights_from_feedback
from agent.env import ACTION_MAP
from integration_example import PENDING_OUTCOMES, LEARNING_LOGS, agent_model, settle_pending_outcome

student_bp = Blueprint("student", __name__, url_prefix="/api/student")

from config import database_config

DB_CONFIG = database_config()

# -------------------------
# DB / Auth
# -------------------------
def get_conn():
    return pymysql.connect(**DB_CONFIG)

def require_student_login():
    user = session.get("user")
    return user and user.get("role") == "student"

def json_error(status, code, msg, detail=None):
    payload = {"error": code, "message": msg}
    if detail is not None:
        payload["detail"] = str(detail)
    return jsonify(payload), status

# -------------------------
# Diagnosis helpers（占位：后续你接 Spark + Agent）
# -------------------------
def get_level(score):
    score = float(score)
    for rule in LEVEL_RULES:
        if rule["min"] <= score < rule["max"]:
            return rule["name"]
    return "未知"

def analyze_student(student_id: int):
    """计算学生薄弱点（可解释 + 可迭代权重版）

    评分由 4 个特征加权：
      - wrong_rate: 总错误率
      - recency: 最近7天错误率
      - streak: 最近10次最大连续错比例
      - impact: 知识点重要性（kp_importance 表，默认 0.5）

    权重来自 agent_weak_weight_config（active=1），并可通过学生反馈自动迭代（B 方案）。
    """
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ensure_weak_weight_tables(cur)
            w = get_active_weights(cur)

            cur.execute(
                """
                SELECT DISTINCT knowledge_point
                FROM attempt
                WHERE student_id=%s AND knowledge_point <> ''
                """,
                (int(student_id),),
            )
            kps = [str(r.get("knowledge_point") or "").strip() for r in (cur.fetchall() or [])]
            kps = [kp for kp in kps if kp]

            items = []
            for kp in kps:
                feats = compute_kp_features(cur, int(student_id), kp)
                score = compute_weak_score(w, feats)
                items.append({
                    "knowledge_point": kp,
                    "total_score": float(score),
                    "features": feats,
                })

            items.sort(key=lambda x: x.get("total_score", 0.0), reverse=True)
            return [{"knowledge_point": it["knowledge_point"], "total_score": it["total_score"]} for it in items[:10]]
    except Exception:
        return []
    finally:
        try:
            conn.close()
        except Exception:
            pass

def fetch_latest_diagnosis(cursor, student_id: int):
    cursor.execute(
        """
        SELECT id, created_at
        FROM diagnosis
        WHERE student_id=%s
        ORDER BY created_at DESC
        LIMIT 1
        """,
        (student_id,),
    )
    return cursor.fetchone()

def fetch_points_by_diagnosis(cursor, diag_id: int):
    cursor.execute(
        """
        SELECT knowledge_point, total_score
        FROM weak_point
        WHERE diagnosis_id=%s
        ORDER BY total_score ASC, knowledge_point ASC
        """,
        (diag_id,),
    )
    return cursor.fetchall()

def save_new_diagnosis(conn, student_id: int, weak_points: list):
    with conn.cursor() as cursor:
        cursor.execute(
            "INSERT INTO diagnosis(student_id, source) VALUES(%s,'auto')",
            (student_id,),
        )
        diag_id = cursor.lastrowid

        sql = """
            INSERT INTO weak_point(student_id, knowledge_point, total_score, diagnosis_id)
            VALUES(%s, %s, %s, %s)
        """
        for wp in weak_points:
            kp = str(wp.get("knowledge_point", "")).strip()
            ts = float(wp.get("total_score", 0))
            cursor.execute(sql, (student_id, kp, ts, diag_id))

    conn.commit()
    return diag_id


def _get_student_pending_agent(student_id: int):
    pending = PENDING_OUTCOMES.get(int(student_id))
    if not pending:
        return None

    scores = [float(v) for v in pending.get("scores_before") or []]
    action = int(pending.get("action") or 0)
    ranked = sorted(
        [
            {
                "action_id": idx,
                "name": ACTION_MAP.get(idx, f"动作{idx}"),
                "score": float(score),
                "selected": idx == action,
            }
            for idx, score in enumerate(scores)
        ],
        key=lambda x: x["score"],
        reverse=True,
    )

    return {
        "decision_id": pending.get("decision_id"),
        "status": "waiting_feedback",
        "action": action,
        "action_text": ACTION_MAP.get(action, "未知动作"),
        "scores_before": [round(float(v), 4) for v in scores],
        "candidates": ranked,
    }


def _get_student_latest_learning(student_id: int):
    for item in LEARNING_LOGS:
        if int(item.get("student_id") or 0) == int(student_id):
            return {
                "decision_id": item.get("decision_id"),
                "reward": round(float(item.get("reward") or 0.0), 4),
                "prediction_before": round(float(item.get("prediction_before") or 0.0), 4),
                "error": round(float(item.get("error") or 0.0), 4),
                "update_count": int(item.get("update_count") or 0),
                "avg_reward": round(float(item.get("avg_reward") or 0.0), 4),
                "action": int(item.get("action") or 0),
                "action_text": item.get("action_text") or ACTION_MAP.get(int(item.get("action") or 0), "未知动作"),
                "weights_before": [round(float(v), 4) for v in item.get("weights_before") or []],
                "weights_after": [round(float(v), 4) for v in item.get("weights_after") or []],
            }
    return None


def _build_agent_runtime_payload(student_id: int):
    pending = _get_student_pending_agent(student_id)
    latest_learning = _get_student_latest_learning(student_id)
    policy_snapshot = agent_model.get_policy_snapshot()

    if not pending and not latest_learning:
        return None

    return {
        "pending": pending,
        "latest_learning": latest_learning,
        "policy_snapshot": {
            "epsilon": round(float(policy_snapshot.get("epsilon") or 0.0), 4),
            "lr": round(float(policy_snapshot.get("lr") or 0.0), 4),
            "update_count": int(policy_snapshot.get("update_count") or 0),
            "avg_reward": round(float(policy_snapshot.get("avg_reward") or 0.0), 4),
            "last_updated_at": policy_snapshot.get("last_updated_at"),
        },
    }

# -------------------------
# Diagnosis routes
# -------------------------
@student_bp.route("/diagnosis", methods=["POST"])
def run_diagnosis():
    if not require_student_login():
        return json_error(401, "unauthorized", "需要学生登录")

    student_id = int(session["user"]["ref_id"])

    try:
        from integration_example import run_agent_step
        from agent.student_diagnosis_agent import StudentDiagnosisAgent

        print(">>> AGENT VERSION HIT")

        diagnosis_agent = StudentDiagnosisAgent()
        conn = get_conn()
        try:
            result = run_agent_step(
                student_id=student_id,
                db=conn,
                diagnosis_agent=diagnosis_agent
            )
            conn.commit()
        finally:
            conn.close()

        return jsonify(result)

    except Exception as e:
        import traceback
        traceback.print_exc()
        return json_error(500, "agent_error", "Agent运行失败", e)


@student_bp.route("/decision/demo", methods=["POST"])
def demo_decision():
    """答辩/演示用：手动执行指定候选策略。

    前端候选策略的“演示”按钮会调用该接口：
    POST /api/student/decision/demo
    body: {"action": 0|1|2|3|4}

    注意：这是演示接口，用于证明五类候选策略都能触发对应逻辑；
    正常诊断仍然由 /api/student/diagnosis 自动选择最优策略。
    """
    if not require_student_login():
        return json_error(401, "unauthorized", "需要学生登录")

    student_id = int(session["user"]["ref_id"])
    data = request.get_json(silent=True) or {}

    try:
        action = int(data.get("action", -1))
    except Exception:
        return json_error(400, "bad_request", "动作编号不合法")

    if action not in [0, 1, 2, 3, 4]:
        return json_error(400, "bad_request", "动作编号不合法")

    try:
        from integration_example import (
            apply_action,
            get_student_state,
            get_reward_breakdown,
            _build_agent_view,
            agent_model,
        )
        from agent.student_diagnosis_agent import StudentDiagnosisAgent
        from agent.env import ACTION_MAP

        conn = get_conn()
        diagnosis_agent = StudentDiagnosisAgent()

        try:
            # 1. 记录执行前状态
            prev = get_student_state(student_id, conn)

            # 2. 执行指定候选策略
            apply_action(student_id, action, conn)

            # 3. 重新生成诊断，刷新页面展示数据
            diagnosis = diagnosis_agent.analyze(student_id, auto_refresh=True)
            diagnosis["student_id"] = int(student_id)
            diagnosis["created_at"] = (
                diagnosis.get("created_at")
                or diagnosis.get("computed_at")
                or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            )

            # 4. 构造 Agent 展示视图
            new = get_student_state(student_id, conn)
            reward_breakdown = get_reward_breakdown(prev, new, action)

            # 演示模式下，让被点击的动作显示为当前选择；
            # scores 只是为了兼容 _build_agent_view 的展示结构。
            scores = [0.0, 0.0, 0.0, 0.0, 0.0]
            scores[action] = 1.0
            decision = {
                "action": action,
                "scores": scores,
                "mode": "demo",
                "epsilon": 0,
                "decision_margin": 0,
                "confidence": 1,
            }

            agent_view = _build_agent_view(
                prev=prev,
                diagnosis_result=diagnosis,
                decision=decision,
                reward_breakdown=reward_breakdown,
                learning_update=None,
                previous_pending=None,
            )

            conn.commit()

            return jsonify({
                "diagnosis": diagnosis,
                "agent": {
                    "action": action,
                    "action_text": ACTION_MAP.get(action, "未知动作"),
                    "view": agent_view,
                    "policy_snapshot": agent_model.get_policy_snapshot(),
                },
            })

        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    except Exception as e:
        import traceback
        traceback.print_exc()
        return json_error(500, "demo_error", "演示策略失败", e)

@student_bp.route("/diagnosis", methods=["GET"])
def get_latest():
    if not require_student_login():
        return json_error(401, "unauthorized", "需要学生登录")

    student_id = int(session["user"]["ref_id"])
    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            latest = fetch_latest_diagnosis(cursor, student_id)
            if not latest:
                return jsonify({"student_id": student_id, "diagnosis_id": None, "data": [], "agent_runtime": _build_agent_runtime_payload(student_id)})

            diag_id = int(latest["id"])
            data = fetch_points_by_diagnosis(cursor, diag_id)
            for r in data:
                r["total_score"] = float(r.get("total_score", 0))
                r["level"] = get_level(r["total_score"])

        return jsonify(
            {
                "student_id": student_id,
                "diagnosis_id": diag_id,
                "created_at": str(latest.get("created_at", "")),
                "data": data,
                "agent_runtime": _build_agent_runtime_payload(student_id),
            }
        )
    except Exception as e:
        return json_error(500, "db_error", "获取诊断失败", e)
    finally:
        conn.close()

# =========================================================
# Study plan
# =========================================================
def ensure_plan_tables(cur):
    cur.execute(
        """
    CREATE TABLE IF NOT EXISTS study_plan(
      id INT AUTO_INCREMENT PRIMARY KEY,
      student_id INT NOT NULL,
      title VARCHAR(100) NOT NULL,
      start_date DATE NOT NULL,
      end_date DATE NOT NULL,
      status VARCHAR(20) NOT NULL DEFAULT 'active',
      mode VARCHAR(20) NOT NULL DEFAULT 'normal',
      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """
    )
    # 兼容旧表：如果原 study_plan 没有 mode 字段，自动补上
    try:
        cur.execute("ALTER TABLE study_plan ADD COLUMN mode VARCHAR(20) NOT NULL DEFAULT 'normal'")
    except Exception:
        pass
    cur.execute(
        """
    CREATE TABLE IF NOT EXISTS study_plan_item(
      id INT AUTO_INCREMENT PRIMARY KEY,
      plan_id INT NOT NULL,
      knowledge_point VARCHAR(100) NOT NULL,
      target_questions INT NOT NULL DEFAULT 20,
      done_questions INT NOT NULL DEFAULT 0,
      target_accuracy DECIMAL(5,2) NOT NULL DEFAULT 0.80,
      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """
    )

@student_bp.route("/plan", methods=["GET"])
def get_my_plan():
    if not require_student_login():
        return json_error(401, "unauthorized", "需要学生登录")

    student_id = int(session["user"]["ref_id"])
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ensure_plan_tables(cur)
            cur.execute(
                """
                SELECT id, title, start_date, end_date, status, mode, created_at
                FROM study_plan
                WHERE student_id=%s AND status='active'
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (student_id,),
            )
            plan = cur.fetchone()
            if not plan:
                conn.commit()
                return jsonify({"plan": None})

            cur.execute(
                """
                SELECT id, knowledge_point, target_questions, done_questions, target_accuracy
                FROM study_plan_item
                WHERE plan_id=%s
                ORDER BY id ASC
                """,
                (int(plan["id"]),),
            )
            plan["items"] = cur.fetchall() or []

        conn.commit()
        return jsonify({"plan": plan})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "获取学习计划失败", e)
    finally:
        conn.close()

# =========================================================
# ✅ Practice: 自适应题库字段 + 自适应 attempt 字段
# =========================================================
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
    cur.execute(
        """
    CREATE TABLE IF NOT EXISTS question(
      id INT AUTO_INCREMENT PRIMARY KEY,
      knowledge_point VARCHAR(100) NOT NULL,
      stem TEXT NOT NULL,
      opt_a VARCHAR(255) NOT NULL DEFAULT '',
      opt_b VARCHAR(255) NOT NULL DEFAULT '',
      opt_c VARCHAR(255) NOT NULL DEFAULT '',
      opt_d VARCHAR(255) NOT NULL DEFAULT '',
      answer CHAR(1) NOT NULL,
      created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """
    )

def resolve_question_schema(cur):
    table = find_table(
        cur,
        ["question", "questions", "question_bank", "qbank", "tb_question", "t_question"],
        fuzzy="question",
    )
    if not table:
        table = find_table(cur, ["qbank", "bank", "item_bank"], fuzzy="bank")
    if not table:
        ensure_default_question_table(cur)
        table = "question"

    cols = list_cols(cur, table)
    m = {
        "pk": pick_col(cols, ["id", "question_id", "qid"]),
        "kp": pick_col(cols, ["knowledge_point", "kp", "point", "kp_name", "knowledge", "kpoint"]),
        "stem": pick_col(cols, ["stem", "content", "question", "question_text", "title", "body", "text"]),
        "answer": pick_col(cols, ["answer", "correct_answer", "right_answer", "correct", "right", "std_answer"]),
        "opt_a": pick_col(cols, ["opt_a", "option_a", "a", "choice_a"]),
        "opt_b": pick_col(cols, ["opt_b", "option_b", "b", "choice_b"]),
        "opt_c": pick_col(cols, ["opt_c", "option_c", "c", "choice_c"]),
        "opt_d": pick_col(cols, ["opt_d", "option_d", "d", "choice_d"]),
    }

    if not m["pk"]:
        cur.execute(f"SHOW KEYS FROM `{table}` WHERE Key_name='PRIMARY'")
        pk = cur.fetchone()
        if pk and pk.get("Column_name") in cols:
            m["pk"] = pk["Column_name"]

    return table, m

def col_or_literal(colname, alias, literal="''"):
    if colname:
        return f"`{colname}` AS `{alias}`"
    return f"{literal} AS `{alias}`"

def ensure_attempt_table(cur):
    tables = set(list_tables(cur))
    if "attempt" not in tables:
        cur.execute(
            """
        CREATE TABLE IF NOT EXISTS attempt(
          id INT AUTO_INCREMENT PRIMARY KEY,
          student_id INT NOT NULL,
          question_pk VARCHAR(64) NOT NULL,
          knowledge_point VARCHAR(100) NOT NULL DEFAULT '',
          selected CHAR(1) NOT NULL,
          is_correct TINYINT(1) NOT NULL,
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          INDEX idx_student_time(student_id, created_at),
          INDEX idx_student_kp(student_id, knowledge_point)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
        )
        return list_cols(cur, "attempt")

    cols = list_cols(cur, "attempt")
    s = set(cols)

    has_qref = ("question_pk" in s) or ("question_id" in s) or ("qid" in s)
    if not has_qref:
        cur.execute("ALTER TABLE attempt ADD COLUMN question_pk VARCHAR(64) NOT NULL DEFAULT ''")
        cols = list_cols(cur, "attempt")
        s = set(cols)

    if "knowledge_point" not in s:
        cur.execute("ALTER TABLE attempt ADD COLUMN knowledge_point VARCHAR(100) NOT NULL DEFAULT ''")
    if "selected" not in s:
        cur.execute("ALTER TABLE attempt ADD COLUMN selected CHAR(1) NOT NULL DEFAULT ''")
    if "is_correct" not in s:
        cur.execute("ALTER TABLE attempt ADD COLUMN is_correct TINYINT(1) NOT NULL DEFAULT 0")
    if "created_at" not in s:
        cur.execute("ALTER TABLE attempt ADD COLUMN created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP")

    return list_cols(cur, "attempt")

def get_attempt_qref_col(attempt_cols):
    s = set(attempt_cols)
    if "question_pk" in s:
        return "question_pk"
    if "question_id" in s:
        return "question_id"
    if "qid" in s:
        return "qid"
    return "question_pk"

# -------------------------
# Practice routes
# -------------------------
@student_bp.route("/practice/next", methods=["GET"])
def practice_next():
    if not require_student_login():
        return json_error(401, "unauthorized", "需要学生登录")

    student_id = int(session["user"]["ref_id"])
    # 支持从学习计划某一行直接进入指定知识点练习：/student/practice?kp=链表
    requested_kp = (request.args.get("kp") or "").strip()

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ensure_plan_tables(cur)
            ensure_attempt_table(cur)

            q_table, qm = resolve_question_schema(cur)
            pk = qm.get("pk")
            if not pk:
                return json_error(500, "schema_error", f"题库表 `{q_table}` 未找到主键列")

            cur.execute(
                """
                SELECT id
                FROM study_plan
                WHERE student_id=%s AND status='active'
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (student_id,),
            )
            plan = cur.fetchone()

            target_kp = requested_kp or None
            if not target_kp and plan:
                cur.execute(
                    """
                    SELECT knowledge_point
                    FROM study_plan_item
                    WHERE plan_id=%s
                    ORDER BY (done_questions*1.0/NULLIF(target_questions,0)) ASC, id ASC
                    LIMIT 1
                    """,
                    (int(plan["id"]),),
                )
                row = cur.fetchone()
                if row:
                    target_kp = row.get("knowledge_point")

            # 构造选题条件：
            # 1）带 kp 时优先匹配该知识点；
            # 2）所有练习都过滤空知识点和占位选项，避免后续 Agent 事件出现“未知知识点”。
            conditions = []
            params = []

            if target_kp and qm.get("kp"):
                conditions.append(f"(`{qm['kp']}`=%s OR `{qm['kp']}` LIKE %s)")
                params.extend([target_kp, f"%{target_kp}%"])

            if qm.get("kp"):
                conditions.append(f"TRIM(COALESCE(`{qm['kp']}`, '')) <> ''")

            for opt_col in [qm.get("opt_a"), qm.get("opt_b"), qm.get("opt_c"), qm.get("opt_d")]:
                if opt_col:
                    conditions.append(f"COALESCE(`{opt_col}`, '') NOT LIKE %s")
                    params.append("%真实选项%")

            where_sql = ("WHERE " + " AND ".join(conditions)) if conditions else ""

            select_sql = f"""
                SELECT
                  {col_or_literal(pk, 'id', '0')},
                  {col_or_literal(qm.get('kp'), 'knowledge_point', "''")},
                  {col_or_literal(qm.get('stem'), 'stem', "''")},
                  {col_or_literal(qm.get('opt_a'), 'opt_a', "''")},
                  {col_or_literal(qm.get('opt_b'), 'opt_b', "''")},
                  {col_or_literal(qm.get('opt_c'), 'opt_c', "''")},
                  {col_or_literal(qm.get('opt_d'), 'opt_d', "''")}
                FROM `{q_table}`
                {where_sql}
                ORDER BY RAND()
                LIMIT 1
            """
            cur.execute(select_sql, tuple(params))
            q = cur.fetchone()

            # 如果指定知识点没有题，兜底为“全题库随机”，但仍然必须过滤空知识点和占位选项。
            if not q and target_kp:
                fallback_conditions = []
                fallback_params = []
                if qm.get("kp"):
                    fallback_conditions.append(f"TRIM(COALESCE(`{qm['kp']}`, '')) <> ''")
                for opt_col in [qm.get("opt_a"), qm.get("opt_b"), qm.get("opt_c"), qm.get("opt_d")]:
                    if opt_col:
                        fallback_conditions.append(f"COALESCE(`{opt_col}`, '') NOT LIKE %s")
                        fallback_params.append("%真实选项%")
                fallback_where = ("WHERE " + " AND ".join(fallback_conditions)) if fallback_conditions else ""

                cur.execute(f"""
                    SELECT
                      {col_or_literal(pk, 'id', '0')},
                      {col_or_literal(qm.get('kp'), 'knowledge_point', "''")},
                      {col_or_literal(qm.get('stem'), 'stem', "''")},
                      {col_or_literal(qm.get('opt_a'), 'opt_a', "''")},
                      {col_or_literal(qm.get('opt_b'), 'opt_b', "''")},
                      {col_or_literal(qm.get('opt_c'), 'opt_c', "''")},
                      {col_or_literal(qm.get('opt_d'), 'opt_d', "''")}
                    FROM `{q_table}`
                    {fallback_where}
                    ORDER BY RAND()
                    LIMIT 1
                """, tuple(fallback_params))
                q = cur.fetchone()

            if not q:
                conn.commit()
                return jsonify({"question": None})

            try:
                q["id"] = int(q.get("id", 0))
            except Exception:
                pass

        conn.commit()
        return jsonify({"question": q})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "获取题目失败", e)
    finally:
        conn.close()

@student_bp.route("/practice/submit", methods=["POST"])
def practice_submit():
    if not require_student_login():
        return json_error(401, "unauthorized", "需要学生登录")

    student_id = int(session["user"]["ref_id"])
    data = request.get_json(silent=True) or {}
    qid = data.get("question_id")
    selected = (data.get("selected") or "").strip().upper()

    if qid is None or selected not in ["A", "B", "C", "D"]:
        return json_error(400, "bad_request", "question_id 与 selected(A-D) 必填")

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ensure_plan_tables(cur)
            attempt_cols = ensure_attempt_table(cur)
            qref_col = get_attempt_qref_col(attempt_cols)

            q_table, qm = resolve_question_schema(cur)
            pk = qm.get("pk")
            ans_col = qm.get("answer")
            if not pk:
                return json_error(500, "schema_error", f"题库表 `{q_table}` 未找到主键列")
            if not ans_col:
                return json_error(500, "schema_error", f"题库表 `{q_table}` 未找到答案列")

            select_sql = f"""
                SELECT
                  `question_id` AS id,
                  `knowledge_point`,
                  `answer`
                FROM `{q_table}`
                WHERE `question_id`=%s
                LIMIT 1
            """
            cur.execute(select_sql, (qid,))
            q = cur.fetchone()
            if not q:
                return json_error(404, "not_found", "题目不存在")

            answer = (q.get("answer") or "").strip().upper()
            kp = (q.get("knowledge_point") or "").strip()

            if not kp or kp in ["未知知识点", "未标注知识点", "None", "null"]:
                return json_error(400, "bad_question", "该题目缺少知识点标注，不能提交，请更换题目")

            correct = 1 if selected == answer else 0

            insert_cols = ["student_id", qref_col, "knowledge_point", "selected", "is_correct"]
            insert_sql = f"""
                INSERT INTO attempt({','.join([f'`{c}`' for c in insert_cols])})
                VALUES(%s,%s,%s,%s,%s)
            """
            cur.execute(insert_sql, (student_id, str(qid), kp, selected, int(correct)))

            cur.execute(
                """
                SELECT id
                FROM study_plan
                WHERE student_id=%s AND status='active'
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (student_id,),
            )
            plan = cur.fetchone()
            if plan and kp:
                cur.execute(
                    """
                    UPDATE study_plan_item
                    SET done_questions = LEAST(target_questions, done_questions + 1)
                    WHERE plan_id=%s AND knowledge_point=%s
                    """,
                    (int(plan["id"]), kp),
                )

            # 只有知识点明确的作答才触发 Agent 事件，避免“未知知识点”进入教师端事件列表
            if kp:
                if kp and kp.strip() and kp.strip() not in ["未知知识点", "未标注知识点", "None", "null"]:
                    try:
                        maybe_trigger_intervention_event(
                            cur,
                            student_id=student_id,
                            knowledge_point=kp.strip(),
                            is_correct=int(correct)
                        )
                    except Exception:
                        pass
        learning_update = None
        try:
            learning_update = settle_pending_outcome(student_id, conn)
        except Exception:
            learning_update = None


        conn.commit()
        return jsonify({
            "ok": True,
            "correct": bool(correct),
            "answer": answer,
            "knowledge_point": kp,
            "agent_event_skipped": not bool(kp),
            "learning_update": learning_update
        })
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "提交作答失败", e)
    finally:
        conn.close()

@student_bp.route("/practice/answer", methods=["GET"])
def practice_answer():
    if not require_student_login():
        return json_error(401, "unauthorized", "需要学生登录")

    qid = request.args.get("question_id", "").strip()
    if not qid:
        return json_error(400, "bad_request", "question_id 必填")

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            q_table, qm = resolve_question_schema(cur)
            pk = qm.get("pk")
            ans_col = qm.get("answer")
            if not pk:
                return json_error(500, "schema_error", f"题库表 `{q_table}` 未找到主键列")
            if not ans_col:
                return json_error(500, "schema_error", f"题库表 `{q_table}` 未找到答案列")

            select_part = col_or_literal(ans_col, "answer", "''")
            sql = f"SELECT {select_part} FROM `{q_table}` WHERE `{pk}`=%s LIMIT 1"
            cur.execute(sql, (qid,))
            row = cur.fetchone()
            if not row:
                return json_error(404, "not_found", "题目不存在")

        conn.commit()
        return jsonify({"ok": True, "answer": (row.get("answer") or "").strip()})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "获取答案失败", e)
    finally:
        conn.close()

@student_bp.route("/today_focus", methods=["GET"])
def today_focus():
    if not require_student_login():
        return json_error(401, "unauthorized", "需要学生登录")

    student_id = int(session["user"]["ref_id"])
    today = datetime.date.today().isoformat()

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ensure_plan_tables(cur)
            ensure_attempt_table(cur)

            cur.execute(
                """
                SELECT id
                FROM study_plan
                WHERE student_id=%s AND status='active'
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (student_id,),
            )
            plan = cur.fetchone()

            items = []
            if plan:
                cur.execute(
                    """
                    SELECT knowledge_point, target_questions, done_questions, target_accuracy
                    FROM study_plan_item
                    WHERE plan_id=%s
                    ORDER BY (done_questions*1.0/NULLIF(target_questions,0)) ASC, id ASC
                    LIMIT 3
                    """,
                    (int(plan["id"]),),
                )
                items = cur.fetchall() or []

            result = []
            for it in items:
                kp = (it.get("knowledge_point") or "").strip()
                if not kp:
                    continue

                cur.execute(
                    """
                    SELECT
                      COUNT(*) AS cnt,
                      SUM(CASE WHEN is_correct=1 THEN 1 ELSE 0 END) AS ok
                    FROM attempt
                    WHERE student_id=%s
                      AND knowledge_point=%s
                      AND DATE(created_at)=CURDATE()
                    """,
                    (student_id, kp),
                )
                stat = cur.fetchone() or {}
                cnt = int(stat.get("cnt") or 0)
                ok = int(stat.get("ok") or 0)
                acc = (ok / cnt) if cnt > 0 else None

                target_questions = int(it.get("target_questions") or 0)
                done_questions = int(it.get("done_questions") or 0)
                if target_questions > 0:
                    done_questions = min(done_questions, target_questions)

                result.append(
                    {
                        "knowledge_point": kp,
                        "target_questions": target_questions,
                        "done_questions": done_questions,
                        "target_accuracy": float(it.get("target_accuracy") or 0.0),
                        "today_done": cnt,
                        "today_accuracy": acc,
                    }
                )

        conn.commit()
        return jsonify({"date": today, "items": result})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "获取今日重点失败", e)
    finally:
        conn.close()

# =========================================================
# ✅ 教师推送：学生端读取/已读
# =========================================================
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

@student_bp.route("/push/list", methods=["GET"])
def student_push_list():
    if not require_student_login():
        return json_error(401, "unauthorized", "需要学生登录")

    student_id = int(session["user"]["ref_id"])
    all_flag = (request.args.get("all") or "").strip().lower() in ["1", "true", "yes"]

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ensure_teacher_push_table(cur)

            if all_flag:
                cur.execute(
                    """
                    SELECT id, teacher_id, knowledge_point, content, created_at, read_at
                    FROM teacher_push
                    WHERE student_id=%s
                    ORDER BY created_at DESC
                    LIMIT 50
                    """,
                    (student_id,),
                )
            else:
                cur.execute(
                    """
                    SELECT id, teacher_id, knowledge_point, content, created_at, read_at
                    FROM teacher_push
                    WHERE student_id=%s AND read_at IS NULL
                    ORDER BY created_at DESC
                    LIMIT 50
                    """,
                    (student_id,),
                )

            rows = cur.fetchall() or []

        conn.commit()
        return jsonify({"items": rows})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "获取教师推送失败", e)
    finally:
        conn.close()

@student_bp.route("/push/feedback", methods=["POST"])
def student_push_feedback():
    if not require_student_login():
        return json_error(401, "unauthorized", "需要学生登录")

    student_id = int(session["user"]["ref_id"])
    data = request.get_json(silent=True) or {}
    push_id = data.get("push_id")
    rating = data.get("rating")
    comment = (data.get("comment") or "").strip()

    if not push_id:
        return json_error(400, "bad_request", "push_id 必填")
    if rating is None:
        return json_error(400, "bad_request", "rating 必填（+1 有用 / -1 无用）")

    r = int(rating)
    if r == 0:
        r = -1
    r = 1 if r > 0 else -1

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ensure_teacher_push_table(cur)
            ensure_weak_weight_tables(cur)

            cur.execute(
                """
                SELECT id, student_id, knowledge_point, content
                FROM teacher_push
                WHERE id=%s
                LIMIT 1
                """,
                (int(push_id),),
            )
            p = cur.fetchone()
            if not p:
                return json_error(404, "not_found", "推送不存在")
            if int(p.get("student_id") or 0) != int(student_id):
                return json_error(403, "forbidden", "无权反馈该推送")

            kp = (p.get("knowledge_point") or "").strip()

            cur.execute(
                """
                INSERT INTO teacher_push_feedback(push_id, student_id, rating, comment)
                VALUES(%s,%s,%s,%s)
                ON DUPLICATE KEY UPDATE rating=VALUES(rating), comment=VALUES(comment)
                """,
                (int(push_id), int(student_id), int(r), comment[:200]),
            )

            cur.execute(
                """
                SELECT features_json
                FROM teacher_push_meta
                WHERE push_id=%s
                LIMIT 1
                """,
                (int(push_id),),
            )
            meta = cur.fetchone()
            if meta and meta.get("features_json"):
                try:
                    feats = json.loads(meta["features_json"])
                except Exception:
                    feats = compute_kp_features(cur, int(student_id), kp)
            else:
                feats = compute_kp_features(cur, int(student_id), kp)

            new_w = update_weights_from_feedback(
                cur,
                reward=int(r),
                features=feats,
                reason=f"push_feedback push_id={push_id} kp={kp}",
            )

        conn.commit()
        return jsonify({"ok": True, "new_weights": new_w})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "反馈提交失败", e)
    finally:
        conn.close()

@student_bp.route("/push/read", methods=["POST"])
def student_push_read():
    if not require_student_login():
        return json_error(401, "unauthorized", "需要学生登录")

    student_id = int(session["user"]["ref_id"])
    data = request.get_json(silent=True) or {}
    push_id = data.get("push_id")
    if not push_id:
        return json_error(400, "bad_request", "push_id 必填")

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            ensure_teacher_push_table(cur)
            cur.execute(
                """
                UPDATE teacher_push
                SET read_at = NOW()
                WHERE id=%s AND student_id=%s
                """,
                (int(push_id), student_id),
            )

        conn.commit()
        return jsonify({"ok": True})
    except Exception as e:
        conn.rollback()
        return json_error(500, "db_error", "标记已读失败", e)
    finally:
        conn.close()
