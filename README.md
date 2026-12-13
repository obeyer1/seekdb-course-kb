# 基于 SeekDB 的智能课程管理与学习知识库系统

课程实验题目二。当前版本提供 FastAPI 后端、SeekDB 五张业务表，以及登录、教师课程管理、学生选退课与课程资料管理。教师和学生可以在浏览器打开课程工作台操作，接口也可通过 Swagger 调试。课程问答使用本机中文 Embedding、SeekDB 和 DeepSeek。

开发过程、数据关系、接口和事务设计见 [开发文档](docs/development.md)。

## 本机启动

使用 Python 3.13、`uv` 和 SeekDB 1.4.0.0。若使用 Homebrew 安装的 SeekDB，先在本机启动：

```sh
seekdb-start
seekdb-status
```

从仓库根目录执行。如果当前 SeekDB 实例已设置密码，请先按[连接排查](#seekdb-已启动但初始化失败)配置数据库密码。

```sh
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python -r requirements.txt
source .venv/bin/activate
python -m app.manage init-db
python -m app.manage create-user teacher1 teacher "实验教师"
python -m app.manage create-user student1 student "实验学生"
export COURSE_KB_JWT_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

创建账号时终端会提示输入两次密码。生成的签名密钥仅在当前 shell 有效，重启时换密钥会使旧令牌失效。初始化会创建 `course_kb` 数据库，重复执行会保留已有记录，并补齐旧版资料表缺失的文件列。

默认连接本机 SeekDB 的 2881 端口。应用在没有设置环境变量时尝试用 `root` 和空密码连接。如果现有实例配置了密码，请在初始化和启动前设置同一组连接参数：

| 环境变量 | 默认值 |
| --- | --- |
| `COURSE_KB_DB_HOST` | `127.0.0.1` |
| `COURSE_KB_DB_PORT` | `2881` |
| `COURSE_KB_DB_USER` | `root` |
| `COURSE_KB_DB_PASSWORD` | 空 |
| `COURSE_KB_DB_SOCKET` | 空。设置后通过该 Unix socket 连接 SeekDB |
| `COURSE_KB_JWT_SECRET` | 必填，至少 32 字节 |

### SeekDB 已启动但初始化失败

`seekdb-start` 显示进程启动成功后，SQL 端口可能还需几秒才能接受连接。`init-db` 会在临时连接失败时重试。认证失败会直接提示检查账号和密码。

在 macOS 默认的 zsh 中输入现有 SeekDB 账号的密码时，可以用下面的方式让终端不显示密码。若 Uvicorn 已运行，先用 **Ctrl+C** 停止它。将启动命令放在同一个终端执行，以便 FastAPI 读到连接配置。

```zsh
read -rs 'COURSE_KB_DB_PASSWORD?SeekDB 数据库密码: '
echo
export COURSE_KB_DB_PASSWORD
python -m app.manage init-db &&
  python -m app.manage create-user teacher1 teacher "实验教师" &&
  python -m app.manage create-user student1 student "实验学生"
```

数据库密码用于连接 SeekDB。创建教师和学生账号时会分别提示设置两次应用登录密码，输入过程也不会回显。如果账号已经创建成功，直接跳过该账号的创建命令。

## 浏览器验证

打开 [课程工作台](http://127.0.0.1:8000/)。可以使用启动时创建的教师与学生账号按下面的顺序操作。

1. 教师登录后进入「课程管理」，新建一门容量为 1 的课程。页面应显示创建成功和 `0 / 1`。也可以打开「编辑课程」修改简介。
2. 退出教师账号并登录学生账号。从「课程列表」找到这门课，点击「选课」。课程应显示「已选课」和 `1 / 1`，并出现在「我的课程」。
3. 在「我的课程」点击「退课」并确认。课程应从已选列表消失，回到「课程列表」后人数恢复为 `0 / 1`。

### 资料管理

1. 教师从自己的课程卡片进入「课程资料」，上传一份公共课件。可以编辑标题、替换文件和删除。
2. 已选课的学生从课程卡片进入「课程资料」，可以下载公共课件并上传自己的私人笔记。只能编辑和删除自己的资料。未选课或退课后，课程卡片不会提供资料入口。
3. 资料支持 PDF、DOCX、PPTX、TXT 和 Markdown，每份最多 5 MiB。用另一个已选学生账号登录时，只能看到公共课件和该账号自己的资料。

### 条件查询与统计

- 课程页按课程名称或授课教师查找，支持有余量、已满员筛选。顶部统计覆盖所有匹配课程，课程卡片显示选课人数以及当前账号可见的资料数量。
- 资料页按资料标题或文件名查找。已选课学生可筛选公共资料或本人私人资料，资料数量随筛选更新。
- 本机演示中，可在课程页搜索「课程资料演示」。用 `teacher_demo`、`student_demo` 和 `student_demo2` 查看同一门课，对照可见资料数量。演示环境原有公共课件和 `student_demo` 的私人笔记可供核对。

### 课程问答（RAG）

1. 用已有的数据库连接配置运行 `python -m app.manage init-db`，给旧库补上资料版本字段。
2. 在启动 FastAPI 的进程中配置 `DEEPSEEK_API_KEY`。已建立本机忽略文件 `.env.deepseek` 时，可以在仓库根目录运行：

   ```sh
   python -m uvicorn app.main:app --env-file .env.deepseek --host 127.0.0.1 --port 8000
   ```

3. 第一次运行需联网下载 384 维本机模型，模型缓存保存在 `.seekdb/models`。要提前下载并确认模型能运行，可以执行：

   ```sh
   python -c 'import json; from app.embeddings import embed_texts; print(len(json.loads(embed_texts(["课程资料"])[0])))'
   ```

4. 学生选课后，打开该课的「课程资料 → 课程问答」。用演示课件和个人笔记提问，检查回答里的引用序号和下方来源。密钥由后端读取，只有问题和本次检索匹配的授权片段交给 DeepSeek。

可把 [BCNF 示例讲义](examples/bcnf-lesson.md) 作为教师公共资料上传，然后问「什么是 BCNF？」或「示例中哪条依赖违反 BCNF，为什么？」。

## 接口验证

打开 [健康检查](http://127.0.0.1:8000/health)和 [Swagger 接口文档](http://127.0.0.1:8000/docs)。

1. 教师调用 `POST /auth/login` 后，在 **Authorize** 粘贴教师令牌。用 `POST /courses` 创建课程，例如 `{"title":"数据库系统","description":"数据库课程实验","capacity":1}`，记下返回的课程 ID。
2. 学生登录并用 **Authorize** 切换令牌。查 `GET /courses`，调用 `POST /courses/{id}/enrollment` 选课，再用 `GET /me/courses` 确认课程已出现。
3. 用同一个学生重复选课，应返回 409。调用 `DELETE /courses/{id}/enrollment` 退课，重新查看已选课程应为空。课程详情的 `enrolled_count` 应恢复为 0。
