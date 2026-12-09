from __future__ import annotations

import json
import math
from typing import Dict, Any, Optional, Tuple

# -------------------------
# Tables
# -------------------------
def ensure_weak_weight_tables(cur) -> None:
    """
    agent_weak_weight_config: 当前生效的一组权重（1 行 active=1）
    agent_weak_weight_history: 每次权重更新的记录（用于论文/答辩“可追溯”）
    teacher_push_meta: teacher_push 的元信息（保存当时的特征向量/证据，便于根据反馈更新权重）
    teacher_push_feedback: 学生对推送的反馈（有无用/太难/不相关等）
    """
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_weak_weight_config(
          id INT AUTO_INCREMENT PRIMARY KEY,
          active TINYINT(1) NOT NULL DEFAULT 1,
          w_wrong_rate DOUBLE NOT NULL DEFAULT 0.45,
          w_recency DOUBLE NOT NULL DEFAULT 0.25,
          w_streak DOUBLE NOT NULL DEFAULT 0.20,
          w_impact DOUBLE NOT NULL DEFAULT 0.10,
          lr DOUBLE NOT NULL DEFAULT 0.05,
          updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_weak_weight_history(
          id INT AUTO_INCREMENT PRIMARY KEY,
          config_id INT NOT NULL,
          reward INT NOT NULL,
          features_json TEXT NOT NULL,
          old_weights_json TEXT NOT NULL,
          new_weights_json TEXT NOT NULL,
          reason VARCHAR(200) NOT NULL DEFAULT '',
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          INDEX idx_created(created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS teacher_push_meta(
          push_id INT PRIMARY KEY,
          student_id INT NOT NULL,
          knowledge_point VARCHAR(100) NOT NULL DEFAULT '',
          source_event_id INT NULL DEFAULT NULL,
          rule_code VARCHAR(50) NOT NULL DEFAULT '',
          evidence_json TEXT NOT NULL,
          features_json TEXT NOT NULL,
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          INDEX idx_student_kp(student_id, knowledge_point)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS teacher_push_feedback(
          id INT AUTO_INCREMENT PRIMARY KEY,
          push_id INT NOT NULL,
          student_id INT NOT NULL,
          rating INT NOT NULL,
          comment VARCHAR(200) NOT NULL DEFAULT '',
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          UNIQUE KEY uniq_push_student(push_id, student_id),
          INDEX idx_student_time(student_id, created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )

def _ensure_default_config(cur) -> int:
    cur.execute("SELECT id FROM agent_weak_weight_config WHERE active=1 ORDER BY id DESC LIMIT 1")
    row = cur.fetchone()
    if row:
        return int(row["id"])
    cur.execute(
        """
        INSERT INTO agent_weak_weight_config(active, w_wrong_rate, w_recency, w_streak, w_impact, lr)
        VALUES(1, 0.45, 0.25, 0.20, 0.10, 0.05)
        """
    )
    return int(cur.lastrowid)

def get_active_weights(cur) -> Dict[str, float]:
    ensure_weak_weight_tables(cur)
    cfg_id = _ensure_default_config(cur)
    cur.execute("SELECT * FROM agent_weak_weight_config WHERE id=%s LIMIT 1", (cfg_id,))
    cfg = cur.fetchone() or {}
    # 兼容：保持返回 dict（供 student_api / learner 使用），并额外带上 updated_at 方便后台展示。
    return {
        "config_id": float(cfg_id),
        "w_wrong_rate": float(cfg.get("w_wrong_rate") or 0.0),
        "w_recency": float(cfg.get("w_recency") or 0.0),
        "w_streak": float(cfg.get("w_streak") or 0.0),
        "w_impact": float(cfg.get("w_impact") or 0.0),
        "lr": float(cfg.get("lr") or 0.05),
        "updated_at": str(cfg.get("updated_at") or ""),
    }

def _normalize_weights(w: Dict[str, float]) -> Dict[str, float]:
    # clamp to [0, 1], then normalize sum to 1 (avoid negative / exploding)
    keys = ["w_wrong_rate", "w_recency", "w_streak", "w_impact"]
    vals = [max(0.0, min(1.0, float(w.get(k) or 0.0))) for k in keys]
    s = sum(vals)
    if s <= 1e-9:
        # fallback
        vals = [0.45, 0.25, 0.20, 0.10]
        s = sum(vals)
    vals = [v / s for v in vals]
    for k, v in zip(keys, vals):
        w[k] = float(v)
    return w

def compute_kp_features(cur, student_id: int, knowledge_point: str) -> Dict[str, float]:
    """
    计算用于薄弱点评分的 4 个特征（都归一化到 0~1）：
      - wrong_rate: 总错误率
      - recency: 最近7天错误率（越近越大）
      - streak: 最近10次最大连续错的比例（max_streak/10）
      - impact: 知识点重要性（可配置表，缺省 0.5）
    """
    kp = (knowledge_point or "").strip()
    if not kp:
        return {"wrong_rate": 0.0, "recency": 0.0, "streak": 0.0, "impact": 0.5}

    # 总体
    cur.execute(
        """
        SELECT COUNT(*) AS total,
               SUM(CASE WHEN is_correct=0 THEN 1 ELSE 0 END) AS wrong
        FROM attempt
        WHERE student_id=%s AND knowledge_point=%s
        """,
        (int(student_id), kp),
    )
    row = cur.fetchone() or {}
    total = int(row.get("total") or 0)
    wrong = int(row.get("wrong") or 0)
    wrong_rate = (wrong / total) if total > 0 else 0.0

    # 最近7天
    cur.execute(
        """
        SELECT COUNT(*) AS total,
               SUM(CASE WHEN is_correct=0 THEN 1 ELSE 0 END) AS wrong
        FROM attempt
        WHERE student_id=%s AND knowledge_point=%s
          AND created_at >= (NOW() - INTERVAL 7 DAY)
        """,
        (int(student_id), kp),
    )
    r7 = cur.fetchone() or {}
    t7 = int(r7.get("total") or 0)
    w7 = int(r7.get("wrong") or 0)
    recency = (w7 / t7) if t7 > 0 else 0.0

    # streak：取最近10条，算最大连续错
    cur.execute(
        """
        SELECT is_correct
        FROM attempt
        WHERE student_id=%s AND knowledge_point=%s
        ORDER BY created_at DESC
        LIMIT 10
        """,
        (int(student_id), kp),
    )
    seq = cur.fetchall() or []
    max_streak = 0
    cur_streak = 0
    for r in seq:
        ok = int(r.get("is_correct") or 0)
        if ok == 0:
            cur_streak += 1
            max_streak = max(max_streak, cur_streak)
        else:
            cur_streak = 0
    streak = max_streak / 10.0

    # impact：可选表 kp_importance(knowledge_point, importance 0~1)
    impact = 0.5
    try:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS kp_importance(
              knowledge_point VARCHAR(100) PRIMARY KEY,
              importance DOUBLE NOT NULL DEFAULT 0.5
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """
        )
        cur.execute("SELECT importance FROM kp_importance WHERE knowledge_point=%s LIMIT 1", (kp,))
        imp = cur.fetchone()
        if imp and imp.get("importance") is not None:
            impact = float(imp["importance"])
    except Exception:
        impact = 0.5

    # clamp
    def c(x): return max(0.0, min(1.0, float(x)))
    return {"wrong_rate": c(wrong_rate), "recency": c(recency), "streak": c(streak), "impact": c(impact)}

def compute_weak_score(weights: Dict[str, float], features: Dict[str, float]) -> float:
    return (
        float(weights.get("w_wrong_rate") or 0.0) * float(features.get("wrong_rate") or 0.0)
        + float(weights.get("w_recency") or 0.0) * float(features.get("recency") or 0.0)
        + float(weights.get("w_streak") or 0.0) * float(features.get("streak") or 0.0)
        + float(weights.get("w_impact") or 0.0) * float(features.get("impact") or 0.0)
    )

def update_weights_from_feedback(
    cur,
    reward: int,
    features: Dict[str, float],
    reason: str = "",
) -> Dict[str, float]:
    """
    用最小“在线学习”实现权重迭代：
      w <- w + lr * reward * (features - 0.5)
    解释：
      - reward = +1：学生觉得推送有用 → 强化当时触发的特征方向
      - reward = -1：学生觉得无用 → 削弱当时触发的特征方向
      - (features - 0.5)：把特征中心化，避免所有特征都把权重往上推
    """
    w = get_active_weights(cur)
    cfg_id = int(w["config_id"])
    lr = float(w.get("lr") or 0.05)
    old = {k: float(w[k]) for k in ["w_wrong_rate", "w_recency", "w_streak", "w_impact"]}

    r = 1 if int(reward) > 0 else -1
    # center features
    f = {
        "w_wrong_rate": float(features.get("wrong_rate") or 0.0) - 0.5,
        "w_recency": float(features.get("recency") or 0.0) - 0.5,
        "w_streak": float(features.get("streak") or 0.0) - 0.5,
        "w_impact": float(features.get("impact") or 0.0) - 0.5,
    }

    new_w = {
        "w_wrong_rate": old["w_wrong_rate"] + lr * r * f["w_wrong_rate"],
        "w_recency": old["w_recency"] + lr * r * f["w_recency"],
        "w_streak": old["w_streak"] + lr * r * f["w_streak"],
        "w_impact": old["w_impact"] + lr * r * f["w_impact"],
    }
    new_w = _normalize_weights(new_w)

    # persist config update
    cur.execute(
        """
        UPDATE agent_weak_weight_config
        SET w_wrong_rate=%s, w_recency=%s, w_streak=%s, w_impact=%s
        WHERE id=%s
        """,
        (new_w["w_wrong_rate"], new_w["w_recency"], new_w["w_streak"], new_w["w_impact"], cfg_id),
    )

    # history log
    cur.execute(
        """
        INSERT INTO agent_weak_weight_history(config_id, reward, features_json, old_weights_json, new_weights_json, reason)
        VALUES(%s,%s,%s,%s,%s,%s)
        """,
        (
            cfg_id,
            int(r),
            json.dumps(features, ensure_ascii=False),
            json.dumps(old, ensure_ascii=False),
            json.dumps(new_w, ensure_ascii=False),
            (reason or "")[:200],
        ),
    )

    return new_w
