import json


def ensure_agent_decision_table(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_decision_log(
          id INT AUTO_INCREMENT PRIMARY KEY,
          student_id INT NOT NULL,
          diagnosis_id INT NULL DEFAULT NULL,
          action_id INT NOT NULL,
          action_text VARCHAR(50) NOT NULL DEFAULT '',
          reward DOUBLE NOT NULL DEFAULT 0,
          confidence DOUBLE NOT NULL DEFAULT 0,
          decision_mode VARCHAR(20) NOT NULL DEFAULT 'exploit',
          decision_reason TEXT,
          prev_state_json LONGTEXT,
          next_state_json LONGTEXT,
          q_before_json LONGTEXT,
          q_after_json LONGTEXT,
          diagnosis_json LONGTEXT,
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          INDEX idx_student_time(student_id, created_at),
          INDEX idx_diag(diagnosis_id)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )



def log_agent_decision(cur, student_id: int, payload: dict):
    ensure_agent_decision_table(cur)
    cur.execute(
        """
        INSERT INTO agent_decision_log(
          student_id, diagnosis_id, action_id, action_text, reward, confidence,
          decision_mode, decision_reason, prev_state_json, next_state_json,
          q_before_json, q_after_json, diagnosis_json
        ) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """,
        (
            int(student_id),
            payload.get("diagnosis_id"),
            int(payload.get("action") or 0),
            str(payload.get("action_text") or ""),
            float(payload.get("reward") or 0.0),
            float(payload.get("agent_confidence") or 0.0),
            str(payload.get("decision_mode") or "exploit"),
            str(payload.get("decision_reason") or ""),
            json.dumps(payload.get("prev_state") or {}, ensure_ascii=False),
            json.dumps(payload.get("next_state") or {}, ensure_ascii=False),
            json.dumps(payload.get("q_before") or [], ensure_ascii=False),
            json.dumps(payload.get("q_after") or [], ensure_ascii=False),
            json.dumps(payload.get("diagnosis") or {}, ensure_ascii=False),
        ),
    )
