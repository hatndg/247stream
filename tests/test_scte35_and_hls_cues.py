from __future__ import annotations

from app.engine.scte35 import (
    Scte35Cue,
    _mpeg2_crc32,
    build_splice_insert_section,
    inject_hls_cue_tags,
    splice_section_to_base64,
)


def test_scte35_splice_insert_valid_table_and_crc():
    cue_out = Scte35Cue(splice_event_id=42, out_of_network=True, duration_sec=120.0)
    sec = build_splice_insert_section(cue_out)
    assert sec[0] == 0xFC  # splice_info_section table_id
    # Verify MPEG-2 CRC32 over body+CRC == 0
    assert _mpeg2_crc32(sec) == 0
    b64 = splice_section_to_base64(cue_out)
    assert len(b64) > 20

    cue_in = Scte35Cue(splice_event_id=42, out_of_network=False)
    sec_in = build_splice_insert_section(cue_in)
    assert sec_in[0] == 0xFC
    assert _mpeg2_crc32(sec_in) == 0


def test_hls_cue_out_and_in_injection():
    manifest = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:2
#EXTINF:2.0,
seg_000001.ts
#EXTINF:2.0,
seg_000002.ts
"""
    with_out = inject_hls_cue_tags(manifest, Scte35Cue(splice_event_id=99, out_of_network=True, duration_sec=60.0))
    assert "#EXT-X-CUE-OUT:60.00" in with_out
    assert "SCTE35-OUT=0xFC" in with_out
    # Idempotent
    assert inject_hls_cue_tags(with_out, Scte35Cue(splice_event_id=99, out_of_network=True, duration_sec=60.0)) == with_out

    with_in = inject_hls_cue_tags(with_out, Scte35Cue(splice_event_id=99, out_of_network=False))
    assert "#EXT-X-CUE-IN" in with_in
    assert "SCTE35-IN=0xFC" in with_in
