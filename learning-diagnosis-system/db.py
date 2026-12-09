import pymysql
from config import database_config


def get_db_connection():
    return pymysql.connect(**database_config())
