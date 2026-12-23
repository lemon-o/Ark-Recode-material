"""Fetch runtime assets straight from the official Ark Re:Code patch CDN.

`sync_assets.py` maps a hand-maintained local archive (`assets_full/`) onto the
runtime `assets/` tree.  This script removes that manual step for the asset
families the game itself publishes, by walking the same HTTP path the WebGL
client walks:

1.  ``PUT {GAME_ROUTER}`` with ``route=GameServerDBSettingHandler.QueryBulletinInfoResult``
    -- the client's unauthenticated bootstrap call.  It answers with
    ``Info.PathDomain`` (the patch host), ``Info.PatchPosFix`` and
    ``Info.NewCatalogName``.
2.  ``GET {PathDomain}{PatchPosFix}/WebGL/{NewCatalogName}.json`` -- the
    Addressables content catalog (tens of MB, cached on disk).
3.  Decode the catalog's ``m_KeyDataString`` / ``m_BucketDataString`` /
    ``m_EntryDataString`` blobs into an ``address -> AssetBundle URL`` map.
4.  ``GET`` the bundles that carry each wanted asset and pull the named texture
    out of them with UnityPy.  An asset's dependency set can span several
    bundles (a Sprite in one, its texture in a sibling ``*.spriteatlas``), so
    every bundle in the set is loaded into a single environment.

Because an Addressables address *is* the game's asset path, and that path is
built from the same IDs the game's data tables use, new content is picked up
automatically -- there is no mapping table to maintain.

This script only ever writes files it can genuinely produce.  It never deletes
anything, so the families that are *not* on the WebGL CDN (equipment, set,
stat and slot icons, and the server-side data tables) can keep coming from
`sync_assets.py` / the local archive in parallel.

Requires UnityPy (``python -m pip install UnityPy``).  It is a tools-only
dependency and is deliberately absent from ``requirements.txt``.

Usage:

    python tools/fetch_assets.py
    python tools/fetch_assets.py --only avatars --dry-run
    python tools/fetch_assets.py --path-domain https://patch-arkre-labs.ecchi.xxx/GamePatch
"""

from __future__ import annotations

import argparse
import ast
import base64
import concurrent.futures
import hashlib
import json
import re
import struct
import sys
import threading
import time
import uuid
from io import BytesIO
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TARGET = ROOT / "assets"
DEFAULT_CACHE = ROOT / "Asset Cache"

BOOTSTRAP_ROUTE = "GameServerDBSettingHandler.QueryBulletinInfoResult"
PATCH_DOMAIN_PLACEHOLDER = "PatchDomain"
WEBGL_SEGMENT = "/WebGL/"
CATALOG_FALLBACK_NAME = "catalog"

TEXTURE_TYPE = "UnityEngine.Texture2D"
SPRITE_TYPE = "UnityEngine.Sprite"
ASSET_BUNDLE_PROVIDER = "AssetBundleProvider"

# `sync_assets.py` reads avatars out of `<archive>/团员/头像/<ID>/Icon_Head_S_<ID>.png`
# and writes `avatars/<ID>.png`.  The game path below is the same asset.
#
# `AVATAR_ID_REMAP` in `sync_assets.py` translates an *asset* id into the *role*
# id the app looks up, so the catalog address keeps the asset id while the file
# name takes the role id.  `_avatar_family()` reads that table and gives it
# priority over a raw catalog entry sharing the same name.
AVATAR_PATTERN = re.compile(r"Assets/Game/Hero/(H\d+)/Img/Icon_Head_S_\1\.png")

# Only these two UI icons exist in the WebGL catalog; `sync_assets.py`'s
# `UI_MANUAL_FILES` and the remaining `UI_SOURCE_FILES` entries do not.
UI_ICONS = {
    "activity.png": "Lobby_SideStory",
    "store.png": "Lobby_Shop",
}

# ---------------------------------------------------------------- 图标白名单
#
# catalog 里 7000+ 张 PNG 大半是 CG / 立绘 / 羁绊图（`*_Sex_LoveTalk.png`、
# `Assets/Game/CG/A*/`、`CG_H*.png`），那些是 18+ 内容，绝不能进素材仓库。
# 这里用**白名单**而不是黑名单：只收文件名以 `Icon` 开头、且路径落在 Hero/Img
# 或 Icon/ 下的资产——CG 与羁绊图从来不叫这个名字，白名单天然碰不到它们。
#
#   heads   Icon_Head_{S,M,L,B}_<ID>   四种尺寸的头像框（S=已有 avatars 家族）
#   skills  Icon_Skill_<ID>_<nnn>      技能图标
#   icons   Assets/Game/Icon/{Function,Constellation}  功能/星座图标
#
# 两个捕获组：1=资产 ID（做 --ids 过滤与重映射），2=输出文件名（含 .png，
# 吃过一次亏：把 .png 放在组外，落盘的文件没有扩展名，glob("*.png") 一张都看不见）。
# 尺寸只收 L/M/S——B（最大号，~160KB/张）按用户要求排除，heads 体量砍掉约 1/4。
HERO_ICON_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "heads",
        re.compile(r"^Assets/Game/Hero/([A-Z]\d+)/Img/(Icon_Head_[LMS]_[A-Z]*\d[\w-]*?\.png)$"),
    ),
    (
        "skills",
        re.compile(r"^Assets/Game/Hero/([A-Z]\d+)/Img/(Icon_Skill_[A-Z]*\d[\w-]*?\.png)$"),
    ),
)
GAME_ICON_PATTERN = re.compile(
    r"^Assets/Game/Icon/(?:Function|Constellation)/([A-Za-z][\w]*)\.png$"
)
# 羁绊小图白名单：128x128 方块小图（对应游戏内羁绊卡/神器图标）
# 仅收录 Assets/Game/CG/<ID>/Img/ 下且文件名与该 ID 严格匹配的正方形小图：
#   * A\d+ 羁绊：Icon_Head_S_A###.png
#   * Carnival 羁绊：Icon_Carnival###_S.png
# 排除 18+ 原大图 CG (IMG_*)、长条横幅 (Icon_Head_M_*)、剧情封面 (*_LoveTalk) 以及 512x512 突破魂石 (SA*)。
BOND_PATTERN = re.compile(
    r"^Assets/Game/CG/([A-Za-z0-9_]+)/Img/(Icon_(?:Head_S_\1|\1_S)\.png)$"
)

# 图集家族：道具/装备/套装/赛季框/背景图鉴图标不是独立 .png，而是 *.spriteatlas 的子资源
# （catalog 里只有图集本身的地址，单个图标按 Sprite 名索引）。所以这一族按
# "整包下载、枚举 Sprite 导出"的方式解包，输出名 = Sprite 名（游戏自己的
# 图标键；与 Item.txt 的 Icon 列 `Icon/Item[<名字>]`、`UI/Image/UI_iconz[<名字>]`、
# `Icon/BG[<名字>]` 对应）。键=图集名，值=输出目录。
ATLAS_SOURCES: dict[str, str] = {
    "Item": "Assets/Game/Icon/Item.spriteatlas",
    "Equip": "Assets/Game/Icon/Equip.spriteatlas",
    "EquipSet": "Assets/Game/Icon/EquipSet.spriteatlas",
    # 赛季头像框（Frame031 的 Icon 列 = UI/Image/UI_iconz[Frame_031]）
    "UI_iconz": "Assets/Game/UI/Image/UI_iconz.spriteatlas",
    # 背景与图鉴道具小图标（Item.txt 的 Icon 列 = Icon/BG[Carnival###] 或 Icon/BG[*_Dialog]）
    "BG": "Assets/Game/Icon/BG.spriteatlas",
    # 活动商店与礼包商店图标
    "GiftShop": "Assets/Game/Icon/GiftShop.spriteatlas",
}
ATLAS_CATEGORIES = {
    "Item": "items",
    "Equip": "equip",
    "EquipSet": "equipset",
    "UI_iconz": "uiconz",
    "BG": "bg",
    "GiftShop": "items",
}
# Item.txt 的 Icon 列前缀 -> 输出目录（图集键 -> 分区）。
# `Icon/Item[X]` = 道具图集，`UI/Image/UI_iconz[X]` = 赛季框等 UI 图标，`Icon/BG[X]` = 背景图鉴。
ICON_COLUMN_SECTIONS: dict[str, str] = {
    "Icon/Item": "items",
    "Icon/Equip": "equip",
    "Icon/EquipSet": "equipset",
    "UI/Image/UI_iconz": "uiconz",
    "Icon/BG": "bg",
}
ICON_COLUMN_PATTERN = re.compile(r"^([A-Za-z_/]+)\[([^\]]+)\]$")

