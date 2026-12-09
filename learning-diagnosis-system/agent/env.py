from enum import IntEnum


class Action(IntEnum):
    SEND_REMINDER = 0
    EASY_PRACTICE = 1
    TARGETED_PRACTICE = 2
    TEACHER_INTERVENTION = 3
    WAIT = 4


ACTION_MAP = {
    0: "发送提醒",
    1: "简单练习",
    2: "针对性练习",
    3: "教师介入",
    4: "暂不干预"
}

ACTION_REASON_MAP = {
    Action.SEND_REMINDER: "当前主要问题偏向学习活跃度不足，先用低成本提醒拉回学习节奏。",
    Action.EASY_PRACTICE: "当前基础掌握不稳，先安排难度较低的练习巩固基础。",
    Action.TARGETED_PRACTICE: "当前薄弱点较集中，优先通过针对性练习提升关键知识点掌握。",
    Action.TEACHER_INTERVENTION: "当前风险较高，单纯系统练习可能不够，需要教师及时介入。",
    Action.WAIT: "当前状态相对稳定，暂不追加干预，先观察后续变化。"
}

ACTION_COST_MAP = {
    Action.SEND_REMINDER: 1,
    Action.EASY_PRACTICE: 2,
    Action.TARGETED_PRACTICE: 3,
    Action.TEACHER_INTERVENTION: 5,
    Action.WAIT: 0,
}


def _safe_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def compute_reward(prev, new, action):
    """
    Reward = improvement benefit - action cost.

    Fixes the old issue where unchanged state always became a fixed negative value,
    which made the UI repeatedly show -0.3000 for targeted practice.
    """
    action = Action(int(action))

    prev_score = _safe_float(prev.get("total_score"), 0.0)
    new_score = _safe_float(new.get("total_score"), 0.0)
    prev_acc = _safe_float(prev.get("accuracy"), 0.0)
    new_acc = _safe_float(new.get("accuracy"), 0.0)

    delta_score = new_score - prev_score
    delta_acc = new_acc - prev_acc
    base_reward = 0.7 * delta_score + 0.3 * delta_acc
    cost_penalty = 0.1 * ACTION_COST_MAP[action]

    # If state has not changed yet, it usually means the intervention has just been issued
    # and learning results are not observable. Avoid punishing the agent too early.
    if abs(delta_score) < 1e-9 and abs(delta_acc) < 1e-9:
        reward = 0.0
    else:
        reward = base_reward - cost_penalty

    # Keep reward in a compact range so displayed values are easier to understand.
    reward = max(-1.0, min(1.0, reward))
    return float(reward)


def get_reward_breakdown(prev, new, action):
    action = Action(int(action))

    prev_score = _safe_float(prev.get("total_score"), 0.0)
    new_score = _safe_float(new.get("total_score"), 0.0)
    prev_acc = _safe_float(prev.get("accuracy"), 0.0)
    new_acc = _safe_float(new.get("accuracy"), 0.0)

    delta_score = new_score - prev_score
    delta_acc = new_acc - prev_acc
    base_reward = 0.7 * delta_score + 0.3 * delta_acc
    cost_penalty = 0.1 * ACTION_COST_MAP[action]
    reward = compute_reward(prev, new, action)

    if abs(delta_score) < 1e-9 and abs(delta_acc) < 1e-9:
        stage = "等待结果"
        effect_text = "本轮建议刚生成，暂时还没有新的学习结果，因此先不做正负评价。"
    elif reward > 0.15:
        stage = "效果较好"
        effect_text = "学生状态较前一轮有所改善，当前策略可以继续观察。"
    elif reward >= -0.05:
        stage = "效果一般"
        effect_text = "本轮干预暂未产生明显提升，系统会继续观察后续变化。"
    else:
        stage = "需要调整"
        effect_text = "当前策略带来的改善有限，后续可考虑切换为其他干预方式。"

    return {
        "delta_score": float(delta_score),
        "delta_acc": float(delta_acc),
        "base_reward": float(base_reward),
        "cost_penalty": float(cost_penalty),
        "reward": float(reward),
        "stage": stage,
        "effect_text": effect_text,
    }
