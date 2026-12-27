"""The streaming WAV to MP3 encoder."""

from __future__ import annotations

import struct

import pytest

from spekoai_mcp.action_tools import _pcm_to_wav
from spekoai_mcp.wav_to_mp3 import UnsupportedWavError, WavToMp3

PCM = b"".join(struct.pack("<h", (i * 37) % 4000 - 2000) for i in range(48_000))
WAV = _pcm_to_wav(PCM, 24000)


def _encode(wav: bytes, step: int) -> bytes:
    encoder = WavToMp3()
    out = b"".join(encoder.feed(wav[i : i + step]) for i in range(0, len(wav), step))
    return out + encoder.finish()


@pytest.mark.parametrize("step", [1001, 4096, len(WAV)])
def test_the_chunk_size_does_not_change_the_audio(step: int) -> None:
    mp3 = _encode(WAV, step)

    assert mp3[0] == 0xFF
    assert len(mp3) == len(_encode(WAV, 7777))


def test_metadata_around_the_samples_is_not_encoded() -> None:
    tag = b"LIST" + struct.pack("<I", 5) + b"INFO\x00" + b"\x00"
    tagged = WAV[:36] + tag + WAV[36:] + tag * 2000

    assert _encode(tagged, 4096) == _encode(WAV, 4096)


@pytest.mark.parametrize("size", [0, 0xFFFFFFFF])
def test_a_streamed_wav_with_no_size_is_read_to_the_end(size: int) -> None:
    assert _encode(WAV[:40] + struct.pack("<I", size) + WAV[44:], 4096) == _encode(WAV, 4096)


@pytest.mark.parametrize(
    "wav",
    [
        b"ID3\x04 an mp3 already",
        WAV[:34] + struct.pack("<H", 24) + WAV[36:],
        WAV[:12] + b"junk" + struct.pack("<I", 1 << 20) + b"\x00" * 70_000,
        WAV[:30],
    ],
)
def test_anything_but_a_16_bit_pcm_wav_is_refused(wav: bytes) -> None:
    with pytest.raises(UnsupportedWavError):
        _encode(wav, 4096)
