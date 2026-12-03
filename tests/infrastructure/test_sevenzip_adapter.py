"""sevenzip_adapter.py 에 대한 TDD 테스트 (RED 단계에서 먼저 작성).

py7zr 기반 어댑터의 round-trip(무암호/암호 포함)과, 인프라 계층에서도
ArchiveSecurityPolicy가 실제로 작동하는지(Zip Slip류 방어)를 검증한다.
"""
from __future__ import annotations

import os
import pathlib

import py7zr
import pytest

from packnine.domain.exceptions import InvalidPasswordError, UnsafeArchiveEntryError
from packnine.infrastructure.sevenzip_adapter import (
    SevenZipArchiveReader,
    SevenZipArchiveWriter,
)
from tests.infrastructure.conftest import assert_tree_equal, make_sample_source_tree


class TestSevenZipRoundTrip:
    def test_round_trip_without_password(self, tmp_path: pathlib.Path):
        src = make_sample_source_tree(tmp_path)
        archive_path = tmp_path / "out.7z"

        writer = SevenZipArchiveWriter(archive_path)
        writer.add_files([src])
        writer.close()

        reader = SevenZipArchiveReader(archive_path)
        entries = reader.list_entries()
        assert len(entries) > 0
        names = {e.name.replace("\\", "/") for e in entries}
        assert "source/a.txt" in names
        assert "source/sub/c.txt" in names

        dest = tmp_path / "extracted"
        reader.extract_all(dest)
        reader.close()

        assert_tree_equal(src, dest / "source")

    def test_round_trip_with_password_uses_real_aes256_encryption(self, tmp_path: pathlib.Path):
        # py7zr은 header_encryption=True로 진짜 AES-256 암호화를 지원한다.
        src = make_sample_source_tree(tmp_path, name="secure_source")
        archive_path = tmp_path / "secure.7z"

        writer = SevenZipArchiveWriter(archive_path, password="s3cr3t!")
        writer.add_files([src])
        writer.close()

        # 잘못된 비밀번호(또는 비밀번호 없음)로는 열리지 않아야 한다.
        with pytest.raises(Exception):
            bad_reader = py7zr.SevenZipFile(archive_path, mode="r", password="wrong-password")
            bad_reader.extractall(path=tmp_path / "should_not_extract")

        reader = SevenZipArchiveReader(archive_path, password="s3cr3t!")
        entries = reader.list_entries()
        assert len(entries) > 0

        dest = tmp_path / "extracted_secure"
        reader.extract_all(dest)
        reader.close()

        assert_tree_equal(src, dest / "secure_source")


class TestSevenZipPasswordErrors:
    def _make_encrypted_archive(self, tmp_path: pathlib.Path) -> pathlib.Path:
        src = make_sample_source_tree(tmp_path, name="secure_source")
        archive_path = tmp_path / "secure.7z"
        writer = SevenZipArchiveWriter(archive_path, password="s3cr3t!")
        writer.add_files([src])
        writer.close()
        return archive_path

    def test_wrong_password_raises_invalid_password_error(self, tmp_path: pathlib.Path):
        # py7zr은 헤더 암호화된 7z를 틀린 암호로 열면 깨진 헤더를 읽다가 TypeError 같은
        # 내부 예외를 그대로 던진다. 사용자에게는 "비밀번호가 틀렸다"로 보여야 하므로
        # 어댑터가 도메인 예외(InvalidPasswordError)로 변환해야 한다.
        archive_path = self._make_encrypted_archive(tmp_path)

        with pytest.raises(InvalidPasswordError):
            reader = SevenZipArchiveReader(archive_path, password="wrong-password")
            reader.extract_all(tmp_path / "should_not_extract")

    def test_missing_password_raises_invalid_password_error(self, tmp_path: pathlib.Path):
        archive_path = self._make_encrypted_archive(tmp_path)

        with pytest.raises(InvalidPasswordError):
            reader = SevenZipArchiveReader(archive_path)
            reader.list_entries()


