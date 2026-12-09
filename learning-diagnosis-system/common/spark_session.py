import os
from pathlib import Path
from pyspark.sql import SparkSession
from config import BASE_DIR


def get_spark():
    jar = Path(os.getenv("MYSQL_JDBC_JAR", "jars/mysql-connector-j-8.3.0.jar"))
    if not jar.is_absolute():
        jar = BASE_DIR / jar
    if not jar.is_file():
        raise FileNotFoundError("MySQL JDBC driver missing; set MYSQL_JDBC_JAR in .env")
    spark = (
        SparkSession.builder
        .appName("EduAnalysis")
        .master(os.getenv("SPARK_MASTER", "local[*]"))
        .config("spark.jars", str(jar))
        .config("spark.driver.extraClassPath", str(jar))
        .getOrCreate()
    )
    spark.sparkContext.setLogLevel("WARN")
    return spark
