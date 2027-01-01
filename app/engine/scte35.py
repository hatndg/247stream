from __future__ import annotations

import base64
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path


def _mpeg2_crc32(data: bytes) -> int:
    """Calculate standard MPEG-2 CRC-32 (polynomial 0x04C11DB7, init 0xFFFFFFFF, no final xor)."""
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            if crc & 0x80000000:
                crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
            else:
                crc = (crc << 1) & 0xFFFFFFFF
    return crc


@dataclass
class Scte35Cue:
    splice_event_id: int
    out_of_network: bool  # True = CUE-OUT (start ad break), False = CUE-IN (return to program)
    duration_sec: float = 0.0
    auto_return: bool = True
    unique_program_id: int = 1
    avail_num: int = 1
    avails_expected: int = 1


def build_splice_insert_section(cue: Scte35Cue) -> bytes:
    """Build a standards-compliant SCTE-35 splice_info_section (table_id 0xFC) for splice_insert (0x05)."""
    # splice_command: splice_insert (0x05)
    flags = 0x00
    if cue.out_of_network:
        flags |= 0x80  # out_of_network_indicator
    flags |= 0x40  # program_splice_flag = 1
    if cue.duration_sec > 0 and cue.out_of_network:
        flags |= 0x20  # duration_flag = 1
    flags |= 0x10  # splice_immediate_flag = 1

    cmd = bytearray()
    cmd += struct.pack(">I", cue.splice_event_id & 0xFFFFFFFF)
    cmd += struct.pack(">B", 0x7F)  # splice_event_cancel_indicator=0, reserved=0x7F
    cmd += struct.pack(">B", flags)

    if cue.duration_sec > 0 and cue.out_of_network:
        # 90kHz ticks (33-bit)
        ticks = int(round(cue.duration_sec * 90000)) & ((1 << 33) - 1)
        auto_bit = 0x80 if cue.auto_return else 0x00
        top_byte = auto_bit | 0x7E | ((ticks >> 32) & 0x01)
        cmd += struct.pack(">BI", top_byte, ticks & 0xFFFFFFFF)

    cmd += struct.pack(">HBB", cue.unique_program_id & 0xFFFF, cue.avail_num & 0xFF, cue.avails_expected & 0xFF)

    # splice_info_section header body (excluding table_id + section_syntax/length)
    header = bytearray()
    header += struct.pack(">B", 0x00)  # protocol_version
    header += struct.pack(">B", 0x00)  # encrypted_packet=0, enc_alg=0, pts_adj=0 (high bit)
    header += struct.pack(">I", 0x00000000)  # pts_adjustment low 32 bits
    header += struct.pack(">B", 0x00)  # cw_index
    header += struct.pack(">H", 0xFFF0 | ((len(cmd) >> 8) & 0x0F))  # tier=0xFFF + cmd_len hi
    header += struct.pack(">B", len(cmd) & 0xFF)  # cmd_len lo
    header += struct.pack(">B", 0x05)  # splice_command_type = splice_insert

    descriptor_loop_len = struct.pack(">H", 0)
    body = bytes(header) + bytes(cmd) + descriptor_loop_len

    section_length = len(body) + 4  # +4 bytes CRC32
    prefix = struct.pack(">BH", 0xFC, 0x3000 | (section_length & 0x0FFF))
    without_crc = prefix + body
    crc = _mpeg2_crc32(without_crc)
    return without_crc + struct.pack(">I", crc)


def splice_section_to_base64(cue: Scte35Cue) -> str:
    return base64.b64encode(build_splice_insert_section(cue)).decode("ascii")


def inject_hls_cue_tags(manifest_text: str, cue: Scte35Cue) -> str:
    """Inject HLS ad-break markers (#EXT-X-CUE-OUT / #EXT-X-CUE-IN / #EXT-X-DATERANGE SCTE35)
    into an HLS playlist right before the latest #EXTINF segment."""
    lines = manifest_text.splitlines()
    last_extinf_idx = None
    for idx, line in enumerate(lines):
        if line.startswith("#EXTINF:"):
            last_extinf_idx = idx
    if last_extinf_idx is None:
        return manifest_text

    # Avoid duplicating the same splice tag if already present
    b64 = splice_section_to_base64(cue)
    if cue.out_of_network:
        marker_id = f"scte35-out-{cue.splice_event_id}"
        if any(marker_id in ln for ln in lines):
            return manifest_text
        tags = [
            f'#EXT-X-DATERANGE:ID="{marker_id}",CLASS="com.247stream.scte35",PLANNED-DURATION={cue.duration_sec:.2f},SCTE35-OUT=0x{build_splice_insert_section(cue).hex().upper()}',
            f"#EXT-X-CUE-OUT:{cue.duration_sec:.2f}",
        ]
    else:
        marker_id = f"scte35-in-{cue.splice_event_id}"
        if any(marker_id in ln for ln in lines):
            return manifest_text
        tags = [
            f'#EXT-X-DATERANGE:ID="{marker_id}",CLASS="com.247stream.scte35",SCTE35-IN=0x{build_splice_insert_section(cue).hex().upper()}',
            "#EXT-X-CUE-IN",
        ]

    updated = lines[:last_extinf_idx] + tags + lines[last_extinf_idx:]
    return "\n".join(updated) + "\n"


def apply_cue_to_hls_file(m3u8_path: Path, cue: Scte35Cue) -> bool:
    if not m3u8_path.exists():
        return False
    text = m3u8_path.read_text(encoding="utf-8", errors="replace")
    new_text = inject_hls_cue_tags(text, cue)
    if new_text == text:
        return False
    tmp = m3u8_path.with_suffix(".m3u8.tmp")
    tmp.write_text(new_text, encoding="utf-8")
    tmp.replace(m3u8_path)
    return True
