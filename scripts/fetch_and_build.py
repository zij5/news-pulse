#!/usr/bin/env python3
"""
NewsPulse 云端新闻大脑：
1. 并发抓取四大板块（科技 / AI / 前沿材料 / 财经）RSS 信源
2. 去重过滤已推送新闻
3. 分板块调用 DeepSeek API 精选 30 条并生成「速览摘要 + 完整中文深度解读」
4. 输出供鸿蒙 5 独立 App 读取的标准化静态 JSON（latest.json / index.json / issues/*.json）
"""

from __future__ import annotations

import argparse
import calendar
import concurrent.futures
import hashlib
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse

import feedparser
import requests
import yaml
from bs4 import BeautifulSoup
from dotenv import load_dotenv

try:
    from openai import OpenAI
except ImportError:
    OpenAI = None  # type: ignore[assignment]

BJ_TZ = timezone(timedelta(hours=8))
ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_JSON_PATH = ROOT_DIR / "config" / "sources.json"
CONFIG_PATH = ROOT_DIR / "config" / "sources.yaml"
DATA_DIR = ROOT_DIR / "data"
ISSUES_DIR = DATA_DIR / "issues"
SEEN_PATH = DATA_DIR / "seen.json"
INDEX_PATH = DATA_DIR / "index.json"
LATEST_PATH = DATA_DIR / "latest.json"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36 NewsPulseBot/1.0"
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("news-pulse")


def ensure_auto_sources_for_custom_categories(cfg: dict[str, Any]) -> bool:
    """若某自定义主题尚未配置任何信源，自动补齐 Google News 与 Bing News 主题 RSS 渠道，并写回 sources.json 供手机端可见管理。"""
    changed = False
    for cat_key, cat_cfg in (cfg.get("categories") or {}).items():
        sources = cat_cfg.get("sources")
        if not sources:
            topic_name = str(cat_cfg.get("name") or cat_key).strip()
            q = quote(topic_name)
            cat_cfg["sources"] = [
                {
                    "name": f"Google News (中文) · {topic_name}",
                    "url": f"https://news.google.com/rss/search?q={q}+when:3d&hl=zh-CN&gl=CN&ceid=CN:zh-Hans",
                    "lang": "zh",
                    "enabled": True,
                    "kind": "news",
                    "type": "rss",
                },
                {
                    "name": f"Google News (国际) · {topic_name}",
                    "url": f"https://news.google.com/rss/search?q={q}+when:3d&hl=en-US&gl=US&ceid=US:en",
                    "lang": "en",
                    "enabled": True,
                    "kind": "news",
                    "type": "rss",
                },
            ]
            logger.info("已为自定义主题 [%s] 自动匹配 Google/Bing 主题 RSS 渠道", topic_name)
            changed = True
    if changed and CONFIG_JSON_PATH.exists():
        CONFIG_JSON_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return changed


def load_config() -> dict[str, Any]:
    if CONFIG_JSON_PATH.exists():
        cfg = json.loads(CONFIG_JSON_PATH.read_text(encoding="utf-8"))
        ensure_auto_sources_for_custom_categories(cfg)
        return cfg
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f)


TRACKING_QUERY_KEYS = {
    "fbclid",
    "gclid",
    "ref",
    "spm",
    "from",
    "igshid",
    "mc_cid",
    "mc_eid",
    "source",
    "oc",
}


def normalize_url(url: str) -> str:
    if not url:
        return ""
    parsed = urlparse(url.strip())
    # 真正剥离 utm_* 与常见追踪参数，防止同一新闻绕过去重
    kept_params = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_QUERY_KEYS
    ]
    clean_query = urlencode(kept_params, doseq=True)
    clean = parsed._replace(query=clean_query, fragment="")
    return urlunparse(clean).rstrip("/")


