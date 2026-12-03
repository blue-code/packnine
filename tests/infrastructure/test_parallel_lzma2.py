"""parallel_lzma2.py 테스트.

핵심 계약은 "블록을 나눠 병렬로 압축해도 결과는 표준 LZMA2 스트림 하나"라는 점이다.
그래서 검증은 전부 표준 lzma 원시 디코더(liblzma)로 풀어 원본과 비교하는 방식으로 한다.
"""
from __future__ import annotations

import lzma
import os
import random
from types import SimpleNamespace

import pytest

from packnine.infrastructure import parallel_lzma2
from packnine.infrastructure.parallel_lzma2 import (
    ParallelLzma2Compressor,
    default_block_size,
    default_workers,
    encoder_memory_of,
    looks_incompressible,
)

_MIB = 1024 * 1024
_LZMA2_P1 = [{"id": lzma.FILTER_LZMA2, "preset": 1}]


def _decode(stream: bytes, dict_size: int = 8 * _MIB) -> bytes:
    """7z 해제기와 같은 조건(헤더에 적힌 사전 크기)으로 원시 LZMA2를 푼다."""
    decoder = lzma.LZMADecompressor(
        format=lzma.FORMAT_RAW, filters=[{"id": lzma.FILTER_LZMA2, "dict_size": dict_size}]
    )
    out = decoder.decompress(stream)
    assert decoder.eof, "끝 표시가 없거나 스트림이 중간에 끝났다"
    assert decoder.unused_data == b"", "끝 표시 뒤에 남는 바이트가 있다"
    return out


def _text(size: int, seed: int = 0) -> bytes:
    rng = random.Random(seed)
    words = [b"alpha ", b"beta ", b"gamma\n", b"\xea\xb0\x80\xeb\x82\x98 ", b"delta "]
    out = bytearray()
    while len(out) < size:
        out += rng.choice(words)
    return bytes(out[:size])


def _compress_in_chunks(compressor: ParallelLzma2Compressor, data: bytes, chunk: int) -> bytes:
    out = bytearray()
    for start in range(0, len(data), chunk):
        out += compressor.compress(data[start : start + chunk])
    out += compressor.flush()
    return bytes(out)


class TestRoundTrip:
    @pytest.mark.parametrize("chunk", [1000, 64 * 1024, 3 * _MIB])
    def test_many_blocks_decode_to_original_in_order(self, chunk: int):
        # 블록 크기와 맞지 않는 조각으로 넣어 블록 경계가 조각 중간에 걸리게 한다.
        data = _text(5 * _MIB + 12345, seed=1) + os.urandom(1 * _MIB) + _text(2 * _MIB, seed=2)
        compressor = ParallelLzma2Compressor(_LZMA2_P1, workers=4, block_size=_MIB)

        stream = _compress_in_chunks(compressor, data, chunk)

        assert _decode(stream) == data

    def test_empty_input_is_a_valid_empty_stream(self):
        compressor = ParallelLzma2Compressor(_LZMA2_P1, workers=2)
        stream = compressor.flush()
        assert _decode(stream) == b""

    def test_input_smaller_than_one_block(self):
        data = _text(5000)
        compressor = ParallelLzma2Compressor(_LZMA2_P1, workers=2, block_size=_MIB)
        assert _decode(_compress_in_chunks(compressor, data, 777)) == data

    def test_single_worker_matches_multi_worker_output(self):
        # 스레드 수는 속도만 바꾼다 - 같은 블록 크기면 바이트 단위로 같은 결과여야 한다.
        data = _text(3 * _MIB, seed=3)
        one = _compress_in_chunks(ParallelLzma2Compressor(_LZMA2_P1, workers=1, block_size=_MIB), data, 65536)
        many = _compress_in_chunks(ParallelLzma2Compressor(_LZMA2_P1, workers=4, block_size=_MIB), data, 65536)
        assert one == many

    def test_incompressible_blocks_are_stored_compactly_and_still_decode(self):
        data = os.urandom(3 * _MIB)
        compressor = ParallelLzma2Compressor(_LZMA2_P1, workers=3, block_size=_MIB)

        stream = _compress_in_chunks(compressor, data, 65536)

        assert _decode(stream) == data
        # LZMA2 비압축 청크 오버헤드는 64KB당 3바이트 수준이다.
        assert len(stream) < len(data) * 1.001

    def test_compressible_data_actually_shrinks(self):
        data = _text(2 * _MIB)
        compressor = ParallelLzma2Compressor(_LZMA2_P1, workers=2, block_size=_MIB)
        assert len(_compress_in_chunks(compressor, data, 65536)) < len(data) // 4


class TestContract:
    def test_rejects_filter_chain_other_than_single_lzma2(self):
        with pytest.raises(ValueError):
            ParallelLzma2Compressor([{"id": lzma.FILTER_X86}, {"id": lzma.FILTER_LZMA2, "preset": 1}])

    def test_compress_after_flush_is_an_error(self):
        compressor = ParallelLzma2Compressor(_LZMA2_P1, workers=1)
        compressor.flush()
        with pytest.raises(ValueError):
            compressor.compress(b"late")

    def test_close_without_flush_does_not_hang(self):
        compressor = ParallelLzma2Compressor(_LZMA2_P1, workers=2, block_size=_MIB)
        compressor.compress(_text(3 * _MIB))
        compressor.close()