# 道具图标映射表：WebGL 自带的 StaticData/Item.txt 里 ID 列就是服务端 StaticID
# （实测与前端 959 个道具图标名 100% 对应），Icon 列给出图集键
# `Icon/Item[<Sprite名>]`。把它蒸馏成 {StaticID: 图标键} 的 JSON 一并发布，
# 客户端即可把"前端引用的道具图"对应到 CDN 上的 atlas 家族文件。
ITEM_TABLE_ADDRESS = "Assets/Game/StaticData/Item.txt"
# 卡池档位注册表真源：Commodity.txt 里 `Store == Summon` 的行就是全部卡池档位
# （2026-09-19 核准 163 行）。它一次性给出 ID / ActivityID / GuaranteedCount / LocalizationBanner，
# 比 Activity.txt 的 `Type==SummonPickUp`（只有 95 条、漏掉整族 MysticSummon/MultiSummon）全，
# 且 ID 列直接就是快照 `StoreRecordContainer` 的 StaticID。
COMMODITY_TABLE_ADDRESS = "Assets/Game/StaticData/Commodity.txt"
DROP_TABLE_ADDRESS = "Assets/Game/StaticData/Drop.txt"
LINE_DIALOG_TABLE_ADDRESS = "Assets/Game/StaticData/LineDialog.txt"
LINE_DRAMA_TABLE_ADDRESS = "Assets/Game/StaticData/LineDrama.txt"
SUMMON_STORE_ID = "Summon"
# 非卡池档位：测试用档（TestSummon1~9），不进产物。
SUMMON_EXCLUDED_PREFIXES = ("TestSummon",)
# LocalizationBanner 形如 "Banner/BN_Summon_006/BN_Summon_MultiSummonLimit"，
# 取末段即 CDN 上 banners/ 的文件名（不含扩展名）——CDN 图是从 prefab 抽贴图保留原名，
# 同一命名空间天然对齐，故精确查表 100% 命中，无需任何文件名猜测规则。
BANNER_PATH_NAME = re.compile(r"/([^/]+)$")

# ---------------------------------------------------------------- 卡池 banner
#
# 卡池 banner 是 `Assets/Game/Banner/BN_Summon_NNN/BN_Summon_H###_<LANG>.prefab`
# —— prefab 自己不是图，它引用同 bundle 里的 `Texture2D`/`Sprite`：
#
#   * 一个 prefab bundle 装的是**整个池**的 banner，不是单张。BN_Summon_001 的
#     bundle 里躺着 H001~H010 共 10 张贴图，BN_Summon_009 里有 H183~H196 +
#     H804/H806 共 16 张。所以按 prefab 逐条抓会重复下载同一个 bundle 十几次，
#     这里改成**按池**抓：每池取一个代表 prefab，解析出 bundle 集，整包枚举。
#   * 每张贴图带 10 个语言变体（CHS/CHT/DEU/ENG/FRA/JPN/KOR/SPA/THA/VIE），
#     名字形如 `BN_Summon_H804_CHS`，512x256。仓库只收简中：其余语言是同一张
#     底图的文字替换件，存下来只是体积；真要别的语言，改 BANNER_LANGUAGE 即可。
#   * 输出名去掉语言后缀 -> `BN_Summon_H804.png`。语言标记在文件名里其实是
#     冗余信息（整棵仓库只有一种语言），去掉了反而更好对应角色 ID `H804`。
BANNER_LANGUAGE = "CHS"
BANNER_POOL_PATTERN = re.compile(
    r"^Assets/Game/Banner/(BN_(?:Summon|Activity)_\d+)/(BN_(?:Summon|Activity|Logo)_[\w]+)_CHS\.prefab$"
)
# 贴图名尾部语言标记：只认 catalog 里真实出现过的写法（含 007 池约定俗成的
# FR/JAP 简写，以及 MultiSummonNormal 那张把 DEU 写成了 DE 的错拼）。
_BANNER_SUFFIX_PATTERN = re.compile(
    r"_(CHS|CHT|DEU|DE|ENG|FRA|FR|JPN|JAP|KOR|SPA|THA|VIE)$"
)


def _config_constants() -> dict[str, object]:
    """Read the game endpoints out of `backend/config.py` without importing it.

    Importing `backend.config` runs a settings migration against `settings.json`;
    a tools script has no business doing that.  Mirroring `sync_assets.py`'s
    `_set_icon_map()` approach keeps `config.py` the single source of truth.
    """
    wanted = {"GAME_ROUTER", "GAME_ORIGIN", "GAME_REFERER", "HTTP_TIMEOUT"}
    tree = ast.parse((ROOT / "backend" / "config.py").read_text(encoding="utf-8"))
    found: dict[str, object] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id in wanted:
                try:
                    found[target.id] = ast.literal_eval(node.value)
                except ValueError:
                    pass
    missing = wanted - found.keys()
    if missing:
        raise RuntimeError(
            "backend/config.py is missing a literal for: " + ", ".join(sorted(missing))
        )
    return found


def _avatar_id_remap() -> dict[str, str]:
    """Read `AVATAR_ID_REMAP` out of `tools/sync_assets.py` without importing it.

    `sync_assets.py` owns the mapping because it also has to rewrite the source
    file name (`Icon_Head_S_H801.png` lives in a folder that really holds H804).
    Both tools touching `assets/avatars/` must agree, so this reads the literal
    instead of keeping a second copy that can drift.

    A missing or non-literal table is not fatal -- it just means no remapping.
    """
    path = ROOT / "tools" / "sync_assets.py"
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == "AVATAR_ID_REMAP":
                try:
                    table = ast.literal_eval(node.value)
                except ValueError:
                    return {}
                if isinstance(table, dict):
                    return {
                        str(key): str(value)
                        for key, value in table.items()
                        if isinstance(key, str) and isinstance(value, str)
                    }
    return {}


def _read_key(buffer: bytes, offset: int) -> str | int:
    """Read one Addressables key.

    Types seen in the live catalog: 0 ascii, 1 utf-16, 2 packed uint32, and 4 --
    a composite of an int32 followed by a nested key (only two of those exist,
    both label-like, e.g. ``Sprite Assets/EmojiOne``).
    """
    kind = buffer[offset]
    offset += 1
    if kind == 0:
        length = struct.unpack_from("<i", buffer, offset)[0]
        return buffer[offset + 4: offset + 4 + length].decode("ascii", "replace")
    if kind == 1:
        length = struct.unpack_from("<i", buffer, offset)[0]
        return buffer[offset + 4: offset + 4 + length * 2].decode("utf-16-le", "replace")
    if kind == 2:
        return struct.unpack_from("<I", buffer, offset)[0]
    if kind == 4:
        return _read_key(buffer, offset + 4)
    raise RuntimeError(f"unknown Addressables key type {kind} at offset {offset - 1}")


def _read_keys(buffer: bytes, buckets: list[tuple[int, list[int]]]) -> list[str | int | None]:
    """Read every bucket's key, tolerating a key we cannot decode.

    Each key is read from its own offset rather than sequentially, so one bad
    key never shifts the rest.  Returning ``None`` for it keeps the list
    index-aligned with the bucket table, which matters because entry
    ``dependencyKey`` / ``primaryKey`` fields are bucket *indices*.
    """
    keys: list[str | int | None] = []
    for offset, _ in buckets:
        try:
            keys.append(_read_key(buffer, offset))
        except (IndexError, struct.error, RuntimeError):
            keys.append(None)
    return keys


class ContentCatalog:
    """Addressables content catalog (JSON format, built by Addressables 1.22).

    The three payload fields are opaque base64 blobs.  Field layout, verified
    against a live catalog:

    * ``m_KeyDataString``: keys addressed by *byte offset*; a leading int32 holds
      the key count, and the bucket table points into the rest.
    * ``m_BucketDataString``: ``int32 count`` then, per bucket,
      ``int32 keyOffset, int32 entryCount, int32 entryCount * entries``.
    * ``m_EntryDataString``: ``int32 count`` then, per entry, seven int32s:
      ``internalId, provider, dependencyKey, dependencyHash, dataIndex,
      primaryKey, resourceType``.  **``dependencyKey`` and ``primaryKey`` are
      bucket indices, not byte offsets** -- that is the part that is easy to get
      wrong, and getting it wrong yields plausible-looking but useless keys.
    """

    def __init__(self, payload: dict) -> None:
        self._ids: list[str] = payload["m_InternalIds"]
        self._providers: list[str] = payload["m_ProviderIds"]
        self._types: list[str] = [row["m_ClassName"] for row in payload["m_resourceTypes"]]
        key_data = base64.b64decode(payload["m_KeyDataString"])
        self._buckets = self._read_buckets(payload["m_BucketDataString"])
        self._keys = _read_keys(key_data, self._buckets)
        self._bucket_of: dict[str | int, int] = {}
        for index, key in enumerate(self._keys):
            if key is not None:
                self._bucket_of.setdefault(key, index)
        self._entries = self._read_entries(payload["m_EntryDataString"])

    @staticmethod
    def _read_buckets(raw: str) -> list[tuple[int, list[int]]]:
        buffer = base64.b64decode(raw)
        count = struct.unpack_from("<i", buffer, 0)[0]
        offset = 4
        buckets = []
        for _ in range(count):
            key_offset, entry_count = struct.unpack_from("<2i", buffer, offset)
            offset += 8
            entries = list(struct.unpack_from(f"<{entry_count}i", buffer, offset))
            offset += entry_count * 4
            buckets.append((key_offset, entries))
        return buckets

    @staticmethod
    def _read_entries(raw: str) -> list[tuple[int, ...]]:
        buffer = base64.b64decode(raw)
        count = struct.unpack_from("<i", buffer, 0)[0]
        if len(buffer) != 4 + count * 28:
            raise RuntimeError("unexpected Addressables entry table size")
        return [
            struct.unpack_from("<7i", buffer, 4 + index * 28) for index in range(count)
        ]

    def resource_type(self, index: int) -> str:
        slot = self._entries[index][6]
        return self._types[slot] if 0 <= slot < len(self._types) else ""

    def entries_for(self, address: str) -> list[int]:
        bucket = self._bucket_of.get(address)
        return list(self._buckets[bucket][1]) if bucket is not None else []

    def address(self, index: int) -> str:
        return self._ids[self._entries[index][0]]

    def _provider(self, index: int) -> str:
        slot = self._entries[index][1]
        return self._providers[slot] if 0 <= slot < len(self._providers) else ""

    def bundles_for(self, address: str) -> tuple[str, ...]:
        """Return every AssetBundle that carries ``address``.

        A dependency bucket may list more than one bundle: the owning bundle
        plus siblings it references.  Avatar icons hit exactly this case -- the
        small Sprite sits in one bundle while its texture lives in a separate
        ``*.spriteatlas`` bundle, so both have to be loaded together before the
        Sprite resolves to an image.
        """
        found: list[str] = []
        for index in self.entries_for(address):
            if not 0 <= self._entries[index][2] < len(self._keys):
                continue
            dependency = self._keys[self._entries[index][2]]
            bucket = self._bucket_of.get(dependency)
            if bucket is None:
                continue
            for candidate in self._buckets[bucket][1]:
                if ASSET_BUNDLE_PROVIDER not in self._provider(candidate):
                    continue
                internal_id = self._ids[self._entries[candidate][0]]
                if internal_id not in found:
                    found.append(internal_id)
        return tuple(found)

    def match(self, pattern: re.Pattern[str]) -> dict[str, str]:
        """Return ``{capture group ``1``: address}`` for every matching address."""
        found: dict[str, str] = {}
        for internal_id in self._ids:
            match = pattern.fullmatch(internal_id)
            if match:
                found.setdefault(match.group(1), internal_id)
        return found


