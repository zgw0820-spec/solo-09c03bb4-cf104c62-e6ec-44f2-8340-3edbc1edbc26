"""本地双源的两秒分片生成器。

每个分片对应节目时间网格上的一个 2 秒整段，源站只生成一次、之后始终返回
完全相同的字节（已发布内容固定）。

两种后端：
- ``ffmpeg``：调用 ffmpeg 生成真实的 H.264 + AAC MPEG-TS（Docker 镜像内安装）。
- ``ts``：零第三方依赖的兜底实现，手工拼装结构合法的 MPEG-TS
  （PAT/PMT + 带 PTS/PCR 的 MPEG-1 Layer II 静音音频帧），保证没有 ffmpeg
  时整条链路仍可运行、可被 HLS 解析器识别。

注意：本模块只依赖 Python 标准库；ffmpeg 通过子进程调用。
"""

from __future__ import annotations

import asyncio
import logging
import struct
from dataclasses import dataclass

log = logging.getLogger("origin.media")

SEGMENT_SECONDS = 2
TS_PACKET_SIZE = 188

# MPEG-TS PIDs
PID_PAT = 0x0000
PID_PMT = 0x1000
PID_AUDIO = 0x0100


# ---------------------------------------------------------------------------
# CRC32 / MPEG-TS 基础工具
# ---------------------------------------------------------------------------

def crc32_mpeg(data: bytes) -> int:
    """MPEG-2 CRC-32（多项式 0x04C11DB7，初值 0xFFFFFFFF，不反射，结果异或）。"""
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            if crc & 0x80000000:
                crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
            else:
                crc = (crc << 1) & 0xFFFFFFFF
    return crc ^ 0xFFFFFFFF


def _crc32_bytes(section_without_crc: bytes) -> bytes:
    return struct.pack(">I", crc32_mpeg(section_without_crc))


def build_pat(program_number: int = 1, pmt_pid: int = PID_PMT) -> bytes:
    """构造一个 PAT section（含 CRC）。"""
    body = bytearray()
    body.append(0x00)  # table_id = PAT
    # section_syntax_indicator=1, reserved=11, section_length 占位
    length = 9 + 4  # 后续字节数：transport(2)+res/ver(1)+secnum(1)+last(1)+program(4)+CRC(4)
    body.append(0xB0 | ((length >> 8) & 0x0F))
    body.append(length & 0xFF)
    body += struct.pack(">H", 0x0001)  # transport_stream_id
    body.append(0xC1)  # reserved 11 + version 00000 + current_next=1
    body.append(0x00)  # section_number
    body.append(0x00)  # last_section_number
    # program loop: program_number(16) + reserved(111) + PMT PID(13)
    body += struct.pack(">H", program_number)
    body.append(0xE0 | ((pmt_pid >> 8) & 0x1F))
    body.append(pmt_pid & 0xFF)
    body += _crc32_bytes(bytes(body))
    return bytes(body)


def build_pmt(pmt_pid: int = PID_PMT, audio_pid: int = PID_AUDIO,
              stream_type: int = 0x03) -> bytes:
    """构造一个 PMT section（含 CRC）。stream_type=0x03 为 MPEG-1 Audio。"""
    body = bytearray()
    body.append(0x02)  # table_id = PMT
    length = 13 + 5 + 4  # 头部 13 字节(含长度字段后) + 流循环 5 字节 + CRC 4
    body.append(0xB0 | ((length >> 8) & 0x0F))
    body.append(length & 0xFF)
    body += struct.pack(">H", 0x0001)  # program_number
    body.append(0xC1)  # version/current_next
    body.append(0x00)  # section_number
    body.append(0x00)  # last_section_number
    # PCR_PID = audio_pid；program_info_length = 0
    body.append(0xE0 | ((audio_pid >> 8) & 0x1F))
    body.append(audio_pid & 0xFF)
    body.append(0xF0)
    body.append(0x00)
    # 流循环条目：stream_type + reserved(111) + elementary PID + reserved(1111) + ES_info_length=0
    body.append(stream_type)
    body.append(0xE0 | ((audio_pid >> 8) & 0x1F))
    body.append(audio_pid & 0xFF)
    body.append(0xF0)
    body.append(0x00)
    body += _crc32_bytes(bytes(body))
    return bytes(body)


def pts_bytes(pts_90k: int, pts_dts_flags: int = 0x2) -> bytes:
    """编码 5 字节 PTS（flags=0x2 表示仅 PTS）。"""
    return bytes([
        0x21 | (pts_dts_flags << 4) | (((pts_90k >> 30) & 0x07) << 1),
        (pts_90k >> 22) & 0xFF,
        0x01 | ((pts_90k >> 15) & 0xFE),
        (pts_90k >> 7) & 0xFF,
        0x01 | ((pts_90k << 1) & 0xFE),
    ])


def pcr_bytes(pcr_base_90k: int) -> bytes:
    """编码 6 字节 PCR（33bit base + 6bit reserved=1 + 9bit ext=0）。"""
    value = (pcr_base_90k << 15) | (0x3F << 9)
    return struct.pack(">Q", value)[2:]  # 48 位


