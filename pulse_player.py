import math
import shutil
import tempfile
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog
import tkinter as tk
from tkinter import ttk
from typing import List, Optional, Tuple

import numpy as np
import requests
from mutagen import File as MutagenFile

try:
    import pygame
except ImportError:  # pragma: no cover
    pygame = None

from qq_music import QQSong, fetch_lyric, fetch_playlist, qq_playback_key, resolve_song_url


AUDIO_TYPES = (("音频文件", "*.mp3 *.wav *.ogg *.flac *.m4a"), ("所有文件", "*.*"))
LRC_TYPES = (("LRC 歌词", "*.lrc"), ("所有文件", "*.*"))


@dataclass
class Track:
    title: str
    artist: str = ""
    source: str = ""
    lyric_path: str = ""
    is_remote: bool = False
    page_url: str = ""
    provider: str = "local"
    song_mid: str = ""
    media_mid: str = ""

    @property
    def display(self) -> str:
        return f"{self.artist} - {self.title}" if self.artist else self.title


class Lyrics:
    def __init__(self) -> None:
        self.lines: List[Tuple[float, str]] = []

    def load(self, path: str) -> None:
        with open(path, "r", encoding="utf-8-sig", errors="ignore") as handle:
            self.load_text(handle.read())

    def load_text(self, content: str) -> None:
        import re

        parsed: List[Tuple[float, str]] = []
        for raw in content.splitlines():
            stamps = re.findall(r"\[(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?\]", raw)
            text = raw.split("]", maxsplit=raw.count("]"))[-1].strip()
            for minute, second, fraction in stamps:
                total = int(minute) * 60 + int(second) + float(f"0.{fraction or '0'}")
                if text:
                    parsed.append((total, text))
        self.lines = sorted(parsed, key=lambda item: item[0])

    def current_index(self, position: float) -> int:
        active = -1
        for index, (stamp, _) in enumerate(self.lines):
            if stamp <= position + 0.25:
                active = index
            else:
                break
        return active


