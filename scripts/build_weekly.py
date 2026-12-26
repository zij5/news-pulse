#!/usr/bin/env python3
"""
NewsPulse 每周深度趋势周报生成器：
1. 汇总最近 7 天 data/issues/*.json 中的高重要度新闻
2. 调用 DeepSeek 生成结构化杂志级周报（本周3大主线 + 分板块深度复盘 + 下周前瞻）
3. 输出标准化静态 JSON 到 data/weekly/{week_id}.json、data/weekly/latest.json、data/weekly/index.json
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

try:
    from openai import OpenAI
except ImportError:
    OpenAI = None  # type: ignore[assignment]

BJ_TZ = timezone(timedelta(hours=8))
ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
ISSUES_DIR = DATA_DIR / "issues"
WEEKLY_DIR = DATA_DIR / "weekly"
WEEKLY_INDEX_PATH = WEEKLY_DIR / "index.json"
WEEKLY_LATEST_PATH = WEEKLY_DIR / "latest.json"

CAT_ORDER = [
    ("ai", "AI"),
    ("materials", "前沿材料"),
    ("tech", "科技"),
    ("finance", "财经"),
    ("politics", "国际政治"),
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("news-pulse-weekly")


def collect_recent_items(days: int, now_bj: datetime) -> tuple[list[dict[str, Any]], int, str]:
    cutoff = now_bj - timedelta(days=days)
    start_str = cutoff.strftime("%m月%d日")
    end_str = now_bj.strftime("%m月%d日")
    date_range = f"{start_str} - {end_str}"

    if not ISSUES_DIR.exists():
        return [], 0, date_range

    issue_files = sorted(ISSUES_DIR.glob("*.json"), reverse=True)
    used_issues = 0
    seen_ids: set[str] = set()
    by_cat: dict[str, list[dict[str, Any]]] = {k: [] for k, _ in CAT_ORDER}

    for path in issue_files:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        gen_raw = str(payload.get("generated_at", ""))
        try:
            gen_dt = datetime.fromisoformat(gen_raw)
            if gen_dt.tzinfo is None:
                gen_dt = gen_dt.replace(tzinfo=BJ_TZ)
        except Exception:
            continue
        if gen_dt < cutoff:
            continue

        used_issues += 1
        for it in payload.get("items") or []:
            iid = str(it.get("id", ""))
            if not iid or iid in seen_ids:
                continue
            seen_ids.add(iid)
            cat = str(it.get("category", "tech"))
            if cat not in by_cat:
                by_cat[cat] = []
            by_cat[cat].append(
                {
                    "category": cat,
                    "category_name": it.get("category_name", cat),
                    "title": it.get("title", ""),
                    "summary": it.get("summary", ""),
                    "source": it.get("source", ""),
                    "is_paper": bool(it.get("is_paper", False)),
                    "importance": int(it.get("importance", 3) or 3),
                    "published_at": it.get("published_at", ""),
                }
            )

    # 每板块按重要度优先抽取代表性条目（含内置板块与用户自定义主题），喂给 DeepSeek
    per_cat_limit = {"ai": 22, "materials": 16, "tech": 16, "finance": 10, "politics": 6}
    selected: list[dict[str, Any]] = []
    ordered_keys = [k for k, _ in CAT_ORDER]
    extra_keys = [k for k in by_cat.keys() if k not in ordered_keys]
    for cat_key in ordered_keys + extra_keys:
        rows = by_cat.get(cat_key, [])
        if not rows:
            continue
        rows.sort(key=lambda x: (x["importance"], x["published_at"]), reverse=True)
        selected.extend(rows[: per_cat_limit.get(cat_key, 8)])

    return selected, used_issues, date_range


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


def build_weekly_prompt(
    week_id: str,
    date_range: str,
    items: list[dict[str, Any]],
) -> str:
    return f"""你是一位顶级的中文科技、前沿材料与宏观产业首席分析师。请根据下面过去一周（{date_range}，共 {len(items)} 条精选新闻与顶刊论文）的素材，撰写一份高信息密度的《智讯深度趋势周报》（{week_id}）。

