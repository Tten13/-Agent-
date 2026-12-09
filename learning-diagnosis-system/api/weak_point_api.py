from flask import Blueprint, request, jsonify, session
from agent.student_diagnosis_agent import StudentDiagnosisAgent

weak_point_bp = Blueprint("weak_point", __name__)

agent = StudentDiagnosisAgent()

def is_admin():
    u = session.get("user") or {}
    return u.get("role") == "admin"

def is_teacher():
    u = session.get("user") or {}
    return u.get("role") == "teacher"

def is_student():
    u = session.get("user") or {}
    return u.get("role") == "student"

@weak_point_bp.route("/api/weak-points", methods=["GET"])
def get_weak_points():
    student_id = request.args.get("student_id")
    if not student_id:
        return jsonify({"error": "bad_request", "message": "student_id is required"}), 400
    # 管理员/教师可以查任意学生；学生只能查自己
    if is_student():
        sid = int(session["user"]["ref_id"])
        if int(student_id) != sid:
            return jsonify({"error": "forbidden", "message": "学生只能查看自己的诊断"}), 403

    result = agent.analyze(int(student_id), auto_refresh=True)
    return jsonify(result)

@weak_point_bp.route("/api/weak-points/refresh", methods=["POST"])
def refresh_weak_points():
    """
    body: { student_id?: int }
    - 学生：不传 student_id，默认刷新自己
    - 教师/管理员：可传 student_id
    """
    data = request.get_json(silent=True) or {}
    if is_student():
        student_id = int(session["user"]["ref_id"])
    else:
        student_id = data.get("student_id")
        if student_id is None:
            return jsonify({"error": "bad_request", "message": "student_id required for teacher/admin"}), 400
        student_id = int(student_id)

    # 只刷新并返回新的诊断（依旧走 analyze：Spark->Agent->落库）
    result = agent.analyze(int(student_id), auto_refresh=True)
    return jsonify(result)
