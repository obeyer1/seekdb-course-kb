# 基于 SeekDB 的智能课程管理与学习知识库系统

课程实验题目二。教师和学生可以登录课程工作台，维护个人信息、修改密码、管理课程与资料或选退课。系统使用 FastAPI 和 SeekDB 六张业务表，接口可通过 Swagger 调试。资料上传后在本机建立索引。课程问答在 SeekDB 中结合向量和关键词检索，再由 DeepSeek 根据匹配的授权片段流式生成回答。学生可以点击编号定位并高亮引用原句，也可以回看和删除自己的问答历史。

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

创建账号时终端会提示输入两次密码。生成的签名密钥仅在当前 shell 有效，重启时换密钥会使旧令牌失效。初始化会创建 `course_kb` 数据库。

**已有数据库升级到 v0.6.0** 时，先停止旧服务，在原数据库连接环境中执行 `python -m app.manage init-db`，再启动新版。初始化会补齐问答历史表 `qa_history` 和旧库缺少的字段，包括用于句子定位的 `materials.indexed_document`。可以重复执行，不需要重建账号、重置密码或重新上传资料。使用独立演示实例时，记得先设置对应的 `COURSE_KB_DB_SOCKET`。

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

### 个人设置

教师和学生都可以从工作台导航栏打开「个人设置」。

- **个人信息**。用户名和角色只读。显示名称去掉首尾空白后须为 1–80 个字符。保存后侧栏立即更新。教师改名后，课程卡片和按教师姓名搜索的结果也会更新。登录仍使用原用户名。
- **修改密码**。填写原密码，再输入两次相同的新密码。新密码须为 8–128 个字符，不能与原密码相同，首尾空格也算密码的一部分。原密码错误时可以在当前窗口重试。
- **重新登录**。修改成功后页面返回登录页，使用新密码登录。该账号在其他标签页和设备的旧令牌会在下一次请求时失效。验证时建议使用自己的测试账号，避免影响共用演示账号。

### 资料管理

1. 教师从自己的课程卡片进入「课程资料」，上传一份公共课件。可以编辑标题、替换文件和删除。
2. 已选课的学生从课程卡片进入「课程资料」，可以下载公共课件并上传自己的私人笔记。只能编辑和删除自己的资料。未选课或退课后，课程卡片不会提供资料入口。
3. 资料支持 PDF、DOCX、PPTX、TXT 和 Markdown，每份最多 5 MiB。用另一个已选学生账号登录时，只能看到公共课件和该账号自己的资料。

### 条件查询与统计

- 课程页按课程名称或授课教师查找，支持有余量、已满员筛选。顶部统计覆盖所有匹配课程，课程卡片显示选课人数以及当前账号可见的资料数量。
- 资料页按资料标题或文件名查找。已选课学生可筛选公共资料或本人私人资料，资料数量随筛选更新。
- 本机演示中，可在课程页搜索「课程资料演示」。用 `teacher_demo`、`student_demo` 和 `student_demo2` 查看同一门课，对照可见资料数量。演示环境原有公共课件和 `student_demo` 的私人笔记可供核对。

### 课程问答（RAG）

