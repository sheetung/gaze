"""外部命令调用的安全测试（审查 P0-1 / P2 采样相关项）。

覆盖点：
* 禁用 ``create_subprocess_shell``、``bvid`` 正则校验（非法即抛明确错误）
* 外部命令超时后 kill + 收尸，临时目录/切片在异常路径也会清理
* 含空格路径在 exec 语义下原样传给子进程（不会被 shell 拆断）
* ``frame_long_edge`` 真正生效（ffmpeg 缩放 + 送模型前兜底缩放）

全部离线、Windows 可跑：子进程用 monkeypatch 的假 ``create_subprocess_exec``；
需要真实图片时用 Pillow 现场生成（dev 依赖，缺失则 skip）；需要真实进程时用
``sys.executable`` 跑一段内联脚本，不依赖外部工具。
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import io
import sys
from pathlib import Path

import pytest

from gaze import transcript as transcript_pkg
from gaze.config import ASRSettings, VisionSettings, load_config
from gaze.transcript import pipeline as pl
from gaze.vision import sampler as sp

REPO_ROOT = Path(__file__).resolve().parent.parent
TARGET_SOURCES = {
    "pipeline": REPO_ROOT / "gaze" / "transcript" / "pipeline.py",
    "sampler": REPO_ROOT / "gaze" / "vision" / "sampler.py",
}


# --------------------------------------------------------------- 静态约束
@pytest.mark.parametrize("name", sorted(TARGET_SOURCES))
def test_sources_never_use_shell(name: str):
    """审查 P0-1：这两个文件不允许出现 shell 语义的子进程调用。"""
    src = TARGET_SOURCES[name].read_text(encoding="utf-8")
    assert "create_subprocess_shell" not in src
    assert "subprocess.run(" not in src
    assert "os.system" not in src
    assert "subprocess.Popen(" not in src
    assert "shell=True" not in src


def test_junk_bvids_are_rejected():
    bad = [
        "", "BV", "AV12345", "bv12345", "BV123 456", "BV123;rm -rf /",
        "BV123&&whoami", "../../etc/passwd", "BV12\n34", " BV123", "BV123/../x",
        "BV12%00", "BV１２", "BV12$(id)",
    ]
    for bvid in bad:
        assert pl.is_valid_bvid(bvid) is False, bvid
        with pytest.raises(pl.TranscriptError):
            pl.require_bvid(bvid)
    # 合法形态必须放过（历史上真实 ID 都是 BV + 数字字母）
    for bvid in ("BV1test0003", "BV1test0004", "BV1234", "BV1test0006"):
        assert pl.is_valid_bvid(bvid) is True, bvid


def test_require_bvid_rejects_non_string():
    with pytest.raises(pl.TranscriptError):
        pl.require_bvid(None)
    with pytest.raises(pl.TranscriptError):
        pl.require_bvid(12345)


def test_require_bvid_can_target_custom_error():
    with pytest.raises(ValueError):
        pl.require_bvid("nope", error_cls=ValueError)


def test_split_command_keeps_windows_paths_intact():
    if sys.platform != "win32":
        pytest.skip("Windows 分词规则")
    argv = pl.split_command('"C:/Program Files/fake tool.exe" --out "C:/tmp/a b/c.mp3"')
    assert argv == ["C:/Program Files/fake tool.exe", "--out", "C:/tmp/a b/c.mp3"]
    # 反斜杠路径不能被 shlex 吃掉
    backslash = r"C:\Users\me\AppData\Local\tool.exe"
    assert pl.split_command(f'"{backslash}" --x') == [backslash, "--x"]


# --------------------------------------------------------------- 假子进程
class FakeProc:
    """最小化的子进程替身：可挂起、可失败、可正常返回。"""

    def __init__(self, *, returncode: int = 0, stderr: bytes = b"", hang: bool = False):
        self.returncode: int | None = None
        self._final = returncode
        self.stderr = stderr
        self.hang = hang
        self.killed = False
        self.waited = False
        self._done = asyncio.Event()

    async def communicate(self):
        if self.hang and not self.killed:
            await asyncio.Event().wait()          # 永不返回：模拟挂住的外部命令
        if self.returncode is None:
            self.returncode = self._final
        self._done.set()
        return (b"", self.stderr)

    def kill(self):
        self.killed = True
        self.returncode = -9
        self._done.set()

    async def wait(self):
        self.waited = True
        await self._done.wait()
        if self.returncode is None:
            self.returncode = -9
        return self.returncode


class Scripted:
    """按顺序返回预置的假进程，并记录每次 argv。"""

    def __init__(self, procs: list[FakeProc]):
        self.procs = list(procs)
        self.calls: list[list[str]] = []

    @property
    def last_proc(self) -> FakeProc | None:
        return self.issued[-1] if getattr(self, "issued", None) else None

    async def __call__(self, *argv, **kwargs):
        self.calls.append([str(a) for a in argv])
        proc = self.procs.pop(0) if self.procs else FakeProc()
        issued = getattr(self, "issued", None)
        if issued is None:
            issued = self.issued = []  # type: ignore[attr-defined]
        issued.append(proc)
        return proc


@pytest.fixture()
def fake_exec(monkeypatch):
    """替换 create_subprocess_exec；同时装一个 shell 陷阱，误用即失败。"""
    def install(*procs: FakeProc) -> Scripted:
        scripted = Scripted(list(procs))

        def shell_trap(*a, **kw):  # pragma: no cover - 只会在违规时触发
            raise AssertionError("create_subprocess_shell 不允许被使用")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", scripted)
        monkeypatch.setattr(asyncio, "create_subprocess_shell", shell_trap)
        return scripted

    return install


@pytest.fixture()
def fake_ffmpeg(monkeypatch):
    """把 which 固定到假 ffmpeg 路径（不依赖机器是否装了 ffmpeg）。"""
    fake = lambda name: f"C:/fake {name}/ffmpeg.exe"  # noqa: E731
    monkeypatch.setattr(pl.shutil, "which", fake)
    monkeypatch.setattr(sp.shutil, "which", fake)


@pytest.fixture()
def temp_out(monkeypatch):
    """记录 mkdtemp 新建的临时目录，断言异常路径不留垃圾。"""
    created: list[Path] = []
    real_mkdtemp = pl.tempfile.mkdtemp

    def tracking_mkdtemp(*a, **kw):
        path = Path(real_mkdtemp(*a, **kw))
        created.append(path)
        return str(path)

    monkeypatch.setattr(pl.tempfile, "mkdtemp", tracking_mkdtemp)
    return created


def _audio(tmp_path: Path, name: str = "audio.mp3") -> Path:
    path = tmp_path / name
    path.write_bytes(b"ID3fake-audio")
    return path


# --------------------------------------------------------------- 非法 bvid
@pytest.mark.asyncio
async def test_audio_fetcher_rejects_bad_bvid_before_spawning(fake_exec, temp_out):
    scripted = fake_exec()
    fetcher = pl.AudioFetcher("fake-tool {bvid} {out}")
    for bad in ("", "AV123", "BV1;whoami", "../../x", "BV1 && id", "BV1|x"):
        with pytest.raises(pl.TranscriptError, match="非法 bvid"):
            await fetcher.fetch(bad)
    assert scripted.calls == []      # 一个子进程都没起
    assert temp_out == []            # 也没留临时目录


@pytest.mark.asyncio
async def test_frame_fetcher_rejects_bad_bvid(fake_ffmpeg, fake_exec):
    scripted = fake_exec()
    fetcher = sp.FFmpegFrameFetcher(video_dir="C:/videos")
    for bad in ("", "..", "BV1|calc", "BV1;rm -rf /"):
        with pytest.raises(ValueError, match="非法 bvid"):
            await fetcher.scenes(bad)
        with pytest.raises(ValueError, match="非法 bvid"):
            await fetcher.fetch(bad, [1.0], Path("C:/tmp/out"))
    assert scripted.calls == []


@pytest.mark.asyncio
async def test_transcript_obtain_rejects_bad_bvid():
    cfg = load_config(overrides={"general": {"data_dir": "."}})
    service = pl.TranscriptService(cfg)

    class Bili:
        async def fetch_subtitles(self, *a, **kw):
            raise AssertionError("非法 bvid 不应走到网络层")

    with pytest.raises(pl.TranscriptError, match="非法 bvid"):
        await service.obtain(Bili(), "BV1;cat /etc/passwd")


# --------------------------------------------------------------- 含空格路径
@pytest.mark.asyncio
async def test_audio_fetcher_handles_tool_path_with_spaces(tmp_path: Path):
    """真实进程：工具脚本放在含空格的目录里，输出占位符按单个参数传入。"""
    tool_dir = tmp_path / "带 空格 的目录"
    tool_dir.mkdir()
    script = tool_dir / "fake audio tool.py"
    script.write_text(
        "import sys, pathlib\n"
        "pathlib.Path(sys.argv[1]).write_bytes(b'audio-bytes')\n",
        encoding="utf-8",
    )
    fetcher = pl.AudioFetcher(f'"{sys.executable}" "{script}" "{{out}}"', timeout=30)
    got = await fetcher.fetch("BV1test0005")
    try:
        assert got.exists() and got.stat().st_size == len(b"audio-bytes")
        assert got.name == "BV1test0005.mp3"
    finally:
        pl.shutil.rmtree(got.parent, ignore_errors=True)


@pytest.mark.asyncio
async def test_run_command_handles_arguments_with_spaces(tmp_path: Path):
    """exec 语义下：源/目标路径都含空格，脚本仍能把文件完整拷过去。"""
    script = tmp_path / "copy tool.py"
    script.write_text(
        "import sys, pathlib\n"
        "pathlib.Path(sys.argv[2]).write_bytes(pathlib.Path(sys.argv[1]).read_bytes())\n",
        encoding="utf-8",
    )
    src = tmp_path / "source file.txt"
    src.write_bytes(b"hello spaced world")
    dest_dir = tmp_path / "dest dir"
    dest_dir.mkdir()
    dest = dest_dir / "copied file.txt"

    code, _err = await pl._run_command(
        [sys.executable, str(script), str(src), str(dest)],
        timeout=30, error_cls=RuntimeError, what="复制测试",
    )
    assert code == 0
    assert dest.read_bytes() == b"hello spaced world"


@pytest.mark.asyncio
async def test_split_audio_passes_spaced_paths_as_single_args(tmp_path: Path,
                                                              fake_ffmpeg, fake_exec):
    audio_path = _audio(tmp_path, "我的 音频 （带空格）.mp3")
    out_dir = tmp_path / "chunks dir"
    scripted = fake_exec(FakeProc(returncode=0))
    chunks = await pl.split_audio_for_cloud(audio_path, 600, out_dir)
    assert chunks == [audio_path]        # 假 ffmpeg 没写切片 → 退化为整段
    (argv,) = scripted.calls
    assert argv[0].endswith("ffmpeg.exe")
    assert argv[argv.index("-i") + 1] == str(audio_path)   # 整条路径是单个参数
    assert argv[-1] == str(out_dir / "chunk_%03d.mp3")


# --------------------------------------------------------------- 超时与清理
@pytest.mark.asyncio
async def test_audio_fetcher_timeout_kills_process_and_cleans_dir(temp_out, fake_exec):
    proc = FakeProc(hang=True)
    fake_exec(proc)
    fetcher = pl.AudioFetcher("fake-tool {bvid} {out}", timeout=0.05)
    with pytest.raises(pl.TranscriptError, match="超时"):
        await fetcher.fetch("BV1test0003")
    assert proc.killed is True and proc.waited is True   # kill + 收尸
    assert len(temp_out) == 1
    assert not temp_out[0].exists()                     # 异常路径也清理了


@pytest.mark.asyncio
async def test_audio_fetcher_failure_cleans_dir(temp_out, fake_exec):
    fake_exec(FakeProc(returncode=127, stderr=b"no such input"))
    fetcher = pl.AudioFetcher("fake-tool {bvid} {out}", timeout=5)
    with pytest.raises(pl.TranscriptError, match="退出码 127"):
        await fetcher.fetch("BV1test0003")
    assert len(temp_out) == 1 and not temp_out[0].exists()


@pytest.mark.asyncio
async def test_audio_fetcher_missing_output_cleans_dir(temp_out, fake_exec):
    fake_exec(FakeProc(returncode=0))          # 成功但没产出文件
    fetcher = pl.AudioFetcher("fake-tool {bvid} {out}", timeout=5)
    with pytest.raises(pl.TranscriptError, match="未产出文件"):
        await fetcher.fetch("BV1test0003")
    assert len(temp_out) == 1 and not temp_out[0].exists()


@pytest.mark.asyncio
async def test_audio_fetcher_cancellation_cleans_up(temp_out, fake_exec):
    proc = FakeProc(hang=True)
    fake_exec(proc)
    fetcher = pl.AudioFetcher("fake-tool {bvid} {out}", timeout=60)
    task = asyncio.ensure_future(fetcher.fetch("BV1test0003"))
    # 等它真正挂到 communicate() 上再取消；0.05s 在整包并发跑时偶发来不及
    for _ in range(50):
        if proc.returncode is None:
            await asyncio.sleep(0.02)
        else:
            break
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert proc.killed is True
    assert len(temp_out) == 1 and not temp_out[0].exists()


@pytest.mark.asyncio
async def test_run_command_timeout_reports_and_terminates(monkeypatch):
    """底层 exec 封装：超时抛指定异常，且子进程被 kill 后已退出。"""
    proc = FakeProc(hang=True)

    async def fake_exec(*a, **kw):
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    with pytest.raises(RuntimeError, match="超时"):
        await pl._run_command(["x"], timeout=0.05, error_cls=RuntimeError, what="测试命令")
    assert proc.killed and proc.returncode == -9


@pytest.mark.asyncio
async def test_split_audio_timeout_falls_back_and_leaves_no_chunks(tmp_path: Path,
                                                                   fake_ffmpeg, fake_exec):
    proc = FakeProc(hang=True)
    scripted = fake_exec(proc)
    audio_path = _audio(tmp_path)
    out_dir = tmp_path / "chunks dir"
    chunks = await pl.split_audio_for_cloud(audio_path, 600, out_dir, timeout=0.05)
    assert chunks == [audio_path]         # 超时 → 整段上传
    assert proc.killed is True
    assert list(out_dir.glob("chunk_*.mp3")) == []
    assert scripted.calls                 # 确实尝试过切片


@pytest.mark.asyncio
async def test_cloud_transcription_cleans_scratch_dir_on_error(tmp_path: Path, monkeypatch):
    """云端转写抛错时，切片临时目录也必须被删除（TemporaryDirectory 兜底）。"""
    created: list[Path] = []
    real_tempdir = pl.tempfile.TemporaryDirectory

    class Tracked(real_tempdir):  # type: ignore[misc,valid-type]
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            created.append(Path(self.name))

    monkeypatch.setattr(pl.tempfile, "TemporaryDirectory", Tracked)

    async def fake_split(audio_path, chunk_sec, out_dir, *, timeout=None):
        produced = out_dir / "chunk_000.mp3"
        produced.write_bytes(b"chunk")
        return [produced]

    monkeypatch.setattr(pl, "split_audio_for_cloud", fake_split)

    class FakeResp:
        status_code = 415
        text = "unsupported"

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            return FakeResp()

    monkeypatch.setattr(pl.httpx, "AsyncClient", FakeClient)
    settings = ASRSettings(
        backend="cloud", local_model="small", device="cpu", compute_type="int8",
        max_duration_sec=600, cloud_base_url="https://x", cloud_api_key="k",
        cloud_key_env="K", cloud_model="whisper-1", cloud_chunk_sec=600,
    )
    audio = _audio(tmp_path)
    with pytest.raises(pl.TranscriptError, match="HTTP 415"):
        await pl._transcribe_cloud(audio, settings)
    assert created and all(not p.exists() for p in created)
    assert audio.exists()          # 原始音频不归这里删


@pytest.mark.asyncio
async def test_frame_fetcher_timeout_cleanup(tmp_path: Path, fake_ffmpeg, fake_exec):
    """抽帧/场景检测超时：视觉通道降级（返回空），但子进程被杀、工作目录可清理。"""
    video_dir = tmp_path / "视频 目录"
    video_dir.mkdir()
    (video_dir / "BV1test0003.mp4").write_bytes(b"fake-mp4")

    fetcher = sp.FFmpegFrameFetcher(video_dir=str(video_dir), timeout=0.05)
    try:
        frame_proc = FakeProc(hang=True)
        fake_exec(frame_proc)
        assert await fetcher.fetch("BV1test0003", [1.0], tmp_path / "out") == {}
        assert frame_proc.killed is True

        scene_proc = FakeProc(hang=True)
        fake_exec(scene_proc)
        assert await fetcher.scenes("BV1test0003") == []
        assert scene_proc.killed is True
    finally:
        work = fetcher._work_dir
        fetcher.close()
        if work is not None:
            assert not Path(work.name).exists()


# --------------------------------------------------------------- 缩放生效
@pytest.mark.parametrize("edge", [480, 720])
def test_scale_cap_filter_limits_both_edges_without_upscaling(edge: int):
    vf = sp.scale_cap_filter(edge)
    assert f"min({edge},iw)" in vf
    assert f"min({edge},ih)" in vf            # 竖屏/高图也要受限，原实现只限宽
    assert "force_original_aspect_ratio=decrease" in vf
    assert "1280" not in vf


def _make_image(path: Path, size: tuple[int, int], fmt: str = "PNG") -> None:
    from PIL import Image

    mode = "RGBA" if fmt == "PNG" else "RGB"
    color = (200, 30, 30, 255) if mode == "RGBA" else (200, 30, 30)
    Image.new(mode, size, color).save(path, format=fmt)


def _decoded_size(url: str) -> tuple[int, int]:
    from PIL import Image

    raw = base64.b64decode(url.rsplit(",", 1)[-1])
    with Image.open(io.BytesIO(raw)) as im:
        return im.size


def test_data_url_downscales_to_frame_long_edge(tmp_path: Path):
    pytest.importorskip("PIL")
    big = tmp_path / "big.png"
    _make_image(big, (1920, 1080), "PNG")

    url = sp._data_url(big, 480)
    assert url.startswith("data:image/png;base64,")
    width, height = _decoded_size(url)
    assert max(width, height) == 480
    assert (width, height) == (480, 270)

    # 竖屏图同样受限（原实现只限制宽度）
    tall = tmp_path / "tall.png"
    _make_image(tall, (1080, 1920), "PNG")
    tw, th = _decoded_size(sp._data_url(tall, 480))
    assert max(tw, th) == 480 and th > tw

    # 已经够小的图不再重编码（字节完全一致）
    small = tmp_path / "small.png"
    _make_image(small, (320, 180), "PNG")
    same = sp._data_url(small, 480)
    assert same.endswith(base64.b64encode(small.read_bytes()).decode())


def test_data_url_without_edge_keeps_original(tmp_path: Path):
    pytest.importorskip("PIL")
    big = tmp_path / "big.jpg"
    _make_image(big, (1600, 900), "JPEG")
    url = sp._data_url(big, 0)
    assert _decoded_size(url) == (1600, 900)
    assert url.startswith("data:image/jpeg;base64,")


class RecordingLLM:
    """记录送进模型的图片 data URL。"""

    def __init__(self, payload: dict | None = None):
        self.settings = type("S", (), {"vision_model": "fake-vision", "item_model": "x"})()
        self.messages: list = []
        self.payload = payload or {
            "segments": [{"ts": "0:10", "visual": "画面", "says": "讲解", "extra": ""}],
            "ads": [],
            "overall_visual": "讲解",
        }

    @property
    def has_vision(self) -> bool:
        return True

    async def chat_json(self, messages, **kwargs):
        self.messages.append(messages)
        return self.payload, None


def _images_from(message: dict) -> list[str]:
    content = message["content"]
    return [part["image_url"]["url"] for part in content if part.get("type") == "image_url"]


def _vision_settings(**over) -> VisionSettings:
    base = dict(enabled=True, max_frames=4, min_interval_sec=10, scene_detect=False,
                frame_long_edge=480, frames_per_request=4,
                run_when_transcript_chars_below=1500,
                run_when_subtitle_coverage_below=0.45)
    base.update(over)
    return VisionSettings(**base)


def _transcript() -> pl.Transcript:
    return pl.Transcript("BV1test0003", "ai", "文本", segments=[
        {"start": 0, "end": 30, "text": "开场"},
        {"start": 60, "end": 90, "text": "正题"},
    ])


@pytest.mark.asyncio
async def test_analyze_frames_sends_scaled_images(tmp_path: Path):
    pytest.importorskip("PIL")
    frame = tmp_path / "frame.jpg"
    _make_image(frame, (1920, 1080), "JPEG")

    llm = RecordingLLM()
    result = await sp.analyze_frames(
        llm=llm, settings=_vision_settings(frame_long_edge=480),
        title="t", up_name="u", duration=600, transcript=_transcript(),
        frame_paths={10.0: frame},
    )
    assert result.frames  # 调用成功
    (messages,) = llm.messages
    (url,) = _images_from(messages[-1])
    assert max(_decoded_size(url)) == 480, "frame_long_edge 必须真正生效"


@pytest.mark.asyncio
async def test_run_visual_stage_scales_images(tmp_path: Path):
    pytest.importorskip("PIL")
    frames_dir = tmp_path / "frames"
    frames_dir.mkdir()
    frame = frames_dir / "f.jpg"
    _make_image(frame, (1600, 1200), "JPEG")

    class LocalFetcher:
        """本地假取帧器：直接返回同一张图，省略 ffmpeg。"""

        def __init__(self):
            self.calls: list[list[float]] = []

        async def fetch(self, bvid, timestamps, out_dir):
            self.calls.append(list(timestamps))
            return {ts: frame for ts in timestamps}

    fetcher = LocalFetcher()
    llm = RecordingLLM()
    # 由测试取帧器决定时间，模拟模型按图片顺序返回描述。
    llm.payload['segments'][0].pop('ts')
    result = await sp.run_visual_stage(
        llm=llm, settings=_vision_settings(frame_long_edge=360, max_frames=2),
        bvid="BV1test0003", title="t", up_name="u", duration=600,
        transcript=_transcript(), watched_seconds=0,
        frame_fetcher=fetcher, out_dir=tmp_path / "out",
    )
    assert result.frames and fetcher.calls
    for messages in llm.messages:
        for url in _images_from(messages[-1]):
            assert max(_decoded_size(url)) == 360


@pytest.mark.asyncio
async def test_ffmpeg_fetcher_applies_edge_and_writes_spaced_outdir(tmp_path: Path,
                                                                   fake_ffmpeg,
                                                                   monkeypatch):
    """FFmpegFrameFetcher 抽帧命令：缩放上限来自 frame_long_edge，输出目录含空格也不出错。"""
    video_dir = tmp_path / "含空格 的目录"
    video_dir.mkdir()
    (video_dir / "BV1test0003.mp4").write_bytes(b"fake-mp4")

    produced = tmp_path / "produced.jpg"
    pytest.importorskip("PIL")
    _make_image(produced, (1280, 720), "JPEG")

    calls: list[list[str]] = []

    async def fake_exec(*argv, **kwargs):
        calls.append([str(a) for a in argv])
        dest = Path(str(argv[-1]))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(produced.read_bytes())
        return FakeProc(returncode=0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    fetcher = sp.FFmpegFrameFetcher(video_dir=str(video_dir), timeout=5)
    fetcher.frame_long_edge = 400
    out_dir = tmp_path / "out dir"
    try:
        frames = await fetcher.fetch("BV1test0003", [1.0, 2.0], out_dir)
    finally:
        fetcher.close()
    assert len(frames) == 2
    first = calls[0]
    vf = first[first.index("-vf") + 1]
    assert "min(400,iw)" in vf and "min(400,ih)" in vf
    assert first[-1].startswith(str(out_dir))   # 含空格输出目录作为单个参数


def test_frame_fetcher_close_removes_work_dir(tmp_path: Path, fake_ffmpeg):
    fetcher = sp.FFmpegFrameFetcher(video_cmd='fake-tool "{bvid}" "{out}"')
    work = fetcher._ensure_work_dir()
    (work / "leftover.mp4").write_bytes(b"x")
    assert work.exists()
    fetcher.close()
    assert not work.exists()
    fetcher.close()          # 幂等


# --------------------------------------------------------------- 签名与导出
def test_public_exports_keep_signatures():
    """对外函数签名不变（改动了的部分只增加可选关键字参数）。"""
    assert list(inspect.signature(pl.AudioFetcher.fetch).parameters) == [
        "self", "bvid", "aid", "cid", "duration"
    ]
    assert list(inspect.signature(sp.FFmpegFrameFetcher.__init__).parameters) == [
        "self", "video_dir", "video_cmd", "ffmpeg", "timeout"
    ]
    assert list(inspect.signature(sp.run_visual_stage).parameters) == [
        "llm", "settings", "bvid", "title", "up_name", "duration",
        "transcript", "watched_seconds", "frame_fetcher", "out_dir",
    ]
    assert list(inspect.signature(sp.analyze_frames).parameters) == [
        "llm", "settings", "title", "up_name", "duration", "transcript", "frame_paths",
    ]
    assert list(inspect.signature(pl.TranscriptService.obtain).parameters) == [
        "self", "bili", "bvid", "duration", "aid", "cid", "title", "tags", "audio_fetcher"
    ]
    assert list(inspect.signature(sp.FFmpegFrameFetcher.fetch).parameters) == [
        "self", "bvid", "timestamps", "out_dir"
    ]
    assert list(inspect.signature(sp.FFmpegFrameFetcher.scenes).parameters) == [
        "self", "bvid", "threshold", "limit"
    ]


def test_bvid_validation_is_shared_with_sampler():
    # sampler 直接复用 pipeline 的校验器，两处不能各写一套、各跑偏
    assert sp.require_bvid is pl.require_bvid
    assert transcript_pkg.Transcript is pl.Transcript


def test_default_timeout_constant_and_env_override(monkeypatch):
    assert pl.DEFAULT_MEDIA_TIMEOUT_SEC == 60.0
    monkeypatch.delenv(pl.MEDIA_TIMEOUT_ENV, raising=False)
    assert pl._env_seconds(pl.MEDIA_TIMEOUT_ENV, 60.0) == 60.0
    monkeypatch.setenv(pl.MEDIA_TIMEOUT_ENV, "12.5")
    assert pl._env_seconds(pl.MEDIA_TIMEOUT_ENV, 60.0) == 12.5
    monkeypatch.setenv(pl.MEDIA_TIMEOUT_ENV, "-1")
    assert pl._env_seconds(pl.MEDIA_TIMEOUT_ENV, 60.0) == 60.0   # 脏值退回默认
    assert pl.AudioFetcher("fake {bvid} {out}").timeout == 60.0
    assert sp.FFmpegFrameFetcher(video_dir="x").timeout == 60.0
