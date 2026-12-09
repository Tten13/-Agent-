from __future__ import annotations

from collections import deque
from copy import deepcopy
import json
from typing import Any, Dict, List, Optional
from datetime import datetime

from agent.agent import OnlineUtilityAgent
from agent.utils import build_state
from agent.env import (
    Action,
    ACTION_MAP,
    ACTION_REASON_MAP,
    compute_reward,
    get_reward_breakdown,
)


agent_model = OnlineUtilityAgent(state_dim=8, action_dim=5)

REWARD_HISTORY = deque(maxlen=30)
PENDING_OUTCOMES: Dict[int, Dict[str, Any]] = {}
LEARNING_LOGS: deque = deque(maxlen=50)



def _safe_exec(cur, sql: str):
    try:
        cur.execute(sql)
    except Exception:
        pass


def ensure_agent_analytics_tables(db):
    cur = db.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_event(
          id INT AUTO_INCREMENT PRIMARY KEY,
          decision_id VARCHAR(80) NULL,
          student_id INT NOT NULL,
          action_id INT NULL,
          action_text VARCHAR(80) NULL,
          mode VARCHAR(20) NOT NULL DEFAULT 'exploit',
          confidence DECIMAL(10,6) NULL DEFAULT NULL,
          decision_margin DECIMAL(10,6) NULL DEFAULT NULL,
          epsilon DECIMAL(10,6) NULL DEFAULT NULL,
          reward DECIMAL(10,6) NULL DEFAULT NULL,
          status VARCHAR(20) NOT NULL DEFAULT 'pending',
          prev_state_json LONGTEXT NULL,
          new_state_json LONGTEXT NULL,
          scores_before_json LONGTEXT NULL,
          scores_after_json LONGTEXT NULL,
          reward_breakdown_json LONGTEXT NULL,
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          settled_at DATETIME NULL DEFAULT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )
    for sql in [
        "ALTER TABLE agent_event ADD COLUMN decision_id VARCHAR(80) NULL",
        "ALTER TABLE agent_event ADD COLUMN action_id INT NULL",
        "ALTER TABLE agent_event ADD COLUMN action_text VARCHAR(80) NULL",
        "ALTER TABLE agent_event ADD COLUMN mode VARCHAR(20) NOT NULL DEFAULT 'exploit'",
        "ALTER TABLE agent_event ADD COLUMN confidence DECIMAL(10,6) NULL DEFAULT NULL",
        "ALTER TABLE agent_event ADD COLUMN decision_margin DECIMAL(10,6) NULL DEFAULT NULL",
        "ALTER TABLE agent_event ADD COLUMN epsilon DECIMAL(10,6) NULL DEFAULT NULL",
        "ALTER TABLE agent_event ADD COLUMN reward DECIMAL(10,6) NULL DEFAULT NULL",
        "ALTER TABLE agent_event ADD COLUMN status VARCHAR(20) NOT NULL DEFAULT 'pending'",
        "ALTER TABLE agent_event ADD COLUMN prev_state_json LONGTEXT NULL",
        "ALTER TABLE agent_event ADD COLUMN new_state_json LONGTEXT NULL",
        "ALTER TABLE agent_event ADD COLUMN scores_before_json LONGTEXT NULL",
        "ALTER TABLE agent_event ADD COLUMN scores_after_json LONGTEXT NULL",
        "ALTER TABLE agent_event ADD COLUMN reward_breakdown_json LONGTEXT NULL",
        "ALTER TABLE agent_event ADD COLUMN settled_at DATETIME NULL DEFAULT NULL",
    ]:
        _safe_exec(cur, sql)

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_learning_update(
          id INT AUTO_INCREMENT PRIMARY KEY,
          decision_id VARCHAR(80) NULL,
          student_id INT NOT NULL,
          action_id INT NULL,
          action_text VARCHAR(80) NULL,
          reward DECIMAL(10,6) NOT NULL DEFAULT 0,
          error_value DECIMAL(10,6) NOT NULL DEFAULT 0,
          prediction_before DECIMAL(10,6) NOT NULL DEFAULT 0,
          avg_reward DECIMAL(10,6) NOT NULL DEFAULT 0,
          update_count INT NOT NULL DEFAULT 0,
          weights_before_json LONGTEXT NULL,
          weights_after_json LONGTEXT NULL,
          reward_breakdown_json LONGTEXT NULL,
          new_state_json LONGTEXT NULL,
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )
    for sql in [
        "ALTER TABLE agent_learning_update ADD COLUMN decision_id VARCHAR(80) NULL",
        "ALTER TABLE agent_learning_update ADD COLUMN action_id INT NULL",
        "ALTER TABLE agent_learning_update ADD COLUMN action_text VARCHAR(80) NULL",
        "ALTER TABLE agent_learning_update ADD COLUMN reward DECIMAL(10,6) NOT NULL DEFAULT 0",
        "ALTER TABLE agent_learning_update ADD COLUMN error_value DECIMAL(10,6) NOT NULL DEFAULT 0",
        "ALTER TABLE agent_learning_update ADD COLUMN prediction_before DECIMAL(10,6) NOT NULL DEFAULT 0",
        "ALTER TABLE agent_learning_update ADD COLUMN avg_reward DECIMAL(10,6) NOT NULL DEFAULT 0",
        "ALTER TABLE agent_learning_update ADD COLUMN update_count INT NOT NULL DEFAULT 0",
        "ALTER TABLE agent_learning_update ADD COLUMN weights_before_json LONGTEXT NULL",
        "ALTER TABLE agent_learning_update ADD COLUMN weights_after_json LONGTEXT NULL",
        "ALTER TABLE agent_learning_update ADD COLUMN reward_breakdown_json LONGTEXT NULL",
        "ALTER TABLE agent_learning_update ADD COLUMN new_state_json LONGTEXT NULL",
    ]:
        _safe_exec(cur, sql)


