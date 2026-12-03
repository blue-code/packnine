"""여러 코어로 LZMA2 스트림 하나를 만드는 압축기.

왜 필요한가: py7zr은 Python 표준 lzma(liblzma)를 한 스레드로만 돌린다. 24코어 PC에서도
한 코어로 2MB/s 남짓이라, 수 GB 게임 폴더를 7z로 묶으면 몇 시간이 걸린다.

어떻게 나누는가: LZMA2 형식은 스트림 중간에서 "사전 초기화" 청크로 다시 시작할 수 있다.
그래서 입력을 블록으로 잘라 블록마다 새 인코더로 따로 압축하고, 각 출력의 끝 표시(0x00)를
떼어 순서대로 이어 붙인 뒤 맨 끝에 끝 표시 하나만 붙이면 표준 LZMA2 스트림 하나가 된다.
7-Zip의 멀티스레드 LZMA2가 만드는 것과 같은 구조라 7-Zip·반디집·bsdtar·py7zr 모두 그대로
푼다. 청크 자체는 전부 liblzma가 만들고, 우리는 이어 붙이기만 한다. 7z 컨테이너(헤더·폴더
구성)도 py7zr이 그대로 쓴다 - 바이너리 수동 조립 금지 원칙(SECURITY.md 6번)을 지킨다.

트레이드오프: 블록 경계에서 사전이 비워지므로 블록 하나로 이어 압축할 때보다 아주 조금
커진다. 블록 크기를 사전 크기의 4배로 잡아(7-Zip과 같은 기준) 손실을 작게 둔다.

이미 압축된 데이터: 블록 몇 군데를 표본으로 떠서 zlib 1단계로도 줄지 않고 블록 안에 먼 거리
중복도 보이지 않으면, 매치 탐색을 거의 하지 않는 가장 싼 LZMA2 설정으로 넘긴다. liblzma는 줄지 않는 구간을 스스로 "비압축
청크"로 담으므로 크기는 같고 CPU만 4배쯤 아낀다(실측 2.5MB/s -> 11MB/s, 한 코어 기준).

lzma.compress / zlib.compress는 C 안에서 GIL을 놓으므로 스레드 풀로 충분히 병렬이 된다.
"""
from __future__ import annotations

import collections
import concurrent.futures
import lzma
import os
import zlib
from typing import Any

import psutil

_END_OF_STREAM = 0x00  # LZMA2 끝 표시 바이트(형식 정의 값)

_MIB = 1024 * 1024

# xz 프리셋별 사전 크기(MiB). xz 매뉴얼 표 그대로다(필터에 dict_size가 없을 때만 쓴다).
_PRESET_DICT_MIB = {0: 0.25, 1: 1, 2: 2, 3: 4, 4: 4, 5: 8, 6: 8, 7: 16, 8: 32, 9: 64}

# 비압축 판정 표본. 8곳에서 32KB씩 떠 보면 블록 하나당 256KB만 보면 된다(수 ms).
_SAMPLE_COUNT = 8
_SAMPLE_SIZE = 32 * 1024
# zlib 1단계로 3%도 못 줄이면 LZMA2로도 의미 있게 줄지 않는다(동영상·PNG·OGG·압축 파일).
_INCOMPRESSIBLE_RATIO = 0.97

# 먼 거리 중복 검사. zlib 표본은 32KB 안만 보므로, 압축된 파일이 블록 안에 두 번 들어간
# 경우(게임 리소스 팩에 흔하다)를 못 본다. 그래서 내용으로 정한 기준점(특정 2바이트가 나오는
# 자리) 뒤 32바이트를 모아 겹치는지 본다. 정렬과 무관하게 같은 내용이면 같은 기준점이 잡힌다.
# 무작위 데이터에서 2바이트 표지는 64KB마다 한 번꼴이라 64MB 블록에서 약 1000개, 약 27ms다.
_ANCHOR_MARK = bytes((0xA7, 0x3C))
_ANCHOR_KEY_LEN = 34  # 표지 2바이트 + 뒤 32바이트
_ANCHOR_MAX = 4096
# 기준점의 1% 이상이 겹치면 LZMA2가 그만큼은 줄인다 - 싼 경로로 보내지 않는다.
# 실측: 무작위 0%, 중복 많은 블록 50~61%(LZMA2 0.44), 경계 사례 1.6%(LZMA2 0.978).
_DUPLICATE_ANCHOR_RATIO = 0.01

# 줄지 않는 블록용 설정. 사전 64KB, 해시 체인 깊이 1이라 매치 탐색이 사실상 없다.
# 사전이 7z 헤더에 적힌 사전보다 작기만 하면 해제기는 그대로 푼다.
_CHEAP_LZMA2: dict[str, Any] = {
    "id": lzma.FILTER_LZMA2,
    "dict_size": 64 * 1024,
    "mode": lzma.MODE_FAST,
    "mf": lzma.MF_HC3,
    "nice_len": 8,
    "depth": 1,
}


