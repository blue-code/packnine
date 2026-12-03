"""py7zr 기반 7Z 어댑터.

py7zr은 AES-256 암호화(header_encryption=True)를 기본 지원하므로,
"진짜" 비밀번호 보호가 필요한 경우 이 어댑터를 사용한다(ZIP 어댑터는 표준
zipfile의 한계로 쓰기 시 실제 암호화를 지원하지 않음).
"""
from __future__ import annotations

import contextlib
import lzma
import pathlib

import bcj
import py7zr
import py7zr.compressor
import py7zr.exceptions
from py7zr.properties import (
    FILTER_COPY,
    FILTER_CRYPTO_AES256_SHA256,
    FILTER_LZMA2,
    FILTER_X86,
)

from packnine.domain.entities import ArchiveEntry, ArchiveManifest
from packnine.domain.exceptions import CorruptedArchiveError, InvalidPasswordError
from packnine.domain.interfaces import ProgressCallback
from packnine.domain.security_policy import ArchiveSecurityPolicy
from packnine.domain.file_filter import ExcludeFilter
from packnine.domain.value_objects import CompressionLevel, VolumeSize
from packnine.infrastructure import source_walk, volume_io
from packnine.infrastructure.parallel_lzma2 import ParallelLzma2Compressor

_MIB = 1024 * 1024

# 압축 레벨 -> LZMA2 설정. 근거 수치는 conductor/tracks/track_20261203_sevenzip_parallel/analysis.md.
#
# 0.13까지는 레벨과 무관하게 py7zr 기본값(xz 프리셋 7: 사전 16MB, BT4)을 한 스레드로 돌렸다.
# 병렬로 바꾸면서 입력을 블록으로 자르므로 블록 경계에서 사전이 끊긴다. 게임 에셋은 수 MB~
# 수십 MB 떨어진 곳의 반복이 많아 사전 크기가 압축률을 거의 다 결정한다(64MB 표본에서
# 사전 8MB 0.761, 16MB 0.678, 32MB 0.640). 반대로 매치 파인더·nice_len은 속도에도
# 압축률에도 거의 영향이 없었다. 그래서 "보통"은 사전을 32MB로 키우고 블록을 64MB로 잡아
# 블록 손실을 사전으로 메운다. 매치 파인더는 메모리가 2/3인 HC4를 쓴다(압축률 차이 0.5%).
_LZMA2_FILTER: dict[CompressionLevel, dict] = {
    # 빠르게: xz 프리셋 1(HC4, 사전 1MB). 블록이 2MB라 작은 폴더도 코어를 다 쓴다.
    CompressionLevel.FASTEST: {"id": FILTER_LZMA2, "preset": 1},
    CompressionLevel.NORMAL: {
        "id": FILTER_LZMA2,
        "preset": 7,
        "dict_size": 32 * _MIB,
        "mf": lzma.MF_HC4,
        "nice_len": 32,
    },
    # 최대: 사전 64MB, BT4. 스레드당 메모리가 1GB 가까이라 메모리가 허락하는 만큼만 띄운다.
    CompressionLevel.MAXIMUM: {
        "id": FILTER_LZMA2,
        "preset": 9,
        "dict_size": 64 * _MIB,
    },
}


def build_filters(compression_level: CompressionLevel, password: str | None) -> list[dict]:
    """레벨과 암호 여부로 7z 폴더의 코더 체인을 정한다.

    STORE는 COPY 코더(진짜 무압축 저장)다. 나머지는 BCJ(x86) + LZMA2로, 0.13까지의
    py7zr 기본 체인과 같은 구성이다. BCJ는 exe/dll 안의 상대 주소를 절대 주소로 바꿔
    LZMA2가 더 잘 줄이게 하는 전처리로, 게임 폴더의 dll에서 실측 18% 더 줄었다.
    """
    if compression_level == CompressionLevel.STORE:
        filters: list[dict] = [{"id": FILTER_COPY}]
    else:
        lzma2 = _LZMA2_FILTER.get(compression_level, _LZMA2_FILTER[CompressionLevel.NORMAL])
        filters = [{"id": FILTER_X86}, dict(lzma2)]
    if password:
        filters.append({"id": FILTER_CRYPTO_AES256_SHA256})
    return filters


