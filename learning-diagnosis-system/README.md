此项目为我的个人毕业设计项目，是一个基于 Flask、MySQL、PySpark 和Agent在线决策机制的学生薄弱知识点诊断与个性化干预系统。项目流程为学生答题数据写入 attempt，Spark按知识点计算薄弱指标，StudentDiagnosisAgent生成诊断结果；核心的OnlineUtilityAgent再根据学生状态选择干预动作，并通过pending和延迟reward根据后续学习效果更新参数，形成作答、诊断、干预、反馈、优化闭环。
## 功能
| 角色 / 模块 | 源码包含的功能 |
| --- | --- |
| 学生 | 学习诊断、薄弱知识点、学习计划、练习与反馈 |
| 教师 | 学生概览、风险查看、诊断详情、题目推送与干预 |
| 管理员 | 学生与教师管理、分配关系、题库、周报、Agent 权重与隐私审计 |
| 分析 | Spark 薄弱点计算、在线动作选择、奖励反馈与权重更新 |
| 隐私 | 字段加密、账号哈希检索、访问审计 |

## 目录
api/                    Flask API 蓝图
agent/                  诊断、干预、在线效用学习与权重更新
common/                 加密、审计、分析规则与 Spark 会话
spark/                  薄弱点分析及周报
templates/              Jinja2 页面与前端交互
tests/                  无数据库基础回归测试
docs/                   数据库与发布说明
config.py               统一环境变量配置
db.py                   数据库连接入口
integration_example.py  Agent 与业务流程集成
run.py                  Web 启动入口

## 本地准备
验证环境为 Python 3.13、PySpark 4.0.1。Spark分析还需Java 17或以上版本和MySQL、JDBC驱动。数据库请使用与原始表结构兼容的MySQL实例。依赖范围见 `requirements.txt`，这些范围不是所有版本组合的兼容性承诺。
在项目根目录执行（Windows PowerShell）：
```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
.\.venv\Scripts\python.exe -c "import secrets,base64; print('SECRET_KEY='+secrets.token_hex(32)); print('APP_ENC_KEY='+base64.b64encode(secrets.token_bytes(32)).decode())"
```
将输出的两个值填入'.env'，再填写自己的'DB_*'配置。SECRET_KEY至少32个字符；'APP_ENC_KEY'必须是32字节随机密钥的Base64编码，缺失或格式错误会拒绝启动。
下载MySQL Connector/J，将JAR放在本地'jars/'目录，并在'.env'设置'MYSQL_JDBC_JAR'。驱动不随仓库分发。相对路径以项目根目录为基准。
先按 [数据库初始化说明](docs/DATABASE.md) 创建空库、导入结构并创建首个管理员。然后启动应用：
```powershell
.\.venv\Scripts\python.exe run.py
```
浏览器访问 `http://127.0.0.1:5000`。仓库不附带公共默认管理员账号，也不包含真实学生数据。
Linux/ macOS使用'python3 -m venv .venv'、'.venv/bin/python'和'cp .env.example .env'完成对应操作。
