import json
import base64
import html
import random
import re
from dataclasses import dataclass
from typing import Dict, List, Optional

import requests


PLAYLIST_API = "https://c.y.qq.com/qzone/fcg-bin/fcg_ucc_getcdinfo_byids_cp.fcg"
MUSICU_API = "https://u.y.qq.com/cgi-bin/musicu.fcg"

QQ_QUALITY_CANDIDATES = [
    ("M800", ".mp3", "320k MP3"),
    ("M500", ".mp3", "128k MP3"),
    ("C400", ".m4a", "AAC/M4A"),
]


@dataclass
class QQSong:
    title: str
    artist: str
    album: str
    song_mid: str
    media_mid: str
    source_url: Optional[str]
    page_url: str


def extract_playlist_id(text: str) -> str:
    value = text.strip()
    patterns = [
        r"[?&](?:id|disstid)=([0-9]+)",
        r"/playlist/([0-9]+)",
        r"/taoge\.html\?id=([0-9]+)",
        r"^([0-9]{5,})$",
    ]
    for pattern in patterns:
        match = re.search(pattern, value)
        if match:
            return match.group(1)
    raise ValueError("没有识别到 QQ 音乐歌单 ID，请粘贴歌单链接或纯数字 ID。")


def parse_cookie(cookie: str) -> Dict[str, str]:
    result: Dict[str, str] = {}
    for part in (cookie or "").split(";"):
        if "=" in part:
            key, value = part.split("=", 1)
            result[key.strip()] = value.strip()
    return result


def qq_playback_key(cookie: str) -> str:
    data = parse_cookie(cookie)
    return data.get("qm_keyst") or data.get("qqmusic_key") or data.get("music_key") or data.get("wxskey") or ""


def qq_uin(cookie: str) -> str:
    data = parse_cookie(cookie)
    raw = data.get("uin") or data.get("qqmusic_uin") or data.get("p_uin") or data.get("wxuin") or "0"
    digits = re.sub(r"\D", "", raw)
    return digits.lstrip("0") or "0"


def _headers(referer: str, cookie: str = "") -> Dict[str, str]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
        ),
        "Referer": referer,
    }
    if cookie:
        headers["Cookie"] = cookie
    return headers


def _strip_jsonp(raw: str) -> dict:
    raw = raw.strip()
    if raw.startswith("callback(") and raw.endswith(")"):
        raw = raw[len("callback(") : -1]
    if raw.startswith("jsonCallback(") and raw.endswith(")"):
        raw = raw[len("jsonCallback(") : -1]
    return json.loads(raw)


def _singer_names(song: dict) -> str:
    singers = song.get("singer") or []
    names = [s.get("name", "").strip() for s in singers if s.get("name")]
    return " / ".join(names) if names else "Unknown Artist"


def _song_mid(song: dict) -> str:
    return song.get("songmid") or song.get("mid") or str(song.get("songid") or "")


def _media_mid(song: dict) -> str:
    file_info = song.get("file") or {}
    return (
        song.get("strMediaMid")
        or song.get("media_mid")
        or file_info.get("media_mid")
        or file_info.get("strMediaMid")
        or _song_mid(song)
    )


def _preview_url(media_mid: str) -> Optional[str]:
    if not media_mid:
        return None
    guid = random.randint(10_000_000, 99_999_999)
    return f"https://isure.stream.qqmusic.qq.com/C400{media_mid}.m4a?guid={guid}&vkey=&uin=&fromtag=66"


def fetch_playlist(playlist_or_url: str, cookie: str = "") -> List[QQSong]:
    playlist_id = extract_playlist_id(playlist_or_url)
    params = {
        "type": "1",
        "json": "1",
        "utf8": "1",
        "onlysong": "0",
        "disstid": playlist_id,
        "format": "jsonp",
        "g_tk": "5381",
        "loginUin": qq_uin(cookie) if cookie else "0",
        "hostUin": "0",
        "inCharset": "utf8",
        "outCharset": "utf-8",
        "notice": "0",
        "platform": "yqq.json",
        "needNewCode": "0",
    }
    referer = f"https://y.qq.com/n/ryqq/playlist/{playlist_id}"
    response = requests.get(PLAYLIST_API, params=params, headers=_headers(referer, cookie), timeout=12)
    response.raise_for_status()
    payload = _strip_jsonp(response.text)
    cdlist = payload.get("cdlist") or []
    if not cdlist:
        message = payload.get("message") or "QQ 音乐没有返回歌单内容。"
        raise RuntimeError(message)

    result: List[QQSong] = []
    for song in cdlist[0].get("songlist") or []:
        mid = _song_mid(song)
        media_mid = _media_mid(song)
        title = song.get("songname") or song.get("name") or "Untitled"
        album = song.get("albumname") or song.get("album", {}).get("name", "")
        result.append(
            QQSong(
                title=title,
                artist=_singer_names(song),
                album=album,
                song_mid=mid,
                media_mid=media_mid,
                source_url=_preview_url(media_mid),
                page_url=f"https://y.qq.com/n/ryqq/songDetail/{mid}" if mid else "",
            )
        )
    return result


