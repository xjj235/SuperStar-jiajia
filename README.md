# SuperStar-jiajia

超星学习通 / 尔雅 / 泛雅 自动刷课脚本，在原版基础上接入 **DeepSeek** 答题，并带一个**会自我迭代的题库**。

- 视频 / 音频 / 文档 / 阅读 / 空页面 / 章节测验 / 讨论 / 投票问卷 / 直播 任务点
- 答题走 DeepSeek（文字 + 图片 OCR），可多题库顺序回退
- 答过的题进本地题库（SQLite），下次同题直接命中
- 提交后回读页面抓「正确答案」，自动纠正题库里错的答案

## 快速开始

```bash
pip install -r requirements.txt
cp config_template.ini config.ini   # Windows: copy config_template.ini config.ini
# 编辑 config.ini 填账号、密码、DEEPSEEK_API_KEY
python main.py -c config.ini
```

也可以只用命令行（不需要配置文件）：

```bash
python main.py -u 手机号 -p 密码 -l 课程ID,课程ID
```

- `-c` 配置文件；`-u/-p` 账号密码；`-l` 课程 ID 列表（逗号分隔，留空=全部课程）
- `-s` 倍速（默认 1，最大 2）；`-j` 并发章节数（默认 4）；`-v` 调试日志
- `-a` 任务点关闭时的行为：`retry` / `continue`

## DeepSeek 配置

`[tiku]` 段：

```ini
provider = TikuDeepSeek
api_key = sk-你的key
```

- 也可以不写 `api_key`，改用环境变量 `DEEPSEEK_API_KEY`（优先级更高，推荐）
- 多题库回退：`provider = TikuDeepSeek,TikuGo,TikuYanxi`，按顺序查，前面查不到才查后面
- `submit = true` 才会真正提交测验；`cover_rate` 是提交所需的最低覆盖率
- 默认模型 `deepseek-flash`（DeepSeek-V4.1-Flash，支持图片输入），可用 `deepseek_text_model` / `deepseek_vision_model` 覆盖
- 联网搜索兜底走 `https://api.deepseek.com/anthropic/v1/messages`，可用 `deepseek_enable_web_search=false` 关掉

## 自迭代题库

`[bank]` 段控制，默认开启：

```ini
[bank]
enabled = true
path = question_bank.sqlite3
min_confidence = 0.5
learn_after_submit = true
```

工作方式：

1. 答题前先按「题干归一化 + 题型」查题库，命中直接填
2. 没命中才问 DeepSeek，答案写进题库
3. 提交后重新拉一次作业页面，抓「正确答案」：和题库不一致就改过来并标记为已验证
4. 之后的同题（换作业、换账号）直接用修正后的答案

题库落盘在 `question_bank.sqlite3`（不进 git，见 `.gitignore`）。云端跑出来的题库有三重兜底，缓存过期也不会丢：

1. **seed 种子**：`seed/question_bank.sqlite3` 在仓库里，每次运行先合并进本地库（按来源优先级，已验证答案优先）
2. **artifact**：每次运行结束上传 `question-bank`，保留 90 天
3. **回写**：运行结束把最新库同步回 `seed/question_bank.sqlite3` 并自动提交

本地取云端题库：

```bash
gh run download --repo <owner>/<repo> --name question-bank -D _bank_dl
python tools/bank_sync.py _bank_dl/question_bank.sqlite3
```

`tools/bank_sync.py` 不带参数时只打印本地题库统计。

### 回写失败怎么救

回写步骤不会再因为并发而报错（内部是 fetch + reset + 重新合并 + 重试 3 次，永远线性提交）。
如果某次运行确实没能推上去（被取消、网络异常等），数据仍在 artifact 里，一条命令补回：

```bash
python tools/recover_banks.py            # 只合并，先看会补多少
python tools/recover_banks.py --push     # 合并后提交并推送
python tools/recover_banks.py --run 46603573547   # 只捞某一次运行
```

它会自动找出所有 `question-bank*` 产物，按名字并进对应的 `seed/question_bank*.sqlite3`，
只增不减（来源优先级 correct > verified > ai > provider），所以放心重复跑。

装好后可以先跑离线自检：

```bash
python selftest.py
```

## 部署到 GitHub Actions

1. 账号直接写在对应 workflow 的启动命令里（一个账号一个文件）：
   `.github/workflows/main.yml`、`.github/workflows/account3.yml`、`.github/workflows/account4.yml`
   ```yaml
   python main.py -u "你的账号" -p "你的密码"                          # 不写 -l = 学习账号下全部未结束课程
   python main.py -u "你的账号" -p "你的密码" -l "课程ID1,课程ID2"     # 只刷指定课程
   ```
