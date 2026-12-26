"""Shanghai spatial dimension registries and lazy `dim_grid` street cache (Owned by Role C)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.data_sources.ports import DataSourcePorts

SHANGHAI_DISTRICTS: tuple[str, ...] = (
    "浦东新区",
    "黄浦区",
    "徐汇区",
    "长宁区",
    "静安区",
    "普陀区",
    "虹口区",
    "杨浦区",
    "闵行区",
    "宝山区",
    "嘉定区",
    "金山区",
    "松江区",
    "青浦区",
    "奉贤区",
    "崇明区",
)

DISTRICT_ALIASES: dict[str, str] = {
    "浦东": "浦东新区",
    "浦东区": "浦东新区",
    "黄浦": "黄浦区",
    "徐汇": "徐汇区",
    "长宁": "长宁区",
    "静安": "静安区",
    "普陀": "普陀区",
    "虹口": "虹口区",
    "杨浦": "杨浦区",
    "闵行": "闵行区",
    "宝山": "宝山区",
    "嘉定": "嘉定区",
    "金山": "金山区",
    "松江": "松江区",
    "青浦": "青浦区",
    "奉贤": "奉贤区",
    "崇明": "崇明区",
    "崇明县": "崇明区",
}

# Exact 226 Shanghai streets extracted from `01-数据/dim/sh_grid_500m.csv`
STATIC_STREET_TO_DISTRICT: dict[str, str] = {
    "七宝镇": "闵行区",
    "万祥镇": "浦东新区",
    "万里街道": "普陀区",
    "三星镇": "崇明区",
    "三林镇": "浦东新区",
    "上钢新村街道": "浦东新区",
    "东平镇": "崇明区",
    "东明路街道": "浦东新区",
    "中兴镇": "崇明区",
    "中山街道": "松江区",
    "临汾路街道": "静安区",
    "九亭镇": "松江区",
    "九里亭街道": "松江区",
    "书院镇": "浦东新区",
    "五角场街道": "杨浦区",
    "五里桥街道": "黄浦区",
    "亭林镇": "金山区",
    "仙霞新村街道": "长宁区",
    "佘山镇": "松江区",
    "共和新路街道": "静安区",
    "凉城新村街道": "虹口区",
    "凌云路街道": "徐汇区",
    "北外滩街道": "虹口区",
    "北新泾街道": "长宁区",
    "北站街道": "静安区",
    "北蔡镇": "浦东新区",
    "半淞园路街道": "黄浦区",
    "华亭镇": "嘉定区",
    "华新镇": "青浦区",
    "华泾镇": "徐汇区",
    "华漕镇": "闵行区",
    "华阳路街道": "长宁区",
    "南京东路街道": "黄浦区",
    "南京西路街道": "静安区",
    "南桥镇": "奉贤区",
    "南汇新城镇": "浦东新区",
    "南码头路街道": "浦东新区",
    "南翔镇": "嘉定区",
    "友谊路街道": "宝山区",
    "古美街道": "闵行区",
    "叶榭镇": "松江区",
    "合庆镇": "浦东新区",
    "向化镇": "崇明区",
    "吕巷镇": "金山区",
    "吴泾镇": "闵行区",
    "吴淞街道": "宝山区",
    "周家桥街道": "长宁区",
    "周家渡街道": "浦东新区",
    "周浦镇": "浦东新区",
    "唐镇": "浦东新区",
    "嘉兴路街道": "虹口区",
    "嘉定镇街道": "嘉定区",
    "四团镇": "奉贤区",
    "四川北路街道": "虹口区",
    "四平路街道": "杨浦区",
    "城桥镇": "崇明区",
    "堡镇": "崇明区",
    "塘桥街道": "浦东新区",
    "夏阳街道": "青浦区",
    "外冈镇": "嘉定区",
    "外滩街道": "黄浦区",
    "大团镇": "浦东新区",
    "大场镇": "宝山区",
    "大宁路街道": "静安区",
    "大桥街道": "杨浦区",
    "天山路街道": "长宁区",
    "天平路街道": "徐汇区",
    "天目西路街道": "静安区",
    "奉城镇": "奉贤区",
    "奉浦街道": "奉贤区",
    "姚庄镇": "青浦区",
    "娄塘镇": "嘉定区",
    "安亭镇": "嘉定区",
    "定海路街道": "杨浦区",
    "宜川路街道": "普陀区",
    "宝山路街道": "静安区",
    "宣桥镇": "浦东新区",
    "寅阳镇": "崇明区",
    "小东门街道": "黄浦区",
    "小昆山镇": "松江区",
    "山阳镇": "金山区",
    "岳阳街道": "松江区",
    "川沙新镇": "浦东新区",
    "平凉路街道": "杨浦区",
    "广中路街道": "虹口区",
    "广富林街道": "松江区",
    "广陈镇": "金山区",
    "庄行镇": "奉贤区",
    "庙行镇": "宝山区",
    "庙镇": "崇明区",
    "康健新村街道": "徐汇区",
    "康桥镇": "浦东新区",
    "廊下镇": "金山区",
    "延吉新村街道": "杨浦区",
    "建设镇": "崇明区",
    "张堰镇": "金山区",
    "张庙街道": "宝山区",
    "张江镇": "浦东新区",
    "彭浦新村街道": "静安区",
    "彭浦镇": "静安区",
    "徐家汇街道": "徐汇区",
    "徐泾镇": "青浦区",
    "徐行镇": "嘉定区",
    "惠南镇": "浦东新区",
    "惠民街道": "金山区",
    "打浦桥街道": "黄浦区",
    "控江路街道": "杨浦区",
    "斜土路街道": "徐汇区",
    "新仓镇": "金山区",
    "新华路街道": "长宁区",
    "新场镇": "浦东新区",
    "新埭镇": "金山区",
    "新成路街道": "嘉定区",
    "新村乡": "崇明区",
    "新桥镇": "松江区",
    "新江湾城街道": "杨浦区",
    "新河镇": "崇明区",
    "新泾镇": "长宁区",
    "新浜镇": "松江区",
    "新海镇": "崇明区",
    "新虹街道": "闵行区",
    "方松街道": "松江区",
    "曲阳路街道": "虹口区",
    "曹家渡街道": "静安区",
    "曹杨新村街道": "普陀区",
    "曹路镇": "浦东新区",
    "月浦镇": "宝山区",
    "朱家角镇": "青浦区",
    "朱泾镇": "金山区",
    "杨行镇": "宝山区",
    "枫林路街道": "徐汇区",
    "枫泾镇": "金山区",
    "柘林镇": "奉贤区",
    "桃浦镇": "普陀区",
    "梅陇镇": "闵行区",
    "横沙乡": "崇明区",
    "欧阳路街道": "虹口区",
    "殷行街道": "杨浦区",
    "永丰街道": "松江区",
    "江宁路街道": "静安区",
    "江川路街道": "闵行区",
    "江桥镇": "嘉定区",
    "江浦路街道": "杨浦区",
    "江湾镇街道": "虹口区",
    "江苏路街道": "长宁区",
    "沪东新村街道": "浦东新区",
    "泖港镇": "松江区",
    "泗泾镇": "松江区",
    "泥城镇": "浦东新区",
    "洋泾街道": "浦东新区",
    "洞泾镇": "松江区",
    "浏河镇": "嘉定区",
    "浦兴路街道": "浦东新区",
    "浦江镇": "闵行区",
    "浦锦街道": "闵行区",
    "海永镇": "崇明区",
    "海湾镇": "奉贤区",
    "淞南镇": "宝山区",
    "淮海中路街道": "黄浦区",
    "港沿镇": "崇明区",
    "港西镇": "崇明区",
    "湖南路街道": "徐汇区",
    "漕河泾街道": "徐汇区",
    "漕泾镇": "金山区",
    "潍坊新村街道": "浦东新区",
    "瑞金二路街道": "黄浦区",
    "甘泉路街道": "普陀区",
    "田林街道": "徐汇区",
    "白鹤镇": "青浦区",
    "盈浦街道": "青浦区",
    "真如镇街道": "普陀区",
    "真新街道": "嘉定区",
    "石化街道": "金山区",
    "石泉路街道": "普陀区",
    "石湖荡镇": "松江区",
    "石门二路街道": "静安区",
    "祝桥镇": "浦东新区",
    "程家桥街道": "长宁区",
    "竖新镇": "崇明区",
    "练塘镇": "青浦区",
    "绿华镇": "崇明区",
    "罗店镇": "宝山区",
    "罗泾镇": "宝山区",
    "老港镇": "浦东新区",
    "老西门街道": "黄浦区",
    "航头镇": "浦东新区",
    "花木街道": "浦东新区",
    "花桥镇": "嘉定区",
    "芷江西路街道": "静安区",
    "莘庄镇": "闵行区",
    "菊园街道": "嘉定区",
    "虹桥街道": "长宁区",
    "虹桥镇": "闵行区",
    "虹梅路街道": "徐汇区",
    "西渡街道": "奉贤区",
    "豫园街道": "黄浦区",
    "赵巷镇": "青浦区",
    "车墩镇": "松江区",
    "重固镇": "青浦区",
    "金山卫镇": "金山区",
    "金杨新村街道": "浦东新区",
    "金桥镇": "浦东新区",
    "金汇镇": "奉贤区",
    "金泽镇": "青浦区",
    "金海街道": "奉贤区",
    "长兴镇": "崇明区",
    "长寿路街道": "普陀区",
    "长征镇": "普陀区",
    "长桥街道": "徐汇区",
    "长海路街道": "杨浦区",
    "长白新村街道": "杨浦区",
    "长风新村街道": "普陀区",
    "陆家嘴街道": "浦东新区",
    "陈家镇": "崇明区",
    "青村镇": "奉贤区",
    "静安寺街道": "静安区",
    "顾村镇": "宝山区",
    "颛桥镇": "闵行区",
    "香花桥街道": "青浦区",
    "马桥镇": "闵行区",
    "马陆镇": "嘉定区",
    "高东镇": "浦东新区",
    "高境镇": "宝山区",
    "高桥镇": "浦东新区",
    "高行镇": "浦东新区",
    "龙华街道": "徐汇区",
}

_STEM_STOPWORDS: frozenset[str] = frozenset(
    {
        "上海",
        "上海市",
        "充电",
        "充电桩",
        "网格",
        "负荷",
        "建设",
        "中心",
        "数据",
        "质量",
        "新村",
        "大桥",
        "中山",
        "万里",
        "三星",
    }
)


def normalize_district(name: str | None) -> str | None:
    """Normalize full or short Shanghai district name to canonical 16-district form."""
    if not name:
        return None
    cleaned = name.strip()
    if cleaned in SHANGHAI_DISTRICTS:
        return cleaned
    return DISTRICT_ALIASES.get(cleaned)


def extract_districts_in_order(text: str) -> list[str]:
    """Extract all canonical Shanghai districts mentioned in `text`, preserving order."""
    if not text:
        return []
    candidates: list[tuple[str, str]] = [(d, d) for d in SHANGHAI_DISTRICTS] + list(
        DISTRICT_ALIASES.items()
    )
    # Match longer tokens first so "浦东新区" wins over "浦东" at the same index
    candidates.sort(key=lambda item: len(item[0]), reverse=True)
    matches: list[tuple[int, int, str]] = []
    occupied: list[tuple[int, int]] = []

    for token, canonical in candidates:
        start = 0
        while True:
            idx = text.find(token, start)
            if idx < 0:
                break
            end = idx + len(token)
            if not any(not (end <= s or idx >= e) for s, e in occupied):
                matches.append((idx, end, canonical))
                occupied.append((idx, end))
            start = end

    matches.sort(key=lambda x: x[0])
    ordered: list[str] = []
    for _, _, canonical in matches:
        if canonical not in ordered:
            ordered.append(canonical)
    return ordered


def _street_stem(street: str) -> str:
    for suffix in ("街道", "镇", "乡"):
        if street.endswith(suffix):
            return street[: -len(suffix)]
    return street


class StreetCache:
    """Street-to-districts cache initialized from 226 static streets with lazy DB refresh."""

    def __init__(self, initial: dict[str, str] | None = None) -> None:
        base = initial if initial is not None else STATIC_STREET_TO_DISTRICT
        self._street_to_districts: dict[str, list[str]] = {
            street: [district] for street, district in base.items()
        }
        self._loaded_from_db: bool = False
        self._lock = asyncio.Lock()

    @property
    def loaded_from_db(self) -> bool:
        return self._loaded_from_db

    @property
    def street_count(self) -> int:
        return len(self._street_to_districts)

    def get_districts(self, street: str) -> list[str]:
        return list(self._street_to_districts.get(street, []))

    def load_pairs(self, pairs: Iterable[tuple[str, str]]) -> None:
        """Replace mapping from `(street, district)` pairs, preserving sorted unique districts."""
        updated: dict[str, list[str]] = {}
        for street, district in pairs:
            s = (street or "").strip()
            d = normalize_district(district) or (district or "").strip()
            if not s or not d:
                continue
            bucket = updated.setdefault(s, [])
            if d not in bucket:
                bucket.append(d)
        if updated:
            for d_list in updated.values():
                d_list.sort()
            self._street_to_districts = updated

    async def refresh(self, ports: DataSourcePorts | None) -> bool:
        """Lazily load `SELECT DISTINCT street, district FROM dim_grid` via `DataSourcePorts`."""
        if ports is None:
            return False
        async with self._lock:
            if self._loaded_from_db:
                return True
            try:
                result = await ports.select(
                    "mysql",
                    "SELECT DISTINCT street, district FROM dim_grid LIMIT 500",
                    (),
                    limit=500,
                )
            except Exception:
                return False
            rows = result.get("rows") or []
            pairs = [
                (str(r.get("street") or ""), str(r.get("district") or ""))
                for r in rows
                if r.get("street") and r.get("district")
            ]
            if not pairs:
                return False
            self.load_pairs(pairs)
            self._loaded_from_db = True
            return True

    def match_in_text(
        self,
        text: str,
        *,
        district_hint: str | None = None,
    ) -> tuple[str | None, list[str]]:
        """Find mentioned street and its candidate districts in `text`.

        Returns `(matched_street, candidate_districts)`.
        If a short ambiguous stem (e.g. `虹桥`) matches multiple streets without `district_hint`,
        returns `(None, matched_street_or_district_candidates)` or disambiguates when `district_hint` is given.
        """
        if not text:
            return None, []

        # 1. Exact match of full street names (longest-first)
        full_names = sorted(self._street_to_districts.keys(), key=len, reverse=True)
        for street in full_names:
            if street in text:
                return street, self.get_districts(street)

        # 2. Stem match: unambiguous stems of length >= 3, OR genuinely multi-street colliding stems (e.g. "虹桥")
        stem_to_streets: dict[str, list[str]] = {}
        for street in full_names:
            stem = _street_stem(street)
            if len(stem) >= 2 and stem not in _STEM_STOPWORDS and stem not in DISTRICT_ALIASES:
                stem_to_streets.setdefault(stem, []).append(street)

        for stem in sorted(stem_to_streets.keys(), key=len, reverse=True):
            if stem in text:
                streets = stem_to_streets[stem]
                if len(streets) == 1:
                    if len(stem) < 3:
                        continue
                    s = streets[0]
                    return s, self.get_districts(s)
                if district_hint:
                    filtered = [s for s in streets if district_hint in self.get_districts(s)]
                    if len(filtered) == 1:
                        return filtered[0], self.get_districts(filtered[0])
                candidates: list[str] = []
                for s in streets:
                    for d in self.get_districts(s):
                        if d not in candidates:
                            candidates.append(d)
                return None, candidates

        # 3. If district_hint is already known, allow unambiguous len >= 2 stems within that district
        if district_hint:
            district_stems: list[tuple[str, str]] = []
            for street, districts in self._street_to_districts.items():
                if district_hint not in districts:
                    continue
                stem = _street_stem(street)
                if len(stem) >= 2 and stem not in _STEM_STOPWORDS and stem not in DISTRICT_ALIASES:
                    district_stems.append((stem, street))
            district_stems.sort(key=lambda x: len(x[0]), reverse=True)
            for stem, street in district_stems:
                if stem in text:
                    return street, self.get_districts(street)

        return None, []


_DEFAULT_STREET_CACHE = StreetCache()


def get_default_street_cache() -> StreetCache:
    """Return process-wide `StreetCache` pre-seeded with the 226 Shanghai streets."""
    return _DEFAULT_STREET_CACHE


__all__ = [
    "DISTRICT_ALIASES",
    "SHANGHAI_DISTRICTS",
    "STATIC_STREET_TO_DISTRICT",
    "StreetCache",
    "extract_districts_in_order",
    "get_default_street_cache",
    "normalize_district",
]