class TestSevenZipProgressCallback:
    def test_extract_all_calls_progress_callback(self, tmp_path: pathlib.Path):
        src = make_sample_source_tree(tmp_path)
        archive_path = tmp_path / "progress.7z"

        writer = SevenZipArchiveWriter(archive_path)
        writer.add_files([src])
        writer.close()

        calls: list[tuple[str, int, int]] = []

        def on_progress(name: str, done: int, total: int) -> None:
            calls.append((name, done, total))

        reader = SevenZipArchiveReader(archive_path)
        reader.extract_all(tmp_path / "extracted_progress", on_progress=on_progress)
        reader.close()

        assert len(calls) > 0


class TestSevenZipSecurityRegression:
    def test_extract_all_rejects_path_traversal_and_writes_nothing(self, tmp_path: pathlib.Path):
        # py7zr의 write()는 절대경로만 막고 '..' 상대경로는 그대로 허용하므로
        # 악성 아카이브를 직접 만들 수 있다.
        payload = tmp_path / "payload.txt"
        payload.write_text("evil content", encoding="utf-8")

        malicious_path = tmp_path / "evil.7z"
        with py7zr.SevenZipFile(malicious_path, mode="w") as z:
            z.write(payload, arcname="../evil.txt")

        dest = tmp_path / "extract_here"
        reader = SevenZipArchiveReader(malicious_path)
        with pytest.raises(UnsafeArchiveEntryError):
            reader.extract_all(dest)
        reader.close()

        assert not dest.exists()
        assert not (tmp_path / "evil.txt").exists()


class TestSevenZipVolumes:
    def _make_incompressible_source(self, tmp_path: pathlib.Path) -> pathlib.Path:
        import os

        src = tmp_path / "blob"
        src.mkdir()
        (src / "data.bin").write_bytes(os.urandom(300_000))
        return src

    def test_split_round_trip_creates_three_digit_volumes(self, tmp_path: pathlib.Path):
        from packnine.domain.value_objects import VolumeSize

        src = self._make_incompressible_source(tmp_path)
        archive_path = tmp_path / "out.7z"

        writer = SevenZipArchiveWriter(archive_path, volume_size=VolumeSize(bytes=100_000))
        writer.add_files([src])
        writer.close()

        assert not archive_path.exists()
        volumes = sorted(p.name for p in tmp_path.glob("out.7z.*"))
        assert volumes[:2] == ["out.7z.001", "out.7z.002"]
        assert writer.output_path == archive_path.with_name("out.7z.001")
        assert writer.volume_count == len(volumes)

        reader = SevenZipArchiveReader(writer.output_path)
        dest = tmp_path / "extracted"
        reader.extract_all(dest)
        reader.close()
        assert_tree_equal(src, dest / "blob")

    def test_single_volume_result_drops_001_suffix(self, tmp_path: pathlib.Path):
        from packnine.domain.value_objects import VolumeSize

        src = make_sample_source_tree(tmp_path)
        archive_path = tmp_path / "out.7z"

        writer = SevenZipArchiveWriter(archive_path, volume_size=VolumeSize.from_megabytes(10))
        writer.add_files([src])
        writer.close()

        assert archive_path.exists()
        assert list(tmp_path.glob("out.7z.*")) == []
        assert writer.output_path == archive_path
        assert writer.volume_count == 1

    def test_split_with_password_round_trip(self, tmp_path: pathlib.Path):
        from packnine.domain.value_objects import VolumeSize

        src = self._make_incompressible_source(tmp_path)
        archive_path = tmp_path / "secret.7z"

        writer = SevenZipArchiveWriter(
            archive_path, password="pw", volume_size=VolumeSize(bytes=100_000)
        )
        writer.add_files([src])
        writer.close()

        reader = SevenZipArchiveReader(writer.output_path, password="pw")
        dest = tmp_path / "extracted"
        reader.extract_all(dest)
        reader.close()
        assert_tree_equal(src, dest / "blob")


# ----------------------------------------------------------------------
# 압축 레벨 매핑과 병렬 LZMA2 (track_20261203_sevenzip_parallel)
# ----------------------------------------------------------------------