def persist_agent_event(db, payload):
    ensure_agent_analytics_tables(db)
    cur = db.cursor()
    cur.execute(
        '''
        INSERT INTO agent_event(
          decision_id, student_id, action_id, action_text, mode, confidence,
          decision_margin, epsilon, reward, status,
          prev_state_json, new_state_json, scores_before_json, scores_after_json,
          reward_breakdown_json, created_at, settled_at
        ) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW(),%s)
        ON DUPLICATE KEY UPDATE
          action_id=VALUES(action_id),
          action_text=VALUES(action_text),
          mode=VALUES(mode),
          confidence=VALUES(confidence),
          decision_margin=VALUES(decision_margin),
          epsilon=VALUES(epsilon),
          reward=VALUES(reward),
          status=VALUES(status),
          prev_state_json=VALUES(prev_state_json),
          new_state_json=VALUES(new_state_json),
          scores_before_json=VALUES(scores_before_json),
          scores_after_json=VALUES(scores_after_json),
          reward_breakdown_json=VALUES(reward_breakdown_json),
          settled_at=VALUES(settled_at)
        '''
        ,
        (
            str(payload.get("decision_id") or ""),
            int(payload.get("student_id") or 0),
            int(payload.get("action_id") or 0),
            str(payload.get("action_text") or ""),
            str(payload.get("mode") or "exploit"),
            float(payload.get("confidence") or 0.0),
            float(payload.get("decision_margin") or 0.0),
            float(payload.get("epsilon") or 0.0),
            None if payload.get("reward") is None else float(payload.get("reward")),
            str(payload.get("status") or "pending"),
            json.dumps(payload.get("prev_state") or {}, ensure_ascii=False),
            json.dumps(payload.get("new_state") or {}, ensure_ascii=False),
            json.dumps(payload.get("scores_before") or [], ensure_ascii=False),
            json.dumps(payload.get("scores_after") or [], ensure_ascii=False),
            json.dumps(payload.get("reward_breakdown") or {}, ensure_ascii=False),
            payload.get("settled_at"),
        )
    )


def persist_learning_update(db, payload):
    ensure_agent_analytics_tables(db)
    cur = db.cursor()
    cur.execute(
        '''
        INSERT INTO agent_learning_update(
          decision_id, student_id, action_id, action_text, reward, error_value,
          prediction_before, avg_reward, update_count,
          weights_before_json, weights_after_json, reward_breakdown_json, new_state_json
        ) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        '''
        ,
        (
            str(payload.get("decision_id") or ""),
            int(payload.get("student_id") or 0),
            int(payload.get("action") or 0),
            str(payload.get("action_text") or ""),
            float(payload.get("reward") or 0.0),
            float(payload.get("error") or 0.0),
            float(payload.get("prediction_before") or 0.0),
            float(payload.get("avg_reward") or 0.0),
            int(payload.get("update_count") or 0),
            json.dumps(payload.get("weights_before") or [], ensure_ascii=False),
            json.dumps(payload.get("weights_after") or [], ensure_ascii=False),
            json.dumps(payload.get("reward_breakdown") or {}, ensure_ascii=False),
            json.dumps(payload.get("new_state") or {}, ensure_ascii=False),
        )
    )


