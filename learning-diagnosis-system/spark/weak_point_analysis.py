import os
import pymysql
from pyspark.sql import functions as F
from pyspark.sql.window import Window
from common.spark_session import get_spark

from config import database_config

DB = database_config()

from config import jdbc_url

JDBC_URL = jdbc_url()

# -------------------------
# MySQL schema introspection（表名/字段名自适应）
# -------------------------
def mysql_conn():
    return pymysql.connect(**DB)

def list_tables(cur):
    cur.execute("SHOW TABLES")
    rows = cur.fetchall() or []
    names = []
    for r in rows:
        names.extend(list(r.values()))
    return [str(x) for x in names]

def list_cols(cur, table):
    cur.execute(f"SHOW COLUMNS FROM `{table}`")
    rows = cur.fetchall() or []
    return [r["Field"] for r in rows if r.get("Field")]

def pick(cols, cand):
    s = set(cols)
    for c in cand:
        if c in s:
            return c
    return None

def find_table(cur, candidates, fuzzy=None):
    existing = set(list_tables(cur))
    for t in candidates:
        if t in existing:
            return t
    if fuzzy:
        for t in list_tables(cur):
            if fuzzy.lower() in t.lower():
                return t
    return None

def resolve_attempt(cur):
    # 作答记录表：attempt / record / practice_record ...
    t = find_table(cur, ["attempt", "attempts", "practice_record", "practice_records", "answer_record", "record", "records"], fuzzy="attempt")
    if not t:
        # 兜底：找含 record 且可能含 answer/practice
        for name in list_tables(cur):
            low = name.lower()
            if "record" in low and ("answer" in low or "practice" in low):
                t = name
                break
    if not t:
        return None, {}

    cols = list_cols(cur, t)
    m = {
        "student_id": pick(cols, ["student_id", "sid", "stu_id"]),
        "question_id": pick(cols, ["question_id", "qid", "q_id"]),
        "knowledge_point": pick(cols, ["knowledge_point", "kp", "point"]),
        "is_correct": pick(cols, ["is_correct", "correct", "is_right", "right", "result", "is_true"]),
        "created_at": pick(cols, ["created_at", "create_time", "created_time", "time", "ts", "timestamp"]),
    }
    return t, m

def resolve_question(cur):
    # 题库表
    t = find_table(cur, ["question", "questions", "question_bank", "tb_question"], fuzzy="question")
    if not t:
        return None, {}

    cols = list_cols(cur, t)
    m = {
        "id": pick(cols, ["question_id", "id"]),
        "knowledge_point": pick(cols, ["knowledge_point", "kp"]),
        "type": pick(cols, ["question_type", "type", "q_type", "题型"]),
        "difficulty": pick(cols, ["difficulty", "level"]),
    }
    return t, m

