# 验证结果

- Python 3.13.7，Flask 3.1.3，PyMySQL 1.2.4，NumPy 2.5.5，cryptography 51.0.1，python-dotenv 1.2.4，PySpark 4.0.1。
- `python -m unittest discover -s tests -v`：7 项测试通过，其中页面测试覆盖 16 个路径。
- 全部 Python 文件通过 AST 语法检查。
- 发布源码未检出原包固定数据库密码、会话密钥、加密开发密钥及默认账户密码字面量。
- ZIP 排除缓存与字节码，不包含 .env、运行参数、验证虚拟环境或真实数据库数据。
- 在独立的 MySQL 8.0.42 空库导入结构，确认生成 28 张表和 2 个视图。
- 以数据库应用账户创建首个管理员，通过 Flask 测试客户端验证管理员登录和会话。
- 尚未验证 Java / Spark 作业及完整业务流程。
- GitHub Actions 配置已添加，尚未在远程运行。
