import atexit
import csv
import io
import json
import logging
import os
import queue
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.request
import uuid
import webbrowser
from collections import OrderedDict, deque
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse

import requests
from flask import Flask, Response, jsonify, render_template, request

IS_FROZEN = bool(getattr(sys, "frozen", False))
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
APP_DIR = Path(sys.executable).resolve().parent if IS_FROZEN else Path(__file__).resolve().parent
BUNDLED_DATA_DIR = RESOURCE_DIR / "bundled_data"


def _get_data_dir() -> Path:
    """Use OS app-data folders when packaged (.exe/.app) so user lists survive updates."""
    if not IS_FROZEN:
        return APP_DIR / "data"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "LocalBirdID"
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "LocalBirdID"
        return Path.home() / "AppData" / "Local" / "LocalBirdID"
    return Path.home() / ".local" / "share" / "LocalBirdID"


DATA_DIR = _get_data_dir()
CSV_DIR = DATA_DIR / "csv"
BROWSER_PROFILE_DIR = DATA_DIR / "browser_profile"

DATA_DIR.mkdir(parents=True, exist_ok=True)
CSV_DIR.mkdir(parents=True, exist_ok=True)

CONFIG_FILE = DATA_DIR / "config.json"
TAXONOMY_FILE = DATA_DIR / "taxonomy.json"
LISTS_FILE = DATA_DIR / "lists.json"
SEARCH_CACHE_FILE = DATA_DIR / "search_cache.json"
CSV_POOL_FILE = DATA_DIR / "csv_pool.json"
PORT_FILE = DATA_DIR / "port.txt"
LOG_FILE = DATA_DIR / "server.log"


def _setup_logging_and_streams() -> None:
    """Ensure windowless launches (.app / windowed .exe / pythonw) never crash on missing stdout/stderr."""
    try:
        log_fh = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_fh
        if sys.stderr is None:
            sys.stderr = log_fh
    except Exception:
        pass

    logging.basicConfig(
        filename=str(LOG_FILE),
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )


_setup_logging_and_streams()

CDN_BASE = "https://cdn.download.ams.birds.cornell.edu/api/v1/asset"
if sys.platform == "darwin":
    DESKTOP_UA = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
else:
    DESKTOP_UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

# Avoid port 5000 because macOS AirPlay Receiver listens on 5000 by default
DEFAULT_PORT = 5179
CACHE_TTL_SECONDS = 24 * 3600
MAX_ACTIVE_ROUNDS = 60
PRELOAD_TARGET = 2
MAX_CACHED_MEDIA_ITEM_BYTES = 8 * 1024 * 1024   # 8 MB cap per cached asset
MAX_CACHED_MEDIA_TOTAL_BYTES = 24 * 1024 * 1024 # 24 MB total RAM cap
MAX_CACHED_MEDIA_ITEMS = 12

app = Flask(__name__, template_folder=str(RESOURCE_DIR / "templates"))

ACTIVE_ROUNDS: dict[str, dict] = {}
TAXONOMY_CACHE: list[dict] = []
BY_CODE: dict[str, dict] = {}
BY_COM_NORM: dict[str, str] = {}
BY_SCI_NORM: dict[str, str] = {}
SEARCH_CACHE: dict[str, dict] = {}
CSV_POOL: list[dict] = []
ACTIVE_PORT: int = DEFAULT_PORT
DATA_REVISION: int = 0
CURRENT_SPECIES_CODE: str | None = None

_PW_QUEUE: queue.Queue = queue.Queue()
_PW_THREAD: threading.Thread | None = None
_PW_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_STATE_LOCK = threading.Lock()
_INSTALLING_BROWSER = False


class CloudflareBlockedError(RuntimeError):
    pass


class LoginRequiredError(RuntimeError):
    pass


class NoMatchingMediaError(RuntimeError):
    pass


class InvalidQuizRequestError(RuntimeError):
    pass


class ScrapeCancelledError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Bounded In-Memory Media Byte Cache (for instant spoiler-free playback)
# ---------------------------------------------------------------------------

class MediaByteCache:
    """Thread-safe LRU cache holding prefetched photo/audio bytes within strict memory bounds."""

    def __init__(self, max_items: int = MAX_CACHED_MEDIA_ITEMS, max_total_bytes: int = MAX_CACHED_MEDIA_TOTAL_BYTES):
        self._lock = threading.Lock()
        self._items: OrderedDict[tuple[str, str], tuple[bytes, str]] = OrderedDict()
        self._total_bytes = 0
        self._max_items = max_items
        self._max_total_bytes = max_total_bytes

    def get(self, asset_id: str, media_type: str) -> tuple[bytes, str] | None:
        key = (str(asset_id), media_type)
        with self._lock:
            val = self._items.get(key)
            if val is not None:
                self._items.move_to_end(key)
            return val

    def put(self, asset_id: str, media_type: str, data: bytes, content_type: str) -> None:
        if not data or len(data) > MAX_CACHED_MEDIA_ITEM_BYTES:
            return
        key = (str(asset_id), media_type)
        with self._lock:
            old = self._items.pop(key, None)
            if old is not None:
                self._total_bytes -= len(old[0])
            self._items[key] = (data, content_type)
            self._total_bytes += len(data)
            while len(self._items) > self._max_items or self._total_bytes > self._max_total_bytes:
                _, evicted = self._items.popitem(last=False)
                self._total_bytes -= len(evicted[0])

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._total_bytes = 0


MEDIA_CACHE = MediaByteCache()


def _fetch_cdn_asset_bytes(asset: dict) -> tuple[bytes, str] | None:
    """Download media bytes from Cornell CDN and store in MEDIA_CACHE when within size limit."""
    asset_id = str(asset["assetId"])
    mtype = asset.get("mediaType") or "photo"

    cached = MEDIA_CACHE.get(asset_id, mtype)
    if cached is not None:
        return cached

    if mtype == "audio":
        suffixes = ["audio", ""]
    elif mtype == "video":
        suffixes = ["video", ""]
    else:
        suffixes = ["1200", "large", "640", ""]

    req_headers = {"User-Agent": DESKTOP_UA}
    for suffix in suffixes:
        url = f"{CDN_BASE}/{asset_id}/{suffix}" if suffix else f"{CDN_BASE}/{asset_id}"
        try:
            with requests.get(url, headers=req_headers, timeout=25, stream=True) as upstream:
                if upstream.status_code != 200:
                    continue
                ctype = upstream.headers.get("Content-Type", "application/octet-stream")
                clen_hdr = upstream.headers.get("Content-Length")
                if clen_hdr and clen_hdr.isdigit() and int(clen_hdr) > MAX_CACHED_MEDIA_ITEM_BYTES:
                    # Valid asset, too large for RAM cache — let /api/media stream it directly
                    return b"", ctype

                buf = bytearray()
                too_large = False
                for chunk in upstream.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    buf.extend(chunk)
                    if len(buf) > MAX_CACHED_MEDIA_ITEM_BYTES:
                        too_large = True
                        break

                if too_large:
                    return b"", ctype
                if len(buf) > 200:
                    raw = bytes(buf)
                    MEDIA_CACHE.put(asset_id, mtype, raw, ctype)
                    return raw, ctype
        except requests.RequestException:
            continue
    return None


def _parse_http_range(range_header: str, total_len: int) -> tuple[int, int] | None:
    """Parse a single HTTP byte range header (RFC 9110) for cached audio/video seeking."""
    if not range_header or not range_header.lower().startswith("bytes="):
        return None
    spec = range_header[6:].split(",", 1)[0].strip()
    if "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    start_s, end_s = start_s.strip(), end_s.strip()
    try:
        if start_s == "":
            suffix_len = int(end_s)
            if suffix_len <= 0:
                return None
            start = max(0, total_len - suffix_len)
            end = total_len - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else total_len - 1
            if start < 0 or start >= total_len:
                return None
            end = min(end, total_len - 1)
            if end < start:
                return None
        return start, end
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Fuzzy Matching, Shorthands & Banding Codes
# ---------------------------------------------------------------------------

STOP_WORDS = {"and", "of", "the", "in", "on", "to"}

GENERIC_GROUP_WORDS = {
    "bird", "birds", "warbler", "sparrow", "hawk", "duck", "gull", "owl",
    "wren", "finch", "woodpecker", "heron", "egret", "thrush", "vireo",
    "flycatcher", "sandpiper", "plover", "tern", "swallow", "jay", "crow",
    "raven", "dove", "pigeon", "eagle", "falcon", "goose", "swan", "grebe",
    "loon", "cormorant", "pelican", "grosbeak", "bunting", "oriole", "tanager",
    "blackbird", "bluebird", "hummingbird", "kingfisher", "kinglet", "nuthatch",
    "chickadee", "titmouse", "shrike", "pipit", "lark", "crane",
    "rail", "cuckoo", "swift", "nightjar", "grouse", "quail", "pheasant",
    "albatross", "petrel", "shearwater", "skua", "jaeger", "auk", "auklet",
    "murre", "puffin", "guillemot", "ibis", "stork", "vulture", "kite",
    "harrier", "merganser", "teal", "scoter", "eider", "scaup", "wigeon",
    "yellowlegs", "dowitcher", "phalarope", "turnstone", "godwit", "curlew",
    "snipe", "woodcock", "oystercatcher", "stilt", "avocet", "lapwing",
    "parrot", "parakeet", "macaw", "trogon", "toucan", "antbird", "ovenbird",
    "manakin", "cotinga", "gnatcatcher", "waxwing", "starling", "thrasher",
    "chat", "towhee", "junco", "grackle", "cowbird", "meadowlark", "crossbill",
    "siskin", "redpoll", "longspur", "wagtail", "accentor", "dipper",
    "sunbird", "weaver", "munia", "bulbul", "babbler", "drongo", "fantail",
    "monarch", "honeyeater", "robin", "blue", "red", "black", "white", "yellow",
    "green", "brown", "gray", "grey", "northern", "southern", "eastern",
    "western", "american", "european", "common", "great", "greater", "lesser",
    "little", "small", "big", "spotted", "striped", "streaked", "barred",
}

