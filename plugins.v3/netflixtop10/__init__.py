"""
网飞热门榜 - MoviePilot V3 插件（v1.1.22）

本版以「MoviePilot V2 终极稳定版 v1.1.21」的插件代码为基线整体替换，
并补齐 MoviePilot V3 运行环境所需的适配，以及 V3 线上已验证的修复。

V3 适配
- 宿主导入优先 V3（app.sdk.* / app.db.oper.*），失败回退 V2（app.core.config /
  app.log / app.utils.http / app.db.*_oper），保证两个大版本都能加载。
- 订阅链 SubscribeChain().add 优先使用 V3 签名（media_source + media_id），
  失败再回退 V2 签名（tmdbid）；MetaInfo 由 _create_meta_info() 兼容 V2/V3 两种构造。
- 系统详情页链接使用 MoviePilot v3 前端 /media 路由的 query 键名：
  media_source / media_id / title / year / type（电影|电视剧）。

自 V3 线（v1.1.x）合并回来的修复
- 识别缓存命名空间带版本号（netflixtop10_tmdb_v2_），识别策略变更可一次性作废历史错误缓存。
- TMDB 识别直连底层 Search 客户端（api.search.movies / api.search.tv_shows）
  并做严格标题匹配，绕开宿主 TmdbApi 按中文名子串过滤导致英文榜单被整批丢弃的问题。
- 「订阅」按钮渲染在 <a> 之外：MoviePilot 插件页的点击事件无法阻止冒泡，
  按钮放在 <a> 内会导致点订阅同时激活详情页链接。
- 订阅/入库状态查询结果缓存 30 分钟，并在订阅变更事件、订阅成功时立即失效。
- 清理缓存时清空全部 netflixtop10_* 键并立即重建。

数据来源（Netflix 官方公开 TSV，每周更新）：
- https://www.netflix.com/tudum/top10/data/all-weeks-global.tsv
- https://www.netflix.com/tudum/top10/data/all-weeks-countries.tsv
"""

import hashlib
import random
import re
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from apscheduler.triggers.interval import IntervalTrigger

from app.plugins import _PluginBase
from app.schemas.types import MediaType

# ─── 宿主导入：V3 优先，V2 回退 ───

try:
    from app.sdk.config import settings
except ImportError:  # MoviePilot V2
    from app.core.config import settings  # type: ignore

try:
    from app.sdk.logging import logger
except ImportError:  # MoviePilot V2
    from app.log import logger  # type: ignore

try:
    from app.sdk.network import RequestUtils
except ImportError:  # MoviePilot V2
    from app.utils.http import RequestUtils  # type: ignore

try:
    from app.chain.subscribe import SubscribeChain
except Exception:
    SubscribeChain = None

try:
    from app.modules.themoviedb.tmdbapi import TmdbApi
except Exception:
    TmdbApi = None

try:
    from app.db.oper.subscribe import SubscribeOper
except Exception:
    try:
        from app.db.subscribe_oper import SubscribeOper  # type: ignore
    except Exception:
        SubscribeOper = None

try:
    from app.db.oper.mediaserver import MediaServerOper
except Exception:
    try:
        from app.db.media_oper import MediaOper as MediaServerOper  # type: ignore
    except Exception:
        try:
            from app.db.mediaserver_oper import MediaServerOper  # type: ignore
        except Exception:
            MediaServerOper = None

try:
    from app.db.oper.transferhistory import TransferHistoryOper
except Exception:
    try:
        from app.db.transferhistory_oper import TransferHistoryOper  # type: ignore
    except Exception:
        TransferHistoryOper = None

try:
    from app.sdk.events import Event, eventmanager
except Exception:
    try:
        from app.core.event import Event, eventmanager  # type: ignore
    except Exception:
        Event = None

        class _NullEventManager:
            """eventmanager 缺失时的空实现，保证装饰器可用。"""

            @staticmethod
            def register(*_args, **_kwargs):
                def _decorator(func):
                    return func

                return _decorator

        eventmanager = _NullEventManager()  # type: ignore

try:
    from app.schemas.types import EventType
except ImportError:
    EventType = None  # type: ignore

try:
    from app.schemas.types import MessageType
except ImportError:
    try:
        from app.schemas import NotificationType as MessageType  # type: ignore
    except ImportError:
        MessageType = None  # type: ignore


def _create_meta_info(title: str, mtype: MediaType):
    """创建 MoviePilot MetaInfo，兼容 V2/V3。

    V3 同时存在两个 MetaInfo：
      - app.schemas.MetaInfo: pydantic model，字段名 name/type，全部默认 None，可无参构造
      - app.sdk.media.MetaInfo: 函数，必传位置参数 title，字段名 title/mtype（用于解析文件名/种子名）
    优先使用 pydantic 版（与 MaoyanDianYing 等参考插件一致），失败兜底用函数版。
    """
    meta = None
    last_err: Optional[Exception] = None
    try:
        from app.schemas import MetaInfo as _MetaInfo

        meta = _MetaInfo(name=title, type=mtype)
    except Exception as e:
        last_err = e
        try:
            from app.sdk.media import MetaInfo as _MetaInfo  # type: ignore

            meta = _MetaInfo(title=title, mtype=mtype)
        except Exception as e2:
            last_err = e2
            logger.warning("创建 MoviePilot MetaInfo 失败: %s", last_err)
            return None
    # 兜底 setattr，确保 name/title/type 都设上（不同版本字段名不同）
    for key, value in {
        "name": title,
        "title": title,
        "original_name": title,
        "type": mtype,
    }.items():
        try:
            setattr(meta, key, value)
        except Exception:
            try:
                object.__setattr__(meta, key, value)
            except Exception:
                pass
    return meta


# ─── TSV 解析与格式化引擎 ───

CATEGORY_MAP = {
    "tv_en": "TV (English)",
    "tv_nonen": "TV (Non-English)",
    "film_en": "Films (English)",
    "film_nonen": "Films (Non-English)",
    "tv": "TV",
    "film": "Films",
}

CATEGORY_MAP_INV = {
    "TV (English)": "tv_en",
    "TV (Non-English)": "tv_nonen",
    "Films (English)": "film_en",
    "Films (Non-English)": "film_nonen",
    "TV": "tv",
    "Films": "film",
    "Film": "film",
}

CATEGORY_ZH = {
    "tv_en": "剧集（英语）",
    "tv_nonen": "剧集（非英语）",
    "film_en": "电影（英语）",
    "film_nonen": "电影（非英语）",
    "tv": "剧集 TOP 10",
    "film": "电影 TOP 10",
}
CATEGORY_ORDER = ["tv_en", "tv_nonen", "film_en", "film_nonen"]
CATEGORY_ORDER_COUNTRY = ["tv", "film"]

COUNTRY_ZH = {
    "Australia": "澳大利亚", "United States": "美国", "United Kingdom": "英国", "Canada": "加拿大",
    "New Zealand": "新西兰", "Japan": "日本", "South Korea": "韩国", "Taiwan": "中国台湾", "Hong Kong": "中国香港",
    "Singapore": "新加坡", "Malaysia": "马来西亚", "Thailand": "泰国", "Philippines": "菲律宾", "Vietnam": "越南",
    "Indonesia": "印度尼西亚", "India": "印度", "France": "法国", "Germany": "德国", "Spain": "西班牙",
    "Italy": "意大利", "Netherlands": "荷兰", "Poland": "波兰", "Turkey": "土耳其", "Brazil": "巴西",
    "Mexico": "墨西哥", "Argentina": "阿根廷", "Colombia": "哥伦比亚", "Chile": "智利", "Saudi Arabia": "沙特阿拉伯",
    "United Arab Emirates": "阿联酋", "Egypt": "埃及", "Nigeria": "尼日利亚", "Kenya": "肯尼亚", "South Africa": "南非",
    "Israel": "以色列", "Sweden": "瑞典", "Norway": "挪威", "Denmark": "丹麦", "Finland": "芬兰", "Ireland": "爱尔兰",
    "Belgium": "比利时", "Switzerland": "瑞士", "Austria": "奥地利", "Portugal": "葡萄牙", "Greece": "希腊",
    "Czech Republic": "捷克", "Romania": "罗马尼亚", "Hungary": "匈牙利", "Ukraine": "乌克兰", "Russia": "俄罗斯",
}