class PulsePlayer(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("PulsePlayer")
        self.geometry("1180x760")
        self.minsize(980, 650)
        self.configure(bg="#080b10")

        self.library: List[Track] = []
        self.playlist: List[Track] = []
        self.current_index = -1
        self.current_source = ""
        self.current_started_at = 0.0
        self.paused_at = 0.0
        self.is_paused = False
        self.track_duration = 0.0
        self.is_dragging_progress = False
        self.lyrics = Lyrics()
        self.active_lyric_index = -2
        self.waveform: Optional[np.ndarray] = None
        self.qq_cookie = ""
        self.cache_dir = Path(tempfile.gettempdir()) / "pulse_player_cache"
        self.cache_dir.mkdir(exist_ok=True)

        self._require_pygame()
        self._build_style()
        self._build_ui()
        self._tick()

    def _require_pygame(self) -> None:
        if pygame is None:
            raise RuntimeError("缺少 pygame，请先执行：pip install -r requirements.txt")
        pygame.mixer.init()
        pygame.mixer.music.set_volume(0.65)

    def _build_style(self) -> None:
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure(".", background="#080b10", foreground="#edf6f9", fieldbackground="#111821")
        style.configure("Shell.TFrame", background="#080b10")
        style.configure("Panel.TFrame", background="#111821")
        style.configure("TButton", padding=8, background="#17232e", foreground="#edf6f9", borderwidth=0)
        style.map("TButton", background=[("active", "#244454")])
        style.configure("Accent.TButton", padding=9, background="#14c8b8", foreground="#041013")
        style.map("Accent.TButton", background=[("active", "#70eadc")])
        style.configure("TLabel", background="#080b10", foreground="#edf6f9")
        style.configure("Muted.TLabel", background="#080b10", foreground="#8e9ba6")
        style.configure("Panel.TLabel", background="#111821", foreground="#edf6f9")
        style.configure("Horizontal.TScale", background="#080b10")
        style.configure("Horizontal.TProgressbar", troughcolor="#18222c", background="#14c8b8")

    def _build_ui(self) -> None:
        shell = ttk.Frame(self, style="Shell.TFrame", padding=18)
        shell.pack(fill=tk.BOTH, expand=True)
        shell.columnconfigure(1, weight=1)
        shell.rowconfigure(1, weight=1)

        header = ttk.Frame(shell, style="Shell.TFrame")
        header.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 14))
        ttk.Label(header, text="PulsePlayer", font=("Segoe UI", 26, "bold")).pack(side=tk.LEFT)
        ttk.Label(header, text="  inspired by Mineradio", style="Muted.TLabel", font=("Segoe UI", 10)).pack(side=tk.LEFT, padx=8)
        ttk.Button(header, text="QQ Cookie", command=self.set_qq_cookie).pack(side=tk.RIGHT)

        left = ttk.Frame(shell, style="Panel.TFrame", padding=14)
        left.grid(row=1, column=0, sticky="nsew", padx=(0, 14))
        left.columnconfigure(0, weight=1)
        ttk.Label(left, text="音乐空间", style="Panel.TLabel", font=("Microsoft YaHei UI", 14, "bold")).grid(row=0, column=0, sticky="w")
        tiles = [
            ("天气电台", "根据天气 mood 组织播放队列", self.station_weather),
            ("每日推荐", "从当前曲库生成今日推荐", self.station_daily),
            ("私人电台", "随机播放当前歌单", self.station_private),
            ("本地曲库", "导入本地音乐文件", self.add_files),
        ]
        for row, (title, subtitle, command) in enumerate(tiles, start=1):
            tk.Button(
                left,
                text=f"{title}\n{subtitle}",
                command=command,
                justify=tk.LEFT,
                anchor="w",
                bg="#14202a",
                fg="#edf6f9",
                activebackground="#1f3845",
                activeforeground="#ffffff",
                relief=tk.FLAT,
                padx=12,
                pady=10,
                font=("Microsoft YaHei UI", 10),
            ).grid(row=row, column=0, sticky="ew", pady=(10, 0))

        ttk.Separator(left).grid(row=5, column=0, sticky="ew", pady=14)
        ttk.Button(left, text="导入文件夹", command=self.add_folder).grid(row=6, column=0, sticky="ew", pady=(0, 8))
        ttk.Button(left, text="导入 QQ 音乐歌单", style="Accent.TButton", command=self.import_qq_playlist).grid(row=7, column=0, sticky="ew")
        ttk.Button(left, text="绑定当前歌词", command=self.attach_lyrics).grid(row=8, column=0, sticky="ew", pady=(8, 0))
        ttk.Label(left, text="QQ 播放遵守平台授权；Cookie 仅保存在本次运行内存中。", style="Panel.TLabel", wraplength=210).grid(row=9, column=0, sticky="ew", pady=(18, 0))

        stage = ttk.Frame(shell, style="Shell.TFrame")
        stage.grid(row=1, column=1, sticky="nsew", padx=(0, 14))
        stage.rowconfigure(2, weight=1)
        stage.columnconfigure(0, weight=1)
        self.now_label = ttk.Label(stage, text="未播放", font=("Microsoft YaHei UI", 20, "bold"))
        self.now_label.grid(row=0, column=0, sticky="w")
        self.status_label = ttk.Label(stage, text="导入歌曲或 QQ 音乐歌单开始。", style="Muted.TLabel")
        self.status_label.grid(row=1, column=0, sticky="w", pady=(4, 12))

        self.canvas = tk.Canvas(stage, height=300, bg="#05080d", highlightthickness=0)
        self.canvas.grid(row=2, column=0, sticky="nsew")

        self.lyric_box = tk.Text(
            stage,
            height=8,
            bg="#080b10",
            fg="#8e9ba6",
            insertbackground="#edf6f9",
            borderwidth=0,
            font=("Microsoft YaHei UI", 14),
            wrap=tk.WORD,
        )
        self.lyric_box.grid(row=3, column=0, sticky="ew", pady=(14, 8))
        self.lyric_box.tag_configure("active", foreground="#14c8b8", font=("Microsoft YaHei UI", 17, "bold"))
        self.lyric_box.configure(state=tk.DISABLED)

        controls = ttk.Frame(stage, style="Shell.TFrame")
        controls.grid(row=4, column=0, sticky="ew")
        ttk.Button(controls, text="上一首", command=self.previous_track).pack(side=tk.LEFT, padx=(0, 8))
        self.play_pause_btn = ttk.Button(controls, text="播放", style="Accent.TButton", command=self.toggle_play_pause)
        self.play_pause_btn.pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(controls, text="下一首", command=self.next_track).pack(side=tk.LEFT, padx=(0, 18))
        ttk.Label(controls, text="音量").pack(side=tk.LEFT, padx=(8, 4))
        self.volume = tk.DoubleVar(value=65)
        ttk.Scale(controls, from_=0, to=100, variable=self.volume, command=self.set_volume).pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.progress_canvas = tk.Canvas(stage, height=42, bg="#080b10", highlightthickness=0, cursor="hand2")
        self.progress_canvas.grid(row=5, column=0, sticky="ew", pady=(12, 0))
        self.progress_canvas.bind("<Button-1>", self._on_progress_seek)
        self.progress_canvas.bind("<B1-Motion>", self._on_progress_seek)
        self.progress_canvas.bind("<ButtonRelease-1>", self._on_progress_release)

        right = ttk.Frame(shell, style="Panel.TFrame", padding=14)
        right.grid(row=1, column=2, sticky="nsew")
        right.rowconfigure(1, weight=1)
        right.rowconfigure(4, weight=1)
        ttk.Label(right, text="导入曲库", style="Panel.TLabel", font=("Microsoft YaHei UI", 14, "bold")).grid(row=0, column=0, sticky="w")
        self.library_listbox = tk.Listbox(
            right,
            width=34,
            height=10,
            bg="#0d141c",
            fg="#edf6f9",
            selectbackground="#e7b85a",
            selectforeground="#041013",
            activestyle="none",
            borderwidth=0,
            highlightthickness=1,
            highlightbackground="#20303d",
            font=("Microsoft YaHei UI", 10),
        )
        self.library_listbox.grid(row=1, column=0, sticky="nsew", pady=(10, 8))
        self.library_listbox.bind("<Double-Button-1>", lambda _: self.add_library_selected_to_queue(play=True))

        library_actions = ttk.Frame(right, style="Panel.TFrame")
        library_actions.grid(row=2, column=0, sticky="ew", pady=(0, 12))
        ttk.Button(library_actions, text="加入队列", command=self.add_library_selected_to_queue).pack(side=tk.LEFT)
        ttk.Button(library_actions, text="全部加入", command=self.add_all_library_to_queue).pack(side=tk.RIGHT)

        ttk.Label(right, text="当前播放队列", style="Panel.TLabel", font=("Microsoft YaHei UI", 14, "bold")).grid(row=3, column=0, sticky="w")
        self.listbox = tk.Listbox(
            right,
            width=34,
            bg="#0d141c",
            fg="#edf6f9",
            selectbackground="#14c8b8",
            selectforeground="#041013",
            activestyle="none",
            borderwidth=0,
            highlightthickness=1,
            highlightbackground="#20303d",
            font=("Microsoft YaHei UI", 10),
        )
        self.listbox.grid(row=4, column=0, sticky="nsew", pady=(10, 10))
        self.listbox.bind("<Double-Button-1>", lambda _: self.play_selected())
        footer = ttk.Frame(right, style="Panel.TFrame")
        footer.grid(row=5, column=0, sticky="ew")
        ttk.Button(footer, text="移除", command=self.remove_selected).pack(side=tk.LEFT)
        ttk.Button(footer, text="清空", command=self.clear_playlist).pack(side=tk.RIGHT)

    def set_qq_cookie(self) -> None:
        cookie = simpledialog.askstring("QQ 音乐 Cookie", "粘贴从 QQ 音乐网页版获取的 Cookie：", parent=self)
        if cookie is None:
            return
        self.qq_cookie = cookie.strip()
        ready = bool(qq_playback_key(self.qq_cookie))
        self.status_label.configure(text="已设置 QQ Cookie，播放授权已就绪。" if ready else "已设置 QQ Cookie，但未检测到播放票据。")

    def add_files(self) -> None:
        for file in filedialog.askopenfilenames(title="选择音频文件", filetypes=AUDIO_TYPES):
            self._add_local_track(file)

    def add_folder(self) -> None:
        folder = filedialog.askdirectory(title="选择音乐文件夹")
        if not folder:
            return
        for path in Path(folder).rglob("*"):
            if path.suffix.lower() in {".mp3", ".wav", ".ogg", ".flac", ".m4a"}:
                self._add_local_track(str(path))

    def _add_local_track(self, path: str) -> None:
        lyric = str(Path(path).with_suffix(".lrc"))
        self._append_library_track(
            Track(title=Path(path).stem, source=path, lyric_path=lyric if Path(lyric).exists() else ""),
            auto_queue=True,
        )

    def import_qq_playlist(self) -> None:
        value = simpledialog.askstring("导入 QQ 音乐歌单", "粘贴 QQ 音乐歌单链接或歌单 ID：", parent=self)
        if not value:
            return
        self.status_label.configure(text="正在获取 QQ 音乐歌单...")
        threading.Thread(target=self._fetch_qq_playlist, args=(value,), daemon=True).start()

    def _fetch_qq_playlist(self, value: str) -> None:
        try:
            songs = fetch_playlist(value, self.qq_cookie)
            self.after(0, lambda: self._append_qq_songs(songs))
        except Exception as exc:
            self.after(0, lambda: messagebox.showerror("导入失败", str(exc)))
            self.after(0, lambda: self.status_label.configure(text="QQ 歌单导入失败。"))

    def _append_qq_songs(self, songs: List[QQSong]) -> None:
        for song in songs:
            self._append_library_track(
                Track(
                    title=song.title,
                    artist=song.artist,
                    source=song.source_url or "",
                    is_remote=True,
                    page_url=song.page_url,
                    provider="qq",
                    song_mid=song.song_mid,
                    media_mid=song.media_mid,
                )
            )
        self.status_label.configure(text=f"已导入 {len(songs)} 首 QQ 音乐歌曲到曲库。双击曲库歌曲可加入队列并播放。")

    def _append_library_track(self, track: Track, auto_queue: bool = False) -> None:
        self.library.append(track)
        source = "QQ" if track.provider == "qq" else "本地"
        self.library_listbox.insert(tk.END, f"[{source}] {track.display}")
        if auto_queue:
            self._append_queue_track(track)

    def _append_queue_track(self, track: Track) -> None:
        self.playlist.append(track)
        source = "QQ" if track.provider == "qq" else "本地"
        self.listbox.insert(tk.END, f"[{source}] {track.display}")

    def add_library_selected_to_queue(self, play: bool = False) -> None:
        index = self._selected_library_index()
        if index is None:
            return
        self._append_queue_track(self.library[index])
        new_index = len(self.playlist) - 1
        self.listbox.selection_clear(0, tk.END)
        self.listbox.selection_set(new_index)
        self.listbox.see(new_index)
        self.status_label.configure(text="已加入当前播放队列。")
        if play:
            self.play_track(new_index)

    def add_all_library_to_queue(self) -> None:
        for track in self.library:
            self._append_queue_track(track)
        self.status_label.configure(text=f"已将 {len(self.library)} 首曲库歌曲加入播放队列。")

    def attach_lyrics(self) -> None:
        index = self._selected_index()
        if index is None:
            return
        path = filedialog.askopenfilename(title="选择 LRC 歌词", filetypes=LRC_TYPES)
        if path:
            self.playlist[index].lyric_path = path
            if index == self.current_index:
                self._load_lyrics(path)

    def remove_selected(self) -> None:
        index = self._selected_index()
        if index is None:
            return
        del self.playlist[index]
        self.listbox.delete(index)
        if index == self.current_index:
            pygame.mixer.music.stop()
            self.current_index = -1
            self.current_source = ""
            self.track_duration = 0.0
            self.is_paused = False
            self.active_lyric_index = -2
            self.play_pause_btn.configure(text="播放")
            self.now_label.configure(text="未播放")
        elif index < self.current_index:
            self.current_index -= 1

    def clear_playlist(self) -> None:
        pygame.mixer.music.stop()
        self.playlist.clear()
        self.listbox.delete(0, tk.END)
        self.current_index = -1
        self.current_source = ""
        self.track_duration = 0.0
        self.is_paused = False
        self.active_lyric_index = -2
        self.lyrics = Lyrics()
        self._render_lyrics(-1, force=True)
        self.play_pause_btn.configure(text="播放")
        self.now_label.configure(text="未播放")

    def station_weather(self) -> None:
        self._ensure_queue_from_library()
        self.status_label.configure(text="天气电台已就绪：课程版使用当前曲库生成 mood 播放。")
        self.station_private()

    def station_daily(self) -> None:
        self._ensure_queue_from_library()
        if self.playlist:
            self.status_label.configure(text=f"每日推荐已从当前曲库整理 {min(8, len(self.playlist))} 首。")
            self.play_track(0)

    def station_private(self) -> None:
        self._ensure_queue_from_library()
        if self.playlist:
            import random

            self.play_track(random.randrange(len(self.playlist)))

    def _ensure_queue_from_library(self) -> None:
        if not self.playlist and self.library:
            for track in self.library:
                self._append_queue_track(track)

    def play_selected(self) -> None:
        index = self._selected_index()
        if index is None:
            index = 0 if self.playlist else None
        if index is not None:
            self.play_track(index)

    def toggle_play_pause(self) -> None:
        if self.current_index < 0:
            self.play_selected()
        elif self.is_paused:
            self.resume()
        else:
            self.pause()

    def play_track(self, index: int) -> None:
        if not (0 <= index < len(self.playlist)):
            return
        track = self.playlist[index]
        try:
            source = self._prepare_source(track)
            pygame.mixer.music.load(source)
            pygame.mixer.music.play()
        except Exception as exc:
            messagebox.showerror("播放失败", f"{track.display}\n\n{exc}")
            return

        self.current_index = index
        self.current_source = source
        self.track_duration = self._audio_duration(source)
        self.current_started_at = time.monotonic()
        self.paused_at = 0.0
        self.is_paused = False
        self.play_pause_btn.configure(text="暂停")
        self.listbox.selection_clear(0, tk.END)
        self.listbox.selection_set(index)
        self.listbox.see(index)
        self.now_label.configure(text=track.display)
        self.status_label.configure(text=track.page_url or track.source)
        self._load_track_lyrics(track)
        self.waveform = self._build_waveform(source)
        self._draw_stage()

    def _prepare_source(self, track: Track) -> str:
        if not track.source and track.provider != "qq":
            raise RuntimeError("这首歌没有可播放地址。")
        if track.provider == "qq":
            resolved = resolve_song_url(track.song_mid, track.media_mid, self.qq_cookie)
            url = resolved or track.source
            if not url:
                raise RuntimeError("QQ 音乐没有返回可播放音频，可能需要登录、会员权限或有效播放授权。")
            try:
                return self._download_remote(track, url)
            except requests.HTTPError as exc:
                status = exc.response.status_code if exc.response is not None else ""
                if status in (401, 403):
                    raise RuntimeError(
                        "QQ 音乐拒绝了当前播放地址。请点击右上角“QQ Cookie”，粘贴你自己的 QQ 音乐网页 Cookie 后重试；"
                        "如果仍失败，说明该歌曲需要会员、购买权限或当前版权不可播放。"
                    ) from exc
                raise
        if track.is_remote:
            return self._download_remote(track, track.source)
        return track.source

    def _download_remote(self, track: Track, url: str) -> str:
        suffix = ".m4a" if ".m4a" in url.lower() else ".mp3"
        target = self.cache_dir / f"{safe_name(track.display)}{suffix}"
        if target.exists() and target.stat().st_size > 1024:
            return str(target)
        with requests.get(url, stream=True, timeout=20) as response:
            response.raise_for_status()
            content_type = response.headers.get("content-type", "")
            if "audio" not in content_type and "octet-stream" not in content_type:
                raise RuntimeError("服务器没有返回音频内容。")
            with open(target, "wb") as handle:
                shutil.copyfileobj(response.raw, handle)
        return str(target)

    def previous_track(self) -> None:
        if self.playlist:
            self.play_track((self.current_index - 1) % len(self.playlist))

    def next_track(self) -> None:
        if self.playlist:
            self.play_track((self.current_index + 1) % len(self.playlist))

    def pause(self) -> None:
        if self.current_index >= 0 and not self.is_paused:
            pygame.mixer.music.pause()
            self.paused_at = self.position()
            self.is_paused = True
            self.play_pause_btn.configure(text="继续")

    def resume(self) -> None:
        if self.current_index >= 0 and self.is_paused:
            pygame.mixer.music.unpause()
            self.current_started_at = time.monotonic() - self.paused_at
            self.is_paused = False
            self.play_pause_btn.configure(text="暂停")

    def set_volume(self, _: str = "") -> None:
        pygame.mixer.music.set_volume(self.volume.get() / 100)

    def position(self) -> float:
        if self.current_index < 0:
            return 0.0
        pos = self.paused_at if self.is_paused else max(0.0, time.monotonic() - self.current_started_at)
        return min(pos, self.track_duration) if self.track_duration > 0 else pos

    def _audio_duration(self, source: str) -> float:
        path = Path(source)
        if not path.exists():
            return 0.0
        try:
            audio = MutagenFile(str(path))
            if audio is not None and audio.info is not None and getattr(audio.info, "length", 0):
                return float(audio.info.length)
        except Exception:
            pass
        if path.suffix.lower() == ".wav":
            try:
                with wave.open(str(path), "rb") as wav:
                    return wav.getnframes() / float(wav.getframerate() or 1)
            except Exception:
                pass
        try:
            sound = pygame.mixer.Sound(source)
            return float(sound.get_length())
        except Exception:
            return 0.0

    def _on_progress_seek(self, event) -> None:
        self.is_dragging_progress = True
        self._seek_by_event(event)

    def _on_progress_release(self, event) -> None:
        self._seek_by_event(event)
        self.is_dragging_progress = False

    def _seek_by_event(self, event) -> None:
        if self.current_index < 0 or not self.current_source or self.track_duration <= 0:
            self.status_label.configure(text="当前歌曲暂时无法获取总时长，不能点击跳转。")
            return
        width = max(self.progress_canvas.winfo_width(), 1)
        padding = 64
        track_width = max(width - padding * 2, 1)
        ratio = min(max((event.x - padding) / track_width, 0.0), 1.0)
        self.seek_to(self.track_duration * ratio)

    def seek_to(self, seconds: float) -> None:
        if self.current_index < 0 or not self.current_source:
            return
        seconds = max(0.0, min(seconds, self.track_duration if self.track_duration else seconds))
        was_paused = self.is_paused
        try:
            pygame.mixer.music.load(self.current_source)
            pygame.mixer.music.play(start=seconds)
            self.current_started_at = time.monotonic() - seconds
            self.paused_at = seconds
            if was_paused:
                pygame.mixer.music.pause()
                self.is_paused = True
            else:
                self.is_paused = False
            self._render_lyrics(self.lyrics.current_index(seconds), force=True)
        except Exception as exc:
            self.status_label.configure(text=f"当前音频格式不支持精确跳转：{exc}")

    def _format_time(self, seconds: float) -> str:
        seconds = max(0, int(seconds))
        return f"{seconds // 60:02d}:{seconds % 60:02d}"

    def _load_lyrics(self, path: str) -> None:
        self.lyrics = Lyrics()
        self.active_lyric_index = -2
        if path and Path(path).exists():
            try:
                self.lyrics.load(path)
            except Exception as exc:
                self.status_label.configure(text=f"歌词加载失败：{exc}")
        self._render_lyrics(-1, force=True)

    def _load_track_lyrics(self, track: Track) -> None:
        self.lyrics = Lyrics()
        self.active_lyric_index = -2
        if track.lyric_path and Path(track.lyric_path).exists():
            try:
                self.lyrics.load(track.lyric_path)
                self._render_lyrics(-1, force=True)
                return
            except Exception as exc:
                self.status_label.configure(text=f"本地歌词加载失败：{exc}")

        if track.provider == "qq" and track.song_mid:
            try:
                lyric_text = fetch_lyric(track.song_mid, self.qq_cookie)
                if lyric_text:
                    self.lyrics.load_text(lyric_text)
                    if self.lyrics.lines:
                        self.status_label.configure(text="已自动加载 QQ 音乐歌词。")
                    else:
                        self.status_label.configure(text="QQ 音乐返回了歌词，但没有标准时间轴。")
                else:
                    self.status_label.configure(text="QQ 音乐没有返回这首歌的歌词。")
            except Exception as exc:
                self.status_label.configure(text=f"QQ 歌词加载失败：{exc}")
        self._render_lyrics(-1, force=True)

    def _render_lyrics(self, active: int, force: bool = False) -> None:
        if not force and active == self.active_lyric_index:
            return
        self.active_lyric_index = active
        self.lyric_box.configure(state=tk.NORMAL)
        self.lyric_box.delete("1.0", tk.END)
        if not self.lyrics.lines:
            self.lyric_box.insert(tk.END, "暂无歌词。QQ 歌曲会在播放时自动尝试获取歌词，也可手动绑定 .lrc 文件。")
        else:
            for index, (_, text) in enumerate(self.lyrics.lines):
                tag = "active" if index == active else None
                self.lyric_box.insert(tk.END, text + "\n", tag)
                if index == active:
                    self.lyric_box.mark_set("active_line", f"{index + 1}.0")
            if active >= 0:
                self.lyric_box.see("active_line")
        self.lyric_box.configure(state=tk.DISABLED)

    def _build_waveform(self, source: str) -> Optional[np.ndarray]:
        path = Path(source)
        if path.suffix.lower() != ".wav":
            return None
        try:
            with wave.open(str(path), "rb") as wav:
                frames = wav.readframes(wav.getnframes())
                channels = wav.getnchannels()
                sample_width = wav.getsampwidth()
            data = np.frombuffer(frames, dtype=np.int16 if sample_width == 2 else np.uint8)
            if channels > 1:
                data = data.reshape(-1, channels).mean(axis=1)
            data = np.abs(data.astype(np.float32))
            chunks = np.array_split(data, 180)
            levels = np.array([chunk.mean() for chunk in chunks])
            return levels / max(levels.max(), 1)
        except Exception:
            return None

    def _draw_stage(self) -> None:
        self.canvas.delete("all")
        width = max(self.canvas.winfo_width(), 800)
        height = max(self.canvas.winfo_height(), 260)
        t = self.position()
        self.canvas.create_rectangle(0, 0, width, height, fill="#05080d", outline="")
        for step, color in enumerate(["#07141a", "#0b1d24", "#102a32", "#153944"]):
            inset = step * 32
            self.canvas.create_oval(
                -width * 0.22 + inset,
                height * 0.08 + inset * 0.2,
                width * 1.18 - inset,
                height * 1.35 - inset * 0.4,
                outline=color,
                width=2,
            )
        for i in range(90):
            drift = t * (8 + i % 7)
            x = (i * 41 + drift) % width
            y = height * (0.12 + 0.74 * ((math.sin(i * 1.37 + t * 0.12) + 1) / 2))
            r = 0.8 + (i % 5) * 0.36
            color = ["#1d5361", "#14c8b8", "#e7b85a", "#36516b"][i % 4]
            self.canvas.create_oval(x - r, y - r, x + r, y + r, fill=color, outline="")

        values = self.waveform.tolist() if self.waveform is not None else [
            0.16
            + 0.46 * abs(math.sin(t * 2.4 + i * 0.22))
            + 0.22 * abs(math.sin(t * 0.83 + i * 0.071))
            for i in range(156)
        ]
        center = height * 0.62
        span = width * 0.88
        left = (width - span) / 2
        step = span / max(len(values) - 1, 1)
        top_points = []
        bottom_points = []
        for i, value in enumerate(values):
            pulse = value * (0.88 + 0.12 * math.sin(t * 1.6 + i * 0.15))
            x = left + i * step
            half = max(8, pulse * height * 0.22)
            top_points.extend([x, center - half])
            bottom_points.extend([x, center + half * 0.78])
            if i % 3 == 0:
                color = "#14c8b8" if i % 2 else "#e7b85a"
                self.canvas.create_line(x, center - half * 0.74, x, center + half * 0.58, fill=color, width=1)
        for offset, color, line_width in [(10, "#12333b", 8), (4, "#1c5b65", 4), (0, "#14c8b8", 2)]:
            shifted_top = []
            shifted_bottom = []
            for idx, coord in enumerate(top_points):
                shifted_top.append(coord + (offset if idx % 2 else 0))
            for idx, coord in enumerate(bottom_points):
                shifted_bottom.append(coord - (offset if idx % 2 else 0))
            self.canvas.create_line(*shifted_top, fill=color, width=line_width, smooth=True, splinesteps=18)
            self.canvas.create_line(*shifted_bottom, fill=color, width=max(1, line_width - 1), smooth=True, splinesteps=18)
        progress = (self.position() / self.track_duration) if self.track_duration > 0 else 0.0
        needle_x = left + span * min(max(progress, 0.0), 1.0)
        self.canvas.create_line(needle_x, height * 0.28, needle_x, height * 0.9, fill="#f05d5e", width=2)
        self.canvas.create_oval(needle_x - 5, center - 5, needle_x + 5, center + 5, fill="#f05d5e", outline="")
        title = self.playlist[self.current_index].title if self.current_index >= 0 else "PulsePlayer"
        artist = self.playlist[self.current_index].artist if self.current_index >= 0 else "Mineradio-style lyric stage"
        self.canvas.create_text(width / 2, height * 0.19, text=title, fill="#edf6f9", font=("Segoe UI", 28, "bold"))
        self.canvas.create_text(width / 2, height * 0.30, text=artist, fill="#8e9ba6", font=("Segoe UI", 12))

    def _draw_progress(self) -> None:
        self.progress_canvas.delete("all")
        width = max(self.progress_canvas.winfo_width(), 480)
        height = max(self.progress_canvas.winfo_height(), 42)
        padding = 64
        y = height // 2
        pos = self.position()
        duration = self.track_duration
        ratio = min(max(pos / duration, 0.0), 1.0) if duration > 0 else 0.0
        x0 = padding
        x1 = width - padding
        knob_x = x0 + (x1 - x0) * ratio
        self.progress_canvas.create_text(6, y, text=self._format_time(pos), fill="#8e9ba6", anchor="w", font=("Segoe UI", 10))
        self.progress_canvas.create_text(width - 6, y, text=self._format_time(duration), fill="#8e9ba6", anchor="e", font=("Segoe UI", 10))
        self.progress_canvas.create_line(x0, y, x1, y, fill="#1d2a34", width=8, capstyle=tk.ROUND)
        self.progress_canvas.create_line(x0, y, knob_x, y, fill="#14c8b8", width=8, capstyle=tk.ROUND)
        self.progress_canvas.create_line(x0, y, knob_x, y, fill="#e7b85a", width=2, capstyle=tk.ROUND)
        self.progress_canvas.create_oval(knob_x - 7, y - 7, knob_x + 7, y + 7, fill="#edf6f9", outline="#14c8b8", width=2)
        if duration <= 0 and self.current_index >= 0:
            self.progress_canvas.create_text(width / 2, y, text="当前格式无法获取精确时长", fill="#5f6b75", font=("Microsoft YaHei UI", 10))

    def _tick(self) -> None:
        pos = self.position()
        if self.lyrics.lines:
            self._render_lyrics(self.lyrics.current_index(pos))
        self._draw_stage()
        self._draw_progress()
        if self.current_index >= 0 and not self.is_paused and not pygame.mixer.music.get_busy() and pos > 1.5:
            self.next_track()
        self.after(500, self._tick)

    def _selected_index(self) -> Optional[int]:
        selection = self.listbox.curselection()
        return int(selection[0]) if selection else None

    def _selected_library_index(self) -> Optional[int]:
        selection = self.library_listbox.curselection()
        return int(selection[0]) if selection else None


def safe_name(value: str) -> str:
    cleaned = "".join(char if char.isalnum() or char in "._- " else "_" for char in value)
    return cleaned.strip()[:90] or "track"


if __name__ == "__main__":
    try:
        app = PulsePlayer()
        app.mainloop()
    except Exception as error:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("PulsePlayer 启动失败", str(error))