WORD_SHORTHANDS: dict[str, set[str]] = {
    "n": {"northern"},
    "no": {"northern"},
    "north": {"northern"},
    "s": {"southern"},
    "so": {"southern"},
    "south": {"southern"},
    "e": {"eastern"},
    "ea": {"eastern"},
    "east": {"eastern"},
    "w": {"western"},
    "we": {"western"},
    "west": {"western"},
    "am": {"american"},
    "amer": {"american"},
    "eu": {"european"},
    "eur": {"european"},
    "euro": {"european"},
    "com": {"common"},
    "gr": {"great", "greater", "gray", "green"},
    "gt": {"great", "greater"},
    "grtr": {"greater"},
    "lsr": {"lesser"},
    "lt": {"little"},
    "blk": {"black"},
    "bk": {"black"},
    "bl": {"blue", "black"},
    "wh": {"white"},
    "wht": {"white"},
    "yel": {"yellow", "yellowlegs", "yellowthroat"},
    "ylw": {"yellow"},
    "brn": {"brown"},
    "br": {"brown", "broad"},
    "gry": {"gray"},
    "grey": {"gray"},
    "grn": {"green"},
    "gld": {"golden"},
    "gldn": {"golden"},
    "rd": {"red"},
    "org": {"orange"},
    "prp": {"purple"},
    "ch": {"chestnut"},
    "mt": {"mountain"},
    "mtn": {"mountain"},
    "pac": {"pacific"},
    "atl": {"atlantic"},
    "wp": {"woodpecker"},
    "wpkr": {"woodpecker"},
    "wdpkr": {"woodpecker"},
    "woody": {"woodpecker"},
    "warb": {"warbler"},
    "wblr": {"warbler"},
    "spar": {"sparrow"},
    "spw": {"sparrow"},
    "hummer": {"hummingbird"},
    "humm": {"hummingbird"},
    "hb": {"hummingbird"},
    "flyc": {"flycatcher"},
    "fc": {"flycatcher"},
    "chick": {"chickadee"},
    "ckd": {"chickadee"},
    "nut": {"nuthatch"},
    "nh": {"nuthatch", "nighthawk"},
    "kf": {"kingfisher"},
    "hwk": {"hawk"},
    "falc": {"falcon"},
    "swall": {"swallow"},
    "sw": {"swallow"},
    "sandp": {"sandpiper"},
    "sp": {"sandpiper", "sparrow"},
    "plov": {"plover"},
    "corm": {"cormorant"},
    "pel": {"pelican"},
    "gros": {"grosbeak"},
    "gb": {"grosbeak"},
    "bunt": {"bunting"},
    "tan": {"tanager"},
    "thr": {"thrush", "thrasher"},
    "vir": {"vireo"},
    "star": {"starling"},
    "card": {"cardinal"},
    "tit": {"titmouse"},
    "mocker": {"mockingbird"},
    "mock": {"mockingbird"},
    "gf": {"goldfinch"},
    "bb": {"blackbird", "bluebird"},
    "fch": {"finch"},
    "junc": {"junco"},
    "merg": {"merganser"},
    "shov": {"shoveler"},
    "gnat": {"gnatcatcher"},
    "wax": {"waxwing"},
    "kglt": {"kinglet"},
    "grack": {"grackle"},
    "cowb": {"cowbird"},
    "mlark": {"meadowlark"},
    "pheas": {"pheasant"},
    "nhawk": {"nighthawk"},
    "oyst": {"oystercatcher"},
    "dow": {"dowitcher"},
    "phalar": {"phalarope"},
    "cuck": {"cuckoo"},
    "crpr": {"creeper"},
}

SPECIES_ALIASES: dict[str, set[str]] = {
    "amerob": {"amro", "robin"},
    "norcar": {"noca", "cardinal"},
    "blujay": {"blja"},
    "bkcchi": {"bcch"},
    "carchi": {"cach"},
    "dowwoo": {"dowo", "downy"},
    "haiwoo": {"hawo", "hairy"},
    "pilwoo": {"piwo", "pileated"},
    "rebwoo": {"rbwo"},
    "rehwoo": {"rhwo"},
    "tuftit": {"tuti", "titmouse"},
    "whbnut": {"wbnu"},
    "rebnut": {"rbnu"},
    "carwre": {"carw"},
    "houwre": {"howr"},
    "winwre3": {"wiwr"},
    "marwre": {"mawr"},
    "norfli": {"nofl", "flicker", "yellowshafted flicker", "redshafted flicker"},
    "normoc": {"nomo", "mockingbird", "mocker"},
    "grycat": {"grca", "catbird"},
    "brnthr": {"brth"},
    "easblu": {"eabl"},
    "eursta": {"eust", "starling"},
    "cedwax": {"cedw", "waxwing"},
    "amegfi": {"amgo", "goldfinch"},
    "houfin": {"hofi"},
    "purfin": {"pufi"},
    "houspa": {"hosp"},
    "sonspa": {"sosp"},
    "whtspa": {"wtsp"},
    "whcspa": {"wcsp"},
    "chispa": {"chsp"},
    "swaspa": {"swsp"},
    "daejun": {"deju", "junco", "slate colored junco"},
    "eastow": {"eato", "towhee"},
    "rewbla": {"rwbl"},
    "comgra": {"cogr", "grackle"},
    "bnhcow": {"bhco", "cowbird"},
    "balori": {"baor"},
    "orcori": {"oror"},
    "scatan": {"scta"},
    "robgro": {"rbgr"},
    "indbun": {"inbu"},
    "moudov": {"modo"},
    "rocpig": {"ropi", "pigeon", "rock dove"},
    "rethaw": {"rtha", "redtail", "redtail hawk"},
    "reshaw": {"rsha"},
    "brwhaw": {"bwha"},
    "coohaw": {"coha", "coopers", "coop"},
    "shshaw": {"ssha", "sharpie"},
    "baleag": {"baea"},
    "osprey": {"ospr"},
    "amekes": {"amke", "kestrel"},
    "perfal": {"pefa", "peregrine"},
    "merlin": {"merl"},
    "norhar2": {"noha", "harrier", "marsh hawk"},
    "turvul": {"tuvu", "tv"},
    "blkvul": {"blvu", "bv"},
    "grbher3": {"gbhe"},
    "greegr": {"greg"},
    "snoegr": {"sneg"},
    "grnher": {"grhe"},
    "bcnher": {"bcnh"},
    "ycnher": {"ycnh"},
    "cangoo": {"cang"},
    "cacgoo1": {"cago"},
    "mallar3": {"mall"},
    "ambduc": {"abdu"},
    "wooduc": {"wodu"},
    "buffle": {"buff"},
    "hoomer": {"home"},
    "commer": {"come"},
    "rebmer": {"rbme"},
    "comloo": {"colo"},
    "doccor": {"dcco"},
    "killde": {"kill"},
    "ribgul": {"rbgu"},
    "hergul": {"herg"},
    "gbbgul": {"gbbg"},
    "laugul": {"lagu"},
    "grhowl": {"ghow"},
    "brdowl": {"bado"},
    "brnowl": {"bnow", "baow"},
    "easowl1": {"easo"},
    "snoowl1": {"snow"},
    "rthhum": {"rthu"},
    "belkin1": {"beki", "kingfisher"},
    "brncre": {"brcr", "creeper"},
    "buggna": {"bggn"},
    "gockin": {"gcki"},
    "ruckin": {"rcki"},
    "easpho": {"eaph", "phoebe"},
    "eawpew": {"eawp", "pewee"},
    "easkin": {"eaki"},
    "grcfly": {"gcfl"},
    "reevir1": {"revi"},
    "warvir": {"wavi"},
    "buhvir": {"bhvi"},
    "amecro": {"amcr"},
    "fiscro": {"ficr"},
    "comrav": {"cora"},
    "treswa": {"tres"},
    "barswa": {"bars"},
    "cliswa": {"clsw"},
    "banswa": {"bans"},
    "purmar": {"puma"},
    "woothr": {"woth"},
    "herthr": {"heth"},
    "swathr": {"swth"},
    "veery": {"veer"},
    "yerwar": {"yrwa", "myrtle", "myrtle warbler", "audubons warbler", "butterbutt"},
    "btbwar": {"btbw"},
    "btnwar": {"btnw"},
    "bkbwar": {"blbw", "blackburnian"},
    "bawwoo": {"baww"},
    "bawwar": {"baww"},
    "magwar": {"mawa", "magnolia"},
    "yelwar": {"yewa"},
    "chswar": {"cswa"},
    "bkpwar": {"blpw"},
    "palwar": {"pawa"},
    "pinwar": {"piwa"},
    "prawar": {"praw"},
    "norpar": {"nopa", "parula"},
    "amered": {"amre", "redstart"},
    "comyel": {"coye", "yellowthroat"},
    "ovenbi1": {"oven"},
    "prowar": {"prow", "prothonotary"},
    "naswar": {"nawa"},
    "tenwar": {"tewa"},
    "orcwar": {"ocwa"},
    "camwar": {"cmwa"},
    "cerwar": {"cerw"},
    "hoowar": {"howa"},
    "wlswar": {"wiwa"},
    "canwar": {"cawa"},
    "gowwar": {"gwwa"},
    "buwwar": {"bwwa"},
    "boboli": {"bobo"},
    "easmea": {"eame"},
    "wesmea": {"weme"},
    "pinsis": {"pisi", "siskin"},
    "redcro": {"recr"},
}


def normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.replace("&", " and ")
    text = text.lower().replace("-", " ").replace("'", "").replace("\u2019", "")
    return re.sub(r"[^a-z0-9\s]", " ", text).strip()


def _collapse_spaces(text: str) -> str:
    return re.sub(r"\s+", " ", normalize_text(text))