class TestIncompressibleDetection:
    def test_random_bytes_are_incompressible(self):
        assert looks_incompressible(os.urandom(2 * _MIB))

    def test_text_is_compressible(self):
        assert not looks_incompressible(_text(2 * _MIB))

    def test_block_with_compressible_part_is_left_to_the_real_encoder(self):
        # 동영상 뒤에 텍스트가 붙은 블록처럼 섞여 있으면 압축을 포기하지 않는다.
        block = os.urandom(1 * _MIB) + _text(1 * _MIB)
        assert not looks_incompressible(block)

    def test_long_range_duplicates_keep_the_real_encoder(self):
        # 압축된 파일이 아카이브 안에 두 번 들어간 경우(게임 리소스 팩에 흔하다). 32KB 표본은
        # 전부 무작위처럼 보여 zlib으로는 줄지 않지만, 큰 사전의 LZMA2는 반을 지운다.
        # 실측: Koromogawari data.ypf 64MB 블록이 zlib 0.981, LZMA2(사전 32MB) 0.442.
        chunk = os.urandom(2 * _MIB)
        block = chunk + os.urandom(1 * _MIB) + chunk
        assert not looks_incompressible(block)

    def test_tiny_block_is_never_skipped(self):
        assert not looks_incompressible(os.urandom(1000))


class TestSizing:
    def test_block_is_twice_the_dictionary(self):
        assert default_block_size({"id": lzma.FILTER_LZMA2, "dict_size": 32 * _MIB}) == 64 * _MIB
        # 프리셋만 있으면 xz 표의 사전 크기를 쓴다(프리셋 7 = 16MB).
        assert default_block_size({"id": lzma.FILTER_LZMA2, "preset": 7}) == 32 * _MIB

    def test_block_size_has_a_floor(self):
        assert default_block_size({"id": lzma.FILTER_LZMA2, "preset": 0}) == _MIB

    def test_hash_chain_needs_less_memory_than_binary_tree(self):
        hc4 = encoder_memory_of({"id": lzma.FILTER_LZMA2, "dict_size": 32 * _MIB, "mf": lzma.MF_HC4})
        bt4 = encoder_memory_of({"id": lzma.FILTER_LZMA2, "dict_size": 32 * _MIB, "mf": lzma.MF_BT4})
        assert hc4 < bt4

    def test_default_workers_is_physical_core_count_when_memory_is_plenty(self, monkeypatch):
        monkeypatch.setattr(parallel_lzma2.psutil, "cpu_count", lambda logical=True: 16 if not logical else 24)
        monkeypatch.setattr(
            parallel_lzma2.psutil, "virtual_memory", lambda: SimpleNamespace(available=256 * 1024 * _MIB, total=256 * 1024 * _MIB)
        )
        assert default_workers(400 * _MIB) == 16

    def test_default_workers_shrinks_when_memory_is_short(self, monkeypatch):
        monkeypatch.setattr(parallel_lzma2.psutil, "cpu_count", lambda logical=True: 16)
        monkeypatch.setattr(
            parallel_lzma2.psutil,
            "virtual_memory",
            lambda: SimpleNamespace(available=2048 * _MIB, total=4096 * _MIB),
        )
        # max(2GB x 3/4, 4GB x 1/4) = 1.5GB / 400MB = 3
        assert default_workers(400 * _MIB) == 3

    def test_busy_machine_still_gets_a_quarter_of_total_memory(self, monkeypatch):
        # 16GB PC에서 다른 작업 때문에 남은 메모리가 1GB여도 4GB(1/4)까지는 쓴다.
        monkeypatch.setattr(parallel_lzma2.psutil, "cpu_count", lambda logical=True: 16)
        monkeypatch.setattr(
            parallel_lzma2.psutil,
            "virtual_memory",
            lambda: SimpleNamespace(available=1024 * _MIB, total=16 * 1024 * _MIB),
        )
        assert default_workers(400 * _MIB) == 10

    def test_default_workers_never_drops_below_one(self, monkeypatch):
        monkeypatch.setattr(parallel_lzma2.psutil, "cpu_count", lambda logical=True: 16)
        monkeypatch.setattr(parallel_lzma2.psutil, "virtual_memory", lambda: SimpleNamespace(available=10, total=10))
        assert default_workers(400 * _MIB) == 1

    def test_default_workers_falls_back_to_cores_when_memory_unknown(self, monkeypatch):
        def broken():
            raise OSError("no memory info")

        monkeypatch.setattr(parallel_lzma2.psutil, "cpu_count", lambda logical=True: 8)
        monkeypatch.setattr(parallel_lzma2.psutil, "virtual_memory", broken)
        assert default_workers(400 * _MIB) == 8
