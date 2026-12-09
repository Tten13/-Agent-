import pymysql
from datetime import datetime

from common.analysis_rules import LEVEL_RULES, generate_conclusion
from spark.weak_point_analysis import analyze_student_to_calc

from config import database_config

DB_CONFIG = database_config()

SUGGESTION_RULES = {
    "极限": "建议复习函数极限的基本定义，并完成基础例题训练。",
    "导数": "建议针对导数计算规则进行专项练习，巩固基本求导方法。",
    "积分": "建议回顾不定积分与定积分的基本公式，并结合例题理解。",
    "概率": "建议复习概率基本公式，并通过简单题目加强理解。"
}

def get_conn():
    return pymysql.connect(**DB_CONFIG)

def get_level(score: float) -> str:
    score = float(score)
    for rule in LEVEL_RULES:
        if rule["min"] <= score < rule["max"]:
            return rule["name"]
    return "未知"

class StudentDiagnosisAgent:
    """
    让 Agent 成为核心：
    - refresh(): 强制触发 Spark 计算（写 weak_point_calc）
    - analyze(): 从 weak_point_calc 读取最新一批 -> 生成结论/建议 -> 落库 diagnosis/weak_point/diagnosis_history
    """

    def refresh(self, student_id: int) -> None:
        # 强制 Spark 先跑
        analyze_student_to_calc(int(student_id))

    def _ensure_tables(self, cur):
        cur.execute("""
        CREATE TABLE IF NOT EXISTS diagnosis_history (
          id INT AUTO_INCREMENT PRIMARY KEY,
          student_id INT NOT NULL,
          diagnosis_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          conclusion TEXT
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)

        # diagnosis / weak_point 你已有，这里只做最小兼容（若不存在则创建）
        cur.execute("""
        CREATE TABLE IF NOT EXISTS diagnosis(
          id INT AUTO_INCREMENT PRIMARY KEY,
          student_id INT NOT NULL,
          source VARCHAR(50) DEFAULT 'agent',
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)
        cur.execute("""
        CREATE TABLE IF NOT EXISTS weak_point(
          id INT AUTO_INCREMENT PRIMARY KEY,
          student_id INT NOT NULL,
          knowledge_point VARCHAR(100) NOT NULL,
          total_score DOUBLE NOT NULL DEFAULT 0,
          diagnosis_id INT DEFAULT NULL,
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          INDEX idx_diag(diagnosis_id),
          INDEX idx_student(student_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """)

    def _get_last_history(self, cur, student_id: int):
        cur.execute("""
            SELECT diagnosis_time, conclusion
            FROM diagnosis_history
            WHERE student_id=%s
            ORDER BY diagnosis_time DESC
            LIMIT 1
        """, (int(student_id),))
        return cur.fetchone()

    def _save_history(self, cur, student_id: int, conclusion: str):
        cur.execute("""
            INSERT INTO diagnosis_history(student_id, diagnosis_time, conclusion)
            VALUES(%s, %s, %s)
        """, (int(student_id), datetime.now(), conclusion))

    def _read_latest_calc(self, cur, student_id: int):
        # 取该学生最新一批 Spark 计算结果（按 computed_at 最大值）
        cur.execute("""
            SELECT MAX(computed_at) AS t
            FROM weak_point_calc
            WHERE student_id=%s
        """, (int(student_id),))
        row = cur.fetchone() or {}
        t = row.get("t")
        if not t:
            return None, []

        cur.execute("""
            SELECT knowledge_point, mi, ci, ri, di, si, computed_at
            FROM weak_point_calc
            WHERE student_id=%s AND computed_at=%s
            ORDER BY si ASC
        """, (int(student_id), t))
        return t, (cur.fetchall() or [])

    def _save_diagnosis(self, cur, student_id: int, weak_points: list):
        cur.execute(
            "INSERT INTO diagnosis(student_id, source) VALUES(%s,'agent')",
            (int(student_id),)
        )
        diag_id = cur.lastrowid

        # 去重：同一次诊断中，同一个知识点只保留一条
        unique_points = {}
        for wp in weak_points:
            kp = wp["knowledge_point"]
            score = float(wp["total_score"])

            if kp not in unique_points:
                unique_points[kp] = wp
            else:
                # 如果重复，保留分数更低的那条，因为越低越薄弱
                old_score = float(unique_points[kp]["total_score"])
                if score < old_score:
                    unique_points[kp] = wp

        for wp in unique_points.values():
            cur.execute("""
                INSERT INTO weak_point(student_id, knowledge_point, total_score, diagnosis_id)
                VALUES(%s,%s,%s,%s)
            """, (
                int(student_id),
                wp["knowledge_point"],
                float(wp["total_score"]),
                int(diag_id)
            ))

        return diag_id

    def _generate_suggestions(self, records):
        suggestions = []
        for r in records:
            if r["level"] == "薄弱":
                kp = r["knowledge_point"]
                advice = SUGGESTION_RULES.get(kp, "建议针对该知识点进行针对性复习与基础训练。")
                suggestions.append({"knowledge_point": kp, "advice": advice})
        return suggestions

    def analyze(self, student_id: int, auto_refresh: bool = True):
        print("===== Agent Diagnosis Start =====")
        print("Student:", student_id)
        student_id = int(student_id)

        conn = get_conn()
        try:
            with conn.cursor() as cur:
                self._ensure_tables(cur)

                last_history = self._get_last_history(cur, student_id)

            conn.commit()

            # 核心：先 Spark 刷新
            if auto_refresh:
                self.refresh(student_id)

            # 再读 Spark 最新计算结果
            with conn.cursor() as cur:
                t, rows = self._read_latest_calc(cur, student_id)

                if not rows:
                    # 说明 Spark 没算出任何 KP（多半是没作答记录）
                    return {
                        "student_id": int(student_id),
                        "data": [],
                        "conclusion": "暂无作答记录，无法生成诊断。请先完成一定数量练习题。",
                        "suggestions": [],
                        "history_comparison": None,
                        "diagnosis_id": None,
                        "computed_at": None
                    }

                # 把 Si 映射到 total_score（你系统里 total_score 越低越薄弱）
                records = []
                for r in rows:
                    ts = float(r.get("si", 0.0))
                    rec = {
                        "knowledge_point": r["knowledge_point"],
                        "total_score": ts,
                        "mi": float(r.get("mi") or 0),
                        "ci": float(r.get("ci") or 0),
                        "ri": float(r.get("ri") or 0),
                        "di": float(r.get("di") or 0),
                        "computed_at": str(r.get("computed_at") or "")
                    }
                    rec["level"] = get_level(ts)
                    records.append(rec)

                print("Weak Points Generated:")
                for r in records:
                    print("  ", r["knowledge_point"], "score=", r["total_score"])
                conclusion = generate_conclusion(records)
                suggestions = self._generate_suggestions(records)

                # 落库：diagnosis + weak_point（绑定 diagnosis_id）
                diag_id = self._save_diagnosis(cur, student_id, records)

                # 历史记录
                self._save_history(cur, student_id, conclusion)

            conn.commit()

            comparison = None
            if last_history:
                comparison = {
                    "last_time": last_history["diagnosis_time"].strftime("%Y-%m-%d %H:%M"),
                    "last_conclusion": last_history["conclusion"]
                }
            print("===== Agent Diagnosis End =====")

            return {
                "student_id": int(student_id),
                "data": records,
                "conclusion": conclusion,
                "suggestions": suggestions,
                "history_comparison": comparison,
                "diagnosis_id": int(diag_id),
                "computed_at": str(t) if t else None
            }
        finally:
            conn.close()