def _bundle_url(base: str, internal_id: str) -> str:
    """Rewrite the catalog's ``PatchDomain`` placeholder onto the resolved host."""
    marker = f"://{PATCH_DOMAIN_PLACEHOLDER}"
    index = internal_id.find(marker)
    if index < 0:
        return internal_id
    return base.rstrip("/") + internal_id[index + len(marker):]


class PatchServer:
    """Resolves the patch host and serves catalog + bundles."""

    def __init__(self, client: httpx.Client, constants: dict, cache: Path, refresh: bool):
        self._client = client
        self._constants = constants
        self._cache = cache
        self._refresh = refresh
        self._bundle_dir = cache / "bundles"
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def _lock_for(self, key: str) -> threading.Lock:
        """One lock per URL: workers may race for the same bundle."""
        with self._locks_guard:
            return self._locks.setdefault(key, threading.Lock())

    def _get(self, url: str, attempts: int = 4) -> bytes:
        """GET with retries: the patch CDN sometimes drops a body mid-transfer."""
        last: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                response = self._client.get(url)
                response.raise_for_status()
                payload = response.content
                declared = response.headers.get("Content-Length")
                if declared and int(declared) != len(payload):
                    raise RuntimeError(
                        f"truncated body: {len(payload)} of {declared} bytes"
                    )
                return payload
            except (httpx.HTTPError, RuntimeError, ValueError) as exc:
                last = exc
                if attempt < attempts:
                    time.sleep(1.0 * attempt)
        raise RuntimeError(f"GET {url} failed after {attempts} attempts: {last}")

    def resolve_base(self) -> tuple[str, str]:
        """Return ``(base url, catalog name)`` from the client's bootstrap call."""
        body = json.dumps({"data": {}, "route": BOOTSTRAP_ROUTE}).encode("utf-8")
        response = self._client.request("PUT", str(self._constants["GAME_ROUTER"]), content=body)
        response.raise_for_status()
        info = (response.json() or {}).get("Info") or {}
        domain = str(info.get("PathDomain") or info.get("PathDomains") or "").rstrip("/")
        if not domain:
            raise RuntimeError("bootstrap response carried no PathDomain")
        base = domain + str(info.get("PatchPosFix") or "")
        catalog = str(info.get("NewCatalogName") or CATALOG_FALLBACK_NAME)
        return base, catalog

    def load_catalog(self, base: str, name: str) -> ContentCatalog:
        path = self._cache / f"{name}.json"
        if self._refresh or not path.is_file():
            url = f"{base.rstrip('/')}{WEBGL_SEGMENT}{name}.json"
            print(f"Downloading catalog {url}")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(self._get(url, attempts=3))
        try:
            return ContentCatalog(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError) as exc:
            raise RuntimeError(f"unusable catalog {path}: {exc}") from exc

    def fetch_bundle(self, base: str, internal_id: str) -> Path:
        url = _bundle_url(base, internal_id)
        path = self._bundle_dir / (hashlib.sha256(url.encode("utf-8")).hexdigest()[:24] + ".bundle")
        with self._lock_for(url):
            if not self._refresh and path.is_file():
                return path
            payload = self._get(url)
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(path.name + f".{uuid.uuid4().hex[:8]}.part")
            temporary.write_bytes(payload)
            temporary.replace(path)
            return path


def _import_unitypy():
    try:
        import UnityPy
    except ImportError as exc:  # pragma: no cover - dependency hint
        raise RuntimeError(
            "UnityPy is required to unpack AssetBundles; run: python -m pip install UnityPy"
        ) from exc
    return UnityPy


def _safe_data_image(data):
    """Safely get PIL image from UnityPy object, avoiding directory permission errors."""
    try:
        if hasattr(data, "m_StreamData") and data.m_StreamData is not None:
            if not data.m_StreamData.path and not getattr(data, "image_data", None):
                return None
        return data.image
    except Exception:
        return None


def extract_texture(bundles: list[Path], asset_name: str):
    """Return a PIL image for ``asset_name``, preferring the Texture2D variant.

    Every bundle of the asset's dependency set is loaded into one environment so
    that a Sprite can resolve a texture stored in a sibling bundle.
    """
    environment = _import_unitypy().load(*[str(path) for path in bundles])
    fallback = None
    case_insensitive_fallback = None
    single_candidate = None
    valid_candidates_count = 0

    target_name_lower = asset_name.lower()
    texture_type_name = TEXTURE_TYPE.rsplit(".", 1)[1]
    sprite_type_name = SPRITE_TYPE.rsplit(".", 1)[1]

    for obj in environment.objects:
        kind = obj.type.name
        if kind not in (texture_type_name, sprite_type_name):
            continue
        try:
            data = obj.read()
        except Exception:
            continue

        obj_name = getattr(data, "m_Name", "")
        if not obj_name:
            continue

        valid_candidates_count += 1
        if obj_name == asset_name:
            img = _safe_data_image(data)
            if img is not None:
                if kind == texture_type_name:
                    return img
                if fallback is None:
                    fallback = img
        elif obj_name.lower() == target_name_lower and case_insensitive_fallback is None:
            img = _safe_data_image(data)
            if img is not None:
                case_insensitive_fallback = img

        if single_candidate is None and valid_candidates_count == 1:
            single_candidate = data

    if fallback is not None:
        return fallback
    if case_insensitive_fallback is not None:
        return case_insensitive_fallback
    if valid_candidates_count == 1 and single_candidate is not None:
        return _safe_data_image(single_candidate)
    return None


class Family:
    """One output directory plus the addresses that feed it."""

    def __init__(self, category: str, addresses: dict[str, str], note: str = "") -> None:
        self.category = category
        self.addresses = addresses
        self.note = note


def _avatar_family(catalog: ContentCatalog, wanted: set[str] | None) -> Family:
    """Map every avatar address onto the file name the app looks up.

    `AVATAR_ID_REMAP` translates an *asset* id into a *role* id.
    同名 ID 优先，重映射仅作兜底：若 catalog 中已存在目标角色的原生素材路径，
    优先采用原生素材；仅当原生素材缺失时，才由重映射条目补充。
    """
    remap = _avatar_id_remap()
    discovered = catalog.match(AVATAR_PATTERN)

    addresses: dict[str, str] = {}
    applied: list[str] = []
    skipped: list[str] = []
    # 同名 ID 优先：`in remap` 为 False 的排前面；重映射条目靠后。
    for hero_id, address in sorted(discovered.items(), key=lambda kv: (kv[0] in remap, kv[0])):
        output_id = remap.get(hero_id, hero_id)
        if wanted is not None and not (hero_id in wanted or output_id in wanted):
            continue
        output_name = f"{output_id}.png"
        if output_name in addresses:
            skipped.append(f"{hero_id} -> {output_name}")
            continue
        addresses[output_name] = address
        if hero_id != output_id:
            applied.append(f"{hero_id} -> {output_name}")

    note = ""
    if applied:
        note = "remapped: " + ", ".join(applied)
    if skipped:
        note += ("" if not note else "; ") + "skipped, output already taken: " + ", ".join(skipped)
    return Family("avatars", addresses, note=note)