def dict_size_of(lzma2_filter: dict[str, Any]) -> int:
    """LZMA2 필터의 사전 크기(bytes). dict_size가 있으면 그 값, 없으면 프리셋 표."""
    if "dict_size" in lzma2_filter:
        return int(lzma2_filter["dict_size"])
    preset = int(lzma2_filter.get("preset", lzma.PRESET_DEFAULT)) & 0x1F
    return int(_PRESET_DICT_MIB[preset] * _MIB)


def encoder_memory_of(lzma2_filter: dict[str, Any]) -> int:
    """인코더 하나가 쓰는 메모리 근사치(bytes).

    liblzma 매치 파인더 메모리는 사전 크기에 비례한다. 실측(최대 작업 집합) 기준
    BT4는 사전의 약 10.5배(32MB -> 357MiB), HC4는 약 6.5배(32MB -> 229MiB)였다.
    """
    mf = lzma2_filter.get("mf")
    if mf is None:
        preset = int(lzma2_filter.get("preset", lzma.PRESET_DEFAULT)) & 0x1F
        is_hash_chain = preset <= 3  # xz 프리셋 0~3은 HC, 4~9는 BT
    else:
        is_hash_chain = mf in (lzma.MF_HC3, lzma.MF_HC4)
    factor = 6.5 if is_hash_chain else 10.5
    return int(dict_size_of(lzma2_filter) * factor) + 4 * _MIB


def default_block_size(lzma2_filter: dict[str, Any]) -> int:
    """블록 크기 = 사전 크기 x 2 (최소 1MiB).

    블록이 클수록 블록 안에서 사전을 끝까지 쓰고 경계 손실도 줄지만, 병렬로 나눌 블록 수가
    줄고 스레드당 메모리가 는다. 게임 에셋 실측(analysis.md)에서 사전 32MB/블록 64MB가
    예전 한 스레드 결과(사전 16MB, 블록 없음)보다 오히려 더 작게 나왔다.
    """
    return max(_MIB, 2 * dict_size_of(lzma2_filter))