class _BcjThenParallelLzma2:
    """py7zr 압축 체인의 "BCJ + LZMA2" 단계를 대신하는 객체.

    BCJ는 스트림 위치에 따라 주소를 바꾸는 필터라 블록마다 따로 돌리면 경계에서 결과가
    어긋난다. 그래서 BCJ는 스트림 전체에 한 줄로(메인 스레드, 수백 MB/s라 병목 아님)
    돌리고, 그 출력만 블록으로 잘라 병렬 LZMA2에 넘긴다. 해제 쪽에서 보면 7z 헤더에 적힌
    [BCJ, LZMA2] 체인 그대로라 어떤 해제기든 똑같이 푼다.
    """

    def __init__(self, use_bcj: bool, lzma2: ParallelLzma2Compressor) -> None:
        self._bcj = bcj.BCJEncoder() if use_bcj else None
        self._lzma2 = lzma2

    @property
    def workers(self) -> int:
        return self._lzma2.workers

    def compress(self, data: bytes) -> bytes:
        if self._bcj is not None:
            data = self._bcj.encode(data)
        return self._lzma2.compress(data)

    def flush(self) -> bytes:
        out = b""
        if self._bcj is not None:
            tail = self._bcj.flush()
            if tail:
                out = self._lzma2.compress(tail)
        return out + self._lzma2.flush()

    def close(self) -> None:
        self._lzma2.close()


@contextlib.contextmanager
def _map_py7zr_errors(path: pathlib.Path, password: str | None):
    """py7zr의 들쭉날쭉한 예외를 도메인 예외로 변환한다.

    헤더 암호화된 7z를 틀린 암호로 열면 py7zr은 깨진 헤더를 그대로 파싱하다가
    TypeError("Unknown field...") 같은 내부 예외를 던진다(전용 예외 없음).
    암호가 주어진 상태의 파싱/CRC 실패는 "암호가 틀렸을 가능성"으로 안내하고,
    무암호 상태의 동일 실패는 파일 손상으로 안내한다.
    """
    try:
        yield
    except py7zr.exceptions.PasswordRequired as exc:
        raise InvalidPasswordError(f"비밀번호가 필요한 아카이브입니다: {path}") from exc
    except (TypeError, py7zr.exceptions.Bad7zFile, py7zr.exceptions.CrcError, lzma.LZMAError) as exc:
        if password is not None:
            raise InvalidPasswordError(
                f"비밀번호가 틀렸거나 파일이 손상되었습니다: {path}"
            ) from exc
        raise CorruptedArchiveError(f"7Z 파일이 손상되었습니다: {path}") from exc


