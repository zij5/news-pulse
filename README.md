# NewsPulse —— 个人专属 AI 新闻大脑（云端定时抓取 + 鸿蒙 5 独立 App）

每天北京时间 **08:00（早报）** 与 **20:00（晚报）**，在 GitHub Actions 云端自动抓取 **科技、AI、前沿材料、财经** 四大板块新闻，由 **DeepSeek** 精选 **30 条** 并生成「首页卡片速览 + 完整中文深度解读」，再自动同步到国内直连的 Gitee 数据仓库，供鸿蒙 5 独立 App 随时免外网拉取与本地离线保存。

---

## 目录结构

```text
news-pulse/
├── config/sources.yaml          # 四大板块 RSS 信源与条数配额（科技8 + AI8 + 前沿材料7 + 财经7 = 30条）
├── scripts/fetch_and_build.py   # 并发抓取 + 去重 + DeepSeek 加工 + 生成 JSON
├── scripts/sync_gitee.py        # 同步最新 JSON 到 Gitee（国内直连，不含任何密钥与源码）
├── data/                        # 生成的标准化静态 API（供鸿蒙 5 App 读取）
│   ├── latest.json              # 最新一期 30 条
│   ├── index.json               # 最近 60 期目录索引
│   └── issues/                  # 历史按期归档
└── .github/workflows/daily_news.yml  # 每日 08:00 / 20:00 定时任务
```

---

## 云端 5 分钟零成本部署步骤

1. **创建 GitHub 仓库**（私有或公开均可），把本目录推送到你的 GitHub 仓库。
2. **创建 Gitee 公开数据仓库**（如 `news-pulse-data`，勾选初始化 README 即可），在 Gitee 个人设置 -> 私人令牌里生成一个带 `projects` 权限的 Token。
3. **在 GitHub 仓库配置 Secrets**（`Settings -> Secrets and variables -> Actions -> New repository secret`）：
   - `DEEPSEEK_API_KEY`：你的 DeepSeek API Key
   - `GITEE_TOKEN`：你的 Gitee 私人令牌
   - `GITEE_OWNER`：你的 Gitee 用户名（URL 里的那段英文/拼音名）
   - `GITEE_REPO`：你的 Gitee 数据仓库名（例如 `news-pulse-data`）
4. **手动触发首测**：在 GitHub 仓库 `Actions -> NewsPulse Daily News Pipeline -> Run workflow` 点击运行，约 1~2 分钟后即可在 Gitee 仓库的 `data/latest.json` 看到完整 30 条中文 AI 早/晚报！
   - 鸿蒙 App 国内直连拉取地址格式：
     `https://gitee.com/<GITEE_OWNER>/<GITEE_REPO>/raw/master/data/latest.json`

---

## 本地测试命令

```powershell
pip install -r requirements.txt

# 1. 不消耗 DeepSeek Token，真实测试所有 RSS 源抓取与输出结构
python scripts/fetch_and_build.py --dry-run

# 2. 如需本地用 DeepSeek 实跑一期，先复制 .env.example 为 .env 并填入 DEEPSEEK_API_KEY
python scripts/fetch_and_build.py
```
