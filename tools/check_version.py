"""检查游戏服务器 Addressables Catalog 与官方维护公告，判断是否发生版本更新。

检测机制（双重兜底）：
1. 官方公告时段抓取（同 lucima-tools）：
   请求 EROLABS 官方公告 API，提取星陨计划最新的停机维护时段（如 "09/30 14:00 - 17:00 (UTC+8)"）；
   若发现新的维护公告且当前时间已过维护起始点，判定为有版本更新；
   查询参数必须是 ``hgameId=32``（``gameIdList=32`` 服务端会静默忽略，返回全站公告），
   并且要翻页——别的游戏公告一多，星陨的维护公告就会被挤出第一页；
2. 游戏 Catalog 物理变动探针：
   请求游戏网关 QueryBulletinInfoResult 获取激活的 NewCatalogName，
   HEAD 请求 CDN 比对 ETag、Last-Modified 与文件大小。即使官方临时热更未发公告，亦能精准捕获；
3. 输出结果到 GITHUB_OUTPUT，供 GitHub Actions 决策是否执行提取流水线。

用法：
    python tools/check_version.py
    python tools/check_version.py --save
    python tools/check_version.py --force
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

try:
    from tools.discord_announcement import fetch_discord_notice, parse_announcement_text
except ImportError:
    from discord_announcement import fetch_discord_notice, parse_announcement_text

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "backend" / "config.py"
STATE_PATH = ROOT / "data" / "catalog-info.json"
BOOTSTRAP_ROUTE = "GameServerDBSettingHandler.QueryBulletinInfoResult"

GAME_TZ = timezone(timedelta(hours=8))

ANNOUNCEMENT_URLS = [
    # 主站会 301 到 www.ero-labs.com（旧别名 www.ero-labs.love 会再跳回来，别用）。
    "https://www.erolabs.com/api/v2/announcement/news",
    "https://www.ero-labs.com/api/v2/announcement/news",
]

# 星陨计划的 hgameId。注意参数名是 hgameId：写成 gameIdList 服务端会静默忽略，
# 返回全站点公告，星陨的公告会被别的游戏顶上第一页。
ANNOUNCEMENT_GAME_ID = 32
ANNOUNCEMENT_PAGE_SIZE = 20
# 星陨的公告被顶上第一页后会一直往后挪，翻几页够抓到最近一次维护公告。
ANNOUNCEMENT_MAX_PAGES = 6
# 超过这个天数的旧维护公告不再当作「新维护」送进判定，避免翻页翻出前两个月的公告
# 被误判成有更新（真更新由 Catalog 探针兜底）。取 14 天 = 星陨一个活动档期的长度，
# 这样活动第二周日志里仍能看到最近一次维护公告。
NOTICE_MAX_AGE_DAYS = 14

ANNOUNCEMENT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
}


def _read_config() -> dict[str, str]:
    wanted = {"GAME_ROUTER", "GAME_ORIGIN", "GAME_REFERER"}
    try:
        tree = ast.parse(CONFIG_PATH.read_text(encoding="utf-8"))
    except OSError as exc:
        sys.exit(f"读取 backend/config.py 失败: {exc}")
    found: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id in wanted:
                if isinstance(node.value, ast.Constant):
                    found[target.id] = str(node.value.value)
    return found


def _resolve_year(year_str: str | None, target_month: int, default_year: int) -> int:
    if year_str:
        return int(year_str)
    cur_month = datetime.now(GAME_TZ).month
    if cur_month == 12 and target_month == 1:
        return default_year + 1
    if cur_month == 1 and target_month == 12:
        return default_year - 1
    return default_year


def parse_maintenance_time(text: str, default_year: int) -> dict[str, str | float] | None:
    content = text or ""
    match = re.search(
        r"(?:(\d{4})[年/.-])?(\d{1,2})[月/.-](\d{1,2})[日号]?(?:\s*\([^\)]*\))?\s*"
        r"(\d{1,2}):(\d{2})\s*[-~至到]\s*(\d{1,2}):(\d{2})(?:\s*\(?UTC\+?8\)?)?",
        content,
        re.IGNORECASE,
    )
    if match:
        month = int(match.group(2))
        year = _resolve_year(match.group(1), month, default_year)
        day = int(match.group(3))
        start_h, start_m = int(match.group(4)), int(match.group(5))
        end_h, end_m = int(match.group(6)), int(match.group(7))
        try:
            start_dt = datetime(year, month, day, start_h, start_m, tzinfo=GAME_TZ)
            end_dt = datetime(year, month, day, end_h, end_m, tzinfo=GAME_TZ)
            if end_dt <= start_dt:
                end_dt += timedelta(days=1)
            return {
                "start": start_dt.isoformat(),
                "end": end_dt.isoformat(),
                "startTimestamp": start_dt.timestamp(),
                "endTimestamp": end_dt.timestamp(),
                "raw": match.group(0).strip(),
            }
        except Exception:
            return None

    # 兼容单点更新，如 預計將於12/02 08:00 (UTC+8)進行活動更新
    single_match = re.search(
        r"(?:(\d{4})[年/.-])?(\d{1,2})[月/.-](\d{1,2})[日号]?(?:\s*\([^\)]*\))?\s*"
        r"(\d{1,2}):(\d{2})(?:\s*\(?UTC\+?8\)?)?",
        content,
        re.IGNORECASE,
    )
    if single_match:
        month = int(single_match.group(2))
        year = _resolve_year(single_match.group(1), month, default_year)
        day = int(single_match.group(3))
        hour, minute = int(single_match.group(4)), int(single_match.group(5))
        try:
            dt = datetime(year, month, day, hour, minute, tzinfo=GAME_TZ)
            return {
                "start": dt.isoformat(),
                "end": dt.isoformat(),
                "startTimestamp": dt.timestamp(),
                "endTimestamp": dt.timestamp(),
                "raw": single_match.group(0).strip(),
            }
        except Exception:
            return None

    return None


def _iter_announcements(client: httpx.Client, url: str):
    """按页吐出星陨计划的公告条目（新→旧）。

    服务端用 ``hgameId`` 过滤；``count`` 上限 20，热门档期光别的游戏公告就能把
    星陨的维护公告挤到第二、三页，所以这里必须翻页，不能只看第一页。
    """
    params = {
        "lang": "zh",
        "noticeType": -1,
        "hgameId": ANNOUNCEMENT_GAME_ID,
        "count": ANNOUNCEMENT_PAGE_SIZE,
    }
    for page in range(1, ANNOUNCEMENT_MAX_PAGES + 1):
        resp = client.get(
            url,
            params={**params, "nowPage": page},
            headers=ANNOUNCEMENT_HEADERS,
        )
        if resp.status_code != 200:
            return
        body = resp.json() or {}
        data = body.get("data") or {}
        news = data.get("news") or []
        if not news:
            return
        for item in news:
            yield item
        total = data.get("total")
        if isinstance(total, int) and page * ANNOUNCEMENT_PAGE_SIZE >= total:
            return


def fetch_maintenance_notice(timeout: float = 12.0) -> dict | None:
    """抓取 EROLABS 官方星陨计划最新的维护公告。"""
    now_dt = datetime.now(GAME_TZ)
    now_ts = now_dt.timestamp()
    for url in ANNOUNCEMENT_URLS:
        try:
            with httpx.Client(timeout=timeout, follow_redirects=True) as client:
                for item in _iter_announcements(client, url):
                    hid = item.get("hgameId")
                    gname = item.get("gameName") or ""
                    if hid is not None and str(hid) != str(ANNOUNCEMENT_GAME_ID):
                        if "星" not in gname and "Ark" not in gname:
                            continue
                    title = item.get("name") or ""
                    intro = item.get("intro") or ""
                    combined = f"{title} {intro}"
                    if not any(k in combined for k in ("維護", "维护", "停機", "停机", "關機", "关机")):
                        continue
                    parsed = parse_maintenance_time(combined, now_dt.year)
                    if not parsed:
                        continue
                    # 翻页会翻到上几个月的维护公告：太旧的当作历史，不算「新维护」。
                    # 未来的维护预告（start 还没到）保留，由判定侧比较时间后再决定。
                    if now_ts - parsed["startTimestamp"] > NOTICE_MAX_AGE_DAYS * 86400:
                        continue

                    # 格式化 intro 换行，并结构化提取角色与活动信息
                    clean_intro = intro.replace("【", "\n【").strip()
                    parsed_text = parse_announcement_text(f"{title}\n{clean_intro}")

                    # 提取活动名称（如「漂泊者之歌」）
                    m_act = re.search(r"[「『]([^」』]+)[」』]", title)
                    act_name = m_act.group(1).strip() if m_act else ""

                    return {
                        "id": item.get("newsId"),
                        "title": title,
                        "activity_name": act_name,
                        "window": parsed["raw"],
                        "startTime": parsed["start"],
                        "endTime": parsed["end"],
                        "startTimestamp": parsed["startTimestamp"],
                        "endTimestamp": parsed["endTimestamp"],
                        "content": clean_intro,
                        "intro": clean_intro[:200],
                        "pickup_heroes": parsed_text.get("pickup_heroes") or [],
                        "mystic_heroes": parsed_text.get("mystic_heroes") or [],
                        "rerun_heroes": parsed_text.get("rerun_heroes") or [],
                    }
        except Exception:
            continue
    return None


def fetch_remote_catalog_info(timeout: float = 15.0) -> dict[str, str | int]:
    cfg = _read_config()
    router = cfg.get("GAME_ROUTER", "")
    if not router:
        sys.exit("backend/config.py 中缺少 GAME_ROUTER")

    body = json.dumps({"data": {}, "route": BOOTSTRAP_ROUTE}).encode("utf-8")
    with httpx.Client(timeout=timeout) as client:
        resp = client.request("PUT", router, content=body)
        resp.raise_for_status()
        info = (resp.json() or {}).get("Info", {})
        domain = str(info.get("PathDomain") or info.get("PathDomains") or "").rstrip("/")
        if not domain:
            sys.exit("路由响应中未包含 PathDomain")
        base = domain + str(info.get("PatchPosFix") or "")
        catalog_name = str(info.get("NewCatalogName") or "catalog")

        catalog_url = f"{base}/WebGL/{catalog_name}.json"
        head_resp = client.head(catalog_url)
        head_resp.raise_for_status()
        etag = str(head_resp.headers.get("ETag") or "").strip()
        last_modified = str(head_resp.headers.get("Last-Modified") or "").strip()
        raw_len = head_resp.headers.get("Content-Length")
        size = int(raw_len) if raw_len and raw_len.isdigit() else 0

    return {
        "catalog": catalog_name,
        "url": catalog_url,
        "etag": etag,
        "last_modified": last_modified,
        "size": size,
    }


def load_local_state() -> dict:
    if not STATE_PATH.is_file():
        return {}
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return {}


CDN_AVATAR_BASE = "https://cdn.jsdelivr.net/gh/lemon-o/Ark-Recode-material@main/avatars"
ANNOUNCEMENT_FILE_PATH = ROOT / "data" / "announcement.json"
HEROES_JSON_PATH = ROOT / "data" / "heroes.json"


def export_downstream_announcement(notice: dict | None, source: str) -> None:
    """生成专供下游消费的规范化维护公告数据文件 (data/announcement.json)。"""
    if not notice:
        return

    new_start_ts = float(notice.get("startTimestamp") or 0.0)
    if ANNOUNCEMENT_FILE_PATH.is_file() and new_start_ts > 0:
        try:
            existing = json.loads(ANNOUNCEMENT_FILE_PATH.read_text(encoding="utf-8"))
            existing_ts = float((existing.get("maintenance") or {}).get("start_timestamp") or 0.0)
            if existing_ts > new_start_ts:
                print(
                    f"[公告防回退] 本地公告时间 ({existing_ts}) 晚于当前抓取 ({new_start_ts}, source={source})，保留现有最新公告"
                )
                return
        except Exception:
            pass

    content = notice.get("content") or ""
    is_hot_reload = bool(re.search(r"不(?:會|要)?關閉伺服器|不停[機机]", content))
    update_type = "不停机/不关机活动更新" if is_hot_reload else "常规停机维护"

    heroes_meta = {}
    if HEROES_JSON_PATH.is_file():
        try:
            heroes_meta = json.loads(HEROES_JSON_PATH.read_text(encoding="utf-8")).get("heroes", {})
        except Exception:
            pass

    def enrich_heroes(heroes_list: list[dict[str, str]]) -> list[dict[str, Any]]:
        enriched = []
        for h in heroes_list:
            hid = str(h.get("id") or "")
            name_raw = str(h.get("name") or "")
            meta = heroes_meta.get(hid) or {}
            entry = {
                "id": hid,
                "name": name_raw,
                "name_chs": meta.get("name_chs") or meta.get("name") or name_raw,
                "name_cht": meta.get("name_cht") or name_raw,
                "name_eng": meta.get("name_eng") or "",
                "star": meta.get("star") or 5,
                "element": meta.get("element") or "",
                "job": meta.get("job") or "",
                "avatar_url": f"{CDN_AVATAR_BASE}/{hid}.png" if hid else "",
            }
            enriched.append(entry)
        return enriched

    data = {
        "id": str(notice.get("id") or ""),
        "title": notice.get("title") or "",
        "activity_name": notice.get("activity_name") or "",
        "source": source,
        "is_hot_reload": is_hot_reload,
        "update_type": update_type,
        "maintenance": {
            "window": notice.get("window") or "",
            "start_time": notice.get("startTime") or "",
            "end_time": notice.get("endTime") or "",
            "start_timestamp": notice.get("startTimestamp") or 0.0,
            "end_timestamp": notice.get("endTimestamp") or 0.0,
        },
        "heroes": {
            "pickup": enrich_heroes(notice.get("pickup_heroes") or []),
            "mystic": enrich_heroes(notice.get("mystic_heroes") or []),
            "rerun": enrich_heroes(notice.get("rerun_heroes") or []),
        },
        "content": content,
        "updated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
    }

    ANNOUNCEMENT_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    ANNOUNCEMENT_FILE_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    notice_id = str(notice.get("id") or "").strip()
    if notice_id:
        archive_dir = ROOT / "data" / "announcements"
        archive_dir.mkdir(parents=True, exist_ok=True)
        archive_file = archive_dir / f"{notice_id}.json"
        archive_file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已导出下游维护公告文件 -> {ANNOUNCEMENT_FILE_PATH}")


def save_local_state(catalog_info: dict, notice: dict | None = None, source: str = "erolabs") -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    local_state = load_local_state()
    slots = list(local_state.get("dispatched_slots") or [])
    current_slot = os.environ.get("DISPATCH_SLOT_KEY", "").strip()
    if current_slot and current_slot not in slots:
        slots.append(current_slot)

    payload = {
        "catalog": catalog_info.get("catalog"),
        "url": catalog_info.get("url"),
        "etag": catalog_info.get("etag"),
        "last_modified": catalog_info.get("last_modified"),
        "size": catalog_info.get("size"),
        "notice_source": source,
        "last_notice_id": (notice or {}).get("id") or (notice or {}).get("newsId"),
        "last_discord_msg_id": (notice or {}).get("id"),
        "last_notice_title": (notice or {}).get("title"),
        "maintenance_window": (notice or {}).get("window"),
        "maintenance_end": (notice or {}).get("endTime"),
        "pickup_heroes": (notice or {}).get("pickup_heroes") or [],
        "mystic_heroes": (notice or {}).get("mystic_heroes") or [],
        "rerun_heroes": (notice or {}).get("rerun_heroes") or [],
        "dispatched_slots": slots,
        "updated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
    }
    STATE_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已更新版本状态基线 -> {STATE_PATH}")

    # 同步生成供下游消费的专用公告文件
    export_downstream_announcement(notice, source)


def _set_github_output(name: str, value: str) -> None:
    out_file = os.environ.get("GITHUB_OUTPUT")
    if out_file:
        try:
            with open(out_file, "a", encoding="utf-8") as fh:
                fh.write(f"{name}={value}\n")
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查游戏 Catalog 与官方维护公告以判定版本更新")
    parser.add_argument("--save", action="store_true", help="保存远端最新 Catalog 与公告状态为本地基线")
    parser.add_argument("--force", action="store_true", help="强制标记为有更新 (changed=true)")
    args = parser.parse_args(argv)

    print("正在抓取官方维护公告与游戏 Catalog 状态...")
    # 优先检测 Discord 官方频道公告
    notice_source = "none"
    discord_notice = fetch_discord_notice()
    if discord_notice:
        notice = discord_notice
        notice_source = discord_notice.get("source", "discord")
        print(f"[情报源: Discord 优先] 维护窗口: [{notice.get('window')}] {notice.get('title')}")
        if notice.get("pickup_heroes"):
            print(f"  限定招募: {[h['name'] for h in notice['pickup_heroes']]}")
        if notice.get("mystic_heroes"):
            print(f"  神秘招募: {[h['name'] for h in notice['mystic_heroes']]}")
    else:
        # 回退至 EROLABS 网页新闻 API
        notice = fetch_maintenance_notice()
        notice_source = "erolabs" if notice else "none"
        if notice:
            print(f"[情报源: EROLABS 网页] 维护窗口: [{notice.get('window')}] {notice.get('title')}")
        else:
            print("未抓取到近期维护公告（常规状态）")

    remote = fetch_remote_catalog_info()
    local = load_local_state()
    now_ts = datetime.now(timezone.utc).timestamp()

    remote_catalog = remote.get("catalog")
    remote_etag = remote.get("etag")
    remote_size = remote.get("size")

    local_catalog = local.get("catalog")
    local_etag = local.get("etag")
    local_size = local.get("size")
    last_notice_id = local.get("last_notice_id")

    # 只要检测到新维护公告（无论当前是否到达维护结束点），立即独立导出 announcement.json 供下游消费
    notice_updated = False
    if notice and notice.get("id"):
        curr_notice_id = str(notice["id"]).strip()
        last_id_str = str(last_notice_id or "").strip()
        if curr_notice_id and curr_notice_id != last_id_str:
            export_downstream_announcement(notice, source=notice_source)
            notice_updated = True
            print(f"[公告解耦同步] 发现最新官方维护公告 #{curr_notice_id}，已即时导出 announcement.json")

    print(f"远端 Catalog: {remote_catalog} (ETag: {remote_etag}, 大小: {remote_size})")
    print(f"本地 基线:    {local_catalog} (ETag: {local_etag}, 大小: {local_size})")

    changed = False
    reasons = []

    if args.force:
        changed = True
        reasons.append("强制触发 (--force)")
    elif not local:
        changed = True
        reasons.append("本地无基线状态记录")
    else:
        # 1. 公告时段检查：若有新维护公告，且当前时间已过维护开始后 2 小时（或维护结束前半小时）
        if notice and notice.get("id"):
            notice_id = notice["id"]
            start_ts = notice.get("startTimestamp", 0)
            end_ts = notice.get("endTimestamp", 0)
            # 维护开始后 2 小时起开始探查更新（若维护总时长 <= 2 小时则取结束前半小时预热）
            mid2h_ts = (start_ts + 7200) if (end_ts - start_ts > 7200) else (end_ts - 1800)
            if notice_id != last_notice_id and now_ts >= mid2h_ts:
                changed = True
                reasons.append(f"命中官方新维护时段 (已过维护开始后2小时): {notice.get('window')} ({notice.get('title')})")

        # 2. Catalog 物理变动检查（热更/补丁上线）：名称、ETag 或大小变动
        if remote_catalog != local_catalog:
            changed = True
            reasons.append(f"Catalog 名称变更: {local_catalog} -> {remote_catalog}")
        elif remote_etag and local_etag and remote_etag != local_etag:
            changed = True
            reasons.append(f"Catalog ETag 变更: {local_etag} -> {remote_etag}")
        elif remote_size and local_size and remote_size != local_size:
            changed = True
            reasons.append(f"Catalog 大小变更: {local_size} -> {remote_size}")

    if changed:
        print(f"[判定结果] 发现版本更新：{'; '.join(reasons)}")
    else:
        print("[判定结果] Catalog 与维护状态无更新，当前已是最新。")

    notice_title = (notice or {}).get("title") or ""
    # 提取干净的活动简短标题（去下括号等）
    clean_title = re.sub(r"^[0-9/.\-\s]+(?:维护|維護|公告)?[，,\s]*", "", notice_title)
    if not clean_title:
        clean_title = notice_title or str(remote_catalog)

    _set_github_output("changed", "true" if changed else "false")
    _set_github_output("notice_updated", "true" if notice_updated else "false")
    _set_github_output("catalog", str(remote_catalog))
    _set_github_output("catalog_url", str(remote.get("url")))
    _set_github_output("notice_title", clean_title)
    _set_github_output("notice_source", notice_source)
    _set_github_output("maintenance_window", str((notice or {}).get("window") or ""))

    if args.save:
        save_local_state(remote, notice, source=notice_source)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