def _hero_icon_family(
    catalog: ContentCatalog,
    wanted: set[str] | None,
    category: str,
    pattern: re.Pattern[str],
) -> Family:
    """按白名单正则收集 ``Hero/*/Img`` 下的图标类资产（heads / skills）。

    结构与 :func:`_avatar_family` 同构，但优先级相反：**同名目录内容优先**，
    重映射只补同名目录没提供的输出名。历史上游戏把蜜娜的素材错放在 H801 目录，
    如今 catalog 里 H804 目录已装回自己名字的真图，而旧 H801 目录只剩占位盾
    技能图——重映射若仍优先，会把占位图反向赋给 H804。``--ids`` 过滤按**资产
    ID** 判（该 ID 目录下的所有图标，含皮肤 SH*，一并命中）。
    """
    remap = _avatar_id_remap()
    matches: list[tuple[str, str, str]] = []
    for address in catalog._ids:  # noqa: SLF001 — match() 只吐一个捕获组，这里要两个
        found = pattern.fullmatch(address)
        if found:
            matches.append((found.group(1), found.group(2), address))

    addresses: dict[str, str] = {}
    applied: list[str] = []
    skipped: list[str] = []
    # 同名目录优先：`in remap` 为 False 的排前面；重映射条目靠后，
    # 输出名已被同名目录占用时走下面的 skipped 分支让位。
    for asset_id, name, address in sorted(
        matches, key=lambda item: (item[0] in remap, item[0], item[1])
    ):
        if wanted is not None and not (
            asset_id in wanted or (asset_id in remap and remap[asset_id] in wanted)
        ):
            continue
        output_name = name
        if asset_id in remap:
            output_name = name.replace(asset_id, remap[asset_id], 1)
        if output_name in addresses:
            skipped.append(output_name)
            continue
        addresses[output_name] = address
        if output_name != name:
            applied.append(f"{asset_id} -> {output_name}")

    note = ""
    if applied:
        note = "remapped: " + ", ".join(applied)
    if skipped:
        note += ("" if not note else "; ") + "skipped, output already taken: " + ", ".join(skipped)
    return Family(category, addresses, note=note)


def _game_icon_family(catalog: ContentCatalog) -> Family:
    """收集 ``Assets/Game/Icon/{Function,Constellation}`` 的功能/星座图标。"""
    addresses = {}
    for address in catalog._ids:  # noqa: SLF001
        found = GAME_ICON_PATTERN.fullmatch(address)
        if found:
            addresses[found.group(1) + ".png"] = address
    return Family(
        "icons",
        addresses,
        note="whitelist: Function + Constellation only",
    )


_ITEM_TABLE_CACHE: str | None = None


def _load_item_table_text(
    catalog: ContentCatalog,
    server: PatchServer | None = None,
    base: str | None = None,
) -> str | None:
    """获取 StaticData/Item.txt 的文本内容（优先解包 bundle，解包后存入内存缓存）。"""
    global _ITEM_TABLE_CACHE
    if _ITEM_TABLE_CACHE is not None:
        return _ITEM_TABLE_CACHE

    if server is not None and base is not None:
        bundles = catalog.bundles_for(ITEM_TABLE_ADDRESS)
        if bundles:
            try:
                paths = [server.fetch_bundle(base, internal) for internal in bundles]
                env = _import_unitypy().load(*[str(p) for p in paths])
                for obj in env.objects:
                    if obj.type.name != "TextAsset":
                        continue
                    data = obj.read()
                    if getattr(data, "m_Name", "") == "Item":
                        raw = getattr(data, "m_Script", b"")
                        _ITEM_TABLE_CACHE = (
                            raw if isinstance(raw, str) else raw.decode("utf-8", "replace")
                        )
                        return _ITEM_TABLE_CACHE
            except Exception as exc:
                print(f"  Warning: failed to load Item bundle: {exc}", file=sys.stderr)

    local_cache = Path("Asset Cache/Item.txt")
    if local_cache.is_file():
        try:
            _ITEM_TABLE_CACHE = local_cache.read_text(encoding="utf-8")
            return _ITEM_TABLE_CACHE
        except Exception:
            pass

    return None


def _parse_artifact_items(item_text: str) -> dict[str, str]:
    """从 Item.txt 解析属于真正羁绊卡（ItemType == 'Artifact'）的条目，返回 {ID: icon_relative_path}。"""
    artifacts: dict[str, str] = {}
    lines = item_text.splitlines()
    if not lines:
        return artifacts
    header = lines[0].split("@")
    if "ID" not in header or "ItemType" not in header or "Icon" not in header:
        return artifacts
    id_at = header.index("ID")
    type_at = header.index("ItemType")
    icon_at = header.index("Icon")

    for line in lines[1:]:
        cols = line.split("@")
        if len(cols) > type_at and cols[type_at] == "Artifact":
            item_id = cols[id_at]
            if item_id == "A9999":  # 测试占位
                continue
            icon = cols[icon_at] if len(cols) > icon_at else ""
            if icon and icon.startswith("CG/"):
                artifacts[item_id] = icon
    return artifacts


def _parse_artifact_items_from_meta() -> dict[str, str]:
    """兜底降级：从已有的 data/item-meta.json 中读取羁绊映射。"""
    meta_path = Path("data/item-meta.json")
    artifacts: dict[str, str] = {}
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8")).get("items", {})
            for item_id, info in meta.items():
                if info.get("icon_section") == "bonds" and item_id != "A9999":
                    asset_name = info.get("asset_name", "")
                    if asset_name:
                        folder = item_id if not asset_name.startswith("Icon_Head_S_") else asset_name.replace("Icon_Head_S_", "")
                        artifacts[item_id] = f"CG/{folder}/Img/{asset_name}"
        except Exception:
            pass
    return artifacts


def _bond_family(
    catalog: ContentCatalog,
    server: PatchServer | None = None,
    base: str | None = None,
    wanted: set[str] | None = None,
) -> Family:
    """收集真实羁绊小图（128x128 正方形头像，对应游戏内真实可佩戴的羁绊卡/神器图标）。

    联动 StaticData/Item.txt 中 ItemType == 'Artifact' 的白名单，
    精确排除角色好感度/寝室调教剧情回忆封面小图（LoveTalk），
    仅收录游戏内真实存在的羁绊卡正方形小图（Icon_Head_S_A###.png 与 Icon_Carnival###_S.png）。

    为同时兼容 ID 索引与官方原始资产名，输出：
    1. <ID>.png（如 A0413.png, Carnival006.png）
    2. 官方资产原名（如 Icon_Head_S_A0413.png, Icon_Carnival006_S.png）
    两者内容 100% 一致。
    """
    discovered: dict[str, tuple[str, str]] = {}
    item_text = _load_item_table_text(catalog, server, base)
    real_artifacts = _parse_artifact_items(item_text) if item_text else {}
    if not real_artifacts:
        real_artifacts = _parse_artifact_items_from_meta()

    for bond_id, icon_path in sorted(real_artifacts.items()):
        address = f"Assets/Game/{icon_path}.png"
        if catalog.entries_for(address):
            official_name = icon_path.rsplit("/", 1)[-1] + ".png"
            discovered[bond_id] = (official_name, address)

    addresses: dict[str, str] = {}
    for bond_id, (official_name, address) in sorted(discovered.items()):
        if wanted is not None and not (bond_id in wanted or official_name in wanted):
            continue
        addresses[f"{bond_id}.png"] = address
        addresses[official_name] = address

    return Family(
        "bonds",
        addresses,
        note=f"{len(discovered)} genuine bonds (ID + official alias: {len(addresses)} files)",
    )


def _atlas_family(catalog: ContentCatalog) -> Family:
    """道具/装备/套装/赛季框图标：整包下载后按 Sprite 名逐个导出。"""
    addresses: dict[str, str] = {}
    missing: list[str] = []
    for name, address in ATLAS_SOURCES.items():
        if catalog.entries_for(address):
            addresses[f"{name}.spriteatlas"] = address
        else:
            missing.append(name)
    note = f"missing: {', '.join(missing)}" if missing else ""
    return Family("atlas", addresses, note=note)


def _banner_family(catalog: ContentCatalog) -> Family:
    """卡池 banner：每池取一个代表 prefab，整包枚举出该池的全部简中贴图。

    一个池的 banner 贴图全在它**自己那个** prefab bundle 里（跨池不共享），
    所以每池登记一条代表地址就够。代表地址取该池排序最靠前的 CHS prefab：
    Addressables 的 `bundles_for()` 会把这个 prefab 的依赖 bundle 集一并给出，
    其中包含真正装着贴图的那一个（001/003/005 池还带一个 duplicate group 兄弟）。
    """
    pools: dict[str, str] = {}
    for address in catalog._ids:  # noqa: SLF001 — 要按池归并，match() 只吐一个捕获组
        found = BANNER_POOL_PATTERN.fullmatch(address)
        if found:
            pool = found.group(1)
            if pool not in pools or address < pools[pool]:
                pools[pool] = address
    return Family(
        "banner",
        {f"{pool}.bannerbundle": address for pool, address in sorted(pools.items())},
        note=f"{len(pools)} pools, language {BANNER_LANGUAGE}",
    )