def resolve_song_url(song_mid: str, media_mid: str, cookie: str = "") -> Optional[str]:
    song_mid = (song_mid or "").strip()
    media_mid = (media_mid or song_mid).strip()
    if not song_mid:
        return None

    guid = str(random.randint(10_000_000, 99_999_999))
    uin = qq_uin(cookie)
    key = qq_playback_key(cookie)
    filenames = [f"{prefix}{media_mid}{ext}" for prefix, ext, _ in QQ_QUALITY_CANDIDATES]
    payload = {
        "comm": {"uin": uin, "format": "json", "ct": 19 if key else 24, "cv": 0},
        "req_0": {
            "module": "vkey.GetVkeyServer",
            "method": "CgiGetVkey",
            "param": {
                "guid": guid,
                "songmid": [song_mid for _ in filenames],
                "songtype": [0 for _ in filenames],
                "uin": uin,
                "loginflag": 1,
                "platform": "20",
                "filename": filenames,
            },
        },
    }
    if key:
        payload["comm"]["authst"] = key

    response = requests.post(
        MUSICU_API,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={**_headers("https://y.qq.com/", cookie), "Content-Type": "application/json"},
        timeout=12,
    )
    response.raise_for_status()
    data = response.json().get("req_0", {}).get("data", {})
    infos = data.get("midurlinfo") or []
    info = next((item for item in infos if item.get("purl")), None)
    if not info:
        return None
    sip = (data.get("sip") or ["https://ws.stream.qqmusic.qq.com/"])[0]
    return sip + info["purl"]


def _decode_lyric_text(value: str) -> str:
    raw = html.unescape(str(value or "").strip())
    if not raw:
        return ""
    compact = re.sub(r"\s+", "", raw)
    looks_base64 = len(compact) >= 8 and len(compact) % 4 == 0 and re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", compact)
    if looks_base64 and not raw.lstrip().startswith("["):
        try:
            decoded = base64.b64decode(compact).decode("utf-8-sig", errors="ignore")
            if decoded and ("[" in decoded or re.search(r"[\u4e00-\u9fff]", decoded)):
                raw = decoded
        except Exception:
            pass
    return html.unescape(raw).replace("\r\n", "\n").strip()


def fetch_lyric(song_mid: str, cookie: str = "") -> str:
    song_mid = (song_mid or "").strip()
    if not song_mid:
        return ""

    payload = {
        "comm": {"ct": 24, "cv": 0},
        "lyric": {
            "module": "music.musichallSong.PlayLyricInfo",
            "method": "GetPlayLyricInfo",
            "param": {"songMID": song_mid},
        },
    }
    try:
        response = requests.post(
            MUSICU_API,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={**_headers("https://y.qq.com/", cookie), "Content-Type": "application/json"},
            timeout=12,
        )
        response.raise_for_status()
        data = response.json().get("lyric", {}).get("data", {})
        lyric = _decode_lyric_text(data.get("lyric", ""))
        if lyric:
            return lyric
    except Exception:
        pass

    params = {
        "songmid": song_mid,
        "songtype": "0",
        "format": "json",
        "nobase64": "1",
        "g_tk": "5381",
        "loginUin": qq_uin(cookie) if cookie else "0",
        "hostUin": "0",
        "inCharset": "utf8",
        "outCharset": "utf-8",
        "notice": "0",
        "platform": "yqq.json",
        "needNewCode": "0",
    }
    response = requests.get(
        "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg",
        params=params,
        headers=_headers("https://y.qq.com/portal/player.html", cookie),
        timeout=12,
    )
    response.raise_for_status()
    return _decode_lyric_text(response.json().get("lyric", ""))
