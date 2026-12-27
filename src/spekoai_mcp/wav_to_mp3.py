"""Encode a WAV to MP3 as it downloads, without holding the WAV in memory.

The hosted server has 512 MiB shared by up to 80 requests, and a 17-minute WAV
is about 50 MB. So the caller feeds the file in chunks and only the MP3, an
eighth of the size or less, is kept.
"""

from __future__ import annotations

import struct

import lameenc

# 64 kbps mono: 480,000 bytes a minute, clear for speech.
MP3_BITRATE_KBPS = 64
# LAME's 0 (best, slowest) to 9. At 5 one minute of speech takes about 0.5 s of
# a laptop core; 2 takes three times that.
_LAME_QUALITY = 5
# Our WAVs have a 44-byte header. Metadata chunks can come before the samples;
# a file with no samples in this many bytes is not one we can encode.
_MAX_HEADER_BYTES = 64 * 1024


class UnsupportedWavError(ValueError):
    """The bytes are not a 16-bit PCM WAV this module encodes."""


class WavToMp3:
    """Feed WAV bytes in order; each call returns the MP3 bytes ready so far."""

    def __init__(self) -> None:
        # Bytes not used yet: the header so far, then a frame split by a chunk.
        self._held = b""
        self._encoder: lameenc.Encoder | None = None
        # The MP3's size by the header; 0 before it is read, or if it gives none.
        self.expected_bytes = 0

    def feed(self, chunk: bytes) -> bytes:
        if self._encoder is None:
            self._held += chunk
            samples = self._start()
            if samples is None:
                return b""
            chunk = samples
        # Chunks that follow the samples (a LIST tag, say) are not audio.
        chunk = chunk[: self._samples_left]
        self._samples_left -= len(chunk)
        data = self._held + chunk
        whole = len(data) - len(data) % self._frame_bytes
        self._held = data[whole:]
        return bytes(self._encoder.encode(data[:whole])) if whole else b""

    def finish(self) -> bytes:
        if self._encoder is None:
            raise UnsupportedWavError("no audio samples")
        return bytes(self._encoder.flush())

    def _start(self) -> bytes | None:
        """Open the encoder once the header is complete; returns the first samples."""
        head = self._held
        if len(head) < 12:
            return None
        if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            raise UnsupportedWavError("not a WAV file")
        offset, fmt = 12, None
        while offset + 8 <= len(head):
            chunk_id, size = struct.unpack_from("<4sI", head, offset)
            body = offset + 8
            if chunk_id == b"data":
                if fmt is None:
                    raise UnsupportedWavError("samples before the format")
                self._open(*fmt)
                # A streamed WAV can say 0 or 0xFFFFFFFF: read to the end.
                known = size not in (0, 0xFFFFFFFF)
                self._samples_left = size if known else 0xFFFFFFFF
                if known:
                    seconds = size / (self._frame_bytes * fmt[2])
                    self.expected_bytes = int(seconds * MP3_BITRATE_KBPS * 125)
                self._held = b""
                return head[body:]
            if chunk_id == b"fmt " and body + 16 <= len(head):
                fmt = struct.unpack_from("<HHIIHH", head, body)
            offset = body + size + size % 2
        if len(head) > _MAX_HEADER_BYTES:
            raise UnsupportedWavError("no audio samples in the header")
        return None

    def _open(
        self, encoding: int, channels: int, sample_rate: int, _rate: int, _align: int, bits: int
    ) -> None:
        if encoding != 1 or bits != 16 or channels not in (1, 2):
            raise UnsupportedWavError("not 16-bit PCM, mono or stereo")
        encoder = lameenc.Encoder()
        encoder.set_bit_rate(MP3_BITRATE_KBPS)
        encoder.set_in_sample_rate(sample_rate)
        encoder.set_channels(channels)
        encoder.set_quality(_LAME_QUALITY)
        encoder.silence()
        self._encoder = encoder
        self._frame_bytes = 2 * channels