def ensure_calc_table(cur):
    cur.execute("""
    CREATE TABLE IF NOT EXISTS weak_point_calc(
      id INT AUTO_INCREMENT PRIMARY KEY,
      student_id INT NOT NULL,
      knowledge_point VARCHAR(100) NOT NULL,
      mi DOUBLE DEFAULT 0,
      ci DOUBLE DEFAULT 0,
      ri DOUBLE DEFAULT 0,
      di DOUBLE DEFAULT 0,
      si DOUBLE DEFAULT 0,
      computed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
      INDEX idx_student_time(student_id, computed_at),
      INDEX idx_student_kp(student_id, knowledge_point)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)

def ensure_scope_table(cur):
    # 可选：知识点影响范围表（你后续可维护）
    cur.execute("""
    CREATE TABLE IF NOT EXISTS kp_scope(
      id INT AUTO_INCREMENT PRIMARY KEY,
      knowledge_point VARCHAR(100) NOT NULL UNIQUE,
      downstream_count INT NOT NULL DEFAULT 0
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """)

# -------------------------
# Spark compute（四指标 + Si）
# -------------------------
def analyze_student_to_calc(student_id: int):
    """
    核心：用 Spark 计算 Mi/Ci/Ri/Di/Si 写入 weak_point_calc
    """
    spark = get_spark()

    with mysql_conn() as conn:
        with conn.cursor() as cur:
            ensure_calc_table(cur)
            ensure_scope_table(cur)

            a_table, a_map = resolve_attempt(cur)
            if not a_table or not a_map.get("student_id") or not a_map.get("is_correct"):
                raise RuntimeError(f"找不到作答表或缺少字段：table={a_table}, map={a_map}")

            q_table, q_map = resolve_question(cur)

            # kp_scope 读取（可为空）
            cur.execute("SELECT knowledge_point, downstream_count FROM kp_scope")
            scope_rows = cur.fetchall() or []

        conn.commit()

    # 1) 读 attempt
    attempt_df = (
        spark.read.format("jdbc")
        .option("url", JDBC_URL)
        .option("dbtable", a_table)
        .option("user", DB["user"])
        .option("password", DB["password"])
        .load()
    )

    sid_col = a_map["student_id"]
    cor_col = a_map["is_correct"]
    qid_col = a_map.get("question_id")
    kp_col = a_map.get("knowledge_point")

    df = attempt_df.where(F.col(sid_col) == F.lit(int(student_id)))

    # 2) 如果 attempt 没 kp 或没题号，则尝试 join 题库补齐
    if (not kp_col) or (kp_col not in df.columns) or (df.where(F.col(kp_col).isNotNull()).limit(1).count() == 0):
        if q_table and q_map.get("id") and q_map.get("knowledge_point") and qid_col:
            q_df = (
                spark.read.format("jdbc")
                .option("url", JDBC_URL)
                .option("dbtable", q_table)
                .option("user", DB["user"])
                .option("password", DB["password"])
                .load()
            )
            df = df.join(q_df, df[qid_col] == q_df[q_map["id"]], "left")
            kp_col = q_map["knowledge_point"]
        else:
            raise RuntimeError("attempt 表没有 knowledge_point，且题库表无法 join 补齐 knowledge_point")

    # 3) 题型权重（文档：证明0.4 计算0.35 选择0.25）——没有题型就全部0.25
    weight_col = F.lit(0.25)
    if q_table and q_map.get("id") and q_map.get("type") and qid_col:
        # join 题型
        q_df2 = (
            spark.read.format("jdbc")
            .option("url", JDBC_URL)
            .option("dbtable", q_table)
            .option("user", DB["user"])
            .option("password", DB["password"])
            .load()
            .select(F.col(q_map["id"]).alias("__qid__"), F.col(q_map["type"]).alias("__qtype__"))
        )
        df = df.join(q_df2, df[qid_col] == q_df2["__qid__"], "left")

        qt = F.lower(F.col("__qtype__").cast("string"))
        weight_col = (
            F.when(qt.contains("证") | qt.contains("proof"), F.lit(0.40))
             .when(qt.contains("计") | qt.contains("calc"), F.lit(0.35))
             .when(qt.contains("选") | qt.contains("choice"), F.lit(0.25))
             .otherwise(F.lit(0.25))
        )

    # 标准化列
    df2 = df.select(
        F.col(kp_col).cast("string").alias("knowledge_point"),
        (F.col(cor_col).cast("int")).alias("is_correct"),
        (F.col(qid_col).cast("double") if qid_col else F.lit(None).cast("double")).alias("question_id_num"),
        weight_col.alias("w")
    ).where(F.col("knowledge_point").isNotNull())

    # 4) Mi：加权掌握度（加权正确率）
    mi_df = (
        df2.groupBy("knowledge_point")
        .agg(
            (F.sum(F.col("w") * F.col("is_correct")) / F.sum(F.col("w"))).alias("mi"),
            F.count("*").alias("n")
        )
        .fillna({"mi": 0.0})
    )

    # 5) Ci：错题关联度（用 corr() 体现“错题ID关联性”的可运行形式）
    #    退化实现：corr(question_id_num, wrong_flag) 的 abs 值；若无 question_id 则置 0
    ci_df = (
        df2.withColumn("wrong", (F.lit(1) - F.col("is_correct")).cast("double"))
        .groupBy("knowledge_point")
        .agg(
            F.abs(F.corr(F.col("question_id_num"), F.col("wrong"))).alias("ci")
        )
        .fillna({"ci": 0.0})
    )

    # 6) Ri：影响范围（kp_scope.downstream_count -> R = min(1, downstream_count/4)，无表数据默认 0.5）
    if scope_rows:
        scope_schema = ["knowledge_point", "downstream_count"]
        scope_df = spark.createDataFrame(scope_rows, scope_schema)
        ri_df = (
            scope_df.withColumn("ri", F.when(F.col("downstream_count") <= 0, F.lit(0.2))
                                .otherwise(F.least(F.lit(1.0), F.col("downstream_count") / F.lit(4.0))))
            .select("knowledge_point", "ri")
        )
    else:
        ri_df = mi_df.select("knowledge_point").withColumn("ri", F.lit(0.5))

    # 7) Di：区分度（高分组 vs 低分组 正确率差）
    #    用“学生总体正确率”划分高低组（本学生的 Di 需要全体学生数据，因此这里读取全体 attempt）
    #    为了最小可跑：全表读取 attempt，算 overall_acc，再算每 kp 的高低组正确率差
    full_attempt = attempt_df
    full_df = full_attempt.select(
        F.col(sid_col).cast("int").alias("student_id"),
        (F.col(cor_col).cast("int")).alias("is_correct"),
        (F.col(kp_col).cast("string") if kp_col in full_attempt.columns else F.lit(None).cast("string")).alias("kp"),
        (F.col(qid_col) if qid_col else F.lit(None)).alias("qid")
    )

    # 如果全表 kp 缺失，尝试 join 题库补
    if (("kp" not in full_df.columns) or full_df.where(F.col("kp").isNotNull()).limit(1).count() == 0):
        if q_table and q_map.get("id") and q_map.get("knowledge_point") and qid_col:
            q_all = (
                spark.read.format("jdbc")
                .option("url", JDBC_URL)
                .option("dbtable", q_table)
                .option("user", DB["user"])
                .option("password", DB["password"])
                .load()
                .select(F.col(q_map["id"]).alias("__qid__"), F.col(q_map["knowledge_point"]).alias("__kp__"))
            )
            full_df = (
                full_attempt.select(
                    F.col(sid_col).cast("int").alias("student_id"),
                    (F.col(cor_col).cast("int")).alias("is_correct"),
                    F.col(qid_col).alias("qid")
                )
                .join(q_all, F.col("qid") == F.col("__qid__"), "left")
                .withColumnRenamed("__kp__", "kp")
            )
        else:
            # 没法算 Di，退化为 0
            di_df = mi_df.select("knowledge_point").withColumn("di", F.lit(0.0))
    # 计算 overall accuracy
    overall = (
        full_df.groupBy("student_id")
        .agg(F.avg(F.col("is_correct").cast("double")).alias("overall_acc"))
    )

    w = Window.orderBy(F.col("overall_acc").asc())
    ranked = overall.withColumn("rn", F.row_number().over(w)).withColumn("cnt", F.count("*").over(Window.partitionBy()))
    # 低 27% 与 高 27%
    low = ranked.where(F.col("rn") <= (F.col("cnt") * F.lit(0.27))).select("student_id").withColumn("grp", F.lit("low"))
    high = ranked.where(F.col("rn") > (F.col("cnt") * F.lit(0.73))).select("student_id").withColumn("grp", F.lit("high"))
    grp = low.unionByName(high)

    labeled = full_df.join(grp, "student_id", "inner").where(F.col("kp").isNotNull())

    hi = labeled.where(F.col("grp") == "high").groupBy("kp").agg(F.avg(F.col("is_correct").cast("double")).alias("hi_acc"))
    lo = labeled.where(F.col("grp") == "low").groupBy("kp").agg(F.avg(F.col("is_correct").cast("double")).alias("lo_acc"))

    di_df = (
        hi.join(lo, "kp", "outer")
        .fillna({"hi_acc": 0.0, "lo_acc": 0.0})
        .withColumn("di", F.greatest(F.lit(0.0), F.least(F.lit(1.0), F.col("hi_acc") - F.col("lo_acc"))))
        .select(F.col("kp").alias("knowledge_point"), "di")
    )

    # 8) 汇总 Si
    merged = (
        mi_df.join(ci_df, "knowledge_point", "left")
             .join(ri_df, "knowledge_point", "left")
             .join(di_df, "knowledge_point", "left")
             .fillna({"ci": 0.0, "ri": 0.5, "di": 0.0})
    )

    scored = (
        merged.withColumn(
            "si",
            (F.lit(1.0) - F.col("mi")) * F.lit(0.3)
            + F.col("ci") * F.lit(0.2)
            + F.col("ri") * F.lit(0.3)
            + F.col("di") * F.lit(0.2)
        )
        .select(
            F.lit(int(student_id)).alias("student_id"),
            "knowledge_point",
            "mi", "ci", "ri", "di", "si"
        )
    )

    # 9) 写入 weak_point_calc（每次刷新新增一批）
    (
        scored.write.format("jdbc")
        .option("url", JDBC_URL)
        .option("dbtable", "weak_point_calc")
        .option("user", DB["user"])
        .option("password", DB["password"])
        .mode("append")
        .save()
    )

    return True


if __name__ == "__main__":
    # 支持命令行：python spark/weak_point_analysis.py 123
    import sys
    sid = int(sys.argv[1]) if len(sys.argv) > 1 else None
    if sid is None:
        raise SystemExit("usage: python spark/weak_point_analysis.py <student_id>")
    analyze_student_to_calc(sid)
    print("✅ Spark 分析完成")