def _x86_like_blob(size: int, seed: int = 7) -> bytes:
    """BCJ(x86) 필터가 실제로 주소를 바꾸도록 E8/E9(call/jmp) 바이트를 촘촘히 섞은 데이터.

    블록 경계에서 BCJ 상태가 끊기면 이런 데이터가 깨진 채로 풀린다.
    """
    import random

    rng = random.Random(seed)
    out = bytearray()
    while len(out) < size:
        out += bytes((0xE8,)) + rng.randbytes(4) + b"\x90\x90mov eax, ebx; " * rng.randint(0, 3)
    return bytes(out[:size])


def _method_names(archive_path: pathlib.Path, password: str | None = None) -> list[str]:
    with py7zr.SevenZipFile(archive_path, mode="r", password=password) as archive:
        return list(archive.archiveinfo().method_names)


@pytest.fixture
def small_blocks(monkeypatch):
    """블록을 256KB로 줄여 작은 테스트 데이터로도 여러 블록·여러 스레드 경로를 타게 한다."""
    from packnine.infrastructure import parallel_lzma2

    monkeypatch.setattr(parallel_lzma2, "default_block_size", lambda _filter: 256 * 1024)


class TestSevenZipCompressionSettings:
    def _make_mixed_source(self, tmp_path: pathlib.Path) -> pathlib.Path:
        src = tmp_path / "game"
        (src / "Data").mkdir(parents=True)
        (src / "Game.dll").write_bytes(_x86_like_blob(900_000))
        (src / "Data" / "movie.bin").write_bytes(os.urandom(700_000))
        (src / "Data" / "script.txt").write_text("대사 한 줄, line of text\n" * 30_000, encoding="utf-8")
        (src / "empty.dat").write_bytes(b"")
        return src

    def test_store_level_uses_copy_coder(self, tmp_path: pathlib.Path):
        from packnine.domain.value_objects import CompressionLevel

        src = make_sample_source_tree(tmp_path)
        archive_path = tmp_path / "stored.7z"
        writer = SevenZipArchiveWriter(archive_path, compression_level=CompressionLevel.STORE)
        writer.add_files([src])
        writer.close()

        assert _method_names(archive_path) == ["COPY"]
        assert writer.threads is None

    @pytest.mark.parametrize("level_name", ["FASTEST", "NORMAL", "MAXIMUM"])
    def test_compressing_levels_use_bcj_and_lzma2(self, tmp_path: pathlib.Path, level_name: str):
        from packnine.domain.value_objects import CompressionLevel

        src = make_sample_source_tree(tmp_path)
        archive_path = tmp_path / "out.7z"
        writer = SevenZipArchiveWriter(
            archive_path, compression_level=CompressionLevel[level_name], threads=2
        )
        writer.add_files([src])
        writer.close()

        methods = " ".join(_method_names(archive_path))
        assert "LZMA2" in methods and "BCJ" in methods

    def test_uses_parallel_lzma2(self, tmp_path: pathlib.Path):
        # py7zr 내부 구조가 바뀌어 병렬 압축기를 못 끼우면 조용히 한 스레드로 돌아간다.
        # 결과는 맞지만 느려지므로, 그 회귀는 이 테스트가 잡는다.
        src = make_sample_source_tree(tmp_path)
        writer = SevenZipArchiveWriter(tmp_path / "out.7z", threads=3)
        writer.add_files([src])
        assert writer.threads == 3
        writer.close()

    @pytest.mark.parametrize("password", [None, "비밀번호!"])
    def test_multi_block_round_trip_keeps_bcj_consistent(
        self, tmp_path: pathlib.Path, small_blocks, password: str | None
    ):
        src = self._make_mixed_source(tmp_path)
        archive_path = tmp_path / "multi.7z"
        writer = SevenZipArchiveWriter(archive_path, password=password, threads=4)
        writer.add_files([src])
        writer.close()

        reader = SevenZipArchiveReader(archive_path, password=password)
        reader.extract_all(tmp_path / "x")
        reader.close()
        assert_tree_equal(src, tmp_path / "x" / "game")

    def test_multi_block_split_round_trip_with_exclude(self, tmp_path: pathlib.Path, small_blocks):
        from packnine.domain.file_filter import ExcludeFilter
        from packnine.domain.value_objects import VolumeSize

        src = self._make_mixed_source(tmp_path)
        archive_path = tmp_path / "split.7z"
        writer = SevenZipArchiveWriter(
            archive_path,
            volume_size=VolumeSize(bytes=300_000),
            exclude_filter=ExcludeFilter.from_text("*.txt"),
            threads=4,
        )
        writer.add_files([src])
        writer.close()

        assert writer.output_path.name == "split.7z.001"
        reader = SevenZipArchiveReader(writer.output_path)
        names = {e.name for e in reader.list_entries()}
        reader.extract_all(tmp_path / "x")
        reader.close()
        assert "game/Data/script.txt" not in names
        assert (tmp_path / "x" / "game" / "Game.dll").read_bytes() == (src / "Game.dll").read_bytes()
        assert (tmp_path / "x" / "game" / "Data" / "movie.bin").read_bytes() == (
            src / "Data" / "movie.bin"
        ).read_bytes()

    def test_bsdtar_can_list_and_extract_multi_block_archive(self, tmp_path: pathlib.Path, small_blocks):
        # 호환성 기준: 7-Zip이 없는 PC에서도 Windows 기본 tar.exe(libarchive)가 풀어야 한다.
        import subprocess

        from packnine.infrastructure import libarchive_tool

        tool = libarchive_tool.find_tool()
        if tool is None:
            pytest.skip("이 환경에는 bsdtar(libarchive)가 없다")
        src = self._make_mixed_source(tmp_path)
        archive_path = tmp_path / "compat.7z"
        writer = SevenZipArchiveWriter(archive_path, threads=4)
        writer.add_files([src])
        writer.close()

        listing = subprocess.run([str(tool), "-tf", str(archive_path)], capture_output=True, text=True)
        assert listing.returncode == 0, listing.stderr
        assert "game/Game.dll" in listing.stdout
        dest = tmp_path / "bsdtar_out"
        dest.mkdir()
        extracted = subprocess.run(
            [str(tool), "-xf", str(archive_path), "-C", str(dest)], capture_output=True, text=True
        )
        assert extracted.returncode == 0, extracted.stderr
        assert_tree_equal(src, dest / "game")

    def test_threads_must_be_positive(self, tmp_path: pathlib.Path):
        with pytest.raises(ValueError):
            SevenZipArchiveWriter(tmp_path / "out.7z", threads=0)