def get_student_state(student_id, db):
    cursor = db.cursor()
    cursor.execute(
        "SELECT AVG(total_score) AS avg_score FROM weak_point WHERE student_id = %s",
        (student_id,)
    )
    row = cursor.fetchone() or {}
    total_score = float(row.get("avg_score") or 0.5)
    return {
        "total_score": total_score,
        "accuracy": total_score,
        "risk_flag": 1 if total_score < 0.5 else 0,
        "last_reminded": 0,
        "last_practice": 0,
        "read_reminder": 0,
        "last_practice_done": 0,
    }



def apply_action(student_id, action, db):
    cur = db.cursor()
    action = int(action)

    _safe_exec(cur, """
        CREATE TABLE IF NOT EXISTS teacher_push(
          id INT AUTO_INCREMENT PRIMARY KEY,
          teacher_id INT NOT NULL DEFAULT 0,
          student_id INT NOT NULL,
          knowledge_point VARCHAR(100) NOT NULL DEFAULT '',
          content TEXT NOT NULL,
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          read_at TIMESTAMP NULL DEFAULT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)
    _safe_exec(cur, "ALTER TABLE study_plan ADD COLUMN mode VARCHAR(20) NOT NULL DEFAULT 'normal'")

    if action == 0:
        cur.execute(
            "INSERT INTO teacher_push(teacher_id, student_id, knowledge_point, content) VALUES(%s,%s,%s,%s)",
            (0, student_id, "", "【发送提醒】请注意近期学习进度，建议尽快完成当前学习任务。"),
        )
    elif action == 1:
        # 简单练习：基础巩固，题量少，目标正确率低
        cur.execute(
            "UPDATE study_plan SET status='archived' WHERE student_id=%s AND status='active'",
            (student_id,)
        )
        cur.execute(
            """
            INSERT INTO study_plan(student_id, title, start_date, end_date, status, mode)
            VALUES(%s,%s,CURDATE(),DATE_ADD(CURDATE(), INTERVAL 6 DAY),'active','easy')
            """,
            (student_id, "7天基础巩固计划（简单练习）")
        )
        plan_id = cur.lastrowid

        easy_kps = ["数组", "链表", "栈"]

        for kp in easy_kps:
            cur.execute(
                """
                INSERT INTO study_plan_item(plan_id, knowledge_point, target_questions, done_questions, target_accuracy)
                VALUES(%s,%s,%s,%s,%s)
                """,
                (plan_id, kp, 10, 0, 0.70)
            )

    elif action == 2:
        # 针对性练习：读取诊断薄弱点，题量更多，目标正确率更高
        cur.execute(
            "UPDATE study_plan SET status='archived' WHERE student_id=%s AND status='active'",
            (student_id,)
        )
        cur.execute(
            """
            INSERT INTO study_plan(student_id, title, start_date, end_date, status, mode)
            VALUES(%s,%s,CURDATE(),DATE_ADD(CURDATE(), INTERVAL 6 DAY),'active','targeted')
            """,
            (student_id, "7天薄弱点强化计划（针对性练习）")
        )
        plan_id = cur.lastrowid

        cur.execute(
            """
            SELECT knowledge_point
            FROM weak_point
            WHERE student_id=%s
            ORDER BY diagnosis_id DESC, total_score ASC
            LIMIT 3
            """,
            (student_id,)
        )
        rows = cur.fetchall() or []
        targeted_kps = [r["knowledge_point"] for r in rows if r.get("knowledge_point")]

        if not targeted_kps:
            targeted_kps = ["链表", "树", "排序"]

        for kp in targeted_kps:
            cur.execute(
                """
                INSERT INTO study_plan_item(plan_id, knowledge_point, target_questions, done_questions, target_accuracy)
                VALUES(%s,%s,%s,%s,%s)
                """,
                (plan_id, kp, 20, 0, 0.80)
            )
    elif action == 3:
        cur.execute(
            "INSERT INTO teacher_push(teacher_id, student_id, knowledge_point, content) VALUES(%s,%s,%s,%s)",
            (0, student_id, "", "【教师介入】系统检测到当前学习风险较高，建议教师尽快进行人工介入与指导。"),
        )
    return


def _get_risk_text(state_dict):
    return "高风险" if int(state_dict.get("risk_flag") or 0) == 1 else "稳定"


def _extract_top_weak_points(diagnosis_result, top_n=2):
    rows = (diagnosis_result or {}).get("data") or []
    if not rows:
        return []
    rows = sorted(rows, key=lambda x: float(x.get("total_score") or 0))
    names = [str(r.get("knowledge_point") or "").strip() for r in rows[:top_n] if r.get("knowledge_point")]
    return names


def _label_score(score):
    if score >= 1.5:
        return "较高"
    if score >= 0.5:
        return "中等"
    if score >= -0.5:
        return "一般"
    return "较低"


def _candidate_note(score: float, chosen_score: float, selected: bool) -> str:
    if selected:
        return "已选择，当前综合效用最高。"
    if score >= chosen_score - 0.2:
        return "与当前方案接近，可作为备选。"
    if score >= chosen_score - 0.6:
        return "可执行，但当前优先级偏低。"
    return "当前匹配度较低，暂不优先。"


def _build_candidates(score_list, chosen_action):
    chosen_action = int(chosen_action)
    chosen_score = float(score_list[chosen_action])
    result = []
    for idx, score in enumerate(score_list):
        action_name = ACTION_MAP.get(idx, f"动作{idx}")
        result.append({
            "action_id": idx,
            "name": action_name,
            "score": float(score),
            "label": _label_score(float(score)),
            "note": _candidate_note(float(score), chosen_score, idx == chosen_action),
            "selected": idx == chosen_action,
        })
    result.sort(key=lambda x: x["score"], reverse=True)
    return result


def _action_eval_text(action_id: int, state: Dict[str, Any], weak_text: str) -> str:
    risk_flag = int(state.get("risk_flag") or 0)
    if action_id == int(Action.SEND_REMINDER):
        return "适合活跃度不足但整体风险不高的情况。"
    if action_id == int(Action.EASY_PRACTICE):
        return "适合基础不稳时做低门槛巩固。"
    if action_id == int(Action.TARGETED_PRACTICE):
        if weak_text != "暂无明显薄弱点":
            return f"可直接针对{weak_text}进行强化，是当前最匹配的训练方式之一。"
        return "适合薄弱点已经较明确的情况。"
    if action_id == int(Action.TEACHER_INTERVENTION):
        return "人工成本较高，更适合高风险且需要外部干预的场景。" if risk_flag else "成本较高，当前不是首选。"
    return "适合状态平稳时先观察，不急于追加干预。"


def _format_learning_message(reward_breakdown: Dict[str, Any], learning_update: Optional[Dict[str, Any]]) -> str:
    if not learning_update:
        return "当前轮次仅完成决策，系统将在获得新的学习结果后再进行参数更新。"

    reward = float(learning_update.get("reward") or 0.0)
    error = float(learning_update.get("error") or 0.0)
    if reward > 0.15:
        return f"本轮反馈为正，系统已提升当前策略参数；本次学习误差为 {error:.4f}。"
    if reward >= -0.05:
        return f"本轮反馈接近中性，系统仅做小幅更新；本次学习误差为 {error:.4f}。"
    return f"本轮反馈偏负，系统已下调当前策略优先级；本次学习误差为 {error:.4f}。"


def _build_agent_view(prev, diagnosis_result, decision, reward_breakdown, learning_update=None, previous_pending=None):
    action = int(decision["action"])
    action_enum = Action(action)
    score_list = decision["scores"]
    top_kps = _extract_top_weak_points(diagnosis_result)
    weak_text = "、".join(top_kps) if top_kps else "暂无明显薄弱点"
    avg_score = float(prev.get("total_score") or 0)
    accuracy = float(prev.get("accuracy") or 0)
    risk_text = _get_risk_text(prev)

    mode = decision.get("mode") or "exploit"
    mode_text = "探索策略（尝试新方案）" if mode == "explore" else "利用策略（采用当前更优方案）"

    if previous_pending:
        learning_stage = "已完成反馈结算"
        next_step = "系统已根据上一轮反馈完成参数更新，当前将继续观察新一轮干预效果。"
    else:
        learning_stage = "等待反馈结算"
        next_step = "当前建议已生成，待学生完成后续学习行为后，系统会根据新结果进行学习更新。"

    candidates = _build_candidates(score_list, action)
    candidate_eval = [
        {
            "name": item["name"],
            "score": item["score"],
            "selected": item["selected"],
            "evaluation": _action_eval_text(item["action_id"], prev, weak_text),
        }
        for item in candidates
    ]

    steps = [
        f"读取学生当前状态：平均得分 {avg_score:.2f}，正确率 {accuracy:.2f}，风险等级 {risk_text}。",
        f"识别主要薄弱点：{weak_text}。",
        "对所有候选干预策略进行效用评分，并按评分排序。",
        f"选择评分最高的动作“{ACTION_MAP[action]}”，当前策略类型为“{mode_text}”。",
        reward_breakdown["effect_text"],
        _format_learning_message(reward_breakdown, learning_update),
    ]

    learning_summary = None
    if learning_update:
        learning_summary = {
            "reward": round(float(learning_update["reward"]), 4),
            "prediction_before": round(float(learning_update["prediction_before"]), 4),
            "error": round(float(learning_update["error"]), 4),
            "update_count": int(learning_update["update_count"]),
            "avg_reward": round(float(learning_update["avg_reward"]), 4),
            "weights_before": [round(float(v), 4) for v in learning_update["weights_before"]],
            "weights_after": [round(float(v), 4) for v in learning_update["weights_after"]],
        }

    return {
        "current_status": {
            "avg_score": round(avg_score, 4),
            "accuracy": round(accuracy, 4),
            "risk_text": risk_text,
            "weak_points_text": weak_text,
        },
        "summary": {
            "decision_title": "Agent 决策说明",
            "recommended_action": ACTION_MAP[action],
            "recommended_action_reason": ACTION_REASON_MAP[action_enum],
            "strategy_type": mode_text,
            "effect_stage": reward_breakdown["stage"],
            "effect_text": reward_breakdown["effect_text"],
            "learning_stage": learning_stage,
            "next_step": next_step,
        },
        "candidates": candidates,
        "candidate_evaluations": candidate_eval,
        "steps": steps,
        "learning_summary": learning_summary,
        "tech": {
            "raw_reward": reward_breakdown["reward"],
            "delta_score": reward_breakdown["delta_score"],
            "delta_acc": reward_breakdown["delta_acc"],
            "base_reward": reward_breakdown["base_reward"],
            "cost_penalty": reward_breakdown["cost_penalty"],
            "scores_before": [round(float(v), 4) for v in score_list],
            "epsilon": round(float(decision.get("epsilon") or 0.0), 4),
            "decision_margin": round(float(decision.get("decision_margin") or 0.0), 4),
            "confidence": round(float(decision.get("confidence") or 0.0), 4),
        }
    }



def settle_pending_outcome(student_id, db):
    ensure_agent_analytics_tables(db)

    pending = PENDING_OUTCOMES.get(student_id)
    if not pending:
        cur = db.cursor()
        try:
            cur.execute(
                """
                SELECT decision_id, student_id, action_id, mode, confidence,
                       decision_margin, epsilon, prev_state_json,
                       scores_before_json, scores_after_json
                FROM agent_event
                WHERE student_id=%s AND status='pending'
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                (student_id,)
            )
            row = cur.fetchone()
            if not row:
                return None
            prev_state = json.loads(row.get("prev_state_json") or "{}")
            pending = {
                "decision_id": row.get("decision_id"),
                "student_id": int(row.get("student_id") or student_id),
                "action": int(row.get("action_id") or 0),
                "prev_state": prev_state,
                "state_vector": list(build_state({**prev_state, "remaining_steps": 3})),
                "scores_before": json.loads(row.get("scores_before_json") or "[]"),
                "scores_after": json.loads(row.get("scores_after_json") or "[]"),
                "mode": row.get("mode") or "exploit",
                "confidence": float(row.get("confidence") or 0.0),
                "decision_margin": float(row.get("decision_margin") or 0.0),
                "epsilon": float(row.get("epsilon") or 0.0),
            }
        except Exception:
            return None

    new_state = get_student_state(student_id, db)
    reward = compute_reward(pending["prev_state"], new_state, pending["action"])
    reward_breakdown = get_reward_breakdown(pending["prev_state"], new_state, pending["action"])
    update_result = agent_model.update(pending["state_vector"], pending["action"], reward)

    learning_record = {
        "student_id": student_id,
        "decision_id": pending["decision_id"],
        "reward": float(reward),
        "reward_breakdown": reward_breakdown,
        "prediction_before": float(update_result.prediction_before),
        "error": float(update_result.error),
        "weights_before": [float(v) for v in update_result.weights_before],
        "weights_after": [float(v) for v in update_result.weights_after],
        "update_count": int(update_result.update_count),
        "avg_reward": float(update_result.avg_reward),
        "action": int(pending["action"]),
        "action_text": ACTION_MAP[int(pending["action"])],
        "new_state": deepcopy(new_state),
    }
    LEARNING_LOGS.appendleft(learning_record)
    REWARD_HISTORY.append(float(reward))

    persist_learning_update(db, learning_record)
    persist_agent_event(db, {
        "decision_id": pending["decision_id"],
        "student_id": student_id,
        "action_id": int(pending["action"]),
        "action_text": ACTION_MAP[int(pending["action"])],
        "mode": pending.get("mode") or "exploit",
        "confidence": pending.get("confidence"),
        "decision_margin": pending.get("decision_margin"),
        "epsilon": pending.get("epsilon"),
        "reward": float(reward),
        "status": "learning",
        "prev_state": pending.get("prev_state") or {},
        "new_state": deepcopy(new_state),
        "scores_before": pending.get("scores_before") or [],
        "scores_after": pending.get("scores_after") or [],
        "reward_breakdown": reward_breakdown,
        "settled_at": datetime.now(),
    })
    if student_id in PENDING_OUTCOMES:
        del PENDING_OUTCOMES[student_id]
    return learning_record


