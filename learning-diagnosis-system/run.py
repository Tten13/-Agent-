from flask import Flask, render_template, jsonify, redirect
import os

from config import required_env, encryption_key

SESSION_SECRET = required_env("SECRET_KEY")
if len(SESSION_SECRET) < 32:
    raise RuntimeError("SECRET_KEY must contain at least 32 characters")
encryption_key()

from api.auth import auth_bp
from api.diagnosis_api import diagnosis_bp
from api.student_api import student_bp
from api.teacher_api import teacher_bp
from api.admin_api import admin_bp

from api.qbank_admin_api import qbank_admin_bp

app = Flask(__name__)
app.secret_key = SESSION_SECRET

# 本地开发同源 cookie 最稳
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.getenv("SESSION_COOKIE_SECURE", "false").lower() == "true"
app.config["SESSION_COOKIE_HTTPONLY"] = True

# -------------------------
# 注册 API 蓝图
# -------------------------
app.register_blueprint(auth_bp)
app.register_blueprint(student_bp)
app.register_blueprint(teacher_bp)
app.register_blueprint(admin_bp)
app.register_blueprint(diagnosis_bp)

if qbank_admin_bp is not None:
    app.register_blueprint(qbank_admin_bp)

# -------------------------
# 自证：确认你当前跑的就是这个入口（排查“又跑错入口”）
# -------------------------
@app.get("/api/whoami")
def api_whoami():
    return jsonify({
        "ok": True,
        "registered_blueprints": sorted(list(app.blueprints.keys())),
        "has_teacher_bp": "teacher" in app.blueprints,
        "has_admin_bp": "admin" in app.blueprints,
        "has_qbank_admin_bp": ("qbank_admin" in app.blueprints) if qbank_admin_bp is not None else False,
    })

@app.get("/api/ping")
def api_ping():
    return jsonify({"ok": True, "app": "run.py active"})


# -------------------------
# 页面路由：首页/登录/学生/教师/管理员
# -------------------------
@app.route("/")
@app.route("/home")
def home_page():
    return render_template("home.html")

@app.route("/login")
def login_page():
    return render_template("login.html")

# 学生端页面
@app.route("/student/diagnosis")
def student_diag_page():
    return render_template("student_diagnosis.html")

@app.route("/student/plan")
def student_plan_page():
    return render_template("student_plan.html")

@app.route("/student/practice")
def student_practice_page():
    return render_template("student_practice.html")


# 教师端页面
@app.route("/teacher")
def teacher_page():
    return render_template("teacher.html")

# 兼容：有人/按钮跳到 /teacher/students
@app.route("/teacher/students")
def teacher_students_page():
    return render_template("teacher.html")

# 教师端学生详情
@app.route("/teacher/student/<int:student_id>")
def teacher_student_detail_page(student_id: int):
    return render_template("teacher_student.html", student_id=student_id)

@app.route("/teacher/risk")
def teacher_risk_page():
    return render_template("teacher_risk.html")

# 兼容：有人误访问 /teacher/ping（真正 API 是 /api/teacher/ping）
@app.route("/teacher/ping")
def teacher_ping_alias():
    return redirect("/api/teacher/ping", code=302)


# -------------------------
# 管理员端页面
# -------------------------
@app.route("/admin")
def admin_page():
    return render_template("admin.html")

@app.route("/admin/students")
def admin_students_page():
    return render_template("admin_students.html")

@app.route("/admin/teachers")
def admin_teachers_page():
    return render_template("admin_teachers.html")

@app.route("/admin/assign")
def admin_assign_page():
    return render_template("admin_assign.html")

@app.route("/admin/qbank")
def admin_qbank_page():
    return render_template("admin_qbank.html")

@app.route("/admin/weekly_report")
def admin_weekly_report_page():
    return render_template("admin_weekly_report.html")

@app.route("/admin/agent_weights")
def admin_agent_weights_page():
    return render_template("admin_agent_weights.html")

@app.route("/admin/privacy")
def admin_privacy_page():
    return render_template("admin_privacy.html")


if __name__ == "__main__":
    print("[BOOT] entry_file =", os.path.abspath(__file__))
    print("[BOOT] cwd        =", os.getcwd())
    print("[BOOT] blueprints =", sorted(list(app.blueprints.keys())))
    app.run(host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "5000")), debug=False)