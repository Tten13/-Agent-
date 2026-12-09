def build_state(student):
    return [
        student["total_score"],
        student["accuracy"],
        student.get("risk_flag", 0),
        student.get("last_reminded", 0),
        student.get("last_practice", 0),
        student.get("read_reminder", 0),
        student.get("last_practice_done", 0),
        student.get("remaining_steps", 0)
    ]