def _strip_possessive_s(word: str) -> str:
    if len(word) > 4 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def _damerau_levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if la == 0:
        return lb
    if lb == 0:
        return la
    d = [[0] * (lb + 1) for _ in range(la + 1)]
    for i in range(la + 1):
        d[i][0] = i
    for j in range(lb + 1):
        d[0][j] = j
    for i in range(1, la + 1):
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(
                d[i - 1][j] + 1,
                d[i][j - 1] + 1,
                d[i - 1][j - 1] + cost,
            )
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[la][lb]


def _max_word_edits(word_len: int) -> int:
    if word_len <= 3:
        return 0
    if word_len <= 6:
        return 1
    return 2


def _word_matches(guess_w: str, target_w: str) -> bool:
    if not guess_w or not target_w:
        return False
    if guess_w == target_w:
        return True
    if _strip_possessive_s(guess_w) == _strip_possessive_s(target_w):
        return True
    expanded = WORD_SHORTHANDS.get(guess_w)
    if expanded and target_w in expanded:
        return True
    if len(guess_w) >= 3 and target_w.startswith(guess_w):
        return True

    dist = _damerau_levenshtein(guess_w, target_w)
    if dist <= _max_word_edits(max(len(guess_w), len(target_w))):
        if max(len(guess_w), len(target_w)) <= 4 and guess_w[0] != target_w[0]:
            return False
        if max(len(guess_w), len(target_w)) == 5:
            same_start = guess_w[0] == target_w[0]
            swapped_start = len(guess_w) >= 2 and len(target_w) >= 2 and guess_w[:2] == target_w[1] + target_w[0]
            if not (same_start or swapped_start):
                return False
        return True
    return False


def _generate_alpha_codes(com_name: str) -> set[str]:
    raw_words = [w for w in _collapse_spaces(com_name).split() if w]
    words_no_stop = [w for w in raw_words if w not in STOP_WORDS]
    codes: set[str] = set()

    for words in (raw_words, words_no_stop):
        if not words:
            continue
        if len(words) == 1:
            if len(words[0]) >= 4:
                codes.add(words[0][:4])
        elif len(words) == 2:
            if len(words[0]) >= 2 and len(words[1]) >= 2:
                codes.add(words[0][:2] + words[1][:2])
        elif len(words) == 3:
            if len(words[2]) >= 2:
                codes.add(words[0][0] + words[1][0] + words[2][:2])
        elif len(words) >= 4:
            codes.add(words[0][0] + words[1][0] + words[2][0] + words[-1][0])
            if len(words[-1]) >= 2:
                codes.add(words[0][0] + words[1][0] + words[-1][:2])
    return codes


def _tokens_match_sequence(g_tokens: list[str], t_tokens: list[str]) -> bool:
    if not g_tokens or not t_tokens:
        return False
    if len(g_tokens) == len(t_tokens):
        return all(_word_matches(g, t) for g, t in zip(g_tokens, t_tokens))

    if len(g_tokens) < len(t_tokens):
        k = len(t_tokens) - len(g_tokens) + 1
        if k >= 2:
            initials = "".join(t[0] for t in t_tokens[:k])
            if g_tokens[0] == initials:
                if all(_word_matches(g, t) for g, t in zip(g_tokens[1:], t_tokens[k:])):
                    return True

    g_joined = "".join(_strip_possessive_s(w) for w in g_tokens)
    t_joined = "".join(_strip_possessive_s(w) for w in t_tokens)
    if g_joined == t_joined:
        return True
    if len(g_joined) >= 6 and abs(len(g_joined) - len(t_joined)) <= 2:
        dist = _damerau_levenshtein(g_joined, t_joined)
        if dist <= (1 if len(t_joined) < 10 else 2):
            if g_tokens[0][0] == t_tokens[0][0] or (
                len(g_tokens[0]) >= 2 and len(t_tokens[0]) >= 2 and g_tokens[0][:2] == t_tokens[0][1] + t_tokens[0][0]
            ):
                return True
    return False


def evaluate_guess(
    raw_guess: str,
    target_sp: dict,
    active_list_codes: list[str] | None = None,
) -> tuple[bool, str]:
    guess = _collapse_spaces(raw_guess)
    if not guess:
        return False, ""

    code_low = target_sp["speciesCode"].lower()
    com_norm = _collapse_spaces(target_sp["comName"])
    sci_norm = _collapse_spaces(target_sp["sciName"])

    if guess in (com_norm, sci_norm, code_low):
        return True, "exact"

    other_code = BY_COM_NORM.get(guess) or BY_SCI_NORM.get(guess)
    if other_code and other_code != code_low:
        return False, ""
    if guess in BY_CODE and guess != code_low:
        return False, ""

    aliases = set(SPECIES_ALIASES.get(code_low, set()))
    alpha_codes = _generate_alpha_codes(target_sp["comName"])
    if guess in aliases:
        return True, "shorthand"

    if guess in alpha_codes:
        active_set = {c.lower() for c in (active_list_codes or []) if c.lower() != code_low}
        conflict = any(guess in SPECIES_ALIASES.get(c, set()) for c in active_set)
        if not conflict:
            return True, "alpha code"

    g_tokens = [w for w in guess.split() if w not in STOP_WORDS]
    com_tokens = [w for w in com_norm.split() if w not in STOP_WORDS]
    sci_tokens = [w for w in sci_norm.split() if w not in STOP_WORDS]

    if _tokens_match_sequence(g_tokens, com_tokens):
        return True, "typo/shorthand"

    if _tokens_match_sequence(g_tokens, sci_tokens):
        return True, "scientific typo/shorthand"

    if len(g_tokens) == 1 and len(g_tokens[0]) >= 5 and g_tokens[0] not in GENERIC_GROUP_WORDS:
        gw = g_tokens[0]
        if len(com_tokens) >= 2:
            distinctive_target_words = [w for w in com_tokens[:-1] if w not in GENERIC_GROUP_WORDS]
            if any(_word_matches(gw, tw) for tw in distinctive_target_words):
                active_set = [c.lower() for c in (active_list_codes or []) if c.lower() != code_low]
                ambiguous = False
                for other_c in active_set:
                    other_sp = BY_CODE.get(other_c)
                    if not other_sp:
                        continue
                    other_tokens = [w for w in _collapse_spaces(other_sp["comName"]).split() if w not in STOP_WORDS]
                    if any(_word_matches(gw, ow) for ow in other_tokens):
                        ambiguous = True
                        break
                if not ambiguous:
                    return True, "shorthand"

    return False, ""


# ---------------------------------------------------------------------------
# Configuration, Bundled Taxonomy Seeding & Lists
# ---------------------------------------------------------------------------

def bump_data_revision() -> None:
    global DATA_REVISION
    with _STATE_LOCK:
        DATA_REVISION += 1
    PRELOAD_MANAGER.invalidate()


def load_config() -> dict:
    if CONFIG_FILE.exists():
        try:
            return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_config(updates: dict) -> dict:
    cfg = load_config()
    cfg.update(updates)
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return cfg


