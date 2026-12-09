from flask import Blueprint, jsonify, session
from agent.student_diagnosis_agent import StudentDiagnosisAgent

# Agent接入
from integration_example import run_agent_step

diagnosis_bp = Blueprint("diagnosis", __name__, url_prefix="/api/diagnosis")


def require_student():
    user = session.get("user")
    if not user:
        return None
    if user.get("role") != "student":
        return None

    ref_id = user.get("ref_id")
    if ref_id is None:
        return None

    return int(ref_id)


@diagnosis_bp.route("/regenerate", methods=["POST"])
def regenerate():
    print(">>> NEW diagnosis_api.py loaded")
    student_id = require_student()
    if not student_id:
        return jsonify({"ok": False, "msg": "unauthorized"}), 401

    try:
        diagnosis_agent = StudentDiagnosisAgent()

        result = run_agent_step(
            student_id=student_id,
            db=None,
            diagnosis_agent=diagnosis_agent
        )

        return jsonify({
            "ok": True,
            "msg": "diagnosis regenerated",
            "result": result,
        })
    except Exception as e:
        return jsonify({
            "ok": False,
            "error": str(e),
        }), 500