def extract_banner_textures(bundles: list[Path]) -> dict[str, bytes]:
    """从一个池的 bundle 里枚举出该池全部简中 banner 贴图。

    只认名字以 ``_<BANNER_LANGUAGE>`` 结尾的 `Texture2D`——Sprite 副本是同一张
    底图的切图视图（多一圈 505x256 的 padding），用 Texture2D 才能拿到完整
    512x256 原图。输出名去掉语言后缀。
    """
    environment = _import_unitypy().load(*[str(path) for path in bundles])
    exported: dict[str, bytes] = {}
    suffix = f"_{BANNER_LANGUAGE}"
    for obj in environment.objects:
        if obj.type.name != TEXTURE_TYPE.rsplit(".", 1)[1]:
            continue
        try:
            data = obj.read()
            name = getattr(data, "m_Name", "")
            if not name or not name.endswith(suffix):
                continue
            # 去掉语言后缀，顺带挡住"名字里恰好含 _CHS 但不在结尾"的误伤。
            base = _BANNER_SUFFIX_PATTERN.sub("", name)
            if base == name:
                continue
            image = _safe_data_image(data)
            if image is None:
                continue
            stream = BytesIO()
            image.save(stream, format="PNG")
            exported[f"{base}.png"] = stream.getvalue()
        except Exception:
            continue
    return exported