【撰写要求】
1. 站在「周维度」提炼主线与跨事件联系，不要简单罗列单条流水账，让读者花 3 分钟就看清本周真正的大趋势。
2. 全部输出自然流畅、克制凝练的简体中文；严禁编造素材里没有的事实或数据。
3. 必须严格返回合法 JSON 对象，格式如下：
{{
  "headline": "一句话定调本周全局趋势（18~30字）",
  "overview": "140~220字本周全局综述，点出核心主线与各领域交叉共振",
  "top_trends": [
    {{
      "tag": "简短领域标签（如 AI 推理 / 固态电池 / 芯片算力）",
      "title": "主线标题（14~24字）",
      "summary": "100~160字深度复盘：这一周发生了哪几件相关大事、背后的深层趋势是什么"
    }}
  ],
  "sections": [
    {{
      "category": "ai",
      "category_name": "AI",
      "summary": "60~110字本周该板块核心复盘",
      "highlights": ["关键突破/事件1（25~45字）", "关键突破/事件2", "关键突破/事件3"]
    }},
    {{
      "category": "materials",
      "category_name": "前沿材料",
      "summary": "...",
      "highlights": ["...", "...", "..."]
    }},
    {{
      "category": "tech",
      "category_name": "科技",
      "summary": "...",
      "highlights": ["...", "...", "..."]
    }},
    {{
      "category": "finance",
      "category_name": "财经与国际风向",
      "summary": "...",
      "highlights": ["...", "..."]
    }}
  ],
  "next_week_watch": [
    "下周值得重点盯紧的动向或悬念 1（20~40字）",
    "下周值得重点盯紧的动向或悬念 2",
    "下周值得重点盯紧的动向或悬念 3"
  ]
}}
其中 `top_trends` 必须恰好 3 条，`sections` 按上述 4 个板块顺序输出（若素材里包含用户新增的自定义主题板块，请在末尾额外追加对应板块复盘），`next_week_watch` 输出 3 条。

