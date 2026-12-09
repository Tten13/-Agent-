from flask import Blueprint, session, jsonify, request
import pymysql
from datetime import date, timedelta
from typing import Optional, List, Dict

learning_bp = Blueprint("learning", __name__, url_prefix="/api/learning")

from config import database_config

DB_CONFIG = database_config()

def get_conn():
    return pymysql.connect(**DB_CONFIG)

def require_student():
    u = session.get("user") or {}
    return u.get("role") == "student"

def student_id_from_session() -> Optional[int]:
    u = session.get("user") or {}
    for k in ["ref_id", "student_id", "id"]:
        if u.get(k) is not None:
            try:
                return int(u.get(k))
            except Exception:
                return None
    return None

def table_exists(cursor, table_name: str) -> bool:
    cursor.execute(
        """
        SELECT COUNT(1) AS cnt
        FROM information_schema.tables
        WHERE table_schema = DATABASE()
          AND table_name = %s
        """,
        (table_name,),
    )
    return int((cursor.fetchone() or {}).get("cnt", 0)) > 0

def ensure_tables(cursor):
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS study_plan(
          id INT AUTO_INCREMENT PRIMARY KEY,
          student_id INT NOT NULL,
          title VARCHAR(100) NOT NULL,
          start_date DATE NOT NULL,
          end_date DATE NOT NULL,
          status VARCHAR(20) NOT NULL DEFAULT 'active',
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS study_plan_item(
          id INT AUTO_INCREMENT PRIMARY KEY,
          plan_id INT NOT NULL,
          knowledge_point VARCHAR(100) NOT NULL,
          target_questions INT NOT NULL DEFAULT 20,
          done_questions INT NOT NULL DEFAULT 0,
          target_accuracy DECIMAL(5,2) NOT NULL DEFAULT 0.80,
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          UNIQUE KEY uq_plan_kp(plan_id, knowledge_point)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS kp_push(
          id INT AUTO_INCREMENT PRIMARY KEY,
          student_id INT NOT NULL,
          knowledge_point VARCHAR(100) NOT NULL,
          message VARCHAR(255) DEFAULT '',
          source_role VARCHAR(20) NOT NULL DEFAULT 'system',
          source_id INT DEFAULT NULL,
          is_done TINYINT(1) NOT NULL DEFAULT 0,
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          INDEX idx_student_done_time(student_id, is_done, created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )

def get_current_plan(cursor, sid: int) -> Optional[Dict]:
    cursor.execute(
        """
        SELECT id, title, start_date, end_date, status, created_at
        FROM study_plan
        WHERE student_id=%s AND status='active'
        ORDER BY created_at DESC
        LIMIT 1
        """,
        (sid,),
    )
    plan = cursor.fetchone()
    if not plan:
        return None

    cursor.execute(
        """
        SELECT id, knowledge_point, target_questions, done_questions, target_accuracy
        FROM study_plan_item
        WHERE plan_id=%s
        ORDER BY (done_questions*1.0/NULLIF(target_questions,0)) ASC, id ASC
        """,
        (int(plan["id"]),),
    )
    plan["items"] = cursor.fetchall() or []
    return plan

def deactivate_old(cursor, sid: int):
    cursor.execute("UPDATE study_plan SET status='archived' WHERE student_id=%s AND status='active'", (sid,))

def pick_weak_points(cursor, sid: int, limit: int = 5) -> List[str]:
    # 优先 weak_point（你项目里已有）
    if table_exists(cursor, "weak_point"):
        try:
            cursor.execute(
                """
                SELECT knowledge_point, MIN(total_score) AS s
                FROM weak_point
                WHERE student_id=%s
                GROUP BY knowledge_point
                ORDER BY s ASC
                LIMIT %s
                """,
                (sid, limit),
            )
            rows = cursor.fetchall() or []
            kps = [str(r["knowledge_point"]).strip() for r in rows if r.get("knowledge_point")]
            if kps:
                return kps
        except Exception:
            pass

    # fallback：从题库取
    if table_exists(cursor, "question"):
        cursor.execute(
            """
            SELECT knowledge_point, COUNT(1) AS cnt
            FROM question
            GROUP BY knowledge_point
            ORDER BY cnt DESC
            LIMIT %s
            """,
            (limit,),
        )
        rows = cursor.fetchall() or []
        return [str(r["knowledge_point"]).strip() for r in rows if r.get("knowledge_point")]

    return []

@learning_bp.route("/plan/current", methods=["GET"])
def plan_current():
    if not require_student():
        return jsonify({"error": "unauthorized"}), 401
    sid = student_id_from_session()
    if not sid:
        return jsonify({"error":"unauthorized", "message":"session 缺少学生ID(ref_id)"}), 401

    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            ensure_tables(cursor)
            plan = get_current_plan(cursor, sid)
        conn.commit()
        return jsonify({"plan": plan})
    except Exception as e:
        conn.rollback()
        return jsonify({"error":"db_error", "detail": str(e)}), 500
    finally:
        conn.close()

@learning_bp.route("/plan/generate", methods=["POST"])
def plan_generate():
    if not require_student():
        return jsonify({"error": "unauthorized"}), 401
    sid = student_id_from_session()
    if not sid:
        return jsonify({"error":"unauthorized", "message":"session 缺少学生ID(ref_id)"}), 401

    data = request.get_json(force=True, silent=True) or {}
    days = int(data.get("days") or 7)
    days = max(3, min(days, 30))
    topk = int(data.get("topk") or 5)
    topk = max(3, min(topk, 12))
    daily_questions = int(data.get("daily_questions") or 20)
    daily_questions = max(5, min(daily_questions, 80))

    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            ensure_tables(cursor)
            kps = pick_weak_points(cursor, sid, topk)
            if not kps:
                return jsonify({"error":"no_data", "message":"无法生成计划：缺少 weak_point 或 question 数据"}), 400

            total_target = days * daily_questions
            per = max(5, total_target // max(1, len(kps)))

            deactivate_old(cursor, sid)

            start = date.today()
            end = start + timedelta(days=days)

            cursor.execute(
                """
                INSERT INTO study_plan(student_id, title, start_date, end_date, status)
                VALUES(%s,%s,%s,%s,'active')
                """,
                (sid, f"{days}天薄弱点提升计划", start, end),
            )
            plan_id = int(cursor.lastrowid)

            for kp in kps:
                cursor.execute(
                    """
                    INSERT INTO study_plan_item(plan_id, knowledge_point, target_questions, done_questions, target_accuracy)
                    VALUES(%s,%s,%s,0,0.80)
                    """,
                    (plan_id, kp, per),
                )

            plan = get_current_plan(cursor, sid)

        conn.commit()
        return jsonify({"ok": True, "plan_id": plan_id, "plan": plan})
    except Exception as e:
        conn.rollback()
        return jsonify({"error":"db_error", "detail": str(e)}), 500
    finally:
        conn.close()

@learning_bp.route("/push/today", methods=["GET"])
def push_today():
    if not require_student():
        return jsonify({"error": "unauthorized"}), 401
    sid = student_id_from_session()
    if not sid:
        return jsonify({"error":"unauthorized", "message":"session 缺少学生ID(ref_id)"}), 401

    conn = get_conn()
    try:
        with conn.cursor() as cursor:
            ensure_tables(cursor)

            cursor.execute(
                """
                SELECT id, knowledge_point, message, source_role, source_id, is_done, created_at
                FROM kp_push
                WHERE student_id=%s AND is_done=0
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (sid,),
            )
            push = cursor.fetchone()

            focus = push["knowledge_point"] if push else None
            if not focus:
                plan = get_current_plan(cursor, sid)
                if plan and plan.get("items"):
                    # 进度最低的那个
                    items = plan["items"]
                    def prog(it):
                        tq = int(it.get("target_questions") or 0)
                        dq = int(it.get("done_questions") or 0)
                        return 1.0 if tq <= 0 else dq / tq
                    items = sorted(items, key=prog)
                    focus = items[0].get("knowledge_point")

        conn.commit()
        return jsonify({"push": push, "focus_knowledge_point": focus})
    except Exception as e:
        conn.rollback()
        return jsonify({"error":"db_error", "detail": str(e)}), 500
    finally:
        conn.close()