def _next_decision_id(student_id: int) -> str:
    return f"student-{student_id}-decision-{int(datetime.now().timestamp()*1000)}"


def run_agent_step(student_id, db, diagnosis_agent):
    previous_learning = settle_pending_outcome(student_id, db)
    prev = get_student_state(student_id, db)

    state = build_state({
        **prev,
        "remaining_steps": 3
    })

    decision = agent_model.decide(state)
    action = decision["action"]

    apply_action(student_id, action, db)

    diagnosis_result = diagnosis_agent.analyze(student_id, auto_refresh=True)
    diagnosis_result["student_id"] = int(student_id)
    diagnosis_result["created_at"] = diagnosis_result.get("created_at") or diagnosis_result.get(
        "computed_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 当前轮次只下发动作，不立即结算 reward，而是等待下一轮新的学习结果。
    new = get_student_state(student_id, db)
    reward_breakdown = get_reward_breakdown(prev, new, action)

    before_scores = list(decision["scores"])
    after_scores = [float(v) for v in agent_model.score_actions(state)]

    pending_record = {
        "decision_id": _next_decision_id(student_id),
        "student_id": student_id,
        "action": int(action),
        "prev_state": deepcopy(prev),
        "state_vector": list(state),
        "scores_before": [float(v) for v in before_scores],
        "scores_after": [float(v) for v in after_scores],
        "mode": decision.get("mode"),
        "confidence": float(decision.get("confidence") or 0.0),
        "decision_margin": float(decision.get("decision_margin") or 0.0),
        "epsilon": float(decision.get("epsilon") or 0.0),
    }
    PENDING_OUTCOMES[student_id] = pending_record
    try:
        persist_agent_event(db, {
            "decision_id": pending_record["decision_id"],
            "student_id": student_id,
            "action_id": int(action),
            "action_text": ACTION_MAP[int(action)],
            "mode": decision.get("mode"),
            "confidence": float(decision.get("confidence") or 0.0),
            "decision_margin": float(decision.get("decision_margin") or 0.0),
            "epsilon": float(decision.get("epsilon") or 0.0),
            "reward": None,
            "status": "decision",
            "prev_state": deepcopy(prev),
            "new_state": deepcopy(new),
            "scores_before": [float(v) for v in before_scores],
            "scores_after": [float(v) for v in after_scores],
            "reward_breakdown": reward_breakdown,
            "settled_at": None,
        })
    except Exception:
        pass

    agent_view = _build_agent_view(
        prev=prev,
        diagnosis_result=diagnosis_result,
        decision=decision,
        reward_breakdown=reward_breakdown,
        learning_update=previous_learning,
        previous_pending=previous_learning,
    )
    agent_view["tech"]["scores_after"] = [round(float(v), 4) for v in after_scores]
    diagnosis_result["student_id"] = int(student_id)

    return {
        "diagnosis": diagnosis_result,
        "agent": {
            "decision_id": pending_record["decision_id"],
            "action": int(action),
            "action_text": ACTION_MAP[int(action)],
            "reward": None,
            "history": list(REWARD_HISTORY),
            "mode": decision["mode"],
            "mode_text": "探索策略（尝试新方案）" if decision["mode"] == "explore" else "利用策略（采用当前更优方案）",
            "view": agent_view,
            "q_before": [round(float(v), 4) for v in before_scores],
            "q_after": [round(float(v), 4) for v in after_scores],
            "policy_snapshot": agent_model.get_policy_snapshot(),
            "latest_learning": previous_learning,
        }
    }