2. `DEEPSEEK_API_KEY` 放 Secrets：仓库 → Settings → Secrets and variables → Actions
3. workflow 里已固定 `TIKU_SUBMIT: "true"`：章节测验必须真提交，否则上一章不算完成，后面章节会一直「未开启」
4. 触发方式：手动 Run workflow，或者改对应的 workflow 文件后 push（只触发改动的那个，不排队；同一个 workflow 新运行会取消旧的）
5. 运行前先跑「语法与自检」门禁（compileall + selftest），代码有问题几秒内就红，不会白跑几小时
6. 时间预算：job 上限 350 分钟，主程序到 320 分钟先发 SIGINT 优雅收尾；不管正常结束、失败还是超时，都会先把本次学到的答案回写种子
7. 题库：三个账号的种子在开跑前全部互相合并，任一账号学到的答案三个账号都能用；回写失败时日志会提示用 `tools/recover_banks.py` 从 artifact 补回
8. 明文写进 workflow 会随仓库公开，**不要把仓库设为 Public**，或在跑通后把账号改回 Secrets

## 章节未开启

「章节未开启」的原因按出现频率排：

1. **上一章节的章节测验没提交**（保存≠提交）——workflow 已固定 `TIKU_SUBMIT: "true"`
2. **章节里有任务点没被识别**——视频/讨论卡的 `jobid` 有时只写在 `property._jobid` 里，漏了就会整章永远算不完
3. **讨论任务点没回复**——现在会自动进话题页回复一条（内容由 DeepSeek 生成），回复过的不重复发
4. **投票/问卷任务点没做**——现在会自动拉取问卷、按第一项作答并调 `job/vote` 登记完成（匿名问卷，不影响判定）
4. 章节真的过期关闭

处理方式：

- 闯关课程（章节列表带「需完成之前闯关任务点」）自动切成**顺序解锁模式**（`jobs` 强制为 1）
- 遇到未开启先找**前置阻塞章节**，把前面的章节重新拉回来做，而不是原地空等
- 前置都完成了还不开，按 60/120 秒再试 3 次，仍不开则判定「定时开放/教师锁定」跳过
- 被前置阻塞的章节按 15/30/60/120/240/300 秒退避，最多 `notopen_max_tries` 次（默认 8，见 `[common]`）
- 跑完会打印 `章节统计: 成功 x / 未开启 y / 失败 z` 并逐条列出，不再是逐条刷 error 让人误以为全部成功
- 任务点识别数量和章节标注不一致时会告警，不再静默跳过
- 已作答且有成绩的章节测验**默认不再重做**（超星按最后一次提交记分，重做答低会覆盖原来的 100 分）；确实需要重做时设 `allow_retake = true`
- **成绩未达及格线（平台提示「请重做」）的测验会自动重做**：提交后若章节仍未记为完成，程序会从「已批阅」页学习上一轮错题的标准答案，再重做一至两轮，正确率逐轮提高
- 无 job 标记的作业/测验卡片不再直接丢弃：先探测入口，403 无权限的按中性结果忽略，能打开且需要重做时自动作答
- 章节测验覆盖率不到 `cover_rate`（默认 90%）时只保存不提交；如果某个章节一直卡在这里，可临时调低 `TIKU_COVER_RATE`（如 0.5）
- 想直接跳过用 `notopen_action = continue`；想手动确认用 `-a ask`

## 日志

- 终端里视频任务显示 tqdm 进度条；CI/重定向（非终端）环境改成每 10% 打一行，不会再每秒刷一行进度条。
- 非终端环境自动关闭颜色，日志里不会出现 ANSI 转义符（`^[[32m` 之类）。
- 可选环境变量：`CX_PROGRESS=0` 彻底关掉进度输出、`CX_NO_COLOR=1` 强制关颜色、`CX_LOG_FILE=acc3.log` 分开写不同账号的日志文件。

## 目录

```
main.py              入口：配置 → 登录 → 课程 → 章节 → 任务点
api/base.py          Chaoxing 核心（登录/课程/章节/视频/文档/测验/讨论/投票）
api/answer.py        题库框架（provider 调度、查询、写回题库）
api/tiku_deepseek.py DeepSeek 答题 + 讨论回复（四级兜底 + 图片 OCR）
api/quiz.py          题干归一化 / 答案匹配（不盲猜）
api/question_bank.py 自迭代题库（SQLite）
api/decode.py        任务点解析（卡片/题目/选项/图片/讨论/投票）
api/cxsecret_font.py 字体加密题解密
tools/bank_sync.py   题库合并（云端 → 本地）
seed/                题库种子（云端回写）
selftest.py          离线自检
config_template.ini  配置模板
```

## 说明

- 与原版相比：答题不再"匹配不到就随机选 A"，匹配不到会留空或按开关随机；`-c` 指定的配置路径现在真正生效
- 仅供学习交流，使用产生的后果自负
