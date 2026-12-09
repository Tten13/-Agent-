# 学习诊断与个性化干预系统

个人毕业设计项目，基于 Flask、MySQL 和 PySpark，实现学生学习薄弱点分析、学习计划与练习、教师干预和管理端统计。项目包含基于线性效用模型的在线学习 Agent，根据反馈调整动作选择和权重。


## 功能

| 角色 / 模块 | 源码包含的功能 |
| --- | --- |
| 学生 | 学习诊断、薄弱知识点、学习计划、练习与反馈 |
| 教师 | 学生概览、风险查看、诊断详情、题目推送与干预 |
| 管理员 | 学生与教师管理、分配关系、题库、周报、Agent 权重与隐私审计 |
| 分析 | Spark 薄弱点计算、在线动作选择、奖励反馈与权重更新 |
| 隐私 | 字段加密、账号哈希检索、访问审计 |

功能列表根据源码整理，不代表已通过完整数据库联调。

## 目录

```text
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
```

## 本地准备

验证环境为 Python 3.13、PySpark 4.0.1。Spark 分析还需 Java 17 或以上版本和 MySQL JDBC 驱动。数据库请使用与原始表结构兼容的 MySQL 实例。依赖范围见 `requirements.txt`，这些范围不是所有版本组合的兼容性承诺。

在项目根目录执行（Windows PowerShell）：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
.\.venv\Scripts\python.exe -c "import secrets,base64; print('SECRET_KEY='+secrets.token_hex(32)); print('APP_ENC_KEY='+base64.b64encode(secrets.token_bytes(32)).decode())"
```

将输出的两个值填入 `.env`，再填写自己的 `DB_*` 配置。`.env` 不应提交到 GitHub。`SECRET_KEY` 至少 32 个字符；`APP_ENC_KEY` 必须是 32 字节随机密钥的 Base64 编码，缺失或格式错误会拒绝启动。

下载 MySQL Connector/J，将 JAR 放在本地 `jars/` 目录，并在 `.env` 设置 `MYSQL_JDBC_JAR`。驱动不随仓库分发。相对路径以项目根目录为基准。

先按 [数据库初始化说明](docs/DATABASE.md) 创建空库、导入结构并创建首个管理员。然后启动应用：

```powershell
.\.venv\Scripts\python.exe run.py
```

浏览器访问 `http://127.0.0.1:5000`。仓库不附带公共默认管理员账号，也不包含真实学生数据。

Linux / macOS 使用 `python3 -m venv .venv`、`.venv/bin/python` 和 `cp .env.example .env` 完成对应操作。

## 测试

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

测试自行设置临时配置，禁止建立真实数据库连接，验证页面渲染、健康检查、未登录保护、统一配置、密钥校验与加解密。测试通过不等于 MySQL / Spark 业务联调通过。

## 数据与运行限制

- 原始运行产生的 Agent 参数不随源码发布；首次启动自动生成，已加入忽略规则。
- 原项目使用固定开发密钥加密的数据，不能用新密钥直接读取。若需要迁移旧数据，请在私有环境保留原密钥完成迁移，不要公开旧密钥或数据库导出。
- 在线 Agent 的部分待结算状态保存在进程内存中，重启会丢失；多进程共享状态尚未实现。
- 保留原项目主体业务逻辑。当前没有完成生产环境所需的完整安全审计、CSRF 防护、限流与部署验证，默认仅监听本机用于毕设展示。
- `api/learning_api.py` 和 `api/weak_point_api.py` 为原包保留模块，当前入口未注册；不将其列为已启用接口。

## 上传 GitHub

将本目录复制到一个独立位置，在 GitHub 创建空仓库，然后仅在复制后的项目根目录运行：

```powershell
git init
git add .
git status
git commit -m "Prepare graduation project source release"
git branch -M main
git remote add origin https://github.com/YOUR_USERNAME/YOUR_REPOSITORY.git
git push -u origin main
```

提交前确认不包含 `.env`、真实数据库导出、个人数据或本地环境。也可以在 GitHub 网页上传本目录中的文件；注意保留 `.gitignore`、`.env.example` 和 `.github/`。

## 使用许可

本次整理没有替作者选择开源许可证。公开展示源码不等于授予任意使用、修改或再分发许可；如希望正式开源，请由作者确定许可后添加 `LICENSE`。