按[本机启动](#本机启动)完成数据库初始化或升级后，已有的有效分块会复用，尚未处理的附件由后台补齐。无需单独启动任务进程或配置额外的消息队列。

1. 首次处理资料需要联网下载 384 维多语言 MiniLM 模型，缓存位于 `.seekdb/models`。建议在演示前运行下面的命令，确认输出为 `384`。

   ```sh
   python -c 'import json; from app.embeddings import embed_texts; print(len(json.loads(embed_texts(["课程资料"])[0])))'
   ```

2. 在 FastAPI 进程中配置 `DEEPSEEK_API_KEY`。如果已经把密钥保存在本机忽略文件 `.env.deepseek`，可用下面的命令启动服务。后台索引由 FastAPI 随服务启动，建立索引不需要 DeepSeek 密钥。

   ```sh
   python -m uvicorn app.main:app --env-file .env.deepseek --host 127.0.0.1 --port 8000
   ```

3. 教师上传 [BCNF 示例讲义](examples/bcnf-lesson.md)。学生选课后，可以再上传一份写有“我的复习代号是松塔314”的私人笔记。文件上传后即可下载，当前页有待处理的资料时会自动刷新状态。
4. 学生从「课程资料 → 课程问答」提问。先问“什么是 BCNF？”，再问“结合课件和我的笔记，解释 BCNF 与 3NF 的区别，并告诉我复习代号”。检查引用里的资料名称、范围和原文。换另一位学生提问，应看不到前一位学生的代号。
5. 生成时，页面逐步显示文字。点击「停止生成」会清除草稿、保留问题。回答完成后，点击正文中的 `[1]` 或来源卡片的「定位原文」，可以查看高亮的原句和对应的 PDF 页、幻灯片、Word 段落或文本行号。试问“BCNF 的定义是什么？选课表为什么违反 BCNF，应该怎么拆表？”分别点击定义与拆表方案的编号，应定位到示例讲义第 5 行和第 15 行。
6. 切到「问答历史」，可以按时间倒序翻页、查看详情、重新提问或删除单条记录。历史只对仍在选课的本人开放。资料被替换、删除或收回权限后，历史列表保留问题，旧回答和引用不再展示。历史不会自动发送给模型。新版回答按句定位，升级前缺少句子坐标的历史仍按片段定位。

已有客户端可继续使用 `POST /courses/{id}/ask`。工作台通过 `POST /courses/{id}/ask/stream` 接收 SSE。如经过反向代理，请关闭此路径的响应缓冲。接口、历史保存规则和并发验证见[开发文档第 10 节](docs/development.md#10-第三阶段)。

| 资料状态 | 如何处理 |
| --- | --- |
| 等待建立索引 / 正在建立索引 | 可以继续使用工作台。等目标资料就绪后再提问 |
| 可用于问答 | 已完成本机解析和向量化 |
| 未提取到文字 | 可下载原文件。扫描件可替换成带文字层的 PDF 或 UTF-8 文本 |
| 索引失败 | 上传者可检查文件和本机模型后点击「重试索引」，或替换附件 |

问答只检索已就绪的教师公共资料和本人私人资料。部分资料尚未就绪时，页面会提示本次回答的覆盖范围。没有相关片段时直接返回提示，不调用 DeepSeek。每份附件最多索引 6 万字符，PDF 最多处理前 100 页，暂不支持 OCR。

### 账号和检索回归测试

在已激活的虚拟环境中执行。默认只运行本地单元测试，显式设置 `COURSE_KB_TEST_SEEKDB=1` 后才会创建测试库。

```sh
python -m unittest discover -v
uv pip install "httpx2==2.18.1"
# 只测账号功能，无需下载向量模型
COURSE_KB_TEST_SEEKDB=1 python -m unittest tests.test_account -v
# 包含账号、并发、资料索引、检索、流式回答和历史的全部测试
COURSE_KB_TEST_SEEKDB=1 python -m unittest discover -v
```

集成测试使用当前数据库连接配置，创建随机命名的 `course_kb_test_*` 临时库，结束时删除该库。测试账号需有建库和删库权限。测试模拟 DeepSeek 响应，不需要 API Key。样题和预期来源见 [检索评测集](tests/rag_cases.json)，检索评测见[第 09 节](docs/development.md#09-带资料权限的课程问答)，真实 API 与浏览器验证见[第 11 节](docs/development.md#11-句子级引用定位)。

## 接口验证

打开 [健康检查](http://127.0.0.1:8000/health)和 [Swagger 接口文档](http://127.0.0.1:8000/docs)。

登录并授权后，`GET /auth/me` 可查看本人信息，`PATCH /auth/me` 只接受 `display_name`。调用 `PUT /auth/me/password` 时提交 `current_password` 和 `new_password`。成功返回 204 后，需重新登录并在 Swagger 中更新令牌。

1. 教师调用 `POST /auth/login` 后，在 **Authorize** 粘贴教师令牌。用 `POST /courses` 创建课程，例如 `{"title":"数据库系统","description":"数据库课程实验","capacity":1}`，记下返回的课程 ID。
2. 学生登录并用 **Authorize** 切换令牌。查 `GET /courses`，调用 `POST /courses/{id}/enrollment` 选课，再用 `GET /me/courses` 确认课程已出现。
3. 用同一个学生重复选课，应返回 409。调用 `DELETE /courses/{id}/enrollment` 退课，重新查看已选课程应为空。课程详情的 `enrolled_count` 应恢复为 0。