【本周新闻素材】
{json.dumps(items, ensure_ascii=False)}
"""


def build_dry_run_weekly(
    week_id: str,
    week_num: int,
    date_range: str,
    now_bj: datetime,
    issue_count: int,
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    by_cat: dict[str, list[dict[str, Any]]] = {}
    for it in items:
        by_cat.setdefault(it["category"], []).append(it)

    top_items = sorted(items, key=lambda x: x["importance"], reverse=True)[:3]
    top_trends = [
        {
            "tag": it["category_name"],
            "title": it["title"][:26],
            "summary": it["summary"][:120] or "（本地干跑预览摘要）",
        }
        for it in top_items
    ]
    sections = []
    for cat_key, cat_name in [("ai", "AI"), ("materials", "前沿材料"), ("tech", "科技"), ("finance", "财经与国际风向")]:
        rows = by_cat.get(cat_key, [])
        if cat_key == "finance":
            rows = rows + by_cat.get("politics", [])
        sections.append(
            {
                "category": cat_key,
                "category_name": cat_name,
                "summary": f"本周共汇总 {len(rows)} 条 {cat_name} 重点动态（Dry-Run 预览模式）。",
                "highlights": [r["title"][:42] for r in rows[:3]] or ["本周暂无该板块入库记录"],
            }
        )

    return {
        "week_id": week_id,
        "title": f"第 {week_num} 周深度趋势周报",
        "date_range": date_range,
        "generated_at": now_bj.isoformat(timespec="seconds"),
        "source_issue_count": issue_count,
        "source_item_count": len(items),
        "headline": f"第 {week_num} 周趋势复盘（本地 Dry-Run 预览）",
        "overview": f"本次干跑汇总了最近 {issue_count} 期共 {len(items)} 条精选新闻，正式云端运行时将由 DeepSeek 生成深度主线分析。",
        "top_trends": top_trends,
        "sections": sections,
        "next_week_watch": [
            "持续跟踪本周重磅 AI 模型与开源生态后续评测",
            "关注前沿材料顶刊成果的工程化与产业合作动态",
            "留意宏观利率与科技巨头财报季风向变化",
        ],
    }


def update_weekly_index(report: dict[str, Any], keep_count: int = 24) -> None:
    entries: list[dict[str, Any]] = []
    if WEEKLY_INDEX_PATH.exists():
        try:
            old = json.loads(WEEKLY_INDEX_PATH.read_text(encoding="utf-8"))
            entries = old.get("reports", [])
        except Exception:
            entries = []

    wid = report["week_id"]
    entry = {
        "week_id": wid,
        "title": report["title"],
        "date_range": report["date_range"],
        "headline": report["headline"],
        "generated_at": report["generated_at"],
        "source_issue_count": report["source_issue_count"],
        "path": f"weekly/{wid}.json",
    }
    entries = [x for x in entries if x.get("week_id") != wid]
    entries.insert(0, entry)
    entries = entries[:keep_count]

    payload = {
        "updated_at": report["generated_at"],
        "latest_week_id": wid,
        "total_reports": len(entries),
        "reports": entries,
    }
    WEEKLY_INDEX_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def main() -> int:
    load_dotenv(ROOT_DIR / ".env")
    parser = argparse.ArgumentParser(description="NewsPulse 每周深度趋势周报生成脚本")
    parser.add_argument("--days", type=int, default=7, help="回溯天数，默认 7 天")
    parser.add_argument("--dry-run", action="store_true", help="本地测试模式，不调用 DeepSeek")
    parser.add_argument(
        "--only-sunday-evening",
        action="store_true",
        help="仅在北京时间周日 18:00 后且本周周报尚未生成时运行（挂载在日报流水线末尾，零多余消耗）",
    )
    args = parser.parse_args()

    now_bj = datetime.now(BJ_TZ)
    iso_year, iso_week, iso_weekday = now_bj.isocalendar()
    week_id = f"{iso_year}-W{iso_week:02d}"
    week_file = WEEKLY_DIR / f"{week_id}.json"

    if args.only_sunday_evening and not args.dry_run:
        # iso_weekday == 7 表示周日
        if iso_weekday != 7 or now_bj.hour < 18:
            logger.info("当前非周日晚间（weekday=%d, hour=%d），跳过周报生成。", iso_weekday, now_bj.hour)
            return 0
        if week_file.exists():
            logger.info("本周周报 %s 已存在，跳过重复生成。", week_id)
            return 0

    items, issue_count, date_range = collect_recent_items(args.days, now_bj)
    if not items:
        logger.warning("最近 %d 天暂无本地期数素材，跳过周报生成。", args.days)
        return 0

    logger.info("=== 开始构建 %s 深度周报（汇总 %d 期 / %d 条素材）===", week_id, issue_count, len(items))

    if args.dry_run:
        report = build_dry_run_weekly(week_id, iso_week, date_range, now_bj, issue_count, items)
        WEEKLY_DIR.mkdir(parents=True, exist_ok=True)
        preview_path = WEEKLY_DIR / "dry_run_weekly_preview.json"
        preview_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info("=== Dry-Run 周报完成：%s（已写入 %s）===", report["title"], preview_path)
        return 0

    api_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
    base_url = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip()
    model = os.getenv("DEEPSEEK_MODEL", "deepseek-chat").strip()
    if not api_key or OpenAI is None:
        logger.error("缺少 DEEPSEEK_API_KEY 或 openai 依赖，无法生成周报。")
        return 1

    client = OpenAI(api_key=api_key, base_url=base_url, timeout=120.0)
    prompt = build_weekly_prompt(week_id, date_range, items)

    parsed: dict[str, Any] = {}
    for attempt in range(1, 4):
        try:
            logger.info("调用 DeepSeek 生成周报（第 %d 次尝试）...", attempt)
            resp = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": "你是严谨专业的科技与产业周报主编，严格输出合法 JSON，不编造事实。"},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.35,
                max_tokens=4096,
                response_format={"type": "json_object"},
            )
            parsed = json.loads(extract_json_text(resp.choices[0].message.content or "{}"))
            break
        except Exception as exc:
            logger.warning("DeepSeek 周报第 %d 次失败: %s", attempt, exc)
            if attempt == 3:
                return 1
            time.sleep(3 * attempt)

    report = {
        "week_id": week_id,
        "title": f"第 {iso_week} 周深度趋势周报",
        "date_range": date_range,
        "generated_at": now_bj.isoformat(timespec="seconds"),
        "source_issue_count": issue_count,
        "source_item_count": len(items),
        "headline": str(parsed.get("headline", f"第 {iso_week} 周科技与前沿材料趋势复盘")).strip(),
        "overview": str(parsed.get("overview", "")).strip(),
        "top_trends": parsed.get("top_trends") or [],
        "sections": parsed.get("sections") or [],
        "next_week_watch": parsed.get("next_week_watch") or [],
    }

    WEEKLY_DIR.mkdir(parents=True, exist_ok=True)
    week_file.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    WEEKLY_LATEST_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    update_weekly_index(report)
    logger.info("=== 深度周报生成完成：%s (%s) ===", week_id, report["headline"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