@pytest.mark.parametrize(
    "stem",
    ["Alan Wake 2 - Deluxe Edition [EGS-Rip] by Ksenia", "[a-z] {1,2} [!x]"],
    ids=["brackets", "glob-meta"],
)
def test_split_archive_named_with_glob_metacharacters_round_trips(
    tmp_path: pathlib.Path, stem: str
):
    # 대괄호 이름의 분할 압축이 "생성된 볼륨 파일이 없습니다"로 실패하고, 만들어진 .001도
    # 목록 보기·해제가 IndexError로 실패하던 회귀(0.14.0까지).
    from packnine.domain.value_objects import VolumeSize

    src = tmp_path / "blob"
    src.mkdir()
    (src / "data.bin").write_bytes(os.urandom(300_000))
    archive_path = tmp_path / f"{stem}.7z"

    writer = SevenZipArchiveWriter(archive_path, volume_size=VolumeSize(bytes=100_000))
    writer.add_files([src])
    writer.close()

    assert writer.output_path == archive_path.with_name(f"{stem}.7z.001")
    assert writer.volume_count >= 3

    reader = SevenZipArchiveReader(writer.output_path)
    names = {e.name.replace("\\", "/") for e in reader.list_entries()}
    assert "blob/data.bin" in names
    dest = tmp_path / "extracted"
    reader.extract_all(dest)
    reader.close()
    assert_tree_equal(src, dest / "blob")