class SevenZipArchiveReader:
    """py7zr을 사용하는 7Z 해제 어댑터."""

    def __init__(self, path: pathlib.Path, password: str | None = None) -> None:
        self._path = pathlib.Path(path)
        self._password = password
        # 분할 첫 볼륨(.7z.001)이면 볼륨 묶음을 하나의 파일 객체로 열어 넘긴다.
        # py7zr은 넘겨받은 파일 객체를 닫지 않으므로 close()에서 우리가 직접 닫는다.
        self._volume_source = (
            volume_io.open_volume_source(self._path) if volume_io.is_first_volume(self._path) else None
        )
        source = self._volume_source if self._volume_source is not None else self._path
        try:
            with _map_py7zr_errors(self._path, password):
                self._archive = py7zr.SevenZipFile(source, mode="r", password=password)
        except Exception:
            if self._volume_source is not None:
                self._volume_source.close()
            raise

    def list_entries(self) -> list[ArchiveEntry]:
        entries: list[ArchiveEntry] = []
        with _map_py7zr_errors(self._path, self._password):
            infos = self._archive.list()
        for info in infos:
            name = info.filename.replace("\\", "/")
            uncompressed = info.uncompressed or 0
            # 솔리드 블록의 마지막 파일이 아닌 경우 compressed가 None으로 나올 수 있어
            # 그 경우 uncompressed로 대체한다(비율 1.0 취급, 압축폭탄 오탐 방지 목적).
            compressed = info.compressed if info.compressed is not None else uncompressed
            modified_at = info.creationtime.timestamp() if info.creationtime else None
            entries.append(
                ArchiveEntry(
                    name=name,
                    size=uncompressed,
                    compressed_size=compressed,
                    is_dir=info.is_directory,
                    # py7zr 0.22 기준 FileInfo가 심볼릭 링크 플래그를 노출하지 않으므로
                    # 항상 False로 취급한다(WHY: 라이브러리 한계, 추후 업그레이드 시 재검토).
                    is_symlink=False,
                    modified_at=modified_at,
                )
            )
        return entries

    def _validate_all(
        self, destination: pathlib.Path
    ) -> list[tuple[ArchiveEntry, pathlib.Path]]:
        entries = self.list_entries()
        manifest = ArchiveManifest(entries=entries, format_name="7z")
        policy = ArchiveSecurityPolicy()
        # all-or-nothing 사전 검증: py7zr 자체도 내부적으로 일부 검증을 하지만,
        # 우리 정책 레이어를 통과시키는 것이 요구사항이므로 extractall() 호출 전에 먼저 검사한다.
        policy.validate_manifest(manifest)
        return [(entry, policy.validate_entry(entry, destination)) for entry in entries]

    def extract_all(
        self,
        destination: pathlib.Path,
        on_progress: ProgressCallback | None = None,
    ) -> None:
        destination = pathlib.Path(destination)
        validated = self._validate_all(destination)

        destination.mkdir(parents=True, exist_ok=True)
        with _map_py7zr_errors(self._path, self._password):
            self._archive.extractall(path=destination)

        total = len(validated)
        for done, (entry, _target_path) in enumerate(validated, start=1):
            if on_progress is not None:
                on_progress(entry.name, done, total)

    def extract_one(self, entry_name: str, destination: pathlib.Path) -> None:
        destination = pathlib.Path(destination)
        entries = self.list_entries()
        entry = next((e for e in entries if e.name == entry_name), None)
        if entry is None:
            raise KeyError(f"아카이브에 존재하지 않는 엔트리입니다: {entry_name}")

        policy = ArchiveSecurityPolicy()
        # 검증에 실패하면 예외가 전파되고, 아래 실제 extract() 호출은 실행되지 않는다.
        policy.validate_entry(entry, destination)

        destination.mkdir(parents=True, exist_ok=True)
        with _map_py7zr_errors(self._path, self._password):
            self._archive.extract(path=destination, targets=[entry_name])

    def close(self) -> None:
        self._archive.close()
        if self._volume_source is not None:
            self._volume_source.close()