def _download_banner(
    catalog: ContentCatalog,
    server: PatchServer,
    base: str,
    jobs: list[tuple[str, str, str]],
    workers: int,
) -> dict[tuple[str, str], bytes | None]:
    """下载每个池的 bundle 并枚举其中的 banner 贴图（banner 家族专用）。

    结果键是 ``("banners", "<BN_Summon_H###>.png")``。某池失败时只记
    ``(目录, "<池名>.bannerbundle")`` = None，让 ``_write`` 计一次失败。
    """
    results: dict[tuple[str, str], bytes | None] = {}

    def run(item: tuple[str, str, str]):
        _category, output_name, address = item
        bundles = catalog.bundles_for(address)
        if not bundles:
            return output_name, None, "no bundle"
        try:
            paths = [server.fetch_bundle(base, internal) for internal in bundles]
        except (httpx.HTTPError, OSError, RuntimeError) as exc:
            return output_name, None, str(exc)
        try:
            return output_name, extract_banner_textures(paths), None
        except Exception as exc:  # UnityPy raises a wide range of errors
            return output_name, None, str(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for output_name, textures, error in pool.map(run, jobs):
            if error:
                print(f"  banner {output_name}: {error}", file=sys.stderr)
                results[("banners", output_name)] = None
                continue
            if not textures:
                print(f"  banner {output_name}: no {BANNER_LANGUAGE} textures", file=sys.stderr)
                results[("banners", output_name)] = None
                continue
            for banner_name, payload in textures.items():
                results[("banners", banner_name)] = payload
    return results


def extract_atlas_sprites(bundles: list[Path]) -> dict[str, bytes]:
    """枚举图集里的每个 Sprite，导出成 ``<Sprite名>.png``。"""
    environment = _import_unitypy().load(*[str(path) for path in bundles])
    exported: dict[str, bytes] = {}
    sprite_kind = SPRITE_TYPE.rsplit(".", 1)[1]
    for obj in environment.objects:
        if obj.type.name != sprite_kind:
            continue
        try:
            sprite = obj.read()
            name = getattr(sprite, "m_Name", "")
            if not name:
                continue
            img = _safe_data_image(sprite)
            if img is None:
                continue
            stream = BytesIO()
            img.save(stream, format="PNG")
            exported[f"{name}.png"] = stream.getvalue()
        except Exception:
            continue
    return exported


def _ui_family(catalog: ContentCatalog) -> Family:
    addresses = {}
    for output_name, asset_name in UI_ICONS.items():
        address = f"Assets/Game/Icon/Function/{asset_name}.png"
        if catalog.entries_for(address):
            addresses[output_name] = address
    return Family("ui", addresses, note="partial: only the icons the WebGL build ships")


def _read_target_id_list(raw: str | None) -> set[str] | None:
    if not raw:
        return None
    return {item.strip() for item in raw.split(",") if item.strip()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--target", type=Path, default=DEFAULT_TARGET, help="runtime asset output directory")
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE, help="catalog and bundle cache directory")
    parser.add_argument("--only", default="", help="comma-separated families (default: all)")
    parser.add_argument("--ids", default="", help="restrict avatars to these hero IDs, e.g. H193,H194")
    parser.add_argument("--path-domain", default="", help="skip the bootstrap call and use this patch base")
    parser.add_argument("--catalog-name", default="", help="override the catalog file name")
    parser.add_argument("--jobs", type=int, default=4, help="parallel bundle downloads (the game itself uses 5)")
    parser.add_argument("--proxy", default="", help="proxy URL; default follows HTTP(S)_PROXY")
    parser.add_argument("--refresh", action="store_true", help="ignore cached catalog and bundles")
    parser.add_argument("--dry-run", action="store_true", help="report what would change, download nothing")
    args = parser.parse_args()

    try:
        constants = _config_constants()
        transport = {"proxy": args.proxy} if args.proxy else {}
        headers = {
            "Content-Type": "application/octet-stream",
            "Origin": str(constants["GAME_ORIGIN"]),
            "Referer": str(constants["GAME_REFERER"]),
            "Accept": "*/*",
            "Accept-Encoding": "gzip",
        }
        with httpx.Client(
            timeout=float(constants["HTTP_TIMEOUT"]), headers=headers, verify=False, **transport
        ) as client:
            server = PatchServer(client, constants, args.cache, args.refresh)
            if args.path_domain:
                base, catalog_name = args.path_domain, args.catalog_name or CATALOG_FALLBACK_NAME
            else:
                base, catalog_name = server.resolve_base()
                if args.catalog_name:
                    catalog_name = args.catalog_name
            print(f"Patch base {base}  catalog {catalog_name}")

            catalog = server.load_catalog(base, catalog_name)
            print(f"Catalog holds {len(catalog._ids)} internal ids")  # noqa: SLF001

            families = {
                "avatars": lambda: _avatar_family(catalog, _read_target_id_list(args.ids)),
                "heads": lambda: _hero_icon_family(
                    catalog, _read_target_id_list(args.ids), "heads", HERO_ICON_PATTERNS[0][1]
                ),
                "skills": lambda: _hero_icon_family(
                    catalog, _read_target_id_list(args.ids), "skills", HERO_ICON_PATTERNS[1][1]
                ),
                "icons": lambda: _game_icon_family(catalog),
                "atlas": lambda: _atlas_family(catalog),
                "banner": lambda: _banner_family(catalog),
                "bonds": lambda: _bond_family(
                    catalog, server, base, _read_target_id_list(args.ids)
                ),
                "data": lambda: Family("data", {"Item.txt": ITEM_TABLE_ADDRESS},
                                       note="StaticData/Item.txt -> data/item-meta.json"),
                "ui": lambda: _ui_family(catalog),
            }
            selected = [name for name in args.only.split(",") if name] or list(families)
            unknown = [name for name in selected if name not in families]
            if unknown:
                raise RuntimeError("unknown family: " + ", ".join(unknown))

            jobs = []
            for name in selected:
                family = families[name]()
                if family.note:
                    print(f"  {family.category}: {family.note}")
                for output_name, address in sorted(family.addresses.items()):
                    jobs.append((family.category, output_name, address))
            print(f"Selected {len(jobs)} assets from {', '.join(selected)}")

            if not args.refresh:
                needed_jobs = []
                for cat, out_name, addr in jobs:
                    if cat not in ("atlas", "banner", "data"):
                        dest = args.target / cat / out_name
                        if dest.is_file() and dest.stat().st_size > 0:
                            continue
                    needed_jobs.append((cat, out_name, addr))
                skipped_count = len(jobs) - len(needed_jobs)
                if skipped_count:
                    print(f"  增量跳过: {skipped_count} 个常规素材本地已存在且非空，仅计划拉取 {len(needed_jobs)} 个素材")
                jobs = needed_jobs

            if args.dry_run:
                for category, output_name, address in jobs:
                    print(f"  would fetch {category}/{output_name} <- {address}")
                return 0

            # atlas 家族走独立的"整包枚举 Sprite"管线（_download_atlas），
            # banner 家族走"整包枚举 Texture2D"管线（_download_banner），
            # data 家族走独立的"TextAsset 蒸馏"管线（_download_data）——
            # 都不能进常规管线（那里按地址名找图片资产）。
            regular_jobs = [
                job for job in jobs if job[0] not in ("atlas", "banner", "data")
            ]
            atlas_jobs = [job for job in jobs if job[0] == "atlas"]
            banner_jobs = [job for job in jobs if job[0] == "banner"]
            data_jobs = [job for job in jobs if job[0] == "data"]
            results = _download(catalog, server, base, regular_jobs, args.jobs)
            if atlas_jobs:
                results.update(
                    _download_atlas(catalog, server, base, atlas_jobs, args.jobs)
                )
            if banner_jobs:
                results.update(
                    _download_banner(catalog, server, base, banner_jobs, args.jobs)
                )
            if data_jobs:
                results.update(
                    _download_data(catalog, server, base, data_jobs, args.jobs)
                )
                results.update(
                    _download_summon_banners(catalog, server, base, args.jobs)
                )
        return _write(args.target, results)
    except (RuntimeError, httpx.HTTPError, OSError) as exc:
        parser.error(str(exc))
    return 1


def _download(
    catalog: ContentCatalog,
    server: PatchServer,
    base: str,
    jobs: list[tuple[str, str, str]],
    workers: int,
) -> dict[tuple[str, str], bytes | None]:
    """Fetch and decode every job.

    Jobs are grouped by their full bundle set, so each distinct set is
    downloaded once and decoded once even when it carries many assets.
    """
    grouped: dict[tuple[str, ...], list[tuple[str, str, str]]] = {}
    orphans: list[tuple[str, str, str]] = []
    for job in jobs:
        bundles = catalog.bundles_for(job[2])
        if bundles:
            grouped.setdefault(bundles, []).append(job)
        else:
            orphans.append(job)

    for _, output_name, address in orphans:
        print(f"  no bundle for {output_name} ({address})", file=sys.stderr)

    results: dict[tuple[str, str], bytes | None] = {}
    errors: list[str] = []

    def run(item: tuple[tuple[str, ...], list[tuple[str, str, str]]]):
        internal_ids, batch = item
        try:
            paths = [server.fetch_bundle(base, internal_id) for internal_id in internal_ids]
        except (httpx.HTTPError, OSError, RuntimeError) as exc:
            return batch, None, str(exc)
        payload: dict[str, bytes | None] = {}
        for category, output_name, address in batch:
            asset_name = address.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            try:
                image = extract_texture(paths, asset_name)
            except Exception as exc:  # UnityPy raises a wide range of errors
                errors.append(f"{category}/{output_name}: {exc}")
                payload[output_name] = None
                continue
            if image is None:
                errors.append(f"{category}/{output_name}: {asset_name} missing from bundle")
                payload[output_name] = None
                continue
            stream = BytesIO()
            image.save(stream, format="PNG")
            payload[output_name] = stream.getvalue()
        return batch, payload, None

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for batch, payload, error in pool.map(run, grouped.items()):
            if error:
                for category, output_name, _ in batch:
                    results[(category, output_name)] = None
                errors.append(error)
                continue
            for category, output_name, _ in batch:
                results[(category, output_name)] = payload.get(output_name)

    for message in errors[:20]:
        print(f"  {message}", file=sys.stderr)
    if len(errors) > 20:
        print(f"  ... and {len(errors) - 20} more", file=sys.stderr)
    return results


def _download_atlas(
    catalog: ContentCatalog,
    server: PatchServer,
    base: str,
    jobs: list[tuple[str, str, str]],
    workers: int,
) -> dict[tuple[str, str], bytes | None]:
    """下载图集 bundle 并枚举其中的 Sprite（atlas 家族专用）。

    结果键是 ``(图集对应目录, "<Sprite名>.png")``，图集抓取失败时记
    ``(目录, "<Atlas名>.spriteatlas")`` = None，让 ``_write`` 计一次失败。
    """
    results: dict[tuple[str, str], bytes | None] = {}

    def run(item: tuple[str, str, str]):
        _category, output_name, address = item
        bundles = catalog.bundles_for(address)
        if not bundles:
            return output_name, None, "no bundle"
        try:
            paths = [server.fetch_bundle(base, internal) for internal in bundles]
        except (httpx.HTTPError, OSError, RuntimeError) as exc:
            return output_name, None, str(exc)
        try:
            return output_name, extract_atlas_sprites(paths), None
        except Exception as exc:  # UnityPy raises a wide range of errors
            return output_name, None, str(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for output_name, sprites, error in pool.map(run, jobs):
            category = ATLAS_CATEGORIES[output_name.rsplit(".", 1)[0]]
            if error:
                print(f"  atlas {output_name}: {error}", file=sys.stderr)
                results[(category, output_name)] = None
                continue
            if not sprites:
                print(f"  atlas {output_name}: no sprites", file=sys.stderr)
                results[(category, output_name)] = None
                continue
            for sprite_name, payload in sprites.items():
                if category == "equip":
                    # 应用侧装备图标约定不带下划线（E001_1 -> E0011.png）。
                    sprite_name = sprite_name.replace("_", "")
                results[(category, sprite_name)] = payload
    return results


def _download_data(
    catalog: ContentCatalog,
    server: PatchServer,
    base: str,
    jobs: list[tuple[str, str, str]],
    workers: int,
) -> dict[tuple[str, str], bytes | None]:
    """取 StaticData/Item.txt 并蒸馏成 {StaticID: 图标键} JSON（data 家族专用）。"""
    results: dict[tuple[str, str], bytes | None] = {}

    def run(item: tuple[str, str, str]):
        _category, output_name, address = item
        text = _load_item_table_text(catalog, server, base)
        if text is None:
            bundles = catalog.bundles_for(address)
            if not bundles:
                return output_name, None, "no bundle"
            try:
                paths = [server.fetch_bundle(base, internal) for internal in bundles]
            except (httpx.HTTPError, OSError, RuntimeError) as exc:
                return output_name, None, str(exc)
            try:
                environment = _import_unitypy().load(*[str(path) for path in paths])
                for obj in environment.objects:
                    if obj.type.name != "TextAsset":
                        continue
                    data = obj.read()
                    if getattr(data, "m_Name", "") == "Item":
                        raw = getattr(data, "m_Script", b"")
                        text = raw if isinstance(raw, str) else raw.decode("utf-8", "replace")
                        break
                if text is None:
                    return output_name, None, "TextAsset 'Item' missing from bundle"
            except Exception as exc:  # UnityPy raises a wide range of errors
                return output_name, None, str(exc)

        lines = text.splitlines()
        header = lines[0].split("@")
        id_at = header.index("ID")
        icon_at = header.index("Icon")
        name_at = header.index("Name")
        desc_at = header.index("Description")
        type_at = header.index("ItemType") if "ItemType" in header else -1
        mapping: dict[str, dict[str, str]] = {}
        for line in lines[1:]:
            columns = line.split("@")
            if len(columns) <= max(id_at, icon_at, name_at, desc_at):
                continue
            entry: dict[str, str] = {}
            found = ICON_COLUMN_PATTERN.fullmatch(columns[icon_at])
            if found:
                section = ICON_COLUMN_SECTIONS.get(found.group(1))
                if section:
                    # icon=图集里的 Sprite 名，section=它在哪个分区目录
                    entry["icon"] = found.group(2)
                    entry["icon_section"] = section
            elif (
                type_at != -1
                and type_at < len(columns)
                and columns[type_at] == "Artifact"
                and columns[icon_at].startswith("CG/")
                and columns[id_at] != "A9999"
            ):
                entry["icon"] = columns[id_at]
                entry["icon_section"] = "bonds"
                entry["asset_name"] = columns[icon_at].rsplit("/", 1)[-1]
            if columns[name_at]:
                entry["name"] = columns[name_at]
            if columns[desc_at]:
                entry["desc"] = columns[desc_at]
            if entry:
                mapping[columns[id_at]] = entry
        if not mapping:
            return output_name, None, "Item.txt parsed to an empty mapping"
        # 带 updated 时间戳：客户端两个源（jsDelivr 有缓存 / raw 实时）都能拉，
        # 按时间戳取最新的那份，避免吃到旧版映射（格式升级时尤其要紧）。
        from datetime import datetime, timedelta, timezone

        payload = json.dumps(
            {
                "updated": datetime.now(timezone(timedelta(hours=8)))
                .replace(microsecond=0)
                .isoformat(),
                "items": mapping,
            },
            ensure_ascii=False,
            sort_keys=True,
            indent=1,
        ).encode("utf-8")
        return output_name, payload, None

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for output_name, payload, error in pool.map(run, jobs):
            if error:
                print(f"  data {output_name}: {error}", file=sys.stderr)
                results[("data", output_name)] = None
                continue
            results[("data", "item-meta.json")] = payload
    return results


# 官方表里**没写** LocalizationBanner 的常驻池 —— 用仓库自备封面（用户自绘，512x256，
# 与官方横幅同规格）。键是卡池 StaticID，值是 banners/ 下的文件名（不含扩展名）。
# 只补官方没给图的这几个常驻池，**绝不覆盖**官方映射。
SUMMON_BANNER_FALLBACK: dict[str, str] = {
    "NormalSummon": "BN_Summon_NormalSummon",
    "GalaxySummon": "BN_Summon_GalaxySummon",
}


def _distill_summon_commodities(text: str) -> tuple[dict[str, str], dict[str, dict]] | None:
    """Commodity.txt -> (banners, pools)。

    banners: {StaticID: "BN_Summon_XXX"}（官方 LocalizationBanner 末段；官方没给图的
             常驻池按 SUMMON_BANNER_FALLBACK 补自备封面）
    pools:   {StaticID: {type, cap?, activityId?, banner?}} —— 卡池档位注册表，
             客户端用它判定"排期里的哪些 ActivityID 才是真卡池"。

    只收 `Store == Summon` 且不属于测试档的行。cap 直接取官方 `GuaranteedCount`
    （空字符串 = 该池本就无保底，不写 cap 键）。
    """
    lines = text.splitlines()
    if not lines:
        return None
    header = lines[0].split("@")
    try:
        id_at = header.index("ID")
        store_at = header.index("Store")
        activity_at = header.index("ActivityID")
        guaranteed_at = header.index("GuaranteedCount")
        banner_at = header.index("LocalizationBanner")
    except ValueError:
        return None

    limit = max(id_at, store_at, activity_at, guaranteed_at, banner_at)
    banners: dict[str, str] = {}
    pools: dict[str, dict] = {}
    for line in lines[1:]:
        cols = line.split("@")
        if len(cols) <= limit:
            continue
        if cols[store_at] != SUMMON_STORE_ID:
            continue
        sid = cols[id_at]
        if not sid or any(sid.startswith(p) for p in SUMMON_EXCLUDED_PREFIXES):
            continue
        banner_path = cols[banner_at]
        banner = None
        if banner_path:
            found = BANNER_PATH_NAME.search(banner_path)
            if found:
                banner = found.group(1)
        if not banner:
            # 官方没给横幅（常规/银河招募等常驻池）→ 落到仓库自备封面
            banner = SUMMON_BANNER_FALLBACK.get(sid)
        if banner:
            banners[sid] = banner
        entry: dict[str, object] = {"type": _summon_pool_type_name(sid)}
        activity_id = cols[activity_at]
        if activity_id and activity_id != sid:
            entry["activityId"] = activity_id
        guaranteed = cols[guaranteed_at]
        if guaranteed.isdigit():
            entry["cap"] = int(guaranteed)
        if banner:
            entry["banner"] = banner
        pools[sid] = entry
    if not pools:
        return None
    return banners, pools


# 卡池类型名按 ID 前缀（口径与 backend/tasks.py 的 SUMMON_POOL_FAMILIES 一致）。
# 顺序敏感：MultiSummonMystic 必须排在 MultiSummon 前，否则会被更短的前缀吃掉。
SUMMON_POOL_TYPES: tuple[tuple[str, str], ...] = (
    ("AcyivitySummon", "限定卡池"),
    ("ActivitySummonCombo", "限定组合卡池"),
    ("MysticSummon", "神秘招募卡池"),
    ("MultiSummonMystic", "神秘组合卡池"),
    ("MultiSummon", "限定组合卡池"),
    ("PUSummon", "精选组合卡池"),
    ("NormalSummon", "常规招募卡池"),
    ("GalaxySummon", "银河招募卡池"),
    ("FriendSummon", "友情招募卡池"),
    ("SummonNewbie", "新手招募卡池"),
)


def _summon_pool_type_name(sid: str) -> str:
    for head, name in SUMMON_POOL_TYPES:
        if sid.startswith(head):
            return name
    return "未分类"


def _distill_summon_candidates(
    item_text: str,
    drop_text: str,
    comm_text: str,
) -> dict[str, object] | None:
    """Item.txt + Drop.txt + Commodity.txt -> 自选卡池候选人与标签映射产物。

    返回结构：
      * pools: 自选/组合卡池候选人映射表（含 type, maxSelect, candidates 等）
      * tags: 团员标签与候选人名单映射表（如 MLStar5, MLStar5ERO, Limit1Star5 等）
    """
    if not item_text or not drop_text or not comm_text:
        return None

    # 1. 解析 Item.txt
    item_lines = item_text.splitlines()
    if not item_lines:
        return None
    i_head = item_lines[0].split("@")
    try:
        id_i = i_head.index("ID")
        tags_i = i_head.index("Tags")
    except ValueError:
        return None
    type_i = i_head.index("ItemType") if "ItemType" in i_head else -1
    group_i = i_head.index("Group") if "Group" in i_head else -1

    tag_to_heroes: dict[str, list[str]] = {}
    tag_to_artifacts: dict[str, list[str]] = {}
    for line in item_lines[1:]:
        cols = line.split("@")
        if len(cols) <= max(id_i, tags_i):
            continue
        iid = cols[id_i]
        raw_tags = cols[tags_i]
        if not raw_tags:
            continue
        tags = [t.strip() for t in raw_tags.split("~") if t.strip()]

        is_role = False
        if type_i != -1 and type_i < len(cols) and cols[type_i] == "Role":
            is_role = True
        elif group_i != -1 and group_i < len(cols) and cols[group_i] == "Hero":
            is_role = True
        elif iid.startswith(("H", "SH")):
            is_role = True

        is_artifact = False
        if type_i != -1 and type_i < len(cols) and cols[type_i] == "Artifact":
            is_artifact = True
        elif group_i != -1 and group_i < len(cols) and cols[group_i] == "Artifact":
            is_artifact = True
        elif iid.startswith("A") and len(iid) == 5 and iid[1:].isdigit():
            is_artifact = True

        if is_role:
            for t in tags:
                tag_to_heroes.setdefault(t, []).append(iid)
        elif is_artifact:
            for t in tags:
                tag_to_artifacts.setdefault(t, []).append(iid)

    for t in tag_to_heroes:
        tag_to_heroes[t] = sorted(set(tag_to_heroes[t]))
    for t in tag_to_artifacts:
        tag_to_artifacts[t] = sorted(set(tag_to_artifacts[t]))

    # 2. 解析 Drop.txt
    drop_lines = drop_text.splitlines()
    if not drop_lines:
        return None
    d_head = drop_lines[0].split("@")
    try:
        did_i = d_head.index("DropID")
        dtag_i = d_head.index("TagString")
    except ValueError:
        return None

    drop_to_tags: dict[str, set[str]] = {}
    for line in drop_lines[1:]:
        cols = line.split("@")
        if len(cols) <= max(did_i, dtag_i):
            continue
        did = cols[did_i]
        dtag = cols[dtag_i]
        if did and dtag:
            drop_to_tags.setdefault(did, set()).add(dtag)

    # 3. 解析 Commodity.txt
    comm_lines = comm_text.splitlines()
    if not comm_lines:
        return None
    c_head = comm_lines[0].split("@")
    try:
        cid_i = c_head.index("ID")
        cstore_i = c_head.index("Store")
    except ValueError:
        return None
    cdyn1_i = c_head.index("DynamicField1") if "DynamicField1" in c_head else -1
    cguar_i = c_head.index("GuaranteedRoleIDs") if "GuaranteedRoleIDs" in c_head else -1

    role_drop_pattern = re.compile(r'RoleDropID:"([^"]+)"')
    art_drop_pattern = re.compile(r'ArtifactDropID:"([^"]+)"')
    max_select_pattern = re.compile(r'MaxSelectCount:(\d+)')

    pools: dict[str, dict[str, object]] = {}
    for line in comm_lines[1:]:
        cols = line.split("@")
        if len(cols) <= max(cid_i, cstore_i):
            continue
        if cols[cstore_i] != SUMMON_STORE_ID:
            continue
        sid = cols[cid_i]
        if not sid or any(sid.startswith(p) for p in SUMMON_EXCLUDED_PREFIXES):
            continue
        dyn1 = cols[cdyn1_i] if cdyn1_i != -1 and cdyn1_i < len(cols) else ""
        guar = cols[cguar_i] if cguar_i != -1 and cguar_i < len(cols) else ""

        if "SummonInfo" in dyn1:
            role_match = role_drop_pattern.search(dyn1)
            art_match = art_drop_pattern.search(dyn1)
            max_match = max_select_pattern.search(dyn1)
            role_drop_id = role_match.group(1) if role_match else None
            art_drop_id = art_match.group(1) if art_match else None
            max_select = int(max_match.group(1)) if max_match else 1

            r_tags = sorted(drop_to_tags.get(role_drop_id, set()))
            candidates = []
            for t in r_tags:
                candidates.extend(tag_to_heroes.get(t, []))
            candidates = sorted(set(candidates))

            pool_entry: dict[str, object] = {
                "type": "select",
                "maxSelect": max_select,
                "roleDropId": role_drop_id,
                "tags": r_tags,
                "candidates": candidates,
            }
            if art_drop_id:
                a_tags = sorted(drop_to_tags.get(art_drop_id, set()))
                art_candidates = []
                for t in a_tags:
                    art_candidates.extend(tag_to_artifacts.get(t, []))
                pool_entry["artifactDropId"] = art_drop_id
                pool_entry["artifactTags"] = a_tags
                pool_entry["artifactCandidates"] = sorted(set(art_candidates))

            pools[sid] = pool_entry
        elif guar and "~" in guar:
            combo_candidates = [h.strip() for h in guar.split("~") if h.strip()]
            pools[sid] = {
                "type": "combo",
                "maxSelect": len(combo_candidates),
                "candidates": combo_candidates,
            }

    return {
        "pools": pools,
        "tags": {k: tag_to_heroes[k] for k in sorted(tag_to_heroes)},
    }


def _distill_line_dialog(text: str) -> bytes | None:
    """LineDialog.txt -> data/linedialog.json。

    保留字段：ID、DramaID、Type、NextDialogIDs、Energy
    过滤掉 ID 为空的行，使用紧凑 JSON。
    """
    if not text:
        return None
    lines = text.splitlines()
    if not lines:
        return None
    header = lines[0].split("@")
    cols = ["ID", "DramaID", "Type", "NextDialogIDs", "Energy"]
    rows: list[dict[str, str]] = []
    for line in lines[1:]:
        values = line.split("@")
        if len(values) == len(header) + 1 and not values[-1]:
            values.pop()
        row = dict(zip(header, values))
        cid = row.get("ID", "").strip()
        if not cid:
            continue
        rows.append({col: row.get(col, "") for col in cols})
    payload = {
        "schema": 1,
        "source": "sd_LineDialog.txt",
        "rows": rows,
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _distill_line_drama(text: str) -> bytes | None:
    """LineDrama.txt -> data/linedrama.json。

    保留字段：ID、RoleID、PreconditionID、ActivityIDs
    过滤掉 ID 为空的行，使用紧凑 JSON。
    """
    if not text:
        return None
    lines = text.splitlines()
    if not lines:
        return None
    header = lines[0].split("@")
    cols = ["ID", "RoleID", "PreconditionID", "ActivityIDs"]
    rows: list[dict[str, str]] = []
    for line in lines[1:]:
        values = line.split("@")
        if len(values) == len(header) + 1 and not values[-1]:
            values.pop()
        row = dict(zip(header, values))
        cid = row.get("ID", "").strip()
        if not cid:
            continue
        rows.append({col: row.get(col, "") for col in cols})
    payload = {
        "schema": 1,
        "source": "sd_LineDrama.txt",
        "rows": rows,
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _download_summon_banners(
    catalog: ContentCatalog,
    server: PatchServer,
    base: str,
    workers: int,
) -> dict[tuple[str, str], bytes | None]:
    """取 StaticData/Commodity.txt 等静态表，蒸馏成 data 产物：

      * data/summon-banners.json    —— {StaticID: banner 文件名}，供客户端出卡池横幅图
      * data/summon-pools.json      —— 卡池档位注册表，供客户端判定"排期里的真卡池"
      * data/summon-candidates.json —— 自选/组合卡池候选人与标签映射，供客户端免发版自动同步
      * data/linedialog.json        —— 爱情通讯对话表（LineDialog）
      * data/linedrama.json         —— 爱情通讯剧目表（LineDrama）

    与 _download_data 并列、互不干扰：同一 bundle 里解析 Commodity、Item、Drop、LineDialog、LineDrama。
    产物进入 data 分区，客户端走 material_sync 的 HTTP 直拉或 index.json 索引同步。
    """
    results: dict[tuple[str, str], bytes | None] = {}
    bundles = catalog.bundles_for(COMMODITY_TABLE_ADDRESS)
    if not bundles:
        print("  summon-banners: no bundle", file=sys.stderr)
        results[("data", "summon-banners.json")] = None
        results[("data", "summon-pools.json")] = None
        results[("data", "summon-candidates.json")] = None
        results[("data", "linedialog.json")] = None
        results[("data", "linedrama.json")] = None
        return results
    try:
        paths = [server.fetch_bundle(base, internal) for internal in bundles]
    except (httpx.HTTPError, OSError, RuntimeError) as exc:
        print(f"  summon-banners: {exc}", file=sys.stderr)
        results[("data", "summon-banners.json")] = None
        results[("data", "summon-pools.json")] = None
        results[("data", "summon-candidates.json")] = None
        results[("data", "linedialog.json")] = None
        results[("data", "linedrama.json")] = None
        return results

    texts: dict[str, str] = {}
    try:
        environment = _import_unitypy().load(*[str(path) for path in paths])
        for obj in environment.objects:
            if obj.type.name != "TextAsset":
                continue
            data = obj.read()
            name = getattr(data, "m_Name", "")
            if name in ("Commodity", "Item", "Drop", "LineDialog", "LineDrama"):
                raw = getattr(data, "m_Script", b"")
                texts[name] = raw if isinstance(raw, str) else raw.decode("utf-8", "replace")
    except Exception as exc:  # UnityPy raises a wide range of errors
        print(f"  summon-banners: {exc}", file=sys.stderr)
        results[("data", "summon-banners.json")] = None
        results[("data", "summon-pools.json")] = None
        results[("data", "summon-candidates.json")] = None
        results[("data", "linedialog.json")] = None
        results[("data", "linedrama.json")] = None
        return results

    if "Item" not in texts:
        item_raw = _load_item_table_text(catalog, server, base)
        if item_raw:
            texts["Item"] = item_raw

    if "Drop" not in texts:
        drop_bundles = catalog.bundles_for(DROP_TABLE_ADDRESS)
        if drop_bundles:
            try:
                d_paths = [server.fetch_bundle(base, internal) for internal in drop_bundles]
                d_env = _import_unitypy().load(*[str(p) for p in d_paths])
                for obj in d_env.objects:
                    if obj.type.name == "TextAsset":
                        d_data = obj.read()
                        if getattr(d_data, "m_Name", "") == "Drop":
                            d_raw = getattr(d_data, "m_Script", b"")
                            texts["Drop"] = (
                                d_raw if isinstance(d_raw, str) else d_raw.decode("utf-8", "replace")
                            )
                            break
            except Exception as exc:
                print(f"  summon-candidates: failed to load Drop bundle: {exc}", file=sys.stderr)

    if "LineDialog" not in texts:
        ld_bundles = catalog.bundles_for(LINE_DIALOG_TABLE_ADDRESS)
        if ld_bundles:
            try:
                ld_paths = [server.fetch_bundle(base, internal) for internal in ld_bundles]
                ld_env = _import_unitypy().load(*[str(p) for p in ld_paths])
                for obj in ld_env.objects:
                    if obj.type.name == "TextAsset":
                        ld_data = obj.read()
                        if getattr(ld_data, "m_Name", "") == "LineDialog":
                            ld_raw = getattr(ld_data, "m_Script", b"")
                            texts["LineDialog"] = (
                                ld_raw if isinstance(ld_raw, str) else ld_raw.decode("utf-8", "replace")
                            )
                            break
            except Exception as exc:
                print(f"  line-dialog: failed to load LineDialog bundle: {exc}", file=sys.stderr)

    if "LineDrama" not in texts:
        ldr_bundles = catalog.bundles_for(LINE_DRAMA_TABLE_ADDRESS)
        if ldr_bundles:
            try:
                ldr_paths = [server.fetch_bundle(base, internal) for internal in ldr_bundles]
                ldr_env = _import_unitypy().load(*[str(p) for p in ldr_paths])
                for obj in ldr_env.objects:
                    if obj.type.name == "TextAsset":
                        ldr_data = obj.read()
                        if getattr(ldr_data, "m_Name", "") == "LineDrama":
                            ldr_raw = getattr(ldr_data, "m_Script", b"")
                            texts["LineDrama"] = (
                                ldr_raw if isinstance(ldr_raw, str) else ldr_raw.decode("utf-8", "replace")
                            )
                            break
            except Exception as exc:
                print(f"  line-drama: failed to load LineDrama bundle: {exc}", file=sys.stderr)

    comm_text = texts.get("Commodity")
    distilled = _distill_summon_commodities(comm_text) if comm_text else None
    if not distilled:
        print("  summon-banners: Commodity.txt parsed to an empty mapping", file=sys.stderr)
        results[("data", "summon-banners.json")] = None
        results[("data", "summon-pools.json")] = None
        results[("data", "summon-candidates.json")] = None
        results[("data", "linedialog.json")] = None
        results[("data", "linedrama.json")] = None
        return results

    banners, pools = distilled
    from datetime import datetime, timedelta, timezone

    stamp = (
        datetime.now(timezone(timedelta(hours=8))).replace(microsecond=0).isoformat()
    )
    results[("data", "summon-banners.json")] = json.dumps(
        {"updated": stamp, "banners": banners},
        ensure_ascii=False,
        sort_keys=True,
        indent=1,
    ).encode("utf-8")
    results[("data", "summon-pools.json")] = json.dumps(
        {"updated": stamp, "pools": pools},
        ensure_ascii=False,
        sort_keys=True,
        indent=1,
    ).encode("utf-8")

    item_text = texts.get("Item", "")
    drop_text = texts.get("Drop", "")
    candidates_meta = (
        _distill_summon_candidates(item_text, drop_text, comm_text)
        if (item_text and drop_text and comm_text)
        else None
    )
    if candidates_meta:
        candidates_meta["updated"] = stamp
        results[("data", "summon-candidates.json")] = json.dumps(
            candidates_meta,
            ensure_ascii=False,
            sort_keys=True,
            indent=1,
        ).encode("utf-8")
    else:
        results[("data", "summon-candidates.json")] = None

    dialog_payload = _distill_line_dialog(texts.get("LineDialog", ""))
    results[("data", "linedialog.json")] = dialog_payload

    drama_payload = _distill_line_drama(texts.get("LineDrama", ""))
    results[("data", "linedrama.json")] = drama_payload

    return results


def _write(target: Path, results: dict[tuple[str, str], bytes | None]) -> int:
    """Write changed files only.  Never removes anything."""
    changed = 0
    unchanged = 0
    failed = 0
    per_category: dict[str, list[int]] = {}
    for (category, output_name), payload in sorted(results.items()):
        stats = per_category.setdefault(category, [0, 0, 0])
        if payload is None:
            failed += 1
            stats[2] += 1
            continue
        destination = target / category / output_name
        if destination.is_file() and destination.read_bytes() == payload:
            unchanged += 1
            stats[1] += 1
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload)
        changed += 1
        stats[0] += 1

    summary = ", ".join(
        f"{category}={sum(counts)} (changed {counts[0]}, unchanged {counts[1]}, failed {counts[2]})"
        for category, counts in sorted(per_category.items())
    )
    print("Fetched " + (summary or "nothing"))
    if failed:
        print(f"{failed} assets could not be fetched", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