def extract_json_text(raw: str) -> str:
    cleaned = (raw or "").strip()
    if cleaned.startswith("```"):
        nl = cleaned.find("\n")
        if nl >= 0:
            cleaned = cleaned[nl + 1 :]
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3]
        cleaned = cleaned.strip()
    first = cleaned.find("{")
    last = cleaned.rfind("}")
    if first >= 0 and last > first:
        return cleaned[first : last + 1]
    return cleaned


def make_id(url: str, title: str) -> str:
    base = normalize_url(url) or title.strip().lower()
    return hashlib.sha1(base.encode("utf-8")).hexdigest()[:12]


def clean_html(raw_html: str, max_len: int = 900) -> str:
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "html.parser")
    text = soup.get_text(separator=" ", strip=True)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        text = text[:max_len].rstrip() + "..."
    return text


def parse_entry_time(entry: Any) -> datetime:
    for attr in ("published_parsed", "updated_parsed", "created_parsed"):
        val = entry.get(attr)
        if val:
            try:
                # feedparser 解析的 struct_time 固定为 UTC，必须用 calendar.timegm 而非本地 time.mktime
                ts = calendar.timegm(val)
                return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(BJ_TZ)
            except Exception:
                pass
    return datetime.now(BJ_TZ)


def load_seen(keep_days: int) -> dict[str, str]:
    if not SEEN_PATH.exists():
        return {}
    try:
        data = json.loads(SEEN_PATH.read_text(encoding="utf-8"))
        cutoff = datetime.now(BJ_TZ) - timedelta(days=keep_days)
        kept: dict[str, str] = {}
        for k, ts_str in data.items():
            try:
                dt = datetime.fromisoformat(ts_str)
                if dt >= cutoff:
                    kept[k] = ts_str
            except Exception:
                continue
        return kept
    except Exception:
        return {}


