# -*- coding: utf-8 -*-
"""
spark/weekly_report.py

方向3：周报/班级聚合（答辩稳定版）

说明：
- 原版本会优先启动 PySpark；在 Windows + Flask 本地环境下，PySpark 容易出现：
  Python worker failed to connect back / Accept timed out
  这属于本地环境/端口/防火墙/worker 回连问题，不是周报业务逻辑问题。
- 为了保证线下演示稳定，本版本默认使用纯 Python 本地聚合。
- 返回字段与原 PySpark 周报保持一致，前端不需要改。

返回结构（固定）：
{
  "range": {"start": "...", "end": "..."},
  "global": {"total": int, "correct": int, "acc": float},
  "by_teacher": [
     {"teacher_id": int, "total": int, "correct": int, "acc": float,
      "top_wrong_kps": [{"kp": str, "wrong_cnt": int}, ...]}
  ],
  "engine": "python_fallback"
}
"""

from __future__ import annotations

from typing import Dict, Any, List, Tuple, Optional
from datetime import datetime
import pymysql


def _list_tables(cur) -> List[str]:
    cur.execute("SHOW TABLES")
    rows = cur.fetchall() or []
    out: List[str] = []
    for r in rows:
        out.extend([str(v) for v in r.values()])
    return out


def _list_cols(cur, table: str) -> List[str]:
    cur.execute(f"SHOW COLUMNS FROM `{table}`")
    rows = cur.fetchall() or []
    return [str(r.get("Field")) for r in rows if r.get("Field")]


def _find_table(cur, candidates: List[str], fuzzy: Optional[str] = None) -> Optional[str]:
    existing = set(_list_tables(cur))
    for t in candidates:
        if t in existing:
            return t
    if fuzzy:
        for t in existing:
            if fuzzy.lower() in t.lower():
                return t
    return None


def _pick_col(cols: List[str], candidates: List[str]) -> Optional[str]:
    s = set(cols)
    for c in candidates:
        if c in s:
            return c
    return None


def _resolve_schema(cur) -> Dict[str, Any]:
    attempt_table = _find_table(
        cur,
        ["attempt", "attempts", "tb_attempt", "t_attempt", "practice_log"],
        fuzzy="attempt",
    )
    if not attempt_table:
        raise RuntimeError("未找到答题记录表 attempt（用于周报统计）")

    acols = _list_cols(cur, attempt_table)
    a_student = _pick_col(acols, ["student_id", "stu_id", "sid", "s_id"])
    a_kp = _pick_col(acols, ["knowledge_point", "kp", "point", "kpoint", "knowledge"])
    a_correct = _pick_col(acols, ["is_correct", "correct", "is_right", "right"])
    a_time = _pick_col(acols, ["created_at", "create_time", "created_time", "ctime", "time"])

    if not (a_student and a_kp and a_correct and a_time):
        raise RuntimeError(f"attempt 表字段不全：{attempt_table} cols={acols}")

    ts_table = _find_table(
        cur,
        ["teacher_student", "teacher_students", "tb_teacher_student", "t_teacher_student"],
        fuzzy="teacher",
    )
    if not ts_table:
        for t in _list_tables(cur):
            tl = t.lower()
            if "teacher" in tl and "student" in tl:
                ts_table = t
                break

    if not ts_table:
        raise RuntimeError("未找到师生分配表（teacher_student 之类）")

    tscols = _list_cols(cur, ts_table)
    t_col = _pick_col(tscols, ["teacher_id", "t_id", "tid", "teacher_ref_id", "teacher"])
    s_col = _pick_col(tscols, ["student_id", "s_id", "sid", "student_ref_id", "student"])

    if not (t_col and s_col):
        raise RuntimeError(f"师生分配表字段不全：{ts_table} cols={tscols}")

    return {
        "attempt_table": attempt_table,
        "a_student": a_student,
        "a_kp": a_kp,
        "a_correct": a_correct,
        "a_time": a_time,
        "ts_table": ts_table,
        "t_col": t_col,
        "s_col": s_col,
    }