class SevenZipArchiveWriter:
    """py7zr을 사용하는 7Z 압축 어댑터. password 지정 시 진짜 AES-256 암호화를 적용한다."""

    def __init__(
        self,
        path: pathlib.Path,
        password: str | None = None,
        compression_level: CompressionLevel = CompressionLevel.NORMAL,
        volume_size: VolumeSize | None = None,
        exclude_filter: ExcludeFilter | None = None,
        threads: int | None = None,
    ) -> None:
        """threads: LZMA2 병렬 스레드 수. None이면 논리 코어 수."""
        if threads is not None and threads < 1:
            raise ValueError(f"스레드 수는 1 이상이어야 합니다: {threads}")
        self._exclude_filter = exclude_filter or ExcludeFilter()
        self._path = pathlib.Path(path)
        self._password = password
        # 실제로 만들어진 첫 파일 경로와 볼륨 수(zip 어댑터와 같은 규칙).
        self.output_path = self._path
        self.volume_count = 1
        self._volume_target = (
            volume_io.open_volume_target(self._path, volume_size) if volume_size is not None else None
        )
        target = self._volume_target if self._volume_target is not None else self._path
        self._compression_level = compression_level
        self._filters = build_filters(compression_level, password)
        self._threads = threads
        self._parallel: _BcjThenParallelLzma2 | None = None
        self._archive = py7zr.SevenZipFile(
            target,
            mode="w",
            filters=self._filters,
            password=password,
            header_encryption=bool(password),
        )

    @property
    def threads(self) -> int | None:
        """실제로 쓰는 LZMA2 스레드 수(병렬 압축기를 붙이기 전이거나 STORE면 None)."""
        return self._parallel.workers if self._parallel is not None else None

    def _install_parallel_lzma2(self) -> None:
        """py7zr이 만든 폴더 압축기의 LZMA2 단계를 병렬 압축기로 바꿔 끼운다.

        py7zr에는 압축기를 주입하는 공개 API가 없어 Folder.compressor.chain을 직접 만진다.
        py7zr 버전이 바뀌어 구조가 다르면 조용히 원래(한 스레드) 경로로 남긴다 - 느려질 뿐
        결과물은 올바르다. 회귀는 테스트(test_uses_parallel_lzma2)가 잡는다.

        header.initialize()는 py7zr이 첫 write에서 부르는 것과 같은 호출이고 두 번째부터는
        같은 폴더를 돌려주므로, 파일을 쓰기 직전에 불러 두면 동작이 바뀌지 않는다.
        """
        if self._parallel is not None:
            return
        lzma2 = [f for f in self._filters if f["id"] == FILTER_LZMA2]
        if not lzma2:
            return  # STORE(COPY)
        folder = self._archive.header.initialize()
        compressor = getattr(folder, "compressor", None)
        chain = getattr(compressor, "chain", None)
        if not chain or not isinstance(chain[0], py7zr.compressor.LZMA1Compressor):
            return
        parallel = ParallelLzma2Compressor(
            lzma2,
            workers=self._threads,
            # MAXIMUM은 사용자가 끝까지 줄여 달라고 한 것이라 표본 판정으로 건너뛰지 않는다
            # (ZIP 어댑터의 "이미 압축된 형식" 처리와 같은 원칙).
            detect_incompressible=self._compression_level != CompressionLevel.MAXIMUM,
        )
        use_bcj = any(f["id"] == FILTER_X86 for f in self._filters)
        self._parallel = _BcjThenParallelLzma2(use_bcj, parallel)
        chain[0] = self._parallel

    def add_files(
        self,
        paths: list[pathlib.Path],
        on_progress: ProgressCallback | None = None,
    ) -> None:
        if not self._exclude_filter.is_empty:
            # 제외 패턴이 있으면 writeall의 재귀에 맡길 수 없으므로 파일 단위로 담는다.
            file_list = source_walk.collect_files(paths, self._exclude_filter)
            if file_list:
                self._install_parallel_lzma2()
            total = len(file_list)
            for done, (file_path, arcname) in enumerate(file_list, start=1):
                self._archive.write(file_path, arcname=arcname)
                if on_progress is not None:
                    on_progress(arcname, done, total)
            return

        if paths:
            self._install_parallel_lzma2()
        total = len(paths)
        for done, raw_path in enumerate(paths, start=1):
            path = pathlib.Path(raw_path)
            # writeall은 파일/디렉터리 모두 재귀적으로 처리한다.
            self._archive.writeall(path, arcname=path.name)
            if on_progress is not None:
                on_progress(path.name, done, total)

    def close(self) -> None:
        try:
            self._archive.close()
        finally:
            if self._parallel is not None:
                self._parallel.close()
        if self._volume_target is not None:
            self._volume_target.close()
            self.output_path, self.volume_count = volume_io.finalize_volumes(self._path)
