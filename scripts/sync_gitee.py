#!/usr/bin/env python3
"""
将 data/ 下的 latest.json、index.json 与最新一期 issues/*.json
通过 Gitee OpenAPI v5 自动同步到 Gitee 公开仓库，供鸿蒙 5 App 在国内免外网直连秒拉！
（不会上传源码或任何密钥，仅同步公开新闻 JSON 数据）
"""

from __future__ import annotations

import base64
import json
import logging
import os
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("sync-gitee")


def upload_or_update_file(
    owner: str,
    repo: str,
    branch: str,
    token: str,
    remote_path: str,
    local_file: Path,
    commit_msg: str,
) -> bool:
    api_url = f"https://gitee.com/api/v5/repos/{owner}/{repo}/contents/{remote_path}"
    content_b64 = base64.b64encode(local_file.read_bytes()).decode("ascii")

    # 1. 查询远端是否已存在该文件，获取 sha
    sha = None
    get_resp = requests.get(
        api_url,
        params={"access_token": token, "ref": branch},
        timeout=20,
    )
    if get_resp.status_code == 200:
        data = get_resp.json()
        if isinstance(data, dict) and data.get("sha"):
            sha = data["sha"]

    payload = {
        "access_token": token,
        "content": content_b64,
        "message": commit_msg,
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha
        resp = requests.put(api_url, data=payload, timeout=30)
    else:
        resp = requests.post(api_url, data=payload, timeout=30)

    if resp.status_code in (200, 201):
        logger.info("同步成功 -> %s/%s:%s", owner, repo, remote_path)
        return True

    logger.error(
        "同步失败 [%s] HTTP %s: %s",
        remote_path,
        resp.status_code,
        resp.text[:300],
    )
    return False


def main() -> int:
    load_dotenv(ROOT_DIR / ".env")

    token = os.getenv("GITEE_TOKEN", "").strip()
    owner = os.getenv("GITEE_OWNER", "").strip()
    repo = os.getenv("GITEE_REPO", "").strip()
    branch = os.getenv("GITEE_BRANCH", "master").strip() or "master"

    if not (token and owner and repo):
        logger.info("未配置 GITEE_TOKEN / GITEE_OWNER / GITEE_REPO，跳过 Gitee 同步。")
        return 0

    latest_file = DATA_DIR / "latest.json"
    index_file = DATA_DIR / "index.json"
    if not latest_file.exists():
        logger.error("未找到 %s，请先运行 fetch_and_build.py", latest_file)
        return 1

    latest_data = json.loads(latest_file.read_text(encoding="utf-8"))
    issue_id = latest_data.get("issue_id", "unknown")
    issue_file = DATA_DIR / "issues" / f"{issue_id}.json"
    commit_msg = f"chore(news): update {issue_id}"

    files_to_sync = [
        ("data/latest.json", latest_file),
        ("data/index.json", index_file),
    ]
    if issue_file.exists():
        files_to_sync.append((f"data/issues/{issue_id}.json", issue_file))

    # 同步深度周报与云端频道配置（若存在）
    weekly_dir = DATA_DIR / "weekly"
    weekly_latest = weekly_dir / "latest.json"
    weekly_index = weekly_dir / "index.json"
    if weekly_latest.exists():
        files_to_sync.append(("data/weekly/latest.json", weekly_latest))
        try:
            w_data = json.loads(weekly_latest.read_text(encoding="utf-8"))
            wid = str(w_data.get("week_id", "")).strip()
            if wid:
                w_file = weekly_dir / f"{wid}.json"
                if w_file.exists():
                    files_to_sync.append((f"data/weekly/{wid}.json", w_file))
        except Exception:
            pass
    if weekly_index.exists():
        files_to_sync.append(("data/weekly/index.json", weekly_index))

    sources_json = ROOT_DIR / "config" / "sources.json"
    if sources_json.exists():
        files_to_sync.append(("config/sources.json", sources_json))

    all_ok = True
    for remote_path, local_path in files_to_sync:
        if local_path.exists():
            ok = upload_or_update_file(
                owner, repo, branch, token, remote_path, local_path, commit_msg
            )
            all_ok = all_ok and ok

    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