def to_int(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    digits = re.sub(r"[^\d]", "", str(value))
    return int(digits) if digits else 0


def format_count(n: Optional[int]) -> str:
    if not n or n <= 0:
        return ""
    if n >= 100_000_000:
        return f"{n / 100_000_000:.1f}亿"
    if n >= 10_000:
        return f"{n / 10_000:.0f}万"
    return str(n)


def extract_clean_season(season_raw: str) -> Tuple[str, Optional[int]]:
    """把 Netflix 的 season_title 规整成「第N季」并取出季号。"""
    s = str(season_raw or "").strip()
    if not s or s.upper() == "N/A":
        return "", None
    m = re.search(r"Season\s*(\d+)", s, re.IGNORECASE) or re.search(r"第\s*(\d+)\s*季", s)
    if m:
        num = int(m.group(1))
        return f"第{num}季", num
    if re.search(r"Limited\s*Series", s, re.IGNORECASE) or "限定" in s:
        return "限定剧", 1
    return "", None


def country_match(row_country: str, want: str) -> bool:
    rc = str(row_country or "").strip()
    w = str(want or "").strip()
    if not w:
        return True
    if not rc:
        return False
    if rc == w or rc.lower() == w.lower():
        return True
    return w.lower() in rc.lower() or rc.lower() in w.lower()


def country_display_name(country: str) -> str:
    zh = COUNTRY_ZH.get(country)
    return f"{zh}（{country}）" if zh else country


def parse_tsv(text: str) -> Tuple[List[Dict[str, str]], List[str]]:
    rows: List[Dict[str, str]] = []
    countries: List[str] = []
    if not text:
        return rows, countries
    lines = text.splitlines()
    if len(lines) < 2:
        return rows, countries
    header = [h.strip() for h in lines[0].split("\t")]
    if "show_title" not in header or "weekly_rank" not in header:
        raise ValueError(f"TSV 表头异常，缺少必需列：{header}")
    country_seen = set()
    ncols = len(header)
    for line in lines[1:]:
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < ncols:
            parts += [""] * (ncols - len(parts))
        row = {header[i]: parts[i].strip() for i in range(ncols)}
        if not row.get("show_title"):
            continue
        cn = row.get("country_name", "")
        if cn and cn not in country_seen:
            country_seen.add(cn)
            countries.append(cn)
        rows.append(row)
    countries.sort()
    return rows, countries


def extract_latest(
    text: str, country: Optional[str] = None, categories: Optional[List[str]] = None
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """从 TSV 里取出「最新一周」的榜单条目，并按分类顺序排好。"""
    rows, countries = parse_tsv(text)
    if not rows:
        return [], countries

    if country is not None:
        wanted_cats = {"tv", "film"}
        target_order = CATEGORY_ORDER_COUNTRY
    else:
        wanted_cats = set(categories or CATEGORY_ORDER)
        target_order = CATEGORY_ORDER

    filtered = []
    latest_week: Dict[str, str] = {}
    for row in rows:
        raw_cat = row.get("category", "")
        cat_key = CATEGORY_MAP_INV.get(raw_cat)
        if not cat_key or cat_key not in wanted_cats:
            continue
        if country is not None and not country_match(row.get("country_name", ""), country):
            continue
        week = row.get("week", "")
        if week > latest_week.get(cat_key, ""):
            latest_week[cat_key] = week
        filtered.append(row)

    items = []
    for row in filtered:
        cat_key = CATEGORY_MAP_INV.get(row.get("category", ""))
        if not cat_key or row.get("week", "") != latest_week.get(cat_key, ""):
            continue
        items.append({
            "rank": to_int(row.get("weekly_rank")) or 0,
            "name": row.get("show_title", "").strip(),
            "season": row.get("season_title", "").strip(),
            "category": cat_key,
            "category_name": CATEGORY_MAP.get(cat_key, row.get("category", "")),
            "category_zh": CATEGORY_ZH.get(cat_key, cat_key),
            "mtype": "MOVIE" if (cat_key.startswith("film") or cat_key == "film") else "TV",
            "week": row.get("week", ""),
            "views": to_int(row.get("weekly_views")),
            "hours_viewed": to_int(row.get("weekly_hours_viewed")),
            "weeks_in_top10": to_int(row.get("cumulative_weeks_in_top_10")) or 0,
            "tmdbid": 0, "poster": "", "year": "", "zh_name": "", "status": "",
        })

    items.sort(key=lambda x: (target_order.index(x["category"]) if x["category"] in target_order else 99, x["rank"]))
    return items, countries


# ─── TMDB 文本过滤与匹配算法 ───

# Netflix 榜单名里常见的副标题后缀：Season X / Part X / Chapter X / Vol X / Book X / (YYYY)
_NETFLIX_SUFFIX_RE = re.compile(
    r"\s*[,:]\s*(?:Season|Part|Chapter|Vol\.?|Volume|Book|Series|Film|Movie|Collection)\s+\d+\b.*$",
    re.IGNORECASE,
)
_NETFLIX_YEAR_RE = re.compile(r"\s*\(\d{4}\)\s*$")

_TMDB_LOOSE_RECENT_DAYS = 730  # 宽松兜底时判定"近期发行"的窗口：Netflix 周榜以新片为主


def _clean_netflix_title(title: str) -> str:
    """剥离 Netflix 榜单标题中的季/部/年份后缀，得到更利于 TMDB 搜索的干净名字。"""
    if not title:
        return ""
    cleaned = _NETFLIX_SUFFIX_RE.sub("", title)
    cleaned = _NETFLIX_YEAR_RE.sub("", cleaned)
    return cleaned.strip()


def _normalize_title_for_compare(t: str) -> str:
    """忽略大小写/空白/常见标点，用于"完全一致"匹配。"""
    if not t:
        return ""
    return re.sub(r"[\s\-_:'\",.!?()\[\]{}&/\\|+@#$%^*~`]", "", t).lower()


def _as_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _item_release_date(item: dict) -> Optional[datetime]:
    """取出 TMDB 搜索结果的上映/首播日期，缺失或非法时返回 None。"""
    raw = str(item.get("release_date") or item.get("first_air_date") or "")[:10]
    if not raw:
        return None
    try:
        return datetime.strptime(raw, "%Y-%m-%d")
    except ValueError:
        return None


def _pick_best_tmdb_match(
    title: str, items: List[dict], media_type: MediaType, strict: bool = False
) -> int:
    """从 TMDB 搜索结果里挑最可能对应 Netflix 条目的那一个 id。

    优先级：
      1. original_title / original_name 与输入完全一致（忽略大小写/标点）
      2. title / name 完全一致
      3. original_title 与输入互为子串（取长度最接近的一条）
      4. title / name 与输入互为子串（取长度最接近的一条）
      5. 宽松兜底：优先 TMDB 相关性第一条；若存在"近期发行且热度更高"的候选则替换

    strict=True 时只做 1~4 的"标题确实对得上"判断，不做第 5 步兜底，
    避免把毫不相关的热门结果当成目标（例如 "The Gentlemen" 命中 "The Gentlemen's Hentai Club"）。
    """
    if not items:
        return 0
    title_field = "title" if media_type == MediaType.MOVIE else "name"
    original_field = "original_title" if media_type == MediaType.MOVIE else "original_name"
    needle = _normalize_title_for_compare(title)
    if not needle:
        return 0

    # 1) original 完全匹配
    for it in items:
        if _normalize_title_for_compare(it.get(original_field) or "") == needle:
            return int(it.get("id") or 0)
    # 2) 本地化 title 完全匹配
    for it in items:
        if _normalize_title_for_compare(it.get(title_field) or "") == needle:
            return int(it.get("id") or 0)

    def substring_hit(field: str) -> int:
        """互为子串的候选里取长度最接近的，避免 "Graveyard" 被 "Graveyard Carz" 抢先命中。"""
        best_diff: Optional[int] = None
        best_id = 0
        for it in items:
            cand = _normalize_title_for_compare(it.get(field) or "")
            if not cand or not (needle in cand or cand in needle):
                continue
            diff = abs(len(cand) - len(needle))
            if best_diff is None or diff < best_diff:
                best_diff, best_id = diff, int(it.get("id") or 0)
        return best_id

    # 3) / 4) original 与本地化标题互为子串
    hit = substring_hit(original_field) or substring_hit(title_field)
    if hit or strict:
        return hit

    # 5) 宽松兜底：TMDB 相关性第一条为基准，只被"更近期发行且更热门"的候选顶替
    pool = [it for it in items if it.get("poster_path")] or list(items)
    best = pool[0]
    best_pop = _as_float(best.get("popularity"))
    now = datetime.now()
    for it in pool[1:]:
        released = _item_release_date(it)
        if not released or (now - released).days > _TMDB_LOOSE_RECENT_DAYS:
            continue
        pop = _as_float(it.get("popularity"))
        if pop > best_pop:
            best, best_pop = it, pop
    return int(best.get("id") or 0)


class TmdbHelper:
    """TMDB 数据辅助器（使用 MoviePilot 内置 TMDB API）。"""

    @staticmethod
    def api() -> Optional[TmdbApi]:
        """构造 TmdbApi，兼容不同版本的构造签名。"""
        if not TmdbApi:
            return None
        try:
            return TmdbApi(language="zh")
        except TypeError:
            return TmdbApi()

    @staticmethod
    def get_poster_url(poster_path: str) -> str:
        """将 TMDB 海报相对路径转换为 MP 代理 URL；空路径返回空字符串。"""
        if not poster_path:
            return ""
        if poster_path.startswith("http"):
            if "image.tmdb.org" in poster_path:
                return f"/api/v1/system/img/1?imgurl={poster_path}"
            return poster_path
        return f"/api/v1/system/img/1?imgurl=https://image.tmdb.org/t/p/w500{poster_path}"


# ─── 插件主类 ───


class NetflixTop10(_PluginBase):
    """网飞排行榜插件主类：抓取 Netflix 官方周榜 + TMDB 识别 + 一键订阅 + 新上榜提醒。"""

    plugin_name = "网飞排行榜"
    plugin_desc = (
        "Netflix（Tudum Top 10）官方周榜：支持动态自选地区一键切换、仪表盘大屏挂载、"
        "精准识别分季订阅，海报墙直达站内详情页。"
    )
    plugin_icon = "https://upload.wikimedia.org/wikipedia/commons/thumb/0/08/Netflix_2015_logo.svg/512px-Netflix_2015_logo.svg.png"
    plugin_version = "1.1.22"
    plugin_author = "hongyu7314, shenche"
    author_url = "https://github.com/hongyu7314"
    plugin_config_prefix = "netflixtop10_"
    plugin_order = 26
    auth_level = 1

    _enabled = False
    _show_dashboard = True
    _countries_key = "netflixtop10_countries"
    _prev_key = "netflixtop10_prev"
    _notified_key = "netflixtop10_notified"
    _refresh_interval = 6
    _fetch_lock = threading.Lock()
    _view_scope = "global"

    _raw_tsv_cache: Dict[str, Any] = {}

    # 缓存 TTL
    _tmdb_cache_ttl = 7 * 86400       # TMDB 识别缓存 7 天
    _detail_cache_ttl = 7 * 86400     # TMDB 详情缓存 7 天
    _status_cache_ttl = 1800          # 订阅/入库状态缓存 30 分钟
    _countries_cache_ttl = 7 * 86400  # 国家列表缓存 7 天
    _raw_tsv_ttl = 6 * 3600           # 原始 TSV 内存缓存 6 小时

    PRESET_REGIONS: List[Dict[str, str]] = [
        {"value": "global",        "label": "全球",     "icon": "mdi-earth"},
        {"value": "Hong Kong",     "label": "中国香港", "icon": "mdi-flag-variant"},
        {"value": "United States", "label": "美国",     "icon": "mdi-flag-variant"},
        {"value": "South Korea",   "label": "韩国",     "icon": "mdi-flag-variant"},
        {"value": "Japan",         "label": "日本",     "icon": "mdi-flag-variant"},
    ]

    # 数据源候选（按优先级依次尝试）
    GLOBAL_URLS = [
        "https://www.netflix.com/tudum/top10/data/all-weeks-global.tsv",
        "https://www.netflix.com/tudum/top10/all-weeks-global.tsv",
        "https://top10.netflix.com/data/all-weeks-global.tsv",
    ]
    COUNTRIES_URLS = [
        "https://www.netflix.com/tudum/top10/data/all-weeks-countries.tsv",
        "https://www.netflix.com/tudum/top10/all-weeks-countries.tsv",
        "https://top10.netflix.com/data/all-weeks-countries.tsv",
    ]
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/plain,text/csv,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.netflix.com/tudum/top10",
    }

    @staticmethod
    def get_render_mode() -> Tuple[str, str]:
        return "vuetify", ""

    # ─── 仪表盘大屏挂载 ───

    def get_dashboard_meta(self) -> List[Dict[str, str]]:
        if not self.get_state() or not getattr(self, "_show_dashboard", True):
            return []
        return [{"key": "netflixtop10", "name": "网飞热播周榜"}]

    def get_dashboard(self, key: str = "netflixtop10", **kwargs):
        if not self.get_state() or key not in ("", "netflixtop10") or not getattr(self, "_show_dashboard", True):
            return None
        full_page = self.get_page(is_dashboard=True)
        return (
            {"cols": 12, "sm": 12, "md": 12, "lg": 12},
            {
                "title": f"Netflix Top 10 · {country_display_name(self._view_scope)}",
                "subtitle": "官方每周热播排行（支持鼠标滚轮上下翻阅）",
                "refresh": 3600,
                "border": True,
            },
            full_page,
        )

    def _get_scope_cache_key(self, scope: str) -> str:
        """按地区分桶缓存榜单，切地区时可直接命中已抓取的缓存。"""
        safe_scope = re.sub(r"[^a-zA-Z0-9_]", "_", scope)
        return f"netflixtop10_rank_{safe_scope}"

    # ─── 生命周期 ───

    def init_plugin(self, config: dict | None = None) -> None:
        config = config or {}
        self._enabled = bool(config.get("enabled", False))
        self._show_dashboard = bool(config.get("show_dashboard", True))
        self._rank_scope = str(config.get("rank_scope", "global") or "global").strip() or "global"

        # 详情页展示的地区 scope 独立于表单配置：表单里的「默认榜单范围」变更时才重置
        last_configured_scope = self.get_data("netflixtop10_cfg_scope")
        if last_configured_scope != self._rank_scope:
            self._view_scope = self._rank_scope
            self.save_data("netflixtop10_view_scope", {"scope": self._view_scope, "ts": time.time()})
            self.save_data("netflixtop10_cfg_scope", self._rank_scope)
        else:
            cached_view = self.get_data("netflixtop10_view_scope")
            if isinstance(cached_view, dict) and cached_view.get("scope"):
                self._view_scope = str(cached_view["scope"]).strip() or self._rank_scope
            else:
                self._view_scope = self._rank_scope

        cats = config.get("media_categories")
        self._media_categories = [c for c in (cats or []) if c in CATEGORY_MAP] or list(CATEGORY_ORDER)
        self._refresh_interval = int(config.get("refresh_interval", 6) or 6)
        self._reminder_enabled = bool(config.get("reminder_enabled", False))
        self._reminder_msgtype = str(config.get("reminder_msgtype", "Plugin") or "Plugin")
        self._auto_subscribe = bool(config.get("auto_subscribe", False))

        self._subscribe_oper = SubscribeOper() if SubscribeOper else None
        self._media_oper = MediaServerOper() if MediaServerOper else None
        self._transfer_oper = TransferHistoryOper() if TransferHistoryOper else None

        logger.info(
            "【网飞排行】插件初始化：enabled=%s, rank_scope=%s, view_scope=%s, categories=%s, interval=%sh, dashboard=%s",
            self._enabled, self._rank_scope, self._view_scope,
            self._media_categories, self._refresh_interval, self._show_dashboard,
        )

        if config.get("run_once_flag"):
            threading.Thread(
                target=self._run_refresh_safe, name="NetflixTop10.RunOnce", daemon=True
            ).start()
            self.update_config({**config, "run_once_flag": False})

        if self._enabled:
            cached = self.get_data(self._get_scope_cache_key(self._view_scope))
            if not cached or not isinstance(cached, dict) or not cached.get("rows"):
                threading.Thread(
                    target=self._run_refresh_safe,
                    kwargs={"notify": False, "scope": self._view_scope},
                    name="NetflixTop10.InitialRefresh",
                    daemon=True,
                ).start()
            # 后台刷新国家列表（低频，7 天一次），供配置表单选择地区
            threading.Thread(
                target=self._refresh_country_list, name="NetflixTop10.CountryList", daemon=True
            ).start()

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return []

    def get_service(self) -> List[dict]:
        """插件启用时注册周期刷新任务。"""
        if not self.get_state():
            return []
        return [
            {
                "id": "NetflixTop10.AutoRefresh",
                "name": "网飞排行榜自动刷新",
                "trigger": IntervalTrigger(hours=self._refresh_interval),
                "func": self._run_refresh_safe,
                "kwargs": {},
            }
        ]

    def stop_service(self) -> None:
        self._enabled = False
        logger.info("【网飞排行】插件已停止")

    # ─── API 注册 ───

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {"path": "/subscribe", "endpoint": self.add_subscribe, "methods": ["GET"], "summary": "添加订阅"},
            {"path": "/run-once", "endpoint": self.run_once, "methods": ["GET"], "summary": "立即抓取一次"},
            {"path": "/get-cache", "endpoint": self.get_cache, "methods": ["GET"], "summary": "获取缓存数据"},
            {"path": "/clear-cache", "endpoint": self.clear_cache, "methods": ["GET"], "summary": "清理插件缓存"},
            {"path": "/switch-region", "endpoint": self.switch_region, "methods": ["GET"],
             "summary": "切换详情页展示的地区榜单（全球/中国香港/美国/韩国/日本）"},
        ]

    # ─── 配置表单 ───

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        # 榜单范围：全球 + 已缓存的国家列表（首次启用后自动获取）
        scope_items = [{"title": "全球", "value": "global"}]
        try:
            cached = self.get_data(self._countries_key)
            if cached and isinstance(cached, dict) and cached.get("countries"):
                for c in cached["countries"]:
                    scope_items.append({"title": country_display_name(c), "value": c})
        except Exception:
            pass

        msgtype_items = [{"title": item.value, "value": item.name} for item in MessageType] if MessageType else []

        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {"component": "VSwitch", "props": {"model": "enabled", "label": "启用插件"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {"component": "VSwitch", "props": {
                                    "model": "show_dashboard", "label": "启用首页仪表盘展现",
                                    "hint": "开启后可在首页配置中添加大屏组件", "persistent-hint": True}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {"component": "VSwitch", "props": {"model": "reminder_enabled", "label": "新上榜提醒"}}]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {"component": "VSelect", "props": {
                                    "model": "rank_scope",
                                    "label": "默认榜单范围",
                                    "variant": "outlined", "density": "compact",
                                    "items": scope_items,
                                }}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {"component": "VSelect", "props": {
                                    "model": "refresh_interval",
                                    "label": "自动刷新间隔（小时）",
                                    "variant": "outlined", "density": "compact",
                                    "items": [
                                        {"title": "1小时", "value": 1},
                                        {"title": "2小时", "value": 2},
                                        {"title": "3小时", "value": 3},
                                        {"title": "6小时", "value": 6},
                                        {"title": "12小时", "value": 12},
                                        {"title": "24小时", "value": 24},
                                    ],
                                }}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {"component": "VSwitch", "props": {
                                    "model": "auto_subscribe", "label": "自动订阅新上榜", "color": "primary"}}]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                                {"component": "VSelect", "props": {
                                    "model": "media_categories",
                                    "label": "全球榜单分类",
                                    "multiple": True, "chips": True,
                                    "variant": "outlined", "density": "compact",
                                    "items": [
                                        {"title": CATEGORY_ZH["tv_en"], "value": "tv_en"},
                                        {"title": CATEGORY_ZH["tv_nonen"], "value": "tv_nonen"},
                                        {"title": CATEGORY_ZH["film_en"], "value": "film_en"},
                                        {"title": CATEGORY_ZH["film_nonen"], "value": "film_nonen"},
                                    ],
                                }}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                                {"component": "VSelect", "props": {
                                    "model": "reminder_msgtype",
                                    "label": "消息类型",
                                    "variant": "outlined", "density": "compact",
                                    "items": msgtype_items,
                                }}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 3}, "content": [
                                {"component": "VSwitch", "props": {"model": "run_once_flag", "label": "保存后立即运行一次"}}]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12}, "content": [
                                {"component": "VAlert", "props": {
                                    "type": "info", "variant": "tonal", "density": "compact", "class": "mt-2",
                                }, "text": (
                                    "数据来自 Netflix 官方 Tudum Top 10 周榜（每周二更新）；开启「新上榜提醒」后，"
                                    "每周榜单更新时推送新上榜片目并标注订阅状态；开启「自动订阅新上榜」会对新上榜且未订阅/未入库的片目自动添加订阅。"
                                    "「默认榜单范围」仅决定默认抓取的地区；详情页顶部支持全球/中国香港/美国/韩国/日本五个快捷地区一键切换，"
                                    "切换后立即触发后台抓取（约 1-2 分钟）。"
                                    "国家榜单需下载较大数据文件，如获取失败请检查网络（可能需要代理）。"
                                )}]},
                        ],
                    },
                ],
            }
        ], {
            "enabled": False,
            "show_dashboard": True,
            "rank_scope": "global",
            "media_categories": list(CATEGORY_ORDER),
            "refresh_interval": 6,
            "reminder_enabled": False,
            "reminder_msgtype": "Plugin",
            "auto_subscribe": False,
            "run_once_flag": False,
        }

    # ─── 详情页 ───

    def _render_poster_card(self, item: dict) -> dict:
        """渲染单个海报卡片：海报 + 排名/季数徽章 + 状态条 + 标题 + 订阅按钮。

        结构（很重要）：
          VCard
            ├─ <a href="#/media?...">   ← 只有"海报 + 文字"是跳详情的热区
            │    ├─ 海报区（含排名/季数/状态徽章）
            │    └─ 标题/副标题/观看数据
            └─ 订阅按钮（在 <a> 之外）

        ⚠️ 订阅按钮**不能**放进 <a> 内。MoviePilot 插件页由前端 PageRender 统一绑定
        events.click，其 commonAction 不调用 preventDefault/stopPropagation，
        因此 <a> 内部的按钮点击会冒泡激活链接 —— 表现为"点订阅也跳到/弹出媒体详情页、
        且看不到订阅结果反馈"。把按钮移出 <a> 是唯一可靠的做法（配置层无法阻止冒泡）。
        """
        tmdbid = item.get("tmdbid") or 0
        name = item.get("name", "")
        zh_name = item.get("zh_name") or ""
        display_name = zh_name or name
        mtype = item.get("mtype", "TV")
        year = item.get("year", "")
        views = item.get("views") or 0
        hours = item.get("hours_viewed") or 0
        weeks = item.get("weeks_in_top10") or 0

        season_str, season_int = extract_clean_season(item.get("season", ""))
        card_title = f"{display_name} {season_str}".strip() if season_str else display_name

        # 计算订阅/入库状态（30 分钟缓存）
        status = item.get("status") or self._check_media_status(tmdbid, name, mtype)
        item["status"] = status
        status_color = {"影片已入库": "success", "订阅已添加": "info", "未添加订阅": "default"}.get(status, "default")

        sub_parts: List[str] = []
        if zh_name and name and zh_name != name:
            sub_parts.append(name)
        if year:
            sub_parts.append(str(year))
        sub_line = " · ".join(sub_parts)

        if views:
            views_line = f"周观看 {format_count(views)} 次"
        elif hours:
            views_line = f"周观看 {format_count(hours)} 小时"
        elif weeks:
            views_line = f"上榜 {weeks} 周"
        else:
            views_line = ""

        # 系统详情页 URL（仅当有 TMDB ID 时可点击）。
        # query 键名与 MoviePilot v3 前端 /media 路由的 props 映射一致：
        # media_source→mediaSource、media_id→mediaId、title、year、type（电影/电视剧）
        media_url = ""
        if tmdbid:
            media_url = (
                f"#/media?media_source=themoviedb&media_id={tmdbid}"
                f"&title={quote(display_name)}"
                f"&year={year or ''}"
                f"&type={quote('电影' if mtype == 'MOVIE' else '电视剧')}"
            )

        if item.get("poster"):
            poster_img = {
                "component": "VImg",
                "props": {"src": item.get("poster"), "aspect-ratio": "2/3", "cover": True, "class": "rounded"},
            }
        else:
            poster_img = {
                "component": "div",
                "props": {
                    "class": "rounded bg-grey-lighten-2 d-flex align-center justify-center",
                    "style": "aspect-ratio:2/3;",
                },
                "content": [{"component": "VIcon", "props": {"size": "large", "color": "grey"}, "text": "mdi-image-off"}],
            }

        poster_overlay: List[dict] = [
            {"component": "VChip",
             "props": {"size": "x-small", "color": "primary", "variant": "elevated",
                       "style": "position:absolute;top:6px;left:6px;z-index:2;"},
             "text": f"No.{item.get('rank')}"},
        ]
        if season_str:
            poster_overlay.append({
                "component": "VChip",
                "props": {"size": "x-small", "color": "purple", "variant": "elevated",
                          "style": "position:absolute;top:6px;right:6px;z-index:2;font-weight:bold;"},
                "text": season_str,
            })
        poster_overlay.append(poster_img)
        poster_overlay.append({
            "component": "div",
            "props": {"class": "text-white text-center",
                      "style": (f"position:absolute;bottom:0;left:0;right:0;background:var(--v-theme-{status_color}, #555);"
                                "font-size:10px;padding:2px 0;")},
            "text": status,
        })

        # 订阅按钮：未订阅且有 TMDB ID 时可点击。
        # 注意：按钮渲染在 <a> 之外（见下方卡片结构），避免点击穿透到详情页链接。
        can_sub = bool(status == "未添加订阅" and tmdbid)
        if can_sub:
            btn_text, btn_color, btn_icon = "订阅", "primary", "mdi-plus-circle-outline"
        elif not tmdbid:
            btn_text, btn_color, btn_icon = "未识别 TMDB", "default", "mdi-help-circle-outline"
        elif status == "订阅已添加":
            btn_text, btn_color, btn_icon = status, "info", "mdi-check-circle-outline"
        elif status == "影片已入库":
            btn_text, btn_color, btn_icon = status, "success", "mdi-check-circle-outline"
        else:
            btn_text, btn_color, btn_icon = status, "default", "mdi-information-outline"

        sub_btn = {
            "component": "VBtn",
            "props": {
                "size": "x-small",
                "color": btn_color,
                "variant": "elevated" if can_sub else "tonal",
                "block": True,
                "class": "mt-1",
                "prepend-icon": btn_icon,
                "text": btn_text,
                "disabled": not can_sub,
            },
        }
        if can_sub:
            sub_params = {"tmdbid": tmdbid, "name": name, "mtype": mtype, "apikey": settings.API_TOKEN}
            if season_int:
                sub_params["season"] = season_int
            sub_btn["events"] = {"click": {
                "api": "plugin/NetflixTop10/subscribe",
                "method": "get",
                "params": sub_params,
            }}

        info_items: List[dict] = [
            {"component": "div",
             "props": {"class": "text-body-2 font-weight-bold text-truncate", "style": "line-height:1.2;"},
             "text": card_title},
        ]
        if sub_line:
            info_items.append({
                "component": "div",
                "props": {"class": "text-caption text-medium-emphasis text-truncate mt-1",
                          "style": "font-size:11px !important;"},
                "text": sub_line,
            })
        if views_line:
            info_items.append({
                "component": "div",
                "props": {"class": "text-caption text-medium-emphasis mt-1",
                          "style": "font-size:11px !important;"},
                "text": views_line,
            })

        card_body: List[dict] = [
            {"component": "div", "props": {"style": "position:relative;"}, "content": poster_overlay},
            {"component": "VCardText", "props": {"class": "pa-2 pt-1"}, "content": info_items},
        ]
        btn_block = {"component": "VCardText", "props": {"class": "pa-2 pt-0"}, "content": [sub_btn]}

        # 卡面结构：可点击区（海报 + 文字）包在 <a> 内，订阅按钮单独成行、位于 <a> 之外
        card_content: List[dict] = []
        if media_url:
            card_content.append({
                "component": "a",
                "props": {
                    "href": media_url,
                    "target": "_blank",
                    "rel": "noopener noreferrer",
                    "class": "d-block text-decoration-none text-high-emphasis",
                    "style": "color:inherit;",
                    "title": "点击在新标签页打开站内详情页",
                },
                "content": card_body,
            })
        else:
            card_content.extend(card_body)
        card_content.append(btn_block)

        return {
            "component": "VCard",
            "props": {"variant": "outlined", "class": "h-100 netflix-card"},
            "content": card_content,
        }

    def _render_item_row(self, item: dict) -> dict:
        """渲染单个榜单条目行（保留紧凑行模式，供历史兼容/调试使用）。"""
        status = item.get("status") or self._check_media_status(
            item.get("tmdbid", 0), item.get("name", ""), item.get("mtype", "TV")
        )
        item["status"] = status

        name = item.get("name", "")
        display_name = item.get("zh_name") or name
        season_str, _ = extract_clean_season(item.get("season", ""))
        sub_parts = []
        if item.get("zh_name") and item["zh_name"] != name:
            sub_parts.append(name)
        if item.get("year"):
            sub_parts.append(str(item["year"]))
        if season_str:
            sub_parts.append(season_str)
        if item.get("weeks_in_top10"):
            sub_parts.append(f"上榜{item['weeks_in_top10']}周")
        sub_line = " ｜ ".join(str(p) for p in sub_parts if p)

        views_text = ""
        if item.get("views"):
            views_text = f"观看 {format_count(item['views'])}"
        elif item.get("hours_viewed"):
            views_text = f"时长 {format_count(item['hours_viewed'])}小时"

        poster = item.get("poster") or ""
        status_color = {"影片已入库": "success", "订阅已添加": "info"}.get(status, "default")

        can_sub = bool(status == "未添加订阅" and item.get("tmdbid"))
        sub_btn = {"component": "VBtn", "props": {
            "size": "x-small", "color": "primary" if can_sub else "default",
            "variant": "elevated" if can_sub else "tonal",
            "text": "订阅" if can_sub else status, "disabled": not can_sub,
        }}
        if can_sub:
            sub_btn["events"] = {"click": {
                "api": "plugin/NetflixTop10/subscribe",
                "method": "get",
                "params": {
                    "tmdbid": item.get("tmdbid"),
                    "name": name,
                    "mtype": item.get("mtype", "TV"),
                    "apikey": settings.API_TOKEN,
                },
            }}

        return {
            "component": "VRow",
            "props": {"class": "align-center py-1 border-b", "no-gutters": True},
            "content": [
                {"component": "VCol", "props": {"cols": "auto"}, "content": [
                    {"component": "div", "text": str(item.get("rank", "")),
                     "props": {"class": "text-h6 text-medium-emphasis px-2",
                               "style": "min-width:32px;text-align:center;"}}]},
                {"component": "VCol", "props": {"cols": "auto"}, "content": [
                    {"component": "VImg", "props": {
                        "src": poster, "width": 40, "height": 60, "cover": True, "class": "rounded"}}
                    if poster else
                    {"component": "div", "props": {"style": "width:40px;height:60px;",
                                                   "class": "rounded bg-grey-lighten-2"}}]},
                {"component": "VCol", "props": {"cols": True, "class": "px-2"}, "content": [
                    {"component": "div", "text": display_name,
                     "props": {"class": "font-weight-medium text-truncate"}},
                    {"component": "div", "text": sub_line,
                     "props": {"class": "text-caption text-medium-emphasis text-truncate"}}]},
                {"component": "VCol", "props": {"cols": "auto"}, "content": [
                    {"component": "div", "text": views_text,
                     "props": {"class": "text-caption text-center px-2", "style": "min-width:86px;"}}]},
                {"component": "VCol", "props": {"cols": "auto", "class": "px-2"}, "content": [
                    {"component": "div", "props": {"class": "d-flex align-center ga-1"}, "content": [
                        {"component": "VChip", "props": {"size": "x-small", "variant": "tonal", "color": status_color},
                         "text": status},
                        sub_btn]}]},
            ],
        }

    @staticmethod
    def _alert(text: str, type_: str = "info") -> dict:
        return {
            "component": "VRow",
            "content": [{"component": "VCol", "props": {"cols": 12}, "content": [
                {"component": "VAlert",
                 "props": {"type": type_, "variant": "tonal", "density": "compact"},
                 "text": text}]}],
        }

    def get_page(self, is_dashboard: bool = False, **kwargs) -> List[dict]:
        """渲染详情页/仪表盘大屏。is_dashboard=True 时把所有组件塞进一个可滚动视口。"""
        if not self.get_state():
            return [{"component": "VAlert",
                     "props": {"type": "info", "variant": "tonal"},
                     "text": "插件未启用，请在配置中开启。"}]

        cached_view = self.get_data("netflixtop10_view_scope")
        if isinstance(cached_view, dict) and cached_view.get("scope"):
            view_scope = str(cached_view["scope"]).strip() or "global"
        else:
            view_scope = getattr(self, "_view_scope", "global") or "global"

        cached = self.get_data(self._get_scope_cache_key(view_scope))

        contents: List[dict] = []

        # ① 快捷地区切换条：预设 5 个 + 表单选中的/当前展示的自定义地区
        dynamic_regions = list(self.PRESET_REGIONS)
        preset_values = {r["value"] for r in dynamic_regions}
        for extra in (getattr(self, "_rank_scope", "global"), view_scope):
            if extra and extra not in preset_values:
                dynamic_regions.insert(1, {
                    "value": extra,
                    "label": country_display_name(extra),
                    "icon": "mdi-flag-variant",
                })
                preset_values.add(extra)

        btn_items: List[dict] = []
        for r in dynamic_regions:
            is_active = (r["value"] == view_scope)
            btn = {
                "component": "VBtn",
                "props": {
                    "size": "small",
                    "variant": "elevated" if is_active else "tonal",
                    "color": "primary" if is_active else "default",
                    "class": "ma-1",
                    "prepend-icon": r["icon"],
                },
                "text": r["label"],
            }
            if not is_active:
                if is_dashboard:
                    # 仪表盘里没有 PageRender 事件绑定，改用直链跳转
                    btn["props"]["href"] = (
                        f"/api/v1/plugin/NetflixTop10/switch-region"
                        f"?scope={quote(r['value'])}&redirect=1&apikey={settings.API_TOKEN}"
                    )
                    btn["props"]["target"] = "_self"
                else:
                    btn["events"] = {"click": {
                        "api": "plugin/NetflixTop10/switch-region",
                        "method": "get",
                        "params": {"scope": r["value"], "apikey": settings.API_TOKEN},
                    }}
            btn_items.append(btn)

        contents.append({
            "component": "VCard",
            "props": {"class": "mb-3", "variant": "outlined"},
            "content": [{"component": "VCardText",
                         "props": {"class": "pa-3 d-flex align-center flex-wrap ga-1"},
                         "content": [
                             {"component": "span",
                              "props": {"class": "text-subtitle-2 mr-3 font-weight-bold"},
                              "text": "切换地区："},
                             *btn_items]}],
        })

        if not cached or not isinstance(cached, dict) or not cached.get("rows"):
            contents.append({
                "component": "VAlert",
                "props": {"type": "info", "variant": "tonal", "class": "mb-3"},
                "text": f"「{country_display_name(view_scope)}」榜单数据后台正在抓取中，请稍后点击「立即刷新」查看。",
            })
            return contents

        rows = cached.get("rows", [])
        header_text = (
            f"范围：{country_display_name(view_scope)} ｜ 数据周期：{cached.get('week', '最新')} ｜ "
            f"共 {len(rows)} 条 ｜ 更新：{cached.get('update_time', '')}"
        )

        # ② 顶部信息条 + 操作按钮（仪表盘模式下精简）
        if not is_dashboard:
            contents.append({
                "component": "VRow",
                "props": {"class": "align-center mb-2", "no-gutters": True},
                "content": [
                    {"component": "VCol", "props": {"cols": 12, "md": 8}, "content": [
                        {"component": "VAlert",
                         "props": {"type": "success", "variant": "tonal", "density": "compact"},
                         "text": header_text}]},
                    {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                        {"component": "div", "props": {"class": "d-flex justify-end ga-2"}, "content": [
                            {"component": "VBtn",
                             "props": {"size": "small", "color": "primary", "variant": "tonal", "text": "立即刷新"},
                             "events": {"click": {"api": "plugin/NetflixTop10/run-once",
                                                  "method": "get",
                                                  "params": {"apikey": settings.API_TOKEN}}}},
                            {"component": "VBtn",
                             "props": {"size": "small", "color": "warning", "variant": "tonal", "text": "清理缓存"},
                             "events": {"click": {"api": "plugin/NetflixTop10/clear-cache",
                                                  "method": "get",
                                                  "params": {"apikey": settings.API_TOKEN}}}},
                        ]}]},
                ],
            })

        # ③ 每个分类一张海报墙
        target_cats = CATEGORY_ORDER if view_scope == "global" else CATEGORY_ORDER_COUNTRY
        for cat in target_cats:
            cat_rows = [r for r in rows if r.get("category") == cat]
            if not cat_rows:
                continue
            cards = [
                {"component": "VCol",
                 "props": {"cols": 6, "sm": 4, "md": 3, "lg": 2},
                 "content": [self._render_poster_card(item)]}
                for item in cat_rows
            ]
            contents.append({
                "component": "VCard",
                "props": {"class": "mb-4", "variant": "flat", "style": "background:transparent;"},
                "content": [
                    {"component": "VCardTitle",
                     "props": {"class": "text-subtitle-1 px-1"},
                     "text": f"🔥 {CATEGORY_ZH.get(cat, cat)} · {cached.get('week', '')}"},
                    {"component": "VRow", "props": {"dense": True}, "content": cards},
                ],
            })

        # 仪表盘模式：所有组件打包进一个滚动视口，支持滚轮翻阅
        if is_dashboard:
            return [{
                "component": "div",
                "props": {"style": ("max-height: 700px; overflow-y: auto; overflow-x: hidden;"
                                    " width: 100%; padding-right: 6px;")},
                "content": contents,
            }]

        return contents

    # ─── 数据抓取与识别 ───

    @staticmethod
    def _get_proxies() -> Optional[dict]:
        """读取宿主代理配置（兼容 str/dict）。"""
        try:
            proxy = getattr(settings, "PROXY", None)
            if not proxy:
                return None
            if isinstance(proxy, dict):
                return proxy
            if isinstance(proxy, str):
                return {"http": proxy, "https": proxy}
        except Exception:
            pass
        return None

    def _fetch_tsv(self, urls: List[str]) -> str:
        """依次尝试候选 URL（先直连后代理）抓取 TSV 文本，内存缓存 6 小时。"""
        cache_key = "global" if "global" in urls[0] else "country"
        cached_entry = self._raw_tsv_cache.get(cache_key)
        if cached_entry and (time.time() - cached_entry.get("ts", 0) < self._raw_tsv_ttl):
            return cached_entry.get("text", "")

        proxies = self._get_proxies()
        attempts: List[Optional[dict]] = [None]
        if proxies:
            attempts.append(proxies)

        last_err = ""
        for proxy in attempts:
            for url in urls:
                try:
                    resp = RequestUtils(headers=self.HEADERS, timeout=60, proxies=proxy).get_res(url)
                    if resp is not None and resp.ok:
                        text = (resp.text or "").strip()
                        if text and not text.lstrip().startswith("<") and "show_title" in text[:2000]:
                            self._raw_tsv_cache[cache_key] = {"text": text, "ts": time.time()}
                            return text
                        last_err = f"{url} 返回内容异常"
                    elif resp is not None:
                        last_err = f"{url} HTTP {resp.status_code}"
                    else:
                        last_err = f"{url} 请求失败"
                except Exception as e:
                    last_err = f"{url} {e}"
                logger.debug("【网飞排行】数据源尝试失败：%s", last_err)

        raise ConnectionError(
            f"Netflix 官方数据源请求失败（{last_err}）。"
            "Netflix 可能限制了当前出口 IP，家庭宽带网络通常可正常访问；"
            "如在受限网络环境请为 MoviePilot 配置代理后重试。"
        )

    def _run_refresh_safe(self, notify: bool = True, scope: Optional[str] = None):
        """带锁的刷新入口（线程安全）。scope=None 时用当前展示地区。"""
        with self._fetch_lock:
            try:
                self._auto_refresh(notify=notify, scope=scope)
            except Exception as e:
                logger.error("【网飞排行】刷新失败: %s", e)

    def _auto_refresh(self, notify: bool = True, scope: Optional[str] = None):
        """核心刷新：抓取榜单 -> TMDB 识别 -> 更新缓存 -> 新上榜通知。"""
        scope = (scope or self._view_scope or "global").strip() or "global"
        logger.info("【网飞排行】开始刷新，scope=%s", scope)
        country = None if scope == "global" else scope
        urls = self.GLOBAL_URLS if country is None else self.COUNTRIES_URLS

        text = self._fetch_tsv(urls)
        items, countries = extract_latest(text, country=country, categories=self._media_categories)
        if not items:
            raise ValueError("未解析到榜单数据（请检查榜单范围/分类配置，或数据源格式变化）")

        # 缓存国家列表（供配置表单使用）
        if countries:
            self.save_data(self._countries_key, {"countries": countries, "ts": time.time()})

        # 复用同一地区的旧缓存里已识别的 TMDB 身份。
        # 复用前先确认识别缓存里仍有该条目的有效记录，否则重新识别 ——
        # 否则一旦某次识别错误（或识别策略升级），错误的 tmdbid/海报会被永久黏住。
        scope_cache_key = self._get_scope_cache_key(scope)
        cached = self.get_data(scope_cache_key)
        existing: Dict[str, dict] = {}
        if cached and isinstance(cached, dict) and cached.get("scope") == scope:
            for old in cached.get("rows", []):
                if not old.get("tmdbid"):
                    continue
                if not self._get_cached(self._tmdb_cache_key(old.get("name") or "", old.get("mtype") or "TV"),
                                        self._tmdb_cache_ttl):
                    continue
                existing[f"{old.get('category', '')}::{old.get('name', '')}"] = old

        enriched = []
        new_tmdb_count = 0
        for item in items:
            old = existing.get(f"{item['category']}::{item['name']}")
            if old:
                for field in ("tmdbid", "poster", "year", "zh_name"):
                    if old.get(field):
                        item[field] = old[field]
            if not item.get("tmdbid"):
                tmdb_info = self._search_tmdb_with_cache(item["name"], item["mtype"])
                if tmdb_info:
                    item["tmdbid"] = tmdb_info.get("id") or 0
                    item["poster"] = TmdbHelper.get_poster_url(tmdb_info.get("poster_path") or "")
                    item["zh_name"] = tmdb_info.get("zh_name") or ""
                    item["year"] = tmdb_info.get("year") or ""
                new_tmdb_count += 1
                time.sleep(0.15)
            enriched.append(item)

        week = enriched[0].get("week", "") if enriched else ""
        self.save_data(scope_cache_key, {
            "scope": scope, "week": week, "rows": enriched, "total": len(enriched),
            "update_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "timestamp": time.time(),
        })
        logger.info("【网飞排行】刷新完成，scope=%s 周期 %s 共 %d 条（新识别 TMDB %d 条）",
                    scope, week, len(enriched), new_tmdb_count)

        if notify:
            self._notify_new_entries(enriched, scope, week)

    def _refresh_country_list(self):
        """后台刷新国家列表（7 天一次），供配置表单与自定义地区使用。"""
        try:
            cached = self.get_data(self._countries_key)
            if cached and isinstance(cached, dict) and cached.get("countries"):
                if time.time() - (cached.get("ts") or 0) < self._countries_cache_ttl:
                    return
            text = self._fetch_tsv(self.COUNTRIES_URLS)
            _, countries = extract_latest(text, country=None, categories=list(CATEGORY_ORDER))
            if countries:
                self.save_data(self._countries_key, {"countries": countries, "ts": time.time()})
                logger.info("【网飞排行】国家列表已更新，共 %d 个市场", len(countries))
        except Exception as e:
            logger.warning("【网飞排行】国家列表刷新失败：%s", e)

    # ─── TMDB 识别 ───

    @staticmethod
    def _tmdb_cache_key(title: str, mtype: str) -> str:
        # 命名空间带版本号：识别策略变更时 bump，可一次性作废历史错误缓存
        md5 = hashlib.md5(f"{mtype}::{title}".encode("utf-8")).hexdigest()[:12]
        return f"netflixtop10_tmdb_v2_{md5}"

    def _get_cached(self, key: str, ttl: int) -> Optional[Any]:
        try:
            cached = self.get_data(key)
            if cached and isinstance(cached, dict):
                if time.time() - (cached.get("ts") or 0) < ttl:
                    return cached.get("data")
        except Exception:
            pass
        return None

    def _save_cached(self, key: str, data: Any) -> None:
        try:
            self.save_data(key, {"data": data, "ts": time.time()})
        except Exception:
            pass

    def _search_tmdb_with_cache(self, title: str, mtype: str) -> Optional[dict]:
        """带 7 天缓存的 TMDB 识别：优先严格标题搜索，回退宿主识别链，最后宽松兜底。"""
        if not title:
            return None
        cache_key = self._tmdb_cache_key(title, mtype)
        cached = self._get_cached(cache_key, self._tmdb_cache_ttl)
        if cached:
            return cached

        media_type = MediaType.MOVIE if mtype == "MOVIE" else MediaType.TV
        tmdb_id = 0

        candidates: List[str] = [title]
        cleaned = _clean_netflix_title(title)
        if cleaned and cleaned != title:
            candidates.append(cleaned)

        # 1. 底层 Search 客户端直接调用 + 严格标题匹配。
        #    刻意绕开 TmdbApi._project_search_results：它用 `查询词 in item["name"]` 过滤，
        #    而 language=zh 时 item["name"] 是中文名（"绅士们"/"怪物史瑞克"），
        #    英文榜单标题永远不可能是其子串 —— 结果会被整批过滤掉（曾导致 40 条只认出 11 条）。
        probed: List[Tuple[str, list]] = []
        for cand_title in candidates:
            try:
                api = TmdbHelper.api()
                if not api:
                    break
                if media_type == MediaType.MOVIE:
                    raw_results = list(api.search.movies(term=cand_title) or [])
                else:
                    raw_results = list(api.search.tv_shows(term=cand_title) or [])
            except Exception as e:
                logger.debug("【网飞排行】TMDB 底层搜索 '%s' 失败：%s", cand_title, e)
                raw_results = []
            probed.append((cand_title, raw_results))
            if not raw_results:
                continue
            matched = _pick_best_tmdb_match(cand_title, raw_results, media_type, strict=True)
            if matched:
                tmdb_id = matched
                if cand_title != title:
                    logger.info("【网飞排行】'%s' 未直接命中，已用清理后标题 '%s' 匹配到 TMDB %s",
                                title, cand_title, tmdb_id)
                break

        # 2. 回退：宿主识别链（利用宿主 TMDB 缓存与中文别名匹配）
        if not tmdb_id and getattr(self, "chain", None):
            try:
                meta = _create_meta_info(title, media_type)
                if meta:
                    media_info = self.chain.recognize_media(meta=meta, cache=True)
                    if media_info and getattr(media_info, "tmdb_id", None):
                        source = str(getattr(media_info, "media_source", "") or "").lower()
                        if not source or source in ("themoviedb", "tmdb"):
                            tmdb_id = int(getattr(media_info, "tmdb_id"))
            except Exception as e:
                logger.debug("【网飞排行】识别链识别 '%s' 失败：%s", title, e)

        # 3. 最后兜底：宽松取第一个带海报的候选（复用第 1 步已抓到的结果，不重复请求）
        if not tmdb_id:
            for cand_title, raw_results in probed:
                if not raw_results:
                    continue
                tmdb_id = _pick_best_tmdb_match(cand_title, raw_results, media_type)
                if tmdb_id:
                    logger.info("【网飞排行】'%s' 无严格命中，宽松匹配到 TMDB %s", title, tmdb_id)
                    break

        if not tmdb_id:
            logger.warning("【网飞排行】TMDB 未匹配到 '%s'（%s）", title, mtype)
            return None

        # 4. 详情（海报/日期/中文名），7 天缓存
        detail_key = f"netflixtop10_detail_{mtype}_{tmdb_id}"
        detail = self._get_cached(detail_key, self._detail_cache_ttl)
        if detail is None:
            try:
                api = TmdbHelper.api()
                if api:
                    if media_type == MediaType.MOVIE:
                        detail = api.movie.details(tmdb_id)
                    else:
                        detail = api.tv.details(tmdb_id)
                    if detail:
                        self._save_cached(detail_key, detail)
            except Exception as e:
                logger.debug("【网飞排行】TMDB 详情 %s 失败：%s", tmdb_id, e)
                detail = None

        result = {
            "id": tmdb_id,
            "zh_name": (detail or {}).get("name") or (detail or {}).get("title") or "",
            "poster_path": (detail or {}).get("poster_path") or "",
            "year": str((detail or {}).get("first_air_date") or (detail or {}).get("release_date") or "")[:4],
            "media_type": mtype,
        }
        self._save_cached(cache_key, result)
        return result

    # ─── 媒体状态 ───

    def _check_media_status(self, tmdbid: int, name: str = "", mtype: str = "TV") -> str:
        """按 TMDB 媒体身份返回 影片已入库 / 订阅已添加 / 未添加订阅（结果缓存 30 分钟）。"""
        if not tmdbid:
            return "未添加订阅"
        media_type = MediaType.MOVIE if mtype == "MOVIE" else MediaType.TV
        m_val = media_type.value

        status_key = f"netflixtop10_status_{mtype}_{tmdbid}"
        cached = self._get_cached(status_key, self._status_cache_ttl)
        if cached:
            return cached

        media_source = "themoviedb"
        media_id = str(tmdbid)
        status = "未添加订阅"

        # 1. 媒体库（V3: media_source/media_id；V2: tmdbid）
        if self._media_oper:
            try:
                if self._media_oper.exists(media_source=media_source, media_id=media_id, mtype=m_val):
                    status = "影片已入库"
            except Exception as e:
                logger.debug("【网飞排行】媒体库查询异常：%s", e)
                try:
                    if self._media_oper.exists(tmdbid=int(tmdbid), mtype=m_val):
                        status = "影片已入库"
                except Exception:
                    pass

        # 2. 按标题兜底
        if status == "未添加订阅" and name and self._media_oper:
            try:
                if self._media_oper.exists(title=name, mtype=m_val):
                    status = "影片已入库"
            except Exception as e:
                logger.debug("【网飞排行】按标题查询媒体库异常：%s", e)

        # 3. 整理记录（兼容无媒体服务器同步协议的环境）
        if status == "未添加订阅" and self._transfer_oper:
            try:
                records = self._transfer_oper.get_by(
                    media_source=media_source, media_id=media_id, mtype=m_val
                )
                if any(getattr(r, "status", False) for r in records or []):
                    status = "影片已入库"
            except Exception as e:
                logger.debug("【网飞排行】整理记录查询异常：%s", e)

        # 4. 订阅表（V3: list_by_media_identity；V2: exists / get_by_tmdbid）
        if status == "未添加订阅" and self._subscribe_oper:
            oper = self._subscribe_oper
            try:
                if hasattr(oper, "list_by_media_identity"):
                    if oper.list_by_media_identity(media_source=media_source, media_id=media_id):
                        status = "订阅已添加"
                else:
                    if hasattr(oper, "exists") and oper.exists(tmdbid=int(tmdbid), mtype=m_val):
                        status = "订阅已添加"
                    elif hasattr(oper, "get_by_tmdbid") and oper.get_by_tmdbid(tmdbid=int(tmdbid), mtype=m_val):
                        status = "订阅已添加"
            except Exception as e:
                logger.debug("【网飞排行】订阅查询异常：%s", e)

        self._save_cached(status_key, status)
        return status

    # ─── 订阅 ───

    def _add_subscription(
        self, tmdbid: int, name: str, mtype: str, year: str = "", season: Optional[int] = None
    ) -> Tuple[bool, str]:
        """调用订阅链添加订阅，返回 (success, message)。

        MoviePilot V3 的 SubscribeChain.add 使用 media_source + media_id，
        V2 使用 tmdbid；这里两种签名都试一次，保证两个大版本都能订阅。
        """
        if not SubscribeChain:
            return False, "订阅链未就绪"
        media_type = MediaType.MOVIE if mtype == "MOVIE" else MediaType.TV

        base_kwargs: Dict[str, Any] = {
            "title": name,
            "year": year or "",
            "mtype": media_type,
            "username": "网飞排行",
        }
        if season:
            base_kwargs["season"] = int(season)

        attempts = [
            {**base_kwargs, "media_source": "themoviedb", "media_id": str(int(tmdbid))},  # V3
            {**base_kwargs, "tmdbid": int(tmdbid)},                                       # V2
        ]
        last_msg = ""
        for kwargs in attempts:
            try:
                sub_id, msg = SubscribeChain().add(**kwargs)
            except Exception as e:
                last_msg = str(e)
                logger.debug("【网飞排行】订阅调用失败（%s）：%s", sorted(kwargs), e)
                continue
            if sub_id:
                # 失效状态缓存，让卡片立刻反映"订阅已添加"
                self.del_data(f"netflixtop10_status_{mtype}_{tmdbid}")
                suffix = f" 第{season}季" if season else ""
                return True, f"订阅已添加：{name}{suffix}"
            last_msg = str(msg or "添加订阅失败")
        return False, last_msg or "添加订阅失败"

    def add_subscribe(
        self, tmdbid: int = None, name: str = "", mtype: str = "TV", apikey: str = None, season: int = None
    ):
        """API：为指定片目添加订阅。"""
        if apikey != settings.API_TOKEN:
            return self._api_resp(False, "API密钥错误")
        name = str(name or "").strip()
        logger.info("【网飞排行】添加订阅请求：%s (TMDB=%s, 类型=%s, 季=%s)", name, tmdbid, mtype, season)

        if not tmdbid and name:
            tmdb_info = self._search_tmdb_with_cache(name, mtype)
            if tmdb_info:
                tmdbid = tmdb_info.get("id")
                self._update_cached_tmdbid(name, mtype, tmdbid)
        if not tmdbid:
            return self._api_resp(False, f"未能识别《{name or '未知'}》的 TMDB 信息，请先刷新数据")

        tmdbid = int(tmdbid)
        status = self._check_media_status(tmdbid, name, mtype)
        if status == "影片已入库":
            return self._api_resp(False, "影片已入库，无需订阅", {"tmdbid": tmdbid})
        if status == "订阅已添加":
            return self._api_resp(False, "已订阅，无需重复订阅", {"tmdbid": tmdbid})

        ok, msg = self._add_subscription(tmdbid, name, mtype, season=season)
        return self._api_resp(ok, msg, {"tmdbid": tmdbid})

    def _update_cached_tmdbid(self, name: str, mtype: str, tmdbid: int) -> None:
        """将即时识别出的 TMDB ID 回写当前地区缓存。"""
        if not name or not tmdbid:
            return
        try:
            key = self._get_scope_cache_key(getattr(self, "_view_scope", "global") or "global")
            cached = self.get_data(key)
            if not isinstance(cached, dict):
                return
            hit = False
            for item in cached.get("rows", []):
                if item.get("name") == name and item.get("mtype") == mtype:
                    item["tmdbid"] = int(tmdbid)
                    hit = True
                    break
            if hit:
                self.save_data(key, cached)
        except Exception as e:
            logger.debug("【网飞排行】回写缓存失败：%s", e)

    # ─── 新上榜通知 ───

    def _notify_new_entries(self, rows: List[dict], scope: str, week: str):
        """新上榜提醒：对比上次榜单快照，推送新上榜片目（按周 + 片目去重）。"""
        try:
            if not self.get_state() or not self._reminder_enabled:
                return

            prev_key = f"{self._prev_key}_{scope}"
            notified_key = f"{self._notified_key}_{scope}"

            prev = self.get_data(prev_key)
            prev_titles: Dict[str, set] = {}
            if prev and isinstance(prev, dict) and prev.get("scope") == scope:
                for cat, names in (prev.get("titles") or {}).items():
                    prev_titles[cat] = set(names or [])

            new_items = [
                item for item in rows
                if item.get("name") and item["name"] not in prev_titles.get(item.get("category", ""), set())
            ]

            record = self.get_data(notified_key) or {}
            sent: set = set()
            if isinstance(record, dict) and record.get("week") == week and record.get("scope") == scope:
                sent = set(record.get("items") or [])
            pending = [i for i in new_items if f"{i.get('category')}::{i.get('name')}" not in sent]

            # 更新快照（无论是否推送，快照都以本次为准）
            self.save_data(prev_key, {
                "scope": scope,
                "week": week,
                "titles": {cat: sorted({i["name"] for i in rows if i.get("category") == cat})
                           for cat in CATEGORY_ORDER},
                "ts": time.time(),
            })

            if not pending:
                logger.info("【网飞排行】无待推送的新上榜片目（新上榜 %d 条均已推送过）", len(new_items))
                return

            mtype = None
            if MessageType:
                try:
                    mtype = MessageType[str(self._reminder_msgtype or "Plugin")]
                except (KeyError, TypeError):
                    mtype = getattr(MessageType, "Manual", getattr(MessageType, "Plugin", None))
            if mtype is None:
                logger.warning("【网飞排行】未取到消息类型，跳过通知")
                return

            scope_text = "全球" if scope == "global" else country_display_name(scope)
            lines = [f"Netflix Top 10 新上榜（{scope_text} · {week}）"]
            images: List[str] = []
            for item in pending:
                line = f"🆕 {item['rank']}. 《{item.get('zh_name') or item.get('name', '')}》"
                line += f"（{item.get('category_zh', '')}）"
                if item.get("views"):
                    line += f"周观看{format_count(item['views'])}"
                # 自动订阅（可选）
                season_int = None
                if item.get("season"):
                    _, season_int = extract_clean_season(item["season"])
                tag = ""
                if (self._auto_subscribe and item.get("tmdbid")
                        and self._check_media_status(item["tmdbid"], item["name"], item["mtype"]) == "未添加订阅"):
                    ok, _ = self._add_subscription(
                        item["tmdbid"], item["name"], item["mtype"], item.get("year", ""), season=season_int
                    )
                    tag = "【已自动订阅】" if ok else "【未订阅】"
                if not tag:
                    status = self._check_media_status(
                        item.get("tmdbid", 0), item.get("name", ""), item.get("mtype", "TV")
                    )
                    tag = "【未订阅】" if status == "未添加订阅" else "【已订阅】"
                lines.append(line + tag)

                poster = item.get("poster") or ""
                if poster.startswith("/api/v1/system/img/1?imgurl="):
                    images.append(poster.split("imgurl=", 1)[1])
                elif poster.startswith("http"):
                    images.append(poster)

                # 每 8 条一批推送
                if len(lines) >= 9:
                    self.post_message(
                        mtype=mtype, title="网飞排行榜新上榜", text="\n".join(lines),
                        image=random.choice(images) if images else None,
                    )
                    lines = [f"Netflix Top 10 新上榜（{scope_text} · {week}）续"]
                    images = []

            if len(lines) > 1:
                self.post_message(
                    mtype=mtype, title="网飞排行榜新上榜", text="\n".join(lines),
                    image=random.choice(images) if images else None,
                )

            sent.update(f"{i.get('category')}::{i.get('name')}" for i in pending)
            self.save_data(notified_key, {
                "scope": scope, "week": week,
                "items": sorted(sent)[-200:],
                "last_run": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            })
            logger.info("【网飞排行】新上榜推送完成，共 %d 条", len(pending))
        except Exception as e:
            logger.error("【网飞排行】新上榜提醒失败：%s", e)

    # ─── 订阅变更事件（失效状态短缓存）───

    @eventmanager.register(
        [EventType.SubscribeDeleted, EventType.SubscribeModified, EventType.SubscribeAdded]
        if EventType else []
    )
    def on_subscribe_changed(self, event: Any) -> None:
        if not getattr(self, "_enabled", False):
            return
        try:
            event_data = getattr(event, "event_data", None)
            data = event_data if isinstance(event_data, dict) else {}
            snap = data.get("subscribe_info") if isinstance(data.get("subscribe_info"), dict) else {}
            media = data.get("mediainfo") if isinstance(data.get("mediainfo"), dict) else {}
            info = snap or media
            source = str(info.get("media_source") or "").strip().lower()
            if source and source != "themoviedb":
                return
            raw_id = info.get("media_id") or info.get("tmdb_id") or info.get("tmdbid")
            if raw_id is None or str(raw_id).strip() == "":
                return
            tmdbid = int(str(raw_id).strip())
            self.del_data(f"netflixtop10_status_TV_{tmdbid}")
            self.del_data(f"netflixtop10_status_MOVIE_{tmdbid}")
            logger.info("【网飞排行】订阅变更，已清除 tmdbid=%s 状态缓存", tmdbid)
        except Exception as e:
            logger.debug("【网飞排行】订阅事件处理失败：%s", e)

    # ─── API 端点 ───

    @staticmethod
    def _api_resp(success: bool, message: str, data: Any = None) -> dict:
        """统一 API 返回信封。

        ⚠️ MoviePilot V3 前端请求层（interceptors）会严格校验信封：
        必须**恰好**是 success(boolean) / message(string) / data(存在) 三个键，
        否则 reject 并弹出「服务器返回了无效响应」（用户侧看到的就是切换地区失败提示）。
        所以每个端点都必须走这个函数，不要手写只带 success+message 的 dict。
        """
        return {"success": bool(success), "message": str(message or ""),
                "data": {} if data is None else data}

    def run_once(self, apikey: str = None):
        """API：立即抓取一次（后台线程执行，避免请求超时）。"""
        if apikey != settings.API_TOKEN:
            return self._api_resp(False, "API密钥错误")
        scope = getattr(self, "_view_scope", "global") or "global"
        threading.Thread(
            target=self._run_refresh_safe, kwargs={"notify": True, "scope": scope},
            name="NetflixTop10.RunOnce", daemon=True,
        ).start()
        return self._api_resp(True, "已在后台启动刷新，约需 10~30 秒，稍后刷新页面查看")

    def switch_region(self, scope: str = "", apikey: str = None, redirect: int = 0):
        """API：切换详情页展示的地区榜单。

        立即更新 view_scope 并启动后台线程抓取新地区数据；已有该地区缓存则直接命中。
        """
        if apikey != settings.API_TOKEN:
            return self._api_resp(False, "API密钥错误")
        scope = (scope or "global").strip() or "global"
        label = "全球" if scope == "global" else country_display_name(scope)

        # 先更新 view_scope + 持久化，让 get_page 立刻反映新选择
        self._view_scope = scope
        self.save_data("netflixtop10_view_scope", {"scope": scope, "ts": time.time()})

        cached = self.get_data(self._get_scope_cache_key(scope))
        if not (cached and isinstance(cached, dict) and cached.get("rows")):
            logger.info("【网飞排行】切换地区 %s：启动后台抓取", label)
            threading.Thread(
                target=self._run_refresh_safe, kwargs={"notify": False, "scope": scope},
                name=f"NetflixTop10.SwitchRegion.{scope}", daemon=True,
            ).start()

        if redirect:
            from fastapi.responses import RedirectResponse

            return RedirectResponse(url="/#/", status_code=303)

        return self._api_resp(True, f"已切换至 {label}，稍后刷新页面查看",
                              {"scope": scope, "label": label})

    def get_cache(self, apikey: str = None):
        """API：获取当前地区缓存数据（每次重算订阅状态）。"""
        if apikey != settings.API_TOKEN:
            return self._api_resp(False, "API密钥错误")
        scope = getattr(self, "_view_scope", "global") or "global"
        cached = self.get_data(self._get_scope_cache_key(scope))
        if cached and isinstance(cached, dict) and cached.get("rows"):
            for item in cached.get("rows", []):
                item["status"] = self._check_media_status(
                    item.get("tmdbid", 0), item.get("name", ""), item.get("mtype", "TV")
                )
            return self._api_resp(True, "", cached)
        return self._api_resp(True, "", {"rows": [], "total": 0})

    def clear_cache(self, apikey: str = None):
        """API：清理全部插件缓存并静默重建。"""
        if apikey != settings.API_TOKEN:
            return self._api_resp(False, "API密钥错误")
        try:
            all_items = self.get_data() or []
            removed = 0
            for item in all_items:
                key = getattr(item, "key", "")
                if key.startswith("netflixtop10_"):
                    self.del_data(key)
                    removed += 1
            self._raw_tsv_cache.clear()
            logger.info("【网飞排行】已清理 %d 个缓存项，开始重新抓取", removed)
            try:
                self._auto_refresh(notify=False, scope=getattr(self, "_view_scope", "global") or "global")
                msg = f"已清理 {removed} 个缓存项，并重新抓取最新数据"
            except Exception as e:
                msg = f"已清理 {removed} 个缓存项，但重新抓取失败：{e}"
            return self._api_resp(True, msg, {"count": removed})
        except Exception as e:
            return self._api_resp(False, str(e))