def default_workers(per_worker_memory: int) -> int:
    """기본 스레드 수 = 물리 코어 수. 단 메모리 예산을 넘지 않게 줄인다.

    논리 코어(하이퍼스레딩)까지 채워도 빨라지지 않는다 - 16코어/24스레드 PC에서
    16스레드 18.6MB/s, 24스레드 17.3MB/s로 오히려 느렸다. 매치 파인더가 캐시와 메모리
    대역을 쓰는 작업이라 같은 코어의 두 스레드가 서로를 막는다.

    메모리 예산 = max(남은 메모리 x 3/4, 전체 메모리 x 1/4).
    - "보통"(사전 32MB)은 스레드당 약 340MB라 16스레드면 5.4GB다. 메모리가 작은 PC에서
      코어 수만 믿고 띄우면 페이징으로 오히려 느려지므로 상한이 필요하다.
    - 그런데 "남은 메모리"만 보면 너무 비관적이다. 16GB PC에서 다른 작업 때문에 남은
      메모리가 1~2GB일 때 3스레드밖에 못 띄워 5MB/s에 그쳤다. 같은 상황에서 16스레드로
      돌려도(최대 3.5GB) 11.7MB/s로 정상 완료됐다 - 놀고 있는 프로그램의 작업 집합은
      Windows가 밀어내고 내준다. 그래서 전체 메모리의 1/4까지는 바쁠 때도 쓴다.
    """
    cores = psutil.cpu_count(logical=False) or os.cpu_count() or 1
    try:
        memory = psutil.virtual_memory()
    except (OSError, RuntimeError):
        return cores
    budget = max(memory.available * 3 // 4, getattr(memory, "total", 0) // 4)
    return max(1, min(cores, budget // max(1, per_worker_memory)))


def looks_incompressible(block: bytes) -> bool:
    """블록 곳곳의 표본이 zlib 1단계로도 줄지 않으면 True."""
    size = len(block)
    if size < _SAMPLE_SIZE * 2:
        # 작은 블록은 표본을 뜰 이유가 없다 - 그냥 압축해도 금방 끝난다.
        return False
    step = (size - _SAMPLE_SIZE) // (_SAMPLE_COUNT - 1)
    for i in range(_SAMPLE_COUNT):
        start = i * step
        sample = block[start : start + _SAMPLE_SIZE]
        if len(zlib.compress(sample, 1)) < len(sample) * _INCOMPRESSIBLE_RATIO:
            # 한 군데라도 줄어드는 곳이 있으면 섞인 블록이다 - 원래 설정에 맡긴다.
            return False
    return not _has_long_range_duplicates(block)


def _has_long_range_duplicates(block: bytes) -> bool:
    """블록 안에 멀리 떨어진 같은 내용이 있는지(기준점 표본으로) 본다."""
    seen: set[bytes] = set()
    total = 0
    duplicates = 0
    index = block.find(_ANCHOR_MARK)
    while index != -1 and total < _ANCHOR_MAX:
        key = block[index : index + _ANCHOR_KEY_LEN]
        if len(key) == _ANCHOR_KEY_LEN:
            total += 1
            if key in seen:
                duplicates += 1
            else:
                seen.add(key)
        index = block.find(_ANCHOR_MARK, index + _ANCHOR_KEY_LEN)
    return total > 0 and duplicates >= total * _DUPLICATE_ANCHOR_RATIO


def _compress_block(block: bytes, filters: list[dict[str, Any]], detect_incompressible: bool) -> bytes:
    if detect_incompressible and looks_incompressible(block):
        filters = [_CHEAP_LZMA2]
    out = lzma.compress(block, format=lzma.FORMAT_RAW, filters=filters)
    # 원시 LZMA2 인코더는 항상 끝 표시 0x00 한 바이트로 마친다. 이어 붙이려면 떼야 한다.
    if not out or out[-1] != _END_OF_STREAM:
        raise RuntimeError("LZMA2 인코더 출력이 끝 표시로 끝나지 않습니다")
    return out[:-1]


class ParallelLzma2Compressor:
    """compress()/flush()로 받은 바이트를 블록 단위 병렬 LZMA2로 압축한다.

    py7zr 압축 체인의 한 단계를 그대로 대신할 수 있게 lzma.LZMACompressor와 같은 모양이다.
    출력 순서는 입력 순서와 같다(앞 블록이 끝나야 뒤 블록 결과를 내보낸다).
    """

    def __init__(
        self,
        filters: list[dict[str, Any]],
        workers: int | None = None,
        block_size: int | None = None,
        detect_incompressible: bool = True,
    ) -> None:
        # LZMA2 단독 체인만 받는다. BCJ 같은 앞단 필터는 블록 경계에서 상태가 끊기므로
        # 호출자가 블록으로 자르기 전에 스트림 전체에 따로 적용해야 한다.
        if len(filters) != 1 or filters[0].get("id") != lzma.FILTER_LZMA2:
            raise ValueError("ParallelLzma2Compressor는 LZMA2 필터 하나만 받습니다")
        self._filters = filters
        self._block_size = block_size or default_block_size(filters[0])
        if workers is None:
            # 스레드 하나가 동시에 쥐는 것: 인코더 + 입력 블록 + 출력(최악은 입력과 같은 크기).
            workers = default_workers(encoder_memory_of(filters[0]) + 2 * self._block_size)
        self._workers = max(1, workers)
        self._detect_incompressible = detect_incompressible
        self._buffer = bytearray()
        self._pending: collections.deque[concurrent.futures.Future[bytes]] = collections.deque()
        # 대기열을 스레드 수 + 1로 묶어 둬야 디스크가 압축보다 빠를 때 메모리가 무한정 늘지 않는다.
        self._max_pending = self._workers + 1
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self._workers, thread_name_prefix="lzma2"
        )
        self._finished = False

    @property
    def workers(self) -> int:
        return self._workers

    @property
    def block_size(self) -> int:
        return self._block_size

    def _submit(self, block: bytes) -> None:
        self._pending.append(
            self._executor.submit(_compress_block, block, self._filters, self._detect_incompressible)
        )

    def _drain(self) -> bytes:
        """끝난 앞쪽 블록 결과를 내보낸다. 대기열이 넘치면 맨 앞 블록이 끝날 때까지 기다린다."""
        out: list[bytes] = []
        while self._pending:
            head = self._pending[0]
            if not head.done() and len(self._pending) <= self._max_pending:
                break
            out.append(head.result())
            self._pending.popleft()
        return b"".join(out)

    def compress(self, data: bytes | bytearray) -> bytes:
        if self._finished:
            raise ValueError("이미 flush된 압축기입니다")
        self._buffer += data
        while len(self._buffer) >= self._block_size:
            block = bytes(self._buffer[: self._block_size])
            del self._buffer[: self._block_size]
            self._submit(block)
        return self._drain()

    def flush(self) -> bytes:
        if self._finished:
            raise ValueError("이미 flush된 압축기입니다")
        self._finished = True
        try:
            if self._buffer:
                self._submit(bytes(self._buffer))
                self._buffer.clear()
            body = b"".join(f.result() for f in self._pending)
            self._pending.clear()
        finally:
            self._executor.shutdown(wait=True, cancel_futures=True)
        return body + bytes((_END_OF_STREAM,))

    def close(self) -> None:
        """중간에 실패했을 때 스레드를 정리한다(flush 뒤에 불러도 무해)."""
        self._executor.shutdown(wait=False, cancel_futures=True)