def build_pes_audio(frame: bytes, pts_90k: int) -> bytes:
    """把一帧音频封装成一个带 PTS 的 PES 包（stream_id=0xC0 音频）。"""
    header_data = pts_bytes(pts_90k)
    pes_header = bytearray()
    pes_header += b"\x00\x00\x01"          # start code
    pes_header.append(0xC0)                 # audio stream id
    pes_length = 3 + len(header_data) + len(frame)  # flags(2)+headerlen(1)+PTS + payload
    pes_header += struct.pack(">H", pes_length)
    pes_header.append(0x80)                 # marker bits
    pes_header.append(0x80)                 # PTS only
    pes_header.append(len(header_data))     # PES header data length = 5
    pes_header += header_data
    return bytes(pes_header) + frame


def mp2_silent_frame(sample_rate: int = 44100, bitrate_kbps: int = 64,
                     mono: bool = True) -> bytes:
    """生成一帧 MPEG-1 Layer II 静音帧（头部 + 全零载荷）。

    全零的频带分配数据在多数解码器中输出静音；这里主要保证 TS 结构与时间戳
    合法，便于 HLS 解析与链路验证。
    """
    bitrate_index = {32: 1, 48: 2, 56: 3, 64: 5, 80: 6, 96: 7,
                     112: 8, 128: 9, 160: 10, 192: 11, 224: 12,
                     256: 13, 320: 14, 384: 15}[bitrate_kbps]
    sr_index = {44100: 0, 48000: 1, 32000: 2}[sample_rate]
    channel_mode = 0b11 if mono else 0b00  # mono / stereo

    bits = 0
    bits_len = 0

    def put(value: int, n: int) -> None:
        nonlocal bits, bits_len
        bits = (bits << n) | (value & ((1 << n) - 1))
        bits_len += n

    put(0x7FF, 11)   # syncword
    put(0b11, 2)      # ID = MPEG-1
    put(0b10, 2)      # layer = Layer II
    put(1, 1)         # protection absent (no CRC)
    put(bitrate_index, 4)
    put(sr_index, 2)
    put(0, 1)         # padding
    put(0, 1)         # private
    put(channel_mode, 2)
    put(0, 2)         # mode extension
    put(1, 1)         # copyright
    put(0, 1)         # original
    put(0, 2)         # emphasis
    header = bits.to_bytes((bits_len + 7) // 8, "big")
    frame_size = (144 * bitrate_kbps * 1000) // sample_rate  # 无 padding
    return header + b"\x00" * (frame_size - len(header))


class TSMuxer:
    """把 PAT/PMT 与 PES 流打包成 188 字节 TS 包序列。"""

    def __init__(self) -> None:
        self.packets = bytearray()
        self._cc: dict[int, int] = {}

    def _next_cc(self, pid: int) -> int:
        cc = self._cc.get(pid, 0)
        self._cc[pid] = (cc + 1) & 0x0F
        return cc

    @staticmethod
    def _adaptation_field(total: int, pcr_90k: int | None) -> bytes:
        """构造 adaptation 区（含首字节 length），``total`` 为该区总字节数。"""
        if total <= 0:
            return b""
        field_len = total - 1  # length 字节之后的字节数
        body = bytearray()
        if pcr_90k is not None and field_len >= 7:
            body.append(0x10)              # adaptation flags: PCR present
            body += pcr_bytes(pcr_90k)     # 6 字节 PCR
            body += b"\xff" * (field_len - len(body))  #  stuffing
        else:
            body.append(0x00)
            body += b"\xff" * (field_len - 1)          # stuffing
        return bytes([field_len]) + bytes(body)

    def _write_packet(self, pid: int, payload: bytes, pusi: bool,
                      pcr_90k: int | None = None) -> None:
        # TS 包固定 188 字节：4 字节头 + adaptation + payload = 188
        max_payload = 176 if pcr_90k is not None else 184
        if len(payload) > max_payload:
            raise ValueError(f"payload {len(payload)} 超过容量 {max_payload}")
        adaptation_total = 184 - len(payload) if (pcr_90k is not None or len(payload) < 184) else 0
        adaptation = self._adaptation_field(adaptation_total, pcr_90k)
        if adaptation and len(adaptation) != adaptation_total:
            raise AssertionError("adaptation 长度计算错误")

        cc = self._next_cc(pid)
        header = bytearray(4)
        header[0] = 0x47
        header[1] = ((1 if pusi else 0) << 6) | ((pid >> 8) & 0x1F)
        header[2] = pid & 0xFF
        if adaptation:
            control = 0b11 if payload else 0b10  # adaptation + payload / 仅 adaptation
        else:
            control = 0b01                        # 仅 payload
        header[3] = (control << 4) | cc

        packet = bytes(header) + adaptation + payload
        if len(packet) != TS_PACKET_SIZE:
            raise AssertionError(f"TS 包长度 {len(packet)} != 188")
        self.packets += packet

    def add_section(self, pid: int, section: bytes) -> None:
        # PAT/PMT section 前加 1 字节 pointer_field=0
        data = b"\x00" + section
        self._packetize(pid, data, pusi_first=True)

    def add_pes(self, pid: int, pes: bytes, pcr_90k: int) -> None:
        self._packetize(pid, pes, pusi_first=True, pcr_first=pcr_90k)

    def _packetize(self, pid: int, data: bytes, pusi_first: bool,
                   pcr_first: int | None = None) -> None:
        offset = 0
        first = True
        while offset < len(data):
            is_first = first and pusi_first
            pcr = pcr_first if is_first else None
            chunk = data[offset:offset + (176 if pcr is not None else 184)]
            self._write_packet(pid, chunk, pusi=is_first, pcr_90k=pcr)
            offset += len(chunk)
            first = False

    def bytes(self) -> bytes:
        return bytes(self.packets)


def build_fallback_ts_segment(seq: int, pdt_offset_seconds: int = 0) -> bytes:
    """生成约 2 秒的纯 Python MPEG-TS 分片（静音 MP2 音频）。

    ``pdt_offset_seconds`` 让不同序号分片的 PTS/PCR 不同，保证内容随序号变化。
    """
    mux = TSMuxer()
    mux.add_section(PID_PAT, build_pat())
    mux.add_section(PID_PMT, build_pmt())

    frame = mp2_silent_frame()
    samples_per_frame = 1152
    rate = 44100
    frame_count = SEGMENT_SECONDS * rate // samples_per_frame  # 76 帧 ≈ 1.984s
    base_pts_90k = (seq * SEGMENT_SECONDS * 90000 + pdt_offset_seconds * 90000)
    for i in range(frame_count):
        pts = base_pts_90k + int(i * samples_per_frame * 90000 / rate)
        pes = build_pes_audio(frame, pts)
        mux.add_pes(PID_AUDIO, pes, pcr_90k=pts)
    return mux.bytes()


# ---------------------------------------------------------------------------
# ffmpeg 后端
# ---------------------------------------------------------------------------

@dataclass
class RenderResult:
    data: bytes
    backend: str


async def render_ffmpeg_segment(ffmpeg_bin: str, source_id: str, seq: int,
                                audio_freq: int = 440, timeout: float = 20.0) -> bytes:
    """用 ffmpeg 生成 2 秒 H.264/AAC TS，输出到 stdout。

    两路源用不同的测试画面源与音频频率区分（A=testsrc/440Hz，
    B=testsrc2/660Hz），并把源序号编码进元数据文件名无关的确定性流程。
    """
    video_source = "testsrc" if source_id == "a" else "testsrc2"
    # 把分片时间戳偏移到它在共享节目网格上的槽位起点（seq*2s），
    # 使每个两秒整段的 TS 时间戳/字节内容随节目时间不同而不同，
    # 且与清单中的 EXT-X-PROGRAM-DATE-TIME 语义一致。
    ts_offset = seq * SEGMENT_SECONDS
    cmd = [
        ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"{video_source}=size=320x240:rate=25:duration={SEGMENT_SECONDS}",
        "-f", "lavfi", "-i", f"sine=frequency={audio_freq}:sample_rate=44100:duration={SEGMENT_SECONDS}",
        "-t", str(SEGMENT_SECONDS),
        "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
        "-pix_fmt", "yuv420p", "-g", "50", "-keyint_min", "50",
        "-sc_threshold", "0", "-b:v", "300k",
        "-c:a", "aac", "-b:a", "64k", "-ar", "44100", "-ac", "1",
        "-output_ts_offset", f"{ts_offset:.3f}",
        "-mpegts_flags", "+initial_discontinuity",
        "-f", "mpegts", "pipe:1",
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"ffmpeg 渲染分片 seq={seq} 超时 ({timeout}s)")
    if proc.returncode != 0:
        err = stderr.decode("utf-8", "replace")[-800:]
        raise RuntimeError(f"ffmpeg 退出码 {proc.returncode}: {err}")
    if not stdout:
        raise RuntimeError(f"ffmpeg 未输出分片数据 seq={seq}")
    return stdout


async def render_segment(backend: str, ffmpeg_bin: str, source_id: str, seq: int,
                         audio_freq: int = 440) -> RenderResult:
    """按配置渲染分片；ffmpeg 失败时自动回退到纯 Python TS，保证出片不中断。"""
    if backend in ("ffmpeg", "auto"):
        try:
            data = await render_ffmpeg_segment(ffmpeg_bin, source_id, seq, audio_freq)
            return RenderResult(data=data, backend="ffmpeg")
        except Exception as exc:  # noqa: BLE001 - 兜底是刻意的可用性设计
            log.warning("ffmpeg 后端失败，回退纯 TS：seq=%s %s", seq, exc)
    data = build_fallback_ts_segment(seq)
    return RenderResult(data=data, backend="ts-fallback")
