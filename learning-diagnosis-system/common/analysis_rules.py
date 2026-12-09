LEVEL_RULES = [
    {"name": "薄弱", "min": 0.0, "max": 0.4},
    {"name": "一般", "min": 0.4, "max": 0.7},
    {"name": "良好", "min": 0.7, "max": 1.0}
]

def generate_conclusion(records):
    if not records:
        return "暂无该学生的知识点分析数据。"

    weak_count = sum(1 for r in records if r["level"] == "薄弱")
    total = len(records)

    if weak_count == 0:
        return "该学生整体掌握情况良好，未发现明显薄弱知识点。"

    if weak_count / total >= 0.5:
        return "该学生存在较多薄弱知识点，建议重点加强相关内容的学习。"

    return "该学生在部分知识点上掌握不足，可针对薄弱部分进行强化训练。"
