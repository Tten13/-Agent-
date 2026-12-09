import json
import os
import random
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional

import numpy as np


@dataclass
class UpdateResult:
    action: int
    reward: float
    prediction_before: float
    error: float
    weights_before: List[float]
    weights_after: List[float]
    update_count: int
    avg_reward: float


class OnlineUtilityAgent:
    """
    线性函数逼近的在线学习 Agent。

    特点：
    1. 为每个动作维护一组线性权重。
    2. 使用 epsilon-greedy 在“探索 / 利用”之间切换。
    3. 根据 reward 对被选动作做增量更新。
    4. 将参数持久化到本地文件，避免服务重启后学习结果丢失。
    """

    def __init__(
        self,
        state_dim: int,
        action_dim: int,
        lr: float = 0.05,
        epsilon: float = 0.15,
        epsilon_min: float = 0.03,
        epsilon_decay: float = 0.995,
        bias_enabled: bool = True,
        storage_path: Optional[str] = None,
        seed: int = 42,
    ):
        self.state_dim = int(state_dim)
        self.action_dim = int(action_dim)
        self.lr = float(lr)
        self.epsilon = float(epsilon)
        self.epsilon_min = float(epsilon_min)
        self.epsilon_decay = float(epsilon_decay)
        self.bias_enabled = bool(bias_enabled)
        self.random = random.Random(seed)
        self.rng = np.random.default_rng(seed)

        base_dir = os.path.dirname(os.path.abspath(__file__))
        self.storage_path = storage_path or os.path.join(base_dir, "agent_policy_params.json")

        self.weights = self.rng.normal(loc=0.0, scale=0.05, size=(self.action_dim, self.state_dim))
        self.bias = np.zeros(self.action_dim, dtype=float)
        self.update_count = 0
        self.reward_sum = 0.0
        self.last_updated_at = None

        self._load()

    def _state_array(self, state) -> np.ndarray:
        arr = np.array(state, dtype=float).reshape(-1)
        if arr.shape[0] != self.state_dim:
            raise ValueError(f"state_dim mismatch: expected {self.state_dim}, got {arr.shape[0]}")
        return arr

    def _payload(self) -> Dict:
        return {
            "state_dim": self.state_dim,
            "action_dim": self.action_dim,
            "lr": self.lr,
            "epsilon": self.epsilon,
            "epsilon_min": self.epsilon_min,
            "epsilon_decay": self.epsilon_decay,
            "bias_enabled": self.bias_enabled,
            "weights": self.weights.tolist(),
            "bias": self.bias.tolist(),
            "update_count": self.update_count,
            "reward_sum": self.reward_sum,
            "last_updated_at": self.last_updated_at,
        }

    def _load(self) -> None:
        if not os.path.exists(self.storage_path):
            self._save()
            return

        try:
            with open(self.storage_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            # 文件损坏时不阻断系统运行，直接覆盖为新参数
            self._save()
            return

        if int(data.get("state_dim", -1)) != self.state_dim or int(data.get("action_dim", -1)) != self.action_dim:
            self._save()
            return

        try:
            self.weights = np.array(data.get("weights"), dtype=float)
            self.bias = np.array(data.get("bias") or [0.0] * self.action_dim, dtype=float)
            self.lr = float(data.get("lr", self.lr))
            self.epsilon = float(data.get("epsilon", self.epsilon))
            self.epsilon_min = float(data.get("epsilon_min", self.epsilon_min))
            self.epsilon_decay = float(data.get("epsilon_decay", self.epsilon_decay))
            self.bias_enabled = bool(data.get("bias_enabled", self.bias_enabled))
            self.update_count = int(data.get("update_count", 0))
            self.reward_sum = float(data.get("reward_sum", 0.0))
            self.last_updated_at = data.get("last_updated_at")
        except Exception:
            self._save()

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.storage_path), exist_ok=True)
        with open(self.storage_path, "w", encoding="utf-8") as f:
            json.dump(self._payload(), f, ensure_ascii=False, indent=2)

    def score_actions(self, state) -> np.ndarray:
        state_arr = self._state_array(state)
        scores = self.weights @ state_arr
        if self.bias_enabled:
            scores = scores + self.bias
        return scores

    def explain_scores(self, state) -> List[Dict]:
        state_arr = self._state_array(state)
        result: List[Dict] = []
        for action_id in range(self.action_dim):
            feature_contrib = (self.weights[action_id] * state_arr).tolist()
            result.append(
                {
                    "action": action_id,
                    "score": float(self.score_actions(state_arr)[action_id]),
                    "bias": float(self.bias[action_id]) if self.bias_enabled else 0.0,
                    "weights": [float(v) for v in self.weights[action_id]],
                    "feature_contrib": [float(v) for v in feature_contrib],
                }
            )
        return result

    def decide(self, state) -> Dict:
        state_arr = self._state_array(state)
        scores = self.score_actions(state_arr)
        ranked_actions = np.argsort(scores)[::-1]

        if self.random.random() < self.epsilon:
            action = self.random.randint(0, self.action_dim - 1)
            mode = "explore"
        else:
            action = int(ranked_actions[0])
            mode = "exploit"

        margin = 0.0
        if len(ranked_actions) > 1:
            margin = float(scores[ranked_actions[0]] - scores[ranked_actions[1]])

        return {
            "action": int(action),
            "mode": mode,
            "scores": [float(v) for v in scores],
            "ranked_actions": [int(v) for v in ranked_actions],
            "epsilon": float(self.epsilon),
            "decision_margin": margin,
            "confidence": float(scores[action]),
        }

    def select_action(self, state) -> int:
        return int(self.decide(state)["action"])

    def update(self, state, action: int, reward: float) -> UpdateResult:
        state_arr = self._state_array(state)
        action = int(action)
        reward = float(reward)

        pred_before = float(np.dot(self.weights[action], state_arr) + (self.bias[action] if self.bias_enabled else 0.0))
        error = reward - pred_before

        weights_before = self.weights[action].copy()
        self.weights[action] += self.lr * error * state_arr
        if self.bias_enabled:
            self.bias[action] += self.lr * error

        self.update_count += 1
        self.reward_sum += reward
        self.epsilon = max(self.epsilon_min, self.epsilon * self.epsilon_decay)
        self.last_updated_at = datetime.now().isoformat(timespec="seconds")
        self._save()

        return UpdateResult(
            action=action,
            reward=reward,
            prediction_before=pred_before,
            error=float(error),
            weights_before=[float(v) for v in weights_before],
            weights_after=[float(v) for v in self.weights[action]],
            update_count=self.update_count,
            avg_reward=float(self.reward_sum / self.update_count) if self.update_count else 0.0,
        )

    def get_policy_snapshot(self) -> Dict:
        return {
            "state_dim": self.state_dim,
            "action_dim": self.action_dim,
            "lr": float(self.lr),
            "epsilon": float(self.epsilon),
            "epsilon_min": float(self.epsilon_min),
            "epsilon_decay": float(self.epsilon_decay),
            "update_count": int(self.update_count),
            "avg_reward": float(self.reward_sum / self.update_count) if self.update_count else 0.0,
            "last_updated_at": self.last_updated_at,
            "weights": [[float(v) for v in row] for row in self.weights],
            "bias": [float(v) for v in self.bias],
        }


# 兼容旧导入名，避免其他文件立即报错。
SimpleAgent = OnlineUtilityAgent