def _fetch_rows(conn, sql: str, params: Tuple = ()) -> List[Dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall() or []


def _python_aggregate(
    attempts: List[Dict[str, Any]],
    assigns: List[Dict[str, Any]],
    start_dt: datetime,
    end_dt: datetime,
) -> Dict[str, Any]:
    stu_to_teacher: Dict[int, int] = {}
    for a in assigns:
        try:
            tid = int(a.get("teacher_id") or 0)
            sid = int(a.get("student_id") or 0)
        except Exception:
            continue

        if sid and tid and sid not in stu_to_teacher:
            stu_to_teacher[sid] = tid

    total = 0
    correct = 0
    t_total: Dict[int, int] = {}
    t_correct: Dict[int, int] = {}
    t_wrong_kp: Dict[int, Dict[str, int]] = {}

    invalid_kps = {"", "未知", "未知知识点", "未标注知识点", "None", "null"}

    for r in attempts:
        try:
            sid = int(r.get("student_id") or 0)
        except Exception:
            continue

        if not sid:
            continue

        tid = stu_to_teacher.get(sid)

        try:
            is_correct = 1 if int(r.get("is_correct") or 0) == 1 else 0
        except Exception:
            is_correct = 0

        kp = str(r.get("knowledge_point") or "").strip()

        total += 1
        correct += is_correct

        if tid is not None:
            t_total[tid] = t_total.get(tid, 0) + 1
            t_correct[tid] = t_correct.get(tid, 0) + is_correct

            if is_correct == 0 and kp not in invalid_kps:
                t_wrong_kp.setdefault(tid, {})
                t_wrong_kp[tid][kp] = t_wrong_kp[tid].get(kp, 0) + 1

    global_stat = {
        "total": int(total),
        "correct": int(correct),
        "acc": (correct / total) if total else 0.0,
    }

    by_teacher = []
    for tid, tot in t_total.items():
        cor = t_correct.get(tid, 0)
        acc = (cor / tot) if tot else 0.0
        kp_map = t_wrong_kp.get(tid, {})
        top_kps = sorted(kp_map.items(), key=lambda x: x[1], reverse=True)[:10]

        by_teacher.append({
            "teacher_id": int(tid),
            "total": int(tot),
            "correct": int(cor),
            "acc": float(acc),
            "top_wrong_kps": [
                {"kp": kp, "wrong_cnt": int(cnt)}
                for kp, cnt in top_kps
            ],
        })

    return {
        "range": {
            "start": start_dt.isoformat(sep=" "),
            "end": end_dt.isoformat(sep=" "),
        },
        "global": global_stat,
        "by_teacher": sorted(by_teacher, key=lambda x: x["acc"]),
        "engine": "python_fallback",
    }


def generate_weekly_report(
    db_config: Dict[str, Any],
    start_dt: datetime,
    end_dt: datetime,
) -> Dict[str, Any]:
    """生成周报数据（start_dt <= created_at < end_dt）。

    答辩稳定版：不启动 PySpark，直接用本地 Python 聚合。
    这样可以避免 Windows 本地 PySpark worker 回连超时导致控制台大量报错。
    """

    conn = pymysql.connect(**db_config)
    try:
        with conn.cursor() as cur:
            schema = _resolve_schema(cur)

        attempt_table = schema["attempt_table"]
        a_student = schema["a_student"]
        a_kp = schema["a_kp"]
        a_correct = schema["a_correct"]
        a_time = schema["a_time"]
        ts_table = schema["ts_table"]
        t_col = schema["t_col"]
        s_col = schema["s_col"]

        attempts = _fetch_rows(
            conn,
            f"""
            SELECT
              `{a_student}` AS student_id,
              `{a_kp}` AS knowledge_point,
              `{a_correct}` AS is_correct,
              `{a_time}` AS created_at
            FROM `{attempt_table}`
            WHERE `{a_time}` >= %s AND `{a_time}` < %s
            """,
            (start_dt, end_dt),
        )

        assigns = _fetch_rows(
            conn,
            f"""
            SELECT
              `{t_col}` AS teacher_id,
              `{s_col}` AS student_id
            FROM `{ts_table}`
            """,
        )
    finally:
        conn.close()

    return _python_aggregate(attempts, assigns, start_dt, end_dt)