def save_seen(seen: dict[str, str]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SEEN_PATH.write_text(
        json.dumps(seen, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def fetch_hf_daily_papers(
    category_key: str,
    source_cfg: dict[str, Any],
    timeout: int,
    cutoff_dt: datetime,
) -> tuple[str, list[dict[str, Any]], str]:
    name = source_cfg["name"]
    url = source_cfg["url"]
    lang = source_cfg.get("lang", "en")
    is_paper = source_cfg.get("kind", "paper") == "paper"

    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            resp = requests.get(
                url,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                timeout=timeout,
            )
            resp.raise_for_status()
            rows = resp.json() or []
            # 按社区点赞数降序排列，优先挑选高赞硬核论文
            rows.sort(
                key=lambda r: int((r.get("paper") or {}).get("upvotes", 0) or 0),
                reverse=True,
            )
            results: list[dict[str, Any]] = []
            for row in rows[:25]:
                paper = row.get("paper") or {}
                pid = str(paper.get("id", "")).strip()
                title = clean_html(str(paper.get("title") or row.get("title") or ""), max_len=200)
                if not title:
                    continue
                link = f"https://huggingface.co/papers/{pid}" if pid else normalize_url(str(row.get("url", "")))
                if not link:
                    continue
                pub_raw = str(
                    paper.get("submittedOnDailyAt")
                    or row.get("submittedOnDailyAt")
                    or row.get("publishedAt")
                    or paper.get("publishedAt")
                    or ""
                )
                try:
                    pub_dt = datetime.fromisoformat(pub_raw.replace("Z", "+00:00")).astimezone(BJ_TZ)
                except Exception:
                    pub_dt = datetime.now(BJ_TZ)
                if pub_dt < cutoff_dt:
                    continue
                upvotes = int(paper.get("upvotes", 0) or 0)
                summary_txt = clean_html(str(paper.get("summary") or row.get("summary") or ""), max_len=850)
                snippet = f"[HuggingFace 热门论文 · {upvotes} 赞] {summary_txt}" if upvotes > 0 else summary_txt
                results.append(
                    {
                        "id": make_id(link, title),
                        "category": category_key,
                        "source": name,
                        "lang": lang,
                        "is_paper": is_paper,
                        "title": title,
                        "snippet": snippet,
                        "url": link,
                        "published_at": pub_dt.isoformat(timespec="seconds"),
                    }
                )
            return name, results, f"OK ({len(results)} 篇高赞论文 / 共 {len(rows)} 篇)"
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(1.5)
    return name, [], f"FAILED ({type(last_exc).__name__}: {last_exc})"


def fetch_single_source(
    category_key: str,
    source_cfg: dict[str, Any],
    timeout: int,
    cutoff_dt: datetime,
) -> tuple[str, list[dict[str, Any]], str]:
    if source_cfg.get("type") == "hf_papers":
        return fetch_hf_daily_papers(category_key, source_cfg, timeout, cutoff_dt)

    name = source_cfg["name"]
    url = source_cfg["url"]
    lang = source_cfg.get("lang", "en")
    is_paper = source_cfg.get("kind", "news") == "paper"

    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            resp = requests.get(
                url,
                headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/xml, text/xml, */*"},
                timeout=timeout,
            )
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
            entries = feed.entries or []
            results: list[dict[str, Any]] = []
            for entry in entries[:30]:
                title = clean_html(entry.get("title", ""), max_len=200)
                link = normalize_url(entry.get("link", ""))
                if not title or not link:
                    continue
                pub_dt = parse_entry_time(entry)
                if pub_dt < cutoff_dt:
                    continue

                raw_content = ""
                if entry.get("content"):
                    raw_content = entry["content"][0].get("value", "")
                elif entry.get("summary"):
                    raw_content = entry.get("summary", "")
                elif entry.get("description"):
                    raw_content = entry.get("description", "")

                snippet = clean_html(raw_content, max_len=900)
                results.append(
                    {
                        "id": make_id(link, title),
                        "category": category_key,
                        "source": name,
                        "lang": lang,
                        "is_paper": is_paper,
                        "title": title,
                        "snippet": snippet,
                        "url": link,
                        "published_at": pub_dt.isoformat(timespec="seconds"),
                    }
                )
            return name, results, f"OK ({len(results)} 条近期候选 / 共 {len(entries)} 条)"
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(1.5)
    return name, [], f"FAILED ({type(last_exc).__name__}: {last_exc})"


def fetch_all_candidates(
    cfg: dict[str, Any], seen: dict[str, str]
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, str]]]:
    settings = cfg["settings"]
    timeout = int(settings.get("request_timeout", 15))
    lookback_hours = int(settings.get("lookback_hours", 48))
    max_per_cat = int(settings.get("max_candidates_per_cat", 40))
    cutoff_dt = datetime.now(BJ_TZ) - timedelta(hours=lookback_hours)

    tasks = []
    for cat_key, cat_cfg in cfg["categories"].items():
        for src in cat_cfg.get("sources", []):
            if src.get("enabled", True) is False:
                continue
            tasks.append((cat_key, src))

    raw_by_cat: dict[str, list[dict[str, Any]]] = {k: [] for k in cfg["categories"]}
    status_report: list[dict[str, str]] = []

    paper_cutoff_dt = datetime.now(BJ_TZ) - timedelta(hours=max(lookback_hours, 168))

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        future_map = {
            pool.submit(
                fetch_single_source,
                cat_key,
                src,
                timeout,
                paper_cutoff_dt if src.get("kind") == "paper" else cutoff_dt,
            ): (
                cat_key,
                src["name"],
                src["url"],
            )
            for cat_key, src in tasks
        }
        for fut in concurrent.futures.as_completed(future_map):
            cat_key, src_name, src_url = future_map[fut]
            _, items, status_msg = fut.result()
            raw_by_cat[cat_key].extend(items)
            status_report.append(
                {
                    "category": cat_key,
                    "source": src_name,
                    "url": src_url,
                    "status": status_msg,
                }
            )
            logger.info("[%s] %-22s -> %s", cat_key, src_name, status_msg)

    # 去重 & 独立均衡「新闻池」与「顶刊池」（彻底避免普通新闻与顶刊互相挤占候选上限）
    def balance_pool(pool_items: list[dict[str, Any]], cap: int) -> list[dict[str, Any]]:
        pool_items.sort(key=lambda x: x["published_at"], reverse=True)
        seen_local: set[str] = set()
        per_source_bucket: dict[str, list[dict[str, Any]]] = {}
        for item in pool_items:
            iid = item["id"]
            if iid in seen or iid in seen_local:
                continue
            seen_local.add(iid)
            per_source_bucket.setdefault(item["source"], []).append(item)

        balanced: list[dict[str, Any]] = []
        source_names = list(per_source_bucket.keys())
        idx = 0
        while len(balanced) < cap and source_names:
            next_round_sources = []
            for sname in source_names:
                bucket = per_source_bucket[sname]
                if idx < len(bucket):
                    balanced.append(bucket[idx])
                    if len(balanced) >= cap:
                        break
                    if idx + 1 < len(bucket):
                        next_round_sources.append(sname)
            source_names = next_round_sources
            idx += 1
        return balanced

    deduped_by_cat: dict[str, list[dict[str, Any]]] = {}
    for cat_key, items in raw_by_cat.items():
        cat_cfg = cfg["categories"][cat_key]
        if "paper_target_count" in cat_cfg:
            news_pool = balance_pool([x for x in items if not x.get("is_paper", False)], max_per_cat)
            paper_pool = balance_pool([x for x in items if x.get("is_paper", False)], max_per_cat)
            deduped_by_cat[cat_key] = news_pool + paper_pool
            logger.info(
                "板块 [%s] 独立去重均衡后候选数: 新闻 %d + 顶刊 %d",
                cat_cfg["name"],
                len(news_pool),
                len(paper_pool),
            )
        else:
            balanced = balance_pool(items, max_per_cat)
            deduped_by_cat[cat_key] = balanced
            logger.info(
                "板块 [%s] 去重均衡后候选数: %d",
                cat_cfg["name"],
                len(balanced),
            )

    return deduped_by_cat, status_report


def build_category_prompt(
    cat_key: str,
    cat_cfg: dict[str, Any],
    candidates: list[dict[str, Any]],
    target_count: int,
) -> str:
    compact_candidates = []
    for i, item in enumerate(candidates, start=1):
        compact_candidates.append(
            {
                "idx": i,
                "id": item["id"],
                "source": item["source"],
                "is_paper": bool(item.get("is_paper", False)),
                "published_at": item["published_at"],
                "title": item["title"],
                "snippet": item["snippet"],
                "url": item["url"],
            }
        )

    return f"""你是一位资深中文科技与产业新闻主编。请从下面的【{cat_cfg['name']}】候选新闻列表中，**严格精选恰好 {target_count} 条**最值得关注的新闻（只要候选数量 >= {target_count}，必须输出满 {target_count} 条，不要少选；若候选不足则全部去重入选），并加工成高质量简体中文早/晚报内容。

【本板块重点关注方向】
{cat_cfg.get('focus', '')}

【严格要求】
1. 同一事件如果被多家媒体报道，只保留信息最全的一条，不要重复入选；在去重前提下请尽量凑满 {target_count} 条。
2. 全部输出**自然流畅的简体中文**（专有名词/公司名/材料化学式可保留英文缩写）。
3. 严禁编造原文中不存在的数据、日期或结论；若原文信息有限，请客观基于已有信息提炼并补充简明背景常识。
4. 每条新闻必须包含两层阅读体验：
   - `summary`（首页卡片速览）：60~100字，2~3句话说清楚“发生了什么 + 为什么重要”。
   - `detail`（详情页深度阅读）：220~380字，分 2~3 个自然段（用 \\n\\n 分隔），详细讲清事件经过/技术原理/关键数据/行业影响，让读者无需打开外网原链接也能完整看懂。
   - **顶刊/论文专属结构**：若候选条目的 `is_paper` 为 `true`，`detail` 必须清晰分为三段（用 \\n\\n 分隔）：第一段讲清【研究痛点】、第二段讲清【核心方法或材料突破】、第三段讲清【关键指标与潜在应用】，用通俗易懂的中文把学术论文讲透。
   - `key_points`：3 条简短核心要点（每条 15~30 字）。
   - `tags`：2~3 个中文关键词标签。
   - `importance`：1~5 的整数评分（5 为重磅必看）。
5. 必须严格返回合法 JSON 对象，顶层键为 `items`，格式如下：
{{
  "items": [
    {{
      "id": "必须原样复制候选中的 id",
      "title": "精炼吸引人的中文标题（18~34字）",
      "summary": "首页卡片速览...",
      "detail": "第一段...\\n\\n第二段...",
      "key_points": ["要点1", "要点2", "要点3"],
      "tags": ["标签1", "标签2"],
      "importance": 4
    }}
  ]
}}

【候选新闻列表（共 {len(compact_candidates)} 条）】
{json.dumps(compact_candidates, ensure_ascii=False)}
"""


def process_single_batch_with_deepseek(
    client: Any,
    model: str,
    cat_key: str,
    cat_cfg: dict[str, Any],
    candidates: list[dict[str, Any]],
    target_count: int,
    batch_label: str = "",
) -> list[dict[str, Any]]:
    if not candidates or target_count <= 0:
        return []

    cand_map = {c["id"]: c for c in candidates}
    prompt = build_category_prompt(cat_key, cat_cfg, candidates, target_count)

    for attempt in range(1, 4):
        try:
            logger.info(
                "调用 DeepSeek 处理 [%s%s]（候选 %d -> 精选 %d，第 %d 次尝试）...",
                cat_cfg["name"],
                batch_label,
                len(candidates),
                target_count,
                attempt,
            )
            resp = client.chat.completions.create(
                model=model,
                messages=[
                    {
                        "role": "system",
                        "content": "你是严谨专业的新闻编辑，严格输出合法 JSON，不编造任何事实。",
                    },
                    {"role": "user", "content": prompt},
                ],
                temperature=0.3,
                max_tokens=8192,
                response_format={"type": "json_object"},
            )
            content = resp.choices[0].message.content or "{}"
            parsed = json.loads(extract_json_text(content))
            raw_items = parsed.get("items", [])

            final_items: list[dict[str, Any]] = []
            used_ids: set[str] = set()
            for row in raw_items:
                cid = str(row.get("id", "")).strip()
                origin = cand_map.get(cid)
                if not origin or cid in used_ids:
                    continue
                used_ids.add(cid)
                final_items.append(
                    {
                        "id": cid,
                        "category": cat_key,
                        "category_name": cat_cfg["name"],
                        "title": str(row.get("title", origin["title"])).strip(),
                        "summary": str(row.get("summary", "")).strip(),
                        "detail": str(row.get("detail", "")).strip(),
                        "key_points": [
                            str(p).strip()
                            for p in (row.get("key_points") or [])[:4]
                            if str(p).strip()
                        ],
                        "source": origin["source"],
                        "is_paper": bool(origin.get("is_paper", False)),
                        "published_at": origin["published_at"],
                        "url": origin["url"],
                        "tags": [
                            str(t).strip()
                            for t in (row.get("tags") or [])[:3]
                            if str(t).strip()
                        ],
                        "importance": max(
                            1, min(5, int(row.get("importance", 3) or 3))
                        ),
                    }
                )
            logger.info(
                "DeepSeek 完成 [%s%s]：成功产出 %d 条",
                cat_cfg["name"],
                batch_label,
                len(final_items),
            )
            return final_items[:target_count]
        except Exception as exc:
            logger.warning(
                "DeepSeek 处理 [%s%s] 第 %d 次失败: %s",
                cat_cfg["name"],
                batch_label,
                attempt,
                exc,
            )
            time.sleep(3 * attempt)

    logger.error("DeepSeek 处理 [%s%s] 多次失败，启用原始快讯降级输出", cat_cfg["name"], batch_label)
    return build_fallback_items(cat_key, cat_cfg, candidates, target_count, is_dry_run=False)


def process_category_with_deepseek(
    client: Any,
    model: str,
    cat_key: str,
    cat_cfg: dict[str, Any],
    candidates: list[dict[str, Any]],
    target_count: int,
    max_per_batch: int = 9,
) -> list[dict[str, Any]]:
    if not candidates or target_count <= 0:
        return []
    if target_count <= max_per_batch or len(candidates) <= max_per_batch:
        return process_single_batch_with_deepseek(
            client, model, cat_key, cat_cfg, candidates, target_count
        )

    # 拆分成多个子批次（奇偶交错切分以保持来源均衡），防止单次输出超 8192 token 截断
    num_batches = (target_count + max_per_batch - 1) // max_per_batch
    base_quota = target_count // num_batches
    rem = target_count % num_batches

    merged: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for b in range(num_batches):
        quota = base_quota + (1 if b < rem else 0)
        sub_cands = [c for idx, c in enumerate(candidates) if idx % num_batches == b]
        if not sub_cands:
            continue
        batch_items = process_single_batch_with_deepseek(
            client,
            model,
            cat_key,
            cat_cfg,
            sub_cands,
            quota,
            batch_label=f"-批次{b + 1}/{num_batches}",
        )
        for item in batch_items:
            if item["id"] not in seen_ids:
                seen_ids.add(item["id"])
                merged.append(item)
    return merged[:target_count]


def build_fallback_items(
    cat_key: str,
    cat_cfg: dict[str, Any],
    candidates: list[dict[str, Any]],
    target_count: int,
    is_dry_run: bool = False,
) -> list[dict[str, Any]]:
    if target_count <= 0:
        return []
    items = []
    note = (
        "（Dry-Run 本地测试模式，未调用 DeepSeek API）"
        if is_dry_run
        else "（本期 AI 深度摘要暂缺，保留原始快讯内容）"
    )
    for c in candidates[:target_count]:
        snippet = c["snippet"] or note
        items.append(
            {
                "id": c["id"],
                "category": cat_key,
                "category_name": cat_cfg["name"],
                "title": c["title"],
                "summary": snippet[:100] + ("..." if len(snippet) > 100 else ""),
                "detail": snippet,
                "key_points": [
                    f"来源：{c['source']}",
                    f"板块：{cat_cfg['name']}",
                    note,
                ],
                "source": c["source"],
                "is_paper": bool(c.get("is_paper", False)),
                "published_at": c["published_at"],
                "url": c["url"],
                "tags": [cat_cfg["name"], c["source"]],
                "importance": 3,
            }
        )
    return items


def build_dry_run_items(
    cat_key: str,
    cat_cfg: dict[str, Any],
    candidates: list[dict[str, Any]],
    target_count: int,
) -> list[dict[str, Any]]:
    return build_fallback_items(cat_key, cat_cfg, candidates, target_count, is_dry_run=True)


def get_today_existing_issues(date_str: str) -> list[Path]:
    if not ISSUES_DIR.exists():
        return []
    matched: list[Path] = []
    for p in ISSUES_DIR.glob(f"{date_str}-*.json"):
        matched.append(p)
    return matched


def determine_next_issue(date_str: str) -> tuple[str, str]:
    existing = get_today_existing_issues(date_str)
    max_num = len(existing)
    for p in existing:
        m = re.search(r"-n(\d+)\.json$", p.name)
        if m:
            max_num = max(max_num, int(m.group(1)))
    next_num = max_num + 1
    return f"{date_str}-n{next_num}", f"第{next_num}份"


def has_recent_issue_within(hours: float, now_bj: datetime) -> bool:
    if not INDEX_PATH.exists():
        return False
    try:
        idx = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
        issues = idx.get("issues") or []
        if not issues:
            return False
        latest_ts = issues[0].get("generated_at", "")
        if not latest_ts:
            return False
        dt = datetime.fromisoformat(latest_ts)
        return (now_bj - dt).total_seconds() < hours * 3600
    except Exception:
        return False


def update_index(issue_payload: dict[str, Any], keep_issues_count: int) -> None:
    issues_list: list[dict[str, Any]] = []
    if INDEX_PATH.exists():
        try:
            old = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
            issues_list = old.get("issues", [])
        except Exception:
            issues_list = []

    issue_id = issue_payload["issue_id"]
    entry = {
        "issue_id": issue_id,
        "edition": issue_payload["edition"],
        "title": issue_payload["title"],
        "generated_at": issue_payload["generated_at"],
        "total_count": issue_payload["total_count"],
        "category_counts": issue_payload["category_counts"],
        "path": f"issues/{issue_id}.json",
    }

    # 覆盖同 issue_id（支持同一期手动重跑）
    issues_list = [x for x in issues_list if x.get("issue_id") != issue_id]
    issues_list.insert(0, entry)
    issues_list = issues_list[:keep_issues_count]

    index_payload = {
        "updated_at": issue_payload["generated_at"],
        "latest_issue_id": issue_id,
        "total_issues": len(issues_list),
        "issues": issues_list,
    }
    INDEX_PATH.write_text(
        json.dumps(index_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 自动回收超出 keep_issues_count 的过期磁盘文件，防止仓库体积无限增长
    kept_ids = {str(x.get("issue_id", "")) for x in issues_list}
    kept_ids.add(issue_id)
    if ISSUES_DIR.exists():
        for old_file in ISSUES_DIR.glob("*.json"):
            if old_file.stem not in kept_ids and re.match(r"^\d{4}-\d{2}-\d{2}-", old_file.stem):
                try:
                    old_file.unlink()
                    logger.info("已回收超期历史文件: %s", old_file.name)
                except Exception as exc:
                    logger.warning("回收历史文件 %s 失败: %s", old_file.name, exc)


def main() -> int:
    load_dotenv(ROOT_DIR / ".env")

    parser = argparse.ArgumentParser(description="NewsPulse 云端新闻抓取与 AI 加工脚本")
    parser.add_argument(
        "--edition",
        choices=["auto", "am", "pm"],
        default="auto",
        help="早报/晚报模式，默认按北京时间自动判定",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="本地测试模式：真实抓取所有 RSS 源但不调用 DeepSeek API，也不写入 seen.json",
    )
    parser.add_argument(
        "--skip-if-exists",
        action="store_true",
        help="幂等模式：若本期 issues/{issue_id}.json 已存在且非空，则直接跳过（防备用定时重复扣费）",
    )
    args = parser.parse_args()

    cfg = load_config()
    settings = cfg["settings"]
    now_bj = datetime.now(BJ_TZ)
    date_str = now_bj.strftime("%Y-%m-%d")

    if args.skip_if_exists and (not args.dry_run) and has_recent_issue_within(6.0, now_bj):
        logger.info("=== 幂等跳过：最近 6 小时内已生成过一期，无需重复调用 DeepSeek ===")
        return 0

    issue_id, edition_label = determine_next_issue(date_str)

    logger.info("=== NewsPulse 开始构建 %s (%s) ===", issue_id, edition_label)

    seen = {} if args.dry_run else load_seen(int(settings.get("keep_seen_days", 14)))
    candidates_by_cat, status_report = fetch_all_candidates(cfg, seen)

    api_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    base_url = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip()
    model = os.getenv("DEEPSEEK_MODEL", "deepseek-chat").strip()

    use_ai = (not args.dry_run) and bool(api_key)
    if not args.dry_run and not api_key:
        logger.error("未检测到 DEEPSEEK_API_KEY 环境变量！如需本地测试请加 --dry-run")
        return 1

    client = None
    if use_ai:
        if OpenAI is None:
            logger.error("未安装 openai 库，请先运行 pip install -r requirements.txt")
            return 1
        client = OpenAI(api_key=api_key, base_url=base_url, timeout=120.0)

    all_items: list[dict[str, Any]] = []
    category_counts: dict[str, int] = {}

    max_per_batch = int(settings.get("max_items_per_llm_batch", 9))

    for cat_key, cat_cfg in cfg["categories"].items():
        news_target = int(cat_cfg.get("target_count", 7))
        paper_target = int(cat_cfg.get("paper_target_count", 0) or 0)
        cands = candidates_by_cat.get(cat_key, [])
        has_paper_quota = "paper_target_count" in cat_cfg

        if has_paper_quota:
            news_cands = [c for c in cands if not c.get("is_paper", False)]
            paper_cands = [c for c in cands if c.get("is_paper", False)]
            if news_target > 0:
                selected_news = (
                    process_category_with_deepseek(
                        client, model, cat_key, cat_cfg, news_cands, news_target, max_per_batch=max_per_batch
                    )
                    if use_ai
                    else build_dry_run_items(cat_key, cat_cfg, news_cands, news_target)
                )
            else:
                selected_news = []
            if paper_target > 0:
                selected_papers = (
                    process_category_with_deepseek(
                        client, model, cat_key, cat_cfg, paper_cands, paper_target, max_per_batch=max_per_batch
                    )
                    if use_ai
                    else build_dry_run_items(cat_key, cat_cfg, paper_cands, paper_target)
                )
            else:
                selected_papers = []
            selected = selected_news + selected_papers
        else:
            if news_target <= 0:
                selected = []
            elif use_ai:
                selected = process_category_with_deepseek(
                    client, model, cat_key, cat_cfg, cands, news_target, max_per_batch=max_per_batch
                )
            else:
                selected = build_dry_run_items(cat_key, cat_cfg, cands, news_target)

        category_counts[cat_key] = len(selected)
        all_items.extend(selected)

    # 按重要度降序 + 发布时间倒序排列
    all_items.sort(key=lambda x: (x.get("importance", 3), x.get("published_at", "")), reverse=True)

    issue_payload = {
        "issue_id": issue_id,
        "edition": edition_label,
        "title": f"{now_bj.strftime('%Y年%m月%d日')} {edition_label}",
        "generated_at": now_bj.isoformat(timespec="seconds"),
        "total_count": len(all_items),
        "category_counts": category_counts,
        "items": all_items,
    }

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ISSUES_DIR.mkdir(parents=True, exist_ok=True)

    if args.dry_run:
        preview_path = DATA_DIR / "dry_run_preview.json"
        preview_path.write_text(
            json.dumps(issue_payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        ok_cnt = sum(1 for r in status_report if r["status"].startswith("OK"))
        logger.info(
            "=== Dry-Run 完成：成功信源 %d/%d，产出测试新闻 %d 条（分板块：%s） ===",
            ok_cnt,
            len(status_report),
            len(all_items),
            category_counts,
        )
        logger.info("预览文件已保存：%s", preview_path)
        return 0

    if (not args.dry_run) and len(all_items) == 0:
        logger.error("本期抓取与加工产出为 0 条，触发空日报熔断保护，保留旧 latest.json 不覆盖！")
        return 1

    issue_path = ISSUES_DIR / f"{issue_id}.json"
    issue_path.write_text(
        json.dumps(issue_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    LATEST_PATH.write_text(
        json.dumps(issue_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    update_index(issue_payload, int(settings.get("keep_issues_count", 60)))

    # 更新去重表
    now_iso = now_bj.isoformat(timespec="seconds")
    for item in all_items:
        seen[item["id"]] = now_iso
    save_seen(seen)

    logger.info(
        "=== 正式构建完成：%s，共计 %d 条（分板块：%s） ===",
        issue_id,
        len(all_items),
        category_counts,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