def get_ebird_api_key() -> str:
    env_key = os.getenv("EBIRD_API_KEY", "").strip().strip('"').strip("'")
    if env_key:
        return env_key

    cfg_key = str(load_config().get("ebird_api_key", "")).strip()
    if cfg_key:
        return cfg_key

    env_file = APP_DIR / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line.startswith("EBIRD_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _seed_bundled_taxonomy() -> None:
    """Copy bundled eBird taxonomy into user data folder on first run so no API key is needed."""
    if TAXONOMY_FILE.exists():
        return
    for candidate in (
        BUNDLED_DATA_DIR / "taxonomy.json",
        APP_DIR / "bundled_data" / "taxonomy.json",
    ):
        if candidate.exists() and candidate.stat().st_size > 1000:
            shutil.copy2(candidate, TAXONOMY_FILE)
            logging.info("Seeded eBird taxonomy from %s", candidate)
            return


def load_taxonomy(force_refresh: bool = False) -> list[dict]:
    global TAXONOMY_CACHE, BY_CODE, BY_COM_NORM, BY_SCI_NORM
    if TAXONOMY_CACHE and not force_refresh:
        return TAXONOMY_CACHE

    if not force_refresh:
        _seed_bundled_taxonomy()

    if TAXONOMY_FILE.exists() and not force_refresh:
        TAXONOMY_CACHE = json.loads(TAXONOMY_FILE.read_text(encoding="utf-8"))
    else:
        api_key = get_ebird_api_key()
        if not api_key:
            raise RuntimeError(
                "No cached eBird taxonomy or API key found. Get a free key at https://ebird.org/api/keygen "
                "and paste it into the Tools panel."
            )
        resp = requests.get(
            "https://api.ebird.org/v2/ref/taxonomy/ebird",
            params={"fmt": "json", "cat": "species", "locale": "en"},
            headers={"X-eBirdApiToken": api_key, "User-Agent": DESKTOP_UA},
            timeout=30,
        )
        if resp.status_code in (401, 403):
            raise RuntimeError("eBird rejected your API key (HTTP 401/403). Double-check the key in Tools.")
        resp.raise_for_status()
        TAXONOMY_CACHE = resp.json()
        TAXONOMY_FILE.write_text(json.dumps(TAXONOMY_CACHE), encoding="utf-8")

    BY_CODE = {item["speciesCode"].lower(): item for item in TAXONOMY_CACHE if item.get("speciesCode")}
    BY_COM_NORM = {_collapse_spaces(item.get("comName", "")): item["speciesCode"].lower() for item in TAXONOMY_CACHE if item.get("speciesCode")}
    BY_SCI_NORM = {_collapse_spaces(item.get("sciName", "")): item["speciesCode"].lower() for item in TAXONOMY_CACHE if item.get("speciesCode")}
    return TAXONOMY_CACHE


def resolve_species_code(raw: str) -> str | None:
    if not raw:
        return None
    s = raw.strip()
    low = s.lower()
    if low in BY_CODE:
        return low
    norm = _collapse_spaces(s)
    if norm in BY_COM_NORM:
        return BY_COM_NORM[norm]
    if norm in BY_SCI_NORM:
        return BY_SCI_NORM[norm]
    return None


def load_lists() -> dict[str, list[str]]:
    if LISTS_FILE.exists():
        try:
            data = json.loads(LISTS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data:
                return data
        except Exception:
            pass

    for candidate in (
        BUNDLED_DATA_DIR / "default_lists.json",
        APP_DIR / "bundled_data" / "default_lists.json",
    ):
        if candidate.exists():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data:
                    LISTS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
                    return data
            except Exception:
                pass

    default_lists = {
        "Backyard Starter": ["amerob", "norcar", "blujay", "bkcchi", "dowwoo", "tuftit"]
    }
    LISTS_FILE.write_text(json.dumps(default_lists, indent=2), encoding="utf-8")
    return default_lists


def save_lists(lists: dict[str, list[str]]) -> None:
    LISTS_FILE.write_text(json.dumps(lists, indent=2), encoding="utf-8")
    bump_data_revision()


# ---------------------------------------------------------------------------
# Persistent Disk Cache for Macaulay Search Results
# ---------------------------------------------------------------------------

def _load_search_cache() -> None:
    global SEARCH_CACHE
    if SEARCH_CACHE_FILE.exists():
        try:
            raw = json.loads(SEARCH_CACHE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                SEARCH_CACHE = raw
        except Exception:
            SEARCH_CACHE = {}


def _save_search_cache() -> None:
    try:
        SEARCH_CACHE_FILE.write_text(json.dumps(SEARCH_CACHE), encoding="utf-8")
    except Exception:
        pass


def clear_search_cache() -> None:
    with _CACHE_LOCK:
        SEARCH_CACHE.clear()
        if SEARCH_CACHE_FILE.exists():
            try:
                SEARCH_CACHE_FILE.unlink()
            except Exception:
                pass
    MEDIA_CACHE.clear()
    bump_data_revision()


# ---------------------------------------------------------------------------
# Macaulay CSV Import (Zero-Scraping Mode)
# ---------------------------------------------------------------------------

def _parse_macaulay_csv_text(csv_text: str) -> tuple[list[dict], int]:
    load_taxonomy()
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    parsed: list[dict] = []
    skipped = 0

    for row in reader:
        lower_row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        asset_id = (
            lower_row.get("ml catalog number")
            or lower_row.get("catalog number")
            or lower_row.get("assetid")
            or lower_row.get("catalogid")
            or ""
        )
        asset_id = re.sub(r"^ML", "", asset_id, flags=re.I).strip()
        if not asset_id.isdigit():
            skipped += 1
            continue

        code = (
            resolve_species_code(lower_row.get("ebird species code", ""))
            or resolve_species_code(lower_row.get("taxon code", ""))
            or resolve_species_code(lower_row.get("species code", ""))
            or resolve_species_code(lower_row.get("common name", ""))
            or resolve_species_code(lower_row.get("scientific name", ""))
        )
        if not code:
            skipped += 1
            continue

        fmt_raw = (lower_row.get("format") or lower_row.get("media type") or "photo").lower()
        if "audio" in fmt_raw or "sound" in fmt_raw:
            media_type = "audio"
        elif "video" in fmt_raw:
            media_type = "video"
        else:
            media_type = "photo"

        parsed.append({
            "assetId": asset_id,
            "speciesCode": code,
            "mediaType": media_type,
            "photographer": lower_row.get("observer") or lower_row.get("recordist") or "Macaulay Library contributor",
            "location": lower_row.get("locality") or lower_row.get("location") or lower_row.get("state") or "",
            "obsDate": lower_row.get("date") or "",
            "rating": lower_row.get("average community rating") or None,
        })
    return parsed, skipped


def load_csv_pool() -> list[dict]:
    global CSV_POOL
    if CSV_POOL:
        return CSV_POOL
    if CSV_POOL_FILE.exists():
        try:
            CSV_POOL = json.loads(CSV_POOL_FILE.read_text(encoding="utf-8"))
        except Exception:
            CSV_POOL = []
    return CSV_POOL


def merge_into_csv_pool(new_items: list[dict]) -> int:
    global CSV_POOL
    pool = load_csv_pool()
    by_id = {item["assetId"]: item for item in pool}
    for item in new_items:
        by_id[item["assetId"]] = item
    CSV_POOL = list(by_id.values())
    CSV_POOL_FILE.write_text(json.dumps(CSV_POOL), encoding="utf-8")
    bump_data_revision()
    return len(CSV_POOL)


# ---------------------------------------------------------------------------
# Macaulay Library Browser Worker (Playwright — Mac & Windows Ready)
# ---------------------------------------------------------------------------

def _walk_json_for_assets(obj, media_type: str, out: list[dict]) -> None:
    if isinstance(obj, list):
        for elem in obj:
            _walk_json_for_assets(elem, media_type, out)
    elif isinstance(obj, dict):
        raw_id = obj.get("assetId") or obj.get("catalogId")
        if raw_id is not None:
            asset_id = str(raw_id).strip()
            if asset_id.isdigit() and len(asset_id) >= 4:
                out.append({
                    "assetId": asset_id,
                    "mediaType": media_type,
                    "photographer": (
                        obj.get("userDisplayName")
                        or obj.get("observerName")
                        or "Macaulay Library contributor"
                    ),
                    "location": obj.get("location") or obj.get("locationLine1") or "",
                    "obsDate": obj.get("obsDttm") or obj.get("obsDt") or "",
                    "rating": obj.get("rating"),
                })
                return
        for val in obj.values():
            if isinstance(val, (dict, list)):
                _walk_json_for_assets(val, media_type, out)


def _extract_assets_from_html(html: str, media_type: str) -> list[dict]:
    patterns = [
        r'"(?:assetId|catalogId)"\s*:\s*"?(\d{5,})"?',
        r'cdn\.download\.ams\.birds\.cornell\.edu/api/v1/asset/(\d{5,})',
        r'macaulaylibrary\.org/asset/(\d{5,})',
        r'/asset/(\d{5,})',
        r'\bML(\d{5,})\b',
    ]
    seen: list[str] = []
    for pat in patterns:
        for asset_id in re.findall(pat, html):
            if asset_id not in seen:
                seen.append(asset_id)
        if seen:
            break

    return [
        {
            "assetId": asset_id,
            "mediaType": media_type,
            "photographer": "Macaulay Library contributor",
            "location": "",
            "obsDate": "",
            "rating": None,
        }
        for asset_id in seen[:30]
    ]


def _install_playwright_chromium_via_driver() -> None:
    """Download Playwright Chromium once on Safari-only Macs (or systems with no Chrome/Edge)."""
    global _INSTALLING_BROWSER
    from playwright._impl._driver import compute_driver_executable, get_driver_env

    driver_info = compute_driver_executable()
    if isinstance(driver_info, tuple):
        cmd = [str(driver_info[0]), str(driver_info[1]), "install", "chromium"]
    else:
        cmd = [str(driver_info), "install", "chromium"]

    logging.info("No Chrome/Edge/Chromium detected. Installing Playwright Chromium via bundled driver...")
    _INSTALLING_BROWSER = True
    try:
        kwargs = {
            "env": get_driver_env(),
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "timeout": 240,
            "check": True,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(cmd, **kwargs)
        logging.info("Playwright Chromium installation completed.")
    finally:
        _INSTALLING_BROWSER = False


def _launch_persistent_browser(playwright_obj, headless: bool):
    """Try existing Chromium / Chrome / Edge / Brave first; auto-install Chromium once if none exist."""
    BROWSER_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    common_kwargs = {
        "user_data_dir": str(BROWSER_PROFILE_DIR),
        "headless": headless,
        "viewport": {"width": 1280, "height": 900},
        "locale": "en-US",
        "user_agent": DESKTOP_UA,
        "args": ["--disable-blink-features=AutomationControlled"],
    }

    attempts: list[tuple[str, dict]] = [
        ("Playwright Chromium", {}),
        ("Google Chrome", {"channel": "chrome"}),
        ("Microsoft Edge", {"channel": "msedge"}),
    ]

    if sys.platform == "darwin":
        for label, app_bin in (
            ("Brave Browser", "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
            ("Chromium", "/Applications/Chromium.app/Contents/MacOS/Chromium"),
        ):
            if Path(app_bin).exists():
                attempts.append((label, {"executable_path": app_bin}))

    errors = []
    for label, extra in attempts:
        try:
            ctx = playwright_obj.chromium.launch_persistent_context(**common_kwargs, **extra)
            ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
            return ctx
        except Exception as exc:
            errors.append(f"{label}: {exc}")

    try:
        _install_playwright_chromium_via_driver()
        ctx = playwright_obj.chromium.launch_persistent_context(**common_kwargs)
        ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        return ctx
    except Exception as install_exc:
        errors.append(f"Auto-install Chromium: {install_exc}")

    raise RuntimeError(
        "Could not find Google Chrome, Microsoft Edge, or Playwright Chromium on this computer. "
        "Install Google Chrome (or Microsoft Edge) and try again. "
        f"Details: {' | '.join(errors)}"
    )


def _is_cloudflare_challenge(html: str, title: str) -> bool:
    hay = (title + " " + html[:4000]).lower()
    markers = (
        "just a moment",
        "verify you are human",
        "challenges.cloudflare.com",
        "cf-browser-verification",
        "checking your browser",
    )
    return any(m in hay for m in markers)


def _scrape_macaulay_page(
    context,
    url: str,
    media_type: str,
    cancel_event: threading.Event | None = None,
) -> list[dict]:
    if cancel_event is not None and cancel_event.is_set():
        raise ScrapeCancelledError("Cancelled before navigation")

    page = context.new_page()
    try:
        def _route_filter(route):
            req_url = route.request.url
            if route.request.resource_type in ("font", "media"):
                return route.abort()
            if "cdn.download.ams.birds.cornell.edu/api/v1/asset/" in req_url:
                return route.abort()
            return route.continue_()

        page.route("**/*", _route_filter)

        captured: list[dict] = []

        def on_response(resp):
            try:
                if resp.status != 200:
                    return
                rurl = resp.url.lower()
                if not any(d in rurl for d in ("ebird.org", "macaulaylibrary.org", "birds.cornell.edu")):
                    return
                ctype = (resp.headers.get("content-type") or "").lower()
                if "json" not in ctype:
                    return
                data = resp.json()
                found: list[dict] = []
                _walk_json_for_assets(data, media_type, found)
                if found:
                    captured.extend(found)
            except Exception:
                pass

        page.on("response", on_response)
        page.goto(url, wait_until="domcontentloaded", timeout=30000)

        no_results_detected = False
        for tick in range(30):
            if cancel_event is not None and cancel_event.is_set():
                raise ScrapeCancelledError("Cancelled during catalog wait")

            if captured:
                page.wait_for_timeout(300)
                break

            try:
                asset_dom_count = page.locator(
                    'a[href*="/asset/"], img[src*="birds.cornell.edu/api/v1/asset/"]'
                ).count()
                if asset_dom_count > 0:
                    break
            except Exception:
                pass

            if tick >= 6 and tick % 3 == 0:
                try:
                    body_text = page.inner_text("body")
                    if "No results" in body_text or "0 results" in body_text:
                        no_results_detected = True
                        break
                    if "Sign in to filter" in body_text or "Sign in to eBird" in body_text:
                        raise LoginRequiredError(
                            "That Macaulay Library filter (such as date/month range) requires an eBird sign-in. "
                            "Click 'Open Browser to Sign In / Unblock' in Tools, log in once, and close that window."
                        )
                except LoginRequiredError:
                    raise
                except Exception:
                    pass

            page.wait_for_timeout(500)

        if captured:
            deduped: list[dict] = []
            seen: set[str] = set()
            for item in captured:
                if item["assetId"] not in seen:
                    seen.add(item["assetId"])
                    deduped.append(item)
            return deduped[:30]

        if no_results_detected:
            return []

        html = page.content()
        title = page.title()
        if _is_cloudflare_challenge(html, title):
            raise CloudflareBlockedError(
                "Cloudflare requested a human verification check on media.ebird.org. "
                "Click 'Open Browser to Sign In / Unblock' in Tools, pass the check once, and close that window."
            )

        if "Sign in to filter" in html:
            raise LoginRequiredError(
                "That Macaulay Library filter requires an eBird sign-in. "
                "Click 'Open Browser to Sign In / Unblock' in Tools, sign in once, and close that window."
            )

        return _extract_assets_from_html(html, media_type)
    finally:
        try:
            page.unroute_all(behavior="ignoreErrors")
        except Exception:
            pass
        try:
            page.close()
        except Exception:
            pass


def _pw_worker() -> None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        while True:
            cmd, _, _, _, reply_q = _PW_QUEUE.get()
            if cmd == "shutdown":
                return
            if reply_q is not None:
                reply_q.put((
                    None,
                    RuntimeError("Playwright is missing from this installation."),
                ))

    with sync_playwright() as p:
        headless_ctx = None

        def close_headless():
            nonlocal headless_ctx
            if headless_ctx is not None:
                try:
                    headless_ctx.close()
                except Exception:
                    pass
                headless_ctx = None

        while True:
            cmd, url, media_type, cancel_ev, reply_q = _PW_QUEUE.get()
            if cmd == "shutdown":
                close_headless()
                return

            if cmd == "interactive_login":
                try:
                    close_headless()
                    login_ctx = _launch_persistent_browser(p, headless=False)
                    try:
                        page = login_ctx.pages[0] if login_ctx.pages else login_ctx.new_page()
                        page.goto(url, wait_until="domcontentloaded", timeout=30000)
                        deadline = time.time() + 300
                        while time.time() < deadline and len(login_ctx.pages) > 0:
                            time.sleep(0.5)
                    finally:
                        try:
                            login_ctx.close()
                        except Exception:
                            pass
                    clear_search_cache()
                    reply_q.put(({"status": "ok"}, None))
                except Exception as exc:
                    reply_q.put((None, exc))
                continue

            if cmd == "fetch":
                if cancel_ev is not None and cancel_ev.is_set():
                    reply_q.put((None, ScrapeCancelledError("Cancelled before launch")))
                    continue
                try:
                    if headless_ctx is None:
                        headless_ctx = _launch_persistent_browser(p, headless=True)
                    try:
                        assets = _scrape_macaulay_page(headless_ctx, url, media_type, cancel_ev)
                    except (CloudflareBlockedError, LoginRequiredError, ScrapeCancelledError):
                        raise
                    except Exception:
                        logging.exception("Playwright scrape error; restarting browser context once")
                        close_headless()
                        headless_ctx = _launch_persistent_browser(p, headless=True)
                        assets = _scrape_macaulay_page(headless_ctx, url, media_type, cancel_ev)
                    reply_q.put((assets, None))
                except Exception as exc:
                    reply_q.put((None, exc))


def _ensure_pw_worker() -> None:
    global _PW_THREAD
    with _PW_LOCK:
        if _PW_THREAD is None or not _PW_THREAD.is_alive():
            _PW_THREAD = threading.Thread(target=_pw_worker, daemon=True)
            _PW_THREAD.start()


# ---------------------------------------------------------------------------
# Query Building, Live Fetch & Round Builder
# ---------------------------------------------------------------------------

def build_macaulay_url(taxon_code: str, filters: dict) -> tuple[str, str]:
    custom_url = (filters.get("customUrl") or "").strip()
    if custom_url:
        parsed = urlparse(custom_url)
        pairs = [
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=False)
            if k.lower() not in ("taxoncode", "species", "q", "assetid")
        ]
        param_map = dict(pairs)
        media_type = param_map.get("mediaType") or filters.get("mediaType") or "photo"
        if "mediaType" not in param_map:
            pairs.append(("mediaType", media_type))
        if "view" not in param_map:
            pairs.append(("view", "list"))
        if "birdOnly" not in param_map:
            pairs.append(("birdOnly", "true"))
        pairs.append(("taxonCode", taxon_code))
        return f"https://media.ebird.org/catalog?{urlencode(pairs)}", media_type

    media_type = filters.get("mediaType") or "photo"
    params = {
        "taxonCode": taxon_code,
        "mediaType": media_type,
        "sort": filters.get("sort") or "rating_rank_desc",
        "birdOnly": "true",
        "view": "list",
    }
    for key in ("age", "sex", "tag", "regionCode", "beginMonth", "endMonth"):
        val = (filters.get(key) or "").strip()
        if val:
            params[key] = val

    return f"https://media.ebird.org/catalog?{urlencode(params)}", media_type


def fetch_macaulay_assets(
    taxon_code: str,
    filters: dict,
    bypass_cache: bool = False,
    cancel_event: threading.Event | None = None,
) -> list[dict]:
    url, media_type = build_macaulay_url(taxon_code, filters)

    with _CACHE_LOCK:
        cached = SEARCH_CACHE.get(url)
        if not bypass_cache and cached and (time.time() - cached.get("ts", 0) < CACHE_TTL_SECONDS):
            return cached.get("assets", [])

    if cancel_event is not None and cancel_event.is_set():
        raise ScrapeCancelledError("Cancelled before queueing")

    _ensure_pw_worker()
    reply_q: queue.Queue = queue.Queue()
    _PW_QUEUE.put(("fetch", url, media_type, cancel_event, reply_q))
    try:
        assets, err = reply_q.get(timeout=260)
    except queue.Empty:
        raise RuntimeError("Macaulay Library search timed out.")

    if err is not None:
        raise err

    if assets:
        with _CACHE_LOCK:
            SEARCH_CACHE[url] = {"ts": time.time(), "assets": assets}
            _save_search_cache()
    return assets or []


def _choose_working_asset(assets: list[dict], cancel_event: threading.Event | None = None) -> dict | None:
    """Pick a random asset and prefetch its bytes into MEDIA_CACHE, trying up to 3 alternates if CDN fails."""
    if not assets:
        return None
    sample = random.sample(assets, min(len(assets), 3))
    for cand in sample:
        if cancel_event is not None and cancel_event.is_set():
            raise ScrapeCancelledError("Cancelled during CDN prefetch")
        if _fetch_cdn_asset_bytes(cand) is not None:
            return cand
    # Fall back to first candidate even if prefetch missed (proxy_media will retry)
    return sample[0]


def _prepare_round_data(
    source_mode: str,
    list_name: str,
    filters: dict,
    avoid_codes: set[str] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict:
    """Build a complete round payload (species + verified prefetched asset) ready for instant display."""
    load_taxonomy()
    avoid = {c.lower() for c in (avoid_codes or set()) if c}
    lists = load_lists()
    codes = [c.lower() for c in lists.get(list_name, []) if c.lower() in BY_CODE]

    if source_mode == "csv":
        pool = load_csv_pool()
        if not pool:
            raise InvalidQuizRequestError(
                "No Macaulay CSV data imported yet. Upload a CSV export in Tools first."
            )
        wanted_type = filters.get("mediaType") or ""
        filtered = pool
        if list_name != "__ALL_CSV__" and codes:
            code_set = set(codes)
            filtered = [p for p in filtered if p["speciesCode"] in code_set]
        if wanted_type:
            typed = [p for p in filtered if p["mediaType"] == wanted_type]
            if typed:
                filtered = typed
        if not filtered:
            raise NoMatchingMediaError("No imported CSV entries match the selected list/media type.")

        by_sp: dict[str, list[dict]] = {}
        for item in filtered:
            by_sp.setdefault(item["speciesCode"], []).append(item)

        sp_keys = list(by_sp.keys())
        preferred = [c for c in sp_keys if c not in avoid]
        code = random.choice(preferred if preferred else sp_keys)
        species_assets = by_sp[code]
        chosen = _choose_working_asset(species_assets, cancel_event)
        active_codes_for_round = sp_keys
    else:
        if not codes:
            raise InvalidQuizRequestError("Selected list is empty or not found.")

        preferred = [c for c in codes if c not in avoid]
        fallback = [c for c in codes if c in avoid]
        random.shuffle(preferred)
        random.shuffle(fallback)
        ordered_candidates = (preferred + fallback)[:8]

        chosen = None
        code = None
        species_assets: list[dict] = []

        for cand in ordered_candidates:
            if cancel_event is not None and cancel_event.is_set():
                raise ScrapeCancelledError("Cancelled between species candidates")
            assets = fetch_macaulay_assets(cand, filters, cancel_event=cancel_event)
            if assets:
                picked = _choose_working_asset(assets, cancel_event)
                if picked is not None:
                    chosen = picked
                    code = cand
                    species_assets = assets
                    break

        if not chosen or not code:
            raise NoMatchingMediaError(
                "No matching Macaulay Library media found for the tried species with these filters. Try relaxing one filter."
            )
        active_codes_for_round = codes

    return {
        "species": BY_CODE[code],
        "speciesCode": code,
        "asset": chosen,
        "candidateAssets": species_assets,
        "seenAssetIds": [chosen["assetId"]],
        "hintLevel": 0,
        "activeCodes": active_codes_for_round,
    }


# ---------------------------------------------------------------------------
# Background 2-Bird Preload Manager (In-Flight Sharing + Instant Invalidation)
# ---------------------------------------------------------------------------

def _make_query_signature(source_mode: str, list_name: str, filters: dict) -> tuple:
    clean_filters = tuple(
        sorted(
            (k, str(filters.get(k) or "").strip())
            for k in ("mediaType", "sort", "age", "sex", "tag", "regionCode", "beginMonth", "endMonth", "customUrl")
        )
    )
    with _STATE_LOCK:
        rev = DATA_REVISION
    return (rev, source_mode or "live", list_name or "", clean_filters)


class PreloadManager:
    """Maintains a spoiler-free buffer of up to PRELOAD_TARGET ready birds for the active settings."""

    def __init__(self, target_size: int = PRELOAD_TARGET):
        self.target_size = target_size
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._signature: tuple | None = None
        self._params: tuple[str, str, dict] | None = None
        self._generation: int = 0
        self._ready: deque[dict] = deque()
        self._in_flight: bool = False
        self._cancel_event: threading.Event | None = None
        self._last_error: Exception | None = None
        self._paused_on_error: bool = False
        self._consecutive_errors: int = 0
        self._shutdown: bool = False
        self._thread: threading.Thread | None = None

    def _ensure_thread_locked(self) -> None:
        if self._shutdown:
            return
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run_loop, name="BirdPreloader", daemon=True)
            self._thread.start()

    def _switch_signature_locked(self, sig: tuple, source_mode: str, list_name: str, filters: dict) -> None:
        if sig != self._signature:
            self._generation += 1
            if self._cancel_event is not None:
                self._cancel_event.set()
            self._signature = sig
            self._params = (source_mode, list_name, dict(filters))
            self._ready.clear()
            self._last_error = None
            self._paused_on_error = False
            self._consecutive_errors = 0

    def configure_and_warm(self, source_mode: str, list_name: str, filters: dict) -> dict:
        """Start background preloading for the given settings without blocking the HTTP request."""
        sig = _make_query_signature(source_mode, list_name, filters)
        with self._cond:
            self._switch_signature_locked(sig, source_mode, list_name, filters)
            # If previously paused on a transient error, allow a fresh attempt on explicit warm request
            self._paused_on_error = False
            self._last_error = None
            self._consecutive_errors = 0
            self._ensure_thread_locked()
            self._cond.notify_all()
            return {
                "readyCount": len(self._ready),
                "targetCount": self.target_size,
                "preloading": self._in_flight or len(self._ready) < self.target_size,
            }

    def get_next_round(self, source_mode: str, list_name: str, filters: dict) -> tuple[dict, int]:
        """Return (round_data, remaining_buffered_count), sharing any in-flight preload if ready is empty."""
        sig = _make_query_signature(source_mode, list_name, filters)
        with self._cond:
            self._switch_signature_locked(sig, source_mode, list_name, filters)

            # Fast path: pop an already-preloaded bird and trigger top-up back to target_size
            if self._ready:
                item = self._ready.popleft()
                self._paused_on_error = False
                self._last_error = None
                self._ensure_thread_locked()
                self._cond.notify_all()
                return item, len(self._ready)

            # Buffer is empty: wake worker (unpausing any previous background error) and wait for its result
            self._paused_on_error = False
            self._last_error = None
            self._consecutive_errors = 0
            my_gen = self._generation
            self._ensure_thread_locked()
            self._cond.notify_all()

            deadline = time.time() + 265
            while not self._shutdown:
                if self._generation != my_gen:
                    # Settings changed mid-wait; caller's request is superseded
                    raise RuntimeError("Filters or list changed while loading. Please click Next Bird again.")
                if self._ready:
                    item = self._ready.popleft()
                    self._cond.notify_all()
                    return item, len(self._ready)
                if self._last_error is not None and not self._in_flight:
                    err = self._last_error
                    self._last_error = None
                    raise err
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise RuntimeError("Timed out while loading the next bird.")
                self._cond.wait(timeout=min(remaining, 0.5))

            raise RuntimeError("Server is shutting down.")

    def invalidate(self) -> None:
        with self._cond:
            self._generation += 1
            if self._cancel_event is not None:
                self._cancel_event.set()
            self._ready.clear()
            self._last_error = None
            self._paused_on_error = False
            self._consecutive_errors = 0
            self._cond.notify_all()

    def pause_and_invalidate(self) -> None:
        """Cancel any active preload and pause background fetches (used before interactive login)."""
        with self._cond:
            self._generation += 1
            if self._cancel_event is not None:
                self._cancel_event.set()
            self._ready.clear()
            self._last_error = None
            self._paused_on_error = True
            self._cond.notify_all()

    def status(self) -> dict:
        with self._cond:
            return {
                "readyCount": len(self._ready),
                "targetCount": self.target_size,
                "preloading": self._in_flight,
                "paused": self._paused_on_error,
            }

    def shutdown(self) -> None:
        with self._cond:
            self._shutdown = True
            self._generation += 1
            if self._cancel_event is not None:
                self._cancel_event.set()
            self._ready.clear()
            self._cond.notify_all()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3)

    def _run_loop(self) -> None:
        while True:
            with self._cond:
                while (
                    not self._shutdown
                    and (
                        self._params is None
                        or self._paused_on_error
                        or len(self._ready) >= self.target_size
                    )
                ):
                    self._cond.wait(timeout=1.0)

                if self._shutdown:
                    return

                gen = self._generation
                source_mode, list_name, filters = self._params
                avoid_codes = {item["speciesCode"] for item in self._ready}
                if CURRENT_SPECIES_CODE:
                    avoid_codes.add(CURRENT_SPECIES_CODE)

                cancel_ev = threading.Event()
                self._cancel_event = cancel_ev
                self._in_flight = True

            result = None
            err: Exception | None = None
            try:
                result = _prepare_round_data(
                    source_mode=source_mode,
                    list_name=list_name,
                    filters=filters,
                    avoid_codes=avoid_codes,
                    cancel_event=cancel_ev,
                )
            except ScrapeCancelledError:
                err = None
            except Exception as exc:
                err = exc

            with self._cond:
                self._in_flight = False
                if self._cancel_event is cancel_ev:
                    self._cancel_event = None

                if gen == self._generation and not self._shutdown:
                    if result is not None:
                        self._ready.append(result)
                        self._last_error = None
                        self._consecutive_errors = 0
                    elif err is not None:
                        self._last_error = err
                        self._consecutive_errors += 1
                        # Never hammer Macaulay in a background loop if blocked, login-walled, invalid, or failing repeatedly
                        if (
                            isinstance(err, (CloudflareBlockedError, LoginRequiredError, InvalidQuizRequestError, NoMatchingMediaError))
                            or self._consecutive_errors >= 2
                        ):
                            self._paused_on_error = True
                self._cond.notify_all()


PRELOAD_MANAGER = PreloadManager(target_size=PRELOAD_TARGET)


def _cleanup_on_exit() -> None:
    PRELOAD_MANAGER.shutdown()
    if _PW_THREAD is not None and _PW_THREAD.is_alive():
        _PW_QUEUE.put(("shutdown", None, None, None, None))
        _PW_THREAD.join(timeout=3)
    try:
        if PORT_FILE.exists() and PORT_FILE.read_text(encoding="utf-8").strip() == str(ACTIVE_PORT):
            PORT_FILE.unlink()
    except Exception:
        pass


atexit.register(_cleanup_on_exit)


# ---------------------------------------------------------------------------
# Flask Routes
# ---------------------------------------------------------------------------

@app.errorhandler(Exception)
def handle_unexpected_error(exc):
    logging.exception("Unhandled error on %s", request.path)
    if request.path.startswith("/api/"):
        return jsonify({"error": str(exc)}), 500
    return f"Internal server error: {exc}", 500


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/health")
def health():
    _seed_bundled_taxonomy()
    pstat = PRELOAD_MANAGER.status()
    return jsonify({
        "app": "local-bird-id",
        "ok": True,
        "hasApiKey": bool(get_ebird_api_key()),
        "taxonomyCached": TAXONOMY_FILE.exists(),
        "ready": TAXONOMY_FILE.exists() or bool(get_ebird_api_key()),
        "installingBrowser": _INSTALLING_BROWSER,
        "csvPoolCount": len(load_csv_pool()),
        "searchCacheEntries": len(SEARCH_CACHE),
        "preloadReady": pstat["readyCount"],
        "preloadTarget": pstat["targetCount"],
        "preloading": pstat["preloading"],
        "dataDir": str(DATA_DIR),
    })


@app.route("/api/shutdown", methods=["POST"])
def shutdown_server():
    def _do_exit():
        time.sleep(0.25)
        logging.info("Shutting down Local Bird ID on user request.")
        _cleanup_on_exit()
        os._exit(0)

    threading.Thread(target=_do_exit, daemon=True).start()
    return jsonify({"status": "shutting_down"})


@app.route("/api/config", methods=["GET", "POST"])
def config_route():
    if request.method == "GET":
        key = get_ebird_api_key()
        masked = (key[:4] + "..." + key[-4:]) if len(key) > 8 else ("set" if key else "")
        return jsonify({"hasApiKey": bool(key), "maskedKey": masked})

    key = ((request.json or {}).get("ebirdApiKey") or "").strip()
    if not key:
        return jsonify({"error": "API key cannot be empty."}), 400
    save_config({"ebird_api_key": key})
    try:
        load_taxonomy(force_refresh=True)
        bump_data_revision()
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"status": "saved", "speciesCount": len(TAXONOMY_CACHE)})


@app.route("/api/browser/login", methods=["POST"])
def interactive_browser_login():
    PRELOAD_MANAGER.pause_and_invalidate()
    _ensure_pw_worker()
    reply_q: queue.Queue = queue.Queue()
    _PW_QUEUE.put((
        "interactive_login",
        "https://media.ebird.org/catalog?taxonCode=amerob&mediaType=photo&birdOnly=true&view=list",
        "photo",
        None,
        reply_q,
    ))
    try:
        res, err = reply_q.get(timeout=310)
    except queue.Empty:
        return jsonify({"error": "Interactive browser session timed out."}), 504
    if err is not None:
        return jsonify({"error": str(err)}), 500
    return jsonify(res)


@app.route("/api/cache/clear", methods=["POST"])
def clear_cache_route():
    clear_search_cache()
    return jsonify({"status": "cleared"})


@app.route("/api/diagnostics")
def diagnostics():
    report = {
        "hasApiKey": bool(get_ebird_api_key()),
        "taxonomy": None,
        "macaulay": None,
        "cdn": None,
        "dataDir": str(DATA_DIR),
    }
    try:
        taxa = load_taxonomy()
        report["taxonomy"] = f"OK ({len(taxa)} species)"
    except Exception as exc:
        report["taxonomy"] = f"FAIL: {exc}"
        return jsonify(report), 200

    try:
        assets = fetch_macaulay_assets("amerob", {"mediaType": "photo", "sort": "rating_rank_desc"}, bypass_cache=True)
        if not assets:
            report["macaulay"] = "FAIL: 0 assets returned for American Robin (amerob)"
            return jsonify(report), 200
        report["macaulay"] = f"OK ({len(assets)} assets found; sample ML{assets[0]['assetId']})"
        test_url = f"{CDN_BASE}/{assets[0]['assetId']}/640"
        r = requests.get(test_url, headers={"User-Agent": DESKTOP_UA}, timeout=15)
        report["cdn"] = (
            f"OK (HTTP {r.status_code}, {len(r.content):,} bytes)"
            if r.ok and len(r.content) > 1000
            else f"FAIL (HTTP {r.status_code})"
        )
    except Exception as exc:
        report["macaulay"] = f"FAIL: {exc}"
    return jsonify(report)


@app.route("/api/taxonomy/search")
def search_taxonomy():
    q = _collapse_spaces(request.args.get("q", ""))
    if len(q) < 2:
        return jsonify([])
    taxa = load_taxonomy()
    matches = []
    for t in taxa:
        com = _collapse_spaces(t.get("comName", ""))
        sci = _collapse_spaces(t.get("sciName", ""))
        fam = _collapse_spaces(t.get("familyComName", ""))
        code = t.get("speciesCode", "").lower()
        if q in com or q in sci or q in fam or q == code:
            matches.append({
                "speciesCode": code,
                "comName": t["comName"],
                "sciName": t["sciName"],
                "familyComName": t.get("familyComName", ""),
            })
            if len(matches) >= 25:
                break
    return jsonify(matches)


@app.route("/api/lists", methods=["GET", "POST", "DELETE"])
def manage_lists():
    lists = load_lists()
    load_taxonomy()

    if request.method == "GET":
        hydrated = {}
        for name, codes in lists.items():
            hydrated[name] = [
                {
                    "speciesCode": c.lower(),
                    "comName": BY_CODE[c.lower()]["comName"],
                    "sciName": BY_CODE[c.lower()]["sciName"],
                }
                for c in codes
                if c.lower() in BY_CODE
            ]
        return jsonify(hydrated)

    if request.method == "DELETE":
        name = ((request.json or {}).get("name") or "").strip()
        if name in lists and len(lists) > 1:
            del lists[name]
            save_lists(lists)
            return jsonify({"status": "deleted"})
        return jsonify({"error": "Cannot delete the last remaining list or unknown list."}), 400

    data = request.json or {}
    name = (data.get("name") or "").strip()
    codes = [c.lower() for c in data.get("codes", []) if c.lower() in BY_CODE]
    if not name or not codes:
        return jsonify({"error": "List name and at least one valid species are required."}), 400
    lists[name] = list(dict.fromkeys(codes))
    save_lists(lists)
    return jsonify({"status": "saved", "count": len(lists[name])})


@app.route("/api/lists/resolve", methods=["POST"])
def resolve_bulk_names():
    load_taxonomy()
    raw_lines = (request.json or {}).get("text", "").splitlines()
    found, unmatched = [], []
    for line in raw_lines:
        raw = line.strip()
        if not raw:
            continue
        code = resolve_species_code(raw)
        if code:
            found.append(code)
        else:
            unmatched.append(raw)
    return jsonify({"codes": list(dict.fromkeys(found)), "unmatched": unmatched})


@app.route("/api/lists/import-region", methods=["POST"])
def import_region_list():
    load_taxonomy()
    body = request.json or {}
    region_code = (body.get("regionCode") or "").strip().upper()
    list_name = (body.get("listName") or f"eBird Region {region_code}").strip()
    if not region_code:
        return jsonify({"error": "Enter an eBird region or hotspot code (e.g., US-MA, US-MA-015, L207351)."}), 400

    api_key = get_ebird_api_key()
    if not api_key:
        return jsonify({
            "error": "Region auto-import requires a free personal eBird API key. Get one at https://ebird.org/api/keygen and paste it in Tools."
        }), 400

    resp = requests.get(
        f"https://api.ebird.org/v2/product/spplist/{region_code}",
        headers={"X-eBirdApiToken": api_key, "User-Agent": DESKTOP_UA},
        timeout=20,
    )
    if not resp.ok:
        return jsonify({"error": f"eBird region lookup failed (HTTP {resp.status_code}). Check region code '{region_code}'."}), 400

    raw_codes = resp.json()
    valid_codes = [c.lower() for c in raw_codes if isinstance(c, str) and c.lower() in BY_CODE]
    if not valid_codes:
        return jsonify({"error": f"No species found for region '{region_code}'."}), 404

    lists = load_lists()
    lists[list_name] = list(dict.fromkeys(valid_codes))
    save_lists(lists)
    return jsonify({"status": "saved", "name": list_name, "count": len(lists[list_name])})


@app.route("/api/csv/upload", methods=["POST"])
def upload_csv():
    if "file" not in request.files:
        return jsonify({"error": "No CSV file provided."}), 400
    f = request.files["file"]
    text = f.read().decode("utf-8", errors="replace")
    parsed, skipped = _parse_macaulay_csv_text(text)
    if not parsed:
        return jsonify({"error": "No valid Macaulay Library rows found in that CSV."}), 400
    total = merge_into_csv_pool(parsed)
    return jsonify({"imported": len(parsed), "skipped": skipped, "totalInPool": total})


@app.route("/api/csv/clear", methods=["POST"])
def clear_csv_pool():
    global CSV_POOL
    CSV_POOL = []
    if CSV_POOL_FILE.exists():
        CSV_POOL_FILE.unlink()
    bump_data_revision()
    return jsonify({"status": "cleared"})


@app.route("/api/quiz/preload", methods=["POST"])
def trigger_preload():
    """Quietly warm up the 2-bird background buffer when the page loads or filters change."""
    body = request.json or {}
    source_mode = body.get("sourceMode") or "live"
    list_name = body.get("listName") or ""
    filters = body.get("filters") or {}

    # Skip warming silently if taxonomy isn't available yet or CSV mode has no uploaded rows
    _seed_bundled_taxonomy()
    if not TAXONOMY_FILE.exists() and not get_ebird_api_key():
        return jsonify({"readyCount": 0, "targetCount": PRELOAD_TARGET, "preloading": False})
    if source_mode == "csv" and not load_csv_pool():
        PRELOAD_MANAGER.invalidate()
        return jsonify({"readyCount": 0, "targetCount": PRELOAD_TARGET, "preloading": False})

    status = PRELOAD_MANAGER.configure_and_warm(source_mode, list_name, filters)
    return jsonify(status)


@app.route("/api/quiz/next", methods=["POST"])
def next_question():
    global CURRENT_SPECIES_CODE
    load_taxonomy()
    body = request.json or {}
    source_mode = body.get("sourceMode") or "live"
    list_name = body.get("listName") or ""
    filters = body.get("filters") or {}

    try:
        round_data, remaining_buffered = PRELOAD_MANAGER.get_next_round(source_mode, list_name, filters)
    except InvalidQuizRequestError as exc:
        return jsonify({"error": str(exc)}), 400
    except NoMatchingMediaError as exc:
        return jsonify({"error": str(exc)}), 404
    except (CloudflareBlockedError, LoginRequiredError) as exc:
        return jsonify({"error": str(exc), "needsBrowserAction": True}), 503
    except Exception as exc:
        return jsonify({"error": f"Macaulay request failed: {exc}"}), 502

    CURRENT_SPECIES_CODE = round_data["speciesCode"]

    if len(ACTIVE_ROUNDS) >= MAX_ACTIVE_ROUNDS:
        oldest_key = next(iter(ACTIVE_ROUNDS))
        ACTIVE_ROUNDS.pop(oldest_key, None)

    round_id = uuid.uuid4().hex
    ACTIVE_ROUNDS[round_id] = round_data
    return jsonify({
        "roundId": round_id,
        "mediaType": round_data["asset"]["mediaType"],
        "mediaUrl": f"/api/media/{round_id}",
        "bufferedReady": remaining_buffered,
    })


@app.route("/api/quiz/skip-image", methods=["POST"])
def skip_image():
    round_id = (request.json or {}).get("roundId")
    rnd = ACTIVE_ROUNDS.get(round_id)
    if not rnd:
        return jsonify({"error": "Round not found"}), 404

    candidates = rnd.get("candidateAssets") or []
    if len(candidates) <= 1:
        return jsonify({
            "error": "No other matching images are available for this species with the current filters."
        }), 404

    seen = rnd.setdefault("seenAssetIds", [rnd["asset"]["assetId"]])
    unseen = [a for a in candidates if a["assetId"] not in seen]
    if not unseen:
        current_id = rnd["asset"]["assetId"]
        seen.clear()
        seen.append(current_id)
        unseen = [a for a in candidates if a["assetId"] != current_id]

    if not unseen:
        return jsonify({
            "error": "No other matching images are available for this species with the current filters."
        }), 404

    chosen = _choose_working_asset(unseen)
    rnd["asset"] = chosen
    seen.append(chosen["assetId"])

    return jsonify({
        "roundId": round_id,
        "mediaType": chosen["mediaType"],
        "mediaUrl": f"/api/media/{round_id}?v={uuid.uuid4().hex[:8]}",
    })


@app.route("/api/media/<round_id>")
def proxy_media(round_id: str):
    """Serve photo/audio/video from local RAM cache first (with Range support), falling back to Cornell CDN."""
    rnd = ACTIVE_ROUNDS.get(round_id)
    if not rnd:
        return Response("Round not found", status=404)

    asset_id = str(rnd["asset"]["assetId"])
    mtype = rnd["asset"].get("mediaType") or "photo"

    # 1. Serve instantly from prefetched RAM cache (supports HTTP 206 Range for Safari/Chrome audio & video)
    cached = MEDIA_CACHE.get(asset_id, mtype)
    if cached is not None:
        raw_bytes, ctype = cached
        total_len = len(raw_bytes)
        range_hdr = request.headers.get("Range")
        if range_hdr:
            parsed = _parse_http_range(range_hdr, total_len)
            if parsed is None:
                return Response(
                    status=416,
                    headers={"Content-Range": f"bytes */{total_len}", "Cache-Control": "no-store"},
                )
            start, end = parsed
            chunk = raw_bytes[start : end + 1]
            return Response(
                chunk,
                status=206,
                content_type=ctype,
                headers={
                    "Cache-Control": "no-store",
                    "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes {start}-{end}/{total_len}",
                },
            )
        return Response(
            raw_bytes,
            status=200,
            content_type=ctype,
            headers={"Cache-Control": "no-store", "Accept-Ranges": "bytes"},
        )

    # 2. Fallback: fetch from Cornell CDN directly (e.g., >8 MB video or cache eviction)
    if mtype == "audio":
        suffixes = ["audio", ""]
    elif mtype == "video":
        suffixes = ["video", ""]
    else:
        suffixes = ["1200", "large", "640", ""]

    req_headers = {"User-Agent": DESKTOP_UA}
    if "Range" in request.headers:
        req_headers["Range"] = request.headers["Range"]

    last_resp = None
    for suffix in suffixes:
        url = f"{CDN_BASE}/{asset_id}/{suffix}" if suffix else f"{CDN_BASE}/{asset_id}"
        try:
            upstream = requests.get(url, headers=req_headers, timeout=25)
            last_resp = upstream
            if upstream.status_code in (200, 206) and len(upstream.content) > 200:
                ctype = upstream.headers.get("Content-Type", "application/octet-stream")
                if upstream.status_code == 200 and len(upstream.content) <= MAX_CACHED_MEDIA_ITEM_BYTES:
                    MEDIA_CACHE.put(asset_id, mtype, upstream.content, ctype)
                resp_headers = {"Cache-Control": "no-store"}
                for h in ("Content-Range", "Accept-Ranges"):
                    if h in upstream.headers:
                        resp_headers[h] = upstream.headers[h]
                return Response(
                    upstream.content,
                    status=upstream.status_code,
                    content_type=ctype,
                    headers=resp_headers,
                )
        except requests.RequestException:
            continue

    status = last_resp.status_code if last_resp is not None else 502
    return Response(f"Failed to fetch asset ML{asset_id} from Cornell CDN.", status=status)


@app.route("/api/quiz/hint", methods=["POST"])
def get_hint():
    round_id = (request.json or {}).get("roundId")
    rnd = ACTIVE_ROUNDS.get(round_id)
    if not rnd:
        return jsonify({"error": "Round not found"}), 404

    rnd["hintLevel"] = min(rnd.get("hintLevel", 0) + 1, 3)
    level = rnd["hintLevel"]
    sp = rnd["species"]
    asset = rnd["asset"]

    parts = [f"Order: {sp.get('order', 'Unknown')} | Family: {sp.get('familyComName', 'Unknown')}"]
    if level >= 2:
        masked = " ".join(w[0] + "_" * (len(w) - 1) for w in sp["comName"].split())
        parts.append(f"Pattern: {masked}")
    if level >= 3:
        loc = asset.get("location") or "Location unavailable"
        dt = asset.get("obsDate") or "Date unavailable"
        parts.append(f"Observed: {loc} ({dt})")

    return jsonify({"hint": "  •  ".join(parts), "level": level})


@app.route("/api/quiz/guess", methods=["POST"])
def check_guess():
    load_taxonomy()
    body = request.json or {}
    round_id = body.get("roundId")
    raw_guess = body.get("guess", "")
    reveal = bool(body.get("reveal", False))

    rnd = ACTIVE_ROUNDS.get(round_id)
    if not rnd:
        return jsonify({"error": "Round not found"}), 404

    sp = rnd["species"]
    asset = rnd["asset"]

    is_correct = False
    match_kind = ""
    if raw_guess and not reveal:
        is_correct, match_kind = evaluate_guess(
            raw_guess,
            sp,
            active_list_codes=rnd.get("activeCodes"),
        )

    result = {"correct": is_correct, "matchKind": match_kind}
    if is_correct or reveal:
        result["answer"] = {
            "comName": sp["comName"],
            "sciName": sp["sciName"],
            "family": sp.get("familyComName", ""),
            "speciesCode": sp["speciesCode"],
            "photographer": asset["photographer"],
            "location": asset["location"],
            "obsDate": asset["obsDate"],
            "macaulayUrl": f"https://macaulaylibrary.org/asset/{asset['assetId']}",
        }
    return jsonify(result)


# ---------------------------------------------------------------------------
# Single-Instance Startup, Port Selection & Cross-Platform Error Popups
# ---------------------------------------------------------------------------

def _disable_windows_quick_edit() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-10)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, (mode.value & ~0x0040) | 0x0080)
    except Exception:
        pass


