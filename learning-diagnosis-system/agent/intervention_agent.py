from __future__ import annotations

import json
from typing import Optional, Dict, Any


def ensure_agent_event_table(cur) -> None:
    """创建 agent_event 表（若不存在）。"""
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_event(
          id INT AUTO_INCREMENT PRIMARY KEY,
          student_id INT NOT NULL,
          knowledge_point VARCHAR(100) NOT NULL DEFAULT '',
          rule_code VARCHAR(50) NOT NULL DEFAULT '',
          evidence_json TEXT NOT NULL,
          suggestion TEXT NOT NULL,
          status VARCHAR(20) NOT NULL DEFAULT 'pending',
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          handled_at TIMESTAMP NULL DEFAULT NULL,
          handled_by INT NULL DEFAULT NULL,
          action VARCHAR(50) NULL DEFAULT NULL,
          INDEX idx_student_status(student_id, status),
          INDEX idx_created(created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )


def _already_pending_recent(cur, student_id: int, knowledge_point: str, hours: int = 24) -> bool:
    cur.execute(
        """
        SELECT 1
        FROM agent_event
        WHERE student_id=%s
          AND knowledge_point=%s
          AND status='pending'
          AND created_at >= (NOW() - INTERVAL %s HOUR)
        LIMIT 1
        """,
        (int(student_id), knowledge_point, int(hours)),
    )
    return cur.fetchone() is not None


def _fetch_recent_attempts(cur, student_id: int, knowledge_point: str, limit_n: int = 5):
    """依赖 attempt 表结构：student_id, knowledge_point, selected, is_correct, created_at"""
    cur.execute(
        """
        SELECT is_correct, selected, created_at
        FROM attempt
        WHERE student_id=%s AND knowledge_point=%s
        ORDER BY created_at DESC
        LIMIT %s
        """,
        (int(student_id), knowledge_point, int(limit_n)),
    )
    return cur.fetchall() or []


def _default_suggestion(knowledge_point: str, wrong_cnt: int, total: int) -> str:
    return (
        f"【干预建议】Agent 检测到你在【{knowledge_point}】最近 {total} 次练习中错误 {wrong_cnt} 次。\n"
        "建议：先回顾该知识点的核心定义与典型题型，再做 10~20 道基础题巩固。"
    )


def maybe_trigger_intervention_event(
    cur,
    student_id: int,
    knowledge_point: str,
    is_correct: int,
    rule_params: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """在一次作答写入后调用，满足规则则触发一条待审核干预事件。"""
    knowledge_point = (knowledge_point or "").strip()
    if not knowledge_point:
        return None

    ensure_agent_event_table(cur)

    if int(is_correct) == 1:
        return None

    params = rule_params or {}
    recent_n = int(params.get("recent_n", 5))
    min_wrong = int(params.get("min_wrong", 3))
    dedup_hours = int(params.get("dedup_hours", 24))

    if _already_pending_recent(cur, int(student_id), knowledge_point, hours=dedup_hours):
        return None

    rows = _fetch_recent_attempts(cur, int(student_id), knowledge_point, limit_n=recent_n)
    if not rows:
        return None

    total = len(rows)
    wrong_cnt = sum(1 for r in rows if int(r.get("is_correct") or 0) == 0)

    if total < recent_n:
        # 样本不足时不触发（更好讲：至少观察 recent_n 次）
        return None

    if wrong_cnt < min_wrong:
        return None

    evidence = {
        "recent_n": recent_n,
        "min_wrong": min_wrong,
        "total": total,
        "wrong": wrong_cnt,
        "samples": [
            {
                "is_correct": int(r.get("is_correct") or 0),
                "selected": (r.get("selected") or ""),
                "created_at": str(r.get("created_at") or ""),
            }
            for r in rows
        ],
    }

    suggestion = _default_suggestion(knowledge_point, wrong_cnt, total)

    cur.execute(
        """
        INSERT INTO agent_event(student_id, knowledge_point, rule_code, evidence_json, suggestion, status)
        VALUES(%s,%s,%s,%s,%s,'pending')
        """,
        (
            int(student_id),
            knowledge_point,
            "WRONG_CNT_IN_RECENT",
            json.dumps(evidence, ensure_ascii=False),
            suggestion,
        ),
    )
    event_id = cur.lastrowid

    return {
        "id": int(event_id),
        "student_id": int(student_id),
        "knowledge_point": knowledge_point,
        "rule_code": "WRONG_CNT_IN_RECENT",
        "evidence": evidence,
        "suggestion": suggestion,
        "status": "pending",
    }