def _show_error_dialog(message: str) -> None:
    try:
        if os.name == "nt":
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, message[:1000], "Local Bird ID Error", 0x10)
        elif sys.platform == "darwin":
            safe = message[:600].replace("\\", "\\\\").replace('"', '\\"')
            subprocess.run(
                ["osascript", "-e", f'display dialog "{safe}" with title "Local Bird ID Error" buttons {{"OK"}} default button "OK"'],
                check=False,
            )
    except Exception:
        pass


def _find_running_instance_port() -> int | None:
    candidates: list[int] = []
    if PORT_FILE.exists():
        try:
            candidates.append(int(PORT_FILE.read_text(encoding="utf-8").strip()))
        except Exception:
            pass
    env_port = os.getenv("PORT", "").strip()
    if env_port.isdigit():
        candidates.append(int(env_port))
    candidates.append(DEFAULT_PORT)

    for port in dict.fromkeys(candidates):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=0.6) as resp:
                if resp.status == 200:
                    payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
                    if payload.get("app") == "local-bird-id":
                        return port
        except Exception:
            continue
    return None


def _pick_free_port(preferred: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _open_browser_when_ready(port: int) -> None:
    url = f"http://127.0.0.1:{port}"
    for _ in range(60):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                webbrowser.open(url)
                return
        except OSError:
            time.sleep(0.25)


def run_server() -> None:
    global ACTIVE_PORT
    _disable_windows_quick_edit()
    _seed_bundled_taxonomy()
    _load_search_cache()

    existing_port = _find_running_instance_port()
    if existing_port is not None:
        logging.info("Local Bird ID is already running on port %s; opening browser.", existing_port)
        if os.getenv("NO_BROWSER", "").strip() != "1":
            webbrowser.open(f"http://127.0.0.1:{existing_port}")
        return

    env_port = os.getenv("PORT", "").strip()
    preferred = int(env_port) if env_port.isdigit() else DEFAULT_PORT
    ACTIVE_PORT = _pick_free_port(preferred)
    try:
        PORT_FILE.write_text(str(ACTIVE_PORT), encoding="utf-8")
    except Exception:
        pass

    if os.getenv("NO_BROWSER", "").strip() != "1":
        threading.Thread(target=_open_browser_when_ready, args=(ACTIVE_PORT,), daemon=True).start()

    logging.info("Starting Local Bird ID on http://127.0.0.1:%s (data: %s)", ACTIVE_PORT, DATA_DIR)
    try:
        from waitress import serve
        print(f"Local Bird ID running at http://127.0.0.1:{ACTIVE_PORT} (Waitress)")
        serve(app, host="127.0.0.1", port=ACTIVE_PORT, threads=8)
    except ImportError:
        print(f"Local Bird ID running at http://127.0.0.1:{ACTIVE_PORT} (Flask)")
        app.run(host="127.0.0.1", port=ACTIVE_PORT, debug=False, use_reloader=False, threaded=True)


if __name__ == "__main__":
    try:
        run_server()
    except Exception as exc:
        logging.exception("Fatal startup error")
        _show_error_dialog(f"Local Bird ID failed to start:\n\n{exc}\n\nSee log: {LOG_FILE}")
        raise SystemExit(1)
